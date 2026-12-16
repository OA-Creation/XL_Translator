"""订阅登录开关关着时（默认），#698 的 OAuth 路由、引擎分派与连接检查不走订阅代理，API Key 连接行为不变。"""

from __future__ import annotations

import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.app import create_app
from core import internal_switches, subscription_accounts
from core.api_config_check import check_translation_api_config
from core.connectivity_check import check_connectivity
from core.engine_dispatcher import build_engine, build_role_engine
from core.model_roles import ROLE_TRANSLATION, ModelCapabilityError, add_role_connection, settings_for_text_role
from settings import load_settings, save_connection_key, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

_ENV_NAMES = ("TRANSLATOR_ENABLE_SUBSCRIPTION", internal_switches.env_name(internal_switches.SUBSCRIPTION_ACCOUNTS_ENABLED))
_DISABLED = internal_switches.SUBSCRIPTION_DISABLED_MESSAGE


def _no_route(**_kwargs: object) -> None:
    raise AssertionError("开关关着时不应解析订阅路由或启动代理")


class SubscriptionSwitchOffTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        for name in _ENV_NAMES:
            os.environ.pop(name, None)
        route_patch = patch.object(subscription_accounts, "resolve_subscription_route", _no_route)
        route_patch.start()
        self.addCleanup(route_patch.stop)

    def _subscription_settings(self):
        settings = load_settings()
        conn = add_role_connection(
            settings,
            ROLE_TRANSLATION,
            label="Sub",
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id="acct-1",
            model="gpt-6.1-sol",
        )
        save_settings(settings)
        return settings_for_text_role(load_settings(), ROLE_TRANSLATION, connection_id=conn.id)

    def test_routes_are_not_registered_and_saving_subscription_is_refused(self) -> None:
        with TestClient(create_app()) as client:
            self.assertEqual(client.get("/api/subscriptions/providers").status_code, 404)
            self.assertEqual(client.post("/api/subscriptions/risk-ack").status_code, 404)
            self.assertEqual(client.get("/api/models/provider-defaults").json()["subscription_providers"], [])
            roles = client.get("/api/models/roles").json()
            self.assertFalse(any(r["supports_subscription"] for r in roles["roles"].values()))
            res = client.post(
                f"/api/models/roles/{ROLE_TRANSLATION}/connections",
                json={"connection_mode": "subscription", "sub_provider": "codex", "model": "m"},
            )
            self.assertEqual(res.status_code, 403)
            self.assertIn("订阅登录未开启", res.json()["detail"])
            res = client.put(f"/api/models/roles/{ROLE_TRANSLATION}", json={"mode": "subscription"})
            self.assertEqual(res.status_code, 403)
        self.assertFalse(any(c.connection_mode == "subscription" for c in load_settings().engine.connections))

    def test_engine_and_checks_report_disabled_without_touching_the_proxy(self) -> None:
        settings = self._subscription_settings()
        with self.assertRaisesRegex(ModelCapabilityError, _DISABLED):
            build_engine(settings)
        result = check_translation_api_config(settings)
        self.assertEqual((result.ok, result.status, result.message), (False, "subscription_disabled", _DISABLED))
        probe = check_connectivity(settings)
        self.assertEqual((probe.ok, probe.status, probe.message), (False, "subscription_disabled", _DISABLED))

    def test_api_key_cloud_connection_is_the_same_with_switch_off_or_on(self) -> None:
        settings = load_settings()
        settings.engine.mode = "cloud"
        settings.engine.cloud_provider = "custom_openai"
        settings.engine.cloud_model = "gpt-cloud-det"
        settings.engine.cloud_base_url = "http://127.0.0.1:9/v1"
        save_settings(settings)
        save_connection_key(settings.engine.connections[0].id, "sk-test-key")

        def snapshot() -> tuple:
            engine = build_role_engine(load_settings(), ROLE_TRANSLATION)
            with TestClient(create_app()) as client:
                roles = client.get("/api/models/roles").json()
            for role in roles["roles"].values():
                role.pop("supports_subscription")  # 跟开关走，只是面板是否列出订阅选项
            return (type(engine).__name__, engine.engine_name, check_translation_api_config(load_settings()), roles)

        off = snapshot()
        os.environ["TRANSLATOR_ENABLE_SUBSCRIPTION"] = "1"
        on = snapshot()
        self.assertEqual(off, on)
        self.assertTrue(off[2].ok)
