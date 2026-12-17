"""The translation quality bench (tests/quality_bench, design doc section 1).

The bench's numbers are only worth anything if the scoring is right, so the
rules are pinned here: how a checkpoint matches, when a term counts as
consistent, how a blind verdict survives the order swap, what counts as
better / worse against the fluctuation range, and that translations are read
back from the app's real bilingual output.  The last test drives the shipped
app end to end against the stand-in model.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.quality_bench import compare as cmp
from tests.quality_bench.extract import extract
from tests.quality_bench.judge import ATTEMPTS, judge_pairs
from tests.quality_bench.render import render
from tests.quality_bench.samples import all_docs
from tests.quality_bench.score import _term_state, items, score_checks, summarize
from tests.quality_bench.spec import (
    Doc,
    E,
    H,
    P,
    Sheet,
    T,
    check_passes,
    ck,
    contains,
    term,
)

# ── matching ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "alt", "expected"),
    [
        ("Their discharge pipes", "their", True),
        ("theirs", "their", False),  # whole word unless the alternative ends with *
        ("The curing period", "cur*", True),
        ("Obscure", "cur*", False),  # must start at a word start
        ("Il est MONTÉ à l’intérieur", "monte a l'interieur", True),  # case, accents, apostrophes
        ("La condition est on", "on", True),
        ("La condition", "on", False),
        ("混凝土 保护层厚度", "保护层", True),  # CJK: plain substring, spaces ignored
        ("joint de  dilatation", "joint* de dilatation", True),
    ],
)
def test_contains(text, alt, expected):
    assert contains(text, alt) is expected


def test_check_needs_every_group_and_no_forbidden_word():
    expect = E(("their", "each"), ("valve*",), no=("its",))
    assert check_passes(expect, "Check valves on their outlets")
    assert not check_passes(expect, "Check valves on its outlet and their pipes")  # forbidden word
    assert not check_passes(expect, "On their outlets")  # second group missing
    assert not check_passes(expect, "")  # an empty translation never passes


@pytest.mark.parametrize(
    ("sets", "state"),
    [
        ([{"a"}, {"a"}, {"a", "b"}], "consistent"),
        ([{"a"}, {"b"}], "inconsistent"),
        ([{"a"}, set(), {"b"}], "inconsistent"),  # two known renderings disagree: unknown does not rescue it
        ([{"a"}, set()], "unclear"),  # widen the variant list, do not guess
        ([{"a"}], None),  # one occurrence says nothing about consistency
    ],
)
def test_term_state(sets, state):
    assert _term_state(sets) == state


# ── samples ──────────────────────────────────────────────────────────────


def test_samples_are_valid_and_split_into_even_halves():
    docs = all_docs()
    everything = items(docs)
    for kind in ("checks", "terms", "blind"):
        halves = [e["half"] for e in everything[kind]]
        assert abs(halves.count("dev") - halves.count("holdout")) <= len({(e["doc"], e["target"]) for e in everything[kind]})
    directions = {e["direction"] for e in everything["checks"]}
    assert directions == {"zh-en", "zh-fr", "fr-zh", "en-zh"}  # design 1.1, plus English source (2026-12-03)
    groups = {e["group"] for e in everything["checks"]}
    assert groups == {"A", "B", "D", "D2", "L", "R"}


def test_two_checks_on_identical_source_text_are_refused():
    # The app translates identical text once (maple 12-02 #5), so such a pair
    # would be judged on one translation.
    doc = Doc(id="x", group="A", source="zh", targets=("en",), title="x", body=[
        P("正常", ck("x1", "A", "", en=E("normal"))),
        P("正常", ck("x2", "A", "", en=E("ok"))),
    ])
    with pytest.raises(ValueError, match="same source text"):
        doc.validate()


def test_a_check_may_ask_only_some_targets():
    doc = Doc(id="x", group="A", source="zh", targets=("en", "fr"), title="x", body=[
        P("它应安装在室内。", ck("x1", "A", "法文阴性", fr=E("elle"))),
    ])
    doc.validate()
    assert [e["target"] for e in items([doc])["checks"]] == ["fr"]


# ── reading the app's output back ────────────────────────────────────────


def _bilingual_docx(doc: Doc, path, translate):
    from docx import Document

    document = Document()
    for block in doc.body:
        if isinstance(block, (H, P)):
            document.add_paragraph(block.text)
            document.add_paragraph(translate(block.text))
        else:
            table = document.add_table(rows=len(block.rows), cols=len(block.rows[0]))
            for r, row in enumerate(block.rows):
                for c, text in enumerate(row):
                    cell = table.cell(r, c)
                    cell.text = text
                    cell.add_paragraph(translate(text))
    document.save(path)


def test_extract_reads_word_paragraphs_and_table_cells(tmp_path):
    doc = Doc(id="w", group="A", source="zh", targets=("en",), title="w", body=[
        H(1, "第一章"),
        P("本工程设置三台泵。"),
        T(rows=(("部位", "等级"), ("池壁", "同上"))),
        P("见上表。"),
    ])
    out = tmp_path / "out.docx"
    _bilingual_docx(doc, out, lambda s: f"EN<{s}>")
    found = extract(doc, out)
    assert found["p0"] == "EN<第一章>"
    assert found["p1"] == "EN<本工程设置三台泵。>"
    assert found["p2"] == "EN<见上表。>"
    assert found["t0r1c1"] == "EN<同上>"


def test_extract_reads_the_translated_sheet_by_its_new_name(tmp_path):
    from openpyxl import Workbook

    sheet = Sheet("清单")
    sheet.block("A1", ["名称", "状态"], [["水泵", "常开"]])
    doc = Doc(id="x", group="D", source="zh", targets=("en",), title="x", sheets=[sheet])
    workbook = Workbook()
    translated = workbook.active
    translated.title = "List"
    original = workbook.create_sheet("清单_原文")
    for ref, value in sheet.cells.items():
        translated[ref] = f"{value}\nEN {value}"
        original[ref] = value
    out = tmp_path / "out.xlsx"
    workbook.save(out)
    found = extract(doc, out, {"清单": "List"})
    assert found["s0!B2"] == "EN 常开"
    assert found["s0!A1"] == "EN 名称"


def test_render_writes_styles_the_table_logic_reads(tmp_path):
    from openpyxl import load_workbook

    docs = {d.id: d for d in all_docs()}
    path = render(docs["zh-d2"], tmp_path)
    ws = load_workbook(path)["配电与进度"]
    assert ws["A2"].font.bold and ws["A2"].fill.fgColor.rgb.endswith("D9E1F2")
    assert "A1:C1" in {str(r) for r in ws.merged_cells.ranges}  # the left table's title


# ── one run's numbers ────────────────────────────────────────────────────


def _two_check_doc():
    return Doc(id="d", group="A", source="zh", targets=("en",), title="d", body=[
        P("其出水管上均设止回阀。", ck("c1", "A", "", en=E("their", no=("its",)))),
        P("养护时间不少于 14 天。", ck("c2", "A", "", en=E("cur*"))),
    ], terms=[term("t1", "养护", en={"curing": ["cur*"], "maintenance": ["maintenance"]})])


def _run(units: dict, needs_review: int = 0) -> dict:
    doc = _two_check_doc()
    translations = {"d@en": units}
    from tests.quality_bench.score import score_terms

    return {
        "jobs": {"d@en": {"doc": "d", "direction": "zh-en", "ok": True, "needs_review": needs_review, "units": units}},
        "checks": score_checks([doc], translations),
        "terms": score_terms([doc], translations),
    }


def test_missing_unit_is_missing_not_wrong():
    run = _run({"p0": "Check valves on their outlets."})
    assert run["checks"]["c2@en"]["pass"] is None
    numbers = summarize(run)["zh-en"]
    assert (numbers["checks_passed"], numbers["checks_total"], numbers["missing"]) == (1, 1, 1)


# ── comparing runs ───────────────────────────────────────────────────────


def test_compare_counts_only_items_that_changed():
    old = _run({"p0": "on its outlet", "p1": "Curing: 14 days"}, needs_review=3)
    new = _run({"p0": "on their outlets", "p1": "Curing: 14 days"}, needs_review=1)
    result = cmp.compare(old, new)["zh-en"]
    assert result["checks"] == {"new": 1, "old": 0, "net": 1}
    assert result["needs_review"]["net"] == 2  # two fewer is better


def test_verdict_against_the_fluctuation_range():
    numbers = {m: {"new": 0, "old": 0, "net": 0} for m in cmp.METRICS}
    better = {**numbers, "checks": {"new": 5, "old": 1, "net": 4}}
    worse = {**numbers, "blind": {"new": 1, "old": 6, "net": -5}}
    inside = {**numbers, "checks": {"new": 3, "old": 1, "net": 2}}
    ranges = {"zh-en": {"checks": 2, "terms": 1, "blind": 3, "needs_review": 2}}
    assert cmp.verdict({"zh-en": better}, ranges)["zh-en"]["verdict"] == "better"
    assert cmp.verdict({"zh-en": better}, ranges)["zh-en"]["marginal"] is False  # 4 is twice the range
    assert cmp.verdict({"zh-en": {**numbers, "checks": {"new": 4, "old": 1, "net": 3}}}, ranges)["zh-en"]["marginal"]
    assert cmp.verdict({"zh-en": worse}, ranges)["zh-en"]["verdict"] == "worse"
    assert cmp.verdict({"zh-en": inside}, ranges)["zh-en"]["verdict"] == "unchanged"  # within the noise


def test_fluctuation_is_the_largest_disagreement_between_runs_of_one_version():
    a = _run({"p0": "their", "p1": "curing"})
    b = _run({"p0": "its", "p1": "curing"})
    c = _run({"p0": "its", "p1": "maintenance"})
    ranges = cmp.fluctuation([a, b, c])
    assert ranges["zh-en"]["checks"] == 2  # a vs c disagree on both checkpoints


# ── the blind judge ──────────────────────────────────────────────────────


def _pair(key, old, new):
    return {"key": key, "source": "原文", "context": "", "source_lang": "zh", "target": "en", "old": old, "new": new}


def _judge_always(position: str):
    def chat(system, user):
        import re

        ids = re.findall(r"【条目 (\d+)】", user)
        return json.dumps([{"id": i, "better": position, "reason": "r"} for i in ids])
    return chat


def test_a_judge_that_always_picks_one_position_gives_only_ties():
    result = judge_pairs([_pair("k1", "A", "B"), _pair("k2", "C", "D")], _judge_always("1"))
    assert {v["winner"] for v in result.values()} == {"tie"}


def test_a_judge_that_prefers_the_same_text_in_both_orders_gives_a_win():
    def chat(system, user):
        # prefers whichever position holds "NEW"
        import re

        blocks = re.split(r"【条目 ", user)[1:]
        out = []
        for block in blocks:
            i = block.split("】", 1)[0]
            first = block.split("译文1：", 1)[1].split("\n", 1)[0]
            out.append({"id": i, "better": "1" if first == "NEW" else "2", "reason": ""})
        return json.dumps(out)

    result = judge_pairs([_pair("k", "OLD", "NEW")], chat)
    assert result["k"]["winner"] == "new"


def test_identical_translations_are_ties_without_a_call_and_failures_are_errors():
    calls = []

    def broken(system, user):
        calls.append(user)
        raise RuntimeError("relay down")

    result = judge_pairs([_pair("same", "x", " X "), _pair("diff", "a", "b")], broken)
    assert result["same"]["winner"] == "tie"
    assert result["diff"]["winner"] == "error"
    assert len(calls) == 2 * ATTEMPTS  # only the differing pair: each order retried, then given up


def test_items_a_batch_answer_left_out_are_asked_one_by_one():
    def lazy(system, user):
        import re

        ids = re.findall(r"【条目 (\d+)】", user)
        if len(ids) > 1:  # answers only the first item of a batch
            return json.dumps([{"id": ids[0], "better": "平", "reason": ""}])
        return json.dumps([{"id": ids[0], "better": "平", "reason": ""}])

    result = judge_pairs([_pair("k1", "a", "b"), _pair("k2", "c", "d")], lazy)
    assert result["k2"]["winner"] == "tie"  # not "error"


def test_judge_cache_skips_pairs_already_judged():
    cache: dict = {}
    judge_pairs([_pair("k", "A", "B")], _judge_always("平"), cache=cache)

    def must_not_call(system, user):
        raise AssertionError("asked again")

    assert judge_pairs([_pair("k", "A", "B")], must_not_call, cache=cache)["k"]["winner"] == "tie"


# ── end to end through the shipped app (stand-in model) ──────────────────


def test_bench_runs_through_the_app_and_reads_every_checked_unit(tmp_path):
    from tests.quality_bench.fake_model import FakeModelServer
    from tests.quality_bench.runner import run_bench

    docs = [d for d in all_docs() if d.id in ("zh-a1", "fr-d2")]
    with FakeModelServer() as server:
        run = run_bench(docs, label="t", model="fake-model", cleaner="", base_url=server.base_url,
                        api_key="sk-fake", workers=3, fake=True, log=lambda *_: None)
        assert server.calls > 0
    assert not run["void"]
    assert all(job["ok"] for job in run["jobs"].values()), run["jobs"]
    assert set(run["jobs"]) == {"zh-a1@en", "zh-a1@fr", "fr-d2@zh"}
    assert all(entry["pass"] is not None for entry in run["checks"].values())


# ── PowerPoint / text / CAD samples (formats.py) ─────────────────────────


def test_format_samples_read_back_their_own_text_by_position(tmp_path):
    """Rendered then read back without translating, every unit is its own source."""
    from tests.quality_bench.samples import format_docs

    docs = format_docs()
    assert {d.fmt for d in docs} == {"pptx", "txt", "dxf", "pdf"}
    for doc in docs:
        path = render(doc, tmp_path)
        assert path.suffix == f".{doc.fmt}"
        got = extract(doc, path)
        for unit in doc.units():
            assert " ".join(str(got[unit.id] or "").split()) == " ".join(unit.text.split()), (doc.id, unit.id)


def test_format_samples_keep_the_ids_checks_and_terms_of_their_source():
    from tests.quality_bench.samples import format_docs

    by_id = {d.id: d for d in all_docs()}
    for doc in format_docs():
        if doc.id == "fr-c-pptx":
            assert [t.id for t in doc.terms] == [t.id for t in by_id["fr-c1"].terms + by_id["fr-c2"].terms]
            continue
        base = by_id[doc.id.rsplit("-", 1)[0]]
        assert [(u.id, u.text, u.check) for u in doc.units()] == [(u.id, u.text, u.check) for u in base.units()]


def test_txt_with_a_broken_paragraph_layout_is_missing_not_misaligned(tmp_path):
    from tests.quality_bench.samples import format_docs

    doc = next(d for d in format_docs() if d.fmt == "txt")
    out = tmp_path / "out.txt"
    out.write_text("only\n\ntwo paragraphs\n", encoding="utf-8")
    assert set(extract(doc, out).values()) == {None}


def test_format_samples_run_through_the_app_translation_only(tmp_path):
    from tests.quality_bench.fake_model import FakeModelServer
    from tests.quality_bench.runner import run_bench
    from tests.quality_bench.samples import format_docs

    docs = [d for d in format_docs() if d.id in ("fr-a1-pptx", "fr-a2-txt", "fr-d1-dxf")]
    with FakeModelServer() as server:
        run = run_bench(docs, label="t", model="fake-model", cleaner="", base_url=server.base_url,
                        api_key="sk-fake", workers=3, fake=True, log=lambda *_: None)
    assert all(job["ok"] for job in run["jobs"].values()), run["jobs"]
    for job in run["jobs"].values():
        units = job["units"]
        assert units and all(v is not None for v in units.values())
        # Translation-only output: the stand-in model's Chinese, not the French source.
        assert sum(1 for v in units.values() if any("一" <= ch <= "鿿" for ch in v)) > len(units) // 2


def test_judge_parse_accepts_labelled_ids():
    """gpt-6.2-sol answered with "条目 1" instead of "1": that must still count."""
    from tests.quality_bench.judge import _parse

    raw = '[{"id":"条目 1","better":"1","reason":"a"},{"id":"2","better":"译文2","reason":"b"},{"id":"条目 3","better":"平","reason":"c"}]'
    got = _parse(raw, ["1", "2", "3"])
    assert {k: v[0] for k, v in got.items()} == {"1": "1", "2": "2", "3": "平"}


def test_verdict_uses_minimum_range():
    """A measured range of 0 must not turn one flipped item into a verdict."""
    from tests.quality_bench.compare import METRICS, MIN_RANGE, verdict

    def numbers(**net):
        return {m: {"new": 0, "old": 0, "net": net.get(m, 0)} for m in METRICS}

    zero = {"zh-en": {m: 0 for m in METRICS}}
    assert verdict({"zh-en": numbers(checks=-1)}, zero)["zh-en"]["verdict"] == "unchanged"
    assert verdict({"zh-en": numbers(checks=MIN_RANGE)}, zero)["zh-en"]["verdict"] == "unchanged"
    assert verdict({"zh-en": numbers(checks=MIN_RANGE + 1)}, zero)["zh-en"]["verdict"] == "better"
    assert verdict({"zh-en": numbers(terms=-(MIN_RANGE + 1))}, zero)["zh-en"]["verdict"] == "worse"


def test_a_sample_and_its_other_file_type_are_scored_separately():
    """zh-d1 and zh-d1-dxf share check ids; one must not overwrite the other."""
    from tests.quality_bench.samples import format_docs

    base = next(d for d in all_docs() if d.id == "zh-d1")
    other = next(d for d in format_docs() if d.id == "zh-d1-dxf")
    keys = [e["key"] for e in items([base, other])["checks"]]
    assert len(keys) == len(set(keys)) == 2 * len(items([base])["checks"])


# ── 尺子加固 2026-12-03 ──────────────────────────────────────────────────


def test_a_broken_line_check_is_scored_on_both_lines_joined():
    doc = Doc(id="w", group="R", source="zh", targets=("en",), title="w", body=[
        P("池壁与底板之间设钢板止"),
        P("水带，池顶覆土 0.8 m。", ck("w1", "R", "", span=1, en=E("waterstop*", no=("belt",)))),
    ])
    doc.validate()
    assert items([doc])["checks"][0]["span"] == ["p0"]
    good = score_checks([doc], {"w@en": {"p0": "A steel waterstop is placed", "p1": "and the roof has 0.8 m of soil."}})
    bad = score_checks([doc], {"w@en": {"p0": "A steel water-stopping", "p1": "belt; 0.8 m of soil."}})
    missing = score_checks([doc], {"w@en": {"p1": "waterstop"}})
    assert (good["w1@en"]["pass"], bad["w1@en"]["pass"], missing["w1@en"]["pass"]) == (True, False, None)


def test_new_samples_are_appended_and_cover_english_source():
    docs = all_docs()
    from tests.quality_bench.samples import NEW_DOCS

    new = [d.id for d in NEW_DOCS()]
    assert [d.id for d in docs[-len(new):]] == new  # old samples keep their order and halves
    assert {"en-zh"} <= {e["direction"] for e in items(docs)["checks"]}
    assert len(next(d for d in docs if d.id == "zh-l1").units()) > 100


def test_ranges_are_measured_on_the_samples_both_runs_have():
    a = _run({"p0": "their", "p1": "curing"})
    b = _run({"p0": "its", "p1": "maintenance"})
    assert cmp.restrict(a, {"d@en"})["checks"].keys() == a["checks"].keys()
    assert cmp.restrict(b, {"other@en"})["checks"] == {}
    assert cmp.fluctuation([cmp.restrict(a, set()), cmp.restrict(b, set())]) == {}
    verdicts = {"d/p0@en": {"winner": "new"}, "x/p0@en": {"winner": "old"}}
    assert cmp.restrict_judgments(verdicts, {"d@en"}) == {"d/p0@en": {"winner": "new"}}


def test_compare_defaults_to_the_pinned_ranges_not_the_newest_file():
    from tests.quality_bench.__main__ import DEFAULT_RANGES

    assert DEFAULT_RANGES[-1] == "v10.5.5"


def test_loading_a_run_keeps_the_scores_of_ppt_text_and_cad_samples():
    from tests.quality_bench.runner import rescore
    from tests.quality_bench.samples import format_docs

    doc = next(d for d in format_docs() if d.fmt == "dxf")
    run = {"jobs": {f"{doc.id}@{t}": {"ok": True, "units": {}} for t in doc.targets}}
    assert any(v["doc"] == doc.id for v in rescore(run)["checks"].values())


def test_review_of_reads_cad_issues():
    """CAD 的需复核在 issues 里；以前读成 0（51-on：一批失败、10 格原文留在图纸里）。"""
    from tests.quality_bench.runner import review_of

    cad = {
        "file_results": [{"name": "a.dxf", "status": "needs_review"}],
        "issues": [
            {"file": "a.dxf", "severity": "needs_review", "reason": "未获得译文", "problem": "未获得译文，图纸中保留原文"},
            {"file": "a.dxf", "severity": "needs_review", "reason": "未获得译文", "problem": "未获得译文，图纸中保留原文"},
            {"file": "a.dxf", "severity": "needs_review", "reason": "layout_overflow", "count": 3, "problem": "x"},
            {"file": "a.dxf", "severity": "info", "problem": "y"},
        ],
    }
    count, items = review_of(cad)
    assert count == 5
    assert items[0] == {"location": "a.dxf", "snippet": None, "problem": "未获得译文，图纸中保留原文"}
    word = {"review": {"total_count": 2, "items": [{"location": "p1", "snippet": "s", "problem": "q"}]}}
    assert review_of(word) == (2, [{"location": "p1", "snippet": "s", "problem": "q"}])
    assert review_of({}) == (0, [])


def test_pdf_samples_are_large_drawings_left_out_of_formats():
    """PDF 原位替换的样本（5.4）：每页大到放不进 Word，按页自动选择时走原位替换；不在 formats 组里。"""
    import fitz

    from core.formats.pdf.pdf_routes import KIND_DRAWING, classify_document, exceeds_word_page
    from tests.quality_bench.__main__ import _select

    assert not any(d.fmt == "pdf" for d in _select(["formats"]))
    picked = _select(["pdf"])
    assert {d.fmt for d in picked} == {"pdf"} and len(picked) == 2
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = render(picked[0], Path(tmp))
        kinds = classify_document(path, is_oversized=exceeds_word_page)
        assert all(page.kind == KIND_DRAWING and page.oversized for page in kinds.pages)
        with fitz.open(path) as pdf:
            assert pdf.page_count == len(picked[0].sheets)
