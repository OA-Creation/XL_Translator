from __future__ import annotations

import os
import tempfile
import threading
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook

import settings as settings_module
from api.app import create_app
from api.task_manager import TranslationTaskManager
from core import diagnostics, tm_manager
from core.api_config_check import ApiConfigCheckResult
from core.model_api_identity import TaskApiContext
from core.model_catalog import ModelCatalogResult
from core.task_runner import DoneMsg, LogMsg, ProgressMsg
from core.update_checker import UpdateCheckResult
from settings import AppSettings


class _FinishedRunner:
    def __init__(self) -> None:
        self._messages = deque(
            [
                ProgressMsg(1, 3, "scan", 1, 1),
                LogMsg("INFO", "started"),
                DoneMsg("/tmp/out", [], 0.1, 0, 0),
            ]
        )

    def start(self) -> None:
        return None

    def stop(self) -> None:
        self._messages.clear()

    def needs_poll(self) -> bool:
        return bool(self._messages)

    def get_message(self, timeout: float = 0.05):
        return self._messages.popleft() if self._messages else None


class _BlockingRunner:
    def __init__(self) -> None:
        self._running = True

    def start(self) -> None:
        return None

    def stop(self) -> None:
        self._running = False

    def needs_poll(self) -> bool:
        return self._running

    def get_message(self, timeout: float = 0.05):
        return None


class _ExplodingRunner:
    def start(self) -> None:
        raise RuntimeError("runner refused to start")

    def stop(self) -> None:
        return None

    def needs_poll(self) -> bool:
        return False

    def get_message(self, timeout: float = 0.05):
        return None


class ApiAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary_directory.name)
        self.addCleanup(self._temporary_directory.cleanup)
        # 清理按注册的逆序执行：先等任务后台线程收尾，再删临时目录。停止后的任务
        # 线程还会写任务历史和记忆库，删早了 rmtree 会撞上刚写进去的文件。
        self.addCleanup(self._join_task_threads)
        self._patchers = [
            patch.multiple(
                settings_module,
                APP_DATA_DIR=self.root / "app-data",
                SETTINGS_PATH=self.root / "app-data" / "settings.json",
                KEYS_PATH=self.root / "app-data" / "keys.json",
            ),
            patch.object(tm_manager, "DB_PATH", self.root / "app-data" / "tm.db"),
            patch.object(diagnostics, "DIAGNOSTIC_RECORDS_DIR", self.root / "diagnostics"),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(create_app())

    @staticmethod
    def _join_task_threads() -> None:
        for thread in threading.enumerate():
            if thread.name.startswith(("api-task-", "api-rerun-")):
                thread.join(timeout=10)

    def test_settings_keys_and_source_scan(self) -> None:
        self.assertEqual(self.client.get("/api/settings").status_code, 200)
        updated = self.client.put("/api/settings", json={"target_lang": "fr"})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["target_lang"], "fr")

        key_response = self.client.put(
            "/api/keys/custom_openai",
            json={
                "api_key": "test-secret",
                "base_url": "https://api.example.test/v1",
            },
        )
        self.assertEqual(key_response.status_code, 200)
        listed_keys = self.client.get("/api/keys")
        self.assertEqual(listed_keys.status_code, 200)
        self.assertNotIn("test-secret", listed_keys.text)
        self.assertTrue(listed_keys.json()["keys"][0]["has_key"])

        workbook_path = self.root / "sample.xlsx"
        workbook = Workbook()
        workbook.active.title = "Sheet 1"
        workbook.save(workbook_path)
        scan = self.client.post(
            "/api/sources/scan",
            json={"surface": "excel", "path": str(workbook_path)},
        )
        self.assertEqual(scan.status_code, 200)
        self.assertEqual(scan.json()["items"][0]["path"], str(workbook_path))
        self.assertEqual(scan.json()["items"][0]["sheets"], ["Sheet 1"])

    def test_scan_accepts_several_picked_files(self) -> None:
        """「选择文件」不再限制只能选一个：多个路径各扫一次，合并成一份清单。"""
        paths = []
        for index in range(3):
            path = self.root / f"multi_{index}.xlsx"
            workbook = Workbook()
            workbook.active.title = f"Sheet {index}"
            workbook.save(path)
            paths.append(str(path))
        # 第三个不选，用来证明合并结果不是"整个目录"。
        scan = self.client.post(
            "/api/sources/scan",
            json={"surface": "excel", "path": paths[0], "paths": paths[:2]},
        )
        self.assertEqual(scan.status_code, 200)
        body = scan.json()
        self.assertEqual([item["path"] for item in body["items"]], paths[:2])
        self.assertEqual(body["summary"]["scanned_count"], 2)

    def test_scan_deduplicates_overlapping_picked_paths(self) -> None:
        path = self.root / "dup.xlsx"
        Workbook().save(path)
        scan = self.client.post(
            "/api/sources/scan",
            json={"surface": "excel", "path": str(path), "paths": [str(path), str(path)]},
        )
        self.assertEqual(scan.status_code, 200)
        self.assertEqual(len(scan.json()["items"]), 1)

    def test_tasks_sse_and_resource_locks(self) -> None:
        context = TaskApiContext(
            frozenset({("cloud", "custom_openai", "https://api.test/v1", "hash")} ),
            {},
        )
        manager = TranslationTaskManager(settings_loader=AppSettings)
        manager._scan = lambda *_args, **_kwargs: [object()]
        manager._build_runner = lambda **_kwargs: _FinishedRunner()
        client = TestClient(create_app(task_manager=manager))
        with (
            patch("api.task_manager.task_api_context_for_page", return_value=context),
            patch(
                "api.surfaces.base.check_translation_api_config",
                return_value=ApiConfigCheckResult(ok=True),
            ),
        ):
            started = client.post(
                "/api/tasks",
                json={"surface": "excel", "source_path": str(self.root)},
            )
            self.assertEqual(started.status_code, 202)
            task_id = started.json()["task_id"]
            events = client.get(f"/api/tasks/{task_id}/events")

        self.assertEqual(events.status_code, 200)
        self.assertIn("event: start", events.text)
        self.assertIn("event: progress", events.text)
        self.assertIn("event: log", events.text)
        self.assertIn("event: done", events.text)
        self.assertEqual(client.get(f"/api/tasks/{task_id}").json()["state"], "done")

        blocking_manager = TranslationTaskManager(settings_loader=AppSettings)
        blocking_manager._scan = lambda *_args, **_kwargs: [object()]
        blocking_manager._build_runner = lambda **_kwargs: _BlockingRunner()
        blocked_client = TestClient(create_app(task_manager=blocking_manager))
        with (
            patch("api.task_manager.task_api_context_for_page", return_value=context),
            patch(
                "api.surfaces.base.check_translation_api_config",
                return_value=ApiConfigCheckResult(ok=True),
            ),
        ):
            first = blocked_client.post(
                "/api/tasks",
                json={"surface": "excel", "source_path": str(self.root)},
            )
            self.assertEqual(first.status_code, 202)
            conflict = blocked_client.post(
                "/api/tasks",
                json={"surface": "word", "source_path": str(self.root)},
            )
            self.assertEqual(conflict.status_code, 409)
            locks = blocked_client.get("/api/tasks/locks/current")
            self.assertEqual(len(locks.json()["reservations"]), 1)
            running = blocked_client.get(f"/api/tasks/{first.json()['task_id']}").json()
            self.assertIs(running["stop_requested"], False)
            stopped = blocked_client.post(f"/api/tasks/{first.json()['task_id']}/stop")
            self.assertEqual(stopped.status_code, 200)
            # 用户经接口按的停止要留痕：界面据此区分「用户停的」和 runner 自行收尾。
            self.assertIs(stopped.json()["stop_requested"], True)

    def test_failed_runner_start_leaves_terminal_history_record(self) -> None:
        context = TaskApiContext(
            frozenset({("cloud", "custom_openai", "https://api.test/v1", "hash")} ),
            {},
        )
        manager = TranslationTaskManager(settings_loader=AppSettings)
        manager._scan = lambda *_args, **_kwargs: [object()]
        manager._build_runner = lambda **_kwargs: _ExplodingRunner()
        client = TestClient(create_app(task_manager=manager), raise_server_exceptions=False)
        with (
            patch("api.task_manager.task_api_context_for_page", return_value=context),
            patch(
                "api.surfaces.base.check_translation_api_config",
                return_value=ApiConfigCheckResult(ok=True),
            ),
        ):
            started = client.post(
                "/api/tasks",
                json={"surface": "excel", "source_path": str(self.root)},
            )
        self.assertGreaterEqual(started.status_code, 500)
        listed = client.get("/api/tasks").json()
        # The persisted "start" event must not survive as a ghost running task.
        self.assertEqual(listed["active"], [])
        self.assertTrue(listed["recent"])
        for record in listed["recent"]:
            self.assertTrue(record["terminal"])
            self.assertEqual(record["state"], "error")

    def test_events_for_unknown_task_return_404(self) -> None:
        # The lookup must fail before the streaming response starts; inside the
        # stream the 404 handler can no longer run and clients see a 200.
        response = self.client.get("/api/tasks/no-such-task/events")
        self.assertEqual(response.status_code, 404)

    def test_tm_models_and_connectivity_endpoints(self) -> None:
        created = self.client.post(
            "/api/tm/entries",
            json={"source_text": "术语", "target_text": "term", "lang_pair": "zh-en"},
        )
        self.assertEqual(created.status_code, 201)
        entries = self.client.get("/api/tm/entries?lang_pair=zh-en")
        self.assertEqual(entries.status_code, 200)
        entry_id = entries.json()["entries"][0]["id"]
        self.assertEqual(
            self.client.post(f"/api/tm/entries/{entry_id}/pin", json={"pinned": True}).status_code,
            200,
        )
        exported = self.client.get("/api/tm/export?lang_pair=zh-en")
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/tm/import",
                json={
                    "lang_pair": "zh-en",
                    "mode": "skip",
                    "entries": exported.json()["entries"],
                },
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(
                "/api/tm/clean/apply",
                json={
                    "auto_pin": False,
                    "suggestions": [
                        {
                            "entry_id": entry_id,
                            "source_text": "术语",
                            "old_target": "term",
                            "new_target": "terminology",
                        }
                    ],
                },
            ).status_code,
            200,
        )

        roles = self.client.get("/api/models/roles")
        self.assertEqual(roles.status_code, 200)
        self.assertIn("throughput_bounds", roles.json()["roles"]["translation"])
        self.assertIn("has_api_key", roles.json()["roles"]["translation"])
        throughput = self.client.put(
            "/api/models/throughput/translation",
            json={"batch_size": 12, "concurrency": 3},
        )
        self.assertEqual(throughput.status_code, 200)
        with patch(
            "api.routes.models.fetch_openai_compatible_models",
            return_value=ModelCatalogResult(True, ["model-a"], "ok", "ok"),
        ):
            fetched = self.client.post(
                "/api/models/fetch",
                json={
                    "provider": "custom_openai",
                    "base_url": "https://api.example.test/v1",
                    "api_key": "test-secret",
                    "refresh": True,
                },
            )
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.json()["models"], ["model-a"])
        for endpoint in (
            "/api/models/connectivity/text",
            "/api/models/connectivity/image",
            "/api/models/connectivity/pdf-review",
        ):
            self.assertEqual(self.client.post(endpoint).status_code, 200)

    def test_clean_suggestions_endpoint_reports_stale_count_and_apply_outcomes(self) -> None:
        # 清洗建议动线三件套的后端半边：GET 要带上 stale_count（哪怕退化成
        # 按语言对统计全部 stale），POST 写入要逐条回报 outcome，供前端
        # 原地渲染每一行的去向，不必再靠三个总数瞎猜。
        tm_manager.init_db()
        tm_manager.insert_batch([("术语一", "term one"), ("术语二", "term two")], "zh-en", 500, "test")
        entries = {row["source_text"]: row for row in tm_manager.get_all_entries_for_cleaning("zh-en")}
        tm_manager.persist_cleaning_suggestions(
            [
                {
                    "entry_id": entries["术语一"]["id"],
                    "source_text": "术语一",
                    "old_target": "term one",
                    "new_target": "terminology one",
                    "lang_pair": "zh-en",
                    "version": entries["术语一"]["version"],
                },
                {
                    "entry_id": entries["术语二"]["id"],
                    "source_text": "术语二",
                    "old_target": "term two",
                    "new_target": "terminology two",
                    "lang_pair": "zh-en",
                    "version": entries["术语二"]["version"],
                },
            ]
        )
        # 建议生成之后，术语二被人工改过——GET 应该把它挪进 stale 并算进 stale_count。
        tm_manager.update_entry_full(int(entries["术语二"]["id"]), "术语二", "人工改过的译文")

        listed = self.client.get("/api/tm/clean/suggestions?lang_pair=zh-en")
        self.assertEqual(listed.status_code, 200)
        body = listed.json()
        self.assertEqual(len(body["suggestions"]), 1)
        self.assertEqual(body["suggestions"][0]["source_text"], "术语一")
        self.assertEqual(body["stale_count"], 1)

        pending = body["suggestions"][0]
        applied = self.client.post(
            "/api/tm/clean/apply",
            json={
                "auto_pin": False,
                "suggestions": [
                    {
                        "suggestion_id": pending["id"],
                        "entry_id": pending["entry_id"],
                        "source_text": pending["source_text"],
                        "old_target": pending["old_target"],
                        "new_target": pending["new_target"],
                        "accepted": True,
                        "lang_pair": "zh-en",
                        "expected_version": pending["expected_version"],
                    }
                ],
            },
        )
        self.assertEqual(applied.status_code, 200)
        applied_body = applied.json()
        self.assertEqual(applied_body["applied"], 1)
        self.assertEqual(
            applied_body["outcomes"],
            [{"suggestion_id": pending["id"], "outcome": "updated"}],
        )
        # 写入之后再拉一次：待审列表清零，常驻提示才会跟着消失。
        after_apply = self.client.get("/api/tm/clean/suggestions?lang_pair=zh-en")
        self.assertEqual(after_apply.json()["suggestions"], [])

    def test_clean_suggestions_endpoint_returns_every_pending_row_in_one_call(self) -> None:
        # CODE_AUDIT_2026-08-31 M1「没来得及验」第 4 项：清洗建议接口一次全量返回、
        # 不分页。这里钉住现状本身：接口没有 page / page_size 参数（传了也被忽略，
        # 不会悄悄按某一页截断），一次请求就把该语言对下所有待审建议按 id 升序给全，
        # 换了语言对只剩那一对。哪天接口加上分页，这条会红，逼着同时改界面和这里。
        tm_manager.init_db()
        tm_manager.insert_batch(
            [(f"术语{i:02d}", f"term {i:02d}") for i in range(25)], "zh-en", 500, "test"
        )
        tm_manager.insert_batch([("其他语言对", "other pair")], "zh-fr", 500, "test")
        zh_en = {row["source_text"]: row for row in tm_manager.get_all_entries_for_cleaning("zh-en")}
        zh_fr = {row["source_text"]: row for row in tm_manager.get_all_entries_for_cleaning("zh-fr")}
        suggestions = [
            {
                "entry_id": row["id"],
                "source_text": text,
                "old_target": row["target_text"],
                "new_target": f"{row['target_text']} (reviewed)",
                "lang_pair": "zh-en",
                "version": row["version"],
            }
            for text, row in zh_en.items()
        ]
        suggestions.append(
            {
                "entry_id": zh_fr["其他语言对"]["id"],
                "source_text": "其他语言对",
                "old_target": "other pair",
                "new_target": "other pair (reviewed)",
                "lang_pair": "zh-fr",
                "version": zh_fr["其他语言对"]["version"],
            }
        )
        self.assertEqual(tm_manager.persist_cleaning_suggestions(suggestions), 26)

        listed = self.client.get("/api/tm/clean/suggestions?lang_pair=zh-en&page=2&page_size=5")
        self.assertEqual(listed.status_code, 200)
        body = listed.json()
        self.assertEqual(len(body["suggestions"]), 25)
        self.assertEqual(
            [row["id"] for row in body["suggestions"]],
            sorted(row["id"] for row in body["suggestions"]),
            "建议按 id 升序返回，界面不必自己再排",
        )
        self.assertEqual({row["lang_pair"] for row in body["suggestions"]}, {"zh-en"})
        # stale_count 是同一口径下的另一个数字，不跟着分页走。
        self.assertEqual(body["stale_count"], 0)

        other = self.client.get("/api/tm/clean/suggestions?lang_pair=zh-fr")
        self.assertEqual([row["source_text"] for row in other.json()["suggestions"]], ["其他语言对"])

        everything = self.client.get("/api/tm/clean/suggestions")
        self.assertEqual(len(everything.json()["suggestions"]), 26)

    def test_model_config_update_and_diagnostics_endpoints(self) -> None:
        imported = self.client.post(
            "/api/model-config/import",
            json={
                "type": "translator_model_config",
                "version": 3,
                "model_profiles": {
                    "translation": {
                        "mode": "cloud",
                        "source_role": "independent",
                        "cloud": {
                            "provider": "custom_openai",
                            "model": "imported-model",
                            "base_url": "https://import.example/v1",
                        }
                    }
                },
            },
        )
        self.assertEqual(imported.status_code, 200)
        legacy_import = self.client.post(
            "/api/model-config/import",
            json={
                "model_config": {
                    "engine": {
                        "cloud_provider": "custom_openai",
                        "cloud_model": "legacy-model",
                    }
                }
            },
        )
        self.assertEqual(legacy_import.status_code, 422)
        exported = self.client.get("/api/model-config/export")
        self.assertEqual(exported.status_code, 200)
        # 导出接口返回的是「文档 + 回执」两段：写盘的只有 document，回执只给界面。
        self.assertEqual(
            exported.json()["document"]["model_profiles"]["translation"]["cloud"]["model"],
            "imported-model",
        )

        with patch(
            "core.update_checker.check_for_updates",
            return_value=UpdateCheckResult(True, "current", "Current"),
        ):
            self.assertEqual(self.client.get("/api/updates/check").status_code, 200)
        self.assertEqual(
            self.client.put(
                "/api/updates/preferences",
                json={"notifications_paused": True, "ignored_release_version": "9.0.0"},
            ).status_code,
            200,
        )

        self.assertEqual(self.client.get("/api/diagnostics").status_code, 200)
        self.assertEqual(self.client.get("/api/diagnostics/history.zip").status_code, 200)

        self.assertEqual(self.client.get("/api/migration/status").status_code, 404)
        self.assertEqual(
            self.client.post("/api/migration/apply", json={"action": "skip"}).status_code,
            404,
        )

    def test_a_pruned_diagnostic_record_is_a_404_not_a_500(self) -> None:
        """记录轮转清理掉之后，索引里还留着条目，下载不该报「服务器内部错误」。"""
        record = {
            "record_id": "gone",
            "record_dir": str(self.root / "diagnostics" / "gone"),
        }
        with patch.object(diagnostics, "find_diagnostic_record", return_value=record):
            response = self.client.get("/api/diagnostics/gone.zip")

        self.assertEqual(response.status_code, 404)
        self.assertIn("清理", response.json()["detail"])

    def test_a_failed_settings_save_leaves_no_imported_key_behind(self) -> None:
        """密钥文件和设置文件是两个文件，不能一个写了另一个没写。

        先写密钥的话，设置存不下去时界面报「导入失败」，密钥文件里却已经躺着一份
        没有任何配置指向的凭据。
        """
        payload = {
            "type": "translator_model_config",
            "version": 3,
            "model_profiles": {
                "translation": {
                    "mode": "cloud",
                    "source_role": "independent",
                    "cloud": {
                        "provider": "custom_openai",
                        "model": "imported-model",
                        "base_url": "https://import.example/v1",
                        "api_key": "sk-IMPORTED",
                    },
                }
            },
        }
        with patch("api.routes.config_transfer.save_settings", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.client.post("/api/model-config/import", json=payload)

        self.assertEqual(
            settings_module.get_key("custom_openai", "https://import.example/v1"),
            "",
        )
        # With no previous files, a failure at the last replacement must
        # remove the newly created settings and origin metadata too.
        replace = os.replace

        def fail_keys(src, dst):
            if dst == settings_module.KEYS_PATH:
                raise OSError("disk full")
            return replace(src, dst)

        with patch("os.replace", side_effect=fail_keys), self.assertRaises(OSError):
            self.client.post("/api/model-config/import", json=payload)
        self.assertFalse(settings_module.SETTINGS_PATH.exists())
        self.assertFalse(settings_module.KEYS_PATH.exists())
        self.assertFalse(settings_module.key_origins_path().exists())

    def test_failed_model_import_restores_settings_keys_and_origins(self) -> None:
        old = AppSettings()
        settings_module.save_settings(old)
        old_id = old.engine.connections[0].id
        settings_module.save_connection_key(old_id, "fake-old", origin="imported")
        connections = [
            {
                "provider": "custom_openai",
                "model": f"imported-{i}",
                "base_url": f"https://import-{i}.example/v1",
                "api_key": f"fake-{i}",
            }
            for i in range(2)
        ]
        payload = {
            "type": "translator_model_config",
            "version": 3,
            "model_profiles": {"translation": {"cloud": connections[0], "connections": connections}},
        }
        paths = (settings_module.SETTINGS_PATH, settings_module.KEYS_PATH, settings_module.key_origins_path())
        before = {path: path.read_bytes() for path in paths}
        replace = os.replace
        for blocked in paths:
            def fail_replace(src, dst, blocked=blocked):
                if dst == blocked:
                    raise PermissionError("file busy")
                return replace(src, dst)

            with self.subTest(file=blocked.name), patch("os.replace", side_effect=fail_replace):
                response = self.client.post("/api/model-config/import", json=payload)
                self.assertEqual((response.status_code, response.json()["reason"]), (409, "data_file_busy"))
                for path in paths:
                    self.assertTrue(path.read_bytes() == before[path], path.name)
                self.assertFalse(list(settings_module.APP_DATA_DIR.glob("*.rollback")))

        self.assertEqual(self.client.post("/api/model-config/import", json=payload).status_code, 200)
        rows = settings_module.load_settings().engine.connections
        self.assertEqual([row.model for row in rows[:2]], ["imported-0", "imported-1"])
        self.assertEqual(rows[2].id, old_id)
        expected = {
            settings_module.connection_key_scope(row.id): key
            for row, key in zip(rows, ["fake-0", "fake-1", "fake-old"], strict=True)
        }
        self.assertEqual(settings_module.load_keys(), expected)
        self.assertEqual(settings_module.load_imported_key_scopes(), set(expected))

    def test_token_protects_every_api_route_including_health(self) -> None:
        client = TestClient(create_app(auth_token="sidecar-token"))
        self.assertEqual(client.get("/health").status_code, 401)
        self.assertEqual(
            client.get(
                "/health",
                headers={"X-Translator-Token": "sidecar-token"},
            ).status_code,
            200,
        )
        self.assertEqual(client.get("/api/settings").status_code, 401)
        self.assertEqual(
            client.get(
                "/api/settings",
                headers={"X-Translator-Token": "sidecar-token"},
            ).status_code,
            200,
        )

    def test_tauri_origins_receive_cors_headers(self) -> None:
        response = self.client.options(
            "/api/settings",
            headers={
                "Origin": "tauri://localhost",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "content-type,x-translator-token",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["access-control-allow-origin"],
            "tauri://localhost",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
