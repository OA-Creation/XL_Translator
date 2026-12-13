"""生成 layered_sample.dxf（分图层测试用，maple 2026-12-12）。

需要 ezdxf（不是测试依赖，只在改样图时跑一次）：``python tests/fixtures/cad/make_layered_sample.py``。
图里有：模型空间的单行、多行文字，块里 0 层的文字（块参照两次），带属性的块参照，带改写文字的标注，
一个布局（图签文字 + 一个视口）。
"""
from __future__ import annotations

from pathlib import Path

import ezdxf


def build(path: Path) -> None:
    doc = ezdxf.new("R2018", setup=True)
    doc.layers.add("A-TEXT", color=3)
    doc.layers.add("A-DIM", color=1)
    doc.layers.add("A-TITLE", color=2)
    doc.layers.add("A-WALL", color=7)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (10000, 0), (10000, 6000), (0, 6000)], close=True, dxfattribs={"layer": "A-WALL"})
    msp.add_text("客厅", height=300, dxfattribs={"layer": "A-TEXT", "insert": (2000, 3000)})
    msp.add_text("厨房", height=300, dxfattribs={"layer": "A-TEXT", "insert": (7000, 3000), "color": 5})
    msp.add_text("A-01", height=300, dxfattribs={"layer": "A-TEXT", "insert": (7000, 1000)})
    msp.add_mtext("1.本图尺寸以毫米计。", dxfattribs={"layer": "A-TEXT", "insert": (500, 5500), "char_height": 250, "width": 6000})
    door = doc.blocks.new("DOOR")
    door.add_line((0, 0), (900, 0))
    door.add_text("门", height=200, dxfattribs={"layer": "0", "insert": (300, 100)})
    msp.add_blockref("DOOR", (1000, 0), dxfattribs={"layer": "A-WALL"})
    msp.add_blockref("DOOR", (5000, 0), dxfattribs={"layer": "A-WALL"})
    tag = doc.blocks.new("ROOMTAG")
    tag.add_circle((0, 0), 400)
    tag.add_attdef("NAME", (-300, -100), dxfattribs={"height": 200, "layer": "0"})
    ref = msp.add_blockref("ROOMTAG", (2000, 1500), dxfattribs={"layer": "A-TEXT"})
    ref.add_attrib("NAME", "卧室", (1700, 1400), dxfattribs={"height": 200, "layer": "A-TEXT"})
    dim = msp.add_linear_dim(base=(0, -800), p1=(0, 0), p2=(10000, 0), text="见详图", dxfattribs={"layer": "A-DIM"})
    dim.render()
    layout = doc.layouts.get("Layout1")
    layout.page_setup(size=(420, 297), margins=(10, 10, 10, 10), units="mm")
    layout.add_viewport(center=(200, 160), size=(360, 220), view_center_point=(5000, 3000), view_height=7000)
    layout.add_text("建筑平面图", height=8, dxfattribs={"layer": "A-TITLE", "insert": (300, 20)})
    layout.add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True, dxfattribs={"layer": "A-TITLE"})
    doc.saveas(path)


if __name__ == "__main__":
    build(Path(__file__).with_name("layered_sample.dxf"))
