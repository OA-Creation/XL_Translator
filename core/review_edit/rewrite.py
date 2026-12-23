"""「按修改写回」：按记录把整个任务重新写一遍，覆盖上次的输出文件。不调用模型、不花钱。

做法和 CAD 对照表（``core.cad_review.rewrite_files``）同一个思路：建一个和原任务一模一样的执行器，
挂上 :class:`core.review_edit.replay.Plan` 跑一遍。核心不翻译，译文从记录里取（改过的换成改后的），
核心以外的模型请求按记录原样交回，所以写出来的文件和「直接用改后的译文翻译」一样。先写到一个临时
文件夹，全部写好、核对过后再覆盖原输出文件；覆盖前每个文件留一份上一版。

写回前拦住的情况：
- 原文件在翻译之后改过（和记录里的 sha256 不一样）→ 不写，提示重新翻译；
- 输出文件正被 Word / Excel 打开（Windows 上会锁住）→ 提示先关掉；
- 写回时要问模型的请求记录里没有 → 不覆盖，提示重新翻译。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any

from loguru import logger

from core.file_progress import file_progress_id
from core.output_guard import is_locked as _locked
from core.review_edit import core_state, store
from core.review_edit.ledger import outputs_by_source
from core.review_edit.replay import Plan

_RUN_TIMEOUT_SECONDS = 1800


class RewriteError(Exception):
    """写不回：消息直接给用户看。"""


class WrittenThenFailedError(RewriteError):
    """已经有成品换成新的之后才出错：消息要说清哪几份更新了，不能说「输出文件没有改动」。"""


def written_then_failed(written: list[str], remaining: list[str]) -> WrittenThenFailedError:
    """不回滚；修改还在待写回里，再更新一次会全部重写并补上记录。"""
    done = "、".join(written)
    if remaining:
        return WrittenThenFailedError(
            f"更新译文中途出错。已更新：{done}；没有更新：{'、'.join(remaining)}。"
            "修改都还在，请确认磁盘空间足够、文件没有被打开，然后再更新一次。"
        )
    return WrittenThenFailedError(
        f"译文已写回到：{done}，但修改记录没能更新。请确认磁盘空间足够，然后再更新一次。"
    )


@dataclass
class RewriteOutcome:
    written: list[str] = field(default_factory=list)
    #: 写回后任务结果要换掉的部分（统计、复核清单、文件列表）。
    result: dict[str, Any] = field(default_factory=dict)
    applied: dict[str, dict[str, str]] = field(default_factory=dict)
    #: 翻译时没有生成成品的文件：没有可更新的，跳过。
    skipped: list[str] = field(default_factory=list)


def check_files(ledger: Mapping[str, Any]) -> None:
    """写回前的检查：原文件没改过、输出文件没被占用。"""
    entries = ledger.get("files") or []
    if _outputs_collide(entries):
        # 以前的 PPT、文本、字幕任务，按编号也没能对回去（``own_outputs``）：写回会互相覆盖。
        raise RewriteError("这次任务里有同名文件，译文记录分不清各自的成品，没有写回。请重新翻译这些文件。")
    for entry in entries:
        source = Path(str(entry.get("path") or ""))
        name = str(entry.get("name") or source.name)
        if not source.is_file():
            raise RewriteError(f"找不到原文件「{name}」，可能已被移动或删除，无法写回。")
        expected = str(entry.get("source_sha256") or "")
        if expected and store.sha256_of(source) != expected:
            raise RewriteError(f"原文件「{name}」在翻译之后改过，译文记录已经对不上。请重新翻译这个文件。")
        output = Path(str(entry.get("output_path") or ""))
        if not output.parent.is_dir():
            raise RewriteError(f"「{name}」的译文所在文件夹已被移动或删除，无法写回。")
        if _locked(output):
            raise RewriteError(f"「{output.name}」正在 Word / Excel 里打开着，请先关掉它再写回。")


def _outputs_collide(entries: list[Mapping[str, Any]]) -> bool:
    targets = [str(entry["output_path"]) for entry in entries if entry.get("output_path")]
    return len(set(targets)) < len(targets)


def own_outputs(ledger: Mapping[str, Any], task_result: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """以前的 PPT、文本、字幕任务把同名文件都记成了第一份的成品：按任务结果里每个文件的编号
    （原文件路径的摘要）对回各自的成品。有一个对不上就原样交回，由 ``check_files`` 拒绝。"""
    entries = ledger.get("files") or []
    if not _outputs_collide(entries):
        return ledger
    listed = (task_result or {}).get("file_results") or (task_result or {}).get("files") or []
    found = [(str(item.get("file_id") or ""), str(item.get("output_path") or "")) for item in listed if isinstance(item, Mapping)]
    by_id = dict(found)
    ids = [file_progress_id(str(entry.get("path") or "")) for entry in entries]
    if len(by_id) < len(found) or len(set(ids)) < len(ids) or not all(file_id in by_id for file_id in ids):
        return ledger
    return {**ledger, "files": [{**entry, "output_path": by_id[file_id]} for entry, file_id in zip(entries, ids, strict=True)]}


def _without_missing(
    ledger: Mapping[str, Any], edits: Mapping[str, Mapping[str, str]]
) -> tuple[Mapping[str, Any], list[Mapping[str, Any]]]:
    """去掉翻译时没有生成成品的文件，其余照常更新。这次的修改只在那些文件里时没有地方写，拒绝。"""
    entries = ledger.get("files") or []
    kept = [entry for entry in entries if entry.get("output_path")]
    skipped = [entry for entry in entries if not entry.get("output_path")]
    # 整个任务去重的（Word、Excel），同一句在别的文件里也有就照写；按文件的只写进它自己。
    shared = {row.get("key") for entry in kept for row in entry.get("rows") or []} if ledger.get("flow") == "task" else set()
    for entry in skipped:
        if not kept or set(edits.get(str(entry.get("key"))) or {}) - shared:
            raise RewriteError(
                f"「{entry.get('name') or ''}」翻译时没有生成译文文件，里面的修改没有地方写，输出文件没有改动。"
                "请重新翻译这个文件；要更新其他文件，请先撤销它的修改。"
            )
    return {**ledger, "files": kept}, skipped


def _still_failed(result: dict[str, Any], skipped: list[Mapping[str, Any]]) -> dict[str, Any]:
    """跳过的文件这次在临时文件夹里可能生成出来了，但没有交给用户：任务详情里仍算没生成。"""
    sources = {str(entry.get("path")) for entry in skipped}
    out, changed = dict(result), 0
    for key in ("files", "file_results"):
        items = []
        for item in out.get(key) or []:
            if isinstance(item, Mapping) and str(item.get("source_path") or "") in sources and (item.get("output_path") or item.get("output")):
                item = {**item, "output_path": "", "success": False, "status": "failed", "error": "翻译时没有生成译文文件。"}
                item.pop("output", None)
                changed += key == "files"
            items.append(item)
        if key in out:
            out[key] = items
    kpi = dict(out.get("kpi") or {})
    if changed and "succeeded_file_count" in kpi:
        kpi["succeeded_file_count"] -= changed
        kpi["failed_file_count"] = int(kpi.get("failed_file_count") or 0) + changed
        out["kpi"] = kpi
    return out


def plan_edits(ledger: Mapping[str, Any], edits: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    """记录里已写回过的修改 + 这次的修改，按核心的原文键排好（见 ``Plan``）。"""
    merged: dict[str, dict[str, str]] = {}
    for entry in ledger.get("files") or []:
        key = str(entry.get("key"))
        current = {
            str(row["key"]): str(row["applied"])
            for row in entry.get("rows") or []
            if row.get("applied") is not None
        }
        for row_key, value in (edits.get(key) or {}).items():
            original = next((row for row in entry.get("rows") or [] if row.get("key") == row_key), None)
            if original is not None and value == original.get("translation"):
                current.pop(row_key, None)  # 改回了模型译文：撤销以前写回的那次修改
            else:
                current[row_key] = value
        merged[key] = current
    if ledger.get("flow") == "task":
        flat: dict[str, str] = {}
        for value in merged.values():
            flat.update(value)
        return {"task": flat, "by_file": merged}
    paths = {str(entry.get("key")): str(entry.get("path")) for entry in ledger.get("files") or []}
    return {"files": {paths[key]: value for key, value in merged.items() if key in paths}, "by_file": merged}


def _message_payload(message: Any) -> dict[str, Any]:
    if is_dataclass(message) and not isinstance(message, type):
        return asdict(message)
    return dict(message) if isinstance(message, Mapping) else {}


def _wait_runner_exit(runner: Any, *, timeout: float = 5.0) -> None:
    """等执行器线程跑完 finally 收尾（如释放 logs/process/.store.lock），避免 Windows 清理临时目录报占用。"""
    thread = getattr(runner, "_thread", None)
    if thread is not None and hasattr(thread, "join"):
        thread.join(timeout=timeout)
        return
    is_running = getattr(runner, "is_running", None)
    if callable(is_running):
        deadline = time.monotonic() + timeout
        while is_running() and time.monotonic() < deadline:
            time.sleep(0.01)


def _run(runner: Any, *, stop_requested: Callable[[], bool] | None) -> Any:
    from core.task_runner_messages import DoneMsg, ErrorMsg, StoppedMsg

    runner.start()
    deadline = time.monotonic() + _RUN_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if stop_requested is not None and stop_requested():
            runner.stop()
        message = runner.get_message(timeout=0.2)
        if isinstance(message, (DoneMsg, ErrorMsg, StoppedMsg)):
            _wait_runner_exit(runner)
            return message
        if message is None and not runner.needs_poll():
            break
    runner.stop()
    _wait_runner_exit(runner)
    raise RewriteError("写回没有完成，请重试。")


def _replace_paths(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return value.replace(old, new) if old and old in value else value
    if isinstance(value, list):
        return [_replace_paths(item, old, new) for item in value]
    if isinstance(value, dict):
        return {key: _replace_paths(item, old, new) for key, item in value.items()}
    return value


def rewrite(
    task_id: str,
    *,
    build_runner: Callable[..., Any],
    stop_requested: Callable[[], bool] | None = None,
    task_result: Mapping[str, Any] | None = None,
) -> RewriteOutcome:
    """按「已写回过的 + 这次的」修改重新写出这个任务的全部文件。

    ``task_result`` 是任务记录里的结果：以前的任务从里面取每个文件当时认出的语言和各自的成品。
    """
    ledger = store.load_ledger(task_id)
    replay = store.load_replay(task_id)
    if ledger is None or replay is None or not ledger.get("rewritable"):
        raise RewriteError("这次任务没有留下可以写回的译文记录，请重新翻译后再改。")
    edits = store.load_edits(task_id)
    planned = plan_edits(ledger, edits)
    recorded = ledger
    ledger, skipped = _without_missing(own_outputs(ledger, task_result), edits)
    check_files(ledger)
    plan = Plan(replay, planned, task_result)
    written: list[str] = []
    try:
        with _replayed(ledger, plan, build_runner=build_runner, stop_requested=stop_requested) as (result, outputs):

            def before() -> AbstractContextManager[tuple[dict[str, Any], list[tuple[Path, Path]]]]:
                # 读一份新的记录：上一遍可能动过里面的设置对象。
                old = Plan(store.load_replay(task_id) or {}, plan_edits(recorded, {}), task_result)
                return _replayed(ledger, old, build_runner=build_runner, stop_requested=stop_requested)

            _check_guesses(ledger, plan, outputs, before)
            _publish(task_id, ledger, outputs, written)
    except Exception as exc:
        if not written:
            raise  # 一份都没换：输出文件确实没动
        names = [Path(str(entry.get("output_path") or "")).name for entry in ledger.get("files") or []]
        raise written_then_failed(written, names[len(written) :]) from exc
    return RewriteOutcome(
        written=written, result=_still_failed(result, skipped), applied=planned["by_file"],
        skipped=[str(entry.get("name") or "") for entry in skipped],
    )


@contextmanager
def _replayed(
    ledger: Mapping[str, Any],
    plan: Plan,
    *,
    build_runner: Callable[..., Any],
    stop_requested: Callable[[], bool] | None,
) -> Iterator[tuple[dict[str, Any], list[tuple[Path, Path]]]]:
    """按 ``plan`` 在临时文件夹里重写一遍，交回结果和每个文件的（重新生成的, 成品）。"""
    replay = plan.replay
    request = dict(replay.get("request") or {})
    with tempfile.TemporaryDirectory(prefix="xl-review-rewrite-") as temporary:
        staging = Path(temporary) / "out"
        staging.mkdir()
        options = request.get("options")
        if options is not None:
            options = replace(options, batch_output_dir=str(staging), resume_output_dir=None, untranslated_only=False)
        runner = build_runner(
            surface=request.get("surface"),
            files=list(replay.get("files") or []),
            settings=request.get("settings"),
            source_root=Path(str(request.get("source_root") or "")),
            options=options,
            source_lang=str(request.get("source_lang") or ""),
        )
        runner.review_replay_plan = plan
        message = _run(runner, stop_requested=stop_requested)
        payload = _message_payload(message)
        if type(message).__name__ != "DoneMsg":
            raise RewriteError("写回没有完成：" + str(payload.get("message") or "出现意外问题") + "。输出文件没有改动。")
        if plan.misses:
            logger.warning(f"[复核译文] 写回时有 {len(plan.misses)} 次请求记录里没有：{sorted(set(plan.misses))}")
            raise RewriteError("这份文件写回时还需要重新问模型（多半是改过的文字牵动了文件名、页眉等），没有写回。请重新翻译。")
        outputs: list[tuple[Path, Path]] = []
        staged_by_source = outputs_by_source(payload, Path(str(request.get("source_root") or "")))
        original_dir = str(ledger.get("output_dir") or "")
        for entry in ledger.get("files") or []:
            output = Path(str(entry.get("output_path") or ""))
            original_dir = original_dir or str(output.parent)
            staged = _find_staged(staging, Path(str(entry.get("path") or "")), staged_by_source)
            if staged is None:
                raise RewriteError(f"「{output.name}」没有重新生成出来，输出文件没有改动。")
            outputs.append((staged, output))
        result: dict[str, Any] = payload
        for staged, output in outputs:  # 成品名可能不一样，先逐份换，再换文件夹
            result = _replace_paths(result, str(staged), str(output))
        yield _replace_paths(result, str(staging), original_dir), outputs


def _check_guesses(
    ledger: Mapping[str, Any],
    plan: Plan,
    outputs: list[tuple[Path, Path]],
    before: Callable[[], AbstractContextManager[tuple[dict[str, Any], list[tuple[Path, Path]]]]],
) -> None:
    """以前的任务：推出来的页眉、编号（``Plan.unsure``）和现有成品对不上就拒绝写回。

    先比这次重新生成的，一样就没有东西会被改错。不一样可能只是这次的修改牵动了页眉：用改之前的译文
    （已写回过的修改算在内）再生成一份来比，还不一样才是推错了，或者用户自己改过那里。
    """
    doubtful = [
        (index, check)
        for index, (entry, (staged, output)) in enumerate(zip(ledger.get("files") or [], outputs, strict=True))
        for check in plan.checks.get(str(entry.get("path")), ())
        if not check(staged, output)
    ]
    if not doubtful:
        return
    for index, _check in doubtful:
        output = outputs[index][1]
        if not output.is_file():
            raise RewriteError(
                f"找不到译文文件「{output.name}」，可能已被删除、移动或改名。这是旧版本翻译的任务，要和它核对才能更新。"
                "请把它放回原处再试，或重新翻译。"
            )
    with before() as (_result, earlier):
        for index, check in doubtful:
            if not check(*earlier[index]):
                name = earlier[index][1].name
                raise RewriteError(f"「{name}」的页眉页脚或编号和翻译时的记录对不上，没有写回，输出文件没有改动。请重新翻译。")


def _publish(task_id: str, ledger: Mapping[str, Any], outputs: list[tuple[Path, Path]], written: list[str]) -> None:
    """逐份换掉成品。每换好一份就记进 ``written``，出错时调用方据此说明。"""
    # 先全部检查一遍再动手：中途发现被占用时一个都不覆盖。
    for _staged, output in outputs:
        if _locked(output):
            raise RewriteError(f"「{output.name}」正在 Word / Excel 里打开着，请先关掉它再写回。")
    for (staged, output), entry in zip(outputs, ledger.get("files") or [], strict=False):
        store.back_up_previous(task_id, str(entry.get("key")), output)
        publish = output.with_name(f".{output.name}.review-rewrite")
        shutil.copy2(staged, publish)
        os.replace(publish, output)
        written.append(output.name)


def _find_staged(staging: Path, source: Path, staged: Mapping[str, str]) -> Path | None:
    """这个原文件重新生成的那一份。只按原文件路径认：成品名会重（子文件夹里的同名文件），也会变
    （原来避开已有文件加的 ``_2``，在空的临时文件夹里不会加），按名字认会把一个文件的内容写进另一个。"""
    found = staged.get(str(source))
    if not found or not Path(found).is_file() or not Path(found).is_relative_to(staging):
        return None
    return Path(found)


def drop_confirmed(result: dict[str, Any], sources: set[str]) -> dict[str, Any]:
    """用户在「复核译文」里改过或确认保留原文的那几段，不再算需复核。

    写文件之后的成品体检（输出里还有没译的原文……）不知道「保留原文」是用户定的，会再报一遍；
    这里按原文把这些条目从复核清单里拿掉，计数跟着改。
    """
    if not sources:
        return result
    out = dict(result)

    def keep(item: Any) -> bool:
        return not any(core_state.issue_is_about(item, source) for source in sources)

    removed = 0
    if isinstance(out.get("issues"), list):
        out["issues"] = [item for item in out["issues"] if keep(item)]
    if isinstance(out.get("review_items"), list):
        out["review_items"] = [item for item in out["review_items"] if keep(item)]
    review = out.get("review")
    if isinstance(review, dict) and isinstance(review.get("items"), list):
        review = dict(review)
        items = [item for item in review["items"] if keep(item)]
        removed = len(review["items"]) - len(items)
        review["items"] = items
        if "total_count" in review:
            review["total_count"] = len(items)
        if isinstance(review.get("counts"), dict):
            counts: dict[str, int] = {}
            for item in items:
                severity = str(item.get("severity") or "") if isinstance(item, dict) else ""
                counts[severity] = counts.get(severity, 0) + 1
            review["counts"] = counts
        out["review"] = review
    kpi = out.get("kpi")
    if removed and isinstance(kpi, dict) and isinstance(kpi.get("review_text_count"), int):
        out["kpi"] = {**kpi, "review_text_count": max(0, kpi["review_text_count"] - removed)}
    return out
