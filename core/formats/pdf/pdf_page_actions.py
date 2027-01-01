"""PDF 单页重译、换回上一版、取消单页操作。
PdfImageTranslationRunner 通过 PdfPageActionsMixin 用它。

本文件里用到的 core.pdf_image_translation 模块级名字都写成 `_pit.名字`，
运行时到原模块里取，和搬家前是同一个对象，测试对原模块的 patch 也照样生效。
"""

# self 标成 PdfImageTranslationRunner（真正用这些方法的类），类型检查才认得 runner 的属性；
# pyright 不许 self 标成子类，所以本文件关掉这一条。
# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from typing import NamedTuple, TYPE_CHECKING

from core import call_ledger
from core.formats.pdf.pdf_incomplete_page import RETRY_KEPT_ERROR, mark_incomplete, usable
from core.formats.pdf.pdf_layers import copy_page
from core.formats.pdf.pdf_models import INTERRUPTED, PAGES_BEHIND
from core.formats.pdf.pdf_page_checks import check_page
from core.formats.pdf.pdf_page_corrections import corrections_unread, missing_corrections, note_missing, resolve_corrections, saved_corrections, shown_lines
from core.formats.pdf.pdf_review_page_sync import sync_review_pages
from core.formats.pdf.pdf_scan_numbers import number_page, verify_readings
from core.formats.pdf.pdf_vector.common import fitz
from core.internal_switches import SCAN_NUMBER_CONFIRM, is_enabled
from core.output_guard import content_digest, is_locked

if TYPE_CHECKING:
    from core.review_edit.number_choices import Redraw
    from core.formats.pdf.pdf_image_translation import (  # noqa: F401
        PdfImageTranslationRunner,
        Any,
        PdfPageRecord,
        WeightedApiScheduler,
        _PdfPageAction,
        _PreparedPdfFile,
    )


_SCAN_REVIEW_FIELDS = ("inplace_review_items", "ocr_patch_review_items")


def _scan_page_state(page: PdfPageRecord) -> dict[str, Any]:
    state = _pit._page_version_state(page)
    for name in _SCAN_REVIEW_FIELDS:
        state[name] = _pit.copy.deepcopy(getattr(page, name))
    return state


class _ScanReviews:
    """Keep the comparison page and the output summary with the image they describe."""

    def __init__(self, runner: PdfImageTranslationRunner, prepared: _PreparedPdfFile, number: int) -> None:
        self.runner = runner
        self.prepared = prepared
        record = prepared.record
        self.key = (str(record.source_path), number)
        self.cache = runner.__dict__.setdefault("_image_page_reviews", {})
        for review in runner._record_page_reviews_for_output(record):
            self.cache.setdefault((self.key[0], int(review["source_page"])), review)
        self.before = _pit.copy.deepcopy(self.cache.get(self.key))
        self.summary = record.__dict__.get("image_review")
        # Goes back with the file itself, which only the journal of a number page covers (``word``).
        self.word_path = record.translated_docx_path

    def _install(self, review: dict | None) -> None:
        if review is None:
            self.cache.pop(self.key, None)
        else:
            self.cache[self.key] = review
        reviews = self.runner.get_record_page_reviews(self.key[0])
        self.prepared.__dict__["page_reviews"] = reviews
        self.prepared.record.__dict__["page_reviews"] = reviews

    def promote(self, page: PdfPageRecord, *, restore: dict | None = None) -> None:
        review = restore.get("page_review") if restore is not None else self.cache.get(self.key)
        self.keep_previous(page)
        self._install(dict(review, dst_image=page.translated_image_path) if review else None)

    def keep_previous(self, page: PdfPageRecord) -> None:
        """Going back to the previous image brings its comparison page back too."""
        if page.previous_page_state:
            page.previous_page_state["page_review"] = self.before

    def start_over(self) -> None:
        """The comparison page belongs to the old image. A new one that has nothing to review must not inherit it."""
        self.cache.pop(self.key, None)

    def rollback(self, *, word: bool = True) -> None:
        self._install(self.before)
        record = self.prepared.record
        if word:
            record.translated_docx_path = self.word_path
        if self.summary is None:
            record.__dict__.pop("image_review", None)
        else:
            record.__dict__["image_review"] = self.summary


class _ScanFiles:
    """Keep sibling backups until both the output set and the number record have committed."""

    def __init__(self) -> None:
        self.backups: dict[Path, Path | None] = {}
        self.delivered: set[Path] = set()
        self.changes: Any = None

    def begin(self, changes: Any, file: str, page: int) -> None:
        """Every file is backed up. From here on, undoing is the journal's work, also after a kill."""
        changes.begin(file, page, self.backups, self.delivered)
        self.changes = changes

    def commit(self) -> None:
        self.changes.commit()

    def protect(self, path: Path) -> None:
        if path in self.backups:
            return
        if not path.exists():
            self.backups[path] = None
            return
        backup = path.with_name(f".{path.name}.{uuid4().hex}.before-numbers")
        try:
            _pit.shutil.copy2(path, backup)
        except OSError:
            backup.unlink(missing_ok=True)
            raise
        self.backups[path] = backup

    def outputs(self, prepared: _PreparedPdfFile, word: Path | None) -> None:
        for path in (prepared.translated_pdf_path, prepared.compressed_pdf_path, prepared.bilingual_pdf_path,
                     prepared.translated_image_path, word):
            if path:
                self.protect(path)
                self.delivered.add(path)

    def finish(self, committed: bool) -> None:
        try:
            if self.changes:
                # Undoes everything unless it was committed. Whatever cannot be undone now stays on record.
                self.changes.settle()
            else:
                for backup in self.backups.values():
                    if backup:
                        backup.unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            _pit.logger.warning(f"[PDF] 数字重画{'的备份清理' if committed else '没能全部退回'}，下次操作或启动时再试：{exc!r}")


def _copy_page(source: Path, index: int, count: int, target: Path) -> None:
    with fitz.open(source) as document, fitz.open() as single:
        if len(document) != count:
            raise ValueError(f"输出文件现在有 {len(document)} 页，原来是 {count} 页")
        copy_page(document, index, single)
        single.save(target)


class _UnusedPage(NamedTuple):
    """A page that was paid for and passed the checks, but whose Word could not be written with it."""

    made_for: str
    record: PdfPageRecord
    image: bytes
    review: dict | None


RETRY_WAITING = "waiting"
RETRY_STARTED = "started"
RETRY_WITHDRAWN = "withdrawn"


@dataclass
class PageBeforeRetry:
    """The old result of a page that is running again: its record, moved images, and what was found on them.

    A worker holds the page before the image model has a place for it. Until the worker claims it
    (``_claim_retry``) the page still counts as queued: it can be cancelled, and readers see the old result."""

    page: PdfPageRecord
    images: list[tuple[Path, Path]]
    skipped: bool
    repaired: list
    review: dict | None
    running: PdfPageRecord | None = None
    state: str = RETRY_WAITING


class PdfPageActionsMixin:
    # By file and page. A plain rerun has no number record that could keep its image.
    _unused_pages: Mapping[tuple[str, int], _UnusedPage] = {}
    _number_redraw: Redraw | None = None
    # What the person corrected on the page that is being redrawn, by source file and page.
    _corrections_in_use: Mapping[tuple[str, int], list[dict[str, Any]]] = {}
    _restore_numbers: Any = None
    _number_changes: Any = None
    _run_state_path: Path | None = None
    # A text rewrite that had to delete the comparison copy still owes it, unless a redraw writes it first.
    _bilingual_written: Callable[[Path], None] | None = None
    _save_run_state: Any = None
    # Where each page is in the output, as the text rewrite has it on record.
    _output_slots_path: Path | None = None
    _save_output_slots: Callable[[Any, Mapping[str, Any]], None] | None = None
    _busy_files: frozenset[str] | set[str] = frozenset()
    # Pages whose copy missed a rewrite, per file: the field with the path of the copy, the place of the page
    # in the output (None: the output is a picture) and how many pages the output has.
    _pages_behind: Mapping[str, dict[int, tuple[str, int | None, int]]] = {}

    def _keep_edited_outputs(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile) -> None:
        """Before a model is asked: no request is paid for when no copy can be made. ``replace_output`` checks again."""
        record = prepared.record
        paths = (prepared.translated_pdf_path, prepared.compressed_pdf_path, prepared.bilingual_pdf_path,
                 prepared.translated_image_path, record.translated_pdf_path, record.compressed_pdf_path,
                 record.bilingual_pdf_path, record.translated_image_path)
        try:
            for path in filter(None, paths):
                self._outputs.keep(Path(path))
        except OSError as exc:
            raise _pit.PdfPageActionError(
                "输出文件可能在交付后改动过，但没能先留一份。请检查磁盘空间和文件夹权限，输出文件未改动。") from exc

    def _begin_untracked(self, relative_path: str) -> None:
        """No journal covers this change. If the process dies meanwhile, only this file can no longer be continued."""
        if self._save_run_state:
            self._busy_files = self._busy_files | {relative_path}
            self._save_run_state()

    def _end_untracked(self, relative_path: str) -> None:
        if relative_path in self._busy_files:
            self._busy_files = self._busy_files - {relative_path}
            self._save_run_state()

    def _raise_if_interrupted(self, relative_path: str) -> None:
        if relative_path in self._busy_files:
            raise _pit.PdfPageActionError(INTERRUPTED)

    def can_regenerate(self: PdfImageTranslationRunner, source_path: Path) -> bool:
        """Some page of this file could be regenerated now. Ask a loaded runner: after a restart only its numbers can change."""
        return self.can_rerun_pages() and any(
            page.status in _pit._PDF_PAGE_REGENERABLE_STATUSES
            for prepared in self._prepared_files
            if Path(prepared.record.source_path) == source_path and prepared.record.relative_path not in self._busy_files
            for page in prepared.record.pages)

    def _bilingual_settled(self, record: Any) -> None:
        if self._bilingual_written and record.bilingual_pdf_path:
            self._bilingual_written(Path(record.bilingual_pdf_path))

    def _slots_settled(self: PdfImageTranslationRunner, record: Any) -> None:
        """A comparison page that came or went has moved the pages after it."""
        page_map = self._assembled_page_maps.get(str(record.source_path))
        if self._save_output_slots and page_map:
            self._save_output_slots(record, page_map)

    def _refresh_page_copies(self: PdfImageTranslationRunner, record: Any) -> None:
        """The output is rebuilt from the page copies, so one that missed a rewrite is first taken from the output."""
        behind = self._pages_behind.get(record.relative_path)
        if not behind:
            return
        pages = {page.page_number: page for page in record.pages}
        try:
            for number, (field, slot, count) in behind.items():
                target = Path(getattr(pages[number], field))
                staged = target.with_name(f".{target.name}.review-sync")
                try:
                    if slot is None:
                        _pit.shutil.copy2(record.translated_image_path, staged)
                    else:
                        _copy_page(Path(record.translated_pdf_path), slot, count, staged)
                    _pit.os.replace(staged, target)
                finally:
                    staged.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001 - whatever the reason, the old copies must not be used.
            _pit.logger.warning(f"[PDF] 没能从输出文件取回落后的单页副本：{exc!r}")
            raise _pit.PdfPageActionError(PAGES_BEHIND) from exc
        self._pages_behind = {name: left for name, left in self._pages_behind.items() if name != record.relative_path}
        if self._save_run_state:
            self._save_run_state()

    def _tracks_numbers(self: PdfImageTranslationRunner, record: Any, page_number: int) -> bool:
        return bool(self._restore_numbers and is_enabled(SCAN_NUMBER_CONFIRM)
                    and (record.relative_path, page_number) in self.__dict__.get("_number_versions", set()))

    def _settle_numbers(self) -> None:
        """An unfinished undo comes first: it must not run into, or later overwrite, what happens next."""
        try:
            if self._number_changes:
                self._number_changes.settle()
        except (OSError, ValueError) as exc:
            _pit.logger.warning(f"[PDF] 上次没退回的文件仍然退不回去：{exc!r}")
            raise _pit.PdfPageActionError(
                "上次没写完的文件还没恢复，可能正被其他程序打开。请关闭输出的 PDF 和 Word 后再试，本次没有调用模型。") from exc

    def _assemble_scan_version(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile) -> None:
        # The normal repair pass keys its results by image path. A redraw was already
        # checked in staging, and a restored version must retain its original pixels.
        # Do not recheck either against the initial, uncorrected text cache.
        record = prepared.record
        checked = self.__dict__.setdefault("_ocr_repaired_images", set())
        versions = {(str(record.source_path), p.page_number, p.translated_image_path)
                    for p in record.pages if p.translated_image_path}
        self.__dict__["_ocr_repaired_images"] = checked | versions
        self._word_copy_error = ""  # an earlier plain rerun may have left one, and this rebuild may not get as far as the Word
        try:
            self._finalize_file_record(prepared, should_assemble=True, keep_compressed_output=True)
        finally:
            self.__dict__["_ocr_repaired_images"] = checked

    def _made_for(self: PdfImageTranslationRunner, record: Any, page: PdfPageRecord, *models: Any) -> str:
        """An unused page only stands in for a request that would ask for the same thing. Empty: it cannot be told."""
        source = str(record.source_path)
        wanted = [self._settings.pdf.model_dump(mode="json"), self._settings.source_lang,
                  [str(item) for item in self._settings.custom_target_langs or []],
                  [[str(model.provider), model.model] for model in models if model],
                  content_digest(Path(page.translated_image_path)), self._document_contexts.get(source, "")]
        # The image model draws a list translated beforehand. While that list is kept, no glossary, rule or prompt
        # changes the request; without it the page is translated again, with whatever is set by then.
        # 「我的规则」 belong to the run itself and are not active in a rerun.
        texts = self._page_text_cache.get((source, page.page_number))
        hooks = self._inplace_hooks or self._page_text_hooks
        try:
            if texts is None and hooks and hooks.text_requirements:
                texts = hooks.text_requirements(source)
        except Exception as exc:  # noqa: BLE001 - then the page is generated anew, as if none had been kept.
            _pit.logger.warning(f"[PDF] 无法确认翻译要求有没有改过，不沿用已生成的页图：{exc!r}")
            return ""
        return sha256(json.dumps([*wanted, texts], ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()

    def _forget_unused_page(self, key: tuple[str, int]) -> None:
        self._unused_pages = {name: unused for name, unused in self._unused_pages.items() if name != key}

    def _refresh_numbers(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile, page_number: int) -> None:
        save = getattr(self, "_save_number_pages", None)
        if not save or not is_enabled(SCAN_NUMBER_CONFIRM):
            return
        record = prepared.record
        page = next((p for p in record.pages if p.page_number == page_number), None)
        snapshot = number_page(self, record, page) if page else None
        try:
            save([snapshot] if snapshot else [], replace_page=(record.relative_path, page_number))
        except (OSError, ValueError) as exc:
            if self._tracks_numbers(record, page_number):
                raise
            _pit.logger.warning(f"[PDF] 更新数字确认记录失败：{exc!r}")
            self._log("WARN", "数字确认记录暂时无法更新，请重新核对这一页。")

    def rerun_page(
        self: PdfImageTranslationRunner,
        *,
        relative_path: str,
        page_number: int,
        api_scheduler: WeightedApiScheduler | None = None,
        review_api_scheduler: WeightedApiScheduler | None = None,
        number_redraw: Redraw | None = None,
        corrections: list[dict[str, Any]] | None = None,
        version: str = "",
    ) -> dict[str, Any]:
        """Start re-running one page of a finished task; overwrites its output."""
        try:
            page_number = int(page_number)
        except (TypeError, ValueError) as exc:
            raise _pit.PdfPageActionError("页码必须是整数。") from exc
        if self.is_running():
            raise _pit.PdfPageActionError("任务还在运行，请暂停后再做单页操作。")
        if self._finished_output_dir is None:
            raise _pit.PdfPageActionError("此任务没有保留输出目录，无法重新生成单页。")
        # Checked before the per-page checks below, not only at the claim: while
        # a rerun is in flight the page it owns has left ``record.pages``, so the
        # eligibility checks would otherwise answer "this page has no result to
        # regenerate" to someone who simply clicked a second page.
        self._raise_if_rerun_active()
        with self._page_action_lock:
            prepared = self._find_prepared_file(relative_path)
        if prepared is None:
            raise _pit.PdfPageActionError("该任务没有这个文件的逐页记录。")
        record = prepared.record
        if page_number < 1 or page_number > max(0, int(record.page_count)):
            raise _pit.PdfPageActionError(
                f"页码超出范围：{record.name} 共 {record.page_count} 页。"
            )
        # Regenerating drops the existing output file before it rebuilds one.
        # A file that never produced an output has nothing to rebuild from, so
        # the rerun would only delete evidence and then fail the same way.
        if record.status not in {_pit.PDF_OUTPUT_STATE_COMPLETED, _pit.PDF_OUTPUT_STATE_NEEDS_REVIEW}:
            raise _pit.PdfPageActionError(
                f"{record.name} 本次未生成输出文件，无法通过重新生成单页解决；请新建任务。"
            )
        page = next(
            (item for item in list(record.pages) if item.page_number == page_number),
            None,
        )
        if page is None or page.status not in _pit._PDF_PAGE_REGENERABLE_STATUSES:
            raise _pit.PdfPageActionError(
                f"{record.name} 第 {page_number} 页没有可以重新生成的结果。"
            )
        wanted = list(page.corrections)
        if corrections:
            wanted = resolve_corrections(page, version, corrections, lambda: self._shown_lines(record, page))
        self._raise_if_interrupted(record.relative_path)
        with self._rerun_lock:
            self._raise_if_rerun_active(locked=True)
            self._number_redraw = number_redraw
            self._corrections_in_use = {(str(record.source_path), page_number): wanted} if wanted else {}
            self._rerun_page_key = (record.relative_path, page_number)
            self._rerun_error = ""
            thread = _pit.threading.Thread(
                target=self._run_page_rerun,
                args=(prepared, page_number, api_scheduler, review_api_scheduler),
                daemon=True,
                name=f"pdf-page-rerun-{page_number}",
            )
            self._rerun_thread = thread
        thread.start()
        return {
            "action": _pit.PDF_PAGE_ACTION_REGENERATE,
            "relative_path": record.relative_path,
            "name": record.name,
            "page_number": page_number,
            "applies_on": "now",
        }

    def restore_previous_page(self: PdfImageTranslationRunner, *, relative_path: str, page_number: int) -> dict[str, Any]:
        """把一页换回上一版译文，并按新的页图重新生成输出文件。"""
        try:
            page_number = int(page_number)
        except (TypeError, ValueError) as exc:
            raise _pit.PdfPageActionError("页码必须是整数。") from exc
        if self.is_running():
            raise _pit.PdfPageActionError("任务还在运行，请暂停后再做单页操作。")
        if self._finished_output_dir is None:
            raise _pit.PdfPageActionError("此任务没有保留输出目录，无法换回上一版。")
        self._raise_if_rerun_active()
        with self._page_action_lock:
            prepared = self._find_prepared_file(relative_path)
        if prepared is None:
            raise _pit.PdfPageActionError("该任务没有这个文件的逐页记录。")
        record = prepared.record
        if page_number < 1 or page_number > max(0, int(record.page_count)):
            raise _pit.PdfPageActionError(
                f"页码超出范围：{record.name} 共 {record.page_count} 页。"
            )
        if record.status not in {_pit.PDF_OUTPUT_STATE_COMPLETED, _pit.PDF_OUTPUT_STATE_NEEDS_REVIEW}:
            raise _pit.PdfPageActionError(
                f"{record.name} 本次未生成输出文件，无法通过换回上一版解决；请新建任务。"
            )
        page = next(
            (item for item in record.pages if item.page_number == page_number),
            None,
        )
        if page is None or not self._page_image_file(
            prepared,
            page_number,
            page,
            _pit.PDF_PAGE_IMAGE_KIND_PREVIOUS,
        ):
            raise _pit.PdfPageActionError(
                f"{record.name} 第 {page_number} 页没有上一版译文，无法换回。"
            )
        if not page.translated_image_path or not _pit.Path(page.translated_image_path).is_file():
            raise _pit.PdfPageActionError(
                f"{record.name} 第 {page_number} 页的当前译文页图已丢失，无法互换；请重新生成此页。"
            )
        self._raise_if_interrupted(record.relative_path)
        with self._rerun_lock:
            self._raise_if_rerun_active(locked=True)
            self._restore_page_key = (record.relative_path, page_number)
        try:
            self._execute_restore_previous(prepared, page)
        finally:
            self._end_untracked(record.relative_path)
            with self._rerun_lock:
                self._restore_page_key = None
        return {
            "action": "restore_previous",
            "relative_path": record.relative_path,
            "name": record.name,
            "page_number": page_number,
        }

    def check_page(self: PdfImageTranslationRunner, **request: Any) -> dict[str, Any]:
        """「没问题」：见 core/formats/pdf/pdf_page_checks.py。"""
        return check_page(self, _pit._record_needs_review, **request)

    def sync_review_pages(self: PdfImageTranslationRunner, *, relative_path: str) -> dict[str, Any]:
        """输出里附的复核页跟上「没问题」标记：见 core/formats/pdf/pdf_review_page_sync.py。"""
        return sync_review_pages(self, _pit.user_facing_reason, relative_path=relative_path)

    def cancel_page_action(self: PdfImageTranslationRunner, *, relative_path: str, page_number: int) -> dict[str, Any]:
        """Withdraw a queued page action before the resume sends any request.

        While an action is still queued nothing has reached the model yet, so
        dropping the entry leaves the page exactly as it was.  A page that has
        already started is refused: its request cannot be taken back.  Cancelling a
        page with nothing queued is accepted and reports ``cancelled: ""``:
        a second click racing the snapshot refresh must not surface an error.
        """
        try:
            page_number = int(page_number)
        except (TypeError, ValueError) as exc:
            raise _pit.PdfPageActionError("页码必须是整数。") from exc
        with self._page_action_lock:
            prepared = self._find_prepared_file(relative_path)
            if prepared is None:
                raise _pit.PdfPageActionError("该任务没有这个文件的逐页记录。")
            record = prepared.record
            cancelled = ""
            remaining: list[_PdfPageAction] = []
            for action in self._pending_page_actions:
                if action.relative_path == record.relative_path and action.page_number == page_number:
                    cancelled = action.kind
                else:
                    remaining.append(action)
            page = next((item for item in list(record.pages) if item.page_number == page_number), None)
            before = self._requeued_pages.get((record.relative_path, page_number))
            if not cancelled and before is not None and before.state == RETRY_WAITING:
                before.state = RETRY_WITHDRAWN
                cancelled = _pit.PDF_PAGE_ACTION_REGENERATE
            if not cancelled and self._retry_active(record, page_number, page):
                raise _pit.PdfPageActionError(f"第 {page_number} 页已经开始重新生成，无法取消。")
            self._pending_page_actions = remaining
            if cancelled:
                # 取消的是断网后补审核；这张图已经交付，用户以后再点重试是要一张新的。
                self._unreviewed_images.pop((str(record.source_path), page_number), None)
            file_name = record.name
        return {
            "action": "cancel",
            "cancelled": cancelled,
            "relative_path": relative_path,
            "name": file_name,
            "page_number": page_number,
        }

    # ---- queued page actions, applied by the task thread ------------------------

    def _retry_active(self: PdfImageTranslationRunner, record: Any, page_number: int, page: PdfPageRecord | None) -> bool:
        """This page is being generated again and has not settled yet."""
        before = self._requeued_pages.get((record.relative_path, page_number))
        return (before is not None and before.state == RETRY_STARTED
                and record.status != _pit.PDF_OUTPUT_STATE_FAILED
                and (page is None or page.status == "rendered"))

    def _apply_page_action(self: PdfImageTranslationRunner, prepared_files: list, action: _PdfPageAction) -> _PreparedPdfFile | None:
        """Apply one action; return its file when the page has to run again. Hold ``_page_action_lock``."""
        prepared = next((item for item in prepared_files if item.record.relative_path == action.relative_path), None)
        if prepared is None or prepared.record.status == _pit.PDF_OUTPUT_STATE_FAILED:
            return None
        record = prepared.record
        page = next((item for item in record.pages if item.page_number == action.page_number), None)
        if page is None or page.status not in _pit._PDF_PAGE_REGENERABLE_STATUSES:
            # The page changed hands between the request and this point.
            self._log("WARN", f"[{record.name}] 第 {action.page_number} 页状态已变化，已取消本次单页操作。")
            return None
        if action.kind == _pit.PDF_PAGE_ACTION_SKIP:
            self._apply_page_skip(prepared, page)
            return None
        key = (record.relative_path, action.page_number)
        skipped = key in self._user_skipped_pages
        images = self._apply_page_regenerate(prepared, page)
        checks = self._forget_image_checks(record, action.page_number)
        if page.corrections:  # a continued task has pages that were corrected before: the new picture must show them too
            self._corrections_in_use = {**self._corrections_in_use, (str(record.source_path), page.page_number): page.corrections}
        # A file that already produced a PDF must be assembled again after this.
        self._clear_generated_pdf_outputs([prepared])
        self._requeued_pages[key] = PageBeforeRetry(page, images, skipped, *checks)
        return prepared

    def _retry_of(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> PageBeforeRetry | None:
        # No lock: a worker asks while it holds the scheduler's lock, and must not wait for ours there.
        return next((item for item in tuple(self._requeued_pages.values()) if item.running is page_record), None)

    def _retry_worse(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> bool:
        """重新生成没做出能用的译图（没画全、服务出错），而原来有：放回原来的，不拿「没有译文」换掉它。"""
        before = self._retry_of(page_record)
        failed = page_record.placeholder or page_record.status == _pit.PDF_OUTPUT_STATE_FAILED
        return failed and before is not None and usable(before.page)

    def _old_page_is_incomplete(
        self: PdfImageTranslationRunner, page_record: PdfPageRecord, failed_image: Path, review_issues: list[dict[str, Any]],
    ) -> None:
        """断网时先交出去的那张图没画全。再往前有能用的一版就以那一版为准，没有就算翻译失败。"""
        with self._page_action_lock:
            before = self._retry_of(page_record)
            if before is None:
                return
            key = next(key for key, item in self._requeued_pages.items() if item is before)
            good = self._before_late_review.pop(key, None)
            if good is None:
                mark_incomplete(before.page, failed_image, review_issues)
                return
            self._drop_moved_images(before)
            before.page, before.images, before.repaired, before.review = good.page, good.images, good.repaired, good.review

    def _retry_withdrawn(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> bool:
        before = self._retry_of(page_record)
        return before is not None and before.state == RETRY_WITHDRAWN

    def _claim_retry(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> bool:
        """A worker is about to spend on this page: from here on it cannot be cancelled. False: it was cancelled first."""
        with self._page_action_lock:
            before = self._retry_of(page_record)
            if before is None:
                return True
            if before.state == RETRY_WAITING:
                before.state = RETRY_STARTED
            return before.state == RETRY_STARTED

    def _unclaim_retry(self: PdfImageTranslationRunner, page_record: PdfPageRecord) -> None:
        """Nothing was sent after all: the retry can be cancelled again."""
        with self._page_action_lock:
            before = self._retry_of(page_record)
            if before is not None and before.state == RETRY_STARTED:
                before.state = RETRY_WAITING

    def _queue_retry_again(self: PdfImageTranslationRunner, relative_path: str, page_number: int) -> None:
        with self._page_action_lock:
            if not any((item.relative_path, item.page_number) == (relative_path, page_number)
                       for item in self._pending_page_actions):
                self._pending_page_actions.insert(0, _pit._PdfPageAction(
                    kind=_pit.PDF_PAGE_ACTION_REGENERATE, relative_path=relative_path, page_number=page_number))

    def _page_slots(self: PdfImageTranslationRunner, concurrency: int, max_pending: int) -> int:
        """While a retry waits, pages rendered ahead do not take the worker it needs."""
        with self._page_action_lock:
            waiting = any(action.kind == _pit.PDF_PAGE_ACTION_REGENERATE for action in self._pending_page_actions)
        return concurrency if waiting else max_pending

    def _retry_answered(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile, page: PdfPageRecord) -> None:
        """The page has a new result, good or bad: the old one is no longer needed."""
        key = (prepared.record.relative_path, page.page_number)
        with self._page_action_lock:
            before = self._requeued_pages.pop(key, None)
            older = self.__dict__.get("_before_late_review", {}).pop(key, None)
            kept = self._unreviewed_images.get((str(prepared.record.source_path), page.page_number)) if before else None
            if before is not None and kept is not None and kept.queue_again:
                # 新的这张还没审（断网），补审可能审出没画全：原来能用的那版先留着（_old_page_is_incomplete）。
                # 已经留着一版时（又断了一次网）还是留那一版，中间这张没审过。
                if older is None and usable(before.page):
                    before.images = [self._set_aside(*item) for item in before.images]
                    older, before = before, None
                if older is not None:
                    self._before_late_review[key], older = older, None
        self._drop_moved_images(before)
        self._drop_moved_images(older)
        corrections = self._corrections_in_use.get((str(prepared.record.source_path), page.page_number))
        if corrections and self._rerun_page_key is None:  # a rerun after the task settles them itself
            page.corrections = _pit.copy.deepcopy(corrections)  # also on a failed page: for the next try
            prepared.record.corrections_waiting.pop(str(page.page_number), None)
            if page.status in {"success", "emergency_normalized"} and page.translated_image_path and not page.placeholder:
                self._settle_corrections(prepared.record, page.page_number, page.corrections)
            elif page.skipped_oversize:  # this time not drawn by the image model, the only one that prints them
                note_missing(page, page.corrections)

    @staticmethod
    def _set_aside(moved: Path, original: Path) -> tuple[Path, Path]:
        """补审时新的那张也要挪开，名字和这一张会一样：先换个名字。"""
        aside = moved.with_name(f"{_pit.PDF_PAGE_IMAGE_STASH_PREFIX}older.{original.name}")
        try:
            moved.replace(aside)
        except OSError as exc:
            _pit.logger.debug(f"[PDF] 旧译图没能换名：{moved}：{exc!r}")
            return moved, original
        return aside, original

    @staticmethod
    def _drop_moved_images(before: PageBeforeRetry | None) -> None:
        for moved, _original in before.images if before else ():
            try:
                moved.unlink(missing_ok=True)
            except OSError as exc:
                _pit.logger.debug(f"[PDF] 删除挪开的旧译图失败：{moved}：{exc!r}")

    def _remember_corrections(self: PdfImageTranslationRunner, record: Any, entry: dict[str, Any]) -> None:
        """Corrections from the task that is continued: a page that has to be drawn again must show them too."""
        waiting = entry.get("corrections_waiting")
        found = {str(number): saved_corrections(items) for number, items in (waiting if isinstance(waiting, dict) else {}).items()}
        for page in _pit._resume_entry_pages(entry):
            if isinstance(page, dict) and (items := saved_corrections(page.get("corrections"))):
                found[str(page.get("page_number"))] = items
        record.corrections_waiting = {number: items for number, items in found.items() if items and number.isdecimal() and len(number) < 9}
        self._corrections_in_use = {**self._corrections_in_use, **{
            (str(record.source_path), int(number)): items for number, items in record.corrections_waiting.items()}}

    def _restore_retry(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile, page_number: int) -> bool:
        """A retry that got no answer (cancelled, stop, fatal error) gives the old result back. False: not a retry."""
        record = prepared.record
        with self._page_action_lock:
            before = self._requeued_pages.get((record.relative_path, page_number))
            if before is None:
                return False
            if not any(item.page_number == page_number for item in record.pages):
                self._record_page_submitted()
            self._forget_image_checks(record, page_number)
            self._restore_page_image_stash(before.images)
            # One new list instead of remove, append and sort: other threads read it without a lock and
            # must never find the page missing.
            record.pages = sorted([*(item for item in record.pages if item.page_number != page_number), before.page],
                                  key=lambda item: item.page_number)
            del self._requeued_pages[(record.relative_path, page_number)]
            self.__dict__.setdefault("_ocr_repaired_images", set()).update(before.repaired)
            if before.review is not None:
                self.__dict__.setdefault("_image_page_reviews", {})[(str(record.source_path), page_number)] = before.review
            if before.skipped:
                self._user_skipped_pages.add((record.relative_path, page_number))
            key = self._page_status_key(before.page)
            with self._page_status_lock:
                for group in (self._retrying_pages, self._retried_pages, self._recovered_pages, self._placeholder_pages):
                    group.discard(key)
            if before.page.placeholder:
                self._record_page_placeholder(before.page)
            self._record_page_completed(before.page)
        self._log("INFO", f"[{record.name}] 第 {page_number} 页没有重新生成，已保留原来的结果。")
        return True

    def _settle_retries(self: PdfImageTranslationRunner, prepared_files: list, uncollected: Mapping[Any, tuple[Any, Any]]) -> None:
        """Every worker is done. After a fatal error some answers were never collected: keep those, they are paid for."""
        for future, (prepared, page) in uncollected.items():
            before = self._retry_of(page)
            if before is None or before.state != RETRY_STARTED or not future.done() or future.cancelled():
                continue
            if future.exception() is None and future.result().status != _pit.PDF_PAGE_STATUS_STOPPED_UNSTARTED:
                _pit._copy_page_record(future.result(), page)
                if self._retry_worse(page):
                    continue  # the loop below gives the old result back
                self._record_page_completed(page)
                self._retry_answered(prepared, page)
        by_path = {prepared.record.relative_path: prepared for prepared in prepared_files}
        for (path, page_number), before in tuple(self._requeued_pages.items()):
            page = before.running
            if page is not None and before.state == RETRY_STARTED and page.status in {"success", "emergency_normalized"}:
                # Delivered first, and the fatal error came after that (its review, or one more drawing).
                self._record_page_completed(page)
                self._retry_answered(by_path[path], page)
            else:
                self._restore_retry(by_path[path], page_number)

    def _take_page_action(self: PdfImageTranslationRunner, kind: str, in_flight: Iterable[tuple[Any, Any]]) -> _PdfPageAction | None:
        """Take the first queued action of this kind, except for pages a worker still owns."""
        owned = {(prepared.record.relative_path, page.page_number) for prepared, page in in_flight}
        # 等读字的服务恢复的重试，排在还没开始的页后面，不占它们的名额。
        # 跳过不发请求，不用等。
        waits = kind == _pit.PDF_PAGE_ACTION_REGENERATE and self._pages_left and self._reader_rest.resting()
        later = self._retries_for_reader if waits else set()
        for action in self._pending_page_actions:
            page_key = (action.relative_path, action.page_number)
            if action.kind == kind and page_key not in owned and page_key not in later:
                self._retries_for_reader.discard(page_key)
                self._pending_page_actions.remove(action)
                return action
        return None

    def _apply_waiting_skips(self: PdfImageTranslationRunner, prepared_files: list, in_flight: Iterable[tuple[Any, Any]] = ()) -> None:
        with self._page_action_lock:
            while action := self._take_page_action(_pit.PDF_PAGE_ACTION_SKIP, in_flight):
                self._apply_page_action(prepared_files, action)

    def _next_requeued_page(
        self: PdfImageTranslationRunner, prepared_files: list, in_flight: Collection[tuple[Any, Any]],
        concurrency: int,
    ) -> tuple[_PreparedPdfFile, PdfPageRecord] | None:
        """Render the next page queued to run again. It stays queued, and can be cancelled, until a worker claims it."""
        while len(in_flight) < concurrency:
            with self._page_action_lock:
                action = self._take_page_action(_pit.PDF_PAGE_ACTION_REGENERATE, in_flight)
                if action is None:
                    return None
                prepared = self._apply_page_action(prepared_files, action)
            if prepared is None:
                continue
            rendered = list(self._iter_rendered_pages([prepared], only_page=action.page_number))
            if rendered:
                with self._page_action_lock:
                    self._requeued_pages[(prepared.record.relative_path, action.page_number)].running = rendered[0][1]
                return rendered[0]
        return None

    def _settle_page_actions(self: PdfImageTranslationRunner, prepared_files: list, *, ending: bool) -> bool:
        """Before the files are written: True when a queued page runs first, otherwise no more actions are taken.

        Retries stay queued for the page loop, so each keeps its old result until it really starts. A task
        that is stopping still accepts a skip, which needs no request, and drops the retries."""
        with self._page_action_lock:
            if ending or self._stop_event.is_set():
                self._pending_page_actions = [
                    action for action in self._pending_page_actions if action.kind == _pit.PDF_PAGE_ACTION_SKIP]
            self._apply_waiting_skips(prepared_files)
            self._page_actions_open = bool(self._pending_page_actions)
            return self._page_actions_open

    def _close_page_actions(self: PdfImageTranslationRunner) -> None:
        with self._page_action_lock:
            self._page_actions_open = False
            self._pending_page_actions = []
            self._requeued_pages = {}
            for older in self._before_late_review.values():
                self._drop_moved_images(older)
            self._before_late_review = {}

    def _forget_image_checks(self: PdfImageTranslationRunner, record: Any, page_number: int) -> tuple[list, dict | None]:
        """The new image may get the old one's file name; what was found on the old image must not count for it.

        Returns what was dropped, for a retry that has to be taken back."""
        key = (str(record.source_path), page_number)
        repaired = self.__dict__.get("_ocr_repaired_images", set())
        # A page worker may add to this set right now, so walk a copy.
        dropped = [item for item in tuple(repaired) if item[:2] == key]
        repaired.difference_update(dropped)
        review = self.__dict__.get("_image_page_reviews", {}).pop(key, None)
        with self._page_text_lock:
            self.__dict__.get("_redrawn_ocr_cache", {}).pop(key, None)
        return dropped, review

    def _run_page_rerun(
        self: PdfImageTranslationRunner,
        prepared: _PreparedPdfFile,
        page_number: int,
        api_scheduler: WeightedApiScheduler | None,
        review_api_scheduler: WeightedApiScheduler | None,
    ) -> None:
        record = prepared.record
        error = ""
        try:
            # 任务结束后的单页重新生成在自己的线程里跑，任务的账本早已收尾：另开一本，接着写进同一个
            # 过程目录的 ledger.jsonl（开头一行标 rerun_page），这次的调用和用量才查得到。
            with (
                call_ledger.task_ledger() as ledger,
                _pit.provider_key_overrides(self._key_overrides),
            ):
                work_dir = self._process_work_dir
                if work_dir is not None and Path(work_dir).is_dir():
                    ledger.attach(work_dir, rerun_page=page_number, file=record.relative_path)
                try:
                    self._execute_page_rerun(
                        prepared,
                        page_number,
                        api_scheduler,
                        review_api_scheduler,
                    )
                finally:
                    try:
                        ledger.summary(close=True)
                    except Exception as exc:  # noqa: BLE001 - statistics never fail a rerun
                        _pit.logger.warning(f"单页重新生成的账本汇总失败：{exc!r}")
        except _pit.PdfPageActionError as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - rerun failure becomes a panel message.
            _pit.logger.exception("PDF 单页重新生成失败")
            error = _pit.user_facing_reason(
                exc,
                fallback="重新生成这一页时出现了未预期的问题，输出文件未更新。",
            )
        finally:
            if self._number_redraw:
                self._number_redraw.release(error)
                self._number_redraw = None
            self._corrections_in_use = {}
            self._end_untracked(record.relative_path)
        if error:
            self._log(
                "ERROR",
                f"[{record.name}] 第 {page_number} 页重新生成失败：{error}",
            )
        with self._rerun_lock:
            self._rerun_page_key = None
            self._rerun_error = error
            self._rerun_thread = None

    def _page_review_model(self: PdfImageTranslationRunner) -> tuple[Any, int]:
        """重新生成一页时用的审核模型和它的并发；用不了就说明原因。"""
        try:
            model = _pit.resolve_effective_model_config(self._settings, _pit.ROLE_PDF_REVIEW)
            concurrency = _pit.resolve_pdf_review_concurrency(self._settings, mode=_pit.runtime_mode(model))
        except Exception as exc:  # noqa: BLE001 - init converted to a panel message.
            _pit.logger.debug(f"[PDF] 单页重生成解析审核模型配置失败原始错误：{exc!r}")
            raise _pit.PdfPageActionError(
                "逐页审核模型的设置不可用：" + _pit.user_facing_reason(exc, fallback="请在设置中检查逐页审核模型的连接。")
            ) from exc
        if not _pit.provider_supports_capability(model.provider, "vision_text"):
            raise _pit.PdfPageActionError(_pit.unsupported_capability_message("逐页审核模型", model.provider, "vision_text"))
        if not model.model:
            raise _pit.PdfPageActionError("逐页审核模型的名称不能为空。")
        return model, concurrency

    def _execute_page_rerun(
        self: PdfImageTranslationRunner,
        prepared: _PreparedPdfFile,
        page_number: int,
        api_scheduler: WeightedApiScheduler | None,
        review_api_scheduler: WeightedApiScheduler | None,
    ) -> None:
        record = prepared.record
        rerun_started = _pit.time.monotonic()
        if self._number_redraw:
            self._number_changes = self._number_redraw.changes()
        self._settle_numbers()
        self._refresh_page_copies(record)
        # A finished run may have left the stop flag set (user stop / end-paused).
        # Leaving it set would make ``_process_prepared_pages`` refuse to submit
        # the very page this rerun exists to produce.
        self._stop_event.clear()
        self._pause_event.clear()
        self._stop_reason = ""
        self._fatal_model_error = ""
        self._fatal_review_model_error = ""
        self._stop_wait_started_at = None
        self._stop_wait_last_emit = 0.0

        # Resolved fresh rather than cached from the run: settings may have been
        # fixed since (a corrected API key is the common case), and a retained
        # terminal runner should not sit on key material it does not need.
        try:
            model_config = _pit.resolve_effective_model_config(self._settings, _pit.ROLE_IMAGE)
        except Exception as exc:  # noqa: BLE001 - init converted to a panel message.
            _pit.logger.debug(f"[PDF] 单页重生成解析翻译模型配置失败原始错误：{exc!r}")
            raise _pit.PdfPageActionError(
                "图像翻译模型的设置不可用："
                + _pit.user_facing_reason(exc, fallback="请在设置中检查图像翻译模型的连接。")
            ) from exc
        if not _pit.provider_supports_capability(model_config.provider, "image"):
            raise _pit.PdfPageActionError(
                _pit.unsupported_capability_message(
                    "图像翻译模型", model_config.provider, "image"
                )
            )
        if not model_config.model:
            raise _pit.PdfPageActionError("图像翻译模型的名称不能为空。")

        review_model_config = None
        review_concurrency = 1
        if self._settings.pdf.review_enabled:
            review_model_config, review_concurrency = self._page_review_model()

        max_attempts = _pit.max_page_generation_attempts(self._settings.pdf.page_retry_attempts)
        self._review_total = max_attempts
        scheduler = api_scheduler or _pit.WeightedApiScheduler(1)
        same_review_group = (
            review_model_config is not None
            and _pit._api_group_signature_from_config(model_config)
            == _pit._api_group_signature_from_config(review_model_config)
        )
        review_scheduler = review_api_scheduler or (
            scheduler if same_review_group else _pit.WeightedApiScheduler(review_concurrency)
        )

        page = next(
            (item for item in record.pages if item.page_number == page_number),
            None,
        )
        if page is None or page.status not in _pit._PDF_PAGE_REGENERABLE_STATUSES:
            raise _pit.PdfPageActionError(
                f"{record.name} 第 {page_number} 页的结果已发生变化，已取消本次重新生成。"
            )
        # A model request can outlive the process. Leave the last delivered page at its
        # original path until the new image exists and has passed the checks.
        tracked = self._number_redraw or self._tracks_numbers(record, page_number)
        word = self._replaceable_word_copy(record, prepared) if tracked else None
        if word and is_locked(word):
            raise _pit.PdfPageActionError("附带的 Word 正被其他程序打开。请先关闭 Word 再试，本次没有调用模型。")
        self._keep_edited_outputs(prepared)
        self._log(
            "INFO",
            f"[{record.name}] 开始重新生成第 {page_number} 页：仅在成功后替换译文页和输出文件。",
        )
        # 事务边界。这一步之前先把「回滚需要的一切」拍下来：页记录本身、这份文件
        # 的产物字段和状态、逐页计数。重生成失败（模型 Key 失效是最常见的一种）时
        # 全部还原，磁盘上的高清/压缩 PDF 也从未被动过——旧版本从头到尾还在。
        page_backup = _pit.copy.deepcopy(page)
        artifact_backup = _pit._file_artifact_snapshot(record)
        counters_backup = self._page_counters_snapshot()
        committed = False
        snapshot: dict = {}
        readings: list[dict] = []
        files = _ScanFiles()
        stage = TemporaryDirectory(dir=prepared.translated_pages_dir, prefix=".numbers-") if tracked else None
        reviews = _ScanReviews(self, prepared, page_number)
        work = prepared
        if stage:
            work = _pit.copy.copy(prepared)
            work.translated_pages_dir = Path(stage.name)
        if not stage:
            self._begin_untracked(record.relative_path)
        page_key = (record.relative_path, page_number)
        corrections = self._corrections_in_use.get((str(record.source_path), page_number))
        plain = stage is not None and not self._number_redraw and not corrections
        made_for = self._made_for(record, page_backup, model_config, review_model_config) if plain else ""
        unused = self._unused_pages.get(page_key) if made_for else None
        if unused and unused.made_for != made_for:
            unused = None
        stashed = self._apply_page_regenerate(work, page)
        # 上次停掉审核的原因可能已经修好（改了密钥、充了值）：这一页重新送审。
        switched_off, self._review_switched_off = self._review_switched_off, ""
        self._review_input_guard = _pit.ImageInputGuard()
        try:
            try:
                reviews.start_over()
                if unused:
                    self._log("INFO", f"[{record.name}] 第 {page_number} 页使用上次已经生成的页图，不再调用图像模型。")
                    ready = _pit.copy.deepcopy(unused.record)
                    image = work.translated_pages_dir / Path(ready.translated_image_path).name
                    image.write_bytes(unused.image)
                    ready.translated_image_path = str(image)
                    record.pages.append(ready)
                    record.pages.sort(key=lambda item: item.page_number)
                    self._restore_page_counters(counters_backup)
                    if unused.review:
                        reviews.cache[reviews.key] = _pit.copy.deepcopy(unused.review)
                else:
                    self._process_prepared_pages(
                        [work],
                        max_attempts=max_attempts,
                        scheduler=scheduler,
                        review_scheduler=review_scheduler,
                        model_config=model_config,
                        review_model_config=review_model_config,
                        concurrency=1,
                        total_pages=max(1, int(record.page_count)),
                    )
            except (_pit.ImageModelUnavailableError, _pit.PdfReviewModelUnavailableError):
                # _process_prepared_pages 探测到模型/审核模型致命不可用时是直接把异常
                # raise 出来的（它自己在 finally 里说了「致命错误直接 raise 出去，收敛
                # 循环再也回不来」），不是正常返回后再让调用方去看 self._fatal_model_error
                # 标志位——下面 `if self._fatal_model_error:` 那行如果没有这个 except
                # 接住异常，永远走不到：能把这个标志位设成真的两处（本文件内）都紧跟着
                # raise。这里必须真的接住它，用户看到的 toast 才带得上「旧产物已保留」。
                pass
            finally:
                # 这句话说的是整个任务：别的页当时没审就留着，也不因为这一页添上。
                self._review_switched_off = switched_off
            drawn = next((p for p in record.pages if p.page_number == page_number), None)
            # 画好之后模型才用不了：新页图已经付过钱，照样交付、写明问题或没审核。
            kept = bool(self._fatal_model_error and not self._number_redraw and drawn is not None
                        and drawn.status in {"success", "emergency_normalized"}
                        and drawn.translated_image_path and not drawn.placeholder)
            if self._fatal_model_error and not kept:
                # finally 块里会把这一页和文件记录整体回滚（见下方 committed 分支），
                # 旧的译文页、高清/压缩 PDF 全都原样保留——异常消息本身要把这句话
                # 说出来，用户看到的是 toast，不是这段代码的回滚逻辑（低-旧产物提示）。
                raise _pit.PdfPageActionError(
                    f"{_pit._with_sentence_end(self._fatal_model_error)}"
                    "已保留上一版译文页和输出文件，本次改动未生效。"
                )
            if self._fatal_model_error:
                self._log("WARN", f"[{record.name}] 第 {page_number} 页："
                          f"{_pit._with_sentence_end(self._fatal_model_error)}已采用这之前画好的一版。")
            if drawn is not None and drawn.placeholder and usable(page_backup) and not (corrections or self._number_redraw):
                # 「已改为失败占位页」说的是没保留上一版时的结果，这里不成立
                said = bool(drawn.error) and not drawn.incomplete and "占位页" not in drawn.error
                reason = _pit._with_sentence_end(drawn.error) if said else ""
                raise _pit.PdfPageActionError(f"{reason}{RETRY_KEPT_ERROR}")
            if corrections:
                self._settle_corrections(record, page_number, corrections)
            if self._number_redraw:
                updated = next((p for p in record.pages if p.page_number == page_number), None)
                if updated is None or updated.status != "success" or updated.placeholder or not updated.translated_image_path:
                    reason = getattr(updated, "error", "") or self._fatal_review_model_error
                    raise _pit.PdfPageActionError(
                        f"{_pit._with_sentence_end(reason) if reason else ''}数字未能写入，已保留上一版译文。")
                snapshot = number_page(self, record, updated) or {}
                context = self._page_text_contexts.get((str(record.source_path), page_number))
                ocr = getattr(context, "number_readings", {}).get(snapshot.get("image"))
                if ocr is None:
                    ocr = self._read_redrawn_image_ocr(Path(updated.translated_image_path).read_bytes())
                try:
                    readings = verify_readings(self._number_redraw.snapshot, ocr)
                except ValueError as exc:
                    self._number_redraw.discard_image()
                    raise _pit.PdfPageActionError(str(exc)) from exc
                if any(item["unverified"] for item in readings):
                    updated.quality_flags.append("scan_numbers_unverified")
                    updated.quality_message = "；".join(filter(None, (
                        updated.quality_message, "部分数字无法核实，请对照原图复核。",
                    )))
                for item in page_backup.inplace_review_items:
                    if item not in updated.inplace_review_items:
                        updated.inplace_review_items.append(_pit.copy.deepcopy(item))
            if stage:
                updated = next(p for p in record.pages if p.page_number == page_number)
                if not updated.translated_image_path or updated.placeholder:
                    raise _pit.PdfPageActionError(RETRY_KEPT_ERROR)
                files.outputs(prepared, self._replaceable_word_copy(record, prepared))
                current = Path(page_backup.translated_image_path)
                previous = prepared.translated_pages_dir / f"{_pit.PDF_PAGE_IMAGE_PREVIOUS_PREFIX}{current.name}"
                candidate = Path(updated.translated_image_path)
                # Asked again: the list of texts may have been made, and kept, only now.
                made_for = self._made_for(record, page_backup, model_config, review_model_config) if plain else ""
                unused = None
                if made_for:
                    unused = _UnusedPage(made_for, _pit.copy.deepcopy(updated), candidate.read_bytes(),
                                         _pit.copy.deepcopy(reviews.cache.get(reviews.key)))
                target = prepared.translated_pages_dir / candidate.name
                if candidate.parent != work.translated_pages_dir or current.parent != prepared.translated_pages_dir:
                    raise _pit.PdfPageActionError("译文页图不在任务的页面存档中。")
                for path in (current, previous, target, self._run_state_path, self._output_slots_path):
                    if path:
                        files.protect(path)
                files.begin(self._number_changes, record.relative_path, page_number)
                keep = work.translated_pages_dir / previous.name
                _pit.shutil.copy2(current, keep)
                _pit.os.replace(keep, previous)
                _pit.os.replace(candidate, target)
                if current != target:
                    current.unlink()
                updated.translated_image_path = str(target)
                updated.previous_image_path = str(previous)
                updated.previous_page_state = _scan_page_state(page_backup)
                reviews.promote(updated)
                self._assemble_scan_version(prepared)
            else:
                self._finalize_file_record(prepared, should_assemble=True)
            if record.status == _pit.PDF_OUTPUT_STATE_FAILED:
                # 装配失败：旧产物还在磁盘上（新产物是先写临时文件再原子替换的），
                # 所以这里同样要整体回滚，而不是把这份文件留在「失败」上——同样要
                # 把「旧产物没丢」说进异常消息（低-旧产物提示），不能只在 record.error
                # 缺失时走默认文案才带这句话。
                reason = _pit._with_sentence_end(
                    record.error or "页面重新生成后，未能重新生成输出文件。"
                )
                raise _pit.PdfPageActionError(f"{reason}已保留上一版，输出文件未改动。")
            if stage and self._word_copy_error:
                # The PDF and its Word are delivered together: both new, or both as before.
                saved = ""
                if unused:
                    self._unused_pages = {**self._unused_pages, page_key: unused}
                    saved = "新页图已经保存，再试不会重复收取生图费用。"
                raise _pit.PdfPageActionError(
                    f"附带的 Word 没能更新：{_pit._with_sentence_end(self._word_copy_error)}"
                    f"已保留上一版，输出文件未改动。{saved}")
            self._slots_settled(record)
            if stage and self._save_run_state:
                self._save_run_state()  # belongs to the same undo as the files it describes
            if self._number_redraw:
                self._number_redraw.commit(snapshot.get("image"), readings)
                files.commit()
                self._restore_numbers = self._number_redraw.restore_callback()
                self.__dict__.setdefault("_number_versions", set()).add((record.relative_path, page_number))
            elif stage:
                self._refresh_numbers(prepared, page_number)
                files.commit()
            committed = True
            self._forget_unused_page(page_key)
            self._bilingual_settled(record)
        finally:
            files.finish(committed)
            if not committed:
                reviews.rollback(word=stage is not None)
            if stage:
                try:
                    stage.cleanup()
                except OSError as exc:
                    _pit.logger.warning(f"[PDF] 临时页图清理失败：{exc!r}")
            if committed and not stage:
                self._commit_page_image_stash(prepared, stashed, page_backup=page_backup)
                for item in record.pages:
                    if item.page_number == page_number:
                        reviews.keep_previous(item)
            elif not committed:
                self._restore_page_image_stash(stashed)
                self._restore_page_after_failed_rerun(
                    prepared,
                    page_number=page_number,
                    page_backup=page_backup,
                    artifact_backup=artifact_backup,
                    counters_backup=counters_backup,
                )
                if page_key in self._unused_pages and self._save_run_state:
                    self._save_run_state()  # the image outlives a restart, next to the page as it was put back
            if not stage:
                self._end_untracked(record.relative_path)
        if not stage:
            self._refresh_numbers(prepared, page_number)
        self._rewrite_finished_report(extra_elapsed_sec=_pit.time.monotonic() - rerun_started)

    def _settle_corrections(self: PdfImageTranslationRunner, record: Any, page_number: int, corrections: list[dict]) -> None:
        """The new page keeps them for the next redraw, and says so when one cannot be found on it."""
        updated = next((page for page in record.pages if page.page_number == page_number), None)
        if updated is None or updated.placeholder or updated.status not in {"success", "emergency_normalized"}:
            reason = getattr(updated, "error", "") or self._fatal_review_model_error
            raise _pit.PdfPageActionError(
                f"{_pit._with_sentence_end(reason) if reason else ''}没能按改正重画，已保留上一版译文。")
        updated.corrections = _pit.copy.deepcopy(corrections)
        # Checked against the corrections already. The repair pass only knows the first reading.
        self.__dict__.setdefault("_ocr_repaired_images", set()).add(
            (str(record.source_path), page_number, updated.translated_image_path))
        try:
            ocr = self._read_redrawn_image_ocr(Path(updated.translated_image_path).read_bytes())
            if ocr and ocr[0]:
                note_missing(updated, missing_corrections(corrections, ocr[0]))
            else:
                corrections_unread(updated)
        except Exception as exc:  # noqa: BLE001 - the page is paid for: it is delivered and marked
            _pit.logger.debug(f"[PDF] 第 {page_number} 页核对改正失败：{exc!r}")
            updated.quality_flags = list(dict.fromkeys([*updated.quality_flags, "correction_missing"]))
            updated.quality_message = "；".join(filter(None, (updated.quality_message, "本机核对没做成，请对照原页看一遍")))

    def _shown_lines(self: PdfImageTranslationRunner, record: Any, page: PdfPageRecord) -> list[tuple[str, list[float] | None]]:
        try:
            rows = self._read_redrawn_image_ocr(Path(page.translated_image_path).read_bytes())
        except Exception as exc:  # noqa: BLE001 - the list the page was drawn from still says what stands on it
            _pit.logger.debug(f"[PDF] 第 {page.page_number} 页改正前没读出译图上的字：{exc!r}")
            rows = None
        pairs = self._page_text_cache.get((str(record.source_path), page.page_number)) or ()
        return shown_lines(rows, pairs, page.corrections)

    def _execute_restore_previous(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile, page: PdfPageRecord) -> None:
        record = prepared.record
        page_number = int(page.page_number)
        started = _pit.time.monotonic()
        self._settle_numbers()
        self._refresh_page_copies(record)
        self._log(
            "INFO",
            f"[{record.name}] 第 {page_number} 页开始换回上一版：重新生成输出文件，不调用模型。",
        )
        # 和单页重生成同一条事务纪律：先把「回滚需要的一切」拍下来。区别只在于
        # 这里没有模型调用，失败的成因只剩装配本身。
        page_backup = _pit.copy.deepcopy(page)
        artifact_backup = _pit._file_artifact_snapshot(record)
        counters_backup = self._page_counters_snapshot()
        # 成功路径故意不动 runner 的全局逐页计数器（_completed_page_count 等）：
        # 任务已终态，进度消息不再发，终态界面读的是 record.pages 重算出的记录级
        # 计数（_refresh_file_record_counts），口径以 record 为准。失败路径回滚
        # 计数器只是把快照原样放回，不是「成功也该调」的另一半。
        # 高清版装配是原子替换，可压缩版在它之后才装：压缩版失败时高清版已经换成
        # 新内容了。先留一份高清版原件，回滚时放回去，换回才真的「输出文件不动」。
        try:
            hd_backup = None if self._tracks_numbers(record, page_number) else self._backup_output_file(record.translated_pdf_path)
        except OSError as exc:
            reason = _pit._with_sentence_end(
                _pit.user_facing_reason(exc, fallback="无法在输出文件夹里留一份当前的高清 PDF。")
            )
            raise _pit.PdfPageActionError(f"{reason}本次换回未进行。") from exc
        moves = None
        committed = False
        files = _ScanFiles()
        tracked = self._tracks_numbers(record, page_number)
        reviews = _ScanReviews(self, prepared, page_number)
        try:
            self._keep_edited_outputs(prepared)
            if tracked:
                files.outputs(prepared, self._replaceable_word_copy(record, prepared))
                for path in (*self._version_paths(prepared, page), self._run_state_path, self._output_slots_path):
                    if path:
                        files.protect(path)
                files.begin(self._number_changes, record.relative_path, page_number)
            else:
                self._begin_untracked(record.relative_path)
            moves = self._swap_page_versions(prepared, page)
            try:
                reviews.promote(page, restore=page_backup.previous_page_state)
                if tracked:
                    self._assemble_scan_version(prepared)
                else:
                    self._finalize_file_record(prepared, should_assemble=True, keep_compressed_output=True)
            except _pit._CompressedRebuildFailed as exc:
                reason = _pit._with_sentence_end(str(exc))
                raise _pit.PdfPageActionError(f"{reason}已保留当前版本，本次换回未生效。") from exc
            if record.status == _pit.PDF_OUTPUT_STATE_FAILED:
                reason = _pit._with_sentence_end(
                    record.error or "换回上一版后，未能重新生成输出文件。"
                )
                raise _pit.PdfPageActionError(f"{reason}已保留当前版本，本次换回未生效。")
            if tracked:
                if self._word_copy_error:
                    raise _pit.PdfPageActionError(
                        f"附带的 Word 没能更新：{_pit._with_sentence_end(self._word_copy_error)}"
                        "已保留当前版本，本次换回未生效。")
            self._slots_settled(record)
            if tracked:
                if self._save_run_state:
                    self._save_run_state()
                snapshot = number_page(self, record, page) or {}
                if not self._restore_numbers(record.relative_path, page_number, snapshot.get("image")):
                    self._refresh_numbers(prepared, page_number)
                files.commit()
            committed = True
            self._bilingual_settled(record)
        except _pit.PdfPageActionError:
            raise
        except Exception as exc:  # noqa: BLE001 - 失败变成一条面板消息。
            _pit.logger.exception("PDF 单页换回上一版失败")
            reason = _pit._with_sentence_end(
                _pit.user_facing_reason(exc, fallback="换回上一版时出现了未预期的问题。")
            )
            raise _pit.PdfPageActionError(f"{reason}已保留当前版本，本次换回未生效。") from exc
        finally:
            files.finish(committed)
            if not committed:
                reviews.rollback(word=tracked)
            # 互换中途失败会自行撤销改名，高清版尚未动过，只需清掉备份。
            if not committed and moves is not None:
                if not tracked:
                    self._put_back_output_file(record.translated_pdf_path, hd_backup)
                    self._undo_page_version_swap(moves)
                _pit._copy_page_record(page_backup, page)
                _pit._restore_file_artifacts(record, artifact_backup)
                self._refresh_file_record_counts(record)
                self._restore_page_counters(counters_backup)
                self._log(
                    "WARN",
                    f"[{record.name}] 第 {page_number} 页换回上一版失败，已保留当前版本，输出文件未改动。",
                )
            elif hd_backup is not None:
                hd_backup.unlink(missing_ok=True)
        if not tracked:
            self._refresh_numbers(prepared, page_number)
        self._rewrite_finished_report(extra_elapsed_sec=_pit.time.monotonic() - started)
        self._log(
            "OK",
            f"[{record.name}] 第 {page_number} 页已换回上一版，输出文件已重新装配。",
        )

    @staticmethod
    def _version_paths(prepared: _PreparedPdfFile, page: PdfPageRecord) -> tuple[Path, Path, Path, Path, Path]:
        base_dir = prepared.translated_pages_dir
        current = _pit.Path(page.translated_image_path)
        previous = _pit.Path(page.previous_image_path)
        # 上一版的文件名就是「当初那一版的页图名」加了前缀，去掉前缀正好换回它原来
        # 的名字——模型换过输出格式时后缀跟着变，这条也照样成立。
        restored_current = base_dir / previous.name.removeprefix(_pit.PDF_PAGE_IMAGE_PREVIOUS_PREFIX)
        swapped_previous = base_dir / f"{_pit.PDF_PAGE_IMAGE_PREVIOUS_PREFIX}{current.name}"
        temp = base_dir / f"{_pit.PDF_PAGE_IMAGE_SWAP_PREFIX}{current.name}"
        for path in (current, previous, restored_current, swapped_previous, temp):
            if not _pit._path_is_within(path, base_dir):
                raise _pit.PdfPageActionError("此页的译文页图不在任务的页面存档中，已取消换回。")
        return current, previous, restored_current, swapped_previous, temp

    def _swap_page_versions(
        self: PdfImageTranslationRunner,
        prepared: _PreparedPdfFile,
        page: PdfPageRecord,
    ) -> list[tuple[Path, Path]]:
        """三步互换这一页的当前版与上一版（文件与页记录一起），返回已完成的改名。

        三步都是同目录 os.replace：当前版→中转名、上一版→当前版的位置、中转名→
        上一版的位置。中途失败按相反顺序还原，磁盘上不会留下半套。
        """
        current, previous, restored_current, swapped_previous, temp = self._version_paths(prepared, page)
        done: list[tuple[Path, Path]] = []
        try:
            temp.unlink(missing_ok=True)
            for src, dst in ((current, temp), (previous, restored_current), (temp, swapped_previous)):
                _pit.os.replace(src, dst)
                done.append((src, dst))
        except Exception as exc:  # noqa: BLE001 - 半套互换比换不成危险得多。
            self._undo_page_version_swap(done)
            raise _pit.PdfPageActionError(
                "换回上一版时页图文件改名失败："
                + _pit.user_facing_reason(exc, fallback="无法修改页面存档中的文件。")
                + "已保留当前版本，本次换回未生效。"
            ) from exc
        previous_state = dict(page.previous_page_state or {})
        tracked = self._tracks_numbers(prepared.record, page.page_number)
        current_state = _scan_page_state(page) if tracked else _pit._page_version_state(page)
        if tracked:
            for name in _SCAN_REVIEW_FIELDS:
                if name in previous_state:
                    setattr(page, name, _pit.copy.deepcopy(previous_state[name]))
        if previous_state:
            _pit._apply_page_version_state(page, previous_state)
        page.translated_image_path = str(restored_current)
        page.previous_image_path = str(swapped_previous)
        page.previous_page_state = current_state
        # 尺寸以磁盘上的那张图为准：更早的记录里可能根本没有这一版的结论
        # （previous_page_state 为空），装配和报告都要拿真实尺寸说话。
        measured = _pit._resume_pick_page_image([restored_current], verify=False)
        if measured is not None:
            _, page.output_width_px, page.output_height_px = measured
        return done

    def _undo_page_version_swap(self: PdfImageTranslationRunner, moves: list[tuple[Path, Path]]) -> None:
        """按相反顺序把互换过的页图搬回去。"""
        for src, dst in reversed(moves):
            try:
                _pit.os.replace(dst, src)
            except Exception as exc:  # noqa: BLE001 - 已经在失败路径上，不再抛新错。
                _pit.logger.debug(f"[PDF] 换回上一版回滚页图失败：{dst} → {src}：{exc!r}")

    @staticmethod
    def _backup_output_file(path_text: str) -> Path | None:
        if not path_text or not _pit.Path(path_text).is_file():
            return None
        path = _pit.Path(path_text)
        backup = path.with_name(f".{path.name}.before-restore")
        try:
            _pit.shutil.copy2(path, backup)
        except OSError:  # half a copy must not stay in the user's folder
            backup.unlink(missing_ok=True)
            raise
        return backup

    def _put_back_output_file(self: PdfImageTranslationRunner, path_text: str, backup: Path | None) -> None:
        if backup is None or not path_text:
            return
        try:
            self._outputs.put_back(backup, Path(path_text))
        except OSError as exc:
            _pit.logger.warning(f"[PDF] 换回失败后放回高清 PDF 失败：{backup} -> {path_text}：{exc!r}")

    def _commit_page_image_stash(
        self: PdfImageTranslationRunner,
        prepared: _PreparedPdfFile,
        stashed: list[tuple[Path, Path]],
        *,
        page_backup: PdfPageRecord,
    ) -> None:
        """重生成成功：把挪开的旧译图提升为这一页的「上一版」。

        只留页图、不留整份旧 PDF——输出文件每次都是从全部页图整份重装的，留住
        页图就等于留住了那一版的输出，而且不会随文件大小翻倍占盘。
        只留紧邻的一版：上一轮留下的那份在这里被顶替掉。

        提升失败（改名报错）时退回旧行为把它删掉：宁可这一页没有「上一版」，
        也不能让记录指着一个不存在的文件。
        """
        base_dir = prepared.translated_pages_dir
        page_number = int(page_backup.page_number)
        wanted = str(page_backup.translated_image_path or "")
        # 一页正常只有一份译图；真出现多份（模型换过输出格式）时，只有记录指着的
        # 那一份才是「上一版」，其余是残留，跟着删掉。
        keeper = next((moved for moved, original in stashed if str(original) == wanted), None)
        if keeper is None and len(stashed) == 1:
            keeper = stashed[0][0]
        promoted = ""
        for moved, original in stashed:
            if moved is not keeper:
                try:
                    moved.unlink(missing_ok=True)
                except Exception as exc:  # noqa: BLE001 - 残留文件不影响产物。
                    _pit.logger.debug(f"[PDF] 删除挪开的旧译图失败：{moved}：{exc!r}")
                continue
            target = base_dir / f"{_pit.PDF_PAGE_IMAGE_PREVIOUS_PREFIX}{original.name}"
            try:
                target.unlink(missing_ok=True)
                _pit.os.replace(moved, target)
                promoted = str(target)
            except Exception as exc:  # noqa: BLE001 - 留不住上一版不该让重生成失败。
                _pit.logger.debug(f"[PDF] 保留上一版译图失败：{moved}：{exc!r}")
                try:
                    moved.unlink(missing_ok=True)
                except Exception as cleanup_exc:  # noqa: BLE001
                    _pit.logger.debug(f"[PDF] 删除挪开的旧译图失败：{moved}：{cleanup_exc!r}")
        page = next(
            (item for item in prepared.record.pages if item.page_number == page_number),
            None,
        )
        if page is None:
            # 这一页的记录在重生成里被换走了：留下的「上一版」没有任何记录指着它，
            # 只会是页面存档里一份看不懂的隐藏文件。
            promoted = ""
        self._prune_previous_page_images(prepared, page_number, keep=promoted)
        if page is None:
            return
        page.previous_image_path = promoted
        page.previous_page_state = _pit._page_version_state(page_backup) if promoted else {}

    def _restore_page_image_stash(self: PdfImageTranslationRunner, stashed: list[tuple[Path, Path]]) -> None:
        """重生成失败：把挪开的旧译图原样搬回来。"""
        for stashed_path, original in stashed:
            try:
                if not stashed_path.is_file():
                    continue
                original.unlink(missing_ok=True)
                stashed_path.rename(original)
            except Exception as exc:  # noqa: BLE001 - 已经在失败路径上，不再抛新错。
                _pit.logger.debug(f"[PDF] 恢复旧译图失败：{stashed_path}：{exc!r}")

    def _prune_previous_page_images(
        self: PdfImageTranslationRunner,
        prepared: _PreparedPdfFile,
        page_number: int,
        *,
        keep: str,
    ) -> None:
        """删掉这一页除 ``keep`` 之外的所有「上一版」文件。

        后缀会变（模型换过输出格式：page_001.png → page_001.jpg），不清理的话
        同一页会留下两份「上一版」，而记录只认得其中一份，另一份成了孤儿。
        """
        base_dir = prepared.translated_pages_dir
        if not base_dir.is_dir():
            return
        page_count = max(1, int(prepared.record.page_count or 1))
        stem = _pit.page_image_name(page_number, page_count).removesuffix(".png")
        for candidate in sorted(base_dir.glob(f"{_pit.PDF_PAGE_IMAGE_PREVIOUS_PREFIX}{stem}*")):
            if str(candidate) == keep or not candidate.is_file():
                continue
            if not _pit._path_is_within(candidate, base_dir):
                continue
            try:
                candidate.unlink()
            except Exception as exc:  # noqa: BLE001 - 残留文件不影响产物。
                _pit.logger.debug(f"[PDF] 清除更早的上一版译图失败：{candidate}：{exc!r}")

    def _page_counters_snapshot(self: PdfImageTranslationRunner) -> tuple:
        with self._page_status_lock:
            return (
                self._completed_page_count,
                self._submitted_page_count,
                set(self._retrying_pages),
                set(self._retried_pages),
                set(self._recovered_pages),
                set(self._placeholder_pages),
            )

    def _restore_page_counters(self: PdfImageTranslationRunner, snapshot: tuple) -> None:
        with self._page_status_lock:
            (
                self._completed_page_count,
                self._submitted_page_count,
                retrying,
                retried,
                recovered,
                placeholder,
            ) = snapshot
            self._retrying_pages = set(retrying)
            self._retried_pages = set(retried)
            self._recovered_pages = set(recovered)
            self._placeholder_pages = set(placeholder)
            self._emit_page_status_locked()

    def _raise_if_rerun_active(self: PdfImageTranslationRunner, *, locked: bool = False) -> None:
        """Refuse a second rerun; one page at a time keeps the output coherent."""
        if locked:
            active = self._rerun_page_key
            restoring = self._restore_page_key
        else:
            with self._rerun_lock:
                active = self._rerun_page_key
                restoring = self._restore_page_key
        if active is not None:
            raise _pit.PdfPageActionError(
                f"第 {active[1]} 页正在重新生成，完成后才能操作其他页。"
            )
        if restoring is not None and restoring[1] == 0:
            raise _pit.PdfPageActionError("正在更新输出文件里附的复核页，请稍候再操作。")
        if restoring is not None:
            raise _pit.PdfPageActionError(
                f"第 {restoring[1]} 页正在换回上一版，完成后才能操作其他页。"
            )

    def _restore_page_after_failed_rerun(
        self: PdfImageTranslationRunner,
        prepared: _PreparedPdfFile,
        *,
        page_number: int,
        page_backup: PdfPageRecord,
        artifact_backup: dict[str, Any],
        counters_backup: tuple,
    ) -> None:
        """单页重生成失败后把这份文件恢复到点「重新生成」之前的样子。"""
        record = prepared.record
        record.pages = [page for page in record.pages if page.page_number != page_number]
        record.pages.append(_pit.copy.deepcopy(page_backup))
        record.pages.sort(key=lambda item: item.page_number)
        _pit._restore_file_artifacts(record, artifact_backup)
        self._refresh_file_record_counts(record)
        self._restore_page_counters(counters_backup)
        self._log(
            "WARN",
            f"[{record.name}] 第 {page_number} 页重新生成失败，已保留上一版译文页和输出文件，"
            "任务结果未改动。",
        )

    def _rewrite_finished_report(self: PdfImageTranslationRunner, *, extra_elapsed_sec: float) -> None:
        """Rebuild the manifest, the report and the task-result payload."""
        output_dir = self._finished_output_dir
        if output_dir is None:
            return
        with self._page_action_lock:
            file_records = [prepared.record for prepared in self._prepared_files]
        # Wall-clock between the run ending and the user clicking 重新生成 is not
        # time this task spent working; only the rerun itself is added.
        self._finished_elapsed_sec += max(0.0, float(extra_elapsed_sec))
        summary = self._build_summary(
            output_dir=output_dir,
            started=self._finished_started_at or _pit.datetime.now(),
            file_records=file_records,
            stopped=self._finished_stopped,
            fatal_error=self._finished_fatal_error,
            elapsed_sec=self._finished_elapsed_sec,
            stop_reason=self._finished_stop_reason,
        )
        manifest_path, report_path = _pit.write_pdf_manifest_and_report(
            summary, artifact_dir=self._process_work_dir
        )
        _pit.logger.info(f"[PDF] 已更新进度记录：{manifest_path.name}")
        self._log("INFO", f"已更新翻译报告：{report_path.name}")
        self._result_patch = {
            "output_dir": str(output_dir),
            "report_path": str(report_path),
            "manifest_path": str(manifest_path),
            "file_results": [_pit._file_record_to_result(record) for record in file_records],
            "elapsed_sec": summary.elapsed_sec,
            "api_call_count": self._api_call_count,
            "issues": self._task_issues(file_records),
            "kpi": _pit._done_kpi(summary),
            "image_review": _pit._task_image_review(file_records),
        }
        if self._save_run_state:
            self._save_run_state()


# 放在文件末尾：先定义好上面的类，再取原模块，两边谁先被导入都不会循环导入失败。
import core.formats.pdf.pdf_image_translation as _pit  # noqa: E402
