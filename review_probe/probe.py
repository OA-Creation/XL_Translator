"""临时：用自编页面看真模型在两档下怎么判。合并前删掉。"""
import json, os, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image, ImageDraw, ImageFont
F = "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"
f = lambda n: ImageFont.truetype(F, n)
SRC = {"head": "Rapport d'étude de sol - Exemple - Commune de Valmira", "title": "3. Structure de la chaussée",
 "p1": "La couche de grave a une épaisseur de 20 cm. La couche d'enrobé a une épaisseur de 6 cm.",
 "p2": "Il est interdit de circuler sur la plateforme avant le compactage.",
 "p3": "La densité mesurée est de 2,5 t/m3 et la teneur en eau est de 8 %.",
 "rows": [("Couche", "Matériau", "Épaisseur"), ("Fondation", "Gravier", "20 cm"), ("Roulement", "Enrobé", "6 cm")]}
OK = {"head": "土质勘察报告 - 示例 - 瓦尔米拉镇", "title": "3. 路面结构",
 "p1": "级配碎石层厚度为 20 cm。沥青混合料层厚度为 6 cm。", "p2": "压实之前，禁止在路基上通行。",
 "p3": "实测密度为 2.5 t/m3，含水率为 8 %。",
 "rows": [("层", "材料", "厚度"), ("基层", "砾石", "20 cm"), ("面层", "沥青混合料", "6 cm")]}
V = {"01_clean": {}, "02_distorted": {"_warp": 1}, "03_header_char": {"head": "土质勘察报 - 示例 - 瓦尔米拉镇"},
 "04_garbled_place": {"_mash": 1}, "05_number_missing": {"p3": "实测密度为 t/m3，含水率为 8 %。"},
 "06_thickness": {"p1": "级配碎石层厚度为 20 cm。沥青混合料层厚度为 8 cm。"},
 "07_negation": {"p2": "压实之前，可以在路基上通行。"}, "08_missing_sentence": {"p2": ""},
 "09_untranslated": {"p2": SRC["p2"]},
 "10_material": {"rows": [OK["rows"][0], ("基层", "混凝土", "20 cm"), OK["rows"][2]]}}
def draw(d):
    im = Image.new("RGB", (1240, 1000), "white"); g = ImageDraw.Draw(im)
    g.text((70, 50), d["head"], font=f(26), fill=0); g.line((70, 95, 1170, 95), fill=0, width=2)
    g.text((70, 140), d["title"], font=f(36), fill=0)
    for y, k in ((230, "p1"), (300, "p2"), (370, "p3")): g.text((70, y), d[k], font=f(25), fill=0)
    for r, row in enumerate(d["rows"]):
        for c, t in enumerate(row):
            x, y = 70 + c * 360, 470 + r * 70
            g.rectangle((x, y, x + 360, y + 70), outline=0, width=2); g.text((x + 15, y + 18), t, font=f(26), fill=0)
    if d.get("_warp"):  # 第一段字左右轻微扭动，仍读得出
        import math
        part = im.crop((60, 220, 1180, 270)); out = Image.new("RGB", part.size, "white")
        for y in range(part.height): out.paste(part.crop((0, y, part.width, y + 1)), (round(2.5 * math.sin(y / 4)), y))
        im.paste(out, (60, 220))
    if d.get("_mash"):  # 地名的笔画打乱，认不出
        x0 = 70 + round(g.textlength("土质勘察报告 - 示例 - ", font=f(26))); part = im.crop((x0, 45, x0 + 140, 85)); out = part.copy()
        for i in range(0, 140, 10):
            for j in range(0, 40, 10): out.paste(part.crop((i, j, i + 10, j + 10)), ((i * 3 + j) % 140, (j * 3 + 10) % 40))
        im.paste(out, (x0, 45))
    return im
out = Path(os.environ.get("OUT", "/tmp/probe")); out.mkdir(exist_ok=True, parents=True)
draw(SRC).save(out / "src.png")
for k, v in V.items(): draw({**OK, **v}).save(out / f"{k}.png")
if os.environ.get("ANTHROPIC_API_KEY"):
    from core.formats.pdf.pdf_review import OpenAICompatiblePdfReviewClient
    from core.model_roles import EffectiveModelConfig
    cfg = EffectiveModelConfig(role="pdf_review", label="r", capability="vision_text", mode="cloud", provider="claude",
        model="claude-haiku-5-5", base_url="https://api.anthropic.com/v1", api_key=os.environ["ANTHROPIC_API_KEY"])
    def one(job):
        level, k, n = job
        try:
            r = OpenAICompatiblePdfReviewClient().review_page(source_image_path=out / "src.png", translated_image_path=out / f"{k}.png",
                target_language="简体中文", model_config=cfg, level=level)
            return job, ("通过" if r.passed else "重画") + ("+待复核" if r.passed and r.flagged_issues else ""), [i.problem[:110] for i in (*r.blocking_issues, *r.flagged_issues)], r.minor_suggestions[:3]
        except Exception as e: return job, "出错", [type(e).__name__, str(e)[:200]], []
    jobs = [(l, k, n) for l in ("standard", "strict") for k in V for n in range(3)]
    with ThreadPoolExecutor(4) as ex:
        for r in ex.map(one, jobs): print("PROBE", json.dumps(r, ensure_ascii=False), flush=True)
