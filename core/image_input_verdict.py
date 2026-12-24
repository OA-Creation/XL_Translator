"""模型能不能识别图片：设置里记下的结论怎么找、怎么读。

只看传进来的设置和配置，不依赖别的模块，设置本身也能用；测试图和存盘在 core/image_input_check.py。
"""

from __future__ import annotations

import hashlib
from typing import Any

IMAGE_INPUT_YES = "yes"
IMAGE_INPUT_NO = "no"
IMAGE_INPUT_UNSEEN = "unseen"
IMAGE_INPUT_RESULTS = frozenset({IMAGE_INPUT_YES, IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN})


def image_input_key(config: Any) -> str:
    """不分用途的一条路：服务商 + 地址 + 协议 + 模型 + 密钥（只取摘要）。"""
    api_key = str(getattr(config, "api_key", "") or "").strip()
    parts = [
        str(getattr(config, "provider", "") or "").strip(),
        str(getattr(config, "base_url", "") or "").strip().rstrip("/"),
        str(getattr(config, "api_mode", "") or "").strip(),
        str(getattr(config, "model", "") or "").strip(),
        hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12] if api_key else "",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:20]


def image_input_verdict(settings: Any, config: Any) -> str:
    """设置里记下的结论：yes / no / unseen；没测过（或配置变了）是 ""。"""
    checks = getattr(settings, "image_input_checks", None) or {}
    entry = checks.get(image_input_key(config))
    result = str(getattr(entry, "result", "") or "")
    return result if result in IMAGE_INPUT_RESULTS else ""
