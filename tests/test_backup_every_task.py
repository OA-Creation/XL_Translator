"""主连接连不上时，每一类任务都换到配好的备用连接；本地模型不换到这台电脑以外（假模型、两条连接）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import settings as settings_module
from api.surfaces.base import RunnerRequest
from api.surfaces.pdf import PdfSurface
from api.task_contracts import TaskOptions
from core import engine_dispatcher, task_runner, word_task_runner
from core.formats.pdf import pdf_word_route
from core.tm_manager import clear_entries
from core.model_api_identity import task_api_context_for_page
from core.model_roles import ROLE_TRANSLATION, add_role_connection, list_role_connections, update_role_connection
from settings import AppSettings
from tests.test_outage_stop import _make, one_by_one
from tests.test_resume_ledger_office import SENT, TEXTS, FakeEngine, OfficeTaskCase

MAIN, BACKUP = "https://main.example/v1", "https://backup.example/v1"
BUILD_ROLE_ENGINE = engine_dispatcher.build_role_engine


class NoCredit(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"Error code: {status_code} - insufficient_quota: You exceeded your current quota")
        self.status_code = status_code


class Main(FakeEngine):
    """主连接：答 ``left`` 次以后一直报 ``error``。"""

    left = 0
    error: Exception = httpx.ConnectError("[Errno 61] Connection refused")

    def _answer(self, name, *args, **kwargs):
        if Main.left <= 0:
            raise Main.error
        Main.left -= 1
        return getattr(FakeEngine, name)(self, *args, **kwargs)

    def translate_batch(self, *args, **kwargs):
        return self._answer("translate_batch", *args, **kwargs)

    def translate_batch_with_sources(self, *args, **kwargs):
        return self._answer("translate_batch_with_sources", *args, **kwargs)


def _engine(settings: AppSettings) -> FakeEngine:
    return FakeEngine() if settings.engine.cloud_base_url == BACKUP else Main()


def _two_connections(settings: AppSettings, *, local_main: bool = False) -> tuple[AppSettings, tuple[str, ...]]:
    url = "http://127.0.0.1:9/v1" if local_main else MAIN
    update_role_connection(
        settings, ROLE_TRANSLATION, list_role_connections(settings, ROLE_TRANSLATION)[0].id,
        connection_mode="cloud", provider="custom_openai", model="fake-model", base_url=url,
    )
    add_role_connection(settings, ROLE_TRANSLATION, label="备用", provider="custom_openai", model="fake-model", base_url=BACKUP)
    settings = AppSettings(**settings.model_dump())
    return settings, tuple(connection.id for connection in settings.engine.connections)


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr("core.outage_stop.OUTAGE_WAIT_SECONDS", 0.2)
    monkeypatch.setattr("core.network_wait.RETRY_DELAYS", (0.05,))
    monkeypatch.setattr("core.network_wait._TICK_SECONDS", 0.01)
    monkeypatch.setattr(Main, "left", 0)
    monkeypatch.setattr(Main, "error", httpx.ConnectError("[Errno 61] Connection refused"))
    monkeypatch.setattr("core.strong_retry.strong_retry_for", lambda *_a, **_k: None)


class EveryKindOfTask(OfficeTaskCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = self.patcher = pytest.MonkeyPatch()
        self.addCleanup(patcher.undo)
        for module in (engine_dispatcher, task_runner, word_task_runner):
            patcher.setattr(module, "build_engine", _engine)
            if hasattr(module, "build_role_engine"):
                patcher.setattr(module, "build_role_engine", BUILD_ROLE_ENGINE)

    def _connections(self, **options) -> None:
        saved, ids = _two_connections(settings_module.load_settings(), **options)
        settings_module.save_settings(saved)
        for connection_id in ids:
            settings_module.save_connection_key(connection_id, "fake-key")

    def test_main_refuses_the_connection(self) -> None:
        self._connections()
        self._switches()

    def test_main_runs_out_of_credit_midway(self) -> None:
        self._connections()
        one_by_one(self.patcher)
        for status_code in (402, 429):
            self._switches(answered=1, error=NoCredit(status_code))

    def _switches(self, *, answered: int = 0, error: Exception | None = None) -> None:
        for surface, suffix in (("excel", ".xlsx"), ("word", ".docx"), ("cad", ".dxf"), ("ext:text", ".txt")):
            with self.subTest(surface):
                clear_entries()
                SENT.clear()
                Main.left, Main.error = answered, error or Main.error
                status = self._run(surface, _make(self.tmp / f"a{suffix}", TEXTS))
                self.assertIn(status["state"], ("done", "completed_with_issues"))
                self.assertEqual(sorted(text for text in SENT if text in TEXTS), sorted(TEXTS))
                if surface != "cad":  # 图纸的引擎在任务开始前就建好，换连接时不更新显示（旧情况）
                    self.assertIn("备用", str(status))

    def test_a_model_on_this_computer_never_switches_to_the_cloud(self) -> None:
        self._connections(local_main=True)
        for surface, suffix in (("excel", ".xlsx"), ("word", ".docx")):
            with self.subTest(surface):
                clear_entries()
                SENT.clear()
                status = self._run(surface, _make(self.tmp / f"a{suffix}", TEXTS))
                self.assertEqual((status["state"], SENT), ("stopped", []))


def test_pages_of_a_pdf_translated_through_word_switch_too(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("settings.APP_DATA_DIR", tmp_path / "app")
    monkeypatch.setattr(pdf_word_route, "convert_pdf_to_docx", lambda _pdf, docx, **_k: _make(Path(docx), TEXTS))
    monkeypatch.setattr(pdf_word_route, "math_symbols_in_math_font", lambda _path: None)
    monkeypatch.setattr(engine_dispatcher, "build_engine", _engine)
    monkeypatch.setattr(word_task_runner, "build_engine", _engine)
    monkeypatch.setattr(word_task_runner, "check_translation_api_config",
                        lambda *_a, **_k: SimpleNamespace(ok=True, message="", detail=""))
    clear_entries()
    settings, ids = _two_connections(AppSettings(source_lang="zh", target_lang="en"))
    settings.pdf.target_lang = "en"
    lines: list[str] = []
    result = pdf_word_route.translate_pdf_via_word(
        tmp_path / "a.pdf", tmp_path / "work", tmp_path / "a.docx", settings, source_lang="zh",
        should_stop=lambda: False, log=lambda _level, text: lines.append(text), connection_chain=ids,
    )
    assert result.ok, result.error
    assert any("已切换连接" in line for line in lines)


def test_the_pdf_task_hands_its_connections_on(tmp_path, monkeypatch) -> None:
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr("api.surfaces.pdf._inplace_hooks", lambda _settings, ids, **_k: seen.append(ids))
    settings, ids = _two_connections(AppSettings())
    for route in ("auto", "image"):
        settings.pdf.translation_route = route
        chains = task_api_context_for_page(settings, "pdf_translate").role_connection_chains
        runner = PdfSurface().build_runner(RunnerRequest(
            files=[], settings=settings, source_root=tmp_path, options=TaskOptions(), source_lang="auto",
            key_overrides={}, connection_chains=chains))
        if route == "auto":
            assert runner._connection_chain == ids
    assert seen == [ids] * 2
