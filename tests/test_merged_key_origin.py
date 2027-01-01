"""升级到 v44 合并审核时，导入来的密钥抄到新连接名下仍算导入来的，不会随「导出含密钥」传出去。"""
from __future__ import annotations

import json
from unittest.mock import patch

import settings as settings_module
from core.model_config import build_model_config_export_payload
from core.model_roles import ROLE_CLEANER, resolve_effective_model_config
from settings import AppSettings, load_imported_key_scopes, load_keys, load_settings, save_connection_key, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

REVIEW = {
    "source_role": "independent",
    "cloud_provider": "openai_compatible",
    "cloud_base_url": "https://relay.example/v1",
    "cloud_model": "gpt-5-vision",
}


class MergedKeyOriginTests(IsolatedAppDataTestCase):
    def _upgrade(self, origin: str, key: str = "sk-theirs", *, busy_marks: bool = False) -> AppSettings:
        """v43：统一与复核跟随审核，审核有自己的端点和密钥。"""
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        old = AppSettings.model_validate({
            "settings_version": 43,
            "cleaner_model_role": {"source_role": "pdf_review", "cloud_model": "gpt-5-mini"},
            "pdf_review_model_role": REVIEW,
        })
        save_connection_key(old.pdf_review_model_role.connections[0].id, key, origin=origin)
        settings_module.SETTINGS_PATH.write_text(json.dumps(old.model_dump(mode="json")), encoding="utf-8")
        if busy_marks:
            def locked(source, target) -> None:
                if target.name == settings_module.KEY_ORIGINS_FILENAME:
                    raise PermissionError(target)
                source.replace(target)

            with patch.object(settings_module, "replace_file", locked):
                load_settings()
        save_settings(load_settings())
        settings = load_settings()
        config = resolve_effective_model_config(settings, ROLE_CLEANER, check_capability=False)
        self.assertEqual(config.api_key, "sk-theirs")
        self.assertGreater([value.strip() for value in load_keys().values()].count("sk-theirs"), 1)
        return settings

    def _exported(self, settings: AppSettings) -> str:
        return json.dumps(build_model_config_export_payload(settings, include_api_key=True))

    def test_an_imported_key_is_not_exported_after_the_upgrade(self) -> None:
        self.assertNotIn("sk-theirs", self._exported(self._upgrade("imported")))

    def test_my_own_key_is_still_exported(self) -> None:
        self.assertIn("sk-theirs", self._exported(self._upgrade("local")))

    def test_my_own_key_with_a_pasted_space_is_still_exported(self) -> None:
        self.assertIn("sk-theirs", self._exported(self._upgrade("local", "sk-theirs ")))
        self.assertEqual(load_imported_key_scopes(), set())

    def test_marks_file_busy_during_the_upgrade(self) -> None:
        self.assertNotIn("sk-theirs", self._exported(self._upgrade("imported", busy_marks=True)))
