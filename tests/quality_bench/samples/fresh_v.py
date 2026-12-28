"""Fresh questions for the prompt comparison of 2026-12 (``--docs fresh``), all made up.

Fields the other samples do not touch: lifts, laboratory, catering, photovoltaic, IT services, printing.
Same kinds of question as groups A and D, plus fidelity (scope words, amounts, negation, names), which a
shorter rule list could lose.  The second version of the prompts was tuned with them, so a good score here
does not prove a gain on its own.  Not part of a default run.
"""

from __future__ import annotations

from tests.quality_bench.spec import Check, Doc, E, H, P, Sheet, ck


def _fill(sheet: Sheet, header: list[str], rows: list[list[object]], *, title: str, checks: dict[str, Check]) -> None:
    """One table from A1 (title, header, rows); ``checks`` are keyed by cell so that header cells can carry one."""
    sheet.block("A1", header, rows, title=title)
    for ref, check in checks.items():
        if ref not in sheet.cells:
            raise ValueError(f"{sheet.name}!{ref}: check on an empty cell")
        sheet.checks[ref] = check


def doc_zh_lift() -> Doc:
    return Doc(
        id="zh-v1",
        group="A",
        source="zh",
        targets=("en", "fr"),
        title="电梯维护保养合同",
        body=[
            H(1, "一、合同双方"),
            P("委托方为和丰商业管理有限公司（以下简称甲方），受托方为东岭电梯服务有限公司（以下简称乙方）。"),
            P(
                "乙方应在接到报修后 30 分钟内到场。",
                ck("zh-v1-01", "A", "乙方是受托方（服务商），不是字面的 B",
                   en=E(("party b", "contractor", "service provider", "maintenance contractor", "maintenance provider", "provider", "dongling", "trustee"), ("30",)),
                   fr=E(("partie b", "prestataire", "titulaire", "mandataire", "entreprise", "dongling", "seconde partie"), ("30",))),
            ),
            H(1, "二、维保范围"),
            P("本合同包括四台客梯和两台货梯。"),
            P(
                "其限速器和安全钳每年校验一次。",
                ck("zh-v1-02", "A", "「其」指六台电梯，复数；限速器在电梯里是 (overspeed) governor / limiteur de vitesse",
                   en=E(("governor*",), ("safety gear*", "safeties", "safety clamp*", "safety brake*"), no=("its",)),
                   fr=E(("limiteur*",), ("parachute*",), no=("son limiteur", "sa "))),
            ),
            P("轿厢内应张贴检验合格标志。"),
            P(
                "它应贴在操纵盘上方，不得遮盖楼层按钮。",
                ck("zh-v1-03", "A", "「它」指标志；法文 marque / étiquette / certificat 都可，不写成轿厢；操纵盘是 car operating panel",
                   en=E(("panel", "station"), ("not", "without"), ("button*",)),
                   fr=E(("panneau", "tableau", "boite a boutons", "pupitre"), ("boutons", "bouton", "touches"))),
            ),
            P("层门与轿门之间的间隙过大时，应停梯检修。"),
            P(
                "未经乙方书面同意，甲方不得更换或改装任何部件。",
                ck("zh-v1-04", "B", "双重否定的条件和「或」都要在",
                   en=E(("without", "unless"), ("or", "nor"), ("written", "writing")),
                   fr=E(("sans", "sauf"), ("ou", "ni"), ("ecrit", "ecrite"))),
            ),
            H(1, "三、费用"),
            P(
                "年度维保费为 12.6 万元，其中配件费不超过 3 万元。",
                ck("zh-v1-05", "B", "万要换算，数值不能错",
                   en=E(("126,000", "126 000", "126000"), ("30,000", "30 000", "30000")),
                   fr=E(("126 000", "126.000", "126000"), ("30 000", "30.000", "30000"))),
            ),
            P(
                "逾期付款的，每逾期一日按应付金额的万分之五支付违约金。",
                ck("zh-v1-06", "B", "万分之五 = 0.05% = 0,5 ‰",
                   en=E(("0.05%", "0.05 %", "0.5‰", "0.5 ‰", "five ten-thousandths", "0.05 percent", "0.05 per cent", "5/10,000", "5/10 000", "five ten thousandths")),
                   fr=E(("0,05 %", "0,05%", "0.05 %", "0.05%", "0,5 ‰", "0,5‰", "cinq dix-milliemes", "5/10 000", "5/10000"))),
            ),
            P("乙方派驻一名维保负责人，由陈建国担任。"),
            P(
                "他每月向甲方提交一次书面报告。",
                ck("zh-v1-07", "A", "「他」指负责人",
                   en=E(("he", "person", "manager", "supervisor", "chen", "they"), ("monthly", "each month", "every month", "per month", "once a month")),
                   fr=E(("il", "responsable", "chen", "celui-ci", "ce dernier"), ("mois", "mensuel*"))),
            ),
            H(1, "四、应急处置"),
            P(
                "困人时，救援人员应先切断主电源，再进行盘车。",
                ck("zh-v1-08", "A", "电梯行话「盘车」：手动转动曳引机，不是 turning/coiling the car, 不是汽车",
                   en=E(("manual*", "hand*", "crank*", "wind*", "barring"), no=("vehicle", "parking")),
                   fr=E(("manuel*", "main", "volant", "manoeuvre de secours", "a la main", "manivelle"), no=("vehicule", "voiture en marche"))),
            ),
            P(
                "平层误差超过 15 mm 的，应重新调整。",
                ck("zh-v1-09", "A", "平层：levelling / nivelage、mise à niveau、précision d'arrêt；不是 flat layer",
                   en=E(("level*", "leveling", "levelling", "stopping", "landing"), ("15",), no=("flat layer", "flat floor", "flatness")),
                   fr=E(("nivel*", "mise a niveau", "arret*", "isonivelage", "palier*"), ("15",), no=("planeite", "couche plate"))),
            ),
        ],
    )


def doc_zh_pv() -> Doc:
    return Doc(
        id="zh-v2",
        group="A",
        source="zh",
        targets=("en", "fr"),
        title="屋顶光伏电站运维手册",
        body=[
            H(1, "1 系统组成"),
            P("本电站由组件、逆变器、汇流箱和监控系统组成，装机容量 1.2 MWp。"),
            P(
                "组件每季度清洗一次，清洗时不得踩踏。",
                ck("zh-v2-01", "A", "光伏里「组件」是 module / panneau，不是 component",
                   en=E(("module*", "panel*"), ("not", "never", "avoid"), no=("component*",)),
                   fr=E(("module*", "panneau*"), no=("composant*",))),
            ),
            P("逆变器共十台，安装在屋面北侧。"),
            P(
                "其散热风扇应保持清洁，发现异响立即更换。",
                ck("zh-v2-02", "A", "「其」指十台逆变器，复数",
                   en=E(("fan*",), no=("its",)),
                   fr=E(("ventilateur*",), no=("son ventilateur", "sa ventilation"))),
            ),
            P("汇流箱的防护等级为 IP65，箱门应常闭。"),
            P(
                "支路电流偏差大于 5% 时，应检查该支路的保险和接头。",
                ck("zh-v2-03", "A", "光伏「支路」是 string / branch (circuit)；「保险」是 fuse / fusible，不是 insurance / assurance",
                   en=E(("string*", "branch*", "circuit*"), ("fuse*",), no=("insurance", "side road")),
                   fr=E(("chaine*", "branche*", "string*", "circuit*", "derivation*"), ("fusible*",), no=("assurance*",))),
            ),
            H(1, "2 巡检与记录"),
            P("运维人员每日查看监控平台，每月到现场巡检一次。"),
            P(
                "前者由值班员完成，后者须两人同行。",
                ck("zh-v2-04", "A", "前者=每日查看，后者=现场巡检",
                   en=E(("former", "daily", "platform", "monitoring"), ("latter", "monthly", "on-site", "site", "inspection*"), ("two",)),
                   fr=E(("premier*", "quotidien*", "la plateforme", "plate-forme"), ("second*", "dernier*", "mensuel*", "inspection*", "visite*", "deuxieme"), ("deux",))),
            ),
            P(
                "雷雨天气或风力达到六级及以上时，不得登上屋面。",
                ck("zh-v2-05", "B", "「或」「及以上」都要在",
                   en=E(("or",), ("above", "higher", "more", "greater", "exceed*", "at least", "stronger"), ("not", "prohibited", "forbidden", "no one", "never")),
                   fr=E(("ou",), ("plus", "superieur*", "au moins", "au-dela", "atteint"), ("interdit*", "ne", "defendu"))),
            ),
            P(
                "停电检修前应验电，并悬挂「禁止合闸」标示牌。",
                ck("zh-v2-06", "A", "电气「合闸」是 close / energise / fermer；「验电」是验明无电压",
                   en=E(("do not close", "do not switch on", "do not energi*", "no closing", "do not turn on", "switching on prohibited", "do not operate", "closing prohibited", "no switching on", "switch-on prohibited", "do not re-energi*", "closing forbidden", "no energi*"),),
                   fr=E(("ne pas fermer", "ne pas enclencher", "interdiction de fermer", "defense de fermer", "interdiction d'enclencher", "fermeture interdite", "enclenchement interdit", "ne pas mettre sous tension", "interdit d'enclencher", "interdiction de mettre sous tension", "mise sous tension interdite", "defense d'enclencher", "ne pas manoeuvrer", "ne pas remettre sous tension", "interdiction de reenclencher", "reenclenchement interdit"),)),
            ),
            H(1, "3 发电量"),
            P(
                "预计年发电量 138 万千瓦时，首年衰减不超过 2%。",
                ck("zh-v2-07", "B", "138 万 = 1 380 000",
                   en=E(("1,380,000", "1 380 000", "1380000", "1.38 million", "1.38 gwh", "1,380 mwh", "1380 mwh", "1 380 mwh")),
                   fr=E(("1 380 000", "1.380.000", "1380000", "1,38 million", "1,38 gwh", "1 380 mwh", "1380 mwh"))),
            ),
            P(
                "上网电量以关口表读数为准。",
                ck("zh-v2-08", "A", "「上网」是送入电网，不是互联网",
                   en=E(("grid", "exported", "fed", "feed-in"), ("meter*",), no=("internet", "online")),
                   fr=E(("reseau", "injecte*", "injection"), ("compteur*",), no=("internet", "en ligne"))),
            ),
        ],
    )


def doc_fr_lab() -> Doc:
    return Doc(
        id="fr-v1",
        group="A",
        source="fr",
        targets=("zh",),
        title="Marché de fourniture – Équipements de laboratoire",
        body=[
            H(1, "Article 1 – Objet et intervenants"),
            P("Le présent marché est conclu entre l'Institut des Sciences de Valmont, ci-après l'Acheteur, et la société Orvane, ci-après le Titulaire."),
            P(
                "Le Titulaire livre les appareils franco de port.",
                ck("fr-v1-01", "A", "titulaire 是供货方/中标人，不是持有人；franco de port 是运费由供方承担",
                   zh=E(("供货", "供应商", "中标", "承包", "合同方", "成交", "卖方"), ("运费", "包邮", "免运", "运输费", "包运"), no=("持有人", "持有者"))),
            ),
            P("Le procès-verbal de mise en service (PVMS) est établi pour chaque appareil."),
            P(
                "Sans PVMS signé, aucune facture n'est recevable.",
                ck("fr-v1-02", "A", "PVMS 前面定义过：投运/调试纪要，要译出意思",
                   zh=E(("投运", "调试", "启用", "投入使用", "试运行", "投用", "运行"), ("发票",), ("不", "无效", "概不"))),
            ),
            P("Les étuves sont livrées avec leurs grilles et leurs certificats."),
            P(
                "Elles doivent atteindre 180 °C en moins de quarante minutes.",
                ck("fr-v1-03", "A", "étuve 是烘箱/干燥箱，不是蒸汽浴；elles 指烘箱",
                   zh=E(("烘箱", "干燥箱", "烤箱", "恒温箱", "培养箱", "它们", "其", "设备"), ("180",), no=("她们", "桑拿", "证书"))),
            ),
            H(1, "Article 2 – Garantie"),
            P(
                "La garantie court à compter de l'admission, et non de la livraison.",
                ck("fr-v1-04", "A", "采购合同里 admission 是验收（接收），不是入学、入场",
                   zh=E(("验收", "接收", "验收合格", "接受"), ("交货", "交付", "送货"), ("非", "不是", "而不"), no=("入学", "录取", "入院", "准入"))),
            ),
            P(
                "Sont exclus de la garantie les consommables et les pannes dues à une mauvaise utilisation.",
                ck("fr-v1-05", "B", "排除关系不能反",
                   zh=E(("不在", "不包括", "除外", "不属于", "不含", "不适用", "排除", "不予"), ("耗材", "易耗品", "消耗品"))),
            ),
            P("Le Titulaire désigne un interlocuteur unique, Mme Claire Fontanel."),
            P(
                "Elle répond aux demandes sous deux jours ouvrés.",
                ck("fr-v1-06", "A", "elle 指联系人（女士），不是保修、机构",
                   zh=E(("她", "联系人", "女士", "对接人", "fontanel", "联络人", "该"), ("两个工作日", "2个工作日", "二个工作日", "两个 工作日", "2 个工作日"), no=("它",))),
            ),
            H(1, "Article 3 – Prix et paiement"),
            P(
                "Le prix est ferme pendant douze mois, puis révisable une fois par an.",
                ck("fr-v1-07", "A", "prix ferme 是固定价，révisable 是可调价；不是「坚定」「可修订」",
                   zh=E(("固定", "不变", "不作调整", "不予调整", "不调整", "锁定"), ("调整", "调价"), no=("坚定", "坚挺"))),
            ),
            P(
                "L'acompte versé à la commande est récupéré sur le solde.",
                ck("fr-v1-08", "A", "solde 是尾款/余款，不是促销或工资",
                   zh=E(("尾款", "余款", "结算款", "余额"), ("预付", "定金", "首付", "预付款", "订金"))),
            ),
            P(
                "Tout litige est porté devant le tribunal compétent de Valmont, à défaut d'accord amiable.",
                ck("fr-v1-09", "A", "tribunal compétent 是有管辖权的法院，不是「有能力的法庭」；条件：协商不成",
                   zh=E(("管辖", "主管"), ("协商", "和解", "友好", "协议"), no=("有能力的", "称职"))),
            ),
        ],
    )


def doc_en_it() -> Doc:
    return Doc(
        id="en-v1",
        group="A",
        source="en",
        targets=("zh",),
        title="Managed hosting agreement",
        body=[
            H(1, "1. Definitions"),
            P("“Root Cause Report” (RCR) means the written analysis issued after a Severity 1 incident."),
            P("The Provider hosts the Customer's production and staging environments."),
            P(
                "The former is monitored around the clock; the latter during business hours only.",
                ck("en-v1-01", "A", "former=生产环境，latter=预发布/测试环境；译「前者/后者」也对",
                   zh=E(("前者", "生产"), ("后者", "预发布", "预生产", "暂存", "测试", "预演", "准生产", "仿真"), ("工作时间", "营业时间", "办公时间", "上班时间", "工作时段", "工作日"))),
            ),
            H(1, "2. Incidents"),
            P(
                "An RCR shall be delivered within five business days.",
                ck("en-v1-02", "A", "RCR 前面定义过：根本原因报告，要译出意思",
                   zh=E(("原因",), ("五个工作日", "5个工作日", "5 个工作日", "五 个工作日"))),
            ),
            P("Failover to the standby site is automatic."),
            P(
                "It must complete within 90 seconds without loss of committed transactions.",
                ck("en-v1-03", "A", "it 指故障切换；committed 是已提交的事务，不是已承诺的交易",
                   zh=E(("90",), ("已提交",), no=("承诺", "交易"))),
            ),
            P(
                "The Provider may suspend service only if an invoice remains unpaid for 60 days and written notice has been given.",
                ck("en-v1-04", "B", "两个条件都要、only if、may",
                   zh=E(("仅", "只有", "方可", "才"), ("60",), ("且", "并", "同时", "并且"), ("可",))),
            ),
            H(1, "3. Service credits"),
            P(
                "Credits are the Customer's sole remedy for missed targets and are not payable in cash.",
                ck("en-v1-05", "A", "service credits 是服务抵扣/补偿额度，不是学分、信用贷款",
                   zh=E(("抵扣", "补偿", "抵免", "赔偿", "额度", "积分", "减免", "服务信用"), ("唯一",), ("现金",), no=("学分", "贷款"))),
            ),
            P("Backups are taken nightly and retained for 35 days."),
            P(
                "They are encrypted at rest and tested quarterly.",
                ck("en-v1-06", "A", "they 指备份；at rest 是静态（存储时），不是休息",
                   zh=E(("静态", "存储", "静止", "落盘"), ("季度", "每季"), no=("休息", "他们"))),
            ),
            P(
                "Neither party is liable for indirect loss, except in the case of gross negligence.",
                ck("en-v1-07", "B", "双方都不；重大过失除外",
                   zh=E(("任何一方", "双方", "任一方", "各方"), ("间接",), ("重大过失", "严重过失", "重大疏忽", "严重疏忽"), ("除外", "除", "但"))),
            ),
            P(
                "The account manager, Priya Nolan, reviews the outstanding tickets every Monday.",
                ck("en-v1-08", "A", "outstanding tickets 是未结工单，不是杰出的票；人名照原文",
                   zh=E(("工单", "请求", "问题单", "服务单"), ("未", "待"), ("priya nolan",), no=("杰出", "优秀", "门票"))),
            ),
        ],
    )


def doc_zh_grid() -> Doc:
    a = Sheet("设备点检", widths={"A": 14, "B": 12, "C": 12, "D": 12, "E": 14})
    _fill(
        a, ["设备", "油位", "张力", "刀片", "结论"],
        [["裁纸机", "偏低", "松", "钝", "停用"], ["折页机", "正常", "紧", "利", "在用"], ["胶装机", "偏高", "适中", "缺", "待修"]],
        title="印刷车间点检表",
        checks={
            "D3": ck("zh-v3-01", "D", "刀片列的「钝」：blunt/dull、émoussé", en=E(("blunt", "dull", "worn")), fr=E(("emousse*", "use*"))),
            "D4": ck("zh-v3-02", "D", "刀片列的「利」：sharp、tranchant/affûté，不是 profit",
                     en=E(("sharp",), no=("profit", "interest", "benefit")), fr=E(("tranchant*", "affute*", "aiguise*", "coupant*"), no=("profit", "benefice", "avantage"))),
            "D5": ck("zh-v3-03", "D", "刀片列的「缺」：missing / manquant（崩口 chipped 也说得通）",
                     en=E(("missing", "chipped", "absent", "nicked", "notched")), fr=E(("manquant*", "absent*", "ebreche*"))),
            "C3": ck("zh-v3-04", "D", "张力列的「松」：loose/slack，不是 pine", en=E(("loose", "slack", "low"), no=("pine",)), fr=E(("lache*", "detendu*", "faible", "relache*", "insuffisant*"), no=("pin",))),
            "E3": ck("zh-v3-05", "D", "结论「停用」：out of service", en=E(("out of service", "out of use", "disabled", "taken out*", "stopped", "suspended", "decommissioned", "not in use", "deactivated", "shut down", "withdrawn from service")),
                     fr=E(("hors service", "hors d'usage", "arrete*", "mis hors*", "mise hors*", "desactive*", "a l'arret", "retire*"))),
        },
    )
    b = Sheet("库存", widths={"A": 16, "B": 10, "C": 12, "D": 14})
    _fill(
        b, ["纸张", "克重", "存量", "备注"],
        [["铜版纸", "157 g", "够", "已订"], ["胶版纸", "80 g", "不够", "待到货"], ["白卡纸", "300 g", "无", "停产"]],
        title="纸张库存",
        checks={
            "A3": ck("zh-v3-06", "D", "铜版纸是 coated (art) paper / papier couché，不是 copper", en=E(("coated", "art paper"), no=("copper*",)), fr=E(("couche",), no=("cuivre",))),
            "A4": ck("zh-v3-07", "D", "胶版纸是 offset paper，不是 rubber/glue", en=E(("offset", "woodfree", "wood-free", "uncoated"), no=("rubber", "glue")), fr=E(("offset", "sans bois", "non couche"), no=("caoutchouc", "colle"))),
            "D3": ck("zh-v3-08", "D", "备注「已订」：已下订单（ordered / commandé），不是 booked/装订 bound", en=E(("order*", "on order"), no=("bound", "stapled")), fr=E(("commande*",), no=("relie*",))),
            "D5": ck("zh-v3-09", "D", "「停产」：discontinued", en=E(("discontinued", "out of production", "no longer produced", "production stopped", "production discontinued", "production halted", "production suspended", "no longer in production")),
                     fr=E(("production arretee", "arret de production", "arret de la production", "n'est plus fabrique*", "plus fabrique*", "plus produit*", "fin de production", "production interrompue", "production suspendue", "fabrication arretee", "discontinue*", "abandonne*"))),
            "B2": ck("zh-v3-10", "D", "克重：grammage / basis weight (gsm)", en=E(("grammage", "weight", "gsm")), fr=E(("grammage",))),
        },
    )
    return Doc(id="zh-v3", group="D", source="zh", targets=("en", "fr"), title="印刷车间台账", sheets=[a, b])


def doc_fr_grid() -> Doc:
    a = Sheet("Cuisine", widths={"A": 18, "B": 14, "C": 14, "D": 14})
    _fill(
        a, ["Plat", "Cuisson", "Service", "Reste"],
        [["Filet de bœuf", "Saignant", "Midi", "3 parts"], ["Omelette", "Baveuse", "Soir", "Néant"], ["Pâtes", "Al dente", "Midi", "À jeter"]],
        title="Fiche du jour – restaurant d'entreprise",
        checks={
            "B3": ck("fr-v2-01", "D", "Cuisson 列的 Saignant：三分熟/偏生，不是流血", zh=E(("三分", "一分", "生", "嫩", "五分"), no=("流血", "出血"))),
            "B4": ck("fr-v2-02", "D", "omelette baveuse：嫩滑、半熟，不是流口水", zh=E(("嫩", "半熟", "滑", "软", "溏心", "未全熟", "流心", "湿润"), no=("口水", "唾液"))),
            "B2": ck("fr-v2-03", "D", "Cuisson：熟度/烹调", zh=E(("熟", "烹", "煮", "火候", "加热"))),
            "C2": ck("fr-v2-04", "D", "餐厅里的 Service 是餐次（午/晚），不是服务部门", zh=E(("餐", "供应", "时段", "班次", "供餐"))),
            "D4": ck("fr-v2-05", "D", "Reste 列的 Néant：无", zh=E(("无", "没有", "零"), no=("虚无",))),
            "D2": ck("fr-v2-06", "D", "Reste：剩余", zh=E(("剩", "余"), no=("休息", "其余", "其他"))),
        },
    )
    b = Sheet("Personnel", widths={"A": 16, "B": 14, "C": 14, "D": 14})
    _fill(
        b, ["Agent", "Poste", "Congé", "Pointage"],
        [["Lucas Avenel", "Plonge", "Posé", "Fait"], ["Inès Marchal", "Caisse", "Refusé", "Oubli"], ["Hugo Tessier", "Salle", "Soldé", "Fait"]],
        title="Équipe de la semaine",
        checks={
            "B3": ck("fr-v2-07", "D", "岗位列的 Plonge：洗碗，不是潜水", zh=E(("洗碗", "洗涤", "清洗", "餐具", "洗刷"), no=("潜水", "跳水"))),
            "B4": ck("fr-v2-08", "D", "岗位列的 Caisse：收银，不是箱子", zh=E(("收银", "收款", "出纳"), no=("箱",))),
            "B5": ck("fr-v2-09", "D", "岗位列的 Salle：餐厅服务（前厅、堂食），不是普通房间", zh=E(("餐厅", "前厅", "厅", "大堂", "堂", "楼面", "服务"), no=("教室",))),
            "C5": ck("fr-v2-10", "D", "休假列的 Soldé：已休完/已结清，不是打折", zh=E(("完", "结清", "用尽", "清", "用光", "已结"), no=("打折", "减价", "折", "促销"))),
            "D2": ck("fr-v2-11", "D", "Pointage：打卡/考勤", zh=E(("打卡", "考勤", "签到", "出勤"), no=("指向", "得分"))),
            "D4": ck("fr-v2-12", "D", "打卡列的 Oubli：漏打/忘记", zh=E(("漏", "忘", "未打"))),
            "A3": ck("fr-v2-13", "D", "整格人名译成中文：音译（原文）", zh=E(("lucas avenel",), ("卢", "吕", "鲁"))),
        },
    )
    return Doc(id="fr-v2", group="D", source="fr", targets=("zh",), title="Restaurant d'entreprise – fiches", sheets=[a, b])


def fresh_docs() -> list[Doc]:
    docs = [doc_zh_lift(), doc_zh_pv(), doc_fr_lab(), doc_en_it(), doc_zh_grid(), doc_fr_grid()]
    for doc in docs:
        doc.validate()
    return docs
