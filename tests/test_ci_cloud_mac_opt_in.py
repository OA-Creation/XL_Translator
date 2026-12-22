"""日常不占用 GitHub 的云端 Mac：手动运行默认只用 Windows，正式发布不受影响。"""

from __future__ import annotations

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _read(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def _macos_input(workflow: str) -> str:
    match = re.search(r"^      macos:\n((?:        .*\n)+)", workflow, re.M)
    assert match, "缺少 macos 开关"
    return match.group(1)


def test_manual_runs_leave_the_cloud_mac_off_by_default():
    for name in ("build-distributions.yml", "startup-bench.yml"):
        switch = _macos_input(_read(name))
        assert "default: false\n" in switch and "type: boolean\n" in switch, name


def test_release_builds_macos_whatever_the_switch_says():
    workflow = _read("build-distributions.yml")
    macos = workflow[workflow.index("\n  macos:\n"):workflow.index("\n  windows:\n")]
    assert "    needs: validate-release\n" in macos
    assert "    if: github.event_name == 'push' || inputs.release || inputs.macos\n" in macos
    # 正式发布仍要等 macOS 包打完。
    release = workflow[workflow.index("\n  release:\n    name:"):]
    assert "      - macos\n" in release


def test_startup_bench_uses_the_mac_only_when_asked():
    workflow = _read("startup-bench.yml")
    assert """fromJSON(inputs.macos && '["macos-15", "windows-latest"]' || '["windows-latest"]')""" in workflow


def test_no_workflow_targets_the_retired_self_hosted_mac():
    for path in WORKFLOWS.glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        assert "xl-translator-mac" not in text and "mac-route.yml" not in text, path.name
