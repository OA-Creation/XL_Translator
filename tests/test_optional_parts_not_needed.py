"""PyMuPDF and the other PDF parts are optional downloads: the app starts and every task path loads without them."""
import os
import subprocess
import sys
from pathlib import Path

CODE = """
import importlib, pkgutil, sys
for name in ("pymupdf", "fitz", "pdf2docx", "babeldoc", "cv2", "numpy", "fontTools", "onnxruntime", "rapidocr"):
    sys.modules[name] = None  # importing it now fails
import api, cli, core
# The two picture readers are loaded only once the recognition part is there.
NEED_NUMPY = {"core.formats.pdf.ppocr_engine", "core.formats.pdf.pdf_vector.cjk_ocr"}
for package in (api, cli, core):
    for module in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
        if not module.name.endswith("__main__") and module.name not in NEED_NUMPY:
            importlib.import_module(module.name)
"""


def test_every_module_loads_without_the_optional_parts(tmp_path):
    done = subprocess.run([sys.executable, "-c", CODE], cwd=Path(__file__).parents[1], capture_output=True, text=True,
                          env={**os.environ, "TRANSLATOR_APP_DATA_DIR": str(tmp_path)})
    assert done.returncode == 0, done.stderr[-2000:]
