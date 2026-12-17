"""Which big libraries the engine loads at start, and which it loads later (work package 1.9).

The desktop window only appears once the engine answers ``/health``
(``spawn_sidecar`` in ``src-tauri/src/main.rs``), so every module imported
while the app is built is time the user waits in front of nothing.  The
document, spreadsheet and image libraries and the task runners are only needed
once a file is scanned or translated, so the code imports them where it uses
them, and :func:`warm_up` loads them in the background a moment after start, so
the first task does not pay for them either.

Switch: ``TRANSLATOR_STARTUP_LAZY_IMPORTS=0`` loads everything up front again,
as before this change (:func:`load_eagerly_if_switched_off`).
"""

from __future__ import annotations

import importlib
import os
import threading
import time

from loguru import logger

LAZY_SWITCH = "TRANSLATOR_STARTUP_LAZY_IMPORTS"

# Loaded on first use instead of at start.  Order is the warm-up order: the
# task runners pull in most of the libraries, so they go first.
DEFERRED_MODULES: tuple[str, ...] = (
    "core.task_runner",
    "core.word_task_runner",
    "core.formats.cad.cad_task_runner",
    "core.adapter_runner",
    "core.formats.pdf.pdf_page_snapshot",
    "core.formats.pdf.pdf_image_translation",
    "core.word_document",
    "core.xlsx_patcher",
    "openpyxl",
    "docx",
    "numpy",
    "PIL.Image",
)

# How long after start the warm-up waits, so it does not compete with the
# requests the first screen makes.
WARM_UP_DELAY_SECONDS = 2.0

_warm_up_started = threading.Event()


def lazy_imports_enabled() -> bool:
    return str(os.environ.get(LAZY_SWITCH, "1")).strip().lower() not in {"0", "false", "off", "no"}


def _import_all() -> list[str]:
    failures: list[str] = []
    for name in DEFERRED_MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - a missing optional library must not stop the engine
            logger.warning(f"[启动] 预先加载 {name} 失败，用到时再试：{exc!r}")
            failures.append(name)
    return failures


def load_eagerly_if_switched_off() -> None:
    """With the switch off, load everything now, the way the engine started before."""
    if not lazy_imports_enabled():
        _import_all()


def warm_up(delay_seconds: float = WARM_UP_DELAY_SECONDS) -> list[str]:
    """Import the deferred modules; returns the names that failed to load."""
    if delay_seconds > 0:
        time.sleep(delay_seconds)
    started = time.monotonic()
    failures = _import_all()
    logger.debug(f"[启动] 后台预先加载完成，用时 {time.monotonic() - started:.2f} 秒")
    return failures


def start_background_warm_up() -> None:
    """Start :func:`warm_up` on a daemon thread once per process (lazy mode only)."""
    if not lazy_imports_enabled() or _warm_up_started.is_set():
        return
    _warm_up_started.set()
    threading.Thread(target=warm_up, name="translator-import-warm-up", daemon=True).start()
