"""续译记账（整体审查 12-05 第 15 条①，maple 12-05 15:49 定「核心记账为主」）。

翻译时核心把两样东西追加写进这个任务过程文件夹里的 ``translation_checkpoint.jsonl``（文件名带 checkpoint，
``core.process_artifacts`` 中断、出错的任务会留着它，下次成功才清）：

- ``answer``：模型每一批交回的每一条（还没过检查），一批里漏了几条时，拿到的那几条也记。软件中途退出、额度用完、被停止时，付过钱的回答都在这里；
- ``final``：一个文件走完全部检查、不需复核的定稿译文；
- ``review``：PDF 原位替换某一页、CAD 某一张图纸上这句带了复查标记（写最后一版、复查后采用），或停止时还没来得及
  复查。同一句可能在别的页（图纸）检查通过、已经记过回答或定稿，标记和原因又没有记下来，所以续译时这句记过的
  都不用，每页（每张）重新问。旧文件没有这种行；
- ``mixed``：夹杂多种语言的一句：模型定的处理方式和译文。这一路按整批问答发，不进 ``answer``；旧版软件不认，会跳过；
- ``void``：PDF 原位替换某一页上这句没通过检查、保留了原文：到这一行为止记过的回答不用，续译时重新问，
  别的页检查通过的定稿照用。旧版软件不认这种行，会跳过。

下次「继续上次翻译」时（:func:`load`）：

- 定稿过的句子直接用，不再问模型、不再过一遍检查；
- 只有回答、还没定稿的句子，由 :class:`ReplayEngine` 按原来的先后交回同一个回答，照常过全部检查和复查，
  不重复付费；没记过的才真的发给模型。

每条都带「决定对的译文是什么」的设置指纹（目标语言、源语言、提示词、我的规则）：这些变了，这一条就不用。
模型不在指纹里：额度用完换一家接着翻很常见。按原文对，不按位置：原文改过的句子对不上，自然重翻。
记录只在本机，不进记忆库；记忆库只收走完检查的定稿。
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from core import process_artifacts
from core.batch_errors import PartialBatchError

#: 记下的一次回答：(译文, 带标记版本或 None, 模型报的原文语言, 能不能存记忆库)。
Answer = tuple[str, Any, str, bool]

#: 夹杂多种语言的一句记下的：(处理方式, 译文, 说明, 谁放行的, 定了没有)。没定的续译时照常再过重试和复查。
MixedAnswer = tuple[str, str, str, str, bool]

#: 过程文件夹里的文件名（带 checkpoint：core.process_artifacts._has_resume_data 认它）。
LEDGER_NAME = "translation_checkpoint.jsonl"
_VERSION = 1


def fingerprint(*, target_lang: str, source_lang: str, prompt: str, rules: Any = None) -> str:
    """决定译文对不对的设置，压成一个短指纹。模型、并发这类只影响怎么翻的不放。"""
    rules_repr = repr([getattr(live, "rule", live) for live in getattr(rules, "rules", ()) or ()])
    raw = json.dumps([_VERSION, target_lang, source_lang, prompt, rules_repr], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def term_signature(entries: Iterable[tuple[str, str]], text: str) -> str:
    """这句原文里出现的固定术语（手动维护、始终采用的词条）压成签名；没有就是空串。

    术语改了或加了新的，签名就对不上，这句的定稿不再沿用（回答照常交回，由术语核对决定要不要重译）。
    """
    hits = sorted({(source, target) for source, target in entries if source and source in text})
    if not hits:
        return ""
    raw = json.dumps(hits, ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


class LedgerWriter:
    """追加写；每条写完就 flush（软件被强退时，前面写完的行都在）。线程安全：分批是并发的。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._failed = False
        self._held: set[tuple[str, str]] = set()
        self._final_keys: set[tuple[str, str]] = set()
        self._mixed: dict[tuple[str, str], MixedAnswer] = {}
        self._files: set[str] = set()

    @staticmethod
    def _line(record: dict[str, Any]) -> str:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:
            # 模型回了半个字符（落单的代理项）：写成 \uXXXX 记下，读回来一样，由译文检查去拦。
            line = json.dumps(record, separators=(",", ":"))
        return line + "\n"

    def _write(self, *records: dict[str, Any]) -> None:
        if self._failed or not records:
            return
        lines = "".join(map(self._line, records))
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(lines)
                    handle.flush()
            except OSError as exc:
                # 记不下只是这次不能续译，翻译照常；只提示一次。
                self._failed = True
                logger.warning(f"[续译记录] 写不进 {self.path}：{exc!r}，这次任务之后不能接着翻")

    def answer(
        self, fp: str, source: str, translation: str, *, marked: Any = None, lang: str = "", eligible: bool = False
    ) -> None:
        self._write(self._answer(fp, source, (translation, marked, lang, eligible)))

    @staticmethod
    def _answer(fp: str, source: str, entry: Answer) -> dict[str, Any]:
        translation, marked, lang, eligible = entry
        record: dict[str, Any] = {"k": "answer", "p": fp, "s": source, "t": translation}
        if marked is not None:
            record["m"] = list(marked)
        if lang:
            # 自动识别源语言时模型报的原文语言，和能不能存记忆库（TranslationLanguageResult.tm_eligible）
            record["l"] = lang
            record["e"] = bool(eligible)
        return record

    def answers(self, entries: Iterable[tuple[str, str, Answer]]) -> None:
        """一次写下很多条（指纹, 原文, 回答）：只开一次文件。"""
        self._write(*(self._answer(*entry) for entry in entries))

    def mixed(self, fp: str, source: str, entry: MixedAnswer) -> None:
        """夹杂多种语言的一句；同一句后写的为准，没变就不再写。"""
        if self._mixed.get((fp, source)) == entry:
            return
        self._mixed[fp, source] = entry
        action, translation, note, accepted_by, settled = entry
        self._write({"k": "mixed", "p": fp, "s": source, "t": translation, "a": action, "n": note,
                     "by": accepted_by, "ok": settled})

    def hold(self, fp: str, sources: Iterable[str]) -> None:
        """这几句带复查标记或还没复查：续译时它们记过的回答和定稿都不用（写在前面、后面的都算）。"""
        fresh = [source for source in dict.fromkeys(sources) if (fp, source) not in self._held]
        self._held.update((fp, source) for source in fresh)
        self._write(*({"k": "review", "p": fp, "s": source} for source in fresh))

    def void(self, fp: str, sources: Iterable[str]) -> None:
        """这几句到现在为止的回答都没通过检查：续译时重新问，不再交回它们（定稿不受影响）。"""
        for source in sources:
            self._write({"k": "void", "p": fp, "s": source})

    def task(self, *, surface: str, target_lang: str, files: Iterable[str]) -> None:
        """第一行：这次任务是哪一页、译成什么、有哪些文件（扫描时据此认出「这批文件上次没翻完」）。

        ``stamps`` 是每个文件的大小和内容摘要：改过名、挪过位置的凭它认出来。旧记录没有，只按路径认。"""
        names = [str(item) for item in files]
        record: dict[str, Any] = {"k": "task", "surface": surface, "target": target_lang, "files": names}
        if stamps := process_artifacts.content_stamps(names):
            record["stamps"] = stamps
        self._write(record)

    def file(self, path: str, total: int) -> None:
        """一个文件开始翻译：要翻的句子数（扫描时算「还差几段」）。"""
        self._files.add(str(path))
        self._write({"k": "file", "f": str(path), "n": int(total)})

    def finals(
        self,
        fp: str,
        pairs: Mapping[str, str],
        marked: Mapping[str, Any] | None = None,
        terms: Mapping[str, str] | None = None,
        *,
        file: str = "",
    ) -> None:
        records = []
        for source, translation in pairs.items():
            self._final_keys.add((fp, source))
            record: dict[str, Any] = {"k": "final", "p": fp, "s": source, "t": translation}
            if file:
                record["f"] = file
            entry = (marked or {}).get(source)
            if entry is not None:
                record["m"] = list(entry)
            signature = (terms or {}).get(source)
            if signature:
                record["g"] = signature
            records.append(record)
        self._write(*records)


@dataclass
class Replay:
    """上一次的记录，按指纹分开。``take`` 一次交回一个回答（同一句被问过几次就记了几次，按先后交回）。"""

    #: 指纹 → 原文 → 先后几次的 (译文, 带标记版本或 None, 模型报的原文语言, 能不能存记忆库)
    answers: dict[str, dict[str, deque[Answer]]] = field(default_factory=dict)
    #: 指纹 → 原文 → (译文, 带标记版本或 None, 定稿时适用的固定术语签名)
    finals: dict[str, dict[str, tuple[str, Any, str]]] = field(default_factory=dict)
    #: 指纹 → 原文 → 夹杂多种语言的一句最后记下的
    mixed: dict[str, dict[str, MixedAnswer]] = field(default_factory=dict)
    #: 带过复查标记或没来得及复查的 (指纹, 原文)：上面两样里都没有它们。
    held: set[tuple[str, str]] = field(default_factory=set)
    #: 每个文件要翻的句子数；(文件, 指纹) → 在这个文件里定稿过的原文。抄进新记录，扫描时照样数得出翻了几段。
    totals: dict[str, int] = field(default_factory=dict)
    final_files: dict[tuple[str, str], dict[str, None]] = field(default_factory=dict)
    #: 有一次请求没成：交回的回答还没用上，这次的记录里也没有（见 ``carry_if_cut``）。
    cut: bool = False
    #: 取走了、还在等同一批请求的回答；整份抄进新记录的 (指纹, 原文)。
    _out: dict[tuple[str, str], list[Answer]] = field(default_factory=dict, repr=False)
    _carried: set[tuple[str, str]] = field(default_factory=set, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def final(self, fp: str, source: str) -> tuple[str, Any, str] | None:
        return self.finals.get(fp, {}).get(source)

    def take(self, fp: str, source: str) -> Answer | None:
        with self._lock:
            queue = self.answers.get(fp, {}).get(source)
            if not queue:
                return None
            entry = queue.popleft()
            self._out.setdefault((fp, source), []).append(entry)
            return entry

    def _returned(self, fp: str, source: str, entry: Answer) -> None:
        if entry in self._out.get((fp, source), ()):
            self._out[fp, source].remove(entry)

    def settle(self, fp: str, source: str, entry: Answer) -> bool:
        """取走的这个回答用上了；返回要不要记进新记录（已经抄过去的不再记）。"""
        with self._lock:
            self._returned(fp, source, entry)
            return (fp, source) not in self._carried

    def has_answer(self, fp: str, source: str) -> bool:
        with self._lock:
            return bool(self.answers.get(fp, {}).get(source))

    def put_back(self, fp: str, source: str, entry: Answer) -> None:
        with self._lock:
            self.cut = True
            self._returned(fp, source, entry)
            self.answers.setdefault(fp, {}).setdefault(source, deque()).appendleft(entry)

    def keep_unused(self, writer: LedgerWriter, fp: str, sources: Iterable[str]) -> None:
        """这几句刚记了 ``void``：抄过去的里面还没轮到用的（别的页的）跟着作废了，再抄一遍。"""
        with self._lock:
            left = [(fp, s, e) for s in sources if (fp, s) in self._carried for e in self.answers.get(fp, {}).get(s, ())]
        writer.answers(left)

    def carry(self, writer: LedgerWriter) -> None:
        """把还没用掉的回答（含还在等请求的）、定稿和复查标记抄进这次的记录：下次续译只读最近一份。"""
        with self._lock:
            left = {(fp, s): list(queue) for fp, group in self.answers.items() for s, queue in group.items()}
            for key, waiting in self._out.items():
                left[key] = [*waiting, *left.get(key, [])]
            left = {key: entries for key, entries in left.items() if entries and key not in self._carried}
            self._carried.update(left)
        for name, total in self.totals.items():
            if name not in writer._files:
                writer.file(name, total)
        for fp in sorted({fp for fp, _ in self.held}):
            writer.hold(fp, sorted(source for key, source in self.held if key == fp))
        for fp, group in self.mixed.items():
            for source, mixed in group.items():
                if (fp, source) not in writer._mixed:
                    writer.mixed(fp, source, mixed)
        writer.answers((fp, source, entry) for (fp, source), entries in left.items() for entry in entries)
        done = set(writer._final_keys)
        for (name, fp), sources in self.final_files.items():
            group = {s: self.finals[fp][s] for s in sources if s in self.finals.get(fp, {}) and (fp, s) not in done}
            writer.finals(
                fp,
                {source: value for source, (value, _, _) in group.items()},
                {source: marked for source, (_, marked, _) in group.items()},
                {source: terms for source, (_, _, terms) in group.items()},
                file=name,
            )

    def counts(self, fp: str | None = None) -> tuple[int, int]:
        """(定稿句数, 只有回答的句数)；``fp`` 为空时数全部。"""
        groups = [fp] if fp is not None else list({*self.finals, *self.answers, *self.mixed})
        finals = {source for key in groups for source in self.finals.get(key, {})}
        answered = {
            source
            for key in groups
            for source in (*self.answers.get(key, {}), *self.mixed.get(key, {}))
            if source not in finals
        }
        return len(finals), len(answered)


@contextmanager
def carry_if_cut(writer: LedgerWriter | None, replay: Replay | None, stopped: Any = None) -> Iterator[None]:
    """这一页（这张图纸）被打断时（出错、停止、有请求没成），上次记下、这次没用上的都抄进新记录。"""
    done = False
    try:
        yield
        done = True
    finally:
        if writer is not None and replay is not None and (
            not done or replay.cut or (stopped is not None and stopped())
        ):
            replay.carry(writer)


def _records(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """只按 LF 分行，避免拆开正文中的 U+2028；强退时末行可能截在一个汉字中间。"""
    try:
        with Path(path).open("rb") as handle:
            for number, line in enumerate(handle, 1):
                try:
                    record = json.loads(line.decode("utf-8"))
                except ValueError as exc:
                    logger.debug(f"[续译记录] 跳过第 {number} 行：{exc}")
                    continue
                if not isinstance(record, dict) or "k" not in record:
                    logger.debug(f"[续译记录] 跳过第 {number} 行：缺少记录类型")
                    continue
                if record["k"] in ("answer", "final", "mixed") and not all(isinstance(record.get(key), str) for key in "pst"):
                    logger.debug(f"[续译记录] 跳过第 {number} 行：缺指纹、原文或译文，或者不是文字")
                    continue
                yield number, record
    except OSError as exc:
        logger.debug(f"[续译记录] 读不了 {path}：{exc!r}")


#: 要翻的句子数读不出来（记录被改坏）。照样写进新记录，扫描时按「还没翻完」算。
_UNKNOWN_TOTAL = -1


def _total(value: Any) -> int:
    try:
        return max(int(value), _UNKNOWN_TOTAL)
    except (TypeError, ValueError, OverflowError):
        logger.debug("[续译记录] 要翻的句子数不是数字，按不知道总数算")
        return _UNKNOWN_TOTAL


def load(paths: Iterable[Path]) -> Replay:
    """读几份记录（旧的在前），合成一份。坏行跳过；读不了的文件当没有。"""
    replay = Replay()
    for path in paths:
        for _, record in _records(path):
            if record["k"] == "task":
                continue
            if record["k"] == "file":
                replay.totals[str(record.get("f"))] = _total(record.get("n"))
                continue
            if record["k"] == "review":
                replay.held.add((str(record.get("p")), str(record.get("s"))))
                continue
            if record["k"] == "void":
                replay.answers.get(str(record.get("p")), {}).pop(str(record.get("s")), None)
                continue
            kind = record["k"]
            if kind == "mixed":
                replay.mixed.setdefault(record["p"], {})[record["s"]] = (
                    str(record.get("a") or ""), record["t"], str(record.get("n") or ""),
                    str(record.get("by") or ""), bool(record.get("ok")),
                )
                continue
            if kind not in ("answer", "final"):
                continue
            fp, source, translation = record["p"], record["s"], record["t"]
            marked = tuple(record["m"]) if isinstance(record.get("m"), list) else None
            if kind == "final":
                replay.finals.setdefault(fp, {})[source] = (translation, marked, str(record.get("g") or ""))
                replay.final_files.setdefault((str(record.get("f") or ""), fp), {})[source] = None
            else:
                replay.answers.setdefault(fp, {}).setdefault(source, deque()).append(
                    (translation, marked, str(record.get("l") or ""), bool(record.get("e")))
                )
    for fp, source in replay.held:
        replay.finals.get(fp, {}).pop(source, None)
        replay.answers.get(fp, {}).pop(source, None)
    return replay


def read_task(path: Path) -> dict[str, Any] | None:
    """只读第一行的任务记录（扫描时用，不读整份）。"""
    try:
        with Path(path).open("rb") as handle:
            record = json.loads(handle.readline().decode("utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug(f"[续译记录] 读不出 {path} 第 1 行的任务记录：{exc}")
        return None
    return record if isinstance(record, dict) and record.get("k") == "task" else None


def file_progress(path: Path) -> dict[str, tuple[int, int]]:
    """每个开始翻过的文件：(要翻的句子数, 已定稿句数)。

    Excel、Word 整个任务一起翻，记在 ``"*"`` 下；它们走到最后才定稿，中途退出时只有回答，这时回答过的也算
    （接着翻时照样交回、不再付费）。一张图纸整张翻完才定稿：停在最后开始的那一张中途时，也数它回答过的。"""
    totals: dict[str, int] = {}
    done: dict[str, set[str]] = {}
    answered: set[str] = set()
    held: set[str] = set()
    drawings, last, last_answered = False, "", set[str]()
    for _, record in _records(path):
        kind = record["k"]
        if kind == "task":
            drawings = record.get("surface") == "cad"
        elif kind == "file":
            last, last_answered = str(record.get("f")), set()
            totals[last] = _total(record.get("n"))
        elif kind == "final" and record.get("f"):
            done.setdefault(str(record["f"]), set()).add(str(record.get("s")))
        elif kind in ("answer", "mixed"):
            answered.add(str(record.get("s")))
            last_answered.add(str(record.get("s")))
        elif kind == "review":
            held.add(str(record.get("s")))
    if drawings and last and not done.get(last):
        done[last] = last_answered
    for sources in done.values():
        sources -= held
    if "*" in totals:
        done["*"] = done.get("*", set()) | answered
    progress: dict[str, tuple[int, int]] = {}
    for name, total in totals.items():
        count = len(done.get(name, ()))
        # 不知道总数：当还差一段，弹窗照样能接着翻，付过钱的回答不会丢下不用。
        progress[name] = (count + 1, count) if total == _UNKNOWN_TOTAL else (total, min(total, count))
    return progress


def start_record(
    path: Path, *, surface: str, target_lang: str, files: Iterable[str], replay: Replay | None = None
) -> LedgerWriter:
    """开一份新记录，并把上次的整份抄过来：下次续译只读最近一份，之后停在哪一步，付过钱的回答都还在。

    先写临时文件，抄完再换成正式名：抄到一半断了、写不进时没有正式文件，下次照样读更早那份。"""
    if replay is None:
        writer = LedgerWriter(path)
        writer.task(surface=surface, target_lang=target_lang, files=files)
        return writer
    staging = Path(f"{path}.opening")
    writer = LedgerWriter(staging)
    writer.task(surface=surface, target_lang=target_lang, files=files)
    replay.carry(writer)
    writer.path = Path(path)
    if not writer._failed:
        try:
            staging.replace(path)
        except OSError as exc:
            writer._failed = True
            logger.warning(f"[续译记录] 换不成正式记录 {path}：{exc!r}，这次不记，下次仍接着上次那份")
    if writer._failed:
        try:
            staging.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug(f"[续译记录] 没抄完的临时记录删不掉 {staging}：{exc!r}")
    return writer


def open_for_task(
    work_dir: Path | None,
    *,
    kind: str,
    surface: str,
    target_lang: str,
    files: Iterable[Any],
    resume_output_dir: Path | str | None,
    log: Any = None,
) -> tuple[LedgerWriter | None, Replay | None]:
    """Excel、Word 执行器用：这次记到过程目录 ``work_dir``，并读上一次（``resume_output_dir``
    里这些文件没做完的那次）的记录。没有过程目录时两样都是 None，什么都不记不读。"""
    files = list(files)
    replay: Replay | None = None
    if resume_output_dir:
        previous = process_artifacts.latest_resumable(
            Path(resume_output_dir), kind, having=LEDGER_NAME, files=files, target_lang=target_lang
        )
        ledger = (previous or Path(resume_output_dir)) / LEDGER_NAME
        if ledger.is_file():
            replay = load([ledger])
            finals, answered = replay.counts()
            if log is not None:
                log("INFO", f"接着上次翻译：上次已定稿 {finals} 段，另有 {answered} 段的回答已付费")
    if work_dir is None:
        return None, replay
    writer = start_record(
        Path(work_dir) / LEDGER_NAME, surface=surface, target_lang=target_lang,
        files=[str(Path(getattr(f, "path", f))) for f in files], replay=replay,
    )
    return writer, replay


def _same_language(one: str, other: Any) -> bool:
    return one.split("-")[0].lower() == str(other or "").split("-")[0].lower()


def previous_finals(
    output_dir: Path | str | None, *, kind: str, target_lang: str, files: Iterable[Any] = ()
) -> list[tuple[str, str]]:
    """``files`` 在 ``output_dir`` 上次没做完的任务记下的（原文, 定稿译文），同一句可能有几条。

    译成别的语言的那次不算：输出到源目录时，几种语言的成品在同一个文件夹里。"""
    if not output_dir:
        return []
    previous = process_artifacts.latest_resumable(
        Path(output_dir), kind, having=LEDGER_NAME, files=files, target_lang=target_lang
    )
    if previous is None or (read_task(previous / LEDGER_NAME) or {}).get("target") != target_lang:
        return []
    groups = load([previous / LEDGER_NAME]).finals.values()
    return [(source, final[0]) for group in groups for source, final in group.items()]


class MixedMemo:
    """夹杂多种语言那一路（``core.mixed_language``）的记账：记过的交回，新的记下。"""

    def __init__(self, fp: str, replay: Replay | None, writer: LedgerWriter | None) -> None:
        self._fp = fp
        self._replay = replay
        self._writer = writer

    def _key(self, translation_only: bool) -> str:
        # 只留译文时问法不同，两种输出方式的回答不能混用。
        return f"{self._fp}:{'only' if translation_only else 'both'}"

    def get(self, source: str, *, translation_only: bool) -> MixedAnswer | None:
        entry = self._replay.mixed.get(self._key(translation_only), {}).get(source) if self._replay else None
        if entry is not None:
            self.put(source, entry, translation_only=translation_only)
        return entry

    def put(self, source: str, entry: MixedAnswer, *, translation_only: bool) -> None:
        if self._writer is not None:
            self._writer.mixed(self._key(translation_only), source, entry)


class ReplayEngine:
    """包住这个文件送模型用的引擎：记过回答的句子交回同一个回答（不发请求），其余照常发、交回后记下来。

    ``keep_echo``：原样交回、报的又是目标语言的也记（CAD 请模型认语种：「已是目标语言」不必再问）。
    包在段内格式引擎外面时，交回记过的回答同时把模型带回的带标记版本放回段内格式引擎，补标记那一步就不再问模型。
    """

    # engines.base_engine.engine_supports_chat 等据此看里面那个引擎
    _delegates_capabilities = True

    def __init__(
        self, inner: Any, *, fp: str, replay: Replay | None, writer: LedgerWriter | None, keep_echo: bool = False
    ) -> None:
        self.inner = inner
        self._keep_echo = keep_echo
        self._fp = fp
        self._replay = replay
        self._writer = writer
        #: ``core.mixed_language`` 从它读（外面再包几层也转得到）。
        self.mixed_memo = MixedMemo(fp, replay, writer)
        #: 这次从记录里交回的条数（日志用）。
        self.replayed = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _marks(self) -> dict[str, Any] | None:
        table = getattr(self.inner, "marked_translations", None)
        return table if isinstance(table, dict) else None

    def _split(self, texts: list[str]) -> tuple[dict[str, Answer], list[str]]:
        hits: dict[str, Answer] = {}
        misses: list[str] = []
        for text in texts:
            if text in hits:
                continue
            entry = self._replay.take(self._fp, text) if self._replay is not None else None
            if entry is None:
                misses.append(text)
            else:
                hits[text] = entry
        return hits, misses

    def _give_back(self, hits: Mapping[str, Answer]) -> None:
        if self._replay is not None:
            for text, entry in hits.items():
                self._replay.put_back(self._fp, text, entry)

    def _accept_replay(self, hits: Mapping[str, Answer]) -> None:
        # 混合批次请求失败会退回命中项。成功后才按使用顺序续记，避免重试时同一句多出一版。
        table = self._marks()
        for text, entry in hits.items():
            value, marked, lang, eligible = entry
            fresh = self._replay is None or self._replay.settle(self._fp, text, entry)
            if self._writer is not None and fresh:
                self._writer.answer(self._fp, text, value, marked=marked, lang=lang, eligible=eligible)
            if table is not None and marked is not None:
                table[text] = tuple(marked)
        self.replayed += len(hits)

    def _record(self, text: str, value: str, lang: str = "", eligible: bool = False) -> None:
        if self._writer is None or not isinstance(value, str):
            return
        table = self._marks()
        self._writer.answer(self._fp, text, value, marked=(table or {}).get(text), lang=lang, eligible=eligible)

    def _record_batch(self, misses: list[str], answered: Mapping[str, str] | None) -> None:
        for text, value in (answered or {}).items():
            if text in misses and value != text:
                self._record(text, value)

    def _record_items(self, items: Iterable[Any]) -> None:
        for item in items:
            text, value = getattr(item, "source_text", None), getattr(item, "translation", None)
            lang = str(getattr(item, "source_lang", "") or "")
            if not (isinstance(text, str) and isinstance(value, str) and value):
                continue
            if value != text or (self._keep_echo and lang and _same_language(lang, getattr(item, "target_lang", ""))):
                self._record(text, value, lang, bool(getattr(item, "tm_eligible", False)))

    def translate_batch(self, texts, target_lang, system_prompt, source_lang="zh"):
        hits, misses = self._split(list(texts))
        out: dict[str, str] = {}
        if misses:
            try:
                answered = self.inner.translate_batch(misses, target_lang, system_prompt, source_lang=source_lang)
            except PartialBatchError as exc:
                # 漏了几条，其余已付费、上层会收下：先记下来，停在补问那一步时下次不用重付。
                # 上次的回答一起交上去：上层只再问漏的那几条，不会回来取它们。
                self._record_batch(misses, exc.partial)
                self._accept_replay(hits)
                exc.partial.update({text: entry[0] for text, entry in hits.items()})
                raise
            except BaseException:
                self._give_back(hits)
                raise
            out.update(answered or {})
            self._record_batch(misses, answered)
        self._accept_replay(hits)
        for text, (value, _marked, _lang, _eligible) in hits.items():
            out[text] = value
        return out

    def translate_batch_with_sources(self, texts, target_lang, system_prompt, source_lang="auto"):
        from core.language_preflight import TranslationLanguageResult

        hits, misses = self._split(list(texts))
        replayed = {
            text: TranslationLanguageResult(
                text, value, source_lang=lang or source_lang, target_lang=target_lang, tm_eligible=eligible
            )
            for text, (value, _marked, lang, eligible) in hits.items()
        }
        results: list[Any] = []
        if misses:
            try:
                answered = self.inner.translate_batch_with_sources(
                    misses, target_lang, system_prompt, source_lang=source_lang
                )
            except PartialBatchError as exc:
                # 同 translate_batch。
                self._record_items(exc.partial.values())
                self._accept_replay(hits)
                exc.partial.update(replayed)
                raise
            except BaseException:
                self._give_back(hits)
                raise
            results.extend(answered or ())
            self._record_items(results)
        self._accept_replay(hits)
        results.extend(replayed.values())
        order = {text: index for index, text in enumerate(texts)}
        results.sort(key=lambda item: order.get(getattr(item, "source_text", ""), len(order)))
        return results


__all__ = [
    "LEDGER_NAME",
    "LedgerWriter",
    "Replay",
    "MixedMemo",
    "ReplayEngine",
    "file_progress",
    "fingerprint",
    "load",
    "open_for_task",
    "read_task",
    "start_record",
    "term_signature",
]
