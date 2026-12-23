"""「复核译文」写回：重新生成的文件按原文件认，不按成品名认。

- 不同子文件夹里的同名文件，各写各的，不把一个文件的译文写进另一个；
- 输出放在源文件夹、同一份文件翻第二次（成品名带 ``_2``），照样写得回去。
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from openpyxl import Workbook

from core.file_progress import file_progress_id
from core.review_edit import store
from core.review_edit.rewrite import RewriteError, _check_guesses, check_files, own_outputs
from settings import load_settings, save_settings
from tests.test_cad_new_features import _drawing, _text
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
        path.write_text(_drawing(*_text("20", "栏杆"), *_text("21", text, y=40)), encoding="utf-8")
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
        for folder, (_n, _t, own) in FILES.items():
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

    def _folder(self, name: str, suffix: str) -> Path:
        root = self.root / name
        for folder, (stem, text, _word) in FILES.items():
            _make(root / folder / f"{stem}{suffix}", text)
        return root

    def test_old_records_that_share_one_output_find_their_own_again(self) -> None:
        # 旧版的 PPT、文本、字幕任务：同名文件都记成了第一份的成品，任务结果里各自的还在
        for surface in ("ext:pptx", "ext:text", "ext:subtitle"):
            with self.subTest(surface=surface):
                suffix = SUFFIXES[surface]
                root = self._folder(f"old{suffix}", suffix)
                task_id = self._run(surface, root)["task_id"]
                ledger = store.load_ledger(task_id)
                assert ledger is not None
                right = [entry["output_path"] for entry in ledger["files"]]
                ledger["files"][1]["output_path"] = right[0]
                store.update_ledger(task_id, ledger)
                row = next(row for row in ledger["files"][1]["rows"] if row["key"] == "栏杆")
                self._edit(task_id, ledger["files"][1]["key"], row["key"], value=f"Second {suffix}")
                state = self._rewrite(task_id)
                self.assertTrue(state.get("ok"), state)
                self._check_own_text(_outputs(root, suffix))
                self.assertEqual([f"Second {suffix}" in str(_parts(Path(path))) for path in right], [False, True, False])

    def test_unclear_old_records_are_refused(self) -> None:
        files = [{"path": f"/x/{folder}/a.txt", "output_path": "/o/a.txt"} for folder in ("s1", "s2")]
        ids = [file_progress_id(entry["path"]) for entry in files]
        for listed in (
            [],  # 没有任务结果
            [{"file_id": ids[0], "output_path": "/o/1"}, {"output_path": "/o/2"}],  # 缺一个编号
            [{"file_id": ids[0], "output_path": "/o/1"}] * 2 + [{"file_id": ids[1], "output_path": "/o/2"}],  # 编号重复
            [{"file_id": item, "output_path": "/o/1"} for item in ids],  # 结果里也指向同一份
        ):
            with self.subTest(listed=listed), self.assertRaisesRegex(RewriteError, "同名文件"):
                check_files(own_outputs({"files": files}, {"files": listed}))

    def test_a_file_without_an_output_is_skipped(self) -> None:
        for surface in ("word", "ext:text"):
            with self.subTest(surface=surface):
                suffix = SUFFIXES[surface]
                root = self._folder(f"missing{suffix}", suffix)
                task_id = self._run(surface, root)["task_id"]
                ledger = store.load_ledger(task_id)
                assert ledger is not None
                lost = Path(ledger["files"][1]["output_path"])
                lost.unlink()
                ledger["files"][1]["output_path"] = ""
                store.update_ledger(task_id, ledger)
                own_row = next(row for row in ledger["files"][1]["rows"] if row["key"] == FILES["s2"][1])
                self._edit(task_id, ledger["files"][1]["key"], own_row["key"], value="Nowhere to go")
                state = self._rewrite(task_id)
                self.assertFalse(state.get("ok"), state)
                self.assertIn("没有地方写", state["message"])
                self.assertEqual(self.client.delete(f"/api/tasks/{task_id}/review-edit/edits").status_code, 200)

                state = self._edit_and_rewrite(task_id, f"Others {suffix}")
                self.assertTrue(state.get("ok"), state)
                self.assertEqual(state["skipped_files"], [f"a{suffix}"])
                self.assertFalse(lost.exists())
                self.assertIn(f"Others {suffix}", str(_parts(Path(ledger["files"][0]["output_path"]))))
                files = self.client.app.state.task_manager.task_status(task_id)["result"]["files"]
                self.assertEqual(sum(bool(item.get("output_path") or item.get("output")) for item in files), 2)


def test_a_moved_output_is_named_as_the_reason(tmp_path: Path) -> None:
    # 旧任务要和成品核对页眉、编号：成品不在了，不能说成「对不上」
    plan = SimpleNamespace(checks={"s/a.docx": [lambda _staged, output: output.is_file()]})
    ledger = {"files": [{"path": "s/a.docx"}]}
    with pytest.raises(RewriteError, match="找不到译文文件「a_英文.docx」"):
        _check_guesses(ledger, plan, [(tmp_path / "new.docx", tmp_path / "a_英文.docx")], lambda: pytest.fail("不该再重放"))
