"""生成 CAD 排版体检用的合成样图（maple 2026-12-14，方案见 cad-layout-rules/方案-2026-12-14.md）。

每张图只放一类排版场景，都是用户截图里出过问题的情形，体检脚本
``agent/testing/cad_layout_bench.py`` 用它们量压字、出格、重复翻译、拆片、超宽单行。

需要 ezdxf（不是测试依赖，只在改样图时跑一次）::

    ./.venv/bin/python3 tests/fixtures/cad/layout_bench/make_samples.py

图里的文字全是自编的，不来自任何真实图纸。字高用模型空间常见的 350（毫米图）。
"""
from __future__ import annotations

import json
from pathlib import Path

import ezdxf
from ezdxf.enums import TextEntityAlignment

HERE = Path(__file__).resolve().parent
H = 350.0


def _new(codepage: str = "ANSI_936"):
    doc = ezdxf.new("R2018", setup=True)
    doc.header["$DWGCODEPAGE"] = codepage
    for name, color in (("A-WALL", 7), ("A-TEXT", 3), ("A-TABLE", 2), ("A-FRAME", 4), ("A-NOTE", 3)):
        doc.layers.add(name, color=color)
    style = doc.styles.get("Standard")
    style.dxf.font = "txt.shx"
    style.dxf.bigfont = "gbcbig.shx"
    return doc


def _rect(msp, x0, y0, x1, y1, layer="A-WALL"):
    for a, b in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
        msp.add_line(a, b, dxfattribs={"layer": layer})


def _text(msp, value, x, y, *, h=H, layer="A-TEXT", align=None):
    entity = msp.add_text(value, height=h, dxfattribs={"layer": layer})
    if align is None:
        entity.set_placement((x, y))
    else:
        entity.set_placement((x, y), align=align)
    return entity


def _frame(msp, width, height):
    _rect(msp, 0, 0, width, height, layer="A-FRAME")
    _rect(msp, 500, 500, width - 500, height - 500, layer="A-FRAME")


def dense_rooms(path: Path) -> None:
    """密集房间：墙围成小房间，房间名后面紧跟人数，像染整车间 (130人) 那张。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 30000, 16000)
    names = [
        ("染整车间", "(130人)"), ("女祷告室", None), ("男更衣室", "(24人)"), ("办公室", None),
        ("配电间", None), ("成品仓库", "(12人)"), ("女卫生间", None), ("男卫生间", None),
        ("楼梯间", None), ("设备间", None), ("会议室", "(20人)"), ("值班室", None),
    ]
    room_w, room_h = 5000.0, 3200.0
    for index, (name, extra) in enumerate(names):
        col, row = index % 4, index // 4
        x0, y0 = 1500 + col * room_w, 2000 + row * room_h
        _rect(msp, x0, y0, x0 + room_w, y0 + room_h)
        cx, cy = x0 + room_w / 2, y0 + room_h / 2
        if extra is None:
            _text(msp, name, cx, cy, align=TextEntityAlignment.MIDDLE_CENTER)
        else:
            # 两段文字同一基线，中间只空一小格：用户眼里是一句话。
            name_w = len(name) * H * 0.75  # 应用估宽：gbcbig 汉字约 0.75 字高
            _text(msp, name, cx - name_w, cy - H / 2)
            _text(msp, extra, cx + H * 0.3, cy - H / 2)
        if index % 3 == 0:
            _text(msp, f"{12.5 + index:.1f}m²", cx, cy - H * 1.8, h=H * 0.8, align=TextEntityAlignment.MIDDLE_CENTER)
    doc.saveas(path)


def legend_table(path: Path) -> None:
    """图例表：线画格子，名称格是多行文字，有的格里两段字，像灭火器图例那张。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 22000, 14000)
    widths = [1500.0, 5200.0, 2400.0, 1600.0]
    row_h = 900.0
    rows = [
        ("图例", "名称", "规格", "数量"),
        ("", "推车式二氧化碳灭火器", "10kg", "2具"),
        ("", "手提式干粉灭火器|MF/ABC4", "4kg", "6具"),
        ("", "室内消火栓箱", "SG24A65", "3套"),
        ("", "消防软管卷盘", "Φ19×25m", "3套"),
        ("", "应急照明灯", "自带蓄电池", "按图"),
    ]
    x_left, y_top = 3000.0, 12000.0
    xs = [x_left]
    for width in widths:
        xs.append(xs[-1] + width)
    for r in range(len(rows) + 1):
        y = y_top - r * row_h
        msp.add_line((xs[0], y), (xs[-1], y), dxfattribs={"layer": "A-TABLE"})
    for x in xs:
        msp.add_line((x, y_top), (x, y_top - len(rows) * row_h), dxfattribs={"layer": "A-TABLE"})
    for r, row in enumerate(rows):
        cy = y_top - r * row_h - row_h / 2
        for c, value in enumerate(row):
            if not value:
                continue
            cx = (xs[c] + xs[c + 1]) / 2
            if "|" in value:
                first, second = value.split("|")
                _text(msp, first, xs[c] + 150, cy - H / 2, layer="A-TABLE")
                _text(msp, second, xs[c] + 150 + len(first) * H * 0.75 + H * 0.4, cy - H / 2, layer="A-TABLE")
            elif c == 1 and r > 0:
                msp.add_mtext(value, dxfattribs={
                    "layer": "A-TABLE", "char_height": H, "insert": (cx, cy), "attachment_point": 5,
                })
            else:
                _text(msp, value, cx, cy, layer="A-TABLE", align=TextEntityAlignment.MIDDLE_CENTER)
    _text(msp, "消防器材图例", xs[0], y_top + 600, h=H * 1.4)
    doc.saveas(path)


def leader_callouts(path: Path) -> None:
    """引线标注：引线 + 肩线 + 肩线上的文字，几条挨得近，像栏杆做法那张。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 20000, 12000)
    # 一段栏杆和挑檐的示意线。
    msp.add_line((3000, 3000), (15000, 3000), dxfattribs={"layer": "A-WALL"})
    msp.add_line((3000, 4200), (15000, 4200), dxfattribs={"layer": "A-WALL"})
    msp.add_line((3000, 3000), (3000, 6000), dxfattribs={"layer": "A-WALL"})
    callouts = [
        ((5000, 4200), (6500, 6200), "栏杆做法详见22J403-1"),
        ((8000, 4200), (9000, 7000), "翻边高200"),
        ((11000, 3000), (12000, 5600), "钢筋混凝土挑檐"),
        ((13500, 4200), (14200, 6600), "栏杆高1100"),
        # 一簇挤在一起的：肩线上下只差 1.3 个字高，像截图里栏杆节点那一处。
        ((6000, 3000), (6200, 9000), "翻边高200"),
        ((6400, 3000), (6600, 9000 - H * 1.3), "栏杆高200"),
        ((6800, 3000), (7000, 9000 - H * 2.6), "做法详见22J403-1"),
    ]
    for (px, py), (sx, sy), label in callouts:
        shoulder = len(label) * H * 0.9 + H
        msp.add_leader([(px, py), (sx, sy), (sx + shoulder, sy)], dxfattribs={"layer": "A-TEXT"})
        _text(msp, label, sx + H * 0.3, sy + H * 0.25)
    doc.saveas(path)


def notes_mtext(path: Path) -> None:
    """多行说明：一整块多行文字说明 + 一个两行的标签，像暖通总说明那张。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 42000, 29700)
    paragraphs = [
        "设计说明：",
        "1. 本工程室内地坪标高±0.000相当于绝对标高见总图。",
        "2. 图中尺寸除标高以米计外，其余均以毫米计。",
        "3. 混凝土基础按详图施工，基底应落在持力层上，遇软弱土层应换填处理。",
        "4. 管道穿越楼板处应设套管，套管与管道之间用防火材料封堵密实。",
        "5. 未尽事宜按国家现行施工及验收规范执行。",
    ]
    notes = "\\P".join(paragraphs)
    msp.add_mtext(notes, dxfattribs={
        "layer": "A-NOTE", "char_height": H, "insert": (1500, 27000), "attachment_point": 1, "width": 14000,
    })
    msp.add_mtext("给水管\\P接市政管网", dxfattribs={
        "layer": "A-TEXT", "char_height": H, "insert": (30000, 8000), "attachment_point": 1,
    })
    _rect(msp, 26000, 4000, 38000, 12000)
    doc.saveas(path)


def existing_bilingual(path: Path) -> None:
    """原图已有译文：中文下方已有法文（设计院自己写的），另有几条只有中文，像 A1 结构图那张。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 24000, 14000)
    pairs = [
        ("壁柱", "Poteau mural"),
        ("C型檩条", "Lisse type C"),
        ("梁柱节点详图", "Détail du nœud poutre-poteau"),
    ]
    for index, (zh, fr) in enumerate(pairs):
        x, y = 2000 + index * 6500, 10000
        _text(msp, zh, x, y)
        _text(msp, fr, x, y - H * 0.83 - H * 0.72, h=H * 0.83)
    for index, zh in enumerate(("屋面板", "墙面板", "柱间支撑")):
        _text(msp, zh, 2000 + index * 6500, 6000)
    # 表头：中文在上、法文在下，同一格里。
    xs = [2000.0, 7000.0, 12000.0]
    _rect(msp, xs[0], 2000, xs[-1], 3600, layer="A-TABLE")
    msp.add_line((xs[1], 2000), (xs[1], 3600), dxfattribs={"layer": "A-TABLE"})
    for x, (zh, fr) in zip(xs, (("构件名称", "Élément"), ("截面", "Section")), strict=False):
        _text(msp, zh, x + 300, 2900, layer="A-TABLE")
        _text(msp, fr, x + 300, 2300, h=H * 0.83, layer="A-TABLE")
    doc.saveas(path)


def bilingual_notes_fr_source(path: Path) -> None:
    """译成中文时：法文说明旁边已有中文（中文一行一条，法文按段落），像 BAT 6 说明页。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 42000, 29700)
    zh_lines = [
        "一、设计依据",
        "1. 本工程按现行钢结构设计规范设计。",
        "2. 钢材采用Q355B，焊条采用E50型。",
        "二、施工要求",
        "1. 构件安装前应复核基础标高。",
    ]
    for index, line in enumerate(zh_lines):
        _text(msp, line, 1500, 26000 - index * H * 1.8, layer="A-NOTE")
    fr_paragraphs = [
        "I. Bases de conception",
        "1. Le présent ouvrage est conçu selon les normes en vigueur pour les structures en acier.",
        "2. L'acier est de nuance Q355B, les électrodes de type E50.",
        "II. Exigences d'exécution",
        "1. Vérifier le niveau des fondations avant le montage des éléments.",
    ]
    fr = "\\P".join(fr_paragraphs)
    msp.add_mtext(fr, dxfattribs={
        "layer": "A-NOTE", "char_height": H, "insert": (8000, 26000 + H), "attachment_point": 1, "width": 16000,
    })
    doc.saveas(path)


def _cp1252_char(byte: int) -> str:
    try:
        return bytes([byte]).decode("cp1252")
    except UnicodeDecodeError:
        return chr(byte)


def legacy_gbk_codepage(path: Path) -> None:
    """老编码：中文按 GBK 字节存、图却声明 ANSI_1252，读出来是 »ù´¡ 这类西文乱码（A1 紫色那列）。"""
    doc = _new(codepage="ANSI_1252")
    msp = doc.modelspace()
    _frame(msp, 24000, 14000)
    lines = [
        "独立基础设计说明",
        "1. 基础混凝土强度等级为C30。",
        "2. 基础垫层采用C15素混凝土，厚100。",
        "3. 基础钢筋保护层厚度为40。",
    ]
    for index, line in enumerate(lines):
        # cp1252 没定义的几个字节（0x81、0x8D…）按 Latin-1 读成控制字符，和 CAD 读老图时一样不丢字节。
        garbled = "".join(_cp1252_char(byte) for byte in line.encode("gbk"))
        _text(msp, garbled, 2000, 11000 - index * H * 1.8, layer="A-NOTE")
    _text(msp, "基础平面图", 14000, 3000, h=H * 1.4)
    doc.saveas(path)


_FOOTING_ZH = [
    ("独立基础设计说明:", None),
    ("1.本工程采用柱下独立基础，地基承载力特征值fak=280kPa，", 0.0),
    ("基础埋深约-2.500m，基础须进入持力层。", 1.5),
    ("2.基础混凝土强度等级C30，基础钢筋保护层40mm，柱插筋保护层35mm。", 0.0),
    ("3.基础的形状和尺寸须与施工图一致。", 0.0),
    ("4.基底须坐落在未扰动的原状土上，必要时超挖500mm至持力层。", 0.0),
    ("5.基坑开挖时须排除积水，坑壁须防护，浇筑前须验槽。", 0.0),
    ("6.基础施工完成后须及时回填，回填土压实系数不小于0.94。", 0.0),
    ("7.基础垫层采用C15素混凝土，厚100mm，每边宽出基础100mm。", 0.0),
    ("8.柱插筋在基础内的锚固长度不小于35d。", 0.0),
    ("9.基础底板钢筋长度大于2500mm时，可交错减短10%。", 0.0),
    ("10.地脚螺栓须用定位板固定，误差不大于2mm。", 0.0),
    ("11.基础施工须符合22G101-3图集的要求。", 0.0),
    ("12.未尽事宜按国家现行规范执行。", 0.0),
]
_FOOTING_FR = (
    "Notes de calcul des fondations\\P"
    "1. Ce projet adopte des fondations superficielles de type semelles. Capacité portante du sol : 280 kPa. "
    "Profondeur d'assise : env. 2,50 m.\\P"
    "2. Béton des semelles classe C30 minimum. Enrobage armatures semelles 40 mm, armatures poteaux 35 mm.\\P"
    "3. La forme et les dimensions des semelles doivent être conformes aux plans d'exécution approuvés.\\P"
    "4. Le fond de fouille doit être placé sur sol ferme, non remanié. Si nécessaire, décaisser.\\P"
    "5. Les déblais doivent être évacués, les fouilles protégées contre infiltrations avant bétonnage."
)


def legacy_notes_bilingual(path: Path) -> None:
    """A1 那种：独立基础说明 12 条存成了西文乱码（GBK 字节、图声明 ANSI_1252），右边已有一段法文
    「Notes de calcul des fondations 1.–5.」只译了前 5 条；说明下面是配筋表。"""
    doc = _new(codepage="ANSI_1252")
    msp = doc.modelspace()
    _frame(msp, 90000, 40000)
    x0, y = 3000.0, 36000.0
    for line, indent in _FOOTING_ZH:
        garbled = "".join(_cp1252_char(byte) for byte in line.encode("gbk"))
        _text(msp, garbled, x0 + (indent or 0.0) * H + (0.0 if indent is None else 1.5 * H), y, layer="A-NOTE")
        y -= 2.0 * H
    fr = msp.add_mtext(_FOOTING_FR, dxfattribs={"layer": "A-NOTE", "char_height": 0.8 * H})
    fr.dxf.insert = (x0 + 42 * H, 36000.0 + 0.5 * H)
    fr.dxf.width = 30 * H
    fr.dxf.attachment_point = 1
    # 说明下面的配筋表
    top = y - 2.0 * H
    for r in range(5):
        for c, w in enumerate((6 * H, 12 * H)):
            left = x0 + (0 if c == 0 else 6 * H)
            _rect(msp, left, top - (r + 1) * 2 * H, left + w, top - r * 2 * H, layer="A-TABLE")
            _text(msp, ("As1", "HA12 e=15cm")[c] if r else ("编号", "配筋")[c], left + 0.5 * H, top - r * 2 * H - 1.4 * H,
                  layer="A-TABLE")
    doc.saveas(path)


#: existing_pairs_unsure 里原图已有的真译文（体检的假模型拿它当标准答案：旁边那段里有这条译文就答「是」）。
_UNSURE_PAIRS = [
    ("钢材 Q345B", "Acier S355"),
    ("混凝土 C30", "Béton C25/30"),
    ("屋面坡度 5%", "Pente de toiture 1:20"),
    ("檩条", "Pannes Z"),
    ("墙梁", "Lisses C"),
    ("支撑", "Contreventements"),
]


def existing_pairs_unsure(path: Path) -> None:
    """规则拿不准、要模型核对的已有译文：上下紧贴但数字对不上的真译文（钢号、混凝土等级换成欧标写法，
    坡度换成 1:20）、紧贴着但不是译文的一行（「详图 1」下面是「Voir note 3」），一列中文旁边一段法文、
    确实是它们的译文，另一列中文旁边的一段法文讲的是别的事。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 40000, 20000)
    stacked = [
        ("钢材 Q345B", "Acier S355"),
        ("混凝土 C30", "Béton C25/30"),
        ("屋面坡度 5%", "Pente de toiture 1:20"),
        ("详图 1", "Voir note 3"),
    ]
    for index, (zh, fr) in enumerate(stacked):
        x, y = 2000 + index * 8000, 16000
        _text(msp, zh, x, y)
        _text(msp, fr, x, y - H * 0.83 - H * 0.72, h=H * 0.83)
    # 一列中文、右边一段法文（真是它们的译文）。
    for index, zh in enumerate(("檩条", "墙梁", "支撑")):
        _text(msp, zh, 2000, 11000 - index * 1.6 * H)
    fr = msp.add_mtext("Pannes Z\\PLisses C\\PContreventements", dxfattribs={"layer": "A-TEXT", "char_height": 0.83 * H})
    fr.dxf.insert = (2000 + 4 * H, 11000 + H)
    fr.dxf.width = 12 * H
    fr.dxf.attachment_point = 1
    # 另一列中文、右边一段法文（讲的是油漆，不是这几行的译文）。
    for index, zh in enumerate(("屋面板", "墙面板", "采光板")):
        _text(msp, zh, 20000, 11000 - index * 1.6 * H)
    other = msp.add_mtext(
        "Peinture anticorrosion\\PDeux couches\\PÉpaisseur totale",
        dxfattribs={"layer": "A-TEXT", "char_height": 0.83 * H},
    )
    other.dxf.insert = (20000 + 4 * H, 11000 + H)
    other.dxf.width = 12 * H
    other.dxf.attachment_point = 1
    doc.saveas(path)
    truth = [{"source": zh, "translation": fr} for zh, fr in _UNSURE_PAIRS]
    path.with_suffix(".pairs.json").write_text(json.dumps(truth, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def section_table(path: Path) -> None:
    """截面表：线画格子、表右边一大片空白，像设计院在中文表旁另画一张法文表的那张。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 36000, 14000)
    widths = [2600.0, 4600.0, 3000.0, 2600.0]
    row_h = 1000.0
    rows = [
        ("编号", "名称", "截面尺寸", "混凝土"),
        ("KZ1", "框架柱", "500×500", "C30"),
        ("KZ2", "框架柱", "600×600", "C30"),
        ("KL1", "框架梁", "300×700", "C30"),
        ("L1", "次梁", "250×500", "C25"),
        ("GZ1", "构造柱", "200×200", "C20"),
    ]
    x_left, y_top = 2000.0, 11500.0
    xs = [x_left]
    for width in widths:
        xs.append(xs[-1] + width)
    for r in range(len(rows) + 1):
        y = y_top - r * row_h
        msp.add_line((xs[0], y), (xs[-1], y), dxfattribs={"layer": "A-TABLE"})
    for x in xs:
        msp.add_line((x, y_top), (x, y_top - len(rows) * row_h), dxfattribs={"layer": "A-TABLE"})
    for r, row in enumerate(rows):
        cy = y_top - r * row_h - row_h / 2
        for c, value in enumerate(row):
            cx = (xs[c] + xs[c + 1]) / 2
            _text(msp, value, cx, cy, layer="A-TABLE", align=TextEntityAlignment.MIDDLE_CENTER)
    _text(msp, "构件截面表", xs[0], y_top + 600, h=H * 1.4)
    doc.saveas(path)


def dense_structure(path: Path) -> None:
    """挤的结构平面：轴网、梁边上一串构件名，上下只隔 1.6–2 个字高、左右错开，像 A1 服装车间结构图。

    正下方常被下一条挡住，旁边错开处有空：用来量「挤的地方压不压字」。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 36000, 20000)
    for x in range(2000, 34001, 6000):
        msp.add_line((x, 1500), (x, 18500), dxfattribs={"layer": "A-WALL"})
    for y in range(2000, 18001, 4000):
        msp.add_line((1500, y), (34500, y), dxfattribs={"layer": "A-WALL"})
    names = ["框架梁", "次梁", "框架柱", "楼板", "构造柱", "圈梁", "过梁", "连梁", "悬挑梁", "基础梁"]
    n = 0
    for gx in range(5):
        for gy in range(4):
            x0, y0 = 2600 + gx * 6000, 2600 + gy * 4000
            for k in range(4):
                name = names[(n + k) % len(names)]
                # 一串标注：上下隔 1.6–2 个字高，左右错开半个到一个词宽。
                x = x0 + (k % 2) * H * 2.2 + (gx % 2) * H * 0.5
                y = y0 + k * H * (1.6 + 0.4 * ((n + k) % 2))
                _text(msp, f"{name}KL{n + k}", x, y)
            n += 4
    doc.saveas(path)


def title_block(path: Path) -> None:
    """图签（像 BAT 6 的图签栏）：每格左上一行中文标签、下面一行英文（P. MANAGER 这种），右边几格空着签字；
    图签旁边一大片空白。另有一张小表，每格上下两段中文（用来看并排表一格几段字排不排得开）。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 60000, 40000)
    labels = [("合作单位", "COOPERATION"), ("建设单位", "OWNER"), ("工程名称", "PROJECT NAME"),
              ("项目名称", "ITEM NAME"), ("项目负责人", "P. MANAGER"), ("所长", "SUPERINTENDENT"),
              ("审核人", "APPROVED BY"), ("专业负责人", "MAJOR INCHECKED"), ("校对人", "CHECKED BY"),
              ("设计人", "DESIGNED BY"), ("制图人", "DRAWN BY")]
    heights = [15, 15, 15, 15, 7.5, 4.5, 4.5, 7.5, 4.5, 4.5, 4.5]
    x0, width, top = 40000.0, 38 * H, 37000.0
    y = top
    rows = []
    for row_h in heights:
        rows.append((y - row_h * H, y))
        y -= row_h * H
    _rect(msp, x0, y, x0 + width, top, layer="A-TABLE")
    for bottom, _top in rows[:-1]:
        msp.add_line((x0, bottom), (x0 + width, bottom), dxfattribs={"layer": "A-TABLE"})
    for xs in (15 * H, 26.5 * H):
        msp.add_line((x0 + xs, y), (x0 + xs, rows[4][1]), dxfattribs={"layer": "A-TABLE"})
    for (bottom, row_top), (zh, en) in zip(rows, labels, strict=True):
        ty = row_top - 1.6 * H if row_top - bottom > 8 * H else (row_top + bottom) / 2 + 0.3 * H
        _text(msp, zh, x0 + 0.5 * H, ty, h=0.8 * H, layer="A-TABLE")
        _text(msp, en, x0 + 0.6 * H, ty - 1.3 * H, h=0.55 * H, layer="A-TABLE")
    # 小表：两列三行，每格上下两段中文。
    tx, ttop, cw, ch = 4000.0, 30000.0, 14 * H, 5 * H
    pairs = [("钢柱", "现场焊接"), ("钢梁", "工厂制作"), ("檩条", "镀锌处理"), ("支撑", "螺栓连接"),
             ("隅撑", "现场安装"), ("拉条", "两端套丝")]
    for r in range(3):
        for c in range(2):
            x, yy = tx + c * cw, ttop - r * ch
            _rect(msp, x, yy - ch, x + cw, yy, layer="A-TABLE")
            a, b = pairs[r * 2 + c]
            _text(msp, a, x + 0.5 * H, yy - 1.8 * H, layer="A-TABLE")
            _text(msp, b, x + 0.5 * H, yy - 3.6 * H, layer="A-TABLE")
    doc.saveas(path)


_NOTES_ZH = [
    ("1.图中拉条除注明外均设于檩条跨度3分点处(跨度大于6m)、檩条跨度2分点处(跨度不大于6m)。", 0.0),
    ("檩条跨度4分点处(跨度大于9m)。", 1.5),
    ("2.本图中檩条间距是结合建筑和暖通专业的要求设置,", 0.0),
    ("严禁未经设计人员同意的随意调整。", 1.5),
    ("3.端檩条均需设置专用槽钢堵头.", 0.0),
    ("4.檩托板未注明焊缝均为双面满焊,焊脚高度hf=6mm.", 0.0),
    ("5.图中门框立柱(MZ-X)与地圈梁预埋件连接。", 0.0),
    ("6.墙檩端部悬挑长度,依据现场情况确定。", 0.0),
]
_NOTES_FR = [
    "Notes :  1. Sauf indication contraire, les tirants sont disposés au tiers de la portée des pannes (portée > 6 m),",
    "au milieu de la portée (portée ≤ 6 m), au quart de la portée (portée > 9 m).",
    "2. L'entraxe des pannes est défini en coordination avec les exigences architecturales et CVC ;",
    "toute modification sans l'accord du concepteur est strictement interdite.",
    "3. Toutes les pannes de rive doivent être équipées de bouchons d'extrémité en profilé U.",
    "4. Sauf indication contraire, les soudures des consoles sont continues des deux côtés, hf = 6 mm.",
    "5. Les montants de huisserie (MZ-X) sont raccordés aux pièces pré-encastrées de la longrine.",
    "6. La longueur en porte-à-faux des lisses murales est à déterminer selon le chantier.",
    "7. Le symbole sur le plan indique des portes, fenêtres ou autres réservations ;",
    "toutes les ouvertures doivent être vérifiées avec les autres corps d'état avant exécution.",
]


def _numbered_notes(msp, x0: float, top: float) -> float:
    """说明 1–7：「说明:」在第 1 条左边同一行，第 1、2 条各折一行，第 7 条中间夹一个图例小方框、下面还有一行。
    返回最后一行的底。"""
    step = 2.3 * H
    _text(msp, "说明:", x0, top, layer="A-NOTE")
    x = x0 + 4.0 * H
    y = top
    for line, indent in _NOTES_ZH:
        _text(msp, line, x + indent * H, y, layer="A-NOTE")
        y -= step
    _text(msp, "7.图中", x, y, layer="A-NOTE")
    _rect(msp, x + 3.6 * H, y - 0.9 * H, x + 7.6 * H, y + 0.9 * H, layer="A-NOTE")
    msp.add_line((x + 3.6 * H, y - 0.9 * H), (x + 7.6 * H, y + 0.9 * H), dxfattribs={"layer": "A-NOTE"})
    _text(msp, "表示门、窗或其它预留洞口,", x + 4.0 * H, y, layer="A-NOTE")
    y -= step
    _text(msp, "所有洞口须结合其它专业图纸,经确认无误后方可施工。", x + 1.5 * H, y, layer="A-NOTE")
    return y


def numbered_notes(path: Path) -> None:
    """编号说明（像 BAT 6 说明页）：左边一份下面已有法文「Notes : 1.–7.」整块对照，不该再翻；
    右边一份只有中文，要整条翻、编号留在译文开头、第 1、7 条跨行的要合成一条。"""
    doc = _new()
    msp = doc.modelspace()
    _frame(msp, 90000, 40000)
    bottom = _numbered_notes(msp, 2000, 36000)
    y = bottom - 2.2 * H
    for index, line in enumerate(_NOTES_FR):
        indent = 0.0 if index == 0 or line[:1].isalpha() and not line.startswith("Notes") else 2.5
        _text(msp, line, 2000 + indent * H, y, h=0.75 * H, layer="A-NOTE")
        y -= 1.4 * H
    _numbered_notes(msp, 48000, 36000)
    doc.saveas(path)


SAMPLES = {
    "dense_rooms": dense_rooms,
    "legend_table": legend_table,
    "section_table": section_table,
    "dense_structure": dense_structure,
    "title_block": title_block,
    "numbered_notes": numbered_notes,
    "leader_callouts": leader_callouts,
    "notes_mtext": notes_mtext,
    "existing_bilingual": existing_bilingual,
    "bilingual_notes_fr_source": bilingual_notes_fr_source,
    "legacy_gbk_codepage": legacy_gbk_codepage,
    "legacy_notes_bilingual": legacy_notes_bilingual,
    "existing_pairs_unsure": existing_pairs_unsure,
}


def main() -> None:
    for name, build in SAMPLES.items():
        build(HERE / f"{name}.dxf")


if __name__ == "__main__":
    main()
