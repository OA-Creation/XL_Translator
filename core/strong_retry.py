"""最后一轮重译换更强的模型（细则第十一节 Q4）。

规则没过的译文送复查、带着复查意见重译，最多「单段重试次数」轮（默认 3 轮），以前每一轮
都是同一个翻译模型。用户另外配了一个模型（「基础清洗」，maple 配的是 ``gpt-6.2-sol``）
时，**最后一轮**交给它：前面几轮翻译模型自己已经看过复查意见还是改不对，再让它试一次
多半还是一样；换一个模型换一种理解，有机会改对。只发生在少数疑难条目上，多花的调用很少。

什么时候不换（行为和以前完全相同）：

- 内部开关 ``strong_last_retry`` 关着；
- 没配清洗模型、清洗模型没填模型名、测过不可用、是本地模型，或者和翻译模型是同一个
  （同一个模型名、同一个地址）；
- 重译只有 1 轮（翻译模型至少要带着意见改过一次，才轮得到换模型）；
- 换上的模型建不起来、请求失败或没交回译文：这一轮改回翻译模型照旧重译。

换模型时，翻译引擎外面那几层包装（记忆库词条、段内格式标记、上下文包）原样套在新模型
外面，所以最后一轮看到的提示词、词条和标记和前几轮一样，只是答题的模型换了。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from core import internal_switches
from loguru import logger

#: 包装层把里面那个引擎放在哪个属性里（core.term_engine 用 ``_engine``，其余用 ``inner``）。
_INNER_ATTRS = ("inner", "_engine")


def enabled() -> bool:
    return internal_switches.is_enabled(internal_switches.STRONG_LAST_RETRY)


def is_final_round(round_no: int, max_rounds: int) -> bool:
    """第 ``round_no`` 轮（从 1 数）是不是该换模型的最后一轮：至少 2 轮时的最后一轮。"""
    try:
        total = int(max_rounds)
        current = int(round_no)
    except (TypeError, ValueError):
        return False
    return total >= 2 and current >= total


def rewrap(wrapped: Any, base: Any) -> Any | None:
    """把 ``wrapped`` 外面那几层包装原样套到 ``base`` 外面；认不出的包装返回 ``None``。

    包装层的状态（词条统计、标记记录、上下文包）是共用的：新套的这一层和原来那层指向同一份，
    最后一轮记下的东西和前几轮记在一起。
    """
    if not getattr(type(wrapped), "_delegates_capabilities", False):
        return base
    state = getattr(wrapped, "__dict__", None)
    if not isinstance(state, dict):
        return None
    attr = next((name for name in _INNER_ATTRS if name in state), None)
    if attr is None:
        return None
    inner = rewrap(state[attr], base)
    if inner is None:
        return None
    clone = object.__new__(type(wrapped))
    clone.__dict__.update(state)
    clone.__dict__[attr] = inner
    return clone


class StrongRetry:
    """一个任务里最后一轮重译用的模型：第一次用到时才建，之后同一个。"""

    def __init__(
        self,
        factory: Callable[[], Any],
        *,
        model: str,
        log: Callable[[str, str], None] | None = None,
    ) -> None:
        self._factory = factory
        self.model = str(model or "")
        self._log = log
        self._lock = threading.Lock()
        self._built = False
        self._base: Any = None
        self.used = 0

    def _base_engine(self) -> Any:
        with self._lock:
            if not self._built:
                self._built = True
                try:
                    engine = self._factory()
                except Exception as exc:  # noqa: BLE001 - 建不起来就照旧用翻译模型
                    logger.info(f"最后一轮重译的模型建不起来，照旧用翻译模型：{exc!r}")
                    engine = None
                if engine is not None and not callable(getattr(engine, "translate_batch", None)):
                    logger.info("最后一轮重译的模型不能翻译成批文字，照旧用翻译模型")
                    engine = None
                self._base = engine
            return self._base

    def engine_for(self, wrapped: Any) -> Any | None:
        """套好包装的强模型引擎；用不了时返回 ``None``（调用方照旧用 ``wrapped``）。"""
        base = self._base_engine()
        if base is None:
            return None
        engine = rewrap(wrapped, base)
        if engine is None:
            logger.info(f"最后一轮重译：认不出翻译引擎的包装（{type(wrapped).__name__}），照旧用翻译模型")
            return None
        first = False
        with self._lock:
            self.used += 1
            first = self.used == 1
        if first and self._log is not None:
            self._log("INFO", f"重译到最后一轮仍未通过的条目，最后一轮改用统一与复核模型 {self.model} 重译")
        elif first:
            logger.info(f"最后一轮重译改用统一与复核模型 {self.model}")
        return engine


def _same_model(a: Any, b: Any) -> bool:
    model_a = str(getattr(a, "model", "") or "").strip().casefold()
    model_b = str(getattr(b, "model", "") or "").strip().casefold()
    if not model_a or model_a != model_b:
        return False
    url_a = str(getattr(a, "base_url", "") or "").strip().rstrip("/").casefold()
    url_b = str(getattr(b, "base_url", "") or "").strip().rstrip("/").casefold()
    return url_a == url_b or not url_a or not url_b


def strong_retry_for(settings: Any, *, log: Callable[[str, str], None] | None = None) -> StrongRetry | None:
    """这个任务的最后一轮重译用谁；不换模型时返回 ``None``（见模块说明）。"""
    if settings is None or not enabled():
        return None
    try:
        from core.document_terms import cleaner_engine_factory
        from core.model_roles import ROLE_CLEANER, ROLE_TRANSLATION, resolve_effective_model_config

        cleaner = resolve_effective_model_config(settings, ROLE_CLEANER)
        translation = resolve_effective_model_config(settings, ROLE_TRANSLATION)
    except Exception as exc:  # noqa: BLE001 - 配置读不出来就不换
        logger.debug(f"最后一轮重译：读不出清洗模型的配置，不换模型：{exc!r}")
        return None
    if not str(cleaner.model or "").strip() or cleaner.availability_status == "unavailable":
        return None
    if cleaner.mode == "local":
        return None
    if _same_model(cleaner, translation):
        return None
    return StrongRetry(cleaner_engine_factory(settings), model=cleaner.model, log=log)
