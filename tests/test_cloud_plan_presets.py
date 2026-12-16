"""国内 7 家 Coding Plan / Token Plan 套餐预设与兼容回归测试（issue #661 / PR-0）。"""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from api.app import create_app
from config import (
    CLOUD_API_KEY_PAGES_BY_HOST,
    CLOUD_ENGINES,
    CLOUD_PROVIDER_API_KEY_PAGES,
    CLOUD_PROVIDER_BASE_URL_DEFAULTS,
    CLOUD_PROVIDER_BASE_URL_DISABLED,
    CLOUD_PROVIDER_BASE_URL_HINTS,
    CLOUD_PROVIDER_BASE_URL_OPTIONS,
    CLOUD_PROVIDER_CONNECTION_FAILURE_HINTS,
    DASHSCOPE_CODING_CN_BASE_URL,
    DASHSCOPE_CODING_INTL_BASE_URL,
    DASHSCOPE_OPENAI_BASE_URL,
    DASHSCOPE_TOKEN_PLAN_CN_BASE_URL,
    KIMI_BASE_URL,
    KIMI_CODE_BASE_URL,
    KIMI_INTL_BASE_URL,
    MINIMAX_BASE_URL,
    MINIMAX_INTL_BASE_URL,
    QIANFAN_BASE_URL,
    QIANFAN_CODING_BASE_URL,
    QIANFAN_TOKEN_PLAN_PERSONAL_BASE_URL,
    QIANFAN_TOKEN_PLAN_TEAM_BASE_URL,
    TENCENT_CODING_BASE_URL,
    TENCENT_HUNYUAN_BASE_URL,
    TENCENT_LKEAP_BASE_URL,
    VOLCENGINE_BASE_URL,
    VOLCENGINE_CODING_BASE_URL,
    ZHIPU_CODING_BASE_URL,
    ZHIPU_OPENAI_BASE_URL,
    cloud_provider_base_url_default,
    cloud_provider_uses_base_url,
    configured_cloud_base_url,
    normalize_cloud_base_url,
    with_connection_failure_hint,
)
from core.connectivity_check import (
    OPENAI_COMPATIBLE_PROVIDERS,
    ConnectivityResult,
    check_connectivity,
)
from core.engine_dispatcher import build_engine
from core.image_requests import CHAT_COMPLETIONS_ONLY_PROVIDERS, image_base_url
from core.model_catalog import (
    OPENAI_COMPATIBLE_MODEL_PROVIDERS,
    clear_model_catalog_cache,
    fetch_openai_compatible_models,
)
from core.model_roles import (
    ROLE_IMAGE,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    provider_supports_capability,
    role_capability,
)
from engines.dashscope_engine import DashscopeEngine
from engines.openai_engine import OpenAIEngine
from engines.zhipu_engine import ZhipuEngine
from settings import (
    AppSettings,
    _api_key_env_names,
    get_key,
    save_key,
    save_settings,
)
from tests.app_data_isolation import IsolatedAppDataTestCase

NEW_PROVIDERS = ("volcengine", "kimi", "minimax", "tencent", "qianfan")
PLAN_PROVIDERS = (
    "dashscope",
    "volcengine",
    "zhipu",
    "kimi",
    "minimax",
    "tencent",
    "qianfan",
    "xiaomi",
)


class CloudPlanPresetConfigTests(unittest.TestCase):
    def test_dashscope_and_zhipu_base_url_disable_is_lifted(self) -> None:
        self.assertEqual(CLOUD_PROVIDER_BASE_URL_DISABLED, set())
        for provider in ("dashscope", "zhipu"):
            self.assertTrue(cloud_provider_uses_base_url(provider))

    def test_legacy_empty_base_url_fallback_unchanged_for_zhipu_and_dashscope(self) -> None:
        self.assertEqual(cloud_provider_base_url_default("zhipu"), ZHIPU_OPENAI_BASE_URL)
        self.assertEqual(cloud_provider_base_url_default("dashscope"), DASHSCOPE_OPENAI_BASE_URL)
        self.assertEqual(configured_cloud_base_url("zhipu", ""), ZHIPU_OPENAI_BASE_URL)
        self.assertEqual(configured_cloud_base_url("dashscope", ""), DASHSCOPE_OPENAI_BASE_URL)
        self.assertEqual(normalize_cloud_base_url("zhipu", ""), ZHIPU_OPENAI_BASE_URL)
        self.assertEqual(normalize_cloud_base_url("dashscope", ""), DASHSCOPE_OPENAI_BASE_URL)
        self.assertEqual(image_base_url("zhipu", ""), ZHIPU_OPENAI_BASE_URL)
        self.assertEqual(image_base_url("dashscope", ""), DASHSCOPE_OPENAI_BASE_URL)

        zhipu_default = ZhipuEngine("k", "glm-4.5")
        dashscope_default = DashscopeEngine("k", "qwen3-32b")
        self.assertEqual(zhipu_default._base_url, ZHIPU_OPENAI_BASE_URL)
        self.assertEqual(dashscope_default._base_url, DASHSCOPE_OPENAI_BASE_URL)

    def test_all_seven_domestic_providers_and_presets_registered(self) -> None:
        engine_values = set(CLOUD_ENGINES.values())
        for provider in PLAN_PROVIDERS:
            with self.subTest(provider=provider):
                self.assertIn(provider, engine_values)
                self.assertIn(provider, CLOUD_PROVIDER_BASE_URL_DEFAULTS)
                self.assertIn(provider, CLOUD_PROVIDER_BASE_URL_OPTIONS)
                self.assertIn(provider, CLOUD_PROVIDER_BASE_URL_HINTS)
                self.assertIn(provider, CLOUD_PROVIDER_CONNECTION_FAILURE_HINTS)
                self.assertIn(provider, CLOUD_PROVIDER_API_KEY_PAGES)
                options = CLOUD_PROVIDER_BASE_URL_OPTIONS[provider]
                self.assertGreaterEqual(len(options), 2)
                self.assertEqual(options[0]["url"], CLOUD_PROVIDER_BASE_URL_DEFAULTS[provider])
                self.assertTrue(any(opt.get("is_plan") for opt in options))
                for opt in options:
                    self.assertTrue(opt["url"].startswith("https://"))
                    self.assertTrue(str(opt.get("api_key_page", "")).startswith("https://"))

    def test_verified_endpoint_urls_present_in_options(self) -> None:
        urls_by_provider = {
            provider: [opt["url"] for opt in opts]
            for provider, opts in CLOUD_PROVIDER_BASE_URL_OPTIONS.items()
        }
        self.assertEqual(
            urls_by_provider["dashscope"],
            [
                DASHSCOPE_OPENAI_BASE_URL,
                DASHSCOPE_CODING_CN_BASE_URL,
                DASHSCOPE_CODING_INTL_BASE_URL,
                DASHSCOPE_TOKEN_PLAN_CN_BASE_URL,
            ],
        )
        self.assertEqual(
            urls_by_provider["volcengine"],
            [VOLCENGINE_BASE_URL, VOLCENGINE_CODING_BASE_URL],
        )
        self.assertEqual(
            urls_by_provider["zhipu"],
            [ZHIPU_OPENAI_BASE_URL, ZHIPU_CODING_BASE_URL],
        )
        self.assertEqual(
            urls_by_provider["kimi"],
            [KIMI_BASE_URL, KIMI_INTL_BASE_URL, KIMI_CODE_BASE_URL],
        )
        self.assertEqual(
            urls_by_provider["minimax"],
            [MINIMAX_BASE_URL, MINIMAX_BASE_URL, MINIMAX_INTL_BASE_URL, MINIMAX_INTL_BASE_URL],
        )
        self.assertEqual(
            urls_by_provider["tencent"],
            [TENCENT_HUNYUAN_BASE_URL, TENCENT_LKEAP_BASE_URL, TENCENT_CODING_BASE_URL],
        )
        self.assertEqual(
            urls_by_provider["qianfan"],
            [
                QIANFAN_BASE_URL,
                QIANFAN_TOKEN_PLAN_PERSONAL_BASE_URL,
                QIANFAN_TOKEN_PLAN_TEAM_BASE_URL,
                QIANFAN_CODING_BASE_URL,
            ],
        )

    def test_key_prefix_hints_defined_where_documented(self) -> None:
        prefixes = {
            (provider, opt["url"], bool(opt.get("is_plan"))): opt.get("key_prefix_hint")
            for provider, opts in CLOUD_PROVIDER_BASE_URL_OPTIONS.items()
            for opt in opts
            if opt.get("key_prefix_hint")
        }
        self.assertEqual(prefixes[("dashscope", DASHSCOPE_CODING_CN_BASE_URL, True)], "sk-sp-")
        self.assertEqual(prefixes[("dashscope", DASHSCOPE_CODING_INTL_BASE_URL, True)], "sk-sp-")
        self.assertEqual(prefixes[("kimi", KIMI_CODE_BASE_URL, True)], "sk-kimi-")
        self.assertEqual(prefixes[("minimax", MINIMAX_BASE_URL, True)], "sk-cp-")
        self.assertEqual(prefixes[("minimax", MINIMAX_INTL_BASE_URL, True)], "sk-cp-")
        self.assertEqual(prefixes[("tencent", TENCENT_CODING_BASE_URL, True)], "sk-sp-")

    def test_new_providers_dispatch_and_capabilities(self) -> None:
        for provider in NEW_PROVIDERS:
            with self.subTest(provider=provider):
                self.assertIn(provider, OPENAI_COMPATIBLE_PROVIDERS)
                self.assertIn(provider, OPENAI_COMPATIBLE_MODEL_PROVIDERS)
                self.assertIn(provider, CHAT_COMPLETIONS_ONLY_PROVIDERS)
                self.assertTrue(_api_key_env_names(provider))
                self.assertTrue(provider_supports_capability(provider, role_capability(ROLE_TRANSLATION)))
                self.assertTrue(provider_supports_capability(provider, role_capability(ROLE_PDF_REVIEW)))
                self.assertFalse(provider_supports_capability(provider, role_capability(ROLE_IMAGE)))

                settings = AppSettings()
                settings.engine.mode = "cloud"
                settings.engine.source_role = "independent"
                settings.engine.cloud_provider = provider
                settings.engine.cloud_model = "test-model"
                settings.engine.cloud_base_url = CLOUD_PROVIDER_BASE_URL_OPTIONS[provider][-1]["url"]
                engine = build_engine(settings)
                self.assertIsInstance(engine, OpenAIEngine)
                self.assertEqual(engine._base_url, CLOUD_PROVIDER_BASE_URL_OPTIONS[provider][-1]["url"])

    def test_zhipu_and_dashscope_honor_coding_plan_base_urls(self) -> None:
        settings_z = AppSettings()
        settings_z.engine.mode = "cloud"
        settings_z.engine.cloud_provider = "zhipu"
        settings_z.engine.cloud_model = "glm-5"
        settings_z.engine.cloud_base_url = ZHIPU_CODING_BASE_URL
        engine_z = build_engine(settings_z)
        self.assertIsInstance(engine_z, ZhipuEngine)
        self.assertEqual(engine_z._base_url, ZHIPU_CODING_BASE_URL)
        self.assertEqual(image_base_url("zhipu", ZHIPU_CODING_BASE_URL), ZHIPU_CODING_BASE_URL)

        settings_d = AppSettings()
        settings_d.engine.mode = "cloud"
        settings_d.engine.cloud_provider = "dashscope"
        settings_d.engine.cloud_model = "qwen3.7-plus"
        settings_d.engine.cloud_base_url = DASHSCOPE_CODING_CN_BASE_URL
        engine_d = build_engine(settings_d)
        self.assertIsInstance(engine_d, DashscopeEngine)
        self.assertEqual(engine_d._base_url, DASHSCOPE_CODING_CN_BASE_URL)
        self.assertEqual(
            image_base_url("dashscope", DASHSCOPE_CODING_CN_BASE_URL),
            DASHSCOPE_CODING_CN_BASE_URL,
        )

    def test_failure_hints_apply_to_all_plan_providers_for_address_errors(self) -> None:
        failed = ConnectivityResult(ok=False, status="credential", message="API 密钥无效")
        ok_result = ConnectivityResult(ok=True, status="ok", message="测试通过。")
        missing = ConnectivityResult(ok=False, status="missing_api_key", message="请先填写 API 密钥。")

        for provider in PLAN_PROVIDERS:
            with self.subTest(provider=provider):
                hint = CLOUD_PROVIDER_CONNECTION_FAILURE_HINTS[provider]
                hinted = with_connection_failure_hint(provider, failed)
                self.assertEqual(hinted.message, f"API 密钥无效。{hint}")
                # 重复包裹不叠加第二遍。
                self.assertIs(with_connection_failure_hint(provider, hinted), hinted)
                self.assertIs(with_connection_failure_hint(provider, ok_result), ok_result)
                self.assertIs(with_connection_failure_hint(provider, missing), missing)

        self.assertIs(with_connection_failure_hint("deepseek", failed), failed)

    def test_provider_defaults_endpoint_serves_presets_and_key_pages(self) -> None:
        client = TestClient(create_app())
        payload = client.get("/api/models/provider-defaults").json()

        self.assertEqual(payload["base_url_disabled"], [])
        self.assertEqual(payload["base_url_defaults"], CLOUD_PROVIDER_BASE_URL_DEFAULTS)
        self.assertEqual(payload["api_key_pages"], CLOUD_PROVIDER_API_KEY_PAGES)
        self.assertEqual(payload["api_key_pages_by_host"], CLOUD_API_KEY_PAGES_BY_HOST)
        self.assertEqual(payload["base_url_hints"], CLOUD_PROVIDER_BASE_URL_HINTS)
        for provider in PLAN_PROVIDERS:
            self.assertEqual(
                payload["base_url_options"][provider],
                CLOUD_PROVIDER_BASE_URL_OPTIONS[provider],
            )


class _FakePlanServer(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, *_args) -> None:
        return None

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") == "Bearer sk-sp-valid":
            return True
        self._send_json(401, {"error": {"message": "Invalid API Key"}})
        return False

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.calls.append({"method": "GET", "path": self.path})
        if not self._authorized():
            return
        if self.path.endswith("/models"):
            self._send_json(200, {"object": "list", "data": [{"id": "plan-model-1"}]})
            return
        self._send_json(404, {"error": {"message": "Not Found"}})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        self.calls.append({"method": "POST", "path": self.path, "json": payload})
        if not self._authorized():
            return
        if self.path.endswith("/chat/completions"):
            self._send_json(
                200,
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "OK"},
                        }
                    ]
                },
            )
            return
        self._send_json(404, {"error": {"message": "Not Found"}})


class CloudPlanHttpAndLegacyKeyTests(IsolatedAppDataTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FakePlanServer)
        cls.origin = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        super().setUp()
        _FakePlanServer.calls = []
        clear_model_catalog_cache()
        self.client = TestClient(create_app())

    def test_legacy_bare_provider_key_still_resolves_for_zhipu_and_dashscope(self) -> None:
        save_key("zhipu", "sk-legacy-zhipu")
        save_key("dashscope", "sk-legacy-dashscope")
        self.assertEqual(get_key("zhipu", ZHIPU_OPENAI_BASE_URL), "sk-legacy-zhipu")
        self.assertEqual(get_key("dashscope", DASHSCOPE_OPENAI_BASE_URL), "sk-legacy-dashscope")

    def test_zhipu_and_dashscope_connectivity_and_catalog_use_custom_plan_url(self) -> None:
        for provider, suffix in (("zhipu", "/api/coding/paas/v4"), ("dashscope", "/v1")):
            with self.subTest(provider=provider):
                _FakePlanServer.calls = []
                clear_model_catalog_cache()
                plan_url = f"{self.origin}{suffix}"
                settings = AppSettings()
                settings.engine.mode = "cloud"
                settings.engine.cloud_provider = provider
                settings.engine.cloud_model = "plan-model-1"
                settings.engine.cloud_base_url = plan_url
                save_settings(AppSettings(**settings.model_dump()))
                save_key(provider, "sk-sp-valid", plan_url)

                conn_result = check_connectivity(settings)
                self.assertTrue(conn_result.ok, conn_result.message)
                self.assertEqual(conn_result.detail, plan_url)
                self.assertEqual(_FakePlanServer.calls[-1]["path"], f"{suffix}/chat/completions")

                cat_result = fetch_openai_compatible_models(
                    provider=provider, api_key="sk-sp-valid", base_url=plan_url
                )
                self.assertTrue(cat_result.ok, cat_result.message)
                self.assertEqual(cat_result.models, ["plan-model-1"])
                self.assertEqual(_FakePlanServer.calls[-1]["path"], f"{suffix}/models")

    def test_new_provider_wrong_key_returns_plan_failure_hint_via_api(self) -> None:
        plan_url = f"{self.origin}/coding/v3"
        settings = AppSettings()
        settings.engine.mode = "cloud"
        settings.engine.cloud_provider = "tencent"
        settings.engine.cloud_model = "hunyuan-turbos-latest"
        settings.engine.cloud_base_url = plan_url
        save_settings(AppSettings(**settings.model_dump()))
        save_key("tencent", "sk-wrong-payg-key", plan_url)

        hint = CLOUD_PROVIDER_CONNECTION_FAILURE_HINTS["tencent"]
        resp = self.client.post("/api/models/connectivity/translation", json={}).json()
        self.assertFalse(resp["ok"])
        self.assertTrue(resp["message"].endswith(hint), resp["message"])

        cat = self.client.post("/api/models/catalog/translation", json={"refresh": True}).json()
        self.assertFalse(cat["ok"])
        self.assertTrue(cat["message"].endswith(hint), cat["message"])


if __name__ == "__main__":
    unittest.main()
