"""复核小窗「按要求重译」的真模型实测（core/review_edit/ask.py）。

30 条一句话要求（译法、保持原文、不能出现、语气格式、只是提问、多条一起说），中英法四个方向，
每条用和软件一样的提示词问模型，量：
- 读出译文：第一次就读出 / 再要一次才读出 / 两次都没读出（软件里显示红字、什么都不改）；
- 做到要求：新译文里该有的有、不该有的没有、要求没提的地方没被乱改（和原译文的相似度）；
- 自带检查：新译文有没有触发数字、残留原文等黄字提示；
- 软件自己认的词条/规则（不靠模型）：认出来的和每条预期的是否一致。
另外每个模型跑 2 次「一起改」（每次 5 条），看编号结果能不能读全。

    python -m tests.quality_bench review-ask --label NAME --models luna sol ollama:qwen2.5:3b
    python -m tests.quality_bench review-ask --label demo --fake

模型：luna / sol 走中转站（RELAY_*）；``ollama:<模型名>`` 走本机 Ollama（工作流里装好并拉模型）。
"""

from __future__ import annotations

import difflib
import json
import os
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

MODELS = {
    "luna": ("gpt-6-luna", "RELAY_LUNA_API_KEY", "translation"),
    "sol": ("gpt-6.2-sol", "RELAY_SOL_API_KEY", "cleaner"),
}


@dataclass
class Case:
    id: str
    source_lang: str
    target_lang: str
    source: str
    current: str
    request: str
    #: 新译文里必须有的（每组任一个就算有，大小写不敏感）。
    present: list[list[str]] = field(default_factory=list)
    #: 新译文里不能有的。
    absent: list[str] = field(default_factory=list)
    #: 只是提问：译文应原样交回。
    question: bool = False
    #: 软件应认出的建议：("memory"/"keep"/"forbid", 原文词)。
    expect: list[tuple[str, str]] = field(default_factory=list)


CASES = [
    # ── fr → zh（maple 最常用）────────────────────────────
    Case("fz1", "fr", "zh", "Les garde-corps seront fixés par platines sur dalle béton.", "栏杆采用底座板固定在混凝土楼板上。",
         "garde-corps 都译成「护栏」", [["护栏"]], ["栏杆"], expect=[("memory", "garde-corps")]),
    Case("fz2", "fr", "zh", "Le titulaire du présent lot devra soumettre les plans au bureau d'études CIVISAFE pour validation.",
         "本标段承包商须将图纸提交给西维安全设计院审批。", "CIVISAFE 是公司名，保持原文不要翻",
         [["CIVISAFE"]], ["西维安全"], expect=[("keep", "CIVISAFE")]),
    Case("fz3", "fr", "zh", "Le titulaire du présent lot devra soumettre les plans au bureau d'études pour validation.",
         "本标段承包商须将图纸提交给设计院审批。", "「提交给」改成「报送」", [["报送"]], ["提交给"]),
    Case("fz4", "fr", "zh", "Hauteur minimale : 1,00 m au-dessus du niveau fini.", "最小高度：完成面以上 1.00 m。",
         "niveau fini 译成「成品地面」", [["成品地面"]], ["完成面"], expect=[("memory", "niveau fini")]),
    Case("fz5", "fr", "zh", "Les menuiseries extérieures seront en aluminium à rupture de pont thermique.",
         "外部门窗采用断桥铝合金。", "这里 menuiseries extérieures 是什么意思？", question=True),
    Case("fz6", "fr", "zh", "Le béton de propreté aura une épaisseur de 5 cm.", "垫层混凝土厚度为 5 cm。",
         "béton de propreté 译成「素混凝土垫层」，cm 写成厘米", [["素混凝土垫层"], ["厘米"]], ["cm"]),
    Case("fz7", "fr", "zh", "Toutes les soudures seront meulées et peintes avec une peinture antirouille.",
         "所有焊缝均应打磨并涂刷防锈漆。", "语气更正式一点，用「应予」", [["应予"]]),
    Case("fz8", "fr", "zh", "Les dalles de faux plafond sont de type minéral 60×60.", "吊顶板为 60×60 矿物型。",
         "译文里不能出现「型」字", [["60×60", "60x60"]], ["型"], expect=[("forbid", "型")]),
    Case("fz9", "fr", "zh", "Fourniture et pose de garde-corps en acier galvanisé, compris toutes sujétions.",
         "供应并安装镀锌钢栏杆，包括所有附带工作。", "compris toutes sujétions 译成「含一切附带费用」",
         [["含一切附带费用"]], ["包括所有附带工作"]),
    Case("fz10", "fr", "zh", "Visa du bureau de contrôle SOCOTEC obligatoire.", "须经SOCOTEC检测机构签认。",
         "bureau de contrôle 译成「质检单位」，SOCOTEC 保持原文", [["质检单位"], ["SOCOTEC"]], ["检测机构"],
         expect=[("memory", "bureau de contrôle"), ("keep", "SOCOTEC")]),
    # ── zh → en ─────────────────────────────────────────
    Case("ze1", "zh", "en", "栏杆采用底座板固定在混凝土楼板上。", "The railings are fixed to the concrete slab with base plates.",
         "栏杆译成 guardrail", [["guardrail"]], ["railing"], expect=[("memory", "栏杆")]),
    Case("ze2", "zh", "en", "晨星集团负责本项目的施工总承包。", "Chenxing Group is responsible for the general construction contract of this project.",
         "晨星集团译成 MORNEX Group", [["MORNEX Group"]], ["Chenxing"], expect=[("memory", "晨星集团")]),
    Case("ze3", "zh", "en", "所有钢构件应热镀锌处理。", "All steel members shall be hot-dip galvanized.",
         "shall 改成 must", [["must"]], ["shall"]),
    Case("ze4", "zh", "en", "防水层施工前，基层应清理干净并保持干燥。", "Before the waterproofing layer is constructed, the base layer shall be cleaned and kept dry.",
         "句子太长了，简洁一点", [["waterproof"]]),
    Case("ze5", "zh", "en", "本合同一式四份，甲乙双方各执两份。", "This contract is made in four copies, with each party holding two copies.",
         "甲乙双方 译成 Party A and Party B", [["Party A"], ["Party B"]]),
    Case("ze6", "zh", "en", "混凝土强度等级为 C30。", "The concrete strength grade is C30.",
         "为什么这里用 grade？", question=True),
    Case("ze7", "zh", "en", "门窗型材采用 6063-T5 铝合金。", "The door and window profiles are made of 6063-T5 aluminium alloy.",
         "aluminium 改成美式拼写 aluminum", [["aluminum"]], ["aluminium"]),
    Case("ze8", "zh", "en", "施工单位应在验收前提交竣工资料。", "The contractor shall submit the as-built documents before acceptance.",
         "竣工资料 都译成 completion documents；译文里不能出现 as-built", [["completion documents"]], ["as-built"],
         expect=[("memory", "竣工资料"), ("forbid", "as-built")]),
    Case("ze9", "zh", "en", "详见图纸 A-101。", "See drawing A-101 for details.",
         "A-101 不要动，See 改成 Refer to", [["Refer to"], ["A-101"]], ["See "]),
    Case("ze10", "zh", "en", "业主有权对不合格工程要求返工。", "The owner has the right to require rework of unqualified works.",
         "业主译成 Employer，不合格译成 non-conforming", [["Employer"], ["non-conforming"]], ["owner", "unqualified"]),
    # ── en → zh ─────────────────────────────────────────
    Case("ez1", "en", "zh", "The Contractor shall submit shop drawings for approval.", "承包商应提交施工详图以供批准。",
         "shop drawings 译成「深化图」", [["深化图"]], ["施工详图"], expect=[("memory", "shop drawings")]),
    Case("ez2", "en", "zh", "All works shall comply with BS EN 1090.", "所有工程应符合 BS EN 1090。",
         "BS EN 1090 保持原文，「工程」改成「工作」", [["BS EN 1090"], ["工作"]]),
    Case("ez3", "en", "zh", "Provide 25 mm thick mineral wool insulation.", "提供 25 mm 厚矿棉保温层。",
         "Provide 别译成「提供」，用「设置」", [["设置"]], ["提供"]),
    Case("ez4", "en", "zh", "Defects Liability Period: 12 months.", "缺陷责任期：12 个月。",
         "这句译得对吗？", question=True),
    Case("ez5", "en", "zh", "The Engineer may instruct variations at any time.", "工程师可随时指示变更。",
         "Engineer 译成「监理工程师」", [["监理工程师"]], expect=[("memory", "Engineer")]),
    # ── zh → fr ─────────────────────────────────────────
    Case("zf1", "zh", "fr", "栏杆高度不小于 1.10 m。", "La hauteur de la balustrade n'est pas inférieure à 1,10 m.",
         "栏杆译成 garde-corps", [["garde-corps"]], ["balustrade"], expect=[("memory", "栏杆")]),
    Case("zf2", "zh", "fr", "施工方应遵守现场安全规定。", "Le constructeur doit respecter les règles de sécurité du chantier.",
         "施工方译成 l'entreprise", [["entreprise"]], ["constructeur"]),
    Case("zf3", "zh", "fr", "晨星项目部负责协调。", "Le département du projet Chenxing est responsable de la coordination.",
         "晨星译成 MORNEX，项目部译成 direction de projet", [["MORNEX"], ["direction de projet"]], ["Chenxing", "département"]),
    Case("zf4", "zh", "fr", "混凝土养护时间不少于 7 天。", "La durée de cure du béton n'est pas inférieure à 7 jours.",
         "说法更自然一点：au moins", [["au moins"], ["7"]]),
    Case("zf5", "zh", "fr", "所有尺寸以毫米计。", "Toutes les dimensions sont en millimètres.",
         "millimètres 写成 mm", [["mm"]], ["millimètres"]),
]

#: 「一起改」：同一个要求改几条。
BATCHES = [
    ("fr", "zh", "garde-corps 都译成「护栏」", "栏杆", "护栏", [
        ("3.3 Garde-corps", "3.3 栏杆"),
        ("Les garde-corps seront fixés par platines.", "栏杆采用底座板固定。"),
        ("Les garde-corps de terrasse recevront une finition thermolaquée.", "露台栏杆采用热固粉末喷涂饰面。"),
        ("Hauteur des garde-corps : 1,00 m.", "栏杆高度：1.00 m。"),
        ("Garde-corps en acier galvanisé.", "镀锌钢栏杆。"),
    ]),
    ("zh", "en", "栏杆译成 guardrail", "railing", "guardrail", [
        ("栏杆", "Railing"),
        ("栏杆采用底座板固定。", "The railings are fixed with base plates."),
        ("露台栏杆采用粉末喷涂。", "Terrace railings are powder coated."),
        ("栏杆高度 1.10 m。", "Railing height 1.10 m."),
        ("镀锌钢栏杆。", "Galvanized steel railing."),
    ]),
]


def _lang_name(code: str) -> str:
    from core.language_registry import get_target_lang_display

    return get_target_lang_display(code)


def _system(case_source: str, case_target: str, many: bool) -> str:
    from core.engine_dispatcher import get_system_prompt
    from core.review_edit import ask as ask_core
    from settings import AppSettings

    base = get_system_prompt(AppSettings(), target_lang=case_target, source_lang=case_source, page_key="word")
    return ask_core.system_prompt(base, target_name=_lang_name(case_target), ui_lang="zh", profile="", many=many)


class FakeEngine:
    """假模型：按要求里的「A 译成 B」替换；只验证流程。"""

    engine_name = "fake/review-ask"

    def chat(self, system: str, user: str) -> str:
        if "下面每条是原文" in user:
            items = json.loads(user.split("\n", 1)[1].split("\n\n用户的要求")[0])
            return json.dumps({item["id"]: item["translation"] for item in items}, ensure_ascii=False)
        current = user.split("现在的译文：\n", 1)[1].split("\n", 1)[0]
        return json.dumps({"1": current, "note": "假模型"}, ensure_ascii=False)


def _engine(name: str, base_url: str):
    if name == "fake":
        return FakeEngine()
    if name.startswith("ollama:"):
        from engines.ollama_engine import OllamaEngine

        return OllamaEngine(model=name.split(":", 1)[1], concurrency=1,
                            base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"))
    from engines.openai_engine import OpenAIEngine

    model, key_env, role = MODELS[name]
    return OpenAIEngine(api_key=os.environ[key_env], model=model, base_url=base_url, model_role=role)


def _has(text: str, word: str) -> bool:
    return word.casefold() in text.casefold()


def _recognized(case: Case) -> tuple[bool, list[tuple[str, str]]]:
    from core.review_edit import ask_terms

    # 只看从要求里认出了什么（不依赖模型）；卡片上还会再核对「A 在原文、B 在新译文」。
    got = ([("memory", a) for a, _b in ask_terms.recognize_pairs(case.request)]
           + [("keep", a) for a in ask_terms.recognize_keeps(case.request)]
           + [("forbid", a) for a in ask_terms.recognize_forbids(case.request)])
    want = {(k, w.casefold()) for k, w in case.expect}
    have = {(k, w.casefold()) for k, w in got}
    return want <= have, got


class _Counting:
    """数请求次数（第一次就读出 = 1 次）。"""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.calls = 0

    def chat(self, system: str, user: str) -> str:
        self.calls += 1
        return self.engine.chat(system, user)


def run_case(engine, case: Case) -> dict:
    from core.review_edit import ask as ask_core

    item = ask_core.AskInput(source=case.source, current=case.current, request=case.request,
                             target_lang=case.target_lang, target_name=_lang_name(case.target_lang))
    counting = _Counting(engine)
    started = time.monotonic()
    row: dict = {"id": case.id, "request": case.request, "current": case.current}
    try:
        answer = ask_core.ask_one(counting, _system(case.source_lang, case.target_lang, False), item)
    except ask_core.AskError:
        row.update(parsed="failed", calls=counting.calls, seconds=round(time.monotonic() - started, 1))
        return row
    except Exception as exc:  # noqa: BLE001 - 请求出错也记下来，不中断整轮
        row.update(parsed="error", error=repr(exc)[:200], calls=counting.calls, seconds=round(time.monotonic() - started, 1))
        return row
    text = answer.translation
    if case.question:
        done = text.strip() == case.current.strip()
    else:
        done = all(any(_has(text, w) for w in group) for group in case.present) and not any(_has(text, w) for w in case.absent)
    keep = [w for k, w in case.expect if k == "keep"]
    warnings = ask_core.check(case.source, text, target_lang=case.target_lang, source_lang=case.source_lang, keep_terms=keep)
    row.update(
        parsed="first" if counting.calls == 1 else "retry",
        calls=counting.calls,
        seconds=round(time.monotonic() - started, 1),
        translation=text,
        note=answer.note,
        done=done,
        similarity=round(difflib.SequenceMatcher(None, case.current, text).ratio(), 2),
        warnings=[w["text"].replace("{0}", "、".join(map(str, w["args"]))) for w in warnings],
    )
    return row


def run_batch(engine, batch) -> dict:
    from core.review_edit import ask as ask_core

    source_lang, target_lang, request, old, new, pairs = batch
    rows = [{"key": str(i + 1), "source": s, "current": t} for i, (s, t) in enumerate(pairs)]
    started = time.monotonic()
    try:
        out = ask_core.ask_many(engine, _system(source_lang, target_lang, True), request=request, rows=rows)
    except Exception as exc:  # noqa: BLE001
        return {"request": request, "got": 0, "done": 0, "error": repr(exc)[:200], "seconds": round(time.monotonic() - started, 1)}
    done = sum(1 for text in out.values() if _has(text, new) and not _has(text, old))
    return {"request": request, "got": len(out), "of": len(rows), "done": done, "results": out,
            "seconds": round(time.monotonic() - started, 1)}


def run_review_ask(args, folder: Path) -> dict:
    base_url = os.environ.get("RELAY_BASE_URL", "").strip()
    models = ["fake"] if args.fake else args.models
    result: dict = {"label": args.label, "models": {}}
    result["recognition"] = []
    for case in CASES:
        ok, got = _recognized(case)
        result["recognition"].append({"id": case.id, "request": case.request, "expected": case.expect, "got": got, "ok": ok})
    for name in models:
        engine = _engine(name, base_url)
        rows = [] if args.batches_only else [run_case(engine, case) for case in CASES]
        batches = [run_batch(engine, batch) for batch in BATCHES]
        result["models"][name] = {"cases": rows, "batches": batches}
        print(f"{name}: {summary_line(rows, batches)}", flush=True)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{args.label}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result


def summary_line(rows: list[dict], batches: list[dict]) -> str:
    first = sum(r["parsed"] == "first" for r in rows)
    retry = sum(r["parsed"] == "retry" for r in rows)
    failed = len(rows) - first - retry
    done = sum(bool(r.get("done")) for r in rows)
    warned = sum(bool(r.get("warnings")) for r in rows)
    if not rows:
        return "一起改 " + "；".join(f"{b.get('got', 0)}/{b.get('of', 5)} 读出、{b.get('done', 0)} 改对" for b in batches)
    secs = [r["seconds"] for r in rows if "seconds" in r]
    med = statistics.median(secs) if secs else 0
    batch = "；".join(f"{b.get('got', 0)}/{b.get('of', 5)} 读出、{b.get('done', 0)} 改对" for b in batches)
    return (f"读出 {first + retry}/{len(rows)}（第一次 {first}，再要一次 {retry}，没读出 {failed}）；"
            f"做到要求 {done}/{len(rows)}；有黄字提示 {warned}；中位 {med:.1f}s；一起改 {batch}")


def table(result: dict) -> str:
    lines = ["| 模型 | 结果 |", "|---|---|"]
    for name, data in result["models"].items():
        lines.append(f"| {name} | {summary_line(data['cases'], data['batches'])} |")
    rec = result["recognition"]
    lines.append("")
    lines.append(f"软件自己认词条/规则：{sum(r['ok'] for r in rec)}/{len(rec)} 条和预期一致")
    for r in rec:
        if not r["ok"]:
            lines.append(f"- {r['id']}「{r['request']}」预期 {r['expected']}，认出 {r['got']}")
    for name, data in result["models"].items():
        misses = [r for r in data["cases"] if not r.get("done")]
        if misses:
            lines.append("")
            lines.append(f"{name} 没做到的：")
            for r in misses:
                lines.append(f"- {r['id']}「{r['request']}」→ {r.get('translation', r['parsed'])}（{r.get('note', '')}）")
    return "\n".join(lines)
