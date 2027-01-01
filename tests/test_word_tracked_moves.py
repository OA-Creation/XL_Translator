"""开着修订把一段挪到别处（w:moveFrom / w:moveTo）：和增删一样要数进提示、能选择翻译。"""

from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from core.word_document import extract_word_segments, write_bilingual_docx
from core.word_revisions import count_tracked_changes, paragraph_versions

MOVED = "本段已挪到新位置"
MOVE_FROM = (
    '<w:p {ns}><w:moveFromRangeStart w:id="50" w:author="甲" w:name="m1"/><w:moveFrom w:id="51" w:author="甲">'
    "<w:r><w:t>{text}</w:t></w:r></w:moveFrom><w:moveFromRangeEnd w:id=\"50\"/></w:p>"
)
MOVE_TO = MOVE_FROM.replace("moveFrom", "moveTo").replace('"50"', '"52"').replace('"51"', '"53"')


def _document(path: Path) -> Path:
    doc = Document()
    end = doc.element.body.find(qn("w:sectPr"))
    for item in (MOVE_FROM, '<w:p {ns}><w:r><w:t>中间的普通段落</w:t></w:r></w:p>', MOVE_TO):
        end.addprevious(parse_xml(item.format(ns=nsdecls("w"), text=MOVED)))
    doc.save(str(path))
    return path


def _versions(path: Path) -> tuple[list[str], list[str]]:
    pairs = [paragraph_versions(p) for p in Document(str(path)).element.body.iter(qn("w:p"))]
    return [before for before, _ in pairs if before], [after for _, after in pairs if after]


def test_moves_are_counted_before_the_task_starts(tmp_path: Path):
    doc = Document(str(_document(tmp_path / "source.docx")))
    assert count_tracked_changes(doc.element.body) == 2


def test_translate_mode_translates_moved_text(tmp_path: Path):
    source = _document(tmp_path / "source.docx")
    segments = extract_word_segments(source, target_lang="en", revision_mode="translate")
    assert sorted(item.source for item in segments) == sorted(["中间的普通段落", MOVED])
    out = write_bilingual_docx(
        source_path=source,
        output_dir=tmp_path / "out",
        translations={"中间的普通段落": "Plain paragraph", MOVED: "Moved paragraph"},
        target_lang="en",
        output_translation_only=True,
        revision_mode="translate",
    )
    # 拒绝全部：在原处；接受全部：在新位置
    assert _versions(out) == (["Moved paragraph", "Plain paragraph"], ["Plain paragraph", "Moved paragraph"])


def test_skip_mode_leaves_the_moved_text_alone(tmp_path: Path):
    source = _document(tmp_path / "source.docx")
    stats = []
    out = write_bilingual_docx(
        source_path=source, output_dir=tmp_path / "out", translations={"中间的普通段落": "Plain paragraph"},
        target_lang="en", output_translation_only=True, revision_callback=stats.append,
    )
    assert _versions(out)[1] == ["Plain paragraph", MOVED]
    assert stats[0].tracked_change_count == 2


SHORT, LONG = "Nordwik AG", "Nordwik AG shall pay the full amount"


@pytest.mark.parametrize("translation_only", [False, True])
@pytest.mark.parametrize(
    ("translations", "failed", "expected"),
    [
        # 公司名照抄不译，不管任务把它算成翻好了还是没翻成，整句的译文都照写
        ({SHORT: SHORT, LONG: "Nordwik AG 应支付全部款项"}, set(), (SHORT, "Nordwik AG 应支付全部款项")),
        ({SHORT: SHORT, LONG: "Nordwik AG 应支付全部款项"}, {SHORT}, (SHORT, "Nordwik AG 应支付全部款项")),
        # 修改后的整句没翻成：原文不当译文写
        ({SHORT: "诺维克", LONG: LONG}, {LONG}, None),
    ],
)
def test_only_texts_recorded_as_failed_are_left_out(tmp_path: Path, translation_only, translations, failed, expected):
    doc = Document()
    doc.element.body.insert(0, parse_xml(
        f'<w:p {nsdecls("w")}><w:r><w:t>{SHORT}</w:t></w:r><w:ins w:id="5" w:author="甲"><w:r>'
        f'<w:t xml:space="preserve">{LONG.removeprefix(SHORT)}</w:t></w:r></w:ins></w:p>'
    ))
    doc.save(str(tmp_path / "source.docx"))
    out = write_bilingual_docx(
        source_path=tmp_path / "source.docx", output_dir=tmp_path / "out", target_lang="zh", source_lang="en",
        translations=translations, output_translation_only=translation_only, revision_mode="translate",
        failed_sources=failed,
    )
    pairs = [] if translation_only and expected else [(SHORT, LONG)]
    assert list(zip(*_versions(out))) == pairs + ([expected] if expected else [])
