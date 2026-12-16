"""订阅账号登录开关（#661）默认关：不下载组件、不起代理进程，接口返回「订阅登录未开启」。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from api.routes import subscription_component as route_mod
from core import internal_switches
from core import subscription_component as comp
from core import subscription_proxy

_ENV_NAMES = ("TRANSLATOR_ENABLE_SUBSCRIPTION", internal_switches.env_name(internal_switches.SUBSCRIPTION_ACCOUNTS_ENABLED))


@pytest.fixture(autouse=True)
def _switch_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "app-data"))
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def test_switch_defaults_off_and_both_env_names_turn_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    assert internal_switches.subscription_accounts_enabled() is False
    for name in _ENV_NAMES:
        monkeypatch.setenv(name, "1")
        assert internal_switches.subscription_accounts_enabled() is True
        monkeypatch.delenv(name)
    monkeypatch.setenv(_ENV_NAMES[1], "1")
    monkeypatch.setenv(_ENV_NAMES[0], "0")
    assert internal_switches.subscription_accounts_enabled() is True


def test_proxy_does_not_start_when_switch_off(tmp_path: Path) -> None:
    def _binary() -> Path:
        raise AssertionError("开关关着时不应查找或启动代理二进制")

    host = subscription_proxy.SubscriptionProxyHost(
        binary_resolver=_binary,
        auth_dir_resolver=lambda: tmp_path / "auth",
        runtime_root_resolver=lambda: tmp_path / "runtime",
        proxy_url_resolver=lambda: "",
    )
    with pytest.raises(subscription_proxy.SubscriptionDisabledError, match="订阅登录未开启"):
        host.ensure_started()
    assert host.is_running() is False
    assert not (tmp_path / "runtime").exists()


def test_install_route_refuses_and_downloads_nothing_when_switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_install(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("开关关着时不应下载组件")

    monkeypatch.setattr(comp, "install", _no_install)
    with TestClient(create_app()) as client:
        status = client.get("/api/plugins/subscription-proxy").json()
        assert status["enabled"] is False
        assert status["proxy"]["running"] is False
        res = client.post("/api/plugins/subscription-proxy/install")
        assert res.status_code == 403
        assert "订阅登录未开启" in res.json()["detail"]
        assert client.get("/api/plugins/subscription-proxy/install-progress").json().get("running") is not True
    with pytest.raises(subscription_proxy.SubscriptionDisabledError):
        route_mod.start_install()
