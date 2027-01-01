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
  type PdfPagesSnapshot,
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
import { type ReviewDraft, ReviewDrafts } from "../review-edit/drafts";
import {
  formatPdfScopeNotice,
  formatProtectedTokensHint,
  formatCadRewriteToast,
  formatRewriteSuccessToast,
  isRowWritable,
  notifyReviewRewriteComplete,
  parsePageNumberFromLocation,
  shortPageTag,
  unwritableRowReason,
} from "../review-edit/pdf-helpers";

/** 列表只放需复核的（maple 12-05：全部译文会很多，整体往下翻不现实还会卡）。
 *  待复核 = 还没处理的；已处理 = 改过、保留原文、点了「没问题」的；混合 PDF 额外提供「图像页」同台筛选。 */
type Filter = "todo" | "done" | "images";

/** 列表一次最多画这么多条，其余点「显示更多」：上千段的文档一次铺开会卡。 */
const PAGE_ITEMS = 300;
/** 搜索全部译文时最多列这么多条：要找的那句往往输几个字就出来了，列太多反而翻不到。 */
const SEARCH_LIMIT = 50;
const POLL_MS = 1000;
const COMPACT_HEIGHT_PX = 720;

export interface ReviewEditTarget {
  /** 复核表那一行的文件名（多文件任务）；空字符串表示不限。 */
  file: string;
  /** 复核表那一行用来找对应译文的线索：原文开头、摘录、内部位置。 */
  copyText: string;
  excerpt: string;
  location: string;
  /** PDF 页码（1-based）；页级汇总行或工作区「改文字」入口传入。 */
  page?: number;
  /** 混合 PDF 图像翻译页直达标记（C-06）。 */
  imagePage?: boolean;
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
  /** 打开弹窗前的触发元素（BUG-08：关闭后还原焦点）。 */
  opener?: HTMLElement | null;
  /** 混合 PDF 中一键跳转至 PDF 工作区查看/重绘图像页（C-06）。 */
  onOpenPdfWorkspace?: () => void;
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

interface PdfImageEntry {
  id: string;
  file: ReviewEditFile;
  pageNumber: number;
}

export interface TermDiff {
  oldFrag: string;
  newFrag: string;
  prefix: string;
  suffix: string;
}

export interface TaskTermMatch {
  file: string;
  key: string;
  id: string;
  source: string;
  before: string;
  after: string;
}

interface BackendTermHint {
  old_frag: string;
  new_frag: string;
  source_frag?: string;
  lang_pair?: string;
  scope?: string;
  other_count?: number;
  other_matches?: Array<{ file: string; key: string; after: string }>;
}

interface TermHintState {
  oldFrag: string;
  newFrag: string;
  sourceFrag: string;
  langPair: string;
  scope: string;
  otherMatches: TaskTermMatch[];
  originItemId: string;
  remembered: boolean;
  replacedCount: number;
  inlineSourceOpen: boolean;
  inlineSourceDraft: string;
}

const CJK_RE = /[\u3400-\u4dbf\u4e00-\u9fff]/;
const WORD_CHAR_RE = /[A-Za-z0-9À-ÖØ-öø-ÿ_-]/;
const PUNCT_ONLY_RE = /^[\p{P}\p{S}\d\s_]+$/u;
const CLAUSE_PUNCT_RE = /[。！？.!?\n；;，,]/;
const CJK_PARTICLES = new Set("的了和与在及或对将把被由从向于为以而并但且若如则之其所着过得地吗呢吧啊"); // i18n-ignore 中文常见单字助词表
const LATIN_STOPWORDS = new Set([
  "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
  "have", "has", "had", "not", "but", "into", "onto", "over", "under", "shall",
  "must", "will", "should", "can", "may", "les", "des", "une", "pour", "par",
  "dans", "sur", "avec", "est", "sont", "aux", "qui", "que", "du", "au", "de",
  "la", "le", "un", "et", "ou", "en", "ce", "cette", "ces", "son", "ses",
  "leur", "leurs", "être", "avoir", "plus", "moins", "sans", "sous", "entre",
]);

function hasSharedInternalSpan(oldFrag: string, newFrag: string): boolean {
  if (CJK_RE.test(oldFrag) && CJK_RE.test(newFrag)) {
    if (oldFrag.length >= 4 && newFrag.length >= 4) {
      for (let i = 1; i < oldFrag.length - 2; i += 1) {
        const chunk = oldFrag.slice(i, i + 2);
        const idx = newFrag.indexOf(chunk, 1);
        if (idx >= 1 && idx + 2 <= newFrag.length - 1) return true;
      }
    }
    return false;
  }
  const oldWords = (oldFrag.match(/[A-Za-z0-9À-ÖØ-öø-ÿ_-]+/g) ?? []).map((w) => w.toLowerCase());
  const newWords = (newFrag.match(/[A-Za-z0-9À-ÖØ-öø-ÿ_-]+/g) ?? []).map((w) => w.toLowerCase());
  if (oldWords.length >= 3 && newWords.length >= 3) {
    const midNew = new Set(newWords.slice(1, -1));
    if (oldWords.slice(1, -1).some((w) => w.length >= 3 && midNew.has(w))) return true;
  }
  return false;
}

/** 确定性识别「长句中仅替换 1 处连续短词/术语」（B-01，排除整句重译与单字助词误判）。 */
export function extractSingleTermEdit(before: string, after: string): TermDiff | null {
  const b = (before ?? "").trim();
  const a = (after ?? "").trim();
  if (!b || !a || b === a) return null;

  const minLen = Math.min(b.length, a.length);
  let prefixLen = 0;
  while (prefixLen < minLen && b[prefixLen] === a[prefixLen]) prefixLen += 1;

  let suffixLen = 0;
  const maxSuffix = minLen - prefixLen;
  while (suffixLen < maxSuffix && b[b.length - 1 - suffixLen] === a[a.length - 1 - suffixLen]) suffixLen += 1;

  while (
    prefixLen > 0 &&
    WORD_CHAR_RE.test(b[prefixLen - 1]) &&
    ((prefixLen < b.length - suffixLen && WORD_CHAR_RE.test(b[prefixLen])) ||
      (prefixLen < a.length - suffixLen && WORD_CHAR_RE.test(a[prefixLen])))
  ) {
    prefixLen -= 1;
  }
  while (
    suffixLen > 0 &&
    WORD_CHAR_RE.test(b[b.length - suffixLen]) &&
    ((b.length - suffixLen > prefixLen && WORD_CHAR_RE.test(b[b.length - suffixLen - 1])) ||
      (a.length - suffixLen > prefixLen && WORD_CHAR_RE.test(a[a.length - suffixLen - 1])))
  ) {
    suffixLen -= 1;
  }

  const prefix = b.slice(0, prefixLen);
  const suffix = suffixLen ? b.slice(b.length - suffixLen) : "";
  const oldFrag = b.slice(prefixLen, b.length - suffixLen).trim();
  const newFrag = a.slice(prefixLen, a.length - suffixLen).trim();

  if (!oldFrag || !newFrag || oldFrag.toLowerCase() === newFrag.toLowerCase()) return null;
  if (PUNCT_ONLY_RE.test(oldFrag) || PUNCT_ONLY_RE.test(newFrag)) return null;
  if (CLAUSE_PUNCT_RE.test(oldFrag) || CLAUSE_PUNCT_RE.test(newFrag)) return null;
  if (oldFrag.length > 32 || newFrag.length > 32) return null;

  const oldCjk = CJK_RE.test(oldFrag);
  const newCjk = CJK_RE.test(newFrag);
  if (oldCjk || newCjk) {
    if (oldFrag.length < 2 || newFrag.length < 2) return null;
    if ([...oldFrag].every((ch) => CJK_PARTICLES.has(ch))) return null;
  } else {
    if (oldFrag.length < 3 || newFrag.length < 3) return null;
    if (LATIN_STOPWORDS.has(oldFrag.toLowerCase()) || LATIN_STOPWORDS.has(newFrag.toLowerCase())) return null;
    if (oldFrag.split(/\s+/).length > 4 || newFrag.split(/\s+/).length > 4) return null;
  }

  const unchangedLen = prefix.trim().length + suffix.trim().length;
  if (unchangedLen < (oldCjk || newCjk ? 4 : 6)) return null;
  if (oldFrag.length / Math.max(1, b.length) > 0.6 || newFrag.length / Math.max(1, a.length) > 0.65) return null;
  if (hasSharedInternalSpan(oldFrag, newFrag)) return null;

  return { oldFrag, newFrag, prefix, suffix };
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function matchCase(matched: string, replacement: string): string {
  if (!matched || !replacement || CJK_RE.test(replacement)) return replacement;
  if (matched === matched.toUpperCase() && matched !== matched.toLowerCase() && matched.length > 1) {
    return replacement.toUpperCase();
  }
  if (matched[0] === matched[0].toUpperCase() && matched[0] !== matched[0].toLowerCase() && replacement[0] === replacement[0].toLowerCase()) {
    return replacement[0].toUpperCase() + replacement.slice(1);
  }
  return replacement;
}

/** 0 模型确定性短词替换（支持中文精确子串与拉丁词边界大小写保持）。 */
export function replaceFragmentInText(text: string, oldFrag: string, newFrag: string): { text: string; count: number } {
  const raw = text ?? "";
  const old = oldFrag.trim();
  const next = newFrag.trim();
  if (!raw || !old || !next || old === next) return { text: raw, count: 0 };
  if (CJK_RE.test(old)) {
    const parts = raw.split(old);
    const count = parts.length - 1;
    return count > 0 ? { text: parts.join(next), count } : { text: raw, count: 0 };
  }
  const re = new RegExp(`(?<![A-Za-z0-9À-ÖØ-öø-ÿ_-])${escapeRegExp(old)}(?![A-Za-z0-9À-ÖØ-öø-ÿ_-])`, "gi");
  let count = 0;
  const replaced = raw.replace(re, (matched) => {
    count += 1;
    return matchCase(matched, next);
  });
  return { text: replaced, count };
}

function protectedTokensIntact(before: string, after: string, tokens: readonly string[] | undefined): boolean {
  if (!tokens?.length) return true;
  for (const rawTok of tokens) {
    const tok = rawTok.trim();
    if (!tok) continue;
    if (before.split(tok).length !== after.split(tok).length) return false;
  }
  return true;
}

/** 找出本任务其余可编辑条目中包含 oldFrag 的项（0 模型批量替换候选）。 */
export function findOtherTaskTermMatches(
  items: ReadonlyArray<Item>,
  oldFrag: string,
  newFrag: string,
  excludeId: string,
): TaskTermMatch[] {
  const matches: TaskTermMatch[] = [];
  for (const item of items) {
    if (item.id === excludeId) continue;
    if (!isRowWritable(item.row) || item.row.kept || asking(item.row)) continue;
    const current = item.row.current ?? "";
    if (!current) continue;
    const { text: after, count } = replaceFragmentInText(current, oldFrag, newFrag);
    if (count <= 0 || after === current) continue;
    if (!protectedTokensIntact(current, after, item.row.protected_tokens)) continue;
    matches.push({
      file: item.file.key,
      key: item.row.key,
      id: item.id,
      source: item.row.source,
      before: current,
      after,
    });
  }
  return matches;
}

/** 客户端兜底推导语言对（后端 save 未返回 term_hint.lang_pair 时使用）。 */
export function inferLangPairForTerm(source: string, targetLang: string): string {
  const target = (targetLang ?? "").trim();
  if (!target) return "";
  const src = CJK_RE.test(source)
    ? "zh"
    : /[éèêëàâçîïôùûüœæ]/i.test(source)
      ? "fr"
      : /[A-Za-z]/.test(source)
        ? "en"
        : "";
  if (!src || src.toLowerCase() === target.split("-")[0].toLowerCase()) return "";
  return `${src}-${target}`;
}

/** 判断关窗前是否应弹出「未写回防丢提醒」（B-02）。 */
export function shouldPromptUnsavedRewrite(pendingCount: number, rewritable: boolean, rewriteActive: boolean): boolean {
  return pendingCount > 0 && rewritable && !rewriteActive;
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

/** WKWebView（macOS）还不认 CSS field-sizing，输入框高度按内容手动撑开（含边框补偿，防末行裁切 BUG-07）。 */
export function autosize(input: HTMLTextAreaElement): void {
  input.style.height = "auto";
  const borderY = Math.max(4, Math.ceil((input.offsetHeight || 0) - (input.clientHeight || 0)));
  const minHeight = typeof window !== "undefined" && window.innerHeight <= COMPACT_HEIGHT_PX ? 54 : 64;
  input.style.height = `${Math.max(minHeight, (input.scrollHeight || 0) + borderY + 2)}px`;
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

/** 现在存着的译文。 */
function savedText(row: ReviewEditRow): string {
  return row.kept ? row.source : row.current;
}

/** 「改成」框里没动过时显示的字。 */
function shownText(row: ReviewEditRow): string {
  return row.ask?.state === "ready" ? row.ask.translation ?? "" : savedText(row);
}

function draftFor(row: ReviewEditRow, value: string): ReviewDraft {
  return { shown: shownText(row), saved: savedText(row), value, stored: value.trim() === savedText(row).trim() };
}

/** 译文没在别处变过，草稿才能放回，免得盖掉新译文。存着的就是草稿这份，是自己存上的，不算变过。 */
function draftFits(draft: ReviewDraft, row: ReviewEditRow): boolean {
  const saved = savedText(row).trim();
  return draft.shown === shownText(row) && (saved === draft.saved.trim() || saved === draft.value.trim());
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
  // BUG-08：先记住真正触发弹窗的元素（排除已有复核窗内部），关闭后安全还原焦点。
  const rawActive = typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null;
  const opener: HTMLElement | null =
    options.opener ??
    (rawActive && typeof rawActive.closest === "function" && !rawActive.closest(".rve-backdrop") ? rawActive : null);

  activeReviewEditor?.close();
  const { taskId } = options;
  let page: ReviewEditPage | null = null;
  let items: Item[] = [];
  let pdfImageEntries: PdfImageEntry[] = [];
  let pdfPagesSnapshot: PdfPagesSnapshot | null = null;
  let selected: string | null = null;
  let selectedImageId: string | null = null;
  let filter: Filter = "todo";
  let query = "";
  let limit = PAGE_ITEMS;
  let busy = false;
  let awaitingRewrite = false;
  let pollTimer: number | null = null;
  let closed = false;
  let mutated = false;
  let targetPending = options.target ?? null;
  // 选着的这条在「改成」里打了、还没存上的字；drafts 按条目记着同一份，重画时从那里放回来。
  let dirtyValue: string | null = null;
  const drafts = new ReviewDrafts(taskId);
  // 正在存（一直算到列表刷新完）：这时「改成」框锁住，不换条、不再确认；没存上时字还在原行。
  let saving = false;
  let savingCount = 0;
  // 上一次点「没问题」是不是存了字，只为挡双击的第二下。
  let savedTyped = false;
  let firstLoad = true;
  let editInput: { item: string; box: HTMLTextAreaElement } | null = null;
  let activeTermHint: TermHintState | null = null;
  let liveHintTimer: number | null = null;
  let inputResizeObserver: ResizeObserver | null = null;
  const expandedBeforeIds = new Set<string>();
  const objectUrls: string[] = [];
  const rerunningPages = new Set<string>();
  // 「按要求重译」：每条输入栏里没发出去的字、卡片的勾选、上次看到的状态（回来了弹「第 N 条重译好了」）。
  const askDrafts = new Map<string, string>();
  const askPicks = new Map<string, Map<string, PickState>>();
  let askStates = new Map<string, string>();
  let askTimer: number | null = null;
  let askSending = false;

  const root = el("div", { className: "rve" });
  root.setAttribute("aria-label", t("复核译文"));

  // ── 顶栏（BUG-07：关闭按钮 × 独立锚定右上角，不随工具栏折行掉到第二行左侧）──
  const head = el("div", { className: "rve-head" });
  const headMain = el("div", { className: "rve-head-main" });
  const back = createButton({
    icon: "close",
    size: "mini",
    variant: "ghost",
    title: t("关闭（Esc）"),
    onClick: () => requestClose(),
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
  tools.append(exportBtn, importBtn, undoAllBtn, rewriteBtn);
  headMain.append(titleWrap, counts, tools);
  head.append(headMain, back);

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
  for (const key of ["todo", "done", "images"] as Filter[]) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "f";
    if (key === "images") button.hidden = true;
    button.addEventListener("click", () => void showFilter(key));
    filterButtons.set(key, button);
    filters.append(button);
  }
  async function showFilter(key: Filter): Promise<void> {
    // 「图像页」会离开这一条：先把打的字存上，没存上就不走。
    if (key === "images" && !(await flushDirty())) return;
    filter = key;
    limit = PAGE_ITEMS;
    if (key === "images") {
      if (!selectedImageId || !pdfImageEntries.some((entry) => entry.id === selectedImageId)) {
        selectedImageId = pdfImageEntries[0]?.id ?? null;
      }
    } else {
      selectedImageId = null;
      if (!selected || !items.some((item) => item.id === selected)) {
        selected = visibleItems()[0]?.id ?? null;
      }
    }
    renderList();
    renderEdit();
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
    if (event.target === backdrop) requestClose();
  });
  root.setAttribute("role", "dialog");
  root.setAttribute("aria-modal", "true");
  backdrop.append(root);
  document.body.append(backdrop);
  document.addEventListener("keydown", onKey, true);

  function revokeImageUrls(): void {
    while (objectUrls.length) {
      const url = objectUrls.pop();
      if (url && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
        URL.revokeObjectURL(url);
      }
    }
  }

  function disconnectInputObserver(): void {
    if (inputResizeObserver) {
      inputResizeObserver.disconnect();
      inputResizeObserver = null;
    }
  }

  // ── 数据 ───────────────────────────────────────────

  function buildItems(): void {
    items = [];
    pdfImageEntries = [];
    for (const file of page?.files ?? []) {
      for (const row of file.rows) items.push({ file, row, id: itemId(file, row) });
      if (page?.kind === "pdf") {
        for (const pageNum of file.image_page_numbers ?? []) {
          if (typeof pageNum === "number" && Number.isFinite(pageNum) && pageNum > 0) {
            pdfImageEntries.push({ id: `img\u0000${file.key}\u0000${pageNum}`, file, pageNumber: Math.floor(pageNum) });
          }
        }
      }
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

  /** 返回 false：没读到，手里还是上次的列表。 */
  async function load(opts: { quiet?: boolean; asks?: boolean } = {}): Promise<boolean> {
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
      return false;
    }
    if (closed) return true;
    buildItems();
    const targeted = targetPending !== null;
    if (targetPending) {
      if (targetPending.imagePage && pdfImageEntries.length) {
        const imgHit =
          pdfImageEntries.find(
            (entry) =>
              (targetPending?.page ? entry.pageNumber === targetPending.page : true) &&
              fileMatchesTarget(entry.file, targetPending?.file ?? ""),
          ) ?? pdfImageEntries[0];
        if (imgHit) {
          filter = "images";
          selectedImageId = imgHit.id;
        }
      } else {
        const hit = findTargetItem(items, targetPending);
        if (hit) {
          selected = hit.id;
          selectedImageId = null;
          if (handled(hit.row)) filter = "done";
          else if (listed(hit.row)) filter = "todo";
        }
      }
      targetPending = null;
    } else if (firstLoad && !items.some((item) => inFilter(item, "todo"))) {
      filter = "done";
    }
    if (firstLoad) restoreDrafts(targeted);
    firstLoad = false;
    if (filter !== "images" && (!selected || !items.some((item) => item.id === selected))) {
      selected = visibleItems()[0]?.id ?? null;
    }
    if (!opts.quiet || !opts.asks) renderAll();
    watchRewrite();
    watchAsks(Boolean(opts.asks));
    return true;
  }

  /** 上次没存上就关了软件的字：译文没再变过的放回框里；没指定看哪条时直接停在那条上。 */
  function restoreDrafts(targeted: boolean): void {
    for (const item of items) {
      const draft = drafts.get(item.id);
      if (!draft) continue;
      const shown = shownText(item.row);
      if (!isRowWritable(item.row) || draft.value === shown || !draftFits(draft, item.row)) drafts.delete(item.id);
    }
    const left = targeted ? undefined : items.find((item) => drafts.get(item.id));
    if (!left) return;
    selected = left.id;
    filter = handled(left.row) ? "done" : "todo";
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
      else showToast({ message: formatCadRewriteToast(state.results) });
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
    const hasRows = (totals?.rows ?? 0) > 0;
    undoAllBtn.disabled = busy || rewriting || !pending;
    rewriteBtn.disabled = busy || rewriting || !pending || !page?.rewritable || waitingAsks > 0;
    rewriteBtn.title = page && !page.rewritable
      ? tx(page.reason)
      : waitingAsks
        ? t("还有 {0} 条在重译，等它回来再更新译文。", waitingAsks)
        : readyAsks
          ? t("有 {0} 条重译好了还没确定，更新时不写进文件。", readyAsks)
          : "";
    exportBtn.disabled = !page || !hasRows;
    importBtn.disabled = busy || rewriting || !page || !hasRows;
    const scopeMessage = page?.kind === "pdf" ? formatPdfScopeNotice(page.pdf_scope) : "";
    scopeNotice.hidden = !scopeMessage;
    scopeNotice.replaceChildren();
    if (scopeMessage) {
      scopeNotice.append(icon("pdf", { size: "sm" }), el("span", { text: scopeMessage }));
      if (options.onOpenPdfWorkspace && (page?.pdf_scope?.image_pages ?? 0) > 0) {
        scopeNotice.append(
          createButton({
            label: t("前往 PDF 工作区"),
            size: "mini",
            variant: "ghost",
            onClick: () => {
              options.onOpenPdfWorkspace?.();
              requestClose();
            },
          }),
        );
      }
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
    const hasImageTab = page?.kind === "pdf" && pdfImageEntries.length > 0;
    for (const [key, button] of filterButtons) {
      if (key === "images") {
        button.hidden = !hasImageTab;
        if (!hasImageTab) continue;
        const on = !query && filter === "images";
        button.classList.toggle("on", on);
        button.setAttribute("aria-pressed", String(on));
        button.textContent = `${t("图像页")} ${fmtNum(pdfImageEntries.length)}`; // i18n-ignore 名称已 t()，后面只是数字
        continue;
      }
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
    if (!query && filter === "images" && hasImageTab) {
      const multiFile = (page.files.length ?? 0) > 1;
      for (const entry of pdfImageEntries) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "rve-item";
        button.setAttribute("role", "option");
        const on = entry.id === selectedImageId;
        button.classList.toggle("on", on);
        button.setAttribute("aria-selected", String(on));
        button.append(el("span", { className: "rve-page-tag", text: `P${entry.pageNumber}` }));
        button.append(createChip({ label: t("图像页"), tone: "warn" }));
        const textEl = el("span", { className: "rve-item-text" });
        textEl.append(el("span", { className: `rve-src ${FIT_CLIP}`, text: t("第 {0} 页 · 扫描图像页", entry.pageNumber) }));
        if (multiFile && entry.file.name) {
          textEl.append(el("span", { className: `rve-file ${FIT_CLIP}`, text: entry.file.name }));
        }
        button.append(textEl);
        button.addEventListener("click", () => {
          void flushDirty().then((saved) => {
            if (!saved) return;
            selectedImageId = entry.id;
            renderList();
            renderEdit();
          });
        });
        listEl.append(button);
      }
      listEl.querySelector<HTMLElement>(".rve-item.on")?.scrollIntoView({ block: "nearest" });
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

  function resolvePdfRelPath(entry: PdfImageEntry, snapshot: PdfPagesSnapshot | null): string {
    if (snapshot?.files?.length) {
      const name = (entry.file.name ?? "").trim();
      const matched = snapshot.files.find(
        (f) => f.name === name || f.relative_path === name || (name && f.relative_path.endsWith(`/${name}`)),
      );
      if (matched) return matched.relative_path || matched.name;
      if (snapshot.files.length === 1) return snapshot.files[0].relative_path || snapshot.files[0].name;
    }
    return entry.file.name ?? entry.file.key;
  }

  function renderPdfImageEdit(entry: PdfImageEntry): void {
    const pos = el("div", { className: "rve-pos" });
    pos.append(
      el("b", { text: t("第 {0} 页", entry.pageNumber) }),
      el("span", { className: "rve-pdf-mode-tag image", text: t("扫描图像页 · 按页重绘") }),
    );
    if (entry.file.name) pos.append(el("span", { className: "muted", text: entry.file.name }));
    editPane.append(pos);

    const pane = el("div", { className: "rve-img-pane" });
    pane.append(
      el("div", {
        className: "rve-memory",
        text: t("该页由图像翻译生成，不支持局部改字写回。可在下方核对页面效果，直接重新生成此页或前往 PDF 工作区逐页处理。"),
      }),
    );

    const grid = el("div", { className: "rve-img-grid" });
    const srcCard = el("div", { className: "rve-img-card" });
    srcCard.append(el("div", { className: "rve-label", text: t("原页预览") }));
    const srcPlaceholder = el("div", { className: "rve-hint", text: t("正在读取页图……") });
    srcCard.append(srcPlaceholder);

    const dstCard = el("div", { className: "rve-img-card" });
    dstCard.append(el("div", { className: "rve-label", text: t("译文页预览") }));
    const dstPlaceholder = el("div", { className: "rve-hint", text: t("正在读取页图……") });
    dstCard.append(dstPlaceholder);

    grid.append(srcCard, dstCard);
    pane.append(grid);
    editPane.append(pane);

    const actions = el("div", { className: "rve-actions" });
    const rerunKey = entry.id;
    const isRerunning = rerunningPages.has(rerunKey);
    const rerunBtn = createButton({
      label: isRerunning ? t("正在重新生成…") : t("重新生成此页"),
      icon: "restart",
      size: "mini",
      variant: "primary",
      disabled: isRerunning,
      onClick: () => {
        void (async () => {
          rerunningPages.add(rerunKey);
          renderEdit();
          try {
            const client = await options.client();
            if (!pdfPagesSnapshot) {
              pdfPagesSnapshot = await client.getPdfPages(taskId).catch(() => null);
            }
            const relPath = resolvePdfRelPath(entry, pdfPagesSnapshot);
            await client.rerunPdfPage(taskId, relPath, entry.pageNumber);
            showToast({ message: t("已重新生成第 {0} 页并更新输出文件。", entry.pageNumber) });
            options.onChange();
          } catch (error) {
            showToast({ message: errorText(error, t("重新生成失败，请前往 PDF 工作区查看。")), error: true });
          } finally {
            rerunningPages.delete(rerunKey);
            if (!closed && selectedImageId === entry.id) renderEdit();
          }
        })();
      },
    });
    actions.append(rerunBtn);
    if (options.onOpenPdfWorkspace) {
      actions.append(
        createButton({
          label: t("前往 PDF 工作区"),
          size: "mini",
          onClick: () => {
            options.onOpenPdfWorkspace?.();
            requestClose();
          },
        }),
      );
    }
    editPane.append(actions);

    void (async () => {
      try {
        const client = await options.client();
        if (!pdfPagesSnapshot) {
          pdfPagesSnapshot = await client.getPdfPages(taskId).catch(() => null);
        }
        if (closed || selectedImageId !== entry.id) return;
        const relPath = resolvePdfRelPath(entry, pdfPagesSnapshot);
        const [srcBlob, dstBlob] = await Promise.all([
          client.getPdfPageImage(taskId, relPath, entry.pageNumber, "source").catch(() => null),
          client.getPdfPageImage(taskId, relPath, entry.pageNumber, "translated").catch(() => null),
        ]);
        if (closed || selectedImageId !== entry.id) return;
        const mountImg = (placeholder: HTMLElement, blob: Blob | null, alt: string) => {
          if (!blob || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
            placeholder.textContent = t("暂无页图预览，可前往 PDF 工作区查看。");
            return;
          }
          const url = URL.createObjectURL(blob);
          objectUrls.push(url);
          const img = document.createElement("img");
          img.src = url;
          img.alt = alt;
          placeholder.replaceWith(img);
        };
        mountImg(srcPlaceholder, srcBlob, t("原页预览"));
        mountImg(dstPlaceholder, dstBlob, t("译文页预览"));
      } catch {
        if (!closed && selectedImageId === entry.id) {
          srcPlaceholder.textContent = t("暂无页图预览，可前往 PDF 工作区查看。");
          dstPlaceholder.textContent = t("暂无页图预览，可前往 PDF 工作区查看。");
        }
      }
    })();
  }

  function renderTermHintBar(): HTMLElement | null {
    const hint = activeTermHint;
    if (!hint) return null;
    const bar = el("div", { className: "rve-term-bar" });
    bar.dataset.termHintBar = "1";
    bar.append(icon("spark", { size: "sm" }));

    const msg = el("span", {
      className: `rve-term-msg ${FIT_CLIP}`,
      text: hint.sourceFrag
        ? t("短词改动「{0}」→「{1}」（{2}）", hint.oldFrag, hint.newFrag, hint.sourceFrag)
        : t("短词改动「{0}」→「{1}」", hint.oldFrag, hint.newFrag),
    });
    msg.title = msg.textContent ?? "";
    bar.append(msg);

    const acts = el("div", { className: "rve-term-acts" });

    if (hint.remembered) {
      acts.append(el("span", { className: "rve-term-done", text: t("已记入记忆库") }));
    } else if (hint.langPair) {
      if (hint.inlineSourceOpen) {
        const srcInput = document.createElement("input");
        srcInput.type = "text";
        srcInput.className = "rve-term-src-input";
        srcInput.placeholder = t("输入对应原文词…");
        srcInput.value = hint.inlineSourceDraft;
        srcInput.setAttribute("aria-label", t("对应原文词"));
        srcInput.addEventListener("input", () => {
          hint.inlineSourceDraft = srcInput.value;
        });
        const submitMemory = () => {
          const sourceText = srcInput.value.trim();
          if (!sourceText) {
            srcInput.focus();
            return;
          }
          void rememberTermHint(hint, sourceText);
        };
        srcInput.addEventListener("keydown", (event) => {
          if (event.key === "Enter" && !event.isComposing) {
            event.preventDefault();
            event.stopPropagation();
            submitMemory();
          } else if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            hint.inlineSourceOpen = false;
            renderEdit();
          }
        });
        acts.append(
          srcInput,
          createButton({ label: t("保存词条"), size: "mini", variant: "primary", onClick: () => submitMemory() }),
        );
        requestAnimationFrame(() => srcInput.focus());
      } else {
        acts.append(
          createButton({
            label: t("记入记忆库"),
            size: "mini",
            onClick: () => {
              if (hint.sourceFrag) {
                void rememberTermHint(hint, hint.sourceFrag);
              } else {
                hint.inlineSourceOpen = true;
                renderEdit();
              }
            },
          }),
        );
      }
    }

    if (hint.replacedCount > 0) {
      acts.append(el("span", { className: "rve-term-done", text: t("已替换本任务其余 {0} 处", fmtNum(hint.replacedCount)) }));
    } else if (hint.otherMatches.length > 0) {
      acts.append(
        createButton({
          label: t("替换本任务其余 {0} 处", fmtNum(hint.otherMatches.length)),
          size: "mini",
          variant: "primary",
          onClick: () => void applyTaskTermReplace(hint),
        }),
      );
    }

    const dismiss = createButton({
      icon: "close",
      size: "mini",
      variant: "ghost",
      title: t("收起提示"),
      onClick: () => {
        activeTermHint = null;
        renderEdit();
      },
    });
    dismiss.classList.add("rve-term-dismiss");
    dismiss.setAttribute("aria-label", t("收起提示"));
    acts.append(dismiss);

    bar.append(acts);
    return bar;
  }

  async function rememberTermHint(shown: TermHintState, sourceText: string): Promise<void> {
    if (!sourceText.trim() || !shown.langPair) return;
    try {
      if (!(await flushDirty())) return;
      // 打字时的提示不知道生效范围，存下这条修改后换成了带生效范围的那份：按那份记，不然会记成对所有文件生效。
      const latest = activeTermHint;
      const hint = latest && latest.originItemId === shown.originItemId && latest.newFrag === shown.newFrag ? latest : shown;
      const client = await options.client();
      const saved = await client.request<{ changed?: boolean; status?: string; message?: string }>("/api/tm/entries", {
        method: "POST",
        body: JSON.stringify({
          source_text: sourceText.trim(),
          target_text: hint.newFrag,
          lang_pair: hint.langPair,
          sync_reverse: false,
          note: "",
          usage: "always",
          scope: hint.scope || "",
        }),
      });
      if (saved?.status === "blocked_pinned") {
        showToast({ message: saved.message ? tx(saved.message) : t("该原文已有固定词条，新译文未写入。"), error: true });
        return;
      }
      hint.sourceFrag = sourceText.trim();
      hint.remembered = true;
      hint.inlineSourceOpen = false;
      showToast({ message: t("已记入记忆库：{0} → {1}", hint.sourceFrag, hint.newFrag) });
      renderEdit();
    } catch (error) {
      showToast({ message: errorText(error, t("记入记忆库失败，请重试。")), error: true });
    }
  }

  async function applyTaskTermReplace(hint: TermHintState): Promise<void> {
    if (busy || !hint.otherMatches.length) return;
    if (!(await flushDirty())) return;
    busy = true;
    setSaving(true);
    renderHead();
    let replaced = 0;
    try {
      const client = await options.client();
      // 提示出来以后这几条可能又改过：按现在的译文重新算，不用当时算好的。
      const shown = new Set(hint.otherMatches.map((match) => match.id));
      const matches = findOtherTaskTermMatches(items, hint.oldFrag, hint.newFrag, hint.originItemId);
      for (const match of matches.filter((entry) => shown.has(entry.id))) {
        try {
          await client.saveReviewEdit(taskId, match.file, match.key, { value: match.after });
          replaced += 1;
        } catch {
          // 单条被保护或不可写时跳过其余继续完成
        }
      }
    } finally {
      busy = false;
      if (!replaced) setSaving(false);
    }
    if (replaced > 0) {
      mutated = true;
      hint.replacedCount = replaced;
      hint.otherMatches = [];
      showToast({ message: t("已按 0 模型规则替换本任务其余 {0} 处，点「按修改更新译文」即可写回。", fmtNum(replaced)) });
      await load({ quiet: true });
      setSaving(false);
      renderAll();
      options.onChange();
    } else {
      showToast({ message: t("没有可替换的其余条目。"), error: true });
      renderHead();
    }
  }

  function updateLiveTermHint(item: Item, draftValue: string): void {
    const baseline = item.row.kept ? item.row.source : item.row.current;
    const diff = extractSingleTermEdit(baseline, draftValue);
    if (!diff) {
      if (activeTermHint && activeTermHint.originItemId === item.id && !activeTermHint.remembered && activeTermHint.replacedCount === 0) {
        activeTermHint = null;
        const existing = editPane.querySelector(".rve-term-bar");
        existing?.remove();
      }
      return;
    }
    const matches = findOtherTaskTermMatches(items, diff.oldFrag, diff.newFrag, item.id);
    const langPair = inferLangPairForTerm(item.row.source, page?.target_lang ?? "");
    const maxLen = page?.max_len ?? 25;
    const sourceFrag = item.row.source.toLowerCase().includes(diff.oldFrag.toLowerCase())
      ? diff.oldFrag
      : item.row.source.trim().length <= maxLen
        ? item.row.source.trim()
        : "";
    if (!matches.length && !langPair) return;
    activeTermHint = {
      oldFrag: diff.oldFrag,
      newFrag: diff.newFrag,
      sourceFrag,
      langPair,
      scope: "",
      otherMatches: matches,
      originItemId: item.id,
      remembered: false,
      replacedCount: 0,
      inlineSourceOpen: false,
      inlineSourceDraft: "",
    };
    const nextBar = renderTermHintBar();
    const existing = editPane.querySelector(".rve-term-bar");
    const actionsEl = editPane.querySelector(".rve-actions");
    if (existing) {
      if (nextBar) existing.replaceWith(nextBar);
      else existing.remove();
    } else if (nextBar && actionsEl) {
      editPane.insertBefore(nextBar, actionsEl);
    }
  }

  function renderEdit(): void {
    disconnectInputObserver();
    revokeImageUrls();
    // 重画时正在这个框里打字：画完把光标放回原处，接着能打。
    const typing = editInput && editInput.item === selected && document.activeElement === editInput.box ? editInput.box : null;
    const caret = typing ? ([typing.selectionStart, typing.selectionEnd] as const) : null;
    // 框里正打着的字一直留着；别的草稿要先看译文变没变。
    const live = dirtyValue !== null && editInput?.item === selected;
    editInput = null;
    editPane.replaceChildren();
    dirtyValue = null;
    if (selectedImageId) {
      const imgEntry = pdfImageEntries.find((entry) => entry.id === selectedImageId) ?? null;
      if (imgEntry) {
        renderPdfImageEdit(imgEntry);
        return;
      }
      selectedImageId = null;
    }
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
    if (page?.kind === "pdf") {
      pos.append(
        el("span", {
          className: writable ? "rve-pdf-mode-tag" : "rve-pdf-mode-tag readonly",
          text: writable ? t("文字页 · 0 模型改字") : t("文字页 · 只读"),
        }),
      );
    }
    if (where?.sub) {
      const subEl = el("span", { className: `muted ${FIT_CLIP}`, text: where.sub });
      subEl.title = where.sub;
      pos.append(subEl);
    }
    if (where && file.name && (page?.files.length ?? 0) > 1) pos.append(el("span", { className: "muted", text: file.name }));
    editPane.append(pos);

    const scroll = el("div", { className: "rve-scroll" });
    // BUG-07：视口高度 <= 720px 时默认折叠前文上下文，保证首屏直接看到编辑框与保存按钮。
    const compactViewport = typeof window !== "undefined" && window.innerHeight <= COMPACT_HEIGHT_PX;
    if (row.before.length) {
      const beforeText = row.before.join("  |  ");
      if (compactViewport && !expandedBeforeIds.has(item.id)) {
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "rve-ctx-toggle";
        toggle.append(
          el("span", { text: "▸ " + t("前文") }),
          el("span", { className: `rve-ctx-preview ${FIT_CLIP}`, text: beforeText }),
        );
        toggle.title = beforeText;
        toggle.addEventListener("click", () => {
          expandedBeforeIds.add(item.id);
          renderEdit();
        });
        scroll.append(toggle);
      } else {
        const beforeField = field(t("前文"), beforeText, "ctx");
        if (compactViewport) {
          const collapse = el("button", { className: "rva-link", text: t("收起") });
          collapse.type = "button";
          collapse.addEventListener("click", () => {
            expandedBeforeIds.delete(item.id);
            renderEdit();
          });
          const labelRow = el("div", { className: "rva-lrow" });
          beforeField.firstElementChild?.replaceWith(labelRow);
          labelRow.append(el("div", { className: "rve-label", text: t("前文") }), collapse);
        }
        scroll.append(beforeField);
      }
    }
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
    const draft = writable && !running ? drafts.get(item.id) : null;
    // 重译待确定时，手改的存上以后草稿还留着：它已经没有没存的字，译文在别处变了就不再算数。
    if (draft && ((live && !draft.stored) || draftFits(draft, row))) {
      dirtyValue = draft.value;
      if (!draft.stored) drafts.set(item.id, draftFor(row, draft.value));
    } else if (draft) {
      drafts.delete(item.id);
    }
    input.value = dirtyValue ?? shownText(row);
    editInput = { item: item.id, box: input };
    input.disabled = locked || running || !writable;
    input.readOnly = saving;
    input.setAttribute("aria-label", t("改成"));
    input.addEventListener("input", () => {
      if (!writable) return;
      dirtyValue = input.value;
      drafts.set(item.id, draftFor(row, input.value));
      autosize(input);
      if (liveHintTimer !== null) window.clearTimeout(liveHintTimer);
      liveHintTimer = window.setTimeout(() => {
        liveHintTimer = null;
        if (!closed && current()?.id === item.id) {
          updateLiveTermHint(item, input.value);
        }
      }, 260);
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

    const termBar = renderTermHintBar();
    if (termBar) editPane.append(termBar);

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
      });
      fine.addEventListener("click", (event) => void markFine(item, event.detail));
      actions.append(fine);
    }
    actions.append(undo, next);
    editPane.append(actions);
    // BUG-07：立即计算一次高度，并通过 ResizeObserver 监听宽度变化实时重算，杜绝末行裁切。
    autosize(input);
    if (typeof ResizeObserver !== "undefined") {
      inputResizeObserver = new ResizeObserver(() => {
        if (!closed && input.isConnected) autosize(input);
      });
      inputResizeObserver.observe(input);
    }
    if (caret && !input.disabled) {
      input.focus({ preventScroll: true });
      input.setSelectionRange(caret[0], caret[1]);
    }
    requestAnimationFrame(() => {
      if (closed || !input.isConnected) return;
      autosize(input);
      if (!locked && writable && document.activeElement !== search && !activeTermHint?.inlineSourceOpen) {
        input.focus({ preventScroll: true });
      }
    });
  }

  // ── 操作 ───────────────────────────────────────────

  async function select(id: string): Promise<void> {
    if (saving || (id === selected && !selectedImageId)) return;
    if (!(await flushDirty())) return;
    selectedImageId = null;
    selected = id;
    renderList();
    renderEdit();
  }

  function hasDirtyEdit(): boolean {
    const item = current();
    if (dirtyValue === null || !item || !isRowWritable(item.row) || drafts.get(item.id)?.stored) return false;
    const baseline = item.row.kept ? item.row.source : item.row.current;
    return dirtyValue.trim() !== baseline.trim();
  }

  /** 这条打的字已经存上、或不要了。 */
  function dropDraft(item: Item): void {
    drafts.delete(item.id);
    if (current()?.id === item.id) dirtyValue = null;
  }

  /** 从开始存到列表刷新完锁住「改成」框，这段时间没有新打的字。用只读不用禁用：焦点和光标留在原处。 */
  function setSaving(on: boolean): void {
    savingCount += on ? 1 : -1; // 两件事可能叠着：都完了才放开
    saving = savingCount > 0;
    if (editInput) editInput.box.readOnly = saving;
  }

  /** 离开这一条前，把输入框里没按「确定」的改动也存上。返回 false：还有字没存上，留在这条。 */
  async function flushDirty(): Promise<boolean> {
    const item = current();
    if (dirtyValue === null || !item) return true;
    const value = dirtyValue;
    // 重译结果还没确定时，框里默认是重译的字：手改的存上以后草稿也留着，切回来还是手改的。
    const ready = item.row.ask?.state === "ready";
    if (!hasDirtyEdit()) {
      if (!ready || value.trim() === shownText(item.row).trim()) dropDraft(item);
      return true;
    }
    return save(item, value.trim() ? { value } : { undo: true }, false, { quietRender: true, keepDraft: ready });
  }

  /** 「没问题」。「改成」里有还没存的字时，改走「确定，下一条」存下这些字，不记「没问题」。 */
  async function markFine(item: Item, clicks: number): Promise<void> {
    // 存字的那一下如果是双击，第二下会落在刚存完的这条或下一条上，不能算数。
    if (saving || (savedTyped && clicks > 1)) return;
    // 重译结果回来时框里填的是它，没动过就不算打过字。
    const typed = dirtyValue !== null && isRowWritable(item.row) && dirtyValue.trim() !== shownText(item.row).trim();
    savedTyped = typed;
    if (typed) await confirmAndNext();
    else await save(item, { confirm: true }, true);
  }

  async function save(
    item: Item,
    change: { value?: string; undo?: boolean; keepSource?: boolean; confirm?: boolean },
    advance: boolean,
    opts: { quietRender?: boolean; keepDraft?: boolean } = {},
  ): Promise<boolean> {
    if (busy || saving) return false;
    busy = true;
    setSaving(true);
    const beforeText = item.row.kept ? item.row.source : item.row.current;
    let response: Awaited<ReturnType<ApiClient["saveReviewEdit"]>> & { term_hint?: BackendTermHint };
    try {
      const client = await options.client();
      response = await client.saveReviewEdit(taskId, item.file.key, item.row.key, change);
    } catch (error) {
      showToast({ message: errorText(error, t("没有存上，请重试。")), error: true });
      busy = false;
      setSaving(false);
      renderHead();
      return false;
    }
    busy = false;
    mutated = true;
    if (!opts.keepDraft) dropDraft(item);
    // B-01：保存手改译文后识别单处短词替换，轻浮现 1 行非阻塞提示条。
    if (change.value && !change.undo && !change.keepSource && !change.confirm) {
      const backendHint = response.term_hint;
      if (backendHint && backendHint.old_frag && backendHint.new_frag) {
        const matches: TaskTermMatch[] = (backendHint.other_matches ?? []).map((m) => {
          const found = items.find((entry) => entry.file.key === m.file && entry.row.key === m.key);
          return {
            file: m.file,
            key: m.key,
            id: `${m.file}\u0000${m.key}`,
            source: found?.row.source ?? "",
            before: found?.row.current ?? "",
            after: m.after,
          };
        });
        activeTermHint = {
          oldFrag: backendHint.old_frag,
          newFrag: backendHint.new_frag,
          sourceFrag: backendHint.source_frag ?? "",
          langPair: backendHint.lang_pair || inferLangPairForTerm(item.row.source, page?.target_lang ?? ""),
          scope: backendHint.scope ?? "",
          otherMatches: matches,
          originItemId: item.id,
          remembered: false,
          replacedCount: 0,
          inlineSourceOpen: false,
          inlineSourceDraft: "",
        };
      } else {
        const diff = extractSingleTermEdit(beforeText, change.value);
        if (diff) {
          const matches = findOtherTaskTermMatches(items, diff.oldFrag, diff.newFrag, item.id);
          const langPair = inferLangPairForTerm(item.row.source, page?.target_lang ?? "");
          const maxLen = page?.max_len ?? 25;
          const sourceFrag = item.row.source.toLowerCase().includes(diff.oldFrag.toLowerCase())
            ? diff.oldFrag
            : item.row.source.trim().length <= maxLen
              ? item.row.source.trim()
              : "";
          if (matches.length || langPair) {
            activeTermHint = {
              oldFrag: diff.oldFrag,
              newFrag: diff.newFrag,
              sourceFrag,
              langPair,
              scope: "",
              otherMatches: matches,
              originItemId: item.id,
              remembered: false,
              replacedCount: 0,
              inlineSourceOpen: false,
              inlineSourceDraft: "",
            };
          }
        }
      }
    }
    if (advance) {
      // 处理完的这条会从「待复核」里拿掉：选它后面那条，后面没有了就选前面那条。
      const visible = visibleItems();
      const index = visible.findIndex((entry) => entry.id === item.id);
      const following = visible[index + 1] ?? visible[index - 1];
      if (following) selected = following.id;
    }
    const refreshed = await load({ quiet: true });
    const { current: stored } = response;
    // 存上了、列表没刷新成：手里的还是旧译文，先换成存好的。
    if (!refreshed && stored !== undefined) Object.assign(item.row, { current: stored, kept: response.kept ?? false });
    // 重译结果待确定时手改的（或清空）存上了：草稿留着，记成已存过。草稿没了是途中撤销全部或译文在别处变了，不再留。
    const draft = drafts.get(item.id);
    if (opts.keepDraft && draft) drafts.set(item.id, { ...draft, saved: stored ?? draft.saved, stored: true });
    setSaving(false);
    if (!opts.quietRender) renderAll();
    options.onChange();
    return true;
  }

  async function confirmAndNext(): Promise<void> {
    const item = current();
    if (!item || saving) return;
    if (asking(item.row)) {
      skipToNext();
      return;
    }
    if (item.row.ask?.state === "ready") {
      await acceptAsk(item);
      return;
    }
    const value = dirtyValue;
    const baseline = item.row.kept ? item.row.source : item.row.current;
    if (!isRowWritable(item.row) || value === null || value.trim() === baseline.trim()) {
      // 没改：这条确认无误，直接到下一条。
      dropDraft(item);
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
    const change = !value.trim()
      ? { undo: true }
      : value.trim() === item.row.source.trim()
        ? { keepSource: true }
        : { value };
    await save(item, change, true);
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
      const again = item.row.ask?.state === "ready";
      if (!again && !(await flushDirty())) {
        renderAll();
        return;
      }
      // 发出去以后这条就交给模型了：等回音时不再收字，免得打了又没处放。
      if (editInput?.item === item.id) editInput.box.disabled = true;
      const client = await options.client();
      await client.askReviewEdit(taskId, item.file.key, item.row.key, request, currentLocale());
      if (again) dropDraft(item);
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
    if (saving) return;
    setSaving(true);
    try {
      const client = await options.client();
      await client.settleReviewAsk(taskId, item.file.key, item.row.key, false);
      dropDraft(item);
    } catch (error) {
      showToast({ message: errorText(error, t("没有退回成，请重试。")), error: true });
    }
    askPicks.delete(item.id);
    await load({ quiet: true });
    setSaving(false);
    renderAll();
  }

  /** 「确定，下一条」：改成存为修改，按卡片勾的存词条和规则，存完提示带「撤销」。 */
  async function acceptAsk(item: Item): Promise<void> {
    const ask = item.row.ask;
    if (!ask || busy || saving) return;
    const value = (dirtyValue ?? ask.translation ?? "").trim();
    const picks = [...(askPicks.get(item.id) ?? new Map<string, PickState>()).entries()]
      .filter(([, state]) => state.checked)
      .map(([id, state]) => ({ id, scope: state.scope }));
    busy = true;
    setSaving(true);
    let saved = { memory: 0, rules: 0 };
    try {
      const client = await options.client();
      const change = !value ? { undo: true } : value === item.row.source.trim() ? { keepSource: true } : { value };
      await client.saveReviewEdit(taskId, item.file.key, item.row.key, change);
      saved = (await client.settleReviewAsk(taskId, item.file.key, item.row.key, true, picks)).saved;
    } catch (error) {
      showToast({ message: errorText(error, t("没有存上，请重试。")), error: true });
      busy = false;
      setSaving(false);
      renderHead();
      return;
    }
    busy = false;
    dropDraft(item);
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
    setSaving(false);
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
              drafts.clear();
              dirtyValue = null;
            } catch (error) {
              showToast({ message: errorText(error, t("撤销失败。")), error: true });
            }
            if (!(await load({ quiet: true }))) renderAll();
            options.onChange();
          },
        },
      ],
    });
  }

  async function startRewrite(): Promise<void> {
    if (!(await flushDirty())) return;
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
    if (!(await flushDirty())) return;
    await exportReviewWorkbook(options.client, taskId);
  }

  function importWorkbook(): void {
    pickWorkbook(async (file) => {
      if (!(await flushDirty())) return;
      busy = true;
      setSaving(true); // 导入可能改到这一条：刷新完再收字，免得盖掉
      renderHead();
      await importReviewWorkbookFile(options.client, taskId, file);
      busy = false;
      await load({ quiet: true });
      setSaving(false);
      options.onChange();
    });
  }

  function onKey(event: KeyboardEvent): void {
    // 输入法还在组字：Enter、Esc 是给输入法的（Safari 上屏那一下只有 keyCode 229）。
    if (closed || event.isComposing || event.keyCode === 229) return;
    // 叠在上面的弹窗（撤销全部确认 / 未写回关闭确认）自己处理按键。
    if (document.querySelector(`.overlay${NOT_LEAVING}`)) return;
    if (event.key === "Escape") {
      if (event.target === search && search.value) return;
      event.preventDefault();
      event.stopPropagation();
      requestClose();
      return;
    }
    if (event.key === "Enter" && isModKey(event)) {
      event.preventDefault();
      // 等模型时 Ctrl+Enter 只跳过（confirmAndNext 里判断），不会误确定。
      void confirmAndNext();
    }
  }

  function effectivePendingCount(): number {
    const savedPending = page?.totals.pending ?? 0;
    const item = current();
    const extraDirty = hasDirtyEdit() && !item?.row.pending ? 1 : 0;
    return savedPending + extraDirty;
  }

  /** 用户主动关窗（× / 点遮罩 / 按 Esc）：若有已保存但未写回译文文件的修改，先给清晰防丢确认（B-02）。 */
  function requestClose(): void {
    if (closed) return;
    const pendingCount = effectivePendingCount();
    if (!shouldPromptUnsavedRewrite(pendingCount, Boolean(page?.rewritable), Boolean(page?.rewrite?.active))) {
      doClose();
      return;
    }
    openModal({
      tone: "warn",
      icon: "warn",
      title: t("还有 {0} 处修改尚未写回译文文件", fmtNum(pendingCount)),
      body: [t("修改已暂存，但译文文件本身还未更新。关闭前要先把这些修改写回译文文件吗？")],
      actions: [
        { label: t("继续编辑"), dismiss: true },
        {
          label: t("放弃未写回改动"),
          variant: "danger",
          onClick: async () => {
            if ((page?.totals.pending ?? 0) > 0) {
              const client = await options.client();
              await client.undoAllReviewEdits(taskId);
              mutated = true;
              options.onChange();
            }
            // 撤销成了才丢掉打的字；没成时窗口还开着，字也还在。
            drafts.clear();
            dirtyValue = null;
            doClose({ skipFlush: true, restoreFocus: true });
          },
        },
        {
          label: t("写回并关闭"),
          variant: "primary",
          onClick: async () => {
            if (!(await flushDirty())) return;
            const client = await options.client();
            await client.rewriteReviewEdits(taskId);
            mutated = true;
            showToast({ message: t("已开始按修改更新译文文件，完成后会通知你。") });
            options.onChange();
            doClose({ skipFlush: true, restoreFocus: true });
          },
        },
      ],
    });
  }

  const handle: ReviewEditHandle = { close: () => doClose(), taskId };

  function doClose(opts: { skipFlush?: boolean; restoreFocus?: boolean } = {}): void {
    if (closed) return;
    if (activeReviewEditor === handle) activeReviewEditor = null;
    const hadFocus =
      Boolean(opts.restoreFocus) ||
      (typeof document !== "undefined" &&
        (backdrop.contains(document.activeElement) ||
          document.activeElement === document.body ||
          document.activeElement === null));
    const needFlush = !opts.skipFlush && hasDirtyEdit();
    if (needFlush) {
      void flushDirty().finally(() => options.onChange());
    } else if (mutated && !opts.skipFlush) {
      options.onChange();
    }
    closed = true;
    disconnectInputObserver();
    revokeImageUrls();
    if (pollTimer !== null) window.clearInterval(pollTimer);
    if (askTimer !== null) window.clearInterval(askTimer);
    if (liveHintTimer !== null) window.clearTimeout(liveHintTimer);
    document.removeEventListener("keydown", onKey, true);
    leaveAndRemove(backdrop, "modal", { inner: root });
    // BUG-08：关闭弹窗后将键盘焦点安全还原至原触发元素（含确认子弹窗关闭后的微任务兜底）。
    const restore = () => {
      if (opener && opener.isConnected) opener.focus?.({ preventScroll: true });
    };
    if (hadFocus) {
      restore();
      if (opts.restoreFocus) queueMicrotask(restore);
    }
    options.onClose();
  }

  activeReviewEditor = handle;
  renderAll();
  void load();
  return handle;
}
