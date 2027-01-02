"""完整重置：任务过程文件夹一起清；数据目录里只剩名单上写明理由的；以后新加写入位置漏了会在这里失败。"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from fnmatch import fnmatch
from pathlib import Path
from unittest.mock import patch

import psutil
from fastapi.testclient import TestClient

from api.app import _finish_interrupted_work, create_app
from api.task_manager import TranslationTaskManager
from core import maintenance, process_artifacts, process_cleanup
from core.process_artifacts import ProcessArtifacts
from core.review_edit import cleanup
from tests.app_data_isolation import IsolatedAppDataTestCase

ROOT = Path(__file__).resolve().parents[1]

#: 代码里往数据目录下拼的每一个位置。多了或少了都要先对一遍 ``_reset_paths`` 和 ``KEPT_AFTER_RESET``，再改这里。
LOCATIONS = {
    "api/cad_plugin.py": {"'plugins'"},
    "config.py": {"'app.log'", "'backups'", "'keys.json'", "'settings.json'", "'tm.db'"},
    "core/adapter_install.py": {"'plugins'"},
    "core/adapter_registry.py": {"'cache'"},
    "core/diagnostics.py": {"'diagnostics'"},
    "core/engine_client.py": {"RUN_DIR_NAME"},
    "core/engine_file.py": {"RUN_DIR_NAME"},
    "core/feedback.py": {"'feedback_contact.json'"},
    "core/formats/cad/oda_component_install.py": {"'plugins'"},
    "core/formats/pdf/babeldoc_component_install.py": {"'plugins'"},
    "core/formats/pdf/ocr_component_install.py": {"'plugins'"},
    "core/formats/pdf/ocr_engine.py": {"'plugins'"},
    "core/formats/pdf/pdf2docx_plugin.py": {"'plugins'"},
    "core/formats/pdf/pdf_component_install.py": {"'plugins'"},
    "core/formats/pdf/ppocr_component_install.py": {"'plugins'"},
    "core/maintenance.py": {"'api_health_state.json'", "'legacy_support'", "'migration.json'"},
    "core/parse_cache.py": {"'cache'"},
    "core/process_artifacts.py": {"'logs'"},
    "core/review_edit/store.py": {"'review-edits'"},
    "core/review_quiz.py": {"FILE_NAME"},
    "core/source_side_content.py": {"'logs'"},  # 只在任务过程文件夹里，随它一起清
    "core/subscription_auth_store.py": {"SUBSCRIPTION_AUTH_DIRNAME"},
    "core/subscription_component.py": {"'plugins'"},
    "core/task_history.py": {"'task_history.json'"},
    "core/task_logger.py": {"'app.log'"},
    "core/user_rules/store.py": {"FILE_NAME", "STATS_FILE_NAME"},
    "settings.py": {"'recovery.json'"},
}

#: 在一个干净的进程里把每个位置都写上东西，走真正的重置接口，再列出还剩什么。
_SCRIPT = '''
import json, sys
from pathlib import Path
import config, settings
from fastapi.testclient import TestClient
from api.app import create_app
from core import diagnostics, feedback, install_failures, parse_cache, review_quiz, task_logger, tm_manager
from core.process_artifacts import ProcessArtifacts
from core.review_edit import history, store
from core.task_history import TaskHistoryStore
from core.user_rules import store as rules

base = Path(config.APP_DATA_DIR)
with TestClient(create_app()) as client:
    settings.save_settings(settings.AppSettings())
    settings.save_key("openai", "sk-placeholder")
    tm_manager.init_db()
    TaskHistoryStore().upsert({"task_id": "a" * 32, "state": "done", "terminal": True})
    task_logger.app_event_logger("test").info("x")
    history.append([{"source": "a", "model": "b", "edited": "c"}], surface="word", target_lang="en")
    artifacts = ProcessArtifacts.create("cad", base.parent / "out")
    (artifacts.work_dir / "cad-review-edits.json").write_text("{}", encoding="utf-8")
    (artifacts.work_dir / ".cad-checkpoint.json").write_text("{}", encoding="utf-8")
    artifacts.finish("cancelled")
    previous = store.task_dir("a" * 32) / "previous" / ("b" * 16 + ".docx")
    for path in (
        store.task_dir("a" * 32) / "ledger.json", previous, feedback.saved_contact_path(), review_quiz._path(),
        rules.path(), rules.stats_path(), install_failures.failures_path(), config.BACKUPS_DIR / "keys" / "keys.json",
        parse_cache.default_parse_cache_root() / "blob", base / "cache" / "extensions-index.json",
        base / "plugins" / "ocr-component" / "x", base / "run" / "engine.json",
        base / "run" / "cli-engine.log", base / "legacy_support" / "app.log", base / "migration.json",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    written = [p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()]
    response = client.post("/api/maintenance/reset-full", json={"confirmation": True, "phrase": "RESET"})
    left = [p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()]
    print(json.dumps({"status": response.status_code, "body": response.json(), "written": written, "left": left}))
'''


def _locations(source: str) -> set[str]:
    """``数据目录 / 这一段``：第一段是什么。数据目录先存进变量的也认。"""
    tree = ast.parse(source)
    names = {"APP_DATA_DIR", "get_app_data_dir", "_app_data_dir", "_app_data_dir_provider"}

    def mentions(node: ast.AST) -> bool:
        return any(
            (isinstance(item, ast.Name) and item.id in names) or (isinstance(item, ast.Attribute) and item.attr in names)
            for item in ast.walk(node)
        )

    def joins(node: ast.AST) -> bool:
        return any(isinstance(item, ast.BinOp) and isinstance(item.op, ast.Div) for item in ast.walk(node))

    for _ in range(2):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and mentions(node.value) and not joins(node.value):
                names |= {target.id for target in node.targets if isinstance(target, ast.Name)}
    return {
        ast.unparse(node.right) for node in ast.walk(tree)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and not joins(node.left) and mentions(node.left)
    }


def _sources() -> Iterator[Path]:
    yield from (ROOT / "config.py", ROOT / "settings.py")
    for folder in ("api", "core", "cli", "engines"):
        yield from (ROOT / folder).rglob("*.py")


class FullResetLeftoversTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        patcher = patch.object(process_artifacts, "APP_DATA_DIR", self.app_data_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, status: str = "cancelled") -> Path:
        artifacts = ProcessArtifacts.create("cad", self.app_data_dir.parent / "out")
        for name in ("cad-review-edits.json", ".cad-checkpoint.json", "files/a.dxf"):
            path = artifacts.work_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("译文", encoding="utf-8")
        if status != "active":
            artifacts.finish(status)
        return artifacts.work_dir

    def test_only_the_listed_leftovers_stay(self) -> None:
        base = self.app_data_dir / "fresh"
        result = subprocess.run(
            [sys.executable, "-c", _SCRIPT], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120,
            env={**os.environ, "TRANSLATOR_APP_DATA_DIR": str(base), "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        report = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual((report["status"], report["body"].get("left_count", 0)), (200, 0), report["body"])
        for name in ("settings.json", "keys.json", "app.log", "review_quiz.json", "task_history.json"):
            self.assertIn(name, report["written"])
        left = [name for name in report["left"] if not any(fnmatch(name, kept) for kept in maintenance.KEPT_AFTER_RESET)]
        self.assertEqual(left, [], "重置后还留着；加进 maintenance._reset_paths，或写进 KEPT_AFTER_RESET 并说明理由")
        self.assertIn("user_rules.json", report["left"])

    def test_every_place_we_write_in_the_data_folder_is_accounted_for(self) -> None:
        found = {path.relative_to(ROOT).as_posix(): _locations(path.read_text(encoding="utf-8")) for path in _sources()}
        self.assertEqual({name: places for name, places in found.items() if places}, LOCATIONS)

    def test_task_folders_go_and_what_the_user_put_there_stays(self) -> None:
        runs = [self._run(status) for status in ("cancelled", "succeeded", "needs_review", "active")]
        (runs[0] / process_artifacts.METADATA_FILENAME).write_text("{", encoding="utf-8")  # 坏了也认得出是软件建的
        root = runs[0].parent
        mine = root / "我的备份" / "a.dxf"
        mine.parent.mkdir()
        mine.write_text("user", encoding="utf-8")
        outside = self.app_data_dir.parent / "outside"
        outside.mkdir()
        (outside / "a.dxf").write_text("user", encoding="utf-8")
        try:
            (runs[1] / "link").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks need a privilege here")

        self.assertEqual(process_cleanup.remove_all(), 0)

        self.assertTrue(mine.exists() and (outside / "a.dxf").exists())
        self.assertEqual([path.exists() for path in runs], [False, True, False, False])
        self.assertEqual([path.name for path in runs[1].iterdir()], ["link"])

    def test_files_in_use_are_counted_and_go_at_the_next_start(self) -> None:
        busy, other = self._run(), self._run()
        unlink = cleanup._unlink
        with patch.object(cleanup, "_unlink", lambda path, **kw: path != busy / "files" / "a.dxf" and unlink(path, **kw)):
            self.assertEqual(process_cleanup.remove_all(), 1)
        self.assertEqual((busy.exists(), other.exists()), (True, False))
        self.assertEqual(process_artifacts.find_process_dirs(self.app_data_dir.parent / "out"), [])  # 删了一半的不能续译
        newer = self._run()

        _finish_interrupted_work(TranslationTaskManager())

        self.assertEqual((busy.exists(), newer.exists()), (False, True))

    def _another_engine(self) -> Path:
        """命令行、MCP 自己启动的另一个引擎，正在翻译一批图纸。"""
        code = (
            "import sys; from pathlib import Path; from core.process_artifacts import ProcessArtifacts\n"
            "print(ProcessArtifacts.create('cad', Path('out')).work_dir, flush=True); sys.stdin.read()"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", code], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            env={**os.environ, "TRANSLATOR_APP_DATA_DIR": str(self.app_data_dir), "PYTHONIOENCODING": "utf-8"},
        )

        def stop() -> None:
            if process.returncode is None:
                process.communicate(timeout=30)

        self.addCleanup(stop)
        self.stop_engine = stop
        assert process.stdout is not None
        return self.app_data_dir.resolve() / Path(process.stdout.readline().strip()).relative_to(self.app_data_dir.resolve())

    def test_what_another_engine_is_translating_is_not_touched(self) -> None:
        theirs, ours = self._another_engine(), self._run("active")
        client = TestClient(create_app(task_manager=TranslationTaskManager()))

        response = client.post("/api/maintenance/reset-full", json={"confirmation": True, "phrase": "RESET"})

        self.assertEqual((response.status_code, "正在翻译" in response.text), (409, True), response.text)
        self.assertTrue(ours.exists())  # 挡住时什么都不删
        for method, path, body in (
            ("DELETE", "/api/tasks/history", None),
            ("POST", "/api/maintenance/clear", {"category": "task_history"}),
            ("POST", "/api/maintenance/clear", {"category": "review_data", "confirmation": True}),
        ):
            with self.subTest(path=path, body=body):
                refused = client.request(method, path, json=body)
                self.assertEqual((refused.status_code, "再清理" in refused.text), (409, True), refused.text)
        # 挡完才开始的：跳过，算没删掉，也不放标记。
        self.assertEqual(process_cleanup.remove_all(), 1)
        self.assertEqual((ours.exists(), sorted(path.name for path in theirs.iterdir())), (False, [process_artifacts.METADATA_FILENAME]))
        self.stop_engine()
        self.assertEqual(client.delete("/api/tasks/history").status_code, 200)
        self.assertFalse(process_cleanup.used_by_another_engine())
        self.assertEqual((process_cleanup.remove_all(), theirs.exists()), (0, False))

    def test_a_clock_change_does_not_hide_a_running_task_and_a_reused_number_does_not_block(self) -> None:
        self._another_engine()
        real = psutil.Process.create_time
        for shift, in_use in ((3, True), (-3600, True), (3600, False)):
            with patch.object(psutil.Process, "create_time", lambda process, shift=shift: real(process) + shift):
                self.assertEqual(process_cleanup.used_by_another_engine(), in_use, shift)

    def test_a_folder_that_leads_outside_is_left_and_the_rest_goes(self) -> None:
        outside, last = self.app_data_dir.parent / "outside", self.app_data_dir / "z.json"
        outside.mkdir()
        (outside / "a").write_text("user", encoding="utf-8")
        last.write_text("x", encoding="utf-8")
        try:
            (self.app_data_dir / "backups").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks need a privilege here")
        with (
            patch.object(maintenance, "APP_DATA_DIR", self.app_data_dir),
            patch.object(maintenance, "_reset_paths", return_value=[self.app_data_dir / "backups", last]),
        ):
            self.assertEqual(maintenance.reset_all_local_data().left_count, 1)
        self.assertEqual(((outside / "a").exists(), last.exists()), (True, False))

    def test_killed_halfway_is_finished_at_the_next_start(self) -> None:
        runs = [self._run(), self._run()]
        with patch.object(process_cleanup, "_remove_run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            process_cleanup.remove_all()
        process_cleanup.finish()
        self.assertEqual([path.exists() for path in runs], [False, False])

    def test_one_file_in_use_does_not_stop_the_rest(self) -> None:
        busy, folder, last = self.app_data_dir / "app.log", self.app_data_dir / "diagnostics", self.app_data_dir / "z.json"
        folder.mkdir()
        for path in (busy, folder / "busy", folder / "free", last):
            path.write_text("x", encoding="utf-8")
        refuse, real_unlink, real_os_unlink = {busy.name, "busy"}, Path.unlink, os.unlink

        def path_unlink(path: Path, *args, **kw):
            if path.name in refuse:
                raise PermissionError(13, "in use")
            return real_unlink(path, *args, **kw)

        def os_unlink(path, *args, **kw):
            if os.path.basename(path) in refuse:
                raise PermissionError(13, "in use")
            return real_os_unlink(path, *args, **kw)

        with (
            patch.object(maintenance, "APP_DATA_DIR", self.app_data_dir),
            patch.object(maintenance, "_reset_paths", return_value=[busy, folder, last]),
            patch.object(Path, "unlink", path_unlink), patch.object(os, "unlink", os_unlink),
        ):
            result = maintenance.reset_all_local_data().as_dict()
        self.assertEqual(result["left_count"], 2)
        self.assertEqual((busy.exists(), (folder / "busy").exists(), (folder / "free").exists(), last.exists()), (True, True, False, False))
