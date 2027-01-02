"""「按修改写回」：按记录把整个任务重新写一遍，覆盖上次的输出文件。不调用模型、不花钱。

做法和 CAD 对照表（``core.cad_review.rewrite_files``）同一个思路：建一个和原任务一模一样的执行器，
挂上 :class:`core.review_edit.replay.Plan` 跑一遍。核心不翻译，译文从记录里取（改过的换成改后的），
核心以外的模型请求按记录原样交回，所以写出来的文件和「直接用改后的译文翻译」一样。先写到一个临时
文件夹，全部写好、核对过后再覆盖原输出文件；覆盖前每个文件留一份上一版。用户在 Word、Excel 里改过的成品，
另外在它旁边原样留一份（``core.output_guard``），以后再更新也不会动它。

写回前拦住的情况：
- 原文件在翻译之后改过（和记录里的 sha256 不一样）→ 不写，提示重新翻译；
- 输出文件正被 Word / Excel 打开（Windows 上会锁住）→ 提示先关掉；
- 写回时要问模型的请求记录里没有 → 不覆盖，提示重新翻译。
"""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any

from loguru import logger

from core.output_guard import DeliveredOutputs, replace_output
from core.output_guard import is_locked as _locked
from core.output_metadata import read_translation_metadata
from core.review_edit import core_state, skipped, store
from core.review_edit.ledger import outputs_by_source
from core.review_edit.replay import Plan
from core.staged_output import staged_output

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
    #: 交付后可能改动过的成品，替换前在旁边留的那几份的文件名。
    kept: list[str] = field(default_factory=list)


def check_files(ledger: Mapping[str, Any]) -> None:
    """写回前的检查：原文件没改过、输出文件没被占用。"""
    entries = ledger.get("files") or []
    targets = [str(entry.get("output_path") or "") for entry in entries]
    if len(set(targets)) < len(targets):
        # 以前的 PPT、文本、字幕任务：不同文件夹里的同名文件都记成了同一份成品，写回会互相覆盖。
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


def _with_outputs(ledger: Mapping[str, Any], edits: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    """只留有成品的文件。这次的修改只在没有成品的文件里时没有地方写，拒绝。"""
    entries = ledger.get("files") or []
    kept = [entry for entry in entries if entry.get("output_path")]
    # Word、Excel 的同一句在别的文件里也有就照写；PPT、文本、字幕只写进它自己。
    shared = {row.get("key") for entry in kept for row in entry.get("rows") or []} if ledger.get("flow") == "task" else set()
    for entry in entries:
        changed = {key for key, value in (edits.get(str(entry.get("key"))) or {}).items() if value != store.CONFIRMED}
        if not entry.get("output_path") and (not kept or changed - shared):
            raise RewriteError(
                f"「{entry.get('name') or ''}」翻译时没有生成译文文件，里面的修改没有地方写，输出文件没有改动。"
                "请重新翻译这个文件；要更新其他文件，请先撤销它的修改。"
            )
    return {**ledger, "files": kept}


def plan_edits(
    ledger: Mapping[str, Any], edits: Mapping[str, Mapping[str, str]], order: Sequence[tuple[str, str]] = ()
) -> dict[str, Any]:
    """记录里已写回过的修改 + 这次的修改，按核心的原文键排好（见 ``Plan``）。

    ``order`` 是这次的修改的先后（``store.load_edit_order``）。
    """
    merged: dict[str, dict[str, str]] = {}
    models: dict[tuple[str, str], Any] = {}
    for entry in ledger.get("files") or []:
        key = str(entry.get("key"))
        rows = entry.get("rows") or []
        models.update({(key, str(row["key"])): row.get("translation") for row in rows})
        merged[key] = {str(row["key"]): str(row["applied"]) for row in rows if row.get("applied") is not None}
    if ledger.get("flow") == "task":
        return _plan_shared(merged, models, edits, order)
    for key, current in merged.items():
        for row_key, value in (edits.get(key) or {}).items():
            _put(current, row_key, value, models.get((key, row_key)))
    paths = {str(entry.get("key")): str(entry.get("path")) for entry in ledger.get("files") or []}
    return {"files": {paths[key]: value for key, value in merged.items() if key in paths}, "by_file": merged}


def _put(current: dict[str, str], row_key: str, value: str, model: Any) -> None:
    if value == store.CONFIRMED:
        current.setdefault(row_key, value)  # 「没问题」不动译文：改过的照旧
    elif value == model:
        current.pop(row_key, None)  # 改回了模型译文：撤销以前写回的那次修改
    else:
        current[row_key] = value


def _plan_shared(
    merged: Mapping[str, dict[str, str]],
    models: Mapping[tuple[str, str], Any],
    edits: Mapping[str, Mapping[str, str]],
    order: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """Word、Excel：同一句在几个文件里只有一个译文，以最后改的那次为准。

    这次改的都比写回过的新；没有先后的（v11.4.2 存的）算最早，彼此按文件顺序。「没问题」最后放，只补没改过的。
    """
    flat: dict[str, str] = {}
    for current in merged.values():  # 以前的记录里同一句会有几个不同的值：成品里是排在后面的文件的那个
        flat.update(current)
    rank = {item: index for index, item in enumerate(order)}
    pending = [(key, row_key, value) for key in merged for row_key, value in (edits.get(key) or {}).items()]
    pending.sort(key=lambda item: (item[2] == store.CONFIRMED, rank.get(item[:2], -1)))
    for key, row_key, value in pending:
        _put(flat, row_key, value, models.get((key, row_key)))
    touched = {key: {*current, *(edits.get(key) or {})} for key, current in merged.items()}
    by_file = {key: {row_key: flat[row_key] for row_key in keys if row_key in flat} for key, keys in touched.items()}
    return {"task": flat, "by_file": by_file}


def current_values(
    ledger: Mapping[str, Any], edits: Mapping[str, Mapping[str, str]], order: Sequence[tuple[str, str]] = ()
) -> dict[str, dict[str, str]]:
    """每个文件里动过的句子现在的值（还没写回的算在内），和下次写回的一样：``{文件键: {原文键: 值}}``。

    Word、Excel 的同一句在一个文件里改了，别的文件里也跟着变。改回模型译文的给模型译文，没动过的不列。
    """
    planned = plan_edits(ledger, edits, order)
    touched = {
        str(entry.get("key")): {
            *(str(row["key"]) for row in entry.get("rows") or [] if row.get("applied") is not None),
            *(edits.get(str(entry.get("key"))) or {}),
        }
        for entry in ledger.get("files") or []
    }
    everywhere = set().union(*touched.values()) if "task" in planned else set()
    out: dict[str, dict[str, str]] = {}
    for entry in ledger.get("files") or []:
        key = str(entry.get("key"))
        values = planned.get("task", planned["by_file"].get(key) or {})
        out[key] = {
            str(row["key"]): values.get(str(row["key"]), str(row.get("translation") or ""))
            for row in entry.get("rows") or []
            if str(row["key"]) in (everywhere or touched[key])
        }
    return out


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

    ``task_result`` 是任务记录里的结果：以前的任务从里面取每个文件当时认出的语言。
    """
    ledger = store.load_ledger(task_id)
    replay = store.load_replay(task_id)
    if ledger is None or replay is None or not ledger.get("rewritable"):
        raise RewriteError("这次任务没有留下可以写回的译文记录，请重新翻译后再改。")
    edits = store.load_edits(task_id)
    planned = plan_edits(ledger, edits, store.load_edit_order(task_id))
    applied = plan_edits(ledger, {})
    ledger = _with_outputs(ledger, edits)
    check_files(ledger)
    missing = skipped.without_output(ledger, replay)
    plan = Plan(replay, planned, task_result)
    written: list[str] = []
    kept: list[str] = []
    try:
        with _replayed(ledger, plan, build_runner=build_runner, stop_requested=stop_requested) as (result, outputs):

            def before() -> AbstractContextManager[tuple[dict[str, Any], list[tuple[Path, Path]]]]:
                # 读一份新的记录：上一遍可能动过里面的设置对象。
                old = Plan(store.load_replay(task_id) or {}, applied, task_result)
                return _replayed(ledger, old, build_runner=build_runner, stop_requested=stop_requested)

            _check_guesses(ledger, plan, outputs, before)
            _publish(task_id, ledger, outputs, written, kept)
    except Exception as exc:
        if not written:
            raise  # 一份都没换：输出文件确实没动
        names = [Path(str(entry.get("output_path") or "")).name for entry in ledger.get("files") or []]
        raise written_then_failed(written, names[len(written) :]) from exc
    return RewriteOutcome(
        written=written,
        result=skipped.restore(result, task_result, replay, missing),
        applied=planned["by_file"],
        skipped=[path.name for path in missing],
        kept=kept,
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
            files=skipped.files_to_replay(replay, skipped.without_output(ledger, replay)),
            settings=request.get("settings"),
            source_root=Path(str(request.get("source_root") or "")),
            options=options,
            source_lang=str(request.get("source_lang") or ""),
        )
        runner.review_replay_plan = plan
        if replay.get("flow") != "task":  # 跳过的文件不在重放清单里：剩下的仍用翻译时的名字，不能改叫跳过的那份
            runner._layout = skipped.layout(replay)
        message = _run(runner, stop_requested=stop_requested)
        payload = _message_payload(message)
        if type(message).__name__ != "DoneMsg":
            raise RewriteError("写回没有完成：" + str(payload.get("message") or "出现意外问题") + "。输出文件没有改动。")
        if plan.misses:
            logger.warning(f"[复核译文] 写回时有 {len(plan.misses)} 次请求记录里没有：{sorted(set(plan.misses))}")
            if "source_text" in plan.misses:
                raise RewriteError("这次读到的原文和翻译时的记录对不上（多半是旧版本翻译的），没有写回，输出文件没有改动。请重新翻译。")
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
        result = _keep_list_path(result, plan.task_result)
        for staged, output in outputs:  # 成品名可能不一样，先逐份换，再换文件夹
            result = _replace_paths(result, str(staged), str(output))
        yield _replace_paths(result, str(staging), original_dir), outputs


def _keep_list_path(result: dict[str, Any], original: Mapping[str, Any]) -> dict[str, Any]:
    """需复核清单只在翻译时写一份（名字可能带 ``_2``），重放时写在临时文件夹里的不算：路径一直用原来那份的，
    这次一处需复核都没有也一样。"""
    review, old = result.get("review"), original.get("review")
    if not isinstance(review, dict) or not isinstance(old, Mapping):
        return result
    kept = {key: value for key, value in review.items() if key != "report_path"}
    return {**result, "review": {**kept, **({"report_path": path} if (path := old.get("report_path")) else {})}}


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


def _publish(
    task_id: str, ledger: Mapping[str, Any], outputs: list[tuple[Path, Path]], written: list[str], kept: list[str]
) -> None:
    """逐份换掉成品。每换好一份就记进 ``written``，出错时调用方据此说明。用户可能改过的先在旁边留一份，
    记进 ``kept``；有一份留不成就一份都不换。"""
    # 先全部检查一遍再动手：中途发现被占用时一个都不覆盖。
    for _staged, output in outputs:
        if _locked(output):
            raise RewriteError(f"「{output.name}」正在 Word / Excel 里打开着，请先关掉它再写回。")
    delivered = DeliveredOutputs(store.delivered_path(task_id), on_kept=lambda copy: kept.append(copy.name))
    # 「本软件输出」标记：copy2 只在 Linux 上带过去，没有它下次扫描会把成品和备份当成原文。
    markers = {output: read_translation_metadata(staged) or read_translation_metadata(output) for staged, output in outputs}
    try:
        for _staged, output in outputs:
            delivered.recognise(output)
            delivered.keep(output, marker=markers[output])
    except OSError as exc:
        raise RewriteError("输出文件可能在交付后改动过，但没能先留一份。请检查磁盘空间和文件夹权限，输出文件未改动。") from exc
    for (staged, output), entry in zip(outputs, ledger.get("files") or [], strict=False):
        store.back_up_previous(task_id, str(entry.get("key")), output)
        with staged_output(output.parent, ".review-rewrite") as publish:
            shutil.copy2(staged, publish)
            replace_output(delivered, publish, output, markers[output])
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
        review.pop("unlocated_count", None)  # 下面的计数只按清单重算
        # 改好的 Excel 公式只是列出来（core/xlsx_formula_text.py），从来不进计数。
        counted = [item for item in items if not isinstance(item, dict) or item.get("category") not in ("formula_text_replaced", "formula_value_fixed")]
        if "total_count" in review:
            review["total_count"] = len(counted)
        if isinstance(review.get("counts"), dict):
            counts: dict[str, int] = {}
            for item in counted:
                severity = str(item.get("severity") or "") if isinstance(item, dict) else ""
                # Excel 按 category 分桶；它的公式项也带 severity，照 severity 数会被界面当成 Word 的分桶。
                if severity and item.get("category") in review["counts"]:
                    severity = str(item["category"])
                counts[severity] = counts.get(severity, 0) + 1
            review["counts"] = counts
        out["review"] = review
    kpi = out.get("kpi")
    if removed and isinstance(kpi, dict) and isinstance(kpi.get("review_text_count"), int):
        out["kpi"] = {**kpi, "review_text_count": max(0, kpi["review_text_count"] - removed)}
    return out


def drop_confirmed_in_files(result: dict[str, Any], sources: set[str]) -> dict[str, Any]:
    """逐文件结果里的同一批条目也拿掉：文件那一行写不写「需复核」看的是它自己的 ``issues``。"""
    out = dict(result)
    for key in ("files", "file_results"):
        if isinstance(out.get(key), list):
            out[key] = [
                {
                    name: [item for item in value if not any(core_state.issue_is_about(item, source) for source in sources)]
                    if name in ("issues", "review_items") and isinstance(value, list) else value
                    for name, value in entry.items()
                }
                if isinstance(entry, Mapping) else entry
                for entry in out[key]
            ]
    return out
