"""启动时清掉保存密钥中途被杀留下的临时文件；有人正在写、或删不掉时留着。"""
from __future__ import annotations

import errno
import threading
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import settings as settings_module
from api.app import create_app
from tests.app_data_isolation import IsolatedAppDataTestCase


class LeftoverKeyFileTests(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        settings_module.save_key("deepseek", "sk-kept")
        self.leftover = self._file(".keys.json.ab12cd.tmp")

    def _file(self, name: str) -> Path:
        path = self.app_data_dir / name
        path.write_text('{"deepseek": "sk-leftover"}', encoding="utf-8")
        return path

    def test_starting_the_app_removes_only_the_leftover(self) -> None:
        others = [self._file(name) for name in (
            ".settings.json.ab12.rollback", ".keys.json.ab12.rollback", ".tm.db.ab12.tmp", "keys.json.tmp",
        )]
        with TestClient(create_app()):
            self.assertFalse(self.leftover.exists())
        self.assertTrue(all(path.exists() for path in others))
        self.assertEqual(settings_module.load_keys(), {"deepseek": "sk-kept"})

    def test_waits_for_whoever_is_writing_right_now(self) -> None:
        cleaner = threading.Thread(target=settings_module.remove_leftover_key_files)
        with settings_module._exclusive_file_lock(settings_module._keys_lock_path()):
            cleaner.start()
            cleaner.join(0.3)
            self.assertTrue(self.leftover.exists())
            self.leftover.replace(settings_module.KEYS_PATH)  # 对方写完了，正常换名
        cleaner.join(20)
        self.assertEqual(settings_module.load_keys(), {"deepseek": "sk-leftover"})

    def test_a_file_that_cannot_be_removed_is_left_for_next_time(self) -> None:
        with patch.object(Path, "unlink", side_effect=PermissionError(errno.EACCES, "busy")), patch(
            "core.busy_files._sleep"
        ):
            settings_module.remove_leftover_key_files()
        self.assertTrue(self.leftover.exists())
        settings_module.remove_leftover_key_files()
        self.assertFalse(self.leftover.exists())
