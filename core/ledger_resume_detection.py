"""PPT、文本、字幕（按文件走的页面）扫描时看「这批文件上次没翻完」：读续译记录，不读上次的输出文件。

记录由统一核心写（``core.translation_core.resume_ledger``）。整体审查 12-05 第 15 条①，
maple 12-05 16:03 选「按图做」：弹窗沿用 Excel、Word 那个，标题「此文件上次未翻译完成」，写明已定稿几段、还差几段。

结果的形状和 ``core.resume_detection.detect_previous_output`` 相同（界面同一个弹窗），另带 ``ledger`` 一节：
``selected_dir`` 是上次的输出文件夹，开始翻译时作为 ``resume_output_dir`` 交回，执行器据此找到那次的记录。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from core import process_artifacts
from core.process_artifacts import file_key as _key
from core.translation_core import resume_ledger

#: 过程目录的 kind：按文件走的页面是 ``AdapterTaskRunner`` 的 adapter，Excel、Word 是各自的名字。
KIND = "adapter"


def detect_ledger_previous_output(surface: str, items: list[Any], *, kind: str = KIND) -> dict[str, Any] | None:
    """扫描到的文件最近一次翻译没做完时，交回弹窗要的内容；否则 None。

    ``target_lang`` 是上次的目标语言：界面上选的不一样时弹窗不出（``resumeState``），换了目标语言不接着翻。"""
    if not items:
        return None
    try:
        return _detect(surface, items, kind)
    except Exception:  # noqa: BLE001 - 检测只是给弹窗提供线索，绝不能拖垮扫描
        logger.warning("[续译检测] 读续译记录出错，按没有上一次处理", exc_info=True)
        return None


def _detect(surface: str, items: list[Any], kind: str) -> dict[str, Any] | None:
    scanned = {_key(item.path): str(item.path) for item in items}
    # 每个文件（和目标语言）只看碰到它的最近一次：后来翻过别的文件，不影响它。
    seen: set[tuple[str, str]] = set()
    for directory, metadata in process_artifacts.runs(kind):
        ledger = directory / resume_ledger.LEDGER_NAME
        task = resume_ledger.read_task(ledger) if ledger.is_file() else None
        if task is None or task.get("surface") != surface:
            continue
        target = str(task.get("target") or "")
        task_files = {key for name in task.get("files") or () if (key := _key(name)) in scanned and (key, target) not in seen}
        if not task_files:
            continue
        seen.update((key, target) for key in task_files)
        # 做完了：这几个文件更早的记录不接。
        if not process_artifacts.is_resumable(metadata):
            continue
        # 一句都没翻成也停在这里：开始翻译时读的就是最近这次，不能拿更早那次的数字许诺。
        return _payload(directory, metadata, scanned, task_files, ledger, target)
    return None


def _payload(
    directory: Path,
    metadata: dict,
    scanned: dict[str, str],
    task_files: set[str],
    ledger: Path,
    target_lang: str,
) -> dict[str, Any] | None:
    raw = resume_ledger.file_progress(ledger)
    files: list[dict[str, Any]] = []
    counts = {"full": 0, "partial": 0, "none": 0}
    done_total = left_total = 0
    whole = raw.get("*")
    if whole is not None:
        # Excel、Word：整个任务一起翻，数句子不分文件；碰到的文件都算「部分翻译」。
        total, done = whole
        if done <= 0:
            return None
        done_total, left_total = done, max(0, total - done)
        for key, original in scanned.items():
            status = "partial" if key in task_files else "none"
            counts[status] += 1
            files.append(
                {
                    "path": original,
                    "status": status,
                    "matched_output": None,
                    "untranslated_count": None,
                    "page_done": None,
                    "page_total": None,
                }
            )
        return _result(directory, metadata, files, counts, done_total, left_total, target_lang)
    progress = {_key(name): value for name, value in raw.items()}
    for key, original in scanned.items():
        total, done = progress.get(key, (0, 0)) if key in task_files else (0, 0)
        if done <= 0:
            status, left = "none", None
        else:
            left = max(0, total - done)
            status = "full" if left == 0 else "partial"
            done_total += done
            left_total += left
        counts[status] += 1
        files.append(
            {
                "path": original,
                "status": status,
                "matched_output": None,
                "untranslated_count": left,
                "page_done": None,
                "page_total": None,
            }
        )
    if counts["full"] + counts["partial"] == 0:
        return None
    return _result(directory, metadata, files, counts, done_total, left_total, target_lang)


def _result(
    directory: Path,
    metadata: dict,
    files: list[dict[str, Any]],
    counts: dict[str, int],
    done_total: int,
    left_total: int,
    target_lang: str,
) -> dict[str, Any]:
    output_dir = str(metadata.get("output_dir") or "")
    if output_dir:
        # 记录里存的是比对用的写法（Windows 上全小写）；弹窗显示、交回执行器的用磁盘上的真实写法。
        try:
            output_dir = str(Path(output_dir).resolve())
        except OSError as exc:
            logger.debug(f"上次输出文件夹取真实路径失败，按记录的写法用：{exc!r}")
    created = datetime.fromtimestamp(int(metadata.get("created_ns") or 0) / 1e9)
    label = created.strftime("%m-%d %H:%M")
    return {
        "target_lang": target_lang,
        "candidates": [{"dir": output_dir, "label": label, "timestamp": created.strftime("%Y%m%d_%H%M%S")}],
        "selected_dir": output_dir,
        "files": files,
        "summary": {
            **counts,
            "found": 0,
            "diverged": 0,
            "page_done": None,
            "page_total": None,
            "last_task_stopped": metadata.get("status") == "cancelled",
            "last_time_label": label,
        },
        # 按记录接着翻：已定稿几段、开始翻过的文件里还差几段、上次是不是中途退出（软件关了，状态停在 active）。
        "ledger": {
            "done": done_total,
            "left": left_total,
            "interrupted": metadata.get("status") == "active",
            "run": directory.name,
        },
    }


__all__ = ["detect_ledger_previous_output"]
