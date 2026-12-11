"""Item 103 · Wave 2 · W5: 全服务商自适应思考档位与 A-09 工程常量接管单测。"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from api.app import create_app
from core.engine_dispatcher import build_engine
from core.model_catalog import clear_model_catalog_cache, fetch_openai_compatible_models
from core.model_roles import (
    ROLE_TRANSLATION,
    resolve_effective_model_config,
    settings_for_text_role,
    update_role_connection,
)
from core.text_transport import clear_protocol_cache
from core.thinking_capabilities import (
    build_openai_compatible_thinking_params,
    claude_thinking_params,
    clear_thinking_unsupported_cache,
    dashscope_thinking_params,
    detect_thinking_capability,
    extract_catalog_capabilities,
    gemini_thinking_params,
    is_thinking_unsupported,
    ollama_thinking_params,
)
from engines.claude_engine import ClaudeEngine
from engines.dashscope_engine import DashscopeEngine
from engines.ollama_engine import OllamaEngine
from engines.openai_engine import OpenAIEngine
from engines.zhipu_engine import ZhipuEngine
from settings import (
    ENGINEERING_INTERNAL_DEFAULTS,
    PPT_SAFE_MARGIN_PT_DEFAULT,
    AppSettings,
    ModelConnection,
    PdfSettings,
    TMSettings,
)
from tests.app_data_isolation import IsolatedAppDataTestCase

_OPENAI_OK = {"choices": [{"finish_reason": "stop", "message": {"content": '["A"]'}}]}
_RESPONSES_OK = {
    "status": "completed",
    "output": [{"type": "message", "content": [{"type": "output_text", "text": '["A"]'}]}],
}
_CLAUDE_OK = {"content": [{"type": "text", "text": '["A"]'}], "stop_reason": "end_turn"}
_OLLAMA_OK = {"message": {"content": '["A"]'}}


class ThinkingCapabilityDetectionTests(unittest.TestCase):
    def test_non_thinking_models_report_unsupported(self) -> None:
        for provider, model in (
            ("openai", "gpt-4o"),
            ("openai", "gpt-4o-mini"),
            ("openai", "gpt-4.1"),
            ("claude", "claude-3-5-haiku-20241022"),
            ("claude", "claude-3-haiku-20240307"),
            ("claude", "claude-haiku-4-0"),
            ("claude", "claude-instant-1.2"),
            ("openai", "gpt-6-chat"),
            ("dashscope", "qwen-max"),
            ("dashscope", "qwen-plus"),
            ("dashscope", "qwen-turbo"),
            ("dashscope", "qwen3-235b-a22b-instruct-2507"),
            ("dashscope", "qwen4-32b-instruct"),
            ("deepseek", "deepseek-chat"),
            ("zhipu", "glm-4-plus"),
            ("openai", ""),
        ):
            cap = detect_thinking_capability(provider=provider, model=model)
            self.assertFalse(cap.supported, f"{provider}/{model} should not support thinking")
            self.assertEqual(cap.levels, ())

    def test_hybrid_models_support_off_and_recommend_off(self) -> None:
        for provider, model, expected_protocol in (
            ("dashscope", "qwen3-32b", "dashscope_thinking"),
            ("dashscope", "qwen3.6-plus", "dashscope_thinking"),
            ("dashscope", "qwen4-32b", "dashscope_thinking"),
            ("claude", "claude-3-7-sonnet-20250219", "anthropic_thinking"),
            ("claude", "claude-sonnet-4-20250514", "anthropic_thinking"),
            ("claude", "claude-opus-4-20250514", "anthropic_thinking"),
            ("claude", "claude-haiku-4-5-20251001", "anthropic_thinking"),
            ("claude", "claude-haiku-5-5", "anthropic_thinking"),
            ("claude", "claude-haiku-5.5", "anthropic_thinking"),
            ("claude", "claude-haiku-6", "anthropic_thinking"),
            ("claude", "claude-sonnet-5", "anthropic_thinking"),
            ("claude", "claude-opus-5-5", "anthropic_thinking"),
            ("custom_openai", "gemini-2.5-flash", "openai_effort"),
            ("custom_openai", "gemini-3-flash-preview", "openai_effort"),
            ("custom_openai", "gemini-3.5-flash", "openai_effort"),
            ("zhipu", "glm-4.5", "zhipu_thinking"),
            ("zhipu", "glm-5", "zhipu_thinking"),
            ("deepseek", "deepseek-v3.2", "openai_effort"),
            ("custom_openai", "doubao-seed-1-6-250615", "doubao_thinking"),
            ("custom_openai", "doubao-seed-2.0", "doubao_thinking"),
        ):
            cap = detect_thinking_capability(provider=provider, model=model)
            self.assertTrue(cap.supported, f"{provider}/{model} should support hybrid thinking")
            self.assertEqual(cap.levels, ("auto", "off", "low", "medium", "high"))
            self.assertEqual(cap.recommended, "off")
            self.assertEqual(cap.protocol, expected_protocol)

    def test_mandatory_reasoning_models_never_offer_off_and_recommend_low(self) -> None:
        for provider, model in (
            ("openai", "o1"),
            ("openai", "o3"),
            ("openai", "o3-mini"),
            ("openai", "o4-mini"),
            ("openai", "o5-mini"),
            ("openai", "gpt-5"),
            ("openai", "gpt-5-mini"),
            ("openai", "gpt-5.4"),
            ("openai", "gpt-6"),
            ("custom_openai", "openai/o4-mini"),
            ("custom_openai", "gemini-2.5-pro"),
            ("custom_openai", "gemini-3.5-pro"),
            ("custom_openai", "grok-4"),
            ("dashscope", "qwen3-235b-a22b-thinking-2507"),
            ("dashscope", "qwen4-thinking"),
        ):
            cap = detect_thinking_capability(provider=provider, model=model)
            self.assertTrue(cap.supported, f"{provider}/{model} should support effort levels")
            self.assertNotIn("off", cap.levels)
            self.assertEqual(cap.levels, ("auto", "low", "medium", "high"))
            self.assertEqual(cap.recommended, "low")

    def test_fixed_reasoning_models_hide_fake_buttons(self) -> None:
        for provider, model in (
            ("deepseek", "deepseek-reasoner"),
            ("siliconflow", "deepseek-ai/DeepSeek-R1"),
            ("deepseek", "deepseek-r2"),
            ("dashscope", "qwq-32b"),
            ("custom_openai", "gemini-2.0-flash-thinking-exp"),
            ("zhipu", "glm-z2"),
            ("custom_openai", "kimi-k2-thinking"),
        ):
            cap = detect_thinking_capability(provider=provider, model=model)
            self.assertFalse(cap.supported, f"{provider}/{model} has no configurable levels")
            self.assertTrue(cap.fixed_thinking)
            self.assertEqual(cap.levels, ())

    def test_ollama_thinking_models_use_boolean_toggle(self) -> None:
        cap = detect_thinking_capability(provider="ollama", model="qwen3:14b")
        self.assertTrue(cap.supported)
        self.assertEqual(cap.levels, ("auto", "off", "on"))
        self.assertEqual(cap.recommended, "off")
        self.assertEqual(cap.protocol, "ollama_think")

        plain = detect_thinking_capability(provider="ollama", model="qwen2.5:14b")
        self.assertFalse(plain.supported)

    def test_tier1_live_catalog_metadata_takes_priority(self) -> None:
        # OpenRouter supported_parameters
        openrouter_payload = {
            "data": [
                {
                    "id": "acme/new-reasoning-model",
                    "supported_parameters": ["temperature", "reasoning", "include_reasoning"],
                },
                {
                    "id": "acme/plain-chat-model",
                    "supported_parameters": ["temperature", "max_tokens"],
                },
                {
                    "id": "openai/o3-mini",
                    "supported_parameters": ["reasoning", "reasoning_effort"],
                },
            ]
        }
        caps = extract_catalog_capabilities(
            openrouter_payload,
            provider="custom_openai",
            base_url="https://openrouter.ai/api/v1",
        )
        self.assertTrue(caps["acme/new-reasoning-model"]["supported"])
        self.assertEqual(caps["acme/new-reasoning-model"]["source"], "catalog_meta")
        self.assertEqual(caps["acme/new-reasoning-model"]["recommended"], "off")
        self.assertFalse(caps["acme/plain-chat-model"]["supported"])
        self.assertEqual(caps["acme/plain-chat-model"]["source"], "catalog_meta")
        self.assertNotIn("off", caps["openai/o3-mini"]["levels"])
        self.assertEqual(caps["openai/o3-mini"]["recommended"], "low")

        # Gemini native models.list thinking boolean
        gemini_payload = {
            "models": [
                {"name": "gemini-2.5-flash-exp", "thinking": True},
                {"name": "gemini-2.0-flash", "thinking": False},
            ]
        }
        g_caps = extract_catalog_capabilities(
            gemini_payload,
            provider="custom_openai",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        )
        self.assertTrue(g_caps["gemini-2.5-flash-exp"]["supported"])
        self.assertEqual(g_caps["gemini-2.5-flash-exp"]["source"], "catalog_meta")
        self.assertFalse(g_caps["gemini-2.0-flash"]["supported"])

        # Ollama capabilities list
        ollama_payload = {
            "models": [
                {"name": "custom-local-reasoner:8b", "capabilities": ["completion", "thinking"]},
            ]
        }
        o_caps = extract_catalog_capabilities(ollama_payload, provider="ollama")
        self.assertTrue(o_caps["custom-local-reasoner:8b"]["supported"])
        self.assertEqual(o_caps["custom-local-reasoner:8b"]["levels"], ["auto", "off", "on"])
        self.assertEqual(o_caps["custom-local-reasoner:8b"]["source"], "catalog_meta")

        # Anthropic /v1/models payload (typically lacks supported_parameters) seamlessly falls back to open-ended rules
        anthropic_payload = {
            "data": [
                {"id": "claude-haiku-5-5", "type": "model", "display_name": "Claude Haiku 5.5"},
                {"id": "claude-sonnet-5", "type": "model", "display_name": "Claude Sonnet 5"},
                {"id": "claude-3-5-haiku-20241022", "type": "model", "display_name": "Claude 3.5 Haiku"},
            ]
        }
        a_caps = extract_catalog_capabilities(
            anthropic_payload,
            provider="claude",
            base_url="https://api.anthropic.com/v1",
        )
        self.assertTrue(a_caps["claude-haiku-5-5"]["supported"])
        self.assertEqual(a_caps["claude-haiku-5-5"]["levels"], ["auto", "off", "low", "medium", "high"])
        self.assertEqual(a_caps["claude-haiku-5-5"]["recommended"], "off")
        self.assertEqual(a_caps["claude-haiku-5-5"]["protocol"], "anthropic_thinking")
        self.assertTrue(a_caps["claude-sonnet-5"]["supported"])
        self.assertFalse(a_caps["claude-3-5-haiku-20241022"]["supported"])


class ProtocolMappingAndFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        clear_protocol_cache()
        clear_thinking_unsupported_cache()

    def tearDown(self) -> None:
        clear_protocol_cache()
        clear_thinking_unsupported_cache()

    def test_protocol_parameter_mappings(self) -> None:
        # OpenAI Chat & Responses
        self.assertEqual(
            build_openai_compatible_thinking_params(
                provider="openai", model="o4-mini", thinking="low", route_mode="chat"
            ),
            {"reasoning_effort": "low"},
        )
        self.assertEqual(
            build_openai_compatible_thinking_params(
                provider="openai", model="o4-mini", thinking="high", route_mode="responses"
            ),
            {"reasoning": {"effort": "high"}},
        )
        # Mandatory reasoning model must never emit invalid off
        self.assertEqual(
            build_openai_compatible_thinking_params(
                provider="openai", model="o4-mini", thinking="off", route_mode="chat"
            ),
            {},
        )
        # DashScope levels + backward compat
        self.assertEqual(dashscope_thinking_params("auto"), {})
        self.assertEqual(dashscope_thinking_params("off"), {"enable_thinking": False})
        self.assertEqual(dashscope_thinking_params("on"), {"enable_thinking": True})
        self.assertEqual(dashscope_thinking_params("low"), {"enable_thinking": True, "thinking_budget": 1024})
        self.assertEqual(dashscope_thinking_params("medium"), {"enable_thinking": True, "thinking_budget": 4096})
        self.assertEqual(dashscope_thinking_params("high"), {"enable_thinking": True, "thinking_budget": 16384})

        # Claude: off omits thinking; budget always < max_tokens
        self.assertEqual(claude_thinking_params("off", 8096), {})
        self.assertEqual(claude_thinking_params("auto", 8096), {})
        self.assertEqual(claude_thinking_params("low", 8096), {"thinking": {"type": "enabled", "budget_tokens": 1024}})
        high_small_cap = claude_thinking_params("high", 3000)
        self.assertLess(high_small_cap["thinking"]["budget_tokens"], 3000)
        self.assertEqual(claude_thinking_params("low", 1500), {})

        # Gemini native & Ollama
        self.assertEqual(gemini_thinking_params("off", "gemini-2.5-flash"), {"thinkingConfig": {"thinkingBudget": 0}})
        self.assertEqual(gemini_thinking_params("off", "gemini-2.5-pro"), {})
        self.assertEqual(gemini_thinking_params("low", "gemini-2.5-pro"), {"thinkingConfig": {"thinkingBudget": 1024}})
        self.assertEqual(ollama_thinking_params("off"), {"think": False})
        self.assertEqual(ollama_thinking_params("on"), {"think": True})
        self.assertEqual(ollama_thinking_params("low"), {"think": True})

        # Zhipu
        self.assertEqual(
            build_openai_compatible_thinking_params(provider="zhipu", model="glm-4.5", thinking="off"),
            {"thinking": {"type": "disabled"}},
        )
        self.assertEqual(
            build_openai_compatible_thinking_params(provider="zhipu", model="glm-4.5", thinking="medium"),
            {"thinking": {"type": "enabled"}},
        )

    def test_openai_engine_sends_reasoning_effort_and_strips_on_400_then_remembers(self) -> None:
        sent: list[dict] = []
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            sent.append(body)
            if "reasoning_effort" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unknown parameter: 'reasoning_effort'", "param": "reasoning_effort"}},
                )
            return httpx.Response(200, json=_OPENAI_OK)

        def build_client(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        engine = OpenAIEngine(
            api_key="sk-test",
            model="o4-mini",
            base_url="https://relay.example.test/v1",
            api_mode="chat",
            provider="custom_openai",
            thinking="low",
        )
        with patch("core.text_transport.httpx.AsyncClient", side_effect=build_client):
            out1 = engine.translate_batch(["甲"], "fr", "")
            self.assertEqual(out1, {"甲": "A"})
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]["reasoning_effort"], "low")
            self.assertNotIn("reasoning_effort", sent[1])
            self.assertTrue(is_thinking_unsupported("https://relay.example.test/v1", "o4-mini"))

            # Subsequent request after protocol cache clear still remembers endpoint unsupported
            clear_protocol_cache()
            out2 = engine.translate_batch(["乙"], "fr", "")
            self.assertEqual(out2, {"乙": "A"})
            self.assertEqual(len(sent), 3)
            self.assertNotIn("reasoning_effort", sent[2])

    def test_openai_responses_api_sends_reasoning_object(self) -> None:
        sent: list[dict] = []
        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(json.loads(request.content))
            return httpx.Response(200, json=_RESPONSES_OK)

        def build_client(**kwargs):
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        engine = OpenAIEngine(
            api_key="sk-test",
            model="o3",
            base_url="https://api.openai.com/v1",
            api_mode="responses",
            provider="openai",
            thinking="medium",
        )
        with patch("core.text_transport.httpx.AsyncClient", side_effect=build_client):
            self.assertEqual(engine.translate_batch(["甲"], "fr", ""), {"甲": "A"})
        self.assertEqual(sent[0]["reasoning"], {"effort": "medium"})

    def test_claude_engine_thinking_and_400_silent_strip(self) -> None:
        sent: list[dict] = []

        class _FakeSyncClient:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def post(self, url, *, headers=None, json=None):
                sent.append(dict(json or {}))
                if "thinking" in (json or {}):
                    return httpx.Response(
                        400,
                        json={"error": {"type": "invalid_request_error", "message": "Extra inputs are not permitted: thinking"}},
                        request=httpx.Request("POST", url),
                    )
                return httpx.Response(200, json=_CLAUDE_OK, request=httpx.Request("POST", url))

        engine = ClaudeEngine(
            api_key="sk-ant",
            model="claude-sonnet-4-20250514",
            base_url="https://relay-claude.example.test/v1",
            thinking="low",
        )
        with patch("core.system_proxy.http_client", return_value=_FakeSyncClient()):
            self.assertEqual(engine.translate_batch(["甲"], "en", ""), {"甲": "A"})
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]["thinking"], {"type": "enabled", "budget_tokens": 1024})
            self.assertLess(sent[0]["thinking"]["budget_tokens"], sent[0]["max_tokens"])
            self.assertNotIn("thinking", sent[1])
            # Second call directly omits thinking
            self.assertEqual(engine.translate_batch(["乙"], "en", ""), {"乙": "A"})
            self.assertEqual(len(sent), 3)
            self.assertNotIn("thinking", sent[2])

    def test_claude_off_does_not_send_thinking_field(self) -> None:
        sent: list[dict] = []

        class _FakeSyncClient:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def post(self, url, *, headers=None, json=None):
                sent.append(dict(json or {}))
                return httpx.Response(200, json=_CLAUDE_OK, request=httpx.Request("POST", url))

        engine = ClaudeEngine(api_key="sk-ant", model="claude-sonnet-4-20250514", thinking="off")
        with patch("core.system_proxy.http_client", return_value=_FakeSyncClient()):
            self.assertEqual(engine.translate_batch(["甲"], "en", ""), {"甲": "A"})
        self.assertNotIn("thinking", sent[0])

    def test_ollama_engine_think_and_400_silent_strip(self) -> None:
        sent: list[dict] = []

        class _FakeAsyncClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def post(self, url, *, json=None):
                sent.append(dict(json or {}))
                if "think" in (json or {}):
                    return httpx.Response(
                        400,
                        json={"error": "unknown field think"},
                        request=httpx.Request("POST", url),
                    )
                return httpx.Response(200, json=_OLLAMA_OK, request=httpx.Request("POST", url))

        engine = OllamaEngine(model="qwen3:8b", base_url="http://localhost:11434", thinking="off")
        with patch("core.system_proxy.async_client", return_value=_FakeAsyncClient()):
            self.assertEqual(engine.translate_batch(["甲"], "en", ""), {"甲": "A"})
            self.assertEqual(len(sent), 2)
            self.assertIs(sent[0]["think"], False)
            self.assertNotIn("think", sent[1])
            self.assertEqual(engine.translate_batch(["乙"], "en", ""), {"乙": "A"})
            self.assertEqual(len(sent), 3)
            self.assertNotIn("think", sent[2])

    def test_dispatcher_forwards_thinking_to_all_engines(self) -> None:
        for provider, model, expected_cls in (
            ("openai", "o4-mini", OpenAIEngine),
            ("claude", "claude-sonnet-4-20250514", ClaudeEngine),
            ("zhipu", "glm-4.5", ZhipuEngine),
            ("dashscope", "qwen3-32b", DashscopeEngine),
        ):
            s = AppSettings()
            primary = s.engine.connections[0]
            update_role_connection(
                s,
                ROLE_TRANSLATION,
                primary.id,
                connection_mode="cloud",
                provider=provider,
                model=model,
                thinking="low",
            )
            self.assertEqual(resolve_effective_model_config(s, ROLE_TRANSLATION).thinking, "low")
            engine = build_engine(settings_for_text_role(s, ROLE_TRANSLATION))
            self.assertIsInstance(engine, expected_cls)
            self.assertEqual(engine._thinking, "low")


class CatalogApiAndA09DefaultsTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_model_catalog_cache()
        self.client = TestClient(create_app())

    def test_roles_api_accepts_all_thinking_levels_and_returns_capability(self) -> None:
        roles = self.client.get("/api/models/roles").json()["roles"]
        conn_id = roles["translation"]["connections"][0]["id"]

        resp = self.client.put(
            f"/api/models/roles/translation/connections/{conn_id}",
            json={
                "connection_mode": "cloud",
                "provider": "openai",
                "model": "o4-mini",
                "thinking": "low",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        conn = resp.json()["connections"][0]
        self.assertEqual(conn["own_thinking"], "low")
        self.assertEqual(conn["thinking"], "low")
        self.assertTrue(conn["thinking_capability"]["supported"])
        self.assertEqual(conn["thinking_capability"]["recommended"], "low")
        self.assertNotIn("off", conn["thinking_capability"]["levels"])

    def test_catalog_endpoint_returns_capabilities_map(self) -> None:
        class _FakeResp:
            status_code = 200

            def raise_for_status(self) -> None:
                return None

            def json(self):
                return {
                    "data": [
                        {"id": "gpt-4o"},
                        {"id": "o4-mini"},
                        {"id": "custom/live-think", "supported_parameters": ["reasoning"]},
                    ]
                }

        class _FakeClient:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def get(self, url, *, headers=None, params=None):
                return _FakeResp()

        with patch("httpx.Client", autospec=True, return_value=_FakeClient()):
            res = fetch_openai_compatible_models(
                provider="openai",
                api_key="sk-test",
                base_url="https://api.openai.com/v1",
            )
        self.assertTrue(res.ok)
        self.assertFalse(res.capabilities["gpt-4o"]["supported"])
        self.assertTrue(res.capabilities["o4-mini"]["supported"])
        self.assertEqual(res.capabilities["o4-mini"]["recommended"], "low")
        self.assertTrue(res.capabilities["custom/live-think"]["supported"])
        self.assertEqual(res.capabilities["custom/live-think"]["source"], "catalog_meta")

    def test_a09_seven_engineering_defaults_and_legacy_compat(self) -> None:
        fresh = AppSettings()
        # 1. api_mode = "auto"
        self.assertEqual(fresh.engine.api_mode, "auto")
        self.assertEqual(ENGINEERING_INTERNAL_DEFAULTS["api_mode"], "auto")
        # 2. smart_context default True across all surfaces
        self.assertTrue(fresh.domain_smart_context)
        self.assertTrue(fresh.excel_smart_context)
        self.assertTrue(fresh.word_smart_context)
        self.assertTrue(fresh.cad_smart_context)
        self.assertTrue(fresh.pdf.smart_context)
        # 3. process retention LRU bounds
        self.assertEqual(fresh.process_retention.succeeded.max_runs, 20)
        self.assertEqual(fresh.process_retention.failed.max_runs, 30)
        self.assertEqual(fresh.process_retention.succeeded.max_mb, 1024)
        # 4. PPT safe margin constant
        self.assertEqual(PPT_SAFE_MARGIN_PT_DEFAULT, 2.0)
        self.assertEqual(ENGINEERING_INTERNAL_DEFAULTS["ppt_safe_margin_pt"], 2.0)
        # 5. TM term retry attempts
        self.assertEqual(fresh.tm.term_retry_attempts, 2)
        # 6. Oversized A3+ policy
        self.assertTrue(fresh.pdf.skip_oversized_pages)
        self.assertEqual(fresh.pdf.oversized_page_threshold, "A3")
        # 7. PDF inplace fit optimal defaults
        self.assertEqual(fresh.pdf.inplace_fit_default_scale, 0.7)
        self.assertEqual(fresh.pdf.inplace_fit_min_scale, 0.4)
        self.assertEqual(fresh.pdf.inplace_fit_default_scale_zh, 1.0)
        self.assertEqual(fresh.pdf.inplace_fit_min_scale_zh, 0.4)

        # Legacy settings healing (null/empty values heal without error; explicit values kept)
        healed_tm = TMSettings.model_validate({"term_retry_attempts": None})
        self.assertEqual(healed_tm.term_retry_attempts, 2)
        healed_pdf = PdfSettings.model_validate(
            {
                "skip_oversized_pages": None,
                "smart_context": None,
                "inplace_fit_default_scale": None,
                "inplace_fit_min_scale": "",
            }
        )
        self.assertTrue(healed_pdf.skip_oversized_pages)
        self.assertTrue(healed_pdf.smart_context)
        self.assertEqual(healed_pdf.inplace_fit_default_scale, 0.7)
        self.assertEqual(healed_pdf.inplace_fit_min_scale, 0.4)

        # Backward compat for ModelConnection.thinking ("on" preserved, new levels accepted)
        self.assertEqual(ModelConnection(thinking="on").thinking, "on")
        self.assertEqual(ModelConnection(thinking="low").thinking, "low")
        self.assertEqual(ModelConnection(thinking="medium").thinking, "medium")
        self.assertEqual(ModelConnection(thinking="high").thinking, "high")
        self.assertEqual(ModelConnection(thinking="invalid").thinking, "auto")


if __name__ == "__main__":
    unittest.main()
