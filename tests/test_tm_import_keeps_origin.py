"""单个语言对导出再导入：自动保存的词条仍是自动保存，不会变成到处采用的手动词条。"""

from __future__ import annotations

import pytest

from core import tm_manager
from core.tm_terms import TermIndex


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()


def test_exported_automatic_entries_stay_automatic():
    tm_manager.insert_batch([("安装完成后", "Après la pose")], "zh-fr", 25, "model")
    tm_manager.insert_manual_entry("甲方", "Client", "zh-fr")
    exported = tm_manager.get_all_entries_for_export("zh-fr")
    tm_manager.clear_entries()
    assert tm_manager.import_entries(exported, "zh-fr", "skip")["inserted"] == 2

    index = TermIndex.load("fr", lang_pairs=["zh-fr"])
    assert [hit.source for hit in index.scan("安装完成后请甲方验收")] == ["甲方"]
    assert index.resolve_whole({"安装完成后": ["zh-fr"]}, has_profile=False).hits == {"安装完成后": "Après la pose"}


def test_a_users_own_word_list_is_still_manual():
    rows = [{"source_text": "桥墩", "target_text": "pile"}, {"source_text": "梁", "target_text": "poutre", "word_type": "合同"}]
    tm_manager.import_entries(rows, "zh-fr", "skip")
    assert {row["word_type"] for row in tm_manager.get_all_entries_for_export("zh-fr")} == {"manual"}


def test_importing_an_old_export_does_not_lower_a_manual_entry():
    tm_manager.insert_manual_entry("甲方", "Client", "zh-fr")
    tm_manager.import_entries([{"source_text": "甲方", "target_text": "Client", "word_type": "auto"}], "zh-fr", "overwrite")
    assert tm_manager.find_entry("甲方", "zh-fr")["origin"] == "manual"
