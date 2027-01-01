"""An old .ppt is written as .pptx: a file already standing under that name is never overwritten."""

from __future__ import annotations

from pathlib import Path

from core.format_adapter import InProcessAdapterHost
from tests.test_pptx_legacy import FIXTURES, FakeConversions, _host_with, _legacy
from translator_adapter import MODE_TRANSLATION_ONLY, TranslatedUnit


def _translate(host: InProcessAdapterHost, source: Path) -> Path:
    units = [TranslatedUnit(unit.id, unit.text, f"FR {unit.text}") for unit in host.extract(source)]
    out = source.with_name("讲义_法文.ppt")  # the name the executor picked: no such .ppt exists
    return Path(host.write(source, units, MODE_TRANSLATION_ONLY, out, {"target_lang": "fr"}).path)


def test_translating_an_old_ppt_again_keeps_the_earlier_translation(tmp_path: Path) -> None:
    host = _host_with(FakeConversions(FIXTURES / "training.pptx"))
    try:
        source = _legacy(tmp_path)
        first = _translate(host, source)
        assert first == tmp_path / "讲义_法文.pptx"
        first.write_bytes(b"corrected by hand")
        second = _translate(host, source)
        third = _translate(host, source)
        assert first.read_bytes() == b"corrected by hand"
        assert len({first, second, third}) == 3
        assert second.suffix == third.suffix == ".pptx" and second.is_file() and third.is_file()
    finally:
        host._patcher.stop()  # type: ignore[attr-defined]
