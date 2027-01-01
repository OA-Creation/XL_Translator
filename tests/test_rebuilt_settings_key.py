"""设置文件重建或丢失后，默认连接不接上原来那家服务商的密钥。"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core.model_roles import ROLE_TRANSLATION, resolve_effective_model_config
from settings import SETTINGS_SCHEMA_VERSION, load_keys, load_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

POOL = "/api/models/roles/translation/connections"
FIRST = "pool-translation"
A = {"provider": "deepseek", "model": "a", "base_url": "https://a.example/v1"}
B = {"provider": "openai", "model": "b", "base_url": "https://b.example/v1"}


class RebuiltSettingsKeyTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(), raise_server_exceptions=False)

    def _put(self, body: dict, **extra) -> None:
        response = self.client.put(f"{POOL}/{FIRST}", json={**body, **extra})
        self.assertEqual(response.status_code, 200, response.text)

    def _key(self) -> str:
        return resolve_effective_model_config(
            load_settings(), ROLE_TRANSLATION, check_capability=False
        ).api_key

    def test_the_old_key_never_reaches_the_next_provider(self) -> None:
        def damaged() -> None:
            settings_module.SETTINGS_PATH.write_text('{"engine": {"cloud', encoding="utf-8")

        def missing() -> None:
            settings_module.SETTINGS_PATH.unlink()

        def newer() -> None:
            payload = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
            payload["settings_version"] = SETTINGS_SCHEMA_VERSION + 1
            settings_module.SETTINGS_PATH.write_text(json.dumps(payload), encoding="utf-8")

        for lose in (damaged, missing, newer):
            for restart in (True, False):
                with self.subTest(lose.__name__, restart=restart):
                    settings_module.delete_all_keys()
                    self._put(A, api_key="sk-a")
                    self.assertEqual(self._key(), "sk-a")
                    lose()
                    if restart:
                        settings_module.recover_settings_file_if_needed()
                    self._put(B)
                    self.assertEqual(self._key(), "")
                    # 密钥没有删掉，只是不再挂在这条连接上。
                    self.assertIn("sk-a", load_keys().values())
                    self._put(B, api_key="sk-b")
                    self.assertEqual(self._key(), "sk-b")

    def test_a_key_typed_first_on_a_new_install_is_kept(self) -> None:
        self._put({}, api_key="sk-first")
        self._put(B)
        self.assertEqual(self._key(), "sk-first")

    def test_a_kept_custom_key_is_not_used_for_another_custom_address(self) -> None:
        """「自定义配置」换成别家后留下的那把，设置丢了以后也不能接到新填的自定义地址上。"""
        custom = {**A, "provider": "custom_openai"}
        self._put(custom, api_key="sk-a")
        self._put(B)
        settings_module.SETTINGS_PATH.unlink()
        self._put({**custom, "base_url": "https://c.example/v1"})
        self.assertEqual(self._key(), "")
        self.assertIn("sk-a", load_keys().values())

    def test_a_background_write_after_the_file_is_gone_moves_the_key_too(self) -> None:
        self._put(A, api_key="sk-a")
        settings_module.SETTINGS_PATH.unlink()
        self.assertTrue(settings_module.update_settings_atomically(lambda _settings: True))
        self._put(B)
        self.assertEqual(self._key(), "")
        self.assertIn("sk-a", load_keys().values())

    def test_an_imported_key_keeps_its_mark_when_it_is_moved(self) -> None:
        self._put(A)
        settings_module.save_connection_key(FIRST, "sk-theirs", origin="imported")
        settings_module.SETTINGS_PATH.unlink()
        self._put(B)
        holders = {scope for scope, value in load_keys().items() if value == "sk-theirs"}
        self.assertTrue(holders)
        self.assertLessEqual(holders, settings_module.load_imported_key_scopes())
