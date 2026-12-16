"""阿里百炼（通义千问）OpenAI-compatible translation engine."""

from config import DASHSCOPE_OPENAI_BASE_URL
from core.thinking_capabilities import dashscope_thinking_params as dashscope_thinking_params
from engines.openai_engine import OpenAIEngine


class DashscopeEngine(OpenAIEngine):

    def __init__(
        self,
        api_key: str,
        model: str,
        thinking: str = "auto",
        base_url: str = "",
    ):
        super().__init__(
            api_key=api_key,
            model=model,
            base_url=str(base_url or "").strip() or DASHSCOPE_OPENAI_BASE_URL,
            engine_name_prefix="dashscope",
            response_label="百炼",
            provider="dashscope",
            thinking=thinking,
            chat_extra=dashscope_thinking_params(thinking),
        )
