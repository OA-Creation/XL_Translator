"""
Ollama 本地 LLM 翻译引擎。
支持 asyncio.gather 并发批次（M5 Pro / 高性能本地机器优化）。
文件级串行，批次级并发。
"""
import asyncio
import json
import math

from loguru import logger

from config import OLLAMA_BASE_URL, OLLAMA_TIMEOUT, RETRY_MAX_ATTEMPTS
from core import prompt_v2, system_proxy
from core.prompt_cache import plain_system
from core.thinking_capabilities import (
    is_thinking_unsupported,
    mark_thinking_unsupported,
    normalize_thinking_mode,
    ollama_thinking_params,
)
from engines.base_engine import (
    TASK_INSTRUCTION,
    TranslationEngine,
    get_source_lang_name,
    get_target_lang_name,
    is_retryable_engine_error,
    parse_response,
    translation_system,
)


class OllamaEngine(TranslationEngine):

    # 带编号返回（工作包 2b）先不给本地模型用：本地小模型没法在评测里量，保持旧的数组格式。
    _numbered_return = False

    def __init__(
        self,
        model: str = "qwen2.5:14b",
        concurrency: int = 4,
        base_url: str = OLLAMA_BASE_URL,
        thinking: str = "auto",
    ):
        self._model       = model
        self._concurrency = concurrency
        self._base_url    = base_url.rstrip("/")
        self._thinking    = normalize_thinking_mode(thinking)
        self._disable_thinking = False

    @property
    def engine_name(self) -> str:
        return f"ollama/{self._model}"

    def translate_batch(
        self,
        texts: list[str],
        target_lang: str,
        system_prompt: str,
        source_lang: str = "zh",
    ) -> dict[str, str]:
        """
        同步入口，内部用独立 event loop 运行异步并发子批次。
        使用 new_event_loop() 而非 asyncio.run()，
        避免在已有 event loop 的环境中引发 RuntimeError。
        """
        if not texts:
            return {}
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                self._translate_async(texts, target_lang, system_prompt, source_lang)
            )
        finally:
            loop.close()

    async def _translate_async(
        self,
        texts: list[str],
        target_lang: str,
        system_prompt: str,
        source_lang: str = "zh",
    ) -> dict[str, str]:
        source_lang_name = get_source_lang_name(source_lang)
        target_lang_name = get_target_lang_name(target_lang)
        instruction = (prompt_v2.TASK_ARRAY if prompt_v2.on() else TASK_INSTRUCTION).format(
            source_lang_name=source_lang_name,
            target_lang_name=target_lang_name,
        )
        full_system = translation_system(system_prompt, instruction, target_lang)

        # 将 texts 拆成最多 concurrency 份并发请求（向上取整确保 chunk 数不超过并发上限）
        chunk_size = max(1, math.ceil(len(texts) / self._concurrency))
        chunks = [texts[i:i + chunk_size] for i in range(0, len(texts), chunk_size)]

        semaphore = asyncio.Semaphore(self._concurrency)
        tasks = [
            self._translate_chunk(chunk, target_lang, full_system, semaphore)
            for chunk in chunks
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        merged: dict[str, str] = {}
        errors: list[BaseException] = []
        for partial in results:
            if isinstance(partial, BaseException):
                errors.append(partial)
            else:
                merged.update(partial)
        if errors:
            # A failed chunk must surface to the dispatcher, which shrinks the
            # batch and records per-item failures. Filling in originals here
            # would report the task as successful with untranslated output.
            raise errors[0]
        return merged

    async def _translate_chunk(
        self,
        texts: list[str],
        target_lang: str,
        full_system: str,
        semaphore: asyncio.Semaphore,
    ) -> dict[str, str]:
        user_msg = json.dumps(texts, ensure_ascii=False)
        last_error: Exception | None = None
        async with semaphore:
            for attempt in range(RETRY_MAX_ATTEMPTS):
                try:
                    raw = await self._call_ollama(full_system, user_msg)
                    return parse_response(texts, raw, "Ollama")
                except Exception as e:
                    last_error = e
                    # 模型名填错、鉴权被拒这类 4xx 重试也不会自愈：和 openai/claude
                    # 引擎一样第一次失败就把真实原因交回上层，别让退避把报错拖后几秒。
                    if not is_retryable_engine_error(e):
                        raise
                    logger.warning(f"Ollama 第 {attempt + 1} 次重试：{e}")
                    await asyncio.sleep(1.5 ** attempt)
        logger.error(f"Ollama 重试耗尽：{last_error}")
        raise last_error if last_error is not None else RuntimeError("Ollama 重试耗尽")

    async def _call_ollama(self, system: str, user_msg: str) -> str:
        from core.text_transport import TextTransportError, _SHOULD_STOP, usable_answer

        should_stop = _SHOULD_STOP.get()
        if should_stop is not None and should_stop():
            raise TextTransportError("请求已取消。", kind="cancelled")
        url = f"{self._base_url}/api/chat"
        payload: dict[str, object] = {
            "model": self._model,
            "stream": False,
            "messages": [
                {"role": "system",  "content": plain_system(system)},
                {"role": "user",    "content": user_msg},
            ],
        }
        if not self._disable_thinking and not is_thinking_unsupported(self._base_url, self._model):
            payload.update(ollama_thinking_params(self._thinking))
        async with system_proxy.async_client(
            timeout=OLLAMA_TIMEOUT, trust_env=system_proxy.uses_proxy_settings(url)
        ) as client:
            async def _post(body: dict[str, object]):
                if should_stop is None:
                    return await client.post(url, json=body)
                req_task = asyncio.create_task(client.post(url, json=body))
                try:
                    while not req_task.done():
                        if should_stop():
                            req_task.cancel()
                            try:
                                await req_task
                            except asyncio.CancelledError:
                                logger.debug("[Ollama] 收到取消信号，已中止在途本地请求")
                            raise TextTransportError("请求已取消。", kind="cancelled")
                        await asyncio.wait({req_task}, timeout=0.1)
                    return req_task.result()
                finally:
                    if not req_task.done():
                        req_task.cancel()

            resp = await _post(payload)
            if resp.status_code in {400, 422} and "think" in payload:
                logger.warning(f"[Ollama] 模型 {self._model} 不支持 think 参数，已静默剥离并重发")
                self._disable_thinking = True
                mark_thinking_unsupported(self._base_url, self._model)
                payload.pop("think", None)
                resp = await _post(payload)
            resp.raise_for_status()
            data = resp.json()
            return usable_answer(data["message"]["content"], f"{system}\n{user_msg}")

    def chat(self, system: str, user: str) -> str:
        """Direct chat call used by structured review/translation helpers."""
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(self._call_ollama(system, user))
        finally:
            loop.close()
