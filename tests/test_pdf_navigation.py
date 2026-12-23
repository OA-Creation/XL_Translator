"""书签和链接：译文 PDF、双语版、更新译文后的 PDF 里都还在，跳得对。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from core.formats.pdf import pdf_navigation
from core.formats.pdf.pdf_bilingual import build_side_by_side_pdf
from core.formats.pdf.pdf_navigation import Placement, carry, segment_placements

fitz = pytest.importorskip("fitz")
from core.formats.pdf.review_edit import pdf_rewrite  # noqa: E402
from core.review_edit import store  # noqa: E402
from tests.test_pdf_inplace import A2, A4, _write_pdf  # noqa: E402
from tests.test_review_edit_pdf_rewrite import PdfReviewRewriteTests as Harness, _find_row  # noqa: E402

URI = "https://example.com/a?b=(1)&c=é"
WHOLE = [Placement(index, index) for index in range(3)]


def _navigate(doc) -> None:
    doc[0].insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(60, 90, 200, 107), "uri": URI})
    doc[0].insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(60, 168, 200, 185), "page": 1, "to": fitz.Point(20, 90)})
    doc.set_toc([[1, "Chapitre é (1)", 1], [2, "第二章", 2], [1, "Fin", len(doc)]])


def _write(path: Path, *, rotation: int = 0, crop: bool = False) -> Path:
    with fitz.open() as doc:
        for _index in range(3):
            doc.new_page(width=400, height=600)
        _navigate(doc)
        for page in doc:
            if crop:
                page.set_cropbox(fitz.Rect(20, 30, 380, 500))
            page.set_rotation(rotation)
        doc.save(path)
    return path


def _drawing_and_scan(path: Path) -> None:
    _write_pdf(path, [A2, A4], with_text=[True, False], scan=(1,))
    with fitz.open(path) as doc:
        _navigate(doc)
        doc.saveIncr()


def _strip(path: Path, out: Path, *, links: bool) -> Path:
    """同样的页，没有书签；``links``：链接也没有。"""
    with fitz.open(path) as doc:
        doc.set_toc([])
        for page in doc:
            for link in page.get_links() if links else ():
                page.delete_link(link)
        doc.save(out)
    return out


def _seen(path: Path) -> tuple[list, dict]:
    """书签（层级、标题、是否收起、去哪）和每页的链接（哪一块、去哪），位置都是占整页的比例。"""
    found = pdf_navigation._read(path)

    def goal(item):
        return item and (item.uri.decode(), item.page, item.point and [round(part, 2) for part in item.point])

    return ([(item.level, item.title, item.closed, goal(item.goal)) for item in found.bookmarks],
            {page: [([round(min(a, b), 2) for a, b in zip(low, high, strict=True)],
                     [round(max(a, b), 2) for a, b in zip(low, high, strict=True)], goal(to)) for low, high, to in links]
             for page, links in found.links.items()})


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("crop", [False, True])
def test_same_places_on_a_drawn_page_and_on_a_copied_one(tmp_path, rotation, crop):
    source = _write(tmp_path / "s.pdf", rotation=rotation, crop=crop)
    expected = _seen(source)
    assert [len(expected[0]), len(expected[1][0])] == [3, 2]
    with fitz.open(source) as doc, fitz.open() as flat:   # 整页图像翻译：没有旋转和裁切的新页
        for page in doc:
            flat.new_page(width=page.rect.width, height=page.rect.height)
        flat.save(tmp_path / "flat.pdf")
    for target in (tmp_path / "flat.pdf", _strip(source, tmp_path / "bare.pdf", links=True),
                   _strip(source, tmp_path / "links.pdf", links=False)):   # 链接跟过来了的，不会变成两条
        assert carry(target, [(source, WHOLE)])
        assert _seen(target) == expected
    with fitz.open(tmp_path / "bare.pdf") as doc:
        assert doc[0].get_links()[0]["uri"].startswith("https://example.com/a?b=(1)")


def test_pages_that_moved_or_are_not_there(tmp_path):
    source, target = _write(tmp_path / "s.pdf"), _strip(_write(tmp_path / "t.pdf"), tmp_path / "t.pdf.x", links=True)
    target = target.rename(tmp_path / "t2.pdf")
    # 第 1 页在第 3 页的右半边；第 2 页重新排过版，在第 1 页；第 3 页没有
    assert carry(target, [(source, [Placement(0, 2, (0.5, 0.0, 1.0, 1.0)), Placement(1, 0, same_layout=False)])])
    bookmarks, links = _seen(target)
    assert [(title, goal and goal[1]) for _level, title, _closed, goal in bookmarks] == [
        ("Chapitre é (1)", 2), ("第二章", 0), ("Fin", None)]
    assert bookmarks[1][3][2] == [0.0, 1.0]   # 位置对不上的，跳到页顶
    assert list(links) == [2] and len(links[2]) == 2 and links[2][0][0][0] == 0.57


def test_pages_of_a_section_laid_out_again():
    assert [(item.source, item.target) for item in segment_placements(3, 6, 5, 2)] == [(2, 5), (3, 5), (4, 6), (5, 6)]
    assert not any(item.same_layout for item in segment_placements(1, 2, 0, 2))


def test_nothing_to_carry_or_a_failure_leaves_the_file_alone(tmp_path):
    source = _write(tmp_path / "s.pdf")
    target = _strip(source, tmp_path / "t.pdf", links=True)
    before = target.read_bytes()
    assert carry(target, [(target, WHOLE)])
    assert target.read_bytes() == before
    with patch.object(pdf_navigation, "_write_bookmarks", side_effect=RuntimeError("broken")):
        assert not carry(target, [(source, WHOLE)])
    assert target.read_bytes() == before
    with (patch.object(pdf_navigation.os, "replace", side_effect=PermissionError("in use")),
          patch.object(Path, "unlink", side_effect=PermissionError("in use"))):
        assert not carry(target, [(source, WHOLE)])   # Windows 上临时文件被占着：不抛出去
    assert target.read_bytes() == before
    (tmp_path / "t.pdf.links").unlink()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["s.pdf", "t.pdf"]


@pytest.mark.parametrize("rect", ["null", "indirect"])
def test_one_odd_link_does_not_cost_the_rest(tmp_path, rect):
    source = _write(tmp_path / "s.pdf")
    target = _strip(source, tmp_path / "t.pdf", links=False)
    with fitz.open(target) as doc:
        link = doc[0].get_links()[0]["xref"]
        if rect == "indirect":
            other = doc.get_new_xref()
            doc.update_object(other, doc.xref_get_key(link, "Rect")[1])
            rect = f"{other} 0 R"
        doc.xref_set_key(link, "Rect", rect)
        doc.saveIncr()
    assert carry(target, [(source, WHOLE)])
    bookmarks, links = _seen(target)
    assert bookmarks == _seen(source)[0]
    assert all(link in links[0] for link in _seen(source)[1][0])


@pytest.mark.parametrize("view", ["/FitH null", "/FitV null", "/Fit"])
def test_a_place_that_is_not_given_shows_the_whole_page(tmp_path, view):
    source = _write(tmp_path / "s.pdf")
    with fitz.open(source) as doc:
        doc.xref_set_key(doc.get_outline_xrefs()[1], "Dest", f"[{doc.page_xref(1)} 0 R{view}]")
        doc.saveIncr()
    assert _seen(source)[0][1][3] == ("", 1, None)


def test_side_by_side_keeps_the_source_bookmarks_when_the_translation_has_only_its_own(tmp_path):
    source = _write(tmp_path / "s.pdf")
    translated, out = _strip(source, tmp_path / "t.pdf", links=True), tmp_path / "out.pdf"
    with fitz.open(translated) as doc:
        doc.set_toc([[1, "图像复核", 1]])
        doc.saveIncr()
    build_side_by_side_pdf(source, translated, [(index, index) for index in range(3)], out)
    assert [item[1] for item in _seen(out)[0]] == [item[1] for item in _seen(source)[0]]


def test_links_that_leave_the_file_are_not_carried(tmp_path):
    source = tmp_path / "s.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_link({"kind": fitz.LINK_LAUNCH, "from": fitz.Rect(10, 10, 50, 30), "file": "run.exe"})
        doc.save(source)
    assert _seen(source) == ([], {})


class TaskNavigationTests(Harness):
    """走完整任务：翻译、双语版、更新译文。"""

    def test_translated_bilingual_and_updated_files(self) -> None:
        _runner, prepared, _source, _out = self._run_mixed_pdf_task(
            task_id="navigation", compressed=True, bilingual=True, write_source=_drawing_and_scan)
        record = prepared.record
        expected = _seen(Path(record.source_copy_path))
        files = [Path(record.translated_pdf_path), Path(record.compressed_pdf_path)]
        both = _seen(Path(record.bilingual_pdf_path))
        for path in files:
            self.assertEqual(_seen(path), expected)
        self.assertEqual([item[:3] for item in both[0]], [item[:3] for item in expected[0]])
        self.assertEqual([len(both[1][0]), {goal[1] for _low, _high, goal in both[1][0]}], [4, {-1, 1}])

        fkey, row = _find_row(store.load_ledger("navigation") or {}, "Plan de toiture")
        store.save_edits("navigation", {fkey: {row["key"]: "屋面"}})
        pdf_rewrite.rewrite("navigation")
        for path in files:
            self.assertEqual(_seen(path), expected)
        self.assertEqual(_seen(Path(record.bilingual_pdf_path)), both)


for _name in [name for name in dir(Harness) if name.startswith("test_")]:
    setattr(TaskNavigationTests, _name, None)   # 只借用搭任务的方法，别的测试不再跑一遍
del Harness
