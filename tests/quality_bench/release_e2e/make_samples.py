"""Made-up samples for the release end-to-end run: a Word file, a mixed PDF (text page + scans) and a French scan."""
import io, sys
from pathlib import Path
import numpy as np, pymupdf
from docx import Document
from PIL import Image, ImageDraw, ImageFont

OUT = Path(sys.argv[1]); OUT.mkdir(parents=True, exist_ok=True)
FONT = "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"
W, H = 1240, 1754  # A4 at 150 dpi

HEAD = "示例泵站改造工程施工说明"
P1 = ["第一章 总则",
 "本说明为软件测试用的虚构文件，工程名称、数据和编号都是编写的，不对应任何真实项目。",
 "1.1 泵房为单层钢筋混凝土结构，建筑面积 268 平方米，设计使用年限 50 年，抗震设防烈度 7 度。",
 "1.2 施工单位进场前应复核所有轴线和标高，偏差超过 5 mm 时，不得继续施工，并应在 24 小时内书面通知监理。",
 "1.3 混凝土强度等级不低于 C35，抗渗等级 P8，水胶比不大于 0.45。冬季施工时，入模温度不得低于 5 ℃。",
 "第二章 设备安装",
 "2.1 水泵安装前应清除底座上的油污。联轴器径向偏差不大于 0.08 mm，轴向间隙为 3～5 mm。",
 "2.2 阀门必须逐个做严密性试验，试验压力为 1.6 MPa，保压 30 分钟，无渗漏为合格。"]
SCAN1 = ["第三章 管道试压",
 "3.1 管道安装完成后，先冲洗，再分段试压。每段长度不得超过 500 m。",
 "3.2 试验压力为工作压力的 1.5 倍，且不得低于 0.9 MPa。升压应分三次进行，每次间隔 10 分钟。",
 "3.3 稳压 10 分钟后，压力降不大于 0.05 MPa 且无渗漏，方可判定合格；否则应查明原因，修复后重新试验。",
 "3.4 未经监理书面同意，施工单位不得回填管沟。"]
ROWS = [["序号", "名称", "规格型号", "单位", "数量", "备注"], ["1", "离心泵", "QX-250-32", "台", "4", "三用一备"],
 ["2", "电动蝶阀", "DN300 PN16", "个", "12", "带手动装置"], ["3", "止回阀", "DN250 PN16", "个", "4", "缓闭式"],
 ["4", "焊接钢管", "DN400×8", "m", "186.5", "内外防腐"], ["5", "液位计", "0～6 m", "套", "2", "超声波式"],
 ["6", "配电柜", "GP-07", "面", "3", "防护等级 IP54"]]
FORM = [["工程名称", "示例泵站改造工程"], ["检查部位", "进水池底板 A3～B5 轴"], ["检查日期", "2026 年 3 月 18 日"], ["记录编号", "JL-2026-0318"],
 ["检查内容", "钢筋间距 150 mm，保护层厚度 40 mm，搭接长度 720 mm，绑扎牢固，无漏绑。"],
 ["检查结论", "底板东侧两处保护层不足，整改后复查合格，同意浇筑混凝土。"]]
FR = ["Chapitre 4 - Essais et réception",
 "4.1 Les essais de compactage sont réalisés tous les 250 m² et par couche de 20 cm. Le taux de compactage exigé est de 95 % de l'Optimum Proctor Modifié.",
 "4.2 L'entrepreneur ne doit en aucun cas remblayer les tranchées avant l'accord écrit du maître d'œuvre.",
 "4.3 La réception provisoire est prononcée dans un délai de 15 jours après la fin des travaux, sauf si des réserves majeures subsistent.",
 "4.4 Le délai de garantie est de 12 mois. La retenue de garantie est fixée à 7 % du montant initial du marché."]
FR_ROWS = [["N°", "Désignation", "Unité", "Quantité", "Prix unitaire (DH)"], ["4.01", "Déblais en terrain rocheux", "m³", "1 248,50", "85,00"],
 ["4.02", "Béton armé dosé à 350 kg/m³", "m³", "76,20", "1 450,00"], ["4.03", "Enduit étanche", "m²", "312,00", "64,50"],
 ["4.04", "Regard de visite 100 × 100 cm", "U", "9", "2 300,00"]]

def docx():
    d = Document(); d.add_heading(HEAD, 0)
    for t in P1 + SCAN1: (d.add_heading(t, 1) if t.startswith("第") else d.add_paragraph(t))
    d.add_heading("第四章 主要设备材料表", 1)
    t = d.add_table(rows=0, cols=6); t.style = "Table Grid"
    for r in ROWS:
        for c, v in zip(t.add_row().cells, r): c.text = v
    d.add_paragraph("注：以上数量仅供测试，实际以图纸为准。")
    d.save(OUT / "sample_zh.docx")

def font(s): return ImageFont.truetype(FONT, s)
def wrap(dr, text, f, w):
    out, cur = [], ""
    units = text.split(" ") if text.isascii() or "é" in text or "è" in text else list(text)
    sep = " " if len(units[0]) > 1 or units != list(text) else ""
    for u in units:
        n = cur + (sep if cur else "") + u
        if dr.textlength(n, font=f) > w and cur: out.append(cur); cur = u
        else: cur = n
    return out + [cur]
def text(dr, y, t, size=28, x=130, w=980):
    f = font(size)
    for l in wrap(dr, t, f, w): dr.text((x, y), l, font=f, fill=(25, 25, 30)); y += int(size * 1.6)
    return y + 14
def table(dr, y, rows, widths, size=24, x=130):
    f = font(size)
    for r in rows:
        cells = [wrap(dr, v, f, w - 24) for v, w in zip(r, widths)]
        h = max(len(c) for c in cells) * int(size * 1.5) + 24; cx = x
        for c, w in zip(cells, widths):
            dr.rectangle((cx, y, cx + w, y + h), outline=(30, 30, 30), width=2)
            for i, l in enumerate(c): dr.text((cx + 12, y + 12 + i * int(size * 1.5)), l, font=f, fill=(25, 25, 30))
            cx += w
        y += h
    return y + 30
def scan(im, seed):
    rng = np.random.default_rng(seed)
    im = im.rotate(0.5 if seed % 2 else -0.4, Image.BICUBIC, fillcolor=(250, 249, 245))
    a = np.asarray(im).astype(np.int16) + rng.integers(-9, 10, (H, W, 1), dtype=np.int16)
    b = io.BytesIO(); Image.fromarray(a.clip(0, 255).astype(np.uint8)).save(b, "JPEG", quality=72); return b.getvalue()
def page(): im = Image.new("RGB", (W, H), (250, 249, 245)); return im, ImageDraw.Draw(im)
def add_scan(doc, data): doc.new_page(width=595, height=842).insert_image(pymupdf.Rect(0, 0, 595, 842), stream=data)

def pdfs():
    doc = pymupdf.open(); p = doc.new_page(width=595, height=842); y = 70
    p.insert_font("zh", fontfile=FONT); f = pymupdf.Font(fontfile=FONT)
    p.insert_text((62, y), HEAD, fontsize=18, fontname="zh"); y += 34
    for t in P1:
        s = 13 if t.startswith("第") else 10.5; cur = ""
        for ch in t + "\0":
            if ch == "\0" or f.text_length(cur + ch, s) > 470:
                p.insert_text((62, y), cur, fontsize=s, fontname="zh"); y += s * 1.6; cur = ""
            cur += ch if ch != "\0" else ""
        y += 7
    im, dr = page(); y = 130
    for t in SCAN1: y = text(dr, y, t, 34 if t.startswith("第") else 28)
    add_scan(doc, scan(im, 1))
    im, dr = page(); y = text(dr, 130, "第四章 主要设备材料表", 34)
    y = table(dr, y, ROWS, [80, 190, 230, 90, 130, 260]); text(dr, y, "注：以上数量仅供测试，实际以图纸为准。", 24)
    add_scan(doc, scan(im, 2))
    im, dr = page(); y = text(dr, 130, "隐蔽工程检查记录", 38, x=440); y = table(dr, y, FORM, [240, 740], 26)
    red = (200, 40, 40); dr.ellipse((800, y + 60, 1040, y + 300), outline=red, width=6)
    dr.text((848, y + 150), "测试专用章", font=font(30), fill=red); text(dr, y + 340, "记录人：（测试）        复核人：（测试）", 26)
    add_scan(doc, scan(im, 3))
    doc.set_toc([[1, "第一章 总则", 1], [1, "第三章 管道试压", 2], [1, "第四章 主要设备材料表", 3], [1, "隐蔽工程检查记录", 4]])
    doc.subset_fonts(); doc.save(OUT / "sample_zh_mixed.pdf", deflate=True, garbage=3)
    doc = pymupdf.open(); im, dr = page(); y = 130
    for t in FR: y = text(dr, y, t, 32 if t.startswith("Chap") else 26)
    y = table(dr, y + 20, FR_ROWS, [90, 420, 100, 160, 210], 23)
    add_scan(doc, scan(im, 4)); doc.save(OUT / "sample_fr_scan.pdf", deflate=True, garbage=3)
docx(); pdfs()
