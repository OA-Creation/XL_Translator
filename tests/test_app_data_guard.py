"""Tests for the guard that prevents tests from touching the real Translator data folder.

Every test here uses a temporary ``fake_home`` directory and never opens, lists,
reads, or modifies the real ``~/Library/Application Support/Translator`` folder.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import config as app_config
from tests.app_data_isolation import (
    APP_DATA_DIR_ENV,
    CONFIG_APP_DATA_ATTRS,
    SETTINGS_APP_DATA_ATTRS,
    IsolatedAppDataTestCase,
    assert_not_using_real_app_data,
    ensure_isolated_app_data_env,
    is_inside_real_app_data_dir,
    real_app_data_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_fake_home(tmp_path: Path) -> tuple[Path, Path]:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    return fake_home, fake_home / "Library" / "Application Support" / "Translator"


def _make_safe_module(root: Path, attrs: tuple[str, ...]) -> SimpleNamespace:
    return SimpleNamespace(**{attr: root / f"{attr.lower()}" for attr in attrs})


def test_is_inside_real_app_data_dir_detects_exact_subpath_traversal_and_tilde(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert real_app_data_dir() == fake_real
    assert is_inside_real_app_data_dir(fake_real)
    assert is_inside_real_app_data_dir(fake_real / "settings.json")
    assert is_inside_real_app_data_dir(fake_real / "backups" / "old.json")
    assert is_inside_real_app_data_dir(
        fake_home / "Library" / "Application Support" / "Other" / ".." / "Translator" / "tm.db"
    )
    assert is_inside_real_app_data_dir("~/Library/Application Support/Translator")
    assert is_inside_real_app_data_dir("~/Library/Application Support/Translator/settings.json")

    assert not is_inside_real_app_data_dir(fake_home / "Library" / "Application Support" / "Translator2")
    assert not is_inside_real_app_data_dir(fake_home / "Library" / "Application Support" / "Translator-test")
    assert not is_inside_real_app_data_dir(tmp_path / "isolated-app-data")
    assert not is_inside_real_app_data_dir("")
    assert not is_inside_real_app_data_dir("   ")


def test_is_inside_real_app_data_dir_follows_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    fake_real.mkdir(parents=True)
    alias = tmp_path / "sneaky-link"
    try:
        alias.symlink_to(fake_real, target_is_directory=True)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Windows runner cannot create directory symlinks without privilege: {exc}")
        raise

    assert is_inside_real_app_data_dir(alias)
    assert is_inside_real_app_data_dir(alias / "settings.json")


def test_is_inside_real_app_data_dir_case_insensitive_on_macos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home, _fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(sys, "platform", "darwin")

    lowered = fake_home / "library" / "application support" / "translator" / "settings.json"
    assert is_inside_real_app_data_dir(lowered)


def test_ensure_isolated_app_data_env_replaces_unset_blank_and_real_paths(tmp_path: Path) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    created: list[str] = []

    def factory() -> str:
        path = str(tmp_path / f"fresh-{len(created)}")
        created.append(path)
        return path

    # Unset
    env: dict[str, str] = {}
    chosen = ensure_isolated_app_data_env(env, home=fake_home, temp_dir_factory=factory)
    assert chosen == env[APP_DATA_DIR_ENV] == created[-1]
    assert not is_inside_real_app_data_dir(chosen, home=fake_home)

    # Blank / whitespace
    for blank in ("", "   "):
        env = {APP_DATA_DIR_ENV: blank}
        chosen = ensure_isolated_app_data_env(env, home=fake_home, temp_dir_factory=factory)
        assert chosen == env[APP_DATA_DIR_ENV] == created[-1]

    # Exact real folder or nested subpath inside real folder
    for bad in (str(fake_real), str(fake_real / "nested"), "~/Library/Application Support/Translator"):
        env = {APP_DATA_DIR_ENV: bad}
        chosen = ensure_isolated_app_data_env(env, home=fake_home, temp_dir_factory=factory)
        assert chosen == env[APP_DATA_DIR_ENV] == created[-1]
        assert not is_inside_real_app_data_dir(chosen, home=fake_home)

    # Already isolated safe path is kept untouched
    before_count = len(created)
    safe = str(tmp_path / "already-isolated")
    env = {APP_DATA_DIR_ENV: safe}
    chosen = ensure_isolated_app_data_env(env, home=fake_home, temp_dir_factory=factory)
    assert chosen == safe
    assert env[APP_DATA_DIR_ENV] == safe
    assert len(created) == before_count


@pytest.mark.parametrize("attr", CONFIG_APP_DATA_ATTRS)
def test_assert_not_using_real_app_data_catches_every_config_constant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attr: str,
) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    safe_root = tmp_path / "safe"
    fake_cfg = _make_safe_module(safe_root, CONFIG_APP_DATA_ATTRS)
    fake_stg = _make_safe_module(safe_root, SETTINGS_APP_DATA_ATTRS)
    setattr(fake_cfg, attr, fake_real if attr == "APP_DATA_DIR" else fake_real / "target")

    with pytest.raises(AssertionError, match=rf"config\.{attr}="):
        assert_not_using_real_app_data(
            config_module=fake_cfg,  # type: ignore[arg-type]
            settings_module=fake_stg,  # type: ignore[arg-type]
            env={APP_DATA_DIR_ENV: str(safe_root)},
        )


@pytest.mark.parametrize("attr", SETTINGS_APP_DATA_ATTRS)
def test_assert_not_using_real_app_data_catches_every_settings_constant(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attr: str,
) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    safe_root = tmp_path / "safe"
    fake_cfg = _make_safe_module(safe_root, CONFIG_APP_DATA_ATTRS)
    fake_stg = _make_safe_module(safe_root, SETTINGS_APP_DATA_ATTRS)
    setattr(fake_stg, attr, fake_real if attr == "APP_DATA_DIR" else fake_real / "target")

    with pytest.raises(AssertionError, match=rf"settings\.{attr}="):
        assert_not_using_real_app_data(
            config_module=fake_cfg,  # type: ignore[arg-type]
            settings_module=fake_stg,  # type: ignore[arg-type]
            env={APP_DATA_DIR_ENV: str(safe_root)},
        )


def test_assert_not_using_real_app_data_checks_env_and_allows_empty_env_with_safe_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    safe_root = tmp_path / "safe"
    fake_cfg = _make_safe_module(safe_root, CONFIG_APP_DATA_ATTRS)
    fake_stg = _make_safe_module(safe_root, SETTINGS_APP_DATA_ATTRS)

    # Empty env is allowed if config/settings constants are safely isolated (e.g. test_app_paths).
    assert_not_using_real_app_data(
        config_module=fake_cfg,  # type: ignore[arg-type]
        settings_module=fake_stg,  # type: ignore[arg-type]
        env={APP_DATA_DIR_ENV: ""},
    )

    with pytest.raises(AssertionError, match=APP_DATA_DIR_ENV):
        assert_not_using_real_app_data(
            config_module=fake_cfg,  # type: ignore[arg-type]
            settings_module=fake_stg,  # type: ignore[arg-type]
            env={APP_DATA_DIR_ENV: str(fake_real / "sub")},
        )


@pytest.mark.parametrize("bad_attr", ("APP_DATA_DIR", "SETTINGS_PATH"))
def test_isolated_app_data_test_case_setup_fails_on_real_config_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_attr: str,
) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    bad_value = fake_real if bad_attr == "APP_DATA_DIR" else fake_real / "settings.json"
    monkeypatch.setattr(app_config, bad_attr, bad_value)

    class _DummyCase(IsolatedAppDataTestCase):
        def runTest(self) -> None:
            pass

    case = _DummyCase()
    try:
        with pytest.raises(AssertionError, match=rf"config\.{bad_attr}="):
            case.setUp()
    finally:
        case.doCleanups()


def test_isolated_app_data_test_case_setup_succeeds_when_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home, _fake_real = _make_fake_home(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    class _DummyCase(IsolatedAppDataTestCase):
        def runTest(self) -> None:
            pass

    case = _DummyCase()
    case.setUp()
    try:
        assert not is_inside_real_app_data_dir(case.app_data_dir, home=fake_home)
    finally:
        case.doCleanups()


@pytest.mark.parametrize("env_mode", ("unset", "points_to_real"))
def test_pytest_conftest_isolates_env_before_config_import(tmp_path: Path, env_mode: str) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    probe = tmp_path / "test_probe_isolation.py"
    probe.write_text(
        "from pathlib import Path\n"
        "import config\n"
        "\n"
        "def test_config_is_isolated() -> None:\n"
        "    real = (Path.home() / 'Library' / 'Application Support' / 'Translator').resolve(strict=False)\n"
        "    assert not config.APP_DATA_DIR.resolve(strict=False).is_relative_to(real)\n"
        "    assert not config.SETTINGS_PATH.resolve(strict=False).is_relative_to(real)\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "PYTHONPATH": str(REPO_ROOT),
    }
    if env_mode == "unset":
        env.pop(APP_DATA_DIR_ENV, None)
    else:
        env[APP_DATA_DIR_ENV] = str(fake_real)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests.conftest",
            str(probe),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert not fake_real.exists()


def test_pytest_autouse_guard_blocks_test_body_when_config_points_to_real_folder(tmp_path: Path) -> None:
    fake_home, fake_real = _make_fake_home(tmp_path)
    sentinel = tmp_path / "body-ran.txt"
    probe = tmp_path / "test_probe_guard_trips.py"
    probe.write_text(
        "from pathlib import Path\n"
        "import config\n"
        "\n"
        "config.SETTINGS_PATH = Path.home() / 'Library' / 'Application Support' / 'Translator' / 'settings.json'\n"
        "\n"
        "def test_body_must_never_run() -> None:\n"
        f"    Path({str(sentinel)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "HOME": str(fake_home),
        "USERPROFILE": str(fake_home),
        "PYTHONPATH": str(REPO_ROOT),
    }
    env.pop(APP_DATA_DIR_ENV, None)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests.conftest",
            str(probe),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode != 0
    combined = result.stdout + "\n" + result.stderr
    assert "Refusing to run test against real app-data folder" in combined
    assert "config.SETTINGS_PATH=" in combined
    assert not sentinel.exists()
    assert not fake_real.exists()
