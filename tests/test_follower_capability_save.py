"""换文本翻译的服务商时，跟随它的用途不能连带把这次保存拒掉。

v44 起「图像翻译审核」并入「统一与复核」：统一与复核默认跟随文本翻译，逐页审核用它的
主用连接。把文本翻译换成看不了图的服务商或本地模型时，统一与复核的文字用途照常可用；
只有 PDF 逐页审核用不了，开始任务前说明这次会跳过审核、译文照常输出。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from api.surfaces import get_surface
from api.task_contracts import REASON_PDF_REVIEW_NO_IMAGE_INPUT, TaskInputError, TaskOptions
from core.model_roles import ROLE_PDF_REVIEW, resolve_effective_model_config
from settings import load_settings, save_settings, set_cloud_provider_config

TOKEN = "test-token"


class FollowerCapabilitySaveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        for item in (
            patch.object(settings_module, "APP_DATA_DIR", root),
            patch.object(settings_module, "KEYS_PATH", root / "keys.json"),
            patch.object(settings_module, "SETTINGS_PATH", root / "settings.json"),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.client = TestClient(create_app(auth_token=TOKEN))
        self.client.headers.update({"X-Translator-Token": TOKEN})
        self.addCleanup(self.client.close)

    def _roles(self) -> dict:
        response = self.client.get("/api/models/roles")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["roles"]

    def _save_translation(self, body: dict) -> dict:
        primary = self._roles()["translation"]["connections"][0]
        response = self.client.put(
            f"/api/models/roles/translation/connections/{primary['id']}",
            json={"source_role": "independent", "label": "", **body},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _switch_translation_to(self, provider: str, model: str) -> None:
        self._save_translation(
            {"connection_mode": "cloud", "provider": provider, "model": model, "api_mode": "auto"}
        )

    def test_fresh_install_cleaner_follows_translation_and_review_mirrors_it(self) -> None:
        roles = self._roles()
        # 逐页审核没有自己的设置卡，用轻度复核或统一与复核的。
        self.assertEqual(set(roles), {"translation", "cleaner", "image", "light_review"})
        cleaner = roles["cleaner"]
        self.assertEqual(cleaner["connections"][0]["connection_mode"], "follow")
        self.assertEqual(cleaner["connections"][0]["source_role"], "translation")
        self.assertEqual(cleaner["config_problem"], "")
        stored = load_settings()
        self.assertEqual(
            [conn.id for conn in stored.pdf_review_model_role.connections],
            [conn.id for conn in stored.cleaner_model_role.connections],
        )

    def test_text_only_provider_saves_and_keeps_cleaner_usable(self) -> None:
        self._switch_translation_to("claude", "claude-text-model")
        stored = load_settings()
        self.assertEqual(stored.engine.cloud_provider, "claude")
        self.assertEqual(stored.engine.connections[0].provider, "claude")
        roles = self._roles()
        self.assertEqual(roles["translation"]["provider"], "claude")
        self.assertEqual(roles["translation"]["config_problem"], "")
        # 统一用词、疑难重译、记忆库清洗只要文字：跟随看不了图的服务商没有问题。
        self.assertEqual(roles["cleaner"]["config_problem"], "")

    def test_local_translation_saves_and_keeps_cleaner_usable(self) -> None:
        self._save_translation(
            {
                "connection_mode": "local",
                "provider": "ollama",
                "model": "qwen2.5:7b",
                "base_url": "http://127.0.0.1:11434/v1",
            }
        )
        stored = load_settings()
        self.assertEqual(stored.engine.connections[0].connection_mode, "local")
        roles = self._roles()
        self.assertEqual(roles["translation"]["mode"], "local")
        self.assertEqual(roles["cleaner"]["config_problem"], "")

    def test_other_saves_keep_working_after_a_text_only_switch(self) -> None:
        self._switch_translation_to("claude", "claude-text-model")
        response = self.client.put("/api/settings", json={"theme": "dark"})
        self.assertEqual(response.status_code, 200, response.text)
        self._switch_translation_to("claude", "claude-text-model-2")
        self.assertEqual(load_settings().engine.cloud_model, "claude-text-model-2")
        throughput = self.client.get("/api/models/throughput/pdf_review")
        self.assertEqual(throughput.status_code, 200, throughput.text)

    def test_giving_cleaner_its_own_vision_model_moves_review_with_it(self) -> None:
        self._switch_translation_to("claude", "claude-text-model")
        cleaner_row = self._roles()["cleaner"]["connections"][0]
        response = self.client.put(
            f"/api/models/roles/cleaner/connections/{cleaner_row['id']}",
            json={
                "connection_mode": "cloud",
                "source_role": "independent",
                "provider": "custom_openai",
                "model": "vision-model",
                "base_url": "https://vision.example/v1",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["config_problem"], "")
        review = resolve_effective_model_config(load_settings(), ROLE_PDF_REVIEW, check_capability=False)
        self.assertEqual((review.provider, review.model), ("custom_openai", "vision-model"))
        self.assertEqual(self._roles()["translation"]["provider"], "claude")

    def test_deepseek_and_compatible_providers_keep_cleaner_usable(self) -> None:
        for provider, model in (("deepseek", "deepseek-flash"), ("zhipu", "glm-vision"), ("dashscope", "qwen-vl")):
            with self.subTest(provider=provider):
                self._switch_translation_to(provider, model)
                cleaner = self._roles()["cleaner"]
                self.assertEqual(cleaner["config_problem"], "")
                self.assertEqual(cleaner["connections"][0]["connection_mode"], "follow")

    def test_review_has_no_editable_role_any_more(self) -> None:
        cleaner_row = self._roles()["cleaner"]["connections"][0]
        response = self.client.put(
            f"/api/models/roles/pdf_review/connections/{cleaner_row['id']}",
            json={
                "connection_mode": "cloud",
                "source_role": "independent",
                "provider": "claude",
                "model": "claude-text-model",
            },
        )
        self.assertEqual(response.status_code, 404)

    def test_deleting_a_connection_is_not_blocked_by_an_unavailable_follower(self) -> None:
        self._switch_translation_to("claude", "claude-text-model")
        added = self.client.post(
            "/api/models/roles/translation/connections",
            json={"label": "备用", "provider": "claude", "model": "claude-text-model"},
        )
        self.assertEqual(added.status_code, 200, added.text)
        backup = added.json()["connections"][1]["id"]
        response = self.client.delete(f"/api/models/roles/translation/connections/{backup}")
        self.assertEqual(response.status_code, 200, response.text)

    def _pdf_ready_settings(self):
        settings = load_settings()
        settings.pdf.target_lang = "en"
        image_role = settings.image_model_role
        image_role.cloud_provider = "custom_openai"
        set_cloud_provider_config(
            image_role,
            "custom_openai",
            cloud_model="mock-image-model",
            cloud_base_url="https://image.example/v1",
        )
        return settings

    def test_pdf_task_offers_to_skip_review_when_the_model_cannot_read_images(self) -> None:
        self._switch_translation_to("claude", "claude-text-model")
        settings = self._pdf_ready_settings()
        settings.pdf.review_enabled = True
        with (
            patch.dict("core.image_requests.PROVIDER_IMAGE_FORMATS", {"claude": "unwired_format"}),
            patch("core.model_roles.get_key", return_value="secret"),
            self.assertRaises(TaskInputError) as caught,
        ):
            get_surface("pdf").validate_preflight(
                files=[object()], settings=settings, options=TaskOptions()
            )
        self.assertEqual(caught.exception.reason, REASON_PDF_REVIEW_NO_IMAGE_INPUT)
        self.assertIn("跳过逐页审核", str(caught.exception))
        self.assertIn("译文照常输出", str(caught.exception))
        # 用户选「跳过审核，直接开始」：这一次不审核，能开始。
        with (
            patch.dict("core.image_requests.PROVIDER_IMAGE_FORMATS", {"claude": "unwired_format"}),
            patch("core.model_roles.get_key", return_value="secret"),
        ):
            get_surface("pdf").validate_preflight(
                files=[object()], settings=settings, options=TaskOptions(allow_skip_pdf_review=True)
            )
        self.assertFalse(settings.pdf.review_enabled)

    def test_pdf_task_with_a_local_cleaner_also_offers_to_skip_review(self) -> None:
        self._save_translation(
            {
                "connection_mode": "local",
                "provider": "ollama",
                "model": "qwen2.5:7b",
                "base_url": "http://127.0.0.1:11434/v1",
            }
        )
        settings = self._pdf_ready_settings()
        settings.pdf.review_enabled = True
        with patch("core.model_roles.get_key", return_value="secret"), self.assertRaises(
            TaskInputError
        ) as caught:
            get_surface("pdf").validate_preflight(
                files=[object()], settings=settings, options=TaskOptions()
            )
        self.assertEqual(caught.exception.reason, REASON_PDF_REVIEW_NO_IMAGE_INPUT)
        self.assertIn("本地模型", str(caught.exception))

    def test_pdf_task_without_review_is_not_affected(self) -> None:
        self._switch_translation_to("claude", "claude-text-model")
        settings = self._pdf_ready_settings()
        settings.pdf.review_enabled = False
        save_settings(settings)
        with patch("core.model_roles.get_key", return_value="secret"):
            get_surface("pdf").validate_preflight(
                files=[object()], settings=load_settings(), options=TaskOptions()
            )


if __name__ == "__main__":
    unittest.main()
