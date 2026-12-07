"""临时：封面网址连成一串——试几种交还 BabelDOC 的写法，看哪种排出来网址之间有分隔。"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "tests" / "quality_bench" / "results" / "readme"
OUT.mkdir(parents=True, exist_ok=True)
os.environ["TRANSLATOR_APP_DATA_DIR"] = tempfile.mkdtemp(prefix="probe-app-")

from core import babeldoc_component_install as b, pdf_component_install as p  # noqa: E402

for mod in (p, b):
    mod.install()
from core.babeldoc_component import translate_pdf  # noqa: E402
import pymupdf  # noqa: E402

SEP = {"en": "\u2002", "thin": "\u2009", "nbsp_zw": "\u00a0\u200b", "zw": "\u200b", "en_long": "\u2002", "nbsp_long": "\u00a0"}
report = {}
for name, sep in SEP.items():
    seen = []

    def translate(kind, text, sep=sep, seen=seen, name=name):
        if kind != "plain":
            return text
        if "supertaqa" in text:
            urls = "MOELYi5-G7Y www.ademe.fr www.supertaqa.ma" + (" www.environnement.gov.ma www.amee.ma www.mem.gov.ma" * 2 if name.endswith("_long") else "")
            ans = text.replace("MOELYi5-G7Y www.ademe.fr www.supertaqa.ma", urls.replace(" ", sep))
            ans = ans.replace("ADEME - Agence de l’Environnement et de la Maîtrise de l’Énergie (France) :", "法国环境与能源管理署（ADEME）：")
            seen.append(ans)
            return ans
        return text

    work = Path(tempfile.mkdtemp(prefix=f"probe-{name}-"))
    res = translate_pdf(ROOT / "tests/quality_bench/readme_samples/rtcm_depliant.pdf", work, pages=[1], lang_in="fr",
                        lang_out="zh", translate=translate, workers=1, plain_only=True)
    item = {"ok": res.ok, "error": res.error, "answers": seen}
    if res.ok and res.output_pdf:
        doc = pymupdf.open(res.output_pdf)
        page = doc[0]
        item["spans"] = [s["text"] for blk in page.get_text("dict")["blocks"] for ln in blk.get("lines", [])
                         for s in ln["spans"] if "www" in s["text"] or "MOEL" in s["text"]]
        page.get_pixmap(dpi=110, clip=pymupdf.Rect(40, 570, 600, 760)).save(OUT / f"probe_{name}.png")
    report[name] = item
    print(name, json.dumps(item, ensure_ascii=False)[:600], flush=True)
(OUT / "probe.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
