"""Throwaway: install published 11.5.1, make data, install the unsigned 11.5.2 test package over it, compare, translate. Made-up data only."""
import base64, os, subprocess, sys, time
from pathlib import Path

import common
from common import compare, fetch_release, report, seed, start_model, step, use_kept_key

OLD, NEW = "11.5.1", "11.5.2"
package, samples, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve()
work = out.parent / "e2e-work"
out.mkdir(parents=True, exist_ok=True); work.mkdir(parents=True, exist_ok=True)


def show(path: Path, width: int = 1100) -> None:
    """The picture goes into the log, because artifacts cannot be fetched where this is read."""
    from PIL import Image
    if not path.exists():
        return
    image = Image.open(path).convert("RGB"); image.thumbnail((width, width))
    small = path.with_suffix(".jpg"); image.save(small, quality=60)
    raw = base64.b64encode(small.read_bytes()).decode()
    print(f"@@IMG {path.stem} BEGIN")
    for i in range(0, len(raw), 4000):
        print("@@B " + raw[i:i + 4000])
    print("@@IMG END", flush=True)


def more_formats(engine) -> None:
    for surface, name in (("excel", "boq.xlsx"), ("cad", "floor_plan.dxf")):
        source = work / name
        source.write_bytes((samples / name).read_bytes())
        try:
            task = engine.api("POST", "/api/tasks", {"surface": surface, "source_path": str(source), "selected_paths": [str(source)], "source_lang": "zh", "target_lang": "en"})["task_id"]
            end, status = time.time() + 240, {}
            while time.time() < end and not status.get("terminal"):
                time.sleep(1)
                status = engine.api("GET", f"/api/tasks/{task}")
            step(f"new version translates {surface}", status.get("state") in ("done", "completed_with_issues"), status.get("state"))
        except Exception as error:  # noqa: BLE001
            step(f"new version translates {surface}", False, f"{type(error).__name__}: {error}")


def macos() -> None:
    import driver_macos as m
    m.require_disposable_vm()

    def install(image: Path) -> None:
        mount = work / "mount"
        m.run("hdiutil", "attach", str(image), "-nobrowse", "-readonly", "-mountpoint", str(mount))
        m.run("rm", "-rf", str(m.APP)); m.run("ditto", str(mount / "Translator.app"), str(m.APP))
        m.run("hdiutil", "detach", str(mount))

    install(fetch_release(OLD, work, f"Translator_macOS_arm64_{OLD}.dmg"))
    step("old version installed", m.bundle_version() == OLD, m.bundle_version())
    m.open_app(); step("old version starts", True); m.stop_app()
    with m.StandaloneEngine() as engine:
        before, task = seed(engine, work, out)
    install(next(package.glob("*.dmg")))
    step("new version installed", m.bundle_version() == NEW, m.bundle_version())
    check = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(m.APP)], capture_output=True, text=True)
    step("code seal of the test package is intact", check.returncode == 0, check.stderr[-300:])
    window = m.open_app(); time.sleep(6)
    first = window.text(); m.shot(out / "home.png")
    step("new version opens its window", len(first) > 40, first[:700])
    m.open_about(window); time.sleep(3); m.shot(out / "about.png")
    step("the window shows the new version", NEW in m.squeeze(window.text()), m.squeeze(window.text())[-500:])
    m.stop_app()
    with m.StandaloneEngine() as engine:
        compare(before, engine.snapshot(task), "after the upgrade")
        use_kept_key(engine, work); more_formats(engine)


def windows() -> None:
    import driver_windows as w
    argument = f"--remote-debugging-port={w.CDP}"
    env = {**os.environ, "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": argument}
    for hive in ("HKLM", "HKCU"):
        subprocess.run(["reg", "add", rf"{hive}\Software\Policies\Microsoft\Edge\WebView2\AdditionalBrowserArguments", "/v", "Translator.exe", "/t", "REG_SZ", "/d", argument, "/f"], capture_output=True)

    def install(setup: Path, version: str) -> None:
        code = subprocess.run([str(setup), "/S"]).returncode
        end = time.time() + 120
        while time.time() < end and not (w.EXE.exists() and w.exe_version().startswith(version)):
            time.sleep(2)
        time.sleep(4)
        step(f"{version} installed", w.EXE.exists() and w.exe_version().startswith(version), {"code": code, "version": w.exe_version()})

    def start():
        subprocess.Popen([str(w.EXE)], env=env, cwd=str(w.INSTALL_DIR))
        try:
            return w.App(90)
        except TimeoutError:
            w.diagnose(out); raise

    install(fetch_release(OLD, work, f"Translator_Windows_x64_{OLD}_Setup.exe"), OLD)
    app = start(); step("old version starts", True)
    before, task = seed(app, work, out)
    w.stop_app()
    install(next(package.glob("*_Setup.exe")), NEW)
    app = start(); time.sleep(6)
    text = app.page.text(); app.page.shot(out / "home.png")
    step("new version opens its window", len(text) > 40, text[:700])
    compare(before, app.snapshot(task), "after the upgrade")
    use_kept_key(app, work); more_formats(app)
    app.page.call("Page.reload"); time.sleep(6); app = w.App()
    if "更新与关于" not in app.page.text():
        app.page.click("设置"); time.sleep(2)
    app.page.click("更新与关于"); time.sleep(3); app.page.shot(out / "about.png")
    step("the window shows the new version", NEW in app.page.text(), app.page.text()[-500:])
    w.stop_app()


code = 1
try:
    start_model()
    macos() if sys.platform == "darwin" else windows()
except Exception as error:  # noqa: BLE001
    step("run finished", False, f"{type(error).__name__}: {error}")
    if sys.platform == "darwin":
        import driver_macos; driver_macos.shot(out / "error.png")
for name in ("home", "about", "error"):
    show(out / f"{name}.png")
code = 0 if all(s["ok"] for s in report["steps"]) else 1
print("forced close:", report.get("forced_close", False))
print("RESULT", "PASSED" if code == 0 else "FAILED", flush=True)
os._exit(code)
