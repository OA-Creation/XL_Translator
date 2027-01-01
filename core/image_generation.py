"""Image-generation connectivity and page translation clients."""

from __future__ import annotations

import base64
import json
import math
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

import httpx
from loguru import logger

from config import (
    PDF_ASPECT_RATIO_TOLERANCE,
    PDF_MIN_READABLE_LONG_EDGE_PX,
    PDF_MIN_READABLE_SHORT_EDGE_PX,
    normalize_cloud_base_url,
)
from core import call_ledger, system_proxy
from core.api_concurrency_control import is_short_limit_429_error
from core.network_wait import ImageDownloadError, network_fault, request_timeout
from core.prompt_cache import record_usage
from core.image_requests import (
    GPT_IMAGE_2_FAMILY,
    image_data_url,
    image_generation_method,
    is_gpt_image_2_family,
    is_gpt_image_model,
)
from core.zh_hant import TRADITIONAL_CHINESE, is_traditional_chinese
from core.model_roles import (
    EffectiveModelConfig,
    ROLE_IMAGE,
    image_model_signature,
    provider_supports_capability,
    record_image_model_availability,
    unsupported_capability_message,
    resolve_effective_model_config,
)
from core.raw_error_digest import ImageResponseWithoutImage, summarize_payload
from core.user_facing_errors import humanize_error
from settings import AppSettings

IMAGE_TEST_MAX_ATTEMPTS = 3
# 中转站按张收费（$0.03/张），跟耗时、质量档、客户端要不要超时都没关系。
# 客户端超时不省钱：只是把已经付过钱的结果扔掉，然后原价重试一次。
# 实测 125 次调用里有 10 次（8%）落在 180~240 秒之间，被 180 秒的旧值误杀，
# 所以把超时调大到 240 秒，而不是调小——这里不是在优化速度，是在少花冤枉钱。
IMAGE_GENERATION_TIMEOUT_SECONDS = 240.0
# 但「测试连接」不能跟着涨。那条路发的是现造的 64x64 白图，跟整页 A4 不是一个
# 耗时量级，上面那份延迟统计对它不适用；而它是同步端点、界面上转圈还没有取消按钮，
# 240 x 3 次重试 = 12 分钟，用户只能干等。测试要的是「通不通」，不是「等得出结果」。
IMAGE_TEST_TIMEOUT_SECONDS = 90.0
GPT_IMAGE_2_MODEL = GPT_IMAGE_2_FAMILY  # 老名字，测试里还在用
GPT_IMAGE_2_MIN_PIXELS = 655_360
GPT_IMAGE_2_MAX_PIXELS = 8_294_400
GPT_IMAGE_2_MAX_EDGE = 3840
GPT_IMAGE_2_PDF_TARGET_LONG_EDGE = 2048

PDF_IMAGE_TRANSLATION_BASE_PROMPT = (
    "Translate every readable visible text element on this PDF page into {target_language}. "
    "Return one complete full-page PNG preserving the original orientation, aspect ratio, margins, "
    "tables, drawings, colors, stamps, signatures, logos, font scale, line breaks, reading order, "
    "and text positions. Keep the page geometry fixed: do not mirror, reorder, relayout, or redesign "
    "tables, forms, rows, columns, headers, footers, logos, stamps, signatures, drawings, or page regions. "
    "The physical left-to-right column order in the source image must remain exactly the same, even for "
    "right-to-left target languages. "
    "Translate each heading, note, label, and table cell from its own source text; do not copy neighboring "
    "labels. Use compact wording, but do not omit source meaning or drop leading qualifiers from headings, "
    "field names, or labels. Put translated text inside the same original text box or table cell whenever possible. "
    "Keep numbers, units, dates, reference codes, proper names, contacts, stamps, signatures, logos, "
    "background or diagonal watermarks and security patterns (never translate, redraw, or turn watermarks into "
    "{target_language} text; keep them in their original language, angle, and faint appearance), "
    "and text already in {target_language} unchanged. If a cell or label contains only a number, code, "
    "date, unit, name, stamp, logo, signature, email, phone number, or document reference, keep it unchanged. "
    "Do not crop, rotate, summarize, add explanations, add watermarks, or add/remove rows, columns, images, "
    "or layout elements."
)

PDF_IMAGE_TRANSLATION_GENERIC_LANGUAGE_RULE = (
    "Use natural, concise {target_language} that fits the original text boxes and table cells. "
    "Prefer short official document labels and compact noun phrases over explanatory rewrites."
)

PDF_IMAGE_TRANSLATION_LANGUAGE_RULES: dict[str, str] = {
    "zh": (
        "Use concise Simplified Chinese that fits the original boxes and table cells. "
        "Prefer short engineering/document labels and field names; avoid verbose paraphrases, long sentences, "
        "and Traditional Chinese."
    ),
    "zh_hant": (
        "Use concise Traditional Chinese (繁體中文) with Taiwan standard characters and wording that fits the "
        "original boxes and table cells. Every Chinese character must be a Traditional character: never use "
        "Simplified Chinese characters (for example write 這、們、說、國、體、會, not 这、们、说、国、体、会). "
        "Prefer short engineering/document labels and field names; avoid verbose paraphrases and long sentences."
    ),
    "en": (
        "Use concise professional English suitable for engineering, administrative, and document-control PDFs. "
        "For headings, field names, table headers, and labels, use compact official document wording and short "
        "noun phrases, not explanatory sentences."
    ),
    "fr": (
        "Use concise professional French suitable for engineering, administrative, and document-control PDFs. "
        "Prefer compact official French labels for headings, field names, table headers, and labels; use standard "
        "short forms when space is tight and avoid long clauses that would overflow the original boxes or table cells."
    ),
    "ar": (
        "Use concise Modern Standard Arabic with correct right-to-left text flow inside each original text box or "
        "table cell. Preserve the original physical table and form layout exactly: the source leftmost column must "
        "remain leftmost, the source rightmost column must remain rightmost, and columns must not be switched into "
        "right-to-left order. Do not mirror the page, table, column order, row order, coordinate system, numeric "
        "columns, stamps, logos, or signatures. Right-align Arabic text inside its existing cell when useful, but "
        "never move that cell. Keep Latin company names, project names, document numbers, dates, decimal separators, "
        "units, test codes, contacts, stamps, signatures, logos, and mixed-language identifiers stable and readable."
    ),
}

# Backward-compatible alias for callers/tests that import the historical name.
PDF_IMAGE_TRANSLATION_PROMPT = PDF_IMAGE_TRANSLATION_BASE_PROMPT


# 图像模型测试失败、看起来是模型选错时附在原因后面（maple 2026-10-21 定的说法）。
IMAGE_MODEL_ADVICE = (
    "图像翻译需使用图像模型，文字模型不适用。经实测，目前效果最好的是 "
    "ChatGPT 的 gpt-image-2.6-sunburst，建议选用该模型。PDF 用「按页自动选择」时，能选中文字的页不需要图像模型。"
)


DOWNLOAD_RETRY_DELAYS = (2.0, 5.0, 10.0, 20.0)
# 用户点了停止也要等下载结束，所以有个总时限；每一段收不到数据最多等 30 秒。
DOWNLOAD_RETRY_LIMIT_SECONDS = 90.0
DOWNLOAD_TIMEOUT_SECONDS = 30.0


class ImageModelUnavailableError(RuntimeError):
    """Raised for explicit model-level unavailability signals."""


class ImageGenerationClient(Protocol):
    def generate_page(
        self,
        *,
        source_image_path: Path,
        target_language: str,
        target_lang_code: str | None = None,
        model_config: EffectiveModelConfig,
        review_feedback: str | None = None,
        document_context: str | None = None,
        page_translations: list[tuple[str, str]] | None = None,
    ) -> bytes:
        """Return PNG/JPEG/WebP bytes for one translated page.

        ``page_translations``: this page's text already translated by the text model
        (core/pdf_page_text_list.py); the image model draws it as given."""


@dataclass(frozen=True)
class ImageConnectivityResult:
    ok: bool
    message: str
    detail: str = ""
    status: str = "ok"


class OpenAICompatibleImageGenerationClient:
    """Best-effort image-generation client for OpenAI-compatible Responses APIs."""

    def __init__(self, *, timeout_seconds: float = IMAGE_GENERATION_TIMEOUT_SECONDS):
        self.timeout_seconds = timeout_seconds

    def generate_page(
        self,
        *,
        source_image_path: Path,
        target_language: str,
        target_lang_code: str | None = None,
        model_config: EffectiveModelConfig,
        review_feedback: str | None = None,
        document_context: str | None = None,
        page_translations: list[tuple[str, str]] | None = None,
    ) -> bytes:
        if not provider_supports_capability(model_config.provider, "image"):
            raise ImageModelUnavailableError(
                unsupported_capability_message(model_config.label, model_config.provider, "image")
            )
        if not model_config.api_key:
            raise ImageModelUnavailableError(f"{model_config.label}尚未填写 API 密钥。")
        if not model_config.model:
            raise ImageModelUnavailableError(f"{model_config.label}尚未填写模型名称。")

        base_url = _normalize_base_url(model_config)
        # 账本（core.call_ledger）：每生成一页记一行。
        with call_ledger.external_call("pdf_page", model=model_config.model, base_url=base_url):
            return self._generate_page(
                source_image_path=source_image_path,
                target_language=target_language,
                target_lang_code=target_lang_code,
                model_config=model_config,
                review_feedback=review_feedback,
                document_context=document_context,
                page_translations=page_translations,
                base_url=base_url,
            )

    def _generate_page(
        self,
        *,
        source_image_path: Path,
        target_language: str,
        target_lang_code: str | None,
        model_config: EffectiveModelConfig,
        review_feedback: str | None,
        document_context: str | None,
        base_url: str,
        page_translations: list[tuple[str, str]] | None = None,
    ) -> bytes:
        prompt = build_pdf_image_translation_prompt(
            target_language,
            target_lang_code=target_lang_code,
            review_feedback=review_feedback,
            document_context=document_context,
            page_translations=page_translations,
        )
        method = image_generation_method(model_config.provider, base_url)
        if method == "siliconflow":
            return _generate_page_with_siliconflow(
                source_image_path=source_image_path,
                prompt=prompt,
                model_config=model_config,
                base_url=base_url,
                timeout_seconds=self.timeout_seconds,
            )
        if _is_gpt_image_model(model_config.model):
            return _generate_page_with_images_edit(
                source_image_path=source_image_path,
                prompt=prompt,
                model_config=model_config,
                base_url=base_url,
                timeout_seconds=self.timeout_seconds,
            )
        source_data_url = image_data_url(source_image_path)
        payload = {
            "model": model_config.model,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": prompt},
                        {"type": "input_image", "image_url": source_data_url},
                    ],
                }
            ],
            "tools": [{"type": "image_generation"}],
        }
        headers = {
            "Authorization": f"Bearer {model_config.api_key}",
            "Content-Type": "application/json",
        }

        try:
            with system_proxy.http_client(
                timeout=request_timeout(self.timeout_seconds), trust_env=system_proxy.uses_proxy_settings(base_url)
            ) as client:
                response = client.post(f"{base_url}/responses", headers=headers, json=payload)
                response.raise_for_status()
                response_payload = response.json()
            if isinstance(response_payload, dict):
                record_usage(response_payload.get("usage"))
        except Exception as exc:  # noqa: BLE001 - converted to page/model errors by caller.
            if is_model_unavailable_error(exc):
                raise ImageModelUnavailableError(str(exc)) from exc
            raise

        image_bytes = _extract_image_bytes(response_payload) or _download_first_image(response_payload)
        if not image_bytes:
            raise ImageResponseWithoutImage(
                "图像生成接口已响应，但没有返回可用图片。",
                summary=summarize_payload(response_payload),
            )
        return image_bytes


def _generate_page_with_images_edit(
    *,
    source_image_path: Path,
    prompt: str,
    model_config: EffectiveModelConfig,
    base_url: str,
    timeout_seconds: float,
) -> bytes:
    requested_size = _pdf_page_image_size_for_model(source_image_path, model_config.model)
    sized_data = {
        "model": model_config.model,
        "prompt": prompt,
        "size": requested_size,
    }
    # 回退链的降级顺序是「逐步丢掉可选参数」，但 quality 不算可选参数——它是
    # 成本/时延的底线（quality 一旦被服务端按默认档 high/auto 处理，同一张图
    # 耗时会翻倍，计费却不变）。所以前三档全部钉死 quality="medium"，只丢
    # n / output_format / size 这些真正可有可无的参数；只有极少数上游连
    # quality 参数本身都不认时，才会落到链条最后这个不带 quality 的兜底档。
    request_variants = (
        {
            **sized_data,
            "n": "1",
            "quality": "medium",
            "output_format": "png",
        },
        {**sized_data, "quality": "medium"},
        {"model": model_config.model, "prompt": prompt, "quality": "medium"},
        {"model": model_config.model, "prompt": prompt},
    )
    headers = {"Authorization": f"Bearer {model_config.api_key}"}
    last_http_error: httpx.HTTPStatusError | None = None
    succeeded_index = 0
    try:
        with system_proxy.http_client(
            timeout=request_timeout(timeout_seconds), trust_env=system_proxy.uses_proxy_settings(base_url)
        ) as client:
            for index, data in enumerate(request_variants, start=1):
                try:
                    response_payload = _post_images_edit(
                        client=client,
                        url=f"{base_url}/images/edits",
                        headers=headers,
                        data=data,
                        source_image_path=source_image_path,
                    )
                    succeeded_index = index
                    break
                except httpx.HTTPStatusError as exc:
                    last_http_error = exc
                    status_code = getattr(exc.response, "status_code", None)
                    if status_code != 400 or index >= len(request_variants):
                        raise _image_edit_http_error(exc) from exc
                    # 400 响应体里写着到底哪个参数被拒——这是排查「回退链为什么
                    # 越回退越贵/越慢」的关键线索，之前直接丢掉了，现在记下来。
                    logger.debug(
                        f"[图像生成] 变体 {index}/{len(request_variants)} 被拒（400），"
                        f"改用下一档参数重试。参数键：{sorted(data.keys())}；"
                        f"响应体：{_response_error_detail(exc.response)}"
                    )
                    continue
            else:  # pragma: no cover - defensive, loop should break or raise.
                if last_http_error is not None:
                    raise _image_edit_http_error(last_http_error) from last_http_error
                raise RuntimeError("图像编辑接口请求失败。")
    except Exception as exc:  # noqa: BLE001 - caller classifies page/model errors.
        if is_model_unavailable_error(exc):
            raise ImageModelUnavailableError(str(exc)) from exc
        raise

    image_bytes = _extract_image_bytes(response_payload) or _download_first_image(response_payload)
    if not image_bytes:
        raise ImageResponseWithoutImage(
            "图像编辑接口已响应，但没有返回可用图片。",
            summary=summarize_payload(response_payload),
        )
    logger.debug(
        f"[图像生成] 第 {succeeded_index}/{len(request_variants)} 档参数成功，"
        f"参数键：{sorted(request_variants[succeeded_index - 1].keys())}；"
        f"{_actual_vs_requested_size_log(requested_size, image_bytes)}"
    )
    return image_bytes


def _generate_page_with_siliconflow(
    *,
    source_image_path: Path,
    prompt: str,
    model_config: EffectiveModelConfig,
    base_url: str,
    timeout_seconds: float,
) -> bytes:
    """硅基流动没有 OpenAI 的 ``/responses`` 和 ``/images/edits``，图像编辑走它自己的
    ``/images/generations``：原图以 data URL 放进 ``image`` 字段，返回的是一小时内有效的
    图片链接（没有 base64），所以要再下载一次。

    不传 ``image_size``：Qwen-Image-Edit 系列不认这个字段，输出跟随原图比例，
    质检那边按「未协商尺寸」处理（见 ``pdf_page_request_size``）。
    """
    payload = {
        "model": model_config.model,
        "prompt": prompt,
        "image": image_data_url(source_image_path),
    }
    headers = {
        "Authorization": f"Bearer {model_config.api_key}",
        "Content-Type": "application/json",
    }
    try:
        with system_proxy.http_client(
            timeout=request_timeout(timeout_seconds), trust_env=system_proxy.uses_proxy_settings(base_url)
        ) as client:
            response = client.post(f"{base_url}/images/generations", headers=headers, json=payload)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _image_edit_http_error(exc) from exc
            response_payload = response.json()
            image_bytes = _extract_image_bytes(response_payload)
            if not image_bytes:
                image_url = _first_image_url(response_payload)
                if image_url:
                    image_bytes = _download(image_url)
    except Exception as exc:  # noqa: BLE001 - caller classifies page/model errors.
        if is_model_unavailable_error(exc):
            raise ImageModelUnavailableError(str(exc)) from exc
        raise
    if not image_bytes:
        raise ImageResponseWithoutImage(
            "图像生成接口已响应，但没有返回可用图片。",
            summary=summarize_payload(response_payload),
        )
    return image_bytes


def _download(image_url: str) -> bytes:
    """图已经画好、也计了费：网络断了只重新下载，不重新生成。"""
    started = time.monotonic()
    for delay in (*DOWNLOAD_RETRY_DELAYS, None):
        try:
            with system_proxy.http_client(
                timeout=DOWNLOAD_TIMEOUT_SECONDS, trust_env=system_proxy.uses_proxy_settings(image_url)
            ) as client:
                response = client.get(image_url)
                response.raise_for_status()
                return response.content
        except httpx.TransportError as exc:
            if (
                delay is None
                or time.monotonic() - started + delay > DOWNLOAD_RETRY_LIMIT_SECONDS
                or not (network_fault(exc) or isinstance(exc, httpx.TimeoutException))
            ):
                raise ImageDownloadError("译图已经生成，但没能下载下来，多半是网络不稳定。") from exc
            logger.debug(f"[图像生成] 下载译图失败，{delay:.0f} 秒后重新下载：{exc!r}")
            time.sleep(delay)
    raise AssertionError("unreachable")


def _download_first_image(payload: Any) -> bytes:
    """接口只给了图片链接（``data[].url``）时去下载它；没有链接或下载到的不是图片就返回空。

    有的中转站对 ``/images/edits`` 也只回链接不回 base64，图已经画好、也已计费，
    当成「没有图」去重试等于白付一次钱。链接是带签名的临时地址，不带密钥去取。
    """
    image_url = _first_image_url(payload)
    if not image_url:
        return b""
    content = _download(image_url)
    return content if _is_image_bytes(content) else b""


def _is_image_bytes(content: bytes) -> bool:
    return content.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8")) or (
        content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    )


def _first_image_url(payload: Any) -> str:
    """``{"images": [{"url": ...}]}``（硅基流动）或 ``{"data": [{"url": ...}]}``（OpenAI 风格）。"""
    if not isinstance(payload, dict):
        return ""
    for key in ("images", "data"):
        items = payload.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            url = item.get("url") if isinstance(item, dict) else item
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
    return ""


def _post_images_edit(
    *,
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    data: dict[str, str],
    source_image_path: Path,
) -> Any:
    with source_image_path.open("rb") as image_file:
        files = {
            "image": (
                source_image_path.name,
                image_file,
                "image/png",
            )
        }
        response = client.post(
            url,
            headers=headers,
            data=data,
            files=files,
        )
    response.raise_for_status()
    return response.json()


def _image_edit_http_error(exc: httpx.HTTPStatusError) -> RuntimeError:
    response = exc.response
    detail = _response_error_detail(response)
    message = str(exc)
    if detail:
        message = f"{message}\n接口返回：{detail}"
    return RuntimeError(message)


def _actual_vs_requested_size_log(requested_size: str, image_bytes: bytes) -> str:
    """拼一行「请求 WxH → 返回 WxH」的日志，方便一眼看出中转站有没有理会 size。

    已知这家中转站会无视 size 参数：A4 页不管我们要多大，回来的都是
    1055x1491。解码失败（理论上不该发生，走到这里说明上面已经拿到图片字节）
    时不影响主流程，只是这行日志退化成「返回：无法解析」。
    """
    from PIL import Image  # 用到时再加载（工作包 1.9）

    try:
        with Image.open(BytesIO(image_bytes)) as image:
            actual_width, actual_height = image.size
        return f"请求 {requested_size} → 返回 {actual_width}x{actual_height}"
    except Exception:  # noqa: BLE001 - 日志诊断用，绝不能因为这个抛出异常。
        return f"请求 {requested_size} → 返回：无法解析图片尺寸"


def _response_error_detail(response: httpx.Response) -> str:
    text = str(getattr(response, "text", "") or "").strip()
    if not text:
        return ""
    if len(text) > 1200:
        return text[:1197] + "..."
    return text


def build_pdf_image_translation_prompt(
    target_language: str,
    *,
    target_lang_code: str | None = None,
    review_feedback: str | None = None,
    document_context: str | None = None,
    page_translations: list[tuple[str, str]] | None = None,
) -> str:
    if page_translations:
        # 这一页的字已由文本翻译模型翻好：图像模型照着清单画（#277，core/pdf_image_list_prompt.py）。
        from core.formats.pdf.pdf_image_list_prompt import build_list_prompt

        prompt = build_list_prompt(
            target_language,
            _normalized_target_code(target_lang_code),
            page_translations,
        )
    else:
        prompt = " ".join(
            (
                PDF_IMAGE_TRANSLATION_BASE_PROMPT.format(target_language=target_language),
                _pdf_image_translation_language_rule(
                    target_language,
                    target_lang_code=target_lang_code,
                ),
            )
        ).strip()
    # 有清单时提示词按行写，清单最后一行后面要换行，说明和审核意见才不会接到清单那一行上。
    sep = "\n" if page_translations else " "
    context = str(document_context or "").strip()
    if context:
        # 「自动识别场景」翻译前读过整份 PDF 的文字层写的说明：单独一页上的「甲」「FM」
        # 该按什么意思译，靠它。带清单重绘时明示仅作背景理解、严禁把说明内容画到页面上。
        if page_translations:
            prompt = (
                f"{prompt}{sep}Document context, summarized from the whole document's text before "
                "translation; use it only to interpret terms, single characters and abbreviations "
                "on this page — never draw, print, or add any wording from this context onto the page:\n"
                f"{context}"
            )
        else:
            prompt = (
                f"{prompt}{sep}Document context, summarized from the whole document's text before "
                "translation; use it to interpret terms, single characters and abbreviations "
                f"on this page:\n{context}"
            )
    feedback = str(review_feedback or "").strip()
    if not feedback:
        return prompt
    return (
        f"{prompt}{sep}Previous candidate review found blocking issues. Regenerate the full "
        "page from the original source image, using the original page as the source of "
        "truth. Fix only these issues and preserve every correct existing element:\n"
        f"{feedback}"
    )


def _normalized_target_code(target_lang_code: str | None) -> str:
    """目标语言代码小写；繁体的各种写法（zh-TW、zh_Hant……）归成 zh_hant。"""
    normalized_code = str(target_lang_code or "").strip().lower()
    if is_traditional_chinese(normalized_code):
        normalized_code = TRADITIONAL_CHINESE
    return normalized_code


def _pdf_image_translation_language_rule(
    target_language: str,
    *,
    target_lang_code: str | None = None,
) -> str:
    normalized_code = _normalized_target_code(target_lang_code)
    rule = PDF_IMAGE_TRANSLATION_LANGUAGE_RULES.get(normalized_code)
    if rule:
        return rule
    return PDF_IMAGE_TRANSLATION_GENERIC_LANGUAGE_RULE.format(
        target_language=target_language
    )


def check_image_generation_connectivity(
    settings: AppSettings,
    *,
    client: ImageGenerationClient | None = None,
    max_attempts: int = IMAGE_TEST_MAX_ATTEMPTS,
    connection_id: str = "",
) -> ImageConnectivityResult:
    # ``connection_id`` 指定要测的连接池条目；不给就还是主连接。
    config = resolve_effective_model_config(settings, ROLE_IMAGE, connection_id=connection_id)
    signature = image_model_signature(settings, connection_id)
    if not provider_supports_capability(config.provider, "image"):
        message = unsupported_capability_message(config.label, config.provider, "image")
        record_image_model_availability(
            settings,
            ok=False,
            message=message,
            signature=signature,
            checked_at=_now_iso(),
            connection_id=connection_id,
        )
        return ImageConnectivityResult(False, message, status="unsupported_provider")

    client = client or OpenAICompatibleImageGenerationClient(
        timeout_seconds=IMAGE_TEST_TIMEOUT_SECONDS
    )
    from PIL import Image  # 用到时再加载（工作包 1.9）

    with tempfile.TemporaryDirectory() as tmp:
        test_image = Path(tmp) / "image_connectivity_test.png"
        Image.new("RGB", (64, 64), "white").save(test_image, format="PNG")
        last_error = ""
        last_exc: BaseException | None = None
        for attempt in range(1, max(1, int(max_attempts)) + 1):
            try:
                image_bytes = client.generate_page(
                    source_image_path=test_image,
                    target_language="English",
                    target_lang_code="en",
                    model_config=config,
                )
                Image.open(BytesIO(image_bytes)).verify()
                message = f"{config.label}连接测试通过。"
                record_image_model_availability(
                    settings,
                    ok=True,
                    message=message,
                    signature=signature,
                    checked_at=_now_iso(),
                    connection_id=connection_id,
                )
                return ImageConnectivityResult(True, message)
            except Exception as exc:  # noqa: BLE001 - retry and report all image errors.
                last_error = _sanitize_error(exc)
                last_exc = exc

    # 设置页只给人话；原始报错（httpx 的英文、服务商的 JSON 报文）进调试日志，
    # 同时留在结果的 detail 里，不进存盘的那句说明。和 pdf_review 的连接测试一致。
    logger.debug(f"[图像模型] 连接测试失败原始错误：{last_error}")
    reason = humanize_error(
        last_error,
        fallback="图像模型未正常响应，请检查该连接的地址、API 密钥和模型名称。",
    )
    message = f"{config.label}连接测试失败：{reason}"
    status = "failed"
    if last_exc is not None and looks_like_wrong_image_model(last_exc):
        # 原因那句（多半是「未正常响应，请检查地址、密钥和模型名称」）对这种情况没帮助，
        # 直接说清楚要换什么模型。
        message = f"{config.label}连接测试失败：{IMAGE_MODEL_ADVICE}"
        status = "wrong_model"
    record_image_model_availability(
        settings,
        ok=False,
        message=message,
        signature=signature,
        checked_at=_now_iso(),
        connection_id=connection_id,
    )
    return ImageConnectivityResult(False, message, detail=last_error, status=status)


def looks_like_wrong_image_model(exc: BaseException) -> bool:
    """接口通了、密钥也认，但这个模型给不出图：多半是填了文字模型。

    密钥/额度/网络问题不算——那时换模型没用，提示只会把人带偏。
    """
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 5:  # 包装过的报错要看原始那一层
        chain.append(current)
        current = current.__cause__
    if any(isinstance(item, ValueError) and "没有返回可用图片" in str(item) for item in chain):
        return True
    if any(isinstance(item, (httpx.TransportError, TimeoutError)) for item in chain):
        return False
    # 模型名填错、接口上没有这个模型：叫人换「能出图 / 能看图」的模型说不到点子上。
    if is_model_not_found_error(exc):
        return False
    # 只看最里层的原始报错：外面包的那句是给人看的总结（「请检查密钥、模型和额度」），
    # 里面的词会误中下面的密钥/额度判断。
    text = _exception_text(chain[-1]).lower()
    # 硅基流动拿文字模型调 /images/generations 回的是 403 + 「Illegal operation.」（code 30000），
    # 不是密钥问题：同一密钥换改图模型就通过（2026-10-21 实测）。
    if "illegal operation" in text:
        return True
    if re.search(r"\b(401|402|403)\b", text) or any(marker in text for marker in _CREDENTIAL_MARKERS):
        return False
    return bool(re.search(r"\b(400|404|415|422)\b", text))


def is_model_not_found_error(exc: BaseException) -> bool:
    """服务商回的是「没有这个模型」（404 model_not_found、「Model Not Exist」一类）。

    认法和文本翻译共用（core.text_transport.classify_http_error 归为 ``model``），另外
    认 ``model_not_found`` 写在 ``error.type`` 里的中转站（ai-pixel：2026-11-01 实测
    404 + ``{"error": {"type": "model_not_found"}}``）。这里只决定给人看哪句话，不改
    文本翻译换接口、回退模型的做法。
    """
    from core.text_transport import classify_http_error

    current: BaseException | None = exc
    for _ in range(6):  # 包装过的报错一层层往里看
        if current is None:
            break
        if isinstance(current, httpx.HTTPStatusError) and (
            classify_http_error(current)[0] == "model" or _says_model_not_found(current.response)
        ):
            return True
        current = current.__cause__
    return False


def _says_model_not_found(response: httpx.Response) -> bool:
    if response.status_code in {401, 402, 403, 429} or response.status_code >= 500:
        return False
    try:
        return "model_not_found" in response.text.casefold()
    except Exception:  # noqa: BLE001 - a stream that cannot be read again
        return False


_CREDENTIAL_MARKERS = (
    "invalid api key", "incorrect api key", "unauthorized",
    "token is invalid", "invalid token", "authentication", "forbidden",
    "insufficient_quota", "quota", "billing", "balance", "余额", "额度", "欠费", "未授权",
)


def is_model_unavailable_error(exc: BaseException) -> bool:
    text = _exception_text(exc).lower()
    if not text or is_short_limit_429_error(exc):  # 每分钟限流顺带提到 billing 之类的词：等一会儿就好
        return False
    narrow_markers = (
        "invalid api key",
        "incorrect api key",
        "unauthorized",
        "authentication",
        "forbidden",
        "insufficient_quota",
        "quota exceeded",
        "billing",
        "payment",
        "balance",
        "model not found",
        "model does not exist",
        "unsupported model",
        "image generation not supported",
        "not support image",
        "图像生成能力",
        "模型不存在",
        "余额不足",
        "额度不足",
        "欠费",
        "未授权",
    )
    return any(marker in text for marker in narrow_markers)


def _normalize_base_url(config: EffectiveModelConfig) -> str:
    base_url = normalize_cloud_base_url(config.provider, config.base_url)
    if not base_url:
        raise ImageModelUnavailableError(f"{config.label}缺少 Base URL")
    return base_url


def _is_gpt_image_model(model: str) -> bool:
    return is_gpt_image_model(model)


def _pdf_page_image_size_for_model(source_image_path: Path, model: str) -> str:
    from PIL import Image  # 用到时再加载（工作包 1.9）

    with Image.open(source_image_path) as image:
        width, height = image.size
    target_width, target_height = _pdf_page_size_for_model(width, height, model)
    return f"{target_width}x{target_height}"


def _pdf_page_size_for_model(width: int, height: int, model: str) -> tuple[int, int]:
    """The pixel size one page of `width`×`height` will actually be requested at."""
    if not is_gpt_image_2_family(model):
        if width > height:
            return 1536, 1024
        if height > width:
            return 1024, 1536
        return 1024, 1024

    if max(width, height) <= 512:
        return 1024, 1024

    ratio = max(width, 1) / max(height, 1)
    if ratio >= 1:
        target_width = GPT_IMAGE_2_PDF_TARGET_LONG_EDGE
        target_height = target_width / ratio
    else:
        target_height = GPT_IMAGE_2_PDF_TARGET_LONG_EDGE
        target_width = target_height * ratio

    return _fit_gpt_image_2_size(target_width, target_height)


def pdf_page_request_size(
    source_width: int,
    source_height: int,
    model: str,
) -> tuple[int, int] | None:
    """Return the size this model will be asked for, or ``None`` when free-form.

    ``None`` means no ``size`` is negotiated at all (the ``/responses`` route),
    so the model may legitimately return any resolution.
    """
    if not _is_gpt_image_model(model):
        return None
    try:
        width = int(source_width)
        height = int(source_height)
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return _pdf_page_size_for_model(width, height, model)


def pdf_page_ratio_tolerance(
    *,
    source_width: int,
    source_height: int,
    model: str,
    base_tolerance: float = PDF_ASPECT_RATIO_TOLERANCE,
) -> float:
    """Aspect-ratio tolerance that this model can actually satisfy for this page.

    The page QC gate and the size request have to come from the same place, or
    the gate turns into a judgement no answer can pass.  ``gpt-image-1`` (and
    every member older than the ``gpt-image-2`` family of the family) only accepts three fixed
    sizes: asking it for an A4 page and then demanding the reply match A4's
    aspect ratio within 1% is arithmetically impossible — every page burns the
    full retry budget and every retry is a paid API call.  ``gpt-image-2`` has
    the same problem in miniature: its 16px size quantization is worth up to
    ~1.3% on a narrow page, which also exceeds a flat 1%.

    So the tolerance is the *unavoidable* error of the size we are about to
    request, plus the base tolerance on top as the real quality margin.  A model
    that can hit the page ratio exactly is still held to `base_tolerance`; a
    model that cannot is only held to "return what we asked for".  Pages whose
    accepted output still differs from the source shape are letterboxed by the
    caller instead of retried.
    """
    size = pdf_page_request_size(source_width, source_height, model)
    if size is None:
        return base_tolerance
    source_ratio = float(source_width) / float(source_height)
    requested_ratio = float(size[0]) / float(size[1])
    if source_ratio <= 0 or requested_ratio <= 0:
        return base_tolerance
    unavoidable = abs(source_ratio - requested_ratio) / source_ratio
    return base_tolerance + unavoidable


def _fit_gpt_image_2_size(width: float, height: float) -> tuple[int, int]:
    target_width = _floor_multiple(width, 16)
    target_height = _floor_multiple(height, 16)
    while target_width * target_height > GPT_IMAGE_2_MAX_PIXELS:
        if target_width >= target_height:
            target_width = _floor_multiple(target_width - 16, 16)
        else:
            target_height = _floor_multiple(target_height - 16, 16)

    short_edge = min(target_width, target_height)
    long_edge = max(target_width, target_height)
    min_scale = max(
        PDF_MIN_READABLE_SHORT_EDGE_PX / max(short_edge, 1),
        PDF_MIN_READABLE_LONG_EDGE_PX / max(long_edge, 1),
        math.sqrt(GPT_IMAGE_2_MIN_PIXELS / max(target_width * target_height, 1)),
    )
    if min_scale > 1:
        target_width = _ceil_multiple(target_width * min_scale, 16)
        target_height = _ceil_multiple(target_height * min_scale, 16)

    target_width = min(GPT_IMAGE_2_MAX_EDGE, target_width)
    target_height = min(GPT_IMAGE_2_MAX_EDGE, target_height)
    return max(16, target_width), max(16, target_height)


def _floor_multiple(value: float, multiple: int) -> int:
    return max(multiple, int(value) // multiple * multiple)


def _ceil_multiple(value: float, multiple: int) -> int:
    return max(multiple, math.ceil(value / multiple) * multiple)


def _extract_image_bytes(payload: Any) -> bytes:
    for value in _walk_values(payload):
        if not isinstance(value, str) or len(value) < 32:
            continue
        if value.startswith("data:image/"):
            _, _, encoded = value.partition(",")
            return base64.b64decode(encoded)
        if _looks_like_base64_image(value):
            try:
                return base64.b64decode(value)
            except Exception as exc:
                logger.debug(f"解析候选 base64 图片数据失败，已忽略：{exc!r}")
                continue
    return b""


def _walk_values(value: Any):
    if isinstance(value, dict):
        preferred_keys = ("result", "b64_json", "image", "image_base64", "data")
        for key in preferred_keys:
            if key in value:
                yield value[key]
        for item in value.values():
            yield from _walk_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_values(item)
    else:
        yield value


def _looks_like_base64_image(value: str) -> bool:
    stripped = value.strip()
    if len(stripped) < 32:
        return False
    if stripped[:8].startswith("iVBOR") or stripped.startswith("/9j/"):
        return True
    return False


def exception_text(exc: BaseException) -> str:
    """异常的全部可读文字：消息、类型名、HTTP 状态码与响应体、SDK 的 body。"""
    return _exception_text(exc)


def _exception_text(exc: BaseException) -> str:
    parts = [str(exc), exc.__class__.__name__]
    response = getattr(exc, "response", None)
    if response is not None:
        for attr in ("status_code", "text"):
            value = getattr(response, attr, None)
            if value:
                parts.append(str(value))
    body = getattr(exc, "body", None)
    if body:
        try:
            parts.append(json.dumps(body, ensure_ascii=False))
        except TypeError:
            parts.append(str(body))
    return "\n".join(part for part in parts if part)


def _sanitize_error(exc: BaseException) -> str:
    text = _exception_text(exc).strip() or exc.__class__.__name__
    if len(text) > 500:
        return text[:497] + "..."
    return text


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
