

def test_untranslated_source_words_fail_only_when_switched_on(monkeypatch):
    # 报价单（12-07）：「菲斯，06 décembre 2026」「共计 Deux cent quatre mille dirham」以前都过了检查
    from core.translation_filter import validate_translation

    source = "Arrête le présent devis à la somme de : Deux cent quatre mille dirham toutes taxes comprises."
    bad = "本报价总金额为：含所有税费共计 Deux cent quatre mille dirham。"
    monkeypatch.setenv("TRANSLATOR_SWITCH_UNTRANSLATED_SOURCE_WORDS", "0")
    assert validate_translation(source, bad, target_lang="zh", source_lang="fr").is_pass
    monkeypatch.setenv("TRANSLATOR_SWITCH_UNTRANSLATED_SOURCE_WORDS", "1")
    result = validate_translation(source, bad, target_lang="zh", source_lang="fr")
    assert result.is_fail and result.review_fragments == ("cent", "quatre", "mille", "dirham")
    assert validate_translation("Fès le, 06 décembre 2026", "菲斯，06 décembre 2026", target_lang="zh",
                                source_lang="fr").is_fail
    for src, ok in (("Fès le, 06 décembre 2026", "菲斯，2026年12月6日"),
                    ("Contact : info@societe.ma, Société SOGEA", "联系方式：info@societe.ma，SOGEA 公司"),
                    ("采用 epoxy 涂层", "采用 epoxy 涂层的做法"),
                    # 第 4 批批测（12-07）：机构名、括号里的原文注释不是照抄
                    ("Le pouvoir adjudicateur est la Régie des eaux ; le maître d'œuvre est le bureau d'études.",
                     "招标方为 Régie des eaux；项目管理方为指定的设计事务所。"),
                    ("The Contractor shall submit a method statement to the Engineer.",
                     "承包商应向工程师提交施工方案（method statement）。"),
                    ("Le béton de propreté est coulé avant tout ferraillage.", "先浇筑“béton de propreté”素混凝土垫层。")):
        assert validate_translation(src, ok, target_lang="zh", source_lang="fr").is_pass, src
