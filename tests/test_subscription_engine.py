"""Unit tests for engines/subscription_engine.py, OpenAIEngine.rebind, and A6 public exports."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import patch

import pytest

import settings as settings_mod
from core import subscription_accounts
from core.engine_dispatcher import build_engine
from core.model_roles import ROLE_TRANSLATION
from core.subscription_accounts import SubscriptionRoute
from engines.openai_engine import OpenAIEngine
from engines.subscription_engine import (
    SubscriptionOpenAIEngine,
    build_subscription_engine,
)
from settings import AppSettings, ModelConnection

ROOT = Path(__file__).resolve().parents[1]


def _sample_route(
    *,
    api_key: str = "proxy-key-1",
    base_url: str = "http://127.0.0.1:43100/v1/",
    model: str = "gpt-5.2",
) -> SubscriptionRoute:
    return SubscriptionRoute(
        base_url=base_url,
        api_key=api_key,
        routed_model=f"acct_demo/{model}",
        raw_model=model,
        prefix="acct_demo",
        account_id="acct_demo",
        auth_id="auth_demo",
        credential_name="codex-demo.json",
        provider="codex",
    )


def test_openai_engine_rebind_updates_credentials_and_strips_trailing_slash() -> None:
    engine = OpenAIEngine(
        api_key="key-old",
        model="model-old",
        base_url="http://127.0.0.1:8000/v1",
    )
    engine.rebind("key-new", "http://127.0.0.1:9000/v1///", "model-new")
    assert engine._api_key == "key-new"
    assert engine._base_url == "http://127.0.0.1:9000/v1"
    assert engine._model == "model-new"
    assert engine.engine_name == "openai/model-new"


def test_subscription_engine_apply_route_delegates_to_rebind() -> None:
    engine = SubscriptionOpenAIEngine(route=_sample_route())
    new_route = _sample_route(
        api_key="proxy-key-2",
        base_url="http://127.0.0.1:43200/v1/",
        model="gpt-5.3",
    )
    with patch.object(OpenAIEngine, "rebind", wraps=engine.rebind) as spy_rebind:
        engine._apply_route(new_route)
    spy_rebind.assert_called_once_with(
        new_route.api_key,
        new_route.base_url,
        new_route.routed_model,
    )
    assert engine.subscription_route is new_route
    assert engine._api_key == "proxy-key-2"
    assert engine._base_url == "http://127.0.0.1:43200/v1"
    assert engine._model == "acct_demo/gpt-5.3"


def test_build_engine_returns_subscription_openai_engine_from_engines_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRANSLATOR_ENABLE_SUBSCRIPTION", "1")
    app_settings = AppSettings()
    app_settings.engine.mode = "subscription"
    app_settings.engine.connections = [
        ModelConnection(
            id="conn-sub-1",
            connection_mode="subscription",
            sub_provider="codex",
            sub_account_id="acct_demo",
            sub_model="gpt-5.2",
        )
    ]
    app_settings._runtime_model_role = ROLE_TRANSLATION  # type: ignore[attr-defined]
    route = _sample_route()
    with patch.object(subscription_accounts, "resolve_subscription_route", return_value=route):
        eng_from_dispatcher = build_engine(app_settings)
        eng_direct = build_subscription_engine(app_settings)
    assert isinstance(eng_from_dispatcher, SubscriptionOpenAIEngine)
    assert isinstance(eng_direct, SubscriptionOpenAIEngine)
    assert type(eng_from_dispatcher).__module__ == "engines.subscription_engine"
    assert eng_from_dispatcher.engine_name == "subscription/codex/gpt-5.2"
    assert eng_direct.engine_name == eng_from_dispatcher.engine_name


def test_subscription_engine_does_not_assign_parent_private_fields() -> None:
    source = (ROOT / "engines" / "subscription_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"_api_key", "_base_url", "_model"}
    writes: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                and target.attr in forbidden
            ):
                writes.append((node.lineno, target.attr))
    assert not writes, f"SubscriptionOpenAIEngine 应通过 OpenAIEngine.rebind() 更新字段，发现直接写私有字段：{writes}"


def test_a6_public_names_and_legacy_aliases() -> None:
    assert settings_mod.clamp_int is settings_mod._clamp_int
    assert (
        settings_mod.SUBSCRIPTION_PROVIDER_DISPLAY_NAMES
        is settings_mod._SUBSCRIPTION_PROVIDER_DISPLAY_NAMES
    )
    assert settings_mod.clamp_int("99", minimum=1, maximum=50, fallback=10) == 50
    assert settings_mod.clamp_int("bad", minimum=1, maximum=50, fallback=10) == 10

    for rel in ("core/model_roles.py", "core/model_config.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported_private: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "settings":
                for alias in node.names:
                    if alias.name in {"_clamp_int", "_SUBSCRIPTION_PROVIDER_DISPLAY_NAMES"}:
                        imported_private.append(alias.name)
        assert not imported_private, f"{rel} 仍引用了旧私有名：{imported_private}"
