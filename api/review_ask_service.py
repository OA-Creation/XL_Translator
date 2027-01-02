"""复核小窗「按要求重译」背后的服务（maple 12-06 定稿，交接单 review-ask-model/按要求重译_执行交接单.md）。

- 一条一次：用户说一句话 → 后台带上下文请这一页的文本翻译模型重译 → 结果存进 ``asks.json``，界面放进「改成」
  标「待确定」，**不自动确定**；关掉小窗不丢；
- 等模型时这一条锁住，「按修改更新译文」灰着（``running_count``）；
- 结果回来后：本地找这次任务里同样问题的段落（不花钱），用户点「一起改」才请模型，回来让用户勾选采用；
- 用户点「确定，下一条」时，按卡片上勾的存词条（记忆库，默认勾、只用于这个文件夹）和规则（我的规则，默认不勾，
  勾上也只用于这个文件夹，放进自动建的规则包「复核时添加」），存完可撤销。

模型调用、提示词和检查在 ``core.review_edit.ask``，认词条和规则在 ``core.review_edit.ask_terms``。
"""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from loguru import logger

from api.task_contracts import TaskConflictError, TaskInputError, TaskNotFoundError
from core.review_edit import ask as ask_core
from core.review_edit import ask_terms
from core.review_edit import store
from core.review_edit.cleanup import DATA_LOCK

RUNNING = "running"
READY = "ready"
FAILED = "failed"
RULE_PACK_NAME = "复核时添加"
_MAX_REQUEST = 500
_MAX_HISTORY = 4


def ask_id(file_key: str, key: str) -> str:
    return f"{file_key}\u0000{key}"


def _public(item: Mapping[str, Any]) -> dict[str, Any]:
    """交给界面的那份（不带内部用的令牌、路径）。"""
    hidden = {"token", "path", "similar_keys"}
    out = {key: value for key, value in item.items() if key not in hidden}
    batch = out.get("batch")
    if isinstance(batch, Mapping):
        out["batch"] = {key: value for key, value in batch.items() if key not in {"token", "left"}}
    return out


class ReviewAskService:
    def __init__(self, edit_service: Any) -> None:
        self._edit = edit_service
        self._lock = DATA_LOCK
        #: 上一次按卡片存下的词条、规则（存完提示里的「撤销」）：task_id → 撤销步骤。
        self._saved: dict[str, list[dict[str, Any]]] = {}
        # 存失败后自动撤回，但又没撤完的（规则正好被占用）：下次处理前先撤掉，免得存成两份。
        self._unfinished: dict[str, list[dict[str, Any]]] = {}

    def _store(self, task_id: str, asks: Mapping[str, Mapping[str, Any]]) -> None:
        """拿着 ``_lock`` 调。记录已被删掉的抛 TaskNotFoundError，不再写。"""
        self._edit._status(task_id)  # noqa: SLF001 - 同一组服务
        store.save_asks(task_id, asks)

    def _store_answer(self, task_id: str, asks: Mapping[str, Mapping[str, Any]]) -> None:
        try:
            self._store(task_id, asks)
        except TaskNotFoundError:
            logger.debug("[按要求重译] 等模型时任务记录已删除，结果不再保存")

    # ── 给复核页看 ───────────────────────────────────────

    def states(self, task_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            asks = store.load_asks(task_id)
        return {key: _public(item) for key, item in asks.items()}

    def running_count(self, task_id: str) -> int:
        with self._lock:
            asks = store.load_asks(task_id)
        return sum(1 for item in asks.values() if item.get("state") == RUNNING)

    # ── 找这一条 ─────────────────────────────────────────

    def _row(self, task_id: str, file_key: str, key: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        page = self._edit.page(task_id)
        file = next((item for item in page["files"] if str(item["key"]) == file_key), None)
        row = next((item for item in (file or {}).get("rows") or [] if str(item["key"]) == key), None)
        if file is None or row is None:
            raise TaskInputError("找不到这一条，请刷新后重试。")
        return page, file, row

    def _paths(self, task_id: str, page: Mapping[str, Any]) -> dict[str, str]:
        """文件键 → 原文件路径（只在后端用）。"""
        if page.get("kind") == "cad":
            review = self._edit._cad.review(task_id)  # noqa: SLF001 - 同一组服务
            return {str(file.get("key")): str(file.get("source_path") or "") for file in review.get("files") or []}
        ledger = store.load_ledger(task_id) or {}
        return {str(entry.get("key")): str(entry.get("path") or "") for entry in ledger.get("files") or []}

    # ── 按要求重译一条 ───────────────────────────────────

    def start(self, task_id: str, file_key: str, key: str, request: str, ui_lang: str = "zh") -> dict[str, Any]:
        request = " ".join(str(request or "").split())
        if not request:
            raise TaskInputError("请先写下要怎么改。")
        if len(request) > _MAX_REQUEST:
            raise TaskInputError(f"要求太长了，请写在 {_MAX_REQUEST} 个字以内。")
        self._edit._ensure_idle(task_id)  # noqa: SLF001
        page, file, row = self._row(task_id, file_key, key)
        if not page.get("rewritable"):
            raise TaskInputError(page.get("reason") or "这次任务只能查看，不能按要求重译。")
        if row.get("writable") is False:
            raise TaskInputError(str(row.get("reason") or "原文位于图片或不可安全擦除区域，无法原位改写"))
        ident = ask_id(file_key, key)
        token = uuid.uuid4().hex
        with self._lock:
            if page.get("kind") != "cad":
                self._edit._ledger(task_id)  # noqa: SLF001 - 读译文到这里之间可能刚被清空，不能再写回一份
            asks = store.load_asks(task_id)
            previous = asks.get(ident) or {}
            if previous.get("state") == RUNNING:
                raise TaskConflictError("这一条正在重译，请等它回来。", reason="review_ask_running")
            # 接着说第二句：带上上一轮的要求和结果（还没确定的那一轮）。
            history = list(previous.get("history") or [])
            if previous.get("state") == READY and previous.get("translation"):
                history.append({"request": previous.get("request") or "", "translation": previous.get("translation") or ""})
            item = {
                "file": file_key,
                "key": key,
                "request": request,
                "state": RUNNING,
                "token": token,
                # 重译前「改成」里的内容：「退回重译前」用。上一轮没确定时退回到最早那一版。
                "before": previous.get("before") if previous.get("state") == READY else (
                    row["source"] if row.get("kept") else row["current"]
                ),
                "history": history[-_MAX_HISTORY:],
                "started_at": time.time(),
            }
            asks[ident] = item
            self._store(task_id, asks)
        threading.Thread(
            target=self._run,
            args=(task_id, ident, token, ui_lang),
            daemon=True,
            name=f"review-ask-{task_id[:8]}",
        ).start()
        return {"ask": _public(item)}

    def cancel(self, task_id: str, file_key: str, key: str) -> dict[str, Any]:
        ident = ask_id(file_key, key)
        with self._lock:
            asks = store.load_asks(task_id)
            item = asks.get(ident)
            if item is None:
                return {"ask": None}
            if item.get("state") == RUNNING:
                # 回到上一轮（有待确定的上一轮就回到它，否则整条拿掉）。
                history = list(item.get("history") or [])
                asks.pop(ident, None)
                if history and item.get("before") is not None:
                    last = history[-1]
                    asks[ident] = {
                        **item, "state": READY, "request": last.get("request"), "translation": last.get("translation"),
                        "history": history[:-1], "token": "", "note": "", "warnings": [], "suggestions": [],
                    }
            else:
                asks.pop(ident, None)
            self._store(task_id, asks)
            return {"ask": _public(asks[ident]) if ident in asks else None}

    @staticmethod
    def _source_lang(
        task_id: str,
        ledger: Mapping[str, Any],
        *,
        file_key: str = "",
        page_num: Any = None,
    ) -> str:
        replay = store.load_replay(task_id) or {}
        source_lang = str((replay.get("request") or {}).get("source_lang") or "")
        if not source_lang and ledger.get("flow") == "pdf_pages":
            from core.formats.pdf.review_edit import pdf_ledger

            pdf_replay = pdf_ledger.load_pdf_replay(task_id) or {}
            rfile = (pdf_replay.get("files") or {}).get(str(file_key)) or {}
            page_meta = (rfile.get("pages") or {}).get(str(page_num or "")) or {}
            source_lang = str(page_meta.get("source_lang") or pdf_replay.get("source_lang") or "")
        return source_lang or "auto"

    def _context(self, task_id: str, page: Mapping[str, Any], file: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
        """请模型要用的：设置、引擎、提示词、本条内容、规则、词条。"""
        from core import engine_dispatcher
        from core.language_registry import get_target_lang_display
        from core.review_edit.memory import memory_pair
        from settings import load_settings

        ledger = store.load_ledger(task_id) or {}
        surface = str(ledger.get("surface") or ("cad" if page.get("kind") == "cad" else "") or "")
        target_lang = str(page.get("target_lang") or ledger.get("target_lang") or "")
        source_lang = self._source_lang(task_id, ledger, file_key=str(file["key"]), page_num=row.get("page"))
        path = self._paths(task_id, page).get(str(file["key"]), "")
        settings = engine_dispatcher.activate_translation_surface(copy.deepcopy(load_settings()), surface)
        base = engine_dispatcher.get_system_prompt(
            settings, target_lang=target_lang, source_lang=source_lang, page_key=surface
        )
        # 表单里填的内容不当前后文发给模型
        rows = [item for item in file.get("rows") or [] if not item.get("form_field") or item["key"] == row["key"]]
        index = next((i for i, item in enumerate(rows) if item["key"] == row["key"]), 0)

        def pair(item: Mapping[str, Any]) -> tuple[str, str]:
            return str(item["source"]), "" if item.get("kept") else str(item["current"])

        before = [pair(item) for item in rows[max(0, index - ask_core.NEIGHBOURS):index]]
        after = [pair(item) for item in rows[index + 1:index + 1 + ask_core.NEIGHBOURS]]
        terms: list[tuple[str, str]] = []
        related: list[tuple[str, str]] = []
        lang_pair = memory_pair(str(row["source"]), source_lang, target_lang)
        if lang_pair:
            try:
                from core.tm_terms import USAGE_ALWAYS, TermIndex

                index_ = TermIndex.load(target_lang, lang_pairs=[lang_pair], file_paths=[path] if path else ())
                for hit in index_.scan(str(row["source"])):
                    if not hit.expected:
                        continue
                    (terms if hit.usage == USAGE_ALWAYS else related).append((hit.source, hit.expected))
            except Exception as exc:  # noqa: BLE001 - 词条是附带的
                logger.debug(f"[按要求重译] 记忆库词条没取到：{exc!r}")
        rules = None
        try:
            from core.user_rules import store as rules_store
            from core.user_rules.session import RuleSession

            rules = RuleSession.build(
                rules_store.load().packs, target_lang=target_lang, surface=surface,
                preset=str(getattr(settings, "domain_preset", "") or ""), file_paths=[path] if path else (),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[按要求重译] 我的规则没取到：{exc!r}")
        return {
            "settings": settings,
            "base": base,
            "surface": surface,
            "target_lang": target_lang,
            "target_name": get_target_lang_display(target_lang) if target_lang else "",
            "source_lang": source_lang,
            "lang_pair": lang_pair,
            "path": path,
            "profile": str(ledger.get("profile") or ""),
            "before": before,
            "after": after,
            "terms": terms[:12],
            "related": related[:8],
            "rules": rules or None,
        }

    def _engine(self, settings: Any) -> Any:
        from core import engine_dispatcher
        from core.model_roles import ROLE_TRANSLATION, list_effective_role_connections

        connection_ids = tuple(
            connection.id
            for connection in list_effective_role_connections(settings, ROLE_TRANSLATION)
        )
        return engine_dispatcher.build_role_engine(
            settings,
            ROLE_TRANSLATION,
            connection_ids=connection_ids,
        )

    def _run(self, task_id: str, ident: str, token: str, ui_lang: str) -> None:
        update: dict[str, Any]
        try:
            update = self._ask(task_id, ident, token, ui_lang)
        except ask_core.AskError as exc:
            update = {"state": FAILED, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 请求出错写成红字，可重试
            from core.user_facing_errors import humanize_error

            logger.opt(exception=exc).info(f"[按要求重译] 请求失败：{exc!r}")
            update = {"state": FAILED, "error": humanize_error(exc) or "请求模型时出错，这条没有改。可以再试一次。"}
        with self._lock:
            asks = store.load_asks(task_id)
            item = asks.get(ident)
            if item is None or item.get("token") != token:
                return  # 已取消，或又发了新的一句
            if update.get("state") == FAILED and item.get("history"):
                # 接着说的那一句失败：上一轮的结果还在，照旧待确定，只多一行红字。
                last = item["history"][-1]
                update = {
                    "state": READY, "request": last.get("request"), "translation": last.get("translation"),
                    "history": item["history"][:-1], "error": update.get("error"),
                    "failed_request": item.get("request"),
                }
            item.update(update)
            item["finished_at"] = time.time()
            asks[ident] = item
            self._store_answer(task_id, asks)

    def _ask(self, task_id: str, ident: str, token: str, ui_lang: str) -> dict[str, Any]:
        with self._lock:
            item = dict(store.load_asks(task_id).get(ident) or {})
        if item.get("token") != token:
            return {}
        page, file, row = self._row(task_id, str(item["file"]), str(item["key"]))
        ctx = self._context(task_id, page, file, row)
        rules = ctx["rules"]
        source = str(row["source"])
        current = str(item.get("before") or "")
        request = str(item["request"])
        payload = ask_core.AskInput(
            source=source,
            current=current,
            request=request,
            target_lang=ctx["target_lang"],
            target_name=ctx["target_name"],
            reason=str(row.get("reason") or ""),
            before=ctx["before"],
            after=ctx["after"],
            terms=ctx["terms"],
            related=ctx["related"],
            rule_requirements=rules.requirements_for([source]) if rules else (),
            history=list(item.get("history") or []),
            profile=ctx["profile"],
            ui_lang=ui_lang,
        )
        system = ask_core.system_prompt(
            ctx["base"], target_name=ctx["target_name"], ui_lang=ui_lang, profile=ctx["profile"]
        )
        answer = ask_core.ask_one(self._engine(ctx["settings"]), system, payload)
        translation = answer.translation
        changed_terms = [a for a, _b in ask_terms.recognize_pairs(request)]
        warnings = ask_core.check(
            source, translation, target_lang=ctx["target_lang"], source_lang=ctx["source_lang"],
            terms=ctx["terms"], rules=rules, keep_terms=ask_terms.recognize_keeps(request), skip_terms=changed_terms,
        )
        existing: dict[str, str] = {}
        if ctx["lang_pair"]:
            from core import tm_manager

            for term in changed_terms:
                # 这个项目自己有一条就看那条，没有再看对所有文件生效的。
                here = ask_terms.default_scope(ctx["path"]) if ctx["path"] else ""
                entry = tm_manager.find_entry(term, ctx["lang_pair"], here) or tm_manager.find_entry(term, ctx["lang_pair"], "")
                if entry and entry.get("target"):
                    existing[term] = str(entry["target"])
        suggestions = [
            item_.to_dict()
            for item_ in ask_terms.suggestions_for(request, source=source, translation=translation, existing=existing)
        ]
        scope = ask_terms.scope_choices(ctx["path"]) if ctx["path"] else {"default": {"kind": "all", "value": ""}, "folders": [], "file": ""}
        for item_ in suggestions:
            if item_["kind"] == "memory" and ctx["lang_pair"]:
                # 存到哪个范围才会改掉哪条：换了范围，卡片上「会把原来的…」跟着变。
                found = {
                    value: self._replaced_entry(str(item_["source"]), str(item_["target"]), ctx["lang_pair"], value)
                    for value in {"", str(scope["default"]["value"]), str(scope["file"]), *scope["folders"]}
                }
                item_["replaces_in"] = {
                    value: entry["target"] for value, entry in found.items() if entry and entry["target"] != item_["target"]
                }
        similar = self._similar(task_id, page, request, skip=ident)
        return {
            "state": READY,
            "translation": translation,
            "note": answer.note,
            "warnings": warnings,
            "unchanged": translation.strip() == current.strip(),
            "suggestions": suggestions,
            "only_here": ask_terms.only_here(request),
            "scope": scope,
            "similar": {"count": len(similar), "terms": ask_terms.terms_in(request)},
            "similar_keys": similar,
            "error": "",
        }

    def _similar(self, task_id: str, page: Mapping[str, Any], request: str, *, skip: str) -> list[list[str]]:
        found: list[list[str]] = []
        edits = store.load_edits(task_id)
        for file in page.get("files") or []:
            rows = [
                row
                for row in file.get("rows") or []
                if ask_id(str(file["key"]), str(row["key"])) != skip and row.get("writable") is not False
            ]
            for row in ask_terms.similar_rows(
                rows, request=request, skip_key="\u0000", translation_of=lambda r: "" if r.get("kept") else r.get("current")
            ):
                if row.get("edited"):
                    continue  # 用户改过的，不论改在哪个文件里、有没有写回
                if str(row["key"]) in (edits.get(str(file["key"])) or {}) and row.get("pending"):
                    continue  # 用户自己改过的不再列
                found.append([str(file["key"]), str(row["key"])])
        return found

    # ── 确定 / 退回 ─────────────────────────────────────

    def settle(
        self,
        task_id: str,
        file_key: str,
        key: str,
        *,
        accept: bool,
        picks: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        """``accept``：点了「确定，下一条」（改成已由复核接口存好），按 ``picks`` 存词条和规则；
        否则是「退回重译前」：只拿掉这条的重译结果。"""
        ident = ask_id(file_key, key)
        with self._lock:
            self._undo(self._unfinished, task_id)
            asks = store.load_asks(task_id)
            item = asks.pop(ident, None)
            if item is not None and item.get("state") == RUNNING:
                raise TaskConflictError("这一条正在重译，请等它回来或先取消。", reason="review_ask_running")
            chosen = self._chosen(item, picks) if accept and item is not None else []
            # 要读的先读好再删这条：删了以后才发现读不了，重试时勾选的就找不到了。
            target = self._pick_target(task_id, item) if chosen and item is not None else None
            saved = {"memory": 0, "rules": 0}
            earlier = self._saved.get(task_id)
            try:
                if target is not None:
                    saved = self._save_picks(task_id, chosen, *target)
                self._store(task_id, asks)
            except Exception:
                # 这条还留着，用户会重试：已存的先撤掉，免得重试时存成两份。
                if target is not None:
                    self._unfinished[task_id] = self._saved.pop(task_id, [])
                    if earlier is not None:
                        self._saved[task_id] = earlier  # 上一条的提示可能还在，它的「撤销」照样要能用
                    self._undo(self._unfinished, task_id)
                raise
        return {"saved": saved}

    @staticmethod
    def _chosen(item: Mapping[str, Any], picks: Sequence[Mapping[str, Any]]) -> list[tuple[dict[str, Any], str]]:
        by_id = {str(s.get("id")): s for s in item.get("suggestions") or []}
        return [(by_id[str(p.get("id"))], str(p.get("scope") if p.get("scope") is not None else "")) for p in picks if str(p.get("id")) in by_id]

    def _pick_target(self, task_id: str, item: Mapping[str, Any]) -> tuple[str, str, str | None]:
        """存词条和规则要用的：目标语言、页面类型、语言对。"""
        from core.review_edit.memory import memory_pair

        page, _file, row = self._row(task_id, str(item["file"]), str(item["key"]))
        ledger = store.load_ledger(task_id) or {}
        target_lang = str(page.get("target_lang") or ledger.get("target_lang") or "")
        surface = str(ledger.get("surface") or ("cad" if page.get("kind") == "cad" else ""))
        source_lang = self._source_lang(task_id, ledger, file_key=str(item["file"]), page_num=row.get("page"))
        return target_lang, surface, memory_pair(str(row["source"]), source_lang, target_lang)

    @staticmethod
    def _replaced_entry(source: str, target: str, lang_pair: str, scope: str) -> dict[str, Any] | None:
        """按这个生效范围存下时会被改掉的词条；没有就另存一条。

        这个范围已有的那条，或自动保存的另一种译法。用户定给别的文件用的不改。"""
        from core import tm_manager

        exact = tm_manager.find_entry(source, lang_pair, scope or "")
        if exact is not None:
            return exact
        other = tm_manager.find_entry(source, lang_pair)
        row = tm_manager.entry_snapshot(int(str(other["id"]))) if other else None
        return other if row and tm_manager.replaceable_by_correction(row, target) else None

    def _save_picks(
        self, task_id: str, chosen: Sequence[tuple[Mapping[str, Any], str]], target_lang: str, surface: str, lang_pair: str | None
    ) -> dict[str, int]:
        from core import tm_manager

        undo: list[dict[str, Any]] = []
        with self._lock:
            self._saved[task_id] = undo  # 边存边记，存到一半出错也能撤
        memory = rules = 0
        new_rules = []
        for suggestion, scope in chosen:
            if suggestion.get("kind") == "memory":
                if not lang_pair:
                    continue
                a, b = str(suggestion["source"]), str(suggestion["target"])
                old = self._replaced_entry(a, b, lang_pair, scope)
                if old is None:
                    result = tm_manager.insert_manual_entry_detailed(
                        a, b, lang_pair, usage=tm_manager.USAGE_ALWAYS, scope=scope or ""
                    )
                    created = tm_manager.find_entry(a, lang_pair, scope or "") if result.changed else None
                    if created:
                        undo.append({"type": "tm_new", "id": created["id"]})
                        memory += 1
                    elif result.status == "unchanged":
                        memory += 1
                else:
                    before = tm_manager.entry_snapshot(int(str(old["id"])))
                    result = tm_manager.update_entry_full_detailed(
                        int(str(old["id"])), a, b, usage=tm_manager.USAGE_ALWAYS, scope=scope, allow_pinned=True
                    )
                    if result.changed:
                        undo.append({"type": "tm_update", "entry": before})
                        memory += 1
                    elif result.status == "unchanged":
                        memory += 1
                continue
            rule = self._rule_for(suggestion, scope=scope, target_lang=target_lang, surface=surface)
            if rule is not None:
                new_rules.append(rule)
        if new_rules:
            from core.user_rules import store as rules_store
            from core.user_rules.model import Pack, new_id

            library = rules_store.load()
            pack = next((p for p in library.packs if p.name == RULE_PACK_NAME and not p.imported), None)
            if pack is None:
                pack = Pack(id=new_id(), name=RULE_PACK_NAME, enabled=True)
                library.packs.append(pack)
            rules = len(new_rules)
            # 已有内容一样的不再加：上次没撤完就关了软件，重试时会碰到。
            held = [{**rule.to_dict(), "id": ""} for rule in pack.rules]
            added = [rule for rule in new_rules if {**rule.to_dict(), "id": ""} not in held]
            if added:
                pack.rules.extend(added)
                rules_store.save(library.packs)
                undo.append({"type": "rules", "pack": pack.id, "ids": [rule.id for rule in added]})
        return {"memory": memory, "rules": rules}

    @staticmethod
    def _rule_for(suggestion: Mapping[str, Any], *, scope: str, target_lang: str, surface: str) -> Any:
        from core.user_rules.model import (
            EXPECT_ABSENT,
            KIND_CHECK,
            KIND_PROTECT,
            KIND_REQUIRE,
            MODE_CONTAINS,
            MODE_REGEX,
            Match,
            Rule,
            When,
            validate_rule,
        )

        when = When(target_langs=[target_lang] if target_lang else [], paths=[scope] if scope else [])
        kind = suggestion.get("kind")
        word = str(suggestion.get("source") or "")
        if kind == "keep":
            rule = Rule(name=word[:60], kind=KIND_PROTECT, match=Match(MODE_CONTAINS, word), when=when)
        elif kind == "forbid":
            rule = Rule(
                name=f"译文里不能出现 {word}"[:60], kind=KIND_CHECK, match=Match(MODE_REGEX, r"\S"), when=when,
                expect=Match(MODE_CONTAINS, word, ignore_case=True), expect_kind=EXPECT_ABSENT,
                hint=f"译文里不能出现「{word}」"[:500],
            )
        elif kind == "requirement":
            text = str(suggestion.get("text") or "").strip()[:500]
            rule = Rule(name=text[:60], kind=KIND_REQUIRE, match=Match(MODE_REGEX, r"\S"), when=when, requirement=text)
        else:
            return None
        try:
            validate_rule(rule)
        except Exception as exc:  # noqa: BLE001 - 写不成规则就不存这一条
            logger.info(f"[按要求重译] 规则没存：{exc!r}")
            return None
        return rule

    def undo_saved(self, task_id: str) -> dict[str, Any]:
        """存完提示里的「撤销」：删掉刚存的词条和规则，改过的词条改回去。"""
        with self._lock:
            return {"undone": self._undo(self._saved, task_id)}

    @staticmethod
    def _undo(pending: dict[str, list[dict[str, Any]]], task_id: str) -> int:
        """撤掉 ``pending`` 里这个任务的各步，返回撤了几步；规则被占用时抛错，没撤的留在里面。"""
        steps = pending.pop(task_id, [])
        from core import tm_manager
        from core.user_rules import store as rules_store

        for step in reversed(steps):
            try:
                if step["type"] == "tm_new":
                    tm_manager.delete_entry(int(step["id"]), allow_pinned=True)
                elif step["type"] == "tm_update":
                    tm_manager.restore_entry(step["entry"])
                elif step["type"] == "rules":
                    library = rules_store.load()
                    for pack in library.packs:
                        if pack.id == step["pack"]:
                            pack.rules = [rule for rule in pack.rules if rule.id not in set(step["ids"])]
                    library.packs = [p for p in library.packs if p.rules or p.name != RULE_PACK_NAME]
                    rules_store.save(library.packs)
            except rules_store.RulesBusyError:
                pending[task_id] = steps[: steps.index(step) + 1]  # 没撤完的留着，可以再来一次
                raise
            except Exception as exc:  # noqa: BLE001 - 撤销尽量做，做不成记一行
                logger.warning(f"[按要求重译] 撤销没做完：{exc!r}")
        return len(steps)

    # ── 同样的问题，一起改 ───────────────────────────────

    def start_batch(self, task_id: str, file_key: str, key: str, ui_lang: str = "zh") -> dict[str, Any]:
        ident = ask_id(file_key, key)
        token = uuid.uuid4().hex
        with self._lock:
            asks = store.load_asks(task_id)
            item = asks.get(ident)
            if item is None or item.get("state") != READY or not item.get("similar_keys"):
                raise TaskInputError("没有同样问题的段落了，请刷新后重试。")
            if (item.get("batch") or {}).get("state") == RUNNING:
                raise TaskConflictError("正在一起改，请等它回来。", reason="review_ask_batch_running")
            item["batch"] = {"state": RUNNING, "token": token, "total": len(item["similar_keys"])}
            self._store(task_id, asks)
        threading.Thread(
            target=self._run_batch, args=(task_id, ident, token, ui_lang), daemon=True, name=f"review-ask-batch-{task_id[:8]}"
        ).start()
        return {"accepted": True}

    def _run_batch(self, task_id: str, ident: str, token: str, ui_lang: str) -> None:
        try:
            batch = self._batch(task_id, ident, ui_lang)
        except Exception as exc:  # noqa: BLE001 - 写成红字，可重试
            logger.opt(exception=exc).info(f"[按要求重译] 一起改失败：{exc!r}")
            batch = {"state": FAILED, "error": self._batch_error(exc)}
        with self._lock:
            asks = store.load_asks(task_id)
            item = asks.get(ident)
            if item is None or (item.get("batch") or {}).get("token") != token:
                return
            item["batch"] = batch
            self._store_answer(task_id, asks)

    def _batch(self, task_id: str, ident: str, ui_lang: str) -> dict[str, Any]:
        with self._lock:
            item = dict(store.load_asks(task_id).get(ident) or {})
        page, file, row = self._row(task_id, str(item["file"]), str(item["key"]))
        ctx = self._context(task_id, page, file, row)
        by_id = {
            ask_id(str(f["key"]), str(r["key"])): (f, r) for f in page["files"] for r in f.get("rows") or []
        }
        targets = [by_id[ask_id(a, b)] for a, b in item.get("similar_keys") or [] if ask_id(a, b) in by_id]
        rows = [
            {"key": ask_id(str(f["key"]), str(r["key"])), "source": str(r["source"]), "current": "" if r.get("kept") else str(r["current"])}
            for f, r in targets
        ]
        system = ask_core.system_prompt(
            ctx["base"], target_name=ctx["target_name"], ui_lang=ui_lang, profile=ctx["profile"], many=True
        )
        failure: ask_core.PartialAnswersError | None = None
        try:
            answers = ask_core.ask_many(self._engine(ctx["settings"]), system, request=str(item["request"]), rows=rows)
        except ask_core.PartialAnswersError as exc:
            # 后面的组出错：前面已拿到的照样给用户勾选，没拿到的等采用完再列出来。
            failure, answers = exc, exc.answers
        results = []
        for (f, r), sent in zip(targets, rows, strict=True):
            new = answers.get(sent["key"])
            if not new or new.strip() == sent["current"].strip():
                continue
            results.append({
                "file": str(f["key"]),
                "key": str(r["key"]),
                "file_name": f.get("name") or "",
                "source": sent["source"],
                "current": sent["current"],
                "translation": new,
                "location": r.get("location") or "",
                "order": r.get("order"),
            })
        batch = {"state": READY, "items": results, "total": len(rows), "missing": len(rows) - len(answers)}
        if failure is not None:
            if not results:
                raise failure.cause  # 没有可采用的，照整批失败写，可重试
            logger.opt(exception=failure.cause).info(f"[按要求重译] 一起改到一半出错，已拿到 {len(answers)}/{len(rows)} 条")
            batch["error"] = self._batch_error(failure.cause)
            batch["left"] = [
                [str(f["key"]), str(r["key"])] for (f, r), sent in zip(targets, rows, strict=True) if sent["key"] not in answers
            ]
        return batch

    @staticmethod
    def _batch_error(exc: Exception) -> str:
        from core.user_facing_errors import humanize_error

        return humanize_error(exc) or "请求模型时出错，没有改。可以再试一次。"

    def adopt_batch(self, task_id: str, file_key: str, key: str, chosen: Sequence[Mapping[str, str]]) -> dict[str, Any]:
        """采用勾选的几处：每处变成一条「已改」（待更新），在「已处理」里能逐条看、逐条撤销。"""
        ident = ask_id(file_key, key)
        with self._lock:
            asks = store.load_asks(task_id)
            item = asks.get(ident) or {}
            batch = item.get("batch") or {}
        if batch.get("state") != READY:
            raise TaskInputError("一起改的结果还没回来，请稍后。")
        wanted = {ask_id(str(c.get("file")), str(c.get("key"))) for c in chosen}
        # 模型回来以后用户又改过的（Word、Excel 包括在别的文件里改的）以用户的为准，不采用。
        now = {
            ask_id(str(f["key"]), str(r["key"])): "" if r.get("kept") else str(r["current"])
            for f in self._edit.page(task_id)["files"] for r in f.get("rows") or []
        }
        count = 0
        for result in batch.get("items") or []:
            ref = ask_id(result["file"], result["key"])
            if ref in wanted and now.get(ref) == result.get("current"):
                self._edit.save(task_id, result["file"], result["key"], result["translation"])
                count += 1
        left = self._still_open(task_id, batch.get("left") or [])
        with self._lock:
            asks = store.load_asks(task_id)
            if ident in asks:
                asks[ident].pop("batch", None)
                if left:  # 出错没问到的：写着原因，可以再点一次「一起改」
                    asks[ident]["batch"] = {"state": FAILED, "error": batch.get("error") or ""}
                asks[ident]["similar"] = {**(asks[ident].get("similar") or {}), "count": len(left), "adopted": count}
                asks[ident]["similar_keys"] = left
                self._store(task_id, asks)
        return {"adopted": count}

    def _still_open(self, task_id: str, refs: Sequence[Sequence[str]]) -> list[list[str]]:
        """``refs`` 里用户还没改过的（刚采用的同一句也算改过）。"""
        if not refs:
            return []
        open_rows = {
            (str(f["key"]), str(r["key"]))
            for f in self._edit.page(task_id)["files"] for r in f.get("rows") or []
            if not r.get("edited") and not r.get("pending")
        }
        return [[a, b] for a, b in refs if (a, b) in open_rows]

    def drop_batch(self, task_id: str, file_key: str, key: str) -> dict[str, Any]:
        ident = ask_id(file_key, key)
        with self._lock:
            asks = store.load_asks(task_id)
            if ident in asks:
                asks[ident].pop("batch", None)
                self._store(task_id, asks)
        return {"ok": True}
