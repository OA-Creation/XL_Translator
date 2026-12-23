"""把 trace.jsonl 里的中译法翻译请求改一处再重发，数整批译成英语的次数。由 lang_probe.py 调用。"""

from __future__ import annotations

import json
import os
import random
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

out, times = Path(sys.argv[1]), int(sys.argv[2])
EN = set("the of and is are shall be by with from for to which not this after before each in on it its".split())
FR = set("le la les des du de et est sont par pour avec dans un une aux au sur être l d en doit".split())
CONTEXT = "本批的前后文（只帮助理解，不翻译）："
LAST = "译文语言：法文（Français）。这一批的每一条译文都必须写成法文，不要写成英文或别的语言。"


def english(text: str) -> bool:
    words = re.findall(r"[a-zà-ÿ]+", str(text).lower())
    count = sum(w in EN for w in words)
    return count >= 2 and count > sum(w in FR for w in words)


def pick(tag: str, mark: str) -> list[dict]:
    """这一遍里首轮翻译的请求：每条原文只取第一次送出的那批。"""
    seen, found = set(), []
    for line in (out / "trace.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        request = row["request"]
        system = request.get("system")
        blocks = [system] if isinstance(system, str) else [b["text"] for b in system or []]
        if row["tag"] != tag or "翻译为法文" not in "\n".join(blocks) or mark not in "\n".join(blocks):
            continue
        items = json.loads(request["messages"][0]["content"])
        texts = [i["text"] if isinstance(i, dict) else i for i in items]
        if seen & set(texts):
            continue
        seen.update(texts)
        found.append({"blocks": blocks, "texts": texts, "max_tokens": request["max_tokens"]})
    return found


def cut(text: str, start: str, end: str) -> str:
    a = text.index(start)
    return text[:a] + text[text.index(end, a):]


def plain(b):  # 去掉「按原文先后」「有前后文」两段固定说明
    return [cut(b[0], "本批词条按原文的先后排列", "你的任务是")] + b[1:]


def array(b):  # 带编号返回改回旧版的数组格式
    head, tail = b[0].split("你的任务是", 1)
    tail = tail[tail.index("翻译规则："):]
    tail = tail.replace("每个 id 对应的值都必须是字符串，严禁返回 null 或空字符串", "JSON 数组中的每一项都必须是字符串，严禁返回 null")
    tail = tail.replace("每个编号都要返回它自己那一条的完整译文，一条对一条。", "输出数组长度必须与输入完全一致，并按原顺序一一对应。")
    return [head + "你的任务是将以下 JSON 数组中的每个词条从中文翻译为法文。\n请严格保持 JSON 数组格式输出，不要添加任何解释或 markdown 代码块。\n"
            "输出的数组长度必须与输入完全一致，顺序一一对应。\n" + tail] + b[1:]


def no_context(b):
    return [x for x in b if CONTEXT not in x]


def no_note(b):
    return [cut(b[0], "本文档说明（", "Word 文档段落翻译规则")] + b[1:]


def shuffled(rows):
    texts = [t for r in rows for t in r["texts"]]
    random.Random(7).shuffle(texts)
    size = 6
    return [{**rows[0], "blocks": no_context(rows[0]["blocks"]), "texts": texts[i:i + size]} for i in range(0, len(texts), size)]


VARIANTS = {
    "1 现在的请求": (lambda b: b, "numbered"),
    "2 去掉前后文": (no_context, "numbered"),
    "3 去掉前后文和两段固定说明": (lambda b: plain(no_context(b)), "numbered"),
    "4 只把编号格式改回数组": (array, "array"),
    "5 去掉文档说明": (no_note, "numbered"),
    "6 改法甲：最后再写一次目标语言": (lambda b: b + [LAST], "numbered"),
    "7 改法乙：任务那句写成 法文（Français）": (
        lambda b: [b[0].replace("从中文翻译为法文，", "从中文翻译为法文（Français），译文只能是法文，不能是英文或别的语言，")] + b[1:], "numbered"),
}


def main() -> None:
    client = httpx.Client(timeout=130)
    jobs = []
    for tag in ("probe-new-1", "probe-mid-3"):
        rows = pick(tag, "本批词条按原文的先后排列")
        rows = [r for r in rows if CONTEXT in r["blocks"][-1]]
        docs: dict[str, list] = {}
        for r in rows:
            docs.setdefault(r["blocks"][0], []).append(r)
        for name, (change, form) in VARIANTS.items():
            jobs += [(name, form, change(r["blocks"]), r, n) for r in rows for n in range(times // 2)]
        for group in docs.values():
            jobs += [("8 句子打乱、不附前后文", "numbered", r["blocks"], r, n) for r in shuffled(group) for n in range(times // 2)]
    jobs += [("9 10.5.5 的请求", "array", r["blocks"], r, n) for r in pick("probe-old-1", "输出的数组长度必须") for n in range(times)]
    random.Random(3).shuffle(jobs)  # 各种写法穿插着发，避免时段差别
    print(len(jobs), "次请求")

    def ask(job):
        name, form, blocks, row, n = job
        texts = row["texts"]
        user = json.dumps([{"id": str(i), "text": t} for i, t in enumerate(texts, 1)] if form == "numbered" else texts, ensure_ascii=False)
        system = [{"type": "text", "text": blocks[0], "cache_control": {"type": "ephemeral"}}]
        if len(blocks) > 1:
            system.append({"type": "text", "text": "\n\n".join(blocks[1:])})
        try:
            reply = client.post("http://claude-bench.invalid/v1/messages",
                                headers={"x-api-key": f"{os.environ['BENCH_GATEWAY_TOKEN']}.replay"},
                                json={"model": os.environ["BENCH_MODEL"], "max_tokens": row["max_tokens"], "system": system,
                                      "messages": [{"role": "user", "content": user}]})
            reply.raise_for_status()
            text = "".join(b.get("text", "") for b in reply.json()["content"])
            text = re.sub(r"^```\w*|```$", "", text.strip()).strip()
            data = json.loads(text)
            values = list(data.values()) if isinstance(data, dict) else data
        except Exception as error:  # noqa: BLE001 - 实验脚本，失败的单独计数
            return {"variant": name, "texts": texts, "error": type(error).__name__}
        return {"variant": name, "texts": texts, "values": values}

    with ThreadPoolExecutor(10) as pool:
        rows = list(pool.map(ask, jobs))
    with open(out / "replay.jsonl", "w", encoding="utf-8") as stream:
        stream.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    calls, bad, items, wrong, failed = Counter(), Counter(), Counter(), Counter(), Counter()
    for r in rows:
        name = r["variant"]
        if "error" in r:
            failed[name] += 1
            continue
        hits = sum(map(english, r["values"]))
        calls[name] += 1
        items[name] += len(r["values"])
        wrong[name] += hits
        bad[name] += hits * 2 >= max(2, len(r["values"]))
    lines = ["| 写法 | 批数 | 整批译成英语 | 句数 | 英语句 | 请求失败 |", "|---|---|---|---|---|---|"]
    lines += [f"| {n} | {calls[n]} | {bad[n]} | {items[n]} | {wrong[n]} | {failed[n]} |" for n in sorted({r['variant'] for r in rows})]
    (out / "replay.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


main()
