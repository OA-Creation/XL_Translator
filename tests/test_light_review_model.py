"""轻度复核模型：没设置过时跟随文本翻译，用不了时逐页审核改用统一与复核。"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from core.formats.pdf.pdf_page_text_list import _reader_configs
from core.formats.pdf.pdf_review import REVIEW_VISION_FALLBACK_NOTE
from core.image_input_check import IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN, IMAGE_INPUT_YES, set_image_input_verdict
from core.model_api_identity import task_api_context_for_page
from core.model_config import build_model_config_export_payload
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_LIGHT_REVIEW,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    resolve_effective_model_config,
    review_role_in_use,
)
from settings import get_connection_scoped_key, load_settings, save_connection_key, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.image_probe_reader import read_probe_png

ROLES = "/api/models/roles"
TEXT = {"provider": "custom_openai", "model": "text-model", "base_url": "https://text.example/v1"}
STRONG = {"provider": "custom_openai", "model": "strong-model", "base_url": "https://strong.example/v1"}
CHEAP = {"provider": "custom_openai", "model": "cheap-model", "base_url": "https://cheap.example/v1"}
OWN = {"connection_mode": "cloud", "source_role": "independent"}
FOLLOW = {"connection_mode": "follow", "source_role": "translation"}


class LightReviewModelTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        switch = patch("core.light_review.LIGHT_REVIEW_IN_USE", True)
        switch.start()
        self.addCleanup(switch.stop)
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self._put(ROLE_TRANSLATION, {**TEXT, **OWN, "api_key": "sk-text"})
        self._put(ROLE_CLEANER, {**STRONG, **OWN, "api_key": "sk-strong"})

    def _roles(self) -> dict:
        return self.client.get(ROLES).json()["roles"]

    def _put(self, role: str, body: dict, connection: str = "") -> dict:
        connection = connection or self._roles()[role]["connections"][0]["id"]
        response = self.client.put(f"{ROLES}/{role}/connections/{connection}", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _used(self, role: str = ROLE_PDF_REVIEW, settings=None, connection: str = "") -> tuple[str, str, str]:
        config = resolve_effective_model_config(
            settings or load_settings(), role, connection_id=connection, check_capability=False
        )
        return config.model, config.base_url, config.api_key

    def _verdict(self, result: str, role: str = ROLE_TRANSLATION) -> None:
        settings = load_settings()
        set_image_input_verdict(settings, resolve_effective_model_config(settings, role), result, "", "2026-12-24")
        save_settings(settings)

    TEXT_USED = ("text-model", "https://text.example/v1", "sk-text")
    STRONG_USED = ("strong-model", "https://strong.example/v1", "sk-strong")
    CHEAP_USED = ("cheap-model", "https://cheap.example/v1", "sk-cheap")

    # ── 没设置过 ──
    def test_never_set_it_follows_translation_with_its_model_name(self) -> None:
        self.assertEqual(self._used(ROLE_LIGHT_REVIEW), self.TEXT_USED)
        self.assertEqual(self._used(), self.TEXT_USED)
        self.assertEqual(self._used(ROLE_CLEANER), self.STRONG_USED)
        # 换了翻译模型，它跟着换；自己那一栏一直是空的。
        self._put(ROLE_TRANSLATION, {**TEXT, **OWN, "model": "text-2"})
        self.assertEqual(self._used()[0], "text-2")
        light = self._roles()[ROLE_LIGHT_REVIEW]
        self.assertEqual((light["model"], light["connections"][0]["own_model"]), ("text-2", ""))
        self.assertEqual(light["source_role_options"], ["independent", "translation"])
        self.assertFalse(light["supports_local"])

    def test_translation_may_itself_follow_the_cleaner(self) -> None:
        self._put(ROLE_TRANSLATION, {"connection_mode": "follow", "source_role": "cleaner", "model": "text-3"})
        self.assertEqual(self._used(), ("text-3", *self.STRONG_USED[1:]))
        self.assertEqual(self._roles()[ROLE_LIGHT_REVIEW]["config_problem"], "")

    def test_only_the_page_review_moved(self) -> None:
        # 看图读字仍按文本翻译、统一与复核的顺序问，不因为轻度复核少问一个。
        self.assertEqual([config.model for _label, config in _reader_configs(load_settings())],
                         ["text-model", "strong-model"])

    def test_until_it_is_switched_on_the_cleaner_reviews_and_no_key_is_read(self) -> None:
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        with patch("core.light_review.LIGHT_REVIEW_IN_USE", False):
            self.assertEqual((self._used(), self._used(ROLE_LIGHT_REVIEW)), (self.STRONG_USED, self.CHEAP_USED))
            with patch("settings.load_keys", side_effect=AssertionError("read")):
                load_settings()

    def test_a_key_file_that_cannot_be_read_for_a_moment(self) -> None:
        with patch("settings.load_keys", return_value={}):
            save_settings(load_settings())
            self.assertEqual(self._used()[0], "strong-model")
        # 那一刻存进文件的副本不留下来：每次读设置都会重新选。
        self.assertEqual(self._used(), self.TEXT_USED)

    def test_a_reopened_task_uses_the_models_set_now(self) -> None:
        old = load_settings().model_dump()
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        now = load_settings()
        # 与 core/formats/pdf/pdf_reopen.py 的 settings() 相同：只有页面设置取当时存下的。
        reopened = type(now).model_validate({**now.model_dump(), "pdf": old["pdf"]})
        self.assertEqual(self._used(settings=reopened), self.CHEAP_USED)

    # ── 自己设置 ──
    def test_own_model_name_and_own_connection(self) -> None:
        self._put(ROLE_LIGHT_REVIEW, {**FOLLOW, "model": "text-mini"})
        self.assertEqual(self._used(), ("text-mini", *self.TEXT_USED[1:]))
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        self.assertEqual(self._used(), self.CHEAP_USED)
        self.assertEqual((self._used(ROLE_TRANSLATION), self._used(ROLE_CLEANER)), (self.TEXT_USED, self.STRONG_USED))
        settings = load_settings()
        self.assertEqual(resolve_effective_model_config(settings, ROLE_PDF_REVIEW).label, "轻度复核模型")

    def test_backup_connections_come_along(self) -> None:
        pool = f"{ROLES}/{ROLE_LIGHT_REVIEW}/connections"
        self.client.post(pool, json={**CHEAP, "api_key": "sk-cheap"})
        settings = load_settings()
        first, backup = settings.pdf_review_model_role.connections
        self.assertEqual((self._used(connection=first.id), self._used(connection=backup.id)),
                         (self.TEXT_USED, self.CHEAP_USED))
        self.client.post(f"{pool}/reorder", json={"ordered_ids": [backup.id, first.id]})
        self.assertEqual(self._used(), self.CHEAP_USED)
        # 降为备用的那条仍跟随文本翻译，模型名也是翻译的，不借新主用的。
        for role in (ROLE_LIGHT_REVIEW, ROLE_PDF_REVIEW):
            self.assertEqual(self._used(role, connection=first.id), self.TEXT_USED)
        added = self.client.post(pool, json={**FOLLOW, "model": ""})
        self.assertEqual(added.status_code, 200, added.text)
        newest = load_settings().light_review_model_role.connections[-1].id
        self.assertEqual(self._used(ROLE_LIGHT_REVIEW, connection=newest), self.TEXT_USED)

    def _start_context(self):
        settings = load_settings()
        settings.pdf.translation_route = "auto"
        settings.pdf.review_enabled = True
        settings.image_model_role.source_role = "independent"
        settings.image_model_role.cloud_provider = "custom_openai"
        settings.image_model_role.cloud_base_url = "https://image.example/v1"
        return task_api_context_for_page(settings, "pdf_translate")

    def test_a_backup_that_cannot_review_does_not_stop_the_task(self) -> None:
        for role in (ROLE_LIGHT_REVIEW, ROLE_CLEANER):
            with self.subTest(role):
                pool = f"{ROLES}/{role}/connections"
                old = self._roles()[role]["connections"][0]["id"]
                self.client.post(pool, json={**CHEAP, "api_key": "sk-cheap"})
                new = self._roles()[role]["connections"][1]["id"]
                self.client.post(f"{pool}/reorder", json={"ordered_ids": [new, old]})
                if role == ROLE_CLEANER:
                    self._put(ROLE_CLEANER, {"connection_mode": "local", "source_role": "independent",
                                             "provider": "ollama", "model": "qwen"}, old)
                    self._verdict(IMAGE_INPUT_NO, ROLE_LIGHT_REVIEW)
                else:
                    self._put(ROLE_TRANSLATION, {"connection_mode": "local", "source_role": "independent",
                                                 "provider": "ollama", "model": "qwen"})
                self.assertEqual(self._start_context().model_snapshot[ROLE_PDF_REVIEW]["model"], "cheap-model")
                self.assertEqual([conn.id for conn in load_settings().pdf_review_model_role.connections], [new])
                self.assertEqual(len(self._roles()[role]["connections"]), 2)

    def test_provider_change_keeps_each_key_with_its_provider(self) -> None:
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        self._put(ROLE_LIGHT_REVIEW, {"provider": "openai", "model": "x", "base_url": "https://b.example/v1", **OWN})
        self.assertEqual(self._used(ROLE_LIGHT_REVIEW)[2], "")
        # 没有密钥就还没设置好：逐页审核先用统一与复核。
        self.assertEqual(self._used(), self.STRONG_USED)
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN})
        self.assertEqual(self._used(), self.CHEAP_USED)

    # ── 用不了时改用统一与复核 ──
    def test_a_model_that_cannot_read_images_hands_over_to_the_cleaner(self) -> None:
        for result, expected in ((IMAGE_INPUT_NO, self.STRONG_USED), (IMAGE_INPUT_UNSEEN, self.STRONG_USED),
                                 (IMAGE_INPUT_YES, self.TEXT_USED)):
            with self.subTest(result):
                self._verdict(result)
                self.assertEqual(self._used(), expected)
                self.assertEqual(self._roles()[ROLE_LIGHT_REVIEW]["image_input"], result)
        # 换了翻译模型，旧结论不再算数。
        self._verdict(IMAGE_INPUT_NO)
        self._put(ROLE_TRANSLATION, {**TEXT, **OWN, "model": "text-2"})
        self.assertEqual(self._used()[0], "text-2")

    def test_a_running_task_keeps_the_model_it_started_with(self) -> None:
        task = load_settings()
        self._verdict(IMAGE_INPUT_NO)
        self.assertEqual((self._used(settings=task), self._used()), (self.TEXT_USED, self.STRONG_USED))

    def test_local_translation_uses_the_cleaner(self) -> None:
        self._put(ROLE_TRANSLATION, {"connection_mode": "local", "source_role": "independent",
                                     "provider": "ollama", "model": "qwen"})
        self.assertEqual(self._used(), self.STRONG_USED)
        self.assertEqual(self._roles()[ROLE_LIGHT_REVIEW]["image_input"], "no")

    # ── 旧文件、旧版软件 ──
    def test_a_file_from_an_older_app_and_back(self) -> None:
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        stored = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        stored.pop("light_review_model_role")  # 旧版软件存过一次：它不认识这一节
        stored["pdf_review_model_role"] = stored["cleaner_model_role"]
        settings_module.SETTINGS_PATH.write_text(json.dumps(stored), encoding="utf-8")
        self.assertEqual(self._used(ROLE_LIGHT_REVIEW), self.TEXT_USED)
        self.assertEqual((self._used(ROLE_TRANSLATION), self._used(ROLE_CLEANER)), (self.TEXT_USED, self.STRONG_USED))
        # 留下的旧密钥不能接到后来填的另一家；中间由后台先存过一次也一样。
        old_app_file = settings_module.SETTINGS_PATH.read_text(encoding="utf-8")
        old_app_keys = settings_module.KEYS_PATH.read_text(encoding="utf-8")
        for background_first in (False, True):
            for provider in ("openai", "custom_openai"):
                with self.subTest(provider, background_first=background_first):
                    settings_module.SETTINGS_PATH.write_text(old_app_file, encoding="utf-8")
                    settings_module.KEYS_PATH.write_text(old_app_keys, encoding="utf-8")
                    if background_first:
                        self.assertTrue(settings_module.update_settings_atomically(lambda _current: True))
                    self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "provider": provider, "base_url": "https://new.example/v1"})
                    self.assertEqual(self._used(ROLE_LIGHT_REVIEW)[2], "")

    def test_the_first_save_after_the_update_keeps_the_key_just_entered(self) -> None:
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        exported = build_model_config_export_payload(load_settings(), include_api_key=True)
        light_id = load_settings().light_review_model_role.connections[0].id
        stored = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        stored.pop("light_review_model_role")
        for leftover in (False, True):  # 旧密钥是不是还留着
            for route in ("put", "import"):
                with self.subTest(route, leftover=leftover):
                    settings_module.SETTINGS_PATH.write_text(json.dumps(stored), encoding="utf-8")
                    save_connection_key(light_id, "sk-old" if leftover else "")
                    if route == "import":
                        response = self.client.post("/api/model-config/import", json=exported)
                        self.assertEqual(response.status_code, 200, response.text)
                    else:
                        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
                    self.assertEqual(self._used(ROLE_LIGHT_REVIEW), self.CHEAP_USED)

    # ── 导入导出 ──
    def test_export_and_import(self) -> None:
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        plain = build_model_config_export_payload(load_settings())
        self.assertNotIn("sk-", json.dumps(plain))
        with_keys = build_model_config_export_payload(load_settings(), include_api_key=True)
        # 给旧版软件看的「审核」一节还是统一与复核，和以前一样。
        self.assertEqual(plain["model_profiles"]["pdf_review"]["cloud"]["model"], "strong-model")

        self._put(ROLE_LIGHT_REVIEW, {**FOLLOW, "model": ""})
        light_id = load_settings().light_review_model_role.connections[0].id
        save_connection_key(light_id, "")
        self.assertEqual(self._used(), self.TEXT_USED)
        response = self.client.post("/api/model-config/import", json=with_keys)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._used(), self.CHEAP_USED)
        # 旧版导出的文件里没有轻度复核：本机设过的不动。
        plain["model_profiles"].pop("light_review")
        self.assertEqual(self.client.post("/api/model-config/import", json=plain).status_code, 200)
        self.assertEqual(self._used(), self.CHEAP_USED)

    # ── 测试连接 ──
    def _test(self, role: str, reads: bool) -> dict:
        def answer(_client, *, model_config, instructions, user_text, images):
            return read_probe_png(Path(images[0]).read_bytes()) if reads else "ok"

        from core.connectivity_check import ConnectivityResult

        with (
            patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient.read_images", answer),
            patch("api.routes.models.check_connectivity", return_value=ConnectivityResult(True, "ok", "")),
        ):
            response = self.client.post(f"/api/models/connectivity/{role}", json={})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_testing_the_light_model_counts_for_the_page_review(self) -> None:
        self.assertTrue(self._test(ROLE_LIGHT_REVIEW, reads=True)["ok"])
        settings = load_settings()
        self.assertEqual(settings.light_review_model_role.availability_status, "available")
        self.assertEqual(settings.pdf_review_model_role.availability_status, "available")
        self.assertEqual(settings.engine.availability_status, "unknown")
        self.assertFalse(self._test(ROLE_LIGHT_REVIEW, reads=False)["ok"])
        self.assertEqual(review_role_in_use(load_settings()), ROLE_CLEANER)

    def test_testing_the_cleaner_reads_its_own_model(self) -> None:
        result = self._test(ROLE_CLEANER, reads=True)
        self.assertIn(REVIEW_VISION_FALLBACK_NOTE, result["message"])
        roles = self._roles()
        self.assertEqual((roles[ROLE_CLEANER]["image_input"], roles[ROLE_LIGHT_REVIEW]["image_input"]), ("yes", ""))

    # ── 同一条连接上的请求数 ──
    def test_two_roles_on_one_connection_share_one_limit(self) -> None:
        context = self._start_context()
        groups = context.role_groups
        self.assertEqual(groups[ROLE_PDF_REVIEW], groups[ROLE_TRANSLATION])
        self.assertEqual(len(context.api_groups), 2)
        self.assertEqual(context.model_snapshot[ROLE_PDF_REVIEW]["model"], "text-model")

    def test_keys_are_stored_on_its_own_connection(self) -> None:
        self._put(ROLE_LIGHT_REVIEW, {**CHEAP, **OWN, "api_key": "sk-cheap"})
        light = load_settings().light_review_model_role.connections[0]
        self.assertEqual(get_connection_scoped_key(light.id, light.provider), "sk-cheap")
        self.assertNotIn("sk-cheap", settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
