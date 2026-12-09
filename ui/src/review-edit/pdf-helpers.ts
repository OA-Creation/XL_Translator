// PDF 复核译文的纯逻辑辅助函数：混合 PDF 边界提示、短页码标、页级定位解析、
// 不可原位改写判定、写回完成警告提示、工作区「改文字」按钮准入判定与跨视图刷新通知。
// 任务详情、复核弹窗与 PDF 工作区共用这里，避免重复实现与循环依赖。

import type {
  PdfPage,
  PdfPageFile,
  ReviewEditPage,
  ReviewEditPdfScope,
  ReviewEditRewriteState,
  ReviewEditRow,
  ReviewEditSummary,
} from "../api-client";
import { t, tx } from "../i18n";

/** 与 core/pdf_models.py SCREENSHOT_INPLACE_NOTE 保持一致。 */
const SCREENSHOT_INPLACE_NOTE = "按截图识别文字并原位替换"; // i18n-ignore 后端原文前缀

/** 缺省按 true 处理；仅当后端显式标记 writable === false 时禁止编辑与重译。 */
export function isRowWritable(row: Pick<ReviewEditRow, "writable">): boolean {
  return row.writable !== false;
}

/** 不可原位改写的原因文案（优先取后端给的具体原因，缺省兜底）。 */
export function unwritableRowReason(row: Pick<ReviewEditRow, "reason" | "writable">): string {
  if (isRowWritable(row)) return "";
  const specific = row.reason?.trim();
  if (specific) return tx(specific);
  return t("该处无法原位擦除重写，暂不支持修改译文。");
}

/** 列表条目左侧的短页码标（如 P3）；非 PDF 或截图原位不重复堆叠无效页码。 */
export function shortPageTag(
  row: Pick<ReviewEditRow, "page" | "route" | "location">,
  kind?: ReviewEditPage["kind"],
): string {
  if (kind !== "pdf") return "";
  if (row.route === "screenshot") return "";
  if (row.location?.trim() === "图片文件") return ""; // i18n-ignore 后端原文位置标签
  if (typeof row.page !== "number" || !Number.isFinite(row.page) || row.page <= 0) return "";
  return `P${Math.floor(row.page)}`;
}

/** 从「第 3 页」或「Page 3」等页级位置标签中解析 1-based 页码。 */
export function parsePageNumberFromLocation(location: string): number | null {
  const trimmed = location.trim();
  if (!trimmed) return null;
  const zh = /^第\s*(\d+)\s*页$/.exec(trimmed); // i18n-ignore 解析中文页码标签
  if (zh) {
    const n = Number(zh[1]);
    return Number.isFinite(n) && n > 0 ? Math.floor(n) : null;
  }
  const latin = /^page\s+(\d+)$/i.exec(trimmed);
  if (latin) {
    const n = Number(latin[1]);
    return Number.isFinite(n) && n > 0 ? Math.floor(n) : null;
  }
  return null;
}

/** 混合 PDF 弹窗顶部中性边界提示条文案。
 *  若全部是可编辑文字页（无图像翻译页也无其他不可编辑页），返回空串，不显示多余边界条。 */
export function formatPdfScopeNotice(scope: ReviewEditPdfScope | null | undefined): string {
  if (!scope) return "";
  const total = Math.max(0, Math.floor(Number(scope.total_pages) || 0));
  const editable = Math.max(0, Math.floor(Number(scope.editable_pages) || 0));
  const imagePages = Math.max(0, Math.floor(Number(scope.image_pages) || 0));
  const otherPages = Math.max(0, Math.floor(Number(scope.other_uneditable_pages) || 0));
  if (total <= 0 || (imagePages === 0 && otherPages === 0)) return "";
  if (imagePages > 0 && otherPages === 0) {
    return t("本任务共 {0} 页：可在此修改 {1} 页文字页；另 {2} 页为图像翻译页（请在 PDF 工作区逐页重新生成），写回时其余页面原样保留。", total, editable, imagePages);
  }
  if (imagePages === 0 && otherPages > 0) {
    return t("本任务共 {0} 页：可在此修改 {1} 页文字页；另 {2} 页不支持文字修改，写回时其余页面原样保留。", total, editable, otherPages);
  }
  return t("本任务共 {0} 页：可在此修改 {1} 页文字页；另 {2} 页为图像翻译页（请在 PDF 工作区逐页重新生成），{3} 页不支持文字修改，写回时其余页面原样保留。", total, editable, imagePages, otherPages);
}

/** 写回完成后的提示文案；对含 overflow_count / skipped_count 的 PDF 写回附带明确检查提醒。 */
export function formatRewriteSuccessToast(
  state: Pick<ReviewEditRewriteState, "count" | "overflow_count" | "skipped_count">,
  fallbackCounts?: { overflow_count?: number; skipped_count?: number } | null,
): string {
  const base = t("已把 {0} 条修改更新到译文文件，日志里记下了改了哪些。", state.count ?? 0);
  const overflow = Math.max(0, Math.floor(Number(state.overflow_count ?? fallbackCounts?.overflow_count ?? 0) || 0));
  const skipped = Math.max(0, Math.floor(Number(state.skipped_count ?? fallbackCounts?.skipped_count ?? 0) || 0));
  if (overflow > 0 && skipped > 0) {
    return t("{0} 有 {1} 处改后空间偏紧，{2} 处未能写入仍保留原文，建议打开文件检查。", base, overflow, skipped);
  }
  if (overflow > 0) {
    return t("{0} 有 {1} 处改后空间偏紧，建议打开文件检查。", base, overflow);
  }
  if (skipped > 0) {
    return t("{0} 有 {1} 处未能写入仍保留原文，建议打开文件检查。", base, skipped);
  }
  return base;
}

/** 原位替换（含截图原位）页是否存在待复核问题。 */
export function hasInplacePageReviewIssue(
  page: Pick<
    PdfPage,
    "inplace_review" | "inplace_overflow" | "inplace_untranslated" | "inplace_term_review" | "inplace_review_items"
  >,
): boolean {
  return (
    Number(page.inplace_review ?? 0) > 0 ||
    Number(page.inplace_overflow ?? 0) > 0 ||
    Number(page.inplace_untranslated ?? 0) > 0 ||
    Number(page.inplace_term_review ?? 0) > 0 ||
    (page.inplace_review_items?.length ?? 0) > 0
  );
}

/** 该页是否为截图原位替换成功页。 */
export function isScreenshotInplacePage(
  file: Pick<PdfPageFile, "source_type">,
  page: Pick<PdfPage, "status" | "route_note">,
): boolean {
  return (
    file.source_type === "image" &&
    page.status === "success" &&
    (page.route_note ?? "").trim().startsWith(SCREENSHOT_INPLACE_NOTE)
  );
}

/** 段落重排页是否存在待复核问题（为后续段落重排接入复核编辑预留）。 */
function hasBabeldocPageReviewIssue(
  page: Pick<PdfPage, "quality_flagged" | "review_status" | "review_summary" | "emergency_ratio_normalized">,
): boolean {
  return Boolean(
    page.quality_flagged ||
      page.emergency_ratio_normalized ||
      page.review_status === "failed" ||
      page.review_summary?.trim(),
  );
}

export interface PdfPageEditButtonCheck {
  terminal: boolean;
  file: Pick<PdfPageFile, "source_type" | "status">;
  page: PdfPage;
  /** 后端 review-edit summary；已明确为 available=false 时不显示，未传或 available=true 时按页状态判定。 */
  reviewSummary?: ReviewEditSummary | null;
  /** 可选：该文件在复核台账中的可编辑页码集合（支持后续段落重排页接入）。 */
  editablePageNumbers?: ReadonlySet<number> | readonly number[] | null;
}

/** PDF 工作区「逐页审核表」是否对该行显示「改文字」快捷按钮。
 *
 *  严格遵守产品原则：只对「需要复核」的可编辑文字页显示；
 *  已通过、无需复核的文字页与图像翻译页绝不显示。 */
export function shouldShowPdfPageEditButton(opts: PdfPageEditButtonCheck): boolean {
  const { terminal, file, page, reviewSummary, editablePageNumbers } = opts;
  if (!terminal) return false;
  if (file.status !== "completed" && file.status !== "needs_review") return false;
  if (reviewSummary && !reviewSummary.available) return false;

  // 原位替换成功页：仅当存在待复核问题时显示，已通过无需复核的绝不显示。
  if (page.inplace_status === "done") {
    return hasInplacePageReviewIssue(page);
  }
  // 截图原位替换成功页：仅当存在待复核问题时显示。
  if (isScreenshotInplacePage(file, page)) {
    return hasInplacePageReviewIssue(page);
  }
  // 后续扩展（例如段落重排页）：仅当位于 editable_page_numbers 且存在待复核问题时显示。
  if (page.babeldoc_status === "done" && editablePageNumbers) {
    const allowed =
      editablePageNumbers instanceof Set
        ? editablePageNumbers.has(page.page_number)
        : (editablePageNumbers as readonly number[]).includes(page.page_number);
    return allowed && hasBabeldocPageReviewIssue(page);
  }
  // 图像翻译页及其他不可编辑页绝不显示「改文字」。
  return false;
}

export type PdfReviewRowKind = "editable" | "image" | "other_uneditable";

export interface PdfReviewRowSignals {
  location: string;
  rawStatus: string;
  translatedImagePath: string;
  route?: string;
  issueKind?: string;
  pdfScope?: ReviewEditPdfScope | null;
}

const EDITABLE_ISSUE_KINDS = new Set([
  "untranslated",
  "overflow",
  "term",
  "review",
  "review_draft",
  "skipped",
  "graphics_nearby",
]);

/** 判断任务详情复核表中的一条 PDF 问题行属于可编辑文字页、图像翻译页还是其他不可编辑项。 */
export function classifyPdfReviewIssueRow(signals: PdfReviewRowSignals): PdfReviewRowKind {
  const status = signals.rawStatus.trim();
  const route = (signals.route ?? "").trim();
  const issueKind = (signals.issueKind ?? "").trim();
  const loc = signals.location.trim();

  // 明确的原位替换文字页问题（排除「原位替换没成功」）
  if (route === "inplace" || route === "screenshot" || EDITABLE_ISSUE_KINDS.has(issueKind)) {
    return "editable";
  }
  if (status.includes("原位替换") && !/没成功|未成功/.test(status)) { // i18n-ignore 后端原文状态
    return "editable";
  }

  // 明确的图像翻译页问题（有译图路径，或命中审核未通过 / 占位页 / 比例修正 / 自动检查等图像页状态）
  if (signals.translatedImagePath.trim()) {
    return "image";
  }
  if (/审核未通过|占位|页面比例|自动检查发现问题|失败/.test(status)) { // i18n-ignore 后端原文状态
    return "image";
  }

  // 其余不可编辑项（整份文件、保留原样、原位替换没成功、重新排版、大幅面跳过等）
  if (
    loc === "整份文件" || // i18n-ignore 后端原文位置标签
    /保留原样|原位替换没成功|原位替换未成功|重新排版|幅面过大|未翻译任何内容/.test(status) // i18n-ignore 后端原文状态
  ) {
    return "other_uneditable";
  }

  // 兜底：若任务本身全是可编辑页（无图像页也无其他页），按可编辑处理；有图像页时避免盲目弹窗。
  if (
    signals.pdfScope &&
    (signals.pdfScope.image_pages > 0 || signals.pdfScope.other_uneditable_pages > 0)
  ) {
    return signals.pdfScope.image_pages > 0 ? "image" : "other_uneditable";
  }
  return "editable";
}

// ---------------------------------------------------------------------------
// 跨视图写回完成通知：避免 tasks.ts 与 workspace-pdf-pages.ts 产生循环引用。
// ---------------------------------------------------------------------------

type RewriteListener = (taskId: string) => void;
const rewriteListeners = new Set<RewriteListener>();

export function onReviewRewriteComplete(listener: RewriteListener): () => void {
  rewriteListeners.add(listener);
  return () => rewriteListeners.delete(listener);
}

export function notifyReviewRewriteComplete(taskId: string): void {
  for (const listener of [...rewriteListeners]) {
    try {
      listener(taskId);
    } catch (error) {
      console.debug("[review-edit] rewrite listener failed", error);
    }
  }
}
