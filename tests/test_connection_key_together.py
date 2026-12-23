"""连接和它的密钥一起存：任一份写不进，两份都不变，旧密钥不会配上新服务商的地址。"""
from __future__ import annotations

import errno
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core.model_roles import resolve_effective_model_config
from settings import (
    connection_key_scope,
    is_imported_connection_key,
    load_keys,
    load_settings,
    save_connection_key,
)
from tests.app_data_isolation import IsolatedAppDataTestCase

POOL = "/api/models/roles/translation/connections"
EDIT = f"{POOL}/pool-translation"
OLD = {"provider": "deepseek", "model": "a", "base_url": "https://a.example/v1", "api_key": "sk-old"}
NEW = {"provider": "openai", "model": "b", "base_url": "https://b.example/v1", "api_key": "sk-new"}


class ConnectionKeyTogetherTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self.assertEqual(self.client.put(EDIT, json=OLD).status_code, 200)

    def _files(self) -> tuple[bytes, bytes]:
        return settings_module.SETTINGS_PATH.read_bytes(), settings_module.KEYS_PATH.read_bytes()

    def _blocked(self, name: str):
        """换名到 ``name`` 总是失败，撤回时从 .rollback 换回来的除外。"""
        real = os.replace

        def replace(source, target):
            if os.path.basename(target) == name and not str(source).endswith(".rollback"):
                raise PermissionError(errno.EACCES, "Access is denied")
            real(source, target)

        return patch("core.busy_files.os.replace", side_effect=replace)

    def _in_use(self) -> tuple[str, str]:
        config = resolve_effective_model_config(load_settings(), "translation", check_capability=False)
        return config.base_url, config.api_key

    def test_nothing_changes_when_either_file_is_blocked(self) -> None:
        extra = self.client.post(POOL, json=OLD).json()["connections"][-1]["id"]
        before = self._files()
        for name in ("keys.json", "settings.json"):
            for method, path, body in (("PUT", EDIT, NEW), ("POST", POOL, NEW), ("DELETE", f"{POOL}/{extra}", None)):
                with self.subTest(f"{name} {method}"), self._blocked(name):
                    response = self.client.request(method, path, json=body)
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(response.json()["reason"], "data_file_busy")
                    self.assertNotIn("sk-", response.text)
                self.assertEqual(self._files()[0], before[0])
                self.assertEqual(self._in_use(), (OLD["base_url"], "sk-old"))
        self.assertEqual(list(self.app_data_dir.glob(".*.rollback")), [])

    def test_a_switch_saves_both(self) -> None:
        self.assertEqual(self.client.put(EDIT, json=NEW).status_code, 200)
        self.assertEqual(self._in_use(), (NEW["base_url"], "sk-new"))

    def test_deleting_a_connection_deletes_its_key(self) -> None:
        extra = self.client.post(POOL, json=NEW).json()["connections"][-1]["id"]
        self.assertEqual(load_keys()[connection_key_scope(extra)], "sk-new")
        self.assertEqual(self.client.delete(f"{POOL}/{extra}").status_code, 200)
        self.assertNotIn(connection_key_scope(extra), load_keys())

    def test_a_blocked_key_file_only_stops_changes_to_keys(self) -> None:
        extra = self.client.post(POOL, json={**NEW, "api_key": ""}).json()["connections"][-1]["id"]
        with self._blocked("keys.json"):
            self.assertEqual(self.client.put(EDIT, json={"label": "新名字"}).status_code, 200)
            self.assertEqual(self.client.delete(f"{POOL}/{extra}").status_code, 200)

    def test_a_key_typed_by_the_user_is_no_longer_marked_as_imported(self) -> None:
        save_connection_key("pool-translation", "sk-theirs", origin="imported")
        self.assertEqual(self.client.put(EDIT, json=NEW).status_code, 200)
        self.assertFalse(is_imported_connection_key("pool-translation", "openai"))
