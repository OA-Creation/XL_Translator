

def test_untranslated_source_words_fail_only_when_switched_on(monkeypatch):
    # 报价单（12-07）：「菲斯，06 décembre 2026」「共计 Deux cent quatre mille dirham」以前都过了检查
    from core.translation_filter import validate_translation

    source = "Arrête le présent devis à la somme de : Deux cent quatre mille dirham toutes taxes comprises."
    bad = "本报价总金额为：含所有税费共计 Deux cent quatre mille dirham。"
    assert validate_translation(source, bad, target_lang="zh", source_lang="fr").is_pass
    monkeypatch.setenv("TRANSLATOR_SWITCH_UNTRANSLATED_SOURCE_WORDS", "1")
    result = validate_translation(source, bad, target_lang="zh", source_lang="fr")
    assert result.is_fail and result.review_fragments == ("cent", "quatre", "mille", "dirham")
    assert validate_translation("Fès le, 06 décembre 2026", "菲斯，06 décembre 2026", target_lang="zh",
                                source_lang="fr").is_fail
    for src, ok in (("Fès le, 06 décembre 2026", "菲斯，2026年12月6日"),
                    ("Contact : info@societe.ma, Société SOGEA", "联系方式：info@societe.ma，SOGEA 公司"),
                    ("采用 epoxy 涂层", "采用 epoxy 涂层的做法")):
        assert validate_translation(src, ok, target_lang="zh", source_lang="fr").is_pass, src
