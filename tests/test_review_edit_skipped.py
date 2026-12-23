"""「复核译文」：翻译时没有生成成品的文件跳过，其余照常更新；跳过的文件在任务详情里保持原样。"""

from __future__ import annotations

from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.file_progress import file_progress_id
from core.review_edit import skipped, store
from core.review_edit.rewrite import RewriteError, _check_guesses
from core.translation_core import pipeline
from tests.test_review_edit import OVERRIDE, ReviewEditHarness, _parts
from tests.test_review_edit_same_names import _make

SUFFIXES = {"word": ".docx", "excel": ".xlsx", "ext:text": ".txt", "ext:subtitle": ".srt", "ext:pptx": ".pptx"}
OWN = "只在这一份里的说明"


def _fails(name: str, function, error: Exception):
    """参数里有 ``name`` 这个文件（文件名开头或完整路径）时出错，和磁盘满、额度用完一样。"""

    def call(*args, **kwargs):
        for value in (*args, *kwargs.values()):
            path = str(getattr(value, "path", value))[:300]
            if path == name or Path(path).name.startswith(name):
                raise error
        return function(*args, **kwargs)

    return call


class SkippedFileTests(ReviewEditHarness):
    def _translate(self, surface: str, failure: str) -> str:
        """a、c 翻好，b 没有成品：``write`` 是写文件失败，``translate`` 是翻译这一步就失败。"""
        root = self.root / f"{failure}{SUFFIXES[surface]}"
        for name in "abc":
            _make(root / f"{name}{SUFFIXES[surface]}", OWN if name == "b" else f"{name} 文件的说明")
        if failure == "translate":
            error, targets = pipeline.NothingTranslatedError("额度用完"), ["core.translation_core.pipeline.CoreFlow._translate_file"]
        else:
            error = OSError("disk full")
            targets = [
                "core.word_task_runner._publish_word_file", "core.bilingual_writer.write_bilingual_file",
                "core.translation_core.pipeline.write_translation_metadata",
            ]
        with self._broken(targets, error):
            return self._run(surface, root)["task_id"]

    def _broken(self, targets: list[str], error: Exception, name: str = "b"):
        stack = ExitStack()
        for target in targets:
            owner_path, function = target.rsplit(".", 1)
            module, _, inner = owner_path.partition(".CoreFlow")
            owner = import_module(module)
            owner = owner.CoreFlow if target != f"{module}.{function}" else owner
            original = getattr(owner, function)

            def replacement(*args, _call=_fails(name, original, error), **kwargs):
                return _call(*args, **kwargs)

            stack.enter_context(patch.object(owner, function, replacement))
        return stack

    def _result(self, task_id: str) -> dict:
        return self.client.app.state.task_manager.task_status(task_id)["result"]

    def _check(self, surface: str, failure: str) -> None:
        task_id = self._translate(surface, failure)
        before = self._result(task_id)
        lost = before["files"][1]
        self.assertFalse(lost.get("output_path") or lost.get("output"), lost)
        self.assertTrue(lost["error"])
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        outputs = [Path(entry["output_path"]) for entry in ledger["files"] if entry["output_path"]]
        self.assertEqual(len(outputs), 2)
        delivered = sorted(outputs[0].parent.iterdir())
        for value in ("Railing one", "Railing two"):  # 更新两次：第一次不能留下会挡住第二次的东西
            self._edit(task_id, ledger["files"][0]["key"], "栏杆", value=value)
            state = self._rewrite(task_id)
            self.assertTrue(state.get("ok"), state)
            self.assertEqual(state["skipped_files"], [f"b{SUFFIXES[surface]}"])
            self.assertIn(value, str(_parts(outputs[0])))
            after = self._result(task_id)
            for key in ("files", "file_results"):
                self.assertEqual(after[key][1], before[key][1], "没生成的文件要保持原样，包括失败原因")
                self.assertEqual(len(after[key]), 3)
            self.assertEqual([item for item in after["review"].get("items", []) if item["file"].startswith("b.")], [])
            for name in ("succeeded_file_count", "failed_file_count"):
                self.assertEqual((after.get("kpi") or {}).get(name), (before.get("kpi") or {}).get(name))
        self.assertEqual(sorted(outputs[0].parent.iterdir()), delivered)

    def test_a_file_that_could_not_be_written_is_skipped(self) -> None:
        for surface in SUFFIXES:
            with self.subTest(surface=surface):
                self._check(surface, "write")

    def test_a_file_that_failed_to_translate_is_skipped(self) -> None:
        # 不进译文记录，只在翻译时的文件清单里
        for surface in ("ext:text", "ext:subtitle", "ext:pptx"):
            with self.subTest(surface=surface):
                self._check(surface, "translate")

    def test_an_edit_that_only_fits_the_skipped_file_is_refused(self) -> None:
        for surface in ("word", "ext:text"):
            with self.subTest(surface=surface):
                task_id = self._translate(surface, "write")
                file_key, row = self._row(self._page(task_id), OWN)
                self._edit(task_id, file_key, row["key"], value="Nowhere to go")
                state = self._rewrite(task_id)
                self.assertFalse(state.get("ok"), state)
                self.assertIn("没有地方写", state["message"])

    def test_no_problem_in_the_skipped_file_does_not_block_the_rest(self) -> None:
        for surface in ("word", "ext:text"):
            with self.subTest(surface=surface):
                task_id = self._translate(surface, "write")
                skipped_key, row = self._row(self._page(task_id), OWN)
                self._edit(task_id, skipped_key, row["key"], confirm=True)
                ledger = store.load_ledger(task_id)
                assert ledger is not None
                self._edit(task_id, ledger["files"][0]["key"], "栏杆", value="Railing one")
                state = self._rewrite(task_id)
                self.assertTrue(state.get("ok"), state)
                self.assertIn("Railing one", str(_parts(Path(ledger["files"][0]["output_path"]))))

    def test_same_names_outside_the_root_keep_their_own_review_items(self) -> None:
        # 根目录里外各有一个 a，外面的叫「o/a」；有一份没翻出来时，复核清单不能认错，也不能多出条目
        for surface in ("ext:text", "ext:subtitle", "ext:pptx", "excel"):
            for lost in ("inside", "outside"):
                for folder in ("r", "r/x"):  # 里面的在子文件夹时，外面的就叫「a」
                    with self.subTest(surface=surface, lost=lost, folder=folder):
                        self._check_outside(surface, lost, folder)

    def _check_outside(self, surface: str, lost: str, folder: str) -> None:
        base = self.root.resolve() / f"outside-{lost}-{Path(folder).name}{SUFFIXES[surface]}"  # Windows 的临时目录可能是短路径（RUNNER~1）
        files = {"inside": base / folder / f"a{SUFFIXES[surface]}", "outside": base / "o" / f"a{SUFFIXES[surface]}"}
        for name, path in files.items():
            _make(path, f"{name} 没翻出来的说明")
        OVERRIDE.update({f"{name} 没翻出来的说明": f"{name} 没翻出来的说明" for name in files})  # 列进复核清单
        if surface == "excel":
            error, target = OSError("disk full"), "core.bilingual_writer.write_bilingual_file"
        else:
            error = pipeline.NothingTranslatedError("额度用完")
            target = "core.translation_core.pipeline.CoreFlow._translate_file"
        post = self.client.post

        def with_both(url: str, json: dict):
            return post(url, json={**json, "selected_paths": [str(path) for path in files.values()]})

        with self._broken([target], error, str(files[lost])), patch.object(self.client, "post", with_both):
            task_id = self._run(surface, base / "r")["task_id"]
        ledger = store.load_ledger(task_id)
        assert ledger is not None
        kept = [entry for entry in ledger["files"] if entry["output_path"]]
        self.assertEqual([Path(entry["path"]) for entry in kept], [path for name, path in files.items() if name != lost])

        def named(result: dict) -> list[str]:
            return sorted(item["file"] for item in result["review"]["items"])

        def listed(result: dict) -> list[tuple]:
            keys = ("file_id", "name", "output_path", "output", "error")
            return [tuple(item.get(key) for key in keys) for name in ("files", "file_results") for item in result[name]]

        before = self._result(task_id)
        self.assertTrue(named(before))
        for value in ("Railing one", "Railing two"):
            self._edit(task_id, kept[0]["key"], "栏杆", value=value)
            state = self._rewrite(task_id)
            self.assertTrue(state.get("ok"), state)
            self.assertIn(value, str(_parts(Path(kept[0]["output_path"]))))
            self.assertEqual(named(self._result(task_id)), named(before))
            self.assertEqual(listed(self._result(task_id)), listed(before))


def _replay(flow: str, *paths: str) -> dict:
    return {"flow": flow, "request": {"source_root": "/x"}, "files": [SimpleNamespace(path=path) for path in paths]}


def test_a_record_already_marked_as_written_is_corrected() -> None:
    # v11.4.2 更新过一次的任务：翻译失败的那份被写成已生成，指向不存在的文件
    lost = file_progress_id("/x/b.txt")
    old = {"files": [{"name": "a.txt"}, {"name": "b.txt", "file_id": lost, "output_path": "/x/b_英文.txt", "success": True, "status": "needs_review"}]}
    fixed = skipped.restore({"files": [{"name": "a.txt", "source_path": "/x/a.txt"}]}, old, _replay("file", "/x/a.txt", "/x/b.txt"), [Path("/x/b.txt")])
    assert [(item["name"], item.get("status"), item.get("output_path")) for item in fixed["files"]] == [
        ("a.txt", None, None), ("b.txt", "failed", ""),
    ]


def test_review_items_of_a_skipped_file_go_back_to_the_original() -> None:
    # 重放时跳过的文件也生成了一遍；同名文件按子文件夹认，不能拿错
    def item(file: str, text: str) -> dict:
        return {"file": file, "problem": text, "severity": "warning"}

    first, second = (str(Path(f"{name}/a.docx")) for name in ("s1", "s2"))  # Windows 上是反斜杠，和真实记录一样
    paths = [str(Path("/x") / name) for name in (first, second)]
    ids = [file_progress_id(path) for path in paths]
    new = {
        "files": [{"source_path": paths[0], "status": "succeeded"}, {"source_path": paths[1], "status": "succeeded"}],
        "issues": [item(first, "new"), item(second, "new")],
        "review": {"items": [item(first, "new"), item(second, "new")], "total_count": 2, "counts": {"warning": 2}},
        "kpi": {"succeeded_file_count": 2, "failed_file_count": 0, "review_text_count": 2},
    }
    old = {
        "files": [{"file_id": ids[0], "status": "succeeded"}, {"file_id": ids[1], "status": "failed", "error": "磁盘满"}],
        "issues": [item(first, "old"), item(second, "old")], "review": {"items": []},
    }
    out = skipped.restore(new, old, _replay("task", *paths), [Path(paths[1])])
    assert [entry["status"] for entry in out["files"]] == ["succeeded", "failed"]
    assert out["files"][1]["error"] == "磁盘满"
    assert [(entry["file"], entry["problem"]) for entry in out["issues"]] == [(first, "new"), (second, "old")]
    assert out["review"] == {"items": [item(first, "new")], "total_count": 1, "counts": {"warning": 1}}
    assert out["kpi"] == {"succeeded_file_count": 1, "failed_file_count": 1, "review_text_count": 1}


def test_a_moved_output_is_named_as_the_reason(tmp_path: Path) -> None:
    # 旧任务要和成品核对页眉、编号：成品不在了，不能说成「对不上」
    plan = SimpleNamespace(checks={"s/a.docx": [lambda _staged, output: output.is_file()]})
    ledger = {"files": [{"path": "s/a.docx"}]}
    with pytest.raises(RewriteError, match="找不到译文文件「a_英文.docx」"):
        _check_guesses(ledger, plan, [(tmp_path / "new.docx", tmp_path / "a_英文.docx")], lambda: pytest.fail("不该再重放"))
