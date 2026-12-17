"""段落重排（BabelDOC）：一键安装、翻译子进程、逐页检查、接进 PDF「按页自动选择」、扩展页「PDF 组件」大类。

BabelDOC 和它几百兆的字体、版面模型不在测试环境里：子进程换成一个按同样协议回话的假程序，
安装换成假的下载源。真下载、真排版由 scripts/component_install_smoke.py 在 macOS / Windows 上跑，
真模型翻真样例在 Mac 上验证。
"""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import textwrap
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from core.formats.pdf import babeldoc_component as component
from core.formats.pdf import babeldoc_component_install as installer
from core.component_download import RemoteFile

ROOT = Path(__file__).resolve().parents[1]



@pytest.fixture(autouse=True)
def _layout_pages_follow_the_old_route(monkeypatch):
    """这些测试量的是文字页的段落重排 / Word 路线本身；版式页先原位替换另有测试（tests/test_pdf_layout_first.py）。
    合成的单行页正文占比不到 12%，算版式页，这里让它们照旧先走段落重排。"""
    monkeypatch.setattr("core.formats.pdf.pdf_routes.layout_inplace_first", lambda _settings: False)


@pytest.fixture
def hermetic(monkeypatch, tmp_path):
    monkeypatch.setenv("TRANSLATOR_APP_DATA_DIR", str(tmp_path / "app-data"))
    numpy_site = tmp_path / "pdf-component" / "site-packages"
    numpy_site.mkdir(parents=True)
    monkeypatch.setattr(component, "numpy_site_dir", lambda: numpy_site)
    return tmp_path


# ── 小工具 ────────────────────────────────────────────────────────────────


def test_page_ranges_use_babeldoc_notation():
    assert component.page_ranges([7, 1, 2, 3, 3]) == "1-3,7"
    assert component.page_ranges([5]) == "5"
    assert component.page_ranges([2, 4, 5, 6, 9, 10]) == "2,4-6,9-10"
    assert component.page_ranges([]) == ""


def test_language_codes_pick_the_right_font_family():
    # BabelDOC 按代码里的 CN / TW / HK / KR 选字体：只写 zh、ko 会落到西文字体
    assert component.babeldoc_lang("zh") == "zh-CN"
    assert component.babeldoc_lang("zh_hans") == "zh-CN"
    assert component.babeldoc_lang("zh-TW") == "zh-TW"
    assert component.babeldoc_lang("zh-Hant") == "zh-TW"
    assert component.babeldoc_lang("zh-HK") == "zh-HK"
    assert component.babeldoc_lang("ko") == "ko-KR"
    assert component.babeldoc_lang("ja") == "ja"
    assert component.babeldoc_lang("fr") == "fr"
    assert component.babeldoc_lang("") == "en"
    assert component.babeldoc_lang("auto") == "en"


def test_literal_rules_name_the_values_models_like_to_rewrite():
    for word in ("number", "date", "code", "country", "14/6/24", "NLD"):
        assert word in component.LITERAL_RULES


# ── 一键安装 ──────────────────────────────────────────────────────────────


def _wheel(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _remote(name: str, data: bytes, sha256: str | None = None) -> RemoteFile:
    return RemoteFile(name, (f"https://primary.test/{name}", f"https://mirror.test/{name}"),
                      len(data), sha256 or hashlib.sha256(data).hexdigest())


def _fake_sources(monkeypatch, *, model_hash: str | None = None, runtime: bytes | None = None) -> list[str]:
    """假的 PyPI 和资源下载源；返回收到的请求地址。"""
    wheels = {
        "babeldoc-test.whl": _wheel({"babeldoc/__init__.py": b"__version__ = '0.7.1'\n",
                                     "babeldoc-0.7.1.dist-info/LICENSE": b"AGPL-3.0"}),
        "dependency-test.whl": _wheel({"dependency/__init__.py": b""}),
    }
    font, model = b"font bytes", b"layout model bytes"
    wheel_files = tuple(_remote(name, data) for name, data in wheels.items())
    runtime_files: tuple[RemoteFile, ...] = ()
    if runtime is not None:
        from tests.test_ocr_component import _conda

        wheels["vc14_runtime-test.conda"] = _conda({name: runtime + name.encode() for name in installer.WINDOWS_RUNTIME})
        runtime_files = (_remote("vc14_runtime-test.conda", wheels["vc14_runtime-test.conda"]),)
    assets = [("fonts", _remote("SourceHanSans.ttf", font)),
              ("models", _remote("doclayout.onnx", model, model_hash))]
    monkeypatch.setattr(installer, "wheel_files", lambda: wheel_files)
    monkeypatch.setattr(installer, "runtime_files", lambda: runtime_files)
    monkeypatch.setattr(installer, "asset_files", lambda: assets)
    routes = {f"https://primary.test/{name}": data for name, data in wheels.items()}
    routes["https://primary.test/SourceHanSans.ttf"] = font
    routes["https://primary.test/doclayout.onnx"] = model
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        value = routes.get(str(request.url))
        return httpx.Response(200, content=value) if value is not None else httpx.Response(404)

    monkeypatch.setattr(installer, "_http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    return seen


def test_install_unpacks_checks_and_records_the_component(hermetic, monkeypatch):
    _fake_sources(monkeypatch)
    probes: list[tuple[Path, Path, Path]] = []

    def probe(site_dir, home, numpy_site):
        probes.append((site_dir, home, numpy_site))
        return True, "0.7.1", ""

    monkeypatch.setattr(component, "probe_in_subprocess", probe)
    phases: list[str] = []
    info = installer.install(progress=lambda phase, done, total: phases.append(phase))
    assert info["installed"] is True and info["babeldoc"] == "0.7.1" and info["outdated"] is False
    site_dir, home = installer.installed_dirs()
    assert (site_dir / "babeldoc" / "__init__.py").is_file()
    # 字体、模型放在 BabelDOC 找它们的地方：HOME/.cache/babeldoc/<子目录>/
    assert (home / ".cache" / "babeldoc" / "fonts" / "SourceHanSans.ttf").read_bytes() == b"font bytes"
    assert (home / ".cache" / "babeldoc" / "models" / "doclayout.onnx").is_file()
    assert probes == [(site_dir, home, component.numpy_site_dir())]
    assert phases[0] == "download" and phases[-1] == "done" and "verify" in phases
    assert not (installer.component_root() / ".downloads").exists()
    assert component.component_paths() == (site_dir, home, component.numpy_site_dir())

    again = installer.install()
    assert again["path"] != info["path"] and not Path(info["path"]).exists()
    installer.uninstall()
    assert installer.installed_dirs() is None and component.component_paths() is None


def test_a_failed_trial_run_keeps_the_downloads_for_the_retry(hermetic, monkeypatch):
    seen = _fake_sources(monkeypatch)
    monkeypatch.setattr(component, "probe_in_subprocess", lambda *args: (False, "", "ImportError: boom"))
    with pytest.raises(installer.ComponentInstallError, match="无法在本机运行"):
        installer.install()
    assert installer.installed_dirs() is None
    assert [path for path in installer.component_root().iterdir() if path.name != ".downloads"] == []
    first = len(seen)
    # 重试：已核对过的 wheel 和几百兆的资源都不再下载
    monkeypatch.setattr(component, "probe_in_subprocess", lambda *args: (True, "0.7.1", ""))
    installer.install()
    assert len(seen) == first
    assert installer.installed_dirs() is not None


def test_a_file_that_does_not_match_leaves_nothing_behind(hermetic, monkeypatch):
    _fake_sources(monkeypatch, model_hash="0" * 64)
    monkeypatch.setattr(component, "probe_in_subprocess", lambda *args: (True, "0.7.1", ""))
    with pytest.raises(installer.ComponentInstallError):
        installer.install()
    assert installer.installed_dirs() is None
    assert not list(installer.component_root().glob(f"{installer.MANIFEST_VERSION}-*"))


def test_windows_gets_the_vc_runtime_next_to_onnxruntime(hermetic, monkeypatch):
    # 版面模型靠 ONNX Runtime 跑；Windows 上它要的 VC++ 运行库和文字识别组件一样放进 onnxruntime/capi。
    _fake_sources(monkeypatch, runtime=b"runtime:")
    monkeypatch.setattr(component, "probe_in_subprocess", lambda *args: (True, "0.7.1", ""))
    installer.install()
    site_dir, _home = installer.installed_dirs()
    for name in installer.WINDOWS_RUNTIME:
        assert (site_dir / "onnxruntime" / "capi" / name).read_bytes() == b"runtime:" + name.encode()


def test_only_windows_downloads_the_vc_runtime(monkeypatch):
    monkeypatch.setattr(installer, "platform_key", lambda: "windows-x64")
    assert installer.runtime_files() == (installer.WINDOWS_RUNTIME_PACKAGE,)
    assert installer.WINDOWS_RUNTIME_PACKAGE in installer.manifest_files()
    for key in ("macos-arm64", "linux-x64"):
        monkeypatch.setattr(installer, "platform_key", lambda key=key: key)
        assert installer.runtime_files() == ()


def test_install_needs_the_pdf_component(hermetic, monkeypatch):
    _fake_sources(monkeypatch)
    monkeypatch.setattr(component, "numpy_site_dir", lambda: None)
    with pytest.raises(installer.ComponentInstallError, match="PDF 处理组件"):
        installer.install()


def test_install_reports_unsupported_platforms(hermetic, monkeypatch):
    monkeypatch.setattr(installer, "wheel_files", lambda: ())
    assert installer.manifest_files() == () and installer.download_size() == 0
    with pytest.raises(installer.ComponentInstallError, match="不支持"):
        installer.install()


def test_not_enough_disk_space_is_said_before_downloading(hermetic, monkeypatch):
    seen = _fake_sources(monkeypatch)
    monkeypatch.setattr(installer.shutil, "disk_usage", lambda _path: type("U", (), {"free": 10})())
    with pytest.raises(installer.ComponentInstallError, match="磁盘空间不足"):
        installer.install()
    assert seen == []


def test_installed_record_cannot_point_outside_the_component_folder(hermetic):
    installer._write_record({"version": installer.MANIFEST_VERSION, "dir": "../elsewhere"})
    assert installer.installed_dirs() is None
    assert installer.installed_info()["installed"] is False


def test_manifest_pins_every_platform_we_ship():
    from core.formats.pdf.babeldoc_component_manifest import ASSETS, BABELDOC_VERSION, WHEELS
    from scripts import babeldoc_component_manifest as generator

    # 版本号只写在生成脚本里一处（每周自动升级 PR 只改那里），清单要和它一致
    assert BABELDOC_VERSION == generator.BABELDOC_VERSION
    assert set(WHEELS) == {"macos-arm64", "windows-x64", "linux-x64"}
    for key, files in WHEELS.items():
        names = [item.name.lower() for item in files]
        assert sum(name.startswith(f"babeldoc-{BABELDOC_VERSION}-") for name in names) == 1, key
        # NumPy、OpenCV、PyMuPDF 用「PDF 处理组件」里的那份，不再下载
        assert not [name for name in names if name.startswith(("numpy-", "opencv", "pymupdf-"))], key
        for item in files:
            assert item.size > 0 and len(item.sha256) == 64 and item.urls, item.name
    assert len(ASSETS) == 182
    by_name = {name: (size, sha) for _folder, name, size, sha, _sha3, _urls in ASSETS}
    model = [name for name in by_name if name.endswith(".onnx")]
    assert model and by_name[model[0]] == (
        75324598, "fece9af02f618b603ff7921ccec6861d13e7e1f9830e091dfb7e8ad9311e5b21")


def test_download_size_is_about_five_hundred_megabytes(monkeypatch):
    monkeypatch.setattr(installer, "platform_key", lambda: "macos-arm64")
    assert 420 * 1024 ** 2 < installer.download_size() < 560 * 1024 ** 2


# ── 翻译子进程 ─────────────────────────────────────────────────────────────


def test_worker_stops_reading_babeldoc_events_at_finish():
    # BabelDOC 发出 finish 后，事件流要过一会儿才结束；这时再要下一个事件会一直等下去
    # （GitHub 上 macOS、Windows 真装时试排就卡在这里，十分钟超时）。
    import asyncio

    class Sent:
        def __init__(self):
            self.messages = []

        def send(self, message):
            self.messages.append(message)

    async def events():
        yield {"type": "progress_update", "stage": "Parse", "overall_progress": 10.0}
        yield {"type": "progress_end", "stage": "Typesetting", "overall_progress": 100.0}
        yield {"type": "finish", "translate_result": "result"}
        await asyncio.Event().wait()  # 不会再有事件，也不结束

    async def run(sent):
        return await asyncio.wait_for(component._consume(events(), sent), timeout=5)

    sent = Sent()
    assert asyncio.run(run(sent)) == "result"
    assert [message["progress"] for message in sent.messages] == [10.0, 100.0]


def test_worker_reports_babeldoc_errors():
    import asyncio

    async def events():
        yield {"type": "error", "error": "layout model failed"}

    with pytest.raises(RuntimeError, match="layout model failed"):
        asyncio.run(component._consume(events(), type("P", (), {"send": lambda self, message: None})()))


# 与 core.babeldoc_component.worker_main 同一套协议的假 BabelDOC。custom_prompt 决定它怎么表现：
# crash（报完版本就退出）、error（报错）、hang（不回话，等着被停）。
_FAKE_WORKER = textwrap.dedent('''
    import json, sys, time
    from pathlib import Path
    job = json.loads(Path(sys.argv[-1]).read_text(encoding="utf-8"))
    mode = job.get("custom_prompt") or ""
    def send(message):
        sys.stdout.write(json.dumps(message) + "\\n"); sys.stdout.flush()
    print("native library banner")  # 不是 JSON 的行要跳过
    send({"ready": True, "version": "0.7.1-test"})
    if mode == "crash":
        sys.exit(3)
    if mode == "error":
        print("Traceback: layout model failed", file=sys.stderr)
        send({"error": "RuntimeError: layout failed"}); sys.exit(1)
    if mode == "hang":
        time.sleep(60); sys.exit(0)
    for index, text in enumerate(["Hello", "World"]):
        send({"call": {"id": index, "kind": "llm", "text": text}})
    send({"progress": 50.0})
    answers = {}
    for _ in range(2):
        reply = json.loads(sys.stdin.readline())
        answers[reply["id"]] = reply.get("text") or "ERR:" + str(reply.get("error"))
    out = Path(job["output_dir"]); out.mkdir(parents=True, exist_ok=True)
    mono = out / "source.no_watermark.zh-CN.mono.pdf"
    mono.write_text(json.dumps({"answers": answers, "job": job}), encoding="utf-8")
    send({"progress": 100.0})
    send({"done": {"mono": str(mono), "version": "0.7.1-test"}})
''')


@pytest.fixture
def fake_worker(hermetic, monkeypatch):
    script = hermetic / "fake_babeldoc.py"
    script.write_text(_FAKE_WORKER, encoding="utf-8")
    calls: list[list[str]] = []

    def command(*args: str) -> list[str]:
        calls.append(list(args))
        return [sys.executable, str(script), *args]

    monkeypatch.setattr(component, "_sidecar_command", command)
    paths = (hermetic / "bd-site", hermetic / "bd-home", hermetic / "numpy-site")
    return calls, paths


def _translate(kind: str, text: str) -> str:
    if text == "World":
        raise RuntimeError("model said no")
    return f"{kind}:{text.upper()}"


_PIPES_CHILD = textwrap.dedent('''
    import json, multiprocessing, os, stat, sys
    sys.path.insert(0, sys.argv[1])
    from core.formats.pdf.babeldoc_component import _Calls, _Protocol

    def child(queue):
        # BabelDOC 写 PDF 时另开的进程接过的标准输入，不能是收回话的管道。
        queue.put(stat.S_ISFIFO(os.fstat(0).st_mode))

    if __name__ == "__main__":
        protocol = _Protocol()
        calls = _Calls(protocol)
        print("library noise")  # 进 stderr，不混进回话通道
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        process = context.Process(target=child, args=(queue,))
        process.start()
        child_stdin_is_pipe = queue.get(timeout=60)
        process.join(60)
        text = calls.call("llm", "hello")
        protocol.send({"done": {"text": text, "child_stdin_is_pipe": child_stdin_is_pipe}})
''')


def test_worker_pipes_stay_private_to_the_worker(tmp_path):
    script = tmp_path / "pipes_child.py"
    script.write_text(_PIPES_CHILD, encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(script), str(ROOT)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stdin is not None
    call = json.loads(proc.stdout.readline())["call"]
    assert call["kind"] == "llm" and call["text"] == "hello"
    proc.stdin.write((json.dumps({"id": call["id"], "text": "你好"}) + "\n").encode("utf-8"))
    proc.stdin.flush()
    done = json.loads(proc.stdout.readline())["done"]
    proc.stdin.close()
    assert proc.stderr is not None
    err = proc.stderr.read()
    proc.wait(timeout=60)
    assert done == {"text": "你好", "child_stdin_is_pipe": False}
    assert b"library noise" in err


def test_translation_requests_go_through_our_engine(fake_worker, tmp_path):
    calls, paths = fake_worker
    progress: list[float] = []
    result = component.translate_pdf(
        tmp_path / "source.pdf", tmp_path / "work", pages=[5, 1, 2], lang_in="en", lang_out="zh",
        translate=_translate, workers=2, custom_prompt="Copy numbers.", glossary=[("passport", "护照")],
        progress=progress.append, paths=paths,
    )
    assert result.ok and result.version == "0.7.1-test", result
    assert result.requests == 2 and result.failed_requests == 1
    written = json.loads(Path(result.output_pdf).read_text(encoding="utf-8"))
    assert written["answers"] == {"0": "llm:HELLO", "1": "ERR:model said no"}
    job = written["job"]
    assert job["pages"] == "1-2,5" and job["lang_in"] == "en" and job["lang_out"] == "zh-CN"
    assert job["site_dirs"] == [str(paths[2]), str(paths[0])]  # NumPy 在前，组件目录接在后面
    assert job["home"] == str(paths[1]) and job["glossary"] == [["passport", "护照"]]
    assert job["custom_prompt"] == "Copy numbers." and job["workers"] == 2
    assert progress == [50.0, 100.0]
    assert calls == [[component.WORKER_FLAG, str(tmp_path / "work" / "job.json")]]


@pytest.mark.parametrize(("mode", "message"), [
    ("crash", "段落重排组件意外退出"),
    ("error", "段落重排组件处理这份文件时出错"),
])
def test_a_failing_worker_is_one_sentence_for_the_user(fake_worker, tmp_path, mode, message):
    _calls, paths = fake_worker
    result = component.translate_pdf(tmp_path / "source.pdf", tmp_path / "work", pages=[1], lang_in="en",
                                     lang_out="zh", translate=_translate, custom_prompt=mode, paths=paths)
    assert not result.ok and result.error == message and not result.stopped
    if mode == "error":
        assert "layout failed" in result.detail


def test_stopping_the_task_ends_the_worker(fake_worker, tmp_path):
    _calls, paths = fake_worker
    started = time.monotonic()
    stop = threading.Event()
    threading.Timer(1.0, stop.set).start()
    result = component.translate_pdf(tmp_path / "source.pdf", tmp_path / "work", pages=[1], lang_in="en",
                                     lang_out="zh", translate=_translate, custom_prompt="hang", paths=paths,
                                     should_stop=stop.is_set)
    assert result.stopped and not result.ok
    assert time.monotonic() - started < 20


def test_without_the_component_nothing_starts(hermetic, tmp_path):
    result = component.translate_pdf(tmp_path / "source.pdf", tmp_path / "work", pages=[1], lang_in="en",
                                     lang_out="zh", translate=_translate)
    assert not result.ok and result.error == "未安装「段落重排组件」"


def test_the_worker_entry_is_wired_into_the_sidecar():
    text = (ROOT / "scripts" / "launch_sidecar.py").read_text(encoding="utf-8")
    assert component.WORKER_FLAG in text and "babeldoc_component" in text
    # BabelDOC 排版时用 multiprocessing：打包后的程序要先认出自己是子进程
    assert "freeze_support()" in text


# ── 逐页检查 ──────────────────────────────────────────────────────────────

fitz = pytest.importorskip("fitz")

SOURCE_LINES = [
    "The applicant must present a valid passport before 14/6/24 at the counter.",
    "Section 3 describes how records dated 20120826 are kept and checked.",
]
GOOD_LINES = ["申请人必须在 14/6/24 之前到柜台出示有效护照。", "第 3 节说明日期为 20120826 的记录如何保存和核对。"]


def _pdf(path: Path, pages: list[list[tuple[str, float]]]) -> Path:
    doc = fitz.open()
    for lines in pages:
        page = doc.new_page(width=595, height=842)
        y = 80.0
        for text, size in lines:
            cjk = any("一" <= ch <= "鿿" for ch in text)
            page.insert_text((50, y), text, fontsize=size, fontname="china-s" if cjk else "helv")
            y += max(size, 10) * 2
    doc.save(path)
    return path


def _check(tmp_path: Path, source: list[list[tuple[str, float]]], output: list[list[tuple[str, float]]],
           pages: list[int] | None = None):
    from core.formats.pdf.pdf_babeldoc_check import check_pages

    src = _pdf(tmp_path / "source.pdf", source)
    out = _pdf(tmp_path / "output.pdf", output)
    return check_pages(src, out, pages or list(range(1, len(source) + 1)), target_lang="zh")


def _lines(texts, size=10.0):
    return [(text, size) for text in texts]


def test_a_well_translated_page_passes(tmp_path):
    verdict = _check(tmp_path, [_lines(SOURCE_LINES)], [_lines(GOOD_LINES)])[1]
    assert verdict.ok, verdict


def test_each_problem_has_its_own_reason(tmp_path):
    from core.formats.pdf import pdf_babeldoc_check as check

    cases = {
        check.REASON_UNTRANSLATED: _lines(SOURCE_LINES),
        check.REASON_NUMBERS: _lines(["申请人必须在 2024年6月14日 之前到柜台出示有效护照。", "第三节说明这些记录如何保存和核对。"]),
        check.REASON_TINY: _lines(GOOD_LINES, size=3.0),
        check.REASON_MARKUP: _lines([GOOD_LINES[0] + " <style id='1'>", GOOD_LINES[1]]),
    }
    for reason, output in cases.items():
        verdict = _check(tmp_path, [_lines(SOURCE_LINES)], [output])[1]
        assert reason in verdict.reasons, (reason, verdict)
        assert verdict.details


def test_one_lost_digit_is_enough_to_send_the_page_back(tmp_path):
    # ICAO 第 19 页：表题「Table 6.」整个没了，只少一个数字，原来放过了
    from core.formats.pdf.pdf_babeldoc_check import REASON_NUMBERS

    source = _lines(["Table 6. READ BINARY Command Format When Offset is Greater than 32 767 Bytes"])
    lost = _check(tmp_path, [source], [_lines(["偏移量大于 32 767 字节时的 READ BINARY 命令格式"])])[1]
    assert REASON_NUMBERS in lost.reasons and "numbers lost ['6']" in lost.details[0]
    kept = _check(tmp_path, [source], [_lines(["表 6. 偏移量大于 32 767 字节时的 READ BINARY 命令格式"])])[1]
    assert kept.ok, kept
    # 多出一个（「two」写成了「2」）还放行
    one_more = _check(tmp_path, [_lines(["Use two keys for table 6."])], [_lines(["表 6 使用 2 把钥匙。"])])[1]
    assert one_more.ok, one_more


def test_numbers_glued_together_send_the_page_back(tmp_path):
    # 讲义目录：几行并成一行，页码 3 和下一节编号 1.2 粘成「31.2」，数字字符一个没少
    from core.formats.pdf.pdf_babeldoc_check import REASON_NUMBERS

    source = _lines(["1.1 The maximum-matching problem 3", "1.2 A naive approach 5"])
    glued = _check(tmp_path, [source], [_lines(["1.1 最大匹配问题 .31.2 朴素方法 .5"])])[1]
    assert REASON_NUMBERS in glued.reasons, glued
    kept = _check(tmp_path, [source], [_lines(["1.1 最大匹配问题 3", "1.2 朴素方法 5"])])[1]
    assert kept.ok, kept
    # ICAO 第 102 页：「(SFID 02)」的 02 被折成两行
    wrapped = _check(tmp_path, [_lines(["The template is stored in EF.DG2 (SFID 02)."])],
                     [_lines(["模板存储在 EF.DG2（SFID 0", "2）中。"])])[1]
    assert REASON_NUMBERS in wrapped.reasons, wrapped


def _html_pdf(path: Path, html: str) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_htmlbox(fitz.Rect(50, 50, 545, 400), html)
    doc.save(path)
    return path


def test_superscript_marks_read_together_are_not_lost_numbers(tmp_path):
    # README 样本论文第 1 页（2026-12-03）：段落重排把单位前的「¹」挪到了作者行「Coauthor²」后面，读出来是
    # 「Coauthor21」，以前算少了 1 和 2，整页退给原位替换（那一页原位替换把公式也翻了）。
    from core.formats.pdf.pdf_babeldoc_check import REASON_NUMBERS, check_pages

    head = '<p style="font-size:12pt">Sample Author<sup>1</sup>, Example Coauthor<sup>2</sup></p>'
    src = _html_pdf(tmp_path / "source.pdf", head + '<p style="font-size:9pt"><sup>1</sup>Department of Civil '
                    'Engineering, Example University</p><p style="font-size:9pt"><sup>2</sup>Institute of Structural '
                    'Materials, Sample Laboratory</p>')
    moved = _html_pdf(tmp_path / "moved.pdf", '<p style="font-size:12pt">Sample Author<sup>1</sup>, Example '
                      'Coauthor<sup>2</sup><sup>1</sup></p><p style="font-size:9pt">Example University 土木工程系'
                      '<sup>2</sup>结构材料研究所，Sample Laboratory</p>')
    verdict = check_pages(src, moved, [1], target_lang="zh")[1]
    assert REASON_NUMBERS not in verdict.reasons, verdict
    # 上标真的丢了一个：数字字符少了，照旧挡
    dropped = _html_pdf(tmp_path / "dropped.pdf", '<p style="font-size:12pt">Sample Author<sup>1</sup>, Example '
                        'Coauthor<sup>2</sup></p><p style="font-size:9pt">Example University 土木工程系'
                        '<sup>2</sup>结构材料研究所，Sample Laboratory</p>')
    assert REASON_NUMBERS in check_pages(src, dropped, [1], target_lang="zh")[1].reasons
    # 正文里的数粘在一起不是上标，照旧挡
    plain = _html_pdf(tmp_path / "plain.pdf", '<p>1.1 The maximum-matching problem 3</p><p>1.2 A naive approach 5</p>')
    glued = _html_pdf(tmp_path / "glued.pdf", '<p>1.1 最大匹配问题 .31.2 朴素方法 .5</p>')
    assert REASON_NUMBERS in check_pages(plain, glued, [1], target_lang="zh")[1].reasons
    # 页上有上标 ¹ ² ³，正文的数粘成「31.2」（正文字号）：不能借上标放过
    sups = '<p>See notes<sup>1</sup>, <sup>2</sup> and <sup>3</sup>.</p>'
    cited = _html_pdf(tmp_path / "cited.pdf", sups + '<p>1.2 The maximum-matching problem</p><p>Page 3</p>')
    cited_glued = _html_pdf(tmp_path / "cited_glued.pdf", '<p>见注<sup>1</sup>、<sup>2</sup> 和 <sup>3</sup>。</p>'
                            '<p>最大匹配问题 第 31.2</p>')
    assert REASON_NUMBERS in check_pages(cited, cited_glued, [1], target_lang="zh")[1].reasons


def test_translated_dates_with_month_words_and_leading_zeros_pass(tmp_path):
    from core.formats.pdf.pdf_babeldoc_check import REASON_NUMBERS

    # 法文月份词 + 前导零 → 中文各种空格与前导零写法均不误判
    french_source = _lines(["Document dated 06 décembre 2026 for reference 402."])
    for zh in (
        "文件日期为 2026 年 12 月 6 日，参考编号 402。",
        "文件日期为 2026 年 12 月 06 日，参考编号 402。",
        "文件日期为2026年12月6日，参考编号 402。",
        "文件日期为2026年12月06日，参考编号 402。",
    ):
        verdict = _check(tmp_path, [french_source], [_lines([zh])])[1]
        assert REASON_NUMBERS not in verdict.reasons, (zh, verdict)

    # 英文月份词 + 序数词/缩写 + 纯数字日期（含前导零与句末标点）
    mixed_cases = [
        (["Published on 1er févr. 2026 (code 08)."], ["发布于 2026 年 2 月 1 日（编号 08）。"]),
        (["Effective December 06, 2026 and 03 May 2027."], ["自 2026 年 12 月 6 日及 2027 年 5 月 3 日起生效。"]),
        (["Schedule: 06/12/2026, 2026-03-08, 04.09.2026."], ["日程：2026年12月6日、2026 年 03 月 08 日、2026年9月4日。"]),
        # 非日期：英文情态动词 may、国名/单位前的非日期前导零、上标单位
        (["Section 3 may apply to item 12.", "1. May be revised later."], ["第 3 节可能适用于第 12 项。", "1. 后续可能修订。"]),
        (["02 Japan covers 120 m²."], ["02 日本面积为 120 平方米。"]),
    ]
    for src_lines, out_lines in mixed_cases:
        verdict = _check(tmp_path, [_lines(src_lines)], [_lines(out_lines)])[1]
        assert REASON_NUMBERS not in verdict.reasons, (src_lines, out_lines, verdict)


def test_date_and_number_errors_still_fail_with_date_normalization(tmp_path):
    from core.formats.pdf.pdf_babeldoc_check import REASON_NUMBERS

    bad_cases = [
        # 月/日/年翻错
        (["Document dated 06 décembre 2026."], ["文件日期为 2026 年 11 月 6 日。"]),
        (["Document dated 06 décembre 2026."], ["文件日期为 2026 年 12 月 7 日。"]),
        (["Document dated 06 décembre 2026."], ["文件日期为 2025 年 12 月 6 日。"]),
        # 漏日期数字或漏普通数字
        (["Document dated 06 décembre 2026."], ["文件日期为 2026 年 12 月。"]),
        (["Document dated 06 décembre 2026, item 402."], ["文件日期为 2026 年 12 月 6 日，条目。"]),
        # 编造多余数字（超过 2 个数字字符）
        (["Document dated 06 décembre 2026."], ["文件日期为 2026 年 12 月 6 日，见第 88 页。"]),
        # 日期数字折行断裂、非日期前导零编号折行断裂
        (["Document dated 06 décembre 2026."], ["文件日期为 2026 年 1", "2 月 6 日。"]),
        (["Document dated 06 décembre 2026, code 02."], ["文件日期为 2026 年 12 月 6 日，编号 0", "2。"]),
    ]
    for src_lines, out_lines in bad_cases:
        verdict = _check(tmp_path, [_lines(src_lines)], [_lines(out_lines)])[1]
        assert REASON_NUMBERS in verdict.reasons, (src_lines, out_lines, verdict)


def test_a_formula_placeholder_with_a_broken_bracket_is_markup(tmp_path):
    # 讲义第 47 页：「{v38>」漏进正文，以前只有数字检查碰巧挡住
    from core.formats.pdf.pdf_babeldoc_check import REASON_MARKUP

    verdict = _check(tmp_path, [_lines(SOURCE_LINES)], [_lines([GOOD_LINES[0] + " {v38>", GOOD_LINES[1]])])[1]
    assert REASON_MARKUP in verdict.reasons, verdict


def test_a_list_merged_into_one_paragraph_fails(tmp_path):
    from core.formats.pdf.pdf_babeldoc_check import REASON_LIST

    source = _lines(["- check the passport", "- check the visa", "- check the ticket", "- check the insurance"])
    verdict = _check(tmp_path, [source], [_lines(["核对护照；核对签证；核对机票；核对保险"])])[1]
    assert REASON_LIST in verdict.reasons
    kept = _check(tmp_path, [source], [_lines(["- 核对护照", "- 核对签证", "- 核对机票", "- 核对保险"])])[1]
    assert kept.ok, kept


def test_a_list_losing_three_markers_fails_even_above_sixty_percent(tmp_path):
    # 讲义第 21 页：几组「(i) … (ii) …」各并成一行，13 个列表标记剩 10 个（77%），原来放过了
    from core.formats.pdf.pdf_babeldoc_check import REASON_LIST

    source = _lines([f"({mark}) check item {index}" for index, mark in enumerate(
        ["i", "ii", "i", "ii", "i", "ii", "i", "ii", "i", "ii"], start=1)])
    merged = [f"({mark}) 核对 {index}" for index, mark in enumerate(["i", "ii", "i", "ii", "i", "ii", "i"], start=1)]
    merged[-1] += " (ii) 核对 8 (i) 核对 9 (ii) 核对 10"
    verdict = _check(tmp_path, [source], [_lines(merged)])[1]
    assert REASON_LIST in verdict.reasons, verdict
    one_short = _check(tmp_path, [source], [_lines(
        [f"({mark}) 核对 {index}" for index, mark in enumerate(["i", "ii", "i", "ii", "i", "ii", "i", "ii", "i"], start=1)]
        + ["核对 10"])])[1]
    assert REASON_LIST not in one_short.reasons, one_short


def test_one_list_item_glued_onto_the_line_before_fails(tmp_path):
    # 讲义第 21、49 页段落重排：「(i) A ∧B 且 B ∧」下一行「A.(ii) A ∨B 且 B ∨A.」，第 43 页 (1)(2) 排进
    # 同一行；少的标记不到 3 个，以前放过了。
    from core.formats.pdf.pdf_babeldoc_check import REASON_LIST

    source = _lines(["(i) A and B commute.", "(ii) A or B commute.", "Some text after the list."])
    glued = _check(tmp_path, [source], [_lines(["(i) A 与 B 可交换。(ii) A 或 B 可交换。", "列表后面的一段话。"])])[1]
    assert REASON_LIST in glued.reasons, glued
    kept = _check(tmp_path, [source], [_lines(["(i) A 与 B 可交换。", "(ii) A 或 B 可交换。", "列表后面的一段话。"])])[1]
    assert kept.ok, kept
    # 正文里提到 (ii)（前一个标记不在行首）不算
    mention = _lines(["We prove (ii) first and then", "(iii) follows from it."])
    moved = _check(tmp_path, [mention], [_lines(["我们先证明 (ii)，然后 (iii) 由它推出。"])])[1]
    assert REASON_LIST not in moved.reasons, moved


def _two_column_pdf(path: Path, left: list[str], right: list[str]) -> Path:
    """左右两栏，同一高度各一行（双栏论文）。"""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for index in range(max(len(left), len(right))):
        y = 80.0 + index * 14
        if index < len(left):
            page.insert_text((50, y), left[index], fontsize=9, fontname="helv")
        if index < len(right):
            cjk = any("一" <= ch <= "鿿" for ch in right[index])
            page.insert_text((310, y), right[index], fontsize=9, fontname="china-s" if cjk else "helv")
    doc.save(path)
    return path


def test_a_list_in_the_right_column_merged_into_one_paragraph_fails(tmp_path):
    # README 样本论文第 2 页（2026-12-03）：右栏结论 1. 2. 3. 和参考文献 [1] [2] [3] 各并成一段；左栏同一高度
    # 有字，以前右栏行首的标记都算成「行中间」，检查放过了。
    from core.formats.pdf.pdf_babeldoc_check import REASON_LIST, check_pages

    left = ["The model was applied to a raft cast in a single lift."] * 9
    source = ["1. A model predicts the core temperature.", "2. The cracking index is most sensitive.",
              "3. Insulation is effective only if kept.", "References",
              "[1] ACI Committee 207, Guide to Mass Concrete.", "[2] H. S. Carslaw, Conduction of Heat.",
              "[3] Z. P. Bazant, Prediction of creep."]
    merged = ["1. 模型能预测核心温度。2. 开裂指数最", "敏感。3. 保温只有保持才有效。", "参考文献",
              "[1] ACI 207 委员会，大体积混凝土指南。[2] H. S.", "Carslaw，固体中的热传导。[3] Z. P. Bazant，", "徐变预测。"]
    src = _two_column_pdf(tmp_path / "source.pdf", left, source)
    out = _two_column_pdf(tmp_path / "merged.pdf", ["模型用于一块一次浇筑的筏板。"] * 9, merged)
    verdict = check_pages(src, out, [1], target_lang="zh")[1]
    assert REASON_LIST in verdict.reasons, verdict
    joined = next(detail for detail in verdict.details if detail.startswith("list items on one line"))
    assert "'2.'" in joined and "'[2]'" in joined, verdict.details
    kept = _two_column_pdf(tmp_path / "kept.pdf", ["模型用于一块一次浇筑的筏板。"] * 9,
                           ["1. 模型能预测核心温度。", "2. 开裂指数最敏感。", "3. 保温只有保持才有效。", "参考文献",
                            "[1] ACI 207 委员会，大体积混凝土指南。", "[2] H. S. Carslaw，固体中的热传导。",
                            "[3] Z. P. Bazant，徐变预测。"])
    assert REASON_LIST not in check_pages(src, kept, [1], target_lang="zh")[1].reasons


def test_a_citation_wrapped_to_a_line_start_is_not_a_reference_entry():
    # 正文里折到行首的引用「[2] and [3] showed…」，译文排到行中间：不是参考文献表并了段
    from core.formats.pdf.pdf_layout_loss import joined_list_items

    source = [("Earlier work", (54, 100, 300, 110)), ("[2] and [3] showed the same trend.", (54, 112, 300, 122)),
              ("[1] ACI Committee 207, Guide.", (312, 500, 558, 510)), ("[2] H. S. Carslaw, Heat.", (312, 530, 558, 540)),
              ("[3] Z. P. Bazant, Creep.", (312, 560, 558, 570))]
    output = [("早先的研究 [2] 和 [3] 显示了同样的趋势。", (54, 100, 300, 110)),
              ("[1] ACI 207 委员会，指南。", (312, 500, 558, 510)), ("[2] H. S. Carslaw，传热。", (312, 530, 558, 540)),
              ("[3] Z. P. Bazant，徐变。", (312, 560, 558, 570))]
    assert joined_list_items(source, output) == []


def test_a_list_marker_in_its_own_span_still_counts():
    # Word 转出的 PDF：「(1)」单独一截，右边隔一个 Tab 是这一条的字；第 (2) 条并进上一行要拦
    from core.formats.pdf.pdf_layout_loss import joined_list_items

    source = [("(1)", (60, 100, 72, 110)), ("Check the passport.", (90, 100, 300, 110)),
              ("(2)", (60, 112, 72, 122)), ("Check the visa.", (90, 112, 300, 122))]
    output = [("(1)", (60, 100, 72, 110)), ("核对护照。(2) 核对签证。", (90, 100, 300, 110))]
    assert joined_list_items(source, output) == ["(2)"]


def test_equation_numbers_are_not_list_markers():
    # 公式编号「(3)」「(4)」单独一截排在公式右边，换了位置也不算清单并行
    from core.formats.pdf.pdf_layout_loss import joined_list_items

    source = [("(3)", (540, 100, 555, 110)), ("(4)", (540, 160, 555, 170)), ("where the heat flows", (310, 180, 500, 190))]
    output = [("(3)", (540, 100, 555, 110)), ("其中 T = 0 (4)", (310, 160, 555, 170))]
    assert joined_list_items(source, output) == []


def test_letters_of_another_language_send_the_page_back(tmp_path):
    # 讲义第 7、60 页：「Convince yourself」译成了「убедитесь」
    from core.formats.pdf.pdf_babeldoc_check import REASON_SCRIPT, check_pages

    source = _lines(["Convince yourself that flipping the edges gives a larger matching here."])
    verdict = _check(tmp_path, [source], [_lines(["убедитесь，翻转这些边后得到的匹配更大。"])])[1]
    assert REASON_SCRIPT in verdict.reasons, verdict
    # 译成俄文时俄文字母是正常的；原文本来就有的（希腊字母 α、β、γ）也不算
    src = _pdf(tmp_path / "src_ru.pdf", [source])
    russian = _pdf(tmp_path / "out_ru.pdf", [_lines(["Convince", "yourself"])])
    assert check_pages(src, russian, [1], target_lang="ru")[1].reasons.count(REASON_SCRIPT) == 0
    from core.formats.pdf.pdf_babeldoc_geometry import foreign_script

    assert foreign_script("Let α, β, γ be angles.", "设 α、β、γ 为角。", "zh") == ""
    assert foreign_script("Let a be an angle.", "设 α、β、γ 为角。", "zh").startswith("greek")


def _ruled_pdf(path: Path, texts: list[tuple[float, float, str]], rules: list[tuple[float, float, float, float]]) -> Path:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for x, y, text in texts:
        cjk = any("一" <= ch <= "鿿" for ch in text)
        page.insert_text((x, y), text, fontsize=10, fontname="china-s" if cjk else "helv")
    for x0, y0, x1, y1 in rules:
        page.draw_line((x0, y0), (x1, y1), width=0.4)
    doc.save(path)
    return path


def _check_ruled(tmp_path: Path, source, output):
    from core.formats.pdf.pdf_babeldoc_check import check_pages

    src = _ruled_pdf(tmp_path / "source.pdf", *source)
    out = _ruled_pdf(tmp_path / "output.pdf", *output)
    return check_pages(src, out, [1], target_lang="zh")[1]


def test_an_overline_left_behind_by_the_reflow_fails(tmp_path):
    # 讲义第 17、48 页：Ā 的横线留在原处，A 挪走了，译文只剩 A（意思变成了 A 本身）
    from core.formats.pdf.pdf_babeldoc_check import REASON_RULES

    overline = (100.0, 91.0, 107.0, 91.0)
    source = ([(60, 100, "the notations"), (100, 100, "A"), (110, 100, ", or NOT(A) for the complement")], [overline])
    moved = ([(60, 100, "你还可能看到记号"), (150, 100, "A、或逻辑非(A)")], [overline])
    verdict = _check_ruled(tmp_path, source, moved)
    assert REASON_RULES in verdict.reasons, verdict
    kept = ([(60, 100, "记号"), (100, 100, "A"), (110, 100, "、或逻辑非(A)，都表示补集")], [overline])
    assert REASON_RULES not in _check_ruled(tmp_path, source, kept).reasons


def test_an_underline_under_a_date_line_is_not_a_formula_rule(tmp_path):
    # 报价单（12-07）：「Fès le, 06 décembre 2026」下面分段画的下划线被当成公式横线，三种方式都没过检查
    from core.formats.pdf.pdf_babeldoc_check import REASON_RULES

    underline = [(60.0, 101.6, 95.0, 101.6), (100.0, 101.6, 125.0, 101.6)]
    source = ([(60, 100, "Fès le,"), (100, 100, "Mardi")], underline)
    translated = ([(60, 100, "菲斯，"), (100, 100, "星期二")], underline)
    assert REASON_RULES not in _check_ruled(tmp_path, source, translated).reasons


def test_a_fraction_bar_is_still_a_formula_rule(tmp_path):
    # 分数线下面贴着分母，不算下划线：分子分母挪走、线留在原处照旧报错开
    from core.formats.pdf.pdf_babeldoc_check import REASON_RULES

    bar = (100.0, 101.6, 118.0, 101.6)
    source = ([(60, 100, "ratio"), (100, 100, "xy"), (100, 112, "2z"), (130, 100, "is small")], [bar])
    moved = ([(60, 100, "比值很小"), (200, 100, "xy / 2z")], [bar])
    assert REASON_RULES in _check_ruled(tmp_path, source, moved).reasons


def test_the_end_of_proof_box_is_not_a_formula_rule(tmp_path):
    # 证明结束的小方框（□）四条边留在原处是对的，不算横线错开
    from core.formats.pdf.pdf_babeldoc_check import REASON_RULES

    box = [(500.0, 92.0, 506.0, 92.0), (500.0, 98.0, 506.0, 98.0), (500.0, 92.0, 500.0, 98.0), (506.0, 92.0, 506.0, 98.0)]
    source = ([(60, 100, "which is what we wanted to prove the claim"), (480, 100, "d2.")], box)
    moved = ([(60, 100, "这就是我们要证明的结论。")], box)
    assert REASON_RULES not in _check_ruled(tmp_path, source, moved).reasons


def test_text_running_across_a_table_column_line_fails(tmp_path):
    # 讲义第 5 页：两列的小表（Server 1 | Task 1）排成了一段，字横穿中间的竖线
    from core.formats.pdf.pdf_babeldoc_check import REASON_COLUMNS

    column = (150.0, 80.0, 150.0, 160.0)
    rows = [(f"Server {index}", f"Task {index}") for index in range(1, 6)]
    source = ([item for index, (left, right) in enumerate(rows)
               for item in ((100, 90 + 15 * index, left), (155, 90 + 15 * index, right))], [column])
    glued = ([(104, 90, "服务器一任务一服务器二任务二"), (104, 105, "服务器三任务三服务器四任务四"),
              (104, 120, "服务器五任务五")], [column])
    verdict = _check_ruled(tmp_path, source, glued)
    assert REASON_COLUMNS in verdict.reasons, verdict
    kept = ([item for index, (left, right) in enumerate(rows)
             for item in ((100, 90 + 15 * index, f"服务器 {index + 1}"), (155, 90 + 15 * index, f"任务 {index + 1}"))],
            [column])
    assert REASON_COLUMNS not in _check_ruled(tmp_path, source, kept).reasons


def test_a_page_missing_from_the_output_fails(tmp_path):
    from core.formats.pdf.pdf_babeldoc_check import REASON_MISSING_PAGE

    verdicts = _check(tmp_path, [_lines(SOURCE_LINES), _lines(SOURCE_LINES)], [_lines(GOOD_LINES)])
    assert verdicts[1].ok and verdicts[2].reasons == [REASON_MISSING_PAGE]


def _layout_pdf(path: Path, spans: list[tuple[float, float, str, float]], boxes: list[tuple[float, ...]] = ()) -> Path:
    """一页：spans 是 (x, 基线 y, 字, 字号)，boxes 是要画的框 (x0, y0, x1, y1)。"""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for x, y, text, size in spans:
        cjk = any("一" <= ch <= "鿿" for ch in text)
        page.insert_text((x, y), text, fontsize=size, fontname="china-s" if cjk else "helv")
    for box in boxes:
        page.draw_rect(fitz.Rect(*box), color=(0, 0, 0), width=1.5)
    doc.save(path)
    return path


def _check_layout(tmp_path: Path, source, output, *, kept_layout=True):
    from core.formats.pdf.pdf_babeldoc_check import check_pages

    src = _layout_pdf(tmp_path / "source.pdf", *source)
    out = _layout_pdf(tmp_path / "output.pdf", *output)
    return check_pages(src, out, [1], target_lang="zh", kept_layout=kept_layout)[1]


def _formula(x: float, y: float, scripted: bool) -> list[tuple[float, float, str, float]]:
    """a₁ + a₂ + … 一串带下标的字；scripted=False 时下标排成正文大小、在同一条基线上（转 Word 压平）。"""
    spans = []
    for index in range(1, 9):
        spans.append((x, y, "a", 11.0))
        if scripted:
            spans.append((x + 6.1, y + 2.5, str(index), 7.0))
            x += 14
        else:
            spans.append((x + 6.1, y, str(index), 11.0))
            x += 18
    return spans


def test_flattened_sub_and_superscripts_fail(tmp_path):
    # 讲义整本转 Word：50 多页 {x₁, x₂} 成了 {x1, x2}、aₙbⁿ 成了 anbn
    from core.formats.pdf.pdf_babeldoc_check import REASON_SUBSCRIPTS

    source = (_formula(60, 100, True), [])
    flat = _check_layout(tmp_path, source, (_formula(60, 100, False), []), kept_layout=False)
    assert REASON_SUBSCRIPTS in flat.reasons, flat
    kept = _check_layout(tmp_path, source, (_formula(80, 140, True), []), kept_layout=False)
    assert REASON_SUBSCRIPTS not in kept.reasons, kept


def test_lost_frames_and_figures_fail(tmp_path):
    # 讲义整本转 Word：第 51、104 页整个「Summary」框没了，第 90、96 页例题框的线没了
    from core.formats.pdf.pdf_babeldoc_check import REASON_FIGURES, REASON_FRAMES

    text = [(70, 120, "Summary of the section", 11.0)]
    frames = [(50, 100, 545, 400), (50, 450, 545, 700)]
    source = (text, frames)
    lost = _check_layout(tmp_path, source, ([(70, 120, "本节小结", 11.0)], []), kept_layout=False)
    assert REASON_FIGURES in lost.reasons, lost
    moved = _check_layout(tmp_path, source, ([(70, 140, "本节小结", 11.0)], [(52, 110, 543, 410), (52, 460, 543, 710)]),
                          kept_layout=False)
    assert REASON_FIGURES not in moved.reasons, moved
    # 一小截页眉线那么少的墨不算图
    thin = _check_layout(tmp_path, (text, [(50, 50, 300, 50.5)]), ([(70, 120, "本节小结", 11.0)], []))
    assert REASON_FIGURES not in thin.reasons and REASON_FRAMES not in thin.reasons, thin


def _box_pdf(path: Path, text: str, *, border: bool) -> Path:
    """一个「Summary」框：上面一条黑标题条，下面框的边（1 磅）；border=False 时只剩标题条。"""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.draw_rect(fitz.Rect(50, 100, 545, 120), color=None, fill=(0, 0, 0))
    if border:
        page.draw_rect(fitz.Rect(50, 100, 545, 400), color=(0, 0, 0), width=1.0)
    page.insert_text((70, 150), text, fontsize=11, fontname="china-s" if text[0] >= "一" else "helv")
    doc.save(path)
    return path


def test_a_box_left_with_only_its_title_bar_fails(tmp_path):
    # Mac 上按页组合跑讲义（#372）：转 Word 的第 43 页「Summary」框只剩黑标题条，框的边没了；整页的墨
    # 还有七成多，「图或框线丢了」拦不住
    from core.formats.pdf.pdf_babeldoc_check import REASON_FIGURES, REASON_FRAMES, check_pages

    source = _box_pdf(tmp_path / "source.pdf", "Summary of the section", border=True)
    bare = _box_pdf(tmp_path / "bare.pdf", "本节小结", border=False)
    verdict = check_pages(source, bare, [1], target_lang="zh", kept_layout=False)[1]
    assert REASON_FRAMES in verdict.reasons and REASON_FIGURES not in verdict.reasons, verdict
    boxed = _box_pdf(tmp_path / "boxed.pdf", "本节小结", border=True)
    assert check_pages(source, boxed, [1], target_lang="zh", kept_layout=False)[1].ok


def test_an_algorithm_run_together_into_a_paragraph_fails(tmp_path):
    # Mac 上按页组合跑讲义（#372）：段落重排第 90 页 Algorithm 3 十几行并成了三行，行号没粘上，
    # 「数字对不上」没拦住
    from core.formats.pdf.pdf_babeldoc_check import REASON_ROWS

    body = [(60, 80, "This is a long line of body text that runs across the whole width of the page here.", 11.0)]
    steps = [(80, 110 + 14 * index, f"{index + 1}: let q be q plus {index}", 11.0) for index in range(8)]
    translated = [f"{index + 1}: 令 q 为 q 加 {index}" for index in range(8)]
    body_zh = [(60, 80, "这是一行很长的正文，从页面左边一直排到右边，占满整个正文宽度，后面还有一些字。", 11.0)]
    glued = [(80, 110, " ".join(translated[:4]), 11.0), (80, 124, " ".join(translated[4:]), 11.0)]
    verdict = _check_layout(tmp_path, (body + steps, []), (body_zh + glued, []))
    assert REASON_ROWS in verdict.reasons and any("short lines" in detail for detail in verdict.details), verdict
    kept = [(80, 110 + 14 * index, text, 11.0) for index, text in enumerate(translated)]
    assert REASON_ROWS not in _check_layout(tmp_path, (body + steps, []), (body_zh + kept, [])).reasons
    # 转 Word：字整体挪位，不按原位置比
    assert REASON_ROWS not in _check_layout(tmp_path, (body + steps, []), (body_zh + glued, []),
                                            kept_layout=False).reasons


def test_a_column_shrunk_to_two_thirds_fails_only_where_text_stays_in_place(tmp_path):
    # 讲义第 27–33 页段落重排：证明表右栏「∧Elim 1」从 11 磅缩到 5.5–7 磅，旁边的字照常大小
    from core.formats.pdf.pdf_babeldoc_check import REASON_TINY

    rows = [(60, 100 + 20 * index, f"{index}. P and Q", 11.0) for index in range(1, 6)]
    notes = [(300, 100 + 20 * index, f"Intro rule {index}", 11.0) for index in range(1, 6)]
    small = [(300, 98 + 20 * index, f"引入规则 {index}", 7.0) for index in range(1, 6)]
    normal = [(300, 100 + 20 * index, f"引入规则 {index}", 11.0) for index in range(1, 6)]
    shrunk = _check_layout(tmp_path, (rows + notes, []), (rows + small, []))
    assert REASON_TINY in shrunk.reasons, shrunk
    assert REASON_TINY not in _check_layout(tmp_path, (rows + notes, []), (rows + normal, [])).reasons
    # 转 Word：字整体挪位，不按原位置比
    assert REASON_TINY not in _check_layout(tmp_path, (rows + notes, []), (rows + small, []), kept_layout=False).reasons


def test_word_output_is_compared_with_the_page_it_landed_on(tmp_path):
    # 转 Word：原文第 2 页在转回的 PDF 里是第 3 页（第 1 页排成了两页）
    from core.formats.pdf.pdf_babeldoc_check import check_pages

    src = _pdf(tmp_path / "source.pdf", [_lines(SOURCE_LINES), _lines(SOURCE_LINES[::-1])])
    out = _pdf(tmp_path / "output.pdf", [_lines(GOOD_LINES[:1]), _lines(GOOD_LINES[1:]), _lines(GOOD_LINES[::-1])])
    verdicts = check_pages(src, out, [2], target_lang="zh", output_pages={2: 3}, kept_layout=False)
    assert verdicts[2].ok, verdicts[2]


def test_reasons_have_english_and_french_entries():
    from core.formats.pdf import pdf_babeldoc_check as check
    from core.formats.pdf.pdf_babeldoc_pages import BABELDOC_CHECK_FAILED, BABELDOC_DONE_NOTE

    catalog: dict[str, dict[str, str]] = {}
    for path in (ROOT / "ui" / "src" / "i18n" / "catalog").glob("*.json"):
        catalog.update(json.loads(path.read_text(encoding="utf-8")))
    reasons = [value for name, value in vars(check).items() if name.startswith("REASON_")]
    assert len(reasons) == 15
    for text in [*reasons, BABELDOC_CHECK_FAILED, BABELDOC_DONE_NOTE, "未安装「段落重排组件」"]:
        assert catalog.get(text, {}).get("en") and catalog[text].get("fr"), text


# ── 接进 PDF「按页自动选择」 ──────────────────────────────────────────────────

A4 = (595.276, 841.89)
SENTENCE = "The applicant must present a valid passport and proof of travel insurance before departure."


def _text_source(path: Path, pages: int) -> None:
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page(width=A4[0], height=A4[1])
        y = 80
        for _ in range(12):
            page.insert_text((50, y), SENTENCE, fontsize=9)
            y += 16
    doc.save(path)


def _babeldoc_output(source: Path, target: Path, good_pages: set[int]) -> None:
    """假 BabelDOC 的输出：good_pages 写成中文，其余页原样（= 漏翻）。"""
    with fitz.open(str(source)) as src:
        out = fitz.open()
        for number in range(1, src.page_count + 1):
            if number in good_pages:
                page = out.new_page(width=A4[0], height=A4[1])
                y = 80
                for _ in range(12):
                    page.insert_text((50, y), "申请人出发前必须出示有效护照和旅行保险证明。BABELDOC", fontsize=9,
                                     fontname="china-s")
                    y += 16
            else:
                out.insert_pdf(src, from_page=number - 1, to_page=number - 1)
        target.parent.mkdir(parents=True, exist_ok=True)
        out.save(target)


class _Runs:
    """记下假 BabelDOC 收到的参数。"""

    def __init__(self, good_pages: set[int], *, second_good: set[int] | None = None) -> None:
        self.good_pages = good_pages
        self.second_good = good_pages if second_good is None else second_good   # 再排一次时译好的页
        self.calls: list[dict] = []

    def __call__(self, source, work_dir, *, pages, lang_in, lang_out, translate, workers, custom_prompt,
                 glossary, progress=None, should_stop=None, paths=None, font_family=""):
        self.calls.append({"pages": list(pages), "lang_in": lang_in, "lang_out": lang_out, "workers": workers,
                           "glossary": glossary, "custom_prompt": custom_prompt, "work_dir": Path(work_dir),
                           "font_family": font_family,
                           "reply": translate("llm", "Translate: Hello")})
        output = Path(work_dir) / "out" / "mono.pdf"
        _babeldoc_output(Path(source), output, self.good_pages if len(self.calls) == 1 else self.second_good)
        if progress is not None:
            progress(100.0)
        return component.BabelDocResult(True, output_pdf=str(output), requests=3, version="0.7.1")


def _run_task(tmp_path: Path, *, fake_babeldoc, installed=True, chat=True, pages=2, target="zh"):
    from core.api_scheduler import WeightedApiScheduler
    from core.model_roles import ROLE_IMAGE, SOURCE_INDEPENDENT, resolve_effective_model_config
    from core.formats.pdf.pdf_image_translation import PdfFileItem, PdfImageTranslationRunner, max_page_generation_attempts
    from core.formats.pdf.pdf_vector import InplaceHooks
    from core.formats.pdf.pdf_word_route import WordRouteResult
    from settings import AppSettings, PdfSettings
    from tests.test_pdf_image_translation import _png_bytes, _RecordingImageClient

    source_pdf = tmp_path / "source.pdf"
    _text_source(source_pdf, pages)
    settings = AppSettings(target_lang=target)
    settings.pdf = PdfSettings.model_validate({"target_lang": target, "translation_route": "auto"})
    settings.image_model_role.source_role = SOURCE_INDEPENDENT
    settings.image_model_role.cloud_provider = "custom_openai"
    settings.image_model_role.cloud_model = "image-model"
    settings.image_model_role.cloud_base_url = "https://images.example/v1"
    client = _RecordingImageClient(_png_bytes(2481, 3508))
    chats: list[tuple[str, str]] = []

    def fake_chat(system: str, user: str) -> str:
        chats.append((system, user))
        return "你好"

    hooks = InplaceHooks(translate=lambda texts, _prompt: {t: t for t in texts}, profile=None, tesseract=None,
                         tesseract_languages=None, source_lang="en", ocr_wanted=False,
                         chat=fake_chat if chat else None, chat_supported=lambda: True,
                         chat_system_prompt="SYSTEM", fixed_terms=lambda _path: [("passport", "护照")],
                         chat_concurrency=3)
    runner = PdfImageTranslationRunner(
        [PdfFileItem(path=source_pdf, name="source", size_kb=1.0, page_count=pages)],
        settings, source_root=tmp_path, image_client=client, task_logger_enabled=False, inplace_hooks=hooks,
    )
    logs: list[tuple[str, str]] = []
    original_log = runner._log
    runner._log = lambda level, text: (logs.append((level, text)), original_log(level, text))[1]

    word_segments: list[int] = []   # 每次转 Word 的页数

    def fake_word(pdf_path, work_dir, final_path, settings, **kwargs):
        with fitz.open(str(pdf_path)) as segment:
            word_segments.append(segment.page_count)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        final_path.write_bytes(b"docx")
        return WordRouteResult(ok=True, output_path=str(final_path))

    def fake_docx_to_pdf(_docx, pdf_path, **_kwargs):
        doc = fitz.open()
        for _ in range(word_segments[-1]):
            doc.new_page(width=A4[0], height=A4[1]).insert_text((60, 100), "SEGMENT-TRANSLATED", fontsize=12)
        doc.save(pdf_path)
        return "word"

    site = tmp_path / "bd"
    with patch("core.model_roles.get_key", return_value="secret"), \
            patch("core.formats.pdf.pdf_word_route.word_route_available", return_value=True), \
            patch("core.formats.pdf.pdf_word_route.office_pdf_engine", return_value=("word", "test")), \
            patch("core.formats.pdf.pdf_word_route.translate_pdf_via_word", fake_word), \
            patch("core.formats.pdf.pdf_word_route.docx_to_pdf", fake_docx_to_pdf), \
            patch.object(component, "component_paths", lambda: (site, site, site) if installed else None), \
            patch.object(component, "translate_pdf", fake_babeldoc):
        prepared = runner._prepare_pdf_files(output_dir=tmp_path / "out", app_managed=True)[0]
        runner._run_babeldoc_pages([prepared], total_pages=pages)
        runner._run_word_segments([prepared])
        runner._total_page_count = pages
        runner._process_prepared_pages(
            [prepared], max_attempts=max_page_generation_attempts(0), scheduler=WeightedApiScheduler(1),
            review_scheduler=WeightedApiScheduler(1), model_config=resolve_effective_model_config(settings, ROLE_IMAGE),
            review_model_config=None, concurrency=1, total_pages=pages,
        )
        runner._finalize_file_record(prepared, should_assemble=True)
    return runner, prepared.record, client, logs, chats, word_segments


def _sorted_pages(record):
    return sorted(record.pages, key=lambda page: page.page_number)


def test_text_pages_use_paragraph_reflow_and_failing_pages_go_to_word(tmp_path):
    fake = _Runs(good_pages={1})
    _runner, record, client, logs, chats, word = _run_task(tmp_path, fake_babeldoc=fake)
    assert len(client.calls) == 0 and word == [1]   # only page 2 went to Word
    # 第 2 页没过检查：只拿这一页再排一次，还是没过才转 Word
    assert [call["pages"] for call in fake.calls] == [[1, 2], [2]]
    assert fake.calls[1]["work_dir"] != fake.calls[0]["work_dir"]
    call = fake.calls[0]
    assert call["pages"] == [1, 2] and call["lang_out"] == "zh" and call["workers"] == 3
    assert call["glossary"] == [("passport", "护照")] and call["custom_prompt"] == component.reflow_rules()
    # 翻译走我们的引擎：系统消息是我们的规则，用户消息是 BabelDOC 拼好的提示词
    assert chats == [("SYSTEM", "Translate: Hello")] * 2 and call["reply"] == "你好"
    first, second = _sorted_pages(record)
    assert first.babeldoc_status == "done" and Path(first.babeldoc_pdf_path).is_file()
    assert second.babeldoc_status != "done"
    assert second.route_note.startswith("段落重排没通过检查（有段落没有翻译")
    assert second.route_note.endswith("，改经 Word 重新排版")
    with fitz.open(record.translated_pdf_path) as out:
        assert out.page_count == 2
        assert "BABELDOC" in out[0].get_text()
        assert "SEGMENT-TRANSLATED" in out[1].get_text()
    warnings = [text for level, text in logs if level == "WARN"]
    assert len(warnings) == 1 and "第 2 页段落重排没通过检查（有段落没有翻译" in warnings[0], warnings
    assert not [text for _level, text in logs if "大幅面" in text]
    assert record.skipped_oversize_page_count == 0


def test_glued_words_hint_rides_on_the_reflow_prompt(tmp_path, monkeypatch):
    # README 样本论文第 2 页：BabelDOC 读出「3.2days」「at3.0」，模型照「原样抄」留在译文里
    assert component.reflow_rules() == f"{component.LITERAL_RULES} {component.GLUED_WORDS_RULES}"
    fake = _Runs(good_pages={1, 2})
    _run_task(tmp_path, fake_babeldoc=fake)
    assert component.GLUED_WORDS_RULES in fake.calls[0]["custom_prompt"]


def test_a_page_that_passes_on_the_second_reflow_is_kept(tmp_path):
    # 模型每次译得不一样：第一次没过检查的页再排一次过了，就用第二次的，不再转 Word
    fake = _Runs(good_pages={1}, second_good={2})
    _runner, record, client, logs, _chats, word = _run_task(tmp_path, fake_babeldoc=fake)
    assert [call["pages"] for call in fake.calls] == [[1, 2], [2]]
    assert word == [] and len(client.calls) == 0
    first, second = _sorted_pages(record)
    assert first.babeldoc_status == "done" and second.babeldoc_status == "done"
    assert "改为转成 Word" not in second.route_note
    assert not [text for level, text in logs if level == "WARN"]
    assert any("第 2 页段落重排第一次没通过检查（有段落没有翻译" in text and "再排一次通过了" in text
               for _level, text in logs), logs
    with fitz.open(record.translated_pdf_path) as out:
        assert out.page_count == 2
        assert "BABELDOC" in out[0].get_text() and "BABELDOC" in out[1].get_text()


def test_a_second_reflow_that_does_not_finish_keeps_the_first_verdict(tmp_path):
    class _SecondFails(_Runs):
        def __call__(self, source, work_dir, **kwargs):
            if self.calls:
                self.calls.append({"pages": list(kwargs["pages"])})
                return component.BabelDocResult(False, error="段落重排没有完成")
            return super().__call__(source, work_dir, **kwargs)

    fake = _SecondFails(good_pages={1})
    _runner, record, _client, logs, _chats, word = _run_task(tmp_path, fake_babeldoc=fake)
    assert [call["pages"] for call in fake.calls] == [[1, 2], [2]] and word == [1]
    second = _sorted_pages(record)[1]
    assert second.route_note.startswith("段落重排没通过检查（有段落没有翻译")


def test_without_the_component_text_pages_go_straight_to_word(tmp_path):
    # 按页自动选择没有子选项：没装组件时文字页本来就转 Word，不算「换了方式」，不另提示（2026-11-28）。
    fake = _Runs(good_pages={1, 2})
    _runner, record, client, logs, _chats, word = _run_task(tmp_path, fake_babeldoc=fake, installed=False)
    assert fake.calls == [] and len(client.calls) == 0 and word == [2]
    assert all(page.babeldoc_status != "done" for page in record.pages)
    assert all(not page.route_note for page in record.pages)
    assert not [text for level, text in logs if level == "WARN" and "段落重排" in text]
    with fitz.open(record.translated_pdf_path) as out:
        assert "SEGMENT-TRANSLATED" in out[0].get_text()


def test_a_model_without_chat_falls_back_to_word(tmp_path):
    fake = _Runs(good_pages={1, 2})
    _runner, record, _client, logs, _chats, _word = _run_task(tmp_path, fake_babeldoc=fake, chat=False)
    assert fake.calls == []
    assert any("所选的文本翻译模型不支持段落重排" in text for _level, text in logs)
    assert all("段落重排" not in page.route_note or "改经 Word 重新排版" in page.route_note for page in record.pages)


def test_all_pages_passing_means_no_word_conversion(tmp_path):
    fake = _Runs(good_pages={1, 2})
    _runner, record, _client, _logs, _chats, word = _run_task(tmp_path, fake_babeldoc=fake)
    assert word == []
    assert all(page.babeldoc_status == "done" for page in record.pages)
    with fitz.open(record.translated_pdf_path) as out:
        assert all("BABELDOC" in page.get_text() for page in out)


class _RunsWithEmbeddedFont(_Runs):
    """像真的 BabelDOC 一样：整份结果共用一套嵌入的中文字体。"""

    def __call__(self, source, work_dir, **kwargs):
        result = super().__call__(source, work_dir, **kwargs)
        from tests.test_pdf_shared_objects import _font

        output = Path(result.output_pdf)
        doc = fitz.open()
        text = "".join(chr(code) for code in range(0x4E00, 0x4E00 + 1200))
        with fitz.open(str(source)) as src:
            for index in range(src.page_count):
                page = doc.new_page(width=A4[0], height=A4[1])
                page.insert_font(fontname="cjk", fontfile=str(_font()))
                page.insert_textbox(fitz.Rect(50, 50, 550, 800), text[index * 60:(index + 1) * 60],
                                    fontname="cjk", fontsize=9)
        doc.subset_fonts()
        doc.save(str(output), garbage=4, deflate=True)
        doc.close()
        return result


def test_reflowed_pages_share_one_copy_of_the_font(tmp_path):
    # ICAO：每页各带一整套中文字体，1.7 MB 的原文拼出 105 MB，压缩版也一样大
    from tests.test_pdf_shared_objects import _font

    if _font() is None:
        pytest.skip("no CJK font on this machine")
    fake = _RunsWithEmbeddedFont(good_pages=set())
    _runner, record, _client, _logs, _chats, word = _run_task(tmp_path, fake_babeldoc=fake, pages=8)
    assert word == [] and all(page.babeldoc_status == "done" for page in record.pages)
    reflowed = next(Path(tmp_path).rglob("mono.pdf")).stat().st_size
    assert Path(record.translated_pdf_path).stat().st_size < 1.5 * reflowed
    with fitz.open(record.translated_pdf_path) as out:
        assert out.page_count == 8


# ── 设置与扩展页 ──────────────────────────────────────────────────────────


def test_installing_the_component_needs_no_setting(monkeypatch):
    """装好就用：按页自动选择的文字页先用段落重排，不用再改设置（原来装好后要把「文字页」改成它）。"""
    import api.babeldoc_plugin as plugin
    from core.formats.pdf.pdf_babeldoc_pages import PdfBabelDocPagesMixin
    from settings import PdfSettings

    assert "auto_text_route" not in PdfSettings.model_fields
    assert not hasattr(plugin, "enable_babeldoc_route")

    class _Owner(PdfBabelDocPagesMixin):
        def __init__(self, route: str) -> None:
            self._settings = type("S", (), {"pdf": PdfSettings(translation_route=route)})()

    site = Path("bd")
    monkeypatch.setattr(component, "component_paths", lambda: (site, site, site))
    assert _Owner("auto")._babeldoc_route_chosen() is True
    assert _Owner("image")._babeldoc_route_chosen() is False
    monkeypatch.setattr(component, "component_paths", lambda: None)
    assert _Owner("auto")._babeldoc_route_chosen() is False


def test_fixed_glossary_takes_only_unambiguous_always_entries(monkeypatch):
    from core import tm_terms
    from core.formats.pdf.pdf_babeldoc_pages import fixed_glossary

    def entry(entry_id, source, target, usage):
        return tm_terms.TermEntry(id=entry_id, source=source, target=target, lang_pair="en-zh", note="",
                                  usage=usage, origin="manual", scope="")

    rows = [
        entry(1, "passport", "护照", "always"),
        entry(2, "visa", "签证", "always"), entry(3, "visa", "签注", "always"),     # two translations
        entry(4, "ticket", "机票", "always"), entry(5, "ticket", "票", "scene"),    # not all always
        entry(6, "insurance", "保险", "scene"),
    ]
    seen: dict = {}

    def load(target_lang, *, lang_pairs, file_paths):
        seen.update(target=target_lang, pairs=lang_pairs, files=file_paths)
        return tm_terms.TermIndex(rows)

    monkeypatch.setattr(tm_terms.TermIndex, "load", staticmethod(load))
    assert fixed_glossary("zh", ["en-zh"], "/docs/a.pdf") == [("passport", "护照")]
    assert seen == {"target": "zh", "pairs": ["en-zh"], "files": ["/docs/a.pdf"]}


@pytest.fixture
def bundle(monkeypatch):
    from api import pdf_components_plugin as plugin

    installed: list[str] = []
    failures: dict[str, Exception] = {}
    missing = ["pdf", "babeldoc", "ocr"]

    def install_item(item, *, progress, cancel):
        progress("download", 5, 10)
        if item in failures:
            raise failures[item]
        installed.append(item)

    monkeypatch.setattr(plugin, "missing_items", lambda: list(missing))
    monkeypatch.setattr(plugin, "_item_size", lambda item: {"pdf": 100, "babeldoc": 500, "ocr": 40}[item])
    monkeypatch.setattr(plugin, "_install_item", install_item)
    monkeypatch.setattr(plugin, "status", lambda: {"missing": []})
    return plugin, installed, failures, missing


def test_install_all_goes_in_order_and_reports_progress_across_items(bundle):
    plugin, installed, _failures, _missing = bundle
    phases: list[tuple[str, int, int]] = []
    plugin._install_all(progress=lambda phase, done, total: phases.append((phase, done, total)))
    assert installed == ["pdf", "babeldoc", "ocr"]
    assert phases == [("pdf:download", 5, 640), ("babeldoc:download", 105, 640), ("ocr:download", 605, 640)]
    assert {item: value["status"] for item, value in plugin._RESULTS.items()} == {
        "pdf": "done", "babeldoc": "done", "ocr": "done"}


def test_one_failed_item_does_not_stop_the_others(bundle):
    plugin, installed, failures, _missing = bundle
    failures["babeldoc"] = RuntimeError("网络连接中断，下载没有完成。")
    with pytest.raises(plugin.BundleInstallError, match="段落重排组件没有装好，其余组件已装好"):
        plugin._install_all()
    assert installed == ["pdf", "ocr"]
    assert plugin._RESULTS["babeldoc"] == {"status": "failed", "error": "网络连接中断，下载没有完成。"}


def test_the_pdf_component_failing_stops_the_rest(bundle):
    plugin, installed, failures, _missing = bundle
    failures["pdf"] = RuntimeError("核对没通过")
    with pytest.raises(plugin.BundleInstallError, match="PDF 处理组件没有装好：核对没通过"):
        plugin._install_all()
    assert installed == []
    assert [plugin._RESULTS[item]["status"] for item in ("pdf", "babeldoc", "ocr")] == ["failed", "pending", "pending"]


def test_only_missing_items_are_installed(bundle):
    plugin, installed, _failures, missing = bundle
    missing[:] = ["babeldoc"]
    plugin._install_all()
    assert installed == ["babeldoc"] and list(plugin._RESULTS) == ["babeldoc"]


def test_cancel_stops_before_the_next_item(bundle):
    plugin, installed, _failures, _missing = bundle
    cancel = threading.Event()
    cancel.set()
    plugin._install_all(cancel=cancel)
    assert installed == [] and {value["status"] for value in plugin._RESULTS.values()} == {"cancelled"}


def test_install_all_waits_for_a_single_item_install(monkeypatch):
    from api import pdf_components_plugin as plugin

    monkeypatch.setattr(plugin, "_item_running", lambda: "文字识别组件")
    with pytest.raises(ValueError, match="文字识别组件正在安装"):
        plugin.start_install()
    monkeypatch.setattr(plugin, "_item_running", lambda: "")
    monkeypatch.setattr(plugin, "missing_items", list)
    with pytest.raises(ValueError, match="都已安装"):
        plugin.start_install()


def test_single_item_installs_wait_for_install_all(monkeypatch):
    from api import babeldoc_plugin, ocr_plugin, pdf2docx_plugin, pdf_components_plugin

    monkeypatch.setattr(pdf_components_plugin, "running", lambda: True)
    monkeypatch.setattr(babeldoc_plugin, "_unsupported_reason", lambda: "")
    monkeypatch.setattr(ocr_plugin.installer, "manifest_files", lambda: (object(),))
    monkeypatch.setattr(pdf2docx_plugin.installer, "manifest_files", lambda: (object(),))
    for module in (babeldoc_plugin, ocr_plugin, pdf2docx_plugin):
        with pytest.raises(ValueError, match="「PDF 组件」正在安装"):
            module.start_install()


def test_formula_lines_pictured_from_the_source_are_not_counted_as_lost(tmp_path):
    # 讲义第 80、87、91 页：转 Word 时整行公式换成了原文的图，图里的数字、上下标检查读不到，
    # 以前算成「数字和原文对不上」「上下标被排成了正文大小」，含公式行的页几乎选不上经 Word
    from core.formats.pdf.pdf_babeldoc_check import REASON_NUMBERS, REASON_SUBSCRIPTS, check_pages

    src = tmp_path / "source.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((50, 80), SOURCE_LINES[0], fontsize=10, fontname="helv")
    x = 50.0
    for base, script in zip("xyzwvuts", "23456789", strict=True):
        page.insert_text((x, 130), base, fontsize=11, fontname="helv")
        x += fitz.get_text_length(base, fontname="helv", fontsize=11)
        page.insert_text((x, 126), script, fontsize=7, fontname="helv")
        x += fitz.get_text_length(script, fontname="helv", fontsize=7) + 12
    page.insert_text((50, 180), SOURCE_LINES[1], fontsize=10, fontname="helv")
    doc.save(src)
    out = _pdf(tmp_path / "output.pdf", [_lines([GOOD_LINES[0], "", "", GOOD_LINES[1]])])

    lost = check_pages(src, out, [1], target_lang="zh")[1]
    assert REASON_NUMBERS in lost.reasons and REASON_SUBSCRIPTS in lost.reasons, lost
    pictured = check_pages(src, out, [1], target_lang="zh", pictured={1: [(45.0, 112.0, x + 5, 135.0)]})[1]
    assert pictured.ok, pictured


def test_an_underline_is_not_removed_as_a_stray_rule():
    # 用了问题最少的那份、又因别的公式横线去孤立横线时，日期下面的下划线不能跟着删
    import fitz

    from core.formats.pdf.pdf_babeldoc_geometry import stray_rules

    def page_with(text):
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 100), text, fontsize=10, fontname="china-s" if text[0] >= "一" else "helv")
        page.draw_line((60, 101.6), (95, 101.6), width=0.4)
        return doc, page

    source_doc, source = page_with("Fès le,")
    output_doc, output = page_with("菲")
    assert stray_rules(source, output) == []
    source_doc.close()
    output_doc.close()
