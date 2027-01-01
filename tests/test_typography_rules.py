"""按目标语言的排印规则（细则第十一节 Q7，按第十节写成语言方向的规则包）。

验收：法文、英文、简体和繁体中文四个包各条规则该改的改、不该改的不改；网址、邮箱、路径、
受保护片段、行内格式标记原样不动；原文里原样有的专名不动；没有规则包的语言原样返回；
跑两遍和跑一遍结果一样；字母和数字一个不丢；模块不引用任何文件格式。
"""

from __future__ import annotations

import ast
import random
import unittest
from pathlib import Path

from core import typography_rules as R
from core.typography_rules import PACKS, normalize_typography, pack_for

NB = "\u00a0"


def fix(text: str, lang: str, source: str = "") -> str:
    return normalize_typography(text, lang, source_text=source).text


class PackLookupTests(unittest.TestCase):
    def test_codes(self) -> None:
        self.assertEqual(pack_for("fr").language, "fr")
        self.assertEqual(pack_for("fr-FR").language, "fr")
        self.assertEqual(pack_for("en").language, "en")
        self.assertEqual(pack_for("en-GB").language, "en")
        self.assertEqual(pack_for("zh").language, "zh")
        self.assertEqual(pack_for("zh-CN").language, "zh")
        self.assertEqual(pack_for("zh_hant").language, "zh_hant")
        self.assertEqual(pack_for("zh-TW").language, "zh_hant")

    def test_languages_without_pack(self) -> None:
        for lang in ("de", "ja", "ko", "es", "fr_ca", "fr-CA", "", None, "French"):
            self.assertIsNone(pack_for(lang), lang)
            self.assertEqual(fix("Hallo，Welt : « x »", lang or ""), "Hallo，Welt : « x »")

    def test_registration_fields(self) -> None:
        names = set()
        for pack in PACKS.values():
            self.assertTrue(pack.order_note)
            for rule in pack.rules:
                self.assertTrue(rule.name and rule.summary and rule.hook and rule.origin)
                self.assertFalse(rule.default_on)
                names.add(rule.name)
        self.assertEqual(len(names), 9)


class FrenchTests(unittest.TestCase):
    def test_space_before_punct(self) -> None:
        self.assertEqual(fix("Attention: le prix", "fr"), f"Attention{NB}: le prix")
        self.assertEqual(fix("Vraiment?", "fr"), f"Vraiment{NB}?")
        self.assertEqual(fix("Oui; non!", "fr"), f"Oui{NB}; non{NB}!")
        self.assertEqual(fix("Prix : 10 €", "fr"), f"Prix{NB}: 10 €")
        self.assertEqual(fix("Quoi?!", "fr"), f"Quoi{NB}?!")
        self.assertEqual(fix("Liste:\nA", "fr"), f"Liste{NB}:\nA")
        self.assertEqual(fix("« Vraiment? »", "fr"), f"«{NB}Vraiment{NB}?{NB}»")

    def test_existing_nonbreaking_space_kept(self) -> None:
        for text in (f"Prix{NB}: 10", "Prix\u202f: 10", "Vraiment\u202f?"):
            self.assertEqual(fix(text, "fr"), text)
            self.assertFalse(normalize_typography(text, "fr").changed)

    def test_not_a_sentence_punct(self) -> None:
        for text in (
            "à 10:30 précises",
            "échelle 1:100",
            "std::vector",
            "voir page.php?id=3",
            ":) super",
            "(?)",
            "C++?",
            "?début",
        ):
            self.assertEqual(fix(text, "fr"), text, text)

    def test_brand_in_source_kept(self) -> None:
        self.assertEqual(fix("Yahoo! est là", "fr", "Yahoo! is here"), "Yahoo! est là")
        self.assertEqual(fix("Yahoo! est là", "fr"), f"Yahoo{NB}! est là")
        # 「Total:」英法同形，原文里有也照样改。
        self.assertEqual(fix("Total: 12", "fr", "Total: 12 items"), f"Total{NB}: 12")

    def test_guillemets(self) -> None:
        self.assertEqual(fix("dit «bonjour» et « salut »", "fr"), f"dit «{NB}bonjour{NB}» et «{NB}salut{NB}»")
        self.assertEqual(fix(f"«{NB}ok{NB}»", "fr"), f"«{NB}ok{NB}»")
        # 不成对的（面包屑导航）不动。
        self.assertEqual(fix("Accueil » Produits", "fr"), "Accueil » Produits")
        self.assertEqual(fix("«»", "fr"), "«»")
        # 套着的、落单的不动。
        self.assertEqual(fix("«a «b» c»", "fr"), "«a «b» c»")

    def test_cjk_quotes_become_guillemets(self) -> None:
        self.assertEqual(fix("Voir 「Annexe A」.", "fr"), f"Voir «{NB}Annexe A{NB}».")
        self.assertEqual(fix("Voir 《Annexe 中文》.", "fr"), "Voir 《Annexe 中文》.")

    def test_fullwidth_then_space(self) -> None:
        self.assertEqual(fix("Total：12", "fr"), f"Total{NB}: 12")
        self.assertEqual(fix("Le modèle 北京：总部", "fr"), "Le modèle 北京：总部")


class EnglishTests(unittest.TestCase):
    def test_fullwidth_between_latin(self) -> None:
        self.assertEqual(fix("Model：ABC，version 2（beta）。Next", "en"), "Model: ABC, version 2 (beta). Next")
        self.assertEqual(fix("A、B、C", "en"), "A, B, C")
        self.assertEqual(fix("1，000 items", "en"), "1,000 items")
        self.assertEqual(fix("10：30", "en"), "10:30")
        self.assertEqual(fix("items，3 left", "en"), "items, 3 left")
        self.assertEqual(fix("word ，next", "en"), "word, next")
        self.assertEqual(fix("Price：$10", "en"), "Price: $10")
        self.assertEqual(fix("ＡＢＣ１２３", "en"), "ABC123")
        self.assertEqual(fix("see【1】", "en"), "see [1]")
        self.assertEqual(fix("Hello\u3000world", "en"), "Hello world")

    def test_chinese_left_inside_kept(self) -> None:
        for text in ("Hello，世界", "北京（总部）", "名称：型号", "Model 型号：ABC"):
            self.assertEqual(fix(text, "en"), text, text)

    def test_lonely_fullwidth_kept(self) -> None:
        self.assertEqual(fix("：", "en"), "：")
        self.assertEqual(fix("——", "en"), "——")

    def test_cjk_title_marks(self) -> None:
        self.assertEqual(fix("Use 《GB 50009》 here", "en"), "Use \u201cGB 50009\u201d here")
        self.assertEqual(fix("标准《GB 50009》见", "en"), "标准《GB 50009》见")
        self.assertEqual(fix("Use 《荷载规范》", "en"), "Use 《荷载规范》")
        self.assertEqual(fix("say 『hi』", "en"), "say \u2018hi\u2019")

    def test_ascii_text_untouched(self) -> None:
        text = 'He said: "Stop!" (twice); then left.'
        self.assertEqual(fix(text, "en"), text)


class ChineseTests(unittest.TestCase):
    def test_simplified(self) -> None:
        self.assertEqual(fix("北京(总部)办公,地址: 朝阳区.下一步", "zh"), "北京（总部）办公，地址：朝阳区。下一步")
        self.assertEqual(fix('他说"你好"然后走了.', "zh"), "他说\u201c你好\u201d然后走了。")
        self.assertEqual(fix("是吗?", "zh"), "是吗？")
        self.assertEqual(fix("好!!", "zh"), "好！！")
        self.assertEqual(fix("地址:", "zh"), "地址：")
        self.assertEqual(fix("时间:10:30", "zh"), "时间：10:30")
        self.assertEqual(fix("中文 ， 好 。", "zh"), "中文，好。")
        self.assertEqual(fix("北京 (总部) 办公", "zh"), "北京（总部）办公")
        self.assertEqual(fix("比如:A、B", "zh"), "比如：A、B")

    def test_markdown_image_stays_an_image(self) -> None:
        for text in ("点击图标 ![图标]⟦1⟧ 开始。", "点击![图标](img/icon.png)开始。", "先断电。![图标][1]"):
            for target in ("zh", "zh_hant"):
                self.assertEqual(fix(text, target), text, text)
        self.assertEqual(fix("注意! 先断电", "zh"), "注意！先断电")

    def test_traditional_quotes(self) -> None:
        self.assertEqual(fix('他說"你好"然後走了.', "zh_hant"), "他說「你好」然後走了。")

    def test_not_chinese_context(self) -> None:
        for text in (
            "版本 1.2, 时间 10:30",
            "型号(ABC)",
            "(1)项目",
            "Windows 10,系统",
            "等等...",
            "完成.Next",
            "e.g. 例如",
            "见 公司.com",
            '3" 和 4" 管',
            '他说"你好',
            "Hello, world",
        ):
            self.assertEqual(fix(text, "zh"), text, text)

    def test_trailing_spaces_kept(self) -> None:
        self.assertEqual(fix("注: ", "zh"), "注： ")


class ProtectionTests(unittest.TestCase):
    def test_urls_paths_emails(self) -> None:
        self.assertEqual(
            fix("见 http://a.cn/x?y=1 和 C:\\Program Files", "zh"),
            "见 http://a.cn/x?y=1 和 C:\\Program Files",
        )
        self.assertEqual(fix("Voir https://x.fr/a?b=1 ou www.x.fr/?q", "fr"), "Voir https://x.fr/a?b=1 ou www.x.fr/?q")
        self.assertEqual(fix("Contact：a.b@x.com", "en"), "Contact: a.b@x.com")
        # 网址后面紧跟的句末标点不算网址。
        self.assertEqual(fix("Voir http://x.fr/a: ici", "fr"), f"Voir http://x.fr/a{NB}: ici")
        self.assertEqual(fix("Code `a:b ?` ici", "fr"), "Code `a:b ?` ici")

    def test_marks_preserved_and_skipped(self) -> None:
        self.assertEqual(fix("<g1>Note</g1>: texte", "fr"), f"<g1>Note</g1>{NB}: texte")
        self.assertEqual(fix("⟦1⟧: texte ⟦2⟧", "fr"), f"⟦1⟧{NB}: texte ⟦2⟧")
        self.assertEqual(fix("<g1>北京</g1>,上海", "zh"), "<g1>北京</g1>，上海")
        self.assertEqual(fix("Model<g2>：</g2>ABC", "en"), "Model<g2>: </g2>ABC")

    def test_untranslated_kept(self) -> None:
        self.assertEqual(fix("Attention: test", "fr", "Attention: test"), "Attention: test")

    def test_private_use_text_kept(self) -> None:
        text = "Prix\ue010: 10"
        self.assertEqual(fix(text, "fr"), text)

    def test_hits_reported(self) -> None:
        result = normalize_typography("北京(总部)办公,地址: 朝阳区", "zh")
        self.assertEqual(dict(result.hits), {"zh_fullwidth_parens": 1, "zh_fullwidth_punct": 2})
        self.assertTrue(result.changed)
        plain = normalize_typography("没有要改的。", "zh")
        self.assertEqual(plain.hits, ())
        self.assertFalse(plain.changed)


_ALPHABET = (
    list("abcXYZ019 .,;:!?()\"'«»\n")
    + list("北京中文，。：；！？（）《》「」、")
    + [NB, "\u202f", "\u3000", "Ａ", "１", "<g1>", "</g1>", "⟦1⟧", "http://a.b/c?d=1 ", "x@y.com"]
)


_FW = {0xFF10 + i: 0x30 + i for i in range(10)} | {0xFF21 + i: 0x41 + i for i in range(26)}


def _letters(text: str) -> str:
    return "".join(c for c in text if c.isalnum())


class PropertyTests(unittest.TestCase):
    def test_random_texts(self) -> None:
        rng = random.Random(20261203)
        for lang in ("fr", "en", "zh", "zh_hant"):
            for _ in range(3000):
                text = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 24)))
                once = fix(text, lang)
                with self.subTest(lang=lang, text=text):
                    # 跑两遍和跑一遍一样。
                    self.assertEqual(fix(once, lang), once)
                    # 字母数字一个不丢（拉丁包会把全角字母数字换成半角）。
                    self.assertEqual(_letters(once).translate(_FW), _letters(text).translate(_FW))
                    # 标记、网址、邮箱原样都在。
                    for piece in ("<g1>", "</g1>", "⟦1⟧", "http://a.b/c?d=1", "x@y.com"):
                        self.assertEqual(once.count(piece), text.count(piece))
                    # 换行不增不减。
                    self.assertEqual(once.count("\n"), text.count("\n"))


class ContractTests(unittest.TestCase):
    """细则 14.3 第 9 条、10.7：规则模块只收文字和语言，不引用任何格式的读写或执行器。"""

    def test_no_format_imports(self) -> None:
        for module in (R, __import__("core.typography_tables", fromlist=["x"])):
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            imported: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported += [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    imported.append(node.module or "")
            for name in imported:
                self.assertFalse(name.startswith(("adapters", "engines", "api")), name)
                if name.startswith("core."):
                    self.assertEqual(name, "core.typography_tables", name)
                self.assertNotIn("word", name.casefold())
                self.assertNotIn("excel", name.casefold())
                self.assertNotIn("xlsx", name.casefold())


if __name__ == "__main__":
    unittest.main()
