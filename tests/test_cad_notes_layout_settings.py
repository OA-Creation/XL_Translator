"""CAD 设计说明排版模式（cad_output.notes_layout_mode）设置模型与 /api/settings 契约测试。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from settings import (
    CAD_NOTES_LAYOUT_MODES,
    AppSettings,
    CadOutputSettings,
    load_settings,
    save_settings,
)
from tests.app_data_isolation import IsolatedAppDataTestCase


def test_cad_notes_layout_mode_default_and_allowed_values():
    assert CAD_NOTES_LAYOUT_MODES == ("auto", "dual_column", "interleaved", "sidecar")
    fresh = CadOutputSettings()
    assert fresh.notes_layout_mode == "auto"
    assert fresh.outside_order == "below,right,left,above"

    for mode in CAD_NOTES_LAYOUT_MODES:
        obj = CadOutputSettings(notes_layout_mode=mode)
        assert obj.notes_layout_mode == mode
        dumped = obj.model_dump(mode="json")
        assert dumped["notes_layout_mode"] == mode
        restored = CadOutputSettings.model_validate(dumped)
        assert restored.notes_layout_mode == mode


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("auto", "auto"),
        ("  DUAL_COLUMN  ", "dual_column"),
        ("Interleaved", "interleaved"),
        (" sidecar ", "sidecar"),
        ("", "auto"),
        ("unknown_mode", "auto"),
        (None, "auto"),
        (42, "auto"),
        (["dual_column"], "auto"),
    ],
)
def test_cad_notes_layout_mode_normalizes_invalid_or_loose_inputs(raw, expected):
    obj = CadOutputSettings.model_validate({"notes_layout_mode": raw})
    assert obj.notes_layout_mode == expected


def test_legacy_cad_output_without_notes_layout_mode_keeps_outside_order_compatible():
    legacy = {
        "display_mode": "source_first",
        "outside_order": "right,below",
        "translation_font": "original",
    }
    restored = CadOutputSettings.model_validate(legacy)
    assert restored.notes_layout_mode == "auto"
    assert restored.display_mode == "source_first"
    assert restored.outside_order == "right,below,left,above"
    assert restored.translation_font == "original"


class CadNotesLayoutSettingsApiTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(create_app())

    def test_defaults_and_roundtrip_via_settings_api(self) -> None:
        defaults = self.client.get("/api/settings/defaults").json()
        self.assertEqual(defaults["app"]["cad_output"]["notes_layout_mode"], "auto")

        initial = self.client.get("/api/settings").json()
        self.assertEqual(initial["cad_output"]["notes_layout_mode"], "auto")

        for mode in CAD_NOTES_LAYOUT_MODES:
            res = self.client.put(
                "/api/settings",
                json={"cad_output": {"display_mode": "source_first", "notes_layout_mode": mode}},
            )
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertEqual(body["cad_output"]["notes_layout_mode"], mode)
            self.assertEqual(body["cad_output"]["display_mode"], "source_first")
            self.assertEqual(body["cad_output"]["outside_order"], "below,right,left,above")

            reloaded = self.client.get("/api/settings").json()
            self.assertEqual(reloaded["cad_output"]["notes_layout_mode"], mode)

    def test_invalid_and_null_notes_layout_mode_fallback_to_auto_via_api(self) -> None:
        first = self.client.put("/api/settings", json={"cad_output": {"notes_layout_mode": "sidecar"}})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["cad_output"]["notes_layout_mode"], "sidecar")

        for bad in ("bogus", "", None, 123):
            res = self.client.put("/api/settings", json={"cad_output": {"notes_layout_mode": bad}})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.json()["cad_output"]["notes_layout_mode"], "auto")

    def test_legacy_settings_json_missing_notes_layout_mode_loads_losslessly(self) -> None:
        base = AppSettings()
        base.cad_output.display_mode = "source_first"
        base.cad_output.outside_order = "right,below,left,above"
        save_settings(base)

        raw = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        raw["cad_output"].pop("notes_layout_mode", None)
        settings_module.SETTINGS_PATH.write_text(
            json.dumps(raw, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        loaded = load_settings()
        self.assertEqual(loaded.cad_output.notes_layout_mode, "auto")
        self.assertEqual(loaded.cad_output.display_mode, "source_first")
        self.assertEqual(loaded.cad_output.outside_order, "right,below,left,above")

        via_api = self.client.get("/api/settings").json()
        self.assertEqual(via_api["cad_output"]["notes_layout_mode"], "auto")
        self.assertEqual(via_api["cad_output"]["outside_order"], "right,below,left,above")
