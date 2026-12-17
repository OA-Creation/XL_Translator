"""The bench samples written out as PowerPoint, plain text and CAD drawings.

PowerPoint, text and subtitles (the extension formats) and CAD drawings go
through their own runner (``core/adapter_runner.py``, ``core/formats/cad/cad_translation.py``),
not Word's or Excel's.  To measure them with the same checkpoints, terms and
blind units, a sample written for Word or Excel is laid out as another file
type (``Doc.fmt``); the units keep the ids of the Word / Excel sample, so
scoring does not change.

- ``pptx``: a Word sample.  Each heading opens a slide (heading in a title
  box, the paragraphs after it in a body box, at most six to a slide); each
  table gets a slide of its own, as a real PowerPoint table.
- ``txt``: a Word sample, one paragraph per unit (table cells too), blank
  lines between them.
- ``dxf``: an Excel sample, each cell a TEXT entity where the cell sits on a
  grid (one sheet below the other), like a schedule on a drawing.

The app is asked for translation-only output (``RUN_OPTIONS``) so the
translation of each unit sits where its source was, and is read back by
position (slide, box, paragraph / table cell; paragraph number; entity
handle).  Anything that cannot be found comes back ``None`` (missing).
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from tests.quality_bench.spec import H, P, T, _split_ref

ROOT = Path(__file__).resolve().parents[2]
PPTX_TEMPLATE = ROOT / "tests" / "fixtures" / "pptx" / "wide_title.pptx"

#: ``python -m cli translate … --option k=v`` per file type: translation only.
RUN_OPTIONS = {
    "pptx": ("bilingual=false",),
    "txt": ("bilingual=false",),
    "dxf": ("cad_display_mode=translation",),
    # PDF 原位替换本来就只有「译文换掉原文」这一种写法；翻译方式默认按页自动选择，大幅面页走原位替换。
}

_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS = {"a": _A, "p": _P}


def as_format(doc, fmt: str, *, id: str = ""):
    """``doc`` written as ``fmt``; the id gets ``-fmt`` so both can run side by side."""
    want = "docx" if fmt in ("pptx", "txt") else "xlsx"  # dxf / pdf：Excel 样本
    if doc.base_kind != want:
        raise ValueError(f"{doc.id}: a {fmt} sample is made from a {want} sample")
    return replace(doc, id=id or f"{doc.id}-{fmt}", fmt=fmt)


def joined(id: str, title: str, docs, fmt: str):
    """Several Word samples of the same direction as one file (one after the other)."""
    first = docs[0]
    if any(d.source != first.source or d.targets != first.targets or d.base_kind != "docx" for d in docs):
        raise ValueError(f"{id}: only Word samples of one direction can be joined")
    body = [block for d in docs for block in d.body]
    terms = [t for d in docs for t in d.terms]
    return replace(first, id=id, title=title, body=body, terms=terms, fmt=fmt,
                   blind_all=any(d.blind_all for d in docs))


def render_format(doc, path: Path) -> None:
    {"pptx": _render_pptx, "txt": _render_txt, "dxf": _render_dxf, "pdf": _render_pdf}[doc.fmt](doc, path)


def extract_format(doc, output: Path) -> dict[str, str | None]:
    return {"pptx": _extract_pptx, "txt": _extract_txt, "dxf": _extract_dxf, "pdf": _extract_pdf}[doc.fmt](doc, output)


# ── PowerPoint ───────────────────────────────────────────────────────────

_BODY_MAX = 6


@dataclass
class _Slide:
    title: tuple[str, str] | None = None  # (unit id, text)
    body: list[tuple[str, str]] = field(default_factory=list)
    table: list[list[tuple[str | None, str]]] | None = None  # rows of (unit id or None, text)


def _slides(doc) -> list[_Slide]:
    slides: list[_Slide] = []
    p = t = 0
    for block in doc.body:
        if isinstance(block, H):
            slides.append(_Slide(title=(f"p{p}", block.text)))
            p += 1
        elif isinstance(block, P):
            current = slides[-1] if slides else None
            if current is None or current.table is not None or len(current.body) >= _BODY_MAX:
                slides.append(_Slide())
            slides[-1].body.append((f"p{p}", block.text))
            p += 1
        elif isinstance(block, T):
            rows = [
                [(f"t{t}r{r}c{c}" if str(text).strip() else None, str(text)) for c, text in enumerate(row)]
                for r, row in enumerate(block.rows)
            ]
            slides.append(_Slide(table=rows))
            t += 1
    return slides


def _runs(text: str, size: int, bold: bool = False) -> str:
    weight = ' b="1"' if bold else ""
    rpr = f'<a:rPr lang="zh-CN" altLang="en-US" sz="{size}"{weight}/>'
    parts = [f"<a:r>{rpr}<a:t>{escape(line)}</a:t></a:r>" for line in str(text).split("\n")]
    return f"<a:br>{rpr}</a:br>".join(parts)


def _box(shape_id: int, name: str, y: int, height: int, paragraphs: list[str], size: int, bold: bool = False) -> str:
    paras = "".join(f"<a:p>{_runs(text, size, bold)}</a:p>" for text in paragraphs)
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{name}"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
        f'<p:spPr><a:xfrm><a:off x="609600" y="{y}"/><a:ext cx="10972800" cy="{height}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/></p:spPr>'
        '<p:txBody><a:bodyPr wrap="square"><a:normAutofit/></a:bodyPr><a:lstStyle/>'
        f"{paras}</p:txBody></p:sp>"
    )


def _table(shape_id: int, rows: list[list[tuple[str | None, str]]], y: int) -> str:
    width = max(len(r) for r in rows)
    col_w = 10972800 // width
    grid = "".join(f'<a:gridCol w="{col_w}"/>' for _ in range(width))
    trs = []
    for r, row in enumerate(rows):
        cells = []
        for c in range(width):
            text = row[c][1] if c < len(row) else ""
            if str(text).strip():
                para = f"<a:p>{_runs(text, 1200, bold=r == 0)}</a:p>"
            else:
                para = '<a:p><a:endParaRPr lang="zh-CN" sz="1200"/></a:p>'
            cells.append(f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/>{para}</a:txBody><a:tcPr/></a:tc>")
        trs.append(f'<a:tr h="370840">{"".join(cells)}</a:tr>')
    return (
        f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="QB table"/>'
        '<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/></p:nvGraphicFramePr>'
        f'<p:xfrm><a:off x="609600" y="{y}"/><a:ext cx="{col_w * width}" cy="{370840 * len(rows)}"/></p:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        f'<a:tbl><a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid}</a:tblGrid>{"".join(trs)}</a:tbl>'
        "</a:graphicData></a:graphic></p:graphicFrame>"
    )


def _slide_xml(slide: _Slide) -> str:
    shapes = []
    if slide.title is not None:
        shapes.append(_box(2, "QB title", 304800, 914400, [slide.title[1]], 2800, bold=True))
    if slide.body:
        shapes.append(_box(3, "QB body", 1371600, 5029200, [text for _uid, text in slide.body], 1600))
    if slide.table is not None:
        shapes.append(_table(4, slide.table, 1371600))
    return (
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>"
        f'<p:sld xmlns:a="{_A}" xmlns:p="{_P}" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:cSld><p:spTree>'
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
        f'{"".join(shapes)}</p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>'
    )


_SLIDE_REL = (
    "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>"
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" '
    'Target="../slideLayouts/slideLayout7.xml"/></Relationships>'
)
_SLIDE_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.slide+xml"
_SLIDE_RELTYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"


def _render_pptx(doc, path: Path) -> None:
    slides = _slides(doc)
    with zipfile.ZipFile(PPTX_TEMPLATE) as template:
        parts = {name: template.read(name) for name in template.namelist()}
    parts = {name: data for name, data in parts.items() if not name.startswith("ppt/slides/")}
    types = parts["[Content_Types].xml"].decode("utf-8")
    types = re.sub(r'<Override PartName="/ppt/slides/[^"]+"[^>]*/>', "", types)
    overrides = "".join(
        f'<Override PartName="/ppt/slides/slide{i}.xml" ContentType="{_SLIDE_TYPE}"/>' for i in range(1, len(slides) + 1)
    )
    parts["[Content_Types].xml"] = types.replace("</Types>", overrides + "</Types>").encode("utf-8")
    rels = parts["ppt/_rels/presentation.xml.rels"].decode("utf-8")
    rels = re.sub(rf'<Relationship Id="[^"]+" Type="{re.escape(_SLIDE_RELTYPE)}"[^>]*/>', "", rels)
    rels = rels.replace(
        "</Relationships>",
        "".join(
            f'<Relationship Id="rIdQ{i}" Type="{_SLIDE_RELTYPE}" Target="slides/slide{i}.xml"/>'
            for i in range(1, len(slides) + 1)
        )
        + "</Relationships>",
    )
    parts["ppt/_rels/presentation.xml.rels"] = rels.encode("utf-8")
    pres = parts["ppt/presentation.xml"].decode("utf-8")
    ids = "".join(f'<p:sldId id="{255 + i}" r:id="rIdQ{i}"/>' for i in range(1, len(slides) + 1))
    pres = re.sub(r"<p:sldIdLst>.*?</p:sldIdLst>", f"<p:sldIdLst>{ids}</p:sldIdLst>", pres, flags=re.S)
    parts["ppt/presentation.xml"] = pres.encode("utf-8")
    for i, slide in enumerate(slides, 1):
        parts[f"ppt/slides/slide{i}.xml"] = _slide_xml(slide).encode("utf-8")
        parts[f"ppt/slides/_rels/slide{i}.xml.rels"] = _SLIDE_REL.encode("utf-8")
    parts.pop("docProps/thumbnail.jpeg", None)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("[Content_Types].xml", parts.pop("[Content_Types].xml"))
        for name, data in parts.items():
            out.writestr(name, data)


def _paragraph_text(p) -> str:
    out = []
    for node in p.iter():
        if node.tag == f"{{{_A}}}t":
            out.append(node.text or "")
        elif node.tag == f"{{{_A}}}br":
            out.append("\n")
    return "".join(out).strip()


def _extract_pptx(doc, output: Path) -> dict[str, str | None]:
    found: dict[str, str | None] = {u.id: None for u in doc.units()}
    with zipfile.ZipFile(output) as package:
        names = set(package.namelist())
        for i, slide in enumerate(_slides(doc), 1):
            name = f"ppt/slides/slide{i}.xml"
            if name not in names:
                continue
            root = ET.fromstring(package.read(name))
            boxes: dict[str, list[str]] = {}
            for sp in root.iter(f"{{{_P}}}sp"):
                c_nv = sp.find("p:nvSpPr/p:cNvPr", _NS)
                body = sp.find("p:txBody", _NS)
                if c_nv is not None and body is not None:
                    boxes[c_nv.get("name", "")] = [_paragraph_text(p) for p in body.findall("a:p", _NS)]
            if slide.title is not None and boxes.get("QB title"):
                found[slide.title[0]] = "\n".join(x for x in boxes["QB title"] if x) or None
            body_paras = boxes.get("QB body") or []
            if slide.body and len(body_paras) == len(slide.body):
                for (uid, _text), translated in zip(slide.body, body_paras):
                    found[uid] = translated or None
            if slide.table is not None:
                tbl = root.find(".//a:tbl", _NS)
                if tbl is None:
                    continue
                grid = [
                    ["\n".join(x for x in (_paragraph_text(p) for p in tc.findall("a:txBody/a:p", _NS)) if x)
                     for tc in tr.findall("a:tc", _NS)]
                    for tr in tbl.findall("a:tr", _NS)
                ]
                for r, row in enumerate(slide.table):
                    for c, (uid, _text) in enumerate(row):
                        if uid is not None and r < len(grid) and c < len(grid[r]):
                            found[uid] = grid[r][c] or None
    return found


# ── plain text ───────────────────────────────────────────────────────────

_BLANK = re.compile(r"\n[ \t]*\n")


def _render_txt(doc, path: Path) -> None:
    path.write_text("\n\n".join(" ".join(u.text.split("\n")) for u in doc.units()) + "\n", encoding="utf-8")


def _extract_txt(doc, output: Path) -> dict[str, str | None]:
    units = doc.units()
    text = output.read_text(encoding="utf-8-sig").replace("\r\n", "\n").strip("\n")
    blocks = [b.strip() for b in _BLANK.split(text)]
    if len(blocks) != len(units):  # a translation broke the paragraph layout: positions mean nothing
        return {u.id: None for u in units}
    return {u.id: (b or None) for u, b in zip(units, blocks)}


# ── CAD drawing (DXF) ────────────────────────────────────────────────────


def _dxf_cells(doc) -> list[tuple[str, str, float, float, str | None]]:
    """(handle, text, x, y, unit id or None) for every non-empty cell."""
    out = []
    handle = 0x100
    for s, sheet in enumerate(doc.sheets):
        for ref in sorted(sheet.cells, key=lambda x: (_split_ref(x)[1], _split_ref(x)[0])):
            value = sheet.cells[ref]
            if value is None or str(value).strip() == "":
                continue
            col, row = _split_ref(ref)
            uid = f"s{s}!{ref}" if isinstance(value, str) else None
            out.append((f"{handle:X}", str(value), col * 60.0, -(s * 400.0) - row * 8.0, uid))
            handle += 1
    return out


def _pairs(*pairs) -> str:
    return "".join(f"{code}\n{value}\n" for code, value in pairs)


def _render_dxf(doc, path: Path) -> None:
    entities = []
    for handle, text, x, y, _uid in _dxf_cells(doc):
        entities += [
            (0, "TEXT"), (5, handle), (330, "1F"), (100, "AcDbEntity"), (8, "0"),
            (100, "AcDbText"), (10, f"{x:.1f}"), (20, f"{y:.1f}"), (30, "0"), (40, "2.5"),
            (1, " ".join(text.split("\n"))), (7, "Standard"), (100, "AcDbText"),
        ]
    drawing = _pairs(
        (0, "SECTION"), (2, "HEADER"),
        (9, "$ACADVER"), (1, "AC1032"),
        (9, "$DWGCODEPAGE"), (3, "ANSI_936"),
        (9, "$HANDSEED"), (5, "FFFF"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "TABLES"),
        (0, "TABLE"), (2, "STYLE"), (5, "3"), (330, "0"), (100, "AcDbSymbolTable"), (70, "1"),
        (0, "STYLE"), (5, "11"), (330, "3"), (100, "AcDbSymbolTableRecord"), (100, "AcDbTextStyleTableRecord"),
        (2, "Standard"), (70, "0"), (40, "0.0"), (41, "1.0"), (50, "0.0"), (71, "0"), (42, "2.5"),
        (3, "txt.shx"), (4, "gbcbig.shx"),
        (0, "ENDTAB"),
        (0, "ENDSEC"),
        (0, "SECTION"), (2, "BLOCKS"), (0, "ENDSEC"),
        (0, "SECTION"), (2, "ENTITIES"), *entities, (0, "ENDSEC"),
        (0, "EOF"),
    )
    path.write_text(drawing, encoding="utf-8")


_UNICODE_ESCAPE = re.compile(r"\\U\+([0-9A-Fa-f]{4})")
_MTEXT_CODE = re.compile(r"\\[ACFfHQTWpLlOoKk][^;\\{}]*;?|\\[LlOoKk]")


def _plain(text: str) -> str:
    text = _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = text.replace("\\P", "\n").replace("\\~", " ")
    text = _MTEXT_CODE.sub("", text)
    return text.replace("{", "").replace("}", "").strip()


def _extract_dxf(doc, output: Path) -> dict[str, str | None]:
    raw = output.read_bytes()
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        content = raw.decode("gb18030", errors="replace")
    lines = content.replace("\r\n", "\n").split("\n")
    texts: dict[str, str] = {}
    entity = handle = ""
    pieces: list[str] = []
    in_entities = False
    for i in range(0, len(lines) - 1, 2):
        code, value = lines[i].strip(), lines[i + 1]
        if code == "0":
            if entity in ("TEXT", "MTEXT") and handle:
                texts[handle.upper()] = _plain("".join(pieces))
            entity, handle, pieces = value.strip(), "", []
            continue
        if code == "2" and entity == "SECTION":
            in_entities = value.strip() == "ENTITIES"
        if not in_entities or entity not in ("TEXT", "MTEXT"):
            continue
        if code == "5":
            handle = value.strip()
        elif code in ("1", "3"):
            pieces.append(value)
    return {uid: (texts.get(handle) or None) for handle, _t, _x, _y, uid in _dxf_cells(doc) if uid is not None}


# ── PDF drawing (in place) ───────────────────────────────────────────────
#
# An Excel sample drawn as one large-format PDF page per sheet: each cell a line
# of text in its own slot of a grid, like the labels and schedule of a drawing.
# A page larger than Word can hold goes to the in-place route (core.pdf_routes),
# which erases each label and writes its translation in the same place; the
# translation is read back from the cell's slot.

_PDF_FONT = 10.0
_PDF_ROW = 34.0
_PDF_GAP = 60.0
_PDF_MARGIN = 72.0
#: A1 landscape: larger than any Word page (core.pdf_routes.exceeds_word_page).
_PDF_MIN_SIZE = (2384.0, 1684.0)


def _pdf_text(value) -> str:
    return " ".join(str(value).split())


def _pdf_font(text: str) -> str:
    """Helvetica holds Latin-1 only; Chinese, ≤, Ω and the like are drawn with the built-in CJK font."""
    return "helv" if all(ord(ch) <= 0xFF for ch in text) else "china-s"


def _pdf_width(text: str) -> float:
    import fitz

    return fitz.get_text_length(text, fontname=_pdf_font(text), fontsize=_PDF_FONT)


def _pdf_layout(doc) -> list[tuple[float, float, list[tuple[str, str | None, float, float, float]]]]:
    """Per sheet: (page width, page height, [(text, unit id, x, baseline y, slot width)])."""
    pages = []
    for s, sheet in enumerate(doc.sheets):
        cells = [(ref, sheet.cells[ref]) for ref in sheet.cells
                 if sheet.cells[ref] is not None and str(sheet.cells[ref]).strip()]
        widths: dict[int, float] = {}
        for ref, value in cells:
            col, _row = _split_ref(ref)
            # a translation may run longer than its source: room for twice the source
            widths[col] = max(widths.get(col, 0.0), 2 * _pdf_width(_pdf_text(value)), 120.0)
        lefts, x = {}, _PDF_MARGIN
        for col in sorted(widths):
            lefts[col] = x
            x += widths[col] + _PDF_GAP
        rows = max((_split_ref(ref)[1] for ref, _v in cells), default=1)
        width = max(_PDF_MIN_SIZE[0], x + _PDF_MARGIN)
        height = max(_PDF_MIN_SIZE[1], _PDF_MARGIN * 2 + rows * _PDF_ROW)
        items = []
        for ref, value in cells:
            col, row = _split_ref(ref)
            uid = f"s{s}!{ref}" if isinstance(value, str) else None
            items.append((_pdf_text(value), uid, lefts[col], _PDF_MARGIN + row * _PDF_ROW, widths[col]))
        pages.append((width, height, items))
    return pages


def _render_pdf(doc, path: Path) -> None:
    import fitz

    out = fitz.open()
    for width, height, items in _pdf_layout(doc):
        page = out.new_page(width=width, height=height)
        # a frame and a title block, as on a drawing
        page.draw_rect(fitz.Rect(36, 36, width - 36, height - 36), color=(0, 0, 0), width=1.5)
        page.draw_rect(fitz.Rect(width - 400, height - 140, width - 36, height - 36), color=(0, 0, 0), width=1)
        for text, _uid, x, y, _w in items:
            page.insert_text((x, y), text, fontsize=_PDF_FONT, fontname=_pdf_font(text))
    out.save(path, deflate=True)


def _extract_pdf(doc, output: Path) -> dict[str, str | None]:
    import fitz

    found: dict[str, str | None] = {}
    with fitz.open(output) as pdf:
        for page, (_w, _h, items) in zip(pdf, _pdf_layout(doc)):
            for _text, uid, x, y, slot in items:
                if uid is None:
                    continue
                clip = fitz.Rect(x - 4, y - _PDF_ROW + 8, x + slot + _PDF_GAP - 8, y + 8)
                lines = [line.strip() for line in page.get_text("text", clip=clip).splitlines() if line.strip()]
                joined = ""
                for line in lines:
                    cjk = joined and ord(joined[-1]) > 0x2E80 and ord(line[0]) > 0x2E80
                    joined = f"{joined}{'' if cjk or not joined else ' '}{line}"
                found[uid] = joined or None
    return found
