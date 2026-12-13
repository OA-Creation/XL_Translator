"""请求分道：同一个池里给图像请求设子上限，不让它挤掉文字请求。

并发池按「同一个地址 + 同一个密钥」划分（``core.model_api_identity.api_group_signature_from_config``）：
翻译、记忆库清洗、看图审核、生图只要走同一个中转站、同一个密钥，就共用一个池，
一起被限速、一起退让、一起记住档位（maple，2026-12-13）。

池里按模型用途分三道，只用来设子上限：

- ``text``：文本翻译、记忆库清洗，不另设上限，用池的总量。
- ``vision``：看图审核，上传整页图、回文字。
- ``image_gen``：生图，上传整页图、下载生成的整页图，最占带宽，子上限最低。

看图和生图加起来另有一个上限（自动档 32），生图单独再有一个（自动档 16）。
"""

from __future__ import annotations

from collections.abc import Mapping

from core.model_roles import MODEL_ROLE_CAPABILITIES

LANE_TEXT = "text"
LANE_VISION = "vision"
LANE_IMAGE_GEN = "image_gen"
# 看图和生图合起来的子上限用的键。
LANE_IMAGE_ALL = "image_all"
IMAGE_LANES = frozenset({LANE_VISION, LANE_IMAGE_GEN})

_CAPABILITY_LANES = {
    "text": LANE_TEXT,
    "vision_text": LANE_VISION,
    "image": LANE_IMAGE_GEN,
}


def role_lane(role: str) -> str:
    """一个模型用途走哪一道；不认识的用途按文字算。"""
    capability = MODEL_ROLE_CAPABILITIES.get(str(role or ""), "text")
    return _CAPABILITY_LANES.get(capability, LANE_TEXT)


def lane_fits(
    lane: str,
    weight: int,
    active: Mapping[str, int],
    caps: Mapping[str, int],
) -> bool:
    """在池的总量之外，这一道（和图像合计）还放得下 ``weight`` 吗。"""
    if lane not in IMAGE_LANES:
        return True
    lane_cap = caps.get(lane)
    if lane_cap is not None and active.get(lane, 0) + weight > max(1, lane_cap):
        # 第一条请求总能进，免得子上限比单条权重还小时永远等不到。
        return active.get(lane, 0) == 0
    image_cap = caps.get(LANE_IMAGE_ALL)
    image_active = sum(active.get(name, 0) for name in IMAGE_LANES)
    if image_cap is not None and image_active + weight > max(1, image_cap):
        return image_active == 0
    return True


__all__ = [
    "IMAGE_LANES",
    "LANE_IMAGE_ALL",
    "LANE_IMAGE_GEN",
    "LANE_TEXT",
    "LANE_VISION",
    "lane_fits",
    "role_lane",
]
