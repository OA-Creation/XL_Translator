"""Tests for pdf.image_review_pages setting default, persistence, API and snapshot."""

from __future__ import annotations

import json
import unittest

from fastapi.testclient import TestClient

from api.app import create_app
from api.surfaces.pdf import PdfSurface
from api.task_contracts import TaskOptions
from config import SETTINGS_SCHEMA_VERSION
from settings import AppSettings, PdfSettings, load_settings, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase


class PdfImageReviewSettingTests(IsolatedAppDataTestCase):
    def test_default_is_on(self) -> None:
        self.assertTrue(PdfSettings().image_review_pages)
        self.assertTrue(AppSettings().pdf.image_review_pages)

    def test_missing_or_blank_key_defaults_to_on_without_migration(self) -> None:
        for payload in (
            {"settings_version": SETTINGS_SCHEMA_VERSION},
            {"settings_version": SETTINGS_SCHEMA_VERSION, "pdf": {}},
            {"settings_version": SETTINGS_SCHEMA_VERSION, "pdf": {"target_lang": "en"}},
            {"settings_version": SETTINGS_SCHEMA_VERSION, "pdf": {"image_review_pages": None}},
            {"settings_version": SETTINGS_SCHEMA_VERSION, "pdf": {"image_review_pages": ""}},
        ):
            with self.subTest(payload=payload):
                self.app_data_dir.mkdir(parents=True, exist_ok=True)
                settings_path = self.app_data_dir / "settings.json"
                settings_path.write_text(
                    json.dumps(payload, ensure_ascii=False),
                    encoding="utf-8",
                )
                loaded = load_settings()
                self.assertTrue(loaded.pdf.image_review_pages)
                self.assertEqual(loaded.settings_version, SETTINGS_SCHEMA_VERSION)

    def test_persisting_false_round_trips(self) -> None:
        settings = load_settings()
        self.assertTrue(settings.pdf.image_review_pages)
        settings.pdf.image_review_pages = False
        save_settings(settings)
        reloaded = load_settings()
        self.assertFalse(reloaded.pdf.image_review_pages)

    def test_api_round_trip_and_defaults(self) -> None:
        app = create_app(auth_token="test-token")
        client = TestClient(app)
        headers = {"X-Translator-Token": "test-token"}

        defaults_resp = client.get("/api/settings/defaults", headers=headers)
        self.assertEqual(defaults_resp.status_code, 200)
        self.assertTrue(defaults_resp.json()["app"]["pdf"]["image_review_pages"])

        get_resp = client.get("/api/settings", headers=headers)
        self.assertEqual(get_resp.status_code, 200)
        self.assertTrue(get_resp.json()["pdf"]["image_review_pages"])

        put_resp = client.put(
            "/api/settings",
            headers=headers,
            json={"pdf": {"image_review_pages": False}},
        )
        self.assertEqual(put_resp.status_code, 200)
        self.assertFalse(put_resp.json()["pdf"]["image_review_pages"])

        after_resp = client.get("/api/settings", headers=headers)
        self.assertEqual(after_resp.status_code, 200)
        self.assertFalse(after_resp.json()["pdf"]["image_review_pages"])

    def test_pdf_surface_snapshot_exposes_value(self) -> None:
        surface = PdfSurface()
        default_settings = AppSettings()
        snap_on = surface.snapshot(settings=default_settings, files=[], options=TaskOptions())
        self.assertTrue(snap_on["pdf"]["image_review_pages"])

        off_settings = AppSettings()
        off_settings.pdf.image_review_pages = False
        snap_off = surface.snapshot(settings=off_settings, files=[], options=TaskOptions())
        self.assertFalse(snap_off["pdf"]["image_review_pages"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
