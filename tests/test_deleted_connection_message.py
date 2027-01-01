"""删除连接后怎么说密钥的去向：还留有一份时，不能说已经移除。"""
from __future__ import annotations

from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from api.routes import models as models_routes
from settings import load_keys
from tests.app_data_isolation import IsolatedAppDataTestCase

POOL = "/api/models/roles/translation/connections"
FIRST = "pool-translation"
A = {"provider": "deepseek", "model": "a", "base_url": "https://a.example/v1"}


class DeletedConnectionMessageTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self._ok(self.client.post(POOL, json={**A, "base_url": "https://other.example/v1", "api_key": "sk-other"}))

    def _ok(self, response) -> dict:
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _put(self, **extra) -> None:
        self._ok(self.client.put(f"{POOL}/{FIRST}", json={**A, **extra}))

    def _delete(self) -> object:
        return self._ok(self.client.delete(f"{POOL}/{FIRST}"))["removed_key"]

    def test_no_copy_left(self) -> None:
        self._put(api_key="sk-a")
        self.assertEqual(self._delete(), "removed")
        self.assertNotIn("sk-a", load_keys().values())

    def test_keys_kept_under_the_connection_are_removed_with_it(self) -> None:
        """换过服务商留下的、设置文件丢过后挪到一边的，都跟着这条连接删掉，才能说「已移除」。"""
        self._put(api_key="sk-a")
        settings_module.SETTINGS_PATH.unlink()
        self._put(api_key="sk-b")
        self._put(provider="openai", base_url="https://b.example/v1", api_key="sk-c")
        self._ok(self.client.post(POOL, json={**A, "base_url": "https://other.example/v1", "api_key": "sk-other"}))
        own = f"conn::{FIRST}"
        self.assertEqual(
            {scope: key for scope, key in load_keys().items() if scope.startswith(own)},
            {f"{own}::unknown": "sk-a", f"{own}::deepseek": "sk-b", own: "sk-c"},
        )
        self.assertEqual(self._delete(), "removed")
        self.assertEqual(set(load_keys().values()), {"sk-other"})

    def test_the_copy_for_the_same_provider_and_address_stays(self) -> None:
        self._put(api_key="sk-a")
        # 和界面一样：主用连接的密钥按服务商和地址再存一份。
        self._ok(self.client.put("/api/keys/deepseek", json={"api_key": "sk-a", "base_url": A["base_url"]}))
        self.assertEqual(self._delete(), "copy_left")
        self.assertIn("sk-a", load_keys().values())

    def test_a_copy_kept_from_an_earlier_provider_counts_too(self) -> None:
        self._put(api_key="sk-a")
        self._ok(self.client.put("/api/keys/deepseek", json={"api_key": "sk-a", "base_url": A["base_url"]}))
        self._put(provider="openai", base_url="https://b.example/v1", api_key="sk-b")
        self.assertEqual(self._delete(), "copy_left")

    def test_nothing_is_claimed_when_it_is_not_certain(self) -> None:
        with self.subTest("同一把密钥也填在另一条连接上"):
            self._put(api_key="sk-other")
            self.assertEqual(self._delete(), "")
            self.assertIn("sk-other", load_keys().values())
        with self.subTest("密钥文件读不了"):
            last = self._ok(self.client.post(POOL, json={**A, "api_key": "sk-c"}))["connections"][-1]["id"]
            with patch.object(models_routes, "load_keys", return_value={}):
                deleted = self._ok(self.client.delete(f"{POOL}/{last}"))
            self.assertEqual(deleted["removed_key"], "")
