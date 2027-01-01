"""同一原文、不同生效范围的词条各存一条：一个项目里的修改不能顶掉别的项目在用的译法。"""

from __future__ import annotations

import sqlite3

import pytest

from core import tm_checkup, tm_manager
from core.review_edit import memory
from core.tm_terms import TermIndex

SHARED, PAIR = "Maître d'ouvrage", "zh-fr"


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()


def add(target: str, scope: str | None = "", **extra) -> tm_manager.TmWriteResult:
    return tm_manager.insert_manual_entry_detailed("甲方", target, PAIR, scope=scope, **extra)


def correct(target: str, path: str) -> int:
    return memory.remember([("甲方", target, path)], source_lang="zh", target_lang="fr", max_len=25)


def used_in(path: str, *, on_demand: bool = False) -> str | None:
    index = TermIndex.load("fr", lang_pairs=[PAIR], file_paths=[path], on_demand=on_demand)
    whole = index.resolve_whole({"甲方": [PAIR]}, has_profile=False).hits.get("甲方")
    in_sentence = [hit.expected for hit in index.scan("甲方负责验收") if hit.usage == "always"]
    assert in_sentence == ([whole] if whole else [])
    return whole


def rows() -> list[tuple[str, str]]:
    with sqlite3.connect(tm_manager.DB_PATH) as conn:
        return sorted(conn.execute("SELECT target_text, scope FROM tm_entries"))


@pytest.mark.parametrize("on_demand", [False, True])
def test_a_correction_in_one_project_keeps_the_shared_entry(monkeypatch, on_demand):
    monkeypatch.setattr(tm_manager, "ON_DEMAND_MIN_ROWS", 0)
    add(SHARED)
    for target in ("Client", "Donneur d'ordre"):
        assert correct(target, "/w/ProjB/b.docx") == 1
        assert used_in("/w/ProjB/b.docx", on_demand=on_demand) == target
        assert used_in("/w/ProjA/a.docx", on_demand=on_demand) == SHARED
    assert rows() == [("Donneur d'ordre", "ProjB"), (SHARED, "")]


def test_a_pinned_shared_entry_is_kept_too():
    add(SHARED)
    tm_manager.pin_entry(int(str(tm_manager.find_entry("甲方", PAIR)["id"])))
    assert correct("Client", "/w/ProjB/b.docx") == 1
    assert rows() == [("Client", "ProjB"), (SHARED, "")]


def test_two_projects_and_all_files_each_have_their_own():
    add("Client", "ProjA")
    add("MOA", "ProjB")
    add(SHARED)
    assert [used_in(f"/w/{name}/x.docx") for name in ("ProjA", "ProjB", "ProjC")] == ["Client", "MOA", SHARED]
    assert tm_manager.lookup_batch(["甲方"], PAIR) == {"甲方": SHARED}


def test_the_same_translation_is_not_stored_twice_or_narrowed():
    add(SHARED)
    assert correct(SHARED, "/w/ProjB/b.docx") == 1
    assert rows() == [(SHARED, "")]


def test_an_automatic_entry_is_still_replaced():
    tm_manager.insert_batch([("甲方", "Partie A")], PAIR, 25, "model")
    correct("Client", "/w/ProjB/b.docx")
    assert rows() == [("Client", "ProjB")]


def test_an_automatic_entry_with_the_same_translation_is_not_narrowed():
    tm_manager.insert_batch([("甲方", "Client")], PAIR, 25, "model")
    correct("Client", "/w/ProjB/b.docx")
    correct("MOA", "/w/ProjC/c.docx")
    assert rows() == [("Client", "ProjB"), ("MOA", "ProjC")]
    assert used_in("/w/ProjB/b.docx") == "Client"


def test_headers_follow_the_scope_of_their_file():
    add(SHARED)
    add("Client", "ProjB")
    for path, target in (("/w/ProjB/b.docx", "Client"), ("/w/ProjA/a.docx", SHARED)):
        assert tm_manager.lookup_batch(["甲方"], PAIR, file_paths=[path]) == {"甲方": target}


def test_an_import_keeps_the_scope_while_the_old_layout_is_still_there(monkeypatch):
    monkeypatch.setattr(tm_manager, "entries_layout_supports_notes", lambda: False)
    entry = {"source_text": "甲方", "target_text": "Client", "scope": "ProjA"}
    tm_manager.import_entries([entry], PAIR, "skip")
    assert rows() == [("Client", "ProjA")]


def test_a_long_sentence_still_updates_its_entry():
    add("old", "ProjB")
    memory.remember([("甲方", "new", "/w/ProjB/b.docx")], source_lang="zh", target_lang="fr", max_len=1)
    assert rows() == [("new", "ProjB")]


def test_export_and_import_keep_every_scope():
    add(SHARED)
    add("Client", "ProjA")
    backup = tm_manager.get_full_export()["entries"]
    for mode in ("overwrite", "skip"):
        tm_manager.import_entries(backup, PAIR, mode, preserve_status=True)
        assert rows() == [("Client", "ProjA"), (SHARED, "")]
    tm_manager.clear_entries()
    assert tm_manager.import_entries(backup, PAIR, "skip")["inserted"] == 2
    assert rows() == [("Client", "ProjA"), (SHARED, "")]


def test_a_word_list_without_scopes_updates_the_shared_entry():
    add(SHARED)
    add("Client", "ProjA")
    tm_manager.import_entries([{"source_text": "甲方", "target_text": "MOA"}], PAIR, "overwrite")
    assert rows() == [("Client", "ProjA"), ("MOA", "")]


def test_changing_a_scope_onto_another_entry_is_refused():
    add(SHARED)
    add("Client", "ProjA")
    entry = tm_manager.find_entry("甲方", PAIR, "ProjA")
    result = tm_manager.update_entry_full_detailed(int(str(entry["id"])), "甲方", "Client", scope="")
    assert result.status == "conflict"
    with tm_manager._get_conn() as conn:
        row = tm_manager._fetch_entry(conn, int(str(entry["id"])))
        finding = {"action": tm_checkup.ACTION_FIX_SCOPE, "new_json": '{"scope": ""}'}
        assert tm_checkup._execute(conn, finding, row)[0] == "conflict"
    assert rows() == [("Client", "ProjA"), (SHARED, "")]


def test_a_library_from_the_last_version_opens_with_every_entry_and_goes_back(tmp_path):
    add(SHARED)
    last_version = "CREATE UNIQUE INDEX IF NOT EXISTS idx_hash_lang_note ON tm_entries(source_hash, lang_pair, note)"
    with sqlite3.connect(tm_manager.DB_PATH) as conn:
        conn.execute("DROP INDEX idx_hash_lang_note_scope")
        conn.execute("DROP INDEX idx_hash_lang_note")
        conn.execute(last_version)
        before = conn.execute("SELECT * FROM tm_entries").fetchall()
    tm_manager.init_db()
    with sqlite3.connect(tm_manager.DB_PATH) as conn:
        assert conn.execute("SELECT * FROM tm_entries").fetchall() == before
    add("Client", "ProjA")
    with sqlite3.connect(tm_manager.DB_PATH) as conn:
        conn.execute(last_version)  # 上一版打开时执行的语句：同名索引已在，什么都不做
    tm_manager.init_db()
    assert rows() == [("Client", "ProjA"), (SHARED, "")]
