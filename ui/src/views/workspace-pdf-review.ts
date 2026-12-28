// PDF 完成页里直接复核（样子 maple 2026-12-28 按样图定）：左边一条结果和逐页对照，右栏两个标签「问题 / 翻译设置」。
//
// 工作区每来一个事件都整页重画，复核自己的两块（pdf-review.ts）不跟着重画：页面里只放两个空位，
// 画完再把同一份放进去，放大的位置、正在写的改正都留着。

import type { PdfPagesSnapshot } from "../api-client";
import { createBusyButton, createButton, createSegmented, openMenu, type MenuItem } from "../components";
import { fmtNum, t } from "../i18n";
import { markMorphBoundary, markMorphOpaque } from "../morph";
import { FIT_CLIP } from "../text-fit";
import { createPdfReview, hasPageRecords, type PdfReview } from "./pdf-review";
import { getClient, refreshTerminalTask, rerender, type LocalTask } from "./workspace";
import { buildNotices, failedPagesToRedraw } from "./workspace-pdf-done";
import { numberBadge } from "./workspace-pdf-numbers";
import { confirmPdfBatchRerun, openPdfWorkspaceReviewEdit, pageNeedsLook, pdfBatchRerunState, watchPdfPagesSnapshot } from "./workspace-pdf-pages";
import { el } from "./workspace-util";

/** 离开时、打开输出文件夹前，最多等复核页更新这么久。 */
const SETTLE_WAIT_MS = 3000;

interface DoneReview {
  taskId: string;
  review: PdfReview | null;
  todo: number;
  total: number;
  /** 右栏停在哪个标签。 */
  tab: "issues" | "settings";
  /** 左边换成文件清单（挑几个文件再翻一次时用）。 */
  files: boolean;
  batch: boolean;
  stopWatching: () => void;
}

let shown: DoneReview | null = null;

export interface DoneBar {
  /** 正常完成时不给，写「完成，N 页要看」；停止、有文件没生成时写原来的标题。 */
  title?: string;
  /** 要让人知道的话：停在哪、改存到哪。 */
  note?: string;
  openOutput: () => void;
  another: () => void;
  menu: MenuItem[];
}

function count(snapshot: PdfPagesSnapshot): [number, number] {
  const pages = snapshot.files.flatMap((file) => file.pages);
  return [pages.filter(pageNeedsLook).length, pages.length];
}

/** 这次结果能不能在完成页里复核；以前的任务、记录已清理的照旧用旧面板。
 *  数字确认（SCAN_NUMBER_CONFIRM，现在关着）的页也照旧：那里才有确认的入口。 */
export function canReviewHere(local: LocalTask | null): local is LocalTask {
  const snapshot = local?.pdfPagesSnapshot;
  return Boolean(local?.task.terminal && snapshot && !local.pdfPagesUnavailable && hasPageRecords(snapshot)
    && !snapshot.files.some((file) => file.pages.some(numberBadge)));
}

function current(local: LocalTask): DoneReview {
  const taskId = local.task.task_id;
  if (shown?.taskId === taskId) return shown;
  closeDoneReview();
  const [todo, total] = count(local.pdfPagesSnapshot!);
  shown = { taskId, review: null, todo, total, tab: "issues", files: false, batch: false, stopWatching: () => undefined };
  return shown;
}

/** 离开这一页、换了任务、收起结果：附在输出文件里的复核页这时更新。 */
export function closeDoneReview(): void {
  const closing = shown;
  shown = null;
  closing?.stopWatching();
  closing?.review?.close();
}

/** 正开着文件清单，在挑要重翻的文件。 */
export function pickingFiles(): boolean {
  return Boolean(shown?.files);
}

/** 左栏：一条结果、要说的话、逐页对照（或文件清单）。 */
export function buildDoneMain(local: LocalTask, bar: DoneBar, files: HTMLElement): HTMLElement[] {
  const state = current(local);
  const snapshot = local.pdfPagesSnapshot!;
  const nodes = [buildBar(local, state, bar)];
  if (bar.note) {
    const note = el("p", "ws-note rvw-done-note");
    note.textContent = bar.note;
    nodes.push(note);
  }
  const pickFiles = (): void => {
    Object.assign(state, { files: true, tab: "settings" });
    rerender("pdf");
  };
  const notices = buildNotices("pdf", state.taskId, snapshot, state.total, false, pickFiles);
  for (const notice of notices) notice.classList.add("alone");
  nodes.push(...notices, state.files ? files : host("main"));
  return nodes;
}

function buildBar(local: LocalTask, state: DoneReview, bar: DoneBar): HTMLElement {
  const head = markMorphBoundary(el("div", "rvw-head"));
  const dot = el("i", state.todo || bar.title ? "rvw-dot" : "rvw-dot ok");
  const title = el("b", FIT_CLIP);
  title.textContent = bar.title ?? (state.todo ? t("完成，{0} 页要看", fmtNum(state.todo)) : t("完成，都看完了"));
  const total = el("span", `rvw-total ${FIT_CLIP}`);
  total.textContent = t("共 {0} 页", fmtNum(state.total));
  const actions = el("span", "rvw-head-actions");
  const batch = pdfBatchRerunState.pdf?.taskId === state.taskId;
  const more = createButton({ label: "⋯", size: "mini", title: t("更多"), onClick: () => {
    // 在复核里重画好的页不能再列进来，所以看复核手上那份；有页正在重画、记录清理过时不给。
    const now = state.review?.snapshot() ?? local.pdfPagesSnapshot!;
    const failed = pdfBatchRerunState.pdf || now.rerun.active || !now.rerun_actionable ? [] : failedPagesToRedraw(now);
    openMenu(more, [
      // 只有一页时，那一页自己的「重新生成这一页」就够了。
      ...(failed.length > 1 ? [{ label: t("仅重新生成这 {0} 页", failed.length), description: t("翻译失败的页"), onSelect: () => confirmPdfBatchRerun("pdf", state.taskId, failed) }] : []),
      { label: state.files ? t("回到逐页对照") : t("文件清单"), onSelect: () => {
        Object.assign(state, state.files ? { files: false, tab: "issues" } : { files: true, tab: "settings" });
        rerender("pdf");
      } },
      ...bar.menu,
    ]);
  } });
  more.setAttribute("aria-label", t("更多"));
  actions.append(
    createBusyButton({ label: t("打开输出文件夹"), busyLabel: t("打开输出文件夹"), busyKey: `done-output:${state.taskId}`, size: "mini", onClick: () => openSettled(state, bar.openOutput) }),
    // 换掉这批文件会让排在后面的页不再重画。
    createButton({ label: t("翻译别的文件"), size: "mini", disabled: batch, title: batch ? t("正在批量重新生成，完成或停止后再换文件。") : "", onClick: bar.another }),
    more,
  );
  head.append(dot, title, total, actions);
  return head;
}

/** 看过的页先从附的复核页里去掉，再打开文件夹；有页正在重画时不一直等。 */
async function openSettled(state: DoneReview, openOutput: () => void): Promise<void> {
  await Promise.race([state.review?.settle(), new Promise((done) => window.setTimeout(done, SETTLE_WAIT_MS))]);
  openOutput();
}

function host(place: "main" | "side"): HTMLElement {
  const node = markMorphOpaque(el("div", "rvw-host"));
  node.dataset.key = `rvw-${place}`;
  return node;
}

/** 右栏最上面的两个标签；停在「问题」时下面是逐条的问题，不画翻译设置。 */
export function buildDoneSide(local: LocalTask): { tabs: HTMLElement; issues: HTMLElement | null } {
  const state = current(local);
  const tabs = createSegmented({
    options: [
      { value: "issues", label: state.todo ? t("问题 {0} 页", fmtNum(state.todo)) : t("逐页") },
      { value: "settings", label: t("翻译设置") },
    ],
    value: state.tab,
    ariaLabel: t("右栏"),
    motionKey: "pdf-done-side",
    tabs: true,
    onChange: (value) => {
      state.tab = value === "settings" ? "settings" : "issues";
      if (state.tab === "issues") state.files = false;
      rerender("pdf");
    },
  });
  tabs.classList.add("rvw-tabs");
  return { tabs, issues: state.tab === "issues" ? host("side") : null };
}

/** 画完以后：把复核放进空位；这一页已经不该有复核时收起来。 */
export function mountDoneReview(root: HTMLElement, local: LocalTask | null, wanted: boolean, openOutput: () => void): void {
  if (!wanted || !canReviewHere(local)) {
    closeDoneReview();
    return;
  }
  const state = current(local);
  if (!state.review) {
    void open(state, local, openOutput);
    return;
  }
  for (const [key, node] of [["rvw-main", state.review.main], ["rvw-side", state.review.side]] as const) {
    const place = root.querySelector(`[data-key="${key}"]`);
    if (place && node.parentElement !== place) place.replaceChildren(node);
  }
  // 批量重新生成开始或结束：按钮跟着锁上或放开。
  const batch = pdfBatchRerunState.pdf?.taskId === state.taskId;
  if (batch !== state.batch) {
    state.batch = batch;
    state.review.refresh();
  }
}

async function open(state: DoneReview, local: LocalTask, openOutput: () => void): Promise<void> {
  const { taskId } = state;
  const client = await getClient().catch(() => null);
  if (!client || shown !== state || state.review || !local.pdfPagesSnapshot) return;
  state.review = createPdfReview({
    client,
    taskId,
    stopped: local.task.state === "stopped",
    locked: () => pdfBatchRerunState.pdf?.taskId === taskId ? t("正在批量重新生成失败页，请待完成后再单独操作该页；如需提前停止，请点击上方的「停止」。") : "",
    editText: (file, page) => openPdfWorkspaceReviewEdit("pdf", taskId, file, page),
    finish: { label: t("打开输出文件夹"), run: () => openSettled(state, openOutput) },
    onRedrawn: () => void refreshTerminalTask("pdf", taskId),
    onChange: (todo, total) => {
      if (todo === state.todo && total === state.total) return;
      const done = !todo && state.todo > 0;
      Object.assign(state, { todo, total });
      // 正在画复核自己：等它画完再重画外面。
      queueMicrotask(() => {
        if (shown !== state) return;
        rerender("pdf");
        if (done) void state.review?.settle();
      });
    },
  }, local.pdfPagesSnapshot);
  // 批量重新生成由工作区发起，它每画好一页这里也跟着换。
  state.stopWatching = watchPdfPagesSnapshot(taskId, () => {
    if (pdfBatchRerunState.pdf?.taskId === taskId) state.review?.refresh();
  });
  rerender("pdf");
}
