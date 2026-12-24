"""图像翻译的 PDF 任务断网时怎么办：等恢复、到时间自己暂停、没生成的页放回去。

PdfImageTranslationRunner 通过 PdfNetworkWaitMixin 用它；等待本身在 core/network_wait.py。
"""

# 每个方法的 self 标成 PdfImageTranslationRunner：用到的属性和方法都在那个类里，类型检查才看得到。
# pyright 不许 self 标成子类，所以本文件关掉这一条。
# pyright: reportGeneralTypeIssues=false

from __future__ import annotations

from collections.abc import Callable
import copy
from dataclasses import dataclass, replace
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from config import normalize_cloud_base_url
from core.network_wait import (
    FAULT_CERTIFICATE,
    FAULT_DROPPED,
    GAVE_UP,
    LEFT,
    READY,
    NetworkGate,
    NetworkWaitLeft,
    network_fault,
    probe,
)
from core.batch_errors import PartialBatchError
from core.task_runner_messages import PausedMsg, StatusMsg

if TYPE_CHECKING:
    from core.formats.pdf.pdf_image_translation import PdfImageTranslationRunner, PdfPageRecord, _PreparedPdfFile

NETWORK_PAUSED = "网络断开超过 30 分钟，任务已自动暂停。网络恢复后点「继续翻译」，会接着翻。"
CERTIFICATE_PAUSED = "没能确认对方的安全证书，任务已自动暂停。请检查系统时间、代理和安全软件；公共网络可能要先登录。处理好后点「继续翻译」。"

# 图像模型那边连得上、只有审核或文字这家服务连不上：试这么多次就按它自己坏了算，不再让整个任务陪着等。
SERVICE_FAULT_LIMIT = 3


def service_url(config: Any) -> str:
    """The address behind a model setting; "" for a model on this computer, which does not need the network."""
    if config is None or getattr(config, "mode", "cloud") != "cloud":
        return ""
    return _remote(normalize_cloud_base_url(config.provider, config.base_url))


def _remote(url: str) -> str:
    return "" if (urlsplit(url).hostname or "localhost") in {"localhost", "127.0.0.1", "::1"} else url


@dataclass
class KeptImage:
    """A page image already paid for, whose review an outage cut short. Stands in for the image model once."""

    image: bytes
    counts: tuple[int, int, int]  # attempt, content attempts, other failures: the page's limits go on from here
    # The review broke off after it was sent: the page is delivered as 待复核 meanwhile, so that ending the task
    # loses nothing, and queued to have its review sent again after the pause.
    queue_again: bool = False

    def generate_page(self, **_options: Any) -> bytes:
        return self.image


class PageRequests:
    """The requests one page makes before it is drawn (reading, description, translating).

    They wait for the network like the drawing does. Answers are kept until the page is finished: when a pause
    sends the page back to not started, the next run gets them again and pays for nothing twice."""

    def __init__(self, runner: PdfImageTranslationRunner, page: PdfPageRecord) -> None:
        self._runner = runner
        self._page = page
        self._lock = threading.Lock()
        self._kept: dict[Any, list[Any]] = {}
        self._answers: dict[Any, list[Any]] = {}
        self._claimed: set[Any] = set()
        # What the image-reading models read, box by box, and which one finished the page. Kept as readings, not as
        # requests: the next run may ask other models or group the boxes differently.
        self.readings: dict[Any, dict[str, Any]] = {}
        self.read_by = ""
        self.left = False  # a request was given up while waiting: what the page has now is incomplete
        self.put_off = False  # the page goes back to not started, and comes again after the others
        self.put_back_at = -1  # how many pages were done when it last did so; none since: it waits instead
        self.readers_spent: set[str] = set()  # reading models not to ask again for this page
        self.hosts_skipped: set[str] = set()  # reading services the last round did not ask: they rested

    def begin(self, page: PdfPageRecord) -> None:
        with self._lock:
            if not self.left:
                self.readers_spent.clear()
            self._page, self.left, self.put_off = page, False, False
            # 同一句话在一次里问两遍，要的是两个回答：按顺序交回，不拿第一个顶第二个。
            for key, rest in self._kept.items():
                self._answers.setdefault(key, []).extend(rest)
            self._kept, self._answers = self._answers, {}

    @property
    def page(self) -> PdfPageRecord:
        return self._page

    def forget_failed_reads(self) -> None:
        """The reading service is asked anew once it is back, instead of getting its broken connection again."""
        with self._lock:
            for outcomes in (self._kept, self._answers):
                for key in [key for key in outcomes if key[0] == "read"]:
                    outcomes[key] = [item for item in outcomes[key] if not isinstance(item[0], Exception)]

    def call(self, key: Any, url: str, send: Callable[[], Any], *, lost: list[float] | None = None) -> Any:
        """``lost`` collects the seconds that went by before the request got out."""
        with self._lock:
            answer = self._kept[key].pop(0) if self._kept.get(key) else None
            if answer is not None:
                self._answers.setdefault(key, []).append(answer)
        if answer is not None:
            if isinstance(answer[0], Exception):
                raise answer[0]
            return copy.deepcopy(answer[0])
        started = time.monotonic()
        while True:
            # 前面已经有请求放弃了：这一次的结果用不上，不再花钱问别的。
            if self.left or self._runner._wait_for_service(self._page, url) != READY:
                self.left = True
                raise NetworkWaitLeft("网络断开，任务已暂停或停止，这个请求没有发出。")
            if lost is not None:
                lost.append(time.monotonic() - started)
            try:
                answer = send()
            except Exception as exc:
                unsent = self._runner._note_service_fault(exc, url)
                if isinstance(exc, PartialBatchError) or network_fault(exc) == FAULT_DROPPED:
                    # Paid, or maybe paid: the next run gets the same outcome. A partly answered batch may also
                    # carry a connection error, from asking for its missing lines: never send it again in full.
                    self._keep(key, exc)
                elif unsent:
                    continue
                raise
            self._runner._service_answered(url)
            self._keep(key, copy.deepcopy(answer))
            return answer

    def _keep(self, key: Any, outcome: Any) -> None:
        with self._lock:
            self._answers.setdefault(key, []).append((outcome,))

    def claim(self, key: Any, claim: Callable[[Any], bool]) -> bool:
        """Terms are picked once per page. The next run of the same page picks them again, from the kept answer."""
        if key not in self._claimed and not claim(key):
            return False
        self._claimed.add(key)
        return True

    def engine(self, inner: Any) -> _WaitingEngine:
        return _WaitingEngine(inner, self)


class _WaitingEngine:
    """A text engine whose requests go through ``PageRequests``."""

    _delegates_capabilities = True  # engines.base_engine.engine_supports_chat looks at the inner engine

    def __init__(self, inner: Any, requests: PageRequests) -> None:
        self.inner = inner
        self._requests = requests

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        key = (name, repr(args), repr(sorted(kwargs.items())))
        url = _remote(str(getattr(self.inner, "_base_url", "") or ""))
        return self._requests.call(key, url, lambda: getattr(self.inner, name)(*args, **kwargs))

    def translate_batch(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("translate_batch", *args, **kwargs)

    def translate_batch_with_sources(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("translate_batch_with_sources", *args, **kwargs)

    def chat(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("chat", *args, **kwargs)


class PdfNetworkWaitMixin:
    def _open_network_gate(self: PdfImageTranslationRunner, model_config: Any) -> None:
        url = "" if model_config is None else normalize_cloud_base_url(
            model_config.provider, getattr(model_config, "base_url", ""))
        self._network = NetworkGate(lambda: probe(url), self._network_changed) if url else None
        self._network_host = urlsplit(url).netloc
        self._service_faults: dict[str, int] = {}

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

    def _wait_for_service(self: PdfImageTranslationRunner, page: PdfPageRecord, url: str) -> str:
        """A service of its own that answers does not wait because the image service cannot be reached."""
        return self._wait_for_network(page) if self._waits_with_network(url) else READY

    def _waits_with_network(self: PdfImageTranslationRunner, url: str) -> bool:
        host = urlsplit(url).netloc
        return bool(host) and (self._network is None or host == self._network_host or host in self._service_faults)

    def _note_service_fault(self: PdfImageTranslationRunner, exc: BaseException, url: str) -> bool:
        """The same for a review or text request. A request that broke off is not sent again here: the limits
        those requests have always had decide that, and the next one waits first."""
        gate = self._network
        kind = network_fault(exc) if gate is not None and url else ""
        if gate is None or not kind:
            if isinstance(exc, httpx.HTTPStatusError):
                self._service_answered(url)
            return False
        host = urlsplit(url).netloc
        if host != self._network_host:
            with self._page_text_lock:
                # 同一次断网里同时失败的几个请求只算一次。
                faults = self._service_faults[host] = self._service_faults.get(host, 0) + (not gate.closed)
            if faults > SERVICE_FAULT_LIMIT:
                return False
        gate.report(kind)
        return kind != FAULT_DROPPED

    def _may_resend_review(self: PdfImageTranslationRunner, exc: BaseException, url: str, page_key: tuple[str, int]) -> bool:
        """True once per page: the review broke off with the network. A pause, a retry or a new picture of the
        page does not give it another one, so a page never costs more than one extra review."""
        if self._network is None or not url or network_fault(exc) != FAULT_DROPPED or page_key in self._reviews_resent:
            return False
        if self._stopping_page_attempts():
            return False
        if self._service_faults.get(urlsplit(url).netloc, 0) > SERVICE_FAULT_LIMIT:
            return False  # not the network: this service itself is broken
        self._reviews_resent.add(page_key)
        return True

    def _note_review_not_resent(self: PdfImageTranslationRunner, page_key: tuple[str, int]) -> None:
        """A pause or a stop came before the resend: the page is delivered as it is."""
        if not self._stopping_page_attempts():
            self._reviews_put_off.add(page_key)

    def _keep_for_another_review(
        self: PdfImageTranslationRunner, page_key: tuple[str, int], image: bytes, counts: tuple[int, int, int],
    ) -> None:
        """After a pause the picture goes to the review once more, without a new drawing."""
        if page_key in self._reviews_put_off:
            self._unreviewed_images[page_key] = KeptImage(image, counts, queue_again=True)

    def _page_delivered(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile, page: PdfPageRecord) -> None:
        source = str(prepared.record.source_path)
        kept = self._unreviewed_images.get((source, page.page_number))
        self._page_finished(source, page)
        self._reviews_put_off.discard((source, page.page_number))
        if kept is not None and kept.queue_again and page.status == "success" and not self._stopping_page_attempts():
            self._unreviewed_images[(source, page.page_number)] = replace(kept, queue_again=False)
            self._queue_retry_again(prepared.record.relative_path, page.page_number)

    def _service_answered(self: PdfImageTranslationRunner, url: str) -> None:
        host = urlsplit(url).netloc
        if self._network is None or not host:
            return
        if host == self._network_host:
            self._network.connected()
            return
        with self._page_text_lock:
            self._service_faults.pop(host, None)

    def _text_requests_of(self: PdfImageTranslationRunner, page: PdfPageRecord, source: str) -> PageRequests | None:
        """None: the task is over (one page is made again), nothing waits."""
        if self._network is None:
            return None
        with self._page_text_lock:
            requests = self._page_text_requests.setdefault((source, page.page_number), PageRequests(self, page))
        requests.begin(page)
        return requests

    def _page_finished(self: PdfImageTranslationRunner, source: str, page: PdfPageRecord) -> None:
        with self._page_text_lock:
            self._page_text_requests.pop((source, page.page_number), None)
            self._unreviewed_images.pop((source, page.page_number), None)

    def _page_text_after_outage(
        self: PdfImageTranslationRunner, page: PdfPageRecord, *args: Any,
    ) -> list[tuple[str, str]] | None:
        """``_page_text_pairs``, asked again while an outage left it incomplete. None: the page goes back."""
        while True:
            pairs = self._page_text_pairs(page, *args)
            requests = self._page_text_requests.get((str(args[0]), page.page_number))
            if self._network is None or requests is None or not requests.left:
                return pairs
            if requests.put_off:
                return None
            if (self._stopping_page_attempts() or self._retry_withdrawn(page)
                    or self._wait_for_network(page) != READY):
                return None

    def _take_back_page(self: PdfImageTranslationRunner, prepared: _PreparedPdfFile, page: PdfPageRecord) -> None:
        """A page without a result goes back to not started; a retry goes back to its old result, and stays queued
        unless it was cancelled or the task stops."""
        ending = self._stopping_page_attempts()
        withdrawn = self._retry_withdrawn(page)
        if withdrawn:
            self._page_finished(str(prepared.record.source_path), page)
        if self._restore_retry(prepared, page.page_number):
            if not ending and not withdrawn:
                requests = self._page_text_requests.get((str(prepared.record.source_path), page.page_number))
                if requests is not None and requests.put_off:
                    self._retries_for_reader.add((prepared.record.relative_path, page.page_number))
                self._queue_retry_again(prepared.record.relative_path, page.page_number)
            return
        self._discard_stopped_page(prepared, page)
        self._pages_put_back = self._pages_put_back or not ending
