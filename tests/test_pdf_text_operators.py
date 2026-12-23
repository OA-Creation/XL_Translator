"""涂字时不误删没译的原文：``'`` 和 ``"`` 命令写的字（core/formats/pdf/pdf_text_operators.py）。"""

import time
import zlib

import pytest

from core.formats.pdf import pdf_text_operators
from core.formats.pdf.pdf_text_operators import keep_text_when_redacting, rewrite

pymupdf = pytest.importorskip("pymupdf")

QUOTES = b"""BT /helv 12 Tf 30 TL 60 700 Td
(first line) '
2 0.5 (second \\(odd\\) line) "
<7468697264> ' % it's a comment
[(for) -20 (th)] TJ
ET"""
PLAIN = b"BT /helv 12 Tf 30 TL 60 700 Td (it's \"plain\") Tj T* (next) Tj ET"


def make(content=QUOTES, *, form=False, split=False, rotation=0):
    doc = pymupdf.open()
    page = doc.new_page(width=400, height=800)
    page.insert_text((60, 760), "seed")
    font = next(f[0] for f in page.get_fonts())
    if form:
        xobj = doc.get_new_xref()
        doc.update_object(xobj, "<</Type/XObject/Subtype/Form/BBox[0 0 400 800]"
                                f"/Resources<</Font<</helv {font} 0 R>>>>>>")
        doc.update_stream(xobj, content, new=True)
        doc.xref_set_key(page.xref, "Resources", f"<</XObject<</X1 {xobj} 0 R>>>>")
        content = b"q /X1 Do Q"
    parts = [content]
    if split:  # 参数在前一段，命令在后一段
        at = content.index(b"'")
        parts = [content[:at], content[at:]]
    refs = []
    for part in parts:
        xref = doc.get_new_xref()
        doc.update_object(xref, "<<>>")
        doc.update_stream(xref, part, new=True)
        refs.append(f"{xref} 0 R")
    doc.xref_set_key(page.xref, "Contents", f"[{' '.join(refs)}]")
    page.set_rotation(rotation)
    return pymupdf.open(stream=doc.tobytes(), filetype="pdf")


def words(page):
    return [w[4] for w in page.get_text("words")]


def redact(page, word):
    box = next(w[:4] for w in page.get_text("words") if w[4] == word)
    page.add_redact_annot(pymupdf.Rect(box), fill=False)
    page.apply_redactions(images=0, graphics=0, text=0)


@pytest.mark.parametrize("kind", [{}, {"form": True}, {"split": True}, {"rotation": 90}, {"rotation": 270}])
def test_only_the_redacted_word_goes(kind):
    page = make(**kind)[0]
    before = words(page)
    assert before[:2] == ["first", "line"] and "third" in "".join(before)
    assert keep_text_when_redacting(page)
    assert words(page) == before
    redact(page, "first")
    assert words(page) == before[1:]
    assert not keep_text_when_redacting(page)


def test_line_only_redaction_keeps_the_text_too():
    page = make()[0]
    before = words(page)
    keep_text_when_redacting(page)
    page.add_redact_annot(pymupdf.Rect(0, 0, 5, 5), fill=False)
    page.apply_redactions(images=0, graphics=1, text=1)
    assert words(page) == before


def test_encrypted_page():
    data = make().tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    doc = pymupdf.open(stream=data, filetype="pdf")
    assert doc.authenticate("u")
    before = words(doc[0])
    assert keep_text_when_redacting(doc[0])
    redact(doc[0], "first")
    assert words(doc[0]) == before[1:]


def test_form_fields_and_annotations_survive():
    doc = make()
    page = doc[0]
    widget = pymupdf.Widget()
    widget.field_name, widget.field_type = "name", pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_value, widget.rect = "it's kept", pymupdf.Rect(200, 300, 300, 320)
    page.add_widget(widget)
    page.add_text_annot((300, 400), "a note's text")
    page = doc.reload_page(page)
    assert keep_text_when_redacting(page)
    redact(page, "first")
    assert [w.field_value for w in page.widgets()] == ["it's kept"]
    assert [a.info["content"] for a in page.annots()] == ["a note's text"]
    assert "third" in " ".join(words(page))


@pytest.mark.parametrize("kind", [{}, {"form": True}])
def test_other_pages_are_not_touched(kind):
    doc = make(PLAIN, **kind)
    before = doc.tobytes(no_new_id=True)
    assert not keep_text_when_redacting(doc[0])
    assert doc.tobytes(no_new_id=True) == before


def test_shared_content_leaves_the_other_page_alone():
    doc = make()
    other = doc.new_page(width=400, height=800)
    for key in ("Contents", "Resources"):
        doc.xref_set_key(other.xref, key, doc.xref_get_key(doc[0].xref, key)[1])
    raw = doc[1].read_contents()
    assert keep_text_when_redacting(doc[0])
    assert doc[1].read_contents() == raw


@pytest.mark.parametrize("kind", [{}, {"form": True}])
def test_restores_the_page_when_the_text_would_change(monkeypatch, kind):
    doc = make(**kind)
    page = doc[0]
    raw, before = page.read_contents(), words(page)
    streams = [doc.xref_stream(x[0]) for x in page.get_xobjects()]
    monkeypatch.setattr(pdf_text_operators, "rewrite", lambda data: data.replace(b"first line", b"other"))
    assert not keep_text_when_redacting(page)
    assert (page.read_contents(), words(page)) == (raw, before)
    assert [doc.xref_stream(x[0]) for x in page.get_xobjects()] == streams


LINES = b"BT /helv 12 Tf 30 TL 60 700 Td (alpha one) '\n(beta two) '\n(gamma three) ' ET"


def with_forms(forms, names):
    """页面依次画 names 里的表单。forms：名字 → (内容, 用到的表单)。"""
    doc = pymupdf.open(stream=make(PLAIN).tobytes(), filetype="pdf")
    font = doc[0].get_fonts()[0][0]
    xrefs = {name: doc.get_new_xref() for name in forms}
    link = lambda used: " ".join(f"/{name} {xrefs[name]} 0 R" for name in used)  # noqa: E731
    for name, (content, used) in forms.items():
        doc.update_object(xrefs[name], "<</Type/XObject/Subtype/Form/BBox[0 0 400 800]"
                          f"/Resources<</Font<</helv {font} 0 R>>/XObject<<{link(used)}>>>>>>")
        doc.update_stream(xrefs[name], content, new=True)
    doc.xref_set_key(doc[0].xref, "Resources", f"<</XObject<<{link(names)}>>>>")
    doc.update_stream(doc[0].get_contents()[0], " ".join(f"/{name} Do" for name in names).encode())
    return pymupdf.open(stream=doc.tobytes(), filetype="pdf"), xrefs


@pytest.mark.parametrize("restore", [False, True])
def test_form_with_decode_parameters_stays_readable(monkeypatch, restore):
    doc, xrefs = with_forms({"X": (LINES + b" 0 0 1 rg 60 300 20 20 re f", [])}, ["X"])
    raw = doc.xref_stream(xrefs["X"])
    raw += b" " * (-len(raw) % 4)
    rows = b"".join(b"\0" + raw[i:i + 4] for i in range(0, len(raw), 4))
    doc.update_stream(xrefs["X"], zlib.compress(rows), compress=0)
    doc.xref_set_key(xrefs["X"], "Filter", "/FlateDecode")
    doc.xref_set_key(xrefs["X"], "DecodeParms", "<</Predictor 12/Columns 4>>")
    doc = pymupdf.open(stream=doc.tobytes(), filetype="pdf")
    page = doc[0]
    assert words(page) == ["alpha", "one", "beta", "two", "gamma", "three"]
    if restore:
        monkeypatch.setattr(pdf_text_operators, "rewrite", lambda data: data.replace(b"alpha", b"other"))
    assert keep_text_when_redacting(page) is not restore
    assert words(page) == ["alpha", "one", "beta", "two", "gamma", "three"]
    assert len(page.get_drawings()) == 1
    if not restore:
        redact(page, "alpha")
        assert words(page) == ["one", "beta", "two", "gamma", "three"] and len(page.get_drawings()) == 1


@pytest.mark.parametrize("content", [
    LINES.replace(b" '", b"'").replace(b"\n", b"").replace(b"Td (", b"Td("),
    LINES.replace(b"(alpha one) '", b"0 (alpha one) '").replace(b"(beta", b"(unused) (beta"),
    LINES.replace(b"(beta", b") > (beta"),
    b"BI /W 1 /H 1 /BPC 8 /CS /G ID \xffEI " + LINES + b" BI /W 1 /H 1 /BPC 8 /CS /G ID \xff EI",
], ids=["no spaces", "extra operands", "stray brackets", "image without a space before EI"])
def test_unusual_but_readable_content(content):
    page = make(content)[0]
    assert keep_text_when_redacting(page)
    redact(page, "alpha")
    assert words(page) == ["one", "beta", "two", "gamma", "three"]


@pytest.mark.parametrize("forms, names", [
    ({"H": (b"", []), "A": (b"/H Do", ["H"]), "B": (b"/H Do /W Do", ["H", "W"]), "W": (b"/T Do", ["T"]),
      "T": (LINES, [])}, ["A", "B"]),
    ({"T": (LINES, ["W"]), "W": (b"", ["T"])}, ["W", "T"]),
    ({"Bad": (b"(x) ' (never closed", []), "T": (LINES, [])}, ["Bad", "T"]),
], ids=["shared form first", "forms that refer to each other", "another form is broken"])
def test_every_form_is_found(forms, names):
    page = with_forms(forms, names)[0][0]
    assert keep_text_when_redacting(page)
    redact(page, "alpha")
    assert words(page) == ["one", "beta", "two", "gamma", "three"]


def test_a_resource_that_does_not_exist_is_skipped():
    doc, xrefs = with_forms({"W": (b"/T Do", ["T"]), "T": (LINES, [])}, ["W"])
    doc.xref_set_key(xrefs["W"], "Resources", f"<</XObject<</Z 99999 0 R/T {xrefs['T']} 0 R>>>>")
    assert keep_text_when_redacting(doc[0])
    redact(doc[0], "alpha")
    assert words(doc[0]) == ["one", "beta", "two", "gamma", "three"]


def test_one_form_that_cannot_be_restored_does_not_stop_the_rest(monkeypatch):
    doc, xrefs = with_forms({"A": (LINES, []), "B": (LINES, [])}, ["A", "B"])
    page = doc[0]
    doc.update_stream(page.get_contents()[0], b"/A Do /B Do " + LINES)
    raw, replace, stuck = page.read_contents(), pdf_text_operators._replace_stream, xrefs["A"]

    def fail_on_restore(doc, xref, data):
        if xref == stuck and data == LINES:
            raise ValueError("cannot write")
        replace(doc, xref, data)

    monkeypatch.setattr(pdf_text_operators, "_replace_stream", fail_on_restore)
    monkeypatch.setattr(pdf_text_operators, "rewrite", lambda data: data.replace(b"alpha", b"other"))
    assert not keep_text_when_redacting(page)
    assert page.read_contents() == raw
    assert doc.xref_stream(xrefs["B"]) == LINES


def test_long_comment_does_not_hang():
    started = time.perf_counter()
    rewrite(b"%" + b")%" * 200_000 + b"\n(a) '")
    assert time.perf_counter() - started < 5


def test_unreadable_content_is_left_alone():
    page = make(QUOTES + b" (never closed")[0]
    raw = page.read_contents()
    assert not keep_text_when_redacting(page)
    assert page.read_contents() == raw


def test_rewrite():
    assert rewrite(PLAIN) is PLAIN
    assert rewrite(b"(a) '").split() == b"T* (a) Tj".split()
    assert rewrite(b'1 2 (a) "').split() == b"1 Tw 2 Tc T* (a) Tj".split()
    text = b"(it (is)' ) Tj /P <</A (x)>> BDC BI /W 1 ID (a) ' EI (b)\n' EMC"
    assert rewrite(text).split() == text.replace(b"(b)\n'", b"T* (b) Tj").split()
    encoded = b"BI /W 9 /H 9 /F /A85 ID ab EI (cd) ' ~> EI (b) '"
    assert rewrite(encoded).split() == encoded.replace(b"(b) '", b"T* (b) Tj").split()
    for alone in (b"5 '", b'(a) "', b"/N '"):
        assert rewrite(alone) == alone
    for bad in (b"(a) ' (b", b"(a) ' BI ID xx"):
        with pytest.raises(ValueError):
            rewrite(bad)


def test_translated_page_keeps_untranslated_text():
    """原位替换的涂字那一步（writeback.apply_removal）：只涂译了的那行。"""
    from core.formats.pdf.pdf_vector.writeback import apply_removal

    page = make()[0]
    before = words(page)
    box = page.search_for("first line")[0]
    apply_removal(page, [{"id": "1", "origin": "native", "display_box": list(box)}], 72)
    left = words(page)
    assert "first" not in left and "third" in " ".join(left)
    assert left == before[2:]
