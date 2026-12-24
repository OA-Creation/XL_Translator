"""Isolated Phase 8 contracts for maintenance, reset, diagnostics, and updates."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from contextlib import contextmanager

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core import diagnostics, maintenance, tm_manager
from core.update_checker import UpdateCheckResult


class _TaskManager:
    def __init__(self, active_count: int) -> None:
        self._active_count = active_count

    def active_task_count(self) -> int:
        return self._active_count

    @contextmanager
    def maintenance_window(self):
        yield self._active_count


class Phase8MaintenanceContractsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.app_data = self.root / "Translator"
        self.legacy_data = self.root / ".xl_translator"
        self.source = self.root / "source.xlsx"
        self.output = self.root / "translated.xlsx"
        self.legacy_data.mkdir()
        self.legacy_data.joinpath("settings.json").write_text("legacy", encoding="utf-8")
        self.source.write_text("source", encoding="utf-8")
        self.output.write_text("output", encoding="utf-8")

        settings_path = self.app_data / "settings.json"
        keys_path = self.app_data / "keys.json"
        log_path = self.app_data / "app.log"
        records_dir = self.app_data / "diagnostics" / "records"
        self._patchers = [
            patch.multiple(
                settings_module,
                APP_DATA_DIR=self.app_data,
                SETTINGS_PATH=settings_path,
                KEYS_PATH=keys_path,
                RECOVERY_PATH=self.app_data / "recovery.json",
                BACKUPS_DIR=self.app_data / "backups",
            ),
            patch.multiple(
                maintenance,
                APP_DATA_DIR=self.app_data,
                SETTINGS_PATH=settings_path,
                KEYS_PATH=keys_path,
                LOG_PATH=log_path,
                API_HEALTH_STATE_PATH=self.app_data / "api_health_state.json",
            ),
            patch.multiple(
                diagnostics,
                APP_DATA_DIR=self.app_data,
                DIAGNOSTICS_DIR=self.app_data / "diagnostics",
                DIAGNOSTIC_RECORDS_DIR=records_dir,
            ),
            patch.multiple(
                tm_manager,
                DB_PATH=self.app_data / "tm.db",
                BACKUPS_DIR=self.app_data / "backups",
            ),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reset_only_removes_current_owned_data_and_never_sources_outputs_or_legacy(self) -> None:
        self.app_data.mkdir()
        self.app_data.joinpath("settings.json").write_text("{}", encoding="utf-8")
        self.app_data.joinpath("keys.json").write_text('{"provider":"secret"}', encoding="utf-8")
        settings_module.RECOVERY_PATH.write_text('{}', encoding="utf-8")
        recovery_lock = settings_module.RECOVERY_PATH.with_name(".recovery.json.lock")
        recovery_lock.touch()
        settings_module.BACKUPS_DIR.mkdir()
        settings_module.BACKUPS_DIR.joinpath("original.json").write_bytes(b"original")
        unrelated_recovery = self.root / "recovery.json"
        unrelated_recovery.write_bytes(b"outside current app data")
        self.app_data.joinpath("feedback_contact.json").write_text('{"email":"a@example.com"}', encoding="utf-8")

        result = maintenance.reset_all_local_data()

        self.assertEqual(result.category, "reset_full")
        self.assertTrue(result.restart_required)
        self.assertFalse(self.app_data.joinpath("settings.json").exists())
        self.assertFalse(settings_module.RECOVERY_PATH.exists())
        self.assertFalse(recovery_lock.exists())
        self.assertFalse(settings_module.BACKUPS_DIR.exists())
        self.assertFalse(self.app_data.joinpath("feedback_contact.json").exists())
        self.assertEqual(unrelated_recovery.read_bytes(), b"outside current app data")
        self.assertTrue(self.source.exists())
        self.assertTrue(self.output.exists())
        self.assertEqual(self.legacy_data.joinpath("settings.json").read_text(encoding="utf-8"), "legacy")

    def test_overview_still_lists_every_kind_when_a_data_file_is_damaged_or_unreadable(self) -> None:
        """设置、密钥或记忆库读不了时，「清理记录」是唯一的出路：概览要照答，七项一项不少，那一项也清得掉。"""
        real_open = io.open
        garbage = b"\x00 not json, not sqlite {{" * 40
        for name, category in (("settings.json", "settings"), ("keys.json", "keys"), ("tm.db", "tm")):
            for unreadable in (False, True):
                with self.subTest(file=name, unreadable=unreadable):
                    self.app_data.mkdir(exist_ok=True)
                    path = self.app_data / name
                    path.write_bytes(garbage)
                    refused: list[str] = []

                    def denied(file, *args, _path=path, _refused=refused, **kwargs):
                        if isinstance(file, (str, Path)) and Path(file) == _path:
                            _refused.append(str(file))
                            raise PermissionError(13, "denied", str(file))
                        return real_open(file, *args, **kwargs)

                    client = TestClient(create_app(task_manager=_TaskManager(active_count=0)))
                    with patch("io.open", denied if unreadable else real_open):
                        self._assert_every_kind_listed(client)
                    self.assertEqual(bool(refused), unreadable, "没有真的走到读不了的那条路")
                    # 坏的记忆库在看概览时就已经重建了；重新写坏，才测得到清理本身。
                    path.write_bytes(garbage)
                    with patch("io.open", denied if unreadable else real_open):
                        cleared = client.post(
                            "/api/maintenance/clear", json={"category": category, "confirmation": True}
                        )
                    self.assertEqual(cleared.status_code, 200, cleared.text)
                    left = path.read_bytes() if path.exists() else b""
                    self.assertNotIn(b"not json", left, "坏文件还在原处，清了等于没清")

    def test_overview_still_lists_every_kind_when_the_memory_file_cannot_be_removed(self) -> None:
        self.app_data.mkdir()
        (self.app_data / "tm.db").mkdir()  # 占着文件名的文件夹：打不开也删不掉，各系统都一样

        client = TestClient(create_app(task_manager=_TaskManager(active_count=0)), raise_server_exceptions=False)
        self._assert_every_kind_listed(client)
        cleared = client.post("/api/maintenance/clear", json={"category": "tm", "confirmation": True})

        self.assertGreaterEqual(cleared.status_code, 400, "没清成不能报成功")
        self._assert_every_kind_listed(client)

    def _assert_every_kind_listed(self, client: TestClient) -> None:
        overview = client.get("/api/maintenance/overview")
        self.assertEqual(overview.status_code, 200, overview.text)
        self.assertEqual(
            {item["id"] for item in overview.json()["categories"]},
            {"task_history", "review_data", "logs", "diagnostics", "tm", "settings", "keys"},
        )
        self.assertEqual(client.get("/api/diagnostics").status_code, 200)  # 界面两样一起读，缺一样就不出勾选列表

    def test_removed_workspaces_category_is_a_clean_4xx_not_a_crash(self) -> None:
        """旧界面还是可能带着 category="workspaces" 来请求。

        这个分类从来没有代码往里写过东西，已经从概览、路由和 schema 里删掉；但用户
        上一次打开、还没刷新的窗口仍会发出这条请求。它必须在进到处理函数之前就被拒成
        4xx 字段校验错误（命令行和界面都靠 loc/msg 把它拼成一句人话），而不是 500，
        也不能悄悄当成「清完了」返回 200。
        """
        client = TestClient(create_app(task_manager=_TaskManager(active_count=0)))

        response = client.post(
            "/api/maintenance/clear",
            json={"category": "workspaces", "confirmation": True},
        )

        self.assertEqual(response.status_code, 422, response.text)
        detail = response.json()["detail"]
        self.assertIsInstance(detail, list)
        self.assertEqual(detail[0]["loc"], ["body", "category"])
        self.assertEqual(detail[0]["type"], "literal_error")
        # 合法类别照旧，删掉的那一个不在可接受值里。
        self.assertIn("task_history", detail[0]["msg"])
        self.assertNotIn("workspaces", detail[0]["msg"])

    def test_overview_no_longer_lists_the_workspaces_category(self) -> None:
        overview = maintenance.data_overview()

        self.assertNotIn("workspaces", [item["id"] for item in overview["categories"]])
        self.assertFalse(hasattr(maintenance, "clear_owned_workspaces"))

    def test_diagnostic_export_has_no_key_content_paths_or_document_text(self) -> None:
        record = diagnostics.archive_task_diagnostics(
            surface="excel",
            phase="translation",
            task_id="task-with-private-name",
            settings=SimpleNamespace(),
            selected_files=[self.source],
            logs=[{"level": "error", "message": "source_text=confidential translation"}],
            error_message="Bearer top-secret-token failed for /private/user/source.xlsx",
            source_root=self.root,
            status="failed",
        )

        payload, _filename = diagnostics.build_diagnostic_zip_bytes(record)
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            extracted = "\n".join(
                archive.read(name).decode("utf-8", errors="replace")
                for name in archive.namelist()
                if name.endswith((".json", ".csv", ".txt"))
            )
        for forbidden in ("top-secret-token", "confidential translation", str(self.source), "private-name"):
            self.assertNotIn(forbidden, extracted)

    def test_overview_exposes_only_counts_and_marks_outputs_protected(self) -> None:
        self.app_data.mkdir()
        self.app_data.joinpath("keys.json").write_text('{"provider":"secret"}', encoding="utf-8")

        overview = maintenance.data_overview(active_task_count=2)
        rendered = json.dumps(overview, ensure_ascii=False)

        self.assertTrue(overview["outputs_protected"])
        self.assertEqual(overview["active_task_count"], 2)
        self.assertNotIn("secret", rendered)
        self.assertIn("keys", [item["id"] for item in overview["categories"]])

    def test_active_tasks_block_key_deletion_and_full_reset(self) -> None:
        client = TestClient(create_app(task_manager=_TaskManager(active_count=1)))

        key_clear = client.post(
            "/api/maintenance/clear",
            json={"category": "keys", "confirmation": True},
        )
        full_reset = client.post(
            "/api/maintenance/reset-full",
            json={"confirmation": True, "phrase": "RESET"},
        )

        self.assertEqual(key_clear.status_code, 409)
        self.assertEqual(full_reset.status_code, 409)

    def test_old_data_migration_code_and_routes_are_absent(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertFalse((root / "core" / "data_migration.py").exists())
        for module in [root / "api" / "app.py", *sorted((root / "api" / "routes").glob("*.py"))]:
            self.assertNotIn("/api/migration/", module.read_text(encoding="utf-8"), module.name)

    def test_background_update_waits_for_quick_start_but_manual_check_is_available(self) -> None:
        client = TestClient(create_app(task_manager=_TaskManager(active_count=0)))
        with patch("core.update_checker.check_for_updates") as check:
            background = client.get("/api/updates/check?mode=background")
        self.assertEqual(background.status_code, 200)
        self.assertEqual(background.json()["status"], "deferred")
        check.assert_not_called()

        with patch(
            "core.update_checker.check_for_updates",
            return_value=UpdateCheckResult(True, "current", "Current"),
        ) as check:
            manual = client.get("/api/updates/check?mode=manual")
        self.assertEqual(manual.status_code, 200)
        check.assert_called_once()

    def test_background_update_check_is_not_throttled_by_the_previous_check(self) -> None:
        """A launch checks again even if the last check was minutes ago.

        The old 24h throttle cached the *answer*: a check that ran before a
        release was published kept every later launch silent for a day. Only
        the two user-controlled mutes may defer a background check now.
        """
        settings = settings_module.load_settings()
        settings.onboarding.quick_start_completed = True
        settings.update.last_background_check_at = datetime.now(timezone.utc).isoformat()
        settings_module.save_settings(settings)
        client = TestClient(create_app(task_manager=_TaskManager(active_count=0)))

        with patch(
            "core.update_checker.check_for_updates",
            return_value=UpdateCheckResult(True, "available", "有新版本", latest_version="9.9.9"),
        ) as check:
            fresh = client.get("/api/updates/check?mode=background")
        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(fresh.json()["status"], "available")
        self.assertFalse(fresh.json()["notification_suppressed"])
        check.assert_called_once()

        # Pausing notifications is still a reason to stay off the network.
        settings = settings_module.load_settings()
        settings.update.notifications_paused = True
        settings_module.save_settings(settings)
        with patch("core.update_checker.check_for_updates") as check:
            paused = client.get("/api/updates/check?mode=background")
        self.assertEqual(paused.json()["status"], "deferred")
        self.assertEqual(paused.json()["reason"], "notifications_paused")
        check.assert_not_called()

    def test_ignored_release_is_muted_without_skipping_the_check(self) -> None:
        settings = settings_module.load_settings()
        settings.onboarding.quick_start_completed = True
        settings.update.ignored_release_version = "9.9.9"
        settings_module.save_settings(settings)
        client = TestClient(create_app(task_manager=_TaskManager(active_count=0)))

        with patch(
            "core.update_checker.check_for_updates",
            return_value=UpdateCheckResult(True, "available", "有新版本", latest_version="9.9.9"),
        ) as check:
            response = client.get("/api/updates/check?mode=background")

        check.assert_called_once()
        self.assertEqual(response.json()["status"], "available")
        self.assertTrue(response.json()["notification_suppressed"])

    def test_pdf_and_cad_guide_flags_round_trip_and_default_to_unseen(self) -> None:
        """The first-use guides pop once per page; upgraded users have no flags yet."""
        # 旧版设置文件里没有这两项：读进来按「没看过」处理，不升设置版本。
        settings = settings_module.load_settings()
        settings.onboarding.quick_start_completed = True
        settings_module.save_settings(settings)
        raw = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        raw["onboarding"].pop("pdf_guide_seen", None)
        raw["onboarding"].pop("cad_guide_seen", None)
        settings_module.SETTINGS_PATH.write_text(json.dumps(raw), encoding="utf-8")

        client = TestClient(create_app(task_manager=_TaskManager(active_count=0)))
        prefs = client.get("/api/updates/state").json()["preferences"]
        self.assertTrue(prefs["quick_start_completed"])
        self.assertFalse(prefs["pdf_guide_seen"])
        self.assertFalse(prefs["cad_guide_seen"])

        updated = client.put("/api/updates/preferences", json={"pdf_guide_seen": True}).json()
        self.assertTrue(updated["preferences"]["pdf_guide_seen"])
        self.assertFalse(updated["preferences"]["cad_guide_seen"])
        # 只改传了的那一项，其余偏好原样保留。
        self.assertTrue(updated["preferences"]["quick_start_completed"])

        client.put("/api/updates/preferences", json={"cad_guide_seen": True})
        reloaded = settings_module.load_settings()
        self.assertTrue(reloaded.onboarding.pdf_guide_seen)
        self.assertTrue(reloaded.onboarding.cad_guide_seen)

    def test_page_guide_versions_merge_and_only_go_up(self) -> None:
        """Each page's guide stores the version seen; a patch merges pages and never lowers one."""
        settings = settings_module.load_settings()
        settings_module.save_settings(settings)
        raw = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        raw["onboarding"].pop("guides_seen", None)
        settings_module.SETTINGS_PATH.write_text(json.dumps(raw), encoding="utf-8")

        client = TestClient(create_app(task_manager=_TaskManager(active_count=0)))
        self.assertEqual(client.get("/api/updates/state").json()["preferences"]["guides_seen"], {})

        client.put("/api/updates/preferences", json={"guides_seen": {"excel": 1, "ext:pptx": 2}})
        updated = client.put("/api/updates/preferences", json={"guides_seen": {"excel": 0, "rules": 1}}).json()
        self.assertEqual(updated["preferences"]["guides_seen"], {"excel": 1, "ext:pptx": 2, "rules": 1})
        self.assertEqual(settings_module.load_settings().onboarding.guides_seen, {"excel": 1, "ext:pptx": 2, "rules": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
