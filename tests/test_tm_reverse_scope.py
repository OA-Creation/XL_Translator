"""「同步反向」：反向那条和正向的生效范围、采用方式一样，不顶掉、不删除别的范围在用的词条。"""
from __future__ import annotations

import pytest

from core import tm_manager


@pytest.fixture(autouse=True)
def _library(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()


def _add(source, target, pair, **options):
    return tm_manager.insert_manual_entry_detailed(source, target, pair, **options)


def _reverse(source, scope):
    return tm_manager.find_entry(source, "fr-zh", scope)


def test_reverse_entry_keeps_scope_and_usage() -> None:
    _add("甲方", "Client", "zh-fr", sync_reverse=True, usage="always", scope="项目A")
    found = _reverse("Client", "项目A")
    assert found is not None and (found["target"], found["usage"]) == ("甲方", "always")
    assert _reverse("Client", "") is None


def test_other_scopes_are_left_alone_on_create_and_edit() -> None:
    _add("Client", "客户", "fr-zh")
    _add("甲方", "Client", "zh-fr", sync_reverse=True, scope="项目A")
    assert (_reverse("Client", "") or {})["target"] == "客户"
    assert (_reverse("Client", "项目A") or {})["target"] == "甲方"
    assert tm_manager.list_conflict_candidates("fr-zh") == []

    _add("Acheteur", "甲方", "fr-zh")  # 对所有文件生效的一条，和项目里改掉的旧译法一样
    _add("甲方", "Acheteur", "zh-fr", sync_reverse=True, scope="项目B")
    entry = tm_manager.find_entry("甲方", "zh-fr", "项目B")
    assert entry is not None
    tm_manager.update_entry_full_detailed(entry["id"], "甲方", "Maître", sync_reverse=True)
    assert (_reverse("Acheteur", "") or {})["target"] == "甲方"
    assert (_reverse("Maître", "项目B") or {})["target"] == "甲方"


def test_plain_entry_still_syncs_for_every_file() -> None:
    _add("甲方", "Client", "zh-fr", sync_reverse=True)
    assert (_reverse("Client", "") or {})["target"] == "甲方"


def test_import_for_every_file_does_not_touch_a_project_entry() -> None:
    _add("Client", "客户", "fr-zh", scope="项目A")
    tm_manager.import_entries([{"source_text": "甲方", "target_text": "Client"}], "zh-fr", "overwrite", sync_reverse=True)
    assert (_reverse("Client", "") or {})["target"] == "甲方"
    assert (_reverse("Client", "项目A") or {})["target"] == "客户"


def test_bulk_update_keeps_the_scope() -> None:
    _add("甲方", "Client", "zh-fr", scope="项目A")
    entry = tm_manager.find_entry("甲方", "zh-fr", "项目A")
    assert entry is not None
    tm_manager.bulk_update_detailed([(entry["id"], "Maître")], sync_reverse=True)
    assert (_reverse("Maître", "项目A") or {})["target"] == "甲方"
    assert _reverse("Maître", "") is None


def test_import_without_a_scope_follows_the_entry_it_changes() -> None:
    _add("甲方", "Client", "zh-fr", scope="项目A")
    tm_manager.import_entries([{"source_text": "甲方", "target_text": "Maître"}], "zh-fr", "overwrite", sync_reverse=True)
    assert (_reverse("Maître", "项目A") or {})["target"] == "甲方"
    assert _reverse("Maître", "") is None


def test_changing_an_entry_with_a_note_keeps_the_plain_reverse() -> None:
    _add("甲方", "Client", "zh-fr")
    _add("Client", "甲方", "fr-zh")
    for target in ("Client", "Maître"):
        tm_manager.import_entries(
            [{"source_text": "甲方", "target_text": target, "note": "封面"}], "zh-fr", "overwrite", sync_reverse=True
        )
    assert (_reverse("Client", "") or {})["target"] == "甲方"
    with tm_manager._get_conn() as conn:
        noted = conn.execute("SELECT id FROM tm_entries WHERE note = '封面'").fetchone()["id"]
    for target in ("Client", "Patron"):
        tm_manager.bulk_update_detailed([(noted, target)], sync_reverse=True)
    assert (_reverse("Client", "") or {})["target"] == "甲方"
    assert _reverse("Patron", "") is None


def test_restoring_a_backup_keeps_what_it_just_restored() -> None:
    _add("甲方", "Client", "zh-fr")
    for pair, source, target in (("fr-zh", "Client", "甲方"), ("zh-fr", "甲方", "Maître")):
        tm_manager.import_entries(
            [{"source_text": source, "target_text": target, "word_type": "manual"}],
            pair, "overwrite", preserve_status=True,
        )
    assert (_reverse("Client", "") or {})["target"] == "甲方"


@pytest.mark.parametrize("imported", [True, False])
def test_reverse_follows_the_usage_the_entry_already_has(imported: bool) -> None:
    _add("甲方", "Client", "zh-fr", usage="segment")
    if imported:
        tm_manager.import_entries([{"source_text": "甲方", "target_text": "Maître"}], "zh-fr", "overwrite", sync_reverse=True)
    else:
        _add("甲方", "Maître", "zh-fr", sync_reverse=True)
    found = _reverse("Maître", "")
    assert found is not None and (found["target"], found["usage"]) == ("甲方", "segment")
