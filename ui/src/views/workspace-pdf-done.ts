// PDF 任务结束后的逐页面板：和进行中同一个样子（workspace-pdf-grid.ts），这里管结束后能做什么：
// 单页重新生成、改文字、把失败的几页一起重新生成。另一个标签是文件清单，用来勾选后再翻一次。

import type { PdfPage, PdfPageFile, PdfPagesSnapshot } from "../api-client";
import { createButton, createChip } from "../components";
import { t, tx } from "../i18n";
import { hasBabeldocPageReviewIssue, resolveEditablePagesForFile, shouldShowPdfPageEditButton } from "../review-edit/pdf-helpers";
import type { LocalTask, Surface } from "./workspace";
import { buildPdfPagePanel, cellOf, type PanelCell, type PanelMode } from "./workspace-pdf-grid";
import { numberBadge, numberNotices, numbersChecked } from "./workspace-pdf-numbers";
import {
  appendAroundEm, confirmPdfBatchRerun, confirmPdfPageRerun, deadUnitsLabel, ensurePdfReviewEditSummary, fileProducedOutput,
  isPageRerunning, noRedrawReason, openPdfPageCompareModal, openPdfWorkspaceReviewEdit, pageIsUnfinished, pageNeedsLook,
  pageNeedsRerun, pageNote, pdfBatchRerunState, pendingRerunFor, reviewResultChip, stopPdfBatchRerun, watchedRerunPage, type PdfPageRow,
} from "./workspace-pdf-pages";
import { el, redactedText } from "./workspace-util";

/** 打开逐页复核，直接停在这一页。 */
export type OpenPageReview = (file: PdfPageFile, page: PdfPage) => void;

/** 没有逐页记录时返回 null，调用方照旧画文件清单。任务结束后最后那次逐页状态可能没取到
 *  （snapshot.terminal 还是 false）：照样画，只能看，取到了再放开按钮。 */
export function buildPdfDonePanel(surface: Surface, local: LocalTask, fileCount: number, files: HTMLElement, review: OpenPageReview): HTMLElement | null {
  const snapshot = local.pdfPagesSnapshot;
  if (!snapshot) return null;
  const taskId = local.task.task_id;
  // 只认「已停止」：别的终态下没跑到的页照旧写「待处理」。
  const stopped = local.task.state === "stopped";
  const unavailable = Boolean(local.pdfPagesUnavailable);
  const pending = pendingRerunFor(surface, taskId);
  const watched = watchedRerunPage(taskId);
  const redrawing = (file: PdfPageFile, page: PdfPage): boolean => isPageRerunning(snapshot, file, page, pending)
    || (watched?.relativePath === file.relative_path && watched.pageNumber === page.page_number);
  const pages = snapshot.files.flatMap((file) => file.pages);
  const cell = (file: PdfPageFile, page: PdfPage): PanelCell => {
    if (redrawing(file, page)) return "run";
    const kind = cellOf(page);
    return pageNeedsLook(page) && kind !== "dgr" ? "warn" : kind;
  };
  const kinds = new Set(snapshot.files.flatMap((file) => file.pages.filter((page) => !pageNeedsLook(page)).map((page) => cell(file, page))));
  const legend: [PanelCell, string][] = [
    ["ok", snapshot.review_enabled ? t("通过") : t("已生成")],
    ["run", t("重新生成中")],
    ["unseen", t("未审核")],
    ["mute", t("保留原样")],
    ["idle", stopped ? t("停止前未处理") : t("待处理")],
  ];
  const mode: PanelMode = {
    ended: true,
    other: { label: [t("文件"), fileCount].join(" "), build: () => files },
    notices: buildNotices(surface, taskId, snapshot, pages.length, unavailable),
    group: (page) => pageNeedsLook(page) ? "todo" : "rest",
    cell,
    chip: (file, page) => redrawing(file, page) ? createChip({ label: t("重新生成中"), tone: "tint" }) : reviewResultChip(page, stopped, snapshot.review_enabled),
    badge: (file, page) => {
      const label = numberBadge(page);
      if (!label) return null;
      const button = createButton({ label: label + "  ›", size: "mini", disabled: !snapshot.terminal || redrawing(file, page), onClick: () => openPdfPageCompareModal(surface, taskId, file, page, true) });
      button.classList.add("scan-badge");
      return button;
    },
    why: (file, page) => redrawing(file, page)
      ? t("正在重新生成该页，完成后将更新输出文件")
      : [pageNote(page, stopped, snapshot.review_enabled), numbersChecked(page) ? t("你已核对本页数字。") : ""].filter(Boolean).join(" "),
    redrawing,
    legend: legend.filter(([kind]) => kinds.has(kind)),
    note: (file, page) => redrawing(file, page) ? "" : rerunBlocked(surface, taskId, snapshot, file, page, stopped, unavailable) || lastRerunError(snapshot),
    lead: (file, page) => {
      if (!snapshot.terminal || !pageNeedsLook(page)) return null;
      return createButton({ label: t("复核这一页"), size: "mini", disabled: redrawing(file, page), onClick: () => review(file, page) });
    },
    actions: (file, page) => buildActions(surface, taskId, snapshot, file, page, stopped, unavailable),
  };
  return buildPdfPagePanel(surface, taskId, snapshot, mode);
}

function lastRerunError(snapshot: PdfPagesSnapshot): string {
  return snapshot.rerun.error ? t("上次重新生成未成功：{0}", tx(redactedText(snapshot.rerun.error, t("输出文件未改动。")))) : "";
}

function batchOf(surface: Surface, taskId: string) {
  const batch = pdfBatchRerunState[surface];
  return batch?.taskId === taskId ? batch : undefined;
}

function rerunGoing(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot): boolean {
  return snapshot.rerun.active || Boolean(pendingRerunFor(surface, taskId) || watchedRerunPage(taskId));
}

/** 这一页现在不能重新生成的原因；能重新生成时为空串。从具体到笼统排。 */
function rerunBlocked(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, file: PdfPageFile, page: PdfPage, stopped: boolean, unavailable: boolean): string {
  if (unavailable) return t("该任务的逐页记录已清理，无法再重新生成单页。");
  if (!snapshot.terminal) return t("加载中…");
  // 没有页图的原因已经写在页图的位置上，不再说一遍。
  if (page.skipped_oversize) return "";
  if (page.status !== "pending" && !fileProducedOutput(file)) {
    return file.status === "stopped"
      ? t("该文件在停止前未处理完成，尚未生成；对同一输出目录执行「继续上次翻译」即可补全。")
      : t("该文件本次未能生成，单页重新生成无法解决；请仅勾选该文件，重新开始翻译。");
  }
  if (pageIsUnfinished(page)) {
    return stopped && page.status === "pending"
      ? t("停止时尚未处理到该页，并非生成失败，单页重新生成无法解决；请对同一输出目录执行「继续上次翻译」，将其重新加入队列。")
      : t("该页未生成结果，单页重新生成无法解决；请重新创建任务。");
  }
  // 批量在跑时 rerun.active 同样为真：先说能按「停止」的那一句。
  if (batchOf(surface, taskId)) return t("正在批量重新生成失败页，请待完成后再单独操作该页；如需提前停止，请点击上方的「停止」。");
  if (rerunGoing(surface, taskId, snapshot)) return t("有页面正在重新生成，请待完成后再操作其他页面。");
  return snapshot.rerun_actionable ? "" : t("该任务的逐页记录已清理，无法再重新生成单页。");
}

function buildActions(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, file: PdfPageFile, page: PdfPage, stopped: boolean, unavailable: boolean): HTMLElement[] {
  const buttons: HTMLElement[] = [];
  const busy = rerunGoing(surface, taskId, snapshot) || Boolean(batchOf(surface, taskId));
  const editable = snapshot.files.some((item) => item.pages.some((one) => shouldShowPdfPageEditButton({ terminal: true, file: item, page: one })
    || (fileProducedOutput(item) && one.babeldoc_status === "done" && hasBabeldocPageReviewIssue(one))));
  const summary = editable && snapshot.terminal ? ensurePdfReviewEditSummary(surface, taskId) : null;
  if (summary?.available && shouldShowPdfPageEditButton({
    terminal: true, file, page, reviewSummary: summary, editablePageNumbers: resolveEditablePagesForFile(summary, file, snapshot.files),
  })) {
    buttons.push(createButton({
      label: t("改文字"),
      size: "mini",
      disabled: busy,
      title: busy ? t("有页面正在重新生成，请待完成后再修改文字。") : t("修改该页需要复核的译文，不重新调用模型"),
      onClick: () => openPdfWorkspaceReviewEdit(surface, taskId, file, page),
    }));
  }
  const blocked = rerunBlocked(surface, taskId, snapshot, file, page, stopped, unavailable);
  buttons.push(createButton({
    label: t("重新生成"),
    size: "mini",
    disabled: Boolean(blocked) || page.skipped_oversize,
    title: blocked || noRedrawReason(page),
    onClick: () => confirmPdfPageRerun(surface, taskId, file, page),
  }));
  return buttons;
}

/** 格子上面的提示条：数字确认记录的提醒，以及失败的几页（或正在进行的批量重新生成）。
 *  给了 pickFiles 是完成页里直接复核：能单页重新生成的页在那里逐条列着，这里只说整份没生成的文件。 */
export function buildNotices(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, total: number, unavailable: boolean, pickFiles?: () => void): HTMLElement[] {
  const notices: HTMLElement[] = [];
  const warning = numberNotices.get(snapshot);
  if (warning) {
    const line = el("p", "pdf-run-warn");
    line.textContent = warning;
    notices.push(line);
  }
  const bar = buildBatchBar(surface, taskId) ?? buildFailedBar(surface, taskId, snapshot, total, unavailable, pickFiles);
  if (bar) notices.push(bar);
  return notices;
}

function buildBatchBar(surface: Surface, taskId: string): HTMLElement | null {
  const batch = batchOf(surface, taskId);
  if (!batch) return null;
  const bar = el("div", "pdf-fixbar busy");
  const txt = el("span", "txt");
  const em = el("em");
  const small = el("small");
  const { current } = batch;
  if (batch.stopped) {
    const remaining = Math.max(0, batch.total - batch.done - 1);
    if (remaining > 0) {
      em.textContent = t("{0} 页", remaining);
      appendAroundEm(txt, t("已停止，其余 {0} 不再重新生成"), em);
    } else {
      txt.append(t("已停止，当前为最后一页"));
    }
    if (current) txt.append(t("；正在等待 {0} 第 {1} 页完成", current.fileName, current.pageNumber));
    small.textContent = t("已发送的当前页无法中止，将处理完成并照常计费；该页完成后即停止。");
  } else {
    em.textContent = t("第 {0} / {1} 页", batch.done + 1, batch.total);
    appendAroundEm(txt, t("正在重新生成 {0}"), em);
    if (current) txt.append(t("：{0} 第 {1} 页", current.fileName, current.pageNumber));
    small.textContent = t("完成后将自动替换译文页并重新合成该文件的输出 PDF，其余页面不受影响。");
  }
  txt.append(small);
  bar.append(el("span", "spin"), txt);
  if (!batch.stopped) bar.append(createButton({ label: t("停止"), size: "mini", onClick: () => stopPdfBatchRerun(surface, taskId) }));
  return bar;
}

/** 没有译文、能单页重新生成的页。 */
export function failedPagesToRedraw(snapshot: PdfPagesSnapshot): PdfPageRow[] {
  return snapshot.files.filter(fileProducedOutput).flatMap((file) => file.pages.filter(pageNeedsRerun).map((page) => ({ file, page })));
}

/** 失败页按所在文件有没有写出来分两拨：写出来的能单页重新生成，没写出来的只能整份再翻。 */
function buildFailedBar(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, total: number, unavailable: boolean, pickFiles?: () => void): HTMLElement | null {
  const failed: PdfPageRow[] = snapshot.files.flatMap((file) => file.pages.filter(pageNeedsRerun).map((page) => ({ file, page })));
  if (!failed.length) return null;
  const again = pickFiles ? [] : failedPagesToRedraw(snapshot);
  const dead = failed.filter(({ file }) => !fileProducedOutput(file));
  if (!again.length && !dead.length) return null;
  const bar = el("div", "pdf-fixbar");
  const txt = el("span", "txt");
  const em = el("em");
  const small = el("small");
  if (again.length) {
    em.textContent = t("{0} 页", again.length);
    appendAroundEm(txt, dead.length
      ? t("{0}未生成译文，输出 PDF 中这些页面为占位图；另有 {1}及其所在文件均未生成。", "{0}", deadUnitsLabel(dead))
      : t("{0}未生成译文，输出 PDF 中这些页面为占位图。"), em);
    const rest = total - failed.length;
    small.textContent = rest > 0
      ? t("重新生成仅涉及这 {0} 页，其余 {1} 页不会再次调用模型。", again.length, rest)
      : t("将逐页重新生成这 {0} 页，完成后替换输出文件中的占位图。", again.length);
  } else {
    em.textContent = deadUnitsLabel(dead);
    const files = new Set(dead.map(({ file }) => file.relative_path)).size;
    appendAroundEm(txt, files > 1 ? t("{0}未生成译文，这 {1} 个文件均未生成。", "{0}", files) : t("{0}未生成译文，该文件未生成。"), em);
    small.textContent = pickFiles
      ? t("文件未能生成，单页重新生成无法解决；请仅勾选这些文件，重新开始翻译。")
      : t("文件未能生成，单页重新生成无法解决；请在「文件」页签中仅勾选这些文件，重新开始翻译。");
  }
  txt.append(small);
  bar.append(el("span", "dot"), txt);
  if (pickFiles) bar.append(createButton({ label: t("选择文件"), size: "mini", onClick: pickFiles }));
  if (again.length) {
    bar.append(createButton({
      label: t("仅重新生成这 {0} 页", again.length),
      size: "mini",
      disabled: rerunGoing(surface, taskId, snapshot) || unavailable || !snapshot.terminal || !snapshot.rerun_actionable,
      onClick: () => confirmPdfBatchRerun(surface, taskId, again),
    }));
  }
  return bar;
}
