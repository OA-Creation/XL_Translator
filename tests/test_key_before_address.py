"""先填密钥、后填地址的「自定义配置」：密钥只属于这条连接，不会被另一家的连接借走。"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from api.app import create_app
from core.model_roles import ROLE_TRANSLATION, resolve_effective_model_config
from settings import get_key, load_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

POOL = "/api/models/roles/translation/connections"
FIRST = "pool-translation"
VENDOR_A = "https://a.example/v1"


class KeyBeforeAddressTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self.received: list[str] = []
        received = self.received

        class VendorB(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                received.append(str(self.headers))
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), VendorB)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.vendor_b = f"http://127.0.0.1:{server.server_port}/v1"

    def _save_like_the_panel(self, base_url: str, api_key: str = "") -> dict:
        """和 settings-models.ts 的 saveModel 一样：先存连接，填了密钥再按服务商和地址存一份。"""
        body = {"provider": "custom_openai", "model": "m", "base_url": base_url}
        if api_key:
            body["api_key"] = api_key
        saved = self.client.put(f"{POOL}/{FIRST}", json=body)
        self.assertEqual(saved.status_code, 200, saved.text)
        if not api_key:
            return {}
        token = (saved.json().get("key_undo") or {}).get("token", "")
        response = self.client.put(
            "/api/keys/custom_openai", json={"api_key": api_key, "base_url": base_url, "undo_token": token},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _ask_vendor_b(self) -> str:
        added = self.client.post(POOL, json={"provider": "custom_openai", "model": "m", "base_url": self.vendor_b})
        connection_id = added.json()["connections"][-1]["id"]
        ask = {"connection_id": connection_id, "refresh": True}
        self.client.post("/api/models/catalog/translation", json=ask)
        asked = "".join(self.received)
        # 填了乙自己的密钥后请求真的会发到这里，上面没看到甲的密钥不是因为没走到。
        self.client.put(f"{POOL}/{connection_id}", json={"api_key": "sk-vendor-b"})
        self.client.post("/api/models/catalog/translation", json=ask)
        self.assertIn("sk-vendor-b", "".join(self.received))
        return asked

    def test_a_key_typed_before_the_address_never_reaches_another_vendor(self) -> None:
        saved = self._save_like_the_panel("", "sk-vendor-a")
        self._save_like_the_panel(VENDOR_A)
        config = resolve_effective_model_config(load_settings(), ROLE_TRANSLATION, check_capability=False)
        self.assertEqual((config.base_url, config.api_key), (VENDOR_A, "sk-vendor-a"))
        asked = self._ask_vendor_b()
        self.assertNotIn("sk-vendor-a", asked)
        self.assertEqual(get_key("custom_openai"), "")
        # 「撤回」照旧能用。
        self.assertEqual(
            self.client.post("/api/keys/undo", json={"token": saved["key_undo"]["token"]}).status_code, 204
        )

    def test_a_key_saved_with_its_address_is_still_shared_by_that_address(self) -> None:
        self._save_like_the_panel(VENDOR_A, "sk-vendor-a")
        self.assertEqual(get_key("custom_openai", VENDOR_A), "sk-vendor-a")
        self.assertNotIn("sk-vendor-a", self._ask_vendor_b())
