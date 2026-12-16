"""Tests for the single subscription-switch gate and neutral connection mode policy."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import internal_switches, mode_policy, subscription_gate
from core.local_endpoint import config_runs_locally
from core.model_roles import ROLE_CLEANER, ROLE_IMAGE, ROLE_PDF_REVIEW, ROLE_TRANSLATION
from settings import AppSettings, ModelConnection

ROOT = Path(__file__).resolve().parents[1]
_ENV_NAMES = (
    "TRANSLATOR_ENABLE_SUBSCRIPTION",
    internal_switches.env_name(internal_switches.SUBSCRIPTION_ACCOUNTS_ENABLED),
)


@pytest.fixture(autouse=True)
def _clean_switch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "app-data"))
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _calls_subscription_accounts_enabled(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "subscription_accounts_enabled":
                lines.append(node.lineno)
            elif isinstance(func, ast.Attribute) and func.attr == "subscription_accounts_enabled":
                lines.append(node.lineno)
    return lines


def test_subscription_switch_is_evaluated_only_in_subscription_gate() -> None:
    """A2: internal_switches.subscription_accounts_enabled() is only called in subscription_gate."""
    offenders: list[str] = []
    for folder in ("core", "api", "cli", "engines", "adapters", "translator_adapter"):
        base = ROOT / folder
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel in {"core/internal_switches.py", "core/subscription_gate.py"}:
                continue
            lines = _calls_subscription_accounts_enabled(path)
            if lines:
                offenders.append(f"{rel}:{lines}")
    assert not offenders, (
        "subscription_accounts_enabled() 只能由 core/subscription_gate.py 一处判断，"
        f"发现越界调用：{offenders}"
    )


def test_generic_rate_identity_and_endpoint_modules_have_no_subscription_literal() -> None:
    """Generic scheduling/rate/endpoint modules stay free of 'subscription' mode branches."""
    for rel in (
        "core/mode_policy.py",
        "core/local_endpoint.py",
        "core/model_api_identity.py",
        "core/surface_rate.py",
    ):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        hits = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.strip().lower() == "subscription"
        ]
        assert not hits, f"{rel} 不应直接写死 'subscription' 分支（命中行：{hits}）"


def test_resolve_subscription_target_switch_role_and_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = ModelConnection(
        id="conn-sub-1",
        connection_mode="subscription",
        provider="Codex",
        model="gpt-5-fallback",
        sub_provider="",
        sub_account_id="acct-42",
        sub_model="",
    )
    # Bypass ModelConnection validator's default sub_provider backfill to test empty sub_provider.
    conn.sub_provider = ""
    conn.sub_model = ""
    settings = AppSettings()
    settings.engine.mode = "subscription"
    settings.engine.connections = [conn]
    setattr(settings, "_runtime_model_role", ROLE_TRANSLATION)

    # Switch off: refuses immediately regardless of role or fields.
    off = subscription_gate.resolve_subscription_target(settings=settings)
    assert (off.ok, off.status, off.message) == (
        False,
        "subscription_disabled",
        subscription_gate.SUBSCRIPTION_DISABLED_MESSAGE,
    )

    monkeypatch.setenv("TRANSLATOR_ENABLE_SUBSCRIPTION", "1")

    # With provider & model fallback (engine_dispatcher / connectivity_check shape).
    on_fb = subscription_gate.resolve_subscription_target(
        settings=settings,
        check_role=True,
        fallback_provider=True,
        fallback_model=True,
    )
    assert on_fb.ok is True
    assert on_fb.role == ROLE_TRANSLATION
    assert on_fb.provider == "codex"
    assert on_fb.account_id == "acct-42"
    assert on_fb.model == "gpt-5-fallback"
    assert on_fb.connection_id == "conn-sub-1"

    # Without provider fallback (api_config_check shape).
    on_no_provider_fb = subscription_gate.resolve_subscription_target(
        settings=settings,
        check_role=True,
        fallback_provider=False,
        require_account=True,
        require_model=True,
    )
    assert on_no_provider_fb.ok is True
    assert on_no_provider_fb.provider == ""
    assert on_no_provider_fb.model == "gpt-5-fallback"

    # Unsupported role rejected when check_role=True, allowed when check_role=False.
    setattr(settings, "_runtime_model_role", ROLE_IMAGE)
    rejected = subscription_gate.resolve_subscription_target(settings=settings, check_role=True)
    assert rejected.ok is False
    assert rejected.status == "unsupported_role"
    assert "图像翻译模型" in rejected.message

    bypassed = subscription_gate.resolve_subscription_target(settings=settings, check_role=False)
    assert bypassed.ok is True

    # Cleaner allowed, pdf_review rejected.
    assert subscription_gate.subscription_role_available(ROLE_CLEANER) is True
    assert subscription_gate.subscription_role_available(ROLE_PDF_REVIEW) is False


def test_mode_policy_registration_drives_local_endpoint() -> None:
    custom = SimpleNamespace(mode="custom_relay_test", base_url="http://127.0.0.1:9999/v1")
    assert config_runs_locally(custom) is True
    mode_policy.register_mode_policy(
        mode_policy.ModePolicy(mode="custom_relay_test", never_local=True)
    )
    try:
        assert config_runs_locally(custom) is False
    finally:
        mode_policy.register_mode_policy(
            mode_policy.ModePolicy(mode="custom_relay_test", never_local=False)
        )
