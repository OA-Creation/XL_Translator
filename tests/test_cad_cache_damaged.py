"""DWG 转好的 DXF 缓存坏了（大小没变，例如写到一半断电）：丢掉重转，不能说用户的图纸损坏。"""
from __future__ import annotations

from pathlib import Path

from core import parse_cache
from core.formats.cad.cad_cache import CadDxfCache
from core.formats.cad.cad_translation import CadPipelineOptions, CadTranslationPipeline
from core.source_stats import SOURCE_STATS_MEMO
from tests.app_data_isolation import IsolatedAppDataTestCase

DRAWING = Path(__file__).parent / "quality_bench" / "readme_samples" / "floor_plan.dxf"


class _Converter:
    calls = 0

    def dwg_to_dxf(self, source: Path, destination: Path, version: str = "ACAD2018") -> Path:
        self.calls += 1
        destination.write_bytes(Path(source).read_bytes())
        return destination

    dxf_to_dwg = dwg_to_dxf


class DamagedCadCacheTests(IsolatedAppDataTestCase):
    def test_a_damaged_conversion_is_dropped_and_converted_again(self) -> None:
        self.app_data_dir.mkdir(parents=True, exist_ok=True)
        source = self.app_data_dir / "plan.dwg"
        source.write_bytes(DRAWING.read_bytes())
        converter = _Converter()

        def translate(name: str) -> bytes:
            parse_cache.default_parse_cache().clear_memory()  # 和重开软件一样
            SOURCE_STATS_MEMO.clear()
            result = CadTranslationPipeline(
                converter=converter, dxf_cache=CadDxfCache(),
                translator=lambda texts, _glossary, **_kwargs: {text: f"[T]{text}" for text in texts},
            ).translate_file(source, self.app_data_dir / name, options=CadPipelineOptions(target_lang="en"))
            return Path(result.output).read_bytes()

        good = translate("first.dxf")
        self.assertEqual((translate("second.dxf"), converter.calls), (good, 1))  # 对照：缓存在用
        blob = next((self.app_data_dir / "cache" / "parse-v1").rglob("*.dxf"))
        blob.write_bytes(b"\0" * blob.stat().st_size)
        self.assertEqual((translate("third.dxf"), converter.calls), (good, 2))
        self.assertEqual((translate("fourth.dxf"), converter.calls), (good, 2))
