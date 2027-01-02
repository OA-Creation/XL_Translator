"""文字翻译服务：一个页面的执行器与文本翻译模型之间的那段共用接线。

CAD 的 ``build_runner`` 和 PDF「原位替换」的 ``_inplace_hooks`` 以前各写一遍同样的事：
按「翻译参数」取速率与重试 → 建引擎 → 拼系统提示词（补充要求、文档说明、固定术语）→
``translate_texts`` 分批请求（调度、限流降速、拆小重试、逐批日志）→ 记忆库整段复用与
词条附批（``core.term_session``）。这里把它收成一个对象，页面只说自己要什么：

    service = TextTranslationService(settings, surface_key="cad", rate_surface="cad",
                                     target_lang=..., source_lang=..., ...)
    service.translate(texts, glossary=..., context=..., term_session=...)

以后新增一种文件类型（例如只负责「取字 / 写回」的格式适配器）就用它接上记忆库、
重试和日志，不必再抄一遍。Excel / Word 的执行器把这些内联在各自的 ``_run()`` 里，
暂不改用。

调用都经 ``engine_dispatcher.<函数>`` 取，测试替换 ``core.engine_dispatcher`` 里的函数
（``translate_texts``、``build_role_engine`` …）时这里跟着生效。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from core import engine_dispatcher, tm_manager
from core.document_profile import (
    append_profile,
    is_context_sensitive,
    request_document_profile,
)
from core.language_registry import get_target_lang_display
from core.network_wait import waiting_engine, waiting_requests
from core.outage_stop import guarded
from core.nothing_translated import raise_if_nothing_translated
from core.review_edit import record as review_record
from core.review_edit import replay as review_replay
from core.surface_rate import (
    SurfaceRate,
    engine_settings_for_rate,
    resolve_surface_rate,
)
from core.term_session import DocumentTermMemory
from settings import AppSettings

if TYPE_CHECKING:
    from core.context_pack import ContextPack

#: 程序判断不了原文语种时，记忆库按这几种原文语言去查。
_AUTO_MEMORY_SOURCES = ("en", "fr", "zh")
# 运行日志里限流、降速提示开头的页面名。
_SURFACE_LOG_LABELS = {"cad": "CAD", "pdf": "PDF", "ext:pptx": "PPT"}


class TranslationResults(dict):
    """``{原文: 译文}``，另带两份规则复查的结果（core/translation_review）：

    * ``review_accepted``：规则没过、模型复查判「意思一致」而采用的原文 → 模型的理由。
      调用方不再拿自己的规则去否决它们，不标复核，报告里列一行，不存进记忆库；
    * ``rejected``：规则没过、复查也没采用的原文 → 原因。它们不在字典里（以前用
      「译文 = 原文」表示，页面分不清是退回还是模型有意保留），调用方按「未获得译文」处理；
    * ``drafts``：重译轮数用完、复查仍没通过，但有一版复查看过的真正译文的原文 → 最后一条
      复查意见（含修改建议）。这一版**在**字典里：调用方写入它、标需复核、意见进报告、
      不存进记忆库（maple 2026-12-01：往往只差一个词，写回原文等于让人从零开始译）；
    * ``number_rejects``：``rejected`` 里只有数字对不上的原文 → 没用上的那版译文（图纸照样写、标需复核）。
    """

    def __init__(
        self, *args, review_accepted=None, rejected=None, drafts=None, number_rejects=None, **kwargs
    ) -> None:
        super().__init__(*args, **kwargs)
        self.review_accepted: dict[str, str] = dict(review_accepted or {})
        self.rejected: dict[str, str] = dict(rejected or {})
        self.drafts: dict[str, str] = dict(drafts or {})
        self.number_rejects: dict[str, str] = dict(number_rejects or {})
        #: 有条目因请求失败没拿到译文时的错误。
        self.request_error: BaseException | None = None
        #: 那个错误是限流时：按哪个调度器的规则等、请求是哪一代发的（``LanguageRetryGuard``）。
        self.request_limit: Any = None


class LanguageAnswer(tuple):
    """``(译文, 语种)``，另带这一条的规则复查结果，含义同 :class:`TranslationResults`；没有的是 None。

    ``rejected`` 的译文位置是原文占位。标记跟着每一条走，续译记账那层合并结果时不会丢。
    """

    accepted: str | None
    draft: str | None
    rejected: str | None
    number_reject: str | None

    def __new__(
        cls, translation: str, source_lang: str, *, accepted=None, draft=None, rejected=None, number_reject=None
    ):
        answer = super().__new__(cls, (translation, source_lang))
        answer.accepted = accepted
        answer.draft = draft
        answer.rejected = rejected
        answer.number_reject = number_reject
        return answer


class TextTranslationService:
    """一个任务里文字翻译的共用部分：引擎、提示词、分批请求、记忆库。

    ``surface_key`` 是页面键（``cad``、``ext:<id>``），决定补充要求和「自动识别场景」读哪
    一页的设置；``rate_surface`` 是「翻译参数」里速率与重试的那一组（``cad``、
    ``pdf_text`` …）。速率在建对象时取定，任务中途改设置不影响已开始的任务。
    """

    def __init__(
        self,
        settings: AppSettings,
        *,
        surface_key: str,
        rate_surface: str,
        target_lang: str,
        source_lang: str = "auto",
        connection_ids: Iterable[str] = (),
        api_scheduler: Any = None,
        marked_in: str = "",
        smart_mode: bool | None = None,
        default_prompt: str = "",
    ) -> None:
        self.settings = settings
        self.surface_key = surface_key
        self.log_label = _SURFACE_LOG_LABELS.get(surface_key) or surface_key.split(":", 1)[-1].upper()
        self.target_lang = target_lang
        self.source_lang = source_lang
        self.connection_ids = tuple(connection_ids)
        self.api_scheduler = api_scheduler
        #: 未采用设定译法时复核标记记在哪里（见 ``DocumentTermMemory.marked_in``）。
        self.marked_in = marked_in
        #: 运行时注册的类型的内置规则默认值（清单的 ``prompt``）；用户改过的优先，见
        #: ``engine_dispatcher.core_prompt_for``。
        self.default_prompt = default_prompt
        #: 「自动识别场景」：短词只认用户定下的记忆，翻译前可先写一段文档说明。
        self.smart_mode = (
            engine_dispatcher.smart_context_enabled(settings, surface_key)
            if smart_mode is None
            else bool(smart_mode)
        )
        self.rate: SurfaceRate = resolve_surface_rate(settings, rate_surface)
        if self.api_scheduler is None and self.rate.concurrency_start is not None:
            # 没有任务调度器（不经任务管理器调用时）也按「自动」档从起始值爬，
            # 而不是让每次调用各自一上来就按上限发。
            from core.api_scheduler import WeightedApiScheduler

            self.api_scheduler = WeightedApiScheduler(
                self.rate.concurrency, start=self.rate.concurrency_start
            )
        self._engine: Any = None
        self._engine_built = False
        self._engine_lock = threading.Lock()
        self._system_prompt: str | None = None
        self._strong_retry: Any = None
        self._strong_retry_ready = False

    # ── 引擎与提示词 ──────────────────────────────────────────────────────

    def engine(self) -> Any:
        """文档翻译引擎，第一次用到时才建（之后同一个）。

        在任务线程里第一次调用时，拿到的是任务开始时的密钥快照；需要在开始任务时就
        暴露连接问题的页面（CAD）在建执行器时先调用一次。
        """
        with self._engine_lock:
            if not self._engine_built:
                # 「复核译文」写回时不建模型，换成按记录交回的；正常翻译时外面包一层记录（core.review_edit）。
                plan = review_replay.current()
                if plan is not None:
                    self._engine = plan.engine()
                else:
                    self._engine = engine_dispatcher.build_role_engine(
                        engine_settings_for_rate(self.settings, self.rate),
                        "translation",
                        connection_ids=self.connection_ids,
                    )
                    recorder = review_record.current()
                    if recorder is not None:
                        self._engine = recorder.wrap(self._engine)
                self._engine_built = True
            # PDF 图像页的请求有自己的等法；其余的连不上时等一等，还不通就停下任务。
            return guarded(self._engine) if waiting_requests() is None else waiting_engine(self._engine)

    def strong_retry(self) -> Any:
        """最后一轮重译换更强的模型（细则 Q4，core.strong_retry）；不换时为 ``None``。第一次用到时才定。"""
        with self._engine_lock:
            if not self._strong_retry_ready:
                self._strong_retry_ready = True
                from core.strong_retry import strong_retry_for

                self._strong_retry = strong_retry_for(self.settings)
            return self._strong_retry

    def amount_review(
        self, *, source_lang: str, target_lang: str, should_stop: Callable[[], bool] | None = None
    ) -> Any:
        """核对带「万」「亿」的数（``core.translation_core.amounts``）：和翻译同一个模型、同一份并发额度。"""
        return engine_dispatcher.AmountReview(
            self.engine(),
            source_lang=source_lang,
            target_lang=target_lang,
            api_scheduler=self.api_scheduler,
            should_stop=should_stop,
            concurrency=1 if self.rate.mode == "local" else max(1, int(self.rate.concurrency or 1)),
            reason_lang=str(getattr(self.settings, "ui_language", "zh") or "zh"),
        )

    def system_prompt(self) -> str:
        """内置规则 + 这一页选的补充要求 + 目标语言说明（不含文档说明和固定术语）。"""
        if self._system_prompt is None:
            self._system_prompt = engine_dispatcher.get_system_prompt(
                self.settings,
                target_lang=self.target_lang,
                source_lang=self.source_lang,
                page_key=self.surface_key,
                default_core_prompt=self.default_prompt,
            )
        return self._system_prompt

    def _prompt(self, prompt: str | None, glossary: dict[str, str] | None, context: str,
                layout_context: str = "") -> str:
        text = append_profile(self.system_prompt() if prompt is None else prompt, context)
        if layout_context:
            # 图纸表格里短文字的行、列邻居（core.grid_context）：每张图不同，和文档说明一样放在后面。
            from core.prompt_cache import append_context_block

            text = append_context_block(text, layout_context)
        if glossary:
            text += "\n固定术语（必须遵守）：\n" + "\n".join(f"{k} = {v}" for k, v in glossary.items())
        return text

    def _engine_for(self, term_session: Any, engine: Any = None) -> Any:
        # 记忆库：本批出现的词条随批附上，翻完核对，未采用的重译（core.term_engine）。
        # 词条包在最外层，按原文（不带段内格式标记）查词、核对和重译，与 Word 一致。
        inner = self.engine() if engine is None else engine
        return term_session.wrap(inner) if term_session is not None else inner

    # ── 翻译 ──────────────────────────────────────────────────────────────

    def translate(
        self,
        texts: list[str],
        *,
        prompt: str | None = None,
        glossary: dict[str, str] | None = None,
        context: str = "",
        term_session: Any = None,
        progress: Callable[[int, int], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        error_callback: Callable[[str], None] | None = None,
        request_callback: Callable[[Any], None] | None = None,
        engine: Any = None,
        resend_unchanged: Callable[[str, str | None], bool] | None = None,
        stats: Any = None,
        source_lang: str | None = None,
        extra_check: Callable[[str, str], str] | None = None,
        fail_if_nothing_translated: bool = False,
        review_contexts: Mapping[str, str] | None = None,
        layout_context: str = "",
        single_attempt: bool = False,
        context_pack: ContextPack | None = None,
    ) -> TranslationResults:
        """分批翻译，返回 ``{原文: 译文}``。

        ``prompt`` 不给时用 ``system_prompt()``；``context`` 是「自动识别场景」的文档说明，
        ``glossary`` 是必须遵守的固定术语，都接在提示词后面。``engine`` 是包在 ``engine()``
        外面的一层（如段内格式标记的 ``InlineMarkEngine``），不给时直接用 ``engine()``。

        接口放弃的批次、停止时没发出去的批次，``translate_texts`` 按原文占位交回。那不是
        译文，这里把它们摘掉，调用方据此记为「未获得译文」、标需复核（CAD 与 PDF 原位替换）。

        ``extra_check(原文, 译文)`` 是这一页自己的规则（CAD 的数字、PDF 的比较符号），和
        公共规则一起只负责放行，没过的交给模型复查；结果见 :class:`TranslationResults`。

        ``fail_if_nothing_translated``：每一条都因为请求失败没拿到译文时抛
        ``NothingTranslatedError``（``core.nothing_translated``），不交回一份全是原文的结果。
        只给这一轮就是整份文件翻译请求的调用方（每张 CAD 图纸、扩展格式的每个文件）用。

        ``review_contexts`` 是 ``{原文: 前后文}``（``core.review_context``）：规则没过、交给模型
        复查时随条目附上，复查员看得清单独一格「pi」是变量还是要翻的词（R3.2）。

        ``layout_context`` 是图纸表格里短文字的行、列邻居（``core.grid_context``，CAD），接在
        文档说明后面，只供理解。

        ``context_pack`` 是文件流程的可选同块上下文，只附参考文字，不改变组批或写回位置。
        """
        # ``stats`` 给了就记在调用方的那份里（PDF 任务据此统计批次重试和降速次数）。
        # single_attempt 用于调用方已处理用户规则的单次补译。遇到限流不在这里等，错误交回调用方，由它决定等多久。
        stats = stats if stats is not None else engine_dispatcher.TranslationBatchRunStats()
        stats.limits_wait_outside = single_attempt
        context_options: dict[str, Any] = {}
        if context_pack is not None:
            context_options["context_pack"] = context_pack
        results = engine_dispatcher.translate_texts(
            texts,
            self._engine_for(term_session, engine),
            self.target_lang,
            self._prompt(prompt, glossary, context, layout_context),
            self.rate.batch_items,
            self.rate.concurrency,
            # 调用方认出了原文语种（PDF 原位替换按页）时用它，否则用服务建时给的。
            source_lang=source_lang or self.source_lang,
            api_scheduler=self.api_scheduler,
            # 逐批回调：进度条跟着批次走，而不是停住再跳。
            progress_callback=progress,
            # 停止在批次之间生效，不必等全部请求发完。
            should_stop=should_stop,
            # 拆小重试、整批放弃、限流降速这些情况写进运行日志。
            error_callback=error_callback,
            # 每批请求的发出与返回：写进运行日志。
            request_callback=request_callback,
            stats=stats,
            throughput_unlocked=bool(self.settings.engine.concurrency_unlocked),
            # 接口临时故障时同一批的重发次数（翻译参数 → 失败重试次数）。
            transient_retries=self.rate.request_retry,
            max_chars=self.rate.batch_chars,
            item_retries=self.rate.item_retry,
            prepared_retry=single_attempt,
            # 原样退回的条目在这一批返回后立刻补问一次（PDF 原位替换）。
            resend_unchanged=resend_unchanged,
            # 限流、降速提示开头写哪个页面（以前一律写成「Excel」）。
            context_label=self.log_label,
            extra_check=extra_check,
            # 复查理由用界面语言写（报告里给用户看）。
            reason_lang=str(getattr(self.settings, "ui_language", "zh") or "zh"),
            review_contexts=review_contexts,
            strong_retry=None if single_attempt else self.strong_retry(),
            **context_options,
        )
        if fail_if_nothing_translated:
            raise_if_nothing_translated(texts, stats, should_stop=should_stop)
        for text in stats.untranslated_sources | stats.stopped_sources:
            if results.get(text) == text:
                results.pop(text, None)
        rejected = {}
        for text, reason in dict(stats.quality_reset_reasons).items():
            if text in results:
                results.pop(text, None)
                rejected[text] = reason
        answer = TranslationResults(
            results,
            review_accepted={k: v for k, v in stats.review_accepted.items() if k in results},
            rejected=rejected,
            drafts={k: v for k, v in stats.review_drafts.items() if k in results},
            number_rejects={k: v for k, v in stats.number_only_resets.items() if k in rejected},
        )
        answer.request_error = stats.request_error
        answer.request_limit = stats.request_limit
        return answer

    def translate_with_sources(
        self,
        texts: list[str],
        *,
        glossary: dict[str, str] | None = None,
        context: str = "",
        term_session: Any = None,
        progress: Callable[[int, int], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        error_callback: Callable[[str], None] | None = None,
        fail_if_nothing_translated: bool = False,
        engine: Any = None,
    ) -> dict[str, tuple[str, str]]:
        """程序判断不了语种的文字：翻译的同时让模型回报原文语种，返回 ``{原文: (译文, 语种)}``。

        「我的规则」的复查结果带在各条上（:class:`LanguageAnswer`）。

        接口放弃或停止时没发出去的条目按原文占位交回，那不是译文，也不是语种判断，不返回。
        ``engine`` 同 :meth:`translate`。
        """
        stats = engine_dispatcher.TranslationBatchRunStats()
        results = engine_dispatcher.translate_texts_with_sources(
            texts,
            self._engine_for(term_session, engine),
            self.target_lang,
            self._prompt(None, glossary, context),
            self.rate.batch_items,
            self.rate.concurrency,
            progress,
            error_callback,
            should_stop=should_stop,
            api_scheduler=self.api_scheduler,
            stats=stats,
            throughput_unlocked=bool(self.settings.engine.concurrency_unlocked),
            transient_retries=self.rate.request_retry,
            max_chars=self.rate.batch_chars,
            item_retries=self.rate.item_retry,
        )
        if fail_if_nothing_translated:
            raise_if_nothing_translated(texts, stats, should_stop=should_stop)
        failed = stats.untranslated_sources | stats.stopped_sources
        return {
            text: LanguageAnswer(
                item.translation,
                item.source_lang,
                accepted=stats.review_accepted.get(text),
                draft=stats.review_drafts.get(text),
                rejected=stats.quality_reset_reasons.get(text),
                number_reject=stats.number_only_resets.get(text),
            )
            for text, item in results.items()
            if text not in failed
        }

    def document_profile(
        self,
        texts: list[str],
        *,
        target_language: str | None = None,
        log: Callable[[str, str], None] | None = None,
        neighbor_rows: Iterable[str] = (),
    ) -> str:
        """「自动识别场景」：读一遍文字，让模型写一段文档说明；失败时为空。"""
        return request_document_profile(
            self.engine().chat,
            texts,
            target_language=(
                get_target_lang_display(self.target_lang) if target_language is None else target_language
            ),
            log=log,
            neighbor_rows=neighbor_rows,
        )

    # ── 记忆库 ────────────────────────────────────────────────────────────

    @property
    def memory_pairs(self) -> list[str]:
        """记忆库按哪些语言对查：选了原文语言就是那一对；自动识别时按常见原文语言逐一查。"""
        source_pair = str(self.source_lang or "").strip()
        if source_pair and source_pair != "auto":
            return [f"{source_pair}-{self.target_lang}"]
        target_base = str(self.target_lang or "").split("-", 1)[0].lower()
        # 原文和译文同一种语言的组合查不出东西（英译英），不必去查。
        return [f"{candidate}-{self.target_lang}" for candidate in _AUTO_MEMORY_SOURCES if candidate != target_base]

    def memory_lookup(self, texts: list[str]) -> dict[str, str | None]:
        """整段查记忆库，按 ``memory_pairs`` 的顺序，先查到的为准。"""
        hits: dict[str, str | None] = {text: None for text in texts}
        remaining = list(texts)
        for pair in self.memory_pairs:
            if not remaining:
                break
            current = tm_manager.lookup_batch(remaining, pair)
            if self.smart_mode:
                # 「自动识别场景」：「甲」「FM」这类短词只认用户定下的记忆，自动存下的可能来自别的场景。
                short = [text for text in remaining if is_context_sensitive(text)]
                if short:
                    current.update(tm_manager.lookup_batch(short, pair, locked_only=True))
            for text, value in current.items():
                if value and hits.get(text) in (None, ""):
                    hits[text] = value
            remaining = [text for text in remaining if not hits.get(text)]
        from core.internal_switches import TM_STANDALONE_CASE, is_enabled

        if is_enabled(TM_STANDALONE_CASE):
            from core.tm_case import fit_standalone_case

            for text, value in hits.items():
                if value:
                    hits[text] = fit_standalone_case(value, text)
        return hits

    def term_memory(
        self,
        *,
        target_lang: str | None = None,
        lang_pairs: Iterable[str] | None = None,
        **extra: Any,
    ) -> DocumentTermMemory:
        """记忆库会话的工厂（与 Excel / Word 同一套规则：整段复用、句中采用设定译法、
        按备注场景选用、核对后重译、自动保存短词）。``extra`` 原样交给 ``DocumentTermMemory``。"""
        return DocumentTermMemory(
            self.settings.tm,
            target_lang=self.target_lang if target_lang is None else target_lang,
            lang_pairs=self.memory_pairs if lang_pairs is None else lang_pairs,
            smart_mode=self.smart_mode,
            engine_provider=self.engine,
            marked_in=self.marked_in,
            **extra,
        )
