"""「复核译文」：关掉软件再打开后，改过的译文照样写得回去（新任务，和以前版本翻的任务）。

集合的顺序每次启动都不同，同一个进程里测不出来，所以翻译和写回各开一个进程、用不同的
``PYTHONHASHSEED``；翻译那个进程不收尾直接退出，和被强制结束一样。
"""

from __future__ import annotations

import json
import os
import pickle
import re
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest
from docx import Document
from docx.oxml.ns import qn
from openpyxl import Workbook

from core.language_preflight import extract_preflight_candidates, stable_sample_order
from core.review_edit.record import call_key
from core.review_edit.replay import Plan, ReplayMiss

ROOT = Path(__file__).resolve().parents[1]
CALLS: list[str] = []
NUMBERING = ["Article %1"]  # 每份 Word 问一次编号格式，依次取一个，最后一个一直用；空的是请求失败
ROWS = [f"施工安全检查记录表第{a}{b}项" for a in "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳" for b in "零一二三四五六七八九十百千万"]
JA_ROWS = [text.replace("施工安全检查记录表", "安全な作業手順の") for text in ROWS]


def _make_docx(path: Path, rows: list[str]) -> None:
    document = Document()
    for text in ("栏杆", "栏杆", *rows):
        document.add_paragraph(text)
    section = document.sections[0]
    section.header.paragraphs[0].text = "负极项目 PROJET BTR ANODE 地面裂缝修复方案"
    section.footer.paragraphs[0].text = "PROJET BTR 地面裂缝修复方案"
    numbering = document.part.numbering_part.element
    level = next(iter(numbering.iter(qn("w:lvl"))))
    level.find(qn("w:numFmt")).set(qn("w:val"), "decimal")
    level.find(qn("w:lvlText")).set(qn("w:val"), "第%1条")
    abstract = level.getparent().get(qn("w:abstractNumId"))
    number = next(
        item.get(qn("w:numId")) for item in numbering.iter(qn("w:num"))
        if item.find(qn("w:abstractNumId")).get(qn("w:val")) == abstract
    )
    properties = document.add_paragraph("编号条目内容")._p.get_or_add_pPr().get_or_add_numPr()
    properties.get_or_add_ilvl().val = 0
    properties.get_or_add_numId().val = int(number)
    document.save(str(path))


def _make_xlsx(path: Path, rows: list[str]) -> None:
    workbook = Workbook()
    workbook.active.title = "品質" if rows is JA_ROWS else "清单"
    for text in ("栏杆", "栏杆", *rows):
        workbook.active.append([text])
    workbook.save(path)


def _chat(self, system: str, user: str) -> str:
    CALLS.append(system[:20])
    if system.startswith("Identify the actual"):
        return json.dumps({"source_langs": ["ja" if re.search("[ぁ-ん]", user) else "zh"]})
    if "页眉页脚" in system:
        return json.dumps([{**item, "line": f"{item['line']} HF", "added": "HF"} for item in json.loads(user)])
    raise NotImplementedError


def _translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
    from tests.test_review_edit import fake

    CALLS.append("batch")
    if "占位符" in system_prompt:
        answer = NUMBERING.pop(0) if len(NUMBERING) > 1 else NUMBERING[0]
        if not answer:
            raise RuntimeError("network down")
        return {text: answer for text in texts}
    return {text: f"{fake(text)} {source_lang}" for text in texts}


def _translate(harness, root: Path, case: str) -> None:
    from core import tm_manager
    from settings import load_settings, save_settings

    NUMBERING[:] = {"differs": ["Article %1", "Clause %1"], "fails": ["Article %1", ""]}.get(case, NUMBERING)
    if case == "memory":
        assert tm_manager.insert_manual_entry_detailed("地面裂缝修复方案", "THEN IN MEMORY", "zh-en")
    settings = load_settings()
    settings.excel_output.translate_output_filename = settings.word_output.translate_output_filename = True
    save_settings(settings)
    tasks = {}
    for surface, suffix, make in (("word", ".docx", _make_docx), ("excel", ".xlsx", _make_xlsx)):
        folder = root / surface
        folder.mkdir()
        make(folder / f"日文说明{suffix}", JA_ROWS)
        make(folder / f"中文说明{suffix}", ROWS)
        tasks[surface] = _run(harness, surface, folder)
    (root / "a.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n栏杆\n\n", encoding="utf-8")
    tasks["ext:subtitle"] = _run(harness, "ext:subtitle", root / "a.srt")
    (root / "tasks.json").write_text(json.dumps(tasks), encoding="utf-8")


def _run(harness, surface: str, path: Path) -> str:
    post, extra = harness.client.post, {"translate_headers_footers": surface == "word"}
    with patch.object(harness.client, "post", lambda url, json: post(url, json={**json, **extra})):
        return harness._run(surface, path)["task_id"]


def _write_back(harness, root: Path, mode: str, case: str) -> None:
    from core import tm_manager
    from core.review_edit import store
    from core.review_edit.rewrite import RewriteError, rewrite
    from settings import load_settings, save_settings
    from tests.test_review_edit import _parts

    # 重开以后又改了设置、目标语言和记忆库：都不影响写回以前的任务。
    settings = load_settings()
    settings.target_lang = "fr"
    settings.excel_output.translate_sheet_names = settings.word_output.translate_output_filename = False
    save_settings(settings)
    assert tm_manager.insert_manual_entry_detailed("地面裂缝修复方案", "FROM MEMORY", "zh-en")
    manager = harness.client.app.state.task_manager
    for surface, task_id in json.loads((root / "tasks.json").read_text(encoding="utf-8")).items():
        if mode != "new":  # 改成以前版本留下的样子：只有请求的指纹；lost 连回答也没有
            old = {key: value for key, value in store.load_replay(task_id).items() if key not in {"answers", "languages"}}
            store.save_replay(task_id, {**old, "calls": {}} if mode == "lost" else old)
        outputs = [Path(entry["output_path"]) for entry in store.load_ledger(task_id)["files"]]
        before = [_parts(output) for output in outputs]
        # 以前的任务分不清几份 Word 各自的编号回答，也不知道页眉当时查到了什么：都不能猜。
        if surface in {"lost": ("word", "excel"), "legacy": ("word",) if case else ()}.get(mode, ()):
            with pytest.raises(RewriteError, match="重新翻译"):
                rewrite(task_id, build_runner=manager.build_review_runner)
            assert [_parts(output) for output in outputs] == before
            continue
        rewrite(task_id, build_runner=manager.build_review_runner, task_result=manager.task_status(task_id)["result"])
        assert [_parts(output) for output in outputs] == before, surface  # 没改时逐字节相同
        for value in ("Railing one", "Railing two"):
            file_key, row = harness._row(harness._page(task_id), "栏杆")
            harness._edit(task_id, file_key, row["key"], value=value)
            state = harness._rewrite(task_id)
            assert state.get("ok"), (surface, state)
            assert all(value in str(_parts(output)) for output in outputs)
    assert CALLS == [], "写回不能调用模型"


def _child(mode: str, root: Path, case: str) -> None:
    from tests import test_review_edit as base

    harness = base.ReviewEditHarness()
    with ExitStack() as stack:
        stack.enter_context(patch.object(base.FakeEngine, "chat", _chat))
        stack.enter_context(patch.object(base.FakeEngine, "translate_batch", _translate_batch))
        # 数据目录由父进程用环境变量指定（临时文件夹），两个进程共用，不再另建。
        stack.enter_context(patch.object(base.IsolatedAppDataTestCase, "setUp", lambda self: None))
        if mode == "legacy":  # 以前的样本顺序是随机的，按指纹一定对不上
            stack.enter_context(patch("core.text_runner_shared.stable_sample_order", lambda texts: sorted(texts, reverse=True)))
        stack.enter_context(patch("core.full_review_step.run_step", return_value=None))  # 审校小测验会等着重问
        harness.setUp()
        if mode == "translate":
            _translate(harness, root, case)
        else:
            _write_back(harness, root, mode, case)
        print("CHILD DONE", flush=True)
        os._exit(0)


@pytest.mark.parametrize(("mode", "case"), [
    ("new", ""), ("legacy", ""), ("lost", ""),
    *((mode, case) for mode in ("new", "legacy") for case in ("differs", "fails", "memory")),
])
def test_write_back_after_reopening(mode: str, case: str, tmp_path: Path) -> None:
    for step, seed in (("translate", "1"), (mode, "2")):
        env = {**os.environ, "PYTHONHASHSEED": seed, "TRANSLATOR_APP_DATA_DIR": str(tmp_path / "data"), "PYTHONIOENCODING": "utf-8"}
        code = f"from tests.test_review_edit_reopen import _child; from pathlib import Path; _child({step!r}, Path({str(tmp_path)!r}), {case!r})"
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=180)
        assert "CHILD DONE" in result.stdout, result.stderr[-3000:]


def test_samples_do_not_depend_on_set_order() -> None:
    texts = [*ROWS, *(f"DN{number}" for number in range(50))]
    assert stable_sample_order(texts) == stable_sample_order(reversed(texts))
    assert any("施工" in text for text in extract_preflight_candidates(stable_sample_order(texts)))


def test_a_rate_limit_error_is_not_taken_as_the_answer() -> None:
    key = call_key("chat", ("s", "u"), {})
    plan = Plan({"calls": {key: ("error", pickle.dumps(RuntimeError("HTTP 429: too many concurrent requests")))}}, {})
    with pytest.raises(ReplayMiss):
        plan.answer("chat", ("s", "u"), {})


def test_languages_are_used_only_when_they_match_the_files() -> None:
    found = [{"source_langs": ["zh"]}]
    result = {"language": {"mode": "automatic", "files": [{"preflight": found[0]}]}}
    assert Plan({}, {}, result).file_languages(1) == found
    assert Plan({}, {}, result).file_languages(2) is None
    assert Plan({}, {}, {"language": {**result["language"], "mode": "manual"}}).file_languages(1) is None
