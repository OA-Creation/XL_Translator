"""A text file in an encoding the app does not read is refused, not translated as wrong characters."""

from __future__ import annotations

from pathlib import Path

import pytest

from translator_adapter.text_file import read_text_file

REFUSED = [
    ("cp1252", "Temperature 25°C max\n"),
    ("cp1252", "Il a été décidé lundi.\nLes élèves étudient.\n"),
    ("cp1252", "Die Prüfung der Geräte erfolgt täglich\n"),
    ("cp1252", "Don’t touch the panel.\nIt’s live.\n"),
    ("cp1252", "Données intégrées au système\n"),
    ("cp1251", "Проверка оборудования\n"),
    ("cp1253", "Εγχειρίδιο\n"),
    ("big5", "設備每日檢查記錄\n注意：發現異常時請立即通知值班主管\n"),
    ("big5", "進入工地必須戴安全帽。\n請先關閉電源再進行檢修。\n"),
    ("big5", "你好嗎？我很好。\n明天見\n"),
    ("shift_jis", "設備の点検を毎日行うこと。\n異常があれば報告する。\n"),
    ("euc_jp", "設備の点検を毎日行うこと。\n異常があれば報告する。\n"),
    ("euc_kr", "설비를 매일 점검하십시오.\n이상이 있으면 즉시 보고한다.\n"),
    ("euc_kr", "작업 전에 전원을 끄고 안전모를 착용한다\n"),
    ("utf-16-le", "设备清单\n"),
    ("utf-16-be", "设备清单"),
    ("utf-16-le", "Equipment list\n"),
    ("utf-16-be", "Equipment list\n"),
]
READ = [
    ("gb18030", "设备清单\r\n注意：发现异常时请立即通知值班主管。\r\n"),
    ("gb18030", "設備每日檢查記錄\n注意：發現異常時請立即通知值班主管\n"),
    ("gb18030", "设备\n"),
    ("gb18030", "归档\n编辑\n"),
    ("gb18030", "编辑档案\n档案盒\n档案柜\n档案袋\n"),
    ("gb18030", "PDF版\nExcel版\nWord版\n"),
    ("gb18030", "See the attached Excel表\n"),
    ("gb18030", "安全 目录\n"),
    ("gb18030", "张喆\n李玥\n王珺\n"),
    ("gb18030", "编辑档案\n"),
    ("gb18030", "蜻蜓\n蝴蝶\n"),
    ("gb18030", "Area 25㎡ — 3 × 4 m\n"),
    ("gb18030", "先运行 setup 再打开 Python 和 Excel\n"),
    ("gb18030", "“美の家”门店清单\n"),
    ("utf-8", "Temperature 25°C max\n"),
    ("utf-8", "设备\0清单和使用说明\n"),
    ("utf-8-sig", "設備の点検\n"),
    ("utf-16", "설비 점검\n"),
    ("utf-8", ""),
]


@pytest.mark.parametrize(("encoding", "text"), REFUSED)
def test_other_encodings_are_refused(tmp_path: Path, encoding: str, text: str) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(text.encode(encoding))
    with pytest.raises(ValueError, match="无法识别文件编码"):
        read_text_file(path)


@pytest.mark.parametrize(("encoding", "text"), READ)
def test_known_encodings_are_read(tmp_path: Path, encoding: str, text: str) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(text.encode(encoding))
    assert read_text_file(path).text == text
