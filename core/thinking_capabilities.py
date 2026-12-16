"""全服务商自适应思考档位识别、跨厂商协议参数映射与 400 降级缓存。

三级联动：
1. 接口实时元数据优先（OpenRouter / LiteLLM / Gemini / Ollama 等 catalog 返回的能力字段）；
2. 内置离线规则表（零外网硬依赖，按 provider + base_url host + model_id 识别）；
3. 400/422 静默剥离兜底（本进程按端点+模型记住不支持思考参数的网关，自动重发不中断任务）。
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

THINKING_MODES: tuple[str, ...] = ("auto", "off", "low", "medium", "high", "on")

HYBRID_LEVELS: tuple[str, ...] = ("auto", "off", "low", "medium", "high")
EFFORT_ONLY_LEVELS: tuple[str, ...] = ("auto", "low", "medium", "high")
TOGGLE_LEVELS: tuple[str, ...] = ("auto", "off", "on")

# 所有可能被不同服务商/中转站用于控制思考的参数名。400/422 拒收时统一可剥离。
THINKING_REQUEST_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "enable_thinking",
        "thinking_budget",
        "reasoning_effort",
        "reasoning",
        "thinking",
        "thinking_config",
        "thinkingConfig",
    }
)

# 阿里百炼 / DashScope 与 Gemini 档位 token 预算。
_BUDGET_TOKENS_BY_LEVEL: dict[str, int] = {
    "low": 1024,
    "medium": 4096,
    "high": 16384,
    "on": 4096,
}

# Anthropic Claude 思考预算：总保证 1024 <= budget_tokens < max_tokens。
_CLAUDE_BUDGET_BY_LEVEL: dict[str, int] = {
    "low": 1024,
    "medium": 2048,
    "high": 4096,
    "on": 2048,
}

# 本进程记忆：对某些第三方中转站/自建网关拒绝思考参数的 (normalized_base_url, model) 不再重复发送。
_UNSUPPORTED_THINKING_ENDPOINTS: set[tuple[str, str]] = set()
_UNSUPPORTED_LOCK = threading.RLock()


@dataclass(frozen=True)
class ThinkingCapability:
    """单个模型的思考能力与推荐档位。"""

    supported: bool
    levels: tuple[str, ...] = ()
    recommended: str = ""
    protocol: str = "none"
    source: str = "unknown"
    fixed_thinking: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "levels": list(self.levels),
            "recommended": self.recommended,
            "protocol": self.protocol,
            "source": self.source,
            "fixed_thinking": self.fixed_thinking,
        }


def normalize_thinking_mode(value: object) -> str:
    """思考档位合法值归一化：认 auto / off / low / medium / high / on，其余按 auto。"""
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in THINKING_MODES else "auto"


def _endpoint_key(base_url: str, model: str) -> tuple[str, str]:
    return (
        str(base_url or "").strip().rstrip("/").lower(),
        str(model or "").strip().lower(),
    )


def mark_thinking_unsupported(base_url: str, model: str) -> None:
    """记录本进程中该端点+模型不支持思考参数，后续请求直接跳过注入。"""
    key = _endpoint_key(base_url, model)
    if not key[0] and not key[1]:
        return
    with _UNSUPPORTED_LOCK:
        _UNSUPPORTED_THINKING_ENDPOINTS.add(key)


def is_thinking_unsupported(base_url: str, model: str) -> bool:
    """检查该端点+模型是否已在本进程中被标记为不支持思考参数。"""
    key = _endpoint_key(base_url, model)
    with _UNSUPPORTED_LOCK:
        return key in _UNSUPPORTED_THINKING_ENDPOINTS


def clear_thinking_unsupported_cache() -> None:
    """清空进程内思考参数不支持缓存（供单测隔离使用）。"""
    with _UNSUPPORTED_LOCK:
        _UNSUPPORTED_THINKING_ENDPOINTS.clear()


def _extract_host(base_url: str) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
    return (parsed.hostname or "").lower()


def _normalize_model_stem(model_id: str) -> str:
    """剥离 OpenRouter / SiliconFlow / Gemini 等常见厂商前缀，保留核心模型标识。"""
    cleaned = str(model_id or "").strip().lower()
    if not cleaned:
        return ""
    cleaned = cleaned.removeprefix("models/")
    # 处理如 openai/o3-mini、Pro/Qwen/Qwen3-32B、anthropic/claude-sonnet-4 等多层斜杠前缀
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    # 去掉 OpenRouter 的 :free / :thinking 等后缀，保留 :thinking 语义单独判断
    return cleaned


def _strip_colon_tag(stem: str) -> str:
    if ":" not in stem:
        return stem
    return stem.split(":", 1)[0]


def _resolve_protocol(provider: str, host: str, stem: str) -> str:
    p = str(provider or "").strip().lower()
    if p == "ollama":
        return "ollama_think"
    if p == "dashscope" or "dashscope" in host or host.endswith("aliyuncs.com"):
        return "dashscope_thinking"
    if p == "claude" or "anthropic.com" in host:
        return "anthropic_thinking"
    if p == "zhipu" or "bigmodel.cn" in host:
        return "zhipu_thinking"
    if p == "gemini" or "generativelanguage.googleapis.com" in host:
        return "gemini_thinking"
    if p == "volcengine" or "volces.com" in host or "volcengine" in host:
        return "doubao_thinking"
    if p == "siliconflow" or host.endswith(("siliconflow.cn", "siliconflow.com")):
        if re.match(
            r"^(?:qwen[3-9]\d*|glm-(?:4\.[5-9]|[5-9]\d*)|deepseek-v(?:3\.[1-9]|[4-9]\d*))",
            stem,
        ):
            return "dashscope_thinking"
        return "openai_effort"
    if stem.startswith("doubao-"):
        return "doubao_thinking"
    if re.match(r"^glm-(?:4\.[5-9]|[5-9]\d*)(?:$|[-.])", stem):
        return "zhipu_thinking"
    if re.match(r"^qwen[3-9]\d*(?:$|[-.:])", stem):
        return "dashscope_thinking"
    return "openai_effort"


# ── 第 2 级：内置离线能力规则表 ──────────────────────────────────────────

# 明确不支持思考的常见非思考模型（先拦截，避免误命中）
_NON_THINKING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^gpt-3\.5(?:$|[-.])"),
    re.compile(r"^gpt-4(?:$|-turbo|-32k|-0)"),
    re.compile(r"^gpt-4o(?:$|[-.])"),
    re.compile(r"^chatgpt-4o(?:$|[-.])"),
    re.compile(r"^gpt-4\.1(?:$|[-.])"),
    re.compile(r"^gpt-\d+(?:\.\d+)?-chat(?:$|[-.])"),
    re.compile(r"^claude-1(?:$|[-.])"),
    re.compile(r"^claude-2(?:$|[-.])"),
    re.compile(r"^claude-instant(?:$|[-.])"),
    re.compile(r"^claude-3-(?:opus|sonnet|haiku)(?:$|[-.])"),
    re.compile(r"^claude-3[.-]5-(?:haiku|sonnet)(?:$|[-.])"),
    re.compile(r"^claude-(?:opus|sonnet|haiku)-3(?:$|[.-][05](?:$|[-.]))"),
    re.compile(r"^claude-haiku-4[.-]0(?:$|[-.])"),
    re.compile(r"^claude-4(?:[.-]0)?-haiku(?:$|[-.])"),
    re.compile(r"^gemini-1\.[05](?:$|[-.])"),
    re.compile(r"^gemini-2\.0-flash(?:-lite|-exp|-001)?$"),
    re.compile(r"^qwen-(?:max|plus|turbo|long)(?:$|-latest$|-2024|-0)"),
    re.compile(r"^qwen2(?:\.5)?(?:$|[-.:])"),
    re.compile(r"^qwen[3-9]\d*(?:[.-][a-z0-9]+)*-instruct(?:$|[-.])"),
    re.compile(r"^deepseek-chat(?:$|[-.])"),
    re.compile(r"^deepseek-v3(?:-0324)?$"),
    re.compile(r"^glm-4(?:$|-plus|-air|-flash|-long|-0520)"),
)

# 固定强制思考、无强度分档的模型（不能关闭、也无多档强度，不渲染假按钮）
_FIXED_REASONING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^deepseek-reasoner(?:$|[-.])"),
    re.compile(r"^deepseek-r[1-9]\d*(?:$|[-.:])"),
    re.compile(r"^qwq(?:$|[-.:])"),
    re.compile(r"^gemini-2\.0-flash-thinking(?:$|[-.])"),
    re.compile(r"^glm-z[1-9]\d*(?:$|[-.])"),
    re.compile(r"^kimi-k2[.-]thinking(?:$|[-.])"),
    re.compile(r"^o1-(?:mini|preview)(?:$|[-.])"),
)

# 纯推理可调强度模型（不可关闭思考，只支持 low / medium / high + auto，文档翻译推荐 low）
_EFFORT_ONLY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^o1(?:$|-pro|-\d{4})"),
    re.compile(r"^o[3-9]\d*(?:$|[-.])"),
    re.compile(r"^gpt-[5-9]\d*(?:$|[-.])"),
    re.compile(r"^gemini-(?:2\.5|[3-9]\d*(?:\.\d+)?)-pro(?:$|[-.])"),
    re.compile(r"^grok-(?:3-mini|[4-9]\d*)(?:$|[-.])"),
    re.compile(r"^qwen[3-9]\d*(?:[.-][a-z0-9]+)*-thinking(?:$|[-.])"),
)

# 混合可选开关 + 预算/档位模型（支持 auto / off / low / medium / high，文档翻译推荐 off）
_HYBRID_THINKING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^claude-3[.-]7-sonnet(?:$|[-.])"),
    re.compile(r"^claude-sonnet-3[.-]7(?:$|[-.])"),
    re.compile(r"^claude-haiku-(?:4[.-][5-9]|[5-9]\d*)(?:$|[-.])"),
    re.compile(r"^claude-(?:4[.-][5-9]|[5-9]\d*)(?:[.-]\d+)*-haiku(?:$|[-.])"),
    re.compile(r"^claude-(?:sonnet|opus)-[4-9]\d*(?:$|[-.])"),
    re.compile(r"^claude-[4-9]\d*(?:[.-]\d+)*-(?:sonnet|opus)(?:$|[-.])"),
    re.compile(r"^claude-[4-9]\d*(?:$|[-.])"),
    re.compile(r"^qwen[3-9]\d*(?:$|[-.:])"),
    re.compile(r"^qwen-(?:plus|turbo|max)-202[5-9]"),
    re.compile(r"^gemini-(?:2\.5|[3-9]\d*(?:\.\d+)?)-flash(?:$|[-.])"),
    re.compile(r"^glm-(?:4\.[5-9]|[5-9]\d*)(?:$|[-.])"),
    re.compile(r"^doubao-seed-(?:1[.-][6-9]|[2-9]\d*)(?:$|[-.])"),
    re.compile(r"^doubao-(?:1[.-][5-9]|[2-9]\d*)[.-]thinking(?:$|[-.])"),
    re.compile(r"^deepseek-v(?:3\.[1-9]|[4-9]\d*)(?:$|[-.])"),
)

# Ollama 本地支持 think: true/false 开关的模型族
_OLLAMA_THINK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^qwen[3-9]\d*(?:$|[-.:])"),
    re.compile(r"^deepseek-r[1-9]\d*(?:$|[-.:])"),
    re.compile(r"^qwq(?:$|[-.:])"),
    re.compile(r"^magistral(?:$|[-.:])"),
    re.compile(r"^gpt-oss(?:$|[-.:])"),
)


def detect_thinking_capability(
    *,
    provider: str = "",
    base_url: str = "",
    model: str = "",
) -> ThinkingCapability:
    """第 2 级离线能力识别：按 (provider, base_url, model) 判定思考支持情况与真实档位。"""
    raw_model = str(model or "").strip()
    if not raw_model:
        return ThinkingCapability(supported=False, source="unknown")

    provider_name = str(provider or "").strip().lower()
    host = _extract_host(base_url)
    stem_with_tag = _normalize_model_stem(raw_model)
    stem = _strip_colon_tag(stem_with_tag)

    # Ollama 独立处理：支持 boolean think: true/false，不虚构 low/medium/high 预算。
    if provider_name == "ollama":
        if any(pat.search(stem) for pat in _OLLAMA_THINK_PATTERNS):
            return ThinkingCapability(
                supported=True,
                levels=TOGGLE_LEVELS,
                recommended="off",
                protocol="ollama_think",
                source="builtin_rules",
            )
        return ThinkingCapability(
            supported=False,
            levels=(),
            recommended="",
            protocol="none",
            source="builtin_rules",
        )

    # 1. 明确非思考模型
    if any(pat.search(stem) for pat in _NON_THINKING_PATTERNS):
        return ThinkingCapability(
            supported=False,
            levels=(),
            recommended="",
            protocol="none",
            source="builtin_rules",
        )

    # 2. 固定强制思考且无强度分档的模型（不渲染假按钮）
    if any(pat.search(stem) for pat in _FIXED_REASONING_PATTERNS):
        return ThinkingCapability(
            supported=False,
            levels=(),
            recommended="",
            protocol="none",
            source="builtin_rules",
            fixed_thinking=True,
        )

    protocol = _resolve_protocol(provider_name, host, stem)

    # 3. 纯推理可调强度模型（不可关闭，推荐 low）
    if any(pat.search(stem) for pat in _EFFORT_ONLY_PATTERNS):
        return ThinkingCapability(
            supported=True,
            levels=EFFORT_ONLY_LEVELS,
            recommended="low",
            protocol=protocol,
            source="builtin_rules",
        )

    # 4. 混合可选开关/预算模型（可关闭，文档翻译推荐 off）
    if any(pat.search(stem) for pat in _HYBRID_THINKING_PATTERNS) or stem_with_tag.endswith(":thinking"):
        return ThinkingCapability(
            supported=True,
            levels=HYBRID_LEVELS,
            recommended="off",
            protocol=protocol,
            source="builtin_rules",
        )

    return ThinkingCapability(
        supported=False,
        levels=(),
        recommended="",
        protocol="none",
        source="unknown",
    )


# ── 第 1 级：接口实时元数据解析（/api/models/catalog）────────────────────

def _capability_from_catalog_item(
    item: dict[str, Any],
    *,
    provider: str,
    base_url: str,
    model_id: str,
) -> ThinkingCapability | None:
    """从单条上游 /models 元数据中提取思考能力；无法确定时返回 None 交由第 2 级兜底。"""
    provider_name = str(provider or "").strip().lower()
    host = _extract_host(base_url)
    stem = _strip_colon_tag(_normalize_model_stem(model_id))
    protocol = _resolve_protocol(provider_name, host, stem)

    # 1. OpenRouter / LiteLLM Proxy: supported_parameters
    supported_params = item.get("supported_parameters")
    if isinstance(supported_params, list):
        param_set = {str(p or "").strip().lower() for p in supported_params}
        if param_set & {"reasoning", "include_reasoning", "reasoning_effort"}:
            # 若该模型本身是不可关闭的纯推理型，不提供假的 off 档位
            offline = detect_thinking_capability(provider=provider_name, base_url=base_url, model=model_id)
            if offline.supported and "off" not in offline.levels:
                return ThinkingCapability(
                    supported=True,
                    levels=offline.levels,
                    recommended=offline.recommended,
                    protocol=offline.protocol or protocol,
                    source="catalog_meta",
                )
            if offline.fixed_thinking and "reasoning_effort" not in param_set:
                return ThinkingCapability(
                    supported=False,
                    levels=(),
                    recommended="",
                    protocol="none",
                    source="catalog_meta",
                    fixed_thinking=True,
                )
            return ThinkingCapability(
                supported=True,
                levels=HYBRID_LEVELS,
                recommended="off",
                protocol=protocol,
                source="catalog_meta",
            )
        # 明确给出了完整的 supported_parameters 列表但不含任何思考参数
        if param_set:
            return ThinkingCapability(
                supported=False,
                levels=(),
                recommended="",
                protocol="none",
                source="catalog_meta",
            )

    # 2. Gemini 原生 models.list 的 thinking 布尔属性
    if isinstance(item.get("thinking"), bool):
        if not item["thinking"]:
            return ThinkingCapability(
                supported=False,
                levels=(),
                recommended="",
                protocol="none",
                source="catalog_meta",
            )
        offline = detect_thinking_capability(provider=provider_name, base_url=base_url, model=model_id)
        if offline.supported and "off" not in offline.levels:
            levels = EFFORT_ONLY_LEVELS
            recommended = "low"
        else:
            levels = HYBRID_LEVELS
            recommended = "off"
        return ThinkingCapability(
            supported=True,
            levels=levels,
            recommended=recommended,
            protocol="gemini_thinking" if (provider_name == "gemini" or "googleapis.com" in host) else protocol,
            source="catalog_meta",
        )

    # 3. LiteLLM / 网关通用 supports_reasoning 字段
    if isinstance(item.get("supports_reasoning"), bool):
        if not item["supports_reasoning"]:
            return ThinkingCapability(
                supported=False,
                levels=(),
                recommended="",
                protocol="none",
                source="catalog_meta",
            )
        offline = detect_thinking_capability(provider=provider_name, base_url=base_url, model=model_id)
        levels = offline.levels if offline.supported else HYBRID_LEVELS
        recommended = offline.recommended if offline.supported else "off"
        return ThinkingCapability(
            supported=True,
            levels=levels,
            recommended=recommended,
            protocol=offline.protocol if offline.supported else protocol,
            source="catalog_meta",
        )

    # 4. Ollama 模型信息 capabilities: ["completion", "thinking", ...]
    caps = item.get("capabilities")
    if isinstance(caps, list):
        cap_set = {str(c or "").strip().lower() for c in caps}
        if "thinking" in cap_set or "reasoning" in cap_set:
            if provider_name == "ollama":
                return ThinkingCapability(
                    supported=True,
                    levels=TOGGLE_LEVELS,
                    recommended="off",
                    protocol="ollama_think",
                    source="catalog_meta",
                )
            return ThinkingCapability(
                supported=True,
                levels=HYBRID_LEVELS,
                recommended="off",
                protocol=protocol,
                source="catalog_meta",
            )

    return None


def extract_catalog_capabilities(
    payload: object,
    *,
    provider: str = "",
    base_url: str = "",
    models: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """合并第 1 级（上游 catalog 元数据）与第 2 级（内置离线规则），返回 model_id -> capability 字典。"""
    raw_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(payload, dict):
        raw_items = payload.get("data")
        if raw_items is None:
            raw_items = payload.get("models")
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                if mid and mid not in raw_by_id:
                    raw_by_id[mid] = item

    target_models = list(models) if models is not None else list(raw_by_id.keys())
    capabilities: dict[str, dict[str, Any]] = {}
    for model_id in target_models:
        item = raw_by_id.get(model_id)
        cap = (
            _capability_from_catalog_item(
                item,
                provider=provider,
                base_url=base_url,
                model_id=model_id,
            )
            if item is not None
            else None
        )
        if cap is None:
            cap = detect_thinking_capability(
                provider=provider,
                base_url=base_url,
                model=model_id,
            )
        capabilities[model_id] = cap.to_dict()
    return capabilities


# ── 跨厂商协议参数映射 ───────────────────────────────────────────────────

def dashscope_thinking_params(thinking: str) -> dict[str, Any]:
    """阿里百炼 / DashScope 参数映射；保持 auto -> {}、off -> False、on -> True 向后兼容。"""
    mode = normalize_thinking_mode(thinking)
    if mode == "auto":
        return {}
    if mode == "off":
        return {"enable_thinking": False}
    if mode == "on":
        return {"enable_thinking": True}
    budget = _BUDGET_TOKENS_BY_LEVEL.get(mode)
    if budget is not None:
        return {"enable_thinking": True, "thinking_budget": budget}
    return {}


def claude_thinking_params(thinking: str, max_tokens: int) -> dict[str, Any]:
    """Anthropic Claude 思考参数映射：off / auto 不发；low/medium/high 保证 budget_tokens < max_tokens。"""
    mode = normalize_thinking_mode(thinking)
    if mode in {"auto", "off"}:
        return {}
    budget = _CLAUDE_BUDGET_BY_LEVEL.get(mode, 2048)
    # Anthropic 硬性约束：1024 <= budget_tokens < max_tokens，且需给译文留出输出空间。
    safe_cap = int(max_tokens) - 1024
    if safe_cap < 1024:
        return {}
    clamped = min(budget, safe_cap)
    return {"thinking": {"type": "enabled", "budget_tokens": clamped}}


def gemini_thinking_params(thinking: str, model: str = "") -> dict[str, Any]:
    """Google Gemini 原生 thinkingConfig 参数映射（供原生/代理构造使用）。"""
    mode = normalize_thinking_mode(thinking)
    if mode == "auto":
        return {}
    stem = _strip_colon_tag(_normalize_model_stem(model))
    if mode == "off":
        # gemini-2.5-pro / gemini-3+-pro 不允许 budget=0
        if re.match(r"^gemini-(?:2\.5|[3-9]\d*(?:\.\d+)?)-pro(?:$|[-.])", stem):
            return {}
        return {"thinkingConfig": {"thinkingBudget": 0}}
    budget = _BUDGET_TOKENS_BY_LEVEL.get(mode, 4096)
    return {"thinkingConfig": {"thinkingBudget": budget}}


def ollama_thinking_params(thinking: str) -> dict[str, Any]:
    """Ollama /api/chat 思考参数映射：off -> think: False，其余开启档位 -> think: True。"""
    mode = normalize_thinking_mode(thinking)
    if mode == "auto":
        return {}
    if mode == "off":
        return {"think": False}
    return {"think": True}


def build_openai_compatible_thinking_params(
    *,
    provider: str = "",
    base_url: str = "",
    model: str = "",
    thinking: str = "auto",
    route_mode: str = "chat",
) -> dict[str, Any]:
    """OpenAI / Responses / 兼容网关的思考参数映射。"""
    mode = normalize_thinking_mode(thinking)
    if mode == "auto":
        return {}
    if is_thinking_unsupported(base_url, model):
        return {}

    cap = detect_thinking_capability(provider=provider, base_url=base_url, model=model)
    provider_name = str(provider or "").strip().lower()
    host = _extract_host(base_url)
    stem = _strip_colon_tag(_normalize_model_stem(model))
    protocol = cap.protocol if cap.protocol != "none" else _resolve_protocol(provider_name, host, stem)

    # Responses API：只接受 reasoning: {"effort": "low"|"medium"|"high"}，不发 off / enable_thinking。
    if route_mode == "responses":
        if mode == "off":
            return {}
        effort = "medium" if mode == "on" else mode
        if effort in {"low", "medium", "high"}:
            return {"reasoning": {"effort": effort}}
        return {}

    # Chat Completions 路由按服务商协议映射
    if protocol == "dashscope_thinking":
        if mode == "off" and cap.supported and "off" not in cap.levels:
            return {}
        return dashscope_thinking_params(mode)

    if protocol in {"zhipu_thinking", "doubao_thinking"}:
        if mode == "off":
            return {"thinking": {"type": "disabled"}}
        return {"thinking": {"type": "enabled"}}

    if protocol == "gemini_thinking":
        if mode == "off":
            if cap.supported and "off" not in cap.levels:
                return {}
            return {"reasoning_effort": "none"}
        effort = "medium" if mode == "on" else mode
        return {"reasoning_effort": effort} if effort in {"low", "medium", "high"} else {}

    # 标准 OpenAI / OpenRouter / 通用兼容接口
    if mode == "off":
        # OpenAI 纯推理模型（o1/o3/o4-mini/gpt-5）绝不发非法 off
        if cap.supported and "off" not in cap.levels:
            return {}
        if cap.fixed_thinking or not cap.supported:
            return {}
        return {"reasoning_effort": "none"}

    effort = "medium" if mode == "on" else mode
    if effort in {"low", "medium", "high"}:
        return {"reasoning_effort": effort}
    return {}
