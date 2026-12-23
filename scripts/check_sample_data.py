"""PR 检查：新增内容里有没有像真人、真公司资料的东西。仓库是公开的，样例必须是自编的。

只看这次 PR 新增的行，查这几类（同一段文字在基线里已经有的不算，搬移代码不会误报）：
  证件号（护照、身份证等字样旁边的编号）、电话、邮箱、银行账号、出生日期、称谓后的全名、
  发票或合同字样旁边的编号、8 到 16 位的长编号；
以及固定文件夹以外新增或改过的 Office、PDF、图纸和图片文件。

查到了不代表一定有问题。逐条看过、确认都是自编的，就在 PR 正文或提交说明里单独写一行，
写上报告给出的核对码和这些样例是怎么编的：
    samples-made-up: <核对码> <说明>
核对码由这次查到的全部内容算出，之后再加、再换样例，旧的说明就不管用了。

报告只写文件、行号和种类，不写查到的内容：CI 日志是公开的。

用法（仓库根目录）：
    python scripts/check_sample_data.py <基线提交> [<要查的提交，默认 HEAD>]
退出码：0 通过，1 有没说明的地方。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from typing import NamedTuple

# 模型跑分的结果、词表和锁定文件由程序生成，量大，不逐行看。
SKIP_PREFIXES = ("tests/quality_bench/results/", "core/formats/pdf/pdf_vector/lexicon/", "core/zh_hant/", "vendor/")
SKIP_NAMES = re.compile(r"(?:^|/)(?:package-lock\.json|Cargo\.lock|THIRD_PARTY_NOTICES\.md|constraints[^/]*\.txt)$")

DOCUMENT_FILES = re.compile(
    r"\.(?:docx?|docm|xlsx?|xlsm|pptx?|pptm|pdf|dwg|dxf|png|jpe?g|webp|gif|bmp|tiff?|heic|zip)$", re.IGNORECASE
)
# 应用图标、说明文档配图和界面截图放这里；其余位置的文件要说明来源。
DOCUMENT_FOLDERS = ("assets/branding/", "docs/images/", "src-tauri/icons/", "ui/public/")

_ID = r"(?<![A-Za-z0-9])(?=[A-Z0-9 ./-]{0,3}[A-Z0-9])[A-Z]{0,4}[ -]?\d[\d ./-]{3,}\d(?![A-Za-z0-9])"
_DAY = r"(?:\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{4}[./-]\d{1,2}[./-]\d{1,2}|\d{4} ?年 ?\d{1,2} ?月 ?\d{1,2} ?日|\d{1,2}(?:er)? [a-zéû]+ \d{4})"

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("证件号", re.compile(
        r"(?:(?i:passeport|passport|carte nationale|national id|titre foncier)|(?<![A-Za-z0-9_])(?:CINE?|CNIE)(?![A-Za-z0-9_])|护照|身份证|产权证)"
        rf"[^\n]{{0,24}}?(?P<v>{_ID})")),
    ("身份证号", re.compile(r"(?<!\d)(?P<v>[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)")),
    ("电话", re.compile(
        r"(?P<v>(?<![A-Za-z0-9_.+])\+(?:[1-9]\d{0,2})[ .-]?(?:\(?\d{1,4}\)?[ .-]?){2,5}\d{2,4}(?![A-Za-z0-9_]|\.[A-Za-z0-9_])"
        r"|(?<![A-Za-z0-9_.-])0[5-7]\d{2}[ .-]\d{2}[ .-]\d{2}[ .-]\d{2}(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"
        r"|(?<![A-Za-z0-9_.-])0[5-7](?:[ .-]\d{2}){4}(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])"
        r"|(?<![A-Za-z0-9_.-])1[3-9]\d{9}(?![A-Za-z0-9_-]|\.[A-Za-z0-9_]))")),
    ("电话", re.compile(
        r"(?:(?i:\b(?:t[ée]l(?:[ée]phone)?|phone|mobile|fax|gsm)\b)|电话|手机|传真)[ .:：=]{0,4}(?P<v>\(?\+?\d[\d ().-]{6,}\d)")),
    ("邮箱", re.compile(r"(?<![\w.+-])(?P<v>[\w.+-]{2,64}@(?!(?:[A-Za-z0-9-]{1,63}\.){0,4}(?:example|test|invalid|localhost|noreply)\b)[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,4}\.[A-Za-z]{2,})")),
    ("银行账号", re.compile(
        r"(?:(?<![A-Za-z0-9_])(?:IBAN|RIB)(?![A-Za-z0-9_])|(?i:compte n)|银行账号|银行帐号|开户行)[^\n]{0,16}?(?P<v>(?:[A-Z]{2}\d{2}[ ]?)?\d[\d ]{8,}\d)")),
    ("出生日期", re.compile(
        rf"(?:(?i:\bn[ée]e? le\b|\bborn (?:on|in)?\b|date of birth|date de naissance)|出生)[^\n]{{0,16}}?(?P<v>{_DAY})")),
    ("出生日期", re.compile(rf"(?P<v>{_DAY})[^\n]{{0,6}}出生")),
    ("称谓后的全名", re.compile(
        r"\b(?:Monsieur|Madame|Mademoiselle|Mme|Mlle|Mr\.?|Mrs\.?|Ms\.?|M\.) "
        r"(?P<v>[A-ZÀ-Ý]{2,}(?:[ '-][A-ZÀ-Ý]{2,})+|[A-ZÀ-Ý]{2,} [A-ZÀ-Ý][a-zà-ÿ]+"
        r"|(?!(?:Le|La|Les|The) )[A-ZÀ-Ý][a-zà-ÿ-]+(?: [A-ZÀ-Ý][a-zà-ÿ-]+){0,2} (?:[A-ZÀ-Ý]{2,}|[A-ZÀ-Ý][a-zà-ÿ-]+))(?!\w)")),
    ("单据编号", re.compile(
        r"(?:(?i:\b(?:facture|invoice|contrat|contract|purchase order|bon de commande)\b)|发票|合同编?号|فاتورة|الفاتورة)"
        r"[^\n]{0,8}?(?i:n°|no\.?|number|编?号|#|رقم)?[ :：]{0,3}(?P<v>[A-Z]{0,6}[/-]?\d[\w/-]{4,})")),
    ("长编号", re.compile(r"(?<![A-Za-z0-9_.,/+#%=&-])(?P<v>\d{8,16})(?![A-Za-z0-9_.,/%=&-]{0,8}[A-Za-z0-9_])")),
]

# 一眼看得出是占位的长编号：只有一两种数字、连着数的、整万的、日期或时间戳。
_PLACEHOLDER = re.compile(r"(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{0,6}|1[678]\d{8}(?:\d{3})?|\d+0000")


def _is_placeholder(value: str) -> bool:
    return bool(len(set(value)) <= 2 or value in "01234567890123456789" * 2 or value in "98765432109876543210" or _PLACEHOLDER.fullmatch(value))

ANSWER = re.compile(r"^samples-made-up: *([0-9a-f]{4})[ ,，:：]+[^\s<].{7,}$", re.MULTILINE)


class Sample(NamedTuple):
    path: str
    line: int  # 文件类是 0
    kind: str
    value: str  # 只用来算核对码，任何地方都不打印


def _git(*args: str, ok: tuple[int, ...] = (0,), stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(["git", "-c", "core.quotepath=off", *args], capture_output=True, input=stdin)
    if result.returncode not in ok:
        # 只写子命令名：参数里可能带着查到的内容。
        raise SystemExit(f"git {args[0]} 运行失败（退出码 {result.returncode}）")
    return result


def _header_path(text: str) -> str:
    """「+++」后面的文件名；带引号、反斜杠或控制字符时 git 会加引号并转义。"""
    if text.startswith('"'):
        text = text.rstrip("\t")[1:-1].encode().decode("unicode_escape").encode("latin-1", "replace").decode("utf-8", "replace")
    return text.rstrip("\t").removeprefix("b/")


def added_lines(base: str, head: str) -> list[tuple[str, int, str]]:
    """(文件, 行号, 内容)，只有新增的行。"""
    diff = _git("diff", "-M", "--no-color", "--no-ext-diff", "--unified=0", "--src-prefix=a/", "--dst-prefix=b/", base, head).stdout
    lines: list[tuple[str, int, str]] = []
    path, number, left = "", 0, 0
    for raw in diff.decode("utf-8", "replace").split("\n"):
        if left and raw.startswith("+"):
            lines.append((path, number, raw[1:]))
            number, left = number + 1, left - 1
        elif raw.startswith("+++ "):
            path = _header_path(raw[4:])
        elif raw.startswith("@@ "):
            start, _, count = raw.split("+", 1)[1].split(" ", 1)[0].partition(",")
            number, left = int(start), int(count or 1)
    return [item for item in lines if not item[0].startswith(SKIP_PREFIXES) and not SKIP_NAMES.search(item[0])]


def _values_in_base(base: str, values: set[str]) -> set[str]:
    """这些内容里哪些在基线里已经有了。一次查完，不按条数起进程。"""
    if not values:
        return set()
    lines = _git("grep", "-hIF", "-f", "-", base, ok=(0, 1), stdin="\n".join(sorted(values)).encode()).stdout.decode("utf-8", "replace")
    return {value for value in values if value in lines}


def find_samples(base: str, head: str) -> list[Sample]:
    hits: list[Sample] = []
    for path, number, text in added_lines(base, head):
        for kind, pattern in PATTERNS:
            for match in pattern.finditer(text):
                value = match["v"].strip()
                if kind != "长编号" or not _is_placeholder(value):
                    hits.append(Sample(path, number, kind, value))
    known = _values_in_base(base, {hit.value for hit in hits})
    found = {hit for hit in hits if hit.value not in known}
    # 每条：":旧权限 新权限 旧内容 新内容 状态"，然后是文件名。
    raw = _git("diff", "--raw", "--no-abbrev", "--no-renames", "-z", "--diff-filter=AM", base, head).stdout.decode("utf-8", "replace").split("\0")
    old_blobs = _git("ls-tree", "-r", base).stdout.decode("utf-8", "replace")
    for entry, path in zip(raw[::2], raw[1::2]):
        blob = entry.split(" ")[3]
        if DOCUMENT_FILES.search(path) and not path.startswith((*DOCUMENT_FOLDERS, *SKIP_PREFIXES)) and blob not in old_blobs:
            found.add(Sample(path, 0, "文档、图纸或图片文件", blob))
    return sorted(found)


def check_code(found: list[Sample]) -> str:
    """全部内容合在一起的核对码。

    日志是公开的，所以只给 4 位：太短，不足以单独把手机号这类内容试出来。
    不算行号：上面多一行不该让说明失效，也免得同一内容留下好几个码。
    """
    entries = sorted({(sample.path, sample.kind, sample.value) for sample in found})
    return hashlib.sha256("\0".join("\0".join(entry) for entry in entries).encode()).hexdigest()[:4]


def _pr_body() -> str:
    """PR 正文：优先用 CI 现取的，没取到就读触发事件里的。内容不打印。"""
    if "PR_BODY" in os.environ:
        return os.environ["PR_BODY"]
    event = os.environ.get("GITHUB_EVENT_PATH")
    if not event:
        return ""
    try:
        with open(event, encoding="utf-8") as file:
            return (json.load(file).get("pull_request") or {}).get("body") or ""
    except (OSError, ValueError):
        print("PR 正文：事件文件读不了，只看提交说明。")
        return ""


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__)
        return 2
    head = argv[2] if len(argv) == 3 else "HEAD"
    base = _git("merge-base", argv[1], head).stdout.decode().strip()
    found = find_samples(base, head)
    if not found:
        print("通过：新增内容里没有像真人、真公司资料的东西。")
        return 0
    places = sorted({(sample.path, sample.line, sample.kind) for sample in found})
    code = check_code(found)
    print(f"新增内容里有 {len(places)} 处像真人、真公司资料（这里不写内容，日志是公开的）：")
    for path, number, kind in places:
        shown = path if path.isprintable() else repr(path)
        print(f"  {shown}{f' 第 {number} 行' if number else ''}：{kind}")
    text = _pr_body().replace("\r", "") + "\n" + _git("log", "--format=%B", f"{base}..{head}").stdout.decode("utf-8", "replace")
    answers = [match[1] for match in ANSWER.finditer(text)]
    if code in answers:
        print("通过：PR 里已说明这些样例是自编的。")
        return 0
    if answers:
        print("PR 里的说明写在这些内容改动之前，请重新逐条看过再换核对码。")
    print(
        "\n有真实资料就换成自编的（已推送的提交也要处理，先告诉协调）。\n"
        "逐条看过、确认都是自编的，在 PR 正文或提交说明里单独写一行，再重跑这项检查：\n"
        f"  samples-made-up: {code} <说明：这些样例是怎么编的>"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
