// 复核小窗「按要求重译」的几块：输入栏、回来后的删增标注和说明、「同样的问题」、「以后的文件也这样译吗」卡片、一起改对照单。
//
// maple 12-06 定稿：输入栏是「改成」下面单独一栏（标签 + 带边框的输入框 + 没输入时也露出的灰色「重译 ↵」），
// 发送按钮不用蓝色；结果放进「改成」不自动确定；卡片里记忆库默认勾、只用于这个文件夹，我的规则默认不勾。
// 状态和接口在 tasks-review-edit.ts / api/review_ask_service.py。

import type { ReviewAsk, ReviewAskBatchItem, ReviewAskScope, ReviewAskSuggestion, ReviewAskWarning } from "../api-client";
import { createButton, createChip, openMenu, openModal, setButtonLabel } from "../components";
import { fmtNum, t } from "../i18n";
import { icon } from "../icons";
import { FIT_CLIP, fitPlaceholder } from "../text-fit";
import "./tasks-review-ask.css";

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  props: { className?: string; text?: string } = {},
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (props.className) node.className = props.className;
  if (props.text !== undefined) node.textContent = props.text;
  return node;
}

// ── 删增标注 ─────────────────────────────────────────────

/** 中日韩逐字、其余按词（连同后面的空格）切开。 */
function tokens(text: string): string[] {
  return text.match(/[　-鿿가-힯＀-￯]|[^\s　-鿿가-힯＀-￯]+\s*|\s+/gu) ?? [];
}

/** 和模型译文比的删 / 增：最长公共子序列，太长时只标首尾不同的那一段。 */
export function diffNodes(before: string, after: string): HTMLElement {
  const wrap = el("span", { className: "rva-diff-text" });
  const a = tokens(before);
  const b = tokens(after);
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head += 1;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail += 1;
  const midA = a.slice(head, a.length - tail);
  const midB = b.slice(head, b.length - tail);
  const ops: { kind: "same" | "del" | "ins"; text: string }[] = [];
  if (midA.length * midB.length <= 40000) {
    const n = midA.length;
    const m = midB.length;
    const table: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0));
    for (let i = n - 1; i >= 0; i -= 1) {
      for (let j = m - 1; j >= 0; j -= 1) {
        table[i][j] = midA[i] === midB[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < n || j < m) {
      if (i < n && j < m && midA[i] === midB[j]) {
        ops.push({ kind: "same", text: midA[i] });
        i += 1;
        j += 1;
      } else if (j < m && (i >= n || table[i][j + 1] >= table[i + 1][j])) {
        ops.push({ kind: "ins", text: midB[j] });
        j += 1;
      } else {
        ops.push({ kind: "del", text: midA[i] });
        i += 1;
      }
    }
  } else {
    ops.push({ kind: "del", text: midA.join("") }, { kind: "ins", text: midB.join("") });
  }
  // 夹在两处改动中间的一个字（「栏杆」→「护栏」里的「栏」）不单独算相同：整段标成删掉、加上，读起来才是一个词换一个词。
  for (let index = 1; index < ops.length - 1; index += 1) {
    const op = ops[index];
    if (op.kind === "same" && op.text.trim().length <= 1 && ops[index - 1].kind !== "same" && ops[index + 1].kind !== "same") {
      ops.splice(index, 1, { kind: "del", text: op.text }, { kind: "ins", text: op.text });
      index += 1;
    }
  }
  // 连在一起的删、增：先删后增。
  const grouped: typeof ops = [];
  for (let index = 0; index < ops.length; ) {
    if (ops[index].kind === "same") {
      grouped.push(ops[index]);
      index += 1;
      continue;
    }
    let del = "";
    let ins = "";
    while (index < ops.length && ops[index].kind !== "same") {
      if (ops[index].kind === "del") del += ops[index].text;
      else ins += ops[index].text;
      index += 1;
    }
    if (del) grouped.push({ kind: "del", text: del });
    if (ins) grouped.push({ kind: "ins", text: ins });
  }
  ops.splice(0, ops.length, ...grouped);
  const merged: typeof ops = [];
  for (const op of [{ kind: "same" as const, text: a.slice(0, head).join("") }, ...ops, { kind: "same" as const, text: a.slice(a.length - tail).join("") }]) {
    if (!op.text) continue;
    const last = merged[merged.length - 1];
    if (last && last.kind === op.kind) last.text += op.text;
    else merged.push({ ...op });
  }
  for (const op of merged) {
    if (op.kind === "same") wrap.append(document.createTextNode(op.text));
    else wrap.append(el(op.kind, { text: op.text }));
  }
  return wrap;
}

export function warningText(warning: ReviewAskWarning): string {
  return t(warning.text, ...(warning.args ?? []));
}

// ── 输入栏 ───────────────────────────────────────────────

export interface AskBarOptions {
  ask: ReviewAsk | null | undefined;
  /** 只能查看的任务、正在写回：输入栏禁用，写原因。 */
  disabledReason: string;
  onSend: (request: string) => void;
  onCancel: () => void;
  /** 从「改成」按 Tab 进来、回车发送；发送后保留在输入框里的字。 */
  draft: string;
  onDraft: (value: string) => void;
}

/** 「改成」下面的「让模型改这句」一栏。 */
export function renderAskBar(options: AskBarOptions): { field: HTMLElement; input: HTMLInputElement | null } {
  const { ask } = options;
  const field = el("div", { className: "rve-field rva-ask" });
  const label = el("div", { className: "rva-alabel" });
  const running = ask?.state === "running";
  const ready = ask?.state === "ready";
  const hint = options.disabledReason ? "" : running ? "" : ready ? t("还不满意可以接着说") : t("用中文说就行，回车发送");
  label.append(el("span", { className: "rve-label", text: t("让模型改这句") }));
  if (hint) label.append(el("span", { className: "k", text: hint }));
  field.append(label);
  const box = el("div", { className: "rva-box" });
  field.append(box);
  if (running && ask) {
    box.classList.add("wait");
    const busy = el("span", { className: "busy" });
    const clip = ask.request.length > 24 ? `${ask.request.slice(0, 24)}…` : ask.request;
    busy.append(el("span", { className: "rva-spin" }), el("span", { className: FIT_CLIP, text: t("正在按「{0}」重译，回来后放进「改成」等你确定", clip) }));
    box.append(busy, createButton({ label: t("取消"), size: "mini", variant: "ghost", onClick: () => options.onCancel() }));
    return { field, input: null };
  }
  const input = document.createElement("input");
  input.type = "text";
  input.className = "rva-input";
  input.setAttribute("aria-label", t("让模型改这句"));
  const longPlaceholder = ready ? t("比如：「提交给」改成「报送」") : t("比如：garde-corps 都译成「护栏」；公司名 CIVISAFE 不要翻");
  const shortPlaceholder = ready ? t("输入调整要求…") : t("输入修改要求…");
  input.placeholder = longPlaceholder;
  input.title = longPlaceholder;
  requestAnimationFrame(() => fitPlaceholder(input, longPlaceholder, shortPlaceholder));
  input.value = options.draft;
  const send = createButton({ label: t("重译"), size: "mini", disabled: true, onClick: () => submit() });
  send.classList.add("rva-send");
  send.append(el("kbd", { text: "↵" }));
  const sync = () => {
    const has = Boolean(input.value.trim());
    send.disabled = !has || Boolean(options.disabledReason);
    send.classList.toggle("go-on", has);
  };
  function submit(): void {
    const value = input.value.trim();
    if (!value || options.disabledReason) return;
    options.onSend(value);
  }
  input.addEventListener("input", () => {
    options.onDraft(input.value);
    sync();
  });
  input.addEventListener("keydown", (event) => {
    // 输入法选字时的回车不算发送；Ctrl+Enter 交给小窗（确定，下一条）。
    if (event.key === "Enter" && !event.isComposing && !event.ctrlKey && !event.metaKey) {
      event.preventDefault();
      event.stopPropagation();
      submit();
    }
  });
  input.addEventListener("focus", () => box.classList.add("focus"));
  input.addEventListener("blur", () => box.classList.remove("focus"));
  box.addEventListener("mousedown", (event) => {
    if (event.target === box) {
      event.preventDefault();
      input.focus();
    }
  });
  box.append(icon("wand", { size: "sm" }), input, send);
  if (options.disabledReason) {
    input.disabled = true;
    box.classList.add("off");
    field.append(el("div", { className: "rve-hint", text: options.disabledReason }));
  }
  sync();
  return { field, input };
}

// ── 回来以后：标签行、删增、说明、提示 ───────────────────

export function renderAskResult(ask: ReviewAsk, model: string, onRevert: () => void): { badge: HTMLElement; extras: HTMLElement[] } {
  const badge = el("span", { className: "rva-lrow-extra" });
  badge.append(createChip({ label: t("按你的要求重译"), tone: "tint" }));
  const revert = el("button", { className: "rva-link" });
  revert.type = "button";
  revert.append(icon("restart", { size: "sm" }), el("span", { text: t("退回重译前") }));
  revert.addEventListener("click", onRevert);
  badge.append(revert);
  const extras: HTMLElement[] = [];
  const translation = ask.translation ?? "";
  if (ask.unchanged) {
    extras.push(el("div", { className: "rva-note", text: t("译文没有改动。") }));
  } else if (model.trim() && translation.trim() !== model.trim()) {
    const diff = el("div", { className: "rva-diff" });
    diff.append(el("span", { className: "muted", text: t("和模型译文比：") }), diffNodes(model, translation));
    extras.push(diff);
  }
  if (ask.note) {
    const note = el("div", { className: "rva-note" });
    note.append(el("span", { text: t("模型说明：") }), document.createTextNode(ask.note));
    extras.push(note);
  }
  for (const warning of ask.warnings ?? []) {
    const line = el("div", { className: "rva-warn" });
    line.append(icon("warn", { size: "sm" }), el("span", { text: warningText(warning) }));
    extras.push(line);
  }
  if (ask.error) {
    const line = el("div", { className: "rva-error" });
    line.append(icon("warn", { size: "sm" }), el("span", { text: t("「{0}」没有重译成：{1}", ask.failed_request ?? "", t(ask.error)) }));
    extras.push(line);
  }
  return { badge, extras };
}

export function renderAskError(ask: ReviewAsk, onRetry: () => void): HTMLElement {
  const line = el("div", { className: "rva-error" });
  line.append(icon("warn", { size: "sm" }), el("span", { text: ask.error ? t(ask.error) : t("请求模型时出错，这条没有改。可以再试一次。") }));
  const retry = createButton({ label: t("再试一次"), size: "mini", variant: "ghost", onClick: onRetry });
  line.append(retry);
  return line;
}

// ── 同样的问题，一起改 ───────────────────────────────────

export function renderSimilar(ask: ReviewAsk, onStart: () => void, onOpen: () => void): HTMLElement | null {
  const count = ask.similar?.count ?? 0;
  const batch = ask.batch;
  if (!count && !ask.similar?.adopted) return null;
  const box = el("div", { className: "rva-same" });
  const text = el("span", { className: "t" });
  if (!count) {
    text.textContent = t("已一起改 {0} 处，在「已处理」里能逐条看、撤销。", ask.similar?.adopted ?? 0);
    box.append(text);
    return box;
  }
  const terms = (ask.similar?.terms ?? []).map((term) => t("「{0}」", term)).join(t("、"));
  text.textContent = terms
    ? t("这份文件里还有 {0} 处同样的问题（{1}）。", fmtNum(count), terms)
    : t("这份文件里还有 {0} 处同样的问题。", fmtNum(count));
  box.append(text);
  if (batch?.state === "running") {
    const busy = el("span", { className: "busy" });
    busy.append(el("span", { className: "rva-spin" }), el("span", { text: t("正在一起改…") }));
    box.append(busy);
  } else if (batch?.state === "ready") {
    box.append(createButton({ label: t("看看改成什么样"), size: "mini", onClick: onOpen }));
  } else {
    if (batch?.state === "failed") {
      const reason = batch.error ? t(batch.error) : t("没有改成，可以再试一次。");
      text.append(el("span", { className: "rva-error-inline", text: ` ${reason}` }));
    }
    box.append(createButton({ label: t("一起改这 {0} 处", fmtNum(count)), size: "mini", onClick: onStart }));
  }
  return box;
}

export interface BatchDialogOptions {
  items: ReviewAskBatchItem[];
  terms: string[];
  describe: (item: ReviewAskBatchItem) => string;
  onAdopt: (chosen: ReviewAskBatchItem[]) => Promise<void>;
  onCancel: () => void;
}

/** 回来后的对照单：每处写位置、原文里的词标黄、译文标删增；默认全选，三态「全选」。 */
export function openBatchDialog(options: BatchDialogOptions): void {
  const chosen = new Set(options.items.map((_item, index) => index));
  const list = el("div", { className: "rvb-list" });
  const allRow = el("label", { className: "rvb-all" });
  const all = document.createElement("input");
  all.type = "checkbox";
  const allText = el("b", { text: t("全选") });
  const count = el("span", { className: "n" });
  allRow.append(all, allText, count);
  const rows: HTMLElement[] = [];
  let primary: HTMLButtonElement | null = null;

  function highlight(text: string): HTMLElement {
    const wrap = el("div", { className: "rvb-src" });
    const terms = options.terms.filter(Boolean);
    if (!terms.length) {
      wrap.textContent = text;
      return wrap;
    }
    const pattern = new RegExp(`(${terms.map((term) => term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "giu");
    for (const part of text.split(pattern)) {
      if (!part) continue;
      if (terms.some((term) => term.toLocaleLowerCase() === part.toLocaleLowerCase())) wrap.append(el("mark", { className: "hl", text: part }));
      else wrap.append(document.createTextNode(part));
    }
    return wrap;
  }

  function sync(): void {
    const n = chosen.size;
    const total = options.items.length;
    all.checked = n === total;
    all.indeterminate = n > 0 && n < total;
    count.textContent = t("已选 {0} / {1}", fmtNum(n), fmtNum(total));
    rows.forEach((row, index) => row.classList.toggle("off", !chosen.has(index)));
    if (primary) {
      primary.disabled = n === 0;
      const label = n === total ? t("全部采用（{0} 处）", fmtNum(total)) : t("采用所选 {0} 处", fmtNum(n));
      setButtonLabel(primary, label);
    }
  }

  options.items.forEach((item, index) => {
    const row = el("label", { className: "row" });
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = true;
    box.addEventListener("change", () => {
      if (box.checked) chosen.add(index);
      else chosen.delete(index);
      sync();
    });
    const body = el("div", { className: "rvb-body" });
    body.append(el("div", { className: "where", text: options.describe(item) }), highlight(item.source));
    const diff = el("div", { className: "rva-diff" });
    diff.append(diffNodes(item.current, item.translation));
    body.append(diff);
    row.append(box, body);
    rows.push(row);
    list.append(row);
  });
  all.addEventListener("change", () => {
    const on = chosen.size < options.items.length;
    chosen.clear();
    if (on) options.items.forEach((_item, index) => chosen.add(index));
    list.querySelectorAll<HTMLInputElement>("input[type=checkbox]").forEach((box) => {
      box.checked = on;
    });
    sync();
  });
  const wrap = el("div", { className: "rvb" });
  wrap.append(allRow, list);
  const handle = openModal({
    tone: "tint",
    icon: "wand",
    title: t("一起改这 {0} 处", fmtNum(options.items.length)),
    body: [t("已按你的要求请模型重译。采用的会放进「已处理」，和手改的一样，最后点「按修改更新译文」写进文件。"), wrap],
    wide: true,
    actions: [
      { label: t("取消"), onClick: () => options.onCancel() },
      {
        label: t("全部采用（{0} 处）", fmtNum(options.items.length)),
        variant: "primary",
        onClick: async () => {
          await options.onAdopt(options.items.filter((_item, index) => chosen.has(index)));
        },
      },
    ],
  });
  handle.element.classList.add("rvb-modal");
  primary = handle.element.querySelector<HTMLButtonElement>(".macts .btn.pri");
  sync();
}

// ── 以后的文件也这样译吗 ─────────────────────────────────

export interface PickState {
  checked: boolean;
  scope: string;
}

function scopeLabel(scope: string, info: ReviewAskScope | undefined): string {
  if (!scope) return t("用于所有文件");
  if (info && scope === info.file) return t("只用于文件名含「{0}」的文件", scope);
  return t("只用于「{0}」文件夹", scope);
}

function suggestionText(item: ReviewAskSuggestion): string {
  if (item.kind === "memory") return `${item.source} → ${item.target}`;
  if (item.kind === "keep") return t("「{0}」保持原文，不翻译", item.source);
  if (item.kind === "forbid") return t("译文里不能出现「{0}」", item.source);
  return t("把这句要求存下来：{0}", item.text);
}

/** 卡片；``picks`` 是这一条的勾选状态（换条目再回来不丢）。 */
export function renderKeepCard(ask: ReviewAsk, picks: Map<string, PickState>): HTMLElement | null {
  const items = ask.suggestions ?? [];
  if (!items.length) return null;
  const info = ask.scope;
  const fallback = info?.default.value ?? "";
  const card = el("div", { className: "rva-keep" });
  const head = el("div", { className: "h" });
  head.append(el("b", { text: t("以后的文件也这样译吗") }), el("span", { text: t("不勾就只改这份文件") }));
  card.append(head);
  for (const item of items) {
    if (!picks.has(item.id)) picks.set(item.id, { checked: item.checked, scope: fallback });
    const state = picks.get(item.id)!;
    const row = el("div", { className: "rva-pick" });
    const label = el("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = state.checked;
    label.append(box, createChip({ label: item.kind === "memory" ? t("记忆库") : t("我的规则"), tone: "mute" }));
    label.append(el("span", { className: "what", text: suggestionText(item) }));
    row.append(label);
    const scope = el("span", { className: "scope" });
    const scopeText = el("span");
    const change = el("button", { className: "rva-link", text: t("改范围") });
    change.type = "button";
    const wide = el("div", { className: "rva-replace warn", text: t("选了所有文件：以后翻译的每一份文件都会这样译。") });
    const replaced = el("div", { className: "rva-replace" });
    const paint = () => {
      // 只说这个范围里真会被改掉的那条；别的文件在用的译法不动。
      const old = item.replaces_in ? item.replaces_in[state.scope] : item.replaces;
      replaced.textContent = old ? t("会把原来的「{0}」改成「{1}」", old, item.target) : "";
      replaced.hidden = !old;
      const base = scopeLabel(state.scope, info);
      // 没勾的规则也写出范围：勾上以后同样只用于这个文件夹（maple 12-06：规则绝不直接全局生效）。
      scopeText.textContent = `· ${base}`;
      wide.hidden = Boolean(state.scope) || !state.checked;
    };
    change.addEventListener("click", () => {
      const options: { label: string; scope: string }[] = [];
      for (const folder of info?.folders ?? []) options.push({ label: t("只用于「{0}」文件夹", folder), scope: folder });
      if (info?.file) options.push({ label: t("只用于文件名含「{0}」的文件", info.file), scope: info.file });
      options.push({ label: t("用于所有文件（以后翻译的所有文件都按它）"), scope: "" });
      openMenu(
        change,
        options.map((option) => ({
          label: option.label,
          onSelect: () => {
            state.scope = option.scope;
            paint();
          },
        })),
      );
    });
    box.addEventListener("change", () => {
      state.checked = box.checked;
      paint();
    });
    scope.append(scopeText, change);
    row.append(scope);
    row.append(replaced);
    row.append(wide);
    paint();
    card.append(row);
  }
  if (ask.only_here) card.append(el("div", { className: "rve-hint", text: t("你说了只管这一次，所以都没勾。") }));
  return card;
}
