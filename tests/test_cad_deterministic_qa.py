"""CAD 的确定性检查只影响复核与学习，不改模型请求或写回。"""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.internal_switches import CAD_DETERMINISTIC_QA, env_name
from core.translation_core import rules_drawing
from core.translation_core.drawing_flow import attach_resume_ledger
from tests.test_aligned_quality_steps import _Steps, _TermMemory
from tests.test_drawing_core_cad import FakeModel, _dxf


def test_drawing_qa_only_flags_and_excludes_from_learning_and_finals(tmp_path, monkeypatch):
    answers = {
        "Épaisseur 25 mm": "厚度 25 cm",
        "Porte (acier)": "门（钢制",
        "Article 12 Sécurité": "安全要求",
        "Article 14 Isolation": "保温要求",
        "Poutre 30 mm": "梁 40 cm",
        "Mur extérieur": "外墙",
    }
    source = tmp_path / "plan.dxf"
    source.write_text(_dxf(*answers), encoding="utf-8")

    def run(enabled):
        monkeypatch.setenv(env_name(CAD_DETERMINISTIC_QA), str(int(enabled)))
        model = FakeModel(answers, accepted={"Article 12 Sécurité"})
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

    before = run(False)
    after = run(True)
    assert before[:2] == after[:2]
    assert not before[2].quality_review
    reviews = {item["source"]: item for item in after[2].quality_review}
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
        assert after[3][text]["status"] == "unresolved"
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
        invalid_reasons={},
    )
    with patch.object(rules_drawing, "check_text", wraps=rules_drawing.check_text) as check:
        rules_drawing.deterministic_qa(job)
    check.assert_called_once()
    assert all("133" not in value for value in check.call_args.args)
    assert job.quality_review[prior] == ("key_info", "原有原因")
    assert job.quality_review[source][0] == "deterministic_qa"
