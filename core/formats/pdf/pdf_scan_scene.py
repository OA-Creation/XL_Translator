"""扫描件的整份文档说明：读出前几页的字后写一份，整份共用（maple 12-07）。

有文字层的 PDF 在任务开始时就读文字层、写好整份说明（「自动识别场景」），文字翻译和图像模型都用它。
扫描件开始时没有字，以前跳过这一步，每页读完字后各写一段只管这一页的说明，图像模型拿不到。

现在：整页图像翻译前先读字（core/pdf_page_text_list.py）的前几页读完后，把这几页的字合起来，用和
有文字层时同一个请求写一份整份说明，存进 ``_document_contexts``；之后这份文件每页的文字翻译、图像模型
都用它。先读完的页等最慢的那一页读完、说明写好再翻（各页本来就同时读字，只多等一会儿）。

几页：``SCENE_PAGES`` 页，且不超过同时处理的页数（等的页占着处理名额，超过就等不到）；这份文件要读字
的页不到这么多时，等提交完这份文件的页就按实际页数写。说明没写成（请求出错、读不出字）时，各页照旧
按自己的字写说明，和以前一样。
"""

# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from core.network_wait import NetworkWaitLeft

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, PdfPageRecord

SCENE_PAGES = 3
# 等前几页读字最多等多久（秒）：哪一页读字卡住时不拖住整份文件，到时就用已读到的几页写
SCENE_WAIT_SEC = 300.0

WriteFn = Callable[[list[tuple[int, list[str]]]], str]


class ScanSceneGate:
    """一份文件的「前几页读完再写说明」。线程安全：每页在自己的出图线程里调用。"""

    def __init__(self, quota: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.quota = max(1, int(quota))
        self._clock = clock
        self._cond = threading.Condition()
        self._expected: set[object] = set()
        self._closed = False
        self._texts: dict[int, list[str]] = {}
        self._state = "collecting"  # collecting → writing → done
        self.scene = ""

    # 任务线程：提交一页要读字的页时记一页；这份文件的页提交完了就关上
    def expect(self, page_number: int | None = None) -> None:
        """断网暂停后放回去、又交一次的页还是同一页，不多算。"""
        with self._cond:
            self._expected.add(object() if page_number is None else int(page_number))

    def withdraw(self, page_number: int) -> None:
        """这一页先放回去、以后再来：别的页不等它。"""
        with self._cond:
            self._expected.discard(int(page_number))
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            if not self._closed:
                self._closed = True
                self._cond.notify_all()

    @property
    def done(self) -> bool:
        with self._cond:
            return self._state == "done"

    def _target(self) -> int:
        return min(self.quota, len(self._expected)) if self._closed else self.quota

    def offer(self, page_number: int, lines: list[str]) -> None:
        """这一页读完了（或读不出字），不等。"""
        with self._cond:
            self._texts.setdefault(int(page_number), list(lines))
            self._cond.notify_all()

    def contribute(self, page_number: int, lines: list[str], *, write: WriteFn,
                   should_stop: Callable[[], bool], timeout: float = SCENE_WAIT_SEC) -> str:
        """交上这一页读出的字，等前几页都交齐、说明写好，返回说明（没写成为空）。"""
        deadline = self._clock() + max(0.0, timeout)
        with self._cond:
            if self._state == "done":
                return self.scene
            self._texts[int(page_number)] = list(lines)
            self._cond.notify_all()
            while self._state != "done":
                if self._state == "collecting" and (len(self._texts) >= self._target()
                                                    or self._clock() >= deadline):
                    self._state = "writing"
                    pages = sorted(self._texts.items())
                    self._cond.release()
                    scene, state = "", "done"
                    try:
                        scene = str(write(pages) or "")
                    except NetworkWaitLeft:
                        state = "collecting"  # 断网等待中暂停了：继续翻译时再写
                    except Exception as exc:  # noqa: BLE001 - the description is optional
                        logger.debug(f"[PDF] 扫描件整份说明没写成：{exc!r}")
                    finally:
                        self._cond.acquire()
                        self.scene = scene
                        self._state = state
                        self._cond.notify_all()
                    break
                if should_stop():
                    break
                self._cond.wait(0.5)
            return self.scene


class PdfScanSceneMixin:
    def _scan_scene_gate_for_submit(self: PdfImageTranslationRunner, source_path: str, concurrency: int,
                                    page_number: int | None = None) -> None:
        """任务线程提交一页去出图前调用：这份文件没有整份说明、又要先读字时，记一页。"""
        hooks = self._inplace_hooks or self._page_text_hooks
        if (self._profile_requester is None or getattr(hooks, "profile", None) is None
                or self._document_contexts.get(str(source_path))):
            return
        key = str(source_path)
        gate = self._scan_scene_gates.get(key)
        if gate is None:
            gate = ScanSceneGate(min(SCENE_PAGES, max(1, int(concurrency))))
            self._scan_scene_gates[key] = gate
        gate.expect(page_number)

    def _scan_scene_close(self: PdfImageTranslationRunner, keep: str | None = None) -> None:
        """这些文件的页都提交完了（任务线程开始提交别的文件、或全部提交完）。"""
        for key, gate in list(self._scan_scene_gates.items()):
            if key != keep:
                gate.close()

    def _scan_scene_offer(self: PdfImageTranslationRunner, source: Path | str, page: PdfPageRecord) -> None:
        gate = self._scan_scene_gates.get(str(source))
        if gate is not None:
            gate.offer(int(page.page_number), [])

    def _scan_scene_withdraw(self: PdfImageTranslationRunner, source: Path | str, page: PdfPageRecord) -> None:
        gate = self._scan_scene_gates.get(str(source))
        if gate is not None:
            gate.withdraw(int(page.page_number))

    def _scan_scene_after_reading(self: PdfImageTranslationRunner, source: Path | str, page: PdfPageRecord,
                                  rows: list[dict]) -> str:
        """这一页读完字：交给这份文件的说明，等写好后返回（这份文件不用等时为空）。"""
        gate = self._scan_scene_gates.get(str(source))
        if gate is None:
            return ""
        lines = [str(r.get("source_text") or "") for r in rows if any(ch.isalpha() for ch in str(r.get("source_text") or ""))]
        scene = gate.contribute(int(page.page_number), lines,
                               write=lambda pages: self._write_scan_scene(str(source), pages, page.page_number),
                               should_stop=lambda: self._stop_event.is_set()
                               or (self._pause_event.is_set() and (self._network_down() or self._reader_rest.resting())))
        requests = self._page_text_requests.get((str(source), page.page_number))
        if requests is not None and not gate.done and not self._stop_event.is_set():
            requests.left = True  # 说明还没写好就因为暂停离开了：这一页恢复后重来，不能各写各的
            requests.put_off = self._pause_event.is_set()
        return scene

    def _write_scan_scene(self: PdfImageTranslationRunner, source: str, pages: list[tuple[int, list[str]]],
                          page_number: int = 0) -> str:
        name = Path(source).name
        lines = [line for _number, page_lines in pages for line in page_lines]
        numbers = "、".join(str(number) for number, page_lines in pages if page_lines)
        requester = self._profile_requester
        if not lines or requester is None or self._stop_event.is_set():
            return ""
        self._log("INFO", f"[{name}] 自动识别场景：读完第 {numbers} 页的字，正在写这份文件的文档说明……")
        scene = str(requester(lines, self._log) or "")
        requests = self._page_text_requests.get((source, page_number))
        if not scene and requests is not None and requests.left:
            raise NetworkWaitLeft("网络断开时暂停了，文档说明还没写")
        if scene:  # 写好的说明，请求那边已经记在运行日志里了
            self._document_contexts[source] = scene
        else:
            self._log("INFO", f"[{name}] 各页改为按自己读出的字写说明")
        return scene
