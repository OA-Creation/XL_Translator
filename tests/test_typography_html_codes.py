"""Markdown 里的 &nbsp;、&lt;、:tada: 是一个整体：法文「分号前加空格」不能把它拆开。"""

import pytest

from core.typography_rules import normalize_typography


@pytest.mark.parametrize("text", ["Largeur a &lt; b", "Voir &nbsp; ici", "Prix &#8364; hors taxes", "Conditions &copy; 2026", "Publié :tada: bienvenue",
    "Prix&nbsp;: 5 euros", "Bonjour&#160;!", "Fin&#x202F;; suite", "Le mot «&nbsp;béton&nbsp;» ici"])
def test_html_codes_are_left_alone_in_french(text):
    assert normalize_typography(text, "fr").text == text


def test_a_real_colon_still_gets_its_space():
    assert normalize_typography("Note: suite: fin", "fr").text == "Note\u00a0: suite\u00a0: fin"
    assert normalize_typography("Heure : 10:30:45", "fr").text == "Heure\u00a0: 10:30:45"


def test_a_real_semicolon_still_gets_its_space():
    assert normalize_typography("Schéma P&ID; vannes", "fr").text == "Schéma P&ID\u00a0; vannes"
    assert normalize_typography("Oui; non", "fr").text == "Oui\u00a0; non"
    assert normalize_typography("&copy; Exemple; suite", "fr").text == "&copy; Exemple\u00a0; suite"
