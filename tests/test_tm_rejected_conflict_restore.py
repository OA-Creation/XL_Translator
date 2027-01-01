"""完整备份再恢复：已经「拒绝」的译法冲突不能又变回待处理。"""

from __future__ import annotations

from core import tm_manager


def test_rejected_conflict_stays_closed_after_restore(tmp_path, monkeypatch):
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()
    tm_manager.insert_manual_entry("甲方", "Maître d'ouvrage", "zh-fr")
    tm_manager.insert_manual_entry("乙方", "Titulaire", "zh-fr")
    tm_manager.insert_batch([("甲方", "Partie A"), ("乙方", "Partie B")], "zh-fr", 25, "model")
    rejected, waiting = tm_manager.list_conflict_candidates("zh-fr")
    assert tm_manager.resolve_conflict_candidate(rejected["id"], "reject")

    backup = tm_manager.get_full_export()
    tm_manager.clear_entries()
    tm_manager.import_entries(backup["entries"], "zh-fr", "overwrite", preserve_status=True)
    assert tm_manager.import_conflict_candidates(backup["conflict_candidates"]) == 2

    assert [row["candidate_target"] for row in tm_manager.list_conflict_candidates("zh-fr")] == [waiting["candidate_target"]]
