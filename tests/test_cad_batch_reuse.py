"""一批图纸里一模一样的长说明只送翻一次；短词、要复核的各张图纸各自送。"""
from __future__ import annotations

from types import SimpleNamespace

import core.process_artifacts as process_artifacts
from core.formats.cad.cad_task_runner import CadTaskRunner
from core.formats.cad.cad_translation import CadPipelineOptions
from core.text_translation_service import TranslationResults

NOTE = "所有钢筋的搭接长度、锚固长度和保护层厚度均应符合现行国家标准的规定，并按本图大样施工，不得随意更改。"
ANSWER = "All laps, anchorage lengths and covers shall follow the current national standards and the details on this drawing."


def _run(tmp_path, monkeypatch, *, reviewed=(), answer=ANSWER, kind="TEXT"):
    monkeypatch.setattr(process_artifacts, "APP_DATA_DIR", tmp_path / "app-data")
    files = []
    for name in ("first", "second", "third"):
        path = tmp_path / f"{name}.dxf"
        path.write_text(
            f"0\nSECTION\n2\nENTITIES\n0\n{kind}\n5\n41\n8\n0\n1\n{NOTE}\n0\nTEXT\n5\n42\n8\n0\n20\n90\n1\n平面图\n0\nENDSEC\n0\nEOF\n",
            encoding="utf-8",
        )
        files.append(SimpleNamespace(path=path, name=path.name, format="dxf"))
    sent: list[str] = []

    def translate(texts, glossary):
        sent.extend(texts)
        return TranslationResults(
            {text: answer if text == NOTE else "Plan" for text in texts},
            review_accepted={NOTE: "意思一致"} if sent.count(NOTE) in reviewed and NOTE in texts else {},
        )

    runner = CadTaskRunner(
        files=files, source_root=tmp_path, output_dir=tmp_path / "out", translator=translate,
        options=CadPipelineOptions(target_lang="en", source_lang="zh", display_mode="translation"),
    )
    runner.start()
    results = []
    while runner.needs_poll():
        message = runner.get_message(timeout=1)
        if hasattr(message, "file_results"):
            results = message.file_results
    return sent, results


def test_same_long_note_on_three_drawings_is_sent_once(tmp_path, monkeypatch):
    sent, results = _run(tmp_path, monkeypatch)
    assert sent.count(NOTE) == 1
    assert sent.count("平面图") == 3
    assert len(results) == 3
    for result in results:
        with open(result["output_path"], encoding="utf-8") as handle:
            assert ANSWER in handle.read()


def test_note_once_accepted_only_after_review_is_asked_on_every_drawing(tmp_path, monkeypatch):
    # 只有第 1 张带标记，第 2 张译得干净：第 3 张照样重新问，和中断后续译一样。
    sent, _results = _run(tmp_path, monkeypatch, reviewed=(1,))
    assert sent.count(NOTE) == 3


def test_note_that_loses_words_when_written_is_asked_again(tmp_path, monkeypatch):
    sent, _results = _run(tmp_path, monkeypatch, answer=ANSWER + " See \\Hall", kind="MTEXT")
    assert sent.count(NOTE) == 3
