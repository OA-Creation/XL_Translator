"""scripts/check_sample_data.py：新增的像真人、真公司资料的内容要说明；报告里不写内容。

样例拆开写，免得这个测试文件自己被查到。
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_sample_data", ROOT / "scripts" / "check_sample_data.py")
csd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(csd)

ID = "XY40" + "70256"
HITS = {
    "证件号": "passeport n° " + ID,
    "身份证号": "1101" + "0119870804" + "1239",
    "电话": "Tél : 05 " + "37 41 52 63",
    "邮箱": "write to nadia@" + "societe-demo.ma",
    "银行账号": "RIB " + "011 " + "640 0000 12 345678",
    "出生日期": "né le " + "04/08/1987",
    "称谓后的全名": "Monsieur " + "XU WENSHENG, locataire",
    "单据编号": "Facture n° " + "FA-2031-0457",
    "长编号": "ref " + "7305" + "184926",
}


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PR_BODY", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    _git("init", "-q")
    _git("config", "user.email", "a@example.com")
    _git("config", "user.name", "a")
    _write("a.py", "x = 1\n")
    _commit("base")
    return tmp_path


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def _write(name: str, text: str) -> None:
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(message: str) -> None:
    _git("add", "-A")
    _git("commit", "-qm", message)


def _run() -> int:
    return csd.main(["check_sample_data.py", "HEAD~1"])


@pytest.mark.parametrize("kind", HITS)
def test_each_kind_is_reported_without_its_text(repo, capsys, kind):
    _write("tests/test_a.py", f"# ok\n{HITS[kind]}\n")
    _commit("add")
    assert _run() == 1
    out = capsys.readouterr().out
    assert f"tests/test_a.py 第 2 行：{kind}" in out
    assert HITS[kind] not in out and ID not in out


def test_ordinary_lines_pass(repo):
    _write("a.py", "\n".join([
        "x = 1", "Passport photos: 35 x 45 mm",
        "GB 50300-2013", "2026-12-23 10:20:30", "wait(120000)", "PR #12345",
        "Monsieur le Président", "a@example.com", "12345678", "20261223", "1766500000", "https://x.test/12093847561", "sha 9f8e7d6c5b4a3210",
    ]))
    _commit("add")
    assert _run() == 0


def test_text_already_in_the_base_is_not_new(repo):
    _write("a.py", HITS["证件号"] + "\n")
    _commit("old")
    _write("b.py", "moved: " + HITS["证件号"] + "\n")
    _commit("move")
    assert _run() == 0


def _code(capsys) -> str:
    return capsys.readouterr().out.rsplit("samples-made-up: ", 1)[1].split()[0]


def test_the_statement_belongs_to_the_reported_content(repo, monkeypatch, capsys):
    _write("b.py", HITS["证件号"] + "\n")
    _write("a.png", "one")
    _commit("add")
    assert _run() == 1
    hint = capsys.readouterr().out.splitlines()[-1].strip()
    code = hint.split()[1]
    for body in (hint, "samples-made-up:", f"samples-made-up: {code}", f"samples-made-up: {code} ok", "samples-made-up: 1 all invented"):
        monkeypatch.setenv("PR_BODY", body)
        assert _run() == 1, body
    monkeypatch.setenv("PR_BODY", f"Text\r\nsamples-made-up: {code} invented for this test\r\n")
    assert _run() == 0
    # 码短到试不出内容；上面多一行不用重写说明。
    assert len(code) == 4
    _write("b.py", "# more\n" + HITS["证件号"] + "\n")
    _git("add", "-A")
    _git("commit", "-q", "--amend", "--no-edit")
    assert _run() == 0
    # 处数不变，只换编号、同一行再加一个，或换掉同名图片，都要重新说明。
    for name, text in (("b.py", HITS["证件号"][:-1] + "9\n"), ("b.py", HITS["证件号"] + " / CIN n° Q" + "50731\n"), ("a.png", "two")):
        _write("b.py", HITS["证件号"] + "\n")
        _write("a.png", "one")
        _write(name, text)
        _git("add", "-A")
        _git("commit", "-q", "--amend", "--no-edit")
        assert _run() == 1, name
    capsys.readouterr()


def test_a_statement_in_a_commit_message_counts(repo, capsys):
    _write("b.py", HITS["证件号"] + "\n")
    _commit("add")
    assert _run() == 1
    _git("commit", "-q", "--amend", "-m", f"add\n\nsamples-made-up: {_code(capsys)} invented for this test")
    assert _run() == 0


@pytest.mark.parametrize("line, kind", [
    ("联系人某某" + "139" + "27465013", "电话"),
    ("编号" + "7305" + "184926的货", "长编号"),
    ("她的CIN号" + "Q50" + "7318", "证件号"),
    ("Appelez le 06" + " 27 41 58 93.", "电话"),
    ("Call +336" + "27415893.", "电话"),
    ("Monsieur Jean " + "DUPONT", "称谓后的全名"),
    ("Mr. John " + "Smith", "称谓后的全名"),
])
def test_common_ways_of_writing(repo, capsys, line, kind):
    _write("b.md", line + "\n")
    _commit("add")
    assert _run() == 1
    assert f"b.md 第 1 行：{kind}" in capsys.readouterr().out


# git 默认给带中文或引号的文件名加引号；Windows 的文件名里不能有引号，那里只测中文名。
@pytest.mark.parametrize("name", ["资料/甲 乙.txt"] + ([] if os.name == "nt" else ['资料/a"b.txt']))
def test_file_names_that_git_quotes(repo, capsys, name):
    _write(name, HITS["证件号"] + "\n")
    _commit("add")
    assert _run() == 1
    assert f"{name} 第 1 行" in capsys.readouterr().out


def test_long_lines_and_many_values_stay_fast(repo):
    _write("a.txt", "a9" * 300_000 + "\n" + "1 " * 200_000 + "\n" + "Aa " * 100_000 + "\n")
    _write("b.json", "\n".join(str(7_305_184_926 + 7919 * n) for n in range(3000)))
    _commit("add")
    started = time.monotonic()
    assert _run() == 1
    assert time.monotonic() - started < 20


def test_documents_and_pictures_outside_the_set_folders(repo, capsys):
    for name in ("docs/images/a.png", "tests/样张.docx", "scan.PDF"):
        _write(name, name)
    _commit("add")
    assert _run() == 1
    out = capsys.readouterr().out
    assert "docs/images" not in out and "tests/样张.docx：" in out and "scan.PDF：" in out


def test_git_errors_do_not_print_arguments(repo):
    with pytest.raises(SystemExit) as error:
        csd._git("grep", "-e", ID, "no-such-commit")
    assert ID not in str(error.value)


def test_the_event_file_is_read_only_when_the_live_body_is_missing(repo, tmp_path, monkeypatch, capsys):
    _write("b.py", HITS["证件号"] + "\n")
    _commit("add")
    assert _run() == 1
    statement = f"samples-made-up: {_code(capsys)} invented for this test"
    event = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))

    event.write_text(json.dumps({"pull_request": {"body": "secret words\n" + statement}}), encoding="utf-8")
    assert _run() == 0
    monkeypatch.setenv("PR_BODY", "")  # 现取到了，正文是空的：事件里的旧说明不算
    assert _run() == 1
    monkeypatch.delenv("PR_BODY")
    for content in (json.dumps({"pull_request": {"body": None}}), json.dumps({}), "secret words"):
        event.write_text(content, encoding="utf-8")
        assert _run() == 1
    assert "secret words" not in capsys.readouterr().out


def test_the_workflow_keeps_the_pr_body_out_of_env():
    workflow = (ROOT / ".github" / "workflows" / "pr-checks.yml").read_text(encoding="utf-8")
    assert "pull_request.body" not in workflow
