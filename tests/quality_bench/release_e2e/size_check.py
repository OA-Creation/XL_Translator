"""Throwaway: one image-size request with a made-up page. Prints only sizes; never keys, host or body."""
import base64, io, json, os, re, time
from pathlib import Path
import httpx
from PIL import Image, ImageDraw, ImageFont

W, H = 1440, 2048
page = Image.new("RGB", (W, H), "white")
d = ImageDraw.Draw(page)
font = ImageFont.load_default(size=40)
for i, line in enumerate(["Notice de controle (exemple)", "1. Verifier la temperature du palier.", "2. Nettoyer le filtre a air.", "3. Noter le niveau d'huile."]):
    d.text((120, 160 + i * 110), line, fill="black", font=font)
d.rectangle((120, 700, 1320, 1500), outline="black", width=4)
buf = io.BytesIO(); page.save(buf, "PNG")
base = re.sub(r"/v1/?$", "", os.environ["RELAY_BASE_URL"].rstrip("/")) + "/v1/images/edits"
start = time.time()
result = {"requested": f"{W}x{H}", "requests": 1}
try:
    r = httpx.post(base, headers={"Authorization": "Bearer " + os.environ["RELAY_LUNA_API_KEY"]}, timeout=600,
                   data={"model": "gpt-image-2.6-sunburst", "prompt": "Translate all text on this page into English. Keep the layout.",
                         "size": f"{W}x{H}", "n": "1", "quality": "medium", "output_format": "png"},
                   files={"image": ("page.png", buf.getvalue(), "image/png")})
    result["status"] = r.status_code
    if r.status_code == 200:
        item = r.json()["data"][0]
        raw = base64.b64decode(item["b64_json"]) if item.get("b64_json") else httpx.get(item["url"], timeout=120).content
        result["returned"] = "x".join(map(str, Image.open(io.BytesIO(raw)).size))
except Exception as error:  # noqa: BLE001 - only the kind, the text could hold the address
    result["error"] = type(error).__name__
result["seconds"] = round(time.time() - start)
print("SIZE", json.dumps(result))
out = Path("tests/quality_bench/results/release-size"); out.mkdir(parents=True)
(out / "size.json").write_text(json.dumps(result))
raise SystemExit(0 if result.get("status") == 200 else 1)
