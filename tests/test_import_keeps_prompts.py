"""导入翻译参数不能弄丢自己写的提示词。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from api.app import create_app
from core.document_config import build_document_config_export_payload
from settings import AppSettings, load_settings, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

NAME = "我的合同"
MINE = {NAME: {"_base": "金额照抄，不换算。"}}
THEIRS = {"_base": "同事的写法。"}
PAGES = ("excel", "word", "cad")


class ImportKeepsPromptsTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self._save(MINE)

    def _save(self, prompts: dict) -> None:
        save_settings(AppSettings.model_validate({
            **load_settings().model_dump(),
            **{f"{page}_domain_custom_prompts": dict(prompts) for page in PAGES},
            **{f"{page}_domain_preset": NAME for page in PAGES},
            "extensions": {"text": {"prompt": "只译正文。", "domain_custom_prompts": dict(prompts), "domain_preset": NAME}},
        }))

    def _file(self, prompts: dict, preset: str) -> dict:
        return build_document_config_export_payload(AppSettings.model_validate({
            "word_target_lang": "de",
            **{f"{page}_domain_custom_prompts": prompts for page in PAGES},
            **{f"{page}_domain_preset": preset for page in PAGES},
            "extensions": {"text": {"target_lang": "de", "domain_custom_prompts": prompts, "domain_preset": preset}},
        }))

    def _import(self, document: dict) -> dict[str, tuple[dict, str]]:
        """导入后每个页面的 (补充要求, 选中的那条)。"""
        response = self.client.post("/api/document-config/import", json=document)
        self.assertEqual(response.status_code, 200, response.text)
        saved = load_settings()
        text = saved.extensions["text"]
        # 对照：文件里的其他设置照常生效。
        self.assertEqual((saved.word_target_lang, text.target_lang), ("de", "de"))
        return {
            **{p: (getattr(saved, f"{p}_domain_custom_prompts"), getattr(saved, f"{p}_domain_preset")) for p in PAGES},
            "text": (text.domain_custom_prompts, text.domain_preset),
        }

    def _check(self, document: dict, prompts: dict, preset: str) -> None:
        # 同一份文件导入两次，不会越攒越多。
        for _ in range(2):
            for page, got in self._import(document).items():
                with self.subTest(page):
                    self.assertEqual(got, (prompts, preset))

    def test_a_file_without_prompts_removes_none_of_mine(self) -> None:
        self._check(self._file({}, "无"), MINE, "无")
        self.assertEqual(load_settings().extensions["text"].prompt, "只译正文。")

    def test_same_name_other_text_keeps_mine_and_selects_the_one_from_the_file(self) -> None:
        drawing = {"图纸": {"_base": "图号不译。"}}
        self._check(
            self._file({NAME: THEIRS, **drawing}, NAME),
            {**MINE, f"{NAME} (2)": THEIRS, **drawing}, f"{NAME} (2)",
        )

    def test_same_name_same_text_adds_nothing(self) -> None:
        self._check(self._file(MINE, NAME), MINE, NAME)

    def test_a_number_in_use_is_skipped(self) -> None:
        mine = {**MINE, f"{NAME} (2)": {"_base": "我的第二条。"}}
        self._save(mine)
        in_file = {NAME: THEIRS, f"{NAME} (3)": {"_base": "同事的第三条。"}}
        self._check(self._file(in_file, NAME), {**mine, **in_file, **MINE, f"{NAME} (4)": THEIRS}, f"{NAME} (4)")

    def test_my_choice_stays_when_the_file_has_none(self) -> None:
        document = self._file({NAME: THEIRS}, NAME)
        for page in PAGES:
            del document["document"][f"{page}_domain_preset"]
        del document["document"]["extensions"]["text"]["domain_preset"]
        self._check(document, {**MINE, f"{NAME} (2)": THEIRS}, NAME)
