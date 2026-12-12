"""「段落重排组件（BabelDOC）」：在单独的子进程里跑 BabelDOC，翻译交回给翻译引擎。

子进程（``launch_sidecar.py --babeldoc-worker <任务文件>``）里只有 BabelDOC 和它的依赖：
组件目录接在 ``sys.path`` 最后，安装包自带的库优先；NumPy、OpenCV、PyMuPDF 来自「PDF 处理
组件」。原生库出问题时崩的是子进程，不会拖垮翻译引擎（和 PDF 转 Word、文字识别同一个做法）。

BabelDOC 自己不连模型：它的翻译器换成 ``AppTranslator``，每次要译文时把它拼好的提示词写到
stdout，翻译引擎这边（``translate_pdf``）用用户设置的文本翻译模型（同一套连接、并发、重试、
超时）请求，再把译文写回子进程的 stdin。来回都是一行 JSON，只用 ASCII（JSON 转义），Windows
上管道的编码是什么都不要紧。BabelDOC 和第三方库打印的东西都改到 stderr，不会混进 stdout。

本模块在 ``core`` 下，不能从 ``api`` 导入。
"""
from __future__ import annotations

import collections
import inspect
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from loguru import logger

from core.pdf_component import _sidecar_command

WORKER_FLAG = "--babeldoc-worker"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_STDERR_TAIL = 60
_PROBE_TIMEOUT = 600.0
# 子进程这么久没有任何动静（没进度、没要译文、手上也没有在等的译文）就当它卡住了。
# BabelDOC 排版一页几秒，版面识别整份文件也就一两分钟，二十分钟一声不吭不正常。
_IDLE_LIMIT = 20 * 60.0

#: 翻译回调：(kind, text) -> 译文，或接受可选第三个参数 ``meta``（批指纹与上下文）。
#: kind 是 "llm"（BabelDOC 拼好的整段提示词，原样发给模型）或 "plain"（一段要翻的文字）。失败时抛异常。
TranslateFn = Callable[..., str]

# 模型最容易「顺手改」的字面值：ICAO 9303 实测页脚 14/6/24 被改成「2024年6月14日」，NLD 译成
# 「荷兰」，示例姓名被译成中文（2026-11-27 Mac 实测）。BabelDOC 提示词是英文的，这条也用英文。
# 段落重排和原位替换共用（core/pdf_vector/classify.py）。
LITERAL_RULES = (
    "Copy every number, date, time, code, identifier, unit, version, reference mark, country or language code, "
    "e-mail address, URL and quoted sample value exactly as written in the source, character for character. "
    "Never reformat a date or a date pattern (14/6/24 stays 14/6/24, yyyymmdd stays yyyymmdd), never translate "
    "a code (NLD stays NLD), and never translate names or values inside sample data, machine-readable lines or "
    "tables of example values: a sample person's name or place name there stays exactly as written, with no "
    "translation added beside it. Keep product and brand names as written."
)

#: 段落重排另加的一句（开关 pdf_reflow_glued_words）：BabelDOC 从 PDF 读出的字有时词间少了空格，模型照上面
#: 「原样抄」的规则把「3.2days」「at3.0」当成编号留下；「Fig. 1」当成引用标记不翻。
GLUED_WORDS_RULES = (
    "The source text was read out of a PDF, so the space between two words is sometimes missing "
    "(modelpredicted, 3.2days, at3.0): read them as separate words and translate them normally. "
    "As an exception to the copying rule above, unit words such as days, hours or years and figure or table "
    "labels such as Fig. 1 or Table 2 are translated like any other words; numbers, codes, identifiers and unit "
    "symbols (mm, °C, kg/m3) are still copied exactly."
)


def reflow_rules() -> str:
    """段落重排每次请求带的规则：LITERAL_RULES，开关开着时再加 GLUED_WORDS_RULES。"""
    from core.internal_switches import PDF_REFLOW_GLUED_WORDS, is_enabled

    return f"{LITERAL_RULES} {GLUED_WORDS_RULES}" if is_enabled(PDF_REFLOW_GLUED_WORDS) else LITERAL_RULES


class BabelDocError(RuntimeError):
    """子进程没能启动或中途退出；消息是给用户看的一句话。"""


# ---------------------------------------------------------------------------
# 装在哪里
# ---------------------------------------------------------------------------


def numpy_site_dir() -> Path | None:
    """NumPy、OpenCV、PyMuPDF 所在的 site-packages（「PDF 处理组件」），与文字识别组件同一份。"""
    from core.ppocr_component import numpy_site_dir as find

    return find()


def component_paths() -> tuple[Path, Path, Path] | None:
    """(BabelDOC 的 site-packages, 它的 HOME, NumPy 所在的 site-packages)；缺一样就是 None。"""
    from core.babeldoc_component_install import installed_dirs

    try:
        dirs = installed_dirs()
    except Exception as exc:  # noqa: BLE001 - a damaged record counts as not installed
        logger.debug(f"[段落重排组件] 读取一键安装记录失败：{exc!r}")
        return None
    if dirs is None:
        return None
    numpy_site = numpy_site_dir()
    return (dirs[0], dirs[1], numpy_site) if numpy_site is not None else None


def babeldoc_lang(code: str) -> str:
    """我们的语言代码 → BabelDOC 的。BabelDOC 按代码里的 CN / TW / HK / JP(JA) / KR 选字体，
    只写 zh、ko 会落到西文字体那一组。"""
    value = str(code or "").strip()
    lower = value.lower().replace("_", "-")
    if lower in ("", "auto"):
        return "en"
    if lower in ("zh", "zh-cn", "zh-hans", "zh-sg"):
        return "zh-CN"
    if lower in ("zh-tw", "zh-hant"):
        return "zh-TW"
    if lower in ("zh-hk", "zh-mo"):
        return "zh-HK"
    if lower.startswith("ko"):
        return "ko-KR"
    if lower.startswith("ja"):
        return "ja"
    return value


def page_ranges(pages: list[int]) -> str:
    """[1, 2, 3, 7] → "1-3,7"（BabelDOC 的 --pages 写法，从 1 数）。"""
    parts: list[str] = []
    numbers = sorted({int(page) for page in pages})
    index = 0
    while index < len(numbers):
        start = end = numbers[index]
        while index + 1 < len(numbers) and numbers[index + 1] == end + 1:
            index += 1
            end = numbers[index]
        parts.append(str(start) if start == end else f"{start}-{end}")
        index += 1
    return ",".join(parts)


# ---------------------------------------------------------------------------
# 子进程
# ---------------------------------------------------------------------------


class _Protocol:
    """子进程这边的管道：stdout 一行一条 JSON，stdin 收回话（``replies``）。

    两个管道都另拿一份私用，标准输入输出不再指着它们：fd 1 改指 stderr，库里的 print 进不来；
    fd 0 改指空设备。BabelDOC 写 PDF 时会另开进程（multiprocessing），新进程接过标准输入输出；
    Windows 上另一个线程正等着读的管道，会让新进程一启动就卡住，直到超时。
    """

    def __init__(self) -> None:
        self._out = os.fdopen(os.dup(1), "w", encoding="ascii", errors="backslashreplace", buffering=1)
        self.replies = os.fdopen(os.dup(0), "rb")
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        os.dup2(2, 1)
        if sys.platform == "win32":
            # 新进程按 Win32 的标准句柄接过去，不看 C 运行库的 fd：两个都跟着改。
            import ctypes
            import msvcrt

            kernel32 = ctypes.windll.kernel32
            kernel32.SetStdHandle(-10, msvcrt.get_osfhandle(0))  # STD_INPUT_HANDLE
            kernel32.SetStdHandle(-11, msvcrt.get_osfhandle(1))  # STD_OUTPUT_HANDLE
        sys.stdout = sys.stderr
        self._lock = threading.Lock()

    def send(self, message: dict[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=True)
        with self._lock:
            self._out.write(line + "\n")
            self._out.flush()


class _Calls:
    """子进程这边：发出「要译文」，等翻译引擎回话。BabelDOC 会同时从几个线程来要。"""

    def __init__(self, protocol: _Protocol) -> None:
        self._protocol = protocol
        self._lock = threading.Lock()
        self._next = 0
        self._pending: dict[int, list[Any]] = {}
        self._closed = False
        threading.Thread(target=self._read, name="babeldoc-replies", daemon=True).start()

    def call(self, kind: str, text: str, meta: Mapping[str, Any] | None = None) -> str:
        event = threading.Event()
        with self._lock:
            if self._closed:
                raise RuntimeError("translator connection closed")
            call_id = self._next
            self._next += 1
            self._pending[call_id] = [event, None]
        payload: dict[str, Any] = {"id": call_id, "kind": kind, "text": text}
        if meta:
            payload["meta"] = dict(meta)
        self._protocol.send({"call": payload})
        event.wait()
        with self._lock:
            reply = self._pending.pop(call_id)[1] or {}
        if "text" not in reply:
            raise RuntimeError(str(reply.get("error") or "translation failed"))
        return str(reply["text"])

    def _read(self) -> None:
        for raw in iter(self._protocol.replies.readline, b""):
            try:
                reply = json.loads(raw.decode("utf-8"))
                call_id = int(reply["id"])
            except (ValueError, KeyError, TypeError) as exc:
                logger.debug(f"[段落重排组件] 读不懂的回话，已忽略：{exc!r}")
                continue
            with self._lock:
                slot = self._pending.get(call_id)
                if slot is not None:
                    slot[1] = reply
                    slot[0].set()
        # 翻译引擎那边关了管道（任务停止、引擎退出）：等着的全部失败，子进程不再留着。
        with self._lock:
            self._closed = True
            for slot in self._pending.values():
                slot[1] = {"error": "translator connection closed"}
                slot[0].set()
        os._exit(3)


def _placeholder_methods(cls):
    """占位符照 BabelDOC 的 OpenAI 翻译器：它的提示词就是按这种写法讲的。"""

    def formula(self, placeholder_id):
        return "{v" + str(placeholder_id) + "}", f"{{\\s*v\\s*{placeholder_id}\\s*}}"

    def left(self, placeholder_id):
        return (f"<style id='{placeholder_id}'>",
                f"<\\s*style\\s*id\\s*=\\s*'\\s*{placeholder_id}\\s*'\\s*>")

    def right(self, placeholder_id):
        return "</style>", r"<\s*\/\s*style\s*>"

    cls.get_formular_placeholder = formula
    cls.get_rich_text_left_placeholder = left
    cls.get_rich_text_right_placeholder = right
    return cls


#: 网址、邮箱、域名：``www.``、``http(s)://`` 开头，``名@域名``，或者 ``ademe.fr``、``mem.gov.ma`` 这样以小写后缀结尾。
_URL_TOKEN_RE = re.compile(
    r"^(?:https?://\S+|www\.\S+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[a-z]{2,6}(?:/\S*)?)$")
_TAG_RE = re.compile(r"<\s*/?\s*style[^>]*>")
_PLACEHOLDER_RE = re.compile(r"\{\s*v\s*\d+\s*\}")
_CJK_RE = re.compile(r"[\u3000-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")
#: 换掉网址旁边空格用的字：BabelDOC 排中文时把普通空格丢掉（封面三行网址排成一串），这个它照样排出空白。
URL_GAP = "\u2002"


def keep_url_gaps(text: str, lang_out: str, *, enabled: bool | None = None) -> str:
    """译成中文、日文、韩文时，交给 BabelDOC 的一段里挨着网址、邮箱的空格换成 ``URL_GAP``。

    BabelDOC 把原文分几行的网址并成一段、行与行之间补一个空格；排中文时它把这种空格丢掉，
    「www.youtube.com/watch?v=MOELYi5-G7Y」「www.ademe.fr」「www.supertaqa.ma」三行排成一串（RTCM 宣传页封面，12-07）。
    只换两边都不是中日韩文字、至少一边是网址的空格，别的空格不动。开关 ``pdf_reflow_url_gaps``。"""
    from core.internal_switches import PDF_REFLOW_URL_GAPS, is_enabled
    from core.tm_terms import is_cjk_target

    use_gaps = is_enabled(PDF_REFLOW_URL_GAPS) if enabled is None else bool(enabled)
    if " " not in text or not is_cjk_target(lang_out) or not use_gaps:
        return text
    tags: list[str] = []

    def hide(match: re.Match) -> str:
        tags.append(match.group(0))
        return f"\x01{len(tags) - 1}\x02"

    hidden = _TAG_RE.sub(hide, text)
    parts = hidden.split(" ")

    def bare(token: str) -> str:
        token = _PLACEHOLDER_RE.sub("", re.sub(r"\x01\d+\x02", "", token))
        return token.strip("()[]<>\"'“”«»,;:。，；：（）")

    out = [parts[0]]
    for left, right in zip(parts, parts[1:]):
        a, b = bare(left), bare(right)
        # 中文和网址之间的空格是排印留白，不动；只换网址和别的外文（另一个网址、网址的后半截）之间的
        url = (bool(a) and bool(b) and not _CJK_RE.search(a[-1:] + b[:1])
               and (bool(_URL_TOKEN_RE.match(a)) or bool(_URL_TOKEN_RE.match(b))))
        out.append(URL_GAP if url else " ")
        out.append(right)
    joined = "".join(out)
    return re.sub(r"\x01(\d+)\x02", lambda m: tags[int(m.group(1))], joined)


def _dumping(call: Callable[..., str]) -> Callable[..., str]:
    """查问题用：设了 ``TRANSLATOR_BABELDOC_DUMP``（一个文件路径）时，BabelDOC 每次要的原文和交还给它的译文
    逐行记进去（README 样本运行开着它，看段落重排两种走法给的原文有什么不同、译文排版前是什么样）。"""
    path = os.environ.get("TRANSLATOR_BABELDOC_DUMP", "")
    if not path:
        return call

    def wrapped(kind: str, text: str, meta: Mapping[str, Any] | None = None) -> str:
        answer: str | None = None
        try:
            answer = call(kind, text, meta) if meta is not None else call(kind, text)
            return answer
        finally:  # 请求失败时也记下原文（answer 为 null），查问题最要看的就是这些
            with open(path, "a", encoding="utf-8") as dump:
                dump.write(json.dumps({"kind": kind, "text": text, "answer": answer}, ensure_ascii=False) + "\n")

    return wrapped


#: BabelDOC 整批翻译提示词里，段落表（JSON 数组，每项 id、input、layout_label）前面的那一行。
_BATCH_MARKER = "## Here is the input:"
#: BabelDOC 整批提示词中可选的当前章节标题行。
_LOCAL_TITLE_RE = re.compile(r"(?:^|\n)\s*(?:##\s*Local\s*Title|Local\s*Title)\s*[:：]\s*(.+)", re.IGNORECASE)
#: collect_only 阶段写入 BabelDOC 内存段落的哨兵标签，用于在 MDocument.artifact_json 中 100% 精确反查 (page, para_index)。
_SENTINEL_PREFIX = "XLREF"
_SENTINEL_RE = re.compile(r"XLREF(\d+)Z")


def extract_local_title(prompt: str) -> str:
    """从 BabelDOC 整批提示词中提取可选的局部章节标题；无则返回空串。"""
    head, marker, _tail = prompt.rpartition(_BATCH_MARKER)
    search_area = head if marker else prompt
    match = _LOCAL_TITLE_RE.search(search_area)
    return match.group(1).strip() if match else ""


def batch_entries(prompt: str) -> list[tuple[Any, str, str]] | None:
    """从 BabelDOC 的整批翻译提示词里取出段落表：[(id, 原文, layout_label)]；不是整批翻译返回 None。"""
    _head, marker, tail = prompt.rpartition(_BATCH_MARKER)
    if not marker:
        return None
    try:
        rows = json.loads(tail.strip())
    except ValueError:
        return None
    if not isinstance(rows, list) or not all(isinstance(row, dict) and "id" in row and isinstance(row.get("input"), str)
                                             for row in rows):
        return None
    return [(row["id"], row["input"], str(row.get("layout_label") or "")) for row in rows]


def batch_items(prompt: str) -> list[tuple[Any, str]] | None:
    """从 BabelDOC 的整批翻译提示词里取出段落表：[(id, 原文)]；不是整批翻译的提示词（比如提取术语）返回 None。"""
    entries = batch_entries(prompt)
    if entries is None:
        return None
    return [(key, source) for key, source, _label in entries]


def _extract_box_coords(raw_box: Any) -> list[float]:
    if isinstance(raw_box, dict):
        keys = ("x", "y", "x2", "y2")
        if all(k in raw_box for k in keys):
            try:
                return [float(raw_box[k]) for k in keys]
            except (TypeError, ValueError):
                return []
        alt = ("x0", "y0", "x1", "y1")
        if all(k in raw_box for k in alt):
            try:
                return [float(raw_box[k]) for k in alt]
            except (TypeError, ValueError):
                return []
    if isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
        try:
            return [float(v) for v in raw_box]
        except (TypeError, ValueError):
            return []
    return []


class _CollectRecorder:
    """``collect_only`` 子进程内哨兵记录器：为每段分配唯一 ``seq`` 并从 ``MDocument.artifact_json()`` 提取精确页码。"""

    def __init__(self, token_counter: Callable[[str], int] | None = None) -> None:
        self._lock = threading.Lock()
        self._token_counter = token_counter
        self._next_seq = 0
        self._next_batch = 0
        self._records: dict[int, dict[str, Any]] = {}
        self._pending_fallback: dict[str, collections.deque[int]] = collections.defaultdict(collections.deque)

    def _count_tokens(self, text: str) -> int:
        if self._token_counter is not None:
            try:
                return max(0, int(self._token_counter(text)))
            except Exception:  # noqa: BLE001 - 计 token 失败退回词数估算
                logger.debug("[段落重排组件] translation_count_tokens 调用失败，退回词数估算")
        return max(1, len(re.findall(r"\S+", text)))

    def _make_sentinel(self, seq: int, source: str) -> str:
        tag = f"{_SENTINEL_PREFIX}{seq}Z"
        n_in = self._count_tokens(source)
        # 构造通过 BabelDOC Wave A interpret_response 长度比与编辑距离检查的哨兵译文，
        # 避免 collect_only 下全量触发 single_item 二次重问。
        if n_in < 3:
            return tag
        filler_count = max(1, n_in - 1)
        return f"{tag} " + " ".join(["q"] * filler_count)

    def record_batch(self, entries: list[tuple[Any, str, str]], local_title: str) -> list[tuple[Any, str]]:
        batch_inputs = [source for _key, source, _label in entries]
        outputs: list[tuple[Any, str]] = []
        with self._lock:
            batch_no = self._next_batch
            self._next_batch += 1
            for pos, (key, source, label) in enumerate(entries):
                seq = self._next_seq
                self._next_seq += 1
                self._records[seq] = {
                    "seq": seq,
                    "text": source,
                    "layout_label": label,
                    "batch_id": batch_no,
                    "batch_pos": pos,
                    "batch_inputs": list(batch_inputs),
                    "local_title": local_title,
                    "page": 0,
                    "pages": [],
                    "para_index": 0,
                    "bbox": [],
                    "batch_kind": "page",
                    "fallback_input": "",
                }
                self._pending_fallback[source].append(seq)
                outputs.append((key, self._make_sentinel(seq, source)))
        return outputs

    def record_single(self, source: str) -> str:
        with self._lock:
            queue_for_text = self._pending_fallback.get(source)
            if queue_for_text:
                seq = queue_for_text.popleft()
                return f"{_SENTINEL_PREFIX}{seq}Z"
            seq = self._next_seq
            self._next_seq += 1
            self._records[seq] = {
                "seq": seq,
                "text": source,
                "layout_label": "",
                "batch_id": -1,
                "batch_pos": 0,
                "batch_inputs": [source],
                "local_title": "",
                "page": 0,
                "pages": [],
                "para_index": 0,
                "bbox": [],
                "batch_kind": "single",
                "fallback_input": "",
            }
            return f"{_SENTINEL_PREFIX}{seq}Z"

    def extract_from_artifact(self, raw_json: str, *, tracking_path: Path | None = None) -> list[dict[str, Any]]:
        try:
            import orjson  # pyright: ignore[reportMissingImports]  # bundled in component

            data = orjson.loads(raw_json)
        except Exception:  # noqa: BLE001 - 环境无 orjson 时回退标准库 json
            data = json.loads(raw_json)

        doc_obj = data.get("document") if isinstance(data, dict) else None
        pages_list = doc_obj.get("page") if isinstance(doc_obj, dict) else None
        if not isinstance(pages_list, list):
            return []

        with self._lock:
            records = {seq: dict(rec) for seq, rec in self._records.items()}

        for page_obj in pages_list:
            if not isinstance(page_obj, dict):
                continue
            raw_page_num = page_obj.get("page_number")
            if raw_page_num is None:
                continue
            real_page = int(raw_page_num) + 1
            paragraphs = page_obj.get("pdf_paragraph") or []
            if not isinstance(paragraphs, list):
                continue
            for para_idx, para_obj in enumerate(paragraphs):
                if not isinstance(para_obj, dict):
                    continue
                unicode_text = str(para_obj.get("unicode") or "")
                match = _SENTINEL_RE.search(unicode_text)
                if not match:
                    continue
                seq = int(match.group(1))
                rec = records.get(seq)
                if rec is None:
                    continue
                if rec["page"] == 0:
                    rec["page"] = real_page
                    rec["para_index"] = para_idx
                    rec["bbox"] = _extract_box_coords(para_obj.get("box"))
                if real_page not in rec["pages"]:
                    rec["pages"].append(real_page)

        if tracking_path is not None and tracking_path.is_file():
            self._merge_tracking(records, tracking_path)

        resolved = [rec for rec in records.values() if int(rec.get("page") or 0) > 0]
        resolved.sort(key=lambda item: (int(item["page"]), int(item["para_index"]), int(item["seq"])))
        return resolved

    @staticmethod
    def _merge_tracking(records: dict[int, dict[str, Any]], tracking_path: Path) -> None:
        try:
            tracking = json.loads(tracking_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.debug(f"[段落重排组件] 读取 translate_tracking.json 失败，忽略：{exc!r}")
            return
        if not isinstance(tracking, dict):
            return
        by_text: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for rec in records.values():
            by_text[str(rec.get("text") or "")].append(rec)
        for kind_key, label in (("cross_page", "cross_page"), ("cross_column", "cross_column"), ("page", "page")):
            items = tracking.get(kind_key)
            if not isinstance(items, list):
                continue
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                src = str(entry.get("input") or entry.get("text") or "")
                fb = str(entry.get("fallback_input") or "")
                for rec in by_text.get(src, ()):
                    rec["batch_kind"] = label
                    if fb and fb != src and not rec.get("fallback_input"):
                        rec["fallback_input"] = fb


#: BabelDOC 单段翻译提示词（整批里译文和原文一样的段，它再单独问一次）最后一行说明，后面空一行就是原文。
_SINGLE_MARKER = "Now translate the following text:\n\n"


def single_item(prompt: str) -> str | None:
    """从 BabelDOC 的单段翻译提示词里取出这一段原文；不是单段翻译的提示词返回 None。"""
    head, marker, tail = prompt.rpartition(_SINGLE_MARKER)
    return tail if marker and tail.strip() else None


def _make_translators():
    from babeldoc.translator.translator import BaseTranslator  # pyright: ignore[reportMissingImports]  # only in the component

    @_placeholder_methods
    class AppTranslator(BaseTranslator):
        # BabelDOC 的缓存表里引擎名最长 20 个字符；缓存不用（ignore_cache），每次都问模型。
        name = "translator-app"

        def __init__(self, lang_in: str, lang_out: str, call: Callable[..., str], *,
                     plain_only: bool = False, collect_recorder: _CollectRecorder | None = None) -> None:
            super().__init__(lang_in, lang_out, True)
            self.model = "app"
            self._call = _dumping(call)
            self._plain_only = plain_only
            self._collect_recorder = collect_recorder

        def do_llm_translate(self, text, rate_limit_params=None):
            if text is None:
                return None  # BabelDOC 用它探测「能不能整批翻」
            if self._plain_only:
                # 段落交给统一翻译核心时：整批提示词不发给模型，只取出末尾的段落表，一段一段要译文。
                # 不改走 BabelDOC 的逐段翻译：那条路给的原文没有段内样式（上标、加粗的 <style> 标记）。
                prompt_text = str(text)
                entries = batch_entries(prompt_text)
                if entries is not None:
                    batch_inputs = [source for _key, source, _label in entries]
                    local_title = extract_local_title(prompt_text)
                    if self._collect_recorder is not None:
                        for pos, (_key, source, label) in enumerate(entries):
                            self._call(
                                "plain",
                                source,
                                {
                                    "mode": "batch",
                                    "batch_inputs": batch_inputs,
                                    "batch_pos": pos,
                                    "layout_label": label,
                                    "local_title": local_title,
                                },
                            )
                        sentinels = self._collect_recorder.record_batch(entries, local_title)
                        return json.dumps([{"id": key, "output": out} for key, out in sentinels], ensure_ascii=False)
                    return json.dumps(
                        [
                            {
                                "id": key,
                                "output": self._call(
                                    "plain",
                                    source,
                                    {
                                        "mode": "batch",
                                        "batch_inputs": batch_inputs,
                                        "batch_pos": pos,
                                        "layout_label": label,
                                        "local_title": local_title,
                                    },
                                ),
                            }
                            for pos, (key, source, label) in enumerate(entries)
                        ],
                        ensure_ascii=False,
                    )
                single = single_item(prompt_text)
                if single is not None:
                    if self._collect_recorder is not None:
                        self._call("plain", single, {"mode": "single"})
                        return self._collect_recorder.record_single(single)
                    return self._call("plain", single, {"mode": "single"})
            return self._call("llm", str(text))

        def do_translate(self, text, rate_limit_params=None):
            if self._collect_recorder is not None:
                self._call("plain", str(text), {"mode": "single"})
                return self._collect_recorder.record_single(str(text))
            return self._call("plain", str(text))

    @_placeholder_methods
    class EchoTranslator(BaseTranslator):
        """试排用：原文照抄，不连模型。不支持整批翻，BabelDOC 改走逐段翻。"""

        name = "translator-probe"

        def __init__(self, lang_in: str, lang_out: str) -> None:
            super().__init__(lang_in, lang_out, True)
            self.model = "echo"

        def do_llm_translate(self, text, rate_limit_params=None):
            raise NotImplementedError

        def do_translate(self, text, rate_limit_params=None):
            return str(text)

    return AppTranslator, EchoTranslator


def _probe_pdf(path: Path) -> None:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    text = ("Hello world. This short paragraph checks that the layout model, the fonts and the PDF writer "
            "all load on this computer. The value 42 must stay as it is.")
    page.insert_textbox(pymupdf.Rect(72, 90, 523, 300), text, fontsize=12, fontname="helv")
    doc.save(str(path))
    doc.close()


#: 只取段落时，BabelDOC 的这一步做完就停（之后的排版、写 PDF 用不上）。
TRANSLATE_STAGE = "Translate Paragraphs"
#: 精确取段时等到排版阶段刚开始再优雅取消，以便 translate_tracking.json 与 MDocument.compact() 先落盘。
TYPESET_STAGE = "Typesetting"
#: 只取段落、走完翻译那一步就停时 ``_consume`` 的返回值。
_COLLECTED = object()


async def _consume(events: Any, protocol: _Protocol, *, stop_after: str = "", stop_before: str = "") -> Any:
    """把 BabelDOC 的进度转给翻译引擎，拿到 finish 就停，返回它的结果。

    BabelDOC 发出 finish 后，事件流要再过约 10 毫秒才标成结束；这期间再要下一个事件会一直等下去
    （它自己的命令行也是拿到 finish 就停）。

    ``stop_after``：这一步结束（它的 progress_end，或者已经进了别的步骤）就停，返回 ``_COLLECTED``。
    ``stop_before``：刚进入该步骤（如 ``Typesetting`` 的 progress_start）或在看到翻译阶段后切到别步时停。
    """
    last = -1.0
    seen = False
    async for event in events:
        kind = event.get("type")
        if (stop_after or stop_before) and kind in ("progress_start", "progress_update", "progress_end"):
            stage = str(event.get("stage") or "")
            if stop_before:
                if stage == TRANSLATE_STAGE:
                    seen = True
                elif stage == stop_before or (seen and stage and stage != TRANSLATE_STAGE):
                    return _COLLECTED
            elif stop_after:
                if stage == stop_after:
                    seen = True
                    if kind == "progress_end":
                        return _COLLECTED
                elif seen:
                    return _COLLECTED
        if kind in ("progress_update", "progress_end"):
            overall = float(event.get("overall_progress") or 0.0)
            if overall - last >= 0.5 or kind == "progress_end":
                last = overall
                protocol.send({"progress": round(overall, 2), "stage": str(event.get("stage") or "")})
        elif kind == "finish":
            return event.get("translate_result")
        elif kind == "error":
            raise RuntimeError(str(event.get("error") or "BabelDOC failed"))
    return None


def _run_babeldoc(protocol: _Protocol, job: dict[str, Any]) -> dict[str, Any]:
    import asyncio
    import logging

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    from babeldoc import __version__ as version  # pyright: ignore[reportMissingImports]  # only in the component
    from babeldoc.format.pdf import high_level  # pyright: ignore[reportMissingImports]  # only in the component
    from babeldoc.format.pdf.translation_config import TranslationConfig, WatermarkOutputMode  # pyright: ignore[reportMissingImports]  # only in the component
    from babeldoc.glossary import Glossary, GlossaryEntry  # pyright: ignore[reportMissingImports]  # only in the component

    high_level.init()
    app_translator, echo_translator = _make_translators()
    probe = job.get("mode") == "probe"
    collect_only = bool(job.get("collect_only"))
    work = Path(job["working_dir"])
    work.mkdir(parents=True, exist_ok=True)
    source = Path(job["input"]) if not probe else work / "probe.pdf"
    if probe:
        _probe_pdf(source)
    lang_in, lang_out = str(job.get("lang_in") or "en"), str(job.get("lang_out") or "zh-CN")
    collect_recorder: _CollectRecorder | None = None
    rust_il: Any = None
    orig_parse_product: Any = None
    captured_docs: list[Any] = []
    if collect_only:
        token_counter: Callable[[str], int] | None = None
        try:
            from babeldoc import _rust_il as rust_il_mod  # pyright: ignore[reportMissingImports]  # only in the component

            rust_il = rust_il_mod
            token_counter = getattr(rust_il, "translation_count_tokens", None)
            orig_parse_product = getattr(rust_il, "parse_prepared_pdf_product", None)
            if callable(orig_parse_product):
                def _capturing_parse(*args: Any, **kwargs: Any) -> Any:
                    doc = orig_parse_product(*args, **kwargs)
                    captured_docs.append(doc)
                    return doc

                rust_il.parse_prepared_pdf_product = _capturing_parse
        except Exception as exc:  # noqa: BLE001 - 未来组件变更接口时退回旧取段路径
            print(f"[babeldoc-worker] exact page hook unavailable: {exc!r}", file=sys.stderr)
            rust_il = None
            orig_parse_product = None
        collect_recorder = _CollectRecorder(token_counter=token_counter)

    if probe:
        translator = echo_translator(lang_in, lang_out)
    else:
        calls = _Calls(protocol)
        translator = app_translator(
            lang_in,
            lang_out,
            calls.call,
            plain_only=bool(job.get("plain_only")),
            collect_recorder=collect_recorder,
        )
    protocol.send({"ready": True, "version": str(version)})
    workers = max(1, int(job.get("workers") or 1))
    glossary_entries = [GlossaryEntry(str(source_text), str(target_text))
                        for source_text, target_text in job.get("glossary") or [] if source_text and target_text]
    config = TranslationConfig(
        translator=translator,
        input_file=str(source),
        lang_in=lang_in,
        lang_out=lang_out,
        doc_layout_model=None,
        pages=job.get("pages") or None,
        output_dir=str(job.get("output_dir") or work / "out"),
        working_dir=str(work / "babeldoc"),
        no_dual=True,
        qps=workers,
        pool_max_workers=workers,
        term_pool_max_workers=workers,
        use_rich_pbar=False,
        report_interval=1.0,
        watermark_output_mode=WatermarkOutputMode.NoWatermark,
        # 哪些页是扫描页由我们自己判断过了，送来的都是有文字层的页。0.8 起它等于 ocr_mode="off"；
        # 不改写成 ocr_mode：还没点更新的用户装的是 0.7.1，它不认这个参数。
        skip_scanned_detection=True,
        custom_system_prompt=str(job.get("custom_prompt") or "") or None,
        glossaries=[Glossary("translator-terms", glossary_entries)] if glossary_entries else None,
        # 段落交给统一核心时，统一用词由核心定；BabelDOC 自己的术语提取也要整批问模型，用不上。
        auto_extract_glossary=not probe and not job.get("plain_only"),
        # 译文字体照原文那一类（黑体 / 宋体），空的交给组件按字体标记选（core/pdf_font_family.py）
        **({"primary_font_family": job["font_family"]} if job.get("font_family") else {}),
    )

    use_exact_capture = bool(collect_only and orig_parse_product is not None and collect_recorder is not None)
    stop_after = TRANSLATE_STAGE if (collect_only and not use_exact_capture) else ""
    stop_before = TYPESET_STAGE if use_exact_capture else ""

    async def main() -> Any:
        events = high_level.async_translate(config)
        result = await _consume(events, protocol, stop_after=stop_after, stop_before=stop_before)
        if result is _COLLECTED:
            collected_path = ""
            if use_exact_capture and collect_recorder is not None:
                cancel_event = getattr(config, "cancel_event", None)
                if cancel_event is not None and hasattr(cancel_event, "set"):
                    cancel_event.set()
                try:
                    await events.aclose()
                except (asyncio.CancelledError, RuntimeError, Exception) as exc:  # noqa: BLE001
                    print(f"[babeldoc-worker] cancel after collect: {exc!r}", file=sys.stderr)
                if captured_docs:
                    try:
                        artifact_fn = getattr(captured_docs[-1], "artifact_json", None)
                        if callable(artifact_fn):
                            raw_artifact = str(artifact_fn())
                            tracking_path = work / "babeldoc" / "translate_tracking.json"
                            extracted = collect_recorder.extract_from_artifact(
                                raw_artifact,
                                tracking_path=tracking_path,
                            )
                            if extracted:
                                out_file = work / "collected_paragraphs.json"
                                out_file.write_text(
                                    json.dumps(
                                        {
                                            "schema_version": 1,
                                            "version": str(version),
                                            "items": extracted,
                                        },
                                        ensure_ascii=False,
                                    ),
                                    encoding="utf-8",
                                )
                                collected_path = str(out_file)
                    except Exception as exc:  # noqa: BLE001 - 提取失败安全回退到原有段落列表
                        print(f"[babeldoc-worker] exact paragraph extraction failed: {exc!r}", file=sys.stderr)
            done_payload: dict[str, Any] = {"collected": True, "version": str(version)}
            if collected_path:
                done_payload["collected_path"] = collected_path
            # 段落取完了：不再等后台排版线程或解释器收尾。
            protocol.send({"done": done_payload})
            _exit(0)
        return result

    try:
        result = asyncio.run(main())
    finally:
        if rust_il is not None and orig_parse_product is not None:
            rust_il.parse_prepared_pdf_product = orig_parse_product
    mono = getattr(result, "mono_pdf_path", None) or getattr(result, "no_watermark_mono_pdf_path", None)
    if not mono or not Path(str(mono)).is_file():
        raise RuntimeError("BabelDOC did not write a translated PDF")
    if probe:
        import pymupdf

        with pymupdf.open(str(mono)) as doc:
            text = doc[0].get_text() if doc.page_count == 1 else ""
        if "42" not in text or "Hello" not in text:
            raise RuntimeError(f"probe output unexpected: {text[:200]!r}")
    return {"mono": str(mono), "version": str(version)}


def worker_main(job_path: str) -> int:
    """子进程入口（``launch_sidecar.py --babeldoc-worker <任务文件>``）。"""
    protocol = _Protocol()
    try:
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
        # 组件目录放到 sys.path 最后：安装包自带的模块优先，NumPy、PyMuPDF、BabelDOC 只在这里有。
        for path in job.get("site_dirs") or []:
            if path and path not in sys.path:
                sys.path.append(path)
        # BabelDOC 的缓存目录是 Path.home()/.cache/babeldoc（字体、版面模型在那里）：指到组件目录里。
        home = str(job["home"])
        os.environ["HOME"] = home
        os.environ["USERPROFILE"] = home
        # 先于 PyMuPDF、OpenCV 载入：Windows 上让随组件带的 VC++ 运行库先进进程，不用 PDF 处理组件
        # 里那份旧的 msvcp140.dll（同名的库进程里只有一份，先进来的算数）。
        import onnxruntime  # noqa: F401  # pyright: ignore[reportMissingImports]  # only in the component

        done = _run_babeldoc(protocol, job)
    except BaseException as exc:  # noqa: BLE001 - report every failure to the parent
        import traceback

        traceback.print_exc(file=sys.stderr)
        protocol.send({"error": f"{type(exc).__name__}: {exc}"[:600]})
        _exit(1)
    protocol.send({"done": done})
    _exit(0)


def _exit(code: int) -> NoReturn:
    """说完就退出，不走解释器收尾：读回话的线程还卡在管道上，收尾时碰到它会以「Fatal Python
    error」中止（macOS 真装时出现过，打包后的应用还会弹「意外退出」）。BabelDOC 另开的进程这时都已结束。"""
    sys.stderr.flush()
    os._exit(code)


# ---------------------------------------------------------------------------
# 翻译引擎这边
# ---------------------------------------------------------------------------


@dataclass
class BabelDocResult:
    ok: bool
    output_pdf: str = ""
    stopped: bool = False
    #: 给用户看的一句话（失败时）
    error: str = ""
    #: 写进诊断日志的细节（子进程的报错、stderr 结尾）
    detail: str = ""
    requests: int = 0
    failed_requests: int = 0
    version: str = ""
    #: ``collect_only=True`` 时子进程写出的精确页码段落清单文件路径（可能为空，空时退回旧逻辑）。
    collected_path: str = ""


class _Worker:
    def __init__(self, job: dict[str, Any], job_path: Path) -> None:
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        self._stderr: collections.deque[str] = collections.deque(maxlen=_STDERR_TAIL)
        self.messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        try:
            self.proc = subprocess.Popen(
                _sidecar_command(WORKER_FLAG, str(job_path)),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=_NO_WINDOW,
            )
        except (OSError, ValueError) as exc:
            logger.warning(f"[段落重排组件] 子进程无法启动：{exc!r}")
            raise BabelDocError("段落重排组件无法运行。") from exc
        self._write_lock = threading.Lock()
        threading.Thread(target=self._drain_stderr, name="babeldoc-stderr", daemon=True).start()
        threading.Thread(target=self._read_stdout, name="babeldoc-stdout", daemon=True).start()

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        if stream is None:
            return
        for raw in iter(stream.readline, b""):
            self._stderr.append(raw.decode("utf-8", "replace").rstrip())

    def _read_stdout(self) -> None:
        stream = self.proc.stdout
        if stream is not None:
            for raw in iter(stream.readline, b""):
                try:
                    message = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue  # 原生库直接写 fd 的字（极少）跳过
                if isinstance(message, dict):
                    self.messages.put(message)
        self.messages.put(None)

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)[-2000:]

    def reply(self, message: dict[str, Any]) -> None:
        data = (json.dumps(message, ensure_ascii=True) + "\n").encode("ascii")
        with self._write_lock:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as exc:
                logger.debug(f"[段落重排组件] 子进程已退出，回话没送到：{exc!r}")

    def close(self) -> None:
        proc = self.proc
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError as exc:
            logger.debug(f"[段落重排组件] 关闭子进程输入失败：{exc!r}")
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                logger.warning("[段落重排组件] 子进程没有按时退出")

    def kill(self) -> None:
        try:
            self.proc.kill()
        except OSError as exc:
            logger.debug(f"[段落重排组件] 结束子进程失败：{exc!r}")
        self.close()


def _meta_dispatch_mode(fn: Callable[..., str]) -> str:
    """探测翻译回调是否接受第三个参数 ``meta``（"kw" / "pos" / "none"）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return "none"
    params = list(sig.parameters.values())
    if any(p.name == "meta" or p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return "kw"
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return "pos"
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return "pos" if len(positional) >= 3 else "none"


def translate_pdf(
    source: Path,
    work_dir: Path,
    *,
    pages: list[int],
    lang_in: str,
    lang_out: str,
    translate: TranslateFn,
    workers: int = 4,
    custom_prompt: str = "",
    glossary: list[tuple[str, str]] | None = None,
    progress: Callable[[float], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    paths: tuple[Path, Path, Path] | None = None,
    plain_only: bool = False,
    collect_only: bool = False,
    font_family: str = "",
    strict_abort_on_error: bool = False,
    url_gaps: bool | None = None,
) -> BabelDocResult:
    """用 BabelDOC 翻译 ``source`` 的 ``pages``（从 1 数）。输出的 PDF 与原文页数相同，没选的页
    原样留着。``progress`` 收 0–100。

    ``plain_only``：BabelDOC 一段一段要译文（``translate`` 收到的 kind 是 "plain"，text 是这一段原文，带
    ``{v1}``、``<style id='1'>`` 占位符），不问模型整批翻、不自己提取术语；取不出段落表的提示词仍按 "llm" 交来。``collect_only``：BabelDOC 走完翻译那一步就停，不排版、不写 PDF，
    成功时 ``output_pdf`` 为空（只为拿到全部段落，见 core/pdf_reflow_core.py）。``font_family``：译文用哪一类字体
    （"serif" 宋体类 / "sans-serif" 黑体类，照原文定，见 core/pdf_font_family.py）；空串交给组件按原文字体的标记自己选。
    ``strict_abort_on_error``：复核无模型写回专用硬熔断——``translate`` 任一次抛异常立即终止子进程并返回失败，
    绝不允许 BabelDOC 吞掉异常静默回退原文后写出残缺 PDF。"""
    paths = paths or component_paths()
    if paths is None:
        return BabelDocResult(False, error="未安装「段落重排组件」")
    site_dir, home, numpy_site = paths
    work_dir.mkdir(parents=True, exist_ok=True)
    job = {
        "mode": "translate",
        "site_dirs": [str(numpy_site), str(site_dir)],
        "home": str(home),
        "input": str(source),
        "output_dir": str(work_dir / "out"),
        "working_dir": str(work_dir),
        "pages": page_ranges(pages),
        "lang_in": babeldoc_lang(lang_in),
        "lang_out": babeldoc_lang(lang_out),
        "workers": max(1, int(workers)),
        "custom_prompt": custom_prompt,
        "glossary": [list(pair) for pair in glossary or []],
        "plain_only": bool(plain_only or collect_only),
        "collect_only": bool(collect_only),
        "font_family": font_family if font_family in ("serif", "sans-serif") else "",
    }
    try:
        worker = _Worker(job, work_dir / "job.json")
    except BabelDocError as exc:
        return BabelDocResult(False, error=str(exc))
    counts = {"requests": 0, "failed": 0, "in_flight": 0}
    lock = threading.Lock()
    abort_event = threading.Event()
    abort_reason = [""]
    meta_mode = _meta_dispatch_mode(translate)
    pool = ThreadPoolExecutor(max_workers=max(1, int(workers)), thread_name_prefix="babeldoc-call")
    result = BabelDocResult(False)

    def answer(call: dict[str, Any]) -> None:
        call_id = call.get("id")
        try:
            if strict_abort_on_error and abort_event.is_set():
                worker.reply({"id": call_id, "error": abort_reason[0] or "aborted"})
                return
            kind = str(call.get("kind") or "llm")
            raw_text = str(call.get("text") or "")
            raw_meta = call.get("meta")
            meta = raw_meta if isinstance(raw_meta, Mapping) else None
            if meta_mode == "kw":
                text = translate(kind, raw_text, meta=meta)
            elif meta_mode == "pos":
                text = translate(kind, raw_text, meta)
            else:
                text = translate(kind, raw_text)
            if kind == "plain":
                text = keep_url_gaps(text, lang_out, enabled=url_gaps)
            worker.reply({"id": call_id, "text": text})
        except Exception as exc:  # noqa: BLE001 - BabelDOC decides what an untranslated paragraph becomes unless strict_abort_on_error
            logger.debug(f"[段落重排组件] 一次翻译请求失败：{exc!r}")
            with lock:
                counts["failed"] += 1
                if strict_abort_on_error and not abort_event.is_set():
                    abort_reason[0] = str(exc) or type(exc).__name__
                    abort_event.set()
                    worker.messages.put({"_abort": abort_reason[0]})
            worker.reply({"id": call_id, "error": str(exc)[:300] or type(exc).__name__})
        finally:
            with lock:
                counts["in_flight"] -= 1

    last_activity = time.monotonic()
    try:
        while True:
            if should_stop is not None and should_stop():
                result.stopped = True
                result.error = "任务已停止"
                break
            try:
                message = worker.messages.get(timeout=0.5)
            except queue.Empty:
                with lock:
                    busy = counts["in_flight"] > 0
                if busy:
                    last_activity = time.monotonic()
                elif time.monotonic() - last_activity > _IDLE_LIMIT:
                    result.error = "段落重排组件长时间没有响应"
                    result.detail = worker.stderr_tail()
                    break
                continue
            last_activity = time.monotonic()
            if message is None:
                if strict_abort_on_error and abort_event.is_set():
                    result.ok = False
                    result.error = abort_reason[0] or "段落重排查表失败"
                    result.detail = worker.stderr_tail()
                    break
                result.error = "段落重排组件意外退出"
                result.detail = worker.stderr_tail()
                break
            if "_abort" in message:
                result.ok = False
                result.error = str(message.get("_abort") or abort_reason[0] or "段落重排查表失败")
                result.detail = worker.stderr_tail()
                break
            if "call" in message:
                with lock:
                    counts["requests"] += 1
                    counts["in_flight"] += 1
                pool.submit(answer, message["call"])
            elif "progress" in message:
                if progress is not None:
                    progress(float(message.get("progress") or 0.0))
            elif "ready" in message:
                result.version = str(message.get("version") or "")
            elif "error" in message:
                result.error = "段落重排组件处理这份文件时出错"
                result.detail = f"{message['error']}\n{worker.stderr_tail()}".strip()
                break
            elif "done" in message:
                if strict_abort_on_error and abort_event.is_set():
                    result.ok = False
                    result.error = abort_reason[0] or "段落重排查表失败"
                    result.detail = worker.stderr_tail()
                    break
                done = message.get("done") or {}
                output = Path(str(done.get("mono") or ""))
                if collect_only and done.get("collected"):
                    result.ok = True
                    result.collected_path = str(done.get("collected_path") or "")
                elif output.is_file():
                    result.ok = True
                    result.output_pdf = str(output)
                else:
                    result.error = "段落重排组件没有写出译文 PDF"
                break
    finally:
        if result.ok:
            worker.close()
        else:
            worker.kill()
        pool.shutdown(wait=False, cancel_futures=True)
    result.requests = counts["requests"]
    result.failed_requests = counts["failed"]
    if not result.ok and result.detail:
        logger.warning(f"[段落重排组件] {result.error}：{result.detail[-1500:]}")
    elif result.ok:
        # 译好了也留着 BabelDOC 的警告（例如写 PDF 时另开的进程超时），日志里查得到。
        result.detail = worker.stderr_tail()
        if result.detail:
            logger.debug(f"[段落重排组件] BabelDOC 的输出：{result.detail[-1500:]}")
    return result


def probe_in_subprocess(site_dir: Path, home: Path, numpy_site: Path) -> tuple[bool, str, str]:
    """(ok, BabelDOC 版本, detail)：在子进程里真排一页英文 PDF（原文照抄，不连模型）。"""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="translator-babeldoc-probe-", ignore_cleanup_errors=True) as folder:
        work = Path(folder)
        job = {"mode": "probe", "site_dirs": [str(numpy_site), str(site_dir)], "home": str(home),
               "working_dir": str(work), "output_dir": str(work / "out"), "lang_in": "en", "lang_out": "zh-CN",
               "workers": 1}
        try:
            worker = _Worker(job, work / "job.json")
        except BabelDocError as exc:
            return False, "", str(exc)
        version = ""
        stage = ""
        deadline = time.monotonic() + _PROBE_TIMEOUT
        try:
            while time.monotonic() < deadline:
                try:
                    message = worker.messages.get(timeout=1.0)
                except queue.Empty:
                    continue
                if message is None:
                    return False, version, f"probe exited: {worker.stderr_tail()}"
                if "progress" in message:
                    stage = f"{message.get('stage') or ''} {message.get('progress')}%"
                elif "ready" in message:
                    version = str(message.get("version") or "")
                elif "error" in message:
                    return False, version, f"{message['error']}\n{worker.stderr_tail()}"
                elif "done" in message:
                    return True, str((message.get("done") or {}).get("version") or version), ""
            return False, version, f"probe timed out (last progress: {stage or 'none'}): {worker.stderr_tail()}"
        finally:
            worker.kill()
