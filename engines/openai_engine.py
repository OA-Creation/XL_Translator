"""OpenAI-compatible translation through the shared text transport."""

from config import OPENAI_BASE_URL
from core.numbered_batch import json_answer_requested
from core.sampling import translation_temperature
from core.text_transport import (
    JSON_OUTPUT_KEY,
    TEMPERATURE_KEY,
    THINKING_KEY,
    partial_without_thinking,
    request_text,
    usable_answer,
)
from core.thinking_capabilities import (
    THINKING_REQUEST_PARAM_NAMES,
    normalize_thinking_mode,
)
from engines.base_engine import BatchTranslateMixin, TranslationEngine


class OpenAIEngine(BatchTranslateMixin, TranslationEngine):

    def __init__(
        self,
        api_key: str,
        # 没有默认模型：模型 ID 只能来自用户选择（实时从 /models 拉取）。
        # 写死一个默认值会随时间过期，而且永远轮不到它生效——调度层一律显式传入。
        model: str,
        base_url: str = "",
        api_mode: str = "auto",
        connection_id: str = "",
        model_role: str = "translation",
        engine_name_prefix: str = "openai",
        response_label: str = "OpenAI",
        chat_extra: dict | None = None,
        provider: str = "",
        thinking: str = "auto",
    ):
        self._connection_id = connection_id
        self._model_role = model_role
        self._model = model
        self._api_key = api_key
        self._base_url = str(base_url or OPENAI_BASE_URL).rstrip("/")
        self._api_mode = str(api_mode or "").strip()
        self._engine_name_prefix = str(engine_name_prefix or "openai").strip()
        self._response_label = str(response_label or "OpenAI").strip()
        self._provider = str(provider or engine_name_prefix or "openai").strip()
        self._thinking = normalize_thinking_mode(thinking)
        self._chat_extra = dict(chat_extra or {})

    @property
    def engine_name(self) -> str:
        return f"{self._engine_name_prefix}/{self._model}"

    def rebind(self, api_key: str, base_url: str, model: str) -> None:
        """Update credentials, endpoint, and model in place (e.g. after token refresh)."""
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model

    def _call_api(self, system: str, user_msg: str) -> str:
        extra = self._chat_extra
        if (
            self._thinking != "auto"
            and not (set(extra) & THINKING_REQUEST_PARAM_NAMES)
        ):
            extra = {
                **extra,
                THINKING_KEY: {
                    "provider": self._provider,
                    "base_url": self._base_url,
                    "thinking": self._thinking,
                },
            }
        if json_answer_requested():
            # 带编号返回时要服务商只返回 JSON（细则 5.4，开关 json_output）。
            extra = {**extra, JSON_OUTPUT_KEY: True}
        temperature = translation_temperature() if self._model_role == "translation" else None
        if temperature is not None:
            extra = {**extra, TEMPERATURE_KEY: temperature}
        request = f"{system}\n{user_msg}"
        with partial_without_thinking(request):
            text, self.last_route = request_text(
                base_url=self._base_url, api_key=self._api_key, model=self._model,
                system=system, user=user_msg, api_mode=self._api_mode or "auto",
                connection_id=self._connection_id,
                model_role=self._model_role,
                chat_extra=extra,
            )
        return usable_answer(text, request)

    def _call_responses_api(self, system: str, user_msg: str) -> str:
        extra = None
        if self._thinking != "auto":
            extra = {
                THINKING_KEY: {
                    "provider": self._provider,
                    "base_url": self._base_url,
                    "thinking": self._thinking,
                },
            }
        return request_text(
            base_url=self._base_url, api_key=self._api_key, model=self._model,
            system=system, user=user_msg, api_mode="responses",
            connection_id=self._connection_id,
            model_role=self._model_role,
            chat_extra=extra,
        )[0]

    def chat(self, system: str, user: str) -> str:
        return self._call_api(system, user)
