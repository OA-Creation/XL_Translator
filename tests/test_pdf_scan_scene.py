"""扫描件读出前几页的字后写一份整份说明（core/formats/pdf/pdf_scan_scene.py）。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner
from core.formats.pdf.pdf_scan_scene import ScanSceneGate
from core.formats.pdf.pdf_vector import InplaceHooks
from tests.test_pdf_page_text_list import (
    _pdf_with_text,
    _png_bytes,
    _RecordingImageClient,
    _settings,
    _Translator,
    _visible_logs,
)


def _run_pages(gate: ScanSceneGate, pages: dict[int, list[str]], write, **kwargs) -> dict[int, str]:
    results: dict[int, str] = {}

    def one(number: int, lines: list[str]) -> None:
        results[number] = gate.contribute(number, lines, write=write, should_stop=lambda: False, **kwargs)

    threads = [threading.Thread(target=one, args=item) for item in pages.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return results


class GateTests(unittest.TestCase):
    def test_first_pages_are_written_once_and_shared(self) -> None:
        gate = ScanSceneGate(3)
        for _ in range(5):
            gate.expect()
        calls: list[list[tuple[int, list[str]]]] = []

        def write(pages):
            calls.append(pages)
            return "防火门图纸"

        results = _run_pages(gate, {1: ["Porte"], 2: ["Sortie"], 3: ["Escalier"]}, write)
        self.assertEqual(results, {1: "防火门图纸", 2: "防火门图纸", 3: "防火门图纸"})
        self.assertEqual(calls, [[(1, ["Porte"]), (2, ["Sortie"]), (3, ["Escalier"])]])
        # 之后的页不再等、不再写
        self.assertEqual(gate.contribute(4, ["x"], write=write, should_stop=lambda: False), "防火门图纸")
        self.assertEqual(len(calls), 1)

    def test_a_short_file_writes_with_the_pages_it_has_once_closed(self) -> None:
        gate = ScanSceneGate(3)
        gate.expect()
        gate.expect()
        threading.Timer(0.2, gate.close).start()
        results = _run_pages(gate, {1: ["a"], 2: ["b"]}, lambda pages: f"{len(pages)} 页")
        self.assertEqual(results, {1: "2 页", 2: "2 页"})

    def test_an_empty_page_counts_without_waiting(self) -> None:
        gate = ScanSceneGate(2)
        gate.offer(1, [])
        self.assertEqual(gate.contribute(2, ["b"], write=lambda pages: str(pages), should_stop=lambda: False),
                         str([(1, []), (2, ["b"])]))

    def test_a_stuck_page_does_not_hold_the_file_forever(self) -> None:
        gate = ScanSceneGate(3)
        self.assertEqual(gate.contribute(1, ["a"], write=lambda pages: "ok", should_stop=lambda: False,
                                         timeout=0.1), "ok")

    def test_a_failed_description_gives_nothing(self) -> None:
        gate = ScanSceneGate(1)

        def write(_pages):
            raise RuntimeError("boom")

        self.assertEqual(gate.contribute(1, ["a"], write=write, should_stop=lambda: False), "")
        self.assertTrue(gate.done)

    def test_stopping_wakes_the_waiting_page(self) -> None:
        gate = ScanSceneGate(3)
        self.assertEqual(gate.contribute(1, ["a"], write=lambda pages: "ok", should_stop=lambda: True), "")


class RunnerTests(unittest.TestCase):
    def test_without_a_file_description_one_is_written_from_the_read_text_for_every_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "doors.pdf"
            source.write_bytes(_pdf_with_text(["FIRE DOOR SCHEDULE", "Class A fire door", "Door 101"]))
            asked: list[list[str]] = []

            def requester(lines, log):
                asked.append(list(lines))
                # 开始时那一次当作扫描件写不出（返回空），读字后那一次写成
                return "" if len(asked) == 1 else "防火门明细表，建筑图纸"

            image_client = _RecordingImageClient(_png_bytes(1224, 1584))
            page_profile = []
            runner = PdfImageTranslationRunner(
                [PdfFileItem(path=source, name=source.stem, size_kb=1.0, page_count=1)],
                _settings(root, "zh"),
                source_root=root,
                image_client=image_client,
                task_logger_enabled=False,
                page_text_hooks=InplaceHooks(translate=_Translator(),
                                             profile=lambda texts: page_profile.append(texts) or "单页说明"),
                profile_requester=requester,
            )
            with patch("core.model_roles.get_key", return_value="secret"):
                runner._run()
            self.assertEqual(len(asked), 2)
            self.assertEqual(asked[1], ["FIRE DOOR SCHEDULE", "Class A fire door", "Door 101"])
            # 不再每页各写一段
            self.assertEqual(page_profile, [])
            self.assertEqual(image_client.kwargs[0].get("document_context"), "防火门明细表，建筑图纸")
            self.assertTrue(any("读完第 1 页的字，正在写这份文件的文档说明" in line for line in _visible_logs(runner)))


if __name__ == "__main__":
    unittest.main()
