"""轻度复核模型：大量、重复的检查用的模型，目前是 PDF 逐页审核。

没设置过时跟随文本翻译，连模型名一起。它用不了（多半是模型不能识别图片）时，逐页审核
改用统一与复核的模型，不弹窗；两者都用不了才由开始前的检查拦下（api/surfaces/pdf.py）。

设置自己要调用这里，所以不反过来依赖 core.model_roles：由调用方作为 ``roles`` 传进来。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from loguru import logger

from config import ROLE_LIGHT_REVIEW, ROLE_PDF_REVIEW
from core.image_input_verdict import IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN, image_input_verdict

if TYPE_CHECKING:
    from settings import AppSettings, ModelRoleSettings

#: 逐页审核是不是已经改用轻度复核。模型页还没有它的设置，先关着：能存、能导入导出、能测试，
#: 逐页审核照旧用统一与复核。界面和开始前的检查做好后打开。
LIGHT_REVIEW_IN_USE = False

#: 模型不能识别图片（本地模型、不支持看图请求的服务商、测出来看不了图）。
LIGHT_REVIEW_NO_IMAGE = "no_image"
#: 还没设置好：缺模型名或密钥，或设置解析不了。
LIGHT_REVIEW_NOT_SET = "not_set"


def light_review_problem(settings: AppSettings, roles: Any) -> str:
    """轻度复核的主用连接为什么用不了；能用，或还不知道能不能识别图片，返回 ""。"""
    try:
        config = roles.resolve_effective_model_config(settings, ROLE_LIGHT_REVIEW, check_capability=False)
    except Exception as exc:  # noqa: BLE001 - 解析不了就当没设置，改用统一与复核
        logger.debug(f"[设置] 轻度复核的设置不可用：{exc!r}")
        return LIGHT_REVIEW_NOT_SET
    if config.mode != "cloud" or not roles.provider_supports_capability(config.provider, "vision_text"):
        return LIGHT_REVIEW_NO_IMAGE
    if not config.model or not config.api_key:
        return LIGHT_REVIEW_NOT_SET
    if image_input_verdict(settings, config) in {IMAGE_INPUT_NO, IMAGE_INPUT_UNSEEN}:
        return LIGHT_REVIEW_NO_IMAGE
    return ""


def light_review_mirror(settings: AppSettings, roles: Any) -> ModelRoleSettings | None:
    """逐页审核用轻度复核时，给它的那份副本；轻度复核用不了时是 None。

    跟随文本翻译、模型名留空的连接，在副本里写上实际的模型名：逐页审核自己不跟随模型名，
    旧版软件读到这份设置时也一样。
    """
    if not LIGHT_REVIEW_IN_USE or light_review_problem(settings, roles):
        return None
    mirrored = settings.light_review_model_role.model_copy(deep=True)
    for index, connection in enumerate(mirrored.connections or []):
        if connection.connection_mode != "follow" or connection.model:
            continue
        model = roles.resolve_effective_model_config(
            settings, ROLE_LIGHT_REVIEW, connection_id=connection.id, check_capability=False,
        ).model
        connection.model = connection.follow_model = model
        if index == 0:
            mirrored.cloud_model = model
    return mirrored


def carry_light_review_verdicts(settings: AppSettings, roles: Any) -> None:
    """在轻度复核上测过的结论，逐页审核直接用，不必再测一次。

    两边的签名里带着各自的用途，所以先对过轻度复核自己的签名，再换成逐页审核的。
    """
    def signature(role: str, connection_id: str) -> str:
        return roles.model_config_signature(roles.resolve_effective_model_config(
            settings, role, connection_id=connection_id, check_capability=False,
        ))

    sources = {conn.id: conn for conn in settings.light_review_model_role.connections}
    for target in settings.pdf_review_model_role.connections:
        source = sources[target.id]
        if source.availability_status == "unknown" or not source.availability_signature:
            continue
        if source.availability_signature != signature(ROLE_LIGHT_REVIEW, source.id):
            continue
        if target.availability_checked_at > source.availability_checked_at:
            continue
        for name in ("availability_status", "availability_message", "availability_checked_at"):
            setattr(target, name, getattr(source, name))
        target.availability_signature = signature(ROLE_PDF_REVIEW, target.id)
