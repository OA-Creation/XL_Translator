"""Page key checks keep per-box decisions while sharing one fixed-name lookup."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.tm_terms import TermEntry
from tests.test_key_info_check import _session
from core.formats.pdf.pdf_vector.classify import classify_and_translate
from tests.test_page_key_info import ANSWERS, ID, NAME
from tests.test_page_core_pdf import _row


def test_fixed_names_are_only_read_once_on_pages_with_names():
    entries = [
        TermEntry(id=i + 1, source=f"Équipement {i}", target=f"设施 {i}", lang_pair="fr-zh",
                  usage="always", origin="manual")
        for i in range(2000)
    ]
    entries.append(TermEntry(id=2001, source="xu-wensheng", target="徐文胜", lang_pair="fr-zh",
                             usage="always", origin="manual"))
    session = _session(entries=entries)
    memory = SimpleNamespace(target_lang="zh", open=lambda *a, **kw: session, close=Mock())

    def run(rows, memory):
        def send(texts, prompt, term_session=None):
            return {text: ANSWERS[text] for text in texts}

        classify_and_translate(rows, translate=send, source_lang="fr", target_lang="zh", memory=memory)

    with patch.object(session, "fixed_names", wraps=session.fixed_names) as lookup:
        run([_row(i, ID) for i in range(200)], memory=memory)
        lookup.assert_not_called()
        rows = [_row(i, NAME) for i in range(3)] + [_row(4, ID)]
        run(rows, memory=memory)
        lookup.assert_called_once_with()
    assert all(r["translation"] == ANSWERS[NAME] and "key_info_review" not in r for r in rows[:3])
    assert rows[-1]["key_info_review"]
