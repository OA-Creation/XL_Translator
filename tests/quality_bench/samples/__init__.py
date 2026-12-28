"""Every bench sample, in a fixed order (the order is part of the halves split)."""

from __future__ import annotations

from tests.quality_bench.samples import blind_e, en_a, en_c, fr_a, fr_c, fr_d, fresh_v, hard_h, long_l, sealed_s, wrap_r, xlong_x, zh_a, zh_c, zh_d


def all_docs():
    docs = [
        zh_a.doc_a1(), zh_a.doc_a2(), fr_a.doc_a1(), fr_a.doc_a2(),
        zh_c.doc_c1(), zh_c.doc_c2(), fr_c.doc_c1(), fr_c.doc_c2(),
        zh_d.doc_d1(), zh_d.doc_d2(), fr_d.doc_d1(), fr_d.doc_d2(),
        blind_e.doc_zh(), blind_e.doc_fr(),
        # 尺子加固 2026-12-03: English source, broken lines, one long document.
        # Appended, so the samples above keep their halves and old runs stay comparable.
        *NEW_DOCS(),
    ]
    for doc in docs:
        doc.validate()
    return docs


def NEW_DOCS():  # noqa: N802 - reads like the list it returns
    """The samples added on 2026-12-03 (尺子加固); ``--docs new`` picks them."""
    return [
        en_a.doc_a1(), en_c.doc_c1(), en_a.doc_d1(),
        wrap_r.doc_zh(), wrap_r.doc_fr(), wrap_r.doc_en(),
        long_l.doc_l1(),
        hard_h.doc_zh(), hard_h.doc_fr(), hard_h.doc_en(),
    ]


def xlong_docs():
    """Samples long enough for Q3 (rounds of term fixing); ``--docs xlong`` or their id picks them.

    Not part of a default run: ``zh-x1`` alone is three times every other sample put together.
    """
    docs = [xlong_x.doc_x1(), xlong_x.doc_x2()]
    for doc in docs:
        doc.validate()
    return docs


def fresh_docs():
    """Questions written for the prompt comparison of 2026-12 (Word and Excel, two of them also as other types)."""
    from tests.quality_bench.formats import as_format

    docs = [*fresh_v.fresh_docs(), as_format(fresh_v.doc_zh_pv(), "pptx"), as_format(fresh_v.doc_fr_lab(), "txt")]
    for doc in docs:
        doc.validate()
    return docs


def extra_docs():
    """Sets that are not part of a default run, by the name ``--docs`` picks them with."""
    return {"xlong": xlong_docs(), "fresh": fresh_docs(), "sealed": sealed_s.sealed_docs()}


def every_doc():
    return [*all_docs(), *format_docs(), *(doc for docs in extra_docs().values() for doc in docs)]


def format_docs():
    """The same samples as PowerPoint, plain text and CAD drawings (``formats.py``).

    Not part of a default run (``--docs formats`` or a file type picks them):
    they measure the extension-format and CAD runners, which the Word / Excel
    samples never reach.  ``fr-c-pptx`` joins the two French term samples so
    the file is long enough (3000 characters) for the app to fix recurring
    terms before translating.
    """
    from tests.quality_bench.formats import as_format, joined

    docs = [
        as_format(zh_a.doc_a1(), "pptx"), as_format(fr_a.doc_a1(), "pptx"),
        joined("fr-c-pptx", "CCTP / CCAP – Bâche de stockage et réseaux", [fr_c.doc_c1(), fr_c.doc_c2()], "pptx"),
        as_format(zh_a.doc_a2(), "txt"), as_format(fr_a.doc_a2(), "txt"),
        as_format(zh_d.doc_d1(), "dxf"), as_format(fr_d.doc_d1(), "dxf"),
        # PDF 原位替换（5.4 起）：不在 formats 组里，--docs pdf 才跑（见 __main__._select）。
        as_format(zh_d.doc_d1(), "pdf"), as_format(fr_d.doc_d1(), "pdf"),
    ]
    for doc in docs:
        doc.validate()
    return docs
