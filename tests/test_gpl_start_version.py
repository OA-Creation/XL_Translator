"""从哪个版本起按 GPL-3.0 发布：只填一处，没填好不能打标签，发布说明必须写明。"""

from __future__ import annotations

from scripts import check_release_notes, gpl_start_version


def test_readmes_match_the_one_place():
    assert gpl_start_version.problems() == []


def test_release_is_refused_until_the_version_is_filled_in(tmp_path):
    def write(version):
        for name, sentence in gpl_start_version.sentences(version).items():
            (tmp_path / name).write_text(f"x <!-- gpl-start -->{sentence}<!-- /gpl-start --> y", encoding="utf-8")

    write("")
    assert len(gpl_start_version.problems("12.0.0", start="", root=tmp_path)) == 1
    assert len(gpl_start_version.problems("12.0.0", start="12.0.0", root=tmp_path)) == 2  # README 没跟着改
    write("12.0.0")
    assert gpl_start_version.problems("12.0.0", start="12.0.0", root=tmp_path) == []
    assert gpl_start_version.problems("12.0.1", start="12.0.0", root=tmp_path) == []
    assert len(gpl_start_version.problems("11.9.0", start="12.0.0", root=tmp_path)) == 1


def test_notes_of_the_first_gpl_version_state_the_change(monkeypatch):
    monkeypatch.setattr(check_release_notes, "START_VERSION", "12.0.0")
    names = " ".join(check_release_notes.expected_asset_names("12.0.0", "formal-release"))
    plain = f"## 中文\n{names}\n## English\n{names}"
    stated = plain.replace("## 中文", "## 中文\nGPL-3.0，更早的版本仍是 MIT").replace("## English", "## English\nGPL-3.0; MIT before")
    assert len(check_release_notes.notes_errors(plain, "12.0.0", "formal-release")) == 2
    assert check_release_notes.notes_errors(stated, "12.0.0", "formal-release") == []
