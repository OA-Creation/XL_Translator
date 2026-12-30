"""Tests for #661 PR-2: subscription connection schema, migration, roles, and security boundaries."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import config as config_module
import settings as settings_module
from api.app import create_app
from core import diagnostics, maintenance, subscription_auth_store
from core.config_crypto import unseal_model_config_document
from core.model_config import (
    API_KEY_EXPORT_INCLUDED,
    API_KEY_EXPORT_SKIPPED_SUBSCRIPTION,
    SUBSCRIPTION_EXPORT_NOTICE,
    apply_model_config_import,
    build_model_config_export_payload,
    parse_model_config_import,
)
from core.model_roles import (
    ROLE_CLEANER,
    ROLE_IMAGE,
    ROLE_PDF_REVIEW,
    ROLE_TRANSLATION,
    SOURCE_INDEPENDENT,
    ModelCapabilityError,
    SubscriptionModelFollowNotAllowedError,
    add_role_connection,
    model_config_signature,
    model_role_config_problem,
    resolve_effective_model_config,
    role_supports_subscription,
    settings_for_text_role,
    update_role_connection,
    validate_all_model_roles,
)
from core.raw_error_digest import raw_error_digest
from core.task_logger import sanitize_task_log_message
from settings import (
    AppSettings,
    ModelConnection,
    SETTINGS_SCHEMA_VERSION,
    SubscriptionRiskAck,
    load_settings,
    save_connection_key,
    save_key,
    save_settings,
    update_settings_atomically,
)
from tests.app_data_isolation import IsolatedAppDataTestCase


class _IdleTaskManager:
    def active_task_count(self) -> int:
        return 0

    @contextmanager
    def maintenance_window(self):
        yield 0

    def reset_review_data(self) -> bool:
        return True


class SubscriptionModelSchemaTests(unittest.TestCase):
    def test_model_connection_subscription_defaults_and_clamping(self) -> None:
        conn = ModelConnection(
            connection_mode="subscription",
            sub_provider="  CODEX ",
            model="gpt-6.1-sol",
            sub_account_id="acct_01",
            sub_account_label="alice@example.com (Plus)",
        )
        self.assertEqual(conn.connection_mode, "subscription")
        self.assertEqual(conn.sub_provider, "codex")
        self.assertEqual(conn.provider, "codex")
        self.assertEqual(conn.sub_model, "gpt-6.1-sol")
        self.assertEqual(conn.model, "gpt-6.1-sol")
        self.assertEqual(conn.base_url, "")
        self.assertEqual(conn.source_role, SOURCE_INDEPENDENT)
        self.assertEqual(conn.sub_max_concurrency, 10)
        self.assertEqual(conn.display_label, "OpenAI · ChatGPT · alice@example.com (Plus)")

        self.assertEqual(
            ModelConnection(connection_mode="subscription", sub_max_concurrency=0).sub_max_concurrency,
            1,
        )
        self.assertEqual(
            ModelConnection(connection_mode="subscription", sub_max_concurrency=-5).sub_max_concurrency,
            1,
        )
        self.assertEqual(
            ModelConnection(connection_mode="subscription", sub_max_concurrency=50).sub_max_concurrency,
            50,
        )
        self.assertEqual(
            ModelConnection(connection_mode="subscription", sub_max_concurrency=99).sub_max_concurrency,
            50,
        )
        self.assertEqual(
            ModelConnection.model_validate({"connection_mode": "subscription", "sub_max_concurrency": ""}).sub_max_concurrency,
            10,
        )
        self.assertEqual(
            ModelConnection.model_validate({"connection_mode": "subscription", "sub_max_concurrency": None}).sub_max_concurrency,
            10,
        )
        self.assertEqual(
            ModelConnection.model_validate({"connection_mode": "subscription", "sub_max_concurrency": True}).sub_max_concurrency,
            10,
        )
        self.assertEqual(
            ModelConnection.model_validate({"connection_mode": "subscription", "sub_concurrency": 35}).sub_max_concurrency,
            35,
        )

    def test_subscription_risk_ack_variants(self) -> None:
        empty = SubscriptionRiskAck()
        self.assertFalse(empty.acknowledged)
        self.assertEqual(empty.version, 0)
        self.assertEqual(empty.acknowledged_at, "")

        from_str = SubscriptionRiskAck.model_validate("2026-12-15T10:00:00Z")
        self.assertTrue(from_str.acknowledged)
        self.assertEqual(from_str.version, 1)
        self.assertEqual(from_str.acknowledged_at, "2026-12-15T10:00:00Z")

        from_dict = SubscriptionRiskAck.model_validate(
            {"version": 1, "acknowledged_at": "2026-12-15T10:05:00Z"}
        )
        self.assertTrue(from_dict.acknowledged)
        self.assertEqual(from_dict.version, 1)

        cleared = SubscriptionRiskAck.model_validate({"version": 1, "acknowledged_at": ""})
        self.assertFalse(cleared.acknowledged)
        self.assertEqual(cleared.version, 0)

    def test_switching_between_cloud_and_subscription_preserves_both_memories(self) -> None:
        settings = AppSettings()
        primary_id = settings.engine.connections[0].id
        update_role_connection(
            settings,
            ROLE_TRANSLATION,
            primary_id,
            connection_mode="cloud",
            provider="openai",
            model="gpt-5.4",
            base_url="https://api.openai.com/v1",
        )
        update_role_connection(
            settings,
            ROLE_TRANSLATION,
            primary_id,
            connection_mode="subscription",
            sub_provider="codex",
            model="gpt-6.1-sol",
            sub_account_id="acct_alice",
            sub_account_label="alice@example.com",
            sub_max_concurrency=18,
        )
        # Round-trip through JSON validation like settings persistence does.
        reloaded = AppSettings.model_validate(settings.model_dump(mode="json"))
        primary = reloaded.engine.connections[0]
        self.assertEqual(reloaded.engine.mode, "subscription")
        self.assertEqual(primary.connection_mode, "subscription")
        self.assertEqual(primary.sub_provider, "codex")
        self.assertEqual(primary.sub_model, "gpt-6.1-sol")
        self.assertEqual(primary.sub_account_id, "acct_alice")
        self.assertEqual(primary.sub_account_label, "alice@example.com")
        self.assertEqual(primary.sub_max_concurrency, 18)
        # Legacy cloud memory stays intact for rollback or mode switch back.
        self.assertEqual(reloaded.engine.cloud_provider, "openai")
        self.assertEqual(reloaded.engine.cloud_model, "gpt-5.4")

        update_role_connection(reloaded, ROLE_TRANSLATION, primary_id, connection_mode="cloud")
        self.assertEqual(reloaded.engine.connections[0].provider, "openai")
        self.assertEqual(reloaded.engine.connections[0].model, "gpt-5.4")
        self.assertEqual(reloaded.engine.connections[0].base_url, "https://api.openai.com/v1")


class SubscriptionRoleBoundaryTests(unittest.TestCase):
    def test_subscription_allowed_only_for_translation_and_cleaner_never_image(self) -> None:
        self.assertTrue(role_supports_subscription(ROLE_TRANSLATION))
        self.assertTrue(role_supports_subscription(ROLE_CLEANER))
        self.assertFalse(role_supports_subscription(ROLE_IMAGE))
        self.assertFalse(role_supports_subscription(ROLE_PDF_REVIEW))

        settings = AppSettings()
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "openai"
        settings.image_model_role.cloud_model = "gpt-image-1"
        settings = AppSettings.model_validate(settings.model_dump(mode="json"))

        # Configure translation as subscription; cleaner follows translation.
        trans_id = settings.engine.connections[0].id
        update_role_connection(
            settings,
            ROLE_TRANSLATION,
            trans_id,
            connection_mode="subscription",
            sub_provider="codex",
            model="gpt-6.1-sol",
            sub_account_id="acct_1",
            sub_account_label="alice@example.com",
            sub_max_concurrency=12,
        )
        cleaner_id = settings.cleaner_model_role.connections[0].id
        update_role_connection(
            settings,
            ROLE_CLEANER,
            cleaner_id,
            connection_mode="follow",
            source_role=ROLE_TRANSLATION,
            model="gpt-6.1-mini",
        )

        trans_cfg = resolve_effective_model_config(settings, ROLE_TRANSLATION)
        self.assertEqual(trans_cfg.mode, "subscription")
        self.assertEqual(trans_cfg.provider, "codex")
        self.assertEqual(trans_cfg.sub_provider, "codex")
        self.assertEqual(trans_cfg.sub_account_id, "acct_1")
        self.assertEqual(trans_cfg.sub_account_label, "alice@example.com")
        self.assertEqual(trans_cfg.sub_max_concurrency, 12)
        self.assertEqual(trans_cfg.api_key, "")
        self.assertEqual(trans_cfg.base_url, "")

        cleaner_cfg = resolve_effective_model_config(settings, ROLE_CLEANER)
        self.assertEqual(cleaner_cfg.mode, "subscription")
        self.assertTrue(cleaner_cfg.follows)
        self.assertEqual(cleaner_cfg.model, "gpt-6.1-mini")
        self.assertEqual(cleaner_cfg.sub_account_id, "acct_1")
        self.assertEqual(cleaner_cfg.sub_max_concurrency, 12)

        # Independent subscription on cleaner is also valid.
        sub_cleaner = add_role_connection(
            settings,
            ROLE_CLEANER,
            label="Kimi 订阅",
            connection_mode="subscription",
            sub_provider="kimi",
            model="kimi-k3",
            sub_account_id="acct_kimi",
            sub_max_concurrency=8,
        )
        resolved_cleaner = resolve_effective_model_config(
            settings, ROLE_CLEANER, connection_id=sub_cleaner.id
        )
        self.assertEqual(resolved_cleaner.mode, "subscription")
        self.assertEqual(resolved_cleaner.sub_provider, "kimi")
        self.assertEqual(resolved_cleaner.sub_max_concurrency, 8)

        # Whole-graph validation succeeds with cloud image + subscription text roles.
        validate_all_model_roles(settings, strict_independent=True)

        # PDF review (vision_text) cannot use subscription when capability is checked.
        settings.sync_review_with_cleaner()
        with self.assertRaises((ModelCapabilityError, SubscriptionModelFollowNotAllowedError)):
            resolve_effective_model_config(settings, ROLE_PDF_REVIEW, check_capability=True)

        # Image role must NEVER accept subscription mode.
        bad_image = add_role_connection(
            settings,
            ROLE_IMAGE,
            connection_mode="subscription",
            sub_provider="codex",
            model="gpt-image-1",
        )
        with self.assertRaises(ModelCapabilityError):
            resolve_effective_model_config(settings, ROLE_IMAGE, connection_id=bad_image.id)
        self.assertTrue(model_role_config_problem(settings, ROLE_IMAGE, bad_image.id))
        with self.assertRaises(ModelCapabilityError):
            validate_all_model_roles(settings, strict_independent=True)

    def test_settings_for_text_role_and_signature_for_subscription(self) -> None:
        settings = AppSettings()
        trans_id = settings.engine.connections[0].id
        update_role_connection(
            settings,
            ROLE_TRANSLATION,
            trans_id,
            connection_mode="subscription",
            sub_provider="claude",
            model="claude-sonnet-5.5",
            sub_account_id="acct_a",
            sub_account_label="dev@example.com",
            sub_max_concurrency=15,
        )
        sig_a = model_config_signature(resolve_effective_model_config(settings, ROLE_TRANSLATION))

        copied = settings_for_text_role(settings, ROLE_TRANSLATION)
        self.assertEqual(copied.engine.mode, "subscription")
        self.assertEqual(copied.engine.connections[0].sub_provider, "claude")
        self.assertEqual(copied.engine.connections[0].sub_account_id, "acct_a")
        self.assertEqual(copied.engine.connections[0].sub_max_concurrency, 15)

        # Switching sub_account_id changes the signature so prior availability verdicts expire.
        update_role_connection(
            settings,
            ROLE_TRANSLATION,
            trans_id,
            sub_account_id="acct_b",
        )
        sig_b = model_config_signature(resolve_effective_model_config(settings, ROLE_TRANSLATION))
        self.assertNotEqual(sig_a, sig_b)


class SubscriptionSettingsMigrationTests(IsolatedAppDataTestCase):
    def _settings_backups(self) -> list[Path]:
        folder = self.app_data_dir / "backups" / "settings"
        return sorted(folder.glob("settings_v*_before_upgrade_*.json")) if folder.exists() else []

    def test_v44_settings_upgrade_is_additive_lossless_and_reversible(self) -> None:
        v44_payload = {
            "settings_version": 44,
            "target_lang": "fr",
            "engine": {
                "mode": "cloud",
                "source_role": "independent",
                "cloud_provider": "openai",
                "cloud_model": "gpt-5.4",
                "cloud_base_url": "https://api.openai.com/v1",
                "connections": [
                    {
                        "id": "conn-cloud-1",
                        "label": "OpenAI 主用",
                        "provider": "openai",
                        "model": "gpt-5.4",
                        "cloud_provider": "openai",
                        "cloud_model": "gpt-5.4",
                        "cloud_base_url": "https://api.openai.com/v1",
                        "base_url": "https://api.openai.com/v1",
                        "connection_mode": "cloud",
                        "source_role": "independent",
                    }
                ],
            },
            "cleaner_model_role": {
                "mode": "cloud",
                "source_role": "translation",
                "cloud_model": "gpt-5.4-mini",
            },
            "image_model_role": {
                "mode": "cloud",
                "source_role": "independent",
                "cloud_provider": "openai",
                "cloud_model": "gpt-image-1",
                "cloud_base_url": "https://api.openai.com/v1",
            },
        }
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        settings_module.SETTINGS_PATH.write_text(
            json.dumps(v44_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        status_before = settings_module.get_settings_schema_status()
        self.assertEqual(status_before["state"], "adopted")
        self.assertEqual(status_before["stored_version"], 44)
        self.assertEqual(status_before["current_version"], SETTINGS_SCHEMA_VERSION)
        self.assertEqual(SETTINGS_SCHEMA_VERSION, 45)

        loaded = load_settings()
        self.assertEqual(loaded.target_lang, "fr")
        self.assertEqual(loaded.engine.mode, "cloud")
        self.assertEqual(loaded.engine.connections[0].id, "conn-cloud-1")
        self.assertEqual(loaded.engine.connections[0].sub_max_concurrency, 10)
        self.assertFalse(loaded.subscription_risk_ack.acknowledged)

        save_settings(loaded)
        persisted = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(persisted["settings_version"], 45)
        self.assertEqual(persisted["engine"]["cloud_provider"], "openai")
        self.assertEqual(persisted["engine"]["cloud_model"], "gpt-5.4")
        self.assertEqual(persisted["engine"]["connections"][0]["connection_mode"], "cloud")
        self.assertEqual(persisted["subscription_risk_ack"], {"version": 0, "acknowledged_at": ""})
        self.assertEqual(self._settings_backups(), [])

        # Reversibility check: removing v45 additive keys restores a valid v44 payload.
        rolled_back = json.loads(json.dumps(persisted))
        rolled_back["settings_version"] = 44
        rolled_back.pop("subscription_risk_ack", None)
        for role_key in ("engine", "cleaner_model_role", "image_model_role", "pdf_review_model_role"):
            for conn in rolled_back[role_key]["connections"]:
                for sub_key in (
                    "sub_provider",
                    "sub_model",
                    "sub_account_id",
                    "sub_account_label",
                    "sub_max_concurrency",
                ):
                    conn.pop(sub_key, None)
        revalidated = AppSettings.model_validate(rolled_back)
        self.assertEqual(revalidated.engine.cloud_model, "gpt-5.4")
        self.assertEqual(revalidated.engine.connections[0].id, "conn-cloud-1")

    def test_v44_migration_creates_automatic_backup_before_rewriting_legacy_subscription_data(self) -> None:
        raw_v44 = {
            "settings_version": 44,
            "subscription_risk_ack": "2026-12-15T09:00:00Z",
            "engine": {
                "mode": "subscription",
                "source_role": "independent",
                "cloud_provider": "openai",
                "cloud_model": "gpt-5.4",
                "connections": [
                    {
                        "id": "conn-sub-legacy",
                        "connection_mode": "subscription",
                        "sub_provider": "codex",
                        "model": "gpt-6.1-sol",
                        "sub_concurrency": 120,
                    }
                ],
            },
            "image_model_role": {
                "mode": "subscription",
                "source_role": "independent",
                "cloud_provider": "openai",
                "cloud_model": "gpt-image-1",
                "connections": [
                    {
                        "id": "conn-img-bad",
                        "connection_mode": "subscription",
                        "provider": "codex",
                        "cloud_provider": "openai",
                        "cloud_model": "gpt-image-1",
                    }
                ],
            },
        }
        raw_text = json.dumps(raw_v44, ensure_ascii=False, indent=2)
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        settings_module.SETTINGS_PATH.write_text(raw_text, encoding="utf-8")

        loaded = load_settings()
        # Loading alone never creates backups or modifies disk.
        self.assertEqual(self._settings_backups(), [])
        self.assertTrue(loaded.subscription_risk_ack.acknowledged)
        self.assertEqual(loaded.subscription_risk_ack.acknowledged_at, "2026-12-15T09:00:00Z")
        self.assertEqual(loaded.engine.connections[0].sub_max_concurrency, 50)
        # Disallowed subscription on image_model_role is demoted to cloud cleanly.
        self.assertEqual(loaded.image_model_role.mode, "cloud")
        self.assertEqual(loaded.image_model_role.connections[0].connection_mode, "cloud")

        # First write automatically backs up the exact pre-upgrade file.
        save_settings(loaded)
        backups = self._settings_backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), raw_text)

        # Second write does NOT create duplicate backups.
        save_settings(loaded)
        self.assertEqual(len(self._settings_backups()), 1)

    def test_atomic_background_update_also_backs_up_before_v45_migration(self) -> None:
        raw_v44 = {
            "settings_version": 44,
            "subscription_risk_ack": "2026-12-15T08:00:00Z",
            "engine": {
                "mode": "cloud",
                "cloud_provider": "openai",
                "cloud_model": "gpt-5.4",
            },
        }
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        settings_module.SETTINGS_PATH.write_text(json.dumps(raw_v44), encoding="utf-8")

        changed = update_settings_atomically(lambda s: setattr(s, "target_lang", "de") or True)
        self.assertTrue(changed)
        backups = self._settings_backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text(encoding="utf-8")), raw_v44)


class SubscriptionAuthStoreTests(IsolatedAppDataTestCase):
    def test_layout_permissions_and_clearing_on_posix(self) -> None:
        auth_dir = subscription_auth_store.ensure_subscription_auth_dir()
        self.assertEqual(auth_dir, self.app_data_dir / "subscription-auth")
        self.assertTrue(auth_dir.is_dir())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(auth_dir.stat().st_mode), 0o700)

        cred_file = subscription_auth_store.write_subscription_auth_file(
            "acct_codex_1.json",
            json.dumps({"access_token": "tok-secret", "refresh_token": "ref-secret"}),
        )
        self.assertTrue(cred_file.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(cred_file.stat().st_mode), 0o600)
            # Loosen permissions and verify tighten restores 0700 / 0600.
            auth_dir.chmod(0o755)
            cred_file.chmod(0o644)
            count = subscription_auth_store.tighten_subscription_auth_permissions()
            self.assertGreaterEqual(count, 2)
            self.assertEqual(stat.S_IMODE(auth_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(cred_file.stat().st_mode), 0o600)

        self.assertEqual(subscription_auth_store.count_subscription_auth_files(), 1)
        with self.assertRaises(ValueError):
            subscription_auth_store.write_subscription_auth_file("../escape.json", "{}")
        with self.assertRaises(ValueError):
            subscription_auth_store.write_subscription_auth_file("sub/file.json", "{}")

        removed = subscription_auth_store.clear_subscription_auth_dir()
        self.assertEqual(removed, 1)
        self.assertFalse(auth_dir.exists())

    def test_windows_icacls_helper_invoked_for_dir_and_file(self) -> None:
        auth_dir = self.app_data_dir / "subscription-auth"
        auth_dir.mkdir(parents=True, exist_ok=True)
        cred_file = auth_dir / "acct_1.json"
        cred_file.write_text('{"refresh_token": "secret"}', encoding="utf-8")

        completed = subprocess.CompletedProcess(args=["icacls"], returncode=0, stdout=b"", stderr=b"")
        with (
            patch.object(subscription_auth_store.os, "name", "nt"),
            patch.object(settings_module.os, "name", "nt"),
            patch.dict(os.environ, {"USERNAME": "maple", "USERDOMAIN": "WORKSTATION"}, clear=False),
            patch.object(subprocess, "run", return_value=completed) as run_mock,
        ):
            tightened = subscription_auth_store.tighten_subscription_auth_permissions(auth_dir)

        self.assertEqual(tightened, 2)
        self.assertEqual(run_mock.call_count, 2)
        dir_cmd = run_mock.call_args_list[0].args[0]
        self.assertEqual(dir_cmd[0], "icacls")
        self.assertEqual(dir_cmd[1], str(auth_dir))
        self.assertIn("WORKSTATION\\maple:(OI)(CI)F", dir_cmd)
        file_cmd = run_mock.call_args_list[1].args[0]
        self.assertEqual(file_cmd[0], "icacls")
        self.assertEqual(file_cmd[1], str(cred_file))
        self.assertIn("WORKSTATION\\maple:F", file_cmd)

    def test_clear_never_follows_symlink_outside_auth_dir(self) -> None:
        if os.name == "nt":
            self.skipTest("symlink test targets POSIX")
        outside = self.app_data_dir / "precious.txt"
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        outside.write_text("keep-me", encoding="utf-8")
        auth_dir = subscription_auth_store.ensure_subscription_auth_dir()
        link = auth_dir / "link.json"
        link.symlink_to(outside)

        removed = subscription_auth_store.clear_subscription_auth_dir()
        self.assertEqual(removed, 0)
        self.assertTrue(outside.exists())
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep-me")


class SubscriptionSecurityBoundaryApiTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._extra_patchers = [
            patch.multiple(
                maintenance,
                APP_DATA_DIR=self.app_data_dir,
                SETTINGS_PATH=self.app_data_dir / "settings.json",
                KEYS_PATH=self.app_data_dir / "keys.json",
                LOG_PATH=self.app_data_dir / "app.log",
                API_HEALTH_STATE_PATH=self.app_data_dir / "api_health_state.json",
            ),
            patch.object(config_module, "APP_DATA_DIR", self.app_data_dir),
        ]
        for patcher in self._extra_patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _seed_mixed_settings(self) -> tuple[AppSettings, str, str]:
        settings = AppSettings()
        settings.subscription_risk_ack = SubscriptionRiskAck(
            version=1,
            acknowledged_at="2026-12-15T10:15:00Z",
        )
        # Primary: cloud OpenAI with a real API key.
        cloud_id = settings.engine.connections[0].id
        update_role_connection(
            settings,
            ROLE_TRANSLATION,
            cloud_id,
            label="OpenAI 按量",
            connection_mode="cloud",
            provider="openai",
            model="gpt-5.4",
            base_url="https://api.openai.com/v1",
        )
        # Secondary: ChatGPT subscription connection.
        sub_conn = add_role_connection(
            settings,
            ROLE_TRANSLATION,
            label="ChatGPT Plus 个人号",
            connection_mode="subscription",
            sub_provider="codex",
            model="gpt-6.1-sol",
            sub_account_id="acct_alice_secret_id",
            sub_account_label="alice@private.example (Plus)",
            sub_max_concurrency=14,
        )
        settings.image_model_role.source_role = SOURCE_INDEPENDENT
        settings.image_model_role.cloud_provider = "openai"
        settings.image_model_role.cloud_model = "gpt-image-1"
        save_settings(settings)
        save_connection_key(cloud_id, "sk-real-cloud-api-key-123456")
        save_key("openai", "sk-real-cloud-api-key-123456", "https://api.openai.com/v1")
        # Also write an OAuth credential file into subscription-auth/.
        subscription_auth_store.write_subscription_auth_file(
            "codex-alice.json",
            json.dumps(
                {
                    "access_token": "eyJhbGciOiJSUzI1NiJ9.oauth-access-payload.sig999999",
                    "refresh_token": "rt_super_secret_oauth_refresh_token_xyz",
                    "email": "alice@private.example",
                }
            ),
        )
        return load_settings(), cloud_id, sub_conn.id

    def test_config_export_keeps_api_keys_but_never_exports_oauth_tokens_or_risk_ack(self) -> None:
        self._seed_mixed_settings()
        client = TestClient(create_app(task_manager=_IdleTaskManager()))

        # Export with API keys enabled.
        resp = client.get(
            "/api/model-config/export",
            params={"include_api_key": "true", "confirm_sensitive": "true"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        raw_serialized = json.dumps(body, ensure_ascii=False)

        # Must never leak OAuth tokens, subscription-auth filenames, account PII, or risk ack.
        for forbidden in (
            "rt_super_secret_oauth_refresh_token_xyz",
            "oauth-access-payload",
            "codex-alice.json",
            "subscription-auth",
            "acct_alice_secret_id",
            "alice@private.example",
            "subscription_risk_ack",
            "2026-12-15T10:15:00Z",
        ):
            self.assertNotIn(forbidden, raw_serialized)

        # Unseal and verify cloud API key IS preserved as today, while subscription row has no api_key.
        unsealed = unseal_model_config_document(body["document"])
        self.assertTrue(unsealed.ok)
        trans_conns = unsealed.document["model_profiles"]["translation"]["connections"]
        self.assertEqual(trans_conns[0]["connection_mode"], "cloud")
        self.assertEqual(trans_conns[0]["api_key"], "sk-real-cloud-api-key-123456")
        self.assertEqual(trans_conns[1]["connection_mode"], "subscription")
        self.assertEqual(trans_conns[1]["sub_provider"], "codex")
        self.assertEqual(trans_conns[1]["sub_max_concurrency"], 14)
        self.assertNotIn("api_key", trans_conns[1])
        self.assertNotIn("sub_account_id", trans_conns[1])
        self.assertNotIn("sub_account_label", trans_conns[1])

        report = body["api_key_report"]
        self.assertGreaterEqual(report["exported_count"], 1)
        self.assertEqual(report["subscription_skipped_count"], 1)
        self.assertEqual(report["subscription_notice"], SUBSCRIPTION_EXPORT_NOTICE)
        statuses = {row["status"] for row in report["connections"]}
        self.assertIn(API_KEY_EXPORT_INCLUDED, statuses)
        self.assertIn(API_KEY_EXPORT_SKIPPED_SUBSCRIPTION, statuses)

    def test_config_import_ignores_injected_oauth_fields_and_rejects_image_subscription(self) -> None:
        settings, _, _ = self._seed_mixed_settings()
        exported = build_model_config_export_payload(settings, include_api_key=False)
        # Tamper with the exported bundle: inject risk ack + fake OAuth fields.
        exported["subscription_risk_ack"] = {"version": 1, "acknowledged_at": "2099-01-01T00:00:00Z"}
        exported["model_profiles"]["translation"]["connections"][1]["sub_account_id"] = "injected_acct"
        exported["model_profiles"]["translation"]["connections"][1]["sub_account_label"] = "evil@x.test"
        exported["model_profiles"]["translation"]["connections"][1]["api_key"] = "sk-should-not-import"

        # Import onto a fresh machine (unacknowledged risk notice, no local subscription binding).
        fresh = AppSettings()
        saved_keys: list[tuple] = []
        imported = parse_model_config_import(exported)
        updated = apply_model_config_import(
            fresh,
            imported,
            save_api_key=lambda *a, **kw: saved_keys.append((a, kw)),
        )
        self.assertFalse(updated.subscription_risk_ack.acknowledged)
        # 订阅连接不需要密钥，排在没带密钥的云端连接前面。
        sub_row = updated.engine.connections[0]
        self.assertEqual(sub_row.connection_mode, "subscription")
        self.assertEqual(sub_row.sub_account_id, "")
        self.assertEqual(sub_row.sub_account_label, "")
        self.assertEqual(saved_keys, [])

        # Trying to import a subscription connection on image role must fail with 422.
        client = TestClient(create_app(task_manager=_IdleTaskManager()))
        bad_bundle = json.loads(json.dumps(exported))
        bad_bundle["model_profiles"]["pdf_translation"]["mode"] = "subscription"
        bad_bundle["model_profiles"]["pdf_translation"]["connections"] = [
            {
                "connection_mode": "subscription",
                "provider": "codex",
                "sub_provider": "codex",
                "model": "gpt-image-1",
            }
        ]
        resp = client.post("/api/model-config/import", json=bad_bundle)
        self.assertEqual(resp.status_code, 422)

    def test_maintenance_clear_keys_and_reset_clear_subscription_auth_dir(self) -> None:
        self._seed_mixed_settings()
        client = TestClient(create_app(task_manager=_IdleTaskManager()))

        overview_before = client.get("/api/maintenance/overview").json()
        keys_cat = next(cat for cat in overview_before["categories"] if cat["id"] == "keys")
        self.assertEqual(keys_cat["subscription_auth_count"], 1)
        self.assertGreater(keys_cat["key_count"], 0)

        # Clearing keys must remove BOTH keys.json AND subscription-auth/.
        clear_resp = client.post(
            "/api/maintenance/clear",
            json={"category": "keys", "confirmation": True},
        )
        self.assertEqual(clear_resp.status_code, 200, clear_resp.text)
        self.assertFalse((self.app_data_dir / "keys.json").exists())
        self.assertFalse((self.app_data_dir / "subscription-auth").exists())
        self.assertGreaterEqual(clear_resp.json()["removed_count"], 2)

        # Recreate subscription-auth/ and verify full reset removes it as well.
        subscription_auth_store.write_subscription_auth_file("kimi.json", '{"refresh_token": "abc"}')
        self.assertTrue((self.app_data_dir / "subscription-auth" / "kimi.json").exists())
        reset_resp = client.post(
            "/api/maintenance/reset-full",
            json={"confirmation": True, "phrase": "RESET"},
        )
        self.assertEqual(reset_resp.status_code, 200, reset_resp.text)
        self.assertFalse((self.app_data_dir / "subscription-auth").exists())

    def test_diagnostics_and_log_redaction_cover_subscription_secrets(self) -> None:
        settings, _, _ = self._seed_mixed_settings()
        # Make subscription primary so _connection_summary exercises subscription mode.
        settings.engine.connections = list(reversed(settings.engine.connections))
        settings.engine.mode = "subscription"

        jwt_token = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.signature1234567890"
        sample = {
            "access_token": "at_secret_123",
            "refresh_token": "rt_secret_456",
            "X-Management-Key": "mgmt_secret_789",
            "sub_account_label": "alice@private.example",
            "sub_account_id": "acct_alice_secret_id",
            "message": (
                f'failed reading /Users/maple/Library/Application Support/Translator/subscription-auth/codex.json '
                f'with "refresh_token": "rt_json_secret" and X-Management-Key: mgmt_hdr_999 '
                f'and jwt={jwt_token}'
            ),
            "win_msg": r"error in C:\Users\maple\AppData\Local\Translator\subscription-auth\claude.json?refresh_token=rt_url_1",
        }
        redacted = diagnostics._redact(sample)
        dumped = json.dumps(redacted, ensure_ascii=False)
        for secret in (
            "at_secret_123",
            "rt_secret_456",
            "mgmt_secret_789",
            "alice@private.example",
            "acct_alice_secret_id",
            "codex.json",
            "rt_json_secret",
            "mgmt_hdr_999",
            jwt_token,
            "claude.json",
            "rt_url_1",
        ):
            self.assertNotIn(secret, dumped)

        # Full diagnostic archive & zip must not leak account label/id or tokens.
        record_dir = diagnostics.archive_task_diagnostics(
            surface="excel",
            phase="translation",
            task_id="sub-task-1",
            settings=settings,
            selected_files=[],
            logs=[{"level": "ERROR", "message": f"X-Management-Key: mgmt_log_secret {jwt_token}"}],
            error_message="refresh_token=rt_err_secret at /tmp/subscription-auth/codex.json",
            status="failed",
        )
        zip_bytes, _ = diagnostics.build_diagnostic_zip_bytes(record_dir)
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            runtime = json.loads(zf.read(f"{record_dir.name}/environment/runtime.json"))
            all_text = "\n".join(zf.read(name).decode("utf-8", errors="ignore") for name in zf.namelist())
        trans_summary = next(item for item in runtime["connection_summary"] if item["role"] == "translation")
        self.assertEqual(trans_summary, {"role": "translation", "mode": "subscription", "provider": "codex"})
        for forbidden in ("alice@private.example", "acct_alice_secret_id", "mgmt_log_secret", "rt_err_secret"):
            self.assertNotIn(forbidden, all_text)

        # Task log sanitizer & raw_error_digest also scrub OAuth secrets.
        sanitized_log = sanitize_task_log_message(
            f"error X-Management-Key: mgmt_xyz refresh_token=rt_abc "
            f"/Users/maple/subscription-auth/codex.json {jwt_token}"
        )
        for secret in ("mgmt_xyz", "rt_abc", "codex.json", jwt_token):
            self.assertNotIn(secret, sanitized_log)

        fake_exc = SimpleNamespace(
            response=SimpleNamespace(
                status_code=401,
                text="invalid_grant?refresh_token=rt_query_secret&x-management-key=mgmt_query",
            )
        )
        exc = RuntimeError("auth failed")
        exc.response = fake_exc.response  # type: ignore[attr-defined]
        digest = raw_error_digest(exc)
        self.assertNotIn("rt_query_secret", digest)
        self.assertNotIn("mgmt_query", digest)


if __name__ == "__main__":
    unittest.main()
