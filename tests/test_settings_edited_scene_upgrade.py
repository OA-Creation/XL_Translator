"""从 v32 以前升级：用户自己写、正在用的提示词，升级后仍然选中。"""
from __future__ import annotations

import json

import settings as settings_module
from core.engine_dispatcher import get_system_prompt
from settings import load_settings, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

MINE = "Les cotes restent en millimètres."


class EditedSceneUpgradeTests(IsolatedAppDataTestCase):
    def _upgrade(self, payload: dict):
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        settings_module.SETTINGS_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        save_settings(load_settings())
        return load_settings()

    def _pages_sending_mine(self, settings) -> list[str]:
        return [
            page for page in ("excel", "word", "cad")
            if MINE in get_system_prompt(settings, target_lang="fr", page_key=page)
        ]

    def test_an_edited_default_scene_stays_selected(self) -> None:
        saved = self._upgrade({
            "settings_version": 29, "excel_domain_preset": "无", "word_domain_preset": "同步工程场景",
            "word_domain_prompt_overrides": {"同步工程场景": {"fr": MINE}},
        })
        self.assertEqual(self._pages_sending_mine(saved), ["word"])
        self.assertTrue(saved.word_smart_context)

    def test_the_single_custom_prompt_of_an_older_file_reaches_every_page(self) -> None:
        saved = self._upgrade({"settings_version": 24, "domain_preset": "自定义", "custom_prompt": MINE})
        self.assertEqual(self._pages_sending_mine(saved), ["excel", "word", "cad"])

    def test_untouched_defaults_still_move_to_auto_detect(self) -> None:
        for version, payload in ((24, {"domain_preset": "同步工程场景"}), (29, {"excel_domain_preset": "无"}), (24, {})):
            saved = self._upgrade({"settings_version": version, **payload})
            for page in ("excel", "word", "cad"):
                self.assertTrue(getattr(saved, f"{page}_smart_context"), (payload, page))
                self.assertEqual(getattr(saved, f"{page}_domain_preset"), "无")
