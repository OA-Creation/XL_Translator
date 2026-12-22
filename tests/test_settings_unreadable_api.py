"""设置文件在、但读不了时：接口不拿默认值冒充用户的设置，也不按默认值改东西。"""
from __future__ import annotations

import errno
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core import busy_files
from core.process_artifacts import ProcessArtifacts, find_process_dirs
from settings import load_settings, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

CONNECTION = "/api/models/roles/translation/connections/pool-translation"


class UnreadableSettingsApiTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        settings = load_settings()
        settings.word_domain_custom_prompts = {"合同": {"_base": "用户写的补充要求"}}
        settings.word_domain_preset = "合同"
        settings.engine.cloud_provider, settings.engine.cloud_model = "deepseek", "my-model"
        connection = settings.engine.connections[0]
        connection.provider, connection.model, connection.label = "deepseek", "my-model", "公司账号"
        settings.process_retention.succeeded.max_runs = None
        save_settings(settings)
        self.saved = settings_module.SETTINGS_PATH.read_bytes()
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        for name, value in (("_is_windows", lambda: True), ("_sleep", lambda _seconds: None)):
            patcher = patch.object(busy_files, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(busy_files._read_gave_up.clear)

    def _unreadable(self):
        path_type = type(settings_module.SETTINGS_PATH)
        real = path_type.read_bytes

        def read_bytes(path):
            if path.name == "settings.json":
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path)

        return patch.object(path_type, "read_bytes", read_bytes)

    def _assert_all_refused(self, calls) -> None:
        with self._unreadable():
            for method, path, body in calls:
                with self.subTest(f"{method} {path}"):
                    response = self.client.request(method, path, json=body)
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()["reason"], "settings_file_unreadable")
        self.assertEqual(settings_module.SETTINGS_PATH.read_bytes(), self.saved)

    def test_pages_and_exports_get_no_defaults(self) -> None:
        """复现 A、B 的前一半：界面拿到默认值才会把它存回来。"""
        self._assert_all_refused(
            [("GET", path, None) for path in (
                "/api/settings", "/api/settings/rate", "/api/languages", "/api/models/roles", "/api/updates/state",
                *(f"/api/domains/{surface}" for surface in ("excel", "word", "cad")),
                "/api/document-config/export", "/api/model-config/export",
            )]
        )
        # 放开以后读到的就是用户自己的。
        self.assertEqual(self.client.get("/api/domains/word").json()["preset"], "合同")
        self.assertEqual(self.client.get("/api/settings").json()["engine"]["cloud_model"], "my-model")

    def test_saves_say_why_instead_of_404_or_422(self) -> None:
        self._assert_all_refused([
            ("PUT", "/api/settings", {"custom_prompt": "x"}),
            ("PUT", "/api/domains/word", {"smart_context": False, "preset": "无", "custom_prompts": {}}),
            ("PUT", CONNECTION, {"provider": "custom_openai", "model": "", "base_url": ""}),
            ("DELETE", CONNECTION.replace("pool-translation", "conn-mine"), None),
            ("POST", CONNECTION.replace("pool-translation", "reorder"), {"ordered_ids": ["conn-mine"]}),
            ("PUT", "/api/languages/custom/xx-mine", {"name": "我的语言"}),
            ("DELETE", "/api/languages/custom/xx-mine", None),
        ])

    def test_scans_and_starts_do_not_blame_the_model(self) -> None:
        """以前按默认设置走，报的是「尚未填写模型名称」；扫描按默认语言找上次的结果。"""
        source = self.app_data_dir.parent / "a.txt"
        source.write_text("内容", encoding="utf-8")
        calls = []
        for surface in ("excel", "word", "pdf", "cad", "ext:text"):
            body = {"surface": surface, "source_path": str(source)}
            calls += [
                ("POST", "/api/sources/scan", {"surface": surface, "path": str(source)}),
                ("POST", "/api/tasks/preflight", body),
                ("POST", "/api/tasks", body),
            ]
        batch = {"items": [{"surface": "excel", "source_path": str(source)}, {"surface": "word", "source_path": str(source)}]}
        self._assert_all_refused([*calls, ("POST", "/api/tasks/batch", batch)])
        self.assertEqual(self.client.get("/api/tasks").json()["active"], [])

    def test_unknown_update_preference_does_not_go_online(self) -> None:
        with self._unreadable(), patch("core.repo_stars.cached_star_count") as online:
            self.assertIsNone(self.client.get("/api/updates/stars").json()["stars"])
        online.assert_not_called()

    def test_a_save_answers_with_what_it_saved(self) -> None:
        """存好以后文件马上又被占用：返回的仍是刚存的内容，不是默认值。"""
        real = save_settings
        blocked = self._unreadable()

        def save_then_block(settings, **kwargs):
            real(settings, **kwargs)
            blocked.start()

        with patch("api.routes.models.save_settings", save_then_block):
            response = self.client.put(CONNECTION, json={"label": "新名字"})
        blocked.stop()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([(c["label"], c["model"]) for c in response.json()["connections"]], [("新名字", "my-model")])
        self.assertEqual(response.json(), self.client.get("/api/models/roles").json()["roles"]["translation"])

    def test_process_records_are_kept_when_the_limit_is_unknown(self) -> None:
        output = self.app_data_dir.parent / "deliverables"
        output.mkdir()
        with patch("core.process_artifacts.APP_DATA_DIR", self.app_data_dir):
            for _ in range(24):
                ProcessArtifacts.create("word", output).finish("succeeded")
            with self._unreadable():
                ProcessArtifacts.create("word", output).finish("succeeded")
            self.assertEqual(len(find_process_dirs(output, "word")), 25)
