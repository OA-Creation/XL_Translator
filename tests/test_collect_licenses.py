"""安装包里的第三方许可全文：收得到、相同的只印一次、没有许可文件的照样列名。"""

from __future__ import annotations

from scripts import collect_licenses


def test_license_files_are_found_in_a_package(tmp_path):
    (tmp_path / "LICENSE-MIT").write_text("mit text", encoding="utf-8")
    (tmp_path / "LICENSES").mkdir()
    (tmp_path / "LICENSES" / "Apache-2.0.txt").write_text("apache text", encoding="utf-8")
    (tmp_path / "lib.rs").write_text("code", encoding="utf-8")
    assert sorted(collect_licenses.license_texts(tmp_path)) == ["apache text", "mit text"]


def test_same_text_is_printed_once_and_missing_files_are_listed():
    text = collect_licenses.render([("a 1", "MIT", ["same"]), ("b 2", "MIT", ["same"]), ("c 3", "MPL-2.0", [])])
    assert text.count("same") == 1
    assert "a 1, b 2" in text
    assert "- c 3 | MPL-2.0 | the package carries no license file" in text
