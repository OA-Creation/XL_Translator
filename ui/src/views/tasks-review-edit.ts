// 任务详情 ·「复核译文」：逐条看译文、直接改，改完「按修改写回」。
//
// 从任务详情「需要复核的位置」标题行打开，盖住整个任务中心（列表 + 详情），Esc 收回。
// 左边是全部译文：需复核的排最上，其余按文档顺序；搜索原文或译文，筛选 全部 / 需复核 / 已改。
// 右边编辑一条：位置、前文、原文、模型译文、「改成」、后文、复核原因。
// 每改一条马上存盘（关掉软件也不丢）；写回在后台进行，不调用模型。
// Word、Excel、扩展格式和 CAD 图纸共用一套，接口见 api/review_edit_service.py。

import {
  ApiError,
  type ApiClient,
  type ReviewEditFile,
  type ReviewEditPage,
  type ReviewEditRow,
} from "../api-client";
import { createButton, createChip, openModal, showToast } from "../components";
import { currentLocale, fmtNum, isChineseLocale, t, tx } from "../i18n";
import { icon } from "../icons";
import { isModKey, shortcutLabel } from "../platform";
import { FIT_CLIP, fitPlaceholder } from "../text-fit";
import { createCopySourceButton } from "./tasks-review-position";
import {
  type PickState,
  openBatchDialog,
  renderAskBar,
  renderAskError,
  renderAskResult,
  renderKeepCard,
  renderSimilar,
} from "./tasks-review-ask";
import "./tasks-review-edit.css";
import { NOT_LEAVING, leaveAndRemove } from "../motion";
import {
  formatPdfScopeNotice,
  formatProtectedTokensHint,
  formatRewriteSuccessToast,
  isRowWritable,
  notifyReviewRewriteComplete,
  parsePageNumberFromLocation,
  shortPageTag,
  unwritableRowReason,
} from "../review-edit/pdf-helpers";

/** 列表只放需复核的（maple 12-05：全部译文会很多，整体往下翻不现实还会卡）。
 *  待复核 = 还没处理的；已处理 = 改过、保留原文、点了「没问题」的。别的译文用搜索找。 */
type Filter = "todo" | "done";

/** 列表一次最多画这么多条，其余点「显示更多」：上千段的文档一次铺开会卡。 */
const PAGE_ITEMS = 300;
/** 搜索全部译文时最多列这么多条：要找的那句往往输几个字就出来了，列太多反而翻不到。 */
const SEARCH_LIMIT = 50;
const POLL_MS = 1000;

export interface ReviewEditTarget {
  /** 复核表那一行的文件名（多文件任务）；空字符串表示不限。 */
  file: string;
  /** 复核表那一行用来找对应译文的线索：原文开头、摘录、内部位置。 */
  copyText: string;
  excerpt: string;
  location: string;
  /** PDF 页码（1-based）；页级汇总行或工作区「改文字」入口传入。 */
  page?: number;
}

export interface ReviewEditOptions {
  client: () => Promise<ApiClient>;
  taskId: string;
  /** 任务名，显示在标题旁。 */
  title: string;
  /** 把一条译文的位置写成「3.2 节 · 第 4 段」+ 灰字章节（#508 的写法）；给不出时返回 null。 */
  describe: (row: ReviewEditRow, file: ReviewEditFile) => { main: string; sub: string } | null;
  /** 打开时选中复核表里点的那一行。 */
  target?: ReviewEditTarget | null;
  /** 改过、撤销、写回之后：任务详情标题行的计数跟着刷新。 */
  onChange: () => void;
  onClose: () => void;
}

export interface ReviewEditHandle {
  close(): void;
  taskId: string;
}

interface Item {
  file: ReviewEditFile;
  row: ReviewEditRow;
  id: string;
}

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  props: { className?: string; text?: string } = {},
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (props.className) node.className = props.className;
  if (props.text !== undefined) node.textContent = props.text;
  return node;
}

function errorText(error: unknown, fallback: string): string {
  if (error instanceof ApiError || error instanceof Error) return tx(error.message) || fallback;
  return fallback;
}

function readBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).replace(/^data:[^,]*,/, ""));
    reader.onerror = () => reject(reader.error ?? new Error("read failed"));
    reader.readAsDataURL(file);
  });
}

function pickWorkbook(onFile: (file: File) => void): void {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
  input.onchange = () => {
    const file = input.files?.[0];
    if (file) onFile(file);
  };
  input.click();
}

/** 导出 Excel：两张表，「需复核」和「全部译文」（api/review_edit_service.py export）。
 *  小窗里和任务详情标题行都用这一个。 */
export async function exportReviewWorkbook(getClient: () => Promise<ApiClient>, taskId: string): Promise<void> {
  try {
    const client = await getClient();
    const saved = await client.saveBinaryDownload(
      `/api/tasks/${taskId}/review-edit/export`,
      `${t("复核译文")}.xlsx`, // i18n-ignore
    );
    if (saved) showToast({ message: t("已导出到 {0}", saved) });
  } catch (error) {
    showToast({ message: errorText(error, t("导出失败。")), error: true });
  }
}

async function importReviewWorkbookFile(getClient: () => Promise<ApiClient>, taskId: string, file: File): Promise<void> {
  try {
    const client = await getClient();
    const result = await client.importReviewEdits(taskId, await readBase64(file));
    showToast({
      message: result.rows
        ? t("已导入 {0} 处修改。", result.rows)
        : t("表格里的译文和现在的一样，没有需要导入的修改。"),
    });
  } catch (error) {
    showToast({ message: errorText(error, t("导入失败。")), error: true });
  }
}

/** 导入 Excel：选文件 → 读进来存成待写回的修改，完了调 onDone 刷新。 */
export function importReviewWorkbook(getClient: () => Promise<ApiClient>, taskId: string, onDone: () => void): void {
  pickWorkbook(async (file) => {
    await importReviewWorkbookFile(getClient, taskId, file);
    onDone();
  });
}

/** WKWebView（macOS）还不认 CSS field-sizing，输入框高度按内容手动撑开。 */
function autosize(input: HTMLTextAreaElement): void {
  input.style.height = "auto";
  input.style.height = `${Math.max(64, input.scrollHeight + 2)}px`;
}

function itemId(file: ReviewEditFile, row: ReviewEditRow): string {
  return `${file.key}\u0000${row.key}`;
}

/** 已处理：改过、保留原文、「没问题」（还没写回或已写回）。 */
function handled(row: ReviewEditRow): boolean {
  return row.pending || row.applied;
}

/** 复核页列表里放哪些：翻译时标成需复核的，加上搜出来改过的、按要求重译过的。 */
function listed(row: ReviewEditRow): boolean {
  return row.flagged || handled(row) || Boolean(row.ask);
}

/** 这一条的「按要求重译」在等、回来待确定。 */
function asking(row: ReviewEditRow): boolean {
  return row.ask?.state === "running";
}

/** 全应用同一时刻只保留一个复核弹窗，防止任务详情与 PDF 工作区双入口叠开。 */
let activeReviewEditor: ReviewEditHandle | null = null;

function fileMatchesTarget(file: ReviewEditFile, targetFile: string): boolean {
  const wanted = targetFile.trim();
  if (!wanted) return true;
  const name = (file.name ?? "").trim();
  const key = (file.key ?? "").trim();
  const output = (file.output_name ?? "").trim();
  if (name === wanted || key === wanted || output === wanted) return true;
  const base = wanted.split(/[\\/]/).pop() ?? "";
  return Boolean(base && name && base === name);
}

/** 多个候选命中同一位置（例如 PDF 同页有多条译文）时，优先选中第一条待复核项。 */
function pickBestTarget(candidates: Item[]): Item | null {
  if (!candidates.length) return null;
  return (
    candidates.find((item) => listed(item.row) && !handled(item.row)) ??
    candidates.find((item) => item.row.review && !handled(item.row)) ??
    candidates.find((item) => listed(item.row)) ??
    candidates[0]
  );
}

/** 复核表里的一行对应哪条译文：先比内部位置 / PDF 页码，再比原文开头，最后比摘录的几截。 */
export function findTargetItem(items: Item[], target: ReviewEditTarget): Item | null {
  const scoped = target.file ? items.filter((item) => fileMatchesTarget(item.file, target.file)) : items;
  const pool = scoped.length ? scoped : items;
  const location = target.location.trim();
  const targetPage =
    typeof target.page === "number" && Number.isFinite(target.page) && target.page > 0
      ? Math.floor(target.page)
      : parsePageNumberFromLocation(location);
  const issueLocation = (item: Item): string => {
    const issue = item.row.issue;
    if (!issue || typeof issue !== "object") return "";
    const obj = issue as Record<string, unknown>;
    const value = obj.location ?? obj.location_label ?? "";
    return typeof value === "string" ? value.trim() : "";
  };
  const head = target.copyText.replace(/…+$/u, "").trim();
  const parts = target.excerpt
    .split(/…+|\.{3,}/u)
    .map((part) => part.trim())
    .filter((part) => part.length >= 2);
  const matchByText = (candidates: Item[]): Item | null => {
    if (head) {
      const hit =
        candidates.find((item) => item.row.source.startsWith(head)) ??
        candidates.find((item) => item.row.source.includes(head));
      if (hit) return hit;
    }
    if (parts.length) {
      const hit = candidates.find((item) => parts.every((part) => item.row.source.includes(part)));
      if (hit) return hit;
    }
    return null;
  };

  // PDF 页级汇总行或工作区「改文字」（无 copyText/excerpt，按页码定位）：选中该页第一条待复核译文。
  if (!head && !parts.length && targetPage !== null) {
    const byPage = pool.filter((item) => item.row.page === targetPage);
    if (byPage.length) return pickBestTarget(byPage);
  }

  if (location) {
    const byIssueLoc = pool.filter((item) => issueLocation(item) === location);
    if (byIssueLoc.length === 1) return byIssueLoc[0];
    if (byIssueLoc.length > 1) return matchByText(byIssueLoc) ?? pickBestTarget(byIssueLoc);

    const byRowLoc = pool.filter((item) => (item.row.location ?? "").trim() === location);
    if (byRowLoc.length === 1) return byRowLoc[0];
    if (byRowLoc.length > 1) return matchByText(byRowLoc) ?? pickBestTarget(byRowLoc);
  }

  // 有页码且带文本线索时，优先在该页内按文本匹配，再回退整份 pool。
  if (targetPage !== null) {
    const byPage = pool.filter((item) => item.row.page === targetPage);
    if (byPage.length) {
      const textHit = matchByText(byPage);
      if (textHit) return textHit;
    }
  }

  const textHit = matchByText(pool);
  if (textHit) return textHit;

  if (targetPage !== null) {
    const byPage = pool.filter((item) => item.row.page === targetPage);
    if (byPage.length) return pickBestTarget(byPage);
  }
  return null;
}

export function openReviewEditor(options: ReviewEditOptions): ReviewEditHandle {
  activeReviewEditor?.close();
  const { taskId } = options;
  let page: ReviewEditPage | null = null;
  let items: Item[] = [];
  let selected: string | null = null;
  let filter: Filter = "todo";
  let query = "";
  let limit = PAGE_ITEMS;
  let busy = false;
  let awaitingRewrite = false;
  let pollTimer: number | null = null;
  let closed = false;
  let targetPending = options.target ?? null;
  let dirtyValue: string | null = null;
  let firstLoad = true;
  // 「按要求重译」：每条输入栏里没发出去的字、卡片的勾选、上次看到的状态（回来了弹「第 N 条重译好了」）。
  const askDrafts = new Map<string, string>();
  const askPicks = new Map<string, Map<string, PickState>>();
  let askStates = new Map<string, string>();
  let askTimer: number | null = null;
  let askSending = false;

  const root = el("div", { className: "rve" });
  root.setAttribute("aria-label", t("复核译文"));

  // ── 顶栏 ───────────────────────────────────────────
  const head = el("div", { className: "rve-head" });
  const back = createButton({
    icon: "close",
    size: "mini",
    variant: "ghost",
    title: t("关闭（Esc）"),
    onClick: () => close(),
  });
  back.classList.add("rve-close");
  back.setAttribute("aria-label", t("关闭（Esc）"));
  const titleWrap = el("div", { className: "rve-title" });
  const h2 = el("h2", { text: t("复核译文") });
  const sub = el("span", { className: `muted ${FIT_CLIP}`, text: options.title });
  sub.title = options.title;
  titleWrap.append(h2, sub);
  const counts = el("span", { className: "rve-counts" });
  const exportBtn = createButton({ label: t("导出 Excel"), icon: "upload", size: "mini", onClick: () => void exportWorkbook() });
  const importBtn = createButton({ label: t("导入 Excel"), icon: "down", size: "mini", onClick: () => importWorkbook() });
  const undoAllBtn = createButton({ label: t("撤销全部"), size: "mini", onClick: () => confirmUndoAll() });
  const rewriteBtn = createButton({ label: t("按修改更新译文"), size: "mini", variant: "primary", onClick: () => void startRewrite() });
  const tools = el("div", { className: "rve-tools" });
  // 关闭按钮放在工具组里：法文放不下换行时跟按钮一起到第二行最右，不会单独掉到左边。
  tools.append(exportBtn, importBtn, undoAllBtn, rewriteBtn, back);
  head.append(titleWrap, counts, tools);

  const scopeNotice = el("div", { className: "rve-notice info" });
  scopeNotice.hidden = true;
  const notice = el("div", { className: "rve-notice" });
  notice.hidden = true;

  // ── 左：列表 ───────────────────────────────────────
  const listPane = el("div", { className: "rve-list" });
  const searchWrap = el("label", { className: "rve-search" });
  const search = document.createElement("input");
  search.type = "search";
  // 法文在窄窗口放不下全称时换成「搜索…」，全称进悬停提示（docs/UI_TEXT_FIT.md）。
  requestAnimationFrame(() => fitPlaceholder(search, t("搜索原文或译文"), t("搜索…")));
  search.setAttribute("aria-label", t("搜索原文或译文"));
  search.addEventListener("input", () => {
    query = search.value.trim().toLocaleLowerCase();
    limit = PAGE_ITEMS;
    renderList();
  });
  search.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && search.value) {
      event.stopPropagation();
      search.value = "";
      query = "";
      renderList();
    }
  });
  searchWrap.append(icon("search", { size: "sm" }), search);
  const filters = el("div", { className: "rve-filters" });
  const filterButtons = new Map<Filter, HTMLButtonElement>();
  for (const key of ["todo", "done"] as Filter[]) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "f";
    button.addEventListener("click", () => {
      filter = key;
      limit = PAGE_ITEMS;
      renderList();
    });
    filterButtons.set(key, button);
    filters.append(button);
  }
  const listEl = el("div", { className: "rve-items" });
  listEl.setAttribute("role", "listbox");
  listPane.append(searchWrap, filters, listEl);

  // ── 右：编辑一条 ───────────────────────────────────
  const editPane = el("div", { className: "rve-edit" });

  const body = el("div", { className: "rve-body" });
  body.append(listPane, editPane);
  root.append(head, scopeNotice, notice, body);
  // 像 Claude 桌面版点开一个对话那样：页面上叠一个小一圈的窗口，后面压暗，Esc 或点窗口外面收起。
  const backdrop = el("div", { className: "rve-backdrop" });
  backdrop.addEventListener("mousedown", (event) => {
    if (event.target === backdrop) close();
  });
  root.setAttribute("role", "dialog");
  root.setAttribute("aria-modal", "true");
  backdrop.append(root);
  document.body.append(backdrop);
  document.addEventListener("keydown", onKey, true);

  // ── 数据 ───────────────────────────────────────────

  function buildItems(): void {
    items = [];
    for (const file of page?.files ?? []) {
      for (const row of file.rows) items.push({ file, row, id: itemId(file, row) });
    }
  }

  function inFilter(item: Item, key: Filter): boolean {
    if (!listed(item.row)) return false;
    return key === "todo" ? !handled(item.row) : handled(item.row);
  }

  function matches(item: Item): boolean {
    return (
      item.row.source.toLocaleLowerCase().includes(query) ||
      item.row.current.toLocaleLowerCase().includes(query) ||
      item.row.model.toLocaleLowerCase().includes(query)
    );
  }

  /** 平时：待复核 / 已处理，按文档顺序。搜索时：在全部译文里找（需复核的排前面），最多 SEARCH_LIMIT 条。 */
  function visibleItems(): Item[] {
    if (query) {
      const hits = items.filter(matches);
      return [...hits.filter((item) => listed(item.row)), ...hits.filter((item) => !listed(item.row))];
    }
    return items.filter((item) => inFilter(item, filter));
  }

  async function load(opts: { quiet?: boolean; asks?: boolean } = {}): Promise<void> {
    try {
      const client = await options.client();
      page = await client.getReviewEdit(taskId);
    } catch (error) {
      if (!opts.quiet) {
        page = null;
        items = [];
        renderAll();
        showNotice(errorText(error, t("读不到这次任务的译文。")), "error");
      }
      return;
    }
    if (closed) return;
    buildItems();
    if (targetPending) {
      const hit = findTargetItem(items, targetPending);
      if (hit) {
        selected = hit.id;
        if (handled(hit.row)) filter = "done";
        else if (listed(hit.row)) filter = "todo";
      }
      targetPending = null;
    } else if (firstLoad && !items.some((item) => inFilter(item, "todo"))) {
      filter = "done";
    }
    firstLoad = false;
    if (!selected || !items.some((item) => item.id === selected)) selected = visibleItems()[0]?.id ?? null;
    if (!opts.quiet || !opts.asks) renderAll();
    watchRewrite();
    watchAsks(Boolean(opts.asks));
  }

  function askSignature(row: ReviewEditRow): string {
    const ask = row.ask;
    return ask ? `${ask.state}|${ask.request}|${ask.translation ?? ""}|${ask.batch?.state ?? ""}|${ask.similar?.count ?? ""}|${ask.error ?? ""}` : "";
  }

  /** 有在等的就每秒看一次；回来了的：选着的这条重画，别的条目弹「第 N 条重译好了」。 */
  function watchAsks(fromPoll: boolean): void {
    const next = new Map<string, string>();
    for (const item of items) {
      const sig = askSignature(item.row);
      if (sig) next.set(item.id, sig);
    }
    const waiting = items.some((item) => asking(item.row) || item.row.ask?.batch?.state === "running");
    if (fromPoll) {
      let editChanged = false;
      for (const item of items) {
        const before = askStates.get(item.id) ?? "";
        const now = next.get(item.id) ?? "";
        if (before === now) continue;
        if (item.id === selected) editChanged = true;
        else if (before.startsWith("running") && item.row.ask?.state === "ready") {
          const index = visibleItems().findIndex((entry) => entry.id === item.id);
          showToast({
            message: t("第 {0} 条重译好了", index >= 0 ? index + 1 : "?"),
            action: { label: t("去看看"), onClick: () => void select(item.id) },
          });
        }
      }
      renderHead();
      renderList();
      if (editChanged) renderEdit();
    }
    askStates = next;
    if (waiting && askTimer === null) {
      askTimer = window.setInterval(() => void load({ quiet: true, asks: true }), POLL_MS);
    } else if (!waiting && askTimer !== null) {
      window.clearInterval(askTimer);
      askTimer = null;
    }
  }

  function watchRewrite(): void {
    const state = page?.rewrite;
    if (state?.active) {
      awaitingRewrite = true;
      if (pollTimer === null) pollTimer = window.setInterval(() => void load({ quiet: true }), POLL_MS);
      return;
    }
    if (pollTimer !== null) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    if (!awaitingRewrite || !state) return;
    awaitingRewrite = false;
    options.onChange();
    notifyReviewRewriteComplete(taskId);
    if (state.results) {
      const failed = state.results.filter((result) => !result.ok);
      if (failed.length) showToast({ message: tx(failed[0].message) || t("更新译文失败，译文文件没有改动。"), error: true });
      else showToast({ message: t("已更新 {0} 个译文文件。", state.results.length) });
      return;
    }
    if (state.ok) {
      showToast({ message: formatRewriteSuccessToast(state, page) });
    } else if (state.message) {
      showToast({ message: tx(state.message), error: true });
    }
  }

  // ── 画面 ───────────────────────────────────────────

  function showNotice(message: string, tone: "warn" | "error" | "busy" = "warn"): void {
    notice.hidden = !message;
    notice.className = `rve-notice ${tone}`;
    notice.replaceChildren();
    if (!message) return;
    notice.append(icon(tone === "busy" ? "restart" : "warn", { size: "sm" }), el("span", { text: message }));
  }

  function renderAll(): void {
    renderHead();
    renderList();
    renderEdit();
  }

  function renderHead(): void {
    const totals = page?.totals;
    const rewriting = Boolean(page?.rewrite?.active);
    const pending = totals?.pending ?? 0;
    const waitingAsks = page?.asking ?? 0;
    const readyAsks = items.filter((item) => item.row.ask?.state === "ready").length;
    counts.textContent = totals
      ? [
          t("待复核 {0}", items.filter((item) => inFilter(item, "todo")).length),
          waitingAsks ? t("重译中 {0}", waitingAsks) : "",
          readyAsks ? t("待确定 {0}", readyAsks) : "",
          pending ? t("待更新 {0}", pending) : "",
          totals.applied ? t("已更新 {0}", totals.applied) : "",
        ]
          .filter(Boolean)
          .join(" · ")
      : "";
    undoAllBtn.disabled = busy || rewriting || !pending;
    rewriteBtn.disabled = busy || rewriting || !pending || !page?.rewritable || waitingAsks > 0;
    rewriteBtn.title = page && !page.rewritable
      ? tx(page.reason)
      : waitingAsks
        ? t("还有 {0} 条在重译，等它回来再更新译文。", waitingAsks)
        : readyAsks
          ? t("有 {0} 条重译好了还没确定，更新时不写进文件。", readyAsks)
          : "";
    exportBtn.disabled = !page;
    importBtn.disabled = busy || rewriting || !page;
    const scopeMessage = page?.kind === "pdf" ? formatPdfScopeNotice(page.pdf_scope) : "";
    scopeNotice.hidden = !scopeMessage;
    scopeNotice.replaceChildren();
    if (scopeMessage) {
      scopeNotice.append(icon("pdf", { size: "sm" }), el("span", { text: scopeMessage }));
    }
    if (rewriting) {
      const state = page?.rewrite;
      const progress = state && "done" in state && typeof (state as { done?: number }).done === "number"
        ? ` ${(state as { done?: number }).done}/${(state as { total?: number }).total ?? "?"}`
        : "";
      showNotice(t("正在按修改更新译文文件，不调用模型……") + progress, "busy");
    } else if (page && !page.rewritable && page.reason) {
      showNotice(tx(page.reason), "warn");
    } else if (page) {
      showNotice("");
    }
  }

  function chipFor(row: ReviewEditRow): HTMLElement | null {
    if (row.ask?.state === "running") return createChip({ label: t("重译中"), tone: "tint", className: "rva-chip-run" });
    if (row.ask?.state === "ready") return createChip({ label: t("待确定"), tone: "tint" });
    if (row.confirmed) return createChip({ label: t("没问题"), tone: "ok" });
    if (row.pending) return createChip({ label: row.kept ? t("已保留原文") : t("已改"), tone: "tint" });
    if (row.applied) return createChip({ label: t("已更新"), tone: "ok" });
    if (row.review) return createChip({ label: t("待复核"), tone: "warn" });
    return null;
  }

  function renderList(): void {
    for (const [key, button] of filterButtons) {
      const on = !query && key === filter;
      button.classList.toggle("on", on);
      button.setAttribute("aria-pressed", String(on));
      const total = items.filter((item) => inFilter(item, key)).length;
      const label = key === "todo" ? t("待复核") : t("已处理");
      button.textContent = `${label} ${fmtNum(total)}`; // i18n-ignore 名称已 t()，后面只是数字
    }
    listEl.replaceChildren();
    if (!page) {
      listEl.append(el("div", { className: "rve-empty", text: t("正在读取译文……") }));
      return;
    }
    const visible = visibleItems();
    if (query) {
      const label = visible.length > SEARCH_LIMIT
        ? t("在全部译文里找到 {0} 条，只列前 {1} 条，多输几个字", visible.length, SEARCH_LIMIT)
        : t("在全部译文里找到 {0} 条", visible.length);
      if (visible.length) listEl.append(el("div", { className: "rve-group", text: label }));
    }
    if (!visible.length) {
      const empty = query
        ? t("没有找到包含「{0}」的译文。", search.value.trim())
        : filter === "todo"
          ? t("需复核的都处理完了。要改别的译文，在上面搜索。")
          : t("还没有处理过的。");
      listEl.append(el("div", { className: "rve-empty", text: empty }));
      return;
    }
    const multiFile = (page.files.length ?? 0) > 1;
    const shownItems = query ? visible.slice(0, SEARCH_LIMIT) : visible.slice(0, limit);
    for (const item of shownItems) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "rve-item";
      button.setAttribute("role", "option");
      button.dataset.id = item.id;
      const on = item.id === selected;
      button.classList.toggle("on", on);
      button.setAttribute("aria-selected", String(on));
      const pageTag = shortPageTag(item.row, page.kind);
      if (pageTag) button.append(el("span", { className: "rve-page-tag", text: pageTag }));
      const chip = chipFor(item.row);
      if (chip) button.append(chip);
      const textEl = el("span", { className: "rve-item-text" });
      const sourceEl = el("span", { className: `rve-src ${FIT_CLIP}`, text: item.row.source });
      textEl.append(sourceEl);
      const shown = item.row.kept ? "" : item.row.current;
      if (shown && shown !== item.row.source) textEl.append(el("span", { className: `rve-dst ${FIT_CLIP}`, text: shown }));
      if (multiFile && item.file.name) textEl.append(el("span", { className: `rve-file ${FIT_CLIP}`, text: item.file.name }));
      button.append(textEl);
      button.addEventListener("click", () => void select(item.id));
      listEl.append(button);
    }
    if (!query && visible.length > limit) {
      const more = createButton({
        label: t("显示更多（还有 {0} 条）", visible.length - limit),
        size: "mini",
        variant: "ghost",
        onClick: () => {
          limit += PAGE_ITEMS;
          renderList();
        },
      });
      more.classList.add("rve-more");
      listEl.append(more);
    }
    listEl.querySelector<HTMLElement>(".rve-item.on")?.scrollIntoView({ block: "nearest" });
  }

  function current(): Item | null {
    return items.find((item) => item.id === selected) ?? null;
  }

  function field(label: string, content: HTMLElement | string, className = ""): HTMLElement {
    const wrap = el("div", { className: `rve-field ${className}`.trim() });
    wrap.append(el("div", { className: "rve-label", text: label }));
    if (typeof content === "string") wrap.append(el("div", { className: "rve-text", text: content }));
    else wrap.append(content);
    return wrap;
  }

  function renderEdit(): void {
    editPane.replaceChildren();
    dirtyValue = null;
    const item = current();
    if (!item) {
      editPane.append(el("div", { className: "rve-empty", text: page ? t("在左边选一条译文。") : "" }));
      return;
    }
    const { row, file } = item;
    const locked = busy || Boolean(page?.rewrite?.active);
    const writable = isRowWritable(row);
    const unwritableReason = unwritableRowReason(row);
    const ask = row.ask ?? null;
    const running = ask?.state === "running";
    const ready = ask?.state === "ready";

    // 位置：#508 的写法，第二行灰字章节；PDF 兜底「第 N 页」；CAD 和读不出位置的写文件名。
    const where =
      options.describe(row, file) ??
      (page?.kind === "pdf" &&
      row.route !== "screenshot" &&
      typeof row.page === "number" &&
      row.page > 0
        ? { main: t("第 {0} 页", row.page), sub: "" }
        : null);
    const pos = el("div", { className: "rve-pos" });
    pos.append(el("b", { text: where?.main || file.name || t("译文") }));
    if (where?.sub) {
      const subEl = el("span", { className: `muted ${FIT_CLIP}`, text: where.sub });
      subEl.title = where.sub;
      pos.append(subEl);
    }
    if (where && file.name && (page?.files.length ?? 0) > 1) pos.append(el("span", { className: "muted", text: file.name }));
    editPane.append(pos);

    const scroll = el("div", { className: "rve-scroll" });
    if (row.before.length) scroll.append(field(t("前文"), row.before.join("  |  "), "ctx"));
    const source = el("div", { className: row.flagged ? "rve-source flagged has-copy" : "rve-source has-copy", text: row.source });
    // 原文框右上角的复制图标：复制整句原文（maple 12-05）。
    source.prepend(createCopySourceButton(row.source, t("复制原文")));
    scroll.append(field(t("原文"), source));
    // 模型没给出译文（空，或原样返回、需复核）时写清楚输出里是原文，不把原文再抄一遍。
    const noTranslation = !row.model.trim() || (row.review && row.model.trim() === row.source.trim());
    const modelText = noTranslation ? t("（没有拿到有效译文，输出里是原文）") : row.model;
    scroll.append(field(t("模型译文"), modelText, noTranslation ? "model muted" : "model"));

    const input = document.createElement("textarea");
    input.className = running || !writable ? "rve-input locked" : "rve-input";
    input.value = ready ? ask.translation ?? "" : row.kept ? row.source : row.current;
    input.disabled = locked || running || !writable;
    input.setAttribute("aria-label", t("改成"));
    input.addEventListener("input", () => {
      if (!writable) return;
      dirtyValue = input.value;
      autosize(input);
    });
    const inputField = field(t("改成"), input, "input");
    if (!writable) {
      inputField.append(el("div", { className: "rve-hint rve-unwritable", text: unwritableReason }));
    }
    const protectedHint = writable ? formatProtectedTokensHint(row.protected_tokens) : "";
    if (protectedHint) {
      inputField.append(el("div", { className: "rve-hint rve-protected-tokens", text: protectedHint }));
    }
    if (ready && ask) {
      // 回来以后：标签旁「按你的要求重译」、右上「退回重译前」，下面删增标注和模型说明（不自动确定）。
      const result = renderAskResult(ask, row.model, () => void revertAsk(item));
      const labelRow = el("div", { className: "rva-lrow" });
      inputField.firstElementChild?.replaceWith(labelRow);
      labelRow.append(el("div", { className: "rve-label", text: t("改成") }), result.badge);
      inputField.append(...result.extras);
    } else if (ask?.state === "failed") {
      inputField.append(renderAskError(ask, () => void sendAsk(item, ask.request)));
    }
    if ((row.count ?? 1) > 1) {
      inputField.append(el("div", { className: "rve-hint", text: t("这句在文中出现 {0} 处，改了一起生效。", row.count ?? 0) }));
    }
    scroll.append(inputField);
    // 「让模型改这句」：「改成」下面单独一栏（maple 12-06）。不可原位改写或只能查看的任务禁用并写原因。
    const bar = renderAskBar({
      ask,
      disabledReason: !writable
        ? unwritableReason
        : page && !page.rewritable
          ? tx(page.reason)
          : page?.rewrite?.active
            ? t("正在更新译文，等它完成后再让模型改。")
            : "",
      draft: askDrafts.get(item.id) ?? "",
      onDraft: (value) => askDrafts.set(item.id, value),
      onSend: (request) => void sendAsk(item, request),
      onCancel: () => void cancelAsk(item),
    });
    scroll.append(bar.field);
    if (ready && ask) {
      const similar = renderSimilar(ask, () => void startBatch(item), () => openBatch(item));
      if (similar) scroll.append(similar);
      if (!askPicks.has(item.id)) askPicks.set(item.id, new Map());
      const card = renderKeepCard(ask, askPicks.get(item.id)!);
      if (card) scroll.append(card);
    }
    if (row.after.length) scroll.append(field(t("后文"), row.after.join("  |  "), "ctx"));
    if (row.reason) scroll.append(field(t("复核原因"), tx(row.reason), "reason"));
    const maxLen = page?.max_len ?? 25;
    const memory = row.source.trim().length <= maxLen
      ? t("改后的译法会存进记忆库，以后翻到这个词始终这样译。")
      : t("长句不存成词条，只在一模一样的整句再出现时直接用。");
    scroll.append(el("div", { className: "rve-memory", text: memory }));
    editPane.append(scroll);

    const actions = el("div", { className: "rve-actions" });
    // 「保留原文」这个词条的英法文是状态说法（Kept as is），按钮要动作说法，所以外文另用一条。
    const keepLabel = isChineseLocale() ? "保留原文" : t("改为保留原文"); // i18n-ignore 中文按钮就叫「保留原文」（maple 定）
    const keep = createButton({ label: keepLabel, size: "mini", disabled: locked, onClick: () => void save(item, { keepSource: true }, true) });
    const undo = createButton({
      label: t("撤销这条"),
      size: "mini",
      disabled: locked || !row.pending || running,
      onClick: () => void save(item, { undo: true }, false),
    });
    // 等模型时：蓝色「确定，下一条」换成白色「跳过，先看下一条」，Ctrl+Enter 也只跳过（maple 12-06）。
    const next = running
      ? createButton({ label: t("跳过，先看下一条"), size: "mini", onClick: () => skipToNext() })
      : createButton({
          label: t("确定，下一条"),
          size: "mini",
          variant: "primary",
          disabled: locked,
          onClick: () => void confirmAndNext(),
        });
    next.append(el("kbd", { text: shortcutLabel("↵") }));
    keep.disabled = keep.disabled || running || !writable;
    if (!writable) keep.title = unwritableReason;
    // 「没问题」：这条复核是误报，译文不用改（maple 12-05）。CAD 图纸的对照表还没有这一项。
    // 排第二个（maple 12-05）：保留原文、没问题、撤销这条、确定下一条。
    actions.append(keep);
    if (page?.kind !== "cad" && row.flagged) {
      const fine = createButton({
        label: t("没问题"),
        icon: "check",
        size: "mini",
        title: t("这条复核是误报，译文不用改。更新译文后不再算需复核。"),
        disabled: locked || row.confirmed,
        onClick: () => void save(item, { confirm: true }, true),
      });
      actions.append(fine);
    }
    actions.append(undo, next);
    editPane.append(actions);
    requestAnimationFrame(() => {
      autosize(input);
      if (!locked && writable && document.activeElement !== search) input.focus({ preventScroll: true });
    });
  }

  // ── 操作 ───────────────────────────────────────────

  async function select(id: string): Promise<void> {
    if (id === selected) return;
    await flushDirty();
    selected = id;
    renderList();
    renderEdit();
  }

  /** 切到别的条目前，把输入框里没按「确定」的改动也存上（改的内容马上存盘）。 */
  async function flushDirty(): Promise<void> {
    const item = current();
    if (dirtyValue === null || !item) return;
    if (!isRowWritable(item.row)) {
      dirtyValue = null;
      return;
    }
    const value = dirtyValue;
    dirtyValue = null;
    const baseline = item.row.kept ? item.row.source : item.row.current;
    if (value.trim() === baseline.trim()) return;
    await save(item, value.trim() ? { value } : { undo: true }, false, { quietRender: true });
  }

  async function save(
    item: Item,
    change: { value?: string; undo?: boolean; keepSource?: boolean; confirm?: boolean },
    advance: boolean,
    opts: { quietRender?: boolean } = {},
  ): Promise<void> {
    if (busy) return;
    busy = true;
    try {
      const client = await options.client();
      await client.saveReviewEdit(taskId, item.file.key, item.row.key, change);
    } catch (error) {
      showToast({ message: errorText(error, t("没有存上，请重试。")), error: true });
      busy = false;
      renderHead();
      return;
    }
    busy = false;
    if (advance) {
      // 处理完的这条会从「待复核」里拿掉：选它后面那条，后面没有了就选前面那条。
      const visible = visibleItems();
      const index = visible.findIndex((entry) => entry.id === item.id);
      const following = visible[index + 1] ?? visible[index - 1];
      if (following) selected = following.id;
    }
    await load({ quiet: true });
    if (!opts.quietRender) renderAll();
    options.onChange();
  }

  async function confirmAndNext(): Promise<void> {
    const item = current();
    if (!item) return;
    if (asking(item.row)) {
      skipToNext();
      return;
    }
    if (item.row.ask?.state === "ready") {
      await acceptAsk(item);
      return;
    }
    const value = dirtyValue;
    dirtyValue = null;
    const baseline = item.row.kept ? item.row.source : item.row.current;
    if (!isRowWritable(item.row) || value === null || value.trim() === baseline.trim()) {
      // 没改：这条确认无误，直接到下一条。
      const visible = visibleItems();
      const index = visible.findIndex((entry) => entry.id === item.id);
      const following = visible[index + 1];
      if (following) {
        selected = following.id;
        renderList();
        renderEdit();
      }
      return;
    }
    if (!value.trim()) {
      await save(item, { undo: true }, true);
      return;
    }
    if (value.trim() === item.row.source.trim()) {
      await save(item, { keepSource: true }, true);
      return;
    }
    await save(item, { value }, true);
  }

  // ── 按要求重译 ─────────────────────────────────────

  function skipToNext(): void {
    // 等模型时只跳过，什么都不确定。
    const visible = visibleItems();
    const index = visible.findIndex((entry) => entry.id === selected);
    const following = visible[index + 1];
    if (following) void select(following.id);
  }

  async function sendAsk(item: Item, request: string): Promise<void> {
    if (askSending) return;
    askSending = true;
    try {
      // 接着说的那一句：「改成」里还是上一轮的结果，不存成修改；没在重译时，手改的先存上。
      if (item.row.ask?.state === "ready") dirtyValue = null;
      else await flushDirty();
      const client = await options.client();
      await client.askReviewEdit(taskId, item.file.key, item.row.key, request, currentLocale());
      askDrafts.delete(item.id);
      askPicks.delete(item.id);
    } catch (error) {
      showToast({ message: errorText(error, t("没有发出去，请重试。")), error: true });
    } finally {
      askSending = false;
    }
    await load({ quiet: true });
    renderAll();
  }

  async function cancelAsk(item: Item): Promise<void> {
    try {
      const client = await options.client();
      await client.cancelReviewAsk(taskId, item.file.key, item.row.key);
    } catch (error) {
      showToast({ message: errorText(error, t("没有取消成，请重试。")), error: true });
    }
    await load({ quiet: true });
    renderAll();
  }

  /** 「退回重译前」：拿掉重译结果，「改成」回到重译前的样子。 */
  async function revertAsk(item: Item): Promise<void> {
    try {
      const client = await options.client();
      await client.settleReviewAsk(taskId, item.file.key, item.row.key, false);
    } catch (error) {
      showToast({ message: errorText(error, t("没有退回成，请重试。")), error: true });
    }
    askPicks.delete(item.id);
    await load({ quiet: true });
    renderAll();
  }

  /** 「确定，下一条」：改成存为修改，按卡片勾的存词条和规则，存完提示带「撤销」。 */
  async function acceptAsk(item: Item): Promise<void> {
    const ask = item.row.ask;
    if (!ask || busy) return;
    const value = (dirtyValue ?? ask.translation ?? "").trim();
    dirtyValue = null;
    const picks = [...(askPicks.get(item.id) ?? new Map<string, PickState>()).entries()]
      .filter(([, state]) => state.checked)
      .map(([id, state]) => ({ id, scope: state.scope }));
    busy = true;
    let saved = { memory: 0, rules: 0 };
    try {
      const client = await options.client();
      const change = !value ? { undo: true } : value === item.row.source.trim() ? { keepSource: true } : { value };
      await client.saveReviewEdit(taskId, item.file.key, item.row.key, change);
      saved = (await client.settleReviewAsk(taskId, item.file.key, item.row.key, true, picks)).saved;
    } catch (error) {
      showToast({ message: errorText(error, t("没有存上，请重试。")), error: true });
      busy = false;
      renderHead();
      return;
    }
    busy = false;
    askPicks.delete(item.id);
    if (saved.memory || saved.rules) {
      const parts = [saved.memory ? t("记忆库 {0} 条", saved.memory) : "", saved.rules ? t("我的规则 {0} 条", saved.rules) : ""]
        .filter(Boolean)
        .join("、");
      showToast({
        message: t("已存进{0}。", parts),
        action: {
          label: t("撤销"),
          onClick: async () => {
            try {
              const client = await options.client();
              await client.undoReviewAskSaved(taskId);
              showToast({ message: t("已撤销刚存的词条和规则。") });
            } catch (error) {
              showToast({ message: errorText(error, t("撤销失败。")), error: true });
            }
          },
        },
      });
    }
    const visible = visibleItems();
    const index = visible.findIndex((entry) => entry.id === item.id);
    const following = visible[index + 1] ?? visible[index - 1];
    if (following) selected = following.id;
    await load({ quiet: true });
    renderAll();
    options.onChange();
  }

  async function startBatch(item: Item): Promise<void> {
    try {
      const client = await options.client();
      await client.startReviewAskBatch(taskId, item.file.key, item.row.key, currentLocale());
    } catch (error) {
      showToast({ message: errorText(error, t("没有发出去，请重试。")), error: true });
    }
    await load({ quiet: true });
    renderAll();
  }

  function openBatch(item: Item): void {
    const ask = item.row.ask;
    const batch = ask?.batch;
    if (!ask || batch?.state !== "ready") return;
    const found = batch.items ?? [];
    if (!found.length) {
      showToast({ message: t("模型看过了，这几处不用改。") });
      void (async () => {
        const client = await options.client();
        await client.dropReviewAskBatch(taskId, item.file.key, item.row.key).catch(() => undefined);
        await load({ quiet: true });
        renderAll();
      })();
      return;
    }
    openBatchDialog({
      items: found,
      terms: ask.similar?.terms ?? [],
      describe: (entry) => {
        const target = items.find((candidate) => candidate.file.key === entry.file && candidate.row.key === entry.key);
        const where = target ? options.describe(target.row, target.file) : null;
        const name = (page?.files.length ?? 0) > 1 && entry.file_name ? ` · ${entry.file_name}` : "";
        const fallback = t("译文");
        return `${where?.main || entry.file_name || fallback}${name}`;
      },
      onCancel: () => undefined,
      onAdopt: async (chosen) => {
        const client = await options.client();
        const result = await client.adoptReviewAskBatch(
          taskId,
          item.file.key,
          item.row.key,
          chosen.map((entry) => ({ file: entry.file, key: entry.key })),
        );
        showToast({ message: t("已改 {0} 处，在「已处理」里能逐条看、撤销。", result.adopted) });
        await load({ quiet: true });
        renderAll();
        options.onChange();
      },
    });
  }

  function confirmUndoAll(): void {
    const pending = page?.totals.pending ?? 0;
    if (!pending) return;
    openModal({
      tone: "warn",
      icon: "warn",
      title: t("撤销全部 {0} 处修改？", pending),
      body: [t("还没更新到译文文件的修改都会丢掉，译文回到模型给的（或上次更新后的）样子。")],
      actions: [
        { label: t("取消") },
        {
          label: t("撤销全部"),
          variant: "danger",
          onClick: async () => {
            try {
              const client = await options.client();
              await client.undoAllReviewEdits(taskId);
            } catch (error) {
              showToast({ message: errorText(error, t("撤销失败。")), error: true });
            }
            await load({ quiet: true });
            options.onChange();
          },
        },
      ],
    });
  }

  async function startRewrite(): Promise<void> {
    await flushDirty();
    busy = true;
    renderHead();
    try {
      const client = await options.client();
      await client.rewriteReviewEdits(taskId);
      awaitingRewrite = true;
    } catch (error) {
      showToast({ message: errorText(error, t("更新译文失败，译文文件没有改动。")), error: true });
    } finally {
      busy = false;
    }
    await load({ quiet: true });
    renderAll();
  }

  async function exportWorkbook(): Promise<void> {
    await flushDirty();
    await exportReviewWorkbook(options.client, taskId);
  }

  function importWorkbook(): void {
    pickWorkbook(async (file) => {
      await flushDirty();
      busy = true;
      renderHead();
      await importReviewWorkbookFile(options.client, taskId, file);
      busy = false;
      await load({ quiet: true });
      options.onChange();
    });
  }

  function onKey(event: KeyboardEvent): void {
    if (closed) return;
    // 叠在上面的弹窗（撤销全部确认）自己处理按键。
    if (document.querySelector(`.overlay${NOT_LEAVING}`)) return;
    if (event.key === "Escape") {
      if (event.target === search && search.value) return;
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (event.key === "Enter" && isModKey(event)) {
      event.preventDefault();
      // 等模型时 Ctrl+Enter 只跳过（confirmAndNext 里判断），不会误确定。
      void confirmAndNext();
    }
  }

  const handle: ReviewEditHandle = { close, taskId };

  function close(): void {
    if (closed) return;
    if (activeReviewEditor === handle) activeReviewEditor = null;
    void flushDirty().finally(() => options.onChange());
    closed = true;
    if (pollTimer !== null) window.clearInterval(pollTimer);
    if (askTimer !== null) window.clearInterval(askTimer);
    document.removeEventListener("keydown", onKey, true);
    leaveAndRemove(backdrop, "modal", { inner: root });
    options.onClose();
  }

  activeReviewEditor = handle;
  renderAll();
  void load();
  return handle;
}
