"""PDF 原位替换：目录的条目不再接成一段，以虚词结尾的条目接上缩进的下一行，看图读字的 HTML 转义还原（事项 178）。

几何按一份英文版规范目录扫描页的识别结果（标题和引导点识别成两截），文字是合成的。"""
from core.formats.pdf.pdf_page_text_list import _unescape_reading
from core.formats.pdf.pdf_vector import extract

SWITCH = "TRANSLATOR_SWITCH_PDF_INPLACE_TOC_ENTRIES"


def _ocr(text, box):
    return {"origin": "ocr", "source_text": text, "display_box": box, "display_rotation": 0, "words": None,
            "ocr_score": 0.95, "source_passes": ["ppocr_h"], "clipped": False, "engine": "ppocr"}


def _contents_page():
    return [
        _ocr("1 General Clauses", [150, 193, 276, 211]), _ocr("...................... 1", [284, 193, 729, 211]),
        _ocr("2 Terms", [149, 223, 242, 241]), _ocr("...................... 2", [250, 223, 724, 241]),
        _ocr("3 Basic Rules", [150, 254, 283, 272]), _ocr("...................... 4", [291, 254, 728, 272]),
        _ocr("4 Moulds", [150, 284, 218, 302]), _ocr("...................... 6", [227, 284, 727, 302]),
        _ocr("4. 1 General Rules", [171, 315, 333, 333]), _ocr("...................... 6", [342, 315, 724, 333]),
        _ocr("4.2 Mould Erection", [171, 345, 332, 363]), _ocr("...................... 6", [340, 345, 725, 363]),
        _ocr("5 Steel Bars", [151, 375, 245, 393]), _ocr("...................... 11", [253, 375, 724, 393]),
        _ocr("5. 1 General Rules", [171, 406, 330, 424]), _ocr("...................... 11", [338, 406, 724, 424]),
        _ocr("5.2 Raw Stock", [171, 436, 250, 454]), _ocr("...................... 11", [258, 436, 725, 454]),
        _ocr("5.3 Steel Bar Bending", [171, 467, 364, 485]), _ocr("...................... 13", [373, 467, 725, 485]),
    ]


def _texts(rows):
    return [r["source_text"] for r in rows if r.get("line_texts")]


def test_numbered_contents_entries_stay_apart_by_default(monkeypatch):
    monkeypatch.setenv(SWITCH, "0")
    # before: the title cut off from its leader looks like a full line and swallows the next entry
    assert _texts(extract.group_paragraphs(_contents_page(), [], [])) == ["4. 1 General Rules 4.2 Mould Erection"]
    monkeypatch.delenv(SWITCH, raising=False)
    assert _texts(extract.group_paragraphs(_contents_page(), [], [])) == []


def test_entry_ending_in_a_function_word_takes_its_indented_next_line(monkeypatch):
    rows = [
        _ocr("Appendix A Record of Site Checks", [50, 316, 369, 334]), _ocr("........ 49", [377, 316, 622, 334]),
        _ocr("Appendix B Load Testing of", [50, 347, 525, 365]),
        _ocr("Precast Members", [175, 375, 290, 393]), _ocr("........ 52", [298, 375, 622, 393]),
    ]
    monkeypatch.setenv(SWITCH, "0")
    assert _texts(extract.group_paragraphs(rows, [], [])) == []
    monkeypatch.delenv(SWITCH, raising=False)
    assert _texts(extract.group_paragraphs(rows, [], [])) == ["Appendix B Load Testing of Precast Members"]


def test_entry_starts_only_between_entries():
    assert extract.entry_starts("6.4 Post Tensioning", "6.5 Grouting and Sealing")
    assert extract.entry_starts("6.4 Post Tensioning", "6. 5 Grouting")
    assert extract.entry_starts("Appendix A Records", "Appendix B Load Testing of")
    assert extract.entry_starts("9 Precast Work ........ 39", "9-2 Precast Member")
    assert extract.entry_starts("4 Moulds", "4.1 General Rules")
    # prose that only happens to start a line with a number goes on as before
    assert not extract.entry_starts("the slab is cast in two pours of", "3.5 m each, with a joint")
    assert not extract.entry_starts("6.4 Post Tensioning", "and Pre-tensioning")


def test_html_entities_from_the_box_reader_are_undone(monkeypatch):
    monkeypatch.setenv(SWITCH, "0")
    assert _unescape_reading("Core Method ......&nbsp;61", "Core Method ...... 61") == "Core Method ......&nbsp;61"
    monkeypatch.delenv(SWITCH, raising=False)
    assert _unescape_reading("Core Method ......&nbsp;61", "Core Method ...... 61") == "Core Method ...... 61"
    assert _unescape_reading("A &amp; B", "A & B") == "A & B"
    # the local reading had it too: printed on the page, keep it
    assert _unescape_reading("see &amp; note", "see &amp; note") == "see &amp; note"
    assert _unescape_reading("R&D 5", "R&D 5") == "R&D 5"
