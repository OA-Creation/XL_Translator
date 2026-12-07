"""临时：下载公开的摩洛哥规范 PDF，看页数/文字层，给「翻译示例」挑页（线程 做一份可外发的翻译对比文件）。"""
import json, subprocess, sys
from pathlib import Path
import fitz  # PDF 处理组件

OUT = Path("tests/quality_bench/results/showcase")
OUT.mkdir(parents=True, exist_ok=True)
URLS = {
    "rtcm_outils.pdf": "https://energypedia.info/images/c/c8/R%C3%A8glement_Thermique_de_Construction_au_Maroc_et_Outils_Informatiques_de_Mise_en_Oeuvre.pdf",
    "rtcm_depliant.pdf": "https://energypedia.info/images/e/e0/210707_D01_-_Depliant_RTCM_MA.pdf",
    "decret_2_13_874.pdf": "https://energetique.uae.ma/textes_energ/decret_%202_13_874%20_construction.pdf",
    "recap_reglement.pdf": "https://energetique.uae.ma/textes_energ/Recapitulatif_reglement_construction.pdf",
    "bee_rtcm.pdf": "https://energypedia.info/images/5/5f/B%C3%A2timent_%C3%89nerg%C3%A9tiquement_Performant_et_RTCM.pdf",
}
info = {}
for name, url in URLS.items():
    path = OUT / name
    subprocess.run(["curl", "-sSL", "-m", "120", "-A", "Mozilla/5.0", "-o", str(path), url])
    try:
        doc = fitz.open(path)
    except Exception as e:
        info[name] = f"open failed {e}"; path.unlink(missing_ok=True); continue
    pages = []
    thumbs = OUT / (path.stem + "_thumbs")
    thumbs.mkdir(exist_ok=True)
    for i, page in enumerate(doc):
        text = page.get_text()
        pages.append({"page": i + 1, "chars": len(text), "tables": len(page.find_tables().tables) if hasattr(page, "find_tables") else -1,
                      "head": " ".join(text.split())[:160]})
        page.get_pixmap(dpi=40).save(thumbs / f"p{i+1:03d}.png")
    info[name] = {"bytes": path.stat().st_size, "pages": pages}
(OUT / "fetch.json").write_text(json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8")
print(json.dumps({k: (v if isinstance(v, str) else [v["bytes"], len(v["pages"])]) for k, v in info.items()}))
