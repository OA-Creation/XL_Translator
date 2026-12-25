// 顶栏「正在用的模型」：有任务在跑时，模型药丸不再按所在页面猜，而是把所有运行中任务
// 实际在用的模型按用途汇总、去重（maple 2026-12-01 选的方案一）。
//
// 数据来自每个任务开始时冻结的 model_snapshot（core/model_api_identity.py，按用途记下
// 模型、连接），加上任务中途换到备用连接后后端补的 live_connections
// （core/connection_switch_report.py → api/task_manager.py）。
// 这里只有汇总和小面板；药丸本身在 shell.ts 的 setModelPill，什么时候显示哪种在 model-pill.ts。

import { t } from "./i18n";
import { FIT_CLIP } from "./text-fit";
import "./running-models.css";
import { leaveAndRemove } from "./motion";

/** 一个运行中任务交给这里的东西。surfaceLabel 是函数：换界面语言后重画时取新语言的名字。 */
export interface RunningTaskModels {
  surfaceLabel: () => string;
  modelSnapshot: Record<string, unknown> | undefined;
  liveConnections: Record<string, unknown> | undefined;
}

/** 面板里的一行：某个用途上的一个模型（同用途、同模型、同连接的任务合成一行）。 */
export interface RunningModelRow {
  role: string;
  /** 显示用的模型名（本地模型带「本地 · 」前缀，和空闲时的药丸一致）。 */
  model: string;
  connectionLabel: string;
  /** 中途换到了备用连接（不是任务开始时分到的那条）。 */
  switched: boolean;
  /** 各类任务各几个，按第一次出现的顺序。 */
  tasks: Array<{ label: string; count: number }>;
}

// 用途的先后：药丸上显示第一行的模型，文本翻译优先。
const ROLE_ORDER = ["translation", "image", "cleaner", "pdf_review", "light_review"];

/** 逐页审核（pdf_review）用的可能是轻度复核，也可能是统一与复核：任务快照里的名称说明是哪个。 */
export function roleInUse(role: string, label: unknown): string {
  return role === "pdf_review" && label === "轻度复核模型" ? "light_review" : role; // i18n-ignore 与后端存的原文比较
}

/** 用途的正式名（设置页用途卡的叫法，去掉「模型」二字）。 */
export function roleUseLabel(role: string): string {
  switch (role) {
    case "translation":
      return t("文本翻译");
    case "image":
      return t("图像翻译");
    case "light_review":
      return t("轻度复核");
    // 旧版本叫「图像翻译审核」「记忆库清洗」。
    case "pdf_review":
    case "cleaner":
      return t("统一与复核");
    default:
      return role;
  }
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function str(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function roleRank(role: string): number {
  const index = ROLE_ORDER.indexOf(role);
  return index < 0 ? ROLE_ORDER.length : index;
}

/** 把运行中任务按用途汇总成面板的行，用途按 ROLE_ORDER 排。没有模型快照的（老记录）不算。 */
export function summarizeRunningModels(running: RunningTaskModels[]): RunningModelRow[] {
  const rows = new Map<string, RunningModelRow>();
  for (const task of running) {
    const snapshot = record(task.modelSnapshot);
    const live = record(task.liveConnections);
    const label = task.surfaceLabel();
    for (const [role, raw] of Object.entries(snapshot)) {
      const frozen = record(raw);
      const frozenModel = str(frozen.model);
      const use = roleInUse(role, frozen.label);
      if (!frozenModel) continue;
      const startedOn = str(frozen.pool_connection_id);
      const now = record(live[role]);
      const nowId = str(now.connection_id);
      // 换回了开始时那条（主连接网好了又回去）不算换过。
      const switched = Boolean(nowId) && nowId !== startedOn;
      const modelName = (switched && str(now.model)) || frozenModel;
      const model = str(frozen.mode) === "local" ? t("本地 · {0}", modelName) : modelName;
      const connectionLabel = switched ? str(now.connection_label) : str(frozen.pool_connection_label);
      const connectionKey = switched ? nowId : startedOn || connectionLabel;
      const key = `${use}\u0000${model}\u0000${connectionKey}\u0000${switched ? 1 : 0}`;
      let row = rows.get(key);
      if (!row) {
        row = { role: use, model, connectionLabel, switched, tasks: [] };
        rows.set(key, row);
      }
      const counted = row.tasks.find((item) => item.label === label);
      if (counted) counted.count += 1;
      else row.tasks.push({ label, count: 1 });
    }
  }
  // Map 保持插入顺序；sort 是稳定的，同一用途里先出现的排前面。
  return [...rows.values()].sort((a, b) => roleRank(a.role) - roleRank(b.role));
}

/** 药丸上的说法：第一行的模型名，外加还有几个别的模型（按模型名去重）。 */
export function runningPillSummary(rows: RunningModelRow[]): { label: string; extra: number; switched: boolean } | null {
  if (!rows.length) return null;
  const distinct = new Set(rows.map((row) => row.model));
  return {
    label: rows[0].model,
    extra: distinct.size - 1,
    switched: rows.some((row) => row.switched),
  };
}

// ---------------------------------------------------------------------------
// 点开药丸的小面板
// ---------------------------------------------------------------------------

let openPanel: { el: HTMLDivElement; anchor: HTMLElement; close: () => void; onSettings: () => void } | null = null;

function div(className: string, text?: string): HTMLDivElement {
  const node = document.createElement("div");
  node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function span(className: string, text?: string): HTMLSpanElement {
  const node = document.createElement("span");
  node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function fillPanel(panel: HTMLDivElement, rows: RunningModelRow[], onSettings: () => void, close: () => void): void {
  panel.replaceChildren();
  panel.append(div("rm-head", t("正在用的模型")));
  let lastRole = "";
  for (const row of rows) {
    const item = div("rm-row");
    const roleName = roleUseLabel(row.role);
    if (roleName === lastRole) item.classList.add("same-role");
    // 同一用途下的第二个模型不再重复写用途名。
    item.append(div("rm-role", roleName === lastRole ? "" : roleName));
    lastRole = roleName;
    const body = div("rm-body");
    const name = div("rm-model");
    const dot = span(`rm-dot${row.switched ? " warn" : ""}`);
    // 模型名、连接名是用户自己的内容：放不下截断，悬停看全文（docs/UI_TEXT_FIT.md）。
    name.append(dot, span(`rm-name ${FIT_CLIP}`, row.model));
    body.append(name);
    const meta = div("rm-meta");
    // 「Word 1 个任务」这些是名称，写全，放不下就折行。
    meta.append(span("rm-tasks", row.tasks.map((item) => t("{0} {1} 个任务", item.label, item.count)).join(" · ")));
    if (row.connectionLabel) {
      const connection = row.switched
        ? span("rm-conn warn", t("已换到备用连接「{0}」", row.connectionLabel))
        : span("rm-conn", t("连接「{0}」", row.connectionLabel));
      // 「已换到备用连接」是名称，整句写全，放不下就和连接名一起折到下一行。
      meta.append(" · ", connection);
    }
    body.append(meta);
    item.append(body);
    panel.append(item);
  }
  const foot = div("rm-foot");
  const link = document.createElement("button");
  link.type = "button";
  link.className = "rm-settings";
  link.append(document.createTextNode(t("模型设置")), span("rm-arrow", "→"));
  link.addEventListener("click", () => {
    close();
    onSettings();
  });
  foot.append(link);
  panel.append(foot);
}

/** 面板右边和药丸右边对齐（药丸贴着窗口右上角），放不下再往左挪、往上翻。 */
function placePanel(panel: HTMLDivElement, anchor: HTMLElement): void {
  const margin = 8;
  const gap = 6;
  const rect = anchor.getBoundingClientRect();
  const width = panel.offsetWidth;
  const height = panel.offsetHeight;
  const left = Math.max(margin, Math.min(rect.right - width, window.innerWidth - width - margin));
  let top = rect.bottom + gap;
  if (top + height > window.innerHeight - margin) top = Math.max(margin, rect.top - height - gap);
  panel.style.left = `${Math.round(left)}px`;
  panel.style.top = `${Math.round(top)}px`;
}

export function isRunningModelsPanelOpen(): boolean {
  return openPanel !== null;
}

export function closeRunningModelsPanel(): void {
  openPanel?.close();
}

/** 点药丸：开着就关，关着就开。 */
export function toggleRunningModelsPanel(anchor: HTMLElement, rows: RunningModelRow[], onSettings: () => void): void {
  if (openPanel) {
    openPanel.close();
    return;
  }
  const panel = div("menu run-models");
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-label", t("正在用的模型"));
  const close = () => {
    leaveAndRemove(panel, "popover");
    document.removeEventListener("pointerdown", onOutside, true);
    document.removeEventListener("keydown", onKey);
    window.removeEventListener("resize", close);
    if (openPanel?.el === panel) openPanel = null;
  };
  const onOutside = (event: PointerEvent) => {
    const target = event.target as Node | null;
    // 点在药丸上交给药丸自己的 click（再点一下是关）。
    if (target && (panel.contains(target) || openPanel?.anchor.contains(target))) return;
    close();
  };
  const onKey = (event: KeyboardEvent) => {
    if (event.key === "Escape") close();
  };
  fillPanel(panel, rows, onSettings, close);
  document.body.append(panel);
  placePanel(panel, anchor);
  document.addEventListener("pointerdown", onOutside, true);
  document.addEventListener("keydown", onKey);
  window.addEventListener("resize", close);
  openPanel = { el: panel, anchor, close, onSettings };
}

/** 面板开着时任务有变化（换了连接、又开了一个任务）：原地重画；任务全跑完了就关掉。 */
export function refreshRunningModelsPanel(anchor: HTMLElement | null, rows: RunningModelRow[]): void {
  if (!openPanel) return;
  if (!rows.length || !anchor) {
    openPanel.close();
    return;
  }
  openPanel.anchor = anchor;
  fillPanel(openPanel.el, rows, openPanel.onSettings, openPanel.close);
  placePanel(openPanel.el, anchor);
}
