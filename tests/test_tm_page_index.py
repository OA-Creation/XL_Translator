"""Composite TM page index migration and query compatibility."""

from contextlib import closing
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from core import tm_manager as tm


PAIR = "zh-fr"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "tm.db"
    monkeypatch.setattr(tm, "DB_PATH", path)
    monkeypatch.setattr(tm, "BACKUPS_DIR", tmp_path / "backups")
    return path


def _rows(path: Path) -> dict[str, list[tuple[bytes, ...]]]:
    with closing(sqlite3.connect(path)) as conn:
        conn.text_factory = bytes
        tables = [row[0].decode() for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )]
        return {
            table: conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
            for table in tables
        }


def _old_indexes() -> tuple[str, ...]:
    return tuple(sql for sql in tm._INDEX_SQL if "idx_tm_page" not in sql)


def test_old_database_rows_survive_index_migration_and_old_code_reopens(db):
    old_indexes = _old_indexes()
    with patch.object(tm, "_INDEX_SQL", old_indexes):
        tm.init_db()
        with tm._get_conn() as conn:
            conn.executemany(
                "INSERT INTO tm_entries(source_text, source_hash, target_text, lang_pair, "
                "word_type, pinned, created_at, updated_at, last_used_at, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("旧日期", "h1", "old date", PAIR, "auto", 0,
                     "2020-1-2", "-0001-01-01 00:00:00", "", ""),
                    ("手工", "h2", "manual", PAIR, "manual", 1,
                     "2025-02-30 00:00:00", "2025-02-30 00:00:00", "garbage", "备注"),
                    ("异常", "h3", "odd", PAIR, "auto", 0,
                     "2025-01-01T00:00:00", "", "0000-01-01", ""),
                ],
            )
    before_rows = _rows(db)
    before_query = tm.search_entries(PAIR, page=1, page_size=2)
    shutil.copyfile(db, db.with_name("copy.db"))
    copied = db.with_name("copy.db")
    with patch.object(tm, "DB_PATH", copied):
        tm.init_db()
        after_query = tm.search_entries(PAIR, page=1, page_size=2)
    assert after_query == before_query
    assert _rows(copied) == before_rows
    with closing(sqlite3.connect(copied)) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_tm_page'"
        ).fetchone() == (1,)
    # A main-version opener with no new DDL still reads the migrated database.
    with patch.object(tm, "DB_PATH", copied), patch.object(tm, "_INDEX_SQL", old_indexes):
        tm.init_db()
        assert tm.search_entries(PAIR, page=1, page_size=2) == before_query


def test_index_is_idempotent_and_query_order_matches_without_index(db):
    tm.init_db()
    with tm._get_conn() as conn:
        for index in range(100):
            conn.execute(
                "INSERT INTO tm_entries(source_text, source_hash, target_text, lang_pair, "
                "word_type, updated_at) VALUES (?, ?, ?, ?, 'auto', ?)",
                (f"s{index}", f"h{index}", f"t{index}", PAIR, "2025-01-01 00:00:00"),
            )
    expected = tm.search_entries(PAIR, page=2, page_size=10)
    with tm._get_conn() as conn:
        conn.execute("DROP INDEX idx_tm_page")
    assert tm.search_entries(PAIR, page=2, page_size=10) == expected
    tm.init_db()
    tm.init_db()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='idx_tm_page'"
        ).fetchone()[0] == 1
