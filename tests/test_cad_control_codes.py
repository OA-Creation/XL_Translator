"""DWG / CAD 6 类控制码冻结保护、纯标注免译直通与质检对齐回归测试（全部为脱敏通用样例）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.formats.cad.cad_control_codes import (
    CAD_PROTECT_HINT,
    REASON_CAD_CONTROL_BROKEN,
    cad_control_problem,
    freeze_cad_controls,
    has_translatable_cad_content,
    restore_cad_controls,
    strip_cad_controls,
)
from core.formats.cad.cad_review import load_review, rewrite_files, save_edits
from core.formats.cad.cad_translation import (
    CadPipelineOptions,
    CadTranslationPipeline,
    _ascii_chunks,
    _mtext_runs,
    _plain_text,
    _valid_translation,
    cad_rule_problem,
)
from core.text_language import TARGET, classify_text_language, is_residual_foreign_text
from core.text_translation_service import TranslationResults
from core.translation_core.drawing_job import DrawingJob
from core.translation_core.rules_drawing import key_info as drawing_key_info
from core.translation_core.rules_drawing import typography as drawing_typography


def _dxf_doc(*entities: tuple[str, str]) -> str:
    body = []
    for idx, (etype, text) in enumerate(entities):
        if etype == "MTEXT":
            body.append(
                f"0\nMTEXT\n5\n{idx + 100:X}\n8\nA\n10\n0\n20\n{-idx * 10}\n40\n2.5\n41\n80\n1\n{text}\n"
            )
        else:
            body.append(
                f"0\n{etype}\n5\n{idx + 100:X}\n8\nA\n10\n0\n20\n{idx * 10}\n40\n2.5\n1\n{text}\n"
            )
    return (
        "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1032\n0\nENDSEC\n"
        f"0\nSECTION\n2\nENTITIES\n{''.join(body)}0\nENDSEC\n0\nEOF\n"
    )


# ── 类别 1：%% 标准码与 3 位 SHX 钢筋数字码边界 ──────────────────────────────


def test_percent_codes_freeze_exact_three_digits_without_eating_rebar_diameter():
    # 紧贴连写 2%%13216@150：只吃 %%132（3 位），紧跟的 16 保留在正文与数字对账里
    frozen = freeze_cad_controls("主筋 2%%13216@150 分布筋 %%13012")
    assert frozen.tokens == ("%%132", "%%130")
    assert frozen.masked == "主筋 2⟦1⟧16@150 分布筋 ⟦2⟧12"
    restored = restore_cad_controls(frozen, "Main rebar 2⟦1⟧16@150 dist. ⟦2⟧12")
    assert restored == "Main rebar 2%%13216@150 dist. %%13012"

    # SHX 下标/符号 3 位码紧跟数值：%%142/%%143/%%147 严格各吃 3 位，300 保留
    geo = freeze_cad_controls("承载力特征值 f%%142ak%%143%%147300kPa")
    assert geo.tokens == ("%%142", "%%143", "%%147")
    assert geo.masked == "承载力特征值 f⟦1⟧ak⟦2⟧⟦3⟧300kPa"
    assert cad_rule_problem(
        "承载力特征值 f%%142ak%%143%%147300kPa",
        "Capacité portante f%%142ak%%143%%147300 kPa",
    ) == ""
    # 真改错数值（300 → 250）仍被准确检出
    assert "300" in cad_rule_problem(
        "承载力特征值 f%%142ak%%143%%147300kPa",
        "Capacité portante f%%142ak%%143%%147250 kPa",
    )


@pytest.mark.parametrize(
    ("source", "expected_tokens", "expected_masked"),
    [
        ("%%c12 esp. 15", ("%%c",), "⟦1⟧12 esp. 15"),
        ("%%C12 esp. 15", ("%%C",), "⟦1⟧12 esp. 15"),
        ("旋转 45%%d 后安装", ("%%d",), "旋转 45⟦1⟧ 后安装"),
        ("DALLAGE Niv %%P0.00", ("%%P",), "DALLAGE Niv ⟦1⟧0.00"),
        ("%%UACIERS TRANSVERSAUX", ("%%U",), "⟦1⟧ACIERS TRANSVERSAUX"),
        ("%%oTop%%o %%kDel%%k", ("%%o", "%%o", "%%k", "%%k"), "⟦1⟧Top⟦2⟧ ⟦3⟧Del⟦4⟧"),
        ("坡度0.3%%%,上设盖板", ("%%%",), "坡度0.3⟦1⟧,上设盖板"),
        ("(Compacté 95%%%)", ("%%%",), "(Compacté 95⟦1⟧)"),
    ],
)
def test_standard_percent_control_codes_freeze_and_restore(source, expected_tokens, expected_masked):
    frozen = freeze_cad_controls(source)
    assert frozen.tokens == expected_tokens
    assert frozen.masked == expected_masked
    assert restore_cad_controls(frozen, frozen.masked) == source


def test_underlined_prefix_stripped_for_language_classification():
    # %%U / %%u 紧贴法文单词时，未剥离会被粘成 UPOUTRE / uDES 导致判成 UNSURE，剥离后应正确判为法语
    assert classify_text_language("%%UPOUTRE", "fr") != TARGET
    assert classify_text_language(strip_cad_controls("%%UPOUTRE"), "fr") == TARGET
    assert classify_text_language(strip_cad_controls("%%uDES ARMATURES TRANSVERSALES"), "fr") == TARGET
    assert classify_text_language(strip_cad_controls("%%UNIVEAU"), "fr") == TARGET


# ── 类别 2 & 3：MTEXT 行内格式码与堆叠公差/分数码 ────────────────────────────


def test_mtext_controls_escapes_and_stacked_tolerances_freeze_and_strip():
    # 类别 2：转义字面量与不换行空格在 _plain_text / _mtext_runs 中不丢失
    raw = r"{\fArial|b0;\H1.2x;Béton\~armé \{A\} \\ B}"
    assert _plain_text(raw) == r"Béton\~armé \{A\} \\ B"
    assert [r.text for r in _mtext_runs(raw)] == [r"Béton\~armé \{A\} \\ B"]

    # 直接串里的 MTEXT 参数控制码在 QA 剥离时不污染数字与外文检测
    styled = r"{\H1.2x;\W0.8;\T1.1;\Q15;\C4;\A1;\pqc;Poutre 300}"
    assert strip_cad_controls(styled).strip() == "Poutre 300"
    assert cad_rule_problem(styled, r"{\H1.2x;\W0.8;\T1.1;\Q15;\C4;\A1;\pqc;梁 300}") == ""

    # 类别 3a：纯数值堆叠公差/分数原子冻结
    tol = r"直径 100\S+0.05^-0.02; 毫米，管径 \S1/2; 英寸，比例 \S1#2;"
    frozen = freeze_cad_controls(tol)
    assert frozen.tokens == (r"\S+0.05^-0.02;", r"\S1/2;", r"\S1#2;")
    assert frozen.masked == "直径 100⟦1⟧ 毫米，管径 ⟦2⟧ 英寸，比例 ⟦3⟧"
    assert restore_cad_controls(frozen, "Dia. 100⟦1⟧ mm, pipe ⟦2⟧ in, ratio ⟦3⟧") == (
        r"Dia. 100\S+0.05^-0.02; mm, pipe \S1/2; in, ratio \S1#2;"
    )

    # 类别 3b：含自然语言的堆叠码保留 \S、分隔符与 ; 结构并暴露词句
    text_stack = r"\S梁顶^梁底;"
    frozen_stack = freeze_cad_controls(text_stack)
    assert frozen_stack.tokens == (r"\S", "^", ";")
    assert frozen_stack.masked == "⟦1⟧梁顶⟦2⟧梁底⟦3⟧"
    assert restore_cad_controls(frozen_stack, "⟦1⟧Beam top⟦2⟧Beam bottom⟦3⟧") == r"\SBeam top^Beam bottom;"


def test_mtext_pipeline_preserves_pure_and_text_stacks_without_duplication(tmp_path):
    source = tmp_path / "stacks.dxf"
    source.write_text(
        _dxf_doc(
            ("MTEXT", r"{\fArial;直径 100\S+0.05^-0.02; 毫米}"),
            ("MTEXT", r"{\fArial;标高\S梁顶^梁底;}"),
            ("MTEXT", r"{\fArial;100\S+0.05^-0.02;}"),  # 纯公差直通不送模型
        ),
        encoding="utf-8",
    )
    output = tmp_path / "stacks_en.dxf"
    seen: list[str] = []

    def fake_translator(texts, glossary, **kwargs):
        seen.extend(texts)
        mapping = {
            "直径 100⟦1⟧ 毫米": "Diameter 100⟦1⟧ mm",
            "标高": "Elevation",
            "梁顶": "Beam top",
            "梁底": "Beam bottom",
        }
        return {t: mapping[t] for t in texts if t in mapping}

    res = CadTranslationPipeline(converter=None, translator=fake_translator).translate_file(
        source, output, options=CadPipelineOptions(source_lang="zh", target_lang="en"),
    )
    assert res.unresolved == []
    assert seen == ["直径 100⟦1⟧ 毫米", "标高", "梁顶", "梁底"]
    written = output.read_text(encoding="utf-8")
    assert r"{\fArial;Diameter 100\S+0.05^-0.02; mm}" in written
    assert written.count(r"\S+0.05^-0.02;") == 2  # 一处译文 + 一处纯公差直通，无重复
    assert r"{\fArial;Elevation\SBeam top^Beam bottom;}" in written


# ── 类别 4：CAD Unicode 转义与直出工程符号 ──────────────────────────────────


def test_unicode_escapes_and_engineering_symbols_preserve_verbatim_and_skip_french_numero():
    # 工程符号 \U+XXXX 在 _plain_text 中保留原转义，普通文字 \U+4E00 照常解码
    assert _plain_text(r"Surface 20 m\U+00B2, tol. \U+00B10.5, \U+220512") == (
        r"Surface 20 m\U+00B2, tol. \U+00B10.5, \U+220512"
    )
    assert _plain_text(r"\U+4E00Door") == "一Door"

    # \U+00B2 里的 U / 00 / 2 不进入数字校验与外文残留检查
    frozen = freeze_cad_controls(r"面积 20 m\U+00B2")
    assert frozen.tokens == (r"\U+00B2",)
    assert strip_cad_controls(r"面积 20 m\U+00B2").strip() == "面积 20 m"
    assert cad_rule_problem(r"面积 20 m\U+00B2", r"Surface 20 m\U+00B2") == ""
    assert not is_residual_foreign_text(strip_cad_controls(r"面积 20 m\U+00B2"), "zh")

    # 直出工程符号冻结保护
    eng = freeze_cad_controls("坡度 i=2‰，允许偏差 ±0.5，标高 ▽-2.500，角度 45°，超细 3‱，直径 ⌀12 / Φ16，▽/▼")
    assert eng.tokens == ("‰", "±", "▽", "°", "‱", "⌀", "Φ", "▽", "▼")
    assert restore_cad_controls(eng, eng.masked) == eng.original

    # 法文序号 n° / N° 不误冻为角度符号
    assert freeze_cad_controls("n° de planche").tokens == ()
    assert freeze_cad_controls("passeport n° XY4070256").tokens == ()


# ── 类别 5：CAD 动态字段表达式（含嵌套 %<...>%） ────────────────────────────


def test_nested_cad_field_expressions_freeze_atomically_and_do_not_break_qa():
    field = r'%<\AcObjProp Object(%<\_ObjId 8796087809120>%).Area \f "%lu2%pr2">%'
    raw_mtext = rf"{{\fArial;面积：{field} m\U+00B2}}"
    assert _plain_text(raw_mtext) == rf"面积：{field} m\U+00B2"
    assert [r.text for r in _mtext_runs(raw_mtext)] == [rf"面积：{field} m\U+00B2"]

    frozen = freeze_cad_controls(rf"面积：{field} m\U+00B2")
    assert frozen.tokens == (field, r"\U+00B2")
    assert frozen.masked == "面积：⟦1⟧ m⟦2⟧"
    assert restore_cad_controls(frozen, "Surface : ⟦1⟧ m⟦2⟧") == rf"Surface : {field} m\U+00B2"
    # 字段内部的 Object/Area/8796087809120 不触发数字或残留外文告警
    assert strip_cad_controls(rf"面积：{field}").strip() == "面积："
    assert not is_residual_foreign_text(strip_cad_controls(rf"面积：{field}"), "zh")
    assert cad_rule_problem(rf"面积：{field}", rf"Area: {field}") == ""

    # 独立字段免译直通
    assert not has_translatable_cad_content(field)
    assert not has_translatable_cad_content(r'%<\AcVar Date \f "yyyy-MM-dd">%')


# ── 类别 6：纯配筋/尺寸/标高免译直通 & 自然语言混排不漏译边界 ───────────────


@pytest.mark.parametrize(
    "pure_annotation",
    [
        "2%%13216@150",
        "2%%13216+(1%%13012)",
        "%%c8@100/200(2)",
        "%%1336@600x600",
        "B:X&Y%%13310@150",
        "T:X&Y%%13312@150",
        "N4%%13316",
        "%%C",
        "%%P0.000",
        "10%%C",
        "50 x %%C + d",
        "L1 = 20%%C",
        "Lc=75%%C",
        "%%Ua=35%%C",
        "%%Ub=max(H0;15%%C)",
        "±0.000",
        "i=2‰",
        "2‱",
        "45°",
        "▽-2.500",
        "▼+3.600",
        "Φ12@150",
        "⌀8@200",
        r"100\S+0.05^-0.02;",
        r"\S1/2;",
        r"\U+220512@150",
        r'%<\AcVar Date \f "yyyy-MM-dd">%',
    ],
)
def test_pure_cad_annotations_pass_through_without_translation(pure_annotation):
    assert has_translatable_cad_content(pure_annotation) is False


@pytest.mark.parametrize(
    "mixed_annotation",
    [
        "%%c12 esp. 15",
        "4%%c12 cadres esp. 15",
        "%%c8 épingles",
        "%%c12 attente",
        "DALLAGE Niv %%P0.00",
        "niv. %%P0.00",
        "ép. 20 cm",
        "pente i=2‰",
        "local pompes",
        "dalle ép. 20",
        "voile béton armé",
        "poutre 30x60",
        "%%Ude 50x50x50",
        "%%U NIVEAU DALLAGE",
        "(Compacté 95%%%)",
        "主筋%%13310@150双层,分布筋%%1338@200",
        "板面附加%%1328@300",
        "上2%%13216;下3%%13216",
        "坡度0.3%%%,上设盖板",
    ],
)
def test_mixed_natural_language_cad_annotations_are_still_translated(mixed_annotation):
    assert has_translatable_cad_content(mixed_annotation) is True


# ── 占位符损坏兜底与强校验 + 端到端管道 + 排印/关键信息/残留对齐 ──────────────


def test_corrupted_placeholder_is_rejected_and_never_written_to_dxf(tmp_path):
    # 1. 模型丢弃行内配筋占位符 → 拒绝写回，保留原文并标未译出/需复核
    source = tmp_path / "broken.dxf"
    source.write_text(
        _dxf_doc(
            ("TEXT", "%%c12 esp. 15"),
            ("TEXT", "Poutre 2%%13216@150"),
            ("TEXT", "%%UDETAIL 1"),
            ("TEXT", "2%%13216+(1%%13012)"),
        ),
        encoding="utf-8",
    )
    output = tmp_path / "broken_out.dxf"
    seen_contexts: list[str] = []

    def bad_model(texts, glossary, context="", **kwargs):
        seen_contexts.append(context)
        return TranslationResults(
            {
                # 正常保留占位符
                "⟦1⟧12 esp. 15": "⟦1⟧12 间距 15",
                # 模型丢弃 ⟦1⟧ 且擅自改写（即便塞进 drafts 也绝不能写入损坏译文）
                "Poutre 2⟦1⟧16@150": "梁 2Φ16@150",
                # 仅丢失位于最前的纯样式开关 %%U → 确定性安全补回
                "⟦1⟧DETAIL 1": "详图 1",
            },
            drafts={"Poutre 2⟦1⟧16@150": "模型改写了控制码"},
        )

    res = CadTranslationPipeline(converter=None, translator=bad_model).translate_file(
        source, output, options=CadPipelineOptions(source_lang="auto", target_lang="zh"),
    )
    assert any(CAD_PROTECT_HINT in ctx for ctx in seen_contexts)
    written = output.read_text(encoding="utf-8")
    assert "⟦" not in written and "⟧" not in written
    assert "%%c12 间距 15" in written
    assert "%%U详图 1" in written
    assert "2%%13216+(1%%13012)" in written  # 纯配筋直通保留
    # 控制码被破坏的条目保留原文并进 unresolved（需复核），绝不静默写坏
    assert "Poutre 2%%13216@150" in written
    assert "梁 2Φ16@150" not in written
    assert res.unresolved == [{"source": "Poutre 2%%13216@150", "reason": REASON_CAD_CONTROL_BROKEN}]
    assert res.stats.residual_foreign_text_count == 0


def test_duplicate_masked_forms_deduplicate_api_call_and_restore_distinct_codes(tmp_path):
    source = tmp_path / "dedup.dxf"
    source.write_text(
        _dxf_doc(
            ("TEXT", "板面附加%%1328@300"),
            ("TEXT", "板面附加%%1338@300"),
        ),
        encoding="utf-8",
    )
    output = tmp_path / "dedup_fr.dxf"
    calls: list[list[str]] = []

    def model(texts, glossary, **kwargs):
        calls.append(list(texts))
        return {t: t.replace("板面附加", "Renfort supérieur ") for t in texts}

    res = CadTranslationPipeline(converter=None, translator=model).translate_file(
        source, output, options=CadPipelineOptions(source_lang="zh", target_lang="fr"),
    )
    assert calls == [["板面附加⟦1⟧8@300"]]
    assert res.unresolved == []
    written = output.read_text(encoding="utf-8")
    assert "Renfort supérieur %%1328@300" in written
    assert "Renfort supérieur %%1338@300" in written


def test_qa_rules_strip_controls_for_numbers_key_info_residual_and_typography(tmp_path):
    # 1. 数字对账：剥离控制码后仍能抓住真实直径改动，不误报控制码本身
    assert cad_control_problem("2⟦1⟧16", "2⟦1⟧16") == ""
    assert "16" in cad_control_problem("2⟦1⟧16", "2⟦1⟧18")
    assert "标记" in cad_control_problem("2⟦1⟧16", "2 16")
    assert _valid_translation("主筋 2%%13216@150", "Main rebar 2%%13216@150") == (True, "")
    assert _valid_translation("主筋 2%%13216@150", "Main rebar 2%%132 16@150") == (True, "")
    assert _valid_translation("主筋 2%%13216@150", "Main rebar 2%%13218@150")[0] is False
    assert _valid_translation("主筋 2%%13216@150", "Main rebar 2Φ16@150")[0] is False

    # 2. 法文排印 Q7 绝不在 \S+0.05^-0.02; 或 %%% 或 %%133 中间插空格
    pipe = CadTranslationPipeline(converter=None)
    job = DrawingJob(
        shell=pipe,
        source=Path("plan.dxf"),
        options=CadPipelineOptions(source_lang="zh", target_lang="fr"),
        records=[],
        units=[],
        candidates=[],
        texts=[],
        uncertain_texts=set(),
        glossary={},
        stats=None,
        timings={},
        started_at=0.0,
        translations={
            r"公差\S+0.05^-0.02;：斜度0.3%%%": r"Tolérance \S+0.05^-0.02;: pente 0,3%%%",
        },
        model_texts=[r"公差\S+0.05^-0.02;：斜度0.3%%%"],
    )
    drawing_typography(job)
    out_val = job.translations[r"公差\S+0.05^-0.02;：斜度0.3%%%"]
    assert r"\S+0.05^-0.02;" in out_val
    assert "0,3%%%" in out_val

    # 3. 关键信息 R5.12 剥离 %%133 / %<\Ac...>% 后不误报，仍能抓真错编号
    job_ki = DrawingJob(
        shell=pipe,
        source=Path("plan.dxf"),
        options=CadPipelineOptions(source_lang="fr", target_lang="zh"),
        records=[],
        units=[],
        candidates=[],
        texts=[],
        uncertain_texts=set(),
        glossary={},
        stats=None,
        timings={},
        started_at=0.0,
        translations={
            "Armature %%13316A": "配筋 %%133 16A",
            "N° XY4070256 %%P0.00": "编号 XB4070256 %%P0.00",
        },
        checked_texts=["Armature %%13316A", "N° XY4070256 %%P0.00"],
    )
    drawing_key_info(job_ki)
    assert "Armature %%13316A" not in job_ki.quality_review
    assert "N° XY4070256 %%P0.00" in job_ki.quality_review

    # 4. 写回后纯 CAD 标注（%%Ua=35%%C / %%Ub=max(H0;15%%C)）不触发残留外文计数
    dxf = tmp_path / "pure_residual.dxf"
    dxf.write_text(
        _dxf_doc(
            ("TEXT", "%%Ua=35%%C"),
            ("TEXT", "%%Ub=max(H0;15%%C)"),
            ("TEXT", "DALLAGE Niv %%P0.00"),
        ),
        encoding="utf-8",
    )
    res = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, g, **kw: {t: "地坪标高 ⟦1⟧0.00" for t in texts},
    ).translate_file(dxf, tmp_path / "pure_residual_zh.dxf", options=CadPipelineOptions(source_lang="auto", target_lang="zh"))
    assert res.stats.residual_foreign_text_count == 0
    assert res.unresolved == []


def test_ascii_chunks_never_splits_cad_control_codes_or_fields():
    field = r'%<\AcObjProp Object(%<\_ObjId 123456789>%).Area \f "%lu2">%'
    text = ("A" * 238) + "%%132" + ("B" * 236) + field + r"\S+0.05^-0.02;"
    chunks = _ascii_chunks(text, limit=240)
    assert "".join(chunks) == text
    assert any("%%132" in c for c in chunks)
    assert any(field in c for c in chunks)
    assert any(r"\S+0.05^-0.02;" in c for c in chunks)


def test_cad_review_rewrite_preserves_control_code_entries(tmp_path):
    source = tmp_path / "review.dxf"
    source.write_text(_dxf_doc(("TEXT", "%%c12 esp. 15")), encoding="utf-8")
    output = tmp_path / "review_zh.dxf"
    options = CadPipelineOptions(source_lang="fr", target_lang="zh")
    res = CadTranslationPipeline(
        converter=None,
        translator=lambda texts, g, **kw: {"⟦1⟧12 esp. 15": "⟦1⟧12 间距 15"},
    ).translate_file(source, output, options=options)
    batch = tmp_path / "manifest.json"
    batch.write_text(
        json.dumps(
            {
                "pipeline_options": {
                    "source_lang": "fr",
                    "target_lang": "zh",
                    "display_mode": "translation",
                    "translation_font": "original",
                },
                "files": [
                    {
                        "source_path": str(source),
                        "output_path": str(output),
                        "manifest_path": str(res.manifest),
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    review = load_review(batch)
    file_key = review["files"][0]["key"]
    save_edits(batch, file_key, {"%%c12 esp. 15": "%%c12 间隔 15"})
    results = rewrite_files(batch, [file_key], converter=None)
    assert results[0]["ok"] is True
    assert results[0]["applied"] == ["%%c12 esp. 15"]
    assert "%%c12 间隔 15" in output.read_text(encoding="utf-8")
