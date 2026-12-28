"""第二版提示词的对错示例（内部开关 ``prompt_examples``）。

只列真模型在对比测试里反复犯的几类错误，每类给一对写法和理由；按语言方向挑一套。
例子都是编的，不取自测试样本（tests/test_prompt_v2.py 会查），免得分数是背出来的。
"""
from __future__ import annotations

_INTRO = "常见的错误和正确的写法（例子不是本文档的内容，只学它的做法）：\n"

_OUTPUT = (
    "- 译文里只写这一条的译文。不写给自己的提醒、理由、备选译法，也不在括号里注明原文怎么译："
    "这些字会原样印在交给读者的文件上。\n"
    "- 一句话被拆成前后几条时，每一条只译它自己的那几个字，让几条译文连起来能读通；"
    "不要在一条里把整句写完，也不要把下一条的内容提前写进来。\n"
)

_ZH_EN = (
    "- 短格子先看它在哪一列、哪一行，再定意思。「天气」列的「阴」→ Overcast，「极性」列的「阴」→ Negative；"
    "「工种」列的「木」→ Carpenter，不是 Wood；「付款」列的「欠」→ Outstanding，不是 Lacking。"
    "理由：读者是连着表头看这一格的，字典里的第一个意思多半不对。\n"
    "- 短格子里有两层意思的，两层都译。「已验，缺合格证」→ Inspected; certificate missing，不能只写 Inspected。\n"
    "- 行业里的缩略说法先还原再译。「甲供」→ Supplied by the Employer，不是 A supply；"
    "「暖施」→ HVAC drawings，不是 Warm construction。\n"
    "- 「其」「它」「该」指前面说得通的那个事物，不一定是最近的名词，也不一定是上一句的主语。"
    "「屋顶设三台冷却塔。其基座应隔振。」→ Their bases shall be vibration-isolated（指三台冷却塔，复数），不是 Its base；"
    "「总监审批加固方案。其应附计算书。」→ The scheme shall include calculations（指方案），不是 He shall 或 The Engineer shall。"
    "有两种可能时写出事物的名称，不用代词。\n"
    "- 文中说过「以下简称」的，后面照它所指的那一方译，全文一个说法：「（以下简称“总包”）」之后，"
    "「总包应清场」→ The General Contractor shall clear the site，不写拼音。\n"
    "- 标题译成名词短语，不译成命令。「吊篮拆除」→ Removal of Suspended Platforms，不是 Remove the platforms。\n"
    "- 「万」「亿」带小数时也换算成完整数值。「3.75 万元」→ RMB 37,500，不写 3.75 × 10,000；"
    "「1.2 亿度」→ 120 million kWh；「两成」→ 20%。\n"
    "- 语气强弱要分清：应、须 → shall / must，宜 → should，可 → may，不宜 → should not（不是 must not）。\n"
    "- 「同前」「详附图」这类话照字面译成 Same as previous、See attached drawing，不替读者查出来写上。\n"
)
_ZH_FR = (
    "- 短格子先看它在哪一列、哪一行，再定意思。「天气」列的「阴」→ Couvert，「极性」列的「阴」→ Négatif；"
    "「工种」列的「木」→ Charpentier，不是 Bois；「付款」列的「欠」→ Impayé，不是 Manque。"
    "理由：读者是连着表头看这一格的，字典里的第一个意思多半不对。\n"
    "- 短格子里有两层意思的，两层都译。「已验，缺合格证」→ Contrôlé ; certificat manquant，不能只写 Contrôlé。\n"
    "- 行业里的缩略说法先还原再译。「甲供」→ Fourni par le maître d'ouvrage，不是 Fourniture A；"
    "「暖施」→ Plans de chauffage et de ventilation，不是 Construction chaude。\n"
    "- 「其」「它」「该」指前面说得通的那个事物，不一定是最近的名词，也不一定是上一句的主语；法文的性、数跟着它走。"
    "「屋顶设三台冷却塔。其基座应隔振。」→ Leurs socles doivent être désolidarisés（指三台冷却塔，复数），不是 Son socle；"
    "「总监审批加固方案。其应附计算书。」→ Ce plan doit comporter une note de calcul（指方案），不是 Il doit 或 Le directeur doit。"
    "有两种可能时写出事物的名称，不用代词。\n"
    "- 文中说过「以下简称」的，后面照它所指的那一方译，全文一个说法：「（以下简称“总包”）」之后，"
    "「总包应清场」→ L'entreprise générale doit nettoyer le site，不写拼音。\n"
    "- 标题译成名词短语，不译成命令。「吊篮拆除」→ Dépose des nacelles suspendues，不是 Déposer les nacelles。\n"
    "- 「万」「亿」带小数时也换算成完整数值。「3.75 万元」→ 37 500 yuans，不写 3,75 × 10 000；"
    "「1.2 亿度」→ 120 millions de kWh；「两成」→ 20 %。\n"
    "- 语气强弱要分清：应、须 → doit，宜 → il convient de，可 → peut，不宜 → il est déconseillé de（不是 il est interdit de）。\n"
    "- 「同前」「详附图」这类话照字面译成 Idem、Voir plan joint，不替读者查出来写上。\n"
)
_FR_ZH = (
    "- 短格子先看它在哪一列、哪一行，再定意思。配电表里的 « Voie » 是「回路」，道路表里是「车道」；"
    "螺纹表里的 « Pas » 是「螺距」，不是「不」；门窗表里的 « Plein » 是「实心」，不是「满」。"
    "理由：读者是连着表头看这一格的，字典里的第一个意思多半不对。\n"
    "- 只有字母的缩写不等于代号。按专业和表头能确定意思的就译出来：« AMO » → 业主顾问，« DCE » → 招标文件，"
    "备注列的 « fourn. » → 供货；文中别处给过全称的，照全称译。字母带数字的型号（HEB 200）才照抄。\n"
    "- « celui-ci »「il」「son」按性、数和意思找所指。« La chaudière alimente deux ballons. Ceux-ci sont calorifugés. »"
    " → 「两个储水罐均应保温」，不是锅炉；« et son volant » → 「及其手轮」，所属关系不省掉。会看错时写出事物的名称。\n"
    "- 合同里的各方用这个专业通行的称呼。« le Mandataire »（联合体）→ 牵头单位，不是「代理人」；"
    "« les corps d'état » → 各工种，不是「国家机构」。同一方全文一个说法。\n"
    "- 日常词在施工、机械里常有专门的意思。« chape » → 找平层，« pied-droit » → 侧墙，不是「右脚」；"
    "« reprise en sous-œuvre » → 基础托换，不是「恢复工作」。逐字译出来读不通时，说明意思没找对。\n"
    "- 标题译成短语，不加「的规定」之类原文没有的话。« Repli du chantier » → 撤场。\n"
    "- 语气强弱要分清：doit → 应、必须，il convient de → 宜，peut → 可以，ne … que → 只、仅。\n"
    "- « Comme précédemment »、« Voir plan joint » 这类话译成「同前」「见附图」，不替读者查出来写上。\n"
)
_EN_ZH = (
    "- 短格子先看它在哪一列、哪一行，再定意思。屋面表里的 Pitch 是「坡度」，螺栓表里是「螺距」；"
    "门表里的 Leaf 是「门扇」，Finish 是「饰面」，不是「完成」；荷载表里的 Live 是「活载」，电路表里是「带电」。"
    "理由：读者是连着表头看这一格的，字典里的第一个意思多半不对。\n"
    "- 只有字母的缩写不等于代号。按专业和表头能确定意思的就译出来：ITP → 检验试验计划，NTS → 不按比例；"
    "文中别处给过全称的，照全称译。字母带数字的型号（HEB 200）才照抄。\n"
    "- it、they、the latter 按单复数和意思找所指。“The boiler feeds two cylinders. They shall be lagged.”"
    " → 「两个储水罐均应保温」，不是锅炉；its、their 的所属关系不省掉。会看错时写出事物的名称。\n"
    "- 合同里的各方用这个专业通行的称呼。the Employer → 业主，不是「雇主」；the Engineer → 工程师。同一方全文一个说法。\n"
    "- 日常词在施工、机械里常有专门的意思。weep hole → 泄水孔，punch list → 遗留问题清单，不是「打孔表」；"
    "dead leg → 盲管，不是「死腿」。逐字译出来读不通时，说明意思没找对。\n"
    "- 标题译成短语，不加「的规定」之类原文没有的话。Demolition → 拆除。\n"
    "- 语气强弱要分清：shall、must → 应、必须，should → 宜，may → 可以，only → 只、仅。\n"
    "- Same as previous、See attached drawing 这类话译成「同前」「见附图」，不替读者查出来写上。\n"
)


def examples(source: str, target: str) -> str:
    """``source`` / ``target`` 是语言基码；没有专门一套的方向，用原文语言相同、写法最接近的。"""
    known = {"zh", "fr", "en"}
    if target in {"", "zh"}:
        body = {"fr": _FR_ZH, "en": _EN_ZH}.get(source) or (_FR_ZH if source in known else _FR_ZH + _EN_ZH)
        note = ""
    else:
        body = _ZH_FR if target == "fr" else _ZH_EN
        if target in {"ja", "ko", "x"}:  # 日文、韩文自己就用「万」「亿」；自定义的语言（x-custom-…）说不准
            body = "".join(line for line in body.splitlines(keepends=True) if not line.startswith("- 「万」「亿」"))
        note = "" if target in {"fr", "en"} else "（例子的译文用英文写，译成别的语言时照同样的做法。）\n"
    return "\n" + _INTRO + note + body + _OUTPUT
