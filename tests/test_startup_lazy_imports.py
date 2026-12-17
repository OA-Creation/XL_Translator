"""Starting the engine does not load the libraries only a translation task needs (work package 1.9).

The desktop window appears only once the engine answers ``/health``, so
everything ``create_app`` imports is time the user stares at nothing.  The
document, spreadsheet and image libraries and the task runners are loaded the
first time a task or scan needs them (or by the warm-up shortly after start),
not before the window can appear.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_PROBE = """
import json, sys
from api.app import create_app
create_app(auth_token="x")
print(json.dumps(sorted(m for m in sys.modules)))
"""


def _modules_after_create_app(extra_env: dict[str, str] | None = None) -> set[str]:
    with tempfile.TemporaryDirectory(prefix="translator-lazy-imports-") as app_data:
        env = os.environ.copy()
        env["TRANSLATOR_APP_DATA_DIR"] = app_data
        env.update(extra_env or {})
        output = subprocess.run(
            [sys.executable, "-c", _PROBE],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        ).stdout
    return set(json.loads(output.strip().splitlines()[-1]))


class StartupLazyImportTests(unittest.TestCase):
    def test_create_app_leaves_task_only_libraries_unloaded(self) -> None:
        from core.startup_imports import DEFERRED_MODULES

        loaded = _modules_after_create_app()
        self.assertEqual(sorted(name for name in DEFERRED_MODULES if name in loaded), [])
        self.assertNotIn("xlrd", loaded)

    def test_switch_off_restores_eager_loading(self) -> None:
        from core.startup_imports import DEFERRED_MODULES, LAZY_SWITCH

        loaded = _modules_after_create_app({LAZY_SWITCH: "0"})
        self.assertEqual(sorted(name for name in DEFERRED_MODULES if name not in loaded), [])

    def test_warm_up_imports_every_deferred_module(self) -> None:
        from core import startup_imports

        failures = startup_imports.warm_up(delay_seconds=0)
        self.assertEqual(failures, [])
        for name in startup_imports.DEFERRED_MODULES:
            self.assertIn(name, sys.modules)


if __name__ == "__main__":
    unittest.main()
