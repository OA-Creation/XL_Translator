"""CAD 的确定性检查只影响复核与学习，不改模型请求或写回。"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core import process_artifacts
from core.formats.cad.cad_control_codes import freeze_cad_controls
from core.formats.cad.cad_task_runner import CadTaskRunner
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.internal_switches import CAD_DETERMINISTIC_QA, env_name
from core.translation_core import rules_drawing
from core.translation_core.drawing_flow import attach_resume_ledger
from tests.test_aligned_quality_steps import _Steps, _TermMemory
from tests.test_cad_task_runner_completion import _Converter, _run
from tests.test_drawing_core_cad import FakeModel, _dxf


def _translate(tmp_path, monkeypatch, answers, *, enabled, accepted=()):
    source = tmp_path / "plan.dxf"
    source.write_text(_dxf(*answers), encoding="utf-8")

    monkeypatch.setenv(env_name(CAD_DETERMINISTIC_QA), str(int(enabled)))
    model = FakeModel({
        freeze_cad_controls(text).masked: freeze_cad_controls(value).masked
        for text, value in answers.items()
    }, accepted=accepted)
    memory, steps, writer = _TermMemory(), _Steps(), Mock()
    memory.session.wrap = lambda engine: engine
    memory.close = Mock()
    pipeline = CadTranslationPipeline(converter=None, translator=model, term_memory=memory, quality_steps=steps)
    attach_resume_ledger(pipeline, writer=writer, replay=None)
    output = tmp_path / f"out-{enabled}.dxf"
    result = pipeline.translate_file(source, output, options=CadPipelineOptions(source_lang="fr", target_lang="zh"))
    units = json.loads(result.manifest.read_text(encoding="utf-8"))["units"]
    return (
        output.read_bytes(), model.calls, result, {unit["source"]: unit for unit in units},
        memory.close.call_args.args[1], steps.stored, writer.finals.call_args.args[1],
    )


def test_drawing_qa_only_flags_and_excludes_from_learning_and_finals(tmp_path, monkeypatch):
    answers = {
        "Épaisseur 25 mm": "厚度 25 cm",
        "Porte (acier)": "门（钢制",
        "Article 12 Sécurité": "安全要求",
        "Article 14 Isolation": "保温要求",
        "Poutre 30 mm": "梁 40 cm",
        "Mur extérieur": "外墙",
    }
    accepted = {"Article 12 Sécurité"}
    before = _translate(tmp_path, monkeypatch, answers, enabled=False, accepted=accepted)
    after = _translate(tmp_path, monkeypatch, answers, enabled=True, accepted=accepted)
    assert before[:2] == after[:2]
    assert {item["kind"] for item in before[2].quality_review} == {"number"}
    reviews = {item["source"]: item for item in after[2].quality_review if item["kind"] != "number"}
    assert set(reviews) == {"Épaisseur 25 mm", "Porte (acier)", "Article 12 Sécurité"}
    for text, entry in reviews.items():
        assert entry["kind"] == "deterministic_qa"
        assert entry["translation"] == answers[text]
        assert after[3][text]["status"] == "review"
        assert after[3][text]["reason"] == entry["reason"]
    assert "25 mm" in reviews["Épaisseur 25 mm"]["reason"]
    assert "括号" in reviews["Porte (acier)"]["reason"]
    assert "条款" in reviews["Article 12 Sécurité"]["reason"]
    for text in ("Article 14 Isolation", "Poutre 30 mm"):
        assert before[3][text] == after[3][text]
        assert after[3][text]["status"] == "review"
        assert after[3][text]["translation"] == answers[text]
        assert after[3][text]["reason"].startswith("译文中的数字与原文不一致：原文 ")
    for original, filtered in zip(before[4:], after[4:]):
        assert "Épaisseur 25 mm" in original
        assert filtered == {"Mur extérieur": "外墙"}


def test_drawing_qa_strips_controls_and_preserves_existing_review():
    source = r"%%133 Plaque 20 mm"
    prior = "Contrôle 12 mm"
    job = SimpleNamespace(
        shell=SimpleNamespace(trust_translations=False, _strip_controls=CadTranslationPipeline._strip_controls),
        options=CadPipelineOptions(source_lang="fr", target_lang="zh"),
        checked_texts=[source, prior],
        translations={source: r"%%133 板 20 cm", prior: "检查 12 cm"},
        quality_review={prior: ("key_info", "原有原因")},
        review_drafts={},
        invalid_reasons={}, amounts_right=set(),
    )
    with patch.object(rules_drawing, "check_text", wraps=rules_drawing.check_text) as check:
        rules_drawing.deterministic_qa(job)
    check.assert_called_once()
    assert all("133" not in value for value in check.call_args.args)
    assert job.quality_review[prior] == ("key_info", "原有原因")
    assert job.quality_review[source][0] == "deterministic_qa"


@pytest.fixture
def symbol_results(tmp_path, monkeypatch):
    answers = {
        "Tube (%%c16), acier": "钢管（%%c16）",
        "Armature (2%%13216), acier": "钢筋（2%%13216）",
        "Tolérance (%%p5), hauteur": "高度公差（%%p5）",
        "Angle (45%%d), pente": "坡度（45%%d）",
        "Barre (%%13316), acier": "钢筋（%%13316）",
        "Tuyau (%%c20)": "管道（%%c20",
    }
    before = _translate(tmp_path, monkeypatch, answers, enabled=False)
    after = _translate(tmp_path, monkeypatch, answers, enabled=True)
    assert before[:2] == after[:2]
    assert not before[2].quality_review
    return after[3:]


def test_balanced_symbol_labels_can_be_learned_and_finalized(symbol_results):
    units, short_words, sentences, finals = symbol_results
    for text in ("Tube (%%c16), acier", "Armature (2%%13216), acier", "Tolérance (%%p5), hauteur",
                 "Angle (45%%d), pente", "Barre (%%13316), acier"):
        assert units[text]["status"] == "translated"
        assert short_words[text] == sentences[text] == finals[text] == units[text]["translation"]


def test_missing_bracket_after_symbol_excludes_learning_and_finals(symbol_results):
    units, short_words, sentences, finals = symbol_results
    text = "Tuyau (%%c20)"
    assert units[text]["translation"] == "管道（%%c20"
    assert units[text]["status"] == "review"
    assert "括号" in units[text]["reason"]
    assert all(text not in pairs for pairs in (short_words, sentences, finals))


def test_spaced_dimensions_and_underlined_lists_keep_only_balanced_translations(tmp_path, monkeypatch):
    balanced = {
        "Tube (%%c 16), acier": "钢管（%%c 16）",
        "Armature (2%%13218), acier": "钢筋（2%%132 18）",
        "Tolérance (%%p 5), hauteur": "高度公差（%%p 5）",
        "Barre (%%133 16), acier": "钢筋（%%133 16）",
        "Cuivre (%%c 12), tube": "铜管（%%c12）",
        "3) %%uPorte (béton)%%u": "%%u3) 门（混凝土）%%u",
    }
    unclosed = {
        "Tuyau (%%c 20)": "管道（%%c 20",
        "Coude (%%c 24)": "弯管（%%c24",
        "Conduite (%%c14)": "管道（%%c 14",
        "%%u1) Porte (acier)%%u": "%%u1) 门（钢制%%u",
    }
    answers = balanced | unclosed
    before = _translate(tmp_path, monkeypatch, answers, enabled=False)
    after = _translate(tmp_path, monkeypatch, answers, enabled=True)
    assert before[:2] == after[:2]
    assert not before[2].quality_review
    assert {entry["source"] for entry in after[2].quality_review} == set(unclosed)
    for text, translation in answers.items():
        unit = after[3][text]
        assert unit["translation"] == translation
        if text in unclosed:
            assert unit["status"] == "review"
            assert "括号" in unit["reason"]
        else:
            assert unit["status"] == "translated"
    for original, filtered in zip(before[4:], after[4:], strict=True):
        assert original == answers
        assert filtered == balanced


def test_control_tokens_keep_dimension_boundaries_and_real_list_markers():
    shell = CadTranslationPipeline(converter=None)
    source = r"\L1) Armature (2%%132 18)\l"
    valid = r"\L1) 钢筋（2%%13218）\l"
    job = SimpleNamespace(
        shell=shell, checked_texts=[source], translations={source: valid},
        quality_review={}, review_drafts={}, invalid_reasons={}, amounts_right=set(),
    )
    with patch.object(rules_drawing, "check_text", wraps=rules_drawing.check_text) as check:
        rules_drawing.deterministic_qa(job)
    assert not job.quality_review
    src, dst = check.call_args.args
    assert " ".join(src.split()) == "1) Armature (2 18)"
    assert " ".join(dst.split()) == "1) 钢筋（2 18）"
    job.translations[source] = valid.replace("）", "")
    rules_drawing.deterministic_qa(job)
    assert "括号" in job.quality_review[source][1]


def test_batch_report_and_checkpoint_keep_qa_reason(tmp_path, monkeypatch):
    monkeypatch.setenv(env_name(CAD_DETERMINISTIC_QA), "1")
    monkeypatch.setattr(process_artifacts, "APP_DATA_DIR", tmp_path / "app-data")
    source = tmp_path / "plate.dxf"
    source.write_text(_dxf("Plaque 25 mm"), encoding="utf-8")
    runner = CadTaskRunner(
        files=[SimpleNamespace(path=source, name=source.name, format="dxf")],
        source_root=tmp_path, output_dir=tmp_path / "results", converter=_Converter(),
        translator=FakeModel({"Plaque 25 mm": "板 25 cm"}),
        options=CadPipelineOptions(source_lang="fr", target_lang="zh"),
    )
    done = next(msg for msg in _run(runner) if hasattr(msg, "file_results"))
    report = json.loads(Path(done.report_path).read_text(encoding="utf-8"))
    checkpoint = json.loads(Path(done.checkpoint_path).read_text(encoding="utf-8"))
    [issue] = [item for item in report["issues"] if item.get("source") == "Plaque 25 mm"]
    assert issue["reason"] == "deterministic_qa"
    assert issue["severity"] == "needs_review"
    assert "单位" in issue["problem"] and "25 mm" in issue["status"]
    assert issue in checkpoint["files"][str(source.resolve())]["issues"]
