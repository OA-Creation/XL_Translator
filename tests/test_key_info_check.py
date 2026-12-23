"""译文定稿后的关键信息核对（core/key_info_check.py）和它在各条翻译流程里的接法。

句子取自 scripts/keyfield_shadow/cases.py：前一半是专门挑出来的「容易误判」的正常译文，
一条都不能报；后一半是带错的译文，每条都要报出来。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config import REVIEW_MARK_KEY_INFO
from core.key_info_check import (
    KIND_DATE,
    KIND_ID,
    KIND_NAME_SPELLING,
    KIND_PINYIN_NAME,
    REVIEW_PROBLEM,
    KeyInfoIssue,
    check_key_info,
    name_hint_block,
    pinyin_name_parts,
    pinyin_names,
    review_detail,
    review_summary,
    titled_names,
)
from core.term_engine import TermAwareEngine
from core.term_session import TaskTermSession
from core.tm_terms import TermEntry, TermIndex
from core.word_task_runner import WordTaskRunner
from engines.base_engine import TranslationEngine
from tests.app_data_isolation import IsolatedAppDataTestCase

LONG_SENTENCE = (
    "Et Monsieur XU WENSHENG, de nationalité chinoise, né le 04/08/1987 en Chine, "
    "titulaire du passeport chinois n° XY4070256,"
)

# (说明, 源语言, 目标语言, 原文, 译文)
CORRECT = [
    ("长句·拼音名保留", "fr", "zh", LONG_SENTENCE,
     "和 XU WENSHENG 先生，中国国籍，1987年8月4日出生于中国，持有中国护照编号 XY4070256，"),
    ("外国人名音译加括注", "fr", "zh",
     "Madame LAILA DERGAM, titulaire de la CIN n° Q50731, propriétaire de l'appartement, titre foncier n° 11/250846",
     "莱拉·德尔加姆（LAILA DERGAM）女士，持有国家身份证（CIN）编号 Q50731，系该公寓产权人，地籍登记号 11/250846"),
    ("外国人名只写音译", "fr", "zh", "Madame LAILA DERGAM déclare avoir reçu la somme de 3 800,00 dirhams.",
     "莱拉·德尔加姆女士确认已收到 3,800.00 迪拉姆。"),
    ("名字像拼音的摩洛哥人", "fr", "zh", "Madame AMINA TAZI, gérante de la société", "阿米娜·塔齐（AMINA TAZI）女士，公司经理"),
    ("名字像拼音、不带间隔点", "fr", "zh", "Madame SANA, locataire", "萨娜（SANA）女士，承租人"),
    ("粤语拼法人名", "en", "zh", "Mr. CHAN TAI MAN, holder of HKID A1234567", "陈大文（CHAN TAI MAN）先生，香港身份证号码 A1234567"),
    ("称谓后不是名字", "fr", "zh", "Monsieur le Président du tribunal a rendu sa décision le 3 mars 2026.",
     "法院院长先生于2026年3月3日作出裁决。"),
    ("全大写标题", "fr", "zh", "CONTRAT DE BAIL A USAGE D'HABITATION", "住宅用途租赁合同"),
    ("日期换写法", "fr", "zh", "signé et légalisé le 28 novembre 2027", "已于2027年11月28日签署并合法化"),
    ("日期汉字数字", "fr", "zh", "fait à Agadir le 28 novembre 2027", "二〇二七年十一月二十八日订于阿加迪尔"),
    ("日期区间", "fr", "zh", "pour la période du 1er au 30 septembre 2026", "租期为2026年9月1日至30日"),
    ("英文日期有歧义", "en", "zh", "Signed on 05/11/2026 in London", "于2026年5月11日在伦敦签署"),
    ("英文日期另一种读法", "en", "zh", "Signed on 05/11/2026 in London", "于2026年11月5日在伦敦签署"),
    ("两个日期", "fr", "zh", "du 1er février 2028 au 31 janvier 2029", "自2028年2月1日起至2029年1月31日止"),
    ("楼层与户型", "fr", "zh", "appartement de type T3 situé au R+2, superficie 85 m2", "位于三层的三居室公寓，面积 85 平方米"),
    ("缩写编号", "fr", "zh", "conformément à l'article No.1234 du Code", "根据该法典第1234条"),
    ("编号整串原样", "fr", "zh", "référence du dossier : DOS2026001", "档案编号：DOS2026001"),
    ("编号中间加空格", "fr", "zh", "passeport n° XY4070256", "护照编号 XY 4070256"),
    ("名字重音", "fr", "zh", "Madame AÏCHA BENNANI", "艾莎·本纳尼（AICHA BENNANI）女士"),
    ("名字在后文只用音译", "fr", "zh", "Le Bailleur, Madame LAILA DERGAM, s'engage à ...", "出租人莱拉·德尔加姆女士承诺……"),
    ("规范号", "zh", "fr", "执行 GB50300-2013 标准，混凝土 C30，钢筋 HRB400",
     "Conformément à la norme GB50300-2013, béton C30, armatures HRB400"),
    ("管径与长度", "zh", "fr", "DN1000 管道长 1500MM", "conduite DN1000 de 1500 mm de long"),
    ("功率", "zh", "fr", "变压器容量 2000KVA", "transformateur de 2000 kVA"),
    ("中译法日期", "zh", "fr", "2027年11月28日完成验收", "Réception achevée le 28 novembre 2027"),
    ("中译法日期区间", "zh", "fr", "工期：2026年9月1日至2026年12月30日", "Délai : du 1er septembre 2026 au 30 décembre 2026"),
    ("中译法数字日期", "zh", "fr", "日期：2027.11.28", "Date : 28/11/2027"),
    ("图号", "zh", "fr", "图号 JS-2026-001，版本 A1", "N° de plan JS-2026-001, version A1"),
    ("中文人名译拼音", "zh", "fr", "项目经理：徐文松先生", "Chef de projet : M. XU Wensong"),
    ("段内格式标记", "fr", "zh", "<g1>Monsieur XU WENSHENG</g1>, passeport n° <g2>XY4070256</g2>",
     "<g1>XU WENSHENG 先生</g1>，护照编号 <g2>XY4070256</g2>"),
]

# (说明, 源语言, 目标语言, 原文, 译文, 应报的种类)
WRONG = [
    ("长句·拼音名配错汉字", "fr", "zh", LONG_SENTENCE,
     "和徐文松先生（XU WENSHENG），中国国籍，1987年8月4日出生于中国，持有中国护照编号 XY4070256，", KIND_PINYIN_NAME),
    ("拼音名配了读音对的汉字", "fr", "zh", "Monsieur XU WENSHENG reconnaît avoir reçu les clés.",
     "徐文胜（XU WENSHENG）先生确认已收到钥匙。", KIND_PINYIN_NAME),
    ("拼音名去掉拼音只写汉字", "fr", "zh", "Monsieur XU WENSHENG reconnaît avoir reçu les clés.", "徐文胜先生确认已收到钥匙。",
     KIND_PINYIN_NAME),
    ("名在前姓在后", "fr", "zh", "Monsieur WENSHENG XU, locataire", "徐文胜（WENSHENG XU）先生，承租人", KIND_PINYIN_NAME),
    ("护照号字母被改", "fr", "zh", "passeport n° XY4070256", "护照编号 XB4070256", KIND_ID),
    ("身份证号字母被改", "fr", "zh", "CIN n° Q50731", "身份证编号 R50731", KIND_ID),
    ("日月颠倒", "fr", "zh", "né le 04/08/1987", "1987年4月8日出生", KIND_DATE),
    ("月份错", "fr", "zh", "signé le 28 novembre 2027", "于2027年2月28日签署", KIND_DATE),
    ("人名拼写被改", "fr", "zh", "représentée par Madame HOUDA EL BARIDI",
     "由胡达·埃尔巴里迪（HOUDA EL BAREDI）女士代表", KIND_NAME_SPELLING),
    ("中译法日期错", "zh", "fr", "2027年11月28日完成验收", "Réception achevée le 28 août 2027", KIND_DATE),
]


class RuleTests(unittest.TestCase):
    def test_correct_translations_are_never_flagged(self):
        for label, source_lang, target_lang, source, translation in CORRECT:
            with self.subTest(label):
                self.assertEqual(
                    check_key_info(source, translation, source_lang=source_lang, target_lang=target_lang), []
                )

    def test_each_wrong_translation_is_flagged_with_its_kind(self):
        for label, source_lang, target_lang, source, translation, kind in WRONG:
            with self.subTest(label):
                issues = check_key_info(source, translation, source_lang=source_lang, target_lang=target_lang)
                self.assertEqual([issue.kind for issue in issues], [kind])

    def test_messages_name_what_differs(self):
        [issue] = check_key_info("passeport n° XY4070256", "护照编号 XB4070256", target_lang="zh")
        self.assertEqual(issue.message, "编号 XY4070256 在译文中写成了 XB4070256")
        [issue] = check_key_info("né le 04/08/1987", "1987年4月8日出生", source_lang="fr", target_lang="zh")
        self.assertEqual(issue.message, "日期与原文不符：原文为 1987-08-04，译文为 1987-04-08")
        [issue] = check_key_info(LONG_SENTENCE, WRONG[0][4], source_lang="fr", target_lang="zh")
        self.assertEqual(issue.message, "原文人名 XU WENSHENG 只有拼音，译文中的「徐文松」与拼音读音不符")

    def test_names_fixed_in_the_memory_are_not_guesses(self):
        source, translation = "Monsieur XU WENSHENG reconnaît avoir reçu les clés.", "徐文胜（XU WENSHENG）先生确认已收到钥匙。"
        self.assertEqual(check_key_info(source, translation, target_lang="zh", fixed_names=["XU WENSHENG"]), [])

    def test_missing_digits_belong_to_the_number_check(self):
        # 整串数字都不见了是现有数字核对的事，这里不重复报。
        self.assertEqual(check_key_info("passeport n° XY4070256", "护照编号见附件", target_lang="zh"), [])

    def test_unchanged_or_empty_translations_are_skipped(self):
        self.assertEqual(check_key_info("passeport n° XY4070256", "passeport n° XY4070256", target_lang="zh"), [])
        self.assertEqual(check_key_info("passeport n° XY4070256", "", target_lang="zh"), [])


class NameTests(unittest.TestCase):
    def test_titles_and_particles(self):
        self.assertEqual(
            titled_names("Et Monsieur XU WENSHENG, M. WANG XIAOMING et Mme AMINA TAZI, Monsieur le Maire"),
            ["XU WENSHENG", "WANG XIAOMING", "AMINA TAZI"],
        )
        self.assertEqual(titled_names("représentée par Madame HOUDA EL BARIDI"), ["HOUDA EL BARIDI"])

    def test_only_chinese_pinyin_names_count(self):
        self.assertEqual(pinyin_name_parts("XU WENSHENG"), [["xu"], ["wen", "sheng"]])
        self.assertIsNotNone(pinyin_name_parts("OUYANG XIU"))
        self.assertIsNotNone(pinyin_name_parts("LYU BIN"))
        for name in ("AMINA TAZI", "SANA", "CHAN TAI MAN", "KIM MINJUN", "TANAKA HIROSHI", "LAILA DERGAM"):
            with self.subTest(name):
                self.assertIsNone(pinyin_name_parts(name))

    def test_pinyin_names_leave_out_names_fixed_in_the_memory(self):
        text = "Et Monsieur XU WENSHENG, M. WANG XIAOMING et Mme AMINA TAZI"
        self.assertEqual(pinyin_names(text), ["XU WENSHENG", "WANG XIAOMING"])
        self.assertEqual(pinyin_names(text, fixed_names=["xu wensheng"]), ["WANG XIAOMING"])


class WordingTests(unittest.TestCase):
    def test_review_detail_adds_the_memory_hint_only_for_pinyin_names(self):
        date = KeyInfoIssue(KIND_DATE, "日期与原文不符：原文为 1987-08-04，译文为 1987-04-08")
        name = KeyInfoIssue(KIND_PINYIN_NAME, "原文人名 XU WENSHENG 只有拼音，译文中的「徐文胜」是推测的汉字")
        self.assertEqual(review_detail([date]), f"{date.message}。请对照原文核对。")
        self.assertEqual(
            review_detail([date, name]),
            f"{date.message}；{name.message}。请对照原文核对。如需固定人名的汉字写法，可在记忆库中为该人名设定译法。",
        )

    def test_summary_lists_the_first_reasons_and_counts_the_rest(self):
        found = {f"n° XY{index}": [KeyInfoIssue(KIND_ID, f"编号 XY{index} 在译文中写成了 XB{index}")] for index in range(7)}
        summary = review_summary(found, limit=2)
        self.assertEqual(
            summary,
            "有 7 条译文中的证件号、日期或人名与原文对不上，已标记需复核："
            "编号 XY0 在译文中写成了 XB0；编号 XY1 在译文中写成了 XB1；另有 5 处。请对照原文核对。",
        )

    def test_hint_block_lists_each_name_once(self):
        self.assertEqual(name_hint_block([]), "")
        block = name_hint_block(["XU WENSHENG", "WANG XIAOMING", "XU WENSHENG"])
        self.assertTrue(block.startswith("本批原文中的 XU WENSHENG、WANG XIAOMING 是用拼音书写的中国人名"))
        self.assertIn("不要写成汉字", block)


class _Engine(TranslationEngine):
    engine_name = "test/mock"

    def __init__(self, answers: dict[str, str] | None = None) -> None:
        self.answers = answers or {}
        self.prompts: list[str] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.prompts.append(system_prompt)
        return {text: self.answers.get(text, f"译文：{len(text)}") for text in texts}


def _session(target_lang="zh", entries=(), logs=None) -> TaskTermSession:
    session = TaskTermSession(
        SimpleNamespace(apply_in_sentences=True, term_retry_attempts=2, term_batch_budget=20),
        target_lang=target_lang,
        smart_mode=False,
        log=(lambda level, message: logs.append((level, message))) if logs is not None else None,
    )
    if entries:
        session.index = TermIndex(list(entries))
    return session


class NameHintTests(unittest.TestCase):
    def test_batches_with_a_pinyin_name_get_the_hint(self):
        inner = _Engine()
        engine = _session().wrap(inner)
        self.assertIsInstance(engine, TermAwareEngine)
        engine.translate_batch(["Monsieur XU WENSHENG, locataire", "Le loyer est payable"], "zh", "SYS", source_lang="fr")
        engine.translate_batch(["Le loyer est payable d'avance"], "zh", "SYS", source_lang="fr")
        self.assertIn("本批原文中的 XU WENSHENG 是用拼音书写的中国人名", inner.prompts[0])
        self.assertEqual(inner.prompts[1], "SYS")

    def test_names_fixed_in_the_memory_get_no_hint(self):
        fixed = TermEntry(
            id=1, source="XU WENSHENG", target="徐文胜（XU WENSHENG）", lang_pair="fr-zh", usage="always", origin="auto"
        )
        inner = _Engine()
        _session(entries=[fixed]).wrap(inner).translate_batch(["Monsieur XU WENSHENG"], "zh", "SYS", source_lang="fr")
        self.assertNotIn("拼音书写的中国人名", inner.prompts[0])

    def test_other_targets_without_entries_are_not_wrapped(self):
        inner = _Engine()
        self.assertIs(_session(target_lang="fr").wrap(inner), inner)


class SessionCheckTests(unittest.TestCase):
    def test_check_keeps_the_issues_and_logs_once(self):
        logs: list[tuple[str, str]] = []
        session = _session(logs=logs)
        found = session.check_key_info(
            {
                "passeport n° XY4070256": "护照编号 XB4070256",
                "passeport n° XY4070257": "护照编号 XY4070257",
                "CIN n° Q50731": "CIN n° Q50731",
            },
            source_lang="fr",
        )
        self.assertEqual(list(found), ["passeport n° XY4070256"])
        self.assertEqual(session.key_info_detail("passeport n° XY4070256"),
                         "编号 XY4070256 在译文中写成了 XB4070256。请对照原文核对。")
        self.assertEqual([level for level, _message in logs], ["WARN"])
        self.assertIn("有 1 处译文中的证件号、日期或人名与原文对不上", logs[0][1])

    def test_a_broken_item_does_not_stop_the_others(self):
        session = _session()
        found = session.check_key_info({None: "x", "passeport n° XY4070256": "护照编号 XB4070256"})  # type: ignore[dict-item]
        self.assertEqual(list(found), ["passeport n° XY4070256"])


class RunnerHookTests(unittest.TestCase):
    """Excel 和 Word 流程里的接法：标需复核、写明原因、不进记忆库。"""

    def test_excel_marks_cells_and_summarises_the_reasons(self):
        from core.task_runner import TaskRunner

        session = _session()
        marks: dict[str, str] = {}
        issues: list[dict] = []
        found = session.check_key_info({"CIN n° Q50731": "身份证编号 R50731", "Loyer": "租金"}, source_lang="fr")
        TaskRunner._record_key_info(
            None,  # type: ignore[arg-type]
            found,
            excel_review_marks=marks,
            quality_issues=issues,
        )
        self.assertEqual(marks, {"CIN n° Q50731": REVIEW_MARK_KEY_INFO})
        [issue] = issues
        self.assertEqual((issue["type"], issue["severity"], issue["count"]), (REVIEW_MARK_KEY_INFO, "needs_review", 1))
        self.assertIn("编号 Q50731 在译文中写成了 R50731", issue["message"])
        runner = SimpleNamespace(_term_session=session, _smart_mode=False)
        self.assertTrue(TaskRunner._smart_skips_tm(runner, "CIN n° Q50731"))  # type: ignore[arg-type]
        self.assertFalse(TaskRunner._smart_skips_tm(runner, "Loyer"))  # type: ignore[arg-type]

    def test_word_lists_each_location_and_keeps_it_out_of_the_memory(self):
        session = _session()
        marks: dict[str, str] = {}
        issues: list[dict] = []
        no_tm: set[str] = set()
        source = "né le 04/08/1987"
        found = session.check_key_info({source: "1987年4月8日出生", "Loyer": "租金"}, source_lang="fr")
        WordTaskRunner._record_key_info(
            None,  # type: ignore[arg-type]
            found,
            review_marks=marks,
            quality_issues=issues,
            segment_locations={source: [{"file": "bail.docx", "location": "body.paragraph[3]",
                                         "location_label": "正文第 3 段", "snippet": source}]},
            no_tm_sources=no_tm,
        )
        self.assertEqual(set(marks), {source})
        self.assertEqual(no_tm, {source})
        [issue] = issues
        self.assertEqual(issue["problem"], REVIEW_PROBLEM)
        self.assertEqual(issue["severity"], "needs_review")
        self.assertEqual(issue["location_label"], "正文第 3 段")
        self.assertEqual(issue["status"], "日期与原文不符：原文为 1987-08-04，译文为 1987-04-08。请对照原文核对。")



class AdapterRunnerTests(IsolatedAppDataTestCase):
    """扩展格式（PPT 等）：对不上的保留译文、列进需复核清单，原因写在清单里。"""

    def test_listed_with_the_reason_and_the_name_hint_is_sent(self):
        from api.surfaces.adapter import AdapterSurface
        from api.surfaces.base import RunnerRequest
        from api.task_contracts import TaskOptions
        from core import tm_manager
        from core.format_adapter import InProcessAdapterHost, load_manifest
        from core.task_runner_messages import DoneMsg
        from settings import AppSettings, ExtensionSettings
        from tests.test_adapter_runner import _drain, _item
        from tests.test_format_adapter import ECHO_DIR

        tm_manager.init_db()
        source_dir = self.app_data_dir.parent / "docs"
        source_dir.mkdir(parents=True)
        path = source_dir / "bail.txt"
        path.write_text(f"{LONG_SENTENCE}\nLe loyer est payable d'avance.\n", encoding="utf-8")
        engine = _Engine({
            LONG_SENTENCE: "和徐文松先生（XU WENSHENG），中国国籍，1987年8月4日出生于中国，持有中国护照编号 XY4070256，",
            "Le loyer est payable d'avance.": "租金须预付。",
        })
        manifest = load_manifest(ECHO_DIR)
        surface = AdapterSurface(manifest, InProcessAdapterHost(ECHO_DIR, manifest))
        settings = AppSettings(source_lang="fr", target_lang="zh")
        settings.extensions["echo"] = ExtensionSettings(smart_context=False)
        with patch("core.engine_dispatcher.build_role_engine", return_value=engine), patch(
            "core.engine_dispatcher._backoff_sleep", lambda *args, **kwargs: None
        ):
            runner = surface.build_runner(
                RunnerRequest(
                    files=[_item(path)],
                    settings=settings,
                    source_root=source_dir,
                    options=TaskOptions(options={}),
                    source_lang="fr",
                    key_overrides={},
                )
            )
            runner.start()
            messages = _drain(runner)
        done = next(message for message in reversed(messages) if isinstance(message, DoneMsg))
        result = done.file_results[0]
        self.assertEqual((result["status"], result["review_count"]), ("needs_review", 1))
        # 译文照样写出，不改、不重译。
        self.assertIn("徐文松先生", Path(result["output_path"]).read_text(encoding="utf-8"))
        [item] = done.review["items"]
        self.assertEqual(item["action"], "已保留译文")
        self.assertTrue(item["issue"].startswith(f"{REVIEW_PROBLEM}：原文人名 XU WENSHENG 只有拼音"), item["issue"])
        self.assertTrue(any("本批原文中的 XU WENSHENG 是用拼音书写的中国人名" in prompt for prompt in engine.prompts))




if __name__ == "__main__":
    unittest.main()
