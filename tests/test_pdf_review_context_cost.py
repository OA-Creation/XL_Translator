"""Indexed PDF review neighbours must match the general geometry rules."""

from unittest.mock import patch

from core.formats.pdf.pdf_vector import neighbours
from core.formats.pdf.pdf_vector.classify import classify_and_translate
from core.grid_context import COLUMN_STEPS, GridIndex, TextBox, aligned_places
from tests.test_pdf_review_context import _row


def test_dense_page_with_no_reviews_uses_local_candidates_and_indexed_columns(monkeypatch):
    rows = []
    for i in range(1000):
        x, y = (i % 20) * 95, (i // 20) * 28
        rows.append(_row(f"Porte {i}", [x, y, x + 70, y + 15]))
    calls = []

    def translate(texts, prompt, review_contexts=None):
        calls.append(review_contexts)
        return {t: "门 " + t.split()[-1] for t in texts}

    # Count work in the review path only. The first prompt uses a separate 60-label limit.
    original = neighbours.review_contexts
    distances = 0

    def counted(a, b):
        nonlocal distances
        distances += 1
        return near(a, b)

    near = neighbours._near

    def indexed(rows, labels):
        with patch.object(neighbours, "_near", counted), patch.object(GridIndex, "place", side_effect=AssertionError):
            return original(rows, labels)

    monkeypatch.setattr("core.formats.pdf.pdf_vector.classify.review_contexts", indexed)
    result = classify_and_translate(rows, translate=translate, source_lang="fr", target_lang="zh")
    assert result["decision"] == {"write": 1000}
    contexts, = calls
    assert len(contexts) == 1000 and "Porte 19」" in contexts["Porte 999"]
    assert distances <= 20 * len(rows)


def test_aligned_columns_match_grid_with_gaps_missing_cells_and_step_limit():
    boxes = [
        TextBox((i, j), f"Line {i}", x, i * 28, x + 70, i * 28 + 15)
        for i in range(COLUMN_STEPS + 12)
        for j, x in enumerate((0, 95, 190, 1300))
        if j != 1 or i not in range(12, 21)
    ]
    grid = GridIndex(boxes)
    assert aligned_places(boxes[::-1]) == {b.key: grid.place(b) for b in boxes}
    assert not aligned_places(boxes + [TextBox("other", "Other", 0, 0, 50, 15)])


def test_distance_ties_keep_page_order_with_tall_rotated_and_duplicate_labels():
    label = _row("Open", [0, 50, 50, 60])
    rows = [label, _row("Below", [0, 65, 50, 75]), _row("Above", [0, 35, 50, 45]),
            _row("Tall", [0, 80, 50, 110]), dict(_row("Other", [0, 50, 50, 60]), display_rotation=90)]
    text = neighbours.review_contexts(rows, [label])["Open"]
    assert "Tall / Below / Above" in text and "Other" not in text
    assert not neighbours.review_contexts(rows + [_row("Open", [300, 400, 350, 410])], [label])
