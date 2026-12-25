"""Phase 6 PDF/image route contracts executable without real model credentials.

These tests deliberately keep all inputs in temporary directories.  They
exercise the public API and frozen task contracts with deterministic runners,
so no user settings, TM database, API key, or external image service is used.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psutil
from fastapi.testclient import TestClient
from PIL import Image

from api.app import create_app
from api.surfaces import get_surface
from api.task_manager import TaskOptions, TranslationTaskManager
from core.model_api_identity import TaskApiContext
from core.model_roles import SOURCE_INDEPENDENT
from core.bilingual_writer import resolve_output_directory
from core.formats.pdf.pdf_image_translation import (
    PDF_MANIFEST_FILENAME,
    PDF_REPORT_FILENAME,
    SOURCE_TYPE_IMAGE,
    SOURCE_TYPE_PDF,
    PdfFileItem,
    PdfFileRecord,
    PdfImageTranslationRunner,
    PdfPageRecord,
    PdfTaskSummary,
    _write_review_json,
    write_pdf_manifest_and_report,
)
from core.formats.pdf.pdf_review import PDF_PAGE_REVIEW_PROMPT, PdfPageReviewResult, PdfReviewIssue
from core.task_runner import DoneMsg, PdfPageRecoveryStatusMsg, PdfReviewStatusMsg, StatusMsg, StoppedMsg
from settings import AppSettings, set_cloud_provider_config
from tests.app_data_isolation import IsolatedAppDataTestCase


def _write_png(path: Path, *, size: tuple[int, int] = (120, 160)) -> None:
    Image.new("RGB", size, "white").save(path, format="PNG")


def _write_single_page_pdf(path: Path) -> None:
    Image.new("RGB", (120, 160), "white").save(path, format="PDF")


def _write_three_page_pdf(path: Path) -> None:
    pages = [Image.new("RGB", (120, 160), "white") for _ in range(3)]
    try:
        pages[0].save(path, format="PDF", save_all=True, append_images=pages[1:])
    finally:
        for page in pages:
            page.close()


def _pdf_settings(root: Path, *, review_enabled: bool = False) -> AppSettings:
    settings = AppSettings()
    # 这些测试讲整页图像翻译；新建设置默认是按页自动选择（2026-11-28）。
    settings.pdf.translation_route = "image"
    settings.pdf.target_lang = "en"
    settings.pdf.review_enabled = review_enabled
    settings.pdf_output.use_custom_output_dir = True
    settings.pdf_output.custom_output_dir = str(root / "pdf-output")
    settings.output.use_custom_output_dir = True
    settings.output.custom_output_dir = str(root / "legacy-shared-output")

    settings.image_model_role.source_role = SOURCE_INDEPENDENT
    settings.image_model_role.cloud_provider = "custom_openai"
    set_cloud_provider_config(
        settings.image_model_role,
        "custom_openai",
        cloud_model="mock-image-model",
        cloud_base_url="https://image.example/v1",
    )
    settings.image_model_role.cloud_model = "mock-image-model"
    settings.image_model_role.cloud_base_url = "https://image.example/v1"

    settings.pdf_review_model_role.source_role = SOURCE_INDEPENDENT
    settings.pdf_review_model_role.cloud_provider = "custom_openai"
    set_cloud_provider_config(
        settings.pdf_review_model_role,
        "custom_openai",
        cloud_model="mock-review-model",
        cloud_base_url="https://review.example/v1",
    )
    settings.pdf_review_model_role.cloud_model = "mock-review-model"
    settings.pdf_review_model_role.cloud_base_url = "https://review.example/v1"
    return settings


class _DormantPdfRunner:
    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def needs_poll(self) -> bool:
        return True

    def get_message(self, timeout: float = 0.05):  # noqa: ARG002
        return None


class _PdfLifecycleRunner:
    """Keeps one PDF task alive until the API ends its paused state."""

    def __init__(self) -> None:
        self.pause_calls = 0
        self.resume_calls = 0
        self.stop_calls = 0
        self._stopped = False
        self._messages = deque(
            [
                PdfPageRecoveryStatusMsg(
                    total_pages=4,
                    completed_pages=1,
                    submitted_page_count=2,
                    pending_submitted_page_count=1,
                    retrying_page_count=0,
                ),
                PdfReviewStatusMsg(
                    enabled=True,
                    review_round=1,
                    review_total=2,
                    review_passed_count=1,
                ),
            ]
        )

    def start(self) -> None:
        return None

    def pause(self) -> None:
        self.pause_calls += 1

    def resume(self) -> None:
        self.resume_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1
        self._stopped = True
        self._messages.append(
            StoppedMsg(
                message="PDF 翻译已结束暂停任务。",
                output_dir="/isolated/pdf-output",
                report_path="/isolated/pdf-output/pdf_translation_report.md",
                manifest_path="/isolated/pdf-output/pdf_translation_manifest.json",
            )
        )

    def needs_poll(self) -> bool:
        return not self._stopped or bool(self._messages)

    def get_message(self, timeout: float = 0.05):  # noqa: ARG002
        if self._messages:
            return self._messages.popleft()
        time.sleep(min(timeout, 0.01))
        return None


_EVENT_WAIT_TIMEOUT_SEC = 15.0


class _FirstPageBlockingImageClient:
    """Lets the test pause after exactly one page has been submitted."""

    def __init__(self) -> None:
        self.calls = 0
        self.first_call_started = threading.Event()
        self.release_first_call = threading.Event()

    def generate_page(self, **_kwargs) -> bytes:
        self.calls += 1
        if self.calls == 1:
            self.first_call_started.set()
            self.release_first_call.wait(_EVENT_WAIT_TIMEOUT_SEC)
        with tempfile.TemporaryDirectory() as temporary:
            image_path = Path(temporary) / "page.png"
            _write_png(image_path, size=(1200, 1600))
            return image_path.read_bytes()


class PdfScanApiContractTests(unittest.TestCase):
    def test_mixed_scan_keeps_broken_sources_visible_and_excludes_recursive_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _write_single_page_pdf(root / "source.pdf")
            _write_png(root / "photo.png", size=(321, 654))
            (root / "broken.pdf").write_bytes(b"not a readable pdf")
            (root / "_pdf_pages").mkdir()
            _write_png(root / "_pdf_pages" / "page_001.png")
            old_output = root / "folder_翻译输出_20260724_120000"
            old_output.mkdir()
            _write_single_page_pdf(old_output / "old.pdf")
            _write_png(old_output / "old.png")
            _write_single_page_pdf(root / "译文(英文)_source.pdf")
            (root / PDF_MANIFEST_FILENAME).write_text("{}", encoding="utf-8")
            (root / PDF_REPORT_FILENAME).write_text("# old report", encoding="utf-8")

            with TestClient(create_app()) as client:
                response = client.post(
                    "/api/sources/scan",
                    json={"surface": "pdf", "path": str(root), "include_images": True},
                )

            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            self.assertEqual(
                set(payload),
                {"items", "skipped", "summary", "risk", "result", "previous_output"},
            )
            self.assertEqual(
                set(payload["result"]),
                {"items", "skipped", "summary", "risk", "previous_output"},
            )
            selected = {item["relative_path"]: item for item in payload["items"]}
            self.assertEqual(set(selected), {"source.pdf", "photo.png"})
            self.assertEqual(selected["source.pdf"]["source_type"], SOURCE_TYPE_PDF)
            self.assertEqual(selected["source.pdf"]["page_count"], 1)
            self.assertEqual(selected["photo.png"]["source_type"], SOURCE_TYPE_IMAGE)
            self.assertEqual(selected["photo.png"]["width_px"], 321)
            self.assertEqual(selected["photo.png"]["height_px"], 654)
            self.assertEqual(payload["summary"]["pdf_count"], 1)
            self.assertEqual(payload["summary"]["image_count"], 1)
            self.assertEqual(payload["summary"]["total_page_or_image_count"], 2)
            self.assertEqual(payload["summary"]["skipped_count"], 1)
            self.assertTrue(payload["risk"]["mixed_input_supported"])
            self.assertTrue(payload["risk"]["generated_output_excluded"])
            self.assertTrue(payload["risk"]["has_skipped"])
            self.assertEqual(payload["skipped"][0]["relative_path"], "broken.pdf")
            self.assertIn("读取失败", payload["skipped"][0]["reason"])


class PdfTaskSnapshotAndPreflightContractTests(IsolatedAppDataTestCase):
    def test_pdf_task_freezes_its_own_output_settings_and_never_enables_tm(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.pdf"
            _write_single_page_pdf(source)
            settings = _pdf_settings(root)
            captured: dict[str, object] = {}
            manager = TranslationTaskManager(settings_loader=lambda: settings)
            manager._scan = lambda *_args, **_kwargs: [
                PdfFileItem(
                    path=source,
                    name="source",
                    size_kb=1.0,
                    page_count=1,
                    source_type=SOURCE_TYPE_PDF,
                )
            ]
            manager._build_runner = lambda **kwargs: (
                captured.update(kwargs) or _DormantPdfRunner()
            )

            with (
                patch("core.model_roles.get_key", return_value="pdf-route-secret"),
                patch(
                    "api.task_manager.task_api_context_for_page",
                    return_value=TaskApiContext(frozenset(), {}),
                ),
                patch("api.task_manager.threading.Thread") as thread_type,
            ):
                started = manager.start_task(
                    surface="pdf",
                    source_path=str(root),
                    options=TaskOptions(include_images=True),
                )
                thread_type.return_value.start.assert_called_once_with()

            frozen = captured["settings"]
            self.assertIsInstance(frozen, AppSettings)
            self.assertIsNot(frozen.pdf_output, frozen.output)
            self.assertTrue(frozen.pdf_output.use_custom_output_dir)
            self.assertEqual(frozen.pdf_output.custom_output_dir, str(root / "pdf-output"))
            snapshot = started["task_snapshot"]
            self.assertEqual(snapshot["surface"], "pdf")
            self.assertEqual(snapshot["target_lang"], "en")
            # PDF 没有源语言选项，按每页识别；不能退回全局的「中文」，写成「中文 → 中文」。
            self.assertEqual(settings.source_lang, "zh")
            self.assertEqual(snapshot["source_lang"], "auto")
            self.assertEqual(snapshot["pdf_output"]["custom_output_dir"], str(root / "pdf-output"))
            self.assertEqual(snapshot["tm"], {"enabled": False})
            self.assertEqual(snapshot["pdf_file_count"], 1)
            self.assertEqual(snapshot["image_file_count"], 0)
            self.assertTrue(captured["options"].include_images)

    def test_review_known_failure_requires_confirmation_then_allows_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.pdf"
            _write_single_page_pdf(source)
            settings = _pdf_settings(root, review_enabled=True)
            settings.pdf_review_model_role.availability_status = "unavailable"
            captured: dict[str, object] = {}
            manager = TranslationTaskManager(settings_loader=lambda: settings)
            manager._scan = lambda *_args, **_kwargs: [
                PdfFileItem(source, "source", 1.0, page_count=1)
            ]
            manager._build_runner = lambda **kwargs: (
                captured.update(kwargs) or _DormantPdfRunner()
            )
            client = TestClient(create_app(task_manager=manager))

            with (
                patch("core.model_roles.get_key", return_value="pdf-route-secret"),
                patch(
                    "api.task_manager.task_api_context_for_page",
                    return_value=TaskApiContext(frozenset(), {}),
                ),
                patch("api.task_manager.threading.Thread"),
            ):
                blocked = client.post(
                    "/api/tasks",
                    json={"surface": "pdf", "source_path": str(root)},
                )
                accepted = client.post(
                    "/api/tasks",
                    json={
                        "surface": "pdf",
                        "source_path": str(root),
                        "allow_known_review_failure": True,
                    },
                )

            self.assertEqual(blocked.status_code, 422, blocked.text)
            self.assertIn("测试未通过", blocked.json()["detail"])
            # 界面靠这个 reason 认出「这一条拦截是有出路的」，弹一个带「不管测试结果，
            # 开始」按钮的窗口。丢了它就只剩一句两秒消失的提示，而提示里让人做的事
            # 界面上没有入口。
            self.assertEqual(blocked.json()["reason"], "pdf_review_model_unavailable")
            self.assertEqual(blocked.json()["accept"], {"allow_skip_pdf_review": True})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertTrue(captured["options"].allow_known_review_failure)

    def test_pdf_preflight_allows_a_blocked_custom_output_path_for_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = _pdf_settings(root)
            output_file = root / "not-a-directory"
            output_file.write_text("blocked", encoding="utf-8")
            settings.pdf_output.custom_output_dir = str(output_file)
            files = [PdfFileItem(root / "source.pdf", "source", 1.0, page_count=1)]

            with patch("core.model_roles.get_key", return_value="pdf-route-secret"):
                get_surface("pdf").validate_preflight(
                    files=files,
                    settings=settings,
                    options=TaskOptions(),
                )
            with patch("core.bilingual_writer.desktop_output_root", return_value=root / "desktop"):
                resolved = resolve_output_directory(
                    root,
                    custom_output_dir=output_file,
                    output_mode="task_folder",
                )
            self.assertEqual(resolved.fallback_used, "desktop")
            self.assertEqual(resolved.output_dir.parent, root / "desktop")


class PdfPauseAndSseContractTests(IsolatedAppDataTestCase):
    def _start_real_paused_runner(self, root: Path):
        source = root / "source.pdf"
        _write_three_page_pdf(source)
        settings = _pdf_settings(root)
        settings.pdf.page_retry_attempts = 0
        settings.pdf.page_generation_concurrency = 1
        client = _FirstPageBlockingImageClient()
        runner = PdfImageTranslationRunner(
            [PdfFileItem(source, "source", 1.0, page_count=3)],
            settings,
            source_root=root,
            image_client=client,
            task_logger_enabled=False,
        )
        patches = (
            patch("core.model_roles.get_key", return_value="pdf-route-secret"),
            patch("core.formats.pdf.pdf_image_translation.PDF_PAGE_RENDER_AHEAD_COUNT", 0),
        )
        return runner, client, patches

    def test_real_runner_pause_stops_new_page_submission_then_resume_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runner, client, patches = self._start_real_paused_runner(Path(temporary))
            with patches[0], patches[1]:
                runner.start()
                try:
                    self.assertTrue(client.first_call_started.wait(_EVENT_WAIT_TIMEOUT_SEC))
                    runner.pause()
                    client.release_first_call.set()
                    _wait_until_paused(self, runner)
                    self.assertEqual(client.calls, 1)
                    runner.resume()
                    assert runner._thread is not None
                    runner._thread.join(30)  # 整套测试并行压着 CPU 时，三页加收尾可能超过 5 秒
                finally:
                    _cleanup_runner(runner, client)

            self.assertFalse(runner.is_running())
            messages = _drain_runner_messages(runner)
            self.assertEqual(client.calls, 3)
            self.assertTrue(any(isinstance(message, DoneMsg) for message in messages))
            self.assertFalse(any(isinstance(message, StoppedMsg) for message in messages))

    def _assert_resume_finishes_all_pages(self, runner, client) -> None:
        assert runner._thread is not None
        runner._thread.join(30)
        self.assertFalse(runner.is_running())
        messages = _drain_runner_messages(runner)
        self.assertEqual(client.calls, 3)
        self.assertTrue(any(isinstance(message, DoneMsg) for message in messages))
        self.assertFalse(any(isinstance(message, StoppedMsg) for message in messages))

    def test_resume_before_the_run_loop_sees_the_pause_still_finishes(self) -> None:
        # 页面循环因暂停退出、主循环还没看暂停标志时用户就点了「继续」：
        # 以前会直接去生成文件，后两页再也不翻（满载机器上真出现过一次）。
        with tempfile.TemporaryDirectory() as temporary:
            runner, client, patches = self._start_real_paused_runner(Path(temporary))
            process_pages = runner._process_prepared_pages

            def resume_as_soon_as_pages_return(*args, **kwargs):
                result = process_pages(*args, **kwargs)
                if runner._pause_event.is_set():
                    runner.resume()
                return result

            runner._process_prepared_pages = resume_as_soon_as_pages_return
            with patches[0], patches[1]:
                runner.start()
                try:
                    self.assertTrue(client.first_call_started.wait(_EVENT_WAIT_TIMEOUT_SEC))
                    runner.pause()
                    client.release_first_call.set()
                    self._assert_resume_finishes_all_pages(runner, client)
                finally:
                    _cleanup_runner(runner, client)

    def test_resume_between_the_submit_check_and_the_pause_check_still_finishes(self) -> None:
        # 同一个空档的另一头：提交新页时还是暂停，紧接着查暂停时已经继续了。
        with tempfile.TemporaryDirectory() as temporary:
            runner, client, patches = self._start_real_paused_runner(Path(temporary))
            runner._pause_event = _ResumeRightAfterFirstReadEvent(runner)
            with patches[0], patches[1]:
                runner.start()
                try:
                    self.assertTrue(client.first_call_started.wait(_EVENT_WAIT_TIMEOUT_SEC))
                    runner.pause()
                    client.release_first_call.set()
                    self._assert_resume_finishes_all_pages(runner, client)
                finally:
                    _cleanup_runner(runner, client)

    def test_real_runner_end_while_paused_writes_stopped_manifest_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            runner, client, patches = self._start_real_paused_runner(Path(temporary))
            with patches[0], patches[1]:
                runner.start()
                try:
                    self.assertTrue(client.first_call_started.wait(_EVENT_WAIT_TIMEOUT_SEC))
                    runner.pause()
                    client.release_first_call.set()
                    _wait_until_paused(self, runner)
                    self.assertEqual(client.calls, 1)
                    runner.end_paused()
                    assert runner._thread is not None
                    runner._thread.join(30)  # 整套测试并行压着 CPU 时，三页加收尾可能超过 5 秒
                finally:
                    _cleanup_runner(runner, client)

            self.assertFalse(runner.is_running())
            terminal = [
                message
                for message in _drain_runner_messages(runner)
                if isinstance(message, StoppedMsg)
            ]
            self.assertEqual(len(terminal), 1)
            self.assertIn("PDF 翻译已结束", terminal[0].message)
            # 完整路径到界面会被脱敏成字面的「[path]」，这句只报输出文件夹的名字。
            self.assertNotIn(str(Path(terminal[0].manifest_path).parent.parent), terminal[0].message)
            manifest = json.loads(Path(terminal[0].manifest_path).read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "stopped")
            self.assertEqual(manifest["terminal_reason"], "end_paused")
            report_path = Path(terminal[0].report_path)
            self.assertTrue(report_path.exists())
            # 报告里写的素材位置必须是真实存在的那个文件夹：素材和报告一起放在处理记录
            # 目录里，输出目录只放给用户的 PDF。以前报告指向「输出目录/_pdf_pages」。
            report = report_path.read_text(encoding="utf-8")
            material_lines = [
                line.split("：", 1)[1]
                for line in report.splitlines()
                if line.startswith(("- 页面素材目录：", "- 源页素材：", "- 译后页素材："))
            ]
            self.assertEqual(len(material_lines), 3, report)
            for material in material_lines:
                self.assertTrue(Path(material).is_dir(), material)
                self.assertTrue(Path(material).is_relative_to(report_path.parent), material)

    def test_end_paused_remains_stopped_after_all_submitted_pages_finish(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.pdf"
            _write_single_page_pdf(source)
            settings = _pdf_settings(root)
            settings.pdf.page_retry_attempts = 0
            settings.pdf.page_generation_concurrency = 1
            client = _FirstPageBlockingImageClient()
            runner = PdfImageTranslationRunner(
                [PdfFileItem(source, "source", 1.0, page_count=1)],
                settings,
                source_root=root,
                image_client=client,
                task_logger_enabled=False,
            )
            with (
                patch("core.model_roles.get_key", return_value="pdf-route-secret"),
                patch("core.formats.pdf.pdf_image_translation.PDF_PAGE_RENDER_AHEAD_COUNT", 0),
            ):
                runner.start()
                try:
                    self.assertTrue(client.first_call_started.wait(_EVENT_WAIT_TIMEOUT_SEC))
                    runner.pause()
                    client.release_first_call.set()
                    _wait_until_paused(self, runner)
                    self.assertEqual(client.calls, 1)
                    runner.end_paused()
                    assert runner._thread is not None
                    runner._thread.join(30)  # 整套测试并行压着 CPU 时，三页加收尾可能超过 5 秒
                finally:
                    _cleanup_runner(runner, client)

            self.assertFalse(runner.is_running())
            terminal = [
                message
                for message in _drain_runner_messages(runner)
                if isinstance(message, StoppedMsg)
            ]
            self.assertEqual(len(terminal), 1)
            manifest = json.loads(Path(terminal[0].manifest_path).read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "stopped")
            self.assertEqual(manifest["terminal_reason"], "end_paused")

    def test_end_paused_and_stop_release_source_dir_file_handles(self) -> None:
        for action in ("end_paused", "stop"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                runner, client, patches = self._start_real_paused_runner(root)
                with patches[0], patches[1]:
                    runner.start()
                    try:
                        self.assertTrue(client.first_call_started.wait(_EVENT_WAIT_TIMEOUT_SEC))
                        if action == "end_paused":
                            runner.pause()
                            client.release_first_call.set()
                            _wait_until_paused(self, runner)
                            self.assertEqual(_open_files_under(root), [])
                            runner.end_paused()
                        else:
                            runner.stop()
                            client.release_first_call.set()
                        assert runner._thread is not None
                        runner._thread.join(30)
                    finally:
                        _cleanup_runner(runner, client)

                self.assertFalse(runner.is_running())
                self.assertEqual(_open_files_under(root), [])
                # 验证源文件句柄已释放，Windows 上删除或移动不会触发 WinError 32。
                (root / "source.pdf").unlink()

    def test_pause_resume_end_paused_routes_preserve_sse_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.pdf"
            _write_single_page_pdf(source)
            runner = _PdfLifecycleRunner()
            manager = TranslationTaskManager(settings_loader=AppSettings)
            manager._scan = lambda *_args, **_kwargs: [SimpleNamespace(path=source, source_type="pdf")]
            manager._build_runner = lambda **_kwargs: runner
            client = TestClient(create_app(task_manager=manager))

            with (
                patch.object(manager, "_validate_preflight"),
                patch(
                    "api.task_manager.task_api_context_for_page",
                    return_value=TaskApiContext(frozenset(), {}),
                ),
            ):
                try:
                    started = client.post(
                        "/api/tasks",
                        json={"surface": "pdf", "source_path": str(root)},
                    )
                    self.assertEqual(started.status_code, 202, started.text)
                    task_id = started.json()["task_id"]
                    self.assertEqual(
                        client.post(f"/api/tasks/{task_id}/pause").json()["state"],
                        "paused",
                    )
                    self.assertEqual(
                        client.post(f"/api/tasks/{task_id}/resume").json()["state"],
                        "running",
                    )
                    self.assertEqual(
                        client.post(f"/api/tasks/{task_id}/pause").json()["state"],
                        "paused",
                    )
                    ending = client.post(f"/api/tasks/{task_id}/end-paused")

                    self.assertEqual(ending.status_code, 200, ending.text)
                    deadline = time.monotonic() + _EVENT_WAIT_TIMEOUT_SEC
                    status = client.get(f"/api/tasks/{task_id}").json()
                    while not status["terminal"] and time.monotonic() < deadline:
                        time.sleep(0.02)
                        status = client.get(f"/api/tasks/{task_id}").json()
                    events = client.get(f"/api/tasks/{task_id}/events")
                finally:
                    if not runner._stopped:
                        runner.stop()

            self.assertEqual(runner.pause_calls, 2)
            self.assertEqual(runner.resume_calls, 1)
            self.assertEqual(runner.stop_calls, 1)
            self.assertTrue(status["terminal"])
            self.assertEqual(status["state"], "stopped")
            self.assertEqual(events.status_code, 200, events.text)
            self.assertIn("event: paused", events.text)
            self.assertIn("event: resumed", events.text)
            self.assertIn('"reason":"end_paused"', events.text)
            self.assertIn("event: pdf_page_recovery", events.text)
            self.assertIn("event: pdf_review", events.text)
            self.assertIn("event: stopped", events.text)


class PdfManifestPrivacyContractTests(unittest.TestCase):
    def test_review_evidence_omits_the_raw_model_response(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            review_path = Path(temporary) / "review.json"
            raw_response = "provider raw response must not persist"
            _write_review_json(
                review_path,
                PdfPageReviewResult(
                    passed=False,
                    blocking_issues=[
                        PdfReviewIssue(type="layout", problem="missing text")
                    ],
                    minor_suggestions=["check footer"],
                    summary="审核未通过。",
                    raw_text=raw_response,
                ),
            )

            evidence = json.loads(review_path.read_text(encoding="utf-8"))
            self.assertFalse(evidence["pass"])
            self.assertNotIn("raw_text", evidence)
            self.assertNotIn(raw_response, review_path.read_text(encoding="utf-8"))

    def test_manifest_and_report_keep_only_references_not_secrets_prompts_responses_or_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            secret = "pdf-route-secret-must-not-leak"
            raw_response = "full raw review response must not leak"
            image_bytes = _write_png_bytes()
            review_path = output_dir / "_pdf_pages" / "review" / "attempt_01_review.json"
            review_path.parent.mkdir(parents=True)
            review_path.write_text(
                json.dumps({"raw_text": raw_response, "key": secret}),
                encoding="utf-8",
            )
            page = PdfPageRecord(
                page_number=1,
                source_image_path="/isolated/source.png",
                translated_image_path="/isolated/translated.png",
                status="success",
                candidate_artifacts=[
                    {
                        "attempt": 1,
                        "candidate_image_path": "/isolated/candidate.png",
                        "review_path": str(review_path),
                        "quality_status": "ok",
                        "review_status": "passed",
                        "summary": "审核通过",
                    }
                ],
            )
            summary = PdfTaskSummary(
                status="completed",
                output_dir=str(output_dir),
                target_lang="en",
                target_lang_label="英文",
                started_at="2026-07-24T12:00:00",
                completed_at="2026-07-24T12:01:00",
                elapsed_sec=60,
                file_count=1,
                total_page_count=1,
                generated_pdf_count=1,
                placeholder_page_count=0,
                emergency_ratio_normalized_count=0,
                retry_count=0,
                image_model_signature="image|mock|sha256:8f2d",
                pdf_review_model_signature="review|mock|sha256:1ab4",
                files=[
                    PdfFileRecord(
                        name="source.pdf",
                        source_path="/isolated/source.pdf",
                        relative_path="source.pdf",
                        translated_pdf_path="/isolated/translated.pdf",
                        status="completed",
                        page_count=1,
                        generated_page_count=1,
                        pages=[page],
                    )
                ],
            )

            manifest_path, report_path = write_pdf_manifest_and_report(summary)
            delivered = manifest_path.read_text(encoding="utf-8") + report_path.read_text(
                encoding="utf-8"
            )

            self.assertTrue(manifest_path.exists())
            self.assertTrue(report_path.exists())
            self.assertIn(json.dumps(str(review_path))[1:-1], manifest_path.read_text(encoding="utf-8"))
            self.assertNotIn(secret, delivered)
            self.assertNotIn(raw_response, delivered)
            self.assertNotIn(PDF_PAGE_REVIEW_PROMPT, delivered)
            self.assertNotIn(base64.b64encode(image_bytes).decode("ascii"), delivered)


def _write_png_bytes() -> bytes:
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "source.png"
        _write_png(path)
        return path.read_bytes()


class _ResumeRightAfterFirstReadEvent(threading.Event):
    """A pause flag that the user「continues」the moment the runner first reads it as set
    after the first page has settled, i.e. while no page is in flight."""

    def __init__(self, runner: PdfImageTranslationRunner) -> None:
        super().__init__()
        self._runner = runner
        self._fired = False

    def is_set(self) -> bool:
        value = super().is_set()
        if value and not self._fired and self._runner._completed_page_count >= 1:
            self._fired = True
            self.clear()
        return value


def _cleanup_runner(
    runner: PdfImageTranslationRunner,
    client: _FirstPageBlockingImageClient,
) -> None:
    """Stop and join a background runner before TemporaryDirectory tears down,
    so a failed assertion never leaves source.pdf open on Windows (WinError 32)."""
    client.release_first_call.set()
    if runner.is_running():
        runner.stop()
        if runner._thread is not None:
            runner._thread.join(30)


def _open_files_under(root: Path) -> list[str]:
    root_norm = os.path.normcase(str(root.resolve()))
    prefix = root_norm + os.sep
    return sorted(
        entry.path
        for entry in psutil.Process().open_files()
        if os.path.normcase(str(Path(entry.path).resolve())).startswith(prefix)
    )


def _wait_until_paused(case: unittest.TestCase, runner: PdfImageTranslationRunner) -> None:
    """Wait until the runner announces 已暂停 instead of guessing with a sleep:
    on a loaded machine 0.15 s was not always enough to reach the pause loop."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with runner._queue.mutex:
            pending = list(runner._queue.queue)
        if any(
            isinstance(message, StatusMsg) and "已暂停" in str(message.phase_desc)
            for message in pending
        ):
            return
        time.sleep(0.02)
    case.fail("runner did not reach its pause loop")


def _drain_runner_messages(runner: PdfImageTranslationRunner) -> list[object]:
    messages: list[object] = []
    while True:
        message = runner.get_message(timeout=0.0)
        if message is None:
            return messages
        messages.append(message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
