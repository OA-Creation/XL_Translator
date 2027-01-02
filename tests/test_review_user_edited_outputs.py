"""「按修改更新译文」替换成品之前，用户在 Word、Excel、CAD 等里改过的那份先在旁边原样留一份。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

import api.task_manager as task_manager
from core import output_guard
from core.excel_sheet_naming import rename_worksheets
from core.output_guard import DeliveredOutputs
from core.output_metadata import is_translation_output
from core.review_edit import store
from tests.test_review_edit import ReviewEditHarness
from tests.test_review_edit_same_names import _make

SUFFIXES = {
    "word": ".docx", "excel": ".xlsx", "ext:pptx": ".pptx", "ext:text": ".txt", "ext:subtitle": ".srt", "cad": ".dxf",
}


class UserEditedOutputTests(ReviewEditHarness):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.root.resolve()  # 临时目录可能是短路径或链接；软件记录的是解析过的路径
        # macOS 和 Windows（Python 3.11）的 copy2 不带文件标记，这里照样模拟。
        copies = patch("shutil._copyxattr", lambda *_args, **_kwargs: None)
        copies.start()
        self.addCleanup(copies.stop)

    def _start(self, surface: str, folder: str) -> tuple[str, Path, Path]:
        source = self.root / folder / f"a{SUFFIXES[surface]}"
        _make(source, "施工说明文字")
        task_id = self._run(surface, source)["task_id"]
        [output] = [path for path in source.parent.glob(f"*{source.suffix}") if path != source]  # PPT 旁边还有一份清单
        output_guard._recent.clear()  # 重开软件：只剩存下的记录
        return task_id, source, output

    def _state(self, task_id: str, value: str) -> dict:
        file_key, row = self._row(self._page(task_id), "栏杆")
        self._edit(task_id, file_key, row["key"], value=value)
        return self._rewrite(task_id)

    def _update(self, task_id: str, value: str) -> dict:
        state = self._state(task_id, value)
        self.assertTrue(state.get("ok") or all(item["ok"] for item in state.get("results") or [{"ok": False}]), state)
        return state

    def _others(self, source: Path, output: Path) -> list[Path]:
        return sorted(path for path in source.parent.glob(f"*{output.suffix}") if path not in (source, output))

    def _hand_edit(self, output: Path, note: bytes = b"1") -> bytes:
        """换掉整个文件，和 Office 保存时一样：标记也没了。"""
        changed = output.read_bytes() + b"\n999\nuser change " + note + b"\n"
        output.unlink()
        output.write_bytes(changed)
        return changed

    def test_every_hand_edit_is_kept_through_later_updates(self) -> None:
        for surface in SUFFIXES:
            with self.subTest(surface=surface):
                task_id, source, output = self._start(surface, surface.replace(":", "-"))
                first = self._hand_edit(output)
                updates = [self._update(task_id, "Railing one"), self._update(task_id, "Railing two")]
                [copy] = self._others(source, output)
                self.assertEqual(copy.read_bytes(), first)
                self.assertIn("_更新前_", copy.name)
                if surface == "cad":
                    self.assertEqual([update["results"][0]["kept_copy"] for update in updates], [True, False])
                second = self._hand_edit(output, b"2")
                self._update(task_id, "Railing three")
                self.assertEqual({path.read_bytes() for path in self._others(source, output)}, {first, second})
                if surface != "cad":
                    logs = self.client.get(f"/api/tasks/{task_id}").json()["logs"]
                    self.assertTrue(any(copy.name in line["message"] for line in logs))
                self.assertTrue(is_translation_output(copy), "备份不能在下次扫描时被当成原文")
                self.assertTrue(is_translation_output(output))

    def test_a_copy_kept_by_an_older_version_is_still_known(self) -> None:
        for surface in ("word", "cad"):
            with self.subTest(surface=surface):
                task_id, source, output = self._start(surface, surface)
                changed = self._hand_edit(output)
                record = DeliveredOutputs(store.delivered_path(task_id))
                old_name = output.with_name(f"{output.stem}_重画前_20270101_100000{output.suffix}")
                with patch.object(output_guard, "_free_name", lambda _path: old_name):
                    record.keep(output)
                self._update(task_id, "Railing one")
                self.assertEqual(self._others(source, output), [old_name])
                self.assertEqual(old_name.read_bytes(), changed)

    def test_an_untouched_file_leaves_no_copy_and_keeps_its_marker(self) -> None:
        for surface in SUFFIXES:
            with self.subTest(surface=surface):
                task_id, source, output = self._start(surface, surface.replace(":", "-"))
                os.utime(output, (1, 1))  # 拷贝、换盘会改时间，内容没变
                self._update(task_id, "Railing one")
                self._update(task_id, "Railing two")
                self.assertEqual(self._others(source, output), [])
                self.assertTrue(is_translation_output(output))

    def test_a_task_without_a_record_counts_as_edited_once(self) -> None:
        for surface in ("word", "cad"):
            with self.subTest(surface=surface):
                task_id, source, output = self._start(surface, surface)
                store.delivered_path(task_id).unlink()
                before = output.read_bytes()
                self._update(task_id, "Railing one")
                self._update(task_id, "Railing two")
                [copy] = self._others(source, output)
                self.assertEqual(copy.read_bytes(), before)

    def test_an_edit_made_before_the_task_ends_is_noticed(self) -> None:
        changed = []

        def edit_first(task_id: str, result: dict) -> None:
            entry = (result.get("file_results") or result["files"])[0]
            changed.append(self._hand_edit(Path(entry.get("output_path") or entry["output"])))
            register(task_id, result)

        register = task_manager.register_outputs
        for surface in SUFFIXES:
            with self.subTest(surface=surface), patch.object(task_manager, "register_outputs", edit_first):
                task_id, source, output = self._start(surface, surface.replace(":", "-"))
                self._update(task_id, "Railing one")
                self.assertEqual([path.read_bytes() for path in self._others(source, output)], [changed[-1]])

    def test_a_file_moved_away_stays_untouched(self) -> None:
        for surface in ("word", "cad"):
            with self.subTest(surface=surface):
                task_id, source, output = self._start(surface, surface)
                changed = self._hand_edit(output)
                mine = self.root / f"mine{output.suffix}"
                shutil.move(output, mine)
                self._update(task_id, "Railing one")
                self.assertTrue(is_translation_output(output))
                self.assertEqual(mine.read_bytes(), changed)
                self.assertEqual(self._others(source, output), [])

    def test_nothing_is_replaced_when_no_copy_can_be_made(self) -> None:
        for surface in ("word", "cad"):
            with self.subTest(surface=surface):
                task_id, source, output = self._start(surface, surface)
                changed = self._hand_edit(output)
                with patch.object(DeliveredOutputs, "keep", side_effect=OSError(28, "no space")):
                    state = self._state(task_id, "Railing one")
                self.assertFalse(state.get("ok") or any(item["ok"] for item in state.get("results") or []), state)
                self.assertEqual(output.read_bytes(), changed)
                self.assertEqual(self._others(source, output), [])
                self._update(task_id, "Railing two")
                self.assertEqual([path.read_bytes() for path in self._others(source, output)], [changed])


@pytest.mark.parametrize("edited", [False, True])
def test_renaming_sheets_does_not_vouch_for_a_changed_file(tmp_path: Path, edited: bool) -> None:
    output = tmp_path / "a.xlsx"
    _make(output, "施工说明文字")
    output_guard.wrote(output)
    if edited:
        _make(output, "用户改的")
    rename_worksheets(output, output, {"Sheet": "Renamed"})
    record = tmp_path / "record" / "delivered-outputs.json"
    output_guard.register(record, [output])
    assert bool(DeliveredOutputs(record).digest(output)) is not edited

