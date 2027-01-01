"""Multimodal review helpers for PDF image-layout translation."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from loguru import logger

from core import call_ledger, system_proxy
from core.image_generation import (
    is_model_not_found_error,
    is_model_unavailable_error,
    looks_like_wrong_image_model,
)
from core.image_requests import (
    ANTHROPIC_FORMAT,
    ANTHROPIC_VISION_PATH,
    VISION_ROUTE_PATHS,
    anthropic_vision_headers,
    build_anthropic_vision_payload,
    build_vision_payload,
    extract_anthropic_vision_text,
    image_base_url,
    provider_image_format,
    vision_routes,
)
from core.user_facing_errors import MODEL_NOT_FOUND_MESSAGE, humanize_error
from core.formats.pdf.pdf_review_levels import (
    EFFECT_COSMETIC,
    EFFECT_LABEL,
    EFFECT_MEANING,
    ISSUE_TEXT_KEYS,
    LEVEL_STRICT,
    PDF_PAGE_REVIEW_STANDARD_PROMPT,
    WHOLE_PAGE_KEY,
    comment_language_note,
    issue_effect,
    shows_whole_page,
)
from core.network_wait import request_timeout
from core.model_roles import (
    EffectiveModelConfig,
    ROLE_CLEANER,
    ROLE_PDF_REVIEW,
    model_config_signature,
    provider_supports_capability,
    unsupported_capability_message,
    record_model_role_availability,
    resolve_effective_model_config,
    review_role_in_use,
)
from settings import AppSettings


# 审核跟生成用的是同一家中转站，按次计费、跟耗时无关：客户端超时不省钱，
# 只是把已经付过钱的结果扔掉再重试一次。跟 image_generation.py 里的
# IMAGE_GENERATION_TIMEOUT_SECONDS 一起从 180 调到 240，理由同源，见那边注释。
PDF_REVIEW_TIMEOUT_SECONDS = 240.0
# 「测试连接」同样不跟着涨，理由见 image_generation.py 的 IMAGE_TEST_TIMEOUT_SECONDS。
PDF_REVIEW_TEST_TIMEOUT_SECONDS = 90.0
PDF_REVIEW_TEST_MAX_ATTEMPTS = 3

PDF_PAGE_REVIEW_PROMPT = (
    "You are auditing a PDF page image translation. Compare the source page image and "
    "the translated page image, judging whole-page and whole-cell meaning first. "
    "Decide only whether the translated page can be used. "
    "NOT blocking (must NOT fail the page): "
    "localized date formats with the same calendar date; "
    "page-number word order changes (e.g. 'Page 2 of 5'); "
    "natural professional synonyms with equivalent meaning; "
    "and line wraps, taller rows, or small position shifts caused by accurate translation. "
    "Translation accuracy comes first: never ask to shorten, summarize, or drop translated text "
    "to fit layout. "
    "Blocking issues (must fail the page): "
    "untranslated source-language sentences or Chinese/English (source/target) overprint in the "
    "body (allowed to remain unchanged: seals, riding seals, background watermarks, standard "
    "numbers, and signatures); "
    "any real change to numbers, dates, units, reference codes, proper names, or contacts; "
    "missing translated text, copied neighboring cell labels, lost negation, or reversed meaning; "
    "table structure errors (missing column, duplicated header, misaligned column, added/removed "
    "rows or columns, or missing block); "
    "and page crop, rotation, summaries replacing full text, or layout redesign. "
    "Minor style suggestions may be reported in minor_suggestions, but must not change the "
    "pass/fail decision. "
    "Return strict JSON only with keys: pass (boolean), blocking_issues (array of objects with keys "
    "type, location, source_text, translated_text, row_label, problem, suggestion), "
    "minor_suggestions (array of strings), summary (string), "
    + WHOLE_PAGE_KEY + ". "
    + ISSUE_TEXT_KEYS
)


def review_routes(config: EffectiveModelConfig) -> list[str]:
    """审核请求走哪种接口，由统一的图片请求模块决定（见 core.image_requests.vision_routes）。"""
    return vision_routes(config.provider, config.base_url, config.api_mode)


def _route_missing(exc: httpx.HTTPStatusError, kind: str) -> bool:
    if kind == "route":
        return True
    # 没有这个接口时，很多服务直接回一个空白或通用的 404/405，认不出具体原因。
    return kind == "request" and exc.response.status_code in {404, 405}


class PdfReviewModelUnavailableError(RuntimeError):
    """Raised for explicit PDF review model unavailability signals."""


@dataclass(frozen=True)
class PdfReviewIssue:
    type: str = "review_issue"
    location: str = ""
    problem: str = ""
    suggestion: str = ""
    source_text: str = ""        # 模型从两张图上照抄的字，用来找位置画框
    translated_text: str = ""
    row_label: str = ""          # 表格里那一行的第一格


@dataclass(frozen=True)
class PdfPageReviewResult:
    passed: bool
    blocking_issues: list[PdfReviewIssue] = field(default_factory=list)
    minor_suggestions: list[str] = field(default_factory=list)
    summary: str = ""
    raw_text: str = ""
    # 「标准」档：名称、标题认不出但不影响正文的问题，不重画，标「待复核」。
    flagged_issues: list[PdfReviewIssue] = field(default_factory=list)
    # False：译图只是原页的一部分，或几乎空白。只用来在没通过的几版里挑，不改变过不过。
    whole_page: bool = True

    def to_manifest(self) -> dict[str, Any]:
        return {
            "pass": self.passed,
            "blocking_issues": [issue.__dict__ for issue in self.blocking_issues],
            "flagged_issues": [issue.__dict__ for issue in self.flagged_issues],
            "minor_suggestions": list(self.minor_suggestions),
            "whole_page": self.whole_page,
            "summary": self.summary,
            "raw_text": self.raw_text,
        }


@dataclass(frozen=True)
class PdfReviewConnectivityResult:
    ok: bool
    message: str
    detail: str = ""
    status: str = "ok"


class PdfPageReviewClient(Protocol):
    def review_page(
        self,
        *,
        source_image_path: Path,
        translated_image_path: Path,
        target_language: str,
        model_config: EffectiveModelConfig,
        level: str = LEVEL_STRICT,
        user_note: str = "",
        ui_language: str = "zh",
    ) -> PdfPageReviewResult:
        """Return a pass/fail review for one translated page candidate."""

    def read_images(
        self,
        *,
        model_config: EffectiveModelConfig,
        instructions: str,
        user_text: str,
        images: list[Path],
    ) -> str:
        """Send instructions, text and images; return the model's reply text."""


class OpenAICompatiblePdfReviewClient:
    """Multimodal page-review client for OpenAI-compatible Responses APIs."""

    def __init__(self, *, timeout_seconds: float = PDF_REVIEW_TIMEOUT_SECONDS, stream: bool = False):
        self.timeout_seconds = timeout_seconds
        self.stream = bool(stream)

    def review_page(
        self,
        *,
        source_image_path: Path,
        translated_image_path: Path,
        target_language: str,
        model_config: EffectiveModelConfig,
        level: str = LEVEL_STRICT,
        user_note: str = "",
        ui_language: str = "zh",
    ) -> PdfPageReviewResult:
        user_text = (
            f"Target language: {target_language}. "
            "First image is the original source PDF page. "
            "Second image is the translated candidate page. "
            + comment_language_note(ui_language)
        ) + (f" {user_note}" if user_note else "")
        # 账本（core.call_ledger）：每复查一页记一行；回答解析不出来的算作废。
        with call_ledger.external_call(
            "pdf_review", model=model_config.model, base_url=str(getattr(model_config, "base_url", "") or "")
        ):
            text = self.read_images(
                model_config=model_config,
                instructions=(
                    PDF_PAGE_REVIEW_PROMPT if level == LEVEL_STRICT else PDF_PAGE_REVIEW_STANDARD_PROMPT
                ),
                user_text=user_text,
                images=[source_image_path, translated_image_path],
            )
        with call_ledger.parsing_answer():
            return parse_pdf_review_result(text, level=level)

    def read_images(
        self,
        *,
        model_config: EffectiveModelConfig,
        instructions: str,
        user_text: str,
        images: list[Path],
    ) -> str:
        """把「说明 + 文字 + 图片」发给审核模型，返回它回复的文字。

        逐页审核和「能不能识别图片」的检查（core/image_input_check.py）共用这一条路：
        同样的接口选择、同样的模型回退，测出来的就是审核时会遇到的。
        """
        if not provider_supports_capability(model_config.provider, "vision_text"):
            raise PdfReviewModelUnavailableError(
                unsupported_capability_message(
                    "逐页审核模型", model_config.provider, "vision_text"
                )
            )
        if not model_config.api_key:
            raise PdfReviewModelUnavailableError("逐页审核模型尚未填写 API 密钥")
        if not model_config.model:
            raise PdfReviewModelUnavailableError("逐页审核模型的名称不能为空")

        base_url = _normalize_base_url(model_config)
        from core.model_auto_upgrade import (
            effective_model_after_rollback,
            rollback_upgraded_model,
        )
        from core.text_transport import (
            ChatEvents,
            ResponsesEvents,
            classify_http_error,
            extract_chat_text,
        )

        effective_model = effective_model_after_rollback(
            model_config.connection_id, model_config.model,
            model_config.base_url, ROLE_PDF_REVIEW,
        )
        headers = {
            "Authorization": f"Bearer {model_config.api_key}",
            "Content-Type": "application/json",
        }

        def _extract_json_reply(route_name: str, payload_obj: Any) -> str:
            if route_name == "chat":
                return extract_chat_text(payload_obj)
            return _extract_response_text(payload_obj)

        def _send_once(client: httpx.Client, route_name: str, url: str, payload: dict[str, Any], use_stream: bool) -> str:
            if not use_stream:
                response = client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                return _extract_json_reply(route_name, response.json())
            stream_headers = {**headers, "Accept": "text/event-stream, application/json"}
            deadline = time.monotonic() + self.timeout_seconds
            with client.stream("POST", url, headers=stream_headers, json=payload) as response:
                if response.is_error:
                    response.read()
                    response.raise_for_status()
                content_type = str(response.headers.get("content-type") or "").lower()
                if "text/event-stream" not in content_type:
                    response.read()
                    return _extract_json_reply(route_name, response.json())
                parser: Any = ChatEvents() if route_name == "chat" else ResponsesEvents()
                for line in response.iter_lines():
                    if time.monotonic() > deadline:
                        raise httpx.ReadTimeout(f"vision stream exceeded {self.timeout_seconds:.0f}s timeout")
                    parser.feed(line)
                    if parser.done:
                        break
                return parser.finish()

        try:
            with system_proxy.http_client(
                timeout=request_timeout(self.timeout_seconds), trust_env=system_proxy.uses_proxy_settings(base_url)
            ) as client:
                if provider_image_format(model_config.provider) == ANTHROPIC_FORMAT:
                    url = f"{base_url}/{ANTHROPIC_VISION_PATH}"
                    anthropic_headers = anthropic_vision_headers(model_config.api_key)
                    payload = build_anthropic_vision_payload(
                        model=effective_model,
                        instructions=instructions,
                        user_text=user_text,
                        images=images,
                    )
                    try:
                        response = client.post(url, headers=anthropic_headers, json=payload)
                        response.raise_for_status()
                        return extract_anthropic_vision_text(response.json())
                    except httpx.HTTPStatusError as exc:
                        kind, _param = classify_http_error(exc)
                        if kind != "model":
                            raise
                        previous = rollback_upgraded_model(
                            model_config.connection_id, effective_model,
                            model_config.base_url, api_key=model_config.api_key,
                            model_role=ROLE_PDF_REVIEW,
                        )
                        if not previous:
                            raise
                        payload["model"] = previous
                        response = client.post(url, headers=anthropic_headers, json=payload)
                        response.raise_for_status()
                        return extract_anthropic_vision_text(response.json())

                routes = review_routes(model_config)
                for index, route in enumerate(routes):
                    use_stream = self.stream
                    payload = build_vision_payload(
                        route,
                        model=effective_model,
                        instructions=instructions,
                        user_text=user_text,
                        images=images,
                        stream=use_stream,
                    )
                    url = f"{base_url}/{VISION_ROUTE_PATHS[route]}"
                    try:
                        return _send_once(client, route, url, payload, use_stream)
                    except httpx.HTTPStatusError as exc:
                        kind, param = classify_http_error(exc)
                        if use_stream and kind == "parameter" and param == "stream":
                            logger.debug(f"[PDF审核] {url} 不支持流式看图，自动改用非流式重发。")
                            use_stream = False
                            payload["stream"] = False
                            try:
                                return _send_once(client, route, url, payload, False)
                            except httpx.HTTPStatusError as non_stream_exc:
                                exc = non_stream_exc
                                kind, _param = classify_http_error(exc)
                        if index + 1 < len(routes) and _route_missing(exc, kind):
                            # 自动模式：这家没有这种接口，换另一种再发一次。
                            logger.debug(f"[PDF审核] {url} 不可用（{exc.response.status_code}），改用下一种接口。")
                            continue
                        if kind != "model":
                            raise
                        previous = rollback_upgraded_model(
                            model_config.connection_id, effective_model,
                            model_config.base_url, api_key=model_config.api_key,
                            model_role=ROLE_PDF_REVIEW,
                        )
                        if not previous:
                            raise
                        payload["model"] = previous
                        return _send_once(client, route, url, payload, use_stream)
        except Exception as exc:  # noqa: BLE001 - caller classifies page/model errors.
            if is_model_unavailable_error(exc):
                logger.debug(f"[PDF审核] 审核模型不可用原始错误：{exc!r}")
                raise PdfReviewModelUnavailableError(
                    humanize_error(
                        str(exc),
                        fallback=(
                            "逐页审核模型当前不可用，请在设置中检查此连接的 API 密钥、"
                            "模型名称和账户额度。"
                        ),
                    )
                ) from exc
            raise

        raise PdfReviewModelUnavailableError("逐页审核模型没有可用的看图接口")


def parse_pdf_review_result(text: str, *, level: str = LEVEL_STRICT) -> PdfPageReviewResult:
    raw_text = str(text or "").strip()
    payload = _extract_json_object(raw_text)
    if payload is None:
        normalized = raw_text.strip().upper()
        if normalized in {"Y", "YES", "PASS", "TRUE"}:
            return PdfPageReviewResult(True, summary="审核通过。", raw_text=raw_text)
        if normalized in {"N", "NO", "FAIL", "FALSE"}:
            return PdfPageReviewResult(
                False,
                blocking_issues=[
                    PdfReviewIssue(
                        type="review_failed",
                        problem="审核模型判定未通过，但未返回具体问题。",
                    )
                ],
                summary="审核未通过。",
                raw_text=raw_text,
            )
        return PdfPageReviewResult(
            False,
            blocking_issues=[
                PdfReviewIssue(
                    type="invalid_review_response",
                    problem="审核模型的回复格式有误，无法据此判断此页。",
                    suggestion="请重新审核，或更换更稳定的图片识别模型。",
                )
            ],
            summary="审核结果无法解析。",
            raw_text=raw_text,
        )

    if level != LEVEL_STRICT and payload.get("issues") is not None and not isinstance(payload["issues"], list):
        # 只写了一个条目或一句话，也是一个问题；明说「没有」、或判了通过只附一句话的除外
        passed = str(payload.get("pass")).strip().upper() in {"Y", "YES", "TRUE", "PASS"}
        nothing = _says_nothing(payload["issues"]) or (passed and isinstance(payload["issues"], str))
        payload = {**payload, "issues": [] if nothing else [payload["issues"]]}
    if level != LEVEL_STRICT and isinstance(payload.get("issues"), list):
        return _standard_review_result(payload, raw_text)
    if payload.get("pass") is None and not payload.get("blocking_issues") and not payload.get("issues"):
        # 既没有问题清单，也没说过不过：读不出结论，和格式有误一样
        return parse_pdf_review_result("", level=level)

    # 审核模型有时把逐条问题写成一串文字而不是对象；这些也是问题，不能丢，
    # 否则重试时图像模型和任务报告只剩一句笼统的总结（反馈 #36 实测）。
    blocking_issues = [
        issue
        for issue in (
            _normalize_issue(item)
            for item in payload.get("blocking_issues") or payload.get("issues") or []
        )
        if issue is not None
    ]
    minor_suggestions = [
        str(item).strip()
        for item in payload.get("minor_suggestions") or []
        if str(item).strip()
    ]
    passed = bool(payload.get("pass") is True or str(payload.get("pass")).upper() == "Y")
    if not passed and not blocking_issues:
        blocking_issues = [
            PdfReviewIssue(
                type="review_failed",
                problem=str(payload.get("summary") or "审核判定未通过。"),
            )
        ]
    return PdfPageReviewResult(
        passed=passed,
        blocking_issues=blocking_issues,
        minor_suggestions=minor_suggestions,
        whole_page=shows_whole_page(payload),
        summary=str(payload.get("summary") or "").strip(),
        raw_text=raw_text,
    )


def _says_nothing(value: Any) -> bool:
    return not value or str(value).strip().lower() in {"", "none", "no", "n/a", "null", "false", "无", "没有"}


def _standard_review_result(payload: dict[str, Any], raw_text: str) -> PdfPageReviewResult:
    """「标准」档：按每个问题的影响分开放，过不过由程序定（见 pdf_review_levels）。"""
    by_effect: dict[str, list[PdfReviewIssue]] = {EFFECT_MEANING: [], EFFECT_LABEL: [], EFFECT_COSMETIC: []}
    for item in payload["issues"]:
        # 写法认不出的条目也是问题，按最重的算。
        issue = _normalize_issue(item) or PdfReviewIssue(problem=str(item))
        by_effect[issue_effect(item)].append(issue)
    summary = str(payload.get("summary") or "").strip()
    blocking = payload.get("blocking_issues")
    if not isinstance(blocking, list):
        # 只写了一句话或一个条目也算一个问题；明说「没有」的除外。
        blocking = [] if _says_nothing(blocking) else [blocking]
    by_effect[EFFECT_MEANING] += [_normalize_issue(item) or PdfReviewIssue(problem=str(item)) for item in blocking if item]
    verdict = str(payload.get("pass", "Y")).strip().upper()
    if verdict not in {"Y", "YES", "TRUE", "PASS"} and not by_effect[EFFECT_MEANING]:
        by_effect[EFFECT_MEANING].append(PdfReviewIssue(type="review_failed", problem=summary or "审核判定未通过。"))
    return PdfPageReviewResult(
        passed=not by_effect[EFFECT_MEANING],
        blocking_issues=by_effect[EFFECT_MEANING],
        flagged_issues=by_effect[EFFECT_LABEL],
        minor_suggestions=[
            "：".join(part for part in (issue.location, issue.problem) if part)
            for issue in by_effect[EFFECT_COSMETIC]
        ],
        whole_page=shows_whole_page(payload),
        summary=summary,
        raw_text=raw_text,
    )


REVIEW_MODEL_ADVICE = "逐页审核需要能识别图片的模型，请换一个支持图片输入的模型。"


def image_input_availability_message(label: str, result: str, message: str) -> str:
    """「能不能识别图片」的结论写到审核连接的测试状态上时用的那句，和「测试连接」一致。"""
    from core.image_input_check import IMAGE_INPUT_NO, IMAGE_INPUT_YES

    if result == IMAGE_INPUT_YES:
        return "连接测试通过。"
    if result == IMAGE_INPUT_NO:
        return f"{label}连接测试失败：{REVIEW_MODEL_ADVICE}"
    return f"{label}连接测试失败：{message}"


def check_pdf_review_connectivity(
    settings: AppSettings,
    *,
    client: PdfPageReviewClient | None = None,
    max_attempts: int = PDF_REVIEW_TEST_MAX_ATTEMPTS,
    connection_id: str = "",
    role: str = ROLE_PDF_REVIEW,
) -> PdfReviewConnectivityResult:
    """「测试连接」：发一张写着随机码的小图，让审核模型读出来。

    以前发两张纯白图，接口不报错就算通过；中转站要是把图丢了、只把文字转给模型，
    照样「通过」，审核就成了没看图也说通过。现在读对了才算通过，结论同时记成这条
    连接「能 / 不能识别图片」（见 core/image_input_check.py），开始任务前会查它。

    ``role`` 是测哪个用途的连接。测统一与复核时只记能不能识别图片：它自己的
    「测试通过」说的是文字。
    """
    from core.image_input_check import (
        IMAGE_INPUT_NO,
        IMAGE_INPUT_UNSEEN,
        IMAGE_INPUT_YES,
        probe_image_input,
        set_image_input_verdict,
    )

    # ``connection_id`` 指定要测的连接池条目；不给就还是主连接。
    config = resolve_effective_model_config(
        settings,
        role,
        connection_id=connection_id,
    )
    signature = model_config_signature(config)

    def record(*, ok: bool, message: str, checked_at: str) -> None:
        if role != ROLE_CLEANER:
            record_model_role_availability(
                settings, role, ok=ok, message=message, signature=signature,
                checked_at=checked_at, connection_id=connection_id,
            )

    if not provider_supports_capability(config.provider, "vision_text"):
        message = unsupported_capability_message(config.label, config.provider, "vision_text")
        record(ok=False, message=message, checked_at=_now_iso())
        return PdfReviewConnectivityResult(False, message, status="unsupported_provider")

    client = client or OpenAICompatiblePdfReviewClient(
        timeout_seconds=PDF_REVIEW_TEST_TIMEOUT_SECONDS
    )
    probe = probe_image_input(
        lambda instructions, user_text, images: client.read_images(
            model_config=config,
            instructions=instructions,
            user_text=user_text,
            images=images,
        ),
        attempts=max_attempts,
    )
    checked_at = _now_iso()
    if probe.result in {IMAGE_INPUT_YES, IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN}:
        set_image_input_verdict(settings, config, probe.result, probe.message, checked_at)
    if probe.result == IMAGE_INPUT_YES:
        message = "连接测试通过。"
        record(ok=True, message=message, checked_at=checked_at)
        return PdfReviewConnectivityResult(True, message, detail=probe.message)
    if probe.result == IMAGE_INPUT_NO:
        message = image_input_availability_message(config.label, probe.result, probe.message)
        status = "no_image_input"
        detail = _sanitize_error(probe.error) if probe.error is not None else ""
    elif probe.result == IMAGE_INPUT_UNSEEN:
        message = image_input_availability_message(config.label, probe.result, probe.message)
        status = "image_unseen"
        detail = probe.reply
    else:
        last_error = _sanitize_error(probe.error) if probe.error is not None else ""
        message = last_error or f"{config.label}未正常响应，请检查此连接的接口地址、API 密钥和模型名称。"
        if probe.error is not None and is_model_not_found_error(probe.error):
            # 「没有这个模型」常是 400，报错原文里没有 404，上面那句认不出来。
            message = f"{config.label}连接测试失败：{MODEL_NOT_FOUND_MESSAGE}"
        elif probe.error is not None and looks_like_wrong_image_model(probe.error):
            # 整句换掉：原来那句「请检查接口地址、API 密钥和模型名称」会把人引去查密钥。
            message = f"{config.label}连接测试失败：{REVIEW_MODEL_ADVICE}"
        status = "failed"
        detail = last_error
    record(ok=False, message=message, checked_at=checked_at)
    return PdfReviewConnectivityResult(False, message, detail=detail, status=status)


def _normalize_base_url(config: EffectiveModelConfig) -> str:
    base_url = image_base_url(config.provider, config.base_url)
    if not base_url:
        raise PdfReviewModelUnavailableError("逐页审核模型尚未填写接口地址")
    return base_url


def _extract_response_text(payload: Any) -> str:
    output = payload.get("output") if isinstance(payload, dict) else None
    if isinstance(output, list) and "output_text" not in payload:
        # 回包里有正文（message）时只取正文：思考过程（reasoning，带一长串加密内容）、
        # 图像生成结果（整张图的 base64）这些输出项不是模型的回答。没有正文项的
        # 回包（各家中转站的写法不一）照旧整个找。
        messages = [item for item in output if isinstance(item, dict) and item.get("type") == "message"]
        if messages:
            payload = {"output": messages}
    texts: list[str] = []
    for value in _walk_values(payload):
        if isinstance(value, str) and value.strip():
            texts.append(value.strip())
    return "\n".join(texts).strip()


def _walk_values(value: Any):
    if isinstance(value, dict):
        # Follow only the best payload key and stop: also walking the other
        # values would yield the same text a second time plus id/role/type
        # metadata, and the doubled JSON never parses again.  Container keys
        # ("output", "choices") must outrank "text" because the Responses API
        # top level also has a "text" field that only holds format options.
        for key in ("output_text", "output", "choices", "message", "content", "text"):
            if key in value:
                yield from _walk_values(value[key])
                return
        for item in value.values():
            yield from _walk_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_values(item)
    else:
        yield value


def _extract_json_object(text: str) -> dict[str, Any] | None:
    stripped = str(text or "").strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?", "", stripped, flags=re.IGNORECASE).strip()
        stripped = re.sub(r"```$", "", stripped).strip()
    candidates = [stripped]
    start = stripped.find("{")
    end = stripped.rfind("}")
    if 0 <= start < end:
        candidates.append(stripped[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except Exception as exc:
            logger.debug(f"解析候选 JSON 失败，已忽略：{exc!r}")
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _normalize_issue(item: Any) -> PdfReviewIssue | None:
    if isinstance(item, str):
        text = item.strip()
        return PdfReviewIssue(problem=text) if text else None
    if not isinstance(item, dict):
        return None
    return PdfReviewIssue(
        type=str(item.get("type") or "review_issue").strip() or "review_issue",
        location=str(item.get("location") or "").strip(),
        problem=str(item.get("problem") or item.get("message") or "").strip(),
        suggestion=str(item.get("suggestion") or "").strip(),
        source_text=str(item.get("source_text") or "").strip(),
        translated_text=str(item.get("translated_text") or "").strip(),
        row_label=str(item.get("row_label") or "").strip(),
    )


def _exception_text(exc: BaseException) -> str:
    """Full diagnostic text — for logs only; it carries the upstream JSON body."""
    parts = [str(exc), exc.__class__.__name__]
    response = getattr(exc, "response", None)
    if response is not None:
        for attr in ("status_code", "text"):
            value = getattr(response, attr, None)
            if value:
                parts.append(str(value))
    return "\n".join(part for part in parts if part)


def _sanitize_error(exc: BaseException) -> str:
    """Return the one sentence the connection-test panel shows the user.

    The diagnostic text — exception class, HTTP status, the provider's JSON error
    body — goes to the debug log.  Handing it to the panel put a request URL and
    a raw envelope in front of someone who only wanted to know whether the
    connection works.
    """
    logger.debug(f"[PDF审核] 连接测试失败原始错误：{_exception_text(exc)}")
    return humanize_error(
        str(exc),
        fallback="逐页审核模型未正常响应，请检查此连接的接口地址、API 密钥和模型名称。",
    )


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ── 统一与复核（v44 起也做逐页审核）测试连接时顺带看图 ──────────────────
# 每句单独成句，界面按句翻译。
REVIEW_VISION_OK_NOTE = "能看图，逐页审核也用这个模型。"
REVIEW_SKIPPED_NOTE = "做 PDF 图像翻译时会跳过逐页审核，译文照常输出，其他用途不受影响。"
REVIEW_VISION_FALLBACK_NOTE = "能识别图片，轻度复核模型不能识别图片时，逐页审核改用它。"
REVIEW_VISION_LIGHT_NOTE = "PDF 逐页审核用轻度复核模型，不受影响。"
REVIEW_VISION_NO_NOTE = "这个模型看不了图。"
REVIEW_VISION_UNSEEN_NOTE = "测试图没送到模型，接口可能把图片丢了。"
REVIEW_VISION_LOCAL_NOTE = "本地模型看不了图。"
REVIEW_VISION_PROVIDER_NOTE = "这家服务商暂不支持看图请求。"
REVIEW_VISION_UNKNOWN_NOTE = "看图测试没有完成，可以稍后再测一次。"


def check_cleaner_image_input(
    settings: AppSettings,
    text_result: Any,
    *,
    connection_id: str = "",
    client: PdfPageReviewClient | None = None,
) -> Any:
    """统一与复核的文字测试通过后，再测这条连接上的模型能不能看图。

    看图结论记在连接上（image_input_checks，按服务商 + 地址 + 协议 + 模型 + 密钥），
    审核那份测试结论记在审核镜像上；任务开始前会查它们。看不了图不算测试失败：
    统一与复核的其他用途只要文字，只有逐页审核会跳过。文字没测通就不再测看图。
    """
    from dataclasses import replace as dataclass_replace

    if not getattr(text_result, "ok", False):
        return text_result

    def _with(*notes: str) -> Any:
        message = str(getattr(text_result, "message", "") or "").strip()
        return dataclass_replace(text_result, message="".join([message, *notes]))

    # 逐页审核眼下用轻度复核时，这条连接只是它的后备：看图结论照测照记，说法不同。
    in_use = review_role_in_use(settings) == ROLE_CLEANER
    skipped = REVIEW_SKIPPED_NOTE if in_use else REVIEW_VISION_LIGHT_NOTE
    role = ROLE_PDF_REVIEW if in_use else ROLE_CLEANER
    try:
        config = resolve_effective_model_config(
            settings, role, connection_id=connection_id, check_capability=False,
        )
    except Exception as exc:  # noqa: BLE001 - 看图只是附带的一项，解析不了就只报文字结果
        logger.info(f"[模型检测] 统一与复核的看图测试没有进行：{exc!r}")
        return text_result
    if config.mode != "cloud":
        return _with(REVIEW_VISION_LOCAL_NOTE, skipped)
    if not provider_supports_capability(config.provider, "vision_text"):
        return _with(REVIEW_VISION_PROVIDER_NOTE, skipped)
    review = check_pdf_review_connectivity(
        settings, client=client, connection_id=connection_id, role=role,
    )
    if review.ok:
        return _with(REVIEW_VISION_OK_NOTE if in_use else REVIEW_VISION_FALLBACK_NOTE)
    if review.status == "no_image_input":
        return _with(REVIEW_VISION_NO_NOTE, skipped)
    if review.status == "image_unseen":
        return _with(REVIEW_VISION_UNSEEN_NOTE, skipped)
    if review.status == "unsupported_provider":
        return _with(REVIEW_VISION_PROVIDER_NOTE, skipped)
    return _with(REVIEW_VISION_UNKNOWN_NOTE)
