"""一直连不上模型服务、没有备用连接：等一等，再停下并写明原因；付过钱的译文不丢，接着翻不重付（假模型）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import settings as settings_module
from api.surfaces.pdf import _inplace_hooks
from core import surface_rate
from core.api_concurrency_control import ApiKeyTemporarilyUnavailableError
from core.batch_errors import PartialBatchError
from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_vector import find_cjk_font
from core.network_wait import NetworkGate, NetworkWaitLeft
from core.outage_stop import RECOVERED, STOPPING, WAITING, OutageWatch, guarded, guarded_later, watching
from core.runner_base import BaseTaskRunner
from core.task_runner_messages import DoneMsg, ErrorMsg, StoppedMsg
from core.tm_manager import clear_entries
from core.strong_retry import rewrap
from settings import AppSettings, PdfSettings
from tests.test_103_w7_preflight_resume import _minimal_dxf
from tests.test_resume_ledger_office import SENT, TEXTS, FakeEngine, OfficeTaskCase


class Link:
    """``left``：还能答几次，之后连不上；``back``：再试几次以后连得上，None 表示一直不通。"""

    left: int | None = None
    back: int | None = None
    refused = 0

    @classmethod
    def use(cls) -> None:
        if cls.left is None:
            return
        if cls.left > 0:
            cls.left -= 1
            return
        cls.refused += 1
        if cls.back is not None and cls.refused > cls.back:
            cls.left = None
            return
        raise httpx.ConnectError("[Errno 61] Connection refused")


class Flaky(FakeEngine):
    def translate_batch(self, *args, **kwargs):
        Link.use()
        return super().translate_batch(*args, **kwargs)

    def translate_batch_with_sources(self, *args, **kwargs):
        Link.use()
        return super().translate_batch_with_sources(*args, **kwargs)


def _make(path: Path, texts: list[str]) -> Path:
    if path.suffix == ".xlsx":
        from openpyxl import Workbook

        book = Workbook()
        for row, text in enumerate(texts, start=1):
            book.active.cell(row=row, column=1, value=text)
        book.save(path)
    elif path.suffix == ".docx":
        from docx import Document

        document = Document()
        for text in texts:
            document.add_paragraph(text)
        document.save(str(path))
    elif path.suffix == ".dxf":
        path.write_text(_minimal_dxf(*texts), encoding="utf-8")
    else:
        path.write_text("\n\n".join(texts) + "\n", encoding="utf-8")
    return path


def one_by_one(patch: pytest.MonkeyPatch) -> None:
    """每批一条、一次一批：断在哪一条才说得准。"""
    patch.setattr("core.model_throughput.get_model_throughput", lambda *_a: SimpleNamespace(concurrency=1, batch_size=1))
    defaults = surface_rate.rate_defaults
    patch.setattr(surface_rate, "CHUNK_CLOUD_MIN", 1)
    patch.setattr(surface_rate, "rate_defaults", lambda *a: {**defaults(*a), "batch_items": 1})
    saved = settings_module.load_settings()
    for name in ("excel", "word", "cad"):
        getattr(saved.rate, name).concurrency = 1
    settings_module.save_settings(saved)


class EveryKindOfTask(OfficeTaskCase):
    engine_class = Flaky

    def setUp(self) -> None:
        super().setUp()
        self.patch = pytest.MonkeyPatch()
        self.addCleanup(self.patch.undo)
        self.patch.setattr("core.outage_stop.OUTAGE_WAIT_SECONDS", 0.3)
        self.patch.setattr("core.network_wait.RETRY_DELAYS", (0.05,))
        self.patch.setattr("core.network_wait._TICK_SECONDS", 0.01)
        one_by_one(self.patch)
        Link.left = Link.back = None
        Link.refused = 0

    def _message(self, status: dict) -> str:
        return str((status.get("result") or {}).get("message"))

    def _logs(self, status: dict) -> list[str]:
        return [str(line.get("message")) for line in status.get("logs") or []]

    def _stops_and_continues(self, surface: str, suffix: str) -> None:
        source = _make(self.tmp / f"a{suffix}", TEXTS)
        Link.left = 2
        first = self._run(surface, source)
        self.assertEqual((first["state"], first["stop_requested"]), ("stopped", False))
        self.assertTrue(self._message(first).startswith("一直连不上模型服务：") and "已停止" in self._message(first), self._message(first))
        self.assertTrue(self._message(first).endswith("请检查网络和模型服务，恢复后再继续。"))
        self.assertEqual([self._logs(first).count(line) for line in (WAITING, STOPPING)], [1, 1])
        self.assertGreater(Link.refused, 1)
        if surface == "cad":
            self.assertIn("可使用「继续上次翻译」继续", self._message(first))
        paid = [text for text in SENT if text in TEXTS]
        self.assertEqual(len(paid), 2)

        def resume() -> dict:
            clear_entries()
            SENT.clear()
            scanned = self.client.post("/api/sources/scan", json={"surface": surface, "path": str(source)}).json()
            return self._run(surface, source, resume_dir=scanned["previous_output"]["selected_dir"])

        # 还没通就点了继续：再停一次，上次付过钱的仍然都在。
        Link.left = 0
        again = resume()
        self.assertEqual((again["state"], SENT), ("stopped", []))
        if surface == "cad":
            self.assertEqual(self._message(again), self._message(first))
        Link.left = None
        second = resume()
        self.assertEqual(sorted(text for text in SENT if text in TEXTS), sorted(set(TEXTS) - set(paid)))
        self.assertNotEqual(second["state"], "stopped")

    def test_excel(self) -> None:
        self._stops_and_continues("excel", ".xlsx")

    def test_word(self) -> None:
        self._stops_and_continues("word", ".docx")

    def test_cad(self) -> None:
        self._stops_and_continues("cad", ".dxf")

    def test_text(self) -> None:
        self._stops_and_continues("ext:text", ".txt")

    def test_nothing_answered_writes_no_source_only_file(self) -> None:
        for surface, suffix in (("excel", ".xlsx"), ("word", ".docx"), ("cad", ".dxf"), ("ext:text", ".txt")):
            with self.subTest(surface):
                folder = self.tmp / suffix[1:]
                folder.mkdir()
                Link.left = 0
                status = self._run(surface, _make(folder / f"a{suffix}", TEXTS))
                self.assertEqual(status["state"], "stopped")
                self.assertTrue(self._message(status).startswith("一直连不上模型服务："))
                self.assertEqual([path.name for path in self.tmp.rglob(f"*{suffix}")], [f"a{suffix}"])

    def test_back_in_time_goes_on_as_if_nothing_happened(self) -> None:
        for surface, suffix in (("excel", ".xlsx"), ("word", ".docx"), ("cad", ".dxf"), ("ext:text", ".txt")):
            with self.subTest(surface):
                clear_entries()
                SENT.clear()
                Link.left, Link.back, Link.refused = 2, 2, 0
                status = self._run(surface, _make(self.tmp / f"a{suffix}", TEXTS))
                self.assertNotEqual(status["state"], "stopped")
                self.assertEqual(sorted(text for text in SENT if text in TEXTS), sorted(TEXTS))
                self.assertEqual([self._logs(status).count(line) for line in (WAITING, RECOVERED, STOPPING)], [1, 1, 0])


def test_word_inside_a_pdf_task_stops_the_pdf_task(tmp_path, monkeypatch) -> None:
    from core.formats.pdf import pdf_word_route

    for name, value in (("core.outage_stop.OUTAGE_WAIT_SECONDS", 0.3), ("core.network_wait.RETRY_DELAYS", (0.05,)),
                        ("core.network_wait._TICK_SECONDS", 0.01), ("settings.APP_DATA_DIR", tmp_path / "app")):
        monkeypatch.setattr(name, value)
    monkeypatch.setattr(pdf_word_route, "convert_pdf_to_docx", lambda _pdf, docx, **_k: _make(Path(docx), TEXTS))
    monkeypatch.setattr(pdf_word_route, "math_symbols_in_math_font", lambda _path: None)
    monkeypatch.setattr("core.word_task_runner.build_engine", lambda _settings: Flaky())
    monkeypatch.setattr("core.word_task_runner.check_translation_api_config",
                        lambda *_a, **_k: SimpleNamespace(ok=True, message="", detail=""))
    clear_entries()  # 别的测试存过同样的句子时，记忆库会直接答
    settings = AppSettings(source_lang="zh", target_lang="en")
    settings.pdf.target_lang = "en"
    settings.rate.pdf_text.batch_items = settings.rate.pdf_text.concurrency = 1
    monkeypatch.setattr(Link, "left", 0)
    monkeypatch.setattr(Link, "back", None)

    class Pdf(BaseTaskRunner):
        _uses_key_overrides = False

        def __init__(self) -> None:
            self._init_runner_shell()

        def _run(self) -> None:
            self.result = pdf_word_route.translate_pdf_via_word(
                tmp_path / "a.pdf", tmp_path / "work", tmp_path / "a.docx", settings,
                source_lang="zh", should_stop=self._stop_event.is_set, log=self._log,
            )
            self._queue.put(StoppedMsg(message="PDF 翻译已停止。"))

    runner = Pdf()
    runner.start()
    messages = []
    while runner.needs_poll():
        messages.append(runner.get_message(timeout=0.1))
    assert runner.stop_requested() and runner.result.stopped
    assert [m.message for m in messages if isinstance(m, StoppedMsg)] == [
        "一直连不上模型服务：PDF 翻译已停止。请检查网络和模型服务，恢复后再继续。"]
    assert isinstance(runner._outage, OutageWatch)


def test_an_unreachable_stronger_model_falls_back_at_once() -> None:
    """最后一轮换的模型在别的地址：它连不上不算翻译服务断线，照旧马上改回翻译模型。"""
    world = World()
    with watching(world.watch):
        engine = guarded(FakeEngine())
    stronger = rewrap(engine, Flaky())
    Link.left, Link.back = 0, None
    with pytest.raises(httpx.ConnectError):
        stronger.translate_batch([TEXTS[0]], "en", "P")
    # 翻译模型的请求不在门口等，任务也不停。
    assert engine.translate_batch([TEXTS[0]], "en", "P")
    Link.left = None
    assert (world.now, world.stopped, world.lines) == (1000.0, False, [])


def test_an_engine_built_before_the_task_still_waits() -> None:
    """CAD 在任务线程开始之前就建好引擎（译文件名、定词用）。"""
    engine = guarded_later(Flaky())
    world = World()
    Link.left, Link.back, Link.refused = 0, 1, 0
    with watching(world.watch):
        assert engine.translate_batch([TEXTS[0]], "en", "P")
    assert world.lines == [WAITING, RECOVERED]


class World:
    """假时钟、假任务：不真等。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.stopped = False
        self.lines: list[str] = []
        self.watch = OutageWatch(
            stop=lambda: setattr(self, "stopped", True), stopped=lambda: self.stopped,
            notify=lambda _level, text: self.lines.append(text),
            gate=lambda *args, **kw: NetworkGate(*args, clock=lambda: self.now, sleep=self.sleep, **kw),
        )

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _refuse() -> None:
    raise httpx.ConnectError("[Errno 61] Connection refused")


def test_gives_up_after_ninety_seconds_and_says_why_once() -> None:
    world = World()
    with pytest.raises(NetworkWaitLeft) as caught:
        world.watch.call(_refuse)
    assert world.now - 1000 == pytest.approx(90, abs=1)
    assert world.stopped and isinstance(caught.value.__cause__, httpx.ConnectError)
    with pytest.raises(NetworkWaitLeft):  # 停下以后不再发
        world.watch.call(lambda: pytest.fail("不该再发"))
    assert world.lines == [WAITING, STOPPING]


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("cut off"), ApiKeyTemporarilyUnavailableError("额度用完"),
    PartialBatchError("缺", partial={"a": "b"}, missing=["c"]),
])
def test_other_failures_go_to_the_caller_at_once(error) -> None:
    world = World()

    def send() -> None:
        raise error

    with pytest.raises(type(error)):
        world.watch.call(send)
    assert (world.now, world.stopped, world.lines) == (1000.0, False, [])


def test_a_user_stop_ends_the_wait_and_is_not_blamed_on_the_network() -> None:
    world = World()

    def send() -> None:
        world.stopped = True
        _refuse()

    with pytest.raises(httpx.ConnectError):
        world.watch.call(send)
    assert world.watch.explain("已停止") == "已停止"


def test_a_bad_certificate_has_its_own_reason() -> None:
    world = World()

    def send() -> None:
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate has expired")

    with pytest.raises(NetworkWaitLeft):
        world.watch.call(send)
    assert world.now - 1000 == pytest.approx(60, abs=1)
    assert world.watch.explain("已停止") == (
        "没能确认模型服务的安全证书：已停止；已完成的部分已保留。请检查系统时间、代理和安全软件，处理好后再继续。")


@pytest.mark.skipif(not find_cjk_font(), reason="no CJK font on this machine")
def test_pdf_pages_replaced_in_place_stop_and_keep_what_was_paid(tmp_path, monkeypatch) -> None:
    from tests import test_pdf_inplace as helpers

    for name, value in (("core.outage_stop.OUTAGE_WAIT_SECONDS", 0.3), ("core.network_wait.RETRY_DELAYS", (0.05,)),
                        ("core.network_wait._TICK_SECONDS", 0.01), ("settings.APP_DATA_DIR", tmp_path / "app"),
                        ("core.process_artifacts.APP_DATA_DIR", tmp_path / "app"),
                        ("core.surface_rate.CHUNK_CLOUD_MIN", 1),
                        ("core.tm_manager.DB_PATH", tmp_path / "tm.db"), ("core.tm_manager.BACKUPS_DIR", tmp_path / "bak"),
                        ("core.formats.pdf.ocr_engine.resolve_tesseract", lambda *_a, **_k: None),
                        ("core.model_roles.get_key", lambda *_a, **_k: "secret"),
                        ("core.formats.pdf.pdf_word_route.word_route_available", lambda *_a, **_k: True),
                        ("core.formats.pdf.pdf_word_route.office_pdf_engine", lambda *_a, **_k: ("", "no office engine"))):
        monkeypatch.setattr(name, value)
    sent: list[str] = []

    class Labels(Flaky):
        def translate_batch(self, texts, *args, **kwargs):
            Link.use()
            sent.extend(texts)
            return {text: helpers.LABELS.get(text, text) for text in texts}

    monkeypatch.setattr("core.engine_dispatcher.build_role_engine", lambda *_a, **_k: Labels())
    helpers._write_pdf(tmp_path / "drawing.pdf", [helpers.A2], with_text=[True])

    def translate(resume: str = "") -> StoppedMsg | DoneMsg:
        settings = AppSettings(target_lang="zh")
        settings.pdf = PdfSettings.model_validate({"target_lang": "zh", "translation_route": "auto", "review_level": "off"})
        settings.output.use_custom_output_dir = True
        settings.output.custom_output_dir = str(tmp_path / "out")
        settings.rate.pdf_text.batch_items = settings.rate.pdf_text.concurrency = 1
        hooks = _inplace_hooks(settings, ())
        hooks.source_lang = "fr"
        runner = PdfImageTranslationRunner(
            [PdfFileItem(path=tmp_path / "drawing.pdf", name="drawing.pdf", size_kb=1.0, page_count=1)], settings,
            source_root=tmp_path, image_client=helpers._RecordingImageClient(helpers._png_bytes(2481, 3508)),
            task_logger_enabled=False, inplace_hooks=hooks, resume_output_dir=resume or None,
        )
        runner.start()
        ended = []
        while runner.needs_poll():
            message = runner.get_message(timeout=0.1)
            ended += [message] if isinstance(message, (StoppedMsg, DoneMsg, ErrorMsg)) else []
        return ended[0]

    monkeypatch.setattr(Link, "left", 1)
    monkeypatch.setattr(Link, "back", None)
    first = translate()
    assert isinstance(first, StoppedMsg), first
    assert first.message.startswith("一直连不上模型服务：PDF 翻译已停止")
    report = Path(first.manifest_path).read_text(encoding="utf-8")
    assert "service_unreachable" in report and "user_stopped" not in report
    paid = list(sent)
    assert len(paid) == 1
    sent.clear()
    Link.left = None
    second = translate(first.output_dir)
    assert isinstance(second, DoneMsg), second
    assert sent and not set(paid) & set(sent)
