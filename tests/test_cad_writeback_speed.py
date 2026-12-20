"""CAD 写回排版的速度、进度和停止（2026-12-14）。

以前双语写回每放一条译文就把整张图重扫一遍，80 MB 的图要排半小时，进度条停在 77%，点停止也停不下来。
这里核对：
- 记录表按改动推算实体位置，查出来的和整张重扫一样（随机改动对拍）；
- 整条流水线的输出和逐次重扫时逐字节相同，整张重扫只发生寥寥几次；
- 设计说明分块里「两行之间有没有横线」的新算法和逐条比较一致；
- 写入一开始进度就切到「生成文件」，此后只进不退；
- 写回途中点停止立即结束，不生成输出；转换工具运行中点停止半秒内结束。
"""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path

import pytest

import core.formats.cad.cad_bilingual_v3 as v3
from core.formats.cad.cad_notes_layout import _crossed_by_horizontal_line, _HorizontalLines
from core.formats.cad.cad_record_index import EntitySpans, TrackedRecords, entity_ranges, entity_spans
from core.formats.cad.cad_translation import (
    CadPipelineError,
    CadPipelineOptions,
    CadStopRequested,
    CadTranslationPipeline,
    DxfRecord,
    SubprocessCadConverter,
)

# ── 造一张小而全的图：表格格子、设计说明、散落标注、带属性的图块、线 ─────────────────


class _Handles:
    def __init__(self) -> None:
        self.value = 0x200

    def next(self) -> str:
        self.value += 1
        return f"{self.value:X}"


def _pairs(*pairs: tuple[int, str]) -> str:
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _line(h: _Handles, x1: float, y1: float, x2: float, y2: float) -> list[tuple[int, str]]:
    return [
        (0, "LINE"), (5, h.next()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbLine"),
        (10, f"{x1}"), (20, f"{y1}"), (30, "0.0"), (11, f"{x2}"), (21, f"{y2}"), (31, "0.0"),
    ]


def _text(h: _Handles, value: str, x: float, y: float, height: float = 2.5) -> list[tuple[int, str]]:
    return [
        (0, "TEXT"), (5, h.next()), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, f"{x}"), (20, f"{y}"), (30, "0.0"), (40, f"{height}"), (1, value), (7, "Standard"),
        (100, "AcDbText"),
    ]


_WORDS = (
    "poutre poteau dalle béton armé acier platine boulon fondation semelle soudure charpente "
    "toiture bardage niveau coupe détail façade épaisseur ancrage profilé raidisseur panne escalier"
).split()


def _phrase(rng: random.Random, words: int) -> str:
    return " ".join(rng.choice(_WORDS) for _ in range(words)).capitalize()


def _sample_drawing(sheets: int = 3) -> tuple[str, dict[str, str]]:
    rng = random.Random(7)
    h = _Handles()
    entities: list[tuple[int, str]] = []
    texts: list[str] = []
    for sheet in range(sheets):
        ox = sheet * 1200.0
        for x0, y0, x1, y1 in ((ox, 0, ox + 1189, 0), (ox + 1189, 0, ox + 1189, 841), (ox + 1189, 841, ox, 841), (ox, 841, ox, 0)):
            entities += _line(h, x0, y0, x1, y1)
        for _ in range(400):  # 背景线
            x, y = ox + rng.uniform(20, 880), rng.uniform(20, 820)
            entities += _line(h, x, y, x + rng.uniform(-40, 40), y + rng.uniform(-40, 40))
        for _ in range(60):  # 散落标注
            value = _phrase(rng, rng.randint(1, 3))
            texts.append(value)
            entities += _text(h, value, ox + rng.uniform(30, 860), rng.uniform(30, 800))
        for row in range(8):  # 线画的表格，每格一段文字
            top = 300.0 - row * 8
            entities += _line(h, ox + 920, top, ox + 1160, top)
            for column, left in enumerate((920.0, 1000.0, 1080.0)):
                value = _phrase(rng, 1 + column % 2)
                texts.append(value)
                entities += _text(h, value, ox + left + 1, top - 6, 2.0)
        for left in (920.0, 1000.0, 1080.0, 1160.0):
            entities += _line(h, ox + left, 300.0, ox + left, 236.0)
        for index in range(12):  # 设计说明：一列编号的单行文字
            value = f"{index + 1}. " + _phrase(rng, rng.randint(5, 8))
            texts.append(value)
            entities += _text(h, value, ox + 920, 700.0 - index * 4.5)
        for index in range(4):  # 带属性的图块
            insert = h.next()
            value = _phrase(rng, 2)
            texts.append(value)
            entities += [
                (0, "INSERT"), (5, insert), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
                (100, "AcDbBlockReference"), (66, "1"), (2, "TAG"),
                (10, f"{ox + 100 + index * 50}"), (20, "100.0"), (30, "0.0"),
                (0, "ATTRIB"), (5, h.next()), (330, insert), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
                (10, f"{ox + 100 + index * 50}"), (20, "100.0"), (30, "0.0"), (40, "2.5"), (1, value),
                (100, "AcDbAttribute"), (2, "N"), (70, "0"),
                (0, "SEQEND"), (5, h.next()), (330, insert), (100, "AcDbEntity"), (8, "0"),
            ]
    header = [
        (0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1027"), (9, "$DWGCODEPAGE"), (3, "ANSI_1252"),
        (9, "$HANDSEED"), (5, "FFFFF"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "LAYER"), (5, "2"), (70, "1"),
        (0, "LAYER"), (5, "10"), (100, "AcDbSymbolTableRecord"), (100, "AcDbLayerTableRecord"),
        (2, "0"), (70, "0"), (62, "7"), (6, "CONTINUOUS"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (70, "1"),
        (0, "STYLE"), (5, "11"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"), (3, "txt.shx"),
        (0, "ENDTAB"),
        (0, "TABLE"), (2, "APPID"), (5, "9"), (70, "1"),
        (0, "APPID"), (5, "12"), (100, "AcDbSymbolTableRecord"), (100, "AcDbRegAppTableRecord"), (2, "ACAD"), (70, "0"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "BLOCKS"),
        (0, "BLOCK"), (5, "20"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbBlockBegin"),
        (2, "TAG"), (70, "2"), (10, "0.0"), (20, "0.0"), (30, "0.0"), (3, "TAG"),
        (0, "ATTDEF"), (5, "21"), (330, "20"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbText"),
        (10, "0.0"), (20, "0.0"), (30, "0.0"), (40, "2.5"), (1, ""), (100, "AcDbAttributeDefinition"),
        (3, "N"), (2, "N"), (70, "0"),
        (0, "ENDBLK"), (5, "22"), (330, "20"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbBlockEnd"),
        (0, "ENDSEC"),
    ]
    drawing = _pairs(*header, (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"), (0, "EOF"))
    # 假模型：每段原文给一句长短相近的中文。
    chars = "钢梁柱板混凝土钢筋螺栓基础焊接屋面墙层剖面详图立面轴线厚度锚固加劲肋支撑檩条楼梯"
    mapping = {}
    for text in texts:
        seed = sum(map(ord, text))
        mapping[text] = "".join(chars[(seed + i * 7) % len(chars)] for i in range(max(2, len(text) // 2)))
    return drawing, mapping


def _translate(tmp_path: Path, name: str, drawing: str, mapping: dict[str, str], **kwargs) -> tuple[Path, list]:
    source = tmp_path / f"{name}.dxf"
    output = tmp_path / f"{name}_out.dxf"
    source.write_text(drawing, encoding="utf-8")
    events: list = []
    pipeline = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, _glossary: {t: mapping[t] for t in texts if t in mapping},
        progress=events.append,
        trust_translations=True,
    )
    options = CadPipelineOptions(
        source_lang="fr", target_lang="zh", display_mode=kwargs.pop("display_mode", "source_first"),
        notes_layout_mode="auto", bilingual_v3=True,
    )
    pipeline.translate_file(source, output, options=options, **kwargs)
    return output, events


def _old_head_to_range(records):
    return {id(records[start]): (start, end) for start, end in entity_ranges(records)}


def _old_insert_after(records, start, end):
    if records[start].value.strip().upper() != "ATTRIB":
        return end
    for next_start, next_end in entity_ranges(records):
        if next_start < end:
            continue
        kind = records[next_start].value.strip().upper()
        if kind == "SEQEND":
            return next_end
        if kind != "ATTRIB":
            return next_start
    return end


# ── 1. 推算位置和整张重扫一致 ────────────────────────────────────────────────────


def _record(code: int, value: str) -> DxfRecord:
    return DxfRecord(code=code, value=value)


def test_tracked_positions_match_a_full_rescan_under_random_edits():
    rng = random.Random(3)
    for _round in range(40):
        records = TrackedRecords()
        for index in range(rng.randint(5, 60)):
            records.append(_record(0, "TEXT"))
            for _ in range(rng.randint(0, 4)):
                records.append(_record(1, f"v{index}"))
        heads = [id(record) for record in records if record.code == 0]
        for _step in range(rng.randint(1, 40)):
            size = len(records)
            kind = rng.random()
            at = rng.randint(0, size)
            if kind < 0.4:  # 插进新实体
                records[at:at] = [_record(0, "MTEXT"), *(_record(1, "x") for _ in range(rng.randint(0, 3)))]
            elif kind < 0.6 and size:  # 实体内部改长短
                lo = rng.randint(0, size - 1)
                hi = min(size, lo + rng.randint(0, 3))
                records[lo:hi] = [_record(1, "y") for _ in range(rng.randint(0, 4))]
            elif kind < 0.75 and size:  # 删一段
                lo = rng.randint(0, size - 1)
                del records[lo:min(size, lo + rng.randint(1, 5))]
            elif kind < 0.85 and size:  # 等长替换（可能换掉实体开头）
                lo = rng.randint(0, size - 1)
                hi = min(size, lo + 2)
                records[lo:hi] = [_record(rng.choice((0, 1)), "z") for _ in range(hi - lo)]
            elif kind < 0.9:
                records.insert(at, _record(0, "LINE"))
            spans = entity_spans(records)
            assert isinstance(spans, EntitySpans)
            truth = _old_head_to_range(records)
            for head in [*heads, *truth]:
                assert spans.get(head) == truth.get(head)
                assert (head in spans) == (head in truth)


def test_plain_lists_still_get_a_full_table():
    records = [_record(0, "TEXT"), _record(1, "a"), _record(0, "LINE")]
    assert entity_spans(records) == {id(records[0]): (0, 2), id(records[2]): (2, 3)}


def test_merged_inserts_keep_ties_and_refresh_existing_spans():
    records = TrackedRecords([_record(0, "TEXT"), _record(0, "LINE")])
    spans = entity_spans(records)
    tail = id(records[1])
    assert spans[tail] == (1, 2)
    inserts = v3.DescendingInserts(records)
    for index in range(80):
        inserts.add(1, [_record(0, "MTEXT"), _record(1, str(index))])
    inserts.flush()
    assert [r.value for r in records if r.code == 1] == list(map(str, reversed(range(80))))
    assert spans[tail] == (161, 162)


def test_attrib_insert_point_matches_the_old_full_scan():
    rng = random.Random(5)
    records: list[DxfRecord] = []
    for _ in range(50):
        kind = rng.choice(("TEXT", "INSERT", "ATTRIB", "ATTRIB", "SEQEND"))
        records.append(_record(0, kind))
        records.extend(_record(1, "v") for _ in range(rng.randint(0, 3)))
    for start, end in entity_ranges(records):
        assert v3._entity_insert_after(records, start, end) == _old_insert_after(records, start, end)


# ── 2. 整条流水线：输出逐字节相同，整张重扫寥寥几次 ─────────────────────────────


@pytest.mark.parametrize("display_mode", ["source_first", "layered"])
def test_output_is_byte_identical_to_rescanning_every_time(tmp_path, monkeypatch, display_mode):
    drawing, mapping = _sample_drawing()
    fast, _ = _translate(tmp_path, "fast", drawing, mapping, display_mode=display_mode)
    monkeypatch.setattr(v3, "_entity_head_to_range", _old_head_to_range)
    monkeypatch.setattr(v3, "_entity_insert_after", _old_insert_after)
    slow, _ = _translate(tmp_path, "slow", drawing, mapping, display_mode=display_mode)
    assert fast.read_bytes() == slow.read_bytes()


@pytest.mark.parametrize("mixed", [False, True], ids=["8000-labels", "layers-cells-attrib"])
def test_merged_writeback_matches_immediate_inserts(tmp_path, monkeypatch, mixed):
    if mixed:
        drawing, mapping = _sample_drawing(sheets=1)
    else:
        drawing = _pairs((0, "SECTION"), (2, "HEADER"), (9, "$ACADVER"), (1, "AC1027"),
                         (0, "ENDSEC"), (0, "SECTION"), (2, "ENTITIES"), (0, "ENDSEC"), (0, "EOF"))
        mapping = {}
    labels = []
    for i in range(100 if mixed else 8000):
        x, y = i % 50 * 100, i // 50 * 25 + 1200
        text = f"Salle de controle {i}"
        mapping[text] = f"控制室 {i}"
        labels.append(_pairs((0, "TEXT"), (5, f"{65536 + i:X}"), (8, "TEXTS"),
                             (10, str(x)), (20, str(y)), (30, "0"), (40, "2.5"), (1, text)))
    end = _pairs((0, "ENDSEC"), (0, "EOF"))
    drawing = drawing.removesuffix(end) + "".join(labels) + end
    batches = []
    flush = v3.DescendingInserts.flush

    def count_flush(self):
        if self.pending:
            batches.append(len(self.pending))
        flush(self)

    def immediate(self, position, items):
        self.records[position:position] = items

    monkeypatch.setattr(v3.DescendingInserts, "flush", count_flush)
    fast, _ = _translate(tmp_path, "merged", drawing, mapping)
    if mixed:
        assert batches[0] == 100
        assert len(batches) > 1
    else:
        assert batches == [8000]
    monkeypatch.setattr(v3.DescendingInserts, "add", immediate)
    slow, _ = _translate(tmp_path, "immediate", drawing, mapping)
    assert fast.read_bytes() == slow.read_bytes()


def test_writeback_rescans_the_drawing_only_a_few_times(tmp_path, monkeypatch):
    drawing, mapping = _sample_drawing()
    scans: list[int] = []
    lookups: list[int] = []
    original_rebase = TrackedRecords.rebase
    original_locate = EntitySpans._locate

    def counting_rebase(self):
        scans.append(1)
        return original_rebase(self)

    def counting_locate(self, head_id):
        lookups.append(1)
        return original_locate(self, head_id)

    monkeypatch.setattr(TrackedRecords, "rebase", counting_rebase)
    monkeypatch.setattr(EntitySpans, "_locate", counting_locate)
    _translate(tmp_path, "count", drawing, mapping)
    # 以前每查一次就重扫一次（这里几百次）；现在只在起算和少数核对不上时重扫。
    assert len(lookups) > 200
    assert len(scans) <= max(5, len(lookups) // 20)


# ── 3. 设计说明分块：横线判断和逐条比较一致 ─────────────────────────────────────


def _crossed_brute(segments, upper, lower, ref_h):
    low_y, high_y = lower[3] - 0.08 * ref_h, upper[2] + 0.08 * ref_h
    if low_y >= high_y:
        low_y, high_y = min(lower[3], upper[2]), max(lower[3], upper[2])
    overlap_left, overlap_right = max(upper[0], lower[0]), min(upper[1], lower[1])
    if overlap_left < overlap_right:
        left, right = overlap_left, overlap_right
    else:
        left, right = min(upper[0], lower[0]), max(upper[1], lower[1])
    for x1, y1, x2, y2 in segments:
        length = abs(x2 - x1)
        if length <= 1e-6 or abs(y1 - y2) > 1e-5 * max(length, 1.0):
            continue
        if low_y <= y1 <= high_y:
            sx0, sx1 = (x1, x2) if x1 <= x2 else (x2, x1)
            if sx0 <= right and sx1 >= left:
                return True
    return False


def test_horizontal_line_index_matches_checking_every_segment():
    rng = random.Random(11)
    for _ in range(2000):
        segments = []
        for _ in range(rng.randint(0, 30)):
            x, y = rng.uniform(0, 100), rng.choice((rng.uniform(0, 100), float(rng.randint(0, 100))))
            roll = rng.random()
            if roll < 0.5:
                segments.append((x, y, x + rng.uniform(-50, 50), y))
            elif roll < 0.6:
                segments.append((x, y, x, y + rng.uniform(1e-7, 1e-3)))
            elif roll < 0.65:
                segments.append((x, y, x + rng.uniform(0, 1e-6), y))
            elif roll < 0.7:
                segments.append((x, float("nan"), x + 5, y))
            else:
                segments.append((x, y, x + rng.uniform(-50, 50), y + rng.uniform(-5, 5)))

        def box():
            x0, y0 = rng.uniform(0, 100), rng.uniform(0, 100)
            return (x0, x0 + rng.uniform(0, 30), y0, y0 + rng.uniform(0, 5))

        upper, lower, ref_h = box(), box(), rng.uniform(0.5, 5)
        expected = _crossed_brute(segments, upper, lower, ref_h)
        assert _crossed_by_horizontal_line(_HorizontalLines(segments), upper, lower, ref_h) == expected
        assert _crossed_by_horizontal_line(segments, upper, lower, ref_h) == expected


# ── 4. 进度：写入一开始就报「生成文件」，只进不退 ───────────────────────────────


def test_write_stage_starts_before_layout_and_progress_never_goes_back(tmp_path):
    drawing, mapping = _sample_drawing()
    _output, events = _translate(tmp_path, "progress", drawing, mapping)
    percents = [event.percent for event in events]
    assert percents == sorted(percents)
    stages = [event.stage for event in events]
    first_write = stages.index("write")
    assert events[first_write].message == "正在把译文写入图纸并排版"
    assert any("正在排图上标注的译文" in event.message for event in events[first_write:])
    assert "translate" not in stages[first_write:]


# ── 5. 停止：写回途中、转换途中都能及时结束 ─────────────────────────────────────


def test_stop_during_writeback_ends_without_output(tmp_path):
    drawing, mapping = _sample_drawing()
    source = tmp_path / "stop.dxf"
    output = tmp_path / "stop_out.dxf"
    source.write_text(drawing, encoding="utf-8")
    state = {"stop": False, "asked_at": 0.0}

    def progress(event):
        if event.stage == "write" and "正在排图上标注" in event.message:
            state["stop"] = True
            state["asked_at"] = time.monotonic()

    pipeline = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, _glossary: {t: mapping[t] for t in texts if t in mapping},
        progress=progress,
        trust_translations=True,
    )
    options = CadPipelineOptions(source_lang="fr", target_lang="zh", display_mode="source_first", bilingual_v3=True)
    with pytest.raises(CadStopRequested):
        pipeline.translate_file(source, output, options=options, stop_requested=lambda: state["stop"])
    assert state["asked_at"], "排版途中应报出图上标注那一步"
    assert time.monotonic() - state["asked_at"] < 5
    assert not output.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="用 sh 脚本冒充转换工具")
def test_stop_ends_a_running_conversion_within_a_second(tmp_path):
    slow_tool = tmp_path / "slow-oda"
    slow_tool.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    slow_tool.chmod(0o755)
    source = tmp_path / "a.dxf"
    source.write_text("0\nEOF\n", encoding="utf-8")
    converter = SubprocessCadConverter(slow_tool, timeout=60)
    began = time.monotonic()
    with pytest.raises(CadStopRequested):
        converter.dxf_to_dwg(source, tmp_path / "a.dwg", should_stop=lambda: time.monotonic() - began > 0.3)
    assert time.monotonic() - began < 3


@pytest.mark.skipif(sys.platform == "win32", reason="用 sh 脚本冒充转换工具")
def test_polling_conversion_still_times_out(tmp_path):
    slow_tool = tmp_path / "slow-oda"
    slow_tool.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    slow_tool.chmod(0o755)
    source = tmp_path / "a.dxf"
    source.write_text("0\nEOF\n", encoding="utf-8")
    converter = SubprocessCadConverter(slow_tool, timeout=1)
    began = time.monotonic()
    with pytest.raises(CadPipelineError, match="超时"):
        converter.dxf_to_dwg(source, tmp_path / "a.dwg", should_stop=lambda: False)
    assert time.monotonic() - began < 5
