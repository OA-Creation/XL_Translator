"""Word 内容控件（w:sdt）与未接受的修订（w:ins / w:del）。

python-docx 有两处看不见的正文：

- 内容控件里的段落不在 ``doc.paragraphs`` 里——控件是 body 的直接子节点，段落挂在
  它下面的 ``w:sdtContent`` 里，读不到、也写不进去；
- 未接受的修订不在段落的可见文本里——``w:ins`` 包着的 ``w:t`` 读不到，删除的文字在
  ``w:del`` 里的 ``w:delText``。这些字以前一律漏译，只有任务跑起来之后一句「存在无法
  读取的内容」告警（V10.5 之前）。

现在的约定：

- 内容控件（自动目录除外）里的段落当成普通正文段落，参与抽取和写回，不由用户选择；
- 修订在**扫描时**就数出来（``tracked_change_count``），用户在点「开始翻译」时决定：
  ``skip`` 保持原文不动（默认），``translate`` 连修订里的文字一起翻译、修订标记
  （作者、日期、id）原样保留。

本模块只负责这两件事的读写，不在模块顶层 import ``core.word_document``（那边要 import
这里），避免循环导入；自动目录的判定复用那边同一套实现，函数内延迟导入。
"""
from __future__ import annotations

import re
from collections.abc import Collection
from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from difflib import SequenceMatcher

from loguru import logger
from lxml import etree  # pyright: ignore[reportAttributeAccessIssue] lxml 没带类型存根

from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from core.markup_links import only_link_fields
from core.markup_wrappers import drop_direction_marks, note_moves_read

# 用户对未接受的修订的两种处理方式。缺省（旧客户端不传）按 skip。
REVISION_MODE_SKIP = "skip"
REVISION_MODE_TRANSLATE = "translate"
REVISION_MODES = (REVISION_MODE_SKIP, REVISION_MODE_TRANSLATE)


def normalize_revision_mode(value: object) -> str:
    """把请求里的 revision_mode 归一成两个合法值之一；认不出的按 skip。

    旧客户端根本不传这个字段。绝不能因为缺一个字段就改变已有行为（把修订里的原文
    翻掉），所以默认值是不会改动任何修订内容的 skip。
    """
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in REVISION_MODES else REVISION_MODE_SKIP


@dataclass(frozen=True)
class WordRevisionReport:
    """扫描期数到的未接受修订：``w:ins`` + ``w:del``，只数有可见文字的。"""

    tracked_change_count: int = 0

    @property
    def found(self) -> bool:
        return self.tracked_change_count > 0

    def as_dict(self) -> dict[str, int]:
        return {"tracked_change_count": self.tracked_change_count}


@dataclass(frozen=True)
class RevisionWriteStats:
    """一次写回里修订的处理结果（逐文件记录与日志用）。"""

    mode: str = REVISION_MODE_SKIP
    tracked_change_count: int = 0
    translated_count: int = 0

    def describe(self) -> str:
        if self.mode == REVISION_MODE_TRANSLATE:
            return f"翻译了 {self.translated_count} 处修订（保留修订标记）"
        return f"跳过了 {self.tracked_change_count} 处修订（保持原文）"

    def as_dict(self) -> dict[str, object]:
        # 键名不叫 "text"：任务中心的脱敏会把 text 当成正文内容整键丢掉，那句「跳过了
        # N 处修订（保持原文）」就到不了界面上。
        return {
            "mode": self.mode,
            "count": (
                self.translated_count
                if self.mode == REVISION_MODE_TRANSLATE
                else self.tracked_change_count
            ),
            "label": self.describe(),
        }


# ── 结构遍历 ─────────────────────────────────────────────────────────


def _has_ancestor_tag(element, tag: str, root) -> bool:
    qualified = qn(tag)
    parent = element.getparent()
    while parent is not None and parent is not root:
        if parent.tag == qualified:
            return True
        parent = parent.getparent()
    return False


def _iter_outermost_elements(root, tag: str):
    """root 下同名嵌套里最外层的那一个，避免嵌套结构被重复计数。"""
    qualified = qn(tag)
    for element in root.iter(qualified):
        if not _has_ancestor_tag(element, tag, root):
            yield element


def _is_toc_control(element) -> bool:
    from core.word_document import _is_toc_content_control

    return _is_toc_content_control(element)


def toc_controls(body) -> list:
    """正文里的自动目录控件（``w:sdt``）。目录是域，翻译它没有意义。

    嵌在别的控件里的目录也算（不只看最外层），否则它的「目录」标题会被当正文翻掉。
    """
    return [control for control in body.iter(qn("w:sdt")) if _is_toc_control(control)]


def _inside(element, containers) -> bool:
    """element 就是 containers 里的某一个，或在它里面。

    从 element 逐级往上找，不把容器整个摊开再查：自动目录控件有几千个节点，每处修订、
    每个内容控件都摊一遍目录，几百页带目录和修订的文档读取、写回各要多花好几秒。"""
    node = element
    while node is not None:
        if any(node is container for container in containers):
            return True
        node = node.getparent()
    return False


def _visible_text(element, tags: tuple[str, ...]) -> str:
    return "".join(
        node.text or "" for node in element.iter(*(qn(tag) for tag in tags))
    ).strip()


# ── 未接受的修订 ─────────────────────────────────────────────────────

_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


def _has_ancestor_clark(element, clark_tag: str, root) -> bool:
    parent = element.getparent()
    while parent is not None and parent is not root:
        if parent.tag == clark_tag:
            return True
        parent = parent.getparent()
    return False


def _in_embedded_story(element, root) -> bool:
    """在文本框里，或在新版图形的旧版备份（``mc:Fallback``）里。

    文本框的段落由 core/word_embedded_text.py 单独翻译；``mc:Fallback`` 是同一个文本框
    给旧版 Word 的第二份拷贝，数进去就成了一处修订算两处。
    """
    return _has_ancestor_tag(element, "w:txbxContent", root) or _has_ancestor_clark(
        element, _MC_FALLBACK, root
    )


def _is_toc_paragraph(paragraph, parent) -> bool:
    """自动目录的条目、页码之类不翻译的域段落：和常规写回同一条判定。

    只有链接的不算：修订里的链接（Word 比较文档就这样写）还是域，几乎整段都是链接时会被一起跳过，
    可链接上的字是作者写的，该翻。"""
    from core.word_document import _TOC_STYLE_RE, _is_toc_or_field_paragraph, _paragraph_style_name

    wrapped = Paragraph(paragraph, parent)
    if not _is_toc_or_field_paragraph(wrapped):
        return False
    return bool(_TOC_STYLE_RE.search(_paragraph_style_name(wrapped))) or not only_link_fields(paragraph)


def iter_tracked_revisions(body, *, excluded=(), parent=None) -> list:
    """正文里未接受的修订元素（最外层 ``w:ins`` / ``w:del`` / ``w:moveTo`` / ``w:moveFrom``），只留有可见文字的。

    ``excluded`` 是不参与处理的容器（调用方传自动目录控件）。目录条目这类不翻译的域
    段落（:func:`_is_toc_paragraph`）里的修订也不算：Word 开着修订更新目录时，条目
    文字会记成一删一增，它们和不带修订的目录一样原样保留（#285）。``parent`` 是段落的
    父对象（``doc._body``），按样式名认目录要靠它找到样式表；不传只按域认。

    ``w:ins`` 也用来标记「这个段落标记是新插入的」（``w:pPr/w:rPr/w:ins``），那种
    节点一个 ``w:t`` 都没有，不算一处修订；``w:del`` 里的文字在 ``w:delText`` 里。
    文本框在 ``mc:Fallback`` 里的旧版备份不算，否则同一处修订数两遍。
    """
    toc_paragraphs: dict = {}

    def in_toc_paragraph(element) -> bool:
        paragraph = paragraph_of(element)
        if paragraph is None:
            return False
        if paragraph not in toc_paragraphs:
            toc_paragraphs[paragraph] = _is_toc_paragraph(paragraph, parent)
        return toc_paragraphs[paragraph]

    found: list = []
    for tag, text_tags in (
        ("w:ins", ("w:t",)),
        ("w:del", ("w:delText", "w:t")),
        # 拖动、剪切粘贴一段时 Word 记成「移动」：原处是 moveFrom，新位置是 moveTo
        ("w:moveTo", ("w:t",)),
        ("w:moveFrom", ("w:delText", "w:t")),
    ):
        for element in _iter_outermost_elements(body, tag):
            if not _visible_text(element, text_tags):
                continue
            if _has_ancestor_clark(element, _MC_FALLBACK, body):
                continue
            if excluded and _inside(element, excluded):
                continue
            if in_toc_paragraph(element):
                continue
            found.append(element)
    return found


def count_tracked_changes(body, *, excluded=(), parent=None) -> int:
    """正文里未接受的修订处数（扫描期的 ``tracked_change_count``）。"""
    return len(iter_tracked_revisions(body, excluded=excluded, parent=parent))


def paragraph_of(element):
    """element 所在的 ``w:p``。"""
    parent = element.getparent()
    while parent is not None and parent.tag != qn("w:p"):
        parent = parent.getparent()
    return parent


_REVISION_TAGS = (qn("w:ins"), qn("w:del"), qn("w:moveTo"), qn("w:moveFrom"))


def _revision_kinds(run, paragraph) -> set[str]:
    """run 外面套着哪几种修订（"ins" / "del"，移动算在新位置增、在原处删），不在修订里是空集。

    要看全部外层，不能只看最近的一层：甲插入、乙又删掉的字是 ``w:ins > w:del``，
    拒绝全部（撤掉插入）时没有它，接受全部（删除生效）时也没有它。
    """
    kinds: set[str] = set()
    parent = run.getparent()
    while parent is not None and parent is not paragraph:
        if parent.tag in (qn("w:ins"), qn("w:moveTo")):
            kinds.add("ins")
        elif parent.tag in (qn("w:del"), qn("w:moveFrom")):
            kinds.add("del")
        parent = parent.getparent()
    return kinds


def _run_text(run) -> str:
    pieces = []
    for child in run.iterchildren():
        if child.tag in (qn("w:t"), qn("w:delText")):
            pieces.append(child.text or "")
        elif child.tag in (qn("w:tab"), qn("w:ptab")):
            pieces.append("\t")
        elif child.tag in (qn("w:br"), qn("w:cr")):
            pieces.append("\n")
    return "".join(pieces)


def _paragraph_runs(paragraph) -> list:
    """段落自己的 run（含修订、超链接里的），不进文本框和旧版备份。

    注音、还没拆开的行内控件（显示着提示文字）里的也不算：别处读不到这些字，报告说保持原文，这里
    就不能当原文送翻，也不能清掉。
    """
    return [
        run
        for run in paragraph.iter(qn("w:r"))
        if not _in_embedded_story(run, paragraph)
        and paragraph_of(run) is paragraph
        and not any(_has_ancestor_tag(run, tag, paragraph) for tag in ("w:ruby", "w:sdt"))
    ]


def paragraph_versions(paragraph) -> tuple[str, str]:
    """(修改前, 修改后)：拒绝全部修订、接受全部修订后这一段各是什么字。

    python-docx 的 ``paragraph.text`` 两边都不算——插入和删除的字都读不到，「合同金额为
    <删>100</删><增>120</增>万元」读出来是「合同金额为万元」。整句翻译要的是这两个版本。
    """
    before: list[str] = []
    after: list[str] = []
    for run in _paragraph_runs(paragraph):
        kinds = _revision_kinds(run, paragraph)
        text = _run_text(run)
        if "ins" not in kinds:
            before.append(text)
        if "del" not in kinds:
            after.append(text)
    return "".join(before).strip(), "".join(after).strip()


def paragraph_has_revisions(paragraph) -> bool:
    return any(
        _visible_text(element, ("w:t", "w:delText"))
        for element in paragraph.iter(*_REVISION_TAGS)
        if not _in_embedded_story(element, paragraph)
    )


def paragraph_coverage_text(paragraph) -> str:
    """覆盖率判定用的段落文字：普通段落就是 ``paragraph.text``；整段都在修订里的段落
    （「修订一起翻译」写出的译文段常常是这样）读接受修订后的版本，否则它看起来是空段，
    前面的原文就被误判成「未翻译」。"""
    text = (paragraph.text or "").strip()
    if text or not paragraph_has_revisions(paragraph._p):
        return text
    return paragraph_versions(paragraph._p)[1]


@dataclass
class RevisionUnit:
    """「修订一起翻译」时单独处理的一段。

    含修订的段落整段由这里接手（正文、表格、内容控件三处的常规写回都跳过它）：修改前
    和修改后各当一句完整的原文送翻，写回时对比两句译文，不同的词标成删除 / 新增。
    同一个单元格里没有修订的段落也归这里——那一格的常规写法是整格一起翻，有一段被
    接走，剩下的就得逐段跟着走，不然这一格的译文会缺一截。
    """

    paragraph: object  # w:p
    has_revisions: bool
    before: str
    after: str
    plain: str
    revision_count: int = 0
    protected: bool = False
    # 正文以外的段落（core.word_document.OutsideRevisions）才填：位置、给人看的位置、在不在页眉页脚部件里、
    # 译文是不是接在同一行（页眉页脚的高度固定）。
    location: str = ""
    label: str = ""
    header: bool = False
    inline: bool = False


@dataclass
class RevisionLayout:
    units: list[RevisionUnit]
    # 常规写回要跳过的段落（w:p）和单元格（w:tc）
    paragraphs: set
    cells: set

    def skips_paragraph(self, element) -> bool:
        return element in self.paragraphs

    def skips_cell(self, element) -> bool:
        return element in self.cells


EMPTY_REVISION_LAYOUT = RevisionLayout(units=[], paragraphs=set(), cells=set())


def _top_level_child(element, body):
    while element is not None and element.getparent() is not body:
        element = element.getparent()
    return element


def front_matter_start(doc, front_matter):
    """「保护封面和目录」的正文起点在 body 里的那个直接子节点；不保护或没找到返回 None。"""
    if front_matter is None or not getattr(front_matter, "found", False):
        return None
    paragraphs = doc.paragraphs
    index = front_matter.body_start_index
    if index is None or not 0 <= index < len(paragraphs):
        return None
    return paragraphs[index]._p


def is_front_matter(element, body, start) -> bool:
    """element 排在正文起点之前（封面页内容控件、封面表格都算）。"""
    if start is None:
        return False
    child = _top_level_child(element, body)
    if child is None:
        return False
    return body.index(child) < body.index(start)


def _container_of(paragraph, body):
    """段落最近的容器："content_control" / ("cell", w:tc) / "body"。"""
    parent = paragraph.getparent()
    while parent is not None and parent is not body:
        if parent.tag == qn("w:sdtContent"):
            return "content_control", None
        if parent.tag == qn("w:tc"):
            return "cell", parent
        parent = parent.getparent()
    return "body", None


def revision_layout(doc, *, front_matter=None) -> RevisionLayout:
    """找出「修订一起翻译」要单独处理的段落。没有修订时返回空布局。"""
    body = doc.element.body
    excluded = toc_controls(body)
    elements = iter_tracked_revisions(body, excluded=excluded, parent=doc._body)
    if not elements:
        return EMPTY_REVISION_LAYOUT
    counts: dict = {}
    for element in elements:
        paragraph = paragraph_of(element)
        if paragraph is None or _in_embedded_story(paragraph, body):
            continue
        control = _owning_content_control(paragraph, body)
        if control is not None and _is_bound_or_placeholder(control):
            continue  # 整段绑定数据或显示着提示文字的控件，常规写回和这里都原样留着
        counts[paragraph] = counts.get(paragraph, 0) + 1
    if not counts:
        return EMPTY_REVISION_LAYOUT

    start = front_matter_start(doc, front_matter)
    paragraphs: set = set()
    cells: set = set()
    for paragraph in counts:
        kind, cell = _container_of(paragraph, body)
        if kind == "cell":
            cells.add(cell)
            # 同一格里的目录条目不归这里：常规写回跳过整格，这里也不碰，原样留着。
            paragraphs.update(
                child
                for child in cell.iterchildren(qn("w:p"))
                if not _is_toc_paragraph(child, doc._body)
            )
        else:
            paragraphs.add(paragraph)

    units: list[RevisionUnit] = []
    for paragraph in body.iter(qn("w:p")):
        if paragraph not in paragraphs:
            continue
        before, after = paragraph_versions(paragraph)
        plain = "".join(
            _run_text(run)
            for run in _paragraph_runs(paragraph)
            if not _revision_kinds(run, paragraph)
        ).strip()
        units.append(
            RevisionUnit(
                paragraph=paragraph,
                has_revisions=paragraph in counts,
                before=before,
                after=after,
                plain=plain,
                revision_count=counts.get(paragraph, 0),
                protected=is_front_matter(paragraph, body, start)
                or (front_matter is not None and in_cover_page(paragraph, body)),
            )
        )
    return RevisionLayout(units=units, paragraphs=paragraphs, cells=cells)


def _looks_translated(text: str, *, target_lang: str, source_lang: str, above: str | None = None) -> bool:
    """``above``：上面那段原文。给了就还要求 ``text`` 不像原文自己的下一行数字、牌号。"""
    from core.translation_coverage import (
        is_code_of_its_own,
        is_unrelated_number,
        looks_like_source_text,
        looks_like_target_text,
    )

    return bool(
        text
        and (above is None or not (is_unrelated_number(above, text) or is_code_of_its_own(above, text)))
        and looks_like_target_text(text, source_lang=source_lang, target_lang=target_lang)
        and not looks_like_source_text(text, source_lang=source_lang, target_lang=target_lang)
    )


def _unit_already_translated(unit: RevisionUnit, *, target_lang: str, source_lang: str) -> bool:
    """补译：这一段自己已是译文（只输出译文的旧产物），或后面紧跟着一段译文（页眉页脚接在同一行）。"""
    if getattr(unit, "inline", False):
        return _looks_translated((unit.after or unit.before).rpartition(" / ")[2], target_lang=target_lang, source_lang=source_lang)
    latest = unit.after or unit.before  # 整段都删除的没有修改后的文字，看修改前的；不然每次都再送翻一遍
    if _looks_translated(latest, target_lang=target_lang, source_lang=source_lang):
        return True
    following = unit.paragraph.getnext()
    if following is None or following.tag != qn("w:p"):
        return False
    return _looks_translated(
        paragraph_coverage_text(Paragraph(following, None)) or paragraph_versions(following)[0],
        above=latest,
        target_lang=target_lang,
        source_lang=source_lang,
    )


def already_translated_units(units, *, target_lang: str, source_lang: str) -> frozenset[int]:
    """补译：哪几段（按序号）上次已经译过。要在写任何译文之前看：只输出译文时，常规写回把后面那段普通
    原文原地换成了译文，事后再看就会把它当成这一段修订的译文，这一段便留着原文不翻。"""
    return frozenset(
        index
        for index, unit in enumerate(units)
        if _unit_already_translated(unit, target_lang=target_lang, source_lang=source_lang)
    )


def _is_written_below(paragraph, before: str, after: str) -> bool:
    """补译：下一段修改前后正好就是这两句译文，上次已经写过（「待定」改成日期，译文只剩日期，看不出是哪种语言）。"""
    following = paragraph.getnext()
    if following is None or following.tag != qn("w:p"):
        return False
    return [text.strip() for text in paragraph_versions(following)] == [before.strip(), after.strip()]


def unit_sources(unit: RevisionUnit) -> list[str]:
    return [unit.before, unit.after] if unit.has_revisions else [unit.plain]


_unit_sources = unit_sources


def extract_revision_segments(
    doc,
    *,
    target_lang: str,
    source_lang: str,
    untranslated_only: bool = False,
    front_matter=None,
    outside: Any = None,
) -> list:
    """「修订一起翻译」时含修订段落的待译原文：修改前、修改后各一句整句。
    ``outside``：正文以外的（core.word_document.OutsideRevisions）。"""
    from core.word_document import WordSegment, _is_translatable_source

    segments = []
    units = revision_layout(doc, front_matter=front_matter).units
    for index, unit in enumerate([*units, *(outside.units if outside is not None else ())]):
        if unit.protected:
            continue
        if untranslated_only and _unit_already_translated(
            unit, target_lang=target_lang, source_lang=source_lang
        ):
            continue
        for source in _unit_sources(unit):
            if not _is_translatable_source(source, target_lang=target_lang, source_lang=source_lang):
                continue
            segments.append(
                WordSegment(
                    source=source,
                    kind="tracked_change",
                    location=unit.location or f"revision[{index}]",
                    section_path=unit.label or "修订",
                )
            )
    return segments


_TOKEN_RE = re.compile(r"\s+|\w+|[^\w\s]")
# 两句译文差得太多时，逐词对比标出来是一片碎片，不如整句删、整句加清楚。
_MIN_DIFF_RATIO = 0.5


def revision_pieces(before: str, after: str, *, target_lang: str) -> list[tuple[str, str]]:
    """对比修改前、修改后两句译文：[("equal" | "delete" | "insert", 文字), ...]。"""
    from core.word_inline_marks import _no_word_spaces

    if before == after:
        return [("equal", after)] if after else []
    if not before:
        return [("insert", after)]
    if not after:
        return [("delete", before)]
    if _no_word_spaces(target_lang):
        old, new = list(before), list(after)
    else:
        old, new = _TOKEN_RE.findall(before), _TOKEN_RE.findall(after)
    matcher = SequenceMatcher(None, old, new, autojunk=False)
    if matcher.ratio() < _MIN_DIFF_RATIO:
        return [("delete", before), ("insert", after)]
    pieces: list[tuple[str, str]] = []

    def push(op: str, text: str) -> None:
        if not text:
            return
        if pieces and pieces[-1][0] == op:
            pieces[-1] = (op, pieces[-1][1] + text)
        else:
            pieces.append((op, text))

    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            push("equal", "".join(new[j1:j2]))
            continue
        push("delete", "".join(old[i1:i2]))
        push("insert", "".join(new[j1:j2]))
    return _absorb_whitespace(pieces)


def _absorb_whitespace(pieces: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """一处改动连成一截：夹在两处改动之间、只剩空格的「未改动」并进去，连着的删除并成
    一个、新增并成一个，删除在前。不然标记会碎成一词一截，读起来像打了补丁。"""
    spread: list[tuple[str, str]] = []
    for index, (op, text) in enumerate(pieces):
        if (
            op == "equal"
            and not text.strip()
            and 0 < index < len(pieces) - 1
            and pieces[index - 1][0] != "equal"
            and pieces[index + 1][0] != "equal"
        ):
            spread.extend((("delete", text), ("insert", text)))
        else:
            spread.append((op, text))
    result: list[tuple[str, str]] = []
    pending = {"delete": "", "insert": ""}

    def flush() -> None:
        for op in ("delete", "insert"):
            if pending[op]:
                result.append((op, pending[op]))
                pending[op] = ""

    for op, text in spread:
        if op == "equal":
            flush()
            result.append((op, text))
        else:
            pending[op] += text
    flush()
    return result


def _package_roots(doc) -> list[tuple[Any, Any]]:
    """(根节点, 要写回的部件)：正文 body 在前，接着是其余各部件的根节点。

    页眉页脚、脚注尾注、批注里的修订和正文共用一套 w:id 编号。python-docx 只把一部分
    部件解析成 XML（页眉页脚），脚注、尾注、批注只是一段字节：这些从字节解析出一份，
    第二项是那个部件，改了编号要把字节写回去（:func:`_write_back`）。
    """
    roots: list[tuple[Any, Any]] = [(doc.element.body, None)]
    for part in doc.part.package.iter_parts():
        if part is doc.part:
            continue
        element = getattr(part, "_element", None)
        if element is not None:
            roots.append((element, None))
            continue
        if not (
            str(part.partname).startswith("/word/") and str(part.content_type).endswith("+xml")
        ):
            continue
        try:
            roots.append((etree.fromstring(part.blob), part))
        except etree.XMLSyntaxError as exc:
            logger.debug(f"[修订编号] 部件读不出来，跳过：{part.partname}（{exc}）")
    return roots


def _write_back(root, part) -> None:
    part._blob = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


class _RevisionIds:
    """新写出来的 w:ins / w:del 要有自己的 w:id：从文档里现有的最大编号往上数。"""

    def __init__(self, doc) -> None:
        highest = 0
        for root, _part in _package_roots(doc):
            for element in root.iter():
                value = element.get(qn("w:id"))
                if value is not None and value.lstrip("-").isdigit():
                    highest = max(highest, int(value))
        self._next = highest + 1

    def renumber_copied_marks(self, paragraph) -> None:
        """插译文段时会把原段落的段落格式整份复制过来，里面段落标记上的修订（``w:pPr``
        里的 ``w:ins`` / ``w:del`` / ``w:pPrChange``）带着原来的编号，两段撞号。"""
        ppr = paragraph.find(qn("w:pPr"))
        if ppr is None:
            return
        for element in ppr.iter():
            if element.get(qn("w:id")) is not None:
                element.set(qn("w:id"), self.take())

    def take(self) -> str:
        value = self._next
        self._next += 1
        return str(value)


# 修订标记各自占一个 w:id。批注、书签也用 w:id，但它们是成对的起止标记，编号本来
# 就要相同，不能动；移动修订的范围标记（moveFromRangeStart/End）同理。
_REVISION_ID_TAGS = tuple(
    qn(f"w:{tag}")
    for tag in (
        "ins", "del", "moveFrom", "moveTo",
        "pPrChange", "rPrChange", "sectPrChange", "tblPrChange", "tblGridChange",
        "trPrChange", "tcPrChange", "tblPrExChange", "numberingChange",
        "cellIns", "cellDel", "cellMerge",
    )
)


def renumber_duplicate_revision_ids(doc) -> int:
    """整份文件里编号重复的修订换成新编号，返回改了几处。

    双语版式插译文段时会把原段落的段落格式整份复制过去；原段落要是带着「新插入
    的段落」这类段落标记修订，两段的修订编号就一样了。Word 对重复编号的处理没有
    保证：「接受 / 拒绝」可能作用到另一段，个别版本打开时提示文件有问题。写完以后
    统一查一遍，第一次出现的保留，后面重复的换成没用过的编号（#285 遗留）。

    查的是整个文件，不只是正文：脚注、尾注、页眉页脚里的段落一样会被复制出译文段，
    而且这些部件和正文共用一套编号。
    """
    ids = None  # 扫全部部件找最大编号要花时间，真有重复才建
    seen: set[str] = set()
    changed = 0
    for root, part in _package_roots(doc):
        changed_here = 0
        for element in root.iter(*_REVISION_ID_TAGS):
            value = element.get(qn("w:id"))
            if value is None:
                continue
            if value in seen:
                if ids is None:
                    ids = _RevisionIds(doc)
                element.set(qn("w:id"), ids.take())
                changed_here += 1
            else:
                seen.add(value)
        if changed_here and part is not None:
            _write_back(root, part)
        changed += changed_here
    return changed


def _wrapper_template(paragraph, tag: str):
    """新修订标记沿用原段落里同类修订的作者和日期；没有同类的就借另一类的。"""
    for wanted in (qn(tag), *_REVISION_TAGS):
        for element in paragraph.iter(wanted):
            if not _in_embedded_story(element, paragraph) and _visible_text(
                element, ("w:t", "w:delText")
            ):
                return element
    return None


def _new_wrapper(tag: str, template, ids: _RevisionIds):
    wrapper = OxmlElement(tag)
    if template is not None:
        for name in ("w:author", "w:date"):
            value = template.get(qn(name))
            if value is not None:
                wrapper.set(qn(name), value)
    wrapper.set(qn("w:id"), ids.take())
    return wrapper


def _append_pieces(target, pieces, *, rpr, templates: dict, ids: _RevisionIds) -> None:
    for op, text in pieces:
        run = OxmlElement("w:r")
        if rpr is not None:
            run.append(deepcopy(rpr))
        run.text = text
        if op == "equal":
            target.append(run)
            continue
        if op == "delete":
            for node in run.iter(qn("w:t")):
                node.tag = qn("w:delText")
        tag = "w:del" if op == "delete" else "w:ins"
        wrapper = _new_wrapper(tag, templates.get(tag), ids)
        wrapper.append(run)
        target.append(wrapper)


def _translation_run_shape(paragraph: Paragraph, *, target_lang: str):
    """译文 run 的格式：借双语版式插译文段的那套格式复制规则，拿到 rPr 再撤掉临时段。"""
    from core.word_document import _insert_translation_paragraph_after

    probe = _insert_translation_paragraph_after(paragraph, "x", target_lang=target_lang)
    run = probe._p.find(qn("w:r"))
    rpr = run.find(qn("w:rPr")) if run is not None else None
    rpr = deepcopy(rpr) if rpr is not None else None
    probe._p.getparent().remove(probe._p)
    return rpr


def _clear_paragraph_text(paragraph) -> None:
    """只输出译文：段落里的文字连同修订一起清掉；图片、书签、段落格式（含段落标记上的
    修订）留着，译文接在后面。"""
    from core.word_document import _drop_emptied_hyperlinks

    drop_direction_marks(paragraph)
    # 修订里的图片、书签照原样留在原来那层修订里（接受 / 拒绝时它们照旧出现或消失），
    # 只清文字；清完空了的修订再拿掉。
    for run in _paragraph_runs(paragraph):
        for node in list(run.iterchildren()):
            if node.tag in (qn("w:t"), qn("w:delText"), qn("w:tab"), qn("w:br"), qn("w:cr")):
                run.remove(node)
        if all(child.tag == qn("w:rPr") for child in run.iterchildren()):
            run.getparent().remove(run)
    emptied = [
        node
        for node in paragraph.iter(*_REVISION_TAGS)
        if not _in_embedded_story(node, paragraph)
        and not _has_ancestor_tag(node, "w:pPr", paragraph)
    ]
    for element in reversed(emptied):
        if len(element) == 0 and element.getparent() is not None:
            element.getparent().remove(element)
    _drop_emptied_hyperlinks(Paragraph(paragraph, None))


def apply_revision_translations(
    doc,
    translations: dict[str, str],
    *,
    target_lang: str,
    source_lang: str,
    mode: str = REVISION_MODE_SKIP,
    untranslated_only: bool = False,
    output_translation_only: bool = False,
    front_matter=None,
    layout: RevisionLayout | None = None,
    failed_sources: Collection[str] = frozenset(),
    outside: Any = None,
    already_translated: Collection[int] | None = None,
    tracked_change_count: int | None = None,
    issue_callback=None,
) -> RevisionWriteStats:
    """按用户选择的模式处理未接受的修订（调用方负责 save）。

    ``skip``：一个字都不动，只数出有几处（逐文件记录写「跳过了 N 处修订」）。

    ``translate``：含修订的段落修改前、修改后各译一句，对比两句译文，相同的部分写成
    普通文字，不同的部分包进 ``w:del`` / ``w:ins``（作者、日期沿用原修订）。在 Word 里
    「接受全部」得到修改后的译文，「拒绝全部」得到修改前的译文。

    - 双语版式：原文段落一个字不动（修订标记照旧），修订的译文写进紧跟其后的译文段；
    - 只输出译文：原段落的文字原地换成上面那样带标记的译文。

    ``layout`` 传常规写回前取的那一份（常规写回会在段落后插译文段，事后再取一遍就会把
    插进去的段落也算进来）；不传就现取。

    ``outside``：页眉页脚、文本框、脚注里含修订的段落（core.word_document.OutsideRevisions）；
    ``tracked_change_count``：整份文件的处数，不传只数正文。
    ``already_translated``：补译时常规写回之前记下的 :func:`already_translated_units`。

    ``failed_sources``：任务标了需复核的原文。没翻成的都在里面（译文表里拿原文占位），有真译文但要
    人看的也在，所以还要看译文是不是就是原文。模型原样还回来的标签不算没翻成，不在里面。修改后的那句没翻成就整段不写；只有修改前的那句没翻成
    时照写，那一句保留原文。两种都已列进报告待复核。
    """
    from core.word_document import (
        _insert_translation_paragraph_after,
        _is_translatable_source,
        _paragraph_has_field,
        _replace_paragraph_text,
        _resolve_translation,
        unbind_content_controls,
    )
    from core.word_layout_fixes import loosen_row_height

    body = doc.element.body
    if tracked_change_count is None:
        tracked_change_count = count_tracked_changes(body, excluded=toc_controls(body), parent=doc._body)
    stats = RevisionWriteStats(mode=normalize_revision_mode(mode), tracked_change_count=tracked_change_count)
    if stats.mode != REVISION_MODE_TRANSLATE:
        return stats
    if layout is None:
        layout = revision_layout(doc, front_matter=front_matter)
    note_moves_read(doc)

    def translated(source: str) -> str | None:
        if not source:
            return ""
        if not _is_translatable_source(source, target_lang=target_lang, source_lang=source_lang):
            return source
        resolved = _resolve_translation(source, translations)
        if resolved is None:
            # 译文和原文一样（编号、代号）时 _resolve_translation 也返回 None。
            raw = str(translations.get(source.strip()) or "").strip()
            return source if raw and raw.casefold() == source.casefold() else None
        return resolved.text.strip()

    ids = _RevisionIds(doc)
    count = 0
    units = [*layout.units, *(outside.units if outside is not None else ())]
    done: Collection[int] = ()
    if untranslated_only:
        done = (
            already_translated_units(units, target_lang=target_lang, source_lang=source_lang)
            if already_translated is None
            else already_translated
        )
    for index, unit in enumerate(units):
        if unit.protected or index in done:
            continue
        paragraph = Paragraph(unit.paragraph, doc._body)
        in_place = output_translation_only and not _paragraph_has_field(paragraph)
        before = after = ""
        if unit.has_revisions:
            before, after = translated(unit.before), translated(unit.after)
            if before is None or after is None or not (before or after):
                continue
            latest, written = (unit.after, after) if unit.after else (unit.before, before)
            if latest.strip() in failed_sources and written == latest:
                continue  # 没翻成：不把原文当译文写进去，续译时才认得出这一段没翻过
            if not in_place and (before, after) == (unit.before, unit.after):
                continue  # 「M20」、日期这类译文和原文一样的：再写一遍就成了两份，接着翻还会越写越多
            if untranslated_only and _is_written_below(unit.paragraph, before, after):
                continue
            pieces = revision_pieces(before, after, target_lang=target_lang)
        else:
            text = translated(unit.plain)
            if not text or text == unit.plain:
                continue
            if untranslated_only and _is_written_below(unit.paragraph, text, text):
                continue  # 「二氧化碳」下面已经是「CO2」：看不出是译文，译出来一样就不再写
            pieces = [("equal", text)]
        if not unit.has_revisions:
            if in_place:
                _replace_paragraph_text(paragraph, pieces[0][1], target_lang=target_lang)
            else:
                added = _insert_translation_paragraph_after(paragraph, pieces[0][1], target_lang=target_lang)
                ids.renumber_copied_marks(added._p)
        else:
            rpr = _translation_run_shape(paragraph, target_lang=target_lang)
            # 只输出译文时原段落马上要清空，作者和日期先取下来。
            templates = {tag: _wrapper_template(unit.paragraph, tag) for tag in ("w:ins", "w:del")}
            if in_place:
                _clear_paragraph_text(unit.paragraph)
                target = unit.paragraph
            elif unit.inline and not outside.needs_own_line(paragraph, after or before):
                # 和普通页眉页脚一样接在同一行；整段都是插入（或删除）的，分隔号也跟着插入（或删除）。
                target = unit.paragraph
                whole = "equal" if before and after else "insert" if after else "delete"
                pieces = [(whole, " / "), *pieces]
            else:
                target = _insert_translation_paragraph_after(paragraph, "", target_lang=target_lang)._p
                ids.renumber_copied_marks(target)
                for run in list(target.iterchildren(qn("w:r"))):
                    target.remove(run)
            _append_pieces(target, pieces, rpr=rpr, templates=templates, ids=ids)
            count += unit.revision_count
        unbind_content_controls(paragraph)
        cell = unit.paragraph.getparent()
        if cell is not None and cell.tag == qn("w:tc"):
            loosen_row_height(_CellShim(cell))
    if outside is not None:
        outside.finish(issue_callback)
    return RevisionWriteStats(
        mode=stats.mode,
        tracked_change_count=stats.tracked_change_count,
        translated_count=count,
    )


class _CellShim:
    """loosen_row_height 只用 ``cell._tc``。"""

    def __init__(self, tc) -> None:
        self._tc = tc


# ── 内容控件 ─────────────────────────────────────────────────────────


def _owning_content_control(element, body):
    """这个节点所在的最内层内容控件（``w:sdtContent`` 的父节点）。"""
    parent = element.getparent()
    while parent is not None and parent is not body:
        if parent.tag == qn("w:sdtContent"):
            holder = parent.getparent()
            return holder if holder is not None and holder.tag == qn("w:sdt") else None
        parent = parent.getparent()
    return None


def in_cover_page(element, body) -> bool:
    """element 在 Word 封面页里（自己或外层某个控件的 docPartGallery 是「Cover Pages」）。"""
    node = element
    while node is not None and node is not body:
        if node.tag == qn("w:sdt"):
            gallery = node.find(f"{qn('w:sdtPr')}/{qn('w:docPartObj')}/{qn('w:docPartGallery')}")
            if gallery is not None and gallery.get(qn("w:val")) == "Cover Pages":
                return True
        node = node.getparent()
    return False


def is_bound(control) -> bool:
    """这个控件绑定了文档属性：Word 打开时用绑定的数据盖掉里面的字。"""
    return control.find(f"{qn('w:sdtPr')}/{qn('w:dataBinding')}") is not None


def _is_bound_or_placeholder(control) -> bool:
    """绑定了文档属性的控件（封面标题、作者之类）和还显示着占位提示的控件。

    前者 Word 打开时会按绑定的数据把内容填回去，译文写进去也会被悄悄换回原文；后者
    里只有「单击此处输入文字」这类提示，一点进去就整段清空，另插的译文段跟着没了。
    这两种都照原样留着（和 V10.5 之前一样）。
    """
    properties = control.find(qn("w:sdtPr"))
    if properties is None:
        return False
    return (
        properties.find(qn("w:dataBinding")) is not None
        or properties.find(qn("w:showingPlcHdr")) is not None
    )


def content_control_paragraph_entries(
    body, *, excluded=(), parent=None, front_matter_start=None, protect_cover=False, include_bound=False
) -> list[tuple[Paragraph, int, int]]:
    """内容控件里的段落：[(Paragraph, 控件序号, 段落在控件内的序号), ...]。

    嵌套控件里的段落只归最内层那个控件；``excluded``（自动目录）整块跳过。文本框里的
    段落不算（core/word_embedded_text.py 那一趟翻它们，这里再算一次就译两遍）。

    ``front_matter_start``：「保护封面和目录」的正文起点（见 ``front_matter_start()``）。
    排在它前面的控件整个不算——Word 的封面页本身就是一个内容控件（docPartGallery
    「Cover Pages」），保护封面时它得原样留着。``protect_cover``（保护封面开着）时，
    封面页控件不管找没找到正文起点都不算。控件序号仍按全文计数，开不开保护同一个
    控件的定位不变。

    每个控件都要看，不能只看最外层：重复区里的每一项、组合控件里的格子都是嵌套控件，
    只看最外层会把它们里面的段落整段漏掉。

    ``include_bound``：绑定了文档属性的也要（页眉页脚用，写回时调用方负责解除绑定）。

    ``parent`` 传文档的 ``_Body``：段落包装对象要带上它才读得到样式（``paragraph.style``
    得经 ``part`` 找样式表），复制段内格式、判断标题都靠这一步。不传也改得了文字，
    只是样式相关的格式复制会退化成默认。
    """
    controls = [
        control
        for control in body.iter(qn("w:sdt"))
        if not (excluded and _inside(control, excluded))
    ]
    entries: list[tuple[Paragraph, int, int]] = []
    for control_index, control in enumerate(controls):
        if is_front_matter(control, body, front_matter_start):
            continue
        if _in_embedded_story(control, body):
            # 文本框里的控件归文本框那一趟翻；这里再翻一次就重复了。
            continue
        if protect_cover and in_cover_page(control, body):
            continue
        if _is_bound_or_placeholder(control) and not (
            include_bound and is_bound(control) and control.find(f"{qn('w:sdtPr')}/{qn('w:showingPlcHdr')}") is None
        ):
            continue
        own = [
            paragraph
            for paragraph in control.iter(qn("w:p"))
            if _owning_content_control(paragraph, body) is control
            and not _in_embedded_story(paragraph, control)
        ]
        for paragraph_index, paragraph in enumerate(own):
            entries.append((Paragraph(paragraph, parent), control_index, paragraph_index))
    return entries


def _already_translated(paragraphs: list[Paragraph], index: int, *, target_lang: str, source_lang: str) -> bool:
    """补译：这一段后面紧跟着一段目标语言的段落，说明上次已经译过。"""
    if index + 1 >= len(paragraphs):
        return False
    return _looks_translated(
        paragraph_coverage_text(paragraphs[index + 1]),
        above=paragraph_coverage_text(paragraphs[index]),
        target_lang=target_lang,
        source_lang=source_lang,
    )


def control_entries(doc, *, front_matter=None):
    """内容控件段落清单，外加按控件归组的段落（补译判定要看「下一段是不是已有译文」）。"""
    body = doc.element.body
    entries = content_control_paragraph_entries(
        body,
        excluded=toc_controls(body),
        parent=doc._body,
        front_matter_start=front_matter_start(doc, front_matter),
        protect_cover=front_matter is not None,
    )
    control_paragraphs: dict[int, list[Paragraph]] = {}
    for paragraph, control_index, _paragraph_index in entries:
        control_paragraphs.setdefault(control_index, []).append(paragraph)
    return entries, control_paragraphs


_control_entries = control_entries


def extract_content_control_segments(
    doc,
    *,
    target_lang: str,
    source_lang: str,
    untranslated_only: bool = False,
    front_matter=None,
    layout: RevisionLayout | None = None,
) -> list:
    """内容控件里的段落，作为 ``WordSegment`` 列表。

    ``front_matter``：「保护封面和目录」划出的边界，封面页控件不抽；``layout``：
    「修订一起翻译」时由修订那一趟接手的段落，这里跳过。

    控件里的段落和普通正文一样参与翻译（用户没有选择），所以定位用
    ``content_control[i].paragraph[j]``，写回时按同一个序号找回。自动目录整块不算。
    """
    from core.word_document import (
        WordSegment,
        _is_toc_or_field_paragraph,
        _is_translatable_source,
        _paragraph_source_text,
    )

    entries, control_paragraphs = _control_entries(doc, front_matter=front_matter)
    skip = layout or EMPTY_REVISION_LAYOUT
    segments = []
    for paragraph, control_index, paragraph_index in entries:
        if skip.skips_paragraph(paragraph._p):
            continue
        source = _paragraph_source_text(paragraph)
        if not _is_translatable_source(source, target_lang=target_lang, source_lang=source_lang):
            continue
        if _is_toc_or_field_paragraph(paragraph):
            continue
        if untranslated_only and _already_translated(
            control_paragraphs.get(control_index, []),
            paragraph_index,
            target_lang=target_lang,
            source_lang=source_lang,
        ):
            continue
        segments.append(
            WordSegment(
                source=source,
                kind="content_control",
                location=f"content_control[{control_index}].paragraph[{paragraph_index}]",
                section_path="内容控件",
            )
        )
    return segments


def apply_content_control_translations(
    doc,
    translations: dict[str, str],
    *,
    target_lang: str,
    source_lang: str,
    output_translation_only: bool = False,
    untranslated_only: bool = False,
    front_matter=None,
    layout: RevisionLayout | None = None,
) -> int:
    """把译文写进内容控件里的段落（调用方负责 save）。返回写入的段数。

    ``front_matter`` / ``layout`` 同 ``extract_content_control_segments``。

    控件里夹着域（日期占位之类）时走 ``_replace_paragraph_text_around_fields``，域
    留在原位；否则只输出译文就原地替换，双语版式就在控件里另起一段译文——控件本身
    不动，用户还在同一个表单格子里看到原文和译文。
    """
    from core.word_document import (
        _insert_translation_paragraph_after,
        _is_toc_or_field_paragraph,
        _is_translatable_source,
        _paragraph_has_field,
        _paragraph_source_text,
        _replace_paragraph_text,
        _replace_paragraph_text_around_fields,
        _resolve_translation,
        unbind_content_controls,
    )

    entries, control_paragraphs = _control_entries(doc, front_matter=front_matter)
    skip = layout or EMPTY_REVISION_LAYOUT
    ids = None
    written = 0
    for paragraph, control_index, paragraph_index in entries:
        if skip.skips_paragraph(paragraph._p):
            continue
        source = _paragraph_source_text(paragraph)
        if not _is_translatable_source(source, target_lang=target_lang, source_lang=source_lang):
            continue
        if _is_toc_or_field_paragraph(paragraph):
            continue
        if untranslated_only and _already_translated(
            control_paragraphs.get(control_index, []),
            paragraph_index,
            target_lang=target_lang,
            source_lang=source_lang,
        ):
            continue
        resolved = _resolve_translation(source, translations)
        if resolved is None:
            continue
        following = control_paragraphs[control_index][paragraph_index + 1 : paragraph_index + 2]
        if untranslated_only and following and paragraph_coverage_text(following[0]) == resolved.text.strip():
            continue  # 「二氧化碳」下面已经是「CO2」：看不出是译文，译出来一样就不再写
        if (resolved.replace_only or output_translation_only) and not _paragraph_has_field(paragraph):
            _replace_paragraph_text(paragraph, resolved.text, target_lang=target_lang)
        elif (resolved.replace_only or output_translation_only) and _replace_paragraph_text_around_fields(
            paragraph, resolved.text, target_lang=target_lang
        ):
            pass
        else:
            added = _insert_translation_paragraph_after(paragraph, resolved.text, target_lang=target_lang)
            if ids is None:
                ids = _RevisionIds(doc)
            ids.renumber_copied_marks(added._p)
        unbind_content_controls(paragraph)
        written += 1
    return written


def untranslated_control_count(root, *, include_bound: bool = False) -> int:
    """没翻的内容控件个数：还显示着「单击此处输入文字」的；``include_bound`` 时，整段绑定了文档
    属性、照原样留着的也算。自动目录、封面页里的不算，套在里面的不重复数。

    调用方据此保留「存在无法读取的内容」告警，而不是悄悄漏掉。
    """
    counted: set = set()
    for control in root.iter(qn("w:sdt")):
        placeholder = control.find(f"{qn('w:sdtPr')}/{qn('w:showingPlcHdr')}") is not None
        bound = include_bound and is_bound(control) and any(
            _owning_content_control(paragraph, root) is control for paragraph in control.iter(qn("w:p"))
        )
        if (
            (placeholder or bound)
            and _visible_text(control, ("w:t",))
            and not any(parent in counted for parent in control.iterancestors(qn("w:sdt")))
            and not _has_ancestor_clark(control, _MC_FALLBACK, root)
            and (placeholder or not _in_embedded_story(control, root))  # 文本框里绑定的照常翻译
            and not in_cover_page(control, root)
            and not any(_is_toc_control(item) for item in (control, *control.iterancestors(qn("w:sdt"))))
        ):
            counted.add(control)
    return len(counted)
