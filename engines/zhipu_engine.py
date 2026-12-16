"""智谱 GLM OpenAI-compatible translation engine."""

from config import ZHIPU_OPENAI_BASE_URL
from engines.openai_engine import OpenAIEngine


class ZhipuEngine(OpenAIEngine):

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
            base_url=str(base_url or "").strip() or ZHIPU_OPENAI_BASE_URL,
            engine_name_prefix="zhipu",
            response_label="智谱",
            provider="zhipu",
            thinking=thinking,
        )
