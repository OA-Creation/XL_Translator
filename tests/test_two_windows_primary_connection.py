"""两个窗口同时保存模型连接：主用连接不能接上另一条连接的地址，否则密钥会发到那里去。"""

from __future__ import annotations

from core.model_roles import (
    ROLE_CLEANER,
    ROLE_TRANSLATION,
    add_role_connection,
    list_role_connections,
    remove_role_connection,
    reorder_role_connections,
    resolve_effective_model_config,
    update_role_connection,
)
from settings import AppSettings, delete_all_keys, load_settings, save_connection_key, save_settings
from tests.test_settings_concurrent_updates import IsolatedSettingsFileTestCase

OWN = "https://own.example/v1"
OTHER = "https://other.example/v1"


class TwoWindowsPrimaryConnectionTests(IsolatedSettingsFileTestCase):
    def _two_rows(self, role: str, mode: str = "cloud", address: str = OWN) -> tuple[str, str]:
        save_settings(AppSettings(), replace_incompatible=True)
        delete_all_keys()
        settings = AppSettings()
        first = list_role_connections(settings, role)[0].id
        second = add_role_connection(settings, role, provider="custom_openai", model="m").id
        for row in (first, second):
            update_role_connection(
                settings, role, row, connection_mode="cloud", provider="custom_openai", base_url=address, model="m"
            )
            if mode == "local":
                update_role_connection(settings, role, row, connection_mode="local", provider="ollama", model="mine")
            if mode == "subscription":
                update_role_connection(settings, role, row, connection_mode="subscription", sub_provider="chatgpt")
            save_connection_key(row, f"key-{'first' if row == first else 'second'}")
        save_settings(settings, replace_incompatible=True)
        return first, second

    def _cloud_target(self, role: str) -> tuple[str, str, str]:
        """主用连接换回云端后，请求会发到哪里、带哪把密钥。"""
        settings = load_settings()
        row = list_role_connections(settings, role)[0]
        if row.connection_mode != "cloud":
            update_role_connection(settings, role, row.id, connection_mode="cloud")
        config = resolve_effective_model_config(settings, role, check_capability=False)
        return config.connection_id, config.base_url, config.api_key

    def test_reordering_while_the_other_window_changes_the_address(self) -> None:
        for role in (ROLE_TRANSLATION, ROLE_CLEANER):
            for mode, address in (("cloud", OWN), ("local", OWN), ("local", ""), ("subscription", OWN), ("subscription", "")):
                for reorder_last in (True, False):
                    with self.subTest(role=role, mode=mode, address=address, reorder_last=reorder_last):
                        first, second = self._two_rows(role, mode, address)
                        reordering, editing = load_settings(), load_settings()
                        reorder_role_connections(reordering, role, [second, first])
                        update_role_connection(
                            editing, role, first, connection_mode="cloud", provider="custom_openai", base_url=OTHER
                        )
                        for window in (editing, reordering) if reorder_last else (reordering, editing):
                            save_settings(window)
                        self.assertEqual(self._cloud_target(role), (second, address, "key-second"))

    def test_deleting_the_primary_while_the_other_window_edits_it(self) -> None:
        for mode, address in (("cloud", OWN), ("local", OWN), ("local", "")):
            for delete_last in (True, False):
                with self.subTest(mode=mode, address=address, delete_last=delete_last):
                    first, second = self._two_rows(ROLE_TRANSLATION, mode, address)
                    deleting, editing = load_settings(), load_settings()
                    remove_role_connection(deleting, ROLE_TRANSLATION, first)
                    update_role_connection(
                        editing, ROLE_TRANSLATION, first,
                        connection_mode="cloud", provider="custom_openai", base_url=OTHER,
                    )
                    for window in (editing, deleting) if delete_last else (deleting, editing):
                        save_settings(window)
                    self.assertEqual(self._cloud_target(ROLE_TRANSLATION), (second, address, "key-second"))

    def test_a_change_to_the_uses_address_alone_still_counts(self) -> None:
        """只改用途上的地址（不经连接列表）的调用方，主用没换时照旧生效。"""
        first, _second = self._two_rows(ROLE_TRANSLATION)
        window, other = load_settings(), load_settings()
        other.source_lang = "fr"
        save_settings(other)
        window.engine.cloud_base_url = OTHER
        window.engine.cloud_provider_configs["custom_openai"].cloud_base_url = OTHER
        save_settings(window)
        self.assertEqual(self._cloud_target(ROLE_TRANSLATION), (first, OTHER, "key-first"))
        self.assertEqual(load_settings().source_lang, "fr")

    def test_edits_to_the_same_primary_merge_field_by_field(self) -> None:
        first, _second = self._two_rows(ROLE_TRANSLATION)
        address, model = load_settings(), load_settings()
        update_role_connection(address, ROLE_TRANSLATION, first, base_url=OTHER)
        update_role_connection(model, ROLE_TRANSLATION, first, model="newer")
        save_settings(address)
        save_settings(model)
        self.assertEqual(self._cloud_target(ROLE_TRANSLATION), (first, OTHER, "key-first"))
        self.assertEqual(load_settings().engine.cloud_model, "newer")
