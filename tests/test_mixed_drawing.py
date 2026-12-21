"""Synthetic fixtures and scoring only. Real local OCR is opt-in."""

import sys

import pytest

from scripts import ocr_mixed
from scripts.ocr_mixed import drawing, scan, score


def test_guard_runs_before_install(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "native"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    protected = tmp_path / "Library/Application Support/Translator"
    monkeypatch.setattr(
        ocr_mixed.bench, "_install", lambda _: pytest.fail("installer reached")
    )
    for value in (
        "",
        "~/Library/Application Support/Translator",
        str(protected),
        str(protected / "plugins"),
        str(tmp_path / "native/Translator/plugins"),
    ):
        monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", value)
        with pytest.raises(SystemExit, match="temporary directory"):
            ocr_mixed.main()
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "isolated"))
    ocr_mixed.check_app_data_dir()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Directory symlinks require Windows privileges"
)
def test_guard_resolves_both_directory_links(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    protected = tmp_path / "Library/Application Support/Translator"
    protected.parent.mkdir(parents=True)
    target = tmp_path / "storage"
    target.mkdir()
    protected.symlink_to(target, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(alias / "plugins"))
    with pytest.raises(SystemExit, match="temporary directory"):
        ocr_mixed.check_app_data_dir()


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
    swapped = score(truth, [label("200 kg", 0), label("120 mm", 60)])
    assert swapped["numbers"] == swapped["labels"] == [0, 2]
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


def test_offset_fragments_in_right_dimension_with_left_missing():
    truth = [
        label("3600", 0),
        dict(label("3600", 0), display_box=[973.5, 43.7, 1043.4, 87.4]),
    ]
    rows = [
        dict(label("00", 0), display_box=[1010, 49, 1041, 79]),
        dict(label("36", 0), display_box=[975, 51, 1007, 79]),
    ]
    assert score(truth, rows) == {"labels": [1, 2], "numbers": [1, 2]}


def test_rotated_fragments_follow_reading_direction():
    truth = [label("管道井", 0, 90), label("배관", 60, 270)]
    rows = [
        dict(label("井", 0), display_box=[0, 0, 40, 10]),
        dict(label("管道", 0), display_box=[0, 10, 40, 20]),
        dict(label("관", 60), display_box=[60, 10, 100, 20]),
        dict(label("배", 60), display_box=[60, 0, 100, 10]),
    ]
    assert score(truth, rows)["rotated"] == [2, 2]
    assert score(truth, [label("배관", 0), label("管道井", 60)])["rotated"] == [0, 2]
