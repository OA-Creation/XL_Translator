"""从 v9.5.9（v29）升级：同一个场景给几种目标语言各改过一份的，每份都要留下。"""
from __future__ import annotations

import json

import settings as settings_module
from settings import load_settings, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

ENGLISH, FRENCH = "Write numbers with commas.", "Nombres avec des espaces."


class PromptLanguagesUpgradeTests(IsolatedAppDataTestCase):
    def _upgrade(self, overrides: dict, **fields: object):
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "settings_version": 29, "word_domain_preset": "资料管理场景", "word_target_lang": "fr",
            "word_domain_prompt_overrides": overrides, **fields,
        }
        settings_module.SETTINGS_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        save_settings(load_settings())
        return load_settings()

    def test_every_language_keeps_its_text_and_the_page_keeps_using_its_own(self) -> None:
        saved = self._upgrade({"资料管理场景": {"en": ENGLISH, "fr": FRENCH}})
        prompts = saved.word_domain_custom_prompts
        self.assertEqual({entry["_base"] for entry in prompts.values()}, {ENGLISH, FRENCH})
        self.assertEqual(prompts[saved.word_domain_preset]["_base"], FRENCH)

    def test_cad_page_uses_its_own_language(self) -> None:
        saved = self._upgrade({}, target_lang="en", cad_target_lang="fr", cad_domain_preset="资料管理场景",
                              cad_domain_prompt_overrides={"资料管理场景": {"en": ENGLISH, "fr": FRENCH}})
        self.assertEqual(saved.cad_domain_custom_prompts[saved.cad_domain_preset]["_base"], FRENCH)

    def test_the_general_text_next_to_one_language_is_kept_too(self) -> None:
        for lang, chosen in (("fr", FRENCH), ("de", ENGLISH)):
            saved = self._upgrade({"资料管理场景": {"fr": FRENCH, "_base": ENGLISH}}, word_target_lang=lang)
            prompts = saved.word_domain_custom_prompts
            self.assertEqual({entry["_base"] for entry in prompts.values()}, {ENGLISH, FRENCH})
            self.assertEqual(prompts[saved.word_domain_preset]["_base"], chosen)

    def test_one_text_keeps_its_plain_name(self) -> None:
        saved = self._upgrade({"资料管理场景": {"en": ENGLISH, "fr": ENGLISH}})
        self.assertEqual(list(saved.word_domain_custom_prompts.values()), [{"_base": ENGLISH}])
        self.assertNotIn("（en）", saved.word_domain_preset)
