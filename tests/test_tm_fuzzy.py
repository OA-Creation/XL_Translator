"""记忆库相似句当参考（core.tm_fuzzy，开关 tm_fuzzy_examples）。"""

from __future__ import annotations

from core.prompt_cache import append_batch_block
from core.tm_fuzzy import FuzzyExampleEngine, FuzzyMemory, FuzzyRow, build_block, normalize, pick_examples


def _row(source: str, target: str, *, manual: bool = False, pair: str = "zh-en") -> FuzzyRow:
    return FuzzyRow(source, target, pair, manual, normalize(source))


MEMORY_ROWS = [
    _row("混凝土浇筑完成后应养护不少于 7 天。", "Concrete shall be cured for at least 7 days after placing."),
    _row("混凝土浇筑完成后应养护不少于 14 天。", "After placing, concrete shall be cured for not less than 14 days.", manual=True),
    _row("钢筋保护层厚度不得小于 30 mm。", "The concrete cover shall not be less than 30 mm."),
    _row("混凝土浇筑完成后应养护不少于 10 天。", "Le béton doit être conservé au moins 10 jours.", pair="zh-fr"),
    _row("短句", "short"),
]


class _Recorder:
    engine_name = "fake"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.prompts.append(system_prompt)
        return list(texts)


def test_find_similar_prefers_hand_maintained_and_skips_other_pairs_and_exact():
    memory = FuzzyMemory(MEMORY_ROWS)
    assert len(memory) == 4  # 「短句」太短，不进
    found = memory.find("混凝土浇筑完成后应养护不少于 21 天。", ["zh-en"], limit=2, threshold=0.6)
    assert [row.target for row, _ in found] == [MEMORY_ROWS[1].target, MEMORY_ROWS[0].target]
    assert all(row.lang_pair == "zh-en" for row, _ in found)
    # 整句相同的不当参考（由整句复用处理）
    same = memory.find("钢筋保护层厚度不得小于 30 mm。", ["zh-en"], limit=2, threshold=0.6)
    assert same == []


def test_threshold_and_unrelated_sentence():
    memory = FuzzyMemory(MEMORY_ROWS)
    assert memory.find("配电柜应可靠接地，接地电阻不大于 4 欧姆。", ["zh-en"], limit=2, threshold=0.6) == []
    assert memory.find("混凝土浇筑完成后应养护不少于 21 天。", ["zh-en"], limit=2, threshold=0.99) == []


def test_batch_limit_and_block_text():
    memory = FuzzyMemory(MEMORY_ROWS)
    texts = ["混凝土浇筑完成后应养护不少于 21 天。", "钢筋保护层厚度不得小于 35 mm。"]
    examples = pick_examples(memory, texts, {t: ["zh-en"] for t in texts}, threshold=0.6, limit_text=2, limit_batch=2)
    assert len(examples) == 2
    block = build_block(examples)
    assert "用户改过" in block and "不要照抄" in block
    assert build_block([]) == ""


def test_engine_appends_block_only_when_examples_found():
    inner = _Recorder()
    memory = FuzzyMemory(MEMORY_ROWS)
    texts = ["混凝土浇筑完成后应养护不少于 21 天。", "无关的一句话，写在这里凑够长度。"]
    engine = FuzzyExampleEngine(inner, memory, {t: {"zh-en"} for t in texts})
    engine.translate_batch(texts, "en", "SYSTEM")
    assert inner.prompts[-1].startswith("SYSTEM") and "养护不少于 14 天" in inner.prompts[-1]
    assert inner.prompts[-1] == append_batch_block("SYSTEM", build_block(pick_examples(
        memory, texts, {t: ["zh-en"] for t in texts})))
    engine.translate_batch(["无关的一句话，写在这里凑够长度。"], "en", "SYSTEM")
    assert inner.prompts[-1] == "SYSTEM"
    assert engine.stats == {"requests": 2, "with_examples": 1, "examples": 2, "manual": 1}


def test_session_wrap_unchanged_when_switch_off(monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TRANSLATOR_SWITCH_TM_FUZZY_EXAMPLES", raising=False)
    from core.term_session import TaskTermSession

    session = TaskTermSession(None, target_lang="en", smart_mode=False)
    session._load_fuzzy({"zh-en"})  # noqa: SLF001
    assert session.fuzzy is None
    inner = _Recorder()
    assert session.wrap(inner) is inner


def test_load_reads_sentences_from_memory(monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path))

    from core import tm_manager

    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    tm_manager.init_db()
    tm_manager.insert_batch([(MEMORY_ROWS[0].source, MEMORY_ROWS[0].target)], "zh-en", 25, "test")
    tm_manager.insert_manual_entry_detailed(
        MEMORY_ROWS[1].source, MEMORY_ROWS[1].target, "zh-en", usage=tm_manager.USAGE_SEGMENT
    )
    tm_manager.insert_manual_entry_detailed("混凝土浇筑完成后应养护不少于 3 天。", "x", "zh-en", note="冬季施工")
    memory = FuzzyMemory.load(["zh-en"])
    assert sorted((row.manual, row.target) for row in memory.rows) == [
        (False, MEMORY_ROWS[0].target),
        (True, MEMORY_ROWS[1].target),
    ]


def test_same_second_fuzzy_rows_keep_id_order_with_experimental_index(monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path))
    from core import tm_manager

    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    tm_manager.init_db()
    with tm_manager._get_conn() as conn:
        conn.executemany(
            "INSERT INTO tm_entries (source_text, source_hash, target_text, lang_pair, word_type, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("模拟车间设备编号1", "a", "设备一", "zh-fr", tm_manager.AUTO_WORD_TYPE, "2026-01-01 00:00:00"),
                ("模拟车间设备编号2", "b", "设备二", "zh-fr", tm_manager.AUTO_WORD_TYPE, "2026-01-01 00:00:00"),
            ],
        )
    assert [row.target for row in FuzzyMemory.load(["zh-fr"]).rows] == ["设备一", "设备二"]
    with tm_manager._get_conn() as conn:
        conn.execute(
            "CREATE INDEX idx_experimental_tm_updated "
            "ON tm_entries(lang_pair, updated_at DESC, id DESC)"
        )
    assert [row.target for row in FuzzyMemory.load(["zh-fr"]).rows] == ["设备一", "设备二"]


def test_same_second_task_terms_keep_id_order_with_experimental_index(monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path))
    from core import tm_manager

    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    tm_manager.init_db()
    with tm_manager._get_conn() as conn:
        conn.executemany(
            "INSERT INTO tm_entries (source_text, source_hash, target_text, lang_pair, word_type, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("阀门", "a", "vanne (管道)", "zh-fr", tm_manager.MANUAL_WORD_TYPE, "2026-01-01 00:00:00"),
                ("阀门", "b", "soupape (发动机)", "zh-fr", tm_manager.MANUAL_WORD_TYPE, "2026-01-01 00:00:00"),
            ],
        )
    expected = ["vanne (管道)", "soupape (发动机)"]
    assert [row["target_text"] for row in tm_manager.list_entries_for_target("fr", ["zh-fr"])] == expected
    with tm_manager._get_conn() as conn:
        conn.execute(
            "CREATE INDEX idx_experimental_tm_updated "
            "ON tm_entries(lang_pair, updated_at DESC, id DESC)"
        )
    assert [row["target_text"] for row in tm_manager.list_entries_for_target("fr", ["zh-fr"])] == expected


def test_old_database_double_hash_hit_keeps_current_unanalyzed_choice(monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path))
    from core import tm_manager

    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    tm_manager.init_db()
    with tm_manager._get_conn() as conn:
        conn.executemany(
            "INSERT INTO tm_entries (source_text, source_hash, target_text, lang_pair, word_type, note) "
            "VALUES (?, ?, ?, ?, ?, '')",
            [
                ("AA BB", tm_manager._make_hash("AA BB", "zh-fr"), "single", "zh-fr", tm_manager.AUTO_WORD_TYPE),
                ("AA\nBB", tm_manager._make_hash("AA\nBB", "zh-fr"), "multi", "zh-fr", tm_manager.AUTO_WORD_TYPE),
            ],
        )
    assert tm_manager.lookup_batch(["AA\r\nBB"], "zh-fr") == {"AA\r\nBB": "multi"}
