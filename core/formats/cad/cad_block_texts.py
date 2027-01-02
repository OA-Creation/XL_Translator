"""图块里的文字在插入它的图上占的位置，给新排版核心当障碍（开关 ``cad_layout_core``）。

轴号、门窗编号、图签标题、尺寸数字常画在图块里再插进图纸。排版核心原来只看同一层的文字，
看不见图块里的，译文会压在上面。这里按每次插入（含嵌套、镜像、``MINSERT`` 阵列、尺寸标注的匿名块）
算出这些文字的外框，只当障碍，不改动它们。
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Protocol

from core.formats.cad.cad_spatial_index import OrientedBox, is_finite_obb

#: 一个容器最多算这么多处，防止阵列套阵列的图块把内存占满。
MAX_BLOCK_TEXTS = 100_000
#: 一个画着表的图块插进图纸的处数超过这么多，就不逐处核对旁边有没有空白，当作没有。
MAX_PLACEMENTS = 200

Container = tuple[str, str]
Affine = tuple[float, float, float, float, float, float]


class BlockRefs(Protocol):
    """图里的图块引用（``cad_bilingual_v3._BlockSegmentIndex``）。"""

    def refs(self, container: Container) -> Sequence[Any]: ...

    def copies(self, ref: Any, parent: Affine) -> Iterable[Affine]: ...

    def parents(self, name: str) -> Sequence[tuple[Container, Any]]: ...


def transform_box(box: OrientedBox, m: Affine) -> OrientedBox:
    """文字外框随图块插入变换后的外框：沿变换后的文字方向取，斜切、不等比缩放时略大于实际。"""
    a, b, c, d, tx, ty = m
    points = [(a * x + b * y + tx, c * x + d * y + ty) for x, y in box.corners()]
    dx, dy = points[1][0] - points[0][0], points[1][1] - points[0][1]
    length = math.hypot(dx, dy)
    ux, uy = (dx / length, dy / length) if length > 1e-12 else (1.0, 0.0)
    along = [x * ux + y * uy for x, y in points]
    across = [-x * uy + y * ux for x, y in points]
    mid_u, mid_v = (min(along) + max(along)) / 2, (min(across) + max(across)) / 2
    return OrientedBox(
        mid_u * ux - mid_v * uy, mid_u * uy + mid_v * ux,
        max(along) - min(along), max(across) - min(across), math.degrees(math.atan2(uy, ux)) % 360.0,
    )


def placements_outside(blocks: BlockRefs, container: Container, box: OrientedBox) -> list[tuple[Container, OrientedBox]] | None:
    """图块里的一块地方，在每一处插入它的图上（逐层往外）落在哪：``[(外层容器, 外框)]``。

    在图块里加东西只看图块自己不够：旁边的表、图框画在图块外面（图签、标准表格多半各是一个图块）。
    处数超过 ``MAX_PLACEMENTS`` 时返回 ``None``。
    """
    out: list[tuple[Container, OrientedBox]] = []
    queue = [(container, box, frozenset({container}))]
    while queue:
        inner, spot, visited = queue.pop()
        if inner[0] != "BLOCK":
            continue
        for parent, ref in blocks.parents(inner[1]):
            if parent in visited or ref.hidden:
                continue
            for m in blocks.copies(ref, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)):
                if len(out) >= MAX_PLACEMENTS:
                    return None
                placed = transform_box(spot, m)
                out.append((parent, placed))
                queue.append((parent, placed, visited | {parent}))
    return out


class BlockTextBoxes:
    """按容器（模型空间、图纸空间、图块）给出插入的图块里的文字外框，算过的留着。"""

    def __init__(
        self,
        blocks: BlockRefs,
        own: Mapping[Container, Sequence[OrientedBox]],
        check_stop: Callable[[], None] | None = None,
    ) -> None:
        self._blocks = blocks
        self._own = own
        self._check_stop = check_stop
        self._has_text: dict[str, bool] = {}
        self._found: dict[Container, list[OrientedBox]] = {}
        self._depths: dict[Container, int] = {}

    def depth(self, container: Container, visiting: frozenset[Container] = frozenset()) -> int:
        """里面套了几层图块（互相插入的不重复数）；图纸本身排在所有图块之后。"""
        known = self._depths.get(container)
        if known is None:
            inner = visiting | {container}
            children = {("BLOCK", ref.name) for ref in self._blocks.refs(container)} - inner
            known = 1 + max((self.depth(child, inner) for child in children), default=-1)
            if container[0] != "BLOCK":
                known += 1_000_000
            self._depths[container] = known
        return known

    def _with_text(self, name: str) -> bool:
        """这个图块里（含嵌套）有没有字。"""
        known = self._has_text.get(name)
        if known is None:
            seen, queue, known = {name}, [name], False
            while queue and not known:
                current = queue.pop()
                known = bool(self._own.get(("BLOCK", current)))
                inner = {ref.name for ref in self._blocks.refs(("BLOCK", current))} - seen
                seen |= inner
                queue.extend(inner)
            self._has_text[name] = known
        return known

    def of(self, container: Container) -> list[OrientedBox]:
        found = self._found.get(container)
        if found is None:
            found = self._found[container] = []
            start = frozenset({container[1]}) if container[0] == "BLOCK" else frozenset()
            for ref in self._blocks.refs(container):
                self._expand(ref, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0), start, found)
        return found

    def _expand(self, ref: Any, parent: Affine, visiting: frozenset[str], out: list[OrientedBox]) -> None:
        if ref.name in visiting or not self._with_text(ref.name):
            return
        if self._check_stop is not None:
            self._check_stop()
        own = self._own.get(("BLOCK", ref.name), ())
        nested = self._blocks.refs(("BLOCK", ref.name))
        for m in self._blocks.copies(ref, parent):
            for box in own:
                if len(out) >= MAX_BLOCK_TEXTS:
                    return
                placed = transform_box(box, m)
                if is_finite_obb(placed):
                    out.append(placed)
            for child in nested:
                if len(out) >= MAX_BLOCK_TEXTS:
                    return
                self._expand(child, m, visiting | {ref.name}, out)
