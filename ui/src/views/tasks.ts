// 任务中心视图 —— 列表 + 任务详情，唯一全量任务视图（对应样张屏⑥）。
// 从 main.ts 移植：isTaskActive / taskStateMeta / taskSnapshotRows / taskResultReferences /
// upsertTask / watchTask / handleTaskEvent 等任务生命周期语义（按原样语义移植，非逐行照抄）。
//
// 架构要点：本模块在 app.ts 启动时被 import 一次（顶层代码立即执行），因此下面的
// “后台巡检”（ensureBackgroundLoop）在应用启动的第一时间就开始运行，与是否正挂载在
// 屏幕上无关——这样活动任务徽标（shell.setTaskBadge/setTaskPill）才能在用户停留在
// 其它视图时依然保持准确，满足“任务中心数据是徽标权威来源”的要求。凡是会触碰当前
// 视图 DOM 的渲染函数都额外用 `mounted` 门控，避免后台事件在别的视图挂载期间乱写 DOM。

import type { ViewId, ViewParams } from "../router";
import { hasView, navigate } from "../router";
import { setTopbar, setTaskBadge, setTaskPill } from "../shell";
import { setRunningTaskModels } from "../model-pill";
import { roleInUse, type RunningTaskModels } from "../running-models";
import {
  clearElement,
  patchKeyedChildren,
  closeMenu,
  createBanner,
  createChip,
  createBusyButton, createButton,
  createEmptyState,
  createHintBadge,
  createMenuButton,
  createProgressBar,
  flashCopied,
  reserveCopied,
  openMenu,
  openModal,
  showToast,
  type ChipTone,
  type MenuItem,
} from "../components";
import { icon, type IconName } from "../icons";
import { TASK_STATE_LABELS, stopConfirmBody } from "../task-state-labels";
import { ApiClient, ApiError, type LocalizedText, type ReviewEditSummary, type SseEvent, type TaskStatus } from "../api-client";
import { exportReviewWorkbook, importReviewWorkbook, openReviewEditor, type ReviewEditHandle, type ReviewEditTarget } from "./tasks-review-edit";
import {
  classifyPdfReviewIssueRow,
  formatCadRewriteToast,
  formatRewriteSuccessToast,
  notifyReviewRewriteComplete,
  onReviewRewriteComplete,
  parsePageNumberFromLocation,
} from "../review-edit/pdf-helpers";
import { forgetReviewDrafts } from "../review-edit/drafts";
import { isSummaryUnsupported, SummaryRetry } from "../review-edit/summary-retry";
import type { PdfReviewStart } from "./workspace-pdf-pages";
import { refreshTermsAdvancedMode, renderTermsSection, resetTermsEntryCache } from "./task-terms";
import { createTaskFeedbackButton } from "../task-feedback";
import { formatImageReviewHint } from "../task-panels";
import { renderFullReviewSection } from "./tasks-full-review";
import { renderUserRulesSection } from "./tasks-user-rules";
import { copyableSource, createCopySourceButton, positionLines, reviewFindHint, type PositionLines } from "./tasks-review-position";
import { invoke } from "@tauri-apps/api/core";
import { fileProgressLabel, fileProgressTone, reduceFileProgress, type FileProgress } from "../file-progress";
import { fmtNum, isChineseLocale, localeTag, t, tx, localized } from "../i18n";
import { extSurfaceIcon, extSurfaceLabel, isExtSurface, localizedText, surfaceDescriptor, surfaceDescriptors } from "../surface-descriptors";
import { entranceElapsed, motionAllowed } from "../motion";
import "./tasks.css";
import { morphChildren, syncAttributes } from "../morph";
import { FIT_CLIP, fitPlaceholder } from "../text-fit";

// ---------------------------------------------------------------------------
// 基础类型 / 工具函数（与 main.ts 同名函数语义一致，独立实现以保持视图自包含）
// ---------------------------------------------------------------------------

type JsonObject = Record<string, unknown>;
type TaskSurface = TaskStatus["surface"];
type StreamState = "idle" | "connected" | "reconnecting" | "interrupted";

const TERMINAL_STATES = ["done", "completed_with_issues", "error", "stopped", "interrupted"];

function record(value: unknown): JsonObject {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as JsonObject) : {};
}

function text(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  return typeof value === "number" ? value : fallback;
}

function firstText(payload: JsonObject, keys: string[]): string {
  for (const key of keys) {
    const value = text(payload[key]);
    if (value) return value;
  }
  return "";
}

function firstNumber(payload: JsonObject, keys: string[]): number | null {
  for (const key of keys) {
    if (typeof payload[key] === "number") return payload[key] as number;
  }
  return null;
}

function resultEntries(result: JsonObject, keys: string[]): JsonObject[] {
  for (const key of keys) {
    const value = result[key];
    if (Array.isArray(value) && value.length) return value.map(record);
  }
  return [];
}

/** 脱敏：授权头 / sk-/rk-/pk-/api- 前缀密钥 / Bearer token 一律替换。 */
function redactedText(value: unknown, fallback = ""): string {
  const raw = text(value, fallback);
  if (!raw) return raw;
  return raw
    .replace(/(authorization\s*[:=]\s*)([^\s,;]+)/gi, "$1[redacted]")
    .replace(/\b(sk|rk|pk|api)[-_][a-z0-9_-]{8,}\b/gi, "[redacted]")
    .replace(/\bBearer\s+[^\s,;]+/gi, "Bearer [redacted]");
}

/** 内部位置串 → 用户照着能找到的位置。后端大多已经另给了 location_label，这里兜住两种
 *  情况：9.2.5 之前存下的任务记录里只有 location（body.paragraph[4]，用户没法数出是第几段），
 *  以及将来新增的位置形状。认不出来就原样返回——猜出来的位置比原值更害人。 */
function humanizeLocation(value: string): string {
  const raw = value.trim();
  if (!raw) return "";
  const paragraph = /^body\.paragraph\[(\d+)\]$/.exec(raw);
  if (paragraph) return `正文段落 ${Number(paragraph[1]) + 1}`; // i18n-ignore 与后端 location_label 同形，参与复核行合并，显示时 tx()
  const cell = /^table\[(\d+)\]\.cell\[(\d+)\]$/.exec(raw);
  if (cell) return `表格 ${Number(cell[1]) + 1} / 单元格 ${Number(cell[2]) + 1}`; // i18n-ignore 与后端 location_label 同形，参与复核行合并，显示时 tx()
  if (raw === "output.coverage") return "输出文档整体"; // i18n-ignore 与后端 location_label 同形，参与复核行合并，显示时 tx()
  if (raw === "document") return "整篇文档"; // i18n-ignore 与后端 location_label 同形，参与复核行合并，显示时 tx()
  return raw;
}

/** 上游故障原文 → 一句中文。源头已经在 core/user_facing_errors.py 收口了，但任务中心要显示
 *  历史记录：9.2.5 之前跑的任务里，问题列和错误列还躺着整段 503 英文原文加 MDN 链接。
 *  判定条件故意收得很紧（必须出现 URL、JSON 信封或 Server error 字样才动手），
 *  免得把后端本来就写好的中文句子换成更含糊的说法。 */
const HTTP_FAILURE_SENTENCES: Array<[RegExp, string]> = [
  [/\b(503|502|504)\b|service unavailable|bad gateway|gateway ?time-?out/i, "接口所在的服务暂时不可用，请稍后重试，或在设置里换一条连接。"], // i18n-ignore 参与复核判断与合并，显示时 tx()
  [/\b429\b|rate ?limit|too many requests/i, "接口这一刻拒绝了新请求（限流），自动重试后仍未成功。"], // i18n-ignore 参与复核判断与合并，显示时 tx()
  [/\b40[13]\b|unauthorized|invalid api key|permission denied/i, "接口拒绝了这条连接的密钥，请在设置里检查密钥与权限。"], // i18n-ignore 参与复核判断与合并，显示时 tx()
  [/timed? ?out|timeout/i, "接口超时没有返回结果。"], // i18n-ignore 参与复核判断与合并，显示时 tx()
];

function plainFailureText(value: string): string {
  const raw = value.replace(/\s+/g, " ").trim();
  if (!raw) return "";
  if (!/https?:\/\//i.test(raw) && !/\{\s*"/.test(raw) && !/server error/i.test(raw)) return raw;
  const matched = HTTP_FAILURE_SENTENCES.find(([pattern]) => pattern.test(raw));
  const sentence = matched ? matched[1] : "接口调用失败，完整原文写在运行日志与诊断包里。"; // i18n-ignore 参与复核判断与合并，显示时 tx()
  // 后端很多句子是「我们自己的中文前缀 + 原始英文尾巴」，前缀里有用户真正需要的信息
  // （哪一步失败、保留了什么），不能连它一起丢：只换掉从第一段英文/JSON 开始的部分。
  const head = raw
    .split(/(?=server error|https?:\/\/|\{\s*")/i)[0]
    .trim()
    .replace(/[：:，,;；、]$/, "");
  return head && /[一-龥]/.test(head) ? `${head}：${sentence}` : sentence;
}

/** 「[path]」是任务中心记录的脱敏占位符（core/task_logger.py 的 redact_absolute_paths），
 *  不是路径。原样渲染出去，用户看到的就是一个假路径。 */
function realPath(value: string): string {
  const raw = value.trim();
  return !raw || raw === "[path]" ? "" : raw;
}

function fileNameOf(path: string): string {
  const parts = path.split(/[\\/]/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : path;
}

function isTaskActive(task: TaskStatus): boolean {
  return !task.terminal && !TERMINAL_STATES.includes(task.state);
}

/**
 * 逐文件产出统计。任务级状态说的是「流程走完了」，不是「拿到了文件」：上游全程 503 时
 * PDF 任务同样收在 completed_with_issues，一个文件都没生成。列表徽章、副标题、详情徽章
 * 都必须按这个数说话，否则界面会把「什么都没拿到」显示成「需复核」。
 */
function taskFailureText(task: TaskStatus): string {
  const result = record(task.result);
  const error = result.error;
  const raw = typeof error === "string" ? error : firstText(record(error), ["message", "detail"]);
  return plainFailureText(raw).trim();
}

function producedCounts(task: TaskStatus): { produced: number; failed: number; total: number } {
  const entries = resultEntries(record(task.result), ["files", "file_results", "file_records"]);
  let produced = 0;
  let failed = 0;
  for (const item of entries) {
    const status = firstText(item, ["status", "state", "terminal_state"]);
    const ok = status
      ? status === "succeeded" || status === "needs_review" || status === "completed"
      : item.success === true || Boolean(realPath(firstText(item, ["output_path", "output", "result_path"])));
    if (ok) produced += 1;
    else failed += 1;
  }
  return { produced, failed, total: entries.length };
}

// 按 Record 写而不是 if 链：新增一种任务时 TS 会把这两张表报出来。以前 CAD 任务
// 落进了 if 链的兜底分支，在任务中心里顶着记忆库图标、标成「TM 清洗」。
const SURFACE_ICON: Record<TaskSurface, IconName> = {
  excel: "excel",
  word: "word",
  pdf: "pdf",
  cad: "cad",
  // 图标集里没有专属图标，用记忆库图标近似。
  cleaner: "book",
  tm_clean: "book",
};

const SURFACE_TASK_LABEL: Record<TaskSurface, string> = localized(() => ({
  excel: "Excel",
  word: "Word",
  pdf: "PDF",
  cad: "CAD",
  cleaner: t("记忆库清洗"),
  tm_clean: t("记忆库清洗"),
}));

/** 能在翻译工作区里打开的任务（侧栏「翻译」下的四个页面）。 */
const WORKSPACE_SURFACES = new Set<TaskSurface>(["excel", "word", "pdf", "cad"]);

/** 运行时注册的翻译类型（`ext:<id>`）不在上面两张表里，图标和名称按描述符取。 */
function surfaceIcon(surface: TaskSurface): IconName {
  if (isExtSurface(surface)) return extSurfaceIcon(surface);
  return SURFACE_ICON[surface] ?? "book";
}

/** 扩展卸载之后描述符里没有它了：名字取任务快照里记下的那份（api/surfaces/adapter.py snapshot）。 */
function taskSurfaceLabel(surface: TaskSurface, snapshot?: unknown): string {
  if (isExtSurface(surface)) {
    if (surfaceDescriptor(surface) || !surfaceDescriptors().length) return extSurfaceLabel(surface);
    const adapter = record(record(snapshot).adapter);
    return t("{0}（扩展已卸载）", localizedText(adapter.label as LocalizedText | undefined, surface.slice("ext:".length)));
  }
  return SURFACE_TASK_LABEL[surface] ?? t("记忆库清洗");
}

/** 翻译工作区里的任务：侧栏「翻译」下的四个页面，加上运行时注册的类型。 */
function isWorkspaceSurface(surface: TaskSurface): boolean {
  return WORKSPACE_SURFACES.has(surface) || isExtSurface(surface);
}

const STATE_LABELS = TASK_STATE_LABELS;

const TONE_MAP: Record<string, ChipTone> = {
  preflight: "tint",
  running: "tint",
  pausing: "tint",
  paused: "warn",
  stopping: "tint",
  finalizing: "tint",
  done: "ok",
  completed_with_issues: "warn",
  error: "dgr",
  stopped: "warn",
  interrupted: "dgr",
};

function taskStateMeta(task: TaskStatus, streamState?: StreamState): { label: string; tone: ChipTone } {
  if (streamState === "reconnecting" && isTaskActive(task)) {
    return { label: t("正在重新连接"), tone: "tint" };
  }
  if (streamState === "interrupted") {
    return { label: t("应用中断"), tone: "dgr" };
  }
  // 记忆库清洗任务跑着的时候不该叫「翻译中」。
  const label = task.state === "running" && (task.surface === "tm_clean" || task.surface === "cleaner") ? t("清洗中") : STATE_LABELS[task.state] ?? task.state;
  return { label, tone: TONE_MAP[task.state] ?? "mute" };
}

function formatClock(epoch?: number): string {
  if (!epoch) return "--:--";
  return new Date(epoch * 1000).toLocaleTimeString(localeTag(), { hour: "2-digit", minute: "2-digit", hour12: false });
}

function formatDay(epoch?: number): string {
  if (!epoch) return "";
  const date = new Date(epoch * 1000);
  const now = new Date();
  if (date.toDateString() === now.toDateString()) return formatClock(epoch);
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return t("昨天 {0}", formatClock(epoch));
  return `${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")} ${formatClock(epoch)}`;
}

// ---------------------------------------------------------------------------
// 任务快照 / KPI / 结果定位清单 / 产物引用 —— 移植自 main.ts 的同名函数
// ---------------------------------------------------------------------------

function taskResultReferences(task: TaskStatus): Array<{ label: string; path: string; reveal: boolean }> {
  const result = record(task.result);
  const summary = record(result.summary);
  const source = { ...summary, ...result };
  const refs: Array<{ label: string; path: string; reveal: boolean }> = [];
  const actionLabels: Record<string, string> = {
    open_output: t("打开输出目录"),
    reveal_output: t("在文件夹中显示主输出"),
    open_report: t("打开报告"),
    open_manifest: t("打开清单"),
    copy_output_path: t("复制输出路径"),
    open_summary: t("打开汇总"),
    open_review: t("打开复核材料"),
  };
  for (const operation of resultEntries(result, ["local_operations"])) {
    const action = text(operation.action);
    const path = firstText(operation, ["path"]);
    if (path && path !== "[path]" && !refs.some((entry) => entry.path === path)) {
      refs.push({ label: actionLabels[action] ?? t("打开本地结果"), path, reveal: action === "reveal_output" });
    }
  }
  const add = (label: string, keys: string[], reveal = false) => {
    const path = firstText(source, keys);
    if (path && !refs.some((entry) => entry.path === path)) refs.push({ label, path, reveal });
  };
  add(t("打开输出目录"), ["output_dir", "output_directory"]);
  add(t("在文件夹中显示主输出"), ["output_path", "result_path", "output"], true);
  add(t("打开报告"), ["report_path", "word_translation_report_path", "pdf_translation_report_path"]);
  add(t("打开清单"), ["manifest_path", "pdf_translation_manifest_path"]);
  return refs;
}

/** 快照里存的是语言代码（auto、en、zh），详情里要显示成「自动识别 → 英文」。
 *  语言表进入任务中心时拉一次；没拉到时退回代码本身，不挡渲染。 */
// 存原文，显示时再 tx()：切换界面语言后跟着变。
const languageNames = new Map<string, string>([["auto", "自动识别"]]); // i18n-ignore 显示时由 tx() 翻译
let languageNamesRequested = false;

async function loadLanguageNames(): Promise<void> {
  if (languageNamesRequested) return;
  languageNamesRequested = true;
  try {
    const client = await getClient();
    const payload = await client.request<{ source_options?: Array<{ code: string; display_name: string }>; target_options?: Array<{ code: string; display_name: string }> }>("/api/languages");
    for (const option of [...(payload.source_options ?? []), ...(payload.target_options ?? [])]) {
      if (option.code && option.display_name && option.code !== "auto") languageNames.set(option.code, option.display_name);
    }
    if (mounted) renderDetail();
  } catch {
    // 拉不到就下次进来再试；这期间显示代码。
    languageNamesRequested = false;
  }
}

function languageName(code: string): string {
  return tx(languageNames.get(code) ?? code);
}

function taskSnapshotRows(task: TaskStatus): Array<[string, string]> {
  const snapshot = record(task.task_snapshot);
  const modelSnapshot = record(task.model_snapshot);
  const language = record(snapshot.language);
  const output = record(snapshot.output);
  const resources = [
    ...(Array.isArray(task.resource_groups) ? task.resource_groups : []),
    ...(Array.isArray(snapshot.connections) ? snapshot.connections : []),
  ];
  // 角色名用后端已经给好的中文 label（model_snapshot[role].label，例如「PDF 翻译模型」）。
  // 之前直接印 role 键，用户读到的是 image / pdf_review / translation 这些内部名字。
  const models = Object.entries(modelSnapshot)
    .map(([role, value]) => {
      const model = record(value);
      const name = snapshotRoleName(role, model.label);
      return [name, redactedText(model.model, t("未记录"))].join(" ");
    })
    .join(" · ");
  const sourceLang = firstText({ ...snapshot, ...language }, ["source_lang", "source_selection"]);
  const targetLang = firstText({ ...snapshot, ...language }, ["target_lang"]);
  const domain = firstText(snapshot, ["domain_preset", "domain"]);
  // V10 起快照带 smart_context：domain_preset 只是补充要求的名字。更早的任务记录里
  // domain_preset 是场景名，照旧显示。
  const smartContext = typeof snapshot.smart_context === "boolean" ? snapshot.smart_context : null;
  const promptParts = smartContext === null
    ? [domain && tx(domain)]
    : [smartContext ? t("自动识别场景") : "", domain && domain !== "无" ? t("补充要求：{0}", domain) : ""]; // i18n-ignore 与后端值比较
  const promptVersion = firstText(snapshot, ["prompt_version", "domain_prompt_version"]);
  const configuredOutput = record(snapshot.excel_output || snapshot.word_output || snapshot.pdf_output || snapshot.cad_output);
  const outputPath =
    firstText({ ...snapshot, ...output, ...configuredOutput }, ["output_dir", "output_directory", "custom_output_dir"]) ||
    (configuredOutput.output_mode === "source_folder"
      ? t("直接放回源文件夹")
      : configuredOutput.use_custom_output_dir === false ? t("源文件旁边新建的输出文件夹") : t("本次任务的输出文件夹"));
  const throughput = record(snapshot.throughput);
  // 一份任务里几个模型角色常常走同一条连接（同一个 provider、同一个 base_url），
  // 而 resource_groups 与 task_snapshot.connections 又是同一批连接的两次成像。
  // 逐条印出来就是「custom_openai @ https://… ；custom_openai @ https://…」，
  // 同一个地址在同一行里出现两遍，用户会以为配了两条连接。这里按地址去重，
  // 并且只留主机名——完整 base_url 对用户没有增量信息，还会把这一行挤爆。
  // 只写任务开始时用的那条：备用连接只在主用连不上时才用，配了几条不等于用了几条；真换过的
  // 写在「运行期间切换过连接」那一行。
  const connectionNames: string[] = [];
  for (const group of resources) {
    const value = record(group);
    const summary = record(value.summary);
    const label = redactedText(
      value.pool_connection_label ||
        value.label ||
        value.connection_summary ||
        summary.base_url ||
        value.base_url ||
        summary.provider ||
        value.provider,
    );
    const host = hostOf(label);
    if (host && !connectionNames.includes(host)) connectionNames.push(host);
  }
  const connectionSummary = connectionNames.map((name) => tx(name)).join(t("、"));
  const rows: Array<[string, string]> = [
    [t("语言"), [sourceLang, targetLang].filter(Boolean).map(languageName).join(" → ")],
    [t("模型"), models],
    [t("连接"), connectionSummary],
    [t("运行期间切换过连接"), connectionSwitchText(task)],
    [t("提示词"), [...promptParts, promptVersion].filter(Boolean).join(" · ")],
    [t("输出位置"), outputPath],
    [
      t("速度设置"),
      Object.keys(throughput).length
        ? throughputPhrase("", throughput)
        : Object.entries(modelSnapshot)
            .map(([role, value]) => {
              const model = record(value);
              return throughputPhrase(snapshotRoleName(role, model.label), record(model.throughput));
            })
            .filter(Boolean)
            .join(" · "),
    ],
    [t("模型调用"), ledgerUsageText(task)],
    [t("各阶段用时"), ledgerTimingText(task)],
  ];
  return rows.filter(([, value]) => Boolean(value));
}

/** 账本作废原因（core/call_ledger.py 的 REASON_*）。 */
const LEDGER_REASONS: Record<string, string> = localized(() => ({
  timeout: t("超时"),
  rate_limited: t("限流"),
  bad_format: t("格式不对"),
  count_mismatch: t("条数不对"),
  truncated: t("被截断"),
  rule_failed: t("规则不过"),
  incomplete: t("回答中断"),
  cancelled: t("停止时打断"),
  rejected: t("密钥被拒"),
  server_error: t("服务端出错"),
  error: t("其他错误"),
}));

function ledgerSeconds(value: number): string {
  return value >= 10 ? fmtNum(Math.round(value)) : value.toLocaleString(localeTag(), { maximumFractionDigits: 1 });
}

/** 这次任务调了几次模型、几次的结果没用上（细则 2.2）。只有次数和比例，不给金额。
 *  老任务记录没有账本，整行不出现。 */
function ledgerUsageText(task: TaskStatus): string {
  const ledger = record(record(task.result).ledger);
  const calls = num(ledger.calls);
  if (calls <= 0) return "";
  const discarded = num(ledger.discarded);
  const partial = num(ledger.partial);
  const parts = [
    discarded ? t("作废 {0} 次", fmtNum(discarded)) : "",
    partial ? t("部分采用 {0} 次", fmtNum(partial)) : "",
  ].filter(Boolean);
  let text = t("共 {0} 次", fmtNum(calls));
  if (parts.length) {
    const percent = num(ledger.discarded_share) * 100;
    const percentText = percent > 0 && percent < 1 ? t("不到 1") : fmtNum(Math.round(percent));
    text += t("，其中{0}，作废部分约占 {1}%", parts.join(t("、")), percentText);
  }
  const reasons = Object.entries(record(ledger.reasons))
    .map(([key, count]) => [key, num(count)] as const)
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  if (reasons.length) {
    text += t("（{0}）", reasons.map(([key, count]) => `${LEDGER_REASONS[key] ?? LEDGER_REASONS.error} ${fmtNum(count)}`).join(t("、")));
  }
  return text;
}

/** 各阶段用时：阶段名就是进度条上的那几个；后面跟一句其中有多少时间在等模型。 */
function ledgerTimingText(task: TaskStatus): string {
  const ledger = record(record(task.result).ledger);
  const phases = Array.isArray(ledger.phases) ? ledger.phases : [];
  const pieces = phases
    .map((item) => (Array.isArray(item) ? item : []))
    .filter((item) => typeof item[0] === "string" && num(item[1]) >= 0.05)
    .map((item) => t("{0} {1} 秒", tx(String(item[0])), ledgerSeconds(num(item[1]))));
  if (!pieces.length) return "";
  const wait = num(record(ledger.model_wait).total);
  return pieces.join(" · ") + (wait >= 0.05 ? t("；其中等模型 {0} 秒", ledgerSeconds(wait)) : "");
}

/** 上一条连接顶不住时任务会自动换到备用连接，之后的译文出自另一家服务商。
 *  这件事以前只在运行日志里闪一行 WARN，日志一滚就没了，记录里查不到——用户拿两次任务
 *  比质量，看到的「连接」都是开跑时冻结的那一条。没换过连接就整行不出现。 */
function connectionSwitchText(task: TaskStatus): string {
  const connections = record(record(task.result).connections);
  const switches = Array.isArray(connections.switches) ? connections.switches.map(record) : [];
  if (!switches.length) return "";
  const steps = switches.map((item) => {
    const from = firstText(item, ["from_label"]);
    const to = firstText(item, ["to_label"]);
    const reason = firstText(item, ["reason"]);
    const at = firstText(item, ["at"]);
    return `${at ? `${at} ` : ""}${from} → ${to}${reason ? t("（{0}）", tx(reason)) : ""}`;
  });
  const finalLabel = firstText(connections, ["final_label"]);
  return [t("切换 {0} 次", switches.length), steps.join(t("；")), finalLabel ? t("此后由「{0}」完成", finalLabel) : ""]
    .filter(Boolean)
    .join(" · ");
}

/** model_snapshot 里没给 label 的角色（老记录）才用得到的兜底名字。 */
const ROLE_LABELS: Record<string, string> = localized(() => ({
  translation: t("文本翻译模型"),
  image: t("图像翻译模型"),
  pdf_review: t("统一与复核模型"),
  review: t("统一与复核模型"),
  cleaner: t("统一与复核模型"),
  light_review: t("轻度复核模型"),
}));
// 「记忆库清洗」改名「统一与复核」、「图像翻译审核」并入它以后，旧任务记录里存着的还是旧名字：
// 这几个用途一律按现在的叫法显示。
const RENAMED_ROLES = new Set(["pdf_review", "review", "cleaner"]);

function snapshotRoleName(rawRole: string, label: unknown): string {
  const role = roleInUse(rawRole, label);
  if (RENAMED_ROLES.has(role)) return ROLE_LABELS[role];
  return tx(redactedText(label, ROLE_LABELS[role] ?? role));
}

function hostOf(value: string): string {
  const raw = value.trim();
  if (!raw) return "";
  const match = /^[a-z][a-z0-9+.-]*:\/\/([^/?#]+)/i.exec(raw);
  return match ? match[1] : raw;
}

/** 吞吐一行只说两件用户能对上设置项的事：同时几路、每批多少段。
 *  profile_key 这类内部标识不进界面。 */
function throughputPhrase(name: string, throughput: JsonObject): string {
  const parts: string[] = [];
  const concurrency = firstNumber(throughput, ["concurrency"]);
  const batch = firstNumber(throughput, ["batch_size", "max_paragraphs_per_batch"]);
  if (concurrency !== null) parts.push(t("同时 {0} 路", concurrency));
  if (batch !== null) parts.push(t("每批 {0} 段", batch));
  if (!parts.length) return "";
  return [name, parts.join(" / ")].filter(Boolean).join(" ");
}

function pickKpis(pairs: Array<[string, string[]]>, source: JsonObject): Array<[string, number]> {
  const out: Array<[string, number]> = [];
  for (const [label, keys] of pairs) {
    const value = firstNumber(source, keys);
    if (value !== null) out.push([label, value]);
  }
  return out;
}

/** 富 KPI 集合：按 surface 采用与 main.ts renderXxxResultDetails 相同的字段回退表。
 *
 *  文件级那两格叫「已生成 / 未生成」，不叫「成功 / 失败」：CONTEXT.md 的词表里
 *  「成功」是任务级标签，只有内容全部通过时才能说；一份写出来了但有需复核内容的文件，
 *  格子写「成功 1」而徽章同屏写「需复核 5」，等于同一件事同时说成两种结论。 */
function richKpiRows(task: TaskStatus): Array<[string, number]> {
  // 任务收尾之后「未开始 0」是一句废话，还会让人以为有东西卡住没跑；只有真的剩了文件
  // 没开始（中止、出错）才值得占一格。
  return surfaceKpiRows(task).filter(
    ([label, value]) =>
      !(label === t("未开始") && task.terminal && value === 0) && !(label === t("保留原文") && value === 0),
  );
}

function surfaceKpiRows(task: TaskStatus): Array<[string, number]> {
  const result = record(task.result);
  const summary = record(result.summary);
  const kpi = record(result.kpi);
  const source = { ...result, ...summary, ...kpi };
  if (task.surface === "excel") {
    // 和 Word 同一套口径：「需复核」这一格必须等于同屏结果定位清单里待办的行数，
    // 也等于列表卡片上的徽章。9.2.6 的 Excel 详情干脆没有这一格——同屏清单列着 1 行
    // 需复核，KPI 里一个字都没提。
    const pending = reviewCount(task);
    const reviewSource = pending === null ? source : { ...source, review_count: pending };
    return pickKpis(
      [
        [t("已选"), ["selected_count", "selected_files", "selected_file_count", "total_files"]],
        [t("已生成"), ["success_count", "completed_count", "successful_files", "succeeded_file_count"]],
        [t("未生成"), ["failed_count", "error_count", "failed_files", "failed_file_count"]],
        [t("未开始"), ["unstarted_count", "not_started_count", "unstarted_file_count"]],
        [t("需复核"), ["review_count", "review_items_count", "review_total", "review_text_count"]],
        [t("记忆库命中"), ["tm_hit_count", "tm_hits"]],
        // 「复核译文」按修改写回后才有（api/task_manager.py apply_review_rewrite）。
        [t("手动修改"), ["manual_edit_count"]],
        // 后端这个数是开始时计划交给模型的条数；中途停止或失败的任务没翻完，照写会被读成「已经翻了这么多」。
        ...(!["stopped", "error", "interrupted"].includes(task.state)
          ? [[t("交由模型翻译"), ["model_translation_text_count", "model_text_count", "translated_text_count"]] as [string, string[]]]
          : [[t("未翻译单元格"), ["unstarted_text_count"]] as [string, string[]]]),
      ],
      reviewSource,
    );
  }
  if (task.surface === "word") {
    const recovery = record(result.recovery);
    const withRecovery = { ...source, ...recovery };
    // 「需复核」这一格和列表徽章必须是同一个数。后端的 review_text_count 数的是全部
    // review_items，里面混着已经自动恢复好、用户不用管的条目（severity=resolved）——
    // 照抄就会在这一格报出比实际待办多得多的数字。reviewCount() 只数 needs_review 桶。
    const pending = reviewCount(task);
    const reviewSource = pending === null ? source : { ...source, review_count: pending };
    return pickKpis(
      [
        [t("已选"), ["selected_count", "selected_files", "selected_file_count", "total_files"]],
        [t("已生成"), ["success_count", "completed_count", "successful_files", "succeeded_file_count"]],
        [t("未生成"), ["failed_count", "error_count", "failed_files", "failed_file_count"]],
        // 只有停止的任务才带这个键：停下时没翻到、保留原文等续译的段落数。
        [t("未翻译段"), ["unstarted_text_count"]],
        [t("需复核"), ["review_count", "review_items_count", "review_total", "review_text_count"]],
        [t("记忆库命中"), ["tm_hit_count", "tm_hits"]],
        [t("手动修改"), ["manual_edit_count"]],
      ],
      reviewSource,
    ).concat(
      pickKpis(
        [
          [t("重译后补全"), ["retry_recovered_count", "recovered_count"]],
          [t("复查后采用"), ["semantic_accepted_count"]],
        ],
        withRecovery,
      ),
    );
  }
  if (task.surface === "pdf") {
    return pickKpis(
      [
        [t("文件"), ["file_count", "selected_file_count"]],
        [t("页 / 图片"), ["total_page_count", "page_count"]],
        // 只有中止/失败的任务才带这两个键（见后端 _done_kpi）：跑完的任务里「已生成页」
        // 就是总页数，没必要再占一格；中止的任务没有它就只剩一排零。
        [t("已生成页"), ["generated_page_count"]],
        [t("未开始页"), ["unstarted_page_count"]],
        [t("高清 PDF"), ["generated_pdf_count"]],
        [t("译文图片"), ["generated_image_count"]],
        [t("译文 Word"), ["generated_docx_count"]],
        // 统计格只写「失败页」（maple 12-04：格子里的字要短到一行），「已插入占位」放悬停说明。
        [t("失败页"), ["placeholder_page_count"]],
        // 跟「失败占位」并列的必须是与它互斥的那个数。「审核未通过」里有一半是直接退回
        // 失败占位页的同一批页，两格并列等于把一页坏页数成两页（后端 _done_kpi 同注）。
        [t("有疑点仍采用"), ["suspect_adopted_page_count"]],
        // 按设置原样保留的页（大幅面、或图纸和扫描页选了原样保留），不一定是 A3+（反馈 #34）。
        [t("原样保留页"), ["skipped_oversize_page_count"]],
      ],
      source,
    );
  }
  if (task.surface === "cad") {
    // 字段见 core/cad_task_runner.py 的 DoneMsg / StoppedMsg kpi。
    return pickKpis(
      [
        [t("图纸"), ["file_count", "selected_file_count"]],
        [t("已翻译文字"), ["translated_entities"]],
        // 页面上的「待翻译」= 已翻译文字 + 保留原文 + 没拿到译文（已进需复核）的条数；不列这一格，
        // 两个数差几十条时看着像数错了。
        [t("保留原文"), ["kept_entities"]],
        [t("未开始"), ["unstarted_file_count"]],
        [t("记忆库命中"), ["tm_hit_count"]],
        [t("调用模型次数"), ["api_call_count"]],
      ],
      source,
    );
  }
  return pickKpis(
    [
      [t("已选"), ["selected_count", "selected_file_count", "file_count", "total_files"]],
      [t("已生成"), ["success_count", "successful_files", "succeeded_file_count", "completed_count"]],
      [t("未生成"), ["failed_count", "failed_file_count", "error_count"]],
      [t("未开始"), ["unstarted_count", "unstarted_file_count", "not_started_count"]],
      [t("手动修改"), ["manual_edit_count"]],
    ],
    source,
  );
}

/** 统计格等宽、名字尽量一行（maple 12-04：先把名字改短；外文实在放不下，两行也可以）。
 *  CSS 只能均分，不知道最长的名字有多宽，所以这里量：每格要的宽度取最宽那格，算出一排最多放
 *  几格，再把格子均匀分到几排（6 格放得下 4 格 → 3 + 3，不出现 4 + 2），每排第一格去掉竖线。
 *  外文多一种排法：名字折成两行（不拆单词）。只有折两行能少排一排时才折，否则保持一行。 */
let kpiMeasureCtx: CanvasRenderingContext2D | null = null;
function fitKpiGrid(grid: HTMLDivElement): void {
  const tiles = [...grid.children] as HTMLElement[];
  if (!tiles.length || !grid.isConnected) return;
  const style = getComputedStyle(grid);
  const available = grid.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  if (available <= 0) return;
  kpiMeasureCtx ??= document.createElement("canvas").getContext("2d");
  let oneLine = 0;
  let twoLines = 0;
  for (const tile of tiles) {
    const tileStyle = getComputedStyle(tile);
    const padding = parseFloat(tileStyle.paddingLeft) + parseFloat(tileStyle.paddingRight) + 1;
    const number = tile.querySelector("b");
    const label = tile.querySelector("span");
    const numberWidth = number ? number.getBoundingClientRect().width : 0;
    let labelWidth = label ? label.getBoundingClientRect().width : 0;
    let wordWidth = labelWidth;
    if (label && kpiMeasureCtx) {
      kpiMeasureCtx.font = getComputedStyle(label).font;
      const text = label.textContent ?? "";
      labelWidth = kpiMeasureCtx.measureText(text).width;
      wordWidth = Math.max(0, ...text.split(/\s+/).map((word) => kpiMeasureCtx!.measureText(word).width));
    }
    oneLine = Math.max(oneLine, Math.ceil(Math.max(numberWidth, labelWidth)) + padding);
    // 两行时一行大约要一半宽，留 15% 余量给断词不均；最长的单词必须放得下。
    twoLines = Math.max(twoLines, Math.ceil(Math.max(numberWidth, wordWidth, labelWidth * 0.58)) + padding);
  }
  const perRowFor = (need: number) => {
    const fit = Math.max(1, Math.min(tiles.length, Math.floor(available / Math.max(need, 1))));
    return Math.ceil(tiles.length / Math.ceil(tiles.length / fit));
  };
  const apply = (perRow: number, wrap: boolean) => {
    grid.style.setProperty("--n", String(perRow));
    grid.classList.toggle("wrap2", wrap);
    tiles.forEach((tile, index) => tile.classList.toggle("row-start", index % perRow === 0));
  };
  const perRow = perRowFor(oneLine);
  if (!isChineseLocale()) {
    const wrapped = perRowFor(twoLines);
    if (Math.ceil(tiles.length / wrapped) < Math.ceil(tiles.length / perRow)) {
      // 先按两行排，再数一遍每个名字实际占几行（行内元素一行一个矩形）；有折成三行的就退回一行排法。
      apply(wrapped, true);
      const tooTall = tiles.some((tile) => (tile.querySelector("span")?.getClientRects().length ?? 0) > 2);
      if (!tooTall) return;
    }
  }
  apply(perRow, false);
}

function watchKpiGrid(grid: HTMLDivElement): void {
  if (kpiGridEl && kpiResizeObserver) kpiResizeObserver.unobserve(kpiGridEl);
  kpiGridEl = grid;
  fitKpiGrid(grid);
  if (typeof ResizeObserver === "undefined") return;
  kpiResizeObserver ??= new ResizeObserver(() => {
    if (kpiGridEl) fitKpiGrid(kpiGridEl);
  });
  kpiResizeObserver.observe(grid);
}

const WARN_KPI_LABELS = localized(() => (new Set([t("需复核"), t("未生成"), t("未翻译段"), t("失败页"), t("有疑点仍采用")])));
/** 统计格名字缩短后丢掉的那半句，悬停看。 */
const KPI_HINTS = localized(() => new Map([[t("失败页"), t("这些页翻译失败，输出里已用占位页代替。")]]));

interface ReviewRow {
  file: string;
  location: string;
  /** 显示用的位置：工作表/章节名照原样，位置部分套 tx()。location 本身保持后端原文，作合并键。 */
  locationDisplay: string;
  /** 复核表里分两行显示：第一行是具体位置（正文段落 2449、单元格 B3），第二行灰字是所在章节/工作表。 */
  positionDisplay: string;
  sectionDisplay: string;
  /** 后端给了结构化位置（Word，core/word_positions.py）时的章节写法；旧记录为 null，照旧用上面两项。 */
  position: PositionLines | null;
  excerpt: string;
  /** 「复制」按钮复制的原文：短段是整段，长段是摘录开头那一截（见 copyableSource）。 */
  copyText: string;
  issue: string;
  /** 后端的问题类别原值（Excel 是英文枚举）。 */
  issueCode: string;
  /** 给用户看的整句处理说明（Excel 已换成中文，Word 就是后端原句）。 */
  action: string;
  /** Excel 复核项的英文枚举原值；Word 没有这个概念，留空。 */
  actionCode: string;
  /** 后端每条复核项自带的严重度：resolved / needs_review。空字符串表示这一路没给。 */
  severity: string;
  needsReview: boolean;
  /** PDF 复核行原始后端状态与译图线索（用于区分可编辑文字页与图像翻译页，不直接显示）。 */
  rawStatus: string;
  translatedImagePath: string;
  route: string;
  issueKind: string;
  pageNumber: number | null;
}

/** Excel 复核项的 category（core/config.py 的 REVIEW_MARK_*）。后端存的是英文枚举，
 *  直接摆到界面上等于让用户去猜 unresolved 和 foreign_noise 差在哪；这里只做展示层
 *  翻译，不动后端契约。取不到映射就原样显示，将来后端加了新枚举也不会显示成空白。 */
const EXCEL_REVIEW_CATEGORY_LABELS: Record<string, string> = {
  unresolved: "混合语言未能确认", // i18n-ignore 参与复核判断与合并，显示时 tx()
  semantic: "经语义校验后接受", // i18n-ignore 参与复核判断与合并，显示时 tx()
  foreign_noise: "原文疑似夹杂错误外文", // i18n-ignore 参与复核判断与合并，显示时 tx()
  // 结果报告顶层 issues 的 type 也从这张表取名（toReviewRow 的 issueRaw
  // 会落到 `type` 键）：core/task_runner.py 的 quality_issues 枚举
  api_unavailable: "接口异常，部分内容未翻译", // i18n-ignore 参与复核判断与合并，显示时 tx()
  quality_filter_reset: "质量校验回退为原文", // i18n-ignore 参与复核判断与合并，显示时 tx()
  model_review_accepted: "复查后采用", // i18n-ignore 参与复核判断与合并，显示时 tx()
  model_review_draft: "复查未通过，已写入最后一版", // i18n-ignore 参与复核判断与合并，显示时 tx()
  suspected_source_language_mismatch: "语言方向疑似选错", // i18n-ignore 参与复核判断与合并，显示时 tx()
  residual_numbering_autofixed: "中文序号残留已自动修复", // i18n-ignore 参与复核判断与合并，显示时 tx()
  residual_repaired: "残留中文已自动修复", // i18n-ignore 参与复核判断与合并，显示时 tx()
  residual_source_language: "译文残留中文待复核", // i18n-ignore 参与复核判断与合并，显示时 tx()
  residual_quantity_unit: "保留了万/亿等数量单位", // i18n-ignore 参与复核判断与合并，显示时 tx()
  heading_style_normalized: "节标题写法已自动归一", // i18n-ignore 参与复核判断与合并，显示时 tx()
  heading_style_outliers: "节标题写法不一致，未自动改写", // i18n-ignore 参与复核判断与合并，显示时 tx()
  tm_write_failed: "翻译记忆库写入失败", // i18n-ignore 参与复核判断与合并，显示时 tx()
  sheet_rename_preserved: "工作表名称无法安全改写", // i18n-ignore 参与复核判断与合并，显示时 tx()
  cell_text_truncated: "超长单元格文本被截断", // i18n-ignore 参与复核判断与合并，显示时 tx()
  shape_text_overflow: "文本框放不下译文，已缩到最小字号", // i18n-ignore 参与复核判断与合并，显示时 tx()
  locked_row_overflow: "行高已锁定，缩到最小字号仍放不下", // i18n-ignore 参与复核判断与合并，显示时 tx()
  term_not_applied: "未采用设定译法", // i18n-ignore 参与复核判断与合并，显示时 tx()
  language_retried: "已自动重译，请核对意思", // i18n-ignore 参与复核判断与合并，显示时 tx()
  language_retried_key_info: "已自动重译，请核对意思；关键信息需核对", // i18n-ignore 参与复核判断与合并，显示时 tx()
  key_info: "关键信息需核对", // i18n-ignore 参与复核判断与合并，显示时 tx()
  formula_text_mismatch: "公式里的文字没有翻译", // i18n-ignore 参与复核判断与合并，显示时 tx()
  formula_value_fixed: "公式已改为固定数值", // i18n-ignore 参与复核判断与合并，显示时 tx()
  formula_text_replaced: "公式里的文字已跟着译文换", // i18n-ignore 参与复核判断与合并，显示时 tx()
  post_write_untranslated: "输出表格里这一格仍是原文", // i18n-ignore 参与复核判断与合并，显示时 tx()
};

/** Excel 复核项的 action（core/xlsx_patcher.py `_record_review_position`；文本框和
 *  批注的复核项来自 core/xlsx_embedded_text.py，固定为 listed_only）。
 *  这几个值说的是「复核标记有没有真的写进 xlsx」，全都不是「这条问题已经解决」——
 *  尤其 preserved_existing_fill 是「单元格本来就有底色，标记没写进去」，
 *  之前一律显示灰色「已处理」，等于告诉用户文件里能找到标记，实际上找不到。 */
const EXCEL_REVIEW_ACTIONS: Record<string, { label: string; note: string; tone: ChipTone }> = localized(() => ({
  marked_fill: { label: t("已标底色"), note: t("已在该单元格填入复核底色，请在文件中按底色复核。"), tone: "warn" },
  marked_red_font: { label: t("已标红字"), note: t("单元格原有底色已保留，改用红色字体标出，请按红字复核。"), tone: "warn" },
  listed_only: {
    label: t("仅在此列出"),
    note: t("文本框和批注里无法标底色，请根据本行定位复核。"),
    tone: "warn",
  },
  preserved_existing_fill: {
    label: t("未写入标记"),
    note: t("单元格已有底色，根据底色保留策略未添加标记；文件中不显示此处复核提示，请根据本行定位。"),
    tone: "dgr",
  },
}));

/** 结果定位清单：合并 Excel（工作表/单元格）与 Word（章节/位置/摘录）两种复核行形状。
 *  main.ts 里 Excel 复核行本没有摘录列，这里仍尝试常见摘录键，取不到就留空——
 *  这是为了让同一张表能承接两种 surface 的数据，而不改变各自后端已产出的字段。 */
function reviewRows(task: TaskStatus): ReviewRow[] {
  const result = record(task.result);
  const reviewPayload = record(result.review);
  // 同一批复核项在结果里躺着两份：顶层 `issues`（报告和诊断包用的原始形状，位置是
  // body.paragraph[4]、处理说明在 `status` 键上）和 `review.items`（给界面用的中文形状）。
  // 两份都读、又不去重，一次任务的 5 处问题就在表里排成 10 行，其中 5 行位置读不懂、
  // 「处理」列还全是「—」。所以两份都收，但按「文件 + 位置 + 摘录 + 严重度」合并。
  const raw = resultEntries(result, ["review_items", "review_locations", "review_details", "issues"]).concat(
    resultEntries(reviewPayload, ["items", "locations", "details", "issues"]),
  );
  const merged = new Map<string, ReviewRow>();
  for (const entry of raw) {
    const row = toReviewRow(entry);
    // 位置相同、判定不同的两行（「重试后仍未获得有效译文」+「输出文档仍存在未译源文」
    // 说的是同一段的同一件事）也在这里并成一行：按判定条数报，界面会把 3 处问题说成
    // 5 处，用户拿着 5 去文档里找第 4、第 5 处，永远找不到。CONTEXT.md 的「位置计数」
    // 要求按文档位置计数——但每一句判定和处理说明都保留，一句都不丢。
    // 分隔符写成转义，不要在源码里放一个真的空字节：那会让 grep 之类的工具把整个文件
    // 判成二进制，从此在这个文件里搜任何东西都搜不到（9.2.6 就是这样）。
    const key = [row.file, row.location, row.excerpt, row.severity, row.actionCode].join("\u0000");
    const existing = merged.get(key);
    if (!existing) {
      merged.set(key, row);
      continue;
    }
    existing.issue = mergeSentences(existing.issue, row.issue);
    existing.action = mergeSentences(existing.action, row.action);
    existing.rawStatus = mergeSentences(existing.rawStatus, row.rawStatus);
    if (!existing.translatedImagePath && row.translatedImagePath) existing.translatedImagePath = row.translatedImagePath;
    if (!existing.route && row.route) existing.route = row.route;
    if (!existing.issueKind && row.issueKind) existing.issueKind = row.issueKind;
    existing.pageNumber ??= row.pageNumber;
    existing.needsReview = existing.needsReview || row.needsReview;
    existing.position ??= row.position;
    if (row.copyText.length > existing.copyText.length) existing.copyText = row.copyText;
  }
  // 没给 severity、也没有 Excel 枚举的条目（CAD 那一路的旧任务就是这样）只能靠正则猜，
  // 而「有 3 处译文缩到最小比例仍会压到旁边的文字」里没有一个词能被猜中——任务徽章于是
  // 写着「已完成」，同一页的文件状态却是「已生成 · 需复核」。文件状态是后端明说的结论，
  // 这个文件名下来路不明的条目一律跟着它算待办。
  const reviewFiles = needsReviewFileNames(result);
  for (const row of merged.values()) {
    if (!row.severity && !row.actionCode && row.file && reviewFiles.has(row.file)) row.needsReview = true;
  }
  return [...merged.values()].sort((a, b) => Number(b.needsReview) - Number(a.needsReview));
}

/** 文件状态为 needs_review 的文件名（名称与相对路径都收，复核项的 file 键两种写法都有）。 */
function needsReviewFileNames(result: JsonObject): Set<string> {
  const names = new Set<string>();
  for (const entry of resultEntries(result, ["files", "file_results", "file_records"])) {
    if (firstText(entry, ["status", "state", "terminal_state"]) !== "needs_review") continue;
    for (const key of ["name", "relative_path", "file"]) {
      const value = text(entry[key]);
      if (value) names.add(value);
    }
  }
  return names;
}

/** 合并同一位置的两句判定；重复、空值和占位「—」都不参与。 */
function mergeSentences(current: string, addition: string): string {
  const next = addition.trim();
  if (!next || next === "—") return current;
  if (!current || current === "—") return next;
  if (current.includes(next)) return current;
  return `${current}；${next}`;
}

/** Word 复核项的 section_path：后端没找到标题时写「正文」「表格」「表格 2」，其余是文档里的标题原文（用户数据，不翻）。 */
function sectionLabel(container: string): string {
  if (isChineseLocale()) return container;
  if (container === "正文") return t("正文"); // i18n-ignore 后端原文
  const table = /^表格(?:\s*(\d+))?$/.exec(container); // i18n-ignore 后端原文
  // 「表格」单独一个词在别处是统计列名（复数），这里是位置，用单数。
  if (table) return table[1] ? t("表格 {0}", table[1]) : t("表格位置");
  return container;
}

function toReviewRow(entry: JsonObject): ReviewRow {
  const file = firstText(entry, ["file", "source_relative_path", "relative_path", "path"]);
  // location_label 是后端专门为界面准备的中文位置（「正文段落 5」「第 1 页」），必须排在
  // 内部 location 之前——PDF 那一路只给 location_label，之前整列显示「—」。
  const container = firstText(entry, ["worksheet", "sheet", "sheet_name", "section", "chapter", "section_path", "heading"]);
  const position = humanizeLocation(
    firstText(entry, ["cell", "cell_reference", "location_label", "location", "paragraph", "paragraph_index", "table_cell"]),
  );
  const location = [container, position].filter(Boolean).join(" · ");
  const locationDisplay = [sectionLabel(container), tx(position)].filter(Boolean).join(" · ");
  const positionDisplay = tx(position);
  const sectionDisplay = sectionLabel(container);
  const excerptRaw = firstText(entry, ["excerpt", "snippet", "source_excerpt", "text", "source_text"]);
  const excerpt = excerptRaw.length > 80 ? `${excerptRaw.slice(0, 77)}…` : excerptRaw;
  const copyText = excerptRaw ? copyableSource(excerptRaw) : "";
  const issueRaw = firstText(entry, ["category", "mark", "type", "issue", "problem"]);
  // 这张表定位的是内容问题，但 PDF 那一路会把整页失败的原因塞进 problem，历史记录里
  // 就是整段 503 英文原文加 MDN 链接。换成一句中文，原文留在运行日志和诊断包里。
  const issue = EXCEL_REVIEW_CATEGORY_LABELS[issueRaw] ?? plainFailureText(issueRaw);
  // `status` 是后端原始形状里的处理说明键。不认它，「处理」列就整列是「—」，
  // 而日志里明明写了处置结果（保留原文 / 已恢复译文）。
  const actionRaw = firstText(entry, ["action", "applied_action", "status", "review_status", "message"]);
  const excelAction = EXCEL_REVIEW_ACTIONS[actionRaw];
  const actionCode = excelAction ? actionRaw : "";
  const action = excelAction ? excelAction.note : plainFailureText(actionRaw);
  const severity = firstText(entry, ["severity"]);
  // 是不是「还没解决」优先信后端：Word 每条复核项都带 severity，正则读整句中文读不出
  // 否定（「未参与翻译」里没有任何一个词能被 /复核|未通过|待/ 命中）。
  // Excel 那一路没有 severity，但它写进 review_positions 的每一格本来就是复核标记，
  // 一律算需复核。两者都没有时才退回正则，只用来兜住将来新增的第三种数据形状。
  // resolved 是后端已经修好的，info 是「按设计如此，去 Word 里刷一下就行」的提示
  // （自动目录）。两者都不是待办，算进去就会让一份正常文档在界面上写着「需复核 1」。
  const needsReview = severity
    ? severity !== "resolved" && severity !== "info"
    : actionCode
      ? true
      : /复核|未通过|待/.test(action) || /复核|未通过|待/.test(issue); // i18n-ignore 对后端原文判断
  const rawPosition = record(entry.position);
  const rawPage = num(entry.page) || num(rawPosition.page) || parsePageNumberFromLocation(location);
  const translatedImagePath = firstText(entry, ["translated_image_path"]);
  const route = firstText(entry, ["route"]);
  const issueKind = firstText(entry, ["kind"]);
  return {
    file,
    location,
    locationDisplay,
    positionDisplay,
    sectionDisplay,
    position: positionLines(entry.position, locationDisplay),
    excerpt,
    copyText,
    issue: issue || "—",
    issueCode: issueRaw,
    action: action || "—",
    actionCode,
    severity,
    needsReview,
    rawStatus: actionRaw,
    translatedImagePath,
    route,
    issueKind,
    pageNumber: rawPage !== null && rawPage > 0 ? rawPage : null,
  };
}

/** 「处理」列的短结论标签 + 配色。
 *  配色只认后端的 severity，绝不让正则决定颜色：action 是一整句中文，正则不认否定，
 *  「…被未接受的修订包裹，未参与翻译」会同时命中「接受」和「参与」，之前就被染成绿色
 *  「已接受」——一条明确要人去看的问题，界面上写着「没事了」。正则现在只用来在同一个
 *  颜色档里挑一句更短的措辞，挑不出就退回中性说法。
 *  action 为空或「—」时返回 null，只显示一个「—」。 */
function reviewActionMeta(row: ReviewRow): { label: string; tone: ChipTone } | null {
  // Excel 那一路的 action 是固定枚举，标签和配色都已经在映射表里定死，不用猜。
  const excelAction = EXCEL_REVIEW_ACTIONS[row.actionCode];
  if (excelAction) return { label: excelAction.label, tone: excelAction.tone };

  const value = row.action.trim();
  if (!value || value === "—") return null;
  if (row.severity === "needs_review") {
    if (/保留原文|保持原文|保留原内容/.test(value)) return { label: t("保留原文，待复核"), tone: "warn" }; // i18n-ignore 对后端原文判断
    return { label: t("需复核"), tone: "warn" };
  }
  if (row.severity === "info") {
    // 提示档只有「要用户自己去做一下」这一种含义，颜色用中性的 tint，不能是 warn——
    // 一眼看过去跟需复核同色，等于没降级。
    if (/目录/.test(value)) return { label: t("请手动更新目录"), tone: "tint" }; // i18n-ignore 对后端原文判断
    return { label: t("提示"), tone: "tint" };
  }
  if (row.severity === "resolved") {
    if (/保留原内容|保留原文/.test(value)) return { label: t("已保留原文"), tone: "ok" }; // i18n-ignore 对后端原文判断
    if (/恢复/.test(value)) return { label: t("已恢复译文"), tone: "ok" }; // i18n-ignore 对后端原文判断
    if (/接受|通过/.test(value)) return { label: t("已接受"), tone: "ok" }; // i18n-ignore 对后端原文判断
    if (/写入|输出/.test(value)) return { label: t("已写入译文"), tone: "ok" }; // i18n-ignore 对后端原文判断
    return { label: t("已自动处理"), tone: "ok" };
  }
  // 剩下的两类都落这里：severity 缺失（来路不明）和 severity=needs_action（后端明说
  // 「这件事没做成、要人去做」，比如 TM 写库失败）。两类的处理一样——只报事实（失败是
  // action 里唯一能确定的词面），其余一律中性，宁可少说一句，也不能替后端下
  // 「已处理」的结论。
  if (/失败|拒绝/.test(value)) return { label: t("未处理"), tone: "dgr" }; // i18n-ignore 对后端原文判断
  return { label: t("已记录"), tone: "mute" };
}

interface FileRow {
  name: string;
  status: string;
  tone: ChipTone;
  output: string;
  outputPath: string;
  /** 压缩版 PDF（只有 PDF 那一路会有），空串表示这次没生成。 */
  compressedOutput: string;
  compressedOutputPath: string;
  /** 双语对照版 PDF（原文和译文并排），空串表示这次没生成。 */
  bilingualOutput: string;
  bilingualOutputPath: string;
  error: string;
  /** Word 修订的处理结果（core/word_revisions.py）：这份文件当时跳过了几处、还是连
   *  修订一起翻的。空串表示这份文件没有未接受的修订，这一列不显示。 */
  revisions: string;
  /** 保留自动编号的提醒（core/word_numbering.py）：双语里出现第 5 级及以下时才有，
   *  空串不显示。 */
  numberingNotice: string;
}

/** 后端逐文件状态枚举 → 用户读得懂的中文。文件级只说「已生成 / 未生成」（CONTEXT.md
 *  词表：文件级不许说「成功」「失败」）。之前这一列直接印 succeeded / failed，
 *  用户在界面上读到的是后端的内部枚举名。 */
const FILE_STATUS_LABELS: Record<string, { label: string; tone: ChipTone }> = localized(() => ({
  succeeded: { label: t("已生成"), tone: "ok" },
  completed: { label: t("已生成"), tone: "ok" },
  needs_review: { label: t("已生成 · 需复核"), tone: "warn" },
  failed: { label: t("未生成"), tone: "dgr" },
  error: { label: t("未生成"), tone: "dgr" },
  unstarted: { label: t("未开始"), tone: "mute" },
  skipped: { label: t("已跳过"), tone: "mute" },
  // 跟任务级状态词保持同一个动词（见 task-state-labels.ts）：任务写「已停止」、
  // 它下面的文件写「已中止」，同一屏之内就是两个说法。
  stopped: { label: t("已停止"), tone: "warn" },
}));

function fileRows(task: TaskStatus): FileRow[] {
  const result = record(task.result);
  const files = resultEntries(result, ["files", "file_results", "file_records"]);
  const terminalById = new Map(files.map((entry) => [text(entry.file_id), entry]).filter(([id]) => Boolean(id)) as Array<[string, JsonObject]>);
  if (task.file_progress?.files.length) {
    return task.file_progress.files.map((progress) => {
      const terminal = terminalById.get(progress.file_id) ?? {};
      const fileResult = { ...progress.result, ...terminal };
      const outputPath = realPath(firstText(fileResult, ["output_path", "result_path", "output", "translated_image_path"]));
      const compressedOutputPath = realPath(firstText(fileResult, ["compressed_output", "compressed_output_path", "compressed_pdf_path"]));
      const bilingualOutputPath = realPath(firstText(fileResult, ["bilingual_output", "bilingual_pdf_path"]));
      const error = plainFailureText(firstText(fileResult, ["error", "error_message", "message", "detail"]));
      const revisions = revisionSummary(fileResult);
      const numberingNotice = numberingNoticeText(fileResult);
      const displayProgress: FileProgress = {
        ...progress,
        result: fileResult,
      };
      return {
        name: progress.relative_path || progress.name,
        status: fileProgressLabel(displayProgress, task.state),
        tone: fileProgressTone(displayProgress, task.state),
        output: outputPath ? fileNameOf(outputPath) : "",
        outputPath,
        compressedOutput: compressedOutputPath ? fileNameOf(compressedOutputPath) : "",
        compressedOutputPath,
        bilingualOutput: bilingualOutputPath ? fileNameOf(bilingualOutputPath) : "",
        bilingualOutputPath,
        error,
        revisions,
        numberingNotice,
      };
    });
  }
  return files.map((entry) => {
    const statusCode = firstText(entry, ["status", "state", "terminal_state"]);
    const known = FILE_STATUS_LABELS[statusCode];
    const fallback: { label: string; tone: ChipTone } =
      entry.success === true
        ? { label: t("已生成"), tone: "ok" }
        : entry.success === false
          ? { label: t("未生成"), tone: "dgr" }
          : { label: statusCode || t("结果未知"), tone: "mute" };
    const meta = known ?? fallback;
    const outputPath = realPath(firstText(entry, ["output_path", "result_path", "output", "translated_image_path"]));
    const compressedOutputPath = realPath(
      firstText(entry, ["compressed_output", "compressed_output_path", "compressed_pdf_path"]),
    );
    const bilingualOutputPath = realPath(firstText(entry, ["bilingual_output", "bilingual_pdf_path"]));
    return {
      name: firstText(entry, ["source_relative_path", "relative_path", "name"]),
      status: meta.label,
      tone: meta.tone,
      // 窄表里铺一条绝对路径会把其余三列挤没；文件名足够对上输出目录里的东西，
      // 完整路径挂在 title 上，悬停可见。
      output: outputPath ? fileNameOf(outputPath) : "",
      outputPath,
      compressedOutput: compressedOutputPath ? fileNameOf(compressedOutputPath) : "",
      compressedOutputPath,
      bilingualOutput: bilingualOutputPath ? fileNameOf(bilingualOutputPath) : "",
      bilingualOutputPath,
      error: plainFailureText(firstText(entry, ["error", "error_message", "message", "detail"])),
      revisions: revisionSummary(entry),
      numberingNotice: numberingNoticeText(entry),
    };
  });
}

/** 逐文件结果里的修订处理结果（core/word_revisions.py 的 RevisionWriteStats.as_dict）。
 *  后端存的是「跳过了 N 处修订（保持原文）」这句中文原文，界面按当前语言重画一次——
 *  直接显示后端原句的话，英法界面里这一条会留在中文。 */
function revisionSummary(entry: JsonObject): string {
  const revisions = record(entry.revisions);
  const count = num(revisions.count);
  if (count <= 0) return "";
  return text(revisions.mode) === "translate"
    ? t("翻译了 {0} 处修订（保留修订标记）", fmtNum(count))
    : t("跳过了 {0} 处修订（保持原文）", fmtNum(count));
}

/** 逐文件结果里保留自动编号的提醒（后端 word_task_runner._numbering_record）。后端只在
 *  双语、真出现第 5 级及以下编号时带 notice；界面按当前语言重画这一句。 */
function numberingNoticeText(entry: JsonObject): string {
  return text(record(entry.numbering).notice)
    ? t("本文档有超过 4 级的编号，第 5 级及以下的译文编号已写成文字，原文增删条款后不会自动更新，需要手动改。")
    : "";
}

// ---------------------------------------------------------------------------
// 模块状态（顶层单例——整个应用生命周期只有一份，视图挂载/卸载不清空）
// ---------------------------------------------------------------------------

interface TaskEntry {
  task: TaskStatus;
  phaseName: string;
  stepDone: number;
  stepTotal: number;
  /** 后端折算好的全任务进度（各阶段按权重拼起来的 0-100）。卡片徽章和进度条只认它：
   *  step_done/step_total 只是「当前阶段」的进度，换阶段就归零，跟工作区那一屏的
   *  百分比对不上（工作区 51%、任务中心 54%，进入下一阶段又跳回个位数）。 */
  overallPercent: number | null;
  lastEventId: number;
  streamState: StreamState;
  watcherActive: boolean;
  /** 从归档取来的旧任务：只有列表行用得到的字段，点开时再取整条（loadFullRecord）。 */
  partial?: boolean;
}

const tasks = new Map<string, TaskEntry>();
let order: string[] = [];
type TaskFilter = "all" | "active" | "review" | "failed";
let filter: TaskFilter = "all";
/** 搜索框里的关键词。跟 filter 一样是模块级状态：离开任务中心再回来，搜索条件还在。 */
let searchQuery = "";
let selectedId: string | null = null;

let mounted = false;
let listRootEl: HTMLDivElement | null = null;
let filtersEl: HTMLDivElement | null = null;
let rowsEl: HTMLDivElement | null = null;
let detailRootEl: HTMLDivElement | null = null;
/** 详情顶部统计格。详情每几秒整块重建一次，观察器只盯当前这一份，旧的及时放掉。 */
let kpiGridEl: HTMLDivElement | null = null;
let kpiResizeObserver: ResizeObserver | null = null;
/** 盯左边筛选条的高度，写进 --tk-head，让右边详情的空状态和左边列表的空状态对齐。 */
let headResizeObserver: ResizeObserver | null = null;
let fastPollTimer: number | null = null;
/** 「复核译文」：每个结束的任务问一次后端能不能打开、改了几条（标题行的按钮和计数用）。 */
const reviewEditSummaries = new Map<string, ReviewEditSummary>();
const reviewEditLoading = new Set<string>();
const reviewEditRetry = new SummaryRetry();
/** 该重读时用户在看别的任务：手上的摘要是旧的，下次显示时再读。 */
const reviewEditStale = new Set<string>();
const reviewRewritePolling = new Set<string>();
let reviewEditor: ReviewEditHandle | null = null;

const FAILED_OR_CANCELLED_STATES = new Set(["error", "failed", "cancelled", "canceled", "stopped", "interrupted"]);
const CANCELLED_STATES = new Set(["cancelled", "canceled", "stopped"]);

/** 判断任务终态是否属于失败/取消/中断类状态（BUG-06）。 */
export function isFailedOrCancelledTaskState(state: string): boolean {
  return FAILED_OR_CANCELLED_STATES.has(String(state || "").trim().toLowerCase());
}

/** 判断任务结果中是否至少包含 1 个有效译文产出文件（BUG-06）。 */
export function taskHasGeneratedOutput(task: Pick<TaskStatus, "result">): boolean {
  const result = record(task.result);
  for (const key of ["succeeded_files", "translated_files", "generated_files", "written_files", "completed_files", "ok_files", "succeeded"]) {
    const value = result[key];
    if (typeof value === "number" && Number.isFinite(value) && value > 0) return true;
  }
  for (const listKey of ["file_results", "files", "outputs"]) {
    const list = result[listKey];
    if (!Array.isArray(list)) continue;
    for (const item of list) {
      if (!item || typeof item !== "object") continue;
      const entry = item as Record<string, unknown>;
      const status = String(entry.status ?? "").toLowerCase();
      if (entry.success === false || status === "failed" || status === "error" || status === "cancelled" || status === "canceled") continue;
      const output = String(entry.output_path ?? entry.output ?? "").trim();
      if (output) return true;
    }
  }
  return false;
}

/** 任务详情是否应开放「复核译文」与导出/导入主按钮（BUG-06 防 0 产出失败任务亮蓝空壳）。 */
export function canOpenReviewEdit(task: Pick<TaskStatus, "state" | "result">, summary: ReviewEditSummary | null): boolean {
  if (!summary?.available) return false;
  const rows = summary.totals?.rows ?? 0;
  if (rows <= 0) return false;
  if (isFailedOrCancelledTaskState(task.state) && !taskHasGeneratedOutput(task) && !summary.rewritable) {
    return false;
  }
  return true;
}

/** 失败/取消且无产出任务的准确提示文案，绝不误报「旧任务或记录不完整」。 */
export function zeroOutputReviewReason(task: Pick<TaskStatus, "state" | "result">, summary: ReviewEditSummary | null): string {
  const state = String(task.state || "").trim().toLowerCase();
  if (summary && !summary.available && summary.reason) {
    const translated = tx(summary.reason);
    if (translated) return translated;
  }
  if (CANCELLED_STATES.has(state)) {
    return t("任务在生成译文前取消，暂无可复核内容。");
  }
  if (isFailedOrCancelledTaskState(state)) {
    return t("任务在生成译文前失败，暂无可复核内容。");
  }
  return t("这次任务暂无可复核的译文内容。");
}
/** 下一次 renderList 要不要让任务行错落浮现：只在进页、切筛选、输入搜索时置上，
 *  用一次就清掉。4 秒轮询和 SSE 事件触发的重绘不带它，否则列表每 4 秒闪一次。 */
let listStagger = false;
/** 这一轮浮现开始的时刻；超过浮现总时长后摘掉 stag，之后新冒出来的行不再浮。 */
let staggerStartedAt = 0;
/** 第几次进任务页：拼进统计格浮现的 identity，每次进页播一次。 */
let mountCount = 0;

let connectPromise: Promise<ApiClient> | null = null;

async function getClient(): Promise<ApiClient> {
  if (!connectPromise) {
    const instance = new ApiClient();
    connectPromise = instance
      .connect()
      .then(() => instance)
      .catch((error) => {
        connectPromise = null;
        throw error;
      });
  }
  return connectPromise;
}

/**
 * 已删除任务的墓碑集合。DELETE 往返期间，4s 前台轮询和 12s 后台巡检可能已经发出
 * listTasks()，快照里还带着这条记录；等它回来时 upsert 又把记录塞回列表最上方，
 * 而 refreshRegistry 只做加法，从此这条记录再也不会消失。
 *
 * 另一条路——在 refreshRegistry 里以服务端快照为准、把不在快照里的 terminal 记录裁掉
 * ——不能用：GET /api/tasks 只回 active + recent 的有限窗口，滚出窗口的历史任务本来就
 * 不在快照里，按快照裁剪会把用户正在看的旧记录一起抹掉，比原来的问题更糟。
 *
 * 墓碑只存 id（字符串），进程内有界增长：一次会话里手动删的记录不会有几百条，
 * 不做淘汰反而更安全——淘汰早了迟到的快照又能把记录塞回来。
 */
const deletedTaskIds = new Set<string>();

/**
 * 服务端已经明确关闭事件流的任务 id 集合：只在 handleEvent() 收到 TERMINAL_STATES 里的
 * SSE 事件时写入，代表「这不是前端自己猜的终态，是服务端亲口说完了」。
 *
 * 只用来决定要不要重新发起 streamTask() 连接（watchTask 的入口守卫、refreshRegistry 的
 * 重连触发），不参与 upsert() 的数据合并——「不许重开一条服务端已关闭的流」和「不许拿旧
 * 快照覆盖新数据」是两件事，混在一起会把「已终态但需要刷新 result」（比如 PDF 任务终态后
 * 重跑某一页，见 api/task_manager.py 里 rerun 收尾时对 task.result 的原地更新）和「本地误判
 * 的 interrupted 需要被后续真实快照纠正」这两条正常路径一起堵死。永不清空：一次会话里终态
 * 任务数量有限，不做淘汰更安全。
 */
const streamClosedTaskIds = new Set<string>();

function upsert(task: TaskStatus): TaskEntry | null {
  if (deletedTaskIds.has(task.task_id)) return null;
  const previous = tasks.get(task.task_id);
  const mergedTask = { ...previous?.task, ...task };
  // A request started before completion may return after the terminal event.
  if (previous && streamClosedTaskIds.has(task.task_id) && isTaskActive(task)) {
    mergedTask.state = previous.task.state;
    mergedTask.terminal = previous.task.terminal;
    mergedTask.result = previous.task.result;
  }
  mergedTask.file_progress = { revision: 0, files: [] };
  const priorProgress = previous?.task.file_progress;
  if (priorProgress) mergedTask.file_progress = { revision: priorProgress.revision, files: [] };
  if (priorProgress) mergedTask.file_progress.files = [...reduceFileProgress(new Map(), priorProgress).values()];
  if (task.file_progress) {
    const merged = reduceFileProgress(new Map((mergedTask.file_progress?.files ?? []).map((item) => [item.file_id, item])), task.file_progress);
    mergedTask.file_progress = { revision: Math.max(priorProgress?.revision ?? 0, task.file_progress.revision), files: [...merged.values()] };
  }
  const entry: TaskEntry = {
    task: mergedTask,
    phaseName: previous?.phaseName ?? t("正在准备任务"),
    stepDone: previous?.stepDone ?? 0,
    stepTotal: previous?.stepTotal ?? 0,
    overallPercent: previous?.overallPercent ?? initialOverallPercent(task),
    lastEventId: previous?.lastEventId ?? 0,
    streamState: previous?.streamState ?? "idle",
    watcherActive: previous?.watcherActive ?? false,
  };
  tasks.set(task.task_id, entry);
  order = [task.task_id, ...order.filter((id) => id !== task.task_id)];
  return entry;
}

/** 最近 200 条以外的旧任务，进任务中心时在后台一页一页取，一次会话只取一遍：之后被挤进归档的
 *  任务本来就在登记册里。取到一半失败就提示一次，过一会儿从断的地方接着取。
 *  清空任务记录时整个换成新的一份，清空前发出的请求回来时认得出自己过期了。 */
const newArchiveCursor = () => ({ before: null as number | null, done: false, loading: false, failed: false, told: false, retryAt: 0 });
let archive = newArchiveCursor();
/** 归档被别的程序占着时，后端每次要等几秒才报错，不能跟着 4 秒的巡检一直问。 */
const ARCHIVE_RETRY_MS = 30_000;

/** 任务记录清空后：登记册里已结束的任务一起拿掉。 */
export function forgetClearedTasks(): void {
  forgetReviewDrafts();
  archive = newArchiveCursor();
  for (const [id, entry] of tasks) if (!isTaskActive(entry.task)) tasks.delete(id);
  order = order.filter((id) => tasks.has(id));
  if (selectedId && !tasks.has(selectedId)) selectedId = null;
  touch();
}

async function loadArchivedTasks(): Promise<void> {
  const cursor = archive;
  if (cursor.done || cursor.loading || Date.now() < cursor.retryAt) return;
  cursor.loading = true;
  try {
    const client = await getClient();
    while (mounted && !cursor.done) {
      const page = await client.listArchivedTasks(cursor.before);
      if (cursor !== archive) return;
      if (cursor.failed) touch(); // 搜索空结果里的说明跟着换
      cursor.failed = false;
      cursor.told = false;
      const added: string[] = [];
      for (const task of page.tasks) {
        if (tasks.has(task.task_id) || deletedTaskIds.has(task.task_id)) continue;
        tasks.set(task.task_id, {
          task, phaseName: "", stepDone: 0, stepTotal: 0, overallPercent: null, lastEventId: 0,
          streamState: "idle", watcherActive: false, partial: true,
        });
        added.push(task.task_id);
      }
      order = [...order, ...added];
      cursor.before = page.next_before;
      cursor.done = page.next_before === null;
      for (const id of added) {
        rowFacts(tasks.get(id)!); // 趁这时算好，第一次搜索就不用现翻几千条
        touch(id);
      }
    }
  } catch (error) {
    console.debug("[tasks] older tasks not loaded", error);
    if (cursor !== archive) return;
    if (!cursor.told && mounted) {
      cursor.told = true;
      showToast({ message: t("较早的任务记录暂时读不了，稍后会自动重试。"), error: true });
    }
    if (!cursor.failed) touch();
    cursor.failed = true;
    cursor.retryAt = Date.now() + ARCHIVE_RETRY_MS;
  } finally {
    cursor.loading = false;
  }
}

const loadingFullRecords = new Set<string>();
/** 这些旧任务的整条记录没取到或还没取到，详情先用列表里有的画。 */
const failedFullRecords = new Set<string>();

/** 点开旧任务：取到整条记录再画详情，一般几毫秒。慢了或取不到就用列表里有的先画，取不到时说一声。 */
async function loadFullRecord(taskId: string): Promise<void> {
  if (loadingFullRecords.has(taskId)) return;
  loadingFullRecords.add(taskId);
  const cursor = archive;
  const slow = window.setTimeout(() => {
    failedFullRecords.add(taskId);
    if (selectedId === taskId) renderDetail();
  }, 300);
  try {
    const client = await getClient();
    const full = await client.getTask(taskId);
    if (cursor === archive) upsert(full);
  } catch (error) {
    failedFullRecords.add(taskId);
    if (mounted && selectedId === taskId) showToast({ message: t("这条任务的完整记录暂时读不了，请稍后再点一次。"), error: true });
    console.debug("[tasks] full record not loaded", error);
  } finally {
    window.clearTimeout(slow);
    loadingFullRecords.delete(taskId);
  }
  if (selectedId === taskId) renderDetail();
}

function activeCount(): number {
  let count = 0;
  for (const id of order) {
    const entry = tasks.get(id);
    if (entry && isTaskActive(entry.task)) count += 1;
  }
  return count;
}

/** 徽标是全局状态（侧栏 + 顶栏右侧药丸），无论任务中心是否正挂载都要保持准确。 */
function updateBadge(): void {
  const count = activeCount();
  setTaskBadge(count);
  setTaskPill({ count });
  // 顶栏模型药丸跟着运行中任务走：交出每个任务冻结的模型和中途换过的连接（model-pill.ts）。
  const running: RunningTaskModels[] = [];
  for (const id of order) {
    const entry = tasks.get(id);
    if (!entry || !isTaskActive(entry.task)) continue;
    const task = entry.task;
    running.push({
      surfaceLabel: () => taskSurfaceLabel(task.surface, task.task_snapshot),
      modelSnapshot: task.model_snapshot,
      liveConnections: task.live_connections,
    });
  }
  // 最早开始的排前面：药丸上的「主模型」不会因为新开一个任务就换掉。
  setRunningTaskModels(running.reverse());
}

/** 任务落在哪个筛选里。进行中优先（已暂停的任务徽章是橙色，但它还没结束，不算需复核）；
 *  需复核 = 列表徽章是橙色；失败 = 出错 / 应用中断，或徽章是红色（一个文件都没生成）。 */
function entryBucket(entry: TaskEntry): "active" | "review" | "failed" | "other" {
  if (isTaskActive(entry.task)) return "active";
  const tone = cardChip(entry).tone;
  if (tone === "warn") return "review";
  if (entry.task.state === "error" || entry.task.state === "interrupted" || tone === "dgr") return "failed";
  return "other";
}

/** 顶栏副标题，只读登记册：有任务在跑时说结果会留在这里；否则数今天发起的任务，
 *  有需复核、失败的把「全部完成」换成各自的条数；今天还没有任务时沿用原来的说明。 */
function topbarSubtitle(): string {
  if (activeCount() > 0) return "";
  const today = new Date().setHours(0, 0, 0, 0) / 1000;
  let total = 0;
  let review = 0;
  let failed = 0;
  for (const id of order) {
    const entry = tasks.get(id);
    if (!entry?.task.created_at || entry.task.created_at < today) continue;
    total += 1;
    const bucket = entryBucket(entry);
    if (bucket === "review") review += 1;
    else if (bucket === "failed") failed += 1;
  }
  if (!total) return "";
  const parts = [t("今天 {0} 个任务", total)];
  if (review) parts.push(t("{0} 个需复核", review));
  if (failed) parts.push(t("{0} 个失败", failed));
  if (!review && !failed) parts.push(t("全部完成"));
  return parts.join(" · ");
}

function refreshTopbarStatus(): void {
  if (!mounted) return;
  const count = activeCount();
  // 没有进行中的任务时不挂芯片：状态词只用就绪 / 进行中 / 已完成 / 需复核 / 失败五个。
  setTopbar({
    title: t("任务"),
    status: count > 0 ? { label: t("{0} 个进行中", count), tone: "run" } : undefined,
    subtitle: topbarSubtitle(),
  });
}

// 细则 3.5（工作包 1.7）：事件流里每来一个进度事件，以前就把整张列表（存满时 200 行）重建一遍。
// 现在同一帧里的事件合并成一次更新；只有一条任务变了时只改那一行，列表整体只在增删任务、
// 排序或筛选结果变化、选中项变化时重画。内部开关：localStorage 里
// translator.task-list-incremental = "0" 退回旧做法（每个事件同步整表重画）。
const INCREMENTAL_LIST_STORAGE_KEY = "translator.task-list-incremental";
let pendingTouchIds = new Set<string>();
let pendingTouchAll = false;
let touchScheduled = false;
let touchTimer: number | null = null;
let touchFrame: number | null = null;
/** 上一次整表重画时列表里的任务（按显示顺序）和当时的选中项，用来判断能不能只改一行。 */
let renderedIds: string[] = [];
let renderedSelectedId: string | null = null;
/** 列表先画这么多行，滚到底部附近再接着画：几千行一次画完要好几秒。 */
const ROWS_PER_CHUNK = 200;
let rowLimit = ROWS_PER_CHUNK;

function growRowsNearEnd(): void {
  // 滚动的是整个左栏（.tk-list），行容器自己和内容一样高。
  if (!rowsEl || !listRootEl?.clientHeight || rowLimit >= renderedIds.length) return;
  if (listRootEl.scrollTop + listRootEl.clientHeight * 3 < listRootEl.scrollHeight) return;
  // 浮现的延迟按行号算，接着画的行排在几百行之后，会空白好几秒：从这里起不再浮现。
  staggerStartedAt = 0;
  rowsEl.classList.remove("stag");
  const from = rowLimit;
  rowLimit += ROWS_PER_CHUNK;
  rowsEl.append(...renderedIds.slice(from, rowLimit).map((id, offset) => renderCard(id, from + offset)));
}

function incrementalListEnabled(): boolean {
  try {
    return window.localStorage.getItem(INCREMENTAL_LIST_STORAGE_KEY) !== "0";
  } catch {
    return true;
  }
}

function touch(taskId?: string): void {
  if (!incrementalListEnabled()) {
    updateBadge();
    refreshTopbarStatus();
    if (!mounted) return;
    renderList();
    if (!taskId || selectedId === taskId) renderDetail();
    return;
  }
  if (taskId) pendingTouchIds.add(taskId);
  else pendingTouchAll = true;
  if (touchScheduled) return;
  touchScheduled = true;
  // 画面下一帧之前统一处理。窗口被藏起来时 requestAnimationFrame 不跑，徽标仍靠定时器兜底跟上。
  if (typeof window.requestAnimationFrame === "function") touchFrame = window.requestAnimationFrame(flushTouches);
  touchTimer = window.setTimeout(flushTouches, 200);
}

function flushTouches(): void {
  if (!touchScheduled) return;
  touchScheduled = false;
  if (touchFrame !== null && typeof window.cancelAnimationFrame === "function") window.cancelAnimationFrame(touchFrame);
  if (touchTimer !== null) window.clearTimeout(touchTimer);
  touchFrame = null;
  touchTimer = null;
  const all = pendingTouchAll;
  const ids = pendingTouchIds;
  pendingTouchAll = false;
  pendingTouchIds = new Set<string>();
  updateBadge();
  refreshTopbarStatus();
  if (!mounted || !rowsEl) return;
  const visible = visibleOrder();
  const sameRows =
    !all &&
    !listStagger &&
    selectedId === renderedSelectedId &&
    visible.length === renderedIds.length &&
    visible.every((id, index) => renderedIds[index] === id);
  if (sameRows) {
    for (const id of ids) {
      const index = visible.indexOf(id);
      if (index >= 0 && index < rowLimit) patchRow(id, index);
    }
  } else {
    renderList();
  }
  if (all || (selectedId !== null && ids.has(selectedId))) renderDetail();
}

/** 只改一行：新画一张卡片，和旧节点比对后原地更新（同 patchKeyedChildren 的规则）。 */
function patchRow(id: string, index: number): void {
  if (!rowsEl) return;
  const old = Array.from(rowsEl.children).find(
    (node) => node instanceof HTMLElement && node.dataset.taskId === id,
  ) as HTMLElement | undefined;
  if (!old) {
    renderList();
    return;
  }
  const fresh = renderCard(id, index);
  if (old.tagName !== fresh.tagName) {
    old.replaceWith(fresh);
    return;
  }
  if (old.outerHTML === fresh.outerHTML) return;
  syncAttributes(old, fresh);
  morphChildren(old, fresh);
}

// ---------------------------------------------------------------------------
// 事件流 / 轮询
// ---------------------------------------------------------------------------

export async function watchTask(taskId: string): Promise<void> {
  const entry = tasks.get(taskId);
  // entry.task.terminal 挡住「当前已知状态是终态」的情况（不管这个终态是服务端事件给的还是
  // 前端自己推断的 interrupted）；streamClosedTaskIds 额外挡住「服务端明确关闭过事件流」这
  // 件事本身——即便某一次巡检快照把 entry.task.terminal 短暂打回 false（旧快照迟到），也不
  // 会对着一条已经关闭的流做无意义重连。两者是 OR 关系，任一命中就不发起连接。
  if (!entry || entry.watcherActive || entry.task.terminal || streamClosedTaskIds.has(taskId)) return;
  entry.watcherActive = true;
  try {
    const client = await getClient();
    entry.lastEventId = await client.streamTask(taskId, (event) => handleEvent(taskId, event), {
      lastEventId: entry.lastEventId,
      onConnectionState: (state) => {
        const live = tasks.get(taskId);
        if (!live) return;
        const wasReconnecting = live.streamState === "reconnecting";
        live.streamState = state;
        touch(taskId);
        if (wasReconnecting && state === "connected") {
          void client.getTask(taskId).then((snapshot) => {
            const refreshed = upsert(snapshot);
            if (refreshed) refreshed.streamState = "connected";
            touch(taskId);
          }).catch(() => undefined);
        }
      },
    });
    const latest = tasks.get(taskId);
    if (latest && !latest.task.terminal) {
      const refreshed = await client.getTask(taskId);
      const revived = upsert(refreshed);
      if (revived) revived.streamState = "connected";
    }
  } catch (error) {
    const latest = tasks.get(taskId);
    if (!latest) return;
    try {
      const client = await getClient();
      const refreshed = await client.getTask(taskId);
      const revived = upsert(refreshed);
      if (revived) revived.streamState = "connected";
      if (revived && !refreshed.terminal) {
        window.setTimeout(() => void watchTask(taskId), 0);
        return;
      }
    } catch {
      latest.task = { ...latest.task, state: "interrupted", terminal: true };
      latest.streamState = "interrupted";
      latest.phaseName = t("翻译服务意外重启或应用异常退出，此任务无法继续。已生成的文件仍保留在输出目录中；如有需要，请重新开始翻译。");
      if (mounted) showToast({ message: t("无法恢复与此任务的连接，已标记为应用中断。"), error: true });
    }
  } finally {
    const latest = tasks.get(taskId);
    if (latest) latest.watcherActive = false;
    touch(taskId);
  }
}

function handleEvent(taskId: string, event: SseEvent): void {
  const entry = tasks.get(taskId);
  if (!entry) return;
  entry.lastEventId = Math.max(entry.lastEventId, event.id);
  const data = event.data;
  if (event.type === "progress") {
    entry.phaseName = text(data.phase_name) || t("正在处理");
    entry.stepDone = num(data.step_done);
    entry.stepTotal = num(data.step_total);
    const overall = Number(data.overall_percent);
    if (Number.isFinite(overall)) entry.overallPercent = Math.min(100, Math.max(0, overall));
  }
  if (event.type === "status") {
    // 后端的 phase_desc 带着「状态：」前缀和「[阶段 2/3]」「[收尾中]」标记（工作区那边同样剥掉了），
    // 卡片副标题前面已经有状态词，不剥就成了「已暂停提交 · 状态：已暂停提交，等待……」。
    entry.phaseName = text(data.phase_desc, entry.phaseName)
      .replace(/^\s*状态[:：]\s*/, "") // i18n-ignore 对后端原文判断
      .replace(/^\s*\[(?:阶段\s*\d+\s*\/\s*\d+|收尾中)\]\s*/, ""); // i18n-ignore 对后端原文判断
  }
  if (event.type === "file_progress") {
    const current = new Map((entry.task.file_progress?.files ?? []).map((item) => [item.file_id, item]));
    const merged = reduceFileProgress(current, data as unknown as FileProgress);
    entry.task = { ...entry.task, file_progress: { revision: Math.max(entry.task.file_progress?.revision ?? 0, num(data.revision)), files: [...merged.values()] } };
  }
  if (event.type === "connection_switch") {
    // 任务中途换到了另一条连接：记下这个用途现在实际在用的连接和模型（顶栏药丸据此标橙）。
    const role = text(data.role);
    if (role) {
      entry.task = {
        ...entry.task,
        live_connections: {
          ...(entry.task.live_connections ?? {}),
          [role]: { connection_id: text(data.connection_id), connection_label: text(data.connection_label), model: text(data.model) },
        },
      };
    }
  }
  if (event.type === "stopping") entry.task = { ...entry.task, state: "stopping" };
  if (event.type === "paused") {
    entry.task = { ...entry.task, state: "paused" };
    entry.phaseName = t("已暂停，不再开始新的页面");
  }
  if (event.type === "resumed") {
    entry.task = { ...entry.task, state: "running" };
    entry.phaseName = t("正在继续提交页面");
  }
  if (TERMINAL_STATES.includes(event.type)) {
    entry.task = { ...entry.task, state: event.type as TaskStatus["state"], terminal: true, result: data };
    // 服务端亲口给的终态事件：这条流服务端已经关闭，任何后续快照都不该再让 watchTask 重连。
    streamClosedTaskIds.add(taskId);
    if (mounted) {
      const label = taskSurfaceLabel(entry.task.surface, entry.task.task_snapshot);
      showToast({
        message: event.type === "done" || event.type === "completed_with_issues" ? t("{0} 任务已完成。", label) : tx(text(data.message)) || t("任务未完成。"),
        error: event.type === "error" || event.type === "stopped" || event.type === "interrupted",
      });
    }
  }
  touch(taskId);
}

/** 这次巡检带回来的任务各自的成像，用来找出到底哪几条变了。别的任务巡检不碰，不用比：
 *  历史不限条数，每 4 秒把几千条都比一遍会卡。 */
function entrySignatures(ids: string[]): Map<string, string | undefined> {
  return new Map(ids.map((id) => [id, JSON.stringify(tasks.get(id))]));
}

async function refreshRegistry(): Promise<void> {
  try {
    const client = await getClient();
    const cursor = archive;
    const payload = await client.listTasks();
    if (cursor !== archive) return; // 途中清空过任务记录，这份是旧成像
    const combined = [...(Array.isArray(payload.active) ? payload.active : []), ...(Array.isArray(payload.recent) ? payload.recent : [])];
    const ids = combined.map((task) => task.task_id);
    const beforeEntries = entrySignatures(ids);
    const selectedBefore = selectedId;
    for (const task of combined) {
      // upsert 返回 null 表示这条记录已经被用户删掉（墓碑命中），这次快照只是在途的旧成像，
      // 不能让它复活，更不能给它挂事件流监听。
      if (!upsert(task)) continue;
      if (isTaskActive(task)) void watchTask(task.task_id);
    }
    // 只能选当前筛选下看得见的任务。用 order[0]（全量顺序）的话，「活动」筛选或搜索下删掉
    // 最后一条记录、列表进入空态之后，12 秒后的这次巡检会把选中项挪到一条看不见的任务上：
    // 左边列表空空如也，右边详情却显示着另一条任务的内容。
    if (!selectedId) selectedId = visibleOrder()[0] ?? null;
    // 快照跟上次一模一样就不重建列表和详情：整块重建会打断悬停、选中的文字和正在播的动画。
    const afterEntries = entrySignatures(ids);
    const changed = ids.filter((id) => afterEntries.get(id) !== beforeEntries.get(id));
    if (selectedId === selectedBefore && !changed.length) return;
    // 只有某几条任务变了（运行中的那条进度在走）：逐条交给 touch，列表只改这几行；
    // 选中项变了才整表重画（新冒出来的任务会让 flushTouches 自己改走整表）。
    if (selectedId !== selectedBefore || !incrementalListEnabled()) {
      touch();
      return;
    }
    for (const id of changed) touch(id);
  } catch {
    // sidecar 尚未就绪或临时不可达；下一次巡检自然会重试，这里不打扰用户。
  }
}

/** 工作台刚 POST 出一个任务时调用。
 *  在这之前，新任务要等下一次巡检才进得了登记册：前台轮询 4 秒、只在任务中心挂载时跑，
 *  后台巡检 12 秒。用户在工作台点了「开始」立刻切到任务中心，看到的是一份还没有这条任务
 *  的列表，侧栏徽标也还是旧数字——像是没提交成功。这里直接把返回的任务塞进登记册并挂上
 *  事件流，徽标和列表同一帧就对。 */
export function focusTask(task: TaskStatus): void {
  if (!upsert(task)) return;
  selectedId = task.task_id;
  if (isTaskActive(task)) void watchTask(task.task_id);
  touch(task.task_id);
}

export function noteTaskStarted(task: TaskStatus): void {
  if (!upsert(task)) return;
  if (isTaskActive(task)) void watchTask(task.task_id);
  touch(task.task_id);
}

let backgroundStarted = false;

/** 后台巡检：应用启动时立即开始（模块被 app.ts 顶层 import 时触发），
 *  与任务中心视图是否挂载无关——这样徽标在其它视图上也能保持准确。 */
function ensureBackgroundLoop(): void {
  if (backgroundStarted) return;
  backgroundStarted = true;
  void refreshRegistry();
  window.setInterval(() => void refreshRegistry(), 12_000);
}
ensureBackgroundLoop();

// ---------------------------------------------------------------------------
// 任务操作（停止 / PDF 暂停恢复 / 打开本地文件 / 复制路径）
// ---------------------------------------------------------------------------

// 列表快照最多滞后 12 秒（后台巡检）/ 4 秒（前台轮询），按钮的可见状态可能已经过期：
// 用户点「继续翻译」时任务其实已经在后端跑到终态，POST 落地为 422。这里必须接住失败并
// 提示用户，而不是让 unhandled rejection 悄悄吞掉——按钮看着没反应，用户会以为点空了。
async function stopTask(taskId: string): Promise<void> {
  const entry = tasks.get(taskId);
  if (!entry) return;
  try {
    const client = await getClient();
    entry.task = await client.request<TaskStatus>(`/api/tasks/${taskId}/stop`, { method: "POST" });
    touch(taskId);
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("停止任务失败。")), error: true });
  }
}

/** 暂停/继续：PDF（暂停提交新页面）和 CAD（不再发出新的一批翻译请求）都支持。 */
const PAUSABLE_SURFACES = new Set<TaskSurface>(["pdf", "cad"]);

/** 运行时注册的类型能不能暂停看描述符。 */
function isPausableSurface(surface: TaskSurface): boolean {
  if (isExtSurface(surface)) return Boolean(surfaceDescriptor(surface)?.capabilities.can_pause);
  return PAUSABLE_SURFACES.has(surface);
}

async function pauseTask(taskId: string): Promise<void> {
  const entry = tasks.get(taskId);
  if (!entry || !isPausableSurface(entry.task.surface)) return;
  try {
    const client = await getClient();
    entry.task = await client.request<TaskStatus>(`/api/tasks/${taskId}/pause`, { method: "POST" });
    touch(taskId);
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("暂停失败。")), error: true });
  }
}

async function resumeTask(taskId: string): Promise<void> {
  const entry = tasks.get(taskId);
  if (!entry || !isPausableSurface(entry.task.surface)) return;
  try {
    const client = await getClient();
    entry.task = await client.request<TaskStatus>(`/api/tasks/${taskId}/resume`, { method: "POST" });
    touch(taskId);
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("继续任务失败。")), error: true });
  }
}

// 不能用 window.confirm：桌面版里 plugin-dialog 把它换成了异步函数，返回的 Promise 恒为真，等于没问。
function confirmEndPausedPdfTask(taskId: string): void {
  openModal({
    tone: "warn",
    icon: "warn",
    title: t("结束任务"),
    body: [t("结束后将不再翻译剩余页面，已完成的页面和报告将保留。确定要结束此任务吗？")],
    actions: [
      { label: t("取消"), variant: "default" },
      { label: t("结束任务"), variant: "danger-solid", onClick: () => endPausedPdfTask(taskId) },
    ],
  });
}

async function endPausedPdfTask(taskId: string): Promise<void> {
  const entry = tasks.get(taskId);
  if (!entry || entry.task.surface !== "pdf") return;
  try {
    const client = await getClient();
    entry.task = await client.request<TaskStatus>(`/api/tasks/${taskId}/end-paused`, { method: "POST" });
    touch(taskId);
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("无法结束任务，请重试。")), error: true });
  }
}

async function openTaskLocalFile(path: string, reveal: boolean): Promise<void> {
  if (!path.trim()) return;
  try {
    await invoke("open_local_path", { path, reveal });
  } catch (error) {
    showToast({ message: t("无法打开：{0}", error instanceof Error ? error.message : String(error)), error: true });
  }
}

const noDiagnosticText = (): string => t("该任务没有诊断记录（可能由早期版本运行，或已被自动清理），无可导出的内容。");

/** 每个终态任务有没有诊断记录。没问过就不在表里；"pending" 表示正在问。
 *  任务结束时后端都会写一份；更早版本跑的任务、或者超出保留上限被清掉的，就没有。
 *  以前这种情况「导出诊断」照样能点，点了弹一条红色报错 toast。 */
const diagnosticAvailability = new Map<string, boolean | "pending">();

function ensureDiagnosticAvailability(taskId: string): void {
  if (diagnosticAvailability.has(taskId)) return;
  diagnosticAvailability.set(taskId, "pending");
  void getClient()
    .then((client) => client.request<{ available?: boolean }>(`/api/diagnostics/task/${encodeURIComponent(taskId)}`))
    .then((payload) => diagnosticAvailability.set(taskId, payload.available === true))
    // 问不到就按能导出处理，交给导出时的结果说话，不能因为一次查询失败把按钮锁死。
    .catch(() => diagnosticAvailability.set(taskId, true))
    .finally(() => {
      if (mounted && selectedId === taskId) renderDetail();
    });
}

async function exportTaskDiagnostic(taskId: string): Promise<void> {
  try {
    const client = await getClient();
    const saved = await client.saveBinaryDownload(
      `/api/diagnostics/task/${encodeURIComponent(taskId)}.zip`,
      `translator-diagnostic-${taskId.slice(0, 8)}.zip`,
    );
    if (!saved) return; // 用户在保存框里取消：静默返回，不弹任何提示
    showToast({ message: t("诊断包已保存到：{0}", saved) });
  } catch (error) {
    // 按后端原话判断（ApiError.message 已经翻成界面语言），显示时再 tx()。
    const message = error instanceof ApiError ? error.rawMessage : error instanceof Error ? error.message : String(error);
    // 诊断记录在详情打开之后被清理掉了：同样是正常情况，换成普通提示并把按钮置灰。
    if (message.includes("没有诊断记录")) { // i18n-ignore 对后端原文判断
      diagnosticAvailability.set(taskId, false);
      if (mounted && selectedId === taskId) renderDetail();
      showToast({ message: noDiagnosticText() });
      return;
    }
    showToast({ message: t("导出诊断失败：{0}", tx(message)), error: true });
  }
}

async function copyTaskPath(path: string, link: HTMLElement): Promise<void> {
  const trimmed = path.trim();
  if (!trimmed) return;
  // WKWebView 在窗口失焦（比如系统保存对话框正开着）时会拒绝写剪贴板，Promise 直接 reject；
  // 之前这里没有 catch，失败是彻底静默的——按钮点了，用户以为复制成功，其实什么都没发生。
  // 这里兜住失败并把路径本身放进提示文案，让用户至少能从提示里手动选中复制。
  try {
    if (!navigator.clipboard?.writeText) throw new Error(t("当前环境不支持写入剪贴板"));
    await navigator.clipboard.writeText(trimmed);
    flashCopied(link);
  } catch {
    showToast({ message: t("复制失败，请手动复制：{0}", trimmed), error: true });
  }
}

function confirmStopTask(taskId: string, surface: string): void {
  openModal({
    tone: "warn",
    icon: "warn",
    title: t("停止当前任务？"),
    body: [stopConfirmBody(surface)],
    actions: [
      { label: t("继续执行"), variant: "default", dismiss: true },
      { label: t("停止"), variant: "danger-solid", onClick: () => stopTask(taskId) },
    ],
  });
}

function confirmDeleteTask(taskId: string): void {
  openModal({
    tone: "warn",
    icon: "trash",
    title: t("删除这条任务记录？"),
    body: [t("仅移除这条任务记录。已生成的译文、报告和诊断包将保留在原处，不会被删除。")],
    actions: [
      { label: t("取消"), variant: "default" },
      { label: t("删除记录"), variant: "danger-solid", onClick: () => void deleteTaskRecord(taskId) },
    ],
  });
}

async function deleteTaskRecord(taskId: string): Promise<void> {
  try {
    const client = await getClient();
    await client.request(`/api/tasks/${encodeURIComponent(taskId)}`, { method: "DELETE" });
  } catch (error) {
    showToast({ message: t("删除失败：{0}", error instanceof Error ? error.message : String(error)), error: true });
    return;
  }
  // 只有终态任务能删（后端 409 挡住运行中的），所以这里没有事件流要收——
  // watchTask() 对 terminal 任务直接返回，不会有 watcher 把记录 upsert 回来。
  // 但轮询快照可能是 DELETE 之前成的像，所以还要立个墓碑（见 deletedTaskIds）。
  forgetReviewDrafts(taskId);
  deletedTaskIds.add(taskId);
  tasks.delete(taskId);
  order = order.filter((id) => id !== taskId);
  // 选中项要落在「当前筛选下看得见」的任务上：order 是全量顺序，删完直接取 order[0]
  // 会在「活动」筛选下选中一条已完成的任务——左边列表没有高亮项，右边详情却换了内容。
  if (selectedId === taskId) selectedId = visibleOrder()[0] ?? null;
  renderList();
  renderDetail();
  showToast({ message: t("记录已删除；输出文件未受影响。") });
}

// ---------------------------------------------------------------------------
// 渲染
// ---------------------------------------------------------------------------

/** 「全部」本来就按时间倒序排（运行中的置顶），原先第三个「最近结果」只是把运行中的
 *  去掉，和「全部」几乎一样，已删除；找某条任务改用旁边的搜索框。 */
const FILTERS: Array<[TaskFilter, string]> = localized(() => ([
  ["all", t("全部")],
  ["active", t("进行中")],
  ["review", t("需复核")],
  ["failed", t("失败")],
]));

/** 卡片排序用的时间戳。优先用 created_at（用户发起这批任务的时刻）——用户在列表里
 *  找任务，脑子里记的是「我什么时候开始跑的」，不是「它最后一次状态变更是什么时候」；
 *  按 updated_at 排会让一个老任务因为刚被重试/续跑过就跳到最上面，顺序变得不可预期。
 *  created_at 理论上创建任务时必写，但这里仍然兜底 updated_at：万一某条记录的 created_at
 *  缺失（老数据或后端异常），也不能让它排序位置变得随机——退而求其次用 updated_at，
 *  两个都没有才当作 0（沉到最后）。 */
function taskSortTime(task: TaskStatus): number {
  return task.created_at ?? task.updated_at ?? 0;
}

/** 列表排序：运行中的任务永远置顶（不看时间——用户此刻最关心的是正在跑的任务，
 *  哪怕它是三天前发起的），已完成的任务按发起时间倒序排在后面，最新的在最上面。
 *  之前这里没有任何排序：`order` 只是 upsert() 每次把被刷新到的任务塞到数组最前面，
 *  多次轮询下来顺序完全取决于「最后一次巡检里后端把这条任务放在第几个」，跟时间无关，
 *  实测下来就成了越旧的任务越靠上。
 *  时间相同时必须返回 0（而不是任由减法产生的 NaN/未定义结果），Array.sort 在现代引擎
 *  里是稳定排序，返回 0 才能保证同一时刻创建的两条任务每次渲染顺序都一样，不会跳来跳去。 */
function compareTaskOrder(a: TaskStatus, b: TaskStatus): number {
  const activeRank = Number(isTaskActive(b)) - Number(isTaskActive(a));
  if (activeRank !== 0) return activeRank;
  const at = taskSortTime(a);
  const bt = taskSortTime(b);
  if (at === bt) return 0;
  return bt - at;
}

function normalizeSearch(value: string): string {
  return value.normalize("NFKC").toLocaleLowerCase().replace(/\s+/g, " ").trim();
}

/** 搜索按卡片上看得见的字：文件名（含「等 N 个文件」的完整来源）、类型、状态徽章和副标题。
 *  多个词用空格隔开时要全部命中（「CAD 需复核」= 需复核的 CAD 任务）。 */
function matchesSearch(entry: TaskEntry): boolean {
  const words = normalizeSearch(searchQuery).split(" ").filter(Boolean);
  if (!words.length) return true;
  const { haystack } = rowFacts(entry);
  return words.every((word) => haystack.includes(word));
}

type RowFacts = { key: string; bucket: ReturnType<typeof entryBucket>; haystack: string };
const rowFactsCache = new WeakMap<TaskStatus, RowFacts>();

/** 一行落在哪个筛选里、能被哪些字搜到。算一次要翻完整份结果，已结束的任务记下来：内容变了
 *  就是新的 task 对象，界面语言、日期（「昨天」）、扩展名称变了键就不同。 */
function rowFacts(entry: TaskEntry): RowFacts {
  const key = [localeTag(), new Date().toDateString(), surfaceDescriptors().length, entry.streamState].join("|");
  const cached = isTaskActive(entry.task) ? undefined : rowFactsCache.get(entry.task);
  if (cached?.key === key) return cached;
  const facts = { key, bucket: entryBucket(entry), haystack: searchText(entry) };
  rowFactsCache.set(entry.task, facts);
  return facts;
}

function searchText(entry: TaskEntry): string {
  return normalizeSearch([
    cardTitle(entry.task),
    tx(text(entry.task.source_label)),
    taskSurfaceLabel(entry.task.surface, entry.task.task_snapshot),
    cardChip(entry).label,
    // 运行中的徽章只说「进行中」，具体状态词（翻译中、已暂停）在副标题里；已结束的任务只认
    // 徽章上写的字，免得搜「有问题」搜出一排徽章写着「已完成」的卡片。
    isTaskActive(entry.task) ? taskStateMeta(entry.task, entry.streamState).label : "",
    cardSubtitle(entry),
  ].join(" "));
}

function visibleOrder(): string[] {
  return order
    .filter((id) => {
      const entry = tasks.get(id);
      if (!entry) return false;
      if (filter !== "all" && rowFacts(entry).bucket !== filter) return false;
      return matchesSearch(entry);
    })
    .sort((idA, idB) => compareTaskOrder(tasks.get(idA)!.task, tasks.get(idB)!.task));
}

/**
 * completed_with_issues 这一个状态的统一措辞：一律「需复核」，数得出条数就带上条数。
 * 之前列表卡片有条目时说「需复核 11」、没条目时说「完成但有问题」，详情页又说
 * 「完成但有问题 · 需复核 11」——同一个状态在三处三种说法，用户没法判断是不是三件事。
 *
 * 数字只认一个来源：能列出定位清单时就数清单里的位置（reviewRows 已按位置合并，
 * 同一段的两条判定算一处），列不出来才退回后端的 `review` 段。徽章上的数字必须能和
 * 下面那张表一行一行对上——数字 5、表里 3 行，用户会以为界面漏了内容。
 * 唯一的例外是关掉「标记需复核内容」的 Excel 任务：公式项有位置，其余标记没有，后端用
 * `review.unlocated_count` 给出后者的个数，这里加上，表下面照旧说明它们为什么没有位置。
 *
 * 退回后端时也不能直接用 `review.total_count`：Word 的 review_items 里混着
 * severity=resolved 的条目（首次没出译文、严格重试已经把译文补回来了，用户不用管），
 * 把它们算进「需复核 N」，徽章说 8 处待办、点进去 8 行全是绿色「已自动处理」。
 * 所以 Word 只数 needs_review 桶。Excel 的 counts 按 category 分桶、没有 severity 概念，
 * 它写进 review_positions 的每一格本来就是复核标记，仍取总数。
 */
function reviewCount(task: TaskStatus): number | null {
  const rows = reviewPlaces(reviewRows(task));
  if (rows.length) return rows.filter((row) => row.needsReview).length + unlocatedReviewCount(task);
  const result = record(task.result);
  const review = record(result.review);
  const counts = record(review.counts);
  // severity 分桶（Word）认这两个键；只要出现过其中之一，总数就不是「待办数」。
  if ("needs_review" in counts || "resolved" in counts || "info" in counts) {
    return firstNumber(counts, ["needs_review"]) ?? 0;
  }
  const merged = { ...result, ...record(result.summary), ...record(result.kpi) };
  return (
    firstNumber(review, ["total_count"]) ??
    firstNumber(merged, ["review_count", "review_items_count", "review_total", "review_text_count"])
  );
}

/** 一句话汇总 → 它说的那些格子在清单里的类别（core/task_runner.py、rules_task.py 的 _retype_marks）。 */
const SUMMARY_MARKS: Record<string, string> = {
  key_info: "key_info",
  language_retried: "language_retried",
  language_retried_key_info: "language_retried_key_info",
  post_write_untranslated: "post_write_untranslated",
  api_unavailable: "unresolved",
  model_review_draft: "unresolved",
  quality_filter_reset: "unresolved",
  rate_limited_partial: "unresolved",
  residual_source_language: "unresolved",
  suspected_source_language_mismatch: "unresolved",
};

/** 清单里真正的位置：Excel 的汇总行（原因写在这一行）说的就是下面已经列出来的格子，再算一处就多了。 */
function reviewPlaces(rows: ReviewRow[]): ReviewRow[] {
  const marked = new Set(rows.filter((row) => row.location).map((row) => row.issueCode));
  return rows.filter((row) => row.location || !marked.has(SUMMARY_MARKS[row.issueCode] ?? ""));
}

/** 不在清单里、只有个数的复核标记（core/task_runner.py，只在同时有公式项时才有）。 */
function unlocatedReviewCount(task: TaskStatus): number {
  return num(record(record(task.result).review).unlocated_count);
}

/**
 * 终态徽章。「没生成任何文件」永远排在「需复核」前面：上游全程 503 的那次 PDF 任务
 * 收在 completed_with_issues，列表里三张卡全写着「需复核」，而输出目录里一个译文 PDF
 * 都没有——用户以为有东西可看，点进去只有报告。有文件没生成时也先说这件事，
 * 它决定用户下一步要不要重跑。
 */
function reviewChip(task: TaskStatus): { label: string; tone: ChipTone } | null {
  // 停止 / 出错 / 应用中断这三种终态，状态词本身就是用户最需要的一句话（「已停止」
  // 比「没有生成文件」更能解释为什么没有东西），交回 taskStateMeta。
  if (task.state !== "done" && task.state !== "completed_with_issues") return null;
  const { produced, failed, total } = producedCounts(task);
  if (total > 0 && produced === 0) return { label: t("没有生成文件"), tone: "dgr" };
  if (failed > 0) return { label: t("{0} 个文件未生成", failed), tone: "dgr" };
  if (task.state !== "completed_with_issues") return null;
  const count = reviewCount(task);
  if (count !== null && count > 0) return { label: t("需复核 {0}", count), tone: "warn" };
  // 后端只要给出任何一条 issue，任务状态就是 completed_with_issues，徽章过去一律写
  // 「需复核」——包括那些一条待办都没有、只有自动目录提示或已自动处理条目的任务。
  // 待办为 0 时不许再用 warn 说话：有提示就说提示，什么都没有就交回状态词（已完成）。
  const info = reviewRows(task).filter((row) => row.severity === "info").length;
  if (info > 0) return { label: t("提示 {0}", info), tone: "tint" };
  // 只剩已自动处理的条目：交回 taskStateMeta 会说「完成但有问题」，同样是在报一件
  // 用户不用管的事。这里直接说完成，条目本身在下面的定位清单里照列。
  return { label: t("已完成"), tone: "ok" };
}

function initialOverallPercent(task: TaskStatus): number | null {
  const overall = Number(record(task.progress).overall_percent);
  return Number.isFinite(overall) ? Math.min(100, Math.max(0, overall)) : null;
}

function entryPercent(entry: TaskEntry): number | null {
  if (entry.overallPercent !== null) return Math.round(entry.overallPercent);
  return entry.stepTotal > 0 ? Math.round((entry.stepDone / entry.stepTotal) * 100) : null;
}

/** 运行中的状态（准备、翻译、收尾）在徽章上一律说「进行中」，百分比挪到副标题末尾；
 *  暂停、停止途中沿用状态词——那是用户自己按的，要看得出来。已结束的任务返回 null。 */
function activeChip(task: TaskStatus, streamState?: StreamState): { label: string; tone: ChipTone; run: boolean } | null {
  if (!isTaskActive(task)) return null;
  if (task.state === "running" || task.state === "preflight" || task.state === "finalizing") {
    return { label: t("进行中"), tone: "tint", run: true };
  }
  return { ...taskStateMeta(task, streamState), tone: "tint", run: false };
}

function cardChip(entry: TaskEntry): { label: string; tone: ChipTone } {
  const active = activeChip(entry.task, entry.streamState);
  if (active) return { label: active.label, tone: active.tone };
  return reviewChip(entry.task) ?? taskStateMeta(entry.task, entry.streamState);
}

/** source_label 是「首个文件名 等 N 个文件」（api/task_manager._selected_files_label）。
 *  卡片标题只放文件名，个数挪到副标题：标题原来是「PDF · 施工说明_三页.pdf 等 3 个文件」，
 *  340px 的卡片里一截断成「PDF · 施工说明_三页.pdf 等 3 …」，文件名和个数都看不全。 */
function splitSourceLabel(label: string): { name: string; fileCount: number | null } {
  const match = /^(.*\S)\s+等\s*(\d+)\s*个文件$/.exec(label.trim());  // i18n-ignore 解析后端原文
  return match ? { name: match[1], fileCount: Number(match[2]) } : { name: label.trim(), fileCount: null };
}

/** 卡片标题。翻译任务只放文件名（类型看图标、副标题开头也写着）；记忆库清洗的
 *  source_label 是「语言对 …」，单看不知道是什么任务，保留类型前缀。 */
function cardTitle(task: TaskStatus): string {
  const fallback = t("任务 {0}", task.task_id.slice(0, 8));
  const label = text(task.source_label);
  if (!isWorkspaceSurface(task.surface)) return `${taskSurfaceLabel(task.surface, task.task_snapshot)} · ${tx(label) || fallback}`;
  return splitSourceLabel(label).name || fallback;
}

function cardSubtitle(entry: TaskEntry): string {
  const meta = taskStateMeta(entry.task, entry.streamState);
  const isWorkspaceTask = isWorkspaceSurface(entry.task.surface);
  const surfaceLabel = isWorkspaceTask ? taskSurfaceLabel(entry.task.surface, entry.task.task_snapshot) : "";
  const labelCount = splitSourceLabel(text(entry.task.source_label)).fileCount;
  if (isTaskActive(entry.task)) {
    const phase = tx(entry.phaseName) || t("正在准备任务");
    // 阶段说明本身就以状态词开头时（「已暂停提交，等待继续……」）不再重复一遍。
    const lead = phase.startsWith(meta.label) ? phase : `${meta.label} · ${phase}`;
    return [surfaceLabel, labelCount ? t("{0} 个文件", labelCount) : "", lead, t("{0} 开始", formatClock(entry.task.created_at))]
      .filter(Boolean)
      .join(" · ");
  }
  // 逐文件结果优先于 KPI 计数：KPI 那几个键各 surface 名字不同，取不到就会退回状态词，
  // 而 file_results 三个 surface 都有。
  const { produced, total } = producedCounts(entry.task);
  const successCount =
    total > 0
      ? produced
      : firstNumber(record({ ...record(entry.task.result), ...record(record(entry.task.result).summary) }), [
          "success_count",
          "completed_count",
          "successful_files",
        ]);
  const fileCount = total > 0 ? total : labelCount;
  const countText = fileCount && fileCount > 1 ? t("共 {0} 个文件", fileCount) : "";
  // 右边徽章已经说了的话（「没有生成文件」、状态词）副标题不再重复一遍，改说徽章没说的：
  // 一共几个文件、生成了几个。
  const chipLabel = cardChip(entry).label;
  let detail: string;
  if (successCount === null) detail = countText;
  else if (successCount === 0) detail = chipLabel === t("没有生成文件") ? countText : t("没有生成文件");
  else if (fileCount && fileCount > successCount) detail = t("已生成 {0} / {1} 个文件", successCount, fileCount);
  else detail = t("已生成 {0} 个文件", successCount);
  return [surfaceLabel, detail, formatDay(entry.task.updated_at ?? entry.task.created_at)].filter(Boolean).join(" · ");
}

/** 任务在列表上的那个状态徽章。任务中心之外凡是要说「这个任务怎么样了」的地方（入口页
 *  「最近」、⌘K、反馈页任务列表）都从这里取，不要直接拿 taskStateWord(task.state)：
 *  后端只要有一条结果项就记成 completed_with_issues，只看 state 会把零待办、只有提示的
 *  任务说成「完成但有问题」，而任务中心对同一个任务写着「已完成」。 */
export function taskStatusChip(task: TaskStatus): { label: string; tone: ChipTone } {
  const active = activeChip(task);
  return active ? { label: active.label, tone: active.tone } : (reviewChip(task) ?? taskStateMeta(task));
}

/** 「翻译」入口页的「最近」一行：图标、标题、类型 · 时间、状态徽章，和任务中心卡片同一套说法。 */
export function taskRowSummary(task: TaskStatus): { icon: IconName; title: string; meta: string; chip: { label: string; tone: ChipTone } } {
  const chip = taskStatusChip(task);
  return {
    icon: surfaceIcon(task.surface),
    title: cardTitle(task),
    meta: [taskSurfaceLabel(task.surface, task.task_snapshot), formatDay(task.updated_at ?? task.created_at)].filter(Boolean).join(" · "),
    chip,
  };
}

function renderCard(id: string, index: number): HTMLButtonElement {
  const entry = tasks.get(id)!;
  const card = document.createElement("button");
  card.type = "button";
  card.className = id === selectedId ? "tk-row on" : "tk-row";
  card.dataset.taskId = id;
  card.style.setProperty("--i", String(index));
  card.addEventListener("click", () => {
    const changed = [selectedId, id];
    selectedId = id;
    failedFullRecords.delete(id);
    // 只改换了选中状态的两行；滚到很后面时整列重画会卡。
    renderedSelectedId = id;
    for (const each of changed) {
      const at = each === null ? -1 : renderedIds.indexOf(each);
      if (at >= 0 && at < rowLimit) patchRow(each!, at);
    }
    renderDetail();
  });

  const r1 = document.createElement("div");
  r1.className = "r1";
  const ic = icon(surfaceIcon(entry.task.surface), { size: "sm" });
  r1.append(ic);
  // 标题挂在独立的 .ttl 上（不是裸文本节点）才能省略号截断：source_label 现在是文件名，
  // 下划线连写的长英文名是不可断 token，直接铺出去会把状态徽章顶出列表宽度，
  // 用户看不见这条任务到底成没成。完整名字放 title，悬停可看全。
  const titleText = cardTitle(entry.task);
  const titleEl = document.createElement("span");
  titleEl.className = `ttl ${FIT_CLIP}`;
  titleEl.textContent = titleText;
  // 悬停时给出完整来源说明（含「等 N 个文件」）。
  titleEl.title = tx(text(entry.task.source_label, titleText));
  r1.append(titleEl);
  const active = activeChip(entry.task, entry.streamState);
  const chipInfo = cardChip(entry);
  const chip = createChip({ label: chipInfo.label, tone: chipInfo.tone, className: active?.run ? "run" : undefined });
  if (active?.run) {
    const led = document.createElement("span");
    led.className = "led";
    chip.prepend(led);
  }
  r1.append(chip);
  card.append(r1);

  // 百分比不再写进徽章，跟在副标题末尾。
  const percent = entryPercent(entry);
  const showProgress = isTaskActive(entry.task) && percent !== null;
  const r2 = document.createElement("div");
  r2.className = "r2";
  r2.textContent = showProgress ? `${cardSubtitle(entry)} · ${percent}%` : cardSubtitle(entry);
  card.append(r2);

  if (showProgress) card.append(createProgressBar({ percent: percent! }).root);
  return card;
}

function renderList(): void {
  if (!rowsEl) return;
  const ids = visibleOrder();
  renderedIds = ids;
  renderedSelectedId = selectedId;
  const now = performance.now();
  // 进页、切筛选、搜索：整列重建，从头错落浮现。其余重画（4 秒巡检、事件流）沿用原来的行节点，
  // 只改变了的内容；浮现还没播完的行接着播，新冒出来的一行自己浮上来。
  if (listStagger) {
    staggerStartedAt = now;
    rowLimit = ROWS_PER_CHUNK;
    clearElement(rowsEl);
  }
  listStagger = false;
  // 浮现总时长 = 最后一行的延迟 + 一段 --t-slow（420ms）。
  const elapsed = now - staggerStartedAt;
  const staggering = staggerStartedAt > 0 && elapsed < Math.min(ids.length, rowLimit) * 28 + 420 && motionAllowed();
  rowsEl.classList.toggle("stag", staggering);
  if (!staggering) staggerStartedAt = 0;
  if (!ids.length) clearElement(rowsEl);
  if (!ids.length && normalizeSearch(searchQuery)) {
    const empty = createEmptyState({
      title: t("没有符合条件的任务"),
      description: archive.failed ? t("较早的任务记录暂时读不了，稍后会自动重试。") : t("请尝试其他关键词，或清空搜索框。"),
      icon: "search",
    });
    empty.style.flex = "1";
    rowsEl.append(empty);
    return;
  }
  if (!ids.length) {
    // 选了某个筛选却一条都没有，跟「还没有任何任务」不是一回事。
    const empty = filter !== "all" && order.length
      ? createEmptyState({ title: t("没有符合条件的任务"), icon: "tasks" })
      : createEmptyState({
          title: t("当前没有可显示的任务"),
          icon: "tasks",
        });
    empty.style.flex = "1";
    rowsEl.append(empty);
    return;
  }
  // 行上的点击只认任务 id，旧行节点可以原地沿用（见 patchKeyedChildren）。
  patchKeyedChildren(rowsEl, ids.slice(0, rowLimit).map((id, index) => renderCard(id, index)), (node) => node.dataset.taskId);
  growRowsNearEnd(); // 已经停在底部时新来的旧任务也要接着画
}

function buildActionButton(reference: { label: string; path: string; reveal: boolean }): HTMLButtonElement {
  return createButton({
    label: reference.label,
    icon: "folder",
    size: "mini",
    onClick: () => void openTaskLocalFile(reference.path, reference.reveal),
  });
}

// ── 复核译文：标题行（吸顶）+ 打开编辑页 ───────────────────────────

const REVIEW_EDIT_SURFACES = new Set<string>(["word", "excel", "cad", "pdf"]);

onReviewRewriteComplete((taskId) => {
  if (!tasks.has(taskId)) return;
  void refreshReviewEditSummary(taskId);
  void refreshTask(taskId);
});

/** 结束的任务第一次显示详情时问一次后端；问到之前不画按钮（不让按钮一闪而过）。 */
function reviewEditSummary(task: TaskStatus): ReviewEditSummary | null {
  if (!task.terminal || !(REVIEW_EDIT_SURFACES.has(task.surface) || isExtSurface(task.surface))) return null;
  const cached = reviewEditSummaries.get(task.task_id);
  if ((!cached || reviewEditStale.has(task.task_id)) && !reviewEditRetry.waiting(task.task_id)) {
    void refreshReviewEditSummary(task.task_id);
  }
  return cached ?? null;
}

/** 返回这次有没有读到。没读到时留着上次的摘要，不当成「打不开」记下来。 */
async function refreshReviewEditSummary(taskId: string): Promise<boolean> {
  if (reviewEditLoading.has(taskId)) return false;
  reviewEditLoading.add(taskId);
  let latest: ReviewEditSummary | null = null;
  try {
    const client = await getClient();
    latest = await client.getReviewEditSummary(taskId);
    reviewEditSummaries.set(taskId, latest);
  } catch (error) {
    console.debug("[review-edit] summary unavailable", error);
    if (isSummaryUnsupported(error)) {
      latest = { available: false };
      reviewEditSummaries.set(taskId, latest);
    }
  } finally {
    reviewEditLoading.delete(taskId);
  }
  if (latest) {
    reviewEditRetry.succeeded(taskId);
    reviewEditStale.delete(taskId);
  } else {
    reviewEditRetry.failed(taskId, () => {
      if (reviewRewritePolling.has(taskId)) return; // 等写完的那一路自己会问
      if (mounted && selectedId === taskId) void refreshReviewEditSummary(taskId);
      else reviewEditStale.add(taskId);
    });
  }
  if (latest?.available && latest.rewrite?.active) {
    watchBackgroundRewrite(taskId);
  }
  if (mounted && selectedId === taskId) {
    const triggerHadFocus = Boolean(
      document.activeElement instanceof HTMLElement &&
      document.activeElement.dataset.reviewEditTrigger === "1" &&
      detailRootEl?.contains(document.activeElement),
    );
    renderDetail();
    if (triggerHadFocus) {
      detailRootEl?.querySelector<HTMLElement>('[data-review-edit-trigger="1"]')?.focus({ preventScroll: true });
    }
  }
  return latest !== null;
}

function watchBackgroundRewrite(taskId: string): void {
  if (reviewRewritePolling.has(taskId)) return;
  reviewRewritePolling.add(taskId);
  const poll = async (): Promise<void> => {
    const read = await refreshReviewEditSummary(taskId);
    const summary = reviewEditSummaries.get(taskId);
    // 没读到就不知道写完没有，手上那份是旧的，接着问。
    if (!read || (summary?.available && summary.rewrite?.active)) {
      window.setTimeout(() => void poll(), read ? 1000 : reviewEditRetry.delay(taskId));
      return;
    }
    reviewRewritePolling.delete(taskId);
    void refreshTask(taskId);
    notifyReviewRewriteComplete(taskId);
    if (summary?.available) {
      const state = summary.rewrite;
      if (state?.results) {
        const failed = state.results.filter((result) => !result.ok);
        if (failed.length) showToast({ message: tx(failed[0].message) || t("更新译文失败，译文文件没有改动。"), error: true });
        else showToast({ message: formatCadRewriteToast(state.results) });
      } else if (state?.ok) {
        showToast({ message: formatRewriteSuccessToast(state, summary) });
      } else if (state?.message) {
        showToast({ message: tx(state.message), error: true });
      }
    }
  };
  window.setTimeout(() => void poll(), 1000);
}

/** 写回以后任务的统计、复核表、日志都变了：重新取一次这条任务。 */
async function refreshTask(taskId: string): Promise<void> {
  try {
    const client = await getClient();
    upsert(await client.getTask(taskId));
    touch(taskId);
  } catch (error) {
    console.debug("[review-edit] task refresh failed", error);
  }
}

/** 正开着的逐页复核：离开任务页时关掉。 */
let closePdfReview: (() => void) | null = null;
/** 已经从复核返回过的那次跳转：切换界面语言时本页用同样的参数重画，不再打开一次。 */
const reviewed = new WeakSet<ViewParams>();

async function openPdfPages(task: TaskStatus, titleText: string, start?: PdfReviewStart, onBack?: () => void): Promise<"opened" | "left" | "none" | "failed"> {
  const { openPdfTaskReview } = await import("./workspace-pdf-pages");
  const host = detailRootEl?.parentElement;
  if (!host || closePdfReview) return "left";
  const [output, ...rest] = taskResultReferences(task);
  const open = (reference: { path: string; reveal: boolean }): void => void openTaskLocalFile(reference.path, reference.reveal);
  const more = createButton({ label: "⋯", size: "mini", title: t("更多"), onClick: () => openMenu(more, rest.map((reference) => ({ label: reference.label, onSelect: () => open(reference) }))) });
  more.setAttribute("aria-label", t("更多"));
  const opened = await openPdfTaskReview(host, {
    taskId: task.task_id, title: titleText, start, 
    actions: output ? [createButton({ label: t("打开输出文件夹"), size: "mini", onClick: () => open(output) }), ...(rest.length ? [more] : [])] : [],
    onClose: () => {
      closePdfReview = null;
      if (!mounted) return;
      onBack?.();
      renderDetail();
    },
  }, () => mounted && host.isConnected && selectedId === task.task_id && !closePdfReview);
  if (opened.result === "opened") closePdfReview = opened.close;
  return opened.result;
}

function reviewUnavailable(result: "none" | "failed"): { message: string; error?: boolean } {
  return result === "failed"
    ? { message: t("暂时读不到这次任务的逐页记录，请稍后再试。"), error: true }
    : { message: t("这次任务没有留下逐页记录，请打开输出文件对照查看。") };
}

/** 从完成页点「复核」过来：直接停在复核上；没有逐页记录的旧任务就停在详情。 */
async function startPdfReview(taskId: string, params: ViewParams): Promise<void> {
  const start = params.review === true ? undefined : params.review as PdfReviewStart;
  try {
    if (!tasks.has(taskId)) upsert(await (await getClient()).getTask(taskId));
    const entry = tasks.get(taskId);
    if (!entry || !mounted || selectedId !== taskId) return;
    const result = await openPdfPages(entry.task, cardTitle(entry.task), start, () => reviewed.add(params));
    if (result === "left") return;
    if (result !== "opened") {
      // 没打开也算用过这次跳转：之后切换界面语言时不突然打开。
      reviewed.add(params);
      showToast(reviewUnavailable(result));
    }
  } catch (error) {
    reviewed.add(params);
    if (mounted && selectedId === taskId) showToast(reviewUnavailable("failed"));
    console.debug("[tasks] review not opened", error);
  }
}

function renderReviewHead(task: TaskStatus, reviewTotal: number, summary: ReviewEditSummary | null, titleText: string): HTMLElement {
  const head = document.createElement("div");
  head.className = "rv-head";
  head.dataset.reviewAnchor = "1";
  const titleEl = document.createElement("span");
  titleEl.className = "rv-title";
  titleEl.textContent = reviewTotal && !reviewCount(task) ? t("提示") : t("需要复核的位置");
  if (reviewTotal) titleEl.append(createHintBadge(t("需复核项在前 · 每行一个位置，同一位置的多条判定已合并")));
  const countEl = document.createElement("span");
  countEl.className = "rv-count";
  const editable = canOpenReviewEdit(task, summary);
  const pending = editable && summary?.available ? summary.totals.pending : 0;
  countEl.textContent = pending ? t("{0} 处 · 已改 {1}", reviewTotal, pending) : t("{0} 处", reviewTotal);
  head.append(titleEl, countEl);
  // PDF：在页面里逐页复核；以前的任务没有逐页记录，照旧开改文字的那个。
  const openReview = async (opener: HTMLElement): Promise<void> => {
    if (task.surface === "pdf") {
      const result = await openPdfPages(task, titleText);
      if (result === "opened" || result === "left") return;
      if (result === "failed" || !editable) {
        showToast(reviewUnavailable(result));
        return;
      }
    }
    openReviewEdit(task, titleText, null, opener);
  };
  if (!editable && task.surface === "pdf" && reviewTotal > 0 && taskHasGeneratedOutput(task)) {
    const btns = document.createElement("div");
    btns.className = "rv-btns";
    btns.append(createBusyButton({ label: t("复核译文"), busyLabel: t("复核译文"), busyKey: `review:${task.task_id}`, size: "mini", variant: "primary", onClick: (event) => openReview(event.currentTarget as HTMLElement) }));
    head.append(btns);
  }
  if (editable && summary?.available) {
    const rewriting = Boolean(summary.rewrite?.active);
    const btns = document.createElement("div");
    btns.className = "rv-btns";
    const openBtn = createBusyButton({
      label: t("复核译文"),
      busyLabel: t("复核译文"),
      busyKey: `review:${task.task_id}`,
      size: "mini",
      variant: pending ? "default" : reviewTotal > 0 ? "primary" : "default",
      onClick: (event) => openReview(event.currentTarget as HTMLElement),
    });
    openBtn.dataset.reviewEditTrigger = "1";
    btns.append(
      openBtn,
      // 逐页复核只管要看的页；整份文字页的译文仍然从这里逐条改。
      ...(task.surface === "pdf" ? [createButton({ label: t("改文字"), size: "mini", onClick: (event) => openReviewEdit(task, titleText, null, event.currentTarget as HTMLElement) })] : []),
      // 导出 / 导入 Excel 外面也放一份（maple 12-05）：不用先打开小窗。
      createButton({
        label: t("导出 Excel"),
        icon: "upload",
        size: "mini",
        onClick: () => void exportReviewWorkbook(getClient, task.task_id),
      }),
      createButton({
        label: t("导入 Excel"),
        icon: "down",
        size: "mini",
        disabled: rewriting,
        onClick: () => importReviewWorkbook(getClient, task.task_id, () => void refreshReviewEditSummary(task.task_id)),
      }),
      createButton({
        label: t("撤销全部"),
        size: "mini",
        disabled: !pending || rewriting,
        onClick: () => confirmUndoAllReviewEdits(task.task_id, pending),
      }),
      createButton({
        label: rewriting ? t("正在更新译文…") : t("按修改更新译文"),
        size: "mini",
        variant: pending ? "primary" : "default",
        disabled: !pending || rewriting || !summary.rewritable,
        title: summary.rewritable ? "" : tx(summary.reason),
        onClick: () => void startReviewRewrite(task.task_id),
      }),
    );
    head.append(btns);
  } else if (summary !== null && isFailedOrCancelledTaskState(task.state) && !taskHasGeneratedOutput(task)) {
    const reasonEl = document.createElement("span");
    reasonEl.className = "rv-empty-reason";
    reasonEl.textContent = zeroOutputReviewReason(task, summary);
    head.append(reasonEl);
  }
  // 贴到顶上以后底下加一道淡阴影，看得出下面的表格在它底下滚。
  requestAnimationFrame(() => {
    const scroller = detailRootEl;
    if (!scroller || !head.isConnected) return;
    const update = () => head.classList.toggle("stuck", head.getBoundingClientRect().top <= scroller.getBoundingClientRect().top + 1 && scroller.scrollTop > 0);
    update();
    scroller.addEventListener("scroll", update, { passive: true });
  });
  return head;
}

function openReviewEdit(task: TaskStatus, titleText: string, target: ReviewEditTarget | null, opener?: HTMLElement | null): void {
  reviewEditor?.close();
  reviewEditor = openReviewEditor({
    client: getClient,
    taskId: task.task_id,
    title: titleText,
    target,
    opener: opener ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null),
    onOpenPdfWorkspace: hasView("pdf") ? () => navigate("pdf", { taskId: task.task_id }) : undefined,
    describe: (row, file) => {
      if (row.issue && typeof row.issue === "object") {
        const view = toReviewRow({ ...(row.issue as JsonObject), file: file.name ?? "" });
        const main = view.position?.main || view.positionDisplay || view.sectionDisplay;
        if (main) {
          const sub = view.position ? view.position.sub : view.positionDisplay ? view.sectionDisplay : "";
          return { main, sub: sub && !main.includes(sub) ? sub : "" };
        }
      }
      if (row.location) return { main: tx(humanizeLocation(row.location)), sub: "" };
      if (row.route !== "screenshot" && typeof row.page === "number" && row.page > 0) {
        return { main: t("第 {0} 页", row.page), sub: "" };
      }
      return null;
    },
    onChange: () => {
      void refreshReviewEditSummary(task.task_id);
      void refreshTask(task.task_id);
    },
    onClose: () => {
      reviewEditor = null;
    },
  });
}

function confirmUndoAllReviewEdits(taskId: string, pending: number): void {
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
            const client = await getClient();
            await client.undoAllReviewEdits(taskId);
            forgetReviewDrafts(taskId);
          } catch (error) {
            showToast({ message: error instanceof Error ? tx(error.message) : t("撤销失败。"), error: true });
          }
          await refreshReviewEditSummary(taskId);
        },
      },
    ],
  });
}

async function startReviewRewrite(taskId: string): Promise<void> {
  try {
    const client = await getClient();
    await client.rewriteReviewEdits(taskId);
  } catch (error) {
    showToast({ message: error instanceof Error ? tx(error.message) : t("更新译文失败，译文文件没有改动。"), error: true });
    return;
  }
  await refreshReviewEditSummary(taskId);
  watchBackgroundRewrite(taskId);
}

function renderDetail(): void {
  if (!detailRootEl) return;
  if (reviewEditor && reviewEditor.taskId !== selectedId) reviewEditor.close();
  detailRootEl.innerHTML = "";
  const entry = selectedId ? tasks.get(selectedId) : null;
  if (!entry) {
    const empty = createEmptyState({
      title: t("选择左侧任务查看详情"),
      icon: "tasks",
    });
    empty.style.flex = "1";
    detailRootEl.append(empty);
    return;
  }
  const { task } = entry;
  if (entry.partial && !failedFullRecords.has(task.task_id)) {
    void loadFullRecord(task.task_id);
    return;
  }

  const header = document.createElement("div");
  header.className = "tk-top";
  // 标题和列表行同一个说法（文件名），类型挪到下面的摘要句；完整来源（含「等 N 个文件」）
  // 放 title。同卡片标题：长文件名单行截断（.fit-clip），不然会把右侧「更多」推到可视区外。
  const title = document.createElement("h2");
  title.className = FIT_CLIP;
  const fallbackTitle = t("任务 {0}", task.task_id.slice(0, 8));
  const titleText = `${taskSurfaceLabel(task.surface, task.task_snapshot)} · ${tx(text(task.source_label, fallbackTitle))}`;
  title.textContent = cardTitle(task);
  title.title = titleText;
  header.append(title);

  const meta = taskStateMeta(task, entry.streamState);
  const reviews = reviewRows(task);
  header.append(createChip(reviewChip(task) ?? meta));

  const actions = document.createElement("div");
  actions.className = "acts";
  // 顶部只摆最常用的几个：第一个本地结果（通常是「打开输出目录」）、打开工作区、
  // 任务控制和「反馈此任务」；其余本地结果、导出诊断和「删除记录」收进「更多」。
  // CAD 任务以前一排 8 个按钮挤成两行，还有两个同名的「打开本地结果」。
  const references = taskResultReferences(task);
  const [primaryReference, ...extraReferences] = references;
  if (primaryReference) actions.append(buildActionButton(primaryReference));
  const moreItems: MenuItem[] = extraReferences.map((reference) => ({
    label: reference.label,
    onSelect: () => void openTaskLocalFile(reference.path, reference.reveal),
  }));
  if (task.terminal && (task.surface === "tm_clean" || task.surface === "cleaner")) {
    // 同一种任务也用来「交给模型裁决冲突」和「记忆库体检」：前者回记忆库看裁决结果，
    // 后者回记忆库直接打开体检建议。
    const mode = record(record(task.task_snapshot).tm).mode;
    const label = mode === "conflict_judge" ? t("查看判断结果") : mode === "checkup" ? t("查看体检建议") : t("查看清洗建议");
    actions.append(
      createButton({
        label,
        icon: "book",
        size: "mini",
        onClick: () => {
          if (mode === "conflict_judge") navigate("library", {});
          else if (mode === "checkup") navigate("library", { reviewCheckup: true });
          else navigate("library", { reviewCleanTaskId: task.task_id });
        },
      }),
    );
  }
  // 运行时注册的类型要等描述符到了、视图注册了才能打开；类型已被移除时不给这个按钮。
  if (isWorkspaceSurface(task.surface) && hasView(task.surface)) {
    actions.append(
      createButton({
        label: t("打开工作区"),
        icon: "play",
        size: "mini",
        onClick: () => navigate(task.surface as ViewId, { taskId: task.task_id }),
      }),
    );
  }
  if (isTaskActive(task)) {
    // CAD 和工作区底栏一致：已发出的这批请求收回后暂停（单张图纸也能停），暂停后可继续，随时可安全停止。
    if (task.surface === "cad") {
      if (task.state === "paused") {
        actions.append(createButton({ label: t("继续翻译"), variant: "primary", size: "mini", onClick: () => void resumeTask(task.task_id) }));
      } else if (task.state !== "pausing" && task.state !== "stopping") {
        actions.append(createButton({ label: t("暂停"), size: "mini", onClick: () => void pauseTask(task.task_id) }));
      }
      actions.append(createButton({ label: t("停止"), variant: "danger", size: "mini", onClick: () => confirmStopTask(task.task_id, task.surface) }));
    } else if (task.surface === "pdf" && task.state === "paused") {
      actions.append(createButton({ label: t("继续翻译"), variant: "primary", size: "mini", onClick: () => void resumeTask(task.task_id) }));
      actions.append(createButton({ label: t("结束任务"), variant: "danger", size: "mini", onClick: () => confirmEndPausedPdfTask(task.task_id) }));
    } else if (task.surface === "pdf") {
      actions.append(createButton({ label: t("暂停"), size: "mini", onClick: () => void pauseTask(task.task_id) }));
    } else if (isExtSurface(task.surface) && isPausableSurface(task.surface)) {
      // 运行时注册的类型照 CAD 的按钮组：暂停 / 继续，随时可停止。
      if (task.state === "paused") {
        actions.append(createButton({ label: t("继续翻译"), variant: "primary", size: "mini", onClick: () => void resumeTask(task.task_id) }));
      } else if (task.state !== "pausing" && task.state !== "stopping") {
        actions.append(createButton({ label: t("暂停"), size: "mini", onClick: () => void pauseTask(task.task_id) }));
      }
      actions.append(createButton({ label: t("停止"), variant: "danger", size: "mini", onClick: () => confirmStopTask(task.task_id, task.surface) }));
    } else {
      actions.append(createButton({ label: t("停止"), variant: "danger", size: "mini", onClick: () => confirmStopTask(task.task_id, task.surface) }));
    }
  }
  // 失败、中断、需复核：日志本身说明了问题，反馈时描述可以不写。按徽章的口气判断，
  // 不按 state：零待办、只有提示的 completed_with_issues 徽章是绿色「已完成」，弹窗却按
  // 「有问题」默认勾译文、标题报黄，跟工作区横幅进同一个弹窗时的说法也不一样。
  const chipTone = (reviewChip(task) ?? meta).tone;
  const feedbackOptions = {
    taskId: task.task_id,
    taskLabel: titleText,
    hasProblem: chipTone === "warn" || chipTone === "dgr" || reviews.some((row) => row.needsReview),
  };
  if (task.terminal) {
    actions.append(createTaskFeedbackButton({ ...feedbackOptions, size: "mini" }));
    // 详情页上的「导出诊断」说的是「这一次任务」，直接把这一次的诊断包存下来。
    ensureDiagnosticAvailability(task.task_id);
    const availability = diagnosticAvailability.get(task.task_id);
    moreItems.push({
      label: t("导出诊断"),
      // 没有诊断记录时照样列出来，点了说明为什么导不了，免得用户以为功能没了。
      description: availability === false ? noDiagnosticText() : undefined,
      onSelect: () => {
        if (diagnosticAvailability.get(task.task_id) === false) showToast({ message: noDiagnosticText() });
        else void exportTaskDiagnostic(task.task_id);
      },
    });
    // 只删任务中心的这条记录；译文、报告、诊断包都在磁盘上原样留着。
    moreItems.push({ label: t("删除记录"), description: t("输出文件不会被删除"), onSelect: () => confirmDeleteTask(task.task_id) });
  }
  if (moreItems.length) {
    actions.append(
      createMenuButton({
        label: t("更多"),
        size: "mini",
        onClick: (event) => openMenu(event.currentTarget as HTMLElement, moreItems),
      }),
    );
  }
  header.append(actions);
  detailRootEl.append(header);

  // 任务级失败原因（持续限流、上游不可用、Key 无效……）只有后端那一句话说得清，
  // 详情页之前只摆一枚「任务失败」徽章，用户得去导出诊断包才知道为什么。
  const failure = task.state === "error" || task.state === "interrupted" ? taskFailureText(task) : "";
  if (failure) {
    const banner = document.createElement("div");
    banner.className = "banner res-err";
    const copy = document.createElement("div");
    copy.className = "copy";
    const head = document.createElement("b");
    head.textContent = task.state === "error" ? t("任务没有完成") : t("任务被中断");
    const sub = document.createElement("div");
    sub.className = "sub";
    sub.textContent = tx(failure);
    copy.append(head, sub);
    banner.append(copy);
    // 「反馈此任务」就在上面的按钮行里，这里不再放第二个。
    detailRootEl.append(banner);
  }

  // 首选位置写不进、改存到了桌面（结果里的 output_fallback，core/runner_base.py）：
  // 黄色提示条放在摘要上面，带「打开」按钮，免得用户去源文件旁边找不到译文。
  const fallbackDir = text(record(task.result).output_dir);
  const savedToDesktop = text(record(task.result).output_fallback) === "desktop" && fallbackDir !== "";
  if (savedToDesktop) {
    const banner = document.createElement("div");
    banner.className = "banner res-warn";
    const copy = document.createElement("div");
    copy.className = "copy";
    const head = document.createElement("b");
    head.textContent = t("首选位置无法写入，已改存到桌面");
    const sub = document.createElement("div");
    sub.className = "sub";
    sub.textContent = fallbackDir;
    copy.append(head, sub);
    const acts = document.createElement("div");
    acts.className = "acts";
    acts.append(buildActionButton({ label: t("打开"), path: fallbackDir, reveal: false }));
    banner.append(copy, acts);
    detailRootEl.append(banner);
  }

  const imageReviewHint = formatImageReviewHint(record(task.result));
  if (imageReviewHint) {
    const banner = createBanner({
      tone: "warn",
      icon: "warn",
      title: imageReviewHint,
    });
    banner.dataset.imageReviewHint = "1";
    detailRootEl.append(banner);
  }

  // 先一句摘要：类型 · 语言 · 提示词。后两段按标签从快照行里取，取不到就省略；
  // 只剩类型时整句不出现（类型已经写在列表行和图标上了）。
  const allSnapshots = taskSnapshotRows(task);
  const summaryLabels = new Set([t("语言"), t("提示词")]);
  const summaryParts = [t("语言"), t("提示词")]
    .map((label) => allSnapshots.find(([rowLabel]) => rowLabel === label)?.[1] ?? "")
    .filter(Boolean);
  if (summaryParts.length) {
    const smart = document.createElement("div");
    smart.className = "smart";
    const line = document.createElement("div");
    line.textContent = [taskSurfaceLabel(task.surface, task.task_snapshot), ...summaryParts].join(" · ");
    smart.append(icon("spark", { size: "sm" }), line);
    detailRootEl.append(smart);
  }

  const snapshots = allSnapshots.filter(([label]) => !summaryLabels.has(label));
  if (snapshots.length) {
    const kv = document.createElement("dl");
    kv.className = "kv";
    for (const [label, snapshotValue] of snapshots) {
      // 快照里的「输出位置」是开始时设的首选位置；改存到桌面后要写实际位置，不然用户照着它找不到文件。
      const value = savedToDesktop && label === t("输出位置") ? fallbackDir : snapshotValue;
      const dt = document.createElement("dt");
      dt.textContent = label;
      const dd = document.createElement("dd");
      dd.textContent = value;
      dd.title = value;
      if (label === t("输出位置")) {
        const copyLink = document.createElement("span");
        copyLink.className = "linklike";
        copyLink.textContent = t("复制路径");
        reserveCopied(copyLink);
        copyLink.addEventListener("click", (event) => {
          event.stopPropagation();
          void copyTaskPath(value, copyLink);
        });
        dd.append(" ", copyLink);
      }
      kv.append(dt, dd);
    }
    detailRootEl.append(kv);
  }

  const kpis = richKpiRows(task);
  if (kpis.length) {
    const grid = document.createElement("div");
    grid.className = "kpis fit";
    // 等宽、靠左、标签不折行：一排放几格由 fitKpiGrid 按最长的那格量出来（见下）。
    // 浮现只在进页、换到另一条任务时播一次。4 秒轮询和事件流都会整块重建详情，以前每次重建
    // 都重新挂上 stag，统计格每隔几秒闪一下；还没播完时带上已过去的时长接着播。
    const elapsed = entranceElapsed("tasks-kpis", `${mountCount}:${task.task_id}`, kpis.length * 28 + 420);
    if (elapsed !== null && motionAllowed()) {
      grid.classList.add("stag");
      grid.style.setProperty("--tk-elapsed", `${Math.round(elapsed)}ms`);
    }
    kpis.forEach(([label, value], index) => {
      const tile = document.createElement("div");
      tile.className = WARN_KPI_LABELS.has(label) && value > 0 ? "kpi warn" : "kpi";
      tile.style.setProperty("--i", String(index));
      const b = document.createElement("b");
      b.textContent = String(value);
      const span = document.createElement("span");
      span.textContent = label;
      const hint = KPI_HINTS.get(label);
      if (hint) tile.title = hint;
      tile.append(b, span);
      grid.append(tile);
    });
    detailRootEl.append(grid);
    watchKpiGrid(grid);
  }

  // 记忆库：未采用设定译法的位置、自动保存的短词；高级模式另有命中统计和明细。
  // 未采用的位置本身已列在下方复核清单里，「查看位置」直接滚过去。
  renderTermsSection(detailRootEl, task, {
    client: getClient,
    rerender: renderDetail,
    scrollToReview: reviews.length
      ? () => detailRootEl?.querySelector("[data-review-anchor]")?.scrollIntoView({ behavior: "smooth", block: "start" })
      : null,
  });

  const editSummary = reviewEditSummary(task);
  const reviewEditable = canOpenReviewEdit(task, editSummary);
  if (reviews.length || reviewEditable) {
    detailRootEl.append(renderReviewHead(task, reviewPlaces(reviews).length, editSummary, titleText));
  } else if (editSummary !== null && isFailedOrCancelledTaskState(task.state) && !taskHasGeneratedOutput(task)) {
    const emptyNote = document.createElement("p");
    emptyNote.className = "tk-note rv-unavail";
    emptyNote.textContent = zeroOutputReviewReason(task, editSummary);
    detailRootEl.append(emptyNote);
  }
  if (reviews.length) {
    const table = document.createElement("table");
    table.className = "tbl review-tbl";
    // Excel 那一路的复核项不带原文摘录（定位靠工作表 + 单元格，文件里还有底色标记），
    // 整列「—」只是占掉了窄面板里的宽度，还让人以为摘录没取到。一行都没有摘录时不要这一列。
    const showExcerpt = reviews.some((row) => row.excerpt.trim());
    // 任务详情是窄面板，五列时「位置」「问题」只剩十来个字宽，中文竖着断成每行两三个字。
    // 参照 Trados / memoQ 的检查报告和 GitHub 的代码扫描列表：文件不占列——只有一个文件时
    // 不显示（详情里已经写着是哪个文件），多个文件时按文件分组、组头一行写文件名；
    // 「问题」和「处理」并成一列（徽章 → 问题 → 灰字说明），只剩三列。
    const shown = reviews.slice(0, 50);
    const fileNames = [...new Set(shown.map((row) => row.file).filter(Boolean))];
    const grouped = fileNames.length > 1;
    const ordered = grouped
      ? [...shown].sort((a, b) => fileNames.indexOf(a.file) - fileNames.indexOf(b.file))
      : shown;
    const cols = document.createElement("colgroup");
    // 英法的位置说明是整句外文，单词不能拆开，比中文要宽一些；摘录本身仍是原文。
    const widths = isChineseLocale()
      ? (showExcerpt ? ["27%", "31%", "42%"] : ["32%", "68%"])
      : (showExcerpt ? ["27%", "31%", "42%"] : ["34%", "66%"]);
    for (const width of widths) {
      const col = document.createElement("col");
      col.style.width = width;
      cols.append(col);
    }
    table.append(cols);
    if (shown.some((row) => row.copyText)) detailRootEl.append(reviewFindHint());
    const headRow = document.createElement("tr");
    for (const label of showExcerpt ? [t("位置"), t("原文摘录"), t("问题与处理")] : [t("位置"), t("问题与处理")]) {
      const th = document.createElement("th");
      th.textContent = label;
      headRow.append(th);
    }
    table.append(headRow);
    let currentFile: string | null = null;
    for (const row of ordered) {
      if (grouped && row.file !== currentFile) {
        currentFile = row.file;
        const groupTr = document.createElement("tr");
        groupTr.className = "rv-file";
        const groupTd = document.createElement("td");
        groupTd.colSpan = widths.length;
        const name = document.createElement("div");
        name.className = FIT_CLIP;
        name.textContent = row.file || "—";
        if (row.file) name.title = row.file;
        groupTd.append(name);
        groupTr.append(groupTd);
        table.append(groupTr);
      }
      const tr = document.createElement("tr");
      let pdfRowKind: "editable" | "image" | "other_uneditable" = "editable";
      if (reviewEditable && editSummary?.available) {
        pdfRowKind =
          task.surface === "pdf"
            ? classifyPdfReviewIssueRow({
                location: row.location,
                rawStatus: row.rawStatus,
                translatedImagePath: row.translatedImagePath,
                route: row.route,
                issueKind: row.issueKind,
                pdfScope: editSummary.pdf_scope,
              })
            : "editable";
        // 和代码扫描、问题清单类软件一样：整行都能点（位置、原文摘录、问题哪儿都行），「复制」按钮除外；
        // 混合 PDF 中，文字页直接进文字编辑，图像页同台打开复核窗对应图像页（预览/重生成/跳转工作区）。
        tr.className = "rv-row";
        tr.title =
          pdfRowKind === "editable"
            ? t("点一下打开「复核译文」改这一条")
            : pdfRowKind === "image"
              ? t("点一下在「复核译文」查看该扫描图像页或重新生成")
              : t("该处暂不支持修改文字，请在 PDF 工作区查看详情");
        const activate = () => {
          if (pdfRowKind === "editable") {
            openReviewEdit(
              task,
              titleText,
              {
                file: row.file,
                copyText: row.copyText,
                excerpt: row.excerpt,
                location: row.location,
                page: row.pageNumber ?? undefined,
              },
              tr,
            );
            return;
          }
          if (pdfRowKind === "image") {
            openReviewEdit(
              task,
              titleText,
              {
                file: row.file,
                copyText: "",
                excerpt: "",
                location: row.location,
                page: row.pageNumber ?? undefined,
                imagePage: true,
              },
              tr,
            );
            return;
          }
          showToast({
            message: t("该处暂不支持修改文字，请在 PDF 工作区查看详情。"),
            action: hasView("pdf")
              ? { label: t("打开工作区"), onClick: () => navigate("pdf", { taskId: task.task_id }) }
              : undefined,
          });
        };
        tr.tabIndex = 0;
        tr.addEventListener("click", (event) => {
          if ((event.target as HTMLElement).closest("button")) return;
          activate();
        });
        tr.addEventListener("keydown", (event) => {
          if (event.key === "Enter" && event.target === tr) activate();
        });
      }
      // 位置：第一行是具体位置，第二行灰字是所在章节 / 工作表（标题原文可能很长，最多两行，悬停看全）。
      // 「文本框 1」这类章节名已经写在位置里了，不再重复一遍。
      const locTd = document.createElement("td");
      locTd.className = "loc";
      // 有章节写法时（Word）：第一行「3.2 节 · 第 4 段」，第二行完整章节路径从前面截、保留尾部，
      // 悬停看全文；内部位置（正文段落 2449）放进悬停说明，报告和诊断包里还用得着。
      const position = row.position?.main || row.positionDisplay || row.sectionDisplay || "—";
      const main = document.createElement("div");
      main.className = "pos";
      main.textContent = position;
      if (row.position && row.positionDisplay) main.title = row.positionDisplay;
      if (task.surface === "pdf" && editSummary?.available && (editSummary.pdf_scope?.image_pages ?? 0) > 0) {
        const badge = document.createElement("span");
        badge.className = pdfRowKind === "image" ? "rv-pdf-kind image" : "rv-pdf-kind text";
        badge.textContent = pdfRowKind === "image" ? t("图像页") : t("文字页");
        main.append(" ", badge);
      }
      locTd.append(main);
      const section = row.position ? row.position.sub : row.positionDisplay ? row.sectionDisplay : "";
      if (section && !position.includes(section)) {
        const sub = document.createElement("div");
        sub.title = section;
        if (row.position?.subFromStart) {
          sub.className = `sub path-tail ${FIT_CLIP}`;
          const inner = document.createElement("bdi");
          inner.textContent = section;
          sub.append(inner);
        } else {
          sub.className = `sub ${FIT_CLIP}`;
          sub.textContent = section;
        }
        locTd.append(sub);
      }
      tr.append(locTd);
      if (showExcerpt) {
        const exTd = document.createElement("td");
        exTd.className = "excerpt";
        exTd.textContent = row.excerpt || "—";
        // 图标放在文字前面并右浮动：只有第一行绕开它，下面的行照常铺满。
        if (row.copyText) {
          exTd.prepend(createCopySourceButton(row.copyText));
        }
        tr.append(exTd);
      }
      const actionTd = document.createElement("td");
      const stack = document.createElement("div");
      stack.className = "review-act";
      const actionMeta = reviewActionMeta(row);
      // 徽章按两三个字设计：第一行只放短结论，问题照常字色，完整处理说明降级成灰色小字。
      if (actionMeta) stack.append(createChip({ label: actionMeta.label, tone: actionMeta.tone }));
      const issueText = tx(row.issue);
      if (issueText.trim() && issueText.trim() !== "—") {
        const issue = document.createElement("div");
        issue.className = "issue";
        issue.textContent = issueText;
        stack.append(issue);
      }
      const actionText = tx(row.action);
      if (actionText.trim() && actionText.trim() !== "—" && actionText.trim() !== actionMeta?.label) {
        const note = document.createElement("div");
        note.className = "note";
        note.textContent = actionText;
        stack.append(note);
      }
      if (!stack.childElementCount) stack.textContent = "—";
      actionTd.append(stack);
      tr.append(actionTd);
      table.append(tr);
    }
    detailRootEl.append(table);
    if (reviews.length > 50) {
      const note = document.createElement("p");
      note.className = "tk-note";
      note.textContent = t("仅显示前 50 处，共 {0} 处。完整清单见运行日志与诊断包。", reviewPlaces(reviews).length);
      detailRootEl.append(note);
    }
  }
  if (reviews.length ? unlocatedReviewCount(task) > 0 : (reviewCount(task) ?? 0) > 0) {
    // 关掉「标记需复核内容」时后端仍然数得出条数，但没有一条能逐格定位（Excel 那一路会
    // 用 review_marks 回填计数，见 core/task_runner.py）。什么都不显示的话，徽章上的
    // 「需复核 37」在详情页里无处可查，用户只能以为界面漏了内容。
    const note = document.createElement("p");
    note.className = "tk-note";
    note.textContent = t("本次未将复核标记写入输出文件，因此无法定位到单元格。如需定位，请在开始翻译前开启「标记需复核内容」。");
    detailRootEl.append(note);
  }

  renderFullReviewSection(task, detailRootEl);
  renderUserRulesSection(task, detailRootEl);

  const files = fileRows(task);
  if (files.length) {
    const sectionTitle = document.createElement("div");
    sectionTitle.className = "sub-h";
    sectionTitle.textContent = t("生成的文件");
    detailRootEl.append(sectionTitle);

    const table = document.createElement("table");
    table.className = "tbl files-tbl";
    const headRow = document.createElement("tr");
    for (const label of [t("文件"), t("状态"), t("输出"), t("错误")]) {
      const th = document.createElement("th");
      th.textContent = label;
      headRow.append(th);
    }
    table.append(headRow);
    for (const file of files.slice(0, 30)) {
      const tr = document.createElement("tr");
      // 文件名同样单行省略 + 悬停看全名，和上面那张表保持一致。
      const nameTd = document.createElement("td");
      nameTd.className = "fname";
      const nameText = document.createElement("div");
      nameText.className = FIT_CLIP;
      nameText.textContent = file.name || "—";
      if (file.name) nameText.title = file.name;
      nameTd.append(nameText);
      // Word 修订的处理结果（状态⑤）挂在文件名下面一行：这张表本来就窄，加一列会把
      // 状态和输出两列挤没。没有未接受修订的文件这一行不占位。
      if (file.revisions) {
        const revisionLine = document.createElement("div");
        revisionLine.className = "tk-note";
        revisionLine.style.margin = "2px 0 0";
        revisionLine.textContent = file.revisions;
        nameTd.append(revisionLine);
      }
      if (file.numberingNotice) {
        const numberingLine = document.createElement("div");
        numberingLine.className = "tk-note warn";
        numberingLine.style.margin = "2px 0 0";
        numberingLine.textContent = file.numberingNotice;
        nameTd.append(numberingLine);
      }
      tr.append(nameTd);
      // 状态是枚举，用徽章上色；纯文字的「未生成」和「已生成」在窄表里几乎分不出轻重。
      const statusTd = document.createElement("td");
      if (file.status) statusTd.append(createChip({ label: file.status, tone: file.tone }));
      else statusTd.textContent = "—";
      tr.append(statusTd);
      // 「输出」只显示文件名；完整路径进 title，脱敏后的占位值在 fileRows 里已经被丢掉了。
      const outputTd = document.createElement("td");
      outputTd.className = `fname ${FIT_CLIP}`;
      outputTd.textContent = file.output || "—";
      if (file.outputPath) outputTd.title = file.outputPath;
      // 压缩版 PDF 也是一份真产物：运行日志里写了「已生成压缩版」，这张表以前只列高清版，
      // 用户在输出目录里看到两个 PDF，却只有一个能在界面上对上。
      const extras: Array<[string, string]> = [];
      if (file.compressedOutput) extras.push([t("压缩版 {0}", file.compressedOutput), file.compressedOutputPath]);
      if (file.bilingualOutput) extras.push([t("双语对照版 {0}", file.bilingualOutput), file.bilingualOutputPath]);
      for (const [label, path] of extras) {
        const extra = document.createElement("div");
        extra.style.fontSize = "11.5px";
        extra.style.color = "var(--ink-3)";
        extra.style.marginTop = "2px";
        extra.textContent = label;
        if (path) extra.title = path;
        outputTd.append(extra);
      }
      tr.append(outputTd);
      const errorTd = document.createElement("td");
      errorTd.textContent = file.error ? tx(file.error) : "—";
      tr.append(errorTd);
      table.append(tr);
    }
    detailRootEl.append(table);
    if (files.length > 30) {
      const note = document.createElement("p");
      note.className = "tk-note";
      note.textContent = t("仅显示前 30 个文件，共 {0} 个文件。完整清单见运行日志与诊断包。", files.length);
      detailRootEl.append(note);
    }
  }

  if (!task.terminal) {
    const logNote = document.createElement("p");
    logNote.className = "tk-note";
    logNote.textContent =
      entry.streamState === "reconnecting"
        ? t("与后台服务的连接暂时中断，正在自动重新连接；已有进度不会丢失，也不会重复处理。")
        : t("任务运行中，结果统计和生成的文件会在任务结束后补全。");
    detailRootEl.append(logNote);
  }
}

// ---------------------------------------------------------------------------
// View 生命周期
// ---------------------------------------------------------------------------

/** 从顶栏「N 个任务进行中」进来时选中正在跑的任务。selectedId 是模块级状态，
 *  不处理的话右边打开的是上次看过的那条（往往是刚完成的旧任务），左边第一张才是在跑的。
 *  上次留下的搜索词可能把运行中的任务筛掉，所以顺带清空搜索。 */
function focusRunningTask(): void {
  searchQuery = "";
  const current = selectedId ? tasks.get(selectedId) : undefined;
  if (current && isTaskActive(current.task)) return;
  const running = visibleOrder().find((id) => {
    const entry = tasks.get(id);
    return entry ? isTaskActive(entry.task) : false;
  });
  if (running) selectedId = running;
}

export function mount(container: HTMLElement, params: ViewParams): void {
  mounted = true;
  mountCount += 1;
  // 诊断记录可能在两次进入之间生成或被清理掉，每次进来重新问。
  diagnosticAvailability.clear();
  if (typeof params.taskId === "string") selectedId = params.taskId;
  else if (params.focus === "active") focusRunningTask();
  // 必须用 visibleOrder()：order 是「最近一次被 upsert 的在最前」的原始序，既不是
  // 列表的显示顺序，也不受当前筛选约束。拿它播种会选中一条在当前筛选下根本不显示的
  // 任务——左边没有高亮项、右边详情却在放另一条任务的内容。
  else if (!selectedId) selectedId = visibleOrder()[0] ?? null;

  refreshTopbarStatus();
  container.classList.add("tasks");

  listRootEl = document.createElement("div");
  listRootEl.className = "tk-list";
  filtersEl = document.createElement("div");
  filtersEl.className = "tk-filters";
  for (const [key, label] of FILTERS) {
    const f = document.createElement("button");
    f.type = "button";
    f.className = key === filter ? "f on" : "f";
    f.textContent = label;
    f.setAttribute("aria-pressed", String(key === filter));
    f.addEventListener("click", () => {
      filter = key;
      listStagger = true;
      renderFilters();
      renderList();
    });
    filtersEl.append(f);
  }
  filtersEl.append(buildSearchBox());
  rowsEl = document.createElement("div");
  rowsEl.className = "tk-rows";
  listRootEl.addEventListener("scroll", growRowsNearEnd, { passive: true });
  listRootEl.append(filtersEl, rowsEl);

  detailRootEl = document.createElement("div");
  detailRootEl.className = "tk-detail";

  container.append(listRootEl, detailRootEl);
  // 左右两块空状态对齐在同一高度：右边详情的空状态顶上让出左边筛选条那一截（筛选条折行时跟着变）。
  headResizeObserver?.disconnect();
  headResizeObserver = new ResizeObserver(() => {
    if (!rowsEl || !detailRootEl) return;
    const head = Math.max(0, rowsEl.getBoundingClientRect().top - detailRootEl.getBoundingClientRect().top);
    container.style.setProperty("--tk-head", `${Math.round(head)}px`);
  });
  headResizeObserver.observe(filtersEl);

  listStagger = true;
  renderList();
  renderDetail();

  const { review, taskId } = params;
  if (review && typeof taskId === "string" && !reviewed.has(params)) void startPdfReview(taskId, params);

  // 进入任务中心先立刻拉一次：否则第一份画面用的是上一次巡检的成像，最长能差 12 秒。
  void refreshRegistry().then(loadArchivedTasks);
  void loadLanguageNames();
  // 记忆库高级模式可能在别的页面切换过，进页时重新读一次。
  resetTermsEntryCache();
  refreshTermsAdvancedMode(getClient, renderDetail);
  // 前台快速轮询：任务中心可见时更快发现新任务/刷新列表；后台巡检（12s）在任何视图下都跑。
  fastPollTimer = window.setInterval(() => void refreshRegistry().then(loadArchivedTasks), 4000);
}

/** 筛选按钮右侧的搜索框。放在 filtersEl 里：renderList() 只重建 rowsEl 里的行，
 *  每 4 秒一次的巡检刷新不会让输入框失焦或丢掉光标位置。 */
function buildSearchBox(): HTMLLabelElement {
  const wrap = document.createElement("label");
  wrap.className = "tk-search";
  const searchIcon = icon("search", { size: "sm" });
  const input = document.createElement("input");
  input.type = "search";
  // 法文在最小窗口放不下全称时换成「搜索…」，全称进悬停提示（docs/UI_TEXT_FIT.md）。
  fitPlaceholder(input, t("搜索任务"), t("搜索…"));
  input.setAttribute("aria-label", t("搜索任务"));
  input.value = searchQuery;
  input.addEventListener("input", () => {
    searchQuery = input.value;
    listStagger = true;
    renderList();
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && input.value) {
      event.stopPropagation();
      input.value = "";
      searchQuery = "";
      renderList();
    }
  });
  wrap.append(searchIcon, input);
  return wrap;
}

function renderFilters(): void {
  if (!filtersEl) return;
  const children = Array.from(filtersEl.children) as HTMLElement[];
  FILTERS.forEach(([key], index) => {
    children[index]?.classList.toggle("on", key === filter);
    children[index]?.setAttribute("aria-pressed", String(key === filter));
  });
}

export function unmount(): void {
  mounted = false;
  closePdfReview?.();
  reviewEditor?.close();
  // 「更多」菜单挂在 body 上，不随视图一起清掉。
  closeMenu();
  if (fastPollTimer !== null) {
    window.clearInterval(fastPollTimer);
    fastPollTimer = null;
  }
  listRootEl = null;
  filtersEl = null;
  rowsEl = null;
  detailRootEl = null;
  kpiResizeObserver?.disconnect();
  kpiResizeObserver = null;
  kpiGridEl = null;
  headResizeObserver?.disconnect();
  headResizeObserver = null;
}
