"""扩展格式、CAD、Excel 补齐的质量工序（docs/UNIFIED_CORE_STEP_INVENTORY_2026-12-02.md）。

每道工序有自己的内部开关（core/internal_switches.py）。这里每条测试先把开关打开，钉住新行为；
关着时的行为由原有测试钉住（默认值打开前，原有测试都在关着的状态下跑）。

- R1.1 扩展格式不送单独成段的型号代码、标准号、网址路径（PPT 的「Q&A」「KPI」照送）；
- R9.1 / R9.2 扩展格式、CAD 把整句最终译文存进记忆库，第二次直接复用；需复核的不存；
- R3.2 扩展格式、CAD 复查时带前后几条原文；
- R7.1 扩展格式「自动识别场景」时接上统一译法；
- R6.2 扩展格式、CAD 带着残留片段请模型补译，补不好的标需复核；
- R5.12 CAD 核对证件号、日期、人名；
- R5.15 Excel、扩展格式写完后读一遍成品，拿到了译文却仍是原文的列进需复核。
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core import tm_manager
from core.aligned_quality_steps import ServiceQualitySteps, repair_residuals, store_final_sentences
from core.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.format_adapter import InProcessAdapterHost
from core.internal_switches import (
    ALIGN_CAD_KEY_INFO,
    ALIGN_DOCUMENT_TERMS,
    ALIGN_POST_WRITE_CHECK,
    ALIGN_RESIDUAL_REPAIR,
    ALIGN_REVIEW_CONTEXT,
    ALIGN_SKIP_LITERALS,
    ALIGN_STORE_SENTENCES,
    SKIP_TARGET_LANGUAGE,
    env_name,
    is_enabled,
)
from core.post_write_check import PROBLEM_UNIT, excel_cells_still_source, missing_translations, source_pieces
from core.task_runner_messages import DoneMsg
from core.translation_filter import is_standalone_literal
from api.surfaces.adapter import AdapterSurface
from tests import test_adapter_runner as adapter_tests
from tests.test_adapter_runner import FakeEngine


def switches(*names: str, on: bool = True):
    return patch.dict(os.environ, {env_name(name): "1" if on else "0" for name in names})


ALL = (
    ALIGN_STORE_SENTENCES,
    ALIGN_REVIEW_CONTEXT,
    ALIGN_CAD_KEY_INFO,
    ALIGN_DOCUMENT_TERMS,
    ALIGN_RESIDUAL_REPAIR,
    ALIGN_SKIP_LITERALS,
    ALIGN_POST_WRITE_CHECK,
)


def test_switches_can_be_flipped_from_the_environment() -> None:
    for name in ALL:
        with switches(name, on=True):
            assert is_enabled(name)
        with switches(name, on=False):
            assert not is_enabled(name)


# ── R1.1 ────────────────────────────────────────────────────────────────


def test_standalone_literals_are_codes_only() -> None:
    for text in ("GB/T 700-2006", "ISO 9001:2015", "A3B12", "IP67", "DN100", "v2.1", "https://x.com/a", "a@b.com", "report.pdf"):
        assert is_standalone_literal(text, "fr", "en"), text
        assert is_standalone_literal(text, "zh", "en"), text
    # 幻灯片上单独一页的标题要译（法文 Q3 → T3），比 Excel 的跳过规则收得紧。
    for text in ("Q&A", "KPI", "Q3 2024", "Q1", "3D", "COVID-19", "Hello", "Room 101", "pi", "Yes.", "TBD"):
        assert not is_standalone_literal(text, "fr", "en"), text


# ── 扩展格式（回声适配器） ─────────────────────────────────────────────────


class _DroppingHost(InProcessAdapterHost):
    """写回时把某一行的译文换回原文，模拟适配器写丢了一处。"""

    drop = "World"

    def write(self, path, units, mode, out_path, options):  # type: ignore[override]
        units = [replace(unit, translation=unit.text) if unit.text == self.drop else unit for unit in units]
        return super().write(path, units, mode, out_path, options)


class _AdapterHarness(adapter_tests.AdapterRunnerTests):
    """AdapterRunnerTests 的搭架子部分；它自己的测试不在这里再跑一遍。"""


for _name in dir(adapter_tests.AdapterRunnerTests):
    if _name.startswith("test_"):
        setattr(_AdapterHarness, _name, None)


class ExtensionStepTests(_AdapterHarness):
    def _done(self, messages: list[Any]) -> DoneMsg:
        done = self._end(messages)
        assert isinstance(done, DoneMsg), done
        return done

    # 同一文件跑两遍：第二遍不能命中第一遍存进记忆库的整句（R9.1）。
    # 只看原样保留的代号；「Q&A」像目标语言，跳过已是目标语言的内容（R1.2）开着会把它也留下。
    @switches(ALIGN_STORE_SENTENCES, on=False)
    @switches(SKIP_TARGET_LANGUAGE, on=False)
    def test_literals_are_kept_without_a_request(self) -> None:
        path = self._file("a.txt", "GB/T 700-2006\nA3B12\nQ&A\nHello world\n")
        engine = FakeEngine()
        with switches(ALIGN_SKIP_LITERALS):
            _runner, messages = self._run(engine, [path])
        done = self._done(messages)
        assert engine.sent == ["Q&A", "Hello world"]
        out = Path(done.file_results[0]["output_path"]).read_text(encoding="utf-8")
        assert out == "GB/T 700-2006\nA3B12\n[fr] Q&A\n[fr] Hello world\n"
        assert done.review == {"total_count": 0}
        # 关着时照旧都送。
        engine = FakeEngine()
        with switches(ALIGN_SKIP_LITERALS, on=False):
            self._run(engine, [path])
        assert engine.sent == ["GB/T 700-2006", "A3B12", "Q&A", "Hello world"]

    def test_final_sentences_go_into_the_memory_and_are_reused(self) -> None:
        path = self._file("a.txt", "Hello world\nKeep me\n")
        with switches(ALIGN_STORE_SENTENCES):
            # 「Keep me」模型原样还回：没拿到译文，不能进记忆库。
            self._run(FakeEngine(echo={"Keep me"}), [path])
            assert tm_manager.lookup_batch(["Hello world", "Keep me"], "en-fr") == {
                "Hello world": "[fr] Hello world",
                "Keep me": None,
            }
            engine = FakeEngine()
            _runner, messages = self._run(engine, [path])
        done = self._done(messages)
        assert engine.sent == ["Keep me"]
        assert done.tm_hit_count == 1

    def test_sentences_are_not_stored_when_the_switch_is_off(self) -> None:
        path = self._file("a.txt", "Hello world\n")
        with switches(ALIGN_STORE_SENTENCES, on=False):
            self._run(FakeEngine(), [path])
        assert tm_manager.lookup_batch(["Hello world"], "en-fr") == {"Hello world": None}

    def test_review_sees_the_neighbouring_lines(self) -> None:
        path = self._file("a.txt", "Before line\nHello world\nAfter line\n")
        seen: list[Any] = []

        def review(engine, items, **kwargs):
            seen.extend(items)
            return {}

        with switches(ALIGN_REVIEW_CONTEXT), patch("core.translation_review.review_translations", review):
            self._run(FakeEngine(echo={"Hello world"}), [path])
        [item] = seen
        assert item.source == "Hello world"
        assert item.context == "前面：Before line；后面：After line"
        seen.clear()
        with switches(ALIGN_REVIEW_CONTEXT, on=False), patch("core.translation_review.review_translations", review):
            self._run(FakeEngine(echo={"Hello world"}), [path])
        assert [item.context for item in seen] == [""]

    def test_document_terms_are_picked_in_smart_mode(self) -> None:
        path = self._file("a.txt", "Hello world\n")
        picker = object()
        settings = self._settings()
        settings.extensions["echo"].smart_context = True
        with switches(ALIGN_DOCUMENT_TERMS), patch("core.adapter_runner.make_term_picker", return_value=picker) as made:
            runner, _messages = self._run(FakeEngine(), [path], settings=settings)
        assert made.call_count == 1
        assert runner._term_memory._term_picker is picker
        # 不是「自动识别场景」时不定统一译法（与 Excel、Word、CAD 相同）。
        with switches(ALIGN_DOCUMENT_TERMS), patch("core.adapter_runner.make_term_picker", return_value=picker) as made:
            runner, _messages = self._run(FakeEngine(), [path])
        assert made.call_count == 0
        assert runner._term_memory._term_picker is None

    # 同一文件跑两遍：第二遍不能命中第一遍存进记忆库的整句（R9.1）。
    @switches(ALIGN_STORE_SENTENCES, on=False)
    def test_residuals_are_repaired_by_the_model(self) -> None:
        path = self._file("a.txt", "安装设备说明\n")

        class Engine(FakeEngine):
            def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
                self.calls.append(list(texts))
                return {text: "Instructions d'installation de 设备" for text in texts}

            def chat(self, system, user):
                self.chats.append(system)
                return json.dumps({"repaired": "Instructions d'installation de l'équipement"})

        settings = self._settings()
        engine = Engine()
        # 规则没过的译文先交给模型复查：这里让复查直接采用，只看补译。
        with switches(ALIGN_RESIDUAL_REPAIR), patch("core.translation_review.review_translations", lambda *a, **k: {}):
            _runner, messages = self._run(engine, [path], settings=settings, source_lang="zh")
        done = self._done(messages)
        out = Path(done.file_results[0]["output_path"]).read_text(encoding="utf-8")
        assert out == "Instructions d'installation de l'équipement\n"
        assert done.review == {"total_count": 0}
        assert done.api_call_count == 2  # 一次翻译，一次补译
        # 关着时照旧：保留带残留的译文、计入需复核。
        with switches(ALIGN_RESIDUAL_REPAIR, on=False), patch("core.translation_review.review_translations", lambda *a, **k: {}):
            _runner, messages = self._run(Engine(), [path], settings=settings, source_lang="zh")
        done = self._done(messages)
        assert done.review["total_count"] == 1

    def test_a_translation_lost_on_write_is_listed(self) -> None:
        self.host = _DroppingHost(self.host.directory, self.manifest)
        self.surface = AdapterSurface(self.manifest, self.host)
        path = self._file("a.txt", "Hello\nWorld\n")
        with switches(ALIGN_POST_WRITE_CHECK):
            _runner, messages = self._run(FakeEngine(), [path])
        done = self._done(messages)
        assert done.review["total_count"] == 1
        [item] = done.review["items"]
        assert item["excerpt"] == "World"
        assert item["issue"].startswith(PROBLEM_UNIT)
        assert done.file_results[0]["status"] == "needs_review"
        with switches(ALIGN_POST_WRITE_CHECK, on=False):
            _runner, messages = self._run(FakeEngine(), [path])
        assert self._done(messages).review == {"total_count": 0}

    def test_a_clean_file_passes_the_check_in_both_modes(self) -> None:
        path = self._file("a.txt", "#! locked\nHello\n\nWorld {{name}}\n")
        for bilingual in (False, True):
            with switches(ALIGN_POST_WRITE_CHECK):
                _runner, messages = self._run(FakeEngine(), [path], options={"bilingual": bilingual})
            assert self._done(messages).review == {"total_count": 0}


# ── 共用的两道 ─────────────────────────────────────────────────────────────


class _ChatEngine:
    engine_name = "openai/fake"

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    def chat(self, system: str, user: str) -> str:
        self.calls += 1
        return self.reply


def test_repair_keeps_the_old_translation_when_the_fix_is_not_clean() -> None:
    pairs = [("安装设备说明", "Instructions d'installation de 设备")]
    good = repair_residuals(
        pairs, target_lang="fr", engine=_ChatEngine(json.dumps({"repaired": "Instructions d'installation de l'équipement"}))
    )
    assert good.fixes == {"安装设备说明": "Instructions d'installation de l'équipement"}
    assert good.remaining == {}
    assert good.requests == 1
    bad = repair_residuals(pairs, target_lang="fr", engine=_ChatEngine(json.dumps({"repaired": "还是中文"})))
    assert bad.fixes == {}
    assert list(bad.remaining) == ["安装设备说明"]
    # 不能对话的引擎：不发请求，照旧标需复核。
    none = repair_residuals(pairs, target_lang="fr", engine=None)
    assert none.requests == 0 and list(none.remaining) == ["安装设备说明"]


class StoreTests(_AdapterHarness):
    def test_store_filters_residuals_and_unknown_pairs(self) -> None:
        written, error = store_final_sentences(
            {"开关": "Interrupteur", "设备说明": "Notice de 设备", "Hello": "Hello"},
            pair_for_text=lambda text: "zh-fr" if text != "Hello" else None,
            target_lang="fr",
            max_len=200,
        )
        assert (written, error) == (1, None)
        assert tm_manager.lookup_batch(["开关", "设备说明"], "zh-fr") == {"开关": "Interrupteur", "设备说明": None}

    def test_store_never_raises(self) -> None:
        with patch("core.tm_manager.insert_batch", side_effect=RuntimeError("locked")):
            written, error = store_final_sentences(
                {"开关": "Interrupteur"}, pair_for_text=lambda _t: "zh-fr", target_lang="fr", max_len=200
            )
        assert written == 0 and error and "记忆库写入失败" in error


# ── CAD ──────────────────────────────────────────────────────────────────


def _dxf(*texts: str) -> str:
    return "".join(f"0\nTEXT\n1\n{text}\n" for text in texts)


class _Steps(ServiceQualitySteps):
    """CAD 用的质量工序，引擎换成假的；存记忆库直接记下来。"""

    def __init__(self, reply: str = "") -> None:
        self.engine = _ChatEngine(reply)
        self.stored: dict[str, str] = {}
        service = type("Service", (), {"engine": lambda _self: self.engine, "rate": None, "settings": None})()
        super().__init__(service)

    def store_sentences(self, pairs, **kwargs):  # type: ignore[override]
        self.stored.update(pairs)
        return len(pairs)


class _TermMemory:
    smart_mode = False

    def __init__(self) -> None:
        self.session = type(
            "Session",
            (),
            {
                "hits": {},
                "not_applied_texts": lambda _self: set(),
                "not_applied_detail": lambda _self, _t: "",
                "check_key_info": lambda _self, final, **_k: {},
                "key_info_detail": lambda _self, _t: "",
            },
        )()

    def open(self, texts, **kwargs):
        return self.session

    def close(self, *args, **kwargs):
        return None

    def pair_for(self, _session):
        return lambda _text: "fr-zh"


def test_cad_key_info_mismatch_is_flagged(tmp_path) -> None:
    source = tmp_path / "a.dxf"
    source.write_text(_dxf("passeport n° ED2914389"), encoding="utf-8")
    options = CadPipelineOptions(source_lang="fr", target_lang="zh")
    with switches(ALIGN_CAD_KEY_INFO):
        result = CadTranslationPipeline(
            converter=None, translator=lambda texts, glossary: {"passeport n° ED2914389": "护照编号 EB2914389"}
        ).translate_file(source, tmp_path / "a_zh.dxf", options=options)
    [entry] = result.quality_review
    assert entry["kind"] == "key_info"
    assert "ED2914389" in entry["reason"]
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    assert [unit["status"] for unit in manifest["units"]] == ["review"]
    with switches(ALIGN_CAD_KEY_INFO, on=False):
        result = CadTranslationPipeline(
            converter=None, translator=lambda texts, glossary: {"passeport n° ED2914389": "护照编号 EB2914389"}
        ).translate_file(source, tmp_path / "b_zh.dxf", options=options)
    assert result.quality_review == []


def test_cad_residuals_are_repaired_and_sentences_stored(tmp_path) -> None:
    source = tmp_path / "a.dxf"
    source.write_text(_dxf("安装设备说明", "配电箱"), encoding="utf-8")
    options = CadPipelineOptions(source_lang="zh", target_lang="fr")
    steps = _Steps(json.dumps({"repaired": "Instructions d'installation de l'équipement"}))

    def translate(texts, glossary):
        return {"安装设备说明": "Instructions d'installation de 设备", "配电箱": "Coffret électrique"}

    with switches(ALIGN_RESIDUAL_REPAIR, ALIGN_STORE_SENTENCES):
        result = CadTranslationPipeline(
            converter=None, translator=translate, term_memory=_TermMemory(), quality_steps=steps
        ).translate_file(source, tmp_path / "a_fr.dxf", options=options)
    assert result.quality_review == []
    assert steps.stored == {
        "安装设备说明": "Instructions d'installation de l'équipement",
        "配电箱": "Coffret électrique",
    }
    units = json.loads(result.manifest.read_text(encoding="utf-8"))["units"]
    assert {unit["source"]: unit["translation"] for unit in units}["安装设备说明"].endswith("l'équipement")

    # 补不好：保留译文、标需复核、不存记忆库。
    steps = _Steps(json.dumps({"repaired": "还是中文"}))
    with switches(ALIGN_RESIDUAL_REPAIR, ALIGN_STORE_SENTENCES):
        result = CadTranslationPipeline(
            converter=None, translator=translate, term_memory=_TermMemory(), quality_steps=steps
        ).translate_file(source, tmp_path / "b_fr.dxf", options=options)
    [entry] = result.quality_review
    assert entry["kind"] == "residual" and "«设备»" in entry["reason"]
    assert steps.stored == {"配电箱": "Coffret électrique"}
    assert result.stats.residual_foreign_text_count == 0  # 已逐条列出，不再另算一遍


def test_cad_review_gets_the_drawing_neighbours(tmp_path) -> None:
    source = tmp_path / "a.dxf"
    source.write_text(_dxf("Door", "Window", "Wall"), encoding="utf-8")
    seen: dict[str, Any] = {}

    def translate(texts, glossary, review_contexts=None):
        seen.update(review_contexts or {})
        return {text: f"[zh]{text}" for text in texts}

    with switches(ALIGN_REVIEW_CONTEXT):
        CadTranslationPipeline(converter=None, translator=translate).translate_file(
            source, tmp_path / "a_zh.dxf", options=CadPipelineOptions(source_lang="en", target_lang="zh")
        )
    assert seen["Window"] == "前面：Door；后面：Wall"


# ── R5.15 Excel ──────────────────────────────────────────────────────────


def test_excel_cells_still_holding_a_translated_source(tmp_path) -> None:
    from openpyxl import Workbook

    path = tmp_path / "out.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "开关\nInterrupteur"  # 双语，写好了
    ws["A2"] = "配电箱"  # 拿到了译文却还是原文
    ws["A3"] = "=A2"  # 公式不看
    ws["A4"] = "GB/T 700-2006"  # 没拿到译文的不管
    original = wb.create_sheet("Sheet1_原文")
    original["A1"] = "配电箱"  # 原文副本不看
    wb.save(path)
    found = excel_cells_still_source(
        path, {"开关": "Interrupteur", "配电箱": "Coffret électrique"}, original_sheet_names=["Sheet1"]
    )
    assert [(item.sheet, item.cell, item.text) for item in found] == [("Sheet1", "A2", "配电箱")]


def test_missing_translations_ignores_wrapping_and_case() -> None:
    assert missing_translations(["Bonjour le\nmonde", "SALUT"], [("a", "Bonjour le monde"), ("b", "salut"), ("c", "Adieu")]) == ["c"]
    assert missing_translations(["你好\n世界"], [("a", "你好世界")]) == []


def test_missing_translations_does_not_depend_on_order() -> None:
    """成品顺序和译文顺序对不上、译文重复、互相包含时，结果仍和逐条在全文里找一样。"""
    output = ["Gamma", "alpha beta", "Delta", "beta"]
    written = [("d", "delta"), ("a", "Alpha"), ("x", "absent"), ("b", "beta"), ("b2", "BETA"), ("g", "gamma"), ("e", "")]
    assert missing_translations(output, written) == ["x"]
    assert missing_translations(output, list(reversed(written))) == ["x"]


def test_missing_translations_finds_a_sentence_split_over_bilingual_places() -> None:
    """一句话分两处写回（字幕跨两条）：双语成品是「原文 1 译文前半」「原文 2 译文后半」，不算丢。"""
    marked = "<g1>The site manager checks the delivery notes</g1> <g2><i>before the concrete is poured.</i></g2>"
    pieces = {"c1-2": source_pieces(marked)}
    assert pieces["c1-2"] == ["The site manager checks the delivery notes", "<i>before the concrete is poured.</i>"]
    written = [("c1-2", "Le chef de chantier vérifie les bons de livraison avant le coulage du béton."), ("c3", "Merci.")]
    bilingual = [
        (
            "The site manager checks the delivery notes\nLe chef de chantier vérifie\nles bons de livraison "
            "<i>before the concrete is poured.</i>\n<i>avant le coulage du béton."
        ),
        "Thank you.\nMerci.",
    ]
    assert missing_translations(bilingual, written, pieces=pieces) == []
    # 不给各处原文时照旧按整句找（其他格式不受影响）。
    assert missing_translations(bilingual, written) == ["c1-2"]
    # 仅译文时两条的译文相连，成品重新取出时分在两段里也不算丢。
    split = ["Le chef de chantier vérifie les bons de livraison", "avant le coulage du béton.", "Merci."]
    assert missing_translations(split, written, pieces=pieces) == []


def test_missing_translations_still_reports_a_split_sentence_left_out() -> None:
    """按处核对不放过真没写进去的：整句没写、只写了一半、写到了别处，都照样报。"""
    pieces = {"c1-2": ["The site manager checks", "the delivery notes."]}
    written = [("c1-2", "Le chef de chantier vérifie les bons de livraison.")]
    # 整句没写：成品里只有原文。
    assert missing_translations(["The site manager checks the delivery notes."], written, pieces=pieces) == ["c1-2"]
    # 第二条的译文丢了。
    half = ["The site manager checks Le chef de chantier vérifie the delivery notes.", "Next"]
    assert missing_translations(half, written, pieces=pieces) == ["c1-2"]
    # 两半都在，但后一半不在第二条原文后面（夹了别的话）。
    apart = [
        (
            "The site manager checks Le chef de chantier vérifie the delivery notes. Something else "
            "entirely, which is long enough to be more than the room left for formatting codes "
            "between a source line and its translation. les bons de livraison."
        )
    ]
    assert missing_translations(apart, written, pieces=pieces) == ["c1-2"]
    # 顺序反了。
    swapped = ["The site manager checks les bons de livraison. the delivery notes. Le chef de chantier vérifie"]
    assert missing_translations(swapped, written, pieces=pieces) == ["c1-2"]


def test_missing_translations_reports_a_share_found_only_in_the_next_cue() -> None:
    """后一半漏写时，下一条里恰好有一样的字也不算找到：原文与译文之间只许隔格式代码，不许隔别的话。

    以前允许隔任意 64 个字，800 条里约有 1 例把下一条的「oui」当成了这一处的译文。
    """
    pieces = {"c1-2": ["The manager checks", "the notes before pouring"]}
    written = [("c1-2", "Le chef vérifie les bons oui")]
    leaked = [
        "The manager checks\nLe chef vérifie les bons",
        "the notes before pouring",
        "Thank you\nMerci oui",
    ]
    assert missing_translations(leaked, written, pieces=pieces) == ["c1-2"]
    # 中间只有格式代码（SRT 标签、ASS 代码和换行）时照旧算找到。
    for codes in ("</i>", "<i>", "{\\i1}", "\\N", "</font><font color=\"#ffffff\">"):
        ok = ["The manager checks Le chef vérifie les bons", f"the notes before pouring{codes} oui"]
        assert missing_translations(ok, written, pieces=pieces) == [], codes


def test_missing_translations_finds_a_translation_cut_at_its_own_line_breaks() -> None:
    """Long paragraphs cut into units again when read back: a translation may span two units, at its line breaks."""
    written = [("L1", "Première ligne traduite.\nDeuxième ligne.\nTroisième ligne."), ("L4", "Suite.")]
    output = ["Avant. Première ligne traduite.", "Deuxième ligne.\nTroisième ligne. Suite."]
    assert missing_translations(output, written) == []
    # Cut at each of its line breaks, over three units.
    assert missing_translations(["Première ligne traduite.", "Deuxième ligne.", "Troisième ligne.", "Suite."], written) == []
    # Cut anywhere else: listed (the cut is not one of the translation's own line breaks).
    assert missing_translations(["Première ligne", "traduite.\nDeuxième ligne.\nTroisième ligne. Suite."], written) == ["L1"]
    # A unit in between: listed.
    assert missing_translations(["Première ligne traduite.", "Autre.", "Deuxième ligne.\nTroisième ligne.", "Suite."], written) == ["L1"]
    # Only the first lines written, the rest left as the source: listed.
    half = ["Première ligne traduite.", "Second line.\nThird line. Suite."]
    assert missing_translations(half, written) == ["L1"]
    # A translation of one line is never looked for across units.
    assert missing_translations(["Suite", "."], [("L4", "Suite.")]) == ["L4"]
