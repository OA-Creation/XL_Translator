"""双语译文段的格式：编号扁平化后的缩进、译文字符格式、页眉页脚文本框、Tab 编号条目。

样例是一份自造的法文合同。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.translation_filter import should_translate
from core.word_document import (
    extract_word_segments,
    extract_word_story_segments,
    normalize_docx_automatic_numbering,
    write_bilingual_docx,
)

W = nsdecls("w")
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
V = "urn:schemas-microsoft-com:vml"


def _add_numbering(doc) -> None:
    numbering = doc.part.numbering_part.element
    levels = (
        ("90", "", "Symbol"),
        ("92", "", "Wingdings"),
    )
    for index, (num_id, text, font) in enumerate(levels):
        numbering.insert(index, parse_xml(
            f'<w:abstractNum {W} w:abstractNumId="{num_id}">'
            f'<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="{text}"/>'
            '<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr>'
            f'<w:rPr><w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:hint="default"/></w:rPr></w:lvl>'
            '</w:abstractNum>'
        ))
        numbering.append(parse_xml(f'<w:num {W} w:numId="{num_id}"><w:abstractNumId w:val="{num_id}"/></w:num>'))
    doc.styles.element.append(parse_xml(
        f'<w:style {W} w:type="paragraph" w:styleId="Paragraphedeliste">'
        '<w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:ind w:left="708"/></w:pPr></w:style>'
    ))


def _body_add(doc, xml: str) -> None:
    doc.element.body[-1].addprevious(parse_xml(xml))


def _list_paragraph(num_id: str, text: str) -> str:
    return (
        f'<w:p {W}><w:pPr><w:pStyle w:val="Paragraphedeliste"/>'
        f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num_id}"/></w:numPr></w:pPr>'
        f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'
    )


def _textbox_run(paragraphs: str, *, cx: int = 3600000, cy: int = 1800000) -> str:
    return (
        f'<w:r {W} xmlns:mc="{MC}" xmlns:wps="{WPS}" xmlns:wp="{WP}" xmlns:a="{A}" xmlns:v="{V}">'
        '<mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>'
        '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" relativeHeight="1" '
        'behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
        '<wp:simplePos x="0" y="0"/><wp:positionH relativeFrom="margin"><wp:posOffset>0</wp:posOffset></wp:positionH>'
        '<wp:positionV relativeFrom="paragraph"><wp:posOffset>0</wp:posOffset></wp:positionV>'
        f'<wp:extent cx="{cx}" cy="{cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
        '<wp:docPr id="7" name="Zone de texte 7"/><wp:cNvGraphicFramePr/>'
        '<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
        f'<wps:wsp><wps:cNvSpPr txBox="1"/><wps:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/>'
        '</a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></wps:spPr>'
        f'<wps:txbx><w:txbxContent>{paragraphs}</w:txbxContent></wps:txbx>'
        '<wps:bodyPr wrap="square"><a:noAutofit/></wps:bodyPr></wps:wsp></a:graphicData></a:graphic>'
        '</wp:anchor></w:drawing></mc:Choice>'
        '<mc:Fallback><w:pict><v:rect style="width:283pt;height:141pt">'
        f'<v:textbox><w:txbxContent>{paragraphs}</w:txbxContent></v:textbox></v:rect></w:pict></mc:Fallback>'
        '</mc:AlternateContent></w:r>'
    )


def _ind(paragraph) -> dict[str, str]:
    ind = paragraph._p.find(f"{qn('w:pPr')}/{qn('w:ind')}")
    if ind is None:
        return {}
    return {key.split("}")[-1]: value for key, value in ind.attrib.items()}


def _following(paragraphs, text_start: str):
    for index, paragraph in enumerate(paragraphs):
        if paragraph.text.startswith(text_start):
            return paragraph, paragraphs[index + 1]
    raise AssertionError(f"没找到以 {text_start!r} 开头的段落")


class FlattenedListIndentTests(unittest.TestCase):
    def _translate(self, temp: Path, translations) -> Document:
        source = temp / "liste.docx"
        doc = Document()
        _add_numbering(doc)
        _body_add(doc, _list_paragraph("90", "Le maître d’ouvrage : la commune urbaine de Rabat ;"))
        _body_add(doc, _list_paragraph("92", "Le contrôle technique : un bureau agréé par l’État."))
        _body_add(doc, _list_paragraph("92", "Le laboratoire : un laboratoire public d’essais."))
        doc.save(source)
        normalized = normalize_docx_automatic_numbering(source, temp / "liste_norm.docx").path
        sources = {s.source for s in extract_word_segments(normalized, target_lang="zh", source_lang="fr")}
        self.assertEqual(
            sources,
            {
                "•\tLe maître d’ouvrage : la commune urbaine de Rabat ;",
                "✔\tLe contrôle technique : un bureau agréé par l’État.",
                "✔\tLe laboratoire : un laboratoire public d’essais.",
            },
        )
        out = write_bilingual_docx(
            source_path=normalized,
            output_dir=temp,
            translations=translations,
            target_lang="zh",
            source_lang="fr",
        )
        return Document(str(out))

    def test_flattened_list_keeps_level_indent_and_translation_lines_up(self) -> None:
        with TemporaryDirectory() as temp_dir:
            out = self._translate(
                Path(temp_dir),
                {
                    "•\tLe maître d’ouvrage : la commune urbaine de Rabat ;": "•\t业主：拉巴特市政府；",
                    "✔\tLe contrôle technique : un bureau agréé par l’État.": "✔\t技术监督：国家认可的机构。",
                    "✔\tLe laboratoire : un laboratoire public d’essais.": "实验室：一家公立检测实验室。",
                },
            )
            paragraphs = out.paragraphs
            source, translation = _following(paragraphs, "•\tLe maître")
            # 编号那一级的缩进写到了原文段上：符号在 360、正文在 720，和自动编号时一样。
            self.assertEqual(_ind(source), {"left": "720", "hanging": "360"})
            # 译文段同样缩进，带着编号的照样悬挂，两段的正文对在同一列。
            self.assertEqual(_ind(translation), {"left": "720", "hanging": "360"})
            self.assertEqual(translation.text, "•\t业主：拉巴特市政府；")

            # Wingdings 的勾换成了普通字符，不再是只有符号字体才画得出来的私用区码位。
            source, translation = _following(paragraphs, "✔\tLe contrôle")
            self.assertEqual(_ind(translation), {"left": "720", "hanging": "360"})

            # 译文没带编号：去掉悬挂，整段落在原文正文那一列（720），不缩回编号的位置。
            source, translation = _following(paragraphs, "✔\tLe laboratoire")
            self.assertEqual(_ind(source), {"left": "720", "hanging": "360"})
            self.assertEqual(_ind(translation), {"left": "720"})


class TranslationRunShapeTests(unittest.TestCase):
    def test_single_run_translation_keeps_highlight_font_and_color(self) -> None:
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            source = temp / "surligne.docx"
            doc = Document()
            _body_add(
                doc,
                f'<w:p {W}><w:r><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:cs="Arial"/><w:b/>'
                '<w:color w:val="C00000"/><w:sz w:val="22"/><w:highlight w:val="yellow"/></w:rPr>'
                '<w:t>Le titulaire doit fournir une caution définitive.</w:t></w:r></w:p>',
            )
            doc.save(source)
            out = write_bilingual_docx(
                source_path=source,
                output_dir=temp,
                translations={"Le titulaire doit fournir une caution définitive.": "承包商须提交履约保函。"},
                target_lang="zh",
                source_lang="fr",
            )
            _src, translation = _following(Document(str(out)).paragraphs, "Le titulaire")
            r_pr = translation.runs[0]._r.find(qn("w:rPr"))
            self.assertEqual(r_pr.find(qn("w:highlight")).get(qn("w:val")), "yellow")
            self.assertEqual(r_pr.find(qn("w:rFonts")).get(qn("w:ascii")), "Arial")
            self.assertEqual(r_pr.find(qn("w:color")).get(qn("w:val")), "C00000")
            self.assertIsNotNone(r_pr.find(qn("w:b")))

    def test_cjk_translation_drops_3d_bevel_but_keeps_fill_and_color(self) -> None:
        # 页眉艺术字「ROYAUME DU MAROC」：3D 倒角套到小字号中文上，Word 会在字上画出黑三角，
        # 只留描边又糊成粗黑（Mac 真 Word 对照实验）。中文译文去掉 3D 和描边，颜色、文字填充照旧；
        # 原文不动；西文译文不动。
        w14 = "http://schemas.microsoft.com/office/word/2010/wordml"
        effects = (
            '<w:b/><w:color w:val="8064A2" w:themeColor="accent4"/>'
            '<w14:textOutline w14:w="9525"><w14:solidFill><w14:srgbClr w14:val="000000"/></w14:solidFill></w14:textOutline>'
            '<w14:textFill><w14:solidFill><w14:schemeClr w14:val="accent4"/></w14:solidFill></w14:textFill>'
            '<w14:scene3d><w14:camera w14:prst="orthographicFront"/><w14:lightRig w14:rig="threePt" w14:dir="t"/></w14:scene3d>'
            '<w14:props3d w14:extrusionH="57150" w14:contourW="0" w14:prstMaterial="softEdge">'
            '<w14:bevelT w14:w="25400" w14:h="38100"/></w14:props3d>'
        )
        line = "ROYAUME DU MAROC ET SES REGIONS"
        for target, translated, kept in (("zh", "摩洛哥王国及其各大区", False), ("en", "KINGDOM OF MOROCCO AND ITS REGIONS", True)):
            with TemporaryDirectory() as temp_dir:
                temp = Path(temp_dir)
                source = temp / "wordart.docx"
                doc = Document()
                _body_add(
                    doc,
                    f'<w:p {W} xmlns:w14="{w14}"><w:r><w:rPr>{effects}</w:rPr><w:t>{line}</w:t></w:r></w:p>',
                )
                doc.save(source)
                out = write_bilingual_docx(
                    source_path=source,
                    output_dir=temp,
                    translations={line: translated},
                    target_lang=target,
                    source_lang="fr",
                )
                src, translation = _following(Document(str(out)).paragraphs, "ROYAUME")
                r_pr = translation.runs[0]._r.find(qn("w:rPr"))
                self.assertEqual(r_pr.find(f"{{{w14}}}props3d") is not None, kept, target)
                self.assertEqual(r_pr.find(f"{{{w14}}}scene3d") is not None, kept, target)
                self.assertEqual(r_pr.find(f"{{{w14}}}textOutline") is not None, kept, target)
                self.assertIsNotNone(r_pr.find(f"{{{w14}}}textFill"))
                self.assertEqual(r_pr.find(qn("w:color")).get(qn("w:val")), "8064A2")
                self.assertIsNotNone(src.runs[0]._r.find(f"{qn('w:rPr')}/{{{w14}}}props3d"))

    def test_paragraph_mark_color_does_not_leak_into_translation(self) -> None:
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            source = temp / "couverture.docx"
            doc = Document()
            box = (
                f'<w:p {W}><w:pPr><w:rPr><w:color w:val="FFFFFF"/></w:rPr></w:pPr>'
                '<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">MARCHÉ DE TRAVAUX </w:t></w:r>'
                '<w:r><w:rPr><w:b/><w:sz w:val="28"/></w:rPr><w:t>N° 12</w:t></w:r></w:p>'
            )
            holder = parse_xml(f'<w:p {W}/>')
            holder.append(parse_xml(_textbox_run(box)))
            doc.element.body[-1].addprevious(holder)
            doc.save(source)
            out = write_bilingual_docx(
                source_path=source,
                output_dir=temp,
                translations={"MARCHÉ DE TRAVAUX N° 12": "工程合同 第 12 号"},
                target_lang="zh",
                source_lang="fr",
            )
            body = Document(str(out)).element.body
            runs = [
                r for r in body.iter(qn("w:r"))
                if "".join(t.text or "" for t in r.iter(qn("w:t"))) == "工程合同 第 12 号"
            ]
            self.assertTrue(runs)
            for run in runs:
                # 段落标记的白色只管段尾符；原文文字 run 没写颜色，译文也不该是白字。
                self.assertIsNone(run.find(f"{qn('w:rPr')}/{qn('w:color')}"))
                self.assertIsNotNone(run.find(f"{qn('w:rPr')}/{qn('w:b')}"))


class HeaderTextboxTests(unittest.TestCase):
    def _build(self, path: Path) -> None:
        doc = Document()
        doc.add_paragraph("Le présent marché a pour objet des travaux.")
        header = doc.sections[0].header
        box = f'<w:p {W}><w:r><w:t>ROYAUME DU MAROC</w:t></w:r></w:p>'
        header.paragraphs[0]._p.append(parse_xml(_textbox_run(box)))
        doc.save(path)

    def test_header_textbox_follows_header_switch(self) -> None:
        translations = {
            "Le présent marché a pour objet des travaux.": "本合同的标的为工程施工。",
            "ROYAUME DU MAROC": "摩洛哥王国",
        }
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            source = temp / "entete.docx"
            self._build(source)
            on = {
                s.source
                for s in extract_word_segments(
                    source, target_lang="zh", source_lang="fr", include_headers_footers=True
                )
            }
            off = {s.source for s in extract_word_segments(source, target_lang="zh", source_lang="fr")}
            self.assertIn("ROYAUME DU MAROC", on)
            self.assertNotIn("ROYAUME DU MAROC", off)

            for switch, expected in ((True, True), (False, False)):
                out = write_bilingual_docx(
                    source_path=source,
                    output_dir=temp / str(switch),
                    translations=translations,
                    target_lang="zh",
                    source_lang="fr",
                    translate_headers_footers=switch,
                )
                header_xml = Document(str(out)).sections[0].header._element.xml
                self.assertEqual("摩洛哥王国" in header_xml, expected)
                if expected:
                    # 给旧版 Word / WPS 看的 VML 备份也同步了译文。
                    fallback = header_xml.split("<mc:Fallback>")[1]
                    self.assertIn("摩洛哥王国", fallback)


class SmallTextboxSameLineTests(unittest.TestCase):
    def _run(self, temp: Path, *, cy: int) -> list[str]:
        source = temp / f"roles_{cy}.docx"
        doc = Document()
        box = f'<w:p {W}><w:r><w:rPr><w:sz w:val="22"/></w:rPr><w:t>Maître d’ouvrage</w:t></w:r></w:p>'
        holder = parse_xml(f'<w:p {W}/>')
        holder.append(parse_xml(_textbox_run(box, cx=2700000, cy=cy)))
        doc.element.body[-1].addprevious(holder)
        doc.save(source)
        out = write_bilingual_docx(
            source_path=source,
            output_dir=temp / str(cy),
            translations={"Maître d’ouvrage": "业主"},
            target_lang="zh",
            source_lang="fr",
        )
        body = Document(str(out)).element.body
        choice = next(body.iter(f"{{{MC}}}Choice"))
        box_el = next(choice.iter(qn("w:txbxContent")))
        texts = ["".join(t.text or "" for t in p.iter(qn("w:t"))) for p in box_el.iter(qn("w:p"))]
        sizes = {sz.get(qn("w:val")) for sz in box_el.iter(qn("w:sz"))}
        fallback = next(body.iter(f"{{{MC}}}Fallback"))
        self.assertIn("业主", "".join(t.text or "" for t in fallback.iter(qn("w:t"))))
        # 再补译一遍：同一行括号里已有译文的段落不算没译。
        self.assertEqual(extract_word_story_segments(out, target_lang="zh", source_lang="fr"), [])
        return texts + sorted(sizes)

    def test_small_fixed_box_joins_translation_on_same_line_without_shrinking(self) -> None:
        with TemporaryDirectory() as temp_dir:
            # 一行高的小框：另起一段放不下，改成同一行「原文（译文）」，字号不动。
            self.assertEqual(self._run(Path(temp_dir), cy=480000), ["Maître d’ouvrage（业主）", "22"])

    def test_box_with_room_keeps_translation_paragraph(self) -> None:
        with TemporaryDirectory() as temp_dir:
            self.assertEqual(self._run(Path(temp_dir), cy=1800000), ["Maître d’ouvrage", "业主", "22"])


class CoverBoxTests(unittest.TestCase):
    """按法文合同封面上几个框的真实尺寸还原（2026-12 Mac 实测，文字是通用词或 x）。"""

    def _write(self, temp: Path, name: str, paragraphs: str, *, cx: int, cy: int, translations: dict):
        source = temp / f"{name}.docx"
        doc = Document()
        holder = parse_xml(f'<w:p {W}/>')
        holder.append(parse_xml(_textbox_run(paragraphs, cx=cx, cy=cy)))
        doc.element.body[-1].addprevious(holder)
        doc.save(source)
        issues: list[dict] = []
        out = write_bilingual_docx(
            source_path=source,
            output_dir=temp / name,
            translations=translations,
            target_lang="zh",
            source_lang="fr",
            issue_callback=issues.append,
        )
        choice = next(Document(str(out)).element.body.iter(f"{{{MC}}}Choice"))
        box = next(choice.iter(qn("w:txbxContent")))
        texts = ["".join(t.text or "" for t in p.iter(qn("w:t"))) for p in box.iter(qn("w:p"))]
        sizes = {int(sz.get(qn("w:val"))) for r in box.iter(qn("w:r")) for sz in r.iter(qn("w:sz"))}
        return texts, sizes, issues

    def test_one_line_box_keeps_two_lines_when_same_line_saves_nothing(self) -> None:
        # 468 × 30 磅、一行 14 磅的框，后面还有个看不见的空段。同一行和另起一段都要缩到 6 成，
        # 同一行更长、会越过框旁的装饰竖条，所以照旧另起一段：原文一行、中文一行（maple
        # 2026-12-01 选「两行，都在横条里」）。真 Word 里两行放得下，不报「放不下」。
        line = "MAITRE D’OUVRAGE : xxxxxxx xxxxxx xxxxxxxxxx xxxxxx"
        rpr = '<w:rPr><w:sz w:val="28"/></w:rPr>'
        spacing = '<w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>'
        paragraphs = (
            f'<w:p {W}><w:pPr>{spacing}<w:jc w:val="center"/></w:pPr><w:r>{rpr}<w:t>{line}</w:t></w:r></w:p>'
            f'<w:p {W}><w:pPr>{spacing}<w:jc w:val="center"/>{rpr}</w:pPr></w:p>'
        )
        with TemporaryDirectory() as temp_dir:
            texts, sizes, issues = self._write(
                Path(temp_dir), "maitre", paragraphs, cx=5946140, cy=381635,
                translations={line: "建设单位：xxxxxxx xxxxxx xxxxxxxxxx xxxxxx"},
            )
        self.assertEqual(texts, [line, "建设单位：xxxxxxx xxxxxx xxxxxxxxxx xxxxxx", ""])
        self.assertEqual(issues, [])
        self.assertTrue(all(17 <= size <= 28 for size in sizes), sizes)

    def test_short_role_line_stays_on_one_line_at_full_size(self) -> None:
        # 同样大小的 ARCHITECTE 框：原文短，同一行不用缩字就在框宽以内，就写同一行、原字号。
        # 框后面的色条比框窄、框放偏了，是原文件的事，不为它缩成两行小字（maple 2026-12-01）。
        line = "ARCHITECTE : xxxxx xxxxxxxx"
        rpr = '<w:rPr><w:sz w:val="28"/></w:rPr>'
        spacing = '<w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>'
        paragraphs = (
            f'<w:p {W}><w:pPr>{spacing}<w:jc w:val="center"/></w:pPr><w:r>{rpr}<w:t>{line}</w:t></w:r></w:p>'
            f'<w:p {W}><w:pPr>{spacing}<w:jc w:val="center"/>{rpr}</w:pPr></w:p>'
        )
        with TemporaryDirectory() as temp_dir:
            texts, sizes, issues = self._write(
                Path(temp_dir), "architecte", paragraphs, cx=5946140, cy=381635,
                translations={line: "建筑师：xxxxx xxxxxxxx"},
            )
        self.assertEqual(texts, [f"{line}（建筑师：xxxxx xxxxxxxx）", ""])
        self.assertEqual(issues, [])
        self.assertEqual(sizes, {28})

    def test_last_paragraph_space_after_does_not_count_as_overflow(self) -> None:
        # 同一个一行高的框，段后 10 磅、1.15 倍行距（Word 默认正文样式也有段后）：另起一段缩到底
        # 也放不下，接在同一行；段后只是框底空白，不算超出、不报放不下。
        line = "MAITRE D’OUVRAGE : xxxxxxx xxxxxx xxxxxxxxxx xxxxxx"
        spacing = '<w:spacing w:before="0" w:after="200" w:line="276" w:lineRule="auto"/>'
        paragraphs = f'<w:p {W}><w:pPr>{spacing}</w:pPr><w:r><w:rPr><w:sz w:val="28"/></w:rPr><w:t>{line}</w:t></w:r></w:p>'
        with TemporaryDirectory() as temp_dir:
            texts, sizes, issues = self._write(
                Path(temp_dir), "after", paragraphs, cx=5946140, cy=381635,
                translations={line: "建设单位：xxxxxxx xxxxxx xxxxxxxxxx xxxxxx"},
            )
        self.assertEqual(texts, [f"{line}（建设单位：xxxxxxx xxxxxx xxxxxxxxxx xxxxxx）"])
        self.assertEqual(issues, [])
        self.assertTrue(all(17 <= size <= 28 for size in sizes), sizes)

    def test_full_footer_box_keeps_translation_visible(self) -> None:
        # 471 × 35 磅、24 磅一行就塞满的框：以前另起一段、缩到下限还被裁掉；现在同一行、缩一点。
        line = "Cahier des Prescriptions Spéciales"
        # 那份文档的段距：docDefaults 没写，Normal 段前 3 磅、单倍行距。
        spacing = '<w:pPr><w:spacing w:before="60" w:after="0" w:line="240" w:lineRule="auto"/></w:pPr>'
        paragraphs = f'<w:p {W}>{spacing}<w:r><w:rPr><w:sz w:val="48"/></w:rPr><w:t>{line}</w:t></w:r></w:p>'
        with TemporaryDirectory() as temp_dir:
            texts, sizes, issues = self._write(
                Path(temp_dir), "cahier", paragraphs, cx=5986780, cy=445135,
                translations={line: "专用条款"},
            )
        self.assertEqual(texts, [f"{line}（专用条款）"])
        self.assertEqual(issues, [])
        self.assertTrue(all(29 <= size < 48 for size in sizes), sizes)


class TimeFieldTests(unittest.TestCase):
    def test_paragraph_with_auto_date_field_is_not_translated(self) -> None:
        with TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "date.docx"
            doc = Document()
            _body_add(
                doc,
                f'<w:p {W}><w:r><w:t xml:space="preserve">Fait à Rabat, le </w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                '<w:r><w:instrText xml:space="preserve"> TIME \\@ "d MMMM yyyy" </w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>1 December 2026</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>',
            )
            doc.add_paragraph("Le présent marché a pour objet des travaux.")
            doc.save(source)
            sources = {s.source for s in extract_word_segments(source, target_lang="zh", source_lang="fr")}
            self.assertEqual(sources, {"Le présent marché a pour objet des travaux."})


class TabNumberedItemTests(unittest.TestCase):
    def test_short_item_after_tab_is_translated(self) -> None:
        for text in ("10.\tGénéralités", "12.\tLitiges"):
            self.assertTrue(should_translate(text, target_lang="zh", source_lang="fr"), text)
        # 型号代码照旧不送
        self.assertFalse(should_translate("A3B12", target_lang="zh", source_lang="fr"))


if __name__ == "__main__":
    unittest.main()


def _logo_run(x_emu: int) -> str:
    """锚在段落里的一个浮动小图形（代替页眉里的 logo 图片），水平位置相对页面。"""
    return (
        f'<w:r {W} xmlns:wp="{WP}" xmlns:a="{A}" xmlns:wps="{WPS}"><w:drawing>'
        '<wp:anchor distT="0" distB="0" distL="114300" distR="114300" simplePos="0" relativeHeight="1" '
        'behindDoc="1" locked="0" layoutInCell="1" allowOverlap="1"><wp:simplePos x="0" y="0"/>'
        f'<wp:positionH relativeFrom="page"><wp:posOffset>{x_emu}</wp:posOffset></wp:positionH>'
        '<wp:positionV relativeFrom="paragraph"><wp:posOffset>-109855</wp:posOffset></wp:positionV>'
        '<wp:extent cx="895350" cy="452120"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
        f'<wp:docPr id="{x_emu % 1000 + 50}" name="logo"/><wp:cNvGraphicFramePr/><a:graphic><a:graphicData '
        'uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:wsp><wps:cNvSpPr/>'
        '<wps:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="895350" cy="452120"/></a:xfrm>'
        '<a:prstGeom prst="ellipse"><a:avLst/></a:prstGeom></wps:spPr><wps:bodyPr/></wps:wsp>'
        '</a:graphicData></a:graphic></wp:anchor></w:drawing></w:r>'
    )


class HeaderLogoTests(unittest.TestCase):
    """页眉：原文夹在左右两个 logo 中间（位置按 Word 的排法算）。"""

    LINE = "TRAVAUX DE CONSTRUCTION D'UNE UNITÉ DE DÉMONSTRATION DE PANNEAUX ISOLANTS POUR ÉCOLES"
    ZH = "学校保温板材示范厂房建设工程"

    def _header_texts(self, temp: Path, *, logos: bool) -> list[str]:
        from docx.shared import Pt

        source = temp / f"logos_{logos}.docx"
        doc = Document()
        section = doc.sections[0]
        section.page_width, section.left_margin, section.right_margin = Pt(595.3), Pt(70.9), Pt(70.9)
        doc.add_paragraph("Le présent marché a pour objet des travaux.")
        header = section.header
        p = header.paragraphs[0]._p
        p.append(parse_xml(f'<w:pPr {W}><w:jc w:val="center"/></w:pPr>'))
        if logos:
            p.append(parse_xml(_logo_run(415290)))
            p.append(parse_xml(_logo_run(6297295)))
        p.append(parse_xml(f'<w:r {W}><w:rPr><w:b/><w:sz w:val="16"/></w:rPr><w:t>{self.LINE}</w:t></w:r>'))
        doc.save(source)
        out = write_bilingual_docx(
            source_path=source,
            output_dir=temp / str(logos),
            translations={self.LINE: self.ZH, "Le présent marché a pour objet des travaux.": "本合同的标的为工程施工。"},
            target_lang="zh",
            source_lang="fr",
            translate_headers_footers=True,
        )
        return [p.text for p in Document(str(out)).sections[0].header.paragraphs]

    def test_translation_takes_own_line_when_joined_line_would_hit_logos(self) -> None:
        with TemporaryDirectory() as temp_dir:
            texts = self._header_texts(Path(temp_dir), logos=True)
        self.assertEqual(texts[:2], [self.LINE, self.ZH])

    def test_translation_stays_on_same_line_without_logos(self) -> None:
        with TemporaryDirectory() as temp_dir:
            texts = self._header_texts(Path(temp_dir), logos=False)
        self.assertEqual(texts[0], f"{self.LINE} / {self.ZH}")
