"""PDF 原位替换：「20 à 25%」这类夹着连接短词的行、折成两行的大写问句标题（RTCM 翻译示例 12-07）。"""
from core.pdf_vector import extract
from core.pdf_vector.classify import classify


def _native(text, box):
    return {"source_text": text, "display_box": box, "display_rotation": 0, "ocr_score": None,
            "source_passes": ["x"], "clipped": False, "origin": "native"}


def test_range_word_between_numbers_is_translated_when_switched_on(monkeypatch):
    rows = ["20 à 25%", "CL08. à CL11.", "5 à 10%"]
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_RANGE_WORDS", "0")
    for text in rows:  # switch off: kept as a code, as before
        assert classify({"source_text": text, "origin": "native"}, 0.45, "fr") == ("keep_source", "retained_identifier")
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_RANGE_WORDS", "1")
    for text in rows:
        assert classify({"source_text": text, "origin": "native"}, 0.45, "fr") == ("translate", "candidate"), text
    assert classify({"source_text": "5 to 10 mm", "origin": "native"}, 0.45, "en")[0] == "translate"
    assert classify({"source_text": "5 to 10 mm", "origin": "native"}, 0.45, "auto")[0] == "translate"


def test_range_word_leaves_codes_alone(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_RANGE_WORDS", "1")
    for text in ("HA12 à", "à 25%", "R+1", "DN50", "e 25", "5 to 10 mm"):  # no number on both sides / not French
        assert classify({"source_text": text, "origin": "native"}, 0.45, "fr")[0] == "keep_source", text
    # OCR reads keep their own checks
    assert classify({"source_text": "20 à 25%", "origin": "ocr", "ocr_score": 0.99}, 0.45, "fr")[0] == "keep_source"


def test_question_heading_over_two_lines_joins_when_switched_on(monkeypatch):
    rows = [_native("QUI FAIT", [306, 35, 370, 50]), _native("QUOI ?", [306, 52, 358, 67])]
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_QUESTION_HEADING", "0")
    assert len(extract.group_paragraphs(rows, [], [])) == 2  # switch off: as before
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_QUESTION_HEADING", "1")
    out = extract.group_paragraphs(rows, [], [])
    assert [o["source_text"] for o in out] == ["QUI FAIT QUOI ?"]
    rows = [_native("COMMENT S'APPLIQUE", [585, 35, 760, 50]), _native("LE RTCM ?", [585, 52, 670, 67])]
    assert [o["source_text"] for o in extract.group_paragraphs(rows, [], [])] == ["COMMENT S'APPLIQUE LE RTCM ?"]


def test_question_heading_needs_capitals_and_a_question(monkeypatch):
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_INPLACE_QUESTION_HEADING", "1")
    for first, second in (("PLAN DE MASSE", "COUPE A-A"), ("Remarques", "Pourquoi ?"), ("QUOI ?", "POURQUOI ?")):
        rows = [_native(first, [306, 35, 420, 50]), _native(second, [306, 52, 420, 67])]
        assert len(extract.group_paragraphs(rows, [], [])) == 2, (first, second)


def test_url_gaps_survive_babeldoc_when_switched_on(monkeypatch):
    # RTCM 封面：三行网址被 BabelDOC 并成一段，排中文时普通空格被丢掉、连成一串
    from core.babeldoc_component import URL_GAP, keep_url_gaps

    text = ("<style id='1'>法国环境与能源管理署（ADEME）：</style><style id='3'>www.youtube.com/watch?v</style>{v5}"
            "<style id='6'>MOELYi5-G7Y www.ademe.fr www.supertaqa.ma</style>")
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_REFLOW_URL_GAPS", "0")
    assert keep_url_gaps(text, "zh") == text  # switch off: as before
    monkeypatch.setenv("TRANSLATOR_SWITCH_PDF_REFLOW_URL_GAPS", "1")
    assert keep_url_gaps(text, "zh") == text.replace("G7Y www.ademe.fr www.", f"G7Y{URL_GAP}www.ademe.fr{URL_GAP}www.")
    assert keep_url_gaps(text, "fr") == text            # Latin targets keep their spaces
    for same in ("详见 www.amee.ma 网站", "Agence Marocaine pour l’Efficacité", "Fig. 1 and e.g. this one",
                 "<style id='2'>www.amee.ma</style>"):
        assert keep_url_gaps(same, "zh") == same, same
    assert keep_url_gaps("info@amee.ma www.amee.ma", "ja") == f"info@amee.ma{URL_GAP}www.amee.ma"
