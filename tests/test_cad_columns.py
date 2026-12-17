"""CAD 分栏说明（带「分栏」的多行文字）双语：英文单独成段排在中文后面；放不下放到图框外；存老版本前拆栏。

样图都是自造的：一个 400×200 的图框，里面一段分 4 栏的说明（栏宽 80、栏间距 10、栏高 170）。
"""
from __future__ import annotations

from core.formats.cad.cad_columns import (
    OUTSIDE_SIDES,
    OutsideLabels,
    _calibration,
    _column_texts,
    _entity_points,
    _locate_ends,
    _reference,
    column_mtext_count,
    mtext_columns,
    outside_order,
    split_columns,
)
from core.formats.cad.cad_geometry import collect_entities as _collect_entities
from core.formats.cad.cad_translation import _parse_dxf, _plain_text
from tests.test_cad_bilingual_list import _line
from tests.test_cad_new_features import _drawing, _entities, _field, _text, _translate

LEFT, TOP = 10.0, 190.0
WIDTH, GUTTER, COLUMN_HEIGHT = 80.0, 10.0, 170.0
NOTES = ["设计说明", "一、本说明适用于自造样图", "二、管道采用钢管", "三、阀门采用闸阀"]
ENGLISH = {
    "设计说明": "Design notes",
    "一、本说明适用于自造样图": "I. These notes apply to a self-made sample drawing.",
    "二、管道采用钢管": "II. Pipes are steel pipes.",
    "三、阀门采用闸阀": "III. Valves are gate valves.",
}
FRENCH = {
    "设计说明": "Notes de conception",
    "一、本说明适用于自造样图": "I. Ces notes s'appliquent à un dessin d'exemple fait maison.",
    "二、管道采用钢管": "II. Les tuyaux sont en acier.",
    "三、阀门采用闸阀": "III. Les vannes sont des robinets-vannes.",
}


def _column_mtext(handle, paragraphs, *, x=LEFT, y=TOP, extents=12.0, count=4):
    """分栏的多行文字：AutoCAD 2018 式，分栏设置在 ``101 Embedded Object`` 后面。"""
    return (
        (0, "MTEXT"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, "NOTES"), (100, "AcDbMText"),
        (10, str(x)), (20, str(y)), (30, "0"), (40, "2.5"), (41, str(WIDTH)), (46, str(COLUMN_HEIGHT)),
        (71, "1"), (72, "5"), (1, "\\P".join(paragraphs)), (7, "Standard"),
        (101, "Embedded Object"), (70, "1"), (10, "1"), (20, "0"), (30, "0"),
        (11, str(x)), (21, str(y)), (31, "0"), (40, str(WIDTH)), (41, str(COLUMN_HEIGHT)),
        (42, str(WIDTH)), (43, str(extents)), (71, "1"), (72, str(count)), (44, str(WIDTH)), (45, str(GUTTER)),
        (73, "0"), (74, "0"),
    )


def _frame():
    return (
        *_line("A1", 0, 0, 400, 0), *_line("A2", 400, 0, 400, 200),
        *_line("A3", 400, 200, 0, 200), *_line("A4", 0, 200, 0, 0),
    )


def _crowded():
    """说明四周挤满：第一栏中文下面紧接着一行字，后面三栏顶上各有一行字。"""
    return (
        *_text("B1", "下面的另一段文字", x=LEFT, y=TOP - 16),
        *(
            record for index in range(1, 4)
            for record in _text(f"B{index + 2}", "另一段文字", x=LEFT + index * (WIDTH + GUTTER), y=TOP - 2)
        ),
    )


def _run(tmp_path, *extra, notes=NOTES, target_lang="en", words=None, labels=None, **options):
    words = ENGLISH if words is None else words
    drawing = _drawing(*_frame(), *_column_mtext("30", notes), *extra)
    translations = {**words, "\n".join(notes): "\n".join(words[note] for note in notes), **(labels or {})}
    return _translate(
        tmp_path, drawing, translations, source_lang="zh", target_lang=target_lang,
        display_mode="source_first", fit_layout=True, fit_default_scale=0.7, fit_min_scale=0.4, **options,
    )


def _mtexts(path):
    """输出里每段多行文字：``(x, y, 内容)``。"""
    out = []
    for body in _entities(path, "MTEXT"):
        main = []
        for record in body:
            if record.code == 101:
                break
            main.append(record)
        raw = "".join(record.value for record in main if record.code in {3, 1})
        out.append((float(_field(main, 10)), float(_field(main, 20)), raw))
    return out


def test_english_goes_under_its_own_chinese_when_there_is_room(tmp_path):
    result, output, _messages = _run(tmp_path)

    texts = _mtexts(output)
    chinese = [text for text in texts if "设计说明" in text[2]]
    assert len(chinese) == 1 and "Design" not in chinese[0][2]
    english = [text for text in texts if "Design notes" in text[2]]
    assert len(english) == 1
    x, y, _raw = english[0]
    # 排在中文这一栏、中文下面，图框里面。
    assert x == LEFT and y < TOP
    assert not result.bilingual_outside and not result.bilingual_omitted


def test_blank_lines_at_the_end_of_the_chinese_do_not_take_room():
    def end(notes):
        records = _parse_dxf(_drawing(*_frame(), *_column_mtext("30", notes, extents=COLUMN_HEIGHT)))
        texts = _column_texts(records, _collect_entities(records, _plain_text), _plain_text)
        _locate_ends(texts, _calibration(list(texts.values())))
        (text,) = texts.values()
        return text.end_column, text.end_used

    # 奥特佳水图第 3 段末尾有 12 个空行：看不见，英文接在最后一行字后面，不接在空行后面。
    assert end([*NOTES, *[""] * 12]) == end(NOTES)
    # 中间的空行（给表格留的位置）照算。
    assert end([NOTES[0], *[""] * 12, *NOTES[1:]])[1] > end(NOTES)[1]


def test_english_starts_right_under_the_last_visible_chinese_line(tmp_path):
    notes = [*NOTES, *[""] * 12]
    words = {**ENGLISH, "\n".join(notes).strip(): "\n".join(ENGLISH[note] for note in NOTES)}
    drawing = _drawing(*_frame(), *_column_mtext("30", notes, extents=COLUMN_HEIGHT))
    translations = {**words, "\n".join(notes): words["\n".join(notes).strip()]}
    result, output, _messages = _translate(
        tmp_path, drawing, translations, source_lang="zh", target_lang="en",
        display_mode="source_first", fit_layout=True, fit_default_scale=0.7, fit_min_scale=0.4,
    )

    english = [text for text in _mtexts(output) if "Design notes" in text[2]]
    assert len(english) == 1
    x, y, _raw = english[0]
    # 4 行中文约 15 高；12 个空行再算进去要到 65 高。
    assert x == LEFT and TOP - 20 < y < TOP
    assert not result.bilingual_outside


def test_english_that_does_not_fit_goes_outside_the_frame_with_a_title_and_reference(tmp_path):
    result, output, messages = _run(tmp_path, *_crowded())

    # 先试图框下边（maple 2026-12-04 定的顺序：下、右、左、上）。
    assert [item["side"] for item in result.bilingual_outside] == ["below"]
    assert not result.bilingual_omitted
    pieces = [text for text in _mtexts(output) if "Design notes" in text[2] or "英文译文" in text[2]]
    assert pieces, _mtexts(output)
    x, y, raw = pieces[0]
    # 图框下边，离开一段，左边和图框左边对齐。
    assert x == 0 and y < 0
    # 标题、对应中文都是中文后面跟英文（maple 2026-12-04）。
    assert "设计说明英文译文 English Translation of Design Notes" in raw
    assert "【对应中文 Chinese ref.：设计说明 ～ 三】" in raw
    assert "Valves are gate valves" in "".join(piece[2] for piece in pieces)
    # 中文那段一个字不动。
    assert any(raw == "\\P".join(NOTES) for _x, _y, raw in _mtexts(output))
    assert any("图框外" in message and "打不出来" in message for message in messages)
    summary = result.summary.read_text(encoding="utf-8")
    assert "只打印图框内时这块打不出来" in summary


def test_outside_labels_follow_the_target_language_through_the_translator(tmp_path):
    labels = {"设计说明译文": "Traduction des notes de conception", "对应中文": "Réf. chinoise"}
    result, output, _messages = _run(tmp_path, *_crowded(), target_lang="fr", words=FRENCH, labels=labels)

    assert [item["side"] for item in result.bilingual_outside] == ["below"]
    raw = "".join(text[2] for text in _mtexts(output) if "译文" in text[2] or "robinets" in text[2])
    assert "设计说明法文译文 Traduction des notes de conception" in raw
    assert "【对应中文 Réf. chinoise：设计说明 ～ 三】" in raw
    # 报告里的标题还是中文那半。
    assert result.bilingual_outside[0]["title"] == "设计说明法文译文"


def test_outside_labels_stay_chinese_when_the_translator_does_not_translate_them(tmp_path):
    result, output, _messages = _run(tmp_path, *_crowded(), target_lang="fr", words=FRENCH)

    assert [item["side"] for item in result.bilingual_outside] == ["below"]
    raw = "".join(text[2] for text in _mtexts(output) if "译文" in text[2] or "robinets" in text[2])
    assert "设计说明法文译文" in raw and "设计说明法文译文 " not in raw
    assert "【对应中文：设计说明 ～ 三】" in raw


def test_outside_block_moves_right_when_the_space_below_is_taken(tmp_path):
    result, output, _messages = _run(tmp_path, *_crowded(), *_text("C1", "下边另一张图", x=20, y=-50))

    assert [item["side"] for item in result.bilingual_outside] == ["right"]
    pieces = [text for text in _mtexts(output) if "英文译文" in text[2]]
    x, y, _raw = pieces[0]
    # 图框右边，离开一段，顶和图框顶对齐。
    assert x > 400 and y == 200


def test_outside_block_tries_left_then_above_last(tmp_path):
    below_and_right = (*_text("C1", "下边另一张图", x=20, y=-50), *_text("C2", "右边另一张图", x=420, y=100))
    result, output, _messages = _run(tmp_path, *_crowded(), *below_and_right)
    assert [item["side"] for item in result.bilingual_outside] == ["left"]
    x, y, _raw = next(text for text in _mtexts(output) if "英文译文" in text[2])
    assert x < 0 and y == 200

    (tmp_path / "above").mkdir()
    result, output, _messages = _run(
        tmp_path / "above", *_crowded(), *below_and_right, *_text("C3", "左边另一张图", x=-60, y=100),
    )
    assert [item["side"] for item in result.bilingual_outside] == ["above"]
    x, y, _raw = next(text for text in _mtexts(output) if "英文译文" in text[2])
    assert x == 0 and y > 200


def test_outside_order_comes_from_the_setting(tmp_path):
    # 设置里把上边排第一：下边空着也先放上边。
    result, output, _messages = _run(tmp_path, *_crowded(), outside_order=outside_order("above,below"))

    assert [item["side"] for item in result.bilingual_outside] == ["above"]
    x, y, _raw = next(text for text in _mtexts(output) if "英文译文" in text[2])
    assert x == 0 and y > 200


def test_outside_order_setting_is_completed_and_cleaned():
    assert OUTSIDE_SIDES == ("below", "right", "left", "above")
    assert outside_order("") == OUTSIDE_SIDES
    assert outside_order(None) == OUTSIDE_SIDES
    assert outside_order("Above, left") == ("above", "left", "below", "right")
    # 认不出的丢掉，重复的只留第一次。
    assert outside_order("up,right,right,below") == ("right", "below", "left", "above")
    assert outside_order(["left", "above"]) == ("left", "above", "below", "right")


def test_english_is_left_out_and_reported_when_no_side_is_free(tmp_path):
    blockers = (
        *_text("C1", "右边另一张图", x=420, y=100),
        *_text("C2", "上边另一张图", x=20, y=250),
        *_text("C3", "下边另一张图", x=20, y=-50),
        *_text("C4", "左边另一张图", x=-60, y=100),
    )
    result, output, _messages = _run(tmp_path, *_crowded(), *blockers)

    assert not result.bilingual_outside
    assert len(result.bilingual_omitted) == 1
    assert not any("Design notes" in raw for _x, _y, raw in _mtexts(output))


def test_reference_names_the_first_words_and_the_last_item_number():
    source = "设   计   说   明\n一、工程概况\n   1.2 本工程为自造样图\n6.4.1 灭火器\n（3）末条说明"
    assert _reference(source) == "【对应中文：设计说明 ～ （3）】"
    assert _reference("废。报废原则详见规范第十条，应制作标识\n七、排水系统\n15、末条") == "【对应中文：废。报废原则详见规范第十… ～ 15】"
    assert _reference("没有条目号的一段话") == "【对应中文：没有条目号的一段话】"
    bilingual = OutsideLabels(reference_foreign="Chinese ref.")
    assert _reference("没有条目号的一段话", bilingual) == "【对应中文 Chinese ref.：没有条目号的一段话】"


def test_hatch_elevation_point_and_ellipse_axis_are_not_taken_as_drawn_points():
    records = _parse_dxf(_drawing(
        (0, "HATCH"), (5, "40"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbHatch"),
        (10, "0"), (20, "0"), (30, "0"), (2, "SOLID"), (70, "1"), (71, "0"), (91, "1"), (92, "2"),
        (72, "1"), (73, "1"), (93, "2"), (10, "500"), (20, "500"), (42, "0"), (10, "510"), (20, "510"), (42, "0"),
        (0, "ELLIPSE"), (5, "41"), (330, "1F"), (100, "AcDbEntity"), (8, "0"), (100, "AcDbEllipse"),
        (10, "1000"), (20, "1000"), (30, "0"), (11, "10"), (21, "0"), (31, "0"), (40, "0.5"),
    ))
    points = _entity_points(records)["0"]
    assert (0.0, 0.0) not in points and (10.0, 0.0) not in points
    assert (500.0, 500.0) in points
    assert (990.0, 990.0) in points and (1010.0, 1010.0) in points


def test_column_text_is_split_into_one_plain_text_per_column_when_parts_match():
    records = _parse_dxf(_drawing(*_column_mtext("30", ["第一栏的字", "第二栏的字"])))
    assert column_mtext_count(records) == 1
    handles = iter(["300", "301"])
    split, added = split_columns(
        records,
        {"30": [(LEFT, TOP, "第一栏的字"), (LEFT + WIDTH + GUTTER, TOP, "第二栏的字")]},
        _plain_text,
        new_handle=lambda: next(handles),
    )
    assert (split, added) == (1, 1)
    bodies = [body for body in _entities_from(records, "MTEXT")]
    assert len(bodies) == 2
    assert all(mtext_columns(body) is None for body in bodies)
    assert [(_field(body, 5), _field(body, 10), _field(body, 1)) for body in bodies] == [
        ("30", "10", "第一栏的字"), ("300", "100", "第二栏的字"),
    ]


def test_column_text_is_left_alone_when_parts_do_not_match():
    records = _parse_dxf(_drawing(*_column_mtext("30", ["第一栏的字", "第二栏的字"])))
    split, added = split_columns(
        records, {"30": [(LEFT, TOP, "别的字")]}, _plain_text, new_handle=lambda: "300",
    )
    assert (split, added) == (0, 0)
    assert column_mtext_count(records) == 1


def _entities_from(records, kind):
    out = []
    current = None
    for record in records:
        if record.code == 0:
            current = [] if record.value == kind else None
            if current is not None:
                out.append(current)
        elif current is not None:
            current.append(record)
    return out


def test_2007_column_parts_are_read_in_the_order_the_main_text_links_them(tmp_path):
    """2007 格式：第一栏是主段，扩展数据按顺序列着后面几栏（各是一段多行文字）的句柄。"""
    from core.formats.cad.cad_translation import read_column_parts
    from tests.test_cad_new_features import _dxf

    def mtext(handle, x, raw, xdata=()):
        return (
            (0, "MTEXT"), (5, handle), (100, "AcDbEntity"), (8, "0"), (100, "AcDbMText"),
            (10, str(x)), (20, "190"), (30, "0"), (40, "2.5"), (1, raw), *xdata,
        )

    path = tmp_path / "columns2007.dxf"
    path.write_text(_dxf(
        (0, "SECTION"), (2, "ENTITIES"),
        *mtext("30", 10, "第一栏的字", (
            (1001, "ACAD"), (1000, "ACAD_MTEXT_COLUMN_INFO_BEGIN"), (1070, "75"), (1070, "1"),
            (1000, "ACAD_MTEXT_COLUMN_INFO_END"),
            (1000, "ACAD_MTEXT_COLUMNS_BEGIN"), (1070, "47"), (1070, "3"), (1005, "3B"), (1005, "3A"),
            (1000, "ACAD_MTEXT_COLUMNS_END"),
        )),
        *mtext("3A", 190, "第三栏的字"),
        *mtext("3B", 100, "第二栏的字"),
        *mtext("40", 300, "不分栏的字"),
        (0, "ENDSEC"), (0, "EOF"),
    ), encoding="utf-8")

    assert read_column_parts(path) == {
        "30": [(10.0, 190.0, "第一栏的字"), (100.0, 190.0, "第二栏的字"), (190.0, 190.0, "第三栏的字")],
    }
