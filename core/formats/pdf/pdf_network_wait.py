"""图像翻译的 PDF 任务断网时怎么办：等恢复、到时间自己暂停、没生成的页放回去。

PdfImageTranslationRunner 通过 PdfNetworkWaitMixin 用它；等待本身在 core/network_wait.py。
"""

# 每个方法的 self 标成 PdfImageTranslationRunner：用到的属性和方法都在那个类里，类型检查才看得到。
# pyright 不许 self 标成子类，所以本文件关掉这一条。
# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from config import normalize_cloud_base_url
from core.network_wait import (
    FAULT_CERTIFICATE,
    FAULT_DROPPED,
    GAVE_UP,
    LEFT,
    READY,
    NetworkGate,
    network_fault,
    probe,
)
from core.task_runner_messages import PausedMsg, StatusMsg

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, PdfPageRecord, _PreparedPdfFile

NETWORK_PAUSED = "网络断开超过 30 分钟，任务已自动暂停。网络恢复后点「继续翻译」，会接着翻。"
CERTIFICATE_PAUSED = "没能确认对方的安全证书，任务已自动暂停。请检查系统时间、代理和安全软件；公共网络可能要先登录。处理好后点「继续翻译」。"


class PdfNetworkWaitMixin:
    def _open_network_gate(self: PdfImageTranslationRunner, model_config: Any) -> None:
        url = "" if model_config is None else normalize_cloud_base_url(
            model_config.provider, getattr(model_config, "base_url", ""))
        self._network = NetworkGate(lambda: probe(url), self._network_changed) if url else None

    def _network_changed(self: PdfImageTranslationRunner, down: bool) -> None:
        if down:
            self._log("WARN", "网络断开，正在等待恢复；恢复后自动继续。")
            self._queue.put(StatusMsg("状态：网络断开，正在等待恢复；恢复后自动继续。"))
        else:
            self._log("INFO", "网络已恢复，继续翻译。")
            self._queue.put(StatusMsg("状态：网络已恢复，继续翻译。"))

    def paused_itself(self: PdfImageTranslationRunner) -> bool:
        return bool(self._pause_reason) and self._pause_event.is_set()

    def _network_down(self: PdfImageTranslationRunner) -> bool:
        return self._network is not None and self._network.closed

    def _wait_for_network(self: PdfImageTranslationRunner, page: PdfPageRecord) -> str:
        """READY to send, or LEFT: this page goes back to not started (stop, pause, cancelled retry, waited too long)."""
        gate = self._network
        if gate is None:
            return READY
        outcome = gate.wait(
            lambda: self._stopping_page_attempts() or self._pause_event.is_set() or self._retry_withdrawn(page))
        if outcome != GAVE_UP:
            return outcome
        with self._page_action_lock:
            first = not self._pause_event.is_set() and not self._stop_event.is_set()
            if first:
                self._pause_reason = CERTIFICATE_PAUSED if gate.kind == FAULT_CERTIFICATE else NETWORK_PAUSED
                self._pause_event.set()
        if first:
            self._log("WARN", self._pause_reason)
            self._queue.put(PausedMsg(reason=self._pause_reason))
        return LEFT

    def _note_network_fault(self: PdfImageTranslationRunner, exc: BaseException, page: PdfPageRecord, *, paid_before: bool) -> bool:
        """True: the request never left, so it costs neither money nor one of the page's attempts; ask again once
        the network is back. A request that broke off afterwards may be paid: it counts, but the next one waits."""
        gate = self._network
        kind = network_fault(exc) if gate is not None else ""
        if gate is None:
            return False
        if isinstance(exc, httpx.TimeoutException) and not kind:
            return False  # no answer: says nothing about the network either way
        if not kind:
            gate.connected()  # whatever went wrong, it was not the network
            return False
        gate.report(kind)
        if kind == FAULT_DROPPED:
            return False
        if not paid_before:
            self._unclaim_retry(page)
        return True

    def _take_back_page(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile, page: PdfPageRecord) -> None:
        """A page without a result goes back to not started; a retry goes back to its old result, and stays queued
        unless it was cancelled or the task stops."""
        ending = self._stopping_page_attempts()
        withdrawn = self._retry_withdrawn(page)
        if self._restore_retry(prepared, page.page_number):
            if not ending and not withdrawn:
                self._queue_retry_again(prepared.record.relative_path, page.page_number)
            return
        self._discard_stopped_page(prepared, page)
        self._pages_put_back = self._pages_put_back or not ending
