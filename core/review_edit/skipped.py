"""写回时跳过翻译时没有生成成品的文件，任务详情里它们保持原样。

- 写文件失败的在译文记录里，只是没有成品；PPT、文本、字幕在翻译这一步就失败的，记录里没有，要看重放的文件清单。
- 跳过的文件在重放时可能写进了临时文件夹，没有交给用户，不能算已生成。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from core.file_progress import file_progress_id
from core.source_layout import SourceLayout

_FILE_LISTS = ("files", "file_results")


def layout(replay: Mapping[str, Any]) -> SourceLayout:
    """翻译时各文件的名字，按完整的文件清单算：根目录外的同名文件带来源文件夹名。"""
    root = Path(str((replay.get("request") or {}).get("source_root") or ""))
    return SourceLayout([item.path for item in replay.get("files") or []], root)


def without_output(ledger: Mapping[str, Any], replay: Mapping[str, Any]) -> list[Path]:
    """这个任务里没有成品的原文件，按翻译时的顺序。"""
    kept = {str(entry.get("path")) for entry in ledger.get("files") or [] if entry.get("output_path")}
    return [Path(item.path) for item in replay.get("files") or [] if str(item.path) not in kept]


def files_to_replay(replay: Mapping[str, Any], skipped: list[Path]) -> list[Any]:
    """PPT、文本、字幕每个文件各翻各的，跳过的不用重放；Word、Excel 整个任务一起定稿，一份都不能少。"""
    files = list(replay.get("files") or [])
    return files if replay.get("flow") == "task" else [item for item in files if Path(item.path) not in skipped]


def restore(
    result: dict[str, Any], original: Mapping[str, Any] | None, replay: Mapping[str, Any], skipped: list[Path]
) -> dict[str, Any]:
    """跳过的文件在文件列表和复核清单里换回任务里原来的那几条，文件数跟着改。"""
    if not skipped:
        return result
    root = Path(str((replay.get("request") or {}).get("source_root") or ""))
    paths = [Path(item.path) for item in replay.get("files") or []]
    names = [path.name for path in paths]
    shown = layout(replay)
    out, before = dict(result), original or {}

    def labels(path: Path) -> set[str]:
        """结果里会用来称呼这个文件的几种写法；同名文件不能只按名字认。"""
        found = {str(path), str(shown.relative(path))}
        if path.is_relative_to(root):
            found.add(str(path.relative_to(root)))
        return found | ({path.name} if names.count(path.name) == 1 else set())

    known = {path: (file_progress_id(path), labels(path)) for path in skipped}

    def about(item: Any, path: Path) -> bool:
        if not isinstance(item, Mapping):
            return False
        file_id, found = known[path]
        if item.get("file_id") == file_id:
            return True
        label = next((str(item[key]) for key in ("source_path", "source_relative_path", "file", "name") if item.get(key)), "")
        return label in found

    def swap(new: Any, old: Any) -> list[Any]:
        """``new`` 里去掉跳过的文件的条目，接上 ``old`` 里它们原来的。"""
        return [item for item in new or [] if not any(about(item, path) for path in skipped)] + [
            item for item in old or [] if any(about(item, path) for path in skipped)
        ]

    for key in _FILE_LISTS:
        if key not in out:
            continue
        entries = [item for item in out[key] or [] if not any(about(item, path) for path in skipped)]
        for path in skipped:
            entry = next((item for item in before.get(key) or [] if about(item, path)), None)
            if entry is None or entry.get("output_path") or entry.get("output"):
                # 以前的版本更新过一次，已经把它写成生成了，指向一个不存在的文件。
                entry = {
                    **(entry or {"name": path.name}),
                    "output_path": "", "success": False, "status": "failed", "error": "翻译时没有生成译文文件。",
                }
                entry.pop("output", None)
            entries.insert(paths.index(path), entry)
        out[key] = entries
    if replay.get("flow") == "task":
        _restore_review(out, before, swap)
    kpi = dict(out.get("kpi") or {})
    for status in ("succeeded", "failed", "unstarted"):
        if f"{status}_file_count" in kpi:
            kpi[f"{status}_file_count"] = sum(item.get("status") == status for item in out.get("files") or [])
    if kpi:
        out["kpi"] = kpi
    return out


def _restore_review(out: dict[str, Any], before: Mapping[str, Any], swap: Callable[[Any, Any], list[Any]]) -> None:
    """PPT、文本、字幕没有重放跳过的文件，清单里本来就没有它们；只有 Word、Excel 要换。"""
    if "issues" in out:
        out["issues"] = swap(out["issues"], before.get("issues"))
    review, old = out.get("review"), before.get("review")
    if not isinstance(review, Mapping) or not isinstance(review.get("items"), list):
        return
    items = swap(review["items"], old.get("items") if isinstance(old, Mapping) else [])
    if items == review["items"]:
        return
    counts: dict[str, int] = {}
    for item in items:
        kind = str(item.get("severity") or item.get("category") or "")  # Word 按严重程度计数，Excel 按类别
        counts[kind] = counts.get(kind, 0) + 1
    out["review"] = {**review, "items": items, "counts": counts, "total_count": len(items)}
    if "review_text_count" in (out.get("kpi") or {}):
        out["kpi"] = {**out["kpi"], "review_text_count": len(items)}
