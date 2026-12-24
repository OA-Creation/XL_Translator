// 翻译工作区 · PDF 任务没结束时对单页的操作：立即重试 / 重新生成、跳过、取消。
//
// 只管「能按什么、按了怎样」，不管摆在哪里：逐页面板换布局时直接拿 pageActionButtons 去放。
// 任务结束后的单页重新生成是另一条路（立刻重跑并重装输出文件），在 workspace-pdf-pages.ts。
//
// 要用工作区的 getClient、rerender 等，和 workspace-pdf-pages.ts 一样是刻意保留的循环引用：
// 只在函数体里用，不在顶层读取。

import type { PdfPage, PdfPageFile, PdfPagesSnapshot } from "../api-client";
import { createButton, openModal, showToast } from "../components";
import { t, tx } from "../i18n";
import { getClient, rerender, type Surface } from "./workspace";
import { fetchPdfPagesSnapshot } from "./workspace-pdf-pages";
import { redactedText } from "./workspace-util";

export type PageAction = "regenerate" | "skip" | "cancel";

/** 请求已发出、新快照还没回来的页：这期间按钮按不动，连点两下只算一次。 */
const sending = new Set<string>();

function pageKey(taskId: string, file: PdfPageFile, page: PdfPage): string {
  return JSON.stringify([taskId, file.relative_path, page.page_number]);
}

export function pageActionSending(taskId: string, file: PdfPageFile, page: PdfPage): boolean {
  return sending.has(pageKey(taskId, file, page));
}

/** 这一页在排队等什么；真正开始重新生成后是空串，那时看 page.retry_active。 */
export function pageQueued(page: PdfPage): "" | "regenerate" | "skip" {
  return page.pending_action;
}

/** 没结束的任务现在不能操作单页的原因；能操作时为空串。 */
export function pageActionsNote(snapshot: PdfPagesSnapshot): string {
  if (snapshot.terminal || snapshot.actionable) return "";
  return snapshot.state === "stopping"
    ? t("任务正在停止，暂时无法操作单页。")
    : t("正在生成输出文件，暂时无法操作单页；任务结束后可以重新生成。");
}

export interface PageActionItem { action: PageAction; label: string; disabled: boolean }

/** 没结束的任务里，这一页现在有哪些操作；没有合适的操作时为空。已经排队的操作只能取消，不会再发一次。 */
export function pageActionItems(taskId: string, snapshot: PdfPagesSnapshot, file: PdfPageFile, page: PdfPage): PageActionItem[] {
  if (snapshot.terminal || page.skipped_oversize) return [];
  const failed = page.status === "failed" || page.placeholder;
  const queued = pageQueued(page);
  const finished = failed || page.status === "success" || page.status === "emergency_normalized";
  if (!finished && !queued && !page.retry_active) return [];
  const disabled = !snapshot.actionable || page.retry_active || pageActionSending(taskId, file, page);
  const items: PageActionItem[] = [queued === "regenerate"
    ? { action: "cancel", label: t("取消重试"), disabled }
    : { action: "regenerate", label: failed || page.retry_active ? t("立即重试") : t("重新生成"), disabled }];
  // 图片任务不生成占位页，后端不接跳过。
  if (queued === "skip") items.push({ action: "cancel", label: t("取消跳过"), disabled });
  else if ((failed || page.retry_active) && file.source_type !== "image") items.push({ action: "skip", label: t("跳过该页"), disabled });
  return items;
}

export function pageActionButtons(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, file: PdfPageFile, page: PdfPage): HTMLElement[] {
  return pageActionItems(taskId, snapshot, file, page).map(({ action, label, disabled }) => createButton({
    label,
    size: "mini",
    disabled,
    onClick: () => requestPdfPageAction(surface, taskId, snapshot, file, page, action),
  }));
}

/** 按下按钮。已经译好的页在运行中点重新生成会马上计费、换掉现有译文，先确认一次；失败的页直接排队。 */
export function requestPdfPageAction(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, file: PdfPageFile, page: PdfPage, action: PageAction): void {
  const run = (): void => void runPdfPageAction(surface, taskId, file, page, action);
  if (action !== "regenerate" || snapshot.state === "paused" || page.status === "failed" || page.placeholder) {
    run();
    return;
  }
  openModal({
    tone: "danger",
    icon: "warn",
    title: t("重新生成第 {0} 页？", page.page_number),
    body: [t("该页现有译文将被替换，无法换回。重新生成将再次调用模型，按该页用量计费。")],
    actions: [
      { label: t("取消") },
      { label: t("重新生成"), variant: "danger-solid", onClick: run },
    ],
  });
}

export async function runPdfPageAction(surface: Surface, taskId: string, file: PdfPageFile, page: PdfPage, action: PageAction): Promise<void> {
  const key = pageKey(taskId, file, page);
  if (sending.has(key)) return;
  sending.add(key);
  rerender(surface);
  try {
    const c = await getClient();
    if (action === "cancel") {
      const { accepted } = await c.cancelPdfPageAction(taskId, file.relative_path, page.page_number);
      // 点取消时它刚好跑完了：没有取消到什么，下面刷新出来的结果说了算。
      if (accepted.cancelled) showToast({ message: accepted.cancelled === "skip" ? t("已取消跳过第 {0} 页。", page.page_number) : t("已取消第 {0} 页的重试。", page.page_number) });
    } else {
      const send = action === "regenerate" ? c.regeneratePdfPage : c.skipPdfPage;
      const { accepted } = await send.call(c, taskId, file.relative_path, page.page_number);
      showToast({ message: accepted.applies_on === "running" ? t("正在重新生成该页") : acceptedToast(action, page, accepted.applies_on === "resume") });
    }
  } catch (error) {
    showToast({ message: tx(redactedText((error as Error)?.message, t("操作失败。"))), error: true });
  }
  try {
    // 没成功也要刷新：多半是这一页的状态已经变了，画面还停在旧的上。
    await fetchPdfPagesSnapshot(surface, taskId);
  } finally {
    sending.delete(key);
    rerender(surface);
  }
}

function acceptedToast(action: "regenerate" | "skip", page: PdfPage, onResume: boolean): string {
  if (action === "skip") return onResume ? t("已安排跳过第 {0} 页，继续翻译后执行。", page.page_number) : t("第 {0} 页将跳过。", page.page_number);
  return onResume ? t("已安排重新生成第 {0} 页，继续翻译后执行。", page.page_number) : t("第 {0} 页已排队，有空位就重新生成。", page.page_number);
}
