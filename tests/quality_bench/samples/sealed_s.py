"""Sealed questions for the prompt comparison of 2026-12 (``--docs sealed``), all made up.

Written on 2026-12-28 before the longer prompts were drafted, in fields no other sample touches, and run
only once the wording is final: they show whether a gain on the questions used for tuning carries over.
Not part of a default run.  Aimed at what is still missed: short cells, abbreviations with a full form
elsewhere, pronouns, headings, amounts, "or" / "unless", codes in PDF tables.
"""

from __future__ import annotations

from tests.quality_bench.samples.fresh_v import _fill
from tests.quality_bench.spec import Doc, E, H, P, Sheet, ck, table


def doc_zh_cold() -> Doc:
    return Doc(
        id="zh-s1",
        group="A",
        source="zh",
        targets=("en", "fr"),
        title="冷链仓储服务协议",
        body=[
            H(1, "一、定义"),
            P("存货人为清禾食品有限公司（以下简称“清禾”），保管人为北岸冷链物流有限公司（以下简称“北岸”）。"),
            P("温度记录仪（以下简称“记录仪”）由北岸提供。"),
            P(
                "其每十分钟记录一次，数据保存不少于两年。",
                ck("zh-s1-01", "A", "「其」指记录仪；不少于两年",
                   en=E(("ten", "10"), ("at least", "no less than", "not less than", "minimum"), ("two", "2"), no=("he ", "beian")),
                   fr=E(("dix", "10"), ("au moins", "moins de", "minimum", "minimale"), ("deux", "2"), no=("beian",))),
            ),
            H(1, "二、入库"),
            P(
                "到货温度高于零下十五度的，北岸有权拒收。",
                ck("zh-s1-02", "B", "零下十五度 = -15 °C；有权",
                   en=E(("-15", "minus 15", "15 °c below", "15 degrees below", "15°c below"), ("right", "entitled", "may")),
                   fr=E(("-15", "moins 15", "moins quinze", "15 °c au-dessous"), ("droit", "peut", "pourra", "habilite*"))),
            ),
            P("货物按批次码放，每批应贴标签。"),
            P(
                "它应朝外，注明品名、批号和到期日。",
                ck("zh-s1-03", "A", "「它」指标签；到期日是失效日期",
                   en=E(("outward*", "out", "outside", "facing"), ("batch", "lot"), ("expiry", "expiration", "expiring", "use-by", "best before", "best-before")),
                   fr=E(("exterieur", "visible", "dehors"), ("lot",), ("peremption", "expiration", "limite", "echeance"))),
            ),
            P(
                "破损率不得超过千分之二。",
                ck("zh-s1-04", "B", "千分之二 = 0.2%",
                   en=E(("0.2%", "0.2 %", "2‰", "2 ‰", "two per thousand", "two per mille", "0.2 percent", "2 per thousand", "0.2 per cent", "two-thousandths", "two thousandths")),
                   fr=E(("0,2 %", "0,2%", "0.2 %", "0.2%", "2 ‰", "2‰", "deux pour mille", "2 pour mille", "deux milliemes"))),
            ),
            H(1, "三、费用与责任"),
            P(
                "仓储费每月 4.8 万元，按季结算。",
                ck("zh-s1-05", "B", "4.8 万 = 48,000；按季",
                   en=E(("48,000", "48 000", "48000"), ("quarter*",)), fr=E(("48 000", "48.000", "48000"), ("trimestr*",))),
            ),
            P(
                "除不可抗力外，因断电造成的货损由北岸承担。",
                ck("zh-s1-06", "B", "除外条件要在，责任方是保管人",
                   en=E(("except", "unless", "other than", "save", "excluding"), ("force majeure",), ("beian", "warehouse*", "custodian", "bailee", "storage", "depositary")),
                   fr=E(("sauf", "hors", "excepte", "a l'exception", "exception"), ("force majeure",), ("beian", "depositaire", "entrepositaire", "gardien", "entreposeur"))),
            ),
            P(
                "清禾逾期三十日未提货，且经书面催告仍不提货的，北岸可以变卖货物。",
                ck("zh-s1-07", "B", "两个条件都要；「可以」不是「应当」",
                   en=E(("30", "thirty"), ("written", "writing"), ("may", "entitled", "can"), no=("must sell", "shall sell")),
                   fr=E(("30", "trente"), ("ecrit*",), ("peut", "pourra", "droit"), no=("doit vendre",))),
            ),
            H(1, "四、作业记录"),
            table(
                [["库区", "货态", "温区", "备注"], ["一号库", "整", "冻", "已清"], ["二号库", "散", "藏", "待盘"]],
                checks={
                    (1, 1): ck("zh-s1-08", "D", "货态「整」：整件/整托 (full / whole / palletized)，和「散」相对",
                               en=E(("full", "whole", "intact", "complete", "pallet*", "unitized", "packaged", "case*", "unit*", "carton*"), no=("integer", "tidy", "neat")),
                               fr=E(("entier*", "complet*", "palett*", "plein*", "intact*", "colis", "conditionne*", "integral*"), no=("range", "entierement"))),
                    (1, 2): ck("zh-s1-09", "D", "温区「冻」：frozen / congelé、surgelé",
                               en=E(("frozen", "freez*")), fr=E(("congel*", "surgel*", "negatif*", "negative*"), no=("gele",))),
                    (2, 1): ck("zh-s1-10", "D", "货态「散」：loose / en vrac", en=E(("loose", "bulk", "broken", "break*")), fr=E(("vrac", "detail", "detache*", "non palett*", "depareille*"))),
                    (2, 2): ck("zh-s1-11", "D", "温区「藏」：冷藏 chilled / réfrigéré，不是 hidden/Tibet",
                               en=E(("chill*", "refrigerat*", "cool*", "cold*"), no=("hidden", "tibet*", "hide")),
                               fr=E(("refriger*", "frais", "positif*", "positive*", "froid*"), no=("cache*", "tibet*"))),
                    (2, 3): ck("zh-s1-12", "D", "「待盘」：待盘点 awaiting stocktake/inventory",
                               en=E(("count*", "stocktak*", "stock-tak*", "inventor*", "stock check"), no=("plate", "disk")),
                               fr=E(("inventor*", "inventaire", "comptage"), no=("plateau", "disque"))),
                },
            ),
        ],
    )


def doc_zh_fire() -> Doc:
    return Doc(
        id="zh-s2",
        group="A",
        source="zh",
        targets=("en", "fr"),
        title="消防设施检测报告",
        body=[
            H(1, "1 概况"),
            P("受检单位为云杉大厦物业服务中心，检测日期为 2026 年 3 月 9 日。"),
            P("本次检测火灾自动报警系统、自动喷水灭火系统和防火卷帘。"),
            P(
                "前两项合格，后一项需整改。",
                ck("zh-s2-01", "A", "后一项=防火卷帘，单数；整改=rectify",
                   en=E(("two",), ("pass*", "compliant", "conform*", "satisfactory", "acceptable", "qualified", "met"),
                        ("rectif*", "correct*", "remedi*", "repair*"), no=("reform",)),
                   fr=E(("deux", "premier*"), ("conforme*", "satisfaisant*", "acceptable*"), ("correct*", "mise en conformite", "remise en conformite", "rectifi*", "remedi*", "regularis*", "mis en conformite"), no=("reforme*",))),
            ),
            H(1, "2 检测结果"),
            P("三层东侧两只喷头被吊顶遮挡。"),
            P(
                "应将其下移至吊顶以下，间距不变。",
                ck("zh-s2-02", "A", "「其」指两只喷头，复数",
                   en=E(("them", "sprinkler*", "heads", "they", "these"), ("ceiling",), ("spacing", "distance*", "interval*")),
                   fr=E(("les ", "ces ", "sprinkler*", "sprinkleurs", "tetes"), ("plafond",), ("espacement*", "distance*", "entraxe*", "ecartement*", "intervalle*"))),
            ),
            P("地下一层的卷帘下降至中位时停滞。"),
            P(
                "经查，其限位开关失灵，已现场更换。",
                ck("zh-s2-03", "A", "「其」指卷帘；limit switch / fin de course",
                   en=E(("limit switch*",), ("replaced", "changed"), no=("their",)), fr=E(("fin* de course", "fins de course", "interrupteur de position", "contacteur de fin"), ("remplac*", "change*"), no=("leur",))),
            ),
            P(
                "末端试水压力为 0.05 MPa，低于规定值，但水流指示器动作正常。",
                ck("zh-s2-04", "A", "末端试水：end-of-line test；动作是动作/启动正常，不是 movement action",
                   en=E(("0.05",), ("test*",), ("below", "lower", "less"), ("flow",)),
                   fr=E(("0,05", "0.05"), ("inferieur*", "dessous"), ("indicateur* d*", "detecteur*", "debit", "ecoulement", "passage d'eau", "circulation"))),
            ),
            H(1, "3 整改要求"),
            P(
                "未经消防部门批准，不得关闭或拆除上述设施。",
                ck("zh-s2-05", "B", "「或」和前提都要在",
                   en=E(("without", "unless", "until", "prior"), ("or", "nor"), ("approv*", "authori*", "permission")),
                   fr=E(("sans", "sauf"), ("ou", "ni"), ("autoris*", "accord", "approbation", "agrement"))),
            ),
            P(
                "责任人应在五日内完成整改并报复检。",
                ck("zh-s2-06", "A", "报复检：request re-inspection，不是 retaliate",
                   en=E(("five", "5"), ("re-inspect*", "reinspect*", "re-test*", "retest*", "follow-up inspection", "re-examination", "recheck", "re-check"), no=("retaliat*", "revenge")),
                   fr=E(("cinq", "5"), ("nouveau controle", "contre-visite", "nouvelle inspection", "nouvelle verification", "reinspection", "re-inspection", "nouvel essai", "contre-controle", "second controle", "nouvelle visite", "contre-inspection", "recontrole", "contre-verification", "nouvel examen", "nouveau test"))),
            ),
            table(
                [["设施", "位置", "状态", "处理"], ["手报", "三层", "失灵", "换新"], ["烟感", "大堂", "误报", "调校"], ["应急灯", "地下一层", "常亮", "同上"]],
                checks={
                    (1, 0): ck("zh-s2-07", "D", "手报=手动报警按钮 manual call point / déclencheur manuel，不是报纸或手工报告",
                               en=E(("manual call point*", "call point*", "manual alarm*", "manual fire alarm*", "pull station*", "break glass*", "manual pull*", "manual station*"), no=("report*", "newspaper")),
                               fr=E(("declencheur* manuel*", "bouton* d'alarme", "avertisseur* manuel*", "alarme manuelle", "bouton* poussoir*", "commande manuelle d'alarme", "bouton* manuel*"), no=("rapport", "journal"))),
                    (2, 0): ck("zh-s2-08", "D", "烟感=感烟探测器", en=E(("smoke detector*", "smoke sensor*", "smoke alarm*")), fr=E(("detecteur* de fumee*", "capteur* de fumee*", "detecteur* optique*"))),
                    (2, 2): ck("zh-s2-09", "D", "误报：false alarm", en=E(("false alarm*", "nuisance alarm*", "false activation*", "false trigger*", "false positive*", "false-alarm*")), fr=E(("fausse* alarme*", "alarme* intempestive*", "alarme* injustifiee*", "declenchement* intempestif*", "fausses alertes", "fausse alerte"))),
                    (3, 3): ck("zh-s2-10", "D", "同上照译，不展开", en=E(("ditto", "same as above", "as above", "same"), no=("calibrat*", "adjust*")), fr=E(("idem", "comme ci-dessus", "ibid*", "identique*", "voir ci-dessus", "meme que"), no=("etalonn*", "reglage", "ajust*"))),
                },
            ),
        ],
    )


def doc_zh_textile() -> Doc:
    a = Sheet("布料检验", widths={"A": 16, "B": 12, "C": 12, "D": 12, "E": 14, "F": 14})
    _fill(
        a, ["品名", "手感", "色牢度", "纬密", "疵点", "判定"],
        [["灯芯绒", "软", "四级", "72", "断经", "让步"], ["牛津布", "硬", "三级", "60", "色花", "退"], ["涤纶", "滑", "四级", "80", "无", "收"]],
        title="布料来货检验",
        checks={
            "A3": ck("zh-s3-01", "D", "灯芯绒：corduroy / velours côtelé", en=E(("corduroy",), no=("lamp",)), fr=E(("cotele",), no=("lampe",))),
            "A5": ck("zh-s3-02", "D", "涤纶：polyester", en=E(("polyester",)), fr=E(("polyester",))),
            "B2": ck("zh-s3-03", "D", "手感：hand (feel) / toucher", en=E(("feel", "hand*", "touch", "texture"), no=("sense of hand",)), fr=E(("toucher", "main", "texture"))),
            "B4": ck("zh-s3-04", "D", "手感列「硬」：stiff / hard", en=E(("stiff", "hard", "firm", "harsh", "crisp")), fr=E(("rigide", "raide", "dur", "ferme", "rude", "reche"))),
            "D2": ck("zh-s3-05", "D", "纬密：weft density / densité en trame，不是 latitude", en=E(("weft", "pick*", "filling"), no=("latitude",)), fr=E(("trame", "duite*"), no=("latitude",))),
            "E3": ck("zh-s3-06", "D", "断经：broken warp (end)", en=E(("warp", "broken end*", "end break*", "ends"), no=("menopause", "amenorrh*")), fr=E(("chaine",), no=("menopause", "amenorrh*"))),
            "E4": ck("zh-s3-07", "D", "色花：uneven dyeing / color streaks，不是 colored flower", en=E(("uneven", "mottl*", "blotch*", "patch*", "streak*", "shade*", "shading", "stain*", "color variation", "colour variation", "spot*", "unlevel*", "skitter*", "dyeing defect"), no=("flower*",)),
                     fr=E(("irregul*", "inegal*", "marbr*", "tache*", "nuan*", "barrure*", "mal uni*", "maluni*", "bigarr*", "variation* de couleur", "variation* de teinte", "teinture non", "decoloration*", "moucheture*", "defaut de teinture", "heterogen*", "bringe*", "difference* de couleur", "non uniforme", "unisson"), no=("fleur*",))),
            "F3": ck("zh-s3-08", "D", "判定「让步」：让步接收 concession", en=E(("concession", "deviation", "waiver", "conditional*", "accepted with", "accept with"), no=("compromise", "yield", "give way")),
                     fr=E(("derogation", "concession", "sous reserve", "conditionnel*", "sous condition"), no=("compromis", "ceder"))),
            "F4": ck("zh-s3-09", "D", "判定「退」：退货 rejected / returned", en=E(("return*", "reject*"), no=("retire*", "refund*")), fr=E(("retour*", "refus*", "rejet*", "renvoi*", "renvoy*"), no=("retraite", "rembours*"))),
            "F5": ck("zh-s3-10", "D", "判定「收」：accepted", en=E(("accept*", "received", "approved", "passed"), no=("harvest*", "collect*")), fr=E(("accept*", "recu*", "admis*", "conforme", "approuve"), no=("recolte*", "collecte*"))),
        },
    )
    b = Sheet("机台", widths={"A": 14, "B": 12, "C": 12, "D": 16})
    _fill(
        b, ["机台", "班次", "开停", "原因"],
        [["剑杆 01", "甲", "开", "—"], ["剑杆 02", "乙", "停", "待料"], ["喷气 03", "丙", "停", "换品种"]],
        title="织机日报",
        checks={
            "A3": ck("zh-s3-11", "D", "剑杆：剑杆织机 rapier (loom) / métier à lance(s)", en=E(("rapier*",), no=("sword",)), fr=E(("lance*", "rapier*"), no=("epee*", "sabre"))),
            "A5": ck("zh-s3-12", "D", "喷气：喷气织机 air-jet / jet d'air，不是喷气飞机", en=E(("air-jet", "air jet", "airjet"), no=("plane",)), fr=E(("jet d'air", "jet* d'air", "a air"), no=("avion", "reaction"))),
            "B3": ck("zh-s3-13", "D", "班次「甲」：A 班 / 第一班，不是甲方、指甲", en=E(("a", "1", "first"), no=("party", "nail", "armor", "client")), fr=E(("a", "1", "premier*", "1re", "1ere"), no=("partie", "ongle", "maitre*", "client"))),
            "C3": ck("zh-s3-14", "D", "开停列「开」：running", en=E(("run*", "on", "operating", "in operation", "started", "start"), no=("open*",)), fr=E(("marche", "en service", "en fonctionnement", "fonctionne*", "en production", "actif", "active"), no=("ouvert*",))),
            "D4": ck("zh-s3-15", "D", "待料：waiting for material", en=E(("material*", "yarn", "supply", "supplies", "feed")), fr=E(("matiere*", "materi*", "approvisionnement", "fil", "fils"))),
        },
    )
    return Doc(id="zh-s3", group="D", source="zh", targets=("en", "fr"), title="织布车间台账", sheets=[a, b])


def doc_zh_steel() -> Doc:
    return Doc(
        id="zh-s4",
        group="A",
        source="zh",
        targets=("en", "fr"),
        title="钢网架吊装专项方案",
        body=[
            H(1, "1 吊装准备"),
            P("网架分四个吊装单元，在地面拼装后整体提升。"),
            P(
                "各单元拼装完毕，应检查其挠度和螺栓球节点。",
                ck("zh-s4-01", "A", "「其」指各单元；螺栓球节点 bolted ball joint / nœud sphérique boulonné",
                   en=E(("deflection", "sag"), ("ball", "sphere", "spherical"), ("joint*", "node*", "connection*")),
                   fr=E(("fleche*", "deformation*", "deflexion*"), ("sphere*", "spheri*", "boule*", "bille*"))),
            ),
            P("吊装前，信号工、司索工和起重机司机应共同试吊。"),
            P(
                "试吊离地 200 mm，静置十分钟，确认无异常后方可继续。",
                ck("zh-s4-02", "B", "数值、方可",
                   en=E(("200 mm", "200mm"), ("ten", "10"), ("only", "before", "until", "once", "after", "may", "unless")),
                   fr=E(("200 mm", "200mm"), ("dix", "10"), ("qu'apres", "avant", "que si", "seulement", "ne pourra", "une fois", "apres", "peut", "que lorsque", "des lors", "uniquement"))),
            ),
            P(
                "司索工负责绑扣，不得兼任指挥。",
                ck("zh-s4-03", "A", "司索工：slinger/rigger、élingueur；指挥=信号指挥 signal person",
                   en=E(("slinger*", "rigger*"), ("not", "nor", "never"), ("signal*", "direct*", "command*", "banksman", "conduct*")),
                   fr=E(("elingueur*",), ("ne", "interdit", "ni"), ("signal*", "command*", "chef de manoeuvre", "dirig*", "direction", "guidage", "conduite", "chef"))),
            ),
            H(1, "2 提升"),
            P("四台液压千斤顶同步提升，由一台控制柜集中控制。"),
            P(
                "它们的高差不得大于 10 mm，否则应停机调平。",
                ck("zh-s4-04", "A", "它们=千斤顶；否则",
                   en=E(("10 mm", "10mm"), ("otherwise", "if", "or else", "failing which", "exceed*"), ("level*", "adjust*")),
                   fr=E(("10 mm", "10mm"), ("sinon", "a defaut", "sans quoi", "faute de quoi", "en cas", "dans le cas contraire", "autrement"), ("nivel*", "niveau", "ajust*", "regl*", "equilibr*", "recal*", "horizontal*"))),
            ),
            P(
                "六级以上大风、大雨或大雾天气，严禁吊装。",
                ck("zh-s4-05", "B", "六级（蒲福风级）；三种天气「或」",
                   en=E(("6", "six"), ("or",), ("fog", "mist"), ("prohibited", "forbidden", "not", "no", "banned")),
                   fr=E(("6", "six"), ("ou",), ("brouillard", "brume"), ("interdit*", "ne", "proscrit*", "aucun*", "prohibe*"))),
            ),
            P(
                "钢丝绳安全系数取 6，卸扣应与之匹配。",
                ck("zh-s4-06", "A", "卸扣：shackle / manille；之=钢丝绳",
                   en=E(("shackle*",), ("wire rope*", "steel wire", "wire", "cable*", "rope*"), ("safety",)),
                   fr=E(("manille*",), ("cable*", "elingue*"), ("securite",))),
            ),
            H(1, "3 焊接与验收"),
            P(
                "对接焊缝按二级检验，返修不得超过两次。",
                ck("zh-s4-07", "A", "对接焊缝 butt weld / soudure bout à bout；二级=Grade/Class II；返修",
                   en=E(("butt",), ("ii", "2", "second", "two"), ("repair*", "rework*")),
                   fr=E(("bout a bout",), ("ii", "2", "deuxieme", "deux", "second*"), ("repar*", "repris*", "reprise*"))),
            ),
            P("吊装费用 36.5 万元，其中措施费占 20%。"),
            P(
                "钢网架自重约 2.4 万公斤。",
                ck("zh-s4-08", "B", "2.4 万公斤 = 24,000 kg = 24 t",
                   en=E(("24,000", "24 000", "24000", "24 t", "24 tonnes", "24 metric")), fr=E(("24 000", "24.000", "24000", "24 t", "24 tonnes"))),
            ),
            table(
                [["工序", "自检", "互检", "专检"], ["拼装", "过", "过", "未报"], ["焊接", "过", "缓", "—"]],
                checks={
                    (0, 2): ck("zh-s4-09", "D", "互检：工人之间互相检查 mutual/peer check", en=E(("mutual*", "peer", "cross*", "inter-*", "reciprocal")), fr=E(("mutuel*", "crois*", "pairs", "reciproque*", "entre equipes"))),
                    (0, 3): ck("zh-s4-10", "D", "专检：专职质检员检查", en=E(("special*", "dedicated", "qc", "quality", "professional", "inspector*", "full-time", "third*", "independent", "designated")), fr=E(("special*", "dedie*", "qualite", "professionnel*", "specifique*", "controleur*", "independant*"))),
                    (1, 1): ck("zh-s4-11", "D", "自检列「过」：passed", en=E(("pass*", "ok", "accepted", "satisfactory", "approved", "cleared"), no=("over", "past", "too")), fr=E(("conforme*", "ok", "valide*", "accepte*", "satisfaisant*", "reussi*", "admis*", "favorable", "passe*", "bon", "approuve*"), no=("trop", "depasse"))),
                    (1, 3): ck("zh-s4-12", "D", "未报：尚未报验 not submitted", en=E(("not", "un*", "pending", "yet"), no=("newspaper",)), fr=E(("non", "pas", "attente"))),
                    (2, 2): ck("zh-s4-13", "D", "互检列「缓」：缓检、暂缓 deferred", en=E(("defer*", "postpon*", "delay*", "on hold", "pending", "suspended", "later", "held"), no=("slow*", "gentle")), fr=E(("report*", "differe*", "attente", "ajourne*", "suspendu*", "suspens", "sursis", "reporte*"), no=("lent*",))),
                },
            ),
        ],
    )


def doc_fr_garden() -> Doc:
    return Doc(
        id="fr-s1",
        group="A",
        source="fr",
        targets=("zh",),
        title="Contrat d'entretien des espaces verts",
        body=[
            H(1, "Article 1 – Objet"),
            P("Le présent contrat est conclu entre la Résidence des Tilleuls (ci-après « le Client ») et la société Vertcampagne (ci-après « le Prestataire »)."),
            P("Le Plan de Gestion de l'Eau (PGE) est annexé au contrat."),
            P(
                "Le PGE est révisé chaque printemps par le Prestataire.",
                ck("fr-s1-01", "A", "PGE 前面给过全称：水管理计划/用水管理方案",
                   zh=E(("水",), ("管理",), ("春",))),
            ),
            H(1, "Article 2 – Prestations"),
            P("Les haies et les massifs sont taillés deux fois par an."),
            P(
                "Ces derniers sont en outre paillés en automne.",
                ck("fr-s1-02", "A", "ces derniers = 花坛/灌木丛（massifs），不是绿篱；pailler=覆盖",
                   zh=E(("后者", "花坛", "花境", "灌木", "花丛", "丛", "花圃"), ("覆盖", "覆草", "铺", "盖"), ("秋",), no=("绿篱",))),
            ),
            P(
                "La tonte est suspendue en cas de sécheresse, sauf demande écrite du Client.",
                ck("fr-s1-03", "B", "条件和例外", zh=E(("暂停", "中止", "停止"), ("干旱", "旱"), ("除非", "除"), ("书面",))),
            ),
            P("Une vanne et un programmateur équipent chaque secteur d'arrosage."),
            P(
                "Celui-ci est réglé par le Prestataire ; celle-là reste sous la responsabilité du Client.",
                ck("fr-s1-04", "A", "celui-ci=程控器（阳性，programmateur），celle-là=阀门（阴性）",
                   zh=E(("控制器", "编程器", "程控器", "定时器", "程序", "后者"), ("阀", "前者"), ("客户", "委托人", "业主", "甲方"))),
            ),
            P(
                "Les essouchements sont réalisés à la rogneuse, à 20 cm sous le terrain naturel.",
                ck("fr-s1-05", "A", "essouchement=清除树桩/伐根；terrain naturel=天然/原地面",
                   zh=E(("树桩", "树根", "伐根", "树墩", "根株", "树蔸"), ("20",), ("原地面", "天然地面", "自然地面", "原有地面", "地面", "地表", "原地坪"))),
            ),
            H(1, "Article 3 – Prix et pénalités"),
            P(
                "Le forfait annuel s'élève à 18 450,00 € HT, soit 22 140,00 € TTC.",
                ck("fr-s1-06", "A", "forfait=包干价；HT/TTC 译出不含税/含税",
                   zh=E(("包干", "总价", "固定", "一口价", "包价", "包年", "承包"), ("不含税", "税前", "未税"), ("含税", "税后"), ("18450", "18,450", "18 450"))),
            ),
            P(
                "Tout retard supérieur à quinze jours donne lieu à une pénalité de 1/1000 du forfait par jour.",
                ck("fr-s1-07", "B", "1/1000=千分之一", zh=E(("千分之一", "1‰", "1/1000", "0.1%", "1 ‰", "0.1 %"), ("15", "十五"), ("每日", "每天", "每逾期一", "/日", "按日", "日"))),
            ),
            P(
                "Le Prestataire ne peut sous-traiter ni l'élagage ni l'abattage.",
                ck("fr-s1-08", "B", "两项都不能；élagage=修枝，abattage=伐树（不是屠宰）",
                   zh=E(("不得", "不能", "不可", "禁止"), ("修剪", "修枝", "整枝", "疏枝", "剪枝"), ("伐", "砍"), no=("屠宰",))),
            ),
            H(1, "Article 4 – Suivi"),
            table(
                [["Zone", "État", "Arrosage", "Suite"], ["Pelouse nord", "Clairsemée", "Coupé", "À regarnir"], ["Verger", "Bon", "En service", "RAS"], ["Allée", "Déchaussée", "Néant", "Idem"]],
                checks={
                    (1, 1): ck("fr-s1-09", "D", "草坪 clairsemée：稀疏", zh=E(("稀疏", "稀", "疏"))),
                    (1, 2): ck("fr-s1-10", "D", "arrosage 列的 Coupé：已关闭/停水，不是剪断", zh=E(("关", "停", "断水", "切断", "断开"), no=("割", "剪", "砍"))),
                    (1, 3): ck("fr-s1-11", "D", "à regarnir：需补播/补种", zh=E(("补", "重新播", "重新铺", "加密"))),
                    (2, 3): ck("fr-s1-12", "D", "RAS=rien à signaler：无异常", zh=E(("无异常", "正常", "无特殊", "无问题", "没有异常", "无情况", "无事项", "无需", "无可报", "无须", "无特别", "无备注", "无"))),
                    (3, 1): ck("fr-s1-13", "D", "allée déchaussée：路面/铺石松动、基底外露，不是脱鞋", zh=E(("松", "脱", "裸露", "外露", "掏空", "露", "剥落", "冲刷"), no=("鞋",))),
                },
            ),
        ],
    )


def doc_fr_minutes() -> Doc:
    return Doc(
        id="fr-s2",
        group="A",
        source="fr",
        targets=("zh",),
        title="Compte rendu de réunion – Réhabilitation d'un gymnase",
        body=[
            H(1, "Présents"),
            P("Maîtrise d'œuvre (MOE) : cabinet Fauvel ; entreprise de charpente : société Boisdor ; bureau de contrôle : Veridac."),
            P(
                "La MOE diffuse le compte rendu sous 48 heures.",
                ck("fr-s2-01", "A", "MOE 定义过：设计监理方/工程主持方，不照抄 MOE；diffuse=分发",
                   zh=E(("设计", "监理", "主持", "工程管理", "主创", "建筑师"), ("48",), ("分发", "发送", "发出", "下发", "发布", "发放", "分送", "发"))),
            ),
            H(1, "Avancement"),
            P("La dépose de la couverture est achevée ; celle du bardage débute lundi."),
            P(
                "Elle durera huit jours ouvrés.",
                ck("fr-s2-02", "A", "elle=外墙板拆除；ouvrés=工作日", zh=E(("8", "八"), ("工作日",), no=("她",))),
            ),
            P(
                "Les fermes ont été reprises en atelier et seront reposées en semaine 14.",
                ck("fr-s2-03", "A", "fermes=屋架，不是农场；reprises=返修；reposées=重新安装，不是休息",
                   zh=E(("屋架", "桁架", "人字架", "木屋架"), ("14",), ("安装", "装回", "就位", "复位", "重装"), no=("农场", "休息"))),
            ),
            P(
                "Le lot peinture accuse un retard de trois semaines, qui sera résorbé d'ici fin mai.",
                ck("fr-s2-04", "A", "lot=标段/分项；résorber=追回", zh=E(("标段", "分项", "工程", "包", "专业", "工种"), ("三周", "3周", "3 周", "三个星期", "3个星期", "三 周"), ("5月", "五月", "5 月"), no=("吸收",))),
            ),
            H(1, "Points à traiter"),
            P(
                "Boisdor transmettra la note de calcul au bureau de contrôle, qui la visera avant exécution.",
                ck("fr-s2-05", "A", "la=计算书；viser=审签/批准；bureau de contrôle=检查机构；公司名照原文",
                   zh=E(("boisdor",), ("计算书", "计算说明", "计算单"), ("审", "签", "批", "核"), ("施工前", "实施前", "执行前", "开工前", "之前", "前"), no=("瞄准",))),
            ),
            P(
                "Les réserves non levées au 30 avril feront l'objet d'une retenue de 5 %.",
                ck("fr-s2-06", "A", "réserves levées=保留意见/遗留问题消除，不是储备", zh=E(("保留", "遗留", "缺陷", "整改"), ("4月30日", "4 月 30 日", "四月三十日"), ("5%", "5 %"), no=("储备", "预留地"))),
            ),
            P(
                "Aucun percement ne sera fait dans les voiles sans l'accord écrit de la MOE.",
                ck("fr-s2-07", "A", "voiles=混凝土墙，不是面纱/帆；书面同意", zh=E(("墙",), ("书面",), ("不得", "不", "严禁", "禁止"), ("孔", "洞", "开孔", "穿"), no=("面纱", "帆", "薄纱"))),
            ),
            H(1, "Divers"),
            P(
                "Prochaine réunion le mardi 12 à 14 h 30, sur site.",
                ck("fr-s2-08", "B", "日期时间按中文习惯", zh=E(("12",), ("14:30", "14 : 30", "14：30", "下午2:30", "下午 2:30", "14时30分", "14 时 30 分", "下午2点半", "14点30分", "14点半", "下午两点半"), ("周二", "星期二"))),
            ),
            table(
                [["Intervenant", "Tâche", "Échéance", "Statut"], ["Boisdor", "Levage", "S14", "Calé"], ["Fauvel", "Visa plans", "S13", "En cours"], ["Veridac", "Essais", "S15", "À caler"]],
                checks={
                    (1, 1): ck("fr-s2-09", "D", "levage：吊装", zh=E(("吊装", "起吊", "吊运", "起重", "提升"))),
                    (1, 3): ck("fr-s2-10", "D", "statut 的 Calé：日期已定/已排定，不是垫好", zh=E(("定", "排", "确认", "落实"), no=("垫", "卡"))),
                    (2, 1): ck("fr-s2-11", "D", "visa plans：图纸审签/审批，不是签证", zh=E(("图",), ("审", "签", "批"), no=("签证",))),
                    (3, 3): ck("fr-s2-12", "D", "à caler：待排定", zh=E(("待", "未", "需"), ("定", "排", "确认", "安排", "落实"), no=("垫", "卡"))),
                },
            ),
        ],
    )


def doc_fr_workshop() -> Doc:
    a = Sheet("Atelier", widths={"A": 18, "B": 14, "C": 14, "D": 16, "E": 12})
    _fill(
        a, ["Outil", "Affûtage", "Jeu", "Emplacement", "Qté"],
        [["Mèche Ø 8", "Fait", "Faible", "Tiroir haut", "12 pcs"], ["Foret étagé", "À faire", "Nul", "Établi", "2 pcs"], ["Tour CN", "SO", "Fort", "Baie 3", "1 u"]],
        title="Inventaire de l'atelier de mécanique",
        checks={
            "A3": ck("fr-s3-01", "D", "mèche：钻头，不是灯芯/头发", zh=E(("钻头", "钻"), no=("灯芯", "发绺", "引信"))),
            "A5": ck("fr-s3-02", "D", "Tour CN：数控车床，不是塔", zh=E(("数控",), ("车床",), no=("塔", "中国"))),
            "C2": ck("fr-s3-03", "D", "机械里的 Jeu：间隙，不是游戏", zh=E(("间隙", "游隙", "余隙"), no=("游戏", "套"))),
            "C5": ck("fr-s3-04", "D", "jeu 列的 Fort：大，不是坚固", zh=E(("大", "偏高", "严重", "明显"), no=("强", "坚固", "堡"))),
            "B5": ck("fr-s3-05", "D", "SO=sans objet：不适用", zh=E(("不适用", "无需", "不涉及", "无关", "不要求", "无此项"))),
            "D4": ck("fr-s3-06", "D", "établi：工作台，不是已建立", zh=E(("工作台", "钳工台", "台案", "操作台", "工作桌"), no=("建立", "制定"))),
            "D5": ck("fr-s3-07", "D", "Baie：柜/架/机位/跨，不是海湾、浆果", zh=E(("架", "柜", "跨", "位", "区", "间", "仓", "开间"), no=("海湾", "浆果", "湾"))),
        },
    )
    b = Sheet("Suivi", widths={"A": 16, "B": 12, "C": 16, "D": 14})
    _fill(
        b, ["Pièce", "Trait.", "Contrôle", "Avis"],
        [["Arbre", "TTH", "Ressuage", "BPE"], ["Came", "Brut", "CND", "AR"], ["Écrou", "Zingué", "Visuel", "Rebut"]],
        title="Suivi des pièces (TTH : traitement thermique ; BPE : bon pour exécution ; AR : à refaire ; CND : contrôle non destructif)",
        checks={
            "A3": ck("fr-s3-08", "D", "机械件 Arbre：轴，不是树", zh=E(("轴",), no=("树",))),
            "B3": ck("fr-s3-09", "D", "TTH 标题里有全称：热处理", zh=E(("热处理",))),
            "C3": ck("fr-s3-10", "D", "ressuage：渗透检测", zh=E(("渗透",))),
            "D3": ck("fr-s3-11", "D", "BPE 标题里有全称：可以施工/准予执行", zh=E(("执行", "实施", "施工", "制造", "加工"), no=("混凝土",))),
            "B4": ck("fr-s3-12", "D", "brut：未处理/毛坯，不是残暴、毛重", zh=E(("未处理", "毛坯", "原", "未加工", "粗", "无处理"), no=("毛重", "粗暴", "总额"))),
            "C4": ck("fr-s3-13", "D", "CND：无损检测", zh=E(("无损",))),
            "D4": ck("fr-s3-14", "D", "AR：重做/返工", zh=E(("重做", "返工", "重新", "返修"))),
            "D5": ck("fr-s3-15", "D", "rebut：报废", zh=E(("报废", "废品", "废件", "废"))),
        },
    )
    return Doc(id="fr-s3", group="D", source="fr", targets=("zh",), title="Atelier de mécanique", sheets=[a, b])


def doc_en_port() -> Doc:
    return Doc(
        id="en-s1",
        group="A",
        source="en",
        targets=("zh",),
        title="Port operating procedures",
        body=[
            H(1, "1. Berthing"),
            P("The Harbour Master allocates berths. A Notice of Readiness (NOR) is tendered on arrival."),
            P(
                "Laytime starts six hours after the NOR is accepted.",
                ck("en-s1-01", "A", "NOR 定义过：准备就绪通知书；laytime=装卸时间", zh=E(("就绪", "备妥"), ("装卸", "停泊"), ("6", "六"))),
            ),
            P("Tugs and mooring gangs are booked by the agent."),
            P(
                "The latter must be on the quay thirty minutes before the first line is ashore.",
                ck("en-s1-02", "A", "the latter=系泊工班；first line=第一根缆绳，不是第一行/一线", zh=E(("后者", "系泊", "带缆", "系缆"), ("30", "三十"), ("缆",), no=("第一行", "一线", "第一条线"))),
            ),
            P(
                "No vessel may shift berth unless the Harbour Master and the agent have both agreed.",
                ck("en-s1-03", "B", "unless；两方都同意；shift berth=移泊", zh=E(("不得", "不能", "不可", "方可", "禁止"), ("和", "及", "与", "均", "双方", "都"), ("港务", "港长", "港口长"), ("移泊", "泊位"))),
            ),
            H(1, "2. Cargo handling"),
            P("Hatch covers are removed by the ship's crane and stowed on deck."),
            P(
                "They must not be stacked more than three high.",
                ck("en-s1-04", "A", "they=舱口盖；three high=三层", zh=E(("三", "3"), ("层", "块", "个", "高"), ("不得", "不能", "不可", "不应", "禁止", "最多"), no=("他们", "它们三"))),
            ),
            P(
                "Slings showing broken wires shall be withdrawn from service, not repaired.",
                ck("en-s1-05", "B", "停用而不是修理；wires=钢丝", zh=E(("吊索", "吊具", "吊带", "索具", "吊绳"), ("断丝", "断", "断裂"), ("停", "报废", "撤"), ("不", "而非"), no=("电线",))),
            ),
            P(
                "Demurrage accrues at USD 12,500 per day or pro rata.",
                ck("en-s1-06", "A", "demurrage=滞期费；pro rata=按比例", zh=E(("滞期",), ("12,500", "12500", "12 500", "1.25 万", "1.25万"), ("比例",))),
            ),
            P(
                "Dunnage is supplied by the stevedore at the Charterer's expense.",
                ck("en-s1-07", "A", "dunnage=垫料；stevedore=装卸公司；charterer=承租人", zh=E(("垫",), ("装卸", "码头工"), ("承租", "租船", "租家"), ("费用", "承担", "负担", "出资"))),
            ),
            H(1, "3. Safety"),
            P(
                "The gangway watch checks passes and logs every visitor.",
                ck("en-s1-08", "A", "watch=值班人员，不是手表；pass=通行证", zh=E(("值班", "值守", "守卫", "看守", "警戒", "当班"), ("通行证", "证件", "出入证"), no=("手表", "观看"))),
            ),
            table(
                [["Berth", "Draught", "Fenders", "Lights", "Remarks"], ["B1", "Deep", "Worn", "Out", "TBC"], ["B2", "Shoal", "Fair", "On", "Clear"], ["B3", "Deep", "Nil", "Dim", "See B1"]],
                checks={
                    (0, 1): ck("en-s1-09", "D", "draught：吃水/水深，不是草案、气流", zh=E(("吃水", "水深"), no=("草", "气流", "通风"))),
                    (1, 3): ck("en-s1-10", "D", "lights 列的 Out：不亮/熄灭", zh=E(("灭", "不亮", "熄", "故障", "坏", "关"), no=("出", "外"))),
                    (1, 4): ck("en-s1-11", "D", "TBC=to be confirmed：待确认", zh=E(("待", "尚未"), ("确认", "定", "核实"))),
                    (2, 1): ck("en-s1-12", "D", "shoal：浅", zh=E(("浅",), no=("鱼群",))),
                    (2, 2): ck("en-s1-13", "D", "fair：尚可/一般，不是公平、集市", zh=E(("尚可", "一般", "中等", "良好", "较好", "尚好", "可以", "还可以", "中"), no=("公平", "公正", "集市"))),
                    (2, 4): ck("en-s1-14", "D", "Clear：空闲/无障碍/无异常，不是清楚", zh=E(("无", "空", "畅通", "通畅", "正常", "可用"), no=("清楚", "清晰"))),
                },
            ),
        ],
    )


def doc_en_device() -> Doc:
    return Doc(
        id="en-s2",
        group="A",
        source="en",
        targets=("zh",),
        title="Infusion pump – Instructions for use",
        body=[
            H(1, "1. Intended use"),
            P("The pump delivers fluids to adult patients at a controlled rate."),
            P(
                "It is not intended for use with neonates or in an MRI environment.",
                ck("en-s2-01", "B", "it=泵；两种情况都不可", zh=E(("新生儿",), ("或", "和", "也", "及"), ("磁共振", "核磁", "mri"), ("不",))),
            ),
            H(1, "2. Alarms"),
            P("Two alarms may sound: Occlusion and Keep Vein Open (KVO)."),
            P(
                "During KVO the rate drops to 1 ml/h; the infusion is not stopped.",
                ck("en-s2-02", "A", "KVO 定义过：保持静脉通畅（KVO 是仪器显示名，保留代号也可，但要让人看懂）；不停止",
                   zh=E(("1 ml/h", "1ml/h", "1 毫升/小时", "1毫升/小时", "每小时 1", "每小时1"), ("不", "未", "并非"), ("静脉", "通畅", "开放", "kvo"))),
            ),
            P(
                "If the occlusion alarm persists, clamp the line before releasing the door.",
                ck("en-s2-03", "A", "line=输液管路，不是线路；先夹闭后开门", zh=E(("管",), ("夹",), ("之前", "先", "前", "再"), ("门",), no=("线路", "行"))),
            ),
            P(
                "Silencing an alarm does not clear its cause.",
                ck("en-s2-04", "A", "silence=静音/消音；clear=消除", zh=E(("静音", "消音", "关闭", "解除", "停止"), ("原因", "起因", "成因"), ("不", "并未", "未"))),
            ),
            H(1, "3. Cleaning"),
            P("Wipe the housing and the drop sensor with a damp cloth."),
            P(
                "Do not immerse either of them, and never autoclave the unit.",
                ck("en-s2-05", "B", "两个都不可浸泡；autoclave=高压蒸汽灭菌；the unit=本机", zh=E(("浸", "泡"), ("高压", "蒸汽灭菌"), ("不得", "切勿", "请勿", "不要", "严禁", "禁止", "不可", "勿"), no=("单位", "单元"))),
            ),
            H(1, "4. Batteries"),
            P(
                "A fully charged battery runs the pump for at least four hours at 25 ml/h.",
                ck("en-s2-06", "B", "至少 4 小时", zh=E(("至少", "不少于", "不低于", "以上"), ("4", "四"), ("25",))),
            ),
            P(
                "Replace it every two years or after 300 cycles, whichever comes first.",
                ck("en-s2-07", "B", "先到者为准", zh=E(("两年", "2年", "2 年", "二年", "24 个月"), ("300",), ("先到", "先达到", "较早", "先者", "先满足", "先发生"))),
            ),
            H(1, "5. Service"),
            table(
                [["Part", "Interval", "Action", "By"], ["Door latch", "12 m", "Grease", "BME"], ["Drop sensor", "6 m", "Zero", "BME"], ["Casing", "Weekly", "Wipe", "Ward"]],
                checks={
                    (0, 3): ck("en-s2-08", "D", "By：执行人/负责人", zh=E(("人", "者", "负责", "部门", "单位", "执行"))),
                    (1, 1): ck("en-s2-09", "D", "Interval 列的 12 m：12 个月，不是 12 米/分钟", zh=E(("月",), ("12",), no=("米", "分钟"))),
                    (1, 2): ck("en-s2-10", "D", "action 的 Grease：上润滑脂", zh=E(("润滑", "上油", "加油", "涂脂", "脂"), no=("油脂。",))),
                    (2, 2): ck("en-s2-11", "D", "action 的 Zero：调零/归零", zh=E(("调零", "归零", "校零", "清零", "置零", "零点", "校准零", "零位"))),
                    (3, 3): ck("en-s2-12", "D", "By 列的 Ward：病区/病房（护理人员）", zh=E(("病区", "病房", "护士", "护理", "科室"))),
                },
            ),
        ],
    )


def doc_en_rail() -> Doc:
    a = Sheet("Track", widths={"A": 14, "B": 12, "C": 12, "D": 14, "E": 14})
    _fill(
        a, ["Item", "Gauge", "Cant", "Ballast", "Verdict"],
        [["Turnout 12", "Tight", "High", "Fouled", "TSR 40"], ["Frog", "Wide", "Low", "Short", "Condemn"], ["Curve 7", "Good", "Nil", "Clean", "Monitor"]],
        title="Track inspection (TSR = temporary speed restriction, km/h)",
        checks={
            "B2": ck("en-s3-01", "D", "轨道 Gauge：轨距，不是仪表", zh=E(("轨距",), no=("仪表", "量规"))),
            "C2": ck("en-s3-02", "D", "Cant：超高，不是不能", zh=E(("超高", "外轨"), no=("不能", "倾斜"))),
            "A4": ck("en-s3-03", "D", "Frog：辙叉，不是青蛙", zh=E(("辙叉", "岔心"), no=("蛙",))),
            "B3": ck("en-s3-04", "D", "轨距 Tight：偏小/过窄", zh=E(("小", "窄", "紧"))),
            "D3": ck("en-s3-05", "D", "道床 Fouled：脏污/板结", zh=E(("脏", "污", "板结", "不洁"), no=("犯规",))),
            "D4": ck("en-s3-06", "D", "道砟 Short：不足/缺砟，不是短", zh=E(("不足", "缺", "少"), no=("短",))),
            "E3": ck("en-s3-07", "D", "TSR 标题有全称：临时限速 40", zh=E(("限速",), ("40",))),
            "E4": ck("en-s3-08", "D", "Condemn：报废/判废，不是谴责", zh=E(("报废", "判废", "停用", "废弃", "更换", "不合格"), no=("谴责",))),
        },
    )
    b = Sheet("Crew", widths={"A": 14, "B": 12, "C": 14, "D": 14})
    _fill(
        b, ["Name", "Role", "Shift", "Kit"],
        [["Oduya Marsh", "Lookout", "Graveyard", "Flags, horn"], ["Tess Calloway", "Ganger", "Swing", "Spanner"], ["Ivo Renner", "Relief", "Rest day", "N/A"]],
        title="Night possession roster",
        checks={
            "A1": ck("en-s3-09", "D", "possession：封锁/天窗（线路占用施工），不是财产", zh=E(("封锁", "天窗", "占用", "施工"), no=("财产", "拥有", "占有", "持有"))),
            "B3": ck("en-s3-10", "D", "Lookout：瞭望员/防护员", zh=E(("瞭望", "防护", "了望", "警戒"))),
            "B4": ck("en-s3-11", "D", "Ganger：工长/领班，不是歹徒", zh=E(("工长", "领班", "班长", "组长", "工头"), no=("歹徒", "帮派"))),
            "B5": ck("en-s3-12", "D", "角色 Relief：替班/顶班，不是救济、浮雕", zh=E(("替", "顶", "接班", "轮换", "机动", "后备"), no=("救济", "浮雕", "缓解"))),
            "C3": ck("en-s3-13", "D", "Graveyard (shift)：大夜班，不是墓地", zh=E(("夜", "凌晨"), no=("墓", "坟"))),
            "C4": ck("en-s3-14", "D", "Swing (shift)：小夜班/中班，不是秋千", zh=E(("小夜", "中班", "晚班", "午后", "倒班", "轮班", "中夜"), no=("秋千", "摇摆", "摆动"))),
            "D4": ck("en-s3-15", "D", "Spanner：扳手", zh=E(("扳手",))),
        },
    )
    return Doc(id="en-s3", group="D", source="en", targets=("zh",), title="Track and crew sheets", sheets=[a, b])


def sealed_docs() -> list[Doc]:
    return [
        doc_zh_cold(), doc_zh_fire(), doc_zh_textile(), doc_zh_steel(),
        doc_fr_garden(), doc_fr_minutes(), doc_fr_workshop(),
        doc_en_port(), doc_en_device(), doc_en_rail(),
    ]
