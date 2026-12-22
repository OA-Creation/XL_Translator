"""认受保护名称的统一规则（core/user_rules/names.py）。例子的写法取自几次审查里漏过的那些。"""

from __future__ import annotations

import random
import re
import time
import unicodedata

import pytest

from core.user_rules.names import MIN_WEIGHT, NameFinder


def hidden(text: str, *names: str) -> str:
    """整个名称换成 [第几个]，只写了一部分的换成 …。"""
    out, cursor = "", 0
    for found in NameFinder(names).find(text):
        out += text[cursor:found.start] + ("…" if found.name is None else f"[{found.name}]")
        cursor = found.end
    return out + text[cursor:]


@pytest.mark.parametrize(("name", "text", "expected"), [
    # 紧挨着别的字母（第一次审查必修 2，复审必修 2 的 a、c 类）
    ("ACME", "ACMEpumps, 25 kgACME, acmepump", "[0]pumps, 25 kg[0], [0]pump"),
    ("ACME Corp", "ACMECorporation, ACMEpump, acme corps", "[0]oration, …pump, [0]s"),
    ("Yu", "Yupumps, Yus pumps", "[0]pumps, [0]s pumps"),
    # 大小写（第一次审查必修 3，复审必修 2 的 b 类）
    ("YU YUNCHONG", "Yu Yunchong 供货", "[0] 供货"),
    ("3M", "3m 漏, 3Mpumps", "[0] 漏, [0]pumps"),
    # 全角、去掉重音、重音分开写（第一次审查第 9 条）
    ("Société Générale", "Societe Generale", "[0]"),
    ("Straße Łódź Næs", "STRASSE LODZ NAES", "[0]"),
    ("東京ビルド", "東京ﾋﾞﾙﾄﾞ様, ﾋﾞﾙﾄﾞ, ト゛東京ヒ゛ルト゛", "[0]様, …, ト゛[0]"),
    # 夹空格、标点、看不见的字符
    ("华东机电", "华 东-机·电", "[0]"),
    ("ACME", "A.C.M.E. / AC\u200bME / AC\u00adME", "[0]. / [0] / [0]"),
    # 只写了一部分
    ("华东机电安装有限公司", "华东机电的泵，华的东", "…的泵，华的东"),
    ("ACME Corp", "ACME Cor; ACM", "…; ACM"),
    ("KX-20412233", "KX-204, 2041, 共 204 台", "…, …, 共 204 台"),
    ("GE Power", "the power is", "th… is"),
    # 两个字母的整名
    ("GE", "ge pumps, coolin-g E-quipment, coolin g Equipment", "ge pumps, coolin-g E-quipment, coolin g Equipment"),
    ("GE", "GE Ge GEs G.E. G E", "[0] [0] [0]s [0]. [0]"),
    ("IT", "it is a UNIT; site", "it is a UN[0]; site"),
    ("ab", "ab AB ａｂ", "[0] [0] [0]"),
    # 名称本身就是小写的：两头的标点、分开写的重音不影响
    ("a.s.", "a.s. as na sklad, a. s.", "[0]. as na sklad, [0]."),
    ("né", unicodedata.normalize("NFD", "né, né x"), "[0], [0] x"),
    (unicodedata.normalize("NFD", "éa"), "éa", "[0]"),
    ("A", "a pump A", "a pump [0]"),
    # 去掉标点后最多剩一个字的名称
    ("C++", "c++ and C ++, but c", "[0] and [0], but c"),
    ("5%", "5 台，5 %，５％", "5 台，[0]，[0]"),
    # 标记
    ("ACME R1", "AC⟦R1⟧ME ⟦R1⟧", "AC⟦R1⟧ME ⟦R1⟧"),
    ("ACME", "AC⟦1⟧ME, <g1>ACME</g1>", "[0], <g1>[0]</g1>"),
    ("GE", "G<g1>E</g1>, <g1>G</g1>E, G⟦Q1⟧e, G\u200be, g<x1/>e", "[0]</g1>, <g1>[0], [0], [0], g<x1/>e"),
    # 只是长得像标记的
    ("X200", "型号<X200>, < x 200 >", "型号<[0]>, < [0] >"),
    ("G20", "<G20> ⟦G20⟧", "<[0]> ⟦[0]⟧"),
    ("<X200>", "<X200>", "<[0]>"),
    ("八〇三厂", "八〇 厂", "… 厂"),
    ("→", "a → b", "a [0] b"),
])
def test_writings_that_used_to_leak(name: str, text: str, expected: str) -> None:
    assert hidden(text, name) == expected


@pytest.mark.parametrize(("names", "text", "expected"), [
    (["ACME", "ACME Corp"], "ACME Corp and ACME", "[1] and [0]"),
    (["ABCD", "CDEF"], "ABCDEF", "[0]…"),
    # 统一后一样的两个名称，认写法相同的那个
    (["AC-1", "AC1"], "AC1 AC-1 ac 1", "[1] [0] [0]"),
    (["SA", "S.A."], "S.A. SA", "[1]. [0]"),
    # 长的和别的名称重叠而落选，同一位置较短的整名补上
    (["华东", "华东机电", "机电安装公司"], "华东机电安装公司", "[0][2]"),
    # 长短按名称的字数比，夹着的标记不算
    (["华东机电", "电安"], "华东机电⟦1⟧安装", "[0]⟦1⟧…装"),
    # 只剩一部分的不从标记中间开始
    (["华东机电安装", "江苏公司北京分部"], "华东机电安装<g1>北京分部</g1>", "[0]<g1>…</g1>"),
])
def test_several_names(names: list[str], text: str, expected: str) -> None:
    assert hidden(text, *names) == expected


def test_pieces_match_a_letter_by_letter_reference() -> None:
    """对照写法：把两边相同的每一段都列出来。文字里夹着标记：⟦1⟧、<g1> 当作不存在，⟦R1⟧ 隔断。"""
    rng = random.Random(836)
    for _ in range(4000):
        alphabet = rng.choice(["ab1", "ab东", "abc12东方〇"])
        names = ["".join(rng.choices(alphabet, k=rng.randint(3, 9))) for _ in range(rng.randint(1, 3))]
        parts = [rng.choice(["⟦1⟧", "<g1>", "</g1>", "⟦R1⟧"]) if rng.random() < 0.1 else rng.choice(alphabet)
                 for _ in range(rng.randint(0, 24))]
        places = [sum(map(len, parts[:index])) for index in range(len(parts))]
        plain = [(part if len(part) == 1 else "|", place) for part, place in zip(parts, places, strict=True)
                 if len(part) == 1 or part == "⟦R1⟧"]
        expected = set()
        for start in range(len(plain)):
            for end in range(start + 1, len(plain) + 1):
                piece = "".join(char for char, _place in plain[start:end])
                if piece in names or (len(piece) + len(re.findall("[〇东方]", piece)) >= MIN_WEIGHT and any(piece in name for name in names)):
                    expected.update(place for _char, place in plain[start:end])
        text = "".join(parts)
        found = NameFinder(names).find(text)
        inside = {place for char, place in plain if char != "|"}
        got = {index for item in found for index in range(item.start, item.end)}
        assert got & inside == expected, (names, text)
        assert all({item.start, item.end - 1} <= inside for item in found), (names, text, found)
        assert all(a.end <= b.start for a, b in zip(found, found[1:], strict=False))
        for item in found:
            letters = "".join(char for char, place in plain if item.start <= place < item.end)
            assert "|" not in letters and (item.name is None or letters == names[item.name])


def test_any_rewriting_of_a_whole_name_is_found() -> None:
    rng = random.Random(2026)
    changes = [
        str.upper, str.lower, str.title, str.swapcase,
        lambda s: "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in s),
        lambda s: unicodedata.normalize("NFD", s),
        lambda s: re.sub(r"[\u0300-\u036f]", "", unicodedata.normalize("NFD", s)),
    ]
    names = ["ACME Corp", "Société Générale", "Kai", "华东机电", "KX-2041", "3M", "Yu Yunchong", "Öst-Łódź", "中铁A3"]
    for _ in range(5000):
        name = written = rng.choice(names)
        for change in rng.sample(changes, rng.randint(1, 4)):
            written = change(written)
        written = "".join(c + rng.choice(["", "", "", " ", "-", "\u200b", "·", "\n", "<g1>", "⟦2⟧"]) for c in written)
        before, after = rng.choice(["", "w", "由", "q ", "7"]), rng.choice(["", "s", "供货", " q", "9"])
        found = NameFinder(names).find(before + written + after)
        whole = next((f for f in found if f.name == names.index(name)), None)
        assert whole and whole.start <= len(before), (name, before + written + after)
        left = re.sub("<g1>|⟦2⟧", "", (before + written)[whole.end:])
        assert not any(char.isalnum() for char in left), (name, before + written + after)


def test_long_text_and_many_names_stay_fast() -> None:
    text = "由华东机电供货 KX-2041 pumps 25 kg, " * 700
    names = [f"Company{number} 有限公司" for number in range(2500)] + ["a" * size for size in range(4, 300)]
    for sample in (text, "a" * 20000, " " * 20000):
        start = time.thread_time()
        NameFinder(names).find(sample)
        assert time.thread_time() - start < 5
