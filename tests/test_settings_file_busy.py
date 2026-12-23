"""保存设置和密钥时文件被短暂占用（Windows 上的 WinError 5 / 32）。"""
from __future__ import annotations

import contextlib
import errno
import itertools
import json
import os
import shutil
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from loguru import logger

import settings as settings_module
from api.app import create_app
from core import busy_files, maintenance
from settings import DataFileBusyError, SettingsSchemaError, load_keys, load_settings, save_key, save_settings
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
            save_settings(settings, key_updates={"deepseek": SECRET}, key_origin="imported")
        self.assertEqual(settings_module.SETTINGS_PATH.read_bytes(), before)
        self.assertEqual(load_keys(), {"deepseek": "sk-old"})
        self._assert_no_leftovers()

    def _unreadable(self, name: str):
        path_type = type(settings_module.KEYS_PATH)
        real = path_type.read_bytes

        def read_bytes(path):
            if path.name == name:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(path)

        return patch.object(path_type, "read_bytes", read_bytes)

    @contextlib.contextmanager
    def _hold(self, name: str, seconds: float):
        """占用 ``seconds`` 秒（按重试的等待计时）：读、复制、换名都被拒。"""
        clock, path_type = [0.0], type(settings_module.KEYS_PATH)

        def refusing(real, position=0):
            def call(*args, **kwargs):
                if os.path.basename(args[position]) == name and clock[0] < seconds:
                    raise PermissionError(errno.EACCES, "Access is denied")
                return real(*args, **kwargs)

            return call

        with (
            patch.object(path_type, "read_bytes", refusing(path_type.read_bytes)),
            patch.object(shutil, "copy2", refusing(shutil.copy2)),
            patch.object(os, "replace", refusing(os.replace, 1)),
            patch.object(busy_files, "time", SimpleNamespace(monotonic=lambda: 1000 + clock[0])),
            patch.object(busy_files, "_sleep", lambda delay: clock.__setitem__(0, clock[0] + delay)),
        ):
            yield

    def test_no_length_of_lock_turns_settings_or_keys_into_defaults(self) -> None:
        save_settings(settings_module.AppSettings(custom_prompt="mine"))
        original = settings_module.SETTINGS_PATH.read_bytes()
        client = TestClient(create_app(), raise_server_exceptions=False)
        exported = client.get("/api/model-config/export").json()["document"]
        loaded = load_settings()
        loaded.last_source_folder = "new"
        actions = {
            "save": lambda: save_settings(loaded.model_copy(deep=True)),
            "patch": lambda: client.put("/api/settings", json={"last_source_folder": "new"}).status_code,
            "startup": settings_module.recover_settings_file_if_needed,
            "health": lambda: client.get("/api/data/health").status_code,
            "import": lambda: client.post("/api/model-config/import", json=exported).status_code,
            "key": lambda: client.put("/api/keys/openai", json={"api_key": "sk-new"}).status_code,
        }
        cases = itertools.product(("settings.json", "keys.json"), (0.5, 1.6, 2, 2.5, 3.5, 4, 1e9), actions)
        for name, seconds, action in cases:
            with self.subTest(name, seconds=seconds, action=action):
                settings_module.SETTINGS_PATH.write_bytes(original)
                settings_module.KEYS_PATH.write_text('{"deepseek": "sk-old"}', encoding="utf-8")
                busy_files._read_gave_up.clear()
                with self._hold(name, seconds):
                    try:
                        result = actions[action]()
                    except SettingsSchemaError:
                        result = 409
                self.assertIn(result, (None, False, 200) if seconds == 0.5 else (None, False, 200, 409))
                if name == "settings.json" and seconds > 1.55 and action != "health":
                    self.assertEqual(result, 409)
                    self.assertEqual(settings_module.SETTINGS_PATH.read_bytes(), original)
                self.assertEqual(load_settings().custom_prompt, "mine")
                saved = {"openai": "sk-new"} if action == "key" and result == 200 else {}
                self.assertEqual(load_keys(), {"deepseek": "sk-old", **saved})
                self.assertFalse((self.app_data_dir / "backups").exists())
                self._assert_no_leftovers()

    def test_a_save_reads_the_file_once_so_a_later_lock_cannot_merge_into_defaults(self) -> None:
        save_settings(settings_module.AppSettings(custom_prompt="mine"))
        settings = load_settings()
        settings.last_source_folder = "new"
        reads = [settings_module.SETTINGS_PATH.read_bytes(), *[PermissionError(errno.EACCES, "busy")] * 9]
        with patch.object(type(settings_module.KEYS_PATH), "read_bytes", side_effect=reads):
            save_settings(settings)
        self.assertEqual((load_settings().custom_prompt, load_settings().last_source_folder), ("mine", "new"))

    def test_a_lock_before_an_upgrade_never_skips_the_backup(self) -> None:
        old = json.loads(settings_module.SETTINGS_PATH.read_text(encoding="utf-8"))
        old.update(settings_version=37, request_retry={"excel": 9})
        original = json.dumps(old).encode()
        settings_module.SETTINGS_PATH.write_bytes(original)
        settings = load_settings()

        def read_file(path, patient=False):
            if path.name == "settings.json" and not patient:
                raise PermissionError(errno.EACCES, "busy")
            return path.read_bytes()

        with patch.object(settings_module, "read_file", read_file), self.assertRaises(DataFileBusyError):
            save_settings(settings)
        self.assertEqual(settings_module.SETTINGS_PATH.read_bytes(), original)
        save_settings(settings)
        self.assertEqual([p.read_bytes() for p in self.app_data_dir.glob("backups/settings/*")], [original])

    def test_a_reset_still_works_on_a_file_that_cannot_be_read(self) -> None:
        save_settings(settings_module.AppSettings(custom_prompt="mine"))
        with self._unreadable("settings.json"):
            maintenance.reset_settings()
        self.assertEqual(load_settings().custom_prompt, "")

    def test_unreadable_origin_marks_are_not_overwritten(self) -> None:
        save_key("openai", "sk-theirs", origin="imported")
        with self._unreadable("key_origins.json"), self.assertRaises(DataFileBusyError):
            save_key("kimi", "sk-theirs-too", origin="imported")
        self.assertNotIn("kimi", load_keys())
        self.assertEqual(settings_module.load_imported_key_scopes(), {"openai"})

    def test_a_page_that_reads_a_blocked_file_many_times_waits_once(self) -> None:
        client = TestClient(create_app(), raise_server_exceptions=False)
        full_wait = sum(busy_files._RETRY_DELAYS)
        # 设置读不了时页面拿到的是 409，不再是默认值；只等一轮这一点不变。
        for name, status in (("keys.json", 200), ("settings.json", 409)):
            with self.subTest(name), self._unreadable(name):
                self.waits.clear()
                self.assertEqual(client.get("/api/models/roles").status_code, status)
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
                    save_settings(settings, key_updates={"deepseek": SECRET}, key_origin="imported")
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
            save_settings(settings, key_updates={"deepseek": SECRET}, key_origin="imported")
        self.assertIn("没能完全撤回", str(caught.exception))
        self.assertEqual([p.read_bytes() for p in self.app_data_dir.glob("*.rollback")], [before])
        with self._busy("keys.json"), self._refuse_unlink("key_origins.json", 99):
            with self.assertRaises(DataFileBusyError) as caught:
                save_settings(load_settings(), key_updates={"deepseek": SECRET}, key_origin="imported")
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
        with self._refuse_unlink("keys.json", 1):
            self.assertEqual(settings_module.delete_all_keys(), 1)
        self.assertEqual((len(self.waits), load_keys()), (1, {}))
