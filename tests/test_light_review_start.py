"""开始任务前定下逐页审核用哪个模型：先轻度复核，不能识别图片就用统一与复核，都不能才弹窗。"""
from __future__ import annotations

import json
from unittest.mock import patch

import settings as settings_module
from core.image_input_check import set_image_input_verdict
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_LIGHT_REVIEW,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    model_config_signature,
    record_model_role_availability,
    resolve_effective_model_config,
)
from settings import load_settings
from tests import test_pdf_review_image_input_preflight as preflight

LIGHT, STRONG = "text-model", "mock-review-model"


class _ByModel(preflight._FakeReviewClient):
    modes: dict[str, str] = {}
    asked: list[str] = []

    def read_images(self, *, model_config, **rest):
        type(self).asked.append(model_config.model)
        self.mode = self.modes[model_config.model]
        return super().read_images(model_config=model_config, **rest)


class LightReviewStartTests(preflight.IsolatedAppDataTestCase):
    _client = preflight.ReviewImageInputPreflightTests._client
    _start = preflight.ReviewImageInputPreflightTests._start
    _preflight = preflight.ReviewImageInputPreflightTests._preflight

    def setUp(self) -> None:
        super().setUp()
        self.root = self.app_data_dir / "files"
        self.root.mkdir(parents=True)
        preflight._write_pdf(self.root / "source.pdf")
        preflight.pdf_surface._INCONCLUSIVE_PROBES.clear()
        self.captured: list[dict] = []
        _ByModel.asked = []
        for patcher in (
            patch("core.model_roles.get_key", return_value="review-secret"),
            patch("core.formats.pdf.pdf_review.OpenAICompatiblePdfReviewClient", _ByModel),
            patch("api.task_manager.task_api_context_for_page", return_value=preflight.TaskApiContext(frozenset(), {})),
            patch("api.task_manager.threading.Thread"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _prepare(self, light: str, strong: str) -> None:
        _ByModel.modes = {LIGHT: light, STRONG: strong}
        settings = preflight._settings(self.root)
        settings.engine.cloud_provider = "custom_openai"
        settings.engine.cloud_model = LIGHT
        settings.engine.cloud_base_url = "https://text.example/v1"
        self.client = self._client(settings)

    def _begin(self, light: str, strong: str, **extra):
        self._prepare(light, strong)
        # 和界面一样，先预检再开始；预检测过的，开始时不再测。
        first = self._preflight(self.client, **extra)
        return first if first.status_code != 200 else self._start(self.client, **extra)

    def _reviewer(self) -> str:
        return resolve_effective_model_config(self.captured[-1]["settings"], ROLE_PDF_REVIEW).model

    def test_which_model_reviews(self) -> None:
        for light, strong, asked, reviewer in (
            ("reads", "refuses", [LIGHT], LIGHT),
            ("refuses", "reads", [LIGHT, STRONG], STRONG),
            # 没读出字的会再问一次确认。
            ("drops_image", "reads", [LIGHT, LIGHT, STRONG], STRONG),
            # 网络不通没有结论：不拦，也不因此换模型。
            ("offline", "reads", [LIGHT], LIGHT),
        ):
            with self.subTest(light=light, strong=strong):
                _ByModel.asked = []
                response = self._begin(light, strong)
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual((_ByModel.asked, self._reviewer()), (asked, reviewer))
                settings_module.SETTINGS_PATH.unlink()

    def _fail_light_before(self, *, verdict: str = "") -> None:
        """轻度复核上次没调通（网络、额度等），记录的是现在这份配置。"""
        settings = load_settings()
        config = resolve_effective_model_config(settings, ROLE_LIGHT_REVIEW)
        record_model_role_availability(settings, ROLE_LIGHT_REVIEW, ok=False, message="429",
                                       signature=model_config_signature(config), checked_at="2026-12-24T10:00:00")
        if verdict:
            set_image_input_verdict(settings, config, verdict, "", "2026-12-24T09:00:00")
        settings_module.save_settings(settings)
        self.assertEqual(load_settings().pdf_review_model_role.availability_status, "unavailable")

    def test_an_earlier_failure_of_the_light_model(self) -> None:
        for name, light, verdict, extra, asked, reviewer in (
            ("it works again", "reads", "", {}, [LIGHT], LIGHT),
            ("it works again, known to read images", "reads", "yes", {}, [LIGHT], LIGHT),
            ("still not reachable", "offline", "", {}, [LIGHT, STRONG], STRONG),
            ("still not reachable, known to read images", "offline", "yes", {}, [LIGHT, STRONG], STRONG),
            ("the user said: review anyway", "reads", "", {"allow_known_review_failure": True}, [], STRONG),
        ):
            with self.subTest(name):
                preflight.pdf_surface._INCONCLUSIVE_PROBES.clear()
                self._prepare(light, "reads")
                self._fail_light_before(verdict=verdict)
                _ByModel.asked = []
                for step in (self._preflight, self._start):
                    self.assertLess(step(self.client, **extra).status_code, 300)
                self.assertEqual((_ByModel.asked, self._reviewer()), (asked, reviewer))
                settings_module.SETTINGS_PATH.unlink()

    def test_the_dialog_shows_only_when_neither_can_read_images(self) -> None:
        response = self._begin("refuses", "refuses")
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("pdf_review_no_image_input", response.text)
        self.assertEqual(self.captured, [])
        response = self._start(self.client, allow_skip_pdf_review=True)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertFalse(self.captured[-1]["settings"].pdf.review_enabled)
        self.assertEqual(_ByModel.asked, [LIGHT, STRONG])

    def test_a_change_during_the_task_does_not_change_its_model(self) -> None:
        self._begin("reads", "reads")
        settings = load_settings()
        settings.engine.cloud_model = "another"
        settings_module.save_settings(settings)
        self.assertEqual(self._reviewer(), LIGHT)


class OldReviewModelTests(preflight.IsolatedAppDataTestCase):
    """从 v11.2.0 或更早直接升级：当时单独选的审核模型接着做逐页审核。"""

    CLOUD = {"source_role": "independent", "cloud_provider": "custom_openai"}

    def _load(self, review: dict, **extra):
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        settings_module.SETTINGS_PATH.write_text(json.dumps({
            "settings_version": 42,
            "engine": {**self.CLOUD, "cloud_model": "text", "cloud_base_url": "https://text.example/v1"},
            "cleaner_model_role": {**self.CLOUD, "cloud_model": "strong", "cloud_base_url": "https://strong.example/v1"},
            "pdf_review_model_role": review, **extra,
        }), encoding="utf-8")
        for name in ("text", "strong", "eyes"):
            settings_module.save_key("custom_openai", f"sk-{name}", f"https://{name}.example/v1")
        return load_settings()

    def _used(self, settings, role: str):
        config = resolve_effective_model_config(settings, role, check_capability=False)
        return config.model, config.api_key

    def test_the_chosen_review_model_stays_with_the_page_review(self) -> None:
        cases = {
            "own": ({**self.CLOUD, "cloud_model": "eyes", "cloud_base_url": "https://eyes.example/v1"}, ("eyes", "sk-eyes")),
            "follows translation": ({"source_role": "translation", "cloud_model": "text-eyes"}, ("text-eyes", "sk-text")),
            "same as the cleaner": ({**self.CLOUD, "cloud_model": "strong", "cloud_base_url": "https://strong.example/v1"},
                                    ("strong", "sk-strong")),
            "never set": ({"source_role": "translation", "cloud_model": ""}, ("text", "sk-text")),
        }
        for name, (review, expected) in cases.items():
            with self.subTest(name):
                settings = self._load(review)
                ids = [conn.id for conn in settings.light_review_model_role.connections]
                self.assertEqual(ids, [conn.id for conn in load_settings().light_review_model_role.connections])
                for _saved in range(2):
                    self.assertEqual(self._used(settings, ROLE_LIGHT_REVIEW), expected)
                    self.assertEqual(self._used(settings, ROLE_PDF_REVIEW), expected)
                    self.assertEqual(self._used(settings, ROLE_CLEANER), ("strong", "sk-strong"))
                    self.assertEqual(self._used(settings, ROLE_TRANSLATION), ("text", "sk-text"))
                    settings_module.save_settings(settings)
                    settings = load_settings()
