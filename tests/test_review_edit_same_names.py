"""「复核译文」写回：重新生成的文件按原文件认，不按成品名认。

- 不同子文件夹里的同名文件，各写各的，不把一个文件的译文写进另一个；
- 输出放在源文件夹、同一份文件翻第二次（成品名带 ``_2``），照样写得回去。
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import ezdxf
from docx import Document
from openpyxl import Workbook

from core.review_edit import store
from core.review_edit.rewrite import RewriteError, check_files
from settings import load_settings, save_settings
from tests.test_review_edit import OVERRIDE, ReviewEditHarness, _parts

# 三个子文件夹：两个完全同名，一个只差大小写
FILES = {"s1": ("a", "第一份文件里的说明", "Alpha"), "s2": ("a", "第二份文件里的要求", "Beta"), "s3": ("A", "第三份文件里的检查", "Gamma")}
FIRST = FILES["s1"][1]
SUFFIXES = {
    "word": ".docx", "excel": ".xlsx", "ext:pptx": ".pptx", "ext:text": ".txt", "ext:subtitle": ".srt", "cad": ".dxf",
}
DECK = Path(__file__).parent / "fixtures" / "pptx" / "mixed.pptx"


def _make(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".docx":
        document = Document()
        document.add_paragraph("栏杆")
        document.add_paragraph(text)
        document.save(str(path))
    elif path.suffix == ".xlsx":
        workbook = Workbook()
        workbook.active.append(["栏杆"])
        workbook.active.append([text])
        workbook.save(path)
    elif path.suffix == ".pptx":
        with zipfile.ZipFile(DECK) as deck, zipfile.ZipFile(path, "w") as package:
            for name in deck.namelist():
                data = deck.read(name)
                if name.startswith("ppt/slides/slide"):
                    data = data.replace("工程管理部".encode(), "栏杆".encode()).replace("项目概况".encode(), text.encode())
                package.writestr(name, data)
    elif path.suffix == ".dxf":
        drawing = ezdxf.new()
        for index, value in enumerate(("栏杆", text)):
            drawing.modelspace().add_text(value, dxfattribs={"height": 3, "insert": (0, index * 40)})
        drawing.saveas(path)
    elif path.suffix == ".srt":
        path.write_text(
            f"1\n00:00:01,000 --> 00:00:02,000\n栏杆\n\n2\n00:00:09,000 --> 00:00:10,000\n{text}\n", encoding="utf-8"
        )
    else:
        path.write_text(f"栏杆\n\n{text}\n", encoding="utf-8")


def _outputs(root: Path, suffix: str) -> dict[str, Path]:
    """各子文件夹里的成品；同一个子文件夹里不会有两份。"""
    found = [path for path in root.rglob(f"*_?文*{suffix}") if not path.name.startswith((".", "~"))]
    outputs = {path.parent.name: path for path in found}
    assert len(outputs) == len(found), found
    return outputs


class SameNameTests(ReviewEditHarness):
    def setUp(self) -> None:
        super().setUp()
        OVERRIDE.update({text: f"{word} only" for _name, text, word in FILES.values()})

    def _output_mode(self, mode: str) -> None:
        settings = load_settings()
        settings.word_output.output_mode = settings.excel_output.output_mode = mode
        save_settings(settings)

    def _edit_and_rewrite(self, task_id: str, value: str) -> dict:
        file_key, row = self._row(self._page(task_id), "栏杆")
        self._edit(task_id, file_key, row["key"], value=value)
        return self._rewrite(task_id)

    def _check_own_text(self, outputs: dict[str, Path]) -> None:
        self.assertEqual(sorted(outputs), sorted(FILES))
        for folder, (_name, _text, own) in FILES.items():
            text = str(_parts(outputs[folder]))
            self.assertEqual([word for _n, _t, word in FILES.values() if word in text], [own], folder)

    def test_same_names_in_different_folders_keep_their_own_text(self) -> None:
        for mode in ("task_folder", "source_folder"):
            self._output_mode(mode)
            for surface, suffix in SUFFIXES.items():
                with self.subTest(mode=mode, surface=surface):
                    root = self.root / mode / suffix[1:]
                    edited = f"Railing {mode} {suffix[1:]}"
                    for folder, (name, text, _word) in FILES.items():
                        _make(root / folder / f"{name}{suffix}", text)
                    task_id = self._run(surface, root)["task_id"]
                    self._check_own_text(_outputs(root, suffix))  # 第一次翻译就没有丢文件
                    state = self._edit_and_rewrite(task_id, edited)
                    self.assertTrue(state.get("ok") or all(item["ok"] for item in state["results"]), state)
                    outputs = _outputs(root, suffix)
                    self._check_own_text(outputs)
                    self.assertIn(edited, str(_parts(outputs["s1"])))

    def test_second_translation_of_the_same_file(self) -> None:
        for mode in ("task_folder", "source_folder"):
            self._output_mode(mode)
            for surface, suffix in SUFFIXES.items():
                if surface == "cad":
                    continue  # 图纸逐张写回，不走这里
                with self.subTest(mode=mode, surface=surface):
                    path = self.root / mode / f"b{suffix}"
                    edited = f"Second {mode} {suffix[1:]}"
                    _make(path, FIRST)
                    first = self._output(self._run(surface, path)["task_id"])
                    before = first.read_bytes()
                    task_id = self._run(surface, path)["task_id"]
                    second = self._output(task_id)
                    self.assertNotEqual(first, second)
                    state = self._edit_and_rewrite(task_id, edited)
                    self.assertTrue(state.get("ok"), state)
                    self.assertIn(edited, str(_parts(second)))
                    self.assertEqual(first.read_bytes(), before, "另一次翻译的成品不能动")
                    # 任务详情里仍指向这份成品
                    files = self.client.app.state.task_manager.task_status(task_id)["result"]["files"]
                    self.assertEqual([item.get("output_path") or item.get("output") for item in files], [str(second)])

    def _output(self, task_id: str) -> Path:
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        return Path(ledger["files"][0]["output_path"])

    def test_old_records_that_share_one_output_are_refused(self) -> None:
        # 旧版的 PPT、文本、字幕任务：同名文件都记成了第一份的成品
        root = self.root / "old"
        for folder, (name, text, _word) in FILES.items():
            _make(root / folder / f"{name}.txt", text)
        task_id = self._run("ext:text", root)["task_id"]
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        ledger["files"][1]["output_path"] = ledger["files"][0]["output_path"]
        store.update_ledger(task_id, ledger)
        before = {folder: path.read_bytes() for folder, path in _outputs(root, ".txt").items()}
        state = self._edit_and_rewrite(task_id, "Railing old")
        self.assertFalse(state.get("ok"), state)
        self.assertIn("同名文件", state["message"])
        self.assertEqual({folder: path.read_bytes() for folder, path in _outputs(root, ".txt").items()}, before)

    def test_a_file_without_an_output_is_refused_by_name(self) -> None:
        with self.assertRaisesRegex(RewriteError, "b.txt.*没有生成译文文件"):
            check_files({"files": [{"name": "b.txt", "path": "s2/b.txt", "output_path": ""}]})
