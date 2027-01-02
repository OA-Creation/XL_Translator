"""The built-in 「PPT」 type (``adapters/pptx``) as the app runs it.

The manifest, the bundled-type check (``adapter test``) on its samples, the
page it registers, and a whole task on the shared executor with a fake
model: the output is a .pptx next to the others, the notes switch reaches
``write``, and what the writer flags lands in the review list.
"""

from __future__ import annotations

import json
import re
import shutil
import zipfile
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from lxml import etree

from api.surfaces import all_surfaces, get_surface, unregister_surface
from api.surfaces.adapter import AdapterSurface, register_bundled_adapters
from api.surfaces.base import RunnerRequest
from api.task_contracts import TaskOptions
from cli.adapter_commands import check_adapter
from config import CORE_TRANSLATION_PROMPT
from core import tm_manager
from core.format_adapter import BUNDLED_ADAPTERS_DIR, AdapterError, InProcessAdapterHost, load_manifest
from core.pptx_fit import LAYOUT_MODES
from core.task_runner_messages import DoneMsg
from core.word_inline_marks import PLACE_MARKS_PROMPT
from settings import AppSettings, ExtensionSettings
from tests.app_data_isolation import IsolatedAppDataTestCase
from tests.test_adapter_runner import FakeEngine, _drain, _item
from translator_adapter import MODE_BILINGUAL, MODE_TRANSLATION_ONLY, TranslatedUnit

PPTX_DIR = BUNDLED_ADAPTERS_DIR / "pptx"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pptx"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"


class FrenchEngine(FakeEngine):
    """Answers with Latin text only (the shared fake keeps the Chinese, which the
    residue check rightly flags), keeping the ``⟦n⟧`` tokens of protected parts."""

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.calls.append(list(texts))
            self.prompts.append(system_prompt)
        return {text: french(text) for text in texts}


C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
A14 = "http://schemas.microsoft.com/office/drawing/2010/main"
MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def french(text: str) -> str:
    # Inline formatting marks (<g1>…</g1>) do not come back: the app then places
    # them itself or writes the paragraph whole, so the words match the plain text.
    text = re.sub(r"</?g\d+>", "", text)
    tokens = re.findall(r"⟦\d+⟧", text)
    # About as long as a real French line and with the same figures, so the
    # quality check takes it for a translation.
    numbers = re.findall(r"(?<!⟦)\d+(?:[.,]\d+)?%?", text)
    words = ["mot"] * (len(text) // 3)
    return " ".join([f"Texte {zlib.crc32(text.encode()) % 1000}", *words, *numbers, *tokens])


#: What a real model answers for the two formatted lines of mixed.pptx slide 2: the marks come back.
MARKED_FRENCH = {
    "<g1>注意：</g1>所有图纸以最新版本为准。": "<g1>Attention :</g1> seuls les plans à jour font foi.",
    "详细资料见<g1>项目网站</g1>。": "Pour plus de détails, consultez <g1>le site du projet</g1>.",
}


class MarkKeepingEngine(FrenchEngine):
    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        with self.lock:
            self.calls.append(list(texts))
            self.prompts.append(system_prompt)
        return {text: MARKED_FRENCH.get(text) or french(text) for text in texts}


def _texts(path: Path, part: str) -> list[str]:
    with zipfile.ZipFile(path) as package:
        root = etree.fromstring(package.read(part))
    return ["".join(t.text or "" for t in paragraph.iter(f"{{{A}}}t")) for paragraph in root.iter(f"{{{A}}}p")]


def test_manifest() -> None:
    manifest = load_manifest(PPTX_DIR)
    assert manifest.key == "ext:pptx"
    assert manifest.label == {"zh": "PPT", "en": "PowerPoint", "fr": "PowerPoint"}
    assert manifest.file_noun == {"zh": "演示文稿", "en": "presentations", "fr": "présentations"}
    assert manifest.extensions == ["pptx", "pptm", "ppsx", "potx", "ppt", "pps"]
    assert manifest.capabilities.bilingual and manifest.capabilities.translation_only
    assert [(option.key, option.kind, option.default) for option in manifest.options] == [
        ("translate_notes", "toggle", True),
        ("layout_mode", "choice", "fit"),
        ("spacing", "number", 2),
    ]
    # 写回偏好的三项就是缩字认的三种模式，顺序即界面上的顺序（自适应排版在前，是默认）。
    assert tuple(choice.value for choice in manifest.options[1].choices) == LAYOUT_MODES
    # The PPT rules come on top of the app's own, which must stay word for word.
    assert manifest.prompt.startswith(CORE_TRANSLATION_PROMPT + "\n")
    assert "不扩写" in manifest.prompt and "不加句号" in manifest.prompt


def test_the_bundled_check_passes_on_the_samples() -> None:
    report = check_adapter(PPTX_DIR, allow_reserved_id=True)
    assert report.ok, report.problems
    assert report.warnings == []
    assert [run.file for run in report.runs] == ["samples/安全培训讲义.pptx", "samples/项目进展汇报.pptx"]
    assert all(run.modes == {"translation_only": "ok", "bilingual": "ok"} for run in report.runs)


def test_readable_errors(tmp_path: Path) -> None:
    host = InProcessAdapterHost(PPTX_DIR)
    broken = tmp_path / "broken.pptx"
    broken.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64)
    try:
        host.extract(broken)
    except AdapterError as exc:
        assert str(exc) == "此文件已加密，或实际是旧版 .ppt 格式，请在 PowerPoint 里另存为 .pptx 后再试。"
    else:  # pragma: no cover - the call must fail
        raise AssertionError("extract should fail")


def test_marks_reach_the_unit_when_the_protocol_has_them() -> None:
    units = {unit.text: unit for unit in InProcessAdapterHost(PPTX_DIR).extract(FIXTURES / "mixed.pptx")}
    unit = units["注意：所有图纸以最新版本为准。"]
    if hasattr(unit, "marked"):
        assert unit.marked == "<g1>注意：</g1>所有图纸以最新版本为准。"
    assert unit.context == "第 2 页 · Content Placeholder 2 · 第 2 段"
    assert units["第 3 页"].protected == ["3"]


def test_notes_switch_reaches_write(tmp_path: Path) -> None:
    host = InProcessAdapterHost(PPTX_DIR)
    source = FIXTURES / "training.pptx"
    units = host.extract(source)
    translated = [TranslatedUnit(unit.id, unit.text, f"FR {unit.text}") for unit in units]
    out = tmp_path / "no_notes.pptx"
    host.write(source, translated, MODE_TRANSLATION_ONLY, out, {"translate_notes": False, "target_lang": "fr"})
    assert _texts(out, "ppt/notesSlides/notesSlide1.xml") == ["开场先介绍培训目的。"]
    assert _texts(out, "ppt/slides/slide1.xml") == ["FR 安全生产培训", "FR 新员工入职第一课"]
    out = tmp_path / "bilingual.pptx"
    host.write(source, translated, MODE_BILINGUAL, out, {"target_lang": "fr"})
    assert _texts(out, "ppt/notesSlides/notesSlide1.xml") == ["开场先介绍培训目的。", "FR 开场先介绍培训目的。"]


def test_layout_mode_reaches_the_fit(tmp_path: Path) -> None:
    host = InProcessAdapterHost(PPTX_DIR)
    source = FIXTURES / "training.pptx"
    translated = [TranslatedUnit(unit.id, unit.text, f"FR {unit.text}") for unit in host.extract(source)]
    seen: list[dict[str, Any]] = []

    def fit(read_part, part_name, root, touched, **kwargs):
        seen.append(kwargs)
        return []

    cases = [
        ({}, {}),
        ({"layout_mode": "fit"}, {}),
        ({"layout_mode": "keep_size"}, {"layout_mode": "keep_size"}),
        ({"layout_mode": "fixed"}, {"layout_mode": "fixed"}),
        ({"layout_mode": "bogus"}, {}),
        ({"spacing": "2pt"}, {}),
        ({"spacing": "12pt"}, {"gap_pt": 12.0}),
        ({"spacing": "2.54cm"}, {"gap_pt": pytest.approx(72.0)}),
        ({"spacing": "0mm", "layout_mode": "keep_size"}, {"gap_pt": 0.0, "layout_mode": "keep_size"}),
        ({"spacing": "5in"}, {}),
        ({"spacing": "bogus"}, {}),
    ]
    with patch("core.pptx_text.fit_after_write", fit):
        for index, (options, expected) in enumerate(cases):
            seen.clear()
            host.write(source, translated, MODE_TRANSLATION_ONLY, tmp_path / f"out{index}.pptx", options)
            assert seen and all(kwargs == expected for kwargs in seen), options


class PptxTaskTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        tm_manager.init_db()
        self.source = self.app_data_dir.parent / "decks"
        self.source.mkdir(parents=True)
        self.manifest = load_manifest(PPTX_DIR)
        self.surface = AdapterSurface(self.manifest, InProcessAdapterHost(PPTX_DIR, self.manifest))
        patcher = patch("core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, engine: FakeEngine, paths: list[Path], *, options: dict[str, Any] | None = None) -> list[Any]:
        settings = AppSettings(target_lang="fr")
        settings.extensions["pptx"] = ExtensionSettings(smart_context=False)
        with patch("core.engine_dispatcher.build_role_engine", return_value=engine):
            runner = self.surface.build_runner(
                RunnerRequest(
                    files=[_item(path) for path in paths],
                    settings=settings,
                    source_root=self.source,
                    options=TaskOptions(options=options or {}),
                    source_lang="zh",
                    key_overrides={},
                )
            )
            runner.start()
            return _drain(runner, timeout=60)

    def test_the_layout_preference_of_the_task_reaches_the_fit(self) -> None:
        path = self.source / "讲义.pptx"
        shutil.copyfile(FIXTURES / "training.pptx", path)
        seen: list[dict[str, Any]] = []

        def fit(read_part, part_name, root, touched, **kwargs):
            seen.append(kwargs)
            return []

        with patch("core.pptx_text.fit_after_write", fit):
            for options, expected in (({}, {}), ({"layout_mode": "keep_size"}, {"layout_mode": "keep_size"})):
                seen.clear()
                messages = self._run(FrenchEngine(), [path], options=options)
                done = next(message for message in messages if isinstance(message, DoneMsg))
                assert done.file_results[0]["status"] == "completed", done.file_results
                assert seen and all(kwargs == expected for kwargs in seen), (options, seen)

    def test_a_whole_task_writes_a_translated_deck(self) -> None:
        path = self.source / "项目进展汇报.pptx"
        shutil.copyfile(FIXTURES / "mixed.pptx", path)
        engine = FrenchEngine()
        messages = self._run(engine, [path])
        done = next(message for message in messages if isinstance(message, DoneMsg))
        result = done.file_results[0]
        out = Path(result["output_path"])
        assert out.name == "项目进展汇报_法文.pptx" and out.is_file()
        assert _texts(out, "ppt/slides/slide2.xml")[0] == french("项目概况")
        # The slide number is a field: the model gets a token for it and the field stays.
        assert french("第 ⟦1⟧ 页").replace("⟦1⟧", "3") in _texts(out, "ppt/slides/slide3.xml")
        assert engine.prompts[0].startswith("你是专业文档译者。")
        assert "不扩写" in engine.prompts[0]
        # The vertical text box on slide 7 is reported by write and listed as information only.
        assert [(item["location"], item["issue"], item["severity"]) for item in done.review["items"]] == [
            ("第 7 页 · TextBox 1", "竖排文本框，译文可能需要改为横排", "info")
        ]
        assert result["status"] == "completed" and result["review_count"] == 0, result

    def _formula_deck(self, name: str) -> Path:
        path = self.source / name
        math = f'<a14:m xmlns:a14="{A14}"><m:oMath xmlns:m="{MATH}"><m:r><m:t>x</m:t></m:r></m:oMath></a14:m>'
        with zipfile.ZipFile(FIXTURES / "mixed.pptx") as before, zipfile.ZipFile(path, "w") as after:
            for part in before.namelist():
                data = before.read(part)
                if part == "ppt/slides/slide4.xml":
                    text = data.decode("utf-8")
                    assert "<a:t>关键路径</a:t></a:r>" in text
                    data = text.replace(
                        "<a:t>关键路径</a:t></a:r>", f"<a:t>其中 </a:t></a:r>{math}<a:r><a:t> 为梁的长度</a:t></a:r>"
                    ).encode("utf-8")
                after.writestr(part, data)
        return path

    def _formula_result(self, engine: FakeEngine, path: Path) -> tuple[str, int]:
        """The formula's paragraph in the output, and how many formulas are listed for review."""
        messages = self._run(engine, [path])
        done = next(message for message in messages if isinstance(message, DoneMsg))
        with zipfile.ZipFile(done.file_results[0]["output_path"]) as package:
            root = etree.fromstring(package.read("ppt/slides/slide4.xml"))
        formula = next(root.iter(f"{{{A14}}}m"))
        shown = "".join("[x]" if child is formula else "".join(child.itertext()) for child in formula.getparent())
        return shown, len([item for item in done.review["items"] if item["issue"] == "公式位置待核对"])

    def test_a_sentence_with_a_formula_is_translated_around_it(self) -> None:
        path = self._formula_deck("计算说明.pptx")
        sent = "其中 <x1/> 为梁的长度"
        for answer, expected in (
            ("où <x1/> est la longueur de la poutre", ("où [x] est la longueur de la poutre", 0)),
            # French puts a no-break space before the colon; next to a formula the two versions differ by spaces.
            ("avec <x1/> : longueur de la poutre", ("avec [x] : longueur de la poutre", 0)),
            # The model lost the formula and never says where it goes.
            ("où est la longueur de la poutre", ("où est la longueur de la poutre[x]", 1)),
        ):
            tm_manager.discard_database()
            tm_manager.init_db()
            engine = MarkKeepingEngine()
            with patch.dict(MARKED_FRENCH, {sent: answer}):
                assert self._formula_result(engine, path) == expected, answer
            assert sent in [text for batch in engine.calls for text in batch]

    def test_the_model_places_a_formula_missing_from_the_translation(self) -> None:
        sent = "其中 <x1/> 为梁的长度"

        class Placing(MarkKeepingEngine):
            asked = 0

            def chat(self, system, user):
                if system != PLACE_MARKS_PROMPT:
                    return super().chat(system, user)
                items = json.loads(user)
                self.asked += sum(item["原文"] == sent for item in items)
                return json.dumps([re.sub("^([Oo]ù) ", r"\1 <x1/> ", item["译文"]) for item in items], ensure_ascii=False)

        expected = ("où [x] est la longueur de la poutre", 0)
        engine = Placing()
        with patch.dict(MARKED_FRENCH, {sent: "où est la longueur de la poutre"}):
            assert self._formula_result(engine, self._formula_deck("一.pptx")) == expected
        assert engine.asked == 1
        # The same sentence in another deck comes from the memory library, which holds plain text only.
        engine = Placing()
        shown, moved = self._formula_result(engine, self._formula_deck("二.pptx"))
        assert (shown.lower(), moved) == expected
        assert engine.asked == 1 and sent not in [text for batch in engine.calls for text in batch]

    def test_a_control_character_is_not_taken_for_a_missing_translation(self) -> None:
        path = self._formula_deck("计算说明.pptx")
        with patch.dict(MARKED_FRENCH, {"其中 <x1/> 为梁的长度": "où <x1/> est la long\x01ueur de la poutre"}):
            messages = self._run(MarkKeepingEngine(), [path])
        done = next(message for message in messages if isinstance(message, DoneMsg))
        assert [item["issue"] for item in done.review["items"]] == ["竖排文本框，译文可能需要改为横排"]

    def test_bold_and_links_inside_a_paragraph_reach_the_translation(self) -> None:
        # Mac check of the first PPT build (run before the extension pages sent marks):
        # the translation of 「注意：」 lost its bold and 「项目网站」 its link.
        path = self.source / "项目进展汇报.pptx"
        shutil.copyfile(FIXTURES / "mixed.pptx", path)
        for options, copies in (({}, 1), ({"bilingual": True}, 2)):
            # 两遍都要模型带回标记：上一遍存进记忆库的整句先清掉（R9.1）。
            tm_manager.discard_database()
            tm_manager.init_db()
            engine = MarkKeepingEngine()
            messages = self._run(engine, [path], options=options)
            assert "<g1>注意：</g1>所有图纸以最新版本为准。" in [text for batch in engine.calls for text in batch]
            out = Path(next(message for message in messages if isinstance(message, DoneMsg)).file_results[0]["output_path"])
            with zipfile.ZipFile(out) as package:
                slide = etree.fromstring(package.read("ppt/slides/slide2.xml"))
            runs = list(slide.iter(f"{{{A}}}r"))
            bold = ["".join(run.itertext()) for run in runs if run.find(f"{{{A}}}rPr[@b='1']") is not None]
            linked = ["".join(run.itertext()) for run in runs if run.find(f".//{{{A}}}hlinkClick") is not None]
            # 法文冒号前的空格按排印规则（Q7）换成不换行空格，粗体照样跟着走。
            assert bold == ["注意："] * (copies - 1) + ["Attention\u00a0:"], (options, bold)
            assert linked == ["项目网站"] * (copies - 1) + ["le site du projet"], (options, linked)

    def test_charts_and_smartart_are_translated_in_a_task(self) -> None:
        path = self.source / "季度产值.pptx"
        shutil.copyfile(FIXTURES / "graphics.pptx", path)
        for bilingual in (False, True):
            messages = self._run(FrenchEngine(), [path], options={"bilingual": bilingual})
            done = next(message for message in messages if isinstance(message, DoneMsg))
            result = done.file_results[0]
            # 双语时 SmartArt 每个圆多一段译文、字缩得很小，列入复核。
            assert result["status"] == ("needs_review" if bilingual else "completed"), result
            out = Path(result["output_path"])
            with zipfile.ZipFile(out) as package:
                cache = [v.text for v in etree.fromstring(package.read("ppt/charts/chart1.xml")).iter(f"{{{C}}}v")]
            quarter = f"第一季度\n{french('第一季度')}" if bilingual else french("第一季度")
            assert quarter in cache
            drawing = _texts(out, "ppt/diagrams/drawing1.xml")
            assert french("需求调研") in drawing
            assert ("需求调研" in drawing) is bilingual

    def test_bilingual_option_writes_both(self) -> None:
        path = self.source / "讲义.pptx"
        shutil.copyfile(FIXTURES / "training.pptx", path)
        messages = self._run(FrenchEngine(), [path], options={"bilingual": True, "translate_notes": False})
        done = next(message for message in messages if isinstance(message, DoneMsg))
        result = done.file_results[0]
        out = Path(result["output_path"])
        assert out.name == "讲义_法文_双语.pptx"
        assert result["status"] == "completed", result
        assert _texts(out, "ppt/slides/slide1.xml") == [
            "安全生产培训",
            french("安全生产培训"),
            "新员工入职第一课",
            french("新员工入职第一课"),
        ]
        assert _texts(out, "ppt/notesSlides/notesSlide1.xml") == ["开场先介绍培训目的。"]


def test_the_page_is_registered_with_the_app() -> None:
    key = "ext:pptx"
    already = any(surface.key == key for surface in all_surfaces())
    try:
        register_bundled_adapters()
        descriptor = get_surface(key).describe()
        assert descriptor["label"] == {"zh": "PPT", "en": "PowerPoint", "fr": "PowerPoint"}
        assert descriptor["icon"] == "ppt"
        # 分包说明：「PPT」默认显示在侧栏，排在 Word 后面。
        assert descriptor["visible_by_default"] is True and descriptor["sidebar_after"] == "word"
        # 清单里的先后就是「翻译」页拖放区提示的先后：.pptx 排第一。
        assert descriptor["extensions"] == ["pptx", "pptm", "ppsx", "potx", "ppt", "pps"]
        assert [option["key"] for option in descriptor["options"]] == ["bilingual", "translate_notes", "layout_mode", "spacing"]
        layout = descriptor["options"][2]
        assert layout["kind"] == "choice" and layout["default"] == "fit"
        assert [choice["label"]["zh"] for choice in layout["choices"]] == ["自适应排版", "保持字号", "固定版面"]
        # 间距是输入的数字，默认 2 磅，只在「自适应排版」时出现。
        spacing = descriptor["options"][3]
        assert spacing["kind"] == "number" and spacing["default"] == 2 and spacing["min"] == 0
        assert [unit["value"] for unit in spacing["units"]] == ["pt", "mm", "cm"] and spacing["unit"] == "pt"
        assert [unit["label"]["zh"] for unit in spacing["units"]] == ["磅", "毫米", "厘米"]
        assert spacing["show_when"] == {"layout_mode": ["fit"]}
    finally:
        if not already:
            unregister_surface(key)
