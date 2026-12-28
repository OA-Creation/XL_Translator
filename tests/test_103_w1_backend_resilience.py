"""Item 103 Wave 1 W1 后端静默韧性单元测试（A-01 ~ A-05 + BUG-15）。"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image, ImageDraw

from api.task_manager import ApiTask, RetiredRunner, TranslationTaskManager
from core import tm_manager
from core.engine_dispatcher import (
    TranslationBatchRunStats,
    translate_texts,
    translate_texts_with_sources,
)
from core.language_preflight import TranslationLanguageResult
from core.formats.pdf.pdf_babeldoc_pages import PdfBabelDocPagesMixin
from core.formats.pdf.pdf_routes import KIND_SCAN, ROUTE_IMAGE, classify_page, page_route
from core.formats.pdf.pdf_vector.classify import (
    assess_text_layer_health,
    detect_scan_image_rotation,
    is_garbled_text_layer,
    page_format,
    restore_scan_image,
    straighten_scan_image,
)
from core.strong_retry import StrongRetry
from core.task_history import TaskHistoryStore
from core.task_resources import TaskResourceRegistry
from core.term_session import (
    BatchTermContext,
    DocumentTermMemory,
    TaskTermSession,
    bind_batch_context,
    current_batch_context,
    unbind_batch_context,
)
from core.text_transport import CONTEXT_LENGTH_EXCEEDED, classify_http_error
from core.translation_core import resume_ledger
from core.translation_core.page_flow import PageCoreFlow
from core.translation_core.page_job import PageJob
from core.translation_core.registry import check_registry
from core.translation_core.rules_qa import (
    CODE_CLAUSE_NUMBER,
    CODE_NUMERIC_DECIMAL,
    CODE_UNBALANCED_BRACKETS,
    CODE_UNIT_CONVERSION,
    deterministic_qa_issues,
    self_heal_deterministic_qa,
)
from core.translation_core.user_flow import unlisted_rules
from engines.base_engine import (
    TranslationEngine,
    is_context_length_error,
    is_retryable_engine_error,
    split_oversized_text,
)
from settings import AppSettings
from tests.app_data_isolation import IsolatedAppDataTestCase

# ── A-01：PDF 句级/页级断点续译账本 ───────────────────────────────────────────


class TestA01PdfResumeLedger(IsolatedAppDataTestCase):
    def test_page_core_flow_resumes_from_checkpoint_without_duplicate_calls(self) -> None:
        ledger_path = self.app_data_dir / resume_ledger.LEDGER_NAME
        writer = resume_ledger.LedgerWriter(ledger_path)

        rows_run1 = [
            {"id": "r1", "source_text": "Concrete slab", "model_input": "Concrete slab", "decision": "translate", "origin": "native"},
            {"id": "r2", "source_text": "Steel reinforcement", "model_input": "Steel reinforcement", "decision": "translate", "origin": "native"},
            {"id": "r3", "source_text": "Foundation beam", "model_input": "Foundation beam", "decision": "translate", "origin": "native"},
        ]
        calls_run1: list[list[str]] = []

        def translate_partial(texts: list[str], prompt: str, **extra) -> dict[str, str]:
            calls_run1.append(list(texts))
            # 模拟中途故障：仅前 2 句拿到译文，第 3 句未返回
            mapping = {
                "Concrete slab": "混凝土楼板",
                "Steel reinforcement": "钢筋",
            }
            return {t: mapping[t] for t in texts if t in mapping}

        job1 = PageJob(
            rows=rows_run1,
            to_model=list(rows_run1),
            translate=translate_partial,
            profile_fn=None,
            source_lang="en",
            target_lang="zh",
            resume_writer=writer,
            resume_file="sample.pdf",
            fmt=page_format("en", "zh"),
        )
        PageCoreFlow().translate(job1)
        assert len(calls_run1) >= 1
        assert rows_run1[0]["translation"] == "混凝土楼板"
        assert rows_run1[1]["translation"] == "钢筋"
        assert rows_run1[2]["decision"] == "review"

        # 第二次运行：载入上次账本，只应请求缺失的第 3 句
        replay = resume_ledger.load([ledger_path])
        writer2 = resume_ledger.LedgerWriter(self.app_data_dir / "run2_checkpoint.jsonl")
        rows_run2 = [
            {"id": "r1", "source_text": "Concrete slab", "model_input": "Concrete slab", "decision": "translate", "origin": "native"},
            {"id": "r2", "source_text": "Steel reinforcement", "model_input": "Steel reinforcement", "decision": "translate", "origin": "native"},
            {"id": "r3", "source_text": "Foundation beam", "model_input": "Foundation beam", "decision": "translate", "origin": "native"},
        ]
        calls_run2: list[list[str]] = []

        def translate_remaining(texts: list[str], prompt: str, **extra) -> dict[str, str]:
            calls_run2.append(list(texts))
            return {t: "基础梁" for t in texts}

        job2 = PageJob(
            rows=rows_run2,
            to_model=list(rows_run2),
            translate=translate_remaining,
            profile_fn=None,
            source_lang="en",
            target_lang="zh",
            resume_writer=writer2,
            resume_replay=replay,
            resume_file="sample.pdf",
            fmt=page_format("en", "zh"),
        )
        PageCoreFlow().translate(job2)
        assert calls_run2 == [["Foundation beam"]]
        assert rows_run2[0]["translation"] == "混凝土楼板"
        assert rows_run2[1]["translation"] == "钢筋"
        assert rows_run2[2]["translation"] == "基础梁"

    def test_babeldoc_translate_fn_replays_cached_sentences(self) -> None:
        ledger_path = self.app_data_dir / resume_ledger.LEDGER_NAME
        writer = resume_ledger.LedgerWriter(ledger_path)
        calls: list[str] = []

        class _Host(PdfBabelDocPagesMixin):
            def __init__(self, rw, rr) -> None:
                self._settings = AppSettings()
                self._settings.pdf.target_lang = "zh"
                self._stop_event = threading.Event()
                self._resume_writer = rw
                self._resume_replay = rr
                self._inplace_hooks = SimpleNamespace(
                    chat=lambda sys_p, usr_p: (calls.append(usr_p), "高压开关柜")[1],
                    chat_system_prompt="base",
                    chat_retries=0,
                )

        host1 = _Host(writer, None)
        fn1 = host1._babeldoc_translate_fn()
        assert fn1("plain", "High voltage switchgear") == "高压开关柜"
        assert len(calls) == 1

        replay = resume_ledger.load([ledger_path])
        host2 = _Host(None, replay)
        fn2 = host2._babeldoc_translate_fn()
        assert fn2("plain", "High voltage switchgear") == "高压开关柜"
        # 命中续译账本，零新增模型请求
        assert len(calls) == 1


# ── A-02：同批次跨格式 BatchTermContext 静默术语共享 ───────────────────────────


class _CapturePromptEngine(TranslationEngine):
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.prompts.append(system_prompt)
        return {t: f"译:{t}" for t in texts}

    def chat(self, system: str, user: str) -> str:
        return "{}"


class TestA02BatchTermContext(IsolatedAppDataTestCase):
    def setUp(self) -> None:
        super().setUp()
        tm_manager.init_db()

    def test_batch_term_context_shares_across_formats_without_polluting_tm(self) -> None:
        settings = AppSettings()
        ctx = BatchTermContext(batch_id="batch-1", output_dir="/tmp/out")
        word_file = self.app_data_dir / "spec.docx"
        excel_file = self.app_data_dir / "boq.xlsx"
        cad_file = self.app_data_dir / "plan.dwg"
        bind_batch_context(ctx, task_id="task-word", file_paths=[word_file])
        bind_batch_context(ctx, task_id="task-excel", file_paths=[excel_file])
        bind_batch_context(ctx, task_id="task-cad", file_paths=[cad_file])

        try:
            assert current_batch_context(task_id="task-excel") is ctx
            assert current_batch_context(file_paths=[cad_file]) is ctx

            # Word 任务通过统一用词定下项目术语
            word_session = TaskTermSession(
                settings.tm,
                target_lang="zh",
                smart_mode=True,
                file_paths=[word_file],
                task_id="task-word",
            )
            word_session.resolve({"GIS switchgear installation": {"en-zh"}}, profile="变电站技术规范")
            ctx.publish_term("GIS switchgear", "气体绝缘开关设备", target_lang="zh", note="变电站主设备")

            # Excel 任务在并行启动后再翻译批次，静默继承该术语且随批注入提示词
            excel_session = TaskTermSession(
                settings.tm,
                target_lang="zh",
                smart_mode=True,
                file_paths=[excel_file],
                task_id="task-excel",
            )
            excel_session.resolve({"Supply of GIS switchgear": {"en-zh"}}, profile="工程量清单")
            engine = _CapturePromptEngine()
            wrapped = excel_session.wrap(engine)
            wrapped.translate_batch(["Supply of GIS switchgear"], "zh", "系统提示词", source_lang="en")
            assert any("气体绝缘开关设备" in p for p in engine.prompts)

            # CAD 通过 DocumentTermMemory 也能自动共享同批术语
            cad_memory = DocumentTermMemory(
                settings.tm,
                target_lang="zh",
                lang_pairs=["en-zh"],
                smart_mode=True,
                task_id="task-cad",
            )
            cad_session = cad_memory.open(["GIS switchgear bay"], file_path=cad_file)
            cad_engine = _CapturePromptEngine()
            cad_session.wrap(cad_engine).translate_batch(["GIS switchgear bay"], "zh", "CAD 提示词", source_lang="en")
            assert any("气体绝缘开关设备" in p for p in cad_engine.prompts)

            # 批次继承的术语不得污染永久全局记忆库 tm.db
            excel_session.document_terms = 1
            excel_session.save_document_terms(pair_for_text=lambda _t: "en-zh")
            with tm_manager._get_conn() as conn:
                rows = conn.execute(
                    "SELECT source_text FROM tm_entries WHERE source_text = ?",
                    ("GIS switchgear",),
                ).fetchall()
            assert rows == []
        finally:
            unbind_batch_context(task_id="task-word", file_paths=[word_file])
            unbind_batch_context(task_id="task-excel", file_paths=[excel_file])
            unbind_batch_context(task_id="task-cad", file_paths=[cad_file])
            assert current_batch_context(task_id="task-word") is None
            assert current_batch_context(file_paths=[cad_file]) is None


# ── A-03：上下文超长递归对半拆批与超长单句标点切片 ─────────────────────────────


class _ContextLimitError(RuntimeError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.no_replay = True


class _SizeLimitedEngine(TranslationEngine):
    """超过 ``max_batch_items`` 或 ``max_chars`` 时抛出 HTTP 400/413 上下文超限错误。"""

    def __init__(self, *, max_batch_items: int = 2, max_chars: int = 120, status_code: int = 400) -> None:
        self._max_items = max_batch_items
        self._max_chars = max_chars
        self._status_code = status_code
        self.calls: list[list[str]] = []

    @staticmethod
    def _mock_zh(text: str) -> str:
        import re

        nums = " ".join(re.findall(r"\d+|\{v\d+\}|⟦\d+⟧", text))
        return f"译段({nums})完成" if nums else "译段完成"

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append(list(texts))
        total_chars = sum(len(t) for t in texts)
        if len(texts) > self._max_items or total_chars > self._max_chars:
            raise _ContextLimitError(
                "This model's maximum context length is 4096 tokens (context_length_exceeded).",
                status_code=self._status_code,
            )
        return {t: self._mock_zh(t) for t in texts}

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        self.calls.append(list(texts))
        total_chars = sum(len(t) for t in texts)
        if len(texts) > self._max_items or total_chars > self._max_chars:
            raise _ContextLimitError("prompt is too long: 9000 tokens > 4096 maximum", status_code=self._status_code)
        return [
            TranslationLanguageResult(t, self._mock_zh(t), source_lang="en", target_lang=target_lang, tm_eligible=True)
            for t in texts
        ]


class TestA03ContextLengthSplit(IsolatedAppDataTestCase):
    def test_error_classification_covers_major_providers(self) -> None:
        req = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
        # 413 Payload Too Large
        resp_413 = httpx.Response(413, text="Request Entity Too Large", request=req)
        err_413 = httpx.HTTPStatusError("413", request=req, response=resp_413)
        assert classify_http_error(err_413)[0] == CONTEXT_LENGTH_EXCEEDED
        assert is_context_length_error(err_413)
        assert not is_retryable_engine_error(err_413)

        # OpenAI 400 context_length_exceeded
        resp_oai = httpx.Response(
            400,
            json={"error": {"code": "context_length_exceeded", "message": "maximum context length"}},
            request=req,
        )
        err_oai = httpx.HTTPStatusError("400", request=req, response=resp_oai)
        assert classify_http_error(err_oai)[0] == CONTEXT_LENGTH_EXCEEDED
        assert is_context_length_error(err_oai)

        # Anthropic & Gemini
        assert is_context_length_error(_ContextLimitError("prompt is too long: 210000 tokens > 200000 maximum", 400))
        assert is_context_length_error(_ContextLimitError("The input token count exceeds the maximum number of tokens", 400))
        # 401/429/500 绝不误判
        assert not is_context_length_error(_ContextLimitError("unauthorized", 401))
        assert not is_context_length_error(_ContextLimitError("rate limit exceeded", 429))

    def test_recursive_halving_beyond_default_depth_succeeds(self) -> None:
        # 20 条一批、但引擎每次最多收 1 条，需要递归拆 5 层（大于默认 _MAX_BATCH_SPLIT_DEPTH=3）
        items = [f"Clause item number {i} for test" for i in range(20)]
        engine = _SizeLimitedEngine(max_batch_items=1, max_chars=200, status_code=400)
        stats = TranslationBatchRunStats()
        results = translate_texts(
            items,
            engine,
            target_lang="zh",
            system_prompt="sys",
            batch_size=20,
            concurrency=2,
            source_lang="en",
            stats=stats,
            review=False,
        )
        assert stats.untranslated_count == 0
        for item in items:
            assert results[item] == _SizeLimitedEngine._mock_zh(item)

    def test_oversized_single_paragraph_slices_on_punctuation_and_joins_losslessly(self) -> None:
        long_para = (
            "Section 1 defines the general structural requirements for the bridge deck {v1}. "
            "Section 2 specifies the concrete compressive strength and curing duration. "
            "Section 3 covers reinforcement anchorage length and lap splices ⟦1⟧. "
            "Section 4 mandates quality inspection prior to final handover."
        )
        pieces = split_oversized_text(long_para)
        assert pieces is not None
        left, sep, right = pieces
        assert left + sep + right == long_para
        assert "{v1}" in left or "{v1}" in right
        assert "⟦1⟧" in left or "⟦1⟧" in right

        engine = _SizeLimitedEngine(max_batch_items=1, max_chars=95, status_code=413)
        stats = TranslationBatchRunStats()
        results = translate_texts(
            [long_para],
            engine,
            target_lang="zh",
            system_prompt="sys",
            batch_size=1,
            concurrency=1,
            source_lang="en",
            stats=stats,
            review=False,
        )
        assert stats.untranslated_count == 0
        assert "{v1}" in results[long_para]
        assert "⟦1⟧" in results[long_para]
        assert results[long_para].count("译段(") >= 4

        # 自动源语言路径（translate_texts_with_sources）同样支持单条切片
        engine2 = _SizeLimitedEngine(max_batch_items=1, max_chars=95, status_code=413)
        stats2 = TranslationBatchRunStats()
        res_src = translate_texts_with_sources(
            [long_para],
            engine2,
            target_lang="zh",
            system_prompt="sys",
            batch_size=1,
            concurrency=1,
            stats=stats2,
        )
        assert stats2.untranslated_count == 0
        assert res_src[long_para].source_lang == "en"
        assert res_src[long_para].translation.count("译段(") >= 4


# ── A-04：PDF 伪乱码文本层自动改道 & 旋转扫描页扶正还原 ────────────────────────


class _FakeGarbledFitzPage:
    def __init__(self, text: str, chars: list[tuple[int, ...]]) -> None:
        self._text = text
        self._chars = chars
        self.rect = SimpleNamespace(width=595.0, height=842.0)

    def get_texttrace(self) -> list[dict]:
        return [{"type": 0, "opacity": 1.0, "chars": self._chars}]

    def get_drawings(self) -> list:
        return []

    def get_images(self, full: bool = False) -> list:
        return [(1,)]

    def get_text(self, mode: str = "text"):
        if mode == "words":
            return []
        return self._text


class TestA04PdfGarbledAndRotation(IsolatedAppDataTestCase):
    @patch.dict("os.environ", {"TRANSLATOR_SWITCH_PDF_SCAN_HIDDEN_TEXT": "0"})  # 假页面没有 rect、绘制顺序
    def test_garbled_text_layer_detection_and_reroute(self) -> None:
        # 正常中英法与工程参数文本绝不误判
        assert not is_garbled_text_layer("本工程采用 C30 混凝土，抗压强度 30 MPa，钢筋直径 12 mm。")
        assert not is_garbled_text_layer("Article 4.2: The contractor shall supply 250 mm pipes per ISO 9001.")
        assert not is_garbled_text_layer("Béton armé dosé à 350 kg/m³ pour fondations.")

        # 1) PUA 私用区乱码
        pua_text = "".join(chr(0xE001 + (i % 40)) for i in range(60))
        h_pua = assess_text_layer_health(pua_text)
        assert h_pua.is_garbled and h_pua.reason == "pua_overflow"

        # 2) 控制字符乱码
        ctrl_text = "\x01\x02\x03\x04\x05\x06\x07\x08" * 5 + "abc"
        h_ctrl = assess_text_layer_health(ctrl_text)
        assert h_ctrl.is_garbled and h_ctrl.reason == "control_garbage"

        # 3) CID / 缺失 ToUnicode
        cid_text = "(cid:12)(cid:45)(cid:88)(cid:99)(cid:102)"
        h_cid = assess_text_layer_health(cid_text)
        assert h_cid.is_garbled and h_cid.reason == "cid_unmapped"

        # 4) classify_page 将伪乱码文本页自动判定为 KIND_SCAN -> ROUTE_IMAGE
        fake_page = _FakeGarbledFitzPage(pua_text, [(0xE001 + (i % 30),) for i in range(60)])
        kind = classify_page(fake_page, 1, oversized=False)
        assert kind.kind == KIND_SCAN
        assert kind.garbled_text_layer is True
        pdf_settings = SimpleNamespace(translation_route="auto", target_lang="zh")
        assert page_route(pdf_settings, oversized_a3=False, oversized=False, page_kind=kind.kind) == ROUTE_IMAGE

    def test_scan_rotation_straighten_and_restore_roundtrip(self) -> None:
        # 构造非对称测试图（宽 120 × 高 80，左上角红色标记块），验证 90/180/270 扶正再还原像素完全一致
        orig = Image.new("RGB", (120, 80), (255, 255, 255))
        draw = ImageDraw.Draw(orig)
        draw.rectangle([5, 5, 25, 20], fill=(220, 30, 30))

        for angle in (90, 180, 270):
            upright = straighten_scan_image(orig, angle)
            if angle in (90, 270):
                assert upright.size == (80, 120)
            else:
                assert upright.size == (120, 80)
            restored = restore_scan_image(upright, angle)
            assert restored.size == orig.size
            assert restored.tobytes() == orig.tobytes()

        # 本地 OCR 方向探测器：在 90° 扶正后返回高置信水平行时，准确检出 rotation_cw=90
        def fake_ocr(img: Image.Image) -> list[dict]:
            if img.size == (80, 120):
                return [
                    {"source_text": "Structural design note", "ocr_score": 0.96, "display_box": [10, 10, 70, 22]},
                    {"source_text": "Concrete grade C35", "ocr_score": 0.95, "display_box": [10, 30, 70, 42]},
                    {"source_text": "Foundation plan", "ocr_score": 0.94, "display_box": [10, 50, 70, 62]},
                ]
            return [{"source_text": "x", "ocr_score": 0.25, "display_box": [10, 10, 18, 60]}]

        assert detect_scan_image_rotation(orig, ocr_reader=fake_ocr) == 90


# ── A-05：统一确定性 QA 与 STRONG_LAST_RETRY 自愈 ─────────────────────────────


class _QaPrimaryEngine(TranslationEngine):
    def __init__(self) -> None:
        self.calls: list[str] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append(system_prompt)
        # 常规模型重试一次依然把 mm 换算成 inches（迫使进入 STRONG_LAST_RETRY）
        return {t: "3.2.1 梁高 9.84 inches，压力 125.0 MPa（未闭合" for t in texts}


class _QaStrongEngine(TranslationEngine):
    def __init__(self, *, fix: bool = True) -> None:
        self.fix = fix
        self.calls: list[str] = []

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        self.calls.append(system_prompt)
        if self.fix:
            return {t: "3.2.1 梁高 250 mm，压力 12.50 MPa（标准值）" for t in texts}
        return {t: "3.2.1 梁高 9.84 inches，压力 125.0 MPa（未闭合" for t in texts}


class TestA05DeterministicQaAndSelfHeal(IsolatedAppDataTestCase):
    def test_registry_and_user_flow_remain_consistent(self) -> None:
        assert check_registry() == []
        assert unlisted_rules() == []

    def test_deterministic_qa_rules_cover_numbers_units_brackets_clauses(self) -> None:
        # 1. 小数点移位
        issues_dec = deterministic_qa_issues("Pressure is 12.50 MPa.", "压力为 125.0 MPa。", target_lang="zh")
        assert any(i.code == CODE_NUMERIC_DECIMAL for i in issues_dec)
        # 合法本地化小数逗号放行
        assert deterministic_qa_issues("Pressure is 12.50 MPa.", "La pression est de 12,50 MPa.", target_lang="fr") == []

        # 2. 工程物理单位禁换算
        issues_unit = deterministic_qa_issues("Pipe diameter 250 mm, load 50 kN.", "管径 9.84 inches，荷载 11240 lbf。", target_lang="zh")
        assert any(i.code == CODE_UNIT_CONVERSION for i in issues_unit)
        assert deterministic_qa_issues("Pipe diameter 250 mm, load 50 kN.", "管径 250 毫米，荷载 50 kN。", target_lang="zh") == []

        # 3. 成对括号守恒（放行列表标号 `1)`）
        issues_br = deterministic_qa_issues("Section (200×200 mm) required.", "需要截面（200×200 mm。", target_lang="zh")
        assert any(i.code == CODE_UNBALANCED_BRACKETS for i in issues_br)
        assert deterministic_qa_issues("1) First requirement (strict).", "1) 第一项要求（严格）。", target_lang="zh") == []

        # 4. 条款序号守恒
        issues_cl = deterministic_qa_issues("3.2.1 Scope of work under Article 12.", "范围说明。", target_lang="zh")
        assert any(i.code == CODE_CLAUSE_NUMBER for i in issues_cl)
        assert deterministic_qa_issues("Article 12 applies.", "第十二条适用。", target_lang="zh") == []

    def test_self_heal_uses_strong_last_retry_and_flags_unresolved(self) -> None:
        src = "3.2.1 Beam depth 250 mm, pressure 12.50 MPa (standard)."
        bad_initial = "梁高 9.84 inches，压力 125.0 MPa（标准"

        # 场景 A：常规模型重译失败后，STRONG_LAST_RETRY 强模型自愈通过
        primary = _QaPrimaryEngine()
        strong_ok = _QaStrongEngine(fix=True)
        strong_retry = StrongRetry(lambda: strong_ok, model="strong-cleaner-v1")
        healed = self_heal_deterministic_qa(
            {src: bad_initial},
            target_lang="zh",
            source_lang="en",
            engine=primary,
            strong_retry=strong_retry,
            system_prompt="base",
            max_attempts=2,
        )
        assert healed.strong_retry_used == 1
        assert healed.fixed[src] == "3.2.1 梁高 250 mm，压力 12.50 MPa（标准值）"
        assert healed.flagged == {}
        assert any("上一次的译文没有通过检查" in p for p in strong_ok.calls)

        # 场景 B：强模型仍未修好时才标需复核
        strong_fail = _QaStrongEngine(fix=False)
        strong_retry_fail = StrongRetry(lambda: strong_fail, model="strong-cleaner-v1")
        unresolved = self_heal_deterministic_qa(
            {src: bad_initial},
            target_lang="zh",
            source_lang="en",
            engine=_QaPrimaryEngine(),
            strong_retry=strong_retry_fail,
            system_prompt="base",
            max_attempts=2,
        )
        assert unresolved.fixed == {}
        assert src in unresolved.flagged
        assert unresolved.strong_retry_used == 1

    def test_self_heal_strong_retry_only_on_final_round_of_two_or_more(self) -> None:
        """core.strong_retry 说明：只有 1 轮时不换模型；至少 2 轮时只在最后一轮换。"""
        src = "3.2.1 Beam depth 250 mm, pressure 12.50 MPa (standard)."
        bad_initial = "梁高 9.84 inches，压力 125.0 MPa（标准"

        # 只有 1 轮：翻译模型自己带着意见改，不换清洗模型
        primary_one = _QaPrimaryEngine()
        strong_one = _QaStrongEngine(fix=True)
        one_round = self_heal_deterministic_qa(
            {src: bad_initial},
            target_lang="zh",
            source_lang="en",
            engine=primary_one,
            strong_retry=StrongRetry(lambda: strong_one, model="strong-cleaner-v1"),
            system_prompt="base",
            max_attempts=1,
        )
        assert one_round.strong_retry_used == 0
        assert strong_one.calls == []
        assert len(primary_one.calls) == 1
        assert src in one_round.flagged

        # 3 轮：前两轮翻译模型，第 3 轮才换清洗模型
        primary_three = _QaPrimaryEngine()
        strong_three = _QaStrongEngine(fix=True)
        three_rounds = self_heal_deterministic_qa(
            {src: bad_initial},
            target_lang="zh",
            source_lang="en",
            engine=primary_three,
            strong_retry=StrongRetry(lambda: strong_three, model="strong-cleaner-v1"),
            system_prompt="base",
            max_attempts=3,
        )
        assert len(primary_three.calls) == 2
        assert len(strong_three.calls) == 1
        assert three_rounds.strong_retry_used == 1
        assert three_rounds.fixed[src] == "3.2.1 梁高 250 mm，压力 12.50 MPa（标准值）"


# ── BUG-15：任务列表 active/recent 去重 & 慢任务取消快速响应 ───────────────────


class _SlowBlockingEngine(TranslationEngine):
    def __init__(self, delay_sec: float = 5.0) -> None:
        self._delay = delay_sec

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        time.sleep(self._delay)
        return {t: f"译:{t}" for t in texts}


class TestBug15TaskListDedupAndFastCancel(IsolatedAppDataTestCase):
    def test_list_tasks_never_duplicates_task_id_across_active_and_recent(self) -> None:
        history = TaskHistoryStore(self.app_data_dir / "task_history.json")
        manager = TranslationTaskManager(registry=TaskResourceRegistry(), history_store=history)
        tid = "5afb43196e66452eadafd221b2defc6b"
        now = time.time()
        # 模拟运行中任务已同时写入 history（与状态切换瞬间竞态落盘到 _pending_history）
        history.upsert(
            {
                "task_id": tid,
                "surface": "word",
                "state": "running",
                "terminal": False,
                "updated_at": now,
                "created_at": now,
            }
        )
        history.upsert(
            {
                "task_id": "finished-task-001",
                "surface": "excel",
                "state": "done",
                "terminal": True,
                "updated_at": now - 10,
                "created_at": now - 20,
            }
        )
        with manager._pending_history_lock:
            manager._pending_history[tid] = {
                "task_id": tid,
                "surface": "word",
                "state": "stopped",
                "terminal": True,
                "updated_at": now + 1,
                "created_at": now,
            }
        lease = manager._registry.reserve_task(
            owner_key=tid,
            owner_label="Word",
            task_type="word",
            group_capacities={("test", "k"): 1},
        ).lease
        assert lease is not None
        task = ApiTask(
            task_id=tid,
            surface="word",
            source_path="/tmp/doc.docx",
            source_label="doc.docx",
            runner=RetiredRunner(),
            lease=lease,
            created_at=now,
            state="running",
            terminal=False,
        )
        with manager._lock:
            manager._tasks[tid] = task

        snapshot = manager.list_tasks()
        active_ids = [item["task_id"] for item in snapshot["active"]]
        recent_ids = [item["task_id"] for item in snapshot["recent"]]
        assert tid in active_ids
        assert tid not in recent_ids
        assert set(active_ids).isdisjoint(set(recent_ids))
        assert "finished-task-001" in recent_ids

        # stop_task 立即切换为 stopping 状态
        stopped_status = manager.stop_task(tid)
        assert stopped_status["state"] == "stopping"
        lease.release()

    def test_slow_request_cancellation_exits_promptly(self) -> None:
        stop_event = threading.Event()
        engine = _SlowBlockingEngine(delay_sec=4.0)
        stats = TranslationBatchRunStats()

        def trigger_stop() -> None:
            time.sleep(0.15)
            stop_event.set()

        t = threading.Thread(target=trigger_stop, daemon=True)
        t.start()
        started = time.monotonic()
        with patch("core.engine_dispatcher._backoff_sleep", lambda *a, **k: None):
            results = translate_texts(
                ["Slow sentence 1", "Slow sentence 2"],
                engine,
                target_lang="zh",
                system_prompt="sys",
                batch_size=1,
                concurrency=2,
                source_lang="en",
                should_stop=stop_event.is_set,
                stats=stats,
                review=False,
            )
        elapsed = time.monotonic() - started
        # 必须在 1 秒内中断返回，不能傻等 4 秒慢请求结束
        assert elapsed < 1.2, f"慢任务取消响应过慢：{elapsed:.2f}s"
        assert stats.stopped_sources == {"Slow sentence 1", "Slow sentence 2"}
        assert results["Slow sentence 1"] == "Slow sentence 1"
