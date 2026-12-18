"""图片请求：把图片发给模型、取回结果的统一入口。

「图像翻译」（出图）和「图像翻译审核」（看图）以前各写一套发图片的代码，前面再各挡一张
服务商名单：名单外的服务商一律不放行，哪怕它的看图模型完全能用（如智谱、阿里百炼，
它们本来就是 OpenAI 兼容接口）。

这里改成按**接口写法**决定图片怎么发，而不是按服务商名字：

* 看图：每家服务商登记一种图片写法（``PROVIDER_IMAGE_FORMATS``，没登记的按 OpenAI 写法）。
  本软件实现了哪种写法，用这种写法的服务商就都能看图；模型本身能不能看图由「测试连接」
  实际发一张小图来判断。新增一家 OpenAI 兼容的服务商不用改这里任何一行。
* 出图：各家接口差别很大，只接已确认过的方式（``IMAGE_GENERATION_METHODS``），不替其他
  服务商去猜。要接新的一家，在这里给它登记一种方式、在 image_generation 里实现即可。

这一层不依赖 model_roles，只认服务商 id 字符串，model_roles 的能力判断反过来调用这里。
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from config import (
    DASHSCOPE_OPENAI_BASE_URL,
    ZHIPU_OPENAI_BASE_URL,
    is_siliconflow_endpoint,
    normalize_cloud_base_url,
)

# ── 图片写法 ────────────────────────────────────────────────
OPENAI_FORMAT = "openai"
ANTHROPIC_FORMAT = "anthropic"

# 每家服务商发图片用的写法。没列出的服务商（包括以后新增的 OpenAI 兼容服务商）按 OpenAI 写法。
PROVIDER_IMAGE_FORMATS: dict[str, str] = {
    "claude": ANTHROPIC_FORMAT,
}

# 本软件已经实现的看图写法。
IMPLEMENTED_VISION_FORMATS = frozenset({OPENAI_FORMAT, ANTHROPIC_FORMAT})

# 本地运行器只做文字翻译，不参与图片请求。
LOCAL_PROVIDERS = frozenset({"ollama", "lm_studio", "custom_local"})


# 设置里不让填 Base URL 的服务商（文本翻译引擎里写死了地址），图片请求用同一个地址。
_FIXED_OPENAI_BASE_URLS = {
    "zhipu": ZHIPU_OPENAI_BASE_URL,
    "dashscope": DASHSCOPE_OPENAI_BASE_URL,
}


def image_base_url(provider: str, base_url: str) -> str:
    """图片请求发往的接口地址（不带结尾斜杠）。"""
    provider_name = str(provider or "").strip()
    cleaned = str(base_url or "").strip()
    if cleaned:
        return normalize_cloud_base_url(provider_name, cleaned)
    fixed = _FIXED_OPENAI_BASE_URLS.get(provider_name)
    if fixed:
        return fixed.rstrip("/")
    return normalize_cloud_base_url(provider_name, "")


def provider_image_format(provider: str) -> str:
    return PROVIDER_IMAGE_FORMATS.get(str(provider or "").strip(), OPENAI_FORMAT)


def supports_vision(provider: str) -> bool:
    """这家服务商的看图请求本软件是否已经能发（不代表所选模型一定能看图）。"""
    value = str(provider or "").strip()
    if not value or value in LOCAL_PROVIDERS:
        return False
    return provider_image_format(value) in IMPLEMENTED_VISION_FORMATS


# ── 看图：OpenAI 写法的两种接口 ─────────────────────────────
# 没有 OpenAI ``/responses`` 接口、只能走 ``/chat/completions`` 的服务商。
# DeepSeek 的图片输入以 /chat/completions 为准（官方视觉指南的首选写法）；小米 MiMo、
# 智谱（GLM 视觉模型）、阿里百炼兼容模式（通义千问 VL）的官方看图示例同样只有
# /chat/completions，不去试 /responses。
CHAT_COMPLETIONS_ONLY_PROVIDERS = frozenset(
    {
        "siliconflow",
        "deepseek",
        "xiaomi",
        "zhipu",
        "dashscope",
        "volcengine",
        "kimi",
        "minimax",
        "tencent",
        "qianfan",
    }
)
VISION_ROUTE_PATHS = {"chat": "chat/completions", "responses": "responses"}


def vision_routes(provider: str, base_url: str, api_mode: str = "") -> list[str]:
    """看图请求依次尝试的接口，和文本翻译共用连接上的「文本请求协议」设置。

    指定了协议就只走那一种；自动时先走 ``/responses``（OpenAI 与多数中转站已验证），
    对方没有这个接口再换 chat。只有 chat 接口的服务商直接走 chat。
    """
    mode = str(api_mode or "auto").strip()
    mode = {"codex_responses": "responses", "chat_completions": "chat"}.get(mode, mode)
    if mode in VISION_ROUTE_PATHS:
        return [mode]
    if provider in CHAT_COMPLETIONS_ONLY_PROVIDERS or is_siliconflow_endpoint(provider, base_url):
        return ["chat"]
    return ["responses", "chat"]


def _image_mime_type(path: Path, raw: bytes) -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".webp":
        return "image/webp"
    return "image/png"


def _image_mime_and_b64(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    mime = _image_mime_type(path, raw)
    return mime, base64.b64encode(raw).decode("ascii")


def image_data_url(path: Path) -> str:
    mime, data = _image_mime_and_b64(path)
    return f"data:{mime};base64,{data}"


def build_vision_payload(
    route: str,
    *,
    model: str,
    instructions: str,
    user_text: str,
    images: list[Path],
    stream: bool = False,
) -> dict[str, Any]:
    """同一组「说明 + 文字 + 若干图片」按接口写成请求体。"""
    if route == "chat":
        content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        content += [{"type": "image_url", "image_url": {"url": image_data_url(p)}} for p in images]
        return {
            "model": model,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": content},
            ],
            "stream": bool(stream),
        }
    content = [{"type": "input_text", "text": user_text}]
    content += [{"type": "input_image", "image_url": image_data_url(p)} for p in images]
    return {
        "model": model,
        "instructions": instructions,
        "input": [{"role": "user", "content": content}],
        "store": False,
        "stream": bool(stream),
    }


# ── 看图：Anthropic Messages API ─────────────────────────────
ANTHROPIC_VISION_PATH = "messages"
ANTHROPIC_API_VERSION = "2023-06-01"
ANTHROPIC_VISION_MAX_TOKENS = 4096


def anthropic_vision_headers(api_key: str) -> dict[str, str]:
    """Anthropic Messages API 看图请求头。"""
    return {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_API_VERSION,
        "content-type": "application/json",
    }


def build_anthropic_vision_payload(
    *,
    model: str,
    instructions: str,
    user_text: str,
    images: list[Path],
    max_tokens: int = ANTHROPIC_VISION_MAX_TOKENS,
) -> dict[str, Any]:
    """同一组「说明 + 文字 + 若干图片」按 Anthropic Messages API 写成请求体。"""
    content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
    for path in images:
        mime, data = _image_mime_and_b64(path)
        content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": data,
                },
            }
        )
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens),
        "messages": [{"role": "user", "content": content}],
    }
    if instructions:
        payload["system"] = instructions
    return payload


def extract_anthropic_vision_text(payload: Any) -> str:
    """从 Anthropic Messages 回包的 content 里拼接所有 text 块的正文。"""
    if not isinstance(payload, dict):
        return ""
    content = payload.get("content")
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "".join(parts).strip()


# ── 出图：只接已确认过的方式 ───────────────────────────────
# openai：gpt-image 系列走 /images/edits，其余模型走 /responses 的 image_generation 工具。
# siliconflow：硅基流动自己的 /images/generations（原图放在 image 字段）。
IMAGE_GENERATION_METHODS: dict[str, str] = {
    "openai": "openai",
    "custom_openai": "openai",
    "siliconflow": "siliconflow",
}


def supports_image_generation(provider: str) -> bool:
    return str(provider or "").strip() in IMAGE_GENERATION_METHODS


def image_generation_method(provider: str, base_url: str = "") -> str:
    """这条连接的出图方式；「自定义配置」填了硅基流动的地址时也走硅基流动的方式。"""
    if is_siliconflow_endpoint(provider, base_url):
        return "siliconflow"
    return IMAGE_GENERATION_METHODS.get(str(provider or "").strip(), "")


# ── 出图：gpt-image 系列哪些是「新一代」 ─────────────────────
# gpt-image-2 起，尺寸可以按 16 像素自由指定，所以能按原页比例要图；gpt-image-1 等老模型
# 只认三种固定尺寸（1024×1024、1024×1536、1536×1024）。
# 以前只认名字一字不差的 ``gpt-image-2``，gpt-image-2.5-flare、gpt-image-2.6-flare 这类
# 后续版本全被当成老模型，只能要固定的 1024×1536，A4 页比例不对，回来又补一圈白边。
# 现在名字以 gpt-image-2 开头（后面是结尾、「.」或「-」）的都算新一代；
# gpt-image-20 这种恰好以 2 开头的数字不算。中转站写成「厂商/模型」的取最后一段来认。
GPT_IMAGE_MODEL_PREFIX = "gpt-image-"
GPT_IMAGE_2_FAMILY = "gpt-image-2"


def _bare_model_name(model: str) -> str:
    return str(model or "").strip().lower().rsplit("/", 1)[-1]


def is_gpt_image_model(model: str) -> bool:
    """gpt-image 系列（走 /images/edits、请求时带 size）。"""
    return _bare_model_name(model).startswith(GPT_IMAGE_MODEL_PREFIX)


def is_gpt_image_2_family(model: str) -> bool:
    """gpt-image-2 及其后续版本：尺寸能按原页比例自由指定。"""
    name = _bare_model_name(model)
    if not name.startswith(GPT_IMAGE_2_FAMILY):
        return False
    rest = name[len(GPT_IMAGE_2_FAMILY):]
    return rest == "" or rest[0] in ".-"
