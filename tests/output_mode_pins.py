"""测试用：把各页「译文存放」钉在「单独的翻译文件夹」。

v43 起默认直接放回源文件夹（见 tests/test_output_mode_default.py）。下面这些套件写的时候默认还是单独的
翻译文件夹，它们检查的是「输出写进新建的翻译文件夹 / 上次结果在输出文件夹里」那一套布局，
所以显式钉住旧行为，不随默认值变。
"""
from __future__ import annotations

from collections.abc import Iterable

from settings import AppSettings, ExtensionSettings

_SECTIONS = ("output", "excel_output", "word_output", "pdf_output", "cad_output")


def pin_task_folder(settings: AppSettings, extensions: Iterable[str] = ()) -> AppSettings:
    """各页（含已存过的扩展类型和 ``extensions`` 里点名的扩展类型）都用单独的翻译文件夹；
    就地修改并返回同一个对象。"""
    for ext_id in extensions:
        settings.extensions.setdefault(ext_id, ExtensionSettings())
    for section in _SECTIONS:
        getattr(settings, section).output_mode = "task_folder"
    for entry in settings.extensions.values():
        entry.output_mode = "task_folder"
    return settings


def save_task_folder_settings(extensions: Iterable[str] = ()) -> None:
    """在已隔离的应用数据目录里把设置文件存成「单独的翻译文件夹」（走 API 的端到端测试用）。"""
    import settings as settings_module

    settings_module.save_settings(pin_task_folder(settings_module.load_settings(), extensions))
