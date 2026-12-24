"""没配模型就点开始：拦截要带稳定的 reason，界面才能放「去设置」（界面走查 B10）。

以前这几条拦截只有一句中文，reason 是通用的 invalid_input，界面认不出来，弹窗只能
给一个「知道了」，用户得自己找到「设置 › 模型服务」。
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.app import create_app
from api.surfaces import get_surface
from api.surfaces import pdf as pdf_surface
from api.task_contracts import (
    REASON_IMAGE_MODEL_MISSING,
    REASON_PDF_REVIEW_MODEL_MISSING,
    REASON_TRANSLATION_MODEL_MISSING,
    TaskInputError,
    TaskOptions,
)
from api.task_manager import TranslationTaskManager
from core.file_scanner import FileItem
from core.model_roles import ROLE_PDF_REVIEW, ModelRoleConfigError
from settings import AppSettings, set_cloud_provider_config
from tests.app_data_isolation import IsolatedAppDataTestCase


def _no_model_settings() -> AppSettings:
    settings = AppSettings(target_lang="en")
    settings.engine.mode = "cloud"
    settings.engine.cloud_provider = "custom_openai"
    set_cloud_provider_config(settings.engine, "custom_openai", cloud_model="", cloud_base_url="")
    return settings


class StartBlockedModelReasonTests(IsolatedAppDataTestCase):
    def test_text_surfaces_tag_missing_translation_model(self) -> None:
        for surface in ("excel", "word", "cad"):
            with self.subTest(surface=surface), patch(
                "api.surfaces.cad.probe_status", return_value={"enabled": True}
            ):
                with self.assertRaises(TaskInputError) as caught:
                    get_surface(surface).validate_preflight(
                        files=[FileItem(path=Path(f"a.{'dxf' if surface == 'cad' else 'xlsx'}"), name="a", size_kb=1.0)],
                        settings=_no_model_settings(),
                        options=TaskOptions(),
                    )
                self.assertEqual(caught.exception.reason, REASON_TRANSLATION_MODEL_MISSING)

    def test_pdf_tags_missing_image_and_review_models(self) -> None:
        settings = AppSettings()
        settings.pdf.translation_route = "image"
        settings.pdf.target_lang = "en"
        with self.assertRaises(TaskInputError) as caught:
            get_surface("pdf").validate_preflight(
                files=[object()], settings=settings, options=TaskOptions()
            )
        self.assertEqual(caught.exception.reason, REASON_IMAGE_MODEL_MISSING)

        image_role = settings.image_model_role
        image_role.cloud_provider = "custom_openai"
        set_cloud_provider_config(
            image_role,
            "custom_openai",
            cloud_model="mock-image-model",
            cloud_base_url="https://image.example/v1",
        )
        settings.pdf.review_enabled = True
        with patch("core.model_roles.get_key", return_value="secret"), self.assertRaises(TaskInputError) as caught:
            get_surface("pdf").validate_preflight(
                files=[object()], settings=settings, options=TaskOptions()
            )
        self.assertEqual(caught.exception.reason, REASON_PDF_REVIEW_MODEL_MISSING)
        self.assertEqual(caught.exception.accept, {"allow_skip_pdf_review": True})

    def test_new_user_without_a_review_model_can_start_this_task_without_review(self) -> None:
        """新装默认「标准」：没设审核模型时能跳过审核开始，缺图像模型照旧拦下。"""
        def start(settings: AppSettings, **options: bool) -> None:
            get_surface("pdf").validate_preflight(files=[object()], settings=settings, options=TaskOptions(**options))

        for missing in ("name", "key", "connection"):
            settings = AppSettings()
            self.assertTrue(settings.pdf.review_enabled)
            settings.pdf.translation_route = "image"
            settings.pdf.target_lang = "en"
            with self.assertRaises(TaskInputError) as caught:
                start(settings, allow_skip_pdf_review=True)
            self.assertEqual(caught.exception.reason, REASON_IMAGE_MODEL_MISSING)
            settings.pdf.review_level = "standard"
            set_cloud_provider_config(settings.image_model_role, "custom_openai",
                                      cloud_model="mock-image-model", cloud_base_url="https://image.example/v1")
            real = pdf_surface.resolve_effective_model_config

            def review_role(current, role, *, missing=missing, real=real, **kwargs):
                config = real(current, role, **kwargs)
                if role != ROLE_PDF_REVIEW:
                    return config
                if missing == "connection":
                    raise ModelRoleConfigError("没有可用的连接")
                return replace(config, model="" if missing == "name" else "m", api_key="" if missing == "key" else "k")

            with self.subTest(missing=missing), patch("core.model_roles.get_key", return_value="secret"), \
                    patch.object(pdf_surface, "resolve_effective_model_config", review_role):
                with self.assertRaises(TaskInputError) as caught:
                    start(settings)
                self.assertEqual(caught.exception.reason, REASON_PDF_REVIEW_MODEL_MISSING)
                self.assertEqual(caught.exception.accept, {"allow_skip_pdf_review": True})
                start(settings, allow_skip_pdf_review=True)
                self.assertEqual(settings.pdf.review_level, "off")

    def test_start_route_returns_reason_to_the_page(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "a.xlsx"
            source.write_bytes(b"")
            settings = _no_model_settings()
            manager = TranslationTaskManager(settings_loader=lambda: settings)
            manager._scan = lambda *_args, **_kwargs: [FileItem(path=source, name="a", size_kb=1.0)]
            client = TestClient(create_app(task_manager=manager))
            response = client.post("/api/tasks", json={"surface": "excel", "source_path": str(root)})

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["reason"], REASON_TRANSLATION_MODEL_MISSING)


if __name__ == "__main__":
    unittest.main(verbosity=2)
