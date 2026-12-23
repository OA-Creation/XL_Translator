"""换了服务商又没填新密钥：旧密钥留在原服务商名下，不发给新服务商；换回去还能用。"""
from __future__ import annotations

import errno
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core import maintenance
from core.model_config import build_model_config_export_payload
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    resolve_effective_model_config,
    update_role_connection,
)
from settings import connection_key_scope, load_keys, load_settings, save_connection_key, save_key
from tests.app_data_isolation import IsolatedAppDataTestCase

ROLES = "/api/models/roles"
POOL = f"{ROLES}/translation/connections"
FIRST = "pool-translation"
A = {"provider": "deepseek", "model": "a", "base_url": "https://a.example/v1"}
B = {"provider": "openai", "model": "b", "base_url": "https://b.example/v1"}


class ProviderSwitchKeyTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self._put(A, api_key="sk-a")

    def _put(self, body: dict, connection: str = FIRST, pool: str = POOL, **extra) -> dict:
        response = self.client.put(f"{pool}/{connection}", json={**body, **extra})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _key(self, connection: str = "", role: str = ROLE_TRANSLATION) -> str:
        return resolve_effective_model_config(
            load_settings(), role, connection_id=connection, check_capability=False
        ).api_key

    def test_the_old_key_stays_with_its_provider_and_comes_back(self) -> None:
        shown = self._put(B)["connections"][0]
        self.assertEqual(self._key(), "")
        self.assertNotIn("sk-a", json.dumps(shown))
        self._put(A)
        self.assertEqual(self._key(), "sk-a")
        # 两边都有密钥后，来回换各用各的；重填的那把算数。
        self._put(B, api_key="sk-b")
        self._put(A, api_key="sk-a2")
        self._put(B)
        self.assertEqual(self._key(), "sk-b")
        self._put(A)
        self.assertEqual(self._key(), "sk-a2")

    def test_a_switch_saved_through_the_settings_page_counts_too(self) -> None:
        for body, key in ((B, ""), (A, "sk-a"), (B, "")):
            payload = self.client.get("/api/settings").json()
            payload["engine"].update(cloud_provider=body["provider"], cloud_base_url=body["base_url"], cloud_model="m")
            response = self.client.put("/api/settings", json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((load_settings().engine.connections[0].provider, self._key()), (body["provider"], key))

    def test_a_caller_that_only_sets_the_role_fields_counts_too(self) -> None:
        settings = load_settings()
        settings.engine.cloud_provider, settings.engine.cloud_base_url = B["provider"], B["base_url"]
        settings_module.save_settings(settings)
        self.assertEqual((load_settings().engine.connections[0].provider, self._key()), ("openai", ""))

    def test_only_the_address_changes(self) -> None:
        self._put({**A, "base_url": "https://other.example/v1"})
        self.assertEqual(self._key(), "sk-a")

    def test_a_key_typed_before_choosing_a_provider_is_kept(self) -> None:
        extra = self.client.post(POOL, json={"provider": "custom_openai"}).json()["connections"][-1]["id"]
        save_connection_key(extra, "sk-first")
        self._put(B, extra)
        self.assertEqual(self._key(extra), "sk-first")

    def test_a_key_already_saved_for_the_new_provider_is_used(self) -> None:
        save_key("openai", "sk-own", B["base_url"])
        self._put(B)
        self.assertEqual(self._key(), "sk-own")
        self._put(A)
        self.assertEqual(self._key(), "sk-a")

    def test_connections_on_one_provider_keep_their_own_keys(self) -> None:
        save_key("deepseek", "sk-shared", A["base_url"])
        other = self.client.post(POOL, json={**A, "api_key": "sk-other"}).json()["connections"][-1]["id"]
        for connection in (FIRST, other):
            self._put(B, connection)
        self.assertEqual((self._key(FIRST), self._key(other)), ("", ""))
        self.assertEqual(settings_module.get_key("deepseek", A["base_url"]), "sk-shared")
        for connection in (FIRST, other):
            self._put(A, connection)
        self.assertEqual((self._key(FIRST), self._key(other)), ("sk-a", "sk-other"))

    def test_testing_and_listing_models_never_send_the_old_key(self) -> None:
        requests: list[str] = []

        class Service(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                requests.append(f"{self.path} {self.headers}")
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_GET  # noqa: N815

            def log_message(self, *_args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Service)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        address = f"http://127.0.0.1:{server.server_port}/v1"

        def ask_everything() -> str:
            requests.clear()
            for path in ("connectivity/translation", "catalog/translation"):
                self.client.post(f"/api/models/{path}", json={"connection_id": FIRST, "refresh": True})
            self.client.post("/api/models/fetch", json={"provider": "openai", "base_url": address, "refresh": True})
            return "".join(requests)

        self._put({**B, "base_url": address})
        self.assertNotIn("sk-a", ask_everything())
        # 填了新密钥后请求真的会发到这里，上面没看到旧密钥不是因为没走到。
        self._put({**B, "base_url": address}, api_key="sk-b")
        self.assertIn("sk-b", ask_everything())

    def test_followers_use_the_same_key_as_their_source(self) -> None:
        pool = f"{ROLES}/{ROLE_CLEANER}/connections"
        cleaner = load_settings().cleaner_model_role.connections[0].id
        self._put({"connection_mode": "follow", "source_role": "translation"}, cleaner, pool)
        self.assertEqual(self._key(role=ROLE_CLEANER), "sk-a")
        self._put(B)
        self.assertEqual((self._key(role=ROLE_CLEANER), self._key(role=ROLE_PDF_REVIEW)), ("", ""))
        self._put(A)
        self.assertEqual((self._key(role=ROLE_CLEANER), self._key(role=ROLE_PDF_REVIEW)), ("sk-a", "sk-a"))

    def test_other_roles_are_covered_too(self) -> None:
        for role, owner in ((ROLE_CLEANER, "cleaner_model_role"), (ROLE_IMAGE, "image_model_role")):
            with self.subTest(role):
                pool = f"{ROLES}/{role}/connections"
                connection = getattr(load_settings(), owner).connections[0].id
                custom = {**A, "provider": "custom_openai", "connection_mode": "cloud", "source_role": "independent"}
                self._put(custom, connection, pool, api_key=f"sk-{role}")
                self._put(B, connection, pool)
                self.assertEqual(self._key(role=role), "")
                self._put(custom, connection, pool)
                self.assertEqual(self._key(role=role), f"sk-{role}")

    def test_an_emptied_address_does_not_free_the_old_key(self) -> None:
        custom = {**A, "provider": "custom_openai"}
        for empty in (lambda: self._put({**custom, "base_url": ""}), maintenance.reset_settings):
            self._put(custom, api_key="sk-custom")
            empty()
            self.assertEqual(self._key(), "sk-custom")
            self._put(B)
            self.assertEqual(self._key(), "")
            self._put(custom)
            self.assertEqual(self._key(), "sk-custom")

    def test_a_key_is_saved_for_the_provider_its_window_was_showing(self) -> None:
        """两个窗口都先读了 DeepSeek；一个换成 OpenAI，另一个随后给 DeepSeek 重填密钥。"""
        for origin in ("local", "imported"):
            with self.subTest(origin):
                self._put(A, api_key="sk-a")
                switching, typing = load_settings(), load_settings()
                update_role_connection(switching, ROLE_TRANSLATION, FIRST, **B)
                settings_module.save_settings(switching)
                scope = connection_key_scope(FIRST)
                settings_module.save_settings(typing, key_updates={scope: "sk-a-new"}, key_origin=origin)
                self.assertEqual(self._key(), "")
                self._put(A)
                self.assertEqual(self._key(), "sk-a-new")
                self.assertEqual(settings_module.is_imported_connection_key(FIRST, "deepseek"), origin == "imported")

    def test_two_requests_at_once_never_mix_providers(self) -> None:
        for _ in range(10):
            self._put(A, api_key="sk-a")
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(
                    lambda body: self.client.put(f"{POOL}/{FIRST}", json=body), (B, {**A, "api_key": "sk-a-new"})
                ))
            provider = load_settings().engine.cloud_provider
            self.assertIn((provider, self._key()), {("openai", ""), ("deepseek", "sk-a-new")})
            self._put(A)
            self.assertEqual(self._key(), "sk-a-new")

    def test_moving_the_old_primary_leaves_the_new_primary_alone(self) -> None:
        """一边把乙设为主用或删掉主用甲，一边改甲的地址：乙的服务商、地址和密钥都不变。"""
        for change in ("reorder", "delete"):
            with self.subTest(change):
                first = load_settings().engine.connections[0].id
                self._put(A, first, api_key="sk-a")
                other = self.client.post(POOL, json={**B, "api_key": "sk-b"}).json()["connections"][-1]["id"]
                moving = load_settings()
                update_role_connection(moving, ROLE_TRANSLATION, first, base_url="https://a2.example/v1")
                if change == "reorder":
                    order = [other, *(conn.id for conn in moving.engine.connections if conn.id != other)]
                    response = self.client.post(f"{POOL}/reorder", json={"ordered_ids": order})
                else:
                    response = self.client.delete(f"{POOL}/{first}")
                self.assertEqual(response.status_code, 200, response.text)
                settings_module.save_settings(moving)
                config = resolve_effective_model_config(
                    load_settings(), ROLE_TRANSLATION, connection_id=other, check_capability=False
                )
                self.assertEqual((config.provider, config.base_url, config.api_key), ("openai", B["base_url"], "sk-b"))

    def test_a_blocked_file_changes_nothing(self) -> None:
        real = os.replace
        for name in ("keys.json", "settings.json"):
            def blocked(source, target, name=name):
                if os.path.basename(target) == name:
                    raise PermissionError(errno.EACCES, "Access is denied")
                real(source, target)

            with self.subTest(name), patch("core.busy_files.os.replace", side_effect=blocked):
                response = self.client.put(f"{POOL}/{FIRST}", json=B)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertNotIn("sk-a", response.text)
            self.assertEqual((load_settings().engine.cloud_provider, self._key()), ("deepseek", "sk-a"))

    def test_being_killed_at_any_step_never_mixes_them_up(self) -> None:
        """每换好一份文件就读一次：那正是此刻被杀掉、重开后看到的内容。"""
        save_connection_key(FIRST, "sk-a", origin="imported")
        real, seen = os.replace, []

        def replace(source, target):
            real(source, target)
            provider = load_settings().engine.cloud_provider
            seen.append((provider, self._key(), settings_module.is_imported_connection_key(FIRST, provider)))

        with patch("core.busy_files.os.replace", side_effect=replace):
            self._put(B)
            self._put(A)
            self._put(B, api_key="sk-b")
        self.assertGreater(len(seen), 5)
        self.assertLessEqual(set(seen), {
            ("deepseek", "sk-a", True), ("openai", "", False), ("openai", "sk-b", False),
        })

    def test_an_imported_key_is_still_not_exported_after_coming_back(self) -> None:
        save_connection_key(FIRST, "sk-a", origin="imported")
        self._put(B, api_key="sk-b")
        self.assertIn("sk-b", json.dumps(build_model_config_export_payload(load_settings(), include_api_key=True)))
        self._put(A)
        exported = json.dumps(build_model_config_export_payload(load_settings(), include_api_key=True))
        self.assertNotIn("sk-", exported)
        self._put(A, api_key="sk-mine")
        self._put(B)
        self._put(A)
        self.assertIn("sk-mine", json.dumps(build_model_config_export_payload(load_settings(), include_api_key=True)))

    def test_deleting_and_resetting(self) -> None:
        other = self.client.post(POOL, json={**A, "api_key": "sk-other"}).json()["connections"][-1]["id"]
        self._put(B, other, api_key="sk-other-b")
        self.assertEqual(self.client.delete(f"{POOL}/{other}").status_code, 200)
        self.assertFalse([scope for scope in load_keys() if scope.startswith(connection_key_scope(other))])
        maintenance.reset_settings()
        self._put(B)
        self.assertEqual(self._key(), "")
        self._put(A)
        self.assertEqual(self._key(), "sk-a")

    def test_a_kept_key_is_not_listed_as_a_provider(self) -> None:
        self._put(B)
        self.assertEqual([key["scope"] for key in self.client.get("/api/keys").json()["keys"]], [])
