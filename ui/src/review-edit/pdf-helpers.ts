// PDF 复核译文的纯逻辑辅助函数：混合 PDF 边界提示、短页码标、页级定位解析、
// 不可原位改写判定、写回完成警告提示、工作区「改文字」按钮准入判定与跨视图刷新通知。
// 任务详情、复核弹窗与 PDF 工作区共用这里，避免重复实现与循环依赖。

import type {
  CadReviewRewriteResult,
  PdfPage,
  PdfPageFile,
  ReviewEditPage,
  ReviewEditPdfScope,
  ReviewEditRewriteState,
  ReviewEditRow,
  ReviewEditSummary,
  ReviewEditWarning,
} from "../api-client";
import { t, tx } from "../i18n";

/** 与 core/pdf_models.py SCREENSHOT_INPLACE_NOTE 保持一致。 */
const SCREENSHOT_INPLACE_NOTE = "按截图识别文字并原位替换"; // i18n-ignore 后端原文前缀

/** 缺省按 true 处理；仅当后端显式标记 writable === false 时禁止编辑与重译。 */
export function isRowWritable(row: Pick<ReviewEditRow, "writable">): boolean {
  return row.writable !== false;
}

/** 不可原位改写的原因文案（优先取后端给的 unwritable_reason，再回退 reason，最后兜底默认文案）。 */
export function unwritableRowReason(
  row: Pick<ReviewEditRow, "reason" | "writable" | "unwritable_reason">,
): string {
  if (isRowWritable(row)) return "";
  const specific = row.unwritable_reason?.trim() || row.reason?.trim();
  if (specific) return tx(specific);
  return t("该处无法原位擦除重写，暂不支持修改译文。");
}

/** 段落重排（BabelDOC）含公式占位符时，在「改成」输入框下方展示的保护提示文案。 */
export function formatProtectedTokensHint(tokens: readonly string[] | null | undefined): string {
  const cleaned = (tokens ?? []).map((tok) => tok.trim()).filter(Boolean);
  if (!cleaned.length) return "";
  const sample = cleaned.slice(0, 4).join(t("、"));
  return t("请原样保留公式占位符（如 {0}），不要删除或改动。", sample);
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

/** CAD 图纸写回完成后的提示文案；还有句子没有译文时说明有几句，旁边留了旧图纸时也说明。 */
export function formatCadRewriteToast(results: Pick<CadReviewRewriteResult, "untranslated" | "kept_copy">[]): string {
  const base = cadRewriteCounts(results);
  return results.some((result) => result.kept_copy) ? t("{0}图纸在交付后改动过，已在旁边留了一份。", base) : base;
}

function cadRewriteCounts(results: Pick<CadReviewRewriteResult, "untranslated">[]): string {
  const missing = results.reduce((sum, result) => sum + (result.untranslated ?? 0), 0);
  if (missing > 0) return t("已更新 {0} 个译文文件，有 {1} 句没有译文，已标为需复核。", results.length, missing);
  return t("已更新 {0} 个译文文件。", results.length);
}

/** 写回完成后的提示文案；对含 overflow_count / skipped_count / warnings 的 PDF 写回附带明确检查提醒。 */
export function formatRewriteSuccessToast(
  state: Pick<ReviewEditRewriteState, "count" | "overflow_count" | "skipped_count" | "skipped_files" | "warnings">,
  fallbackCounts?: { overflow_count?: number; skipped_count?: number; warnings?: ReviewEditWarning[] } | null,
): string {
  const base = t("已把 {0} 条修改更新到译文文件，日志里记下了改了哪些。", state.count ?? 0);
  const missing = state.skipped_files ?? [];
  if (missing.length > 0) {
    return t("{0} 有 {1} 个文件翻译时没有生成译文，这次跳过：{2}", base, missing.length, missing.slice(0, 3).join("、") + (missing.length > 3 ? "…" : ""));
  }
  const overflow = Math.max(0, Math.floor(Number(state.overflow_count ?? fallbackCounts?.overflow_count ?? 0) || 0));
  const skipped = Math.max(0, Math.floor(Number(state.skipped_count ?? fallbackCounts?.skipped_count ?? 0) || 0));
  if (overflow > 0 && skipped > 0) {
    return t("{0} 有 {1} 处改后空间偏紧，{2} 处未能写入，仍是改之前的内容，建议打开文件检查。", base, overflow, skipped);
  }
  if (overflow > 0) {
    return t("{0} 有 {1} 处改后空间偏紧，建议打开文件检查。", base, overflow);
  }
  if (skipped > 0) {
    return t("{0} 有 {1} 处未能写入，仍是改之前的内容，建议打开文件检查。", base, skipped);
  }
  const warnings = state.warnings ?? fallbackCounts?.warnings ?? [];
  const warningCount = Array.isArray(warnings) ? warnings.length : 0;
  if (warningCount > 0) {
    return t("{0} 有 {1} 条排版提示，建议打开文件检查。", base, warningCount);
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

/** 段落重排页是否存在待复核问题。 */
export function hasBabeldocPageReviewIssue(
  page: Pick<
    PdfPage,
    | "quality_flagged"
    | "review_status"
    | "review_summary"
    | "emergency_ratio_normalized"
    | "babeldoc_message"
    | "route_note"
  >,
): boolean {
  return Boolean(
    page.quality_flagged ||
      page.emergency_ratio_normalized ||
      page.review_status === "failed" ||
      page.review_summary?.trim() ||
      /需复核/.test(page.babeldoc_message ?? "") || // i18n-ignore 后端原文提示（如「；2 段需复核（见运行日志）」）
      /[没未]通过检查/.test(page.route_note ?? ""), // i18n-ignore 后端原文提示（兜底选用问题最少的段落重排结果）
  );
}

function normalizeFilePath(value: string | undefined): string {
  return (value ?? "").trim().replace(/\\/g, "/");
}

function baseFileName(value: string): string {
  const parts = value.split("/").filter(Boolean);
  return parts.length ? parts[parts.length - 1] : value;
}

function editableMapKeyMatchesFile(
  key: string,
  file: Pick<PdfPageFile, "name" | "relative_path">,
): boolean {
  const k = normalizeFilePath(key);
  if (!k) return false;
  const rel = normalizeFilePath(file.relative_path);
  const name = normalizeFilePath(file.name);
  if ((rel && k === rel) || (name && k === name)) return true;
  if (k.includes("/")) return false;
  return Boolean(rel && baseFileName(rel) === k);
}

function fileHasEditableRoutePage(
  file: Pick<PdfPageFile, "source_type" | "pages">,
): boolean {
  return file.pages.some(
    (page) =>
      page.inplace_status === "done" ||
      isScreenshotInplacePage(file, page) ||
      page.babeldoc_status === "done",
  );
}

/** 从 reviewSummary.editable_pages_by_file 中解析当前文件的可编辑页码集合。
 *  后端通常以 12 位 file_key 为键（工作区快照不含 file_key）：
 *  优先精确匹配 relative_path / name；未命中时，单文件任务直取唯一数组，
 *  多文件任务按候选可编辑文件顺序一一校验匹配，无法一一对应时再退回未归属条目的页码合集。 */
export function resolveEditablePagesForFile(
  reviewSummary: ReviewEditSummary | null | undefined,
  file: Pick<PdfPageFile, "name" | "relative_path" | "source_type" | "pages">,
  allFiles?: ReadonlyArray<Pick<PdfPageFile, "name" | "relative_path" | "source_type" | "pages">>,
): number[] | null {
  if (!reviewSummary || !reviewSummary.available || !reviewSummary.editable_pages_by_file) {
    return null;
  }
  const entries = Object.entries(reviewSummary.editable_pages_by_file);
  if (!entries.length) return [];

  // 1. 优先精确匹配 relative_path，其次 name，其次 basename
  const rel = normalizeFilePath(file.relative_path);
  const name = normalizeFilePath(file.name);
  if (rel) {
    const exactRel = entries.find(([key]) => normalizeFilePath(key) === rel);
    if (exactRel) return exactRel[1];
  }
  if (name) {
    const exactName = entries.find(([key]) => normalizeFilePath(key) === name);
    if (exactName) return exactName[1];
  }
  const byBase = entries.find(([key]) => editableMapKeyMatchesFile(key, file));
  if (byBase) return byBase[1];

  // 2. 排除已经被同任务其他文件精确认领的 key，避免串文件误判
  const peers = allFiles && allFiles.length ? allFiles : [file];
  const remainingEntries = entries.filter(
    ([key]) => !peers.some((peer) => peer !== file && editableMapKeyMatchesFile(key, peer)),
  );
  if (!remainingEntries.length) return [];

  // 3. 单文件任务直接取唯一条目
  if (remainingEntries.length === 1 && peers.length <= 1) {
    return remainingEntries[0][1];
  }

  // 4. 多文件任务（后端使用 sha1 file_key 时）：按带可编辑路由页的文件顺序校验一一对应
  const unmatchedCandidateFiles = peers.filter(
    (peer) =>
      !entries.some(([key]) => editableMapKeyMatchesFile(key, peer)) &&
      fileHasEditableRoutePage(peer),
  );
  if (unmatchedCandidateFiles.length === remainingEntries.length) {
    const consistent = unmatchedCandidateFiles.every((candidate, idx) => {
      const candidatePages = new Set(candidate.pages.map((p) => p.page_number));
      return (
        candidatePages.size === 0 ||
        remainingEntries[idx][1].every((pageNum) => candidatePages.has(pageNum))
      );
    });
    if (consistent) {
      const myIndex = unmatchedCandidateFiles.indexOf(file);
      return myIndex >= 0 ? remainingEntries[myIndex][1] : [];
    }
  }

  if (unmatchedCandidateFiles.length === 1) {
    return unmatchedCandidateFiles[0] === file ? remainingEntries[0][1] : [];
  }

  // 5. 兜底：合并剩余未归属条目的可编辑页码集合
  const merged = new Set<number>();
  for (const [, pages] of remainingEntries) {
    for (const pageNum of pages) merged.add(pageNum);
  }
  return [...merged];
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
  "reflow_review",
]);

/** 判断任务详情复核表中的一条 PDF 问题行属于可编辑文字页、图像翻译页还是其他不可编辑项。 */
export function classifyPdfReviewIssueRow(signals: PdfReviewRowSignals): PdfReviewRowKind {
  const status = signals.rawStatus.trim();
  const route = (signals.route ?? "").trim();
  const issueKind = (signals.issueKind ?? "").trim();
  const loc = signals.location.trim();

  // 明确的可编辑文字页问题（原位替换、截图原位、段落重排 BabelDOC）
  if (
    route === "inplace" ||
    route === "screenshot" ||
    route === "babeldoc" ||
    EDITABLE_ISSUE_KINDS.has(issueKind)
  ) {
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

  // 支持段落重排复核编辑时，页级的「段落重排 / 重新排版」行（排除整份文件、失败与经 Word 路由）直接可点击编辑
  const supportsBabeldoc = Boolean(signals.pdfScope?.supported_routes?.includes("babeldoc"));
  if (
    supportsBabeldoc &&
    loc !== "整份文件" && // i18n-ignore 后端原文位置标签
    /段落重排|重新排版/.test(status) && // i18n-ignore 后端原文状态
    !/原位替换[没未]成功|重新排版[没未]成功|[没未]通过检查|经\s*Word/i.test(status) // i18n-ignore 后端原文状态
  ) {
    return "editable";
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
