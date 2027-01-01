"""「清除 API 密钥」也要删掉密钥文件损坏时留下的备份：里面是明文密钥。"""
from __future__ import annotations

from unittest.mock import patch

import settings as settings_module
from core import maintenance
from tests.app_data_isolation import IsolatedAppDataTestCase

SECRET = "sk-made-up-secret"


class ClearKeysBackupsTests(IsolatedAppDataTestCase):
    def test_no_file_keeps_a_readable_key(self) -> None:
        settings_module.save_key("openai", SECRET)
        # 写到一半断电：文件坏了，下次保存时自动备份并重建。
        text = settings_module.KEYS_PATH.read_text(encoding="utf-8")
        settings_module.KEYS_PATH.write_text(text[:-2], encoding="utf-8")
        settings_module.save_key("deepseek", "sk-other")
        self.assertEqual(len(self._files_with_the_key()), 1)
        settings_backup = settings_module.BACKUPS_DIR / "settings" / "settings_unusable_1.json"
        settings_backup.parent.mkdir(parents=True)
        settings_backup.write_text("{}", encoding="utf-8")

        maintenance.clear_keys()

        self.assertEqual(self._files_with_the_key(), [])
        self.assertTrue(settings_backup.exists())
        self.assertNotIn(settings_module.KEYS_RECOVERY_SCOPE, settings_module.read_recovery_record())
        settings_module.save_key("openai", "sk-after")
        self.assertEqual(settings_module.get_key("openai"), "sk-after")

    def test_a_locked_backup_leaves_everything_as_it_was(self) -> None:
        settings_module.KEYS_PATH.parent.mkdir(parents=True, exist_ok=True)
        settings_module.KEYS_PATH.write_text("{broken", encoding="utf-8")
        settings_module.save_key("openai", SECRET)

        def locked(path) -> None:
            if "keys_unusable" in path.name:
                raise PermissionError(path)
            path.unlink(missing_ok=True)

        with patch.object(settings_module, "unlink_file", locked), self.assertRaises(PermissionError):
            settings_module.delete_all_keys()
        self.assertEqual(settings_module.get_key("openai"), SECRET)
        self.assertIn(settings_module.KEYS_RECOVERY_SCOPE, settings_module.read_recovery_record())
        # 提示条清不掉不算失败：密钥照删。
        with patch.object(settings_module, "clear_recovery_record", side_effect=PermissionError):
            settings_module.delete_all_keys()
        self.assertEqual(self._files_with_the_key(), [])

    def _files_with_the_key(self) -> list[str]:
        return [
            path.name for path in self.app_data_dir.rglob("*")
            if path.is_file() and SECRET in path.read_text(encoding="utf-8", errors="ignore")
        ]
