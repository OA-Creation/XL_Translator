"""读取（``/api/sources/scan``）时各页面共用的「数不数、记不记」规则。

读取是一次没有进度、停不下来的请求：它回来之前界面一直是「读取中」，开始按钮也是灰的。
所以读取只做和文件个数相关的事（列文件、看大小），按文件内容增长的活——打开、解析、
数格子 / 段落 / 条数、旧格式转换——只在不费事的时候顺手做：

- 单个文件估出来的「要读的量」超过页面给的上限，不在读取里数；
- 这一次读取已经数了 ``time_budget`` 秒，剩下的文件都不在读取里数。

没数的文件在清单上标「统计中」（``counts_pending``），界面随后逐个调
``/api/sources/inspect`` 去数：有进度、可以停，数完一个更新一行。

数过的结果按「文件 + 大小 + 修改时间 + 影响计数的选项」记在 :data:`SOURCE_STATS_MEMO`
里，重新读取、点开始、换页面再回来都直接用，文件一改就自动失效。CAD 的图纸统计
（core/cad_translation.py）也记在这里。
"""

from __future__ import annotations

import threading
import time
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.parse_cache import register_memory_cache_clearer

# 读取里顺手数的总时长。超过以后剩下的文件都留给逐个统计。
DEFAULT_TIME_BUDGET_SECONDS = 2.0


class SourceStatsMemo:
    """按（类别、文件、大小、修改时间、选项）记住统计结果的小表，线程安全，满了丢最旧的。

    每个类别各有 ``limit`` 条：读一个上千个小表格的文件夹，不能把 CAD 好不容易转换、
    解析出来的图纸统计挤掉。
    """

    def __init__(self, limit: int = 1024) -> None:
        self._limit = limit
        self._entries: dict[str, OrderedDict[tuple[Hashable, ...], Any]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def key(kind: str, path: str | Path, options_key: Hashable = ()) -> tuple[Hashable, ...] | None:
        source = Path(path)
        try:
            stat = source.stat()
            resolved = str(source.resolve())
        except OSError:
            return None
        return (kind, resolved, stat.st_size, stat.st_mtime_ns, options_key)

    def get(self, kind: str, path: str | Path, options_key: Hashable = ()) -> Any | None:
        key = self.key(kind, path, options_key)
        if key is None:
            return None
        with self._lock:
            entries = self._entries.get(kind)
            value = entries.get(key) if entries is not None else None
            if value is not None and entries is not None:
                entries.move_to_end(key)
            return value

    def put(self, kind: str, path: str | Path, value: Any, options_key: Hashable = ()) -> None:
        key = self.key(kind, path, options_key)
        if key is None:
            return
        with self._lock:
            entries = self._entries.setdefault(kind, OrderedDict())
            entries[key] = value
            entries.move_to_end(key)
            while len(entries) > self._limit:
                entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


SOURCE_STATS_MEMO = SourceStatsMemo()
register_memory_cache_clearer(SOURCE_STATS_MEMO.clear)


@dataclass
class ScanBudget:
    """一次读取里「这个文件现在数不数」的判断，外加记住数过的结果。

    ``kind`` 区分页面（同一份文件在不同页面数的东西不一样）；``options_key`` 放会改变
    计数的选项（目标语言、开关），不影响计数的别放，否则换个无关设置就要重数。
    ``max_cost`` 是单个文件允许在读取里数的上限，单位由 ``cost`` 决定（默认字节数）；
    ``None`` 表示不限。``time_budget`` 为 0 时只用记住的结果，一个都不现数（点开始时）。
    """

    kind: str
    options_key: Hashable = ()
    max_cost: float | None = None
    time_budget: float | None = DEFAULT_TIME_BUDGET_SECONDS
    cost: Callable[[Path], float | None] | None = None
    memo: SourceStatsMemo = field(default_factory=lambda: SOURCE_STATS_MEMO)
    counted: int = 0
    deferred: int = 0
    _spent: float = 0.0

    def remembered(self, path: Path) -> Any | None:
        return self.memo.get(self.kind, path, self.options_key)

    def remember(self, path: Path, value: Any) -> None:
        self.memo.put(self.kind, path, value, self.options_key)

    def allows(self, path: Path) -> bool:
        """这个文件现在能不能在读取里数。不能的话调用方给出「统计中」的一行。

        估不出成本（读不到大小、不是 zip、zip 目录坏了）的文件总是现数，哪怕是点开始时：
        这样的文件多半打不开，现读一下马上就失败，照旧列进「跳过」并给出原因，
        不会以「统计中」混进任务。读 zip 目录本身很便宜。
        """
        estimate = (self.cost or file_size)(path) if (self.max_cost is not None or self.cost) else 0.0
        if estimate is None:
            return True
        if self.time_budget is not None and self._spent >= self.time_budget:
            self.deferred += 1
            return False
        if self.max_cost is not None and estimate > self.max_cost:
            self.deferred += 1
            return False
        return True

    def count(self, path: Path, build: Callable[[], Any]) -> Any:
        """数一个文件并记住结果；花的时间算进这次读取的预算。出错照常抛出。"""
        started = time.perf_counter()
        try:
            value = build()
        finally:
            self._spent += time.perf_counter() - started
        self.counted += 1
        self.remember(path, value)
        return value


def file_size(path: Path) -> float | None:
    try:
        return float(path.stat().st_size)
    except OSError:
        return None


def zip_parts_size(path: Path, wanted: Callable[[str], bool]) -> float | None:
    """Office 文件（zip）里符合条件的部件解压后一共多大：只读 zip 的目录，不解压。

    docx / xlsx / pptx 压缩得很厉害，文件大小看不出要读多少：一份 0.9 MB 的 docx
    里正文有 7.7 MB。读不出目录（不是 zip、损坏）返回 None，由调用方照常去读并报原因。
    """
    try:
        with zipfile.ZipFile(path) as package:
            return float(sum(info.file_size for info in package.infolist() if wanted(info.filename)))
    except (OSError, zipfile.BadZipFile, ValueError):
        return None


def xml_parts_size(prefixes: Iterable[str]) -> Callable[[Path], float | None]:
    """``zip_parts_size`` 的常用形式：某几个目录下的 .xml 部件一共多大。"""
    wanted_prefixes = tuple(prefixes)

    def estimate(path: Path) -> float | None:
        return zip_parts_size(
            path, lambda name: name.startswith(wanted_prefixes) and name.endswith(".xml")
        )

    return estimate


__all__ = [
    "DEFAULT_TIME_BUDGET_SECONDS",
    "SOURCE_STATS_MEMO",
    "ScanBudget",
    "SourceStatsMemo",
    "file_size",
    "xml_parts_size",
    "zip_parts_size",
]
