"""统一图片请求模块：按接口写法判断看图、出图，不再按服务商名单挡人。"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from core.image_requests import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_VISION_MAX_TOKENS,
    anthropic_vision_headers,
    build_anthropic_vision_payload,
    build_vision_payload,
    extract_anthropic_vision_text,
    image_base_url,
    image_generation_method,
    is_gpt_image_2_family,
    is_gpt_image_model,
    supports_image_generation,
    supports_vision,
    vision_routes,
)
from core.model_roles import provider_supports_capability, unsupported_capability_message


class VisionSupportTests(unittest.TestCase):
    def test_every_openai_compatible_provider_can_send_images(self) -> None:
        for provider in ("openai", "custom_openai", "siliconflow", "deepseek", "xiaomi", "zhipu", "dashscope"):
            with self.subTest(provider=provider):
                self.assertTrue(supports_vision(provider))
                self.assertTrue(provider_supports_capability(provider, "vision_text"))

    def test_a_new_provider_defaults_to_the_openai_format(self) -> None:
        self.assertTrue(supports_vision("some_new_provider"))

    def test_anthropic_format_is_wired_for_vision_only(self) -> None:
        self.assertTrue(supports_vision("claude"))
        self.assertTrue(provider_supports_capability("claude", "vision_text"))
        self.assertFalse(supports_image_generation("claude"))
        self.assertFalse(provider_supports_capability("claude", "image"))

    def test_local_runners_never_send_images(self) -> None:
        for provider in ("ollama", "lm_studio", "custom_local", ""):
            self.assertFalse(supports_vision(provider))

    def test_zhipu_and_dashscope_use_chat_completions(self) -> None:
        for provider in ("zhipu", "dashscope", "deepseek", "xiaomi", "siliconflow"):
            self.assertEqual(vision_routes(provider, ""), ["chat"])
        self.assertEqual(vision_routes("openai", ""), ["responses", "chat"])
        self.assertEqual(vision_routes("custom_openai", "https://api.siliconflow.cn/v1"), ["chat"])
        self.assertEqual(vision_routes("zhipu", "", "responses"), ["responses"])

    def test_providers_without_a_base_url_field_use_their_fixed_endpoint(self) -> None:
        from config import DASHSCOPE_OPENAI_BASE_URL, ZHIPU_OPENAI_BASE_URL

        self.assertEqual(image_base_url("zhipu", ""), ZHIPU_OPENAI_BASE_URL.rstrip("/"))
        self.assertEqual(image_base_url("dashscope", ""), DASHSCOPE_OPENAI_BASE_URL.rstrip("/"))
        self.assertEqual(image_base_url("openai", ""), "https://api.openai.com/v1")
        self.assertEqual(image_base_url("claude", ""), "https://api.anthropic.com/v1")
        self.assertEqual(image_base_url("claude", "https://api.anthropic.com"), "https://api.anthropic.com/v1")
        self.assertEqual(
            image_base_url("claude", "https://relay.example/anthropic/v1/"),
            "https://relay.example/anthropic/v1",
        )

    def test_payload_carries_every_image_in_both_formats(self) -> None:
        with TemporaryDirectory() as tmp:
            images = []
            for name in ("a.png", "b.png"):
                path = Path(tmp) / name
                Image.new("RGB", (4, 4), "white").save(path)
                images.append(path)
            chat = build_vision_payload("chat", model="m", instructions="sys", user_text="hi", images=images)
            self.assertEqual(chat["messages"][0], {"role": "system", "content": "sys"})
            parts = chat["messages"][1]["content"]
            self.assertEqual(parts[0], {"type": "text", "text": "hi"})
            self.assertEqual([p["type"] for p in parts[1:]], ["image_url", "image_url"])
            self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/png;base64,"))
            responses = build_vision_payload("responses", model="m", instructions="sys", user_text="hi", images=images)
            self.assertEqual(responses["instructions"], "sys")
            self.assertEqual(
                [p["type"] for p in responses["input"][0]["content"]],
                ["input_text", "input_image", "input_image"],
            )

    def test_anthropic_payload_headers_and_reply_extraction(self) -> None:
        import base64

        headers = anthropic_vision_headers("sk-ant-fake")
        self.assertEqual(
            headers,
            {
                "x-api-key": "sk-ant-fake",
                "anthropic-version": ANTHROPIC_API_VERSION,
                "content-type": "application/json",
            },
        )
        with TemporaryDirectory() as tmp:
            png_path = Path(tmp) / "a.png"
            jpg_path = Path(tmp) / "b.jpg"
            Image.new("RGB", (4, 4), "white").save(png_path, format="PNG")
            Image.new("RGB", (4, 4), "black").save(jpg_path, format="JPEG")
            payload = build_anthropic_vision_payload(
                model="claude-sonnet-4-5",
                instructions="sys",
                user_text="hi",
                images=[png_path, jpg_path],
            )
            self.assertEqual(payload["model"], "claude-sonnet-4-5")
            self.assertEqual(payload["max_tokens"], ANTHROPIC_VISION_MAX_TOKENS)
            self.assertEqual(payload["system"], "sys")
            self.assertEqual(len(payload["messages"]), 1)
            self.assertEqual(payload["messages"][0]["role"], "user")
            parts = payload["messages"][0]["content"]
            self.assertEqual(parts[0], {"type": "text", "text": "hi"})
            self.assertEqual(parts[1]["type"], "image")
            self.assertEqual(parts[1]["source"]["type"], "base64")
            self.assertEqual(parts[1]["source"]["media_type"], "image/png")
            self.assertEqual(base64.b64decode(parts[1]["source"]["data"]), png_path.read_bytes())
            self.assertEqual(parts[2]["source"]["media_type"], "image/jpeg")
            self.assertEqual(base64.b64decode(parts[2]["source"]["data"]), jpg_path.read_bytes())

            without_system = build_anthropic_vision_payload(
                model="claude-sonnet-4-5",
                instructions="",
                user_text="hi",
                images=[png_path],
            )
            self.assertNotIn("system", without_system)

        self.assertEqual(
            extract_anthropic_vision_text(
                {
                    "content": [
                        {"type": "thinking", "thinking": "ignored"},
                        {"type": "text", "text": "AC"},
                        {"type": "text", "text": "D3"},
                    ]
                }
            ),
            "ACD3",
        )
        self.assertEqual(extract_anthropic_vision_text({"content": []}), "")
        self.assertEqual(extract_anthropic_vision_text("not-a-dict"), "")


class ImageGenerationSupportTests(unittest.TestCase):
    def test_only_confirmed_methods_are_wired(self) -> None:
        self.assertEqual(image_generation_method("openai"), "openai")
        self.assertEqual(image_generation_method("custom_openai"), "openai")
        self.assertEqual(image_generation_method("siliconflow"), "siliconflow")
        self.assertEqual(image_generation_method("custom_openai", "https://api.siliconflow.cn/v1"), "siliconflow")
        for provider in ("claude", "zhipu", "dashscope", "deepseek", "xiaomi"):
            with self.subTest(provider=provider):
                self.assertFalse(supports_image_generation(provider))
                self.assertFalse(provider_supports_capability(provider, "image"))

    def test_unwired_message_blames_the_app_and_points_to_custom(self) -> None:
        message = unsupported_capability_message("图像翻译模型", "zhipu", "image")
        self.assertEqual(
            message,
            "智谱 GLM的生成图片功能尚未接入本软件。"
            "如需使用，请在设置中为图像翻译模型改用「自定义配置」，填写兼容 OpenAI 接口的地址。",
        )


class GptImageFamilyTests(unittest.TestCase):
    def test_every_gpt_image_2_version_counts_as_the_new_family(self) -> None:
        for model in ("gpt-image-2", "gpt-image-2.5-flare", "gpt-image-2.6-flare", " GPT-Image-2-mini ", "openai/gpt-image-2.5-sunburst"):
            with self.subTest(model=model):
                self.assertTrue(is_gpt_image_2_family(model))
                self.assertTrue(is_gpt_image_model(model))

    def test_older_and_lookalike_models_do_not(self) -> None:
        for model in ("gpt-image-1", "gpt-image-1.5", "gpt-image-20", "gpt-image-", "", "gemini-2.5-flash-image"):
            with self.subTest(model=model):
                self.assertFalse(is_gpt_image_2_family(model))


if __name__ == "__main__":
    unittest.main()
