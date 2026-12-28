"""刚保存的密钥可以撤回：原样换回旧密钥，旧密钥不落盘、不发给界面。"""
from __future__ import annotations

import errno
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core import key_undo
from settings import (
    KEY_ORIGIN_IMPORTED,
    api_key_scope,
    connection_key_scope,
    is_imported_connection_key,
    is_imported_provider_key,
    load_imported_key_scopes,
    load_keys,
    load_settings,
    save_connection_key,
    save_key,
)
from tests.app_data_isolation import IsolatedAppDataTestCase

POOL = "/api/models/roles/translation/connections"
CONN = "pool-translation"
URL = "https://a.example/v1"
FORM = {"provider": "deepseek", "model": "a", "base_url": URL}
OLD, NEW, NEWER = "sk-made-up-old", "sk-made-up-new", "sk-made-up-newer"


class KeyUndoTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self.addCleanup(lambda: [key_undo._drop(token) for token in list(key_undo._held)])
        self.assertEqual(self.client.put(f"{POOL}/{CONN}", json=FORM).status_code, 200)

    def _save(self, key: str, conn: str = CONN, **form) -> dict | None:
        """和界面一样分两步存：先存连接，再存服务商的共用密钥。"""
        body = {**FORM, **form, "api_key": key}
        first = self.client.put(f"{POOL}/{conn}", json=body)
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.put(f"/api/keys/{body['provider']}", json={
            "api_key": key, "base_url": body["base_url"],
            "undo_token": (first.json().get("key_undo") or {}).get("token", ""),
        })
        self.assertEqual(second.status_code, 200, second.text)
        self.assertNotIn(OLD, first.text + second.text)
        return second.json()["key_undo"]

    def _undo(self, saved: dict):
        return self.client.post("/api/keys/undo", json={"token": saved["token"]})

    def test_replaced_key_comes_back_in_both_places(self) -> None:
        self._save(OLD)
        before = load_keys()
        saved = self._save(NEW)
        self.assertTrue(saved["replaced"])
        self.assertEqual(self._undo(saved).status_code, 204)
        self.assertEqual(load_keys(), before)
        self.assertEqual(self._undo(saved).status_code, 410)

    def test_first_key_is_removed_again(self) -> None:
        saved = self._save(NEW)
        self.assertFalse(saved["replaced"])
        self.assertEqual(self._undo(saved).status_code, 204)
        self.assertEqual(load_keys(), {})

    def test_imported_mark_comes_back(self) -> None:
        save_connection_key(CONN, OLD, origin=KEY_ORIGIN_IMPORTED)
        save_key("deepseek", OLD, URL, origin=KEY_ORIGIN_IMPORTED)
        saved = self._save(NEW)
        self.assertEqual(load_imported_key_scopes(), set())
        self.assertEqual(self._undo(saved).status_code, 204)
        self.assertTrue(is_imported_connection_key(CONN))
        self.assertTrue(is_imported_provider_key("deepseek", URL))

    def test_own_key_is_not_marked_imported(self) -> None:
        save_connection_key(CONN, OLD)
        self._undo(self._save(NEW))
        self.assertEqual(load_keys()[connection_key_scope(CONN)], OLD)
        self.assertEqual(load_imported_key_scopes(), set())

    def test_retyping_the_imported_key_can_be_undone(self) -> None:
        save_connection_key(CONN, OLD, origin=KEY_ORIGIN_IMPORTED)
        self._undo(self._save(OLD))
        self.assertTrue(is_imported_connection_key(CONN))

    def test_two_quick_saves_go_back_one_at_a_time(self) -> None:
        save_connection_key(CONN, OLD)
        save_key("deepseek", OLD, URL)
        before = load_keys()
        first, second = self._save(NEW), self._save(NEWER)
        self.assertEqual(self._undo(second).status_code, 204)
        self.assertEqual(load_keys()[connection_key_scope(CONN)], NEW)
        self.assertEqual(self._undo(first).status_code, 204)
        self.assertEqual(load_keys(), before)

    def test_changed_again_is_not_undone_out_of_order(self) -> None:
        first, _second = self._save(NEW), self._save(NEWER)
        self.assertEqual(self._undo(first).status_code, 410)
        self.assertEqual(load_keys()[connection_key_scope(CONN)], NEWER)

    def test_same_key_again_offers_nothing(self) -> None:
        save_connection_key(CONN, OLD)
        save_key("deepseek", OLD, URL)
        self.assertIsNone(self._save(OLD))
        self.assertEqual(key_undo._held, {})

    def test_provider_switched_meanwhile_is_left_alone(self) -> None:
        save_connection_key(CONN, OLD)
        saved = self._save(NEW)
        self.client.put(f"{POOL}/{CONN}", json={**FORM, "provider": "openai", "base_url": "https://b.example/v1"})
        before = load_keys()
        self.assertEqual(self._undo(saved).status_code, 410)
        self.assertEqual(load_keys(), before)

    def test_provider_and_key_in_one_save_does_not_mix_providers(self) -> None:
        save_connection_key(CONN, OLD)
        saved = self._save(NEW, provider="openai", base_url="https://b.example/v1")
        self.assertEqual(self._undo(saved).status_code, 204)
        keys = load_keys()
        self.assertNotIn(connection_key_scope(CONN), keys)
        self.assertEqual(settings_module.get_connection_scoped_key(CONN, "deepseek"), OLD)
        self.assertEqual(settings_module.get_connection_scoped_key(CONN, "openai"), "")

    def test_two_connections_sharing_a_provider_both_go_back(self) -> None:
        scope = api_key_scope("deepseek", URL)
        save_connection_key(CONN, OLD)
        save_key("deepseek", OLD, URL)
        created = self.client.post(POOL, json=FORM).json()["connections"][-1]["id"]
        for order in ((0, 1), (1, 0)):
            saves = self._save(NEW), self._save(NEWER, conn=created)
            for index in order:
                self.assertEqual(self._undo(saves[index]).status_code, 204)
            self.assertEqual(load_keys(), {connection_key_scope(CONN): OLD, scope: OLD})

    def test_test_result_is_reset(self) -> None:
        save_connection_key(CONN, OLD)
        saved = self._save(NEW)
        settings = load_settings()
        settings.engine.availability_status = "available"
        settings_module.save_settings(settings)
        self._undo(saved)
        self.assertEqual(load_settings().engine.connections[0].availability_status, "unknown")

    def test_failed_write_can_be_tried_again(self) -> None:
        save_connection_key(CONN, OLD)
        saved = self._save(NEW)
        with patch("settings.write_private_text_file", side_effect=PermissionError(errno.EACCES, "busy")):
            self.assertGreaterEqual(self._undo(saved).status_code, 400)
        self.assertEqual(load_keys()[connection_key_scope(CONN)], NEW)
        self.assertEqual(self._undo(saved).status_code, 204)
        self.assertEqual(load_keys()[connection_key_scope(CONN)], OLD)

    def _fail_replacing(self, name: str):
        real = settings_module.replace_file

        def replace(source, target):
            if str(target).endswith(name) and not str(source).endswith(".rollback"):
                raise PermissionError(errno.EACCES, "busy")
            return real(source, target)

        return patch("settings.replace_file", side_effect=replace)

    def test_imported_mark_survives_a_failed_key_write(self) -> None:
        save_connection_key(CONN, OLD, origin=KEY_ORIGIN_IMPORTED)
        saved = self._save(NEW)
        with self._fail_replacing("keys.json"):
            self.assertNotIn(self._undo(saved).status_code, (204, 410))
        self.assertEqual(load_imported_key_scopes(), set())
        self.assertEqual(self._undo(saved).status_code, 204)
        self.assertTrue(is_imported_connection_key(CONN))

    def test_undo_and_settings_change_together(self) -> None:
        save_connection_key(CONN, OLD)
        saved = self._save(NEW)
        with self._fail_replacing("settings.json"):
            self.assertNotIn(self._undo(saved).status_code, (204, 410))
        self.assertEqual(load_keys()[connection_key_scope(CONN)], NEW)
        self.assertEqual(self._undo(saved).status_code, 204)
        self.assertEqual(load_keys()[connection_key_scope(CONN)], OLD)

    def test_failed_shared_key_save_keeps_the_old_shared_key(self) -> None:
        save_key("deepseek", OLD, URL)
        with self._fail_replacing("settings.json"):
            response = self.client.put("/api/keys/deepseek", json={"api_key": NEW, "base_url": URL})
        self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(load_keys()[api_key_scope("deepseek", URL)], OLD)

    def test_old_key_is_dropped_on_time_and_never_written_elsewhere(self) -> None:
        save_connection_key(CONN, OLD)
        with patch.object(key_undo, "HOLD_SECONDS", 0.05):
            saved = self._save(NEW)
            for timer in list(key_undo._timers.values()):
                timer.join(5)
        self.assertEqual(key_undo._held, {})
        self.assertEqual(self._undo(saved).status_code, 410)
        for path in settings_module.KEYS_PATH.parent.rglob("*"):
            if path.is_file():
                self.assertNotIn(OLD.encode(), path.read_bytes(), path.name)
