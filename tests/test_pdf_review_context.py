from __future__ import annotations

import os
from unittest.mock import patch

from core.formats.pdf.pdf_vector.neighbours import review_contexts
from core.internal_switches import PAGE_REVIEW_CONTEXT, env_name
from core.translation_core.page_send import takes_review_contexts
from core.translation_core.user_flow import COLUMNS, STAGES, cell, flow_table


def _row(text: str, box: list[float], *, model_input: str | None = None) -> dict:
    return {
        "source_text": text,
        "model_input": model_input or text,
        "display_box": box,
        "display_rotation": 0,
        "origin": "native",
    }


def test_review_context_uses_nearby_geometry_and_omits_ambiguous_duplicate_labels() -> (
    None
):
    rows = [
        _row("Open", [90, 60, 130, 80]),
        _row("Valve", [40, 60, 82, 80]),
        _row("Mode", [90, 120, 130, 140]),
        _row("Manual", [40, 120, 84, 140]),
        _row("Mode", [500, 120, 540, 140]),
        _row("Auto", [545, 120, 580, 140]),
        _row("Outside", [500, 250, 560, 270]),
    ]
    labels = [rows[i] for i in (0, 2, 4)]
    contexts = review_contexts(rows, labels)
    assert "Open" in contexts
    assert "Valve" in contexts["Open"]
    assert "Outside" not in contexts["Open"]
    assert "Mode" not in contexts


def test_same_name_at_another_drawing_location_is_ambiguous_even_if_not_sent_for_translation() -> None:
    first = _row("Plan", [100, 100, 140, 120])
    neighbour = _row("Valve", [50, 100, 90, 120])
    duplicate = _row("Plan", [500, 400, 540, 420])
    assert review_contexts([first, neighbour, duplicate], [first]) == {}


def test_rotated_geometry_still_finds_the_same_annotation() -> None:
    rows = [
        {**_row("Xtra", [100, 100, 120, 150]), "display_rotation": 90},
        {**_row("Firebeam", [100, 50, 120, 90]), "display_rotation": 90},
    ]
    contexts = review_contexts(rows, [rows[0]])
    assert "Xtra" in contexts
    assert "Firebeam" in contexts["Xtra"]


def test_page_review_context_switch_is_off_and_is_shown_in_flow_table() -> None:
    assert not os.environ.get(env_name(PAGE_REVIEW_CONTEXT))
    step = next(step for stage in STAGES for step in stage.steps if "R3.2P" in step.ids)
    page_column = next(column for column in COLUMNS if column.key == "pdf_page")
    assert not cell(step, page_column)
    with patch.dict(os.environ, {env_name(PAGE_REVIEW_CONTEXT): "1"}):
        assert cell(step, page_column)
        table = flow_table()
    row = next(
        item
        for stage in table["stages"]
        for item in stage["steps"]
        if item["name"]["zh"] == step.name.zh
    )
    assert row["cells"][4]["state"] == "part"
    assert row["cells"][4]["text"]["zh"] == "只在复查时附上"


def test_old_callback_is_not_claimed_to_accept_review_contexts() -> None:
    def old_callback(texts, prompt):
        return {text: text for text in texts}

    def review_callback(texts, prompt, review_contexts=None):
        return {text: text for text in texts}

    assert not takes_review_contexts(old_callback)
    assert takes_review_contexts(review_callback)
    assert old_callback(["x"], "prompt") == {"x": "x"}


def test_switch_keeps_page_translation_prompt_unchanged_and_passes_context_to_callback() -> (
    None
):
    from core.formats.pdf.pdf_vector.classify import classify_and_translate

    def run(enabled: bool):
        calls = []
        rows = [
            _row("Plan", [100, 100, 150, 120]),
            _row("Valve", [40, 100, 90, 120]),
        ]

        def translate(texts, prompt, review_contexts=None):
            calls.append((prompt, review_contexts))
            return {text: "译文" for text in texts}

        with patch.dict(
            os.environ, {env_name(PAGE_REVIEW_CONTEXT): "1" if enabled else "0"}
        ):
            classify_and_translate(
                rows, translate=translate, source_lang="fr", target_lang="zh"
            )
        return calls

    off = run(False)
    on = run(True)
    assert off[0][0] == on[0][0]
    assert off[0][1] is None
    assert on[0][1] is not None
    assert "Valve" in on[0][1]["Plan"]


def test_translation_service_context_reaches_only_the_review_item() -> None:
    import json

    from core.engine_dispatcher import TranslationBatchRunStats, translate_texts

    class Engine:
        engine_name = "openai/fake-review-context"

        def __init__(self):
            self.reviews = []

        def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
            return {text: "Three floors in total" for text in texts}

        def chat(self, system, user):
            payload = json.loads(user)
            self.reviews.extend(payload["items"])
            return json.dumps(
                {
                    "results": [
                        {
                            "id": item["id"],
                            "verdict": "equivalent",
                            "reason": "same meaning",
                        }
                        for item in payload["items"]
                    ]
                }
            )

    source = "共3层"
    engine = Engine()
    translate_texts(
        [source],
        engine,
        "en",
        "SYSTEM",
        10,
        1,
        source_lang="zh",
        stats=TranslationBatchRunStats(),
        review_contexts={source: "同图邻文：楼层编号"},
    )
    assert len(engine.reviews) == 1
    assert engine.reviews[0]["context"] == "同图邻文：楼层编号"


def test_pdf_callback_wrappers_forward_review_context_and_keep_legacy_callbacks_working() -> (
    None
):
    from core.formats.pdf.pdf_image_translation import _InplacePageProgress, _with_stop

    class Runner:
        def _log(self, _level, _message):
            return None

        def _record_text_batch_counts(self, _retry_count, _reductions):
            return None

    received = []

    def callback(
        texts,
        prompt,
        request_callback=None,
        error_callback=None,
        stats=None,
        review_contexts=None,
    ):
        received.append(review_contexts)
        return {text: "translated" for text in texts}

    progress = _InplacePageProgress(
        Runner(),
        ("drawing.pdf", 1),
        total_pages=1,
        log=lambda *_args: None,
        batch_label="drawing.pdf",
    )
    wrapped = _with_stop(progress.wrap_translate(callback), lambda: False)
    assert takes_review_contexts(wrapped)
    wrapped(["Plan"], "unchanged prompt", review_contexts={"Plan": "same column"})
    assert received == [{"Plan": "same column"}]

    def old_callback(texts, prompt):
        return {text: "translated" for text in texts}

    legacy = _with_stop(progress.wrap_translate(old_callback), lambda: False)
    assert not takes_review_contexts(legacy)
    assert legacy(["Plan"], "unchanged prompt") == {"Plan": "translated"}
