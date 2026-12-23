"""16 位及以上的灰度图降到 8 位。

Pillow 把这类图读成 ``I;16`` / ``I;16B`` / ``I`` / ``F`` 模式，直接 ``convert("RGB")``
会把大于 255 的值一律截成白色，灰色内容全部消失。
"""

from __future__ import annotations

from typing import cast

from PIL import Image

# 常见的位深。很多扫描仪和专业软件把 10、12、14 位的数据直接存进 16 位文件，
# 文件本身看不出实际用了几位，只能按最大值归到能装下它的最小一档。
_FULL_SCALES = (1023, 4095, 16383, 65535)


def is_deep_gray(image: Image.Image) -> bool:
    return image.mode == "F" or image.mode == "I" or image.mode.startswith("I;")


def to_8bit_gray(image: Image.Image) -> Image.Image:
    """深位灰度图按比例降成 ``L``；别的图原样返回（同一个对象）。

    白点按整张图的最大值定：不超过 255 的值本来就能直接用，原样返回；更大的归到
    ``_FULL_SCALES`` 里能装下它的最小一档；再大（32 位）就以最大值为白。浮点图最大值
    不超过 1 时按 0–1 处理。整张很暗的 16 位图会因此被提亮，内容不丢。
    """
    if not is_deep_gray(image):
        return image
    # I;16B 不支持 getextrema，先转成 32 位
    values = image if image.mode in ("I", "F") else image.convert("I")
    top = cast(float, values.getextrema()[1])  # 单通道，不会是元组
    if image.mode == "F" and 0 < top <= 1:
        white = 1.0
    elif top <= 255:
        return image
    else:
        white = next((full for full in _FULL_SCALES if top <= full), top)
    scale = 255.0 / white
    # 加 0.5 是因为 F 转 L 时直接舍掉小数
    return values.convert("F").point(lambda value: value * scale + 0.5).convert("L")
