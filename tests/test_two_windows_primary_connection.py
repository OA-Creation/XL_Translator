"""两个窗口同时保存模型连接：主用连接不能接上另一条连接的地址，否则密钥会发到那里去。"""

from __future__ import annotations

from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_LIGHT_REVIEW,
    ROLE_TRANSLATION,
    add_role_connection,
    list_role_connections,
    record_model_role_availability,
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
        for role in (ROLE_TRANSLATION, ROLE_CLEANER, ROLE_IMAGE, ROLE_LIGHT_REVIEW):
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

    def test_each_window_deleting_a_different_connection_keeps_the_last_address(self) -> None:
        for second_window_first in (True, False):
            with self.subTest(second_window_first=second_window_first):
                first, second = self._two_rows(ROLE_TRANSLATION)
                windows = [load_settings(), load_settings()]
                remove_role_connection(windows[0], ROLE_TRANSLATION, first)
                remove_role_connection(windows[1], ROLE_TRANSLATION, second)
                for window in reversed(windows) if second_window_first else windows:
                    save_settings(window)
                (row,) = load_settings().engine.connections
                self.assertEqual((row.provider, row.base_url, row.model), ("custom_openai", OWN, "m"))

    def test_a_follower_becomes_primary_while_the_other_window_edits(self) -> None:
        first, second = self._two_rows(ROLE_CLEANER)
        settings = load_settings()
        update_role_connection(
            settings, ROLE_CLEANER, second, connection_mode="follow", source_role=ROLE_TRANSLATION, model="mine"
        )
        update_role_connection(
            settings, ROLE_TRANSLATION, settings.engine.connections[0].id,
            provider="custom_openai", base_url="https://text.example/v1", model="text",
        )
        save_settings(settings)
        reordering, editing = load_settings(), load_settings()
        reorder_role_connections(reordering, ROLE_CLEANER, [second, first])
        update_role_connection(editing, ROLE_CLEANER, first, base_url=OTHER)
        save_settings(reordering)
        save_settings(editing)
        config = resolve_effective_model_config(load_settings(), ROLE_CLEANER, check_capability=False)
        self.assertEqual((config.base_url, config.model), ("https://text.example/v1", "mine"))
        self.assertEqual(list_role_connections(load_settings(), ROLE_CLEANER)[1].base_url, OTHER)

    def test_adding_and_testing_connections_at_the_same_time(self) -> None:
        first, second = self._two_rows(ROLE_TRANSLATION)
        reordering, testing, adding = load_settings(), load_settings(), load_settings()
        reorder_role_connections(reordering, ROLE_TRANSLATION, [second, first])
        record_model_role_availability(testing, ROLE_TRANSLATION, ok=True, message="ok", connection_id=first)
        third = add_role_connection(adding, ROLE_TRANSLATION, provider="custom_openai", base_url=OTHER, model="n").id
        for window in (testing, reordering, adding):
            save_settings(window)
        rows = load_settings().engine.connections
        self.assertEqual(self._cloud_target(ROLE_TRANSLATION), (second, OWN, "key-second"))
        self.assertEqual({row.id for row in rows}, {first, second, third})
        self.assertEqual({row.id: row.availability_status for row in rows}[second], "unknown")

    def test_one_window_alone_is_saved_as_before(self) -> None:
        """没有同时保存时不插手：本地主用照旧记着用途上的云端地址。"""
        settings = AppSettings()
        first = settings.engine.connections[0].id
        local = add_role_connection(settings, ROLE_TRANSLATION, provider="custom_openai", model="").id
        update_role_connection(settings, ROLE_TRANSLATION, local, connection_mode="local", provider="ollama", model="mine")
        update_role_connection(settings, ROLE_TRANSLATION, first, provider="custom_openai", base_url=OWN, model="m")
        save_settings(settings, replace_incompatible=True)
        window = load_settings()
        reorder_role_connections(window, ROLE_TRANSLATION, [local, first])
        save_settings(window)
        window = load_settings()
        remove_role_connection(window, ROLE_TRANSLATION, first)
        save_settings(window)
        engine = load_settings().engine
        self.assertEqual((engine.cloud_base_url, engine.connections[0].cloud_base_url), (OWN, OWN))
