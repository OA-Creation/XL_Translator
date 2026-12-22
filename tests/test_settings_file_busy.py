"""保存设置和密钥时文件被短暂占用（Windows 上的 WinError 5 / 32）。"""
from __future__ import annotations

import errno
import json
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from loguru import logger

import settings as settings_module
from api.app import create_app
from core import busy_files
from settings import DataFileBusyError, load_keys, load_settings, save_key, save_settings
from tests.app_data_isolation import IsolatedAppDataTestCase

SECRET = "sk-must-never-be-logged"


class BusyFileTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        save_settings(load_settings())
        save_key("deepseek", "sk-old")
        self.logs: list[str] = []
        sink = logger.add(self.logs.append, level="DEBUG")
        self.addCleanup(logger.remove, sink)
        self.waits: list[float] = []
        self.addCleanup(busy_files._read_gave_up.clear)
        for name, value in (("_is_windows", lambda: True), ("_sleep", self.waits.append)):
            patcher = patch.object(busy_files, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _busy(self, name: str, failures: int | None = None, error: OSError | None = None):
        """换名到 ``name`` 时先失败 ``failures`` 次；None 表示一直失败。"""
        real, seen = os.replace, []

        def replace(source, target):
            if os.path.basename(target) == name and (failures is None or len(seen) < failures):
                seen.append(target)
                raise error or PermissionError(errno.EACCES, "Access is denied", str(target))
            real(source, target)

        return patch("core.busy_files.os.replace", side_effect=replace)

    def _assert_no_leftovers(self) -> None:
        left = [p.name for p in self.app_data_dir.iterdir() if p.name.endswith((".tmp", ".rollback"))]
        self.assertEqual(left, [])
        self.assertNotIn(SECRET, "".join(self.logs))

    def test_a_short_lock_is_waited_out(self) -> None:
        with self._busy("keys.json", failures=3):
            save_key("deepseek", SECRET)
        self.assertEqual(load_keys()["deepseek"], SECRET)
        self.assertEqual(len(self.waits), 3)
        self._assert_no_leftovers()

    def test_a_lasting_lock_ends_and_keeps_the_old_keys(self) -> None:
        with self._busy("keys.json"), self.assertRaises(DataFileBusyError) as caught:
            save_key("deepseek", SECRET)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertLess(sum(self.waits), 3)
        self.assertEqual(load_keys(), {"deepseek": "sk-old"})
        self._assert_no_leftovers()

    def test_other_errors_and_other_systems_are_not_retried(self) -> None:
        with self._busy("keys.json", error=OSError(errno.ENOSPC, "disk full")), self.assertRaises(OSError) as caught:
            save_key("deepseek", SECRET)
        self.assertEqual(caught.exception.errno, errno.ENOSPC)
        with patch.object(busy_files, "_is_windows", lambda: False), self._busy("keys.json"):
            with self.assertRaises(DataFileBusyError):
                save_key("deepseek", SECRET)
        self.assertEqual(self.waits, [])
        self.assertEqual(load_keys(), {"deepseek": "sk-old"})
        self._assert_no_leftovers()

    def test_a_save_from_another_thread_waits_its_turn_and_both_survive(self) -> None:
        waiting = threading.Event()
        other = threading.Thread(target=lambda: (waiting.set(), save_key("openai", "sk-other")))

        def start_other(_delay: float) -> None:
            if not waiting.is_set():
                other.start()
                self.assertTrue(waiting.wait(30))

        with patch.object(busy_files, "_sleep", start_other), self._busy("keys.json", failures=2):
            save_key("deepseek", "sk-new")
            other.join(30)
        self.assertFalse(other.is_alive())
        self.assertEqual(load_keys(), {"deepseek": "sk-new", "openai": "sk-other"})
        self._assert_no_leftovers()

    def test_a_blocked_import_puts_settings_back(self) -> None:
        before = settings_module.SETTINGS_PATH.read_bytes()
        settings = load_settings()
        settings.custom_prompt = "imported"
        with self._busy("keys.json"), self.assertRaises(DataFileBusyError):
            save_settings(settings, imported_key_updates={"deepseek": SECRET})
        self.assertEqual(settings_module.SETTINGS_PATH.read_bytes(), before)
        self.assertEqual(load_keys(), {"deepseek": "sk-old"})
        self._assert_no_leftovers()

    def test_a_read_during_a_replace_is_not_taken_for_an_empty_file(self) -> None:
        path_type, seen = type(settings_module.KEYS_PATH), []
        real = path_type.read_bytes

        def read_bytes(path):
            if path.name not in seen:
                seen.append(path.name)
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path)

        settings = load_settings()
        settings.custom_prompt = "mine"
        save_settings(settings)
        with patch.object(path_type, "read_bytes", read_bytes):
            self.assertEqual(load_keys(), {"deepseek": "sk-old"})
            self.assertEqual(load_settings().custom_prompt, "mine")
        self.assertEqual(seen, ["keys.json", "settings.json"])

    def _unreadable(self, name: str):
        path_type = type(settings_module.KEYS_PATH)
        real = path_type.read_bytes

        def read_bytes(path):
            if path.name == name:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path)

        return patch.object(path_type, "read_bytes", read_bytes)

    def test_a_page_that_reads_a_blocked_file_many_times_waits_once(self) -> None:
        client = TestClient(create_app(), raise_server_exceptions=False)
        full_wait = sum(busy_files._RETRY_DELAYS)
        for name in ("keys.json", "settings.json"):
            with self.subTest(name), self._unreadable(name):
                self.waits.clear()
                self.assertEqual(client.get("/api/models/roles").status_code, 200)
                self.assertAlmostEqual(sum(self.waits), full_wait)
        with self._unreadable("keys.json"):
            self.waits.clear()
            response = client.put("/api/keys/deepseek", json={"api_key": SECRET})
            self.assertEqual(response.status_code, 409)
            self.assertLessEqual(sum(self.waits), 2 * full_wait + 0.01)
        # Free again: the very next read sees the keys, not an empty file.
        self.assertEqual(load_keys(), {"deepseek": "sk-old"})

    def test_after_a_while_a_blocked_file_is_waited_for_again(self) -> None:
        now = [100.0]
        with patch.object(busy_files, "time", SimpleNamespace(monotonic=lambda: now[0])), self._unreadable("keys.json"):
            for moment, waits in ((100.0, 5), (104.0, 0), (105.5, 5)):
                now[0] = moment
                self.waits.clear()
                self.assertEqual(load_keys(), {})
                self.assertEqual(len(self.waits), waits, moment)

    def _refuse_unlink(self, name: str, times: int):
        path_type, left = type(settings_module.KEYS_PATH), [times]
        real = path_type.unlink

        def unlink(path, missing_ok=False):
            if path.name == name and left[0]:
                left[0] -= 1
                raise PermissionError(errno.EACCES, "Access is denied")
            real(path, missing_ok=missing_ok)

        return patch.object(path_type, "unlink", unlink)

    def test_a_rolled_back_import_leaves_no_wrong_origin_marks(self) -> None:
        for missing in ("key_origins.json", "settings.json"):
            with self.subTest(missing):
                (self.app_data_dir / missing).unlink(missing_ok=True)
                settings = settings_module.AppSettings(custom_prompt="imported")
                with self._busy("keys.json"), self._refuse_unlink(missing, 1), self.assertRaises(DataFileBusyError):
                    save_settings(settings, imported_key_updates={"deepseek": SECRET})
                self.assertFalse((self.app_data_dir / missing).exists())
                self.assertEqual(settings_module.load_imported_key_scopes(), set())
                self._assert_no_leftovers()

    def test_an_import_that_cannot_be_undone_says_so(self) -> None:
        settings = load_settings()
        settings.custom_prompt = "imported"
        real, settings_writes = os.replace, []

        def replace(source, target):
            name = os.path.basename(target)
            settings_writes.extend([name] if name == "settings.json" else [])
            if name == "keys.json" or len(settings_writes) > 1:
                raise PermissionError(errno.EACCES, "Access is denied")
            real(source, target)

        before = settings_module.SETTINGS_PATH.read_bytes()
        with patch("core.busy_files.os.replace", side_effect=replace), self.assertRaises(DataFileBusyError) as caught:
            save_settings(settings, imported_key_updates={"deepseek": SECRET})
        self.assertIn("没能完全撤回", str(caught.exception))
        self.assertEqual([p.read_bytes() for p in self.app_data_dir.glob("*.rollback")], [before])
        with self._busy("keys.json"), self._refuse_unlink("key_origins.json", 99):
            with self.assertRaises(DataFileBusyError) as caught:
                save_settings(load_settings(), imported_key_updates={"deepseek": SECRET})
        self.assertIn("没能完全撤回", str(caught.exception))

    def test_the_page_gets_a_sentence_instead_of_a_500(self) -> None:
        client = TestClient(create_app(), raise_server_exceptions=False)
        for name, words in (("keys.json", "API 密钥没能改动"), ("settings.json", "设置没能保存")):
            with self.subTest(name), self._busy(name):
                response = client.put("/api/keys/deepseek", json={"api_key": SECRET})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["reason"], "data_file_busy")
            self.assertIn(words, response.json()["detail"])
            self.assertNotIn(SECRET, response.text)

    @unittest.skipUnless(os.name == "nt", "只有 Windows 会因为文件开着而拒绝替换")
    def test_a_real_open_handle_blocks_until_closed(self) -> None:
        handle = settings_module.KEYS_PATH.open("rb")
        self.addCleanup(handle.close)
        with patch.object(busy_files, "_sleep", lambda _delay: handle.close()):
            save_key("deepseek", "sk-new")
        self.assertTrue(handle.closed, "换名没有被开着的文件挡住，这条用例就没测到东西")
        self.assertEqual(json.loads(settings_module.KEYS_PATH.read_text(encoding="utf-8")), {"deepseek": "sk-new"})

    def test_deleting_every_key_waits_too(self) -> None:
        real, seen = type(settings_module.KEYS_PATH).unlink, []

        def unlink(path, missing_ok=False):
            if path.name == "keys.json" and not seen:
                seen.append(path)
                raise PermissionError(errno.EACCES, "Access is denied")
            real(path, missing_ok=missing_ok)

        with patch.object(type(settings_module.KEYS_PATH), "unlink", unlink):
            self.assertEqual(settings_module.delete_all_keys(), 1)
        self.assertEqual((len(self.waits), load_keys()), (1, {}))
