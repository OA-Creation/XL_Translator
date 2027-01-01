"""记忆库「导出 CSV」再导入：备注、采用方式、生效范围都要回来（用真实的界面函数）。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from core import tm_manager
from core.tm_import_parse import parse_import_file

LIBRARY = Path(__file__).resolve().parents[1] / "ui" / "src" / "views" / "library.ts"
SCRIPT = r"""
const fs = require("fs"); const { stripTypeScriptTypes } = require("module");
const source = fs.readFileSync(process.argv[1], "utf8");
const pick = (name) => source.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n\\}`))[0];
const code = ["csvCell", "toTmCsv", "tableEntries"].map(pick).join("\n");
const api = new Function(stripTypeScriptTypes(code) + "; return { toTmCsv, tableEntries };")();
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const output = input.table ? api.tableEntries(input.table, input.table.mapping) : api.toTmCsv(input.entries);
process.stdout.write(JSON.stringify(output));
"""


def ui(payload: dict) -> object:
    node = shutil.which("node")
    if node is None:
        pytest.skip("本机没有 node")
    done = subprocess.run(
        [node, "--no-warnings", "-e", SCRIPT, str(LIBRARY)],
        input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_export_writes_the_csv_text_with_one_bom():
    # 多一个 BOM，第一列就认不出是本软件导出的，采用方式和生效范围会丢。
    source = LIBRARY.read_text(encoding="utf-8")
    assert ".csv`, toTmCsv(list))" in source
    assert str(ui({"entries": []})).count("\ufeff") == 1


@pytest.mark.parametrize("extra_bom", ["", "\ufeff"])  # 旧版导出的文件开头有两个 BOM
def test_notes_usage_and_scope_survive_csv(tmp_path, monkeypatch, extra_bom):
    monkeypatch.setattr(tm_manager, "DB_PATH", tmp_path / "tm.db")
    monkeypatch.setattr(tm_manager, "BACKUPS_DIR", tmp_path / "backups")
    tm_manager.init_db()
    tm_manager.insert_manual_entry_detailed("甲", "A", "zh-fr", note="配电回路编号")
    tm_manager.insert_manual_entry_detailed("甲", "coupe-feu 2 h", "zh-fr", note="防火门的耐火等级")
    tm_manager.insert_manual_entry_detailed("甲方", "Maître d'ouvrage", "zh-fr")
    tm_manager.insert_manual_entry_detailed("甲方", "Client", "zh-fr", scope="ProjA")
    tm_manager.insert_manual_entry_detailed("甲方", "Administration", "zh-fr", scope="ProjB")
    tm_manager.insert_batch([("走廊", "Couloir")], "zh-fr", 25)
    tm_manager.insert_manual_entry_detailed("本页无正文", "(page blanche)", "zh-fr", usage="segment")

    def kept() -> list[tuple]:
        fields = ("source_text", "target_text", "note", "usage", "scope", "word_type")
        return sorted(tuple(row[f] for f in fields) for row in tm_manager.get_all_entries_for_export("zh-fr"))

    before = kept()
    csv = extra_bom + str(ui({"entries": tm_manager.get_all_entries_for_export("zh-fr")}))
    entries = ui({"table": parse_import_file("tm.csv", csv.encode("utf-8"), "zh-fr")})
    tm_manager.clear_entries()
    tm_manager.import_entries(entries, "zh-fr", "overwrite")
    assert kept() == before
    assert len(before) == 7


def test_scope_and_usage_columns_of_other_word_lists_are_left_alone():
    table = parse_import_file("list.csv", "Source,Translation,Scope,Usage\n梁,poutre,structure,masculin\n".encode(), "zh-fr")
    assert table["mapping"] == {"source": 0, "target": 1}
