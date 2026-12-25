#!/usr/bin/env python3
"""升级检查：旧版代码造一套合成数据 → 新版打开 → 退回旧版 → 再升级。可重跑。

    python3.11 upgrade_check.py --repo <仓库> --new origin/main --python <装好依赖的 python3.11> --out <结果文件夹>

- 每个版本用自己的 git worktree 和自己的进程，HOME 和 TRANSLATOR_APP_DATA_DIR 都指向临时目录，
  不碰本机真实数据。假模型，不联网。密钥是写死的占位字串。
- --python 指的环境：requirements.txt + requirements-test.txt（按 constraints-release-py311.txt）+ ezdxf。
- 数据检查固定 PYTHONHASHSEED=0，只看数据能不能接上；「关掉重开再写回」单独用随机种子跑，和真实启动一样。
- 三个旧版各一套数据，互不影响，同时跑。退出码 0 = 没有失败项。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

OLD_VERSIONS = ("v11.4.2", "v11.2.0", "v11.0.0")
SEEDED_HISTORY = 350  # 旧版自己只留最近 200 条
KEYS = {"openai": "sk-upgrade-check-placeholder-openai", "deepseek": "sk-upgrade-check-placeholder-deepseek"}
CONNECTION_KEY = "sk-upgrade-check-placeholder-connection"
LONG = "模块由镀锌钢管横杆、竖向栏杆以及顶部扶手组成，安装时按照图纸要求固定在混凝土墙上。"


# ───────────────────────── 在某个版本的代码里跑的部分 ─────────────────────────
def fake(text: str, target_lang: str = "en") -> str:
    number = zlib.crc32(text.encode()) % 100000
    return f"译文第{number}号" if str(target_lang).startswith("zh") else f"Text {number}"


class FakeEngine:
    engine_name = "fake"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        return {text: fake(text, target_lang) for text in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        return [TranslationLanguageResult(t, fake(t, target_lang), source_lang="zh", target_lang=target_lang) for t in texts]

    def chat(self, system: str, user: str) -> str:
        raise NotImplementedError


def _app_client(stack):
    from unittest.mock import patch

    from core.api_config_check import ApiConfigCheckResult

    ok, engine = ApiConfigCheckResult(ok=True), FakeEngine()
    for target, value in (
        ("api.surfaces.base.check_translation_api_config", ok),
        ("core.task_runner.check_translation_api_config", ok),
        ("core.task_runner.build_engine", engine),
        ("core.task_runner.resolve_effective_model_config", object()),
        ("core.word_task_runner.check_translation_api_config", ok),
        ("core.word_task_runner.build_engine", engine),
        ("core.word_task_runner.resolve_effective_model_config", object()),
        ("core.engine_dispatcher.build_role_engine", engine),
        ("core.full_review_step.run_step", None),
    ):
        stack.enter_context(patch(target, return_value=value))
    from fastapi.testclient import TestClient

    from api.app import create_app

    return stack.enter_context(TestClient(create_app()))


def _make_docx(path: Path) -> None:
    from docx import Document

    document = Document()
    document.add_heading("第一章 总则", 1)
    document.add_paragraph("钢筋混凝土结构")
    document.add_paragraph(LONG)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "栏杆"
    table.cell(0, 1).text = LONG
    document.save(path)


def _make_xlsx(path: Path) -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "清单"
    sheet["A1"], sheet["A2"], sheet["B2"] = "钢筋混凝土", "栏杆", "扶手"
    workbook.save(path)


def _make_pdf(path: Path) -> None:
    """两页图纸大小的矢量 PDF：走原位替换，不需要图像模型和外部组件。"""
    import fitz

    document = fitz.open()
    for number in (1, 2):
        page = document.new_page(width=1191, height=842)
        for line, text in enumerate(("Plan de toiture", f"Zone nord niveau {number}", "Mur coupe feu une heure", "Garde corps en acier")):
            page.insert_text((90, 120 + 80 * line), text, fontsize=18, fontname="helv")
    document.save(path)


def _make_dxf(path: Path) -> None:
    import ezdxf

    drawing = ezdxf.new()
    for line, text in enumerate(("钢筋混凝土", "栏杆", "屋面平面图")):
        drawing.modelspace().add_text(text, dxfattribs={"height": 3, "insert": (0, line * 40)})
    drawing.saveas(path)


SAME_NAMES = {"s1": "第一份文件里的说明", "s2": "第二份文件里的要求"}  # 两个子文件夹，文件同名


def _make_same_names(root: Path, suffix: str) -> list[Path]:
    paths = []
    for folder, text in SAME_NAMES.items():
        path = root / folder / f"n{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if suffix == ".docx":
            from docx import Document

            document = Document()
            document.add_paragraph("防火门")
            document.add_paragraph(text)
            document.save(path)
        else:
            from openpyxl import Workbook

            workbook = Workbook()
            workbook.active.append(["防火门"])
            workbook.active.append([text])
            workbook.save(path)
        paths.append(path)
    return paths


def _same_names_ok(task_id: str, edited: str) -> bool:
    """每份成品里只有自己的译文，改过的那句也写进去了。"""
    from core.review_edit import store

    texts = [_file_text(Path(item["output_path"])) for item in store.load_ledger(task_id)["files"]]
    own = [[folder for folder, source in SAME_NAMES.items() if fake(source) in text] for text in texts]
    return sorted(own) == [[folder] for folder in sorted(SAME_NAMES)] and any(edited in text for text in texts)


def _run_task(client, surface: str, path: Path, selected: list[Path] | None = None) -> dict:
    response = client.post(
        "/api/tasks",
        json={"surface": surface, "source_path": str(path), "selected_paths": [str(item) for item in (selected or [path])],
              "target_lang": "zh" if surface == "pdf" else "en"},
    )
    assert response.status_code < 300, response.text
    task_id = response.json()["task_id"]
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        status = client.get(f"/api/tasks/{task_id}").json()
        if status.get("terminal"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"{surface} 任务没有结束")


def _cad_page(client, task_id: str) -> dict:
    response = client.get(f"/api/tasks/{task_id}/cad-review")
    assert response.status_code == 200, response.text
    return response.json()


def _cad_edit(client, task_id: str, source: str, value: str) -> None:
    key = _cad_page(client, task_id)["files"][0]["key"]
    response = client.put(f"/api/tasks/{task_id}/cad-review/edits", json={"file": key, "edits": {source: value}})
    assert response.status_code == 200, response.text


def _cad_rewrite(client, task_id: str) -> dict:
    files = [item["key"] for item in _cad_page(client, task_id)["files"]]
    response = client.post(f"/api/tasks/{task_id}/cad-review/rewrite", json={"files": files})
    assert response.status_code == 200, response.text
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = _cad_page(client, task_id)["rewrite"]
        if not state.get("active"):
            return state
        time.sleep(0.05)
    raise AssertionError("图纸写回没有结束")


def _cad_text(root: Path) -> str:
    import ezdxf

    # 太宽会按词换行，换行当空格看
    return "\n".join(
        entity.dxf.text if entity.dxftype() == "TEXT" else " ".join(entity.plain_text().split())
        for path in root.rglob("q_*.dxf") for entity in ezdxf.readfile(path).modelspace().query("TEXT MTEXT")
    )


def _review(client, task_id: str) -> dict | None:
    response = client.get(f"/api/tasks/{task_id}/review-edit")
    return response.json() if response.status_code == 200 else None


KEPT_EDIT = {"k.docx": (LONG, "Edited by hand, then confirmed."), "k.pdf": ("Plan de toiture", "手改后确认的屋面图")}


def _update_if_needed(client, task_id: str) -> str:
    """点更新；没有要写的修改时软件会拒绝，也算正常。返回空字串 = 没出错。"""
    if client.post(f"/api/tasks/{task_id}/review-edit/rewrite").status_code != 200:
        return "" if _review(client, task_id)["totals"]["pending"] == 0 else "有待写回的修改，但更新被拒绝"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = _review(client, task_id)["rewrite"]
        if not state.get("active"):
            return "" if state.get("ok") else str(state.get("message"))
        time.sleep(0.05)
    raise AssertionError("写回没有结束")


def _edit(client, task_id: str, source: str, value: str | None) -> None:
    """value 为 None = 点「没问题」。"""
    page = _review(client, task_id)
    assert page is not None, "复核页打不开"
    for file in page["files"]:
        for row in file["rows"]:
            if row["source"] == source:
                response = client.put(
                    f"/api/tasks/{task_id}/review-edit/edits",
                    json={"file": file["key"], "key": row["key"], **({"confirm": True} if value is None else {"value": value})},
                )
                assert response.status_code == 200, response.text
                return
    raise AssertionError(f"复核页里没有「{source}」")


def _rewrite(client, task_id: str) -> dict:
    response = client.post(f"/api/tasks/{task_id}/review-edit/rewrite")
    assert response.status_code == 200, response.text
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = _review(client, task_id)["rewrite"]
        if not state.get("active"):
            return state
        time.sleep(0.05)
    raise AssertionError("写回没有结束")


def _output_text(task_id: str) -> str:
    """任务成品里的文字（按台账里的成品路径找）。"""
    from core.review_edit import store

    return _file_text(Path(store.load_ledger(task_id)["files"][0]["output_path"]))


def _file_text(path: Path) -> str:
    if path.suffix == ".pdf":
        import fitz

        with fitz.open(path) as document:
            return "\n".join(page.get_text() for page in document)
    if path.suffix == ".xlsx":
        from openpyxl import load_workbook

        return "\n".join(str(c.value or "") for ws in load_workbook(path) for row in ws.iter_rows() for c in row)
    from docx import Document

    document = Document(str(path))
    cells = [c.text for t in document.tables for r in t.rows for c in r.cells]
    return "\n".join([p.text for p in document.paragraphs] + cells)


def _record(index: int, prefix: str, state: str = "done") -> dict:
    now = time.time() - 86400 * 30 + index * 60
    return {
        "task_id": f"{prefix}{index:05d}", "surface": "word", "source_label": f"合成文件 {index}.docx", "state": state,
        "terminal": state not in {"running", "queued"}, "created_at": now, "updated_at": now, "model_snapshot": {},
        "task_snapshot": {}, "logs": [{"level": "info", "message": f"第 {index} 条"}], "progress": {},
        "stop_requested": False, "result": {"files": []},
    }


def _add_history(count: int, prefix: str, start: int = 0) -> None:
    from core.task_history import TaskHistoryStore

    history = TaskHistoryStore()
    for index in range(start, start + count):
        history.upsert(_record(index, prefix), write=False)
    history.flush()


def _add_running_record() -> None:
    from core.task_history import TaskHistoryStore

    record = _record(0, "running")
    record["state"], record["terminal"] = "running", False
    record["created_at"] = record["updated_at"] = time.time()
    TaskHistoryStore().upsert(record)


def _snapshot(client) -> dict:
    """界面能看到的数据：设置、密钥、历史、记忆库、健康提示。"""
    import settings as app_settings
    from core import tm_manager

    loaded = app_settings.load_settings()
    recent = client.get("/api/tasks").json()["recent"]
    entries = tm_manager.get_full_export()
    rows = entries.get("entries") if isinstance(entries, dict) else None
    archive = Path(app_settings.APP_DATA_DIR) / "task_history_archive.db"
    history_file = Path(app_settings.APP_DATA_DIR) / "task_history.json"
    return {
        "settings": loaded.model_dump(mode="json"),
        "keys": {
            **{name: app_settings.get_key(name) for name in KEYS},
            "connection": app_settings.get_connection_scoped_key(_connection_id(loaded)),
        },
        "history_ids": [item["task_id"] for item in recent],
        "history_states": {item["task_id"]: item["state"] for item in recent if item["task_id"].startswith("running")},
        "history_file_records": len(app_settings.json.loads(history_file.read_text("utf-8"))["tasks"])
        if history_file.exists() and '"tasks"' in history_file.read_text("utf-8")[:200000] else None,
        "archive": archive.exists(),
        "tm_count": tm_manager.count_entries(),
        "tm": sorted(
            [str(r.get("source_text")), str(r.get("target_text")), str(r.get("lang_pair")), int(r.get("pinned") or 0),
             str(r.get("note") or "")]
            for r in (rows or [])
        ),
        "health": client.get("/api/data/health").json(),
    }


def _connection_id(loaded) -> str:
    return loaded.engine.connections[0].id if loaded.engine.connections else ""


def _archived_ids() -> list[str]:
    """归档里的任务编号（归档还没接上时为空）。只读打开。"""
    import sqlite3

    import settings as app_settings

    path = Path(app_settings.APP_DATA_DIR) / "task_history_archive.db"
    if not path.exists():
        return []
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
        table = connection.execute(
            "SELECT m.name FROM sqlite_master m JOIN pragma_table_info(m.name) c "
            "WHERE m.type='table' AND c.name='task_id' LIMIT 1"
        ).fetchone()
        return [row[0] for row in connection.execute(f'SELECT task_id FROM "{table[0]}"')] if table else []


def phase_seed(client, state: dict, root: Path) -> dict:
    import settings as app_settings
    from core import tm_manager

    loaded = app_settings.load_settings()
    loaded.target_lang = "fr"
    loaded.custom_prompt = "升级检查：保留这句自定义要求"
    loaded.engine.mode = "cloud"
    loaded.engine.cloud_provider = "deepseek"
    loaded.engine.cloud_model = "deepseek-flash"
    loaded.appearance.theme = "dark"
    loaded.appearance.ui_language = "fr"
    image = loaded.image_model_role  # 图纸 PDF 走原位替换，用不到它，但没填就不让开始
    image.source_role, image.cloud_provider, image.cloud_model = "independent", "custom_openai", "image-model"
    image.cloud_base_url, image.connections = "https://images.invalid/v1", []
    loaded.rate.excel.concurrency = 7
    loaded.pdf.page_retry_attempts = 2
    loaded.engine.connections = []
    app_settings.save_settings(app_settings.AppSettings(**loaded.model_dump()))
    for name, value in KEYS.items():
        app_settings.save_key(name, value)
    app_settings.save_key("custom_openai", "sk-upgrade-check-placeholder-image", "https://images.invalid/v1")
    app_settings.save_connection_key(_connection_id(app_settings.load_settings()), CONNECTION_KEY)

    for index in range(300):
        result = tm_manager.insert_manual_entry_detailed(f"合成词条{index}", f"Entry {index}", "zh→en", note="备注" if index % 10 == 0 else "")
        assert bool(result), result
    ids = [e["id"] for e in tm_manager.search_entries("zh→en", "合成词条1")[:5]] if _search_ok(tm_manager) else []
    if ids:
        tm_manager.bulk_pin_entries(ids, True)

    _add_history(SEEDED_HISTORY, "old")
    tasks = {}
    for surface, name, make in (
        ("word", "a.docx", _make_docx), ("excel", "b.xlsx", _make_xlsx), ("word", "c.docx", _make_docx),
        ("pdf", "p.pdf", _make_pdf), ("pdf", "p2.pdf", _make_pdf), ("cad", "q.dxf", _make_dxf),
    ):
        path = root / name
        make(path)
        status = _run_task(client, surface, path)
        assert status["state"] in {"done", "completed_with_issues"}, (name, status["state"])
        tasks[name] = status["task_id"]
    state["tasks"] = tasks
    state["has_review"] = _review(client, tasks["a.docx"]) is not None
    _cad_edit(client, tasks["q.dxf"], "栏杆", "Pending railing")
    if state["has_review"]:
        # a、p、q：改了没写回；b、p2：旧版里已经写回过一次；c：没动过
        _edit(client, tasks["a.docx"], LONG, "Pending edit from the old version.")
        _edit(client, tasks["p.pdf"], "Plan de toiture", "待写回的屋面图")
        _edit(client, tasks["p2.pdf"], "Plan de toiture", "旧版改的屋面图")
        assert _rewrite(client, tasks["p2.pdf"]).get("ok")
        assert "旧版改的屋面图" in _output_text(tasks["p2.pdf"])
        _edit(client, tasks["b.xlsx"], "栏杆", "Old railing")
        assert _rewrite(client, tasks["b.xlsx"]).get("ok")
        assert "Old railing" in _output_text(tasks["b.xlsx"])
        # 手改过、写回过，再点「没问题」：v11.4.2 再更新会把手改的字换回模型译文（#914、#941）
        for surface, name, make in (("word", "k.docx", _make_docx), ("pdf", "k.pdf", _make_pdf)):
            path = root / name
            make(path)
            tasks[name] = _run_task(client, surface, path)["task_id"]
            _edit(client, tasks[name], *KEPT_EDIT[name])
            assert _rewrite(client, tasks[name]).get("ok")
            assert KEPT_EDIT[name][1] in _output_text(tasks[name])
            _edit(client, tasks[name], KEPT_EDIT[name][0], None)
        state["same_names_before"] = {}
        for surface, suffix in (("word", ".docx"), ("excel", ".xlsx")):
            folder = root / f"same{suffix[1:]}"
            status = _run_task(client, surface, folder, _make_same_names(folder, suffix))
            tasks[folder.name] = status["task_id"]
            _edit(client, status["task_id"], "防火门", "Old fire door")
            _rewrite(client, status["task_id"])
            state["same_names_before"][folder.name] = _same_names_ok(status["task_id"], "Old fire door")
    return {}


def _search_ok(tm_manager) -> bool:
    try:
        return isinstance(tm_manager.search_entries("zh→en", "合成词条1"), list)
    except TypeError:
        return False


def phase_use(client, state: dict, root: Path) -> dict:
    """新版里真的用一遍：旧任务的复核、写回、再翻一份。"""
    out: dict = {}
    tasks = state["tasks"]
    out["cad"] = _cad_rewrite(client, tasks["q.dxf"])
    out["cad_written"] = "Pending railing" in _cad_text(root)
    out["cad_text"] = _cad_text(root)
    if state["has_review"]:
        out["pdf_pending"] = _rewrite(client, tasks["p.pdf"])
        out["pdf_pending_written"] = "待写回的屋面图" in _output_text(tasks["p.pdf"])
        out["copies_first"] = sorted(p.name for p in root.rglob("*重画前*"))
        _edit(client, tasks["p2.pdf"], "Plan de toiture", "新版改的屋面图")
        out["pdf_again"] = _rewrite(client, tasks["p2.pdf"])
        text = _output_text(tasks["p2.pdf"])
        out["pdf_again_written"] = "新版改的屋面图" in text and "旧版改的屋面图" not in text
        out["copies_first"] = sorted(p.name for p in root.rglob("*重画前*"))
        _edit(client, tasks["p2.pdf"], "Plan de toiture", "第二次改的屋面图")
        out["pdf_second"] = _rewrite(client, tasks["p2.pdf"])
        page = _review(client, tasks["a.docx"])
        out["pending_kept"] = page["totals"]["pending"] if page else None
        out["rewrite_pending"] = _rewrite(client, tasks["a.docx"]) if page else None
        out["pending_written"] = "Pending edit from the old version." in _output_text(tasks["a.docx"])
        _edit(client, tasks["b.xlsx"], "栏杆", "New railing")
        out["rewrite_again"] = _rewrite(client, tasks["b.xlsx"])
        text = _output_text(tasks["b.xlsx"])
        out["again_written"] = "New railing" in text and "Old railing" not in text
        out["kept_edit"], out["kept_edit_new"] = {}, {}
        for name, (source, value) in KEPT_EDIT.items():
            out["kept_edit"][name] = _update_if_needed(client, tasks[name]) or value in _output_text(tasks[name])
            again = value.replace("手改", "新版手改").replace("Edited", "Edited again")
            _edit(client, tasks[name], source, again)
            _edit(client, tasks[name], source, None)
            out["kept_edit_new"][name] = _update_if_needed(client, tasks[name]) or again in _output_text(tasks[name])
        out["same_names"] = {}
        for name in ("samedocx", "samexlsx"):
            _edit(client, tasks[name], "防火门", "New fire door")
            done = _rewrite(client, tasks[name])
            out["same_names"][name] = bool(done.get("ok")) and _same_names_ok(tasks[name], "New fire door")
        out["same_names_before"] = state["same_names_before"]
        out["extra_copies"] = sorted(p.name for p in root.rglob("*重画前*"))
    out["old_tasks_open"] = {
        name: client.get(f"/api/tasks/{task_id}").status_code for name, task_id in tasks.items()
    }
    path = root / "d.docx"
    _make_docx(path)
    status = _run_task(client, "word", path)
    state["tasks"]["d.docx"] = status["task_id"]
    out["new_task"] = status["state"]
    _add_history(60, "new")
    out["archived"] = _archived_ids()
    return out


def phase_restart(client, state: dict, root: Path) -> dict:
    """和真实启动一样（随机种子）：旧任务改过的 Word、Excel 能不能写回。"""
    tasks = state["tasks"]
    _edit(client, tasks["b.xlsx"], "栏杆", "Restart railing")
    return {name: bool(_rewrite(client, tasks[name]).get("ok")) for name in ("a.docx", "b.xlsx")}


def phase_archive_open(client, state: dict, root: Path) -> dict:
    """归档里的最旧一条能不能按编号打开。"""
    archived = _archived_ids()
    return {"archived": archived, "open": client.get(f"/api/tasks/{archived[0]}").status_code if archived else None}


def phase_downgrade(client, state: dict, root: Path) -> dict:
    path = root / "e.docx"
    _make_docx(path)
    status = _run_task(client, "word", path)
    out = {"new_task": status["state"]}
    if state["has_review"]:
        page = _review(client, state["tasks"]["c.docx"])
        out["review_opens"] = page is not None
        _edit(client, state["tasks"]["c.docx"], LONG, "Edited after going back.")
        out["rewrite"] = _rewrite(client, state["tasks"]["c.docx"])
    return out


def phase_clear(client, state: dict, root: Path) -> dict:
    response = client.delete("/api/tasks/history")
    return {
        "status": response.status_code,
        "left": len(client.get("/api/tasks").json()["recent"]),
        "archived_left": len(_archived_ids()),
        "review_left": _files_under("review-edits"),
    }


def phase_reset(client, state: dict, root: Path) -> dict:
    import settings as app_settings

    response = client.post("/api/maintenance/reset-full", json={"confirmation": True, "phrase": "RESET"})
    return {"status": response.status_code, "left": _files_under("")}


def _files_under(name: str) -> list[str]:
    """应用数据目录里还剩哪些文件（空文件夹不算；任务编号换成 <任务>）。"""
    import settings as app_settings

    base = Path(app_settings.APP_DATA_DIR)
    found = [p.relative_to(base).as_posix() for p in (base / name).rglob("*") if p.is_file()]
    return sorted(re.sub(r"[0-9a-f]{16,}", "<编号>", item) for item in found)


PHASES = {
    "seed": phase_seed, "use": phase_use, "archive_open": phase_archive_open, "downgrade": phase_downgrade,
    "clear": phase_clear, "restart": phase_restart, "reset": phase_reset, "look": lambda *_a: {}, "running": lambda *_a: {},
}


def worker(phase: str, state_path: Path, root: Path) -> None:
    sys.path.insert(0, os.getcwd())
    from contextlib import ExitStack

    from config import APP_DATA_DIR

    real = Path(os.environ["TRANSLATOR_APP_DATA_DIR"]).resolve()
    assert Path(APP_DATA_DIR).resolve() == real and root.resolve() in real.parents, "数据目录没有隔离，停止"
    state = json.loads(state_path.read_text("utf-8")) if state_path.exists() else {}
    if phase == "running":
        _add_running_record()  # 应用没开着时写入：模拟上次运行中被关掉
    with ExitStack() as stack:
        client = _app_client(stack)
        # 必须先拍「刚打开时」的样子，再做事
        before = _snapshot(client) if phase not in {"seed"} else None
        result = PHASES[phase](client, state, root / "files")
        after = _snapshot(client) if phase != "reset" else None
    state_path.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
    print("@@RESULT@@" + json.dumps({"before": before, "result": result, "after": after}, ensure_ascii=False))


# ───────────────────────── 总控 ─────────────────────────
class Checks:
    def __init__(self, version: str) -> None:
        self.version, self.rows = version, []

    def add(self, name: str, ok: bool | None, detail: object = "") -> None:
        self.rows.append({"name": name, "ok": ok, "detail": str(detail)[:600]})


def settings_diff(old: object, new: object, path: str = "") -> list[str]:
    if isinstance(old, dict) and isinstance(new, dict):
        return [line for key in old for line in (
            settings_diff(old[key], new[key], f"{path}.{key}") if key in new else [f"{path}.{key}: 新版没有这一项（旧值 {old[key]!r}）"]
        )]
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        return [line for i, pair in enumerate(zip(old, new)) for line in settings_diff(*pair, f"{path}[{i}]")]
    return [] if old == new else [f"{path}: {old!r} → {new!r}"]


def run_phase(args, tree: Path, home: Path, data: Path, phase: str, seed: str = "0") -> dict:
    env = {
        "PATH": os.environ["PATH"], "HOME": str(home / "home"), "XDG_DATA_HOME": str(home / "home/share"),
        "TMPDIR": str(home / "tmp"), "TRANSLATOR_APP_DATA_DIR": str(data), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": seed,
        "LANG": "C.UTF-8", "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
    }
    for name in ("home/share", "tmp", "files"):
        (home / name).mkdir(parents=True, exist_ok=True)
    done = subprocess.run(
        [args.python, str(Path(__file__).resolve()), "--worker", phase, "--state", str(home / f"{data.name}.state.json"), "--root", str(home)],
        cwd=tree, env=env, capture_output=True, text=True, timeout=300,
    )
    (args.out / "logs").mkdir(parents=True, exist_ok=True)
    (args.out / "logs" / f"{home.name}-{data.name}-{phase}-{tree.name}.log").write_text(done.stdout[-20000:] + "\n---- stderr\n" + done.stderr[-20000:], "utf-8")
    for line in done.stdout.splitlines():
        if line.startswith("@@RESULT@@"):
            return json.loads(line[10:])
    raise RuntimeError(f"{tree.name} 跑「{phase}」失败：{done.stderr.strip().splitlines()[-1:] or done.stdout[-300:]}")


def fork(home: Path, name: str) -> Path:
    """复制一份数据，另走一条路，不影响主线。"""
    target = home / name
    shutil.copytree(home / "data", target)
    shutil.copy(home / "data.state.json", home / f"{name}.state.json")
    return target


def check_version(args, trees: dict[str, Path], version: str, work: Path) -> Checks:
    checks, home = Checks(version), work / version
    home.mkdir(parents=True)
    data, old, new = home / "data", trees[version], trees["new"]
    try:
        seeded = run_phase(args, old, home, data, "seed")["after"]
        run_phase(args, old, home, data, "running")
        # 启动时会清掉保存密钥中途被杀留下的临时文件：放一份残留和几份名字相近的，看有没有删错
        leftover = data / ".keys.json.1a2b3c.tmp"
        planted = [data / n for n in (".keys.json.rollback", "keys.json.tmp", ".settings.json.1a2b.tmp", "keys.json.bak", "我的笔记.tmp")]
        for path in [leftover, *planted]:
            path.write_text("sk-upgrade-check-placeholder-leftover", "utf-8")
        existed = {p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()} - {leftover.name}
        seen = run_phase(args, new, home, data, "look")["after"]
        gone = sorted(name for name in existed if not (data / name).exists())
        checks.add("启动时清掉密钥的临时文件", not leftover.exists(), "")
        checks.add("启动时没有删别的文件", not gone, f"原有 {len(existed)} 个文件，少了 {len(gone)} 个 {gone[:5]}")
        for path in planted:
            path.unlink(missing_ok=True)

        diff = settings_diff(seeded["settings"], seen["settings"])
        diff = [line for line in diff if not line.startswith(".settings_version")]
        wanted = {".target_lang": "fr", ".custom_prompt": "升级检查：保留这句自定义要求"}
        kept = all(seen["settings"][k[1:]] == v for k, v in wanted.items()) and seen["settings"]["rate"]["excel"]["concurrency"] == 7
        checks.add("改过的设置都在", kept and seen["settings"]["appearance"]["ui_language"] == "fr", "")
        checks.add("其他设置和旧版比的差别", None if diff else True, "；".join(diff) or "没有差别")
        checks.add("密钥都在", seen["keys"] == seeded["keys"] and seen["keys"]["connection"] == CONNECTION_KEY, "3 把（占位）")
        missing = [i for i in seeded["history_ids"] if i not in seen["history_ids"] and i not in _archived(data)]
        expected_drop = 1 if len(seeded["history_ids"]) >= 200 else 0  # 旧版自己写入第 201 条时挤掉的
        checks.add("历史任务都在", len(missing) <= expected_drop, f"旧版 {len(seeded['history_ids'])} 条，新版列表 {len(seen['history_ids'])} 条，旧版自己挤掉 {len(missing)} 条")
        checks.add("没跑完的任务标成中断", seen["history_states"].get("running00000") == "interrupted", seen["history_states"])
        checks.add("记忆库逐条一致", seen["tm"] == seeded["tm"] and len(seen["tm"]) >= 300, f"{seeded['tm_count']} → {seen['tm_count']} 条")
        checks.add("没有弹出数据损坏提示", not _alarms(seen["health"]), _alarms(seen["health"]) or "无")

        reset_copy, clear_copy = fork(home, "data_reset"), fork(home, "data_clear")

        restarts = []
        if version != "v11.0.0":  # 11.0.0 还没有「复核译文」
            for turn in range(3):  # 顺序碰巧一样也会成功，所以跑三次
                restarts.append(run_phase(args, new, home, fork(home, f"data_restart{turn}"), "restart", "random")["result"])

        used = run_phase(args, new, home, data, "use")
        result = used["result"]
        checks.add("旧任务详情能打开", set(result["old_tasks_open"].values()) == {200}, result["old_tasks_open"])
        checks.add("图纸：旧版没写回的修改能写进译文", all(item["ok"] for item in result["cad"]["results"]) and result["cad_written"], '' if result['cad_written'] else (result['cad_text'], result['cad']))
        if "rewrite_pending" in result:
            checks.add("Word：旧版没写回的修改还在，并能写进译文", result["pending_kept"] == 1 and bool(result["rewrite_pending"].get("ok")) and result["pending_written"], result["rewrite_pending"])
            checks.add("Excel：旧版写回过的任务能再改再写", bool(result["rewrite_again"].get("ok")) and result["again_written"], result["rewrite_again"])
            checks.add("旧版里手改、更新、点「没问题」，升级后更新，手改的字还在", all(v is True for v in result["kept_edit"].values()), result["kept_edit"])
            checks.add("新版里手改后点「没问题」再更新，手改的字还在", all(v is True for v in result["kept_edit_new"].values()), result["kept_edit_new"])
            checks.add("旧版写回后同名文件是否已写坏", None, f"Word {'正常' if result['same_names_before']['samedocx'] else '写坏'}，Excel {'正常' if result['same_names_before']['samexlsx'] else '写坏'}")
            checks.add("同名文件：升级后改一条再更新，各自恢复成自己的译文", all(result["same_names"].values()), result["same_names"])
            checks.add("PDF：旧版没写回的修改能写进译文", bool(result["pdf_pending"].get("ok")) and result["pdf_pending_written"], result["pdf_pending"])
            checks.add("PDF：旧版写回过的任务能再改再写", bool(result["pdf_again"].get("ok")) and result["pdf_again_written"] and bool(result["pdf_second"].get("ok")), result["pdf_again"])
            checks.add("PDF：旧任务第一次改译文多留的副本", None, f"改两个旧任务各一次后 {len(result['copies_first'])} 份 {result['copies_first']}；再改一次后共 {len(result['extra_copies'])} 份")
            good = sum(value for turn in restarts for value in turn.values())
            checks.add("Word、Excel：关掉软件重开后写回（随机种子）", good == 6, f"6 次里成功 {good} 次（正式版 v11.4.2 就有的问题，见「重开后写不回」）")
        else:
            checks.add("复核译文", None, "这个旧版还没有「复核译文」，旧任务只能看，不能改")
        checks.add("升级后能正常翻译", result["new_task"] in {"done", "completed_with_issues"}, result["new_task"])

        opened = run_phase(args, new, home, data, "archive_open")
        archive_on = bool(opened["result"]["archived"])
        everything = set(opened["after"]["history_ids"]) | set(opened["result"]["archived"])
        lost = [i for i in seen["history_ids"] if i not in everything]
        if archive_on:
            checks.add("超过 200 条后旧记录转进归档，一条不丢", not lost, f"列表 {len(opened['after']['history_ids'])}，归档 {len(opened['result']['archived'])}，丢 {len(lost)}")
            checks.add("归档里的旧任务能打开", opened["result"]["open"] == 200, opened["result"]["open"])
        else:
            checks.add("超过 200 条后旧记录转进归档", None, f"这一版 main 还没接上归档：仍只留 200 条，挤掉 {len(lost)} 条")

        back = run_phase(args, old, home, data, "downgrade")
        checks.add("退回旧版：设置还在", back["before"]["settings"]["target_lang"] == "fr" and back["before"]["settings"]["custom_prompt"] == wanted[".custom_prompt"], _alarms(back["before"]["health"]) or "没有提示")
        reverted = settings_diff(seeded["settings"], back["before"]["settings"])
        checks.add("退回旧版：设置和当初比的差别", None if reverted else True, "；".join(reverted) or "没有差别")
        checks.add("退回旧版：密钥还在", back["before"]["keys"] == seeded["keys"], "")
        checks.add("退回旧版：记忆库还在", _tm_kept(seeded, back["before"]), f"{back['before']['tm_count']} 条")
        checks.add("退回旧版：历史能看", len(back["before"]["history_ids"]) >= 200, f"{len(back['before']['history_ids'])} 条（更早的在归档里，旧版看不到）" if archive_on else f"{len(back['before']['history_ids'])} 条")
        checks.add("退回旧版：能翻译", back["result"]["new_task"] in {"done", "completed_with_issues"}, back["result"]["new_task"])
        if "rewrite" in back["result"]:
            checks.add("退回旧版：能改译文并写回", bool(back["result"]["rewrite"].get("ok")), back["result"]["rewrite"])

        run_phase(args, old, home, data, "clear")
        again = run_phase(args, new, home, data, "look")["after"]
        returned = len(_archived(data))
        checks.add("旧版里清空历史再升级", None if returned else True, f"列表 {len(again['history_ids'])} 条，归档里的旧记录还有 {returned} 条" + ("（会重新出现，发版说明要写）" if returned else ""))
        checks.add("再次升级后密钥和记忆库还在", again["keys"] == seeded["keys"] and _tm_kept(seeded, again), "")

        cleared = run_phase(args, new, home, clear_copy, "clear")
        checks.add("新版清空历史：列表、归档都空", cleared["result"]["status"] == 200 and cleared["result"]["left"] == 0 and cleared["result"]["archived_left"] == 0, cleared["result"])
        checks.add("新版清空历史：不动设置、密钥、记忆库", cleared["after"]["keys"] == seeded["keys"] and cleared["after"]["tm"] == cleared["before"]["tm"] and cleared["after"]["settings"] == cleared["before"]["settings"], "")
        left = cleared["result"]["review_left"]
        # 说好会留的：Word/Excel 写回前的上一版（证明不了是软件写的）、跨任务的修改记录（#864）
        known = [item for item in left if "/previous/" in item or item == "review-edits/history.jsonl"]
        checks.add("新版清空历史：复核数据清掉", left == known, f"按 #864 说明留下的 {known}，其余 {[i for i in left if i not in known]}")

        reset = run_phase(args, new, home, reset_copy, "reset")
        checks.add("完整重置成功", reset["result"]["status"] == 200, "")
        left = [item for item in reset["result"]["left"] if not item.endswith(".lock")]
        # 证明不了是软件写的上一版会故意留下（#881 说明）
        previous = [item for item in left if item.startswith("review-edits/") and "/previous/" in item]
        process = [item for item in left if item.startswith("logs/process/")]
        other = [item for item in left if item not in previous and item not in process]
        checks.add("完整重置后没有留下用户内容（任务过程文件另算）", not other, f"剩 {len(other)} 个文件，在 {sorted({i.split('/')[0] for i in other})}" if other else "")
        checks.add("完整重置后任务过程文件也清掉", not process, f"logs/process 里剩 {len(process)} 个文件，含图纸译文、断点和改过的译文" if process else "")
        checks.add("完整重置后故意留下的上一版", None, f"{len(previous)} 个（Word、Excel、PDF 写回前的旧成品，证明不了是软件写的就留着）")
    except Exception as exc:  # noqa: BLE001 - 一步失败就记下，别的版本继续
        checks.add("脚本中途停下", False, repr(exc))
    return checks


def _tm_kept(seeded: dict, now: dict) -> bool:
    """旧词条都在。检查里改过译文的几句除外，记忆库跟着更新是对的。"""
    return all(row in now["tm"] for row in seeded["tm"] if row[0] not in {"栏杆", "Plan de toiture", "防火门", LONG})


def _archived(data: Path) -> list[str]:
    import sqlite3

    path = data / "task_history_archive.db"
    if not path.exists():
        return []
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
        table = connection.execute("SELECT m.name FROM sqlite_master m JOIN pragma_table_info(m.name) c WHERE m.type='table' AND c.name='task_id' LIMIT 1").fetchone()
        return [row[0] for row in connection.execute(f'SELECT task_id FROM "{table[0]}"')] if table else []


def _alarms(health: dict) -> list[str]:
    text = json.dumps(health, ensure_ascii=False)
    return [f"{word}" for word in ("rebuilt", "unusable", "corrupt", "recreated", "损坏", "重建") if word in text]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--worker")
    parser.add_argument("--state", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--new", default="origin/main")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--out", type=Path, default=Path("upgrade-check-out"))
    parser.add_argument("--old", nargs="*", default=list(OLD_VERSIONS))
    args = parser.parse_args()
    if args.worker:
        worker(args.worker, args.state, args.root)
        return 0

    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(args.repo)]
    commit = subprocess.run([*git, "rev-parse", args.new], check=True, capture_output=True, text=True).stdout.strip()
    work = Path(tempfile.mkdtemp(prefix="upgrade-check-"))
    trees = {}
    try:
        for name, ref in [("new", commit), *((v, v) for v in args.old)]:
            trees[name] = work / "trees" / name
            subprocess.run([*git, "worktree", "add", "-q", "--detach", str(trees[name]), ref], check=True)
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            results = list(pool.map(lambda v: check_version(args, trees, v, work), args.old))
    finally:
        for tree in trees.values():
            subprocess.run([*git, "worktree", "remove", "--force", str(tree)], check=False, capture_output=True)
        shutil.rmtree(work, ignore_errors=True)

    failed = sum(row["ok"] is False for checks in results for row in checks.rows)
    lines = [f"# 升级检查：旧版 → {commit[:8]}", "", f"失败 {failed} 项。✓ 通过，✗ 失败，· 说明（不算失败）。", ""]
    for checks in results:
        lines += [f"## {checks.version}", "", "| 结果 | 检查 | 详情 |", "|---|---|---|"]
        lines += [f"| {'✓' if r['ok'] else '✗' if r['ok'] is False else '·'} | {r['name']} | {r['detail'].replace('|', '/')} |" for r in checks.rows]
        lines.append("")
    (args.out / "结果.md").write_text("\n".join(lines), "utf-8")
    (args.out / "结果.json").write_text(json.dumps({"commit": commit, "results": {c.version: c.rows for c in results}}, ensure_ascii=False, indent=1), "utf-8")
    print("\n".join(lines))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
