"""接着翻时，认出源文件里正文以外的内容（图片、页眉页脚、批注、脚注、文本框等）有没有变。

续译核查（``core.resume_detection``）只比正文和单元格。只换了一张图片、只改了页眉时正文对得上，就会在旧译文上
补译，新译文里仍是旧图片。所以每写出一份译文，把源文件这些内容的摘要记进这个任务的过程文件夹
（maple 2027-01-02 定：只记在本机，不写进交付的文件）；接着翻时拿底稿那份的摘要和现在的源文件比。

- 只取看得见的内容：原样再存一遍（保存时间、作者、修订编号、部件改名、日期页码这类域的结果会变）不算改过。
- 没有记录（旧版本的译文、记录清理掉了、译文挪过位置）、读不了的（.xls、加密）都当不知道，照以前的办法接着翻。
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from loguru import logger
from lxml import etree  # pyright: ignore[reportAttributeAccessIssue]

import config

#: 过程文件夹里的文件名：{"译文路径": "源文件那些内容的摘要"}。
RECORD_NAME = "source_side_content.json"

_RAW = re.compile(r"(?:word|xl)/(?:media|embeddings)/.+", re.IGNORECASE)
_TEXT = re.compile(
    r"word/(?:header|footer|comments|footnotes|endnotes)\d*\.xml"
    r"|xl/(?:comments/?\w*|drawings/drawing\d+)\.xml"
    r"|(?:word|xl)/(?:charts/chart|diagrams/data)\d*\.xml",
    re.IGNORECASE,
)
_SHEET = re.compile(r"xl/worksheets/[^/]+\.xml", re.IGNORECASE)
_SHEET_HEADER = re.compile(
    rb"<(?:\w+:)?((?:odd|even|first)(?:Header|Footer))(?:\s[^>]*)?>([^<]+)</", re.DOTALL
)
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)


def side_digest(path: str | Path) -> str:
    """正文以外那些内容的摘要；不是 Office 压缩包、读不了的返回空串。"""
    try:
        with ZipFile(path) as package:
            found: set[str] = set()
            for name in package.namelist():
                found.update(_contents(package, name))
    # 压缩数据坏了会抛 zlib.error、EOFError：只当算不出，照常去读这份文件，由读取那一步说明。
    except (OSError, EOFError, zlib.error, BadZipFile, etree.XMLSyntaxError, ValueError, RuntimeError) as exc:
        logger.debug(f"[续译核查] 算不出图片、页眉、批注的摘要：{path}：{exc!r}")
        return ""
    return hashlib.sha256("\n".join(sorted(found)).encode()).hexdigest()


def _contents(package: ZipFile, name: str) -> Iterator[str]:
    """一个部件里要比的内容，各压成一条；部件名会在保存时重排，不放进去。"""
    if name.endswith("/"):
        return
    if _RAW.fullmatch(name):
        yield "raw " + hashlib.sha256(package.read(name)).hexdigest()
    elif _SHEET.fullmatch(name):
        pairs = [
            (tag.decode(), html.unescape(text.decode("utf-8", "replace")))
            for tag, text in _SHEET_HEADER.findall(package.read(name))
        ]
        if pairs:
            yield _text_entry("sheet", repr(pairs))
    elif _TEXT.fullmatch(name):
        if text := _visible_text(etree.fromstring(package.read(name), _PARSER)):
            # 批注有两种部件名：comments/comment1.xml、comments1.xml。
            kind = re.sub(r"\d*\.xml$", "", name.rpartition("/")[2].lower()).rstrip("s")
            yield _text_entry(kind, text)
    elif name.lower() == "word/document.xml":
        for box in etree.fromstring(package.read(name), _PARSER).iter("{*}txbxContent"):
            if not _inside(box, "Fallback") and (text := _visible_text(box)):
                yield _text_entry("box", text)


def _text_entry(kind: str, text: str) -> str:
    return f"{kind} {hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()}"


def _inside(node: Any, *names: str) -> bool:
    return any(True for _ in node.iterancestors(*(f"{{*}}{name}" for name in names)))


def _visible_text(root: Any) -> str:
    """看得见的文字，按段分行；域（日期、页码）只取代码不取结果，兼容用的副本（Fallback）不取。"""
    lines: list[str] = [""]
    fields: list[bool] = []  # 每层还开着的域：是不是已经到了「结果」那一段
    for node in root.iter("{*}p", "{*}comment", "{*}t", "{*}instrText", "{*}fldChar", "{*}fldSimple", "{*}textpath"):
        if _inside(node, "Fallback"):
            continue
        kind = etree.QName(node).localname
        if kind in ("p", "comment"):
            lines.append(f"{node.get('ref')}:" if node.get("ref") else "")
        elif kind == "fldChar":
            step = next((value for key, value in node.attrib.items() if key.endswith("fldCharType")), "")
            if step == "begin":
                fields.append(False)
            elif fields and step == "separate":
                fields[-1] = True
            elif fields and step == "end":
                fields.pop()
        elif kind == "fldSimple":
            lines[-1] += next((value for key, value in node.attrib.items() if key.endswith("instr")), "")
        elif kind == "textpath":
            lines[-1] += node.get("string") or ""
        elif not any(fields) and not _inside(node, "fldSimple", "fld"):
            lines[-1] += node.text or ""
    # 空白不算：同一个域的两种写法，代码前后的空格不一样。
    return "\n".join(text for line in lines if (text := "".join(line.split())))


def record_output(
    work_dir: Path | None, kind: str, output: str | Path, digest: str, *, baseline: str | Path | None = None
) -> None:
    """记下这份译文是从什么样的源文件来的。

    接着 ``baseline`` 翻的，图片等是底稿里的：底稿没有记录就说不清，不记。"""
    if work_dir is None or not digest or (baseline is not None and _recorded_digest(kind, baseline) != digest):
        return
    path = Path(work_dir) / RECORD_NAME
    try:
        path.write_text(
            json.dumps({**_read(path), _key(output): digest}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.debug(f"[续译核查] 记不下源文件摘要：{path}：{exc!r}")


def side_content_changed(kind: str, source: str | Path, baseline: str | Path) -> bool:
    """翻出 ``baseline`` 以后，源文件里正文以外的内容变过；说不清的当没变。"""
    recorded = _recorded_digest(kind, baseline)
    if not recorded:
        return False
    current = side_digest(source)
    return bool(current) and current != recorded


def _recorded_digest(kind: str, output: str | Path) -> str:
    """最近写出 ``output`` 的那个任务记下的摘要。过程文件夹名以建立时间开头（``core.process_artifacts``）。

    这里直接按文件夹名找，不引用 ``core.process_artifacts``：它依赖设置，会把任务执行器绕进循环引用。"""
    key = _key(output)
    records = (Path(config.APP_DATA_DIR) / "logs" / "process").glob(f"*-{kind}-*/{RECORD_NAME}")
    for path in sorted(records, reverse=True):
        if digest := _read(path).get(key):
            return str(digest)
    return ""


def _key(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.debug(f"[续译核查] 读不出源文件摘要：{path}：{exc!r}")
        return {}
    return data if isinstance(data, dict) else {}
