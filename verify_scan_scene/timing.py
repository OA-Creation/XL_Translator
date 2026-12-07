"""临时：扫描件整份说明（core/pdf_scan_scene.py）前后用时对比。合并前 git rm 掉。

用合成的扫描件（文字画成图、没有文字层），真文本模型读字、翻译、写说明；图像模型换成立刻返回的假客户端，
只量「出图前」多等的时间。用法：python verify_scan_scene/timing.py <代码目录> <app-data> <输出 json>
"""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

code_dir, app_data, out_json = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
fake = "--fake" in sys.argv
sys.path.insert(0, str(code_dir))

import os  # noqa: E402

os.environ["TRANSLATOR_APP_DATA_DIR"] = str(app_data)

from unittest.mock import patch  # noqa: E402

from PIL import Image, ImageDraw, ImageFilter, ImageFont  # noqa: E402

PAGES = [
    ["CAHIER DES CLAUSES TECHNIQUES PARTICULIERES", "Lot 03 - Menuiseries interieures",
     "Article 3.1 Portes coupe-feu", "Les portes coupe-feu seront de classe EI 60.",
     "Ferme-porte hydraulique a bras compas.", "Quincaillerie en acier inoxydable."],
    ["Article 3.2 Cloisons", "Cloisons en plaques de platre BA13 sur ossature metallique.",
     "Isolation acoustique en laine de roche 45 mm.", "Hauteur sous plafond 2,70 m.",
     "Joints traites a la bande et enduit."],
    ["Article 3.3 Faux plafonds", "Dalles minerales 600 x 600 mm sur ossature apparente.",
     "Trappe de visite tous les 12 m.", "Reaction au feu A2-s1,d0."],
    ["Article 3.4 Peinture", "Deux couches de peinture acrylique mate.",
     "Teinte au choix de l'architecte.", "Preparation des supports selon DTU 59.1."],
    ["Article 3.5 Revetements de sol", "Carrelage gres cerame 60 x 60 cm.",
     "Plinthes assorties hauteur 8 cm.", "Classement UPEC U4 P3 E3 C2."],
    ["Article 3.6 Reception des travaux", "Proces-verbal signe par le maitre d'ouvrage.",
     "Levee des reserves sous 30 jours.", "Dossier des ouvrages executes en trois exemplaires."],
]


def scanned_pdf(path: Path) -> None:
    from core.pdf_component import require_fitz

    fitz = require_fitz()
    doc = fitz.open()
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 30)
    except OSError:
        font = ImageFont.load_default()
    for lines in PAGES:
        image = Image.new("L", (1240, 1754), 250)
        draw = ImageDraw.Draw(image)
        for i, line in enumerate(lines):
            draw.text((110, 160 + i * 70), line, fill=20, font=font)
        image = image.rotate(0.6, fillcolor=250).filter(ImageFilter.GaussianBlur(0.8))
        buf = io.BytesIO()
        image.save(buf, "PNG")
        page = doc.new_page(width=595, height=842)
        page.insert_image(page.rect, stream=buf.getvalue())
    doc.save(path)
    doc.close()


class FakeImage:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.started = time.monotonic()

    def generate_page(self, **kwargs):
        self.calls.append({"t": round(time.monotonic() - self.started, 1),
                           "context": bool(kwargs.get("document_context")),
                           "pairs": len(kwargs.get("page_translations") or [])})
        image = Image.new("RGB", (1240, 1754), "white")
        buf = io.BytesIO()
        image.save(buf, "PNG")
        return buf.getvalue()


def install_components() -> None:
    from core import pdf_component_install as pdf_installer
    from core import ppocr_component_install as ppocr_installer

    pdf_installer.install()
    ppocr_installer.install()
    print("components installed", flush=True)


def main() -> None:
    if "--install" in sys.argv:
        install_components()
        return
    from api.surfaces import pdf as surface
    from core import model_roles
    from core.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
    from core.model_roles import SOURCE_INDEPENDENT
    from settings import load_settings

    work = out_json.parent / f"work-{out_json.stem}"
    work.mkdir(parents=True, exist_ok=True)
    source = work / "scan.pdf"
    scanned_pdf(source)
    settings = load_settings()
    settings.pdf.translation_route = "image"
    settings.pdf.target_lang = "zh"
    settings.pdf.review_enabled = False
    settings.pdf.smart_context = True
    settings.pdf.page_generation_concurrency = 4
    settings.output.use_custom_output_dir = True
    settings.output.custom_output_dir = str(work / "out")
    settings.image_model_role.source_role = SOURCE_INDEPENDENT
    settings.image_model_role.cloud_provider = "custom_openai"
    settings.image_model_role.cloud_model = "image-model"
    settings.image_model_role.cloud_base_url = "https://images.example/v1"
    hooks = surface._page_text_hooks(settings)
    requester = surface._document_profile_requester(settings, ())
    image = FakeImage()
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=source, name="scan", size_kb=1.0, page_count=len(PAGES))],
        settings, source_root=work, image_client=image, task_logger_enabled=False,
        page_text_hooks=hooks, profile_requester=requester, profile_concurrency=1,
    )
    real_get_key = model_roles.get_key

    def get_key(*args, **kwargs):
        return real_get_key(*args, **kwargs) or "secret"

    logs: list[str] = []
    started = time.monotonic()
    with patch("core.model_roles.get_key", side_effect=get_key):
        runner._run()
    total = time.monotonic() - started
    while not runner._queue.empty():
        message = runner._queue.get_nowait()
        text = getattr(message, "message", "")
        if text and getattr(message, "visible", False):
            logs.append(text)
    from core import ppocr_component

    ppocr_component.shutdown_reader()
    result = {"code": str(code_dir), "total_sec": round(total, 1), "image_calls": image.calls,
              "logs": [line for line in logs if "说明" in line or "读出" in line]}
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=1))


main()
