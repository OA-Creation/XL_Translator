"""Synthetic fixtures and scoring only. Real local OCR is opt-in."""

import pytest

from scripts.ocr_mixed import drawing, scan, score


@pytest.mark.parametrize(("language", "room"), [("ru", "ОФИС"), ("ko", "사무실")])
def test_drawings_and_scans(language, room):
    image, truth = drawing(language)
    assert {"会议室", room} <= {t["source_text"] for t in truth}
    assert {t["display_rotation"] for t in truth} == {0, 90, 270}
    perfect = {
        "labels": [13, 13],
        "numbers": [7, 7],
        "units": [3, 3],
        "rotated": [2, 2],
    }
    assert score(truth, truth) == perfect
    paper, scaled = scan(image, truth, 42)
    assert paper.tobytes() == scan(image, truth, 42)[0].tobytes()
    assert paper.tobytes() != scan(image, truth, 43)[0].tobytes()
    assert paper.size == (1350, 900)
    assert score(scaled, scaled) == perfect
    left = min(scaled, key=lambda t: t["display_box"][0])
    original = min(truth, key=lambda t: t["display_box"][0])
    # Left margin moves down when the sheet is skewed counterclockwise.
    assert left["display_box"][1] > original["display_box"][1] * 0.75 + 5


def label(text, x, rotation=0):
    return dict(
        source_text=text, display_box=[x, 0, x + 40, 20], display_rotation=rotation
    )


def test_numbers_and_units_are_local_to_each_cell():
    truth = [label("120 mm", 0), label("200 kg", 60)]
    assert score(truth, [label("200 kg", 0), label("120 mm", 60)])["numbers"] == [0, 2]
    wrong_units = score(truth, [label("120 kg", 0), label("200 mm", 60)])
    assert wrong_units["numbers"] == [2, 2]
    assert wrong_units["units"] == [0, 2]
    assert score(truth, [label("1120 mm", 0)])["numbers"] == [0, 2]


def test_missing_repeated_dimension_cannot_borrow_a_hit():
    truth = [label("3600", 0), label("3600", 60)]
    assert score(truth, truth[:1])["numbers"] == [1, 2]
    assert score(truth, [dict(truth[0], display_box=[0, 0, 100, 20])])["numbers"] == [
        0,
        2,
    ]


def test_rotated_fragments_follow_reading_direction():
    truth = [label("管道井", 0, 90), label("배관", 60, 270)]
    rows = [
        dict(label("井", 0), display_box=[0, 0, 40, 10]),
        dict(label("管道", 0), display_box=[0, 10, 40, 20]),
        label("배관", 60),
    ]
    assert score(truth, rows)["rotated"] == [2, 2]
    assert score(truth, [label("배관", 0), label("管道井", 60)])["rotated"] == [0, 2]
