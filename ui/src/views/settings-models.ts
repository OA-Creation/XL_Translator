// 设置视图 · 子页①「模型服务」：各模型角色的接入方式、连接池、模型表单（含草稿保存
// 与失焦自动提交）、模型列表获取与测试连接，以及模型配置和 API Key 的导入导出。
// 文档配置导入导出、诊断导出这些「数据与维护」页也在用的工具函数暂时也放在这里。
//
// 从 settings.ts 拆出来。页面状态仍然归 settings.ts 所有：这里只读那边导出的 let
// 绑定（ES 模块是活绑定，读到的永远是最新值），要改状态就调用那边的 setXxx()。
// settings.ts 也反过来引用这里的 renderModelsPage 等函数，形成循环引用；双方的顶层
// 代码都只声明不求值，所以是安全的。不要在本文件顶层读取 settings.ts 导出的值。

import { navigate } from "../router";
import {
  clearElement,
  createChip,
  createBusyButton,
  createButton,
  createDropdown,
  createField,
  createSegmented,
  createSwitch,
  createSelectField,
  createEmptyState,
  openMenu,
  openModal,
  showToast,
  type ModalHandle,
} from "../components";
import { icon } from "../icons";
import { saveJsonFile } from "../save-file";
import { setModelPillSettingsRole } from "../model-pill";
import {
  type ApiKeyExportRow,
  apiKeyPageFor,
  applyProviderDerivedState,
  attachModelNameDropdown,
  baseUrlHintFor,
  baseUrlOptionsFor,
  client,
  CLOUD_PROVIDERS,
  connRow,
  disabledBaseUrlPlaceholder,
  ensureConnected,
  errorMessage,
  fieldRow,
  fieldWithHint,
  FOLLOW_PREFIX,
  formatCheckedAt,
  formatReleaseDate,
  hintBadge,
  type JsonObject,
  LOCAL_PROVIDER_BASE_URL_DEFAULTS,
  LOCAL_PROVIDERS,
  MODEL_ROLE_LABELS,
  MODEL_ROLE_ORDER,
  modelAccessDraft,
  modelCatalog,
  modelCatalogConnection,
  modelCatalogMessage,
  type ModelConfigExportResponse,
  modelFormDrafts,
  type ModelFormSubmission,
  type ModelImportPreview,
  modelImportPreview,
  modelRole,
  modelRoles,
  mountToken,
  openSettingsPage,
  optRow,
  persistSettings,
  type PoolConnection,
  providerBaseUrlDefaults,
  providerBaseUrlDisabled,
  openExternalUrl,
  providerLabel,
  queueModelFormSave,
  record,
  refreshDataHealth,
  refreshModelRoles,
  refreshSettings,
  renderBody,
  riseBelow,
  reRenderAfter,
  restoreModelFormDraft,
  sec,
  selectedConnection,
  selectField,
  setApplyProviderDerivedState,
  setModelImportPreview,
  setModelRole,
  setSubmitModelForm,
  settings,
  settingsFold,
  snapshotModelFormDraft,
  statusChip,
  submitModelForm,
  text,
  textField,
} from "./settings";
import { version as PACKAGE_VERSION } from "../../package.json";
import { ApiError } from "../api-client";
import { isChineseLocale, localeTag, t, tx, localized } from "../i18n";
import { motionAllowed } from "../motion";
import { FIT_CLIP } from "../text-fit";

// ---------------------------------------------------------------------------
// 子页①：模型服务
// ---------------------------------------------------------------------------

// 新增连接后下一帧自动滚入表单并聚焦首个空必填框（BUG-12）。
let pendingNewConnectionFocus = false;

// ---------------------------------------------------------------------------
// 全服务商自适应思考档位能力识别（与 core/thinking_capabilities.py 同源规则）
// ---------------------------------------------------------------------------

export type ThinkingCapability = {
  supported: boolean;
  levels: string[];
  recommended: string;
  protocol: string;
  source: string;
  fixed_thinking?: boolean;
};

const modelCatalogCapabilities: Record<string, Record<string, ThinkingCapability>> = {};

const HYBRID_THINKING_LEVELS = ["auto", "off", "low", "medium", "high"];
const EFFORT_ONLY_THINKING_LEVELS = ["auto", "low", "medium", "high"];
const OLLAMA_THINKING_LEVELS = ["auto", "off", "on"];

const NON_THINKING_PATTERNS: RegExp[] = [
  /^gpt-4o(?:$|[-.])/,
  /^chatgpt-4o(?:$|[-.])/,
  /^gpt-4\.1(?:$|[-.])/,
  /^gpt-4(?:$|-turbo|-32k|-0)/,
  /^gpt-3\.5(?:$|[-.])/,
  /^gpt-5(?:\.\d+)?-chat(?:$|[-.])/,
  /^claude-3-5-(?:haiku|sonnet)(?:$|[-.])/,
  /^claude-3\.5-(?:haiku|sonnet)(?:$|[-.])/,
  /^claude-3-(?:opus|sonnet|haiku)(?:$|[-.])/,
  /^claude-2(?:$|[-.])/,
  /^gemini-1\.[05](?:$|[-.])/,
  /^gemini-2\.0-flash(?:-lite|-exp|-001)?$/,
  /^qwen-(?:max|plus|turbo|long)(?:$|-latest$|-2024|-0)/,
  /^qwen2(?:\.5)?(?:$|[-.:])/,
  /^qwen3(?:[.-][a-z0-9]+)*-instruct(?:$|[-.])/,
  /^deepseek-chat(?:$|[-.])/,
  /^deepseek-v3(?:-0324)?$/,
  /^glm-4(?:$|-plus|-air|-flash|-long|-0520)/,
];

const FIXED_REASONING_PATTERNS: RegExp[] = [
  /^deepseek-reasoner(?:$|[-.])/,
  /^deepseek-r1(?:$|[-.:])/,
  /^qwq(?:$|[-.:])/,
  /^gemini-2\.0-flash-thinking(?:$|[-.])/,
  /^glm-z1(?:$|[-.])/,
  /^o1-(?:mini|preview)(?:$|[-.])/,
];

const EFFORT_ONLY_PATTERNS: RegExp[] = [
  /^o1(?:$|-pro|-\d{4})/,
  /^o3(?:$|[-.])/,
  /^o4-mini(?:$|[-.])/,
  /^gpt-5(?:$|[-.])/,
  /^gemini-2\.5-pro(?:$|[-.])/,
  /^gemini-3(?:\.0)?-pro(?:$|[-.])/,
  /^grok-3-mini(?:$|[-.])/,
  /^qwen3(?:[.-][a-z0-9]+)*-thinking(?:$|[-.])/,
];

const HYBRID_THINKING_PATTERNS: RegExp[] = [
  /^qwen3(?:$|[-.:])/,
  /^qwen-plus-202[5-9]/,
  /^qwen-turbo-202[5-9]/,
  /^claude-3[.-]7-sonnet(?:$|[-.])/,
  /^claude-(?:sonnet|opus)-4(?:$|[-.])/,
  /^claude-haiku-4[.-]5(?:$|[-.])/,
  /^claude-4(?:$|[-.])/,
  /^gemini-2\.5-flash(?:$|[-.])/,
  /^gemini-3(?:\.0)?-flash(?:$|[-.])/,
  /^glm-4\.[5-9](?:$|[-.])/,
  /^glm-5(?:$|[-.])/,
  /^doubao-seed-1[.-]6(?:$|[-.])/,
  /^doubao-1[.-]5-thinking(?:$|[-.])/,
  /^deepseek-v3\.[12](?:$|[-.])/,
];

const OLLAMA_THINK_PATTERNS: RegExp[] = [
  /^qwen3(?:$|[-.:])/,
  /^deepseek-r1(?:$|[-.:])/,
  /^qwq(?:$|[-.:])/,
  /^magistral(?:$|[-.:])/,
  /^gpt-oss(?:$|[-.:])/,
];

function extractBaseUrlHost(baseUrl: string): string {
  const raw = (baseUrl || "").trim();
  if (!raw) return "";
  try {
    return new URL(raw.includes("://") ? raw : `https://${raw}`).hostname.toLowerCase();
  } catch {
    return "";
  }
}

function normalizeModelStem(model: string): string {
  let cleaned = (model || "").trim().toLowerCase();
  if (!cleaned) return "";
  if (cleaned.startsWith("models/")) cleaned = cleaned.slice("models/".length);
  const slash = cleaned.lastIndexOf("/");
  if (slash >= 0) cleaned = cleaned.slice(slash + 1);
  return cleaned;
}

function resolveThinkingProtocol(provider: string, host: string, stem: string): string {
  const p = (provider || "").trim().toLowerCase();
  if (p === "ollama") return "ollama_think";
  if (p === "dashscope" || host.includes("dashscope") || host.endsWith("aliyuncs.com")) return "dashscope_thinking";
  if (p === "claude" || host.includes("anthropic.com")) return "anthropic_thinking";
  if (p === "zhipu" || host.includes("bigmodel.cn")) return "zhipu_thinking";
  if (p === "gemini" || host.includes("generativelanguage.googleapis.com")) return "gemini_thinking";
  if (host.includes("volces.com") || host.includes("volcengine") || stem.startsWith("doubao-")) return "doubao_thinking";
  if (p === "siliconflow" || host.endsWith("siliconflow.cn") || host.endsWith("siliconflow.com")) {
    if (/^(?:qwen3|glm-4\.[5-9]|glm-5|deepseek-v3\.[12])/.test(stem)) return "dashscope_thinking";
    return "openai_effort";
  }
  if (/^glm-(?:4\.[5-9]|5)/.test(stem)) return "zhipu_thinking";
  if (stem.startsWith("qwen3")) return "dashscope_thinking";
  return "openai_effort";
}

/** 识别指定服务商与模型是否支持思考档位及真实可选档位（优先读 /api/models/catalog 实时元数据）。 */
export function detectThinkingCapability(args: {
  provider: string;
  baseUrl?: string;
  model: string;
  catalogCapabilities?: Record<string, ThinkingCapability> | null;
}): ThinkingCapability {
  const rawModel = (args.model || "").trim();
  if (!rawModel) {
    return { supported: false, levels: [], recommended: "", protocol: "none", source: "unknown" };
  }
  const live = args.catalogCapabilities?.[rawModel];
  if (live && typeof live.supported === "boolean") {
    return {
      supported: live.supported,
      levels: Array.isArray(live.levels) ? [...live.levels] : [],
      recommended: text(live.recommended),
      protocol: text(live.protocol, "none"),
      source: text(live.source, "catalog_meta"),
      fixed_thinking: Boolean(live.fixed_thinking),
    };
  }
  const providerName = (args.provider || "").trim().toLowerCase();
  const host = extractBaseUrlHost(args.baseUrl || "");
  const stemWithTag = normalizeModelStem(rawModel);
  const stem = stemWithTag.includes(":") ? stemWithTag.split(":", 1)[0] : stemWithTag;

  if (providerName === "ollama") {
    if (OLLAMA_THINK_PATTERNS.some((pat) => pat.test(stem))) {
      return {
        supported: true,
        levels: [...OLLAMA_THINKING_LEVELS],
        recommended: "off",
        protocol: "ollama_think",
        source: "builtin_rules",
      };
    }
    return { supported: false, levels: [], recommended: "", protocol: "none", source: "builtin_rules" };
  }

  if (NON_THINKING_PATTERNS.some((pat) => pat.test(stem))) {
    return { supported: false, levels: [], recommended: "", protocol: "none", source: "builtin_rules" };
  }
  if (FIXED_REASONING_PATTERNS.some((pat) => pat.test(stem))) {
    return { supported: false, levels: [], recommended: "", protocol: "none", source: "builtin_rules", fixed_thinking: true };
  }

  const protocol = resolveThinkingProtocol(providerName, host, stem);
  if (EFFORT_ONLY_PATTERNS.some((pat) => pat.test(stem))) {
    return {
      supported: true,
      levels: [...EFFORT_ONLY_THINKING_LEVELS],
      recommended: "low",
      protocol,
      source: "builtin_rules",
    };
  }
  if (HYBRID_THINKING_PATTERNS.some((pat) => pat.test(stem)) || stemWithTag.endsWith(":thinking")) {
    return {
      supported: true,
      levels: [...HYBRID_THINKING_LEVELS],
      recommended: "off",
      protocol,
      source: "builtin_rules",
    };
  }
  return { supported: false, levels: [], recommended: "", protocol: "none", source: "unknown" };
}

const THINKING_PILL_DISPLAY_ORDER = ["off", "low", "medium", "high", "on", "auto"];

/** 把模型支持的真实思考档位转成胶囊分段按钮（推荐档标注「（推荐）」，跟随默认放末尾）。 */
export function resolveThinkingPillOptions(
  capability: ThinkingCapability,
): { value: string; label: string; title: string }[] {
  if (!capability.supported || !capability.levels.length) return [];
  const allowed = new Set(capability.levels);
  const ordered = [
    ...THINKING_PILL_DISPLAY_ORDER.filter((level) => allowed.has(level)),
    ...capability.levels.filter((level) => !THINKING_PILL_DISPLAY_ORDER.includes(level)),
  ];
  return ordered.map((level) => {
    const rec = capability.recommended === level;
    if (level === "off") {
      return {
        value: "off",
        label: rec ? t("关闭（推荐）") : t("关闭思考"),
        title: rec ? t("关闭思考，直接输出译文（文档翻译推荐）") : t("关闭思考，直接输出译文"),
      };
    }
    if (level === "low") {
      return {
        value: "low",
        label: rec ? t("低（推荐）") : t("低"),
        title: rec ? t("低档思考，兼顾速度与准确度（文档翻译推荐）") : t("低档思考"),
      };
    }
    if (level === "medium") {
      return { value: "medium", label: t("中"), title: t("中档思考") };
    }
    if (level === "high") {
      return { value: "high", label: t("高"), title: t("高档思考，适合复杂专业文本，速度较慢且费用更高") };
    }
    if (level === "on") {
      return { value: "on", label: t("开启"), title: t("开启思考模式") };
    }
    return { value: "auto", label: t("跟随默认"), title: t("跟随模型默认行为") };
  });
}

/** 将已保存的思考档位收敛到当前模型真实支持的胶囊值（向后兼容旧版 on -> medium，纯推理型不选中假 off）。 */
export function resolveActiveThinkingValue(stored: string, capability: ThinkingCapability): string {
  const normalized = (stored || "auto").trim().toLowerCase();
  if (capability.levels.includes(normalized)) return normalized;
  if (normalized === "on" && capability.levels.includes("medium")) return "medium";
  if (capability.levels.includes("auto")) return "auto";
  return capability.recommended || capability.levels[0] || "auto";
}

// 角色中文原名。settings.ts 的 MODEL_ROLE_LABELS 已随界面语言翻译，只能用于显示；
// 跟随连接的默认名称要存进设置，必须用这份中文原文，显示时再 tx()。
const MODEL_ROLE_LABELS_ZH: Record<string, string> = {
  translation: "文本翻译（Excel / Word / PPT / PDF / CAD）", // i18n-ignore 存进设置的值
  cleaner: "记忆库清洗", // i18n-ignore 存进设置的值
  image: "图像翻译", // i18n-ignore 存进设置的值
  pdf_review: "图像翻译审核", // i18n-ignore 存进设置的值
};

// 「PDF 改用按页自动选择」：PDF 翻译方式改成按页自动选择，能提取文字的页和图纸由程序用段落重排、转成
// Word 或原位替换，不用图像模型；扫描页仍交给图像模型——没有可用的图像模型时保留原样，完成后列出来。
const TEXT_ROUTE_PDF_PATCH = { translation_route: "auto" };
// 工作区缓存着一份 PDF 设置，改完发这个事件让它跟着换（见 workspace.ts）。
const PDF_ROUTES_CHANGED_EVENT = "xlt:pdf-routes-changed";

function pdfUsesTextRoutes(): boolean {
  return text(record(settings?.pdf).translation_route) === "auto";
}

function buildUseTextRoutesButton(): HTMLElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "resume-link";
  button.textContent = t("PDF 改为按页自动选择");
  button.title = t("PDF 翻译方式改为「按页自动选择」：文字页和图纸由程序重新排版或原位替换，不使用图像模型。");
  button.addEventListener("click", () => void reRenderAfter(async () => {
    await persistSettings({ pdf: TEXT_ROUTE_PDF_PATCH });
    window.dispatchEvent(new CustomEvent(PDF_ROUTES_CHANGED_EVENT, { detail: record(settings?.pdf) }));
    showToast({ message: t("PDF 翻译方式已改为「按页自动选择」：文字页和图纸不再使用图像模型。") });
  }));
  return button;
}

function savedAccessMode(role: string): string {
  const selected = activeConnection(role);
  if (selected?.connection_mode) {
    return selected.connection_mode === "follow"
      ? `${FOLLOW_PREFIX}${selected.source_role || "translation"}`
      : selected.connection_mode;
  }
  const saved = record(modelRoles[role]);
  const source = text(saved.source_role, "independent");
  if (source !== "independent") return `${FOLLOW_PREFIX}${source}`;
  return text(saved.mode, "cloud");
}

function accessMode(role: string): string {
  return modelAccessDraft[role] ?? savedAccessMode(role);
}

function accessFollowSource(role: string): string {
  const value = accessMode(role);
  return value.startsWith(FOLLOW_PREFIX) ? value.slice(FOLLOW_PREFIX.length) : "independent";
}

// 用途的短名（分段控件、卡片标题、「X 当前使用的连接」里用）；全名带适用范围，见 MODEL_ROLE_LABELS。
const MODEL_ROLE_SHORT_LABELS: Record<string, string> = localized(() => ({
  translation: t("文本翻译"),
  cleaner: t("记忆库清洗"),
  image: t("图像翻译"),
  pdf_review: t("图像翻译审核"),
}));
// 用途卡第二行开头的适用范围（跟随别的用途时改写「跟随…」）。
const MODEL_ROLE_SCOPES: Record<string, string> = localized(() => ({
  translation: "Excel / Word / PPT / PDF / CAD",
  cleaner: t("记忆库词条"),
  image: t("扫描页和图片"),
  pdf_review: t("逐页审核"),
}));

// 「连接」一节说明里每种用途做什么、要什么能力的模型。图像翻译那张卡容易被当成
// 「翻译 PDF 都要配」，写明转成 Word、原位替换用不到它（反馈 #16）。
const MODEL_ROLE_PURPOSES: Record<string, string> = localized(() => ({
  translation: t("用于翻译文字内容，包括 Excel、Word、PPT、CAD 及 PDF 的各种翻译方式（图像翻译也先由它把页面上的字翻好）；使用文字模型即可。能识别图片时，扫描页上的字也由它读，读得更准。"),
  cleaner: t("用于整理记忆库中的译文，以及为文中反复出现的词确定统一译法；建议选用能力较强的模型。"),
  image: t("用于 PDF「全部用图像翻译」和图片文件，需使用能生成图片的模型。PDF 翻译方式为「按页自动选择」时，只有扫描页和换方式的页会用到它。"),
  pdf_review: t("用于逐页核对重新生成的译文图片与原页内容是否一致，需使用能识别图片的模型。文本翻译模型不能识别图片时，扫描页上的字也由它读。"),
}));

/** 连接方式的选项。label 是完整说法（下拉、悬停提示），short 是分段控件里放得下的短说法。 */
function accessModeOptions(role: string): { value: string; label: string; short: string }[] {
  const saved = record(modelRoles[role]);
  const sources = Array.isArray(saved.source_role_options)
    ? (saved.source_role_options as unknown[]).map((item) => text(item))
    : ["independent"];
  const options = [{ value: "cloud", label: t("云端 API"), short: t("云端 API") }];
  if (saved.supports_local !== false) {
    options.push({ value: "local", label: t("本地模型"), short: t("本地模型") });
  }
  for (const source of sources) {
    if (source === "independent") continue;
    options.push({
      value: `${FOLLOW_PREFIX}${source}`,
      label: t("跟随{0}", MODEL_ROLE_LABELS[source] || source),
      short: t("跟随{0}", MODEL_ROLE_SHORT_LABELS[source] || source),
    });
  }
  return options;
}

function roleConnections(role: string): PoolConnection[] {
  const raw = record(modelRoles[role]).connections;
  return Array.isArray(raw) ? (raw as PoolConnection[]) : [];
}

function activeConnection(role: string): PoolConnection | null {
  const connections = roleConnections(role);
  if (!connections.length) return null;
  const wanted = selectedConnection[role];
  return connections.find((item) => item.id === wanted) ?? connections[0];
}

// 当前选中的是不是非主用连接。提交队列需要这个信息保留旧版主连接的密钥回退作用域。
function editableSecondaryConnection(role: string): PoolConnection | null {
  const selected = activeConnection(role);
  return selected && !selected.primary ? selected : null;
}

function modelCatalogConnectionKey(args: { role: string; mode: string; provider: string; baseUrl: string }): string {
  return [args.role, args.mode, args.provider, args.baseUrl.trim().replace(/\/$/, "")].join("|");
}

function modelCatalogConnectionForRole(role: string): string {
  const payload = record(modelRoles[role]);
  const selected = activeConnection(role);
  if (selected) {
    return modelCatalogConnectionKey({
      role,
      mode: selected.connection_mode || "cloud",
      provider: selected.provider,
      baseUrl: selected.base_url,
    });
  }
  return modelCatalogConnectionKey({
    role,
    mode: text(payload.mode, "cloud"),
    provider: text(payload.provider),
    baseUrl: text(payload.base_url),
  });
}

function clearModelCatalog(role: string, message = t("尚未获取当前连接的模型列表。")): void {
  delete modelCatalog[role];
  delete modelCatalogCapabilities[role];
  delete modelCatalogConnection[role];
  modelCatalogMessage[role] = message;
}

/** 统计非主用途的自定义模型覆盖数与全部备用连接数，用于折叠摘要轻提示防迷路。 */
export function summarizeRoleOverridesAndFailover(
  roles: Record<string, JsonObject>,
): { customRoleCount: number; backupConnectionCount: number } {
  let customRoleCount = 0;
  let backupConnectionCount = 0;
  for (const roleKey of MODEL_ROLE_ORDER) {
    const payload = record(roles[roleKey]);
    const conns = Array.isArray(payload.connections) ? (payload.connections as PoolConnection[]) : [];
    if (conns.length > 1) backupConnectionCount += conns.length - 1;
    if (roleKey === "translation") continue;
    const primary = conns[0];
    const hasCustomModel = Boolean((primary ? primary.model : text(payload.model)).trim());
    const hasIndependentEndpoint = primary
      ? primary.connection_mode === "local" || (primary.connection_mode === "cloud" && (primary.has_api_key || hasCustomModel))
      : hasCustomModel;
    if (hasCustomModel || hasIndependentEndpoint || conns.length > 1) {
      customRoleCount += 1;
    }
  }
  return { customRoleCount, backupConnectionCount };
}

export function renderModelsPage(host: HTMLElement): void {
  // 导入导出的是整套模型服务，挂在主卡右上角，保留加密限期分享与防二次传播全能力。
  const exportBtn = createButton({ label: t("导出配置"), icon: "upload", size: "mini" });
  exportBtn.addEventListener("click", () => openMenu(exportBtn, [
    { label: t("导出（不含密钥）"), description: t("可放心分享，导入方需自行填写密钥。"), onSelect: () => void exportModelConfig(false) },
    { label: t("导出（含密钥）"), description: t("含密钥的文件将加密，默认有效期 30 天；从他人配置导入的密钥不会再次导出。"), onSelect: () => void exportModelConfig(true) },
  ], { width: 300 }));

  const role = modelRole;
  const rolePayload = record(modelRoles[role]);
  const engine = record(settings?.engine);
  const selected = activeConnection(role);
  const access = accessMode(role);
  const sourceRole = accessFollowSource(role);
  const following = sourceRole !== "independent";
  const followConnection = following ? roleConnections(sourceRole)[0] : null;
  const followedProvider = followConnection?.provider || selected?.provider || "";
  const cloudMode = access === "cloud" || (following && !LOCAL_PROVIDERS.includes(followedProvider));
  const provider = role === "translation"
    ? (cloudMode ? text(engine.cloud_provider, "custom_openai") : text(engine.local_provider, "ollama"))
    : text(rolePayload.provider, cloudMode ? "custom_openai" : "ollama");
  const baseUrl = role === "translation"
    ? (cloudMode ? text(engine.cloud_base_url) : text(engine.local_base_url))
    : text(rolePayload.base_url);
  const model = role === "translation"
    ? (cloudMode ? text(engine.cloud_model) : text(engine.local_model))
    : text(rolePayload.model);
  const providers = cloudMode ? CLOUD_PROVIDERS : LOCAL_PROVIDERS;

  const secondaryConnection = editableSecondaryConnection(role);
  const secondaryId = secondaryConnection?.id ?? "";
  const formProvider = following
    ? (followedProvider || provider)
    : cloudMode
      ? (selected?.connection_mode === "cloud" ? selected.provider : selected?.own_cloud_provider || (selected ? "custom_openai" : provider))
      : (selected?.own_local_provider || (selected?.connection_mode === "local" ? selected.own_provider : "") || "ollama");
  const formBaseUrl = following
    ? (followConnection ? followConnection.base_url : selected?.base_url ?? baseUrl)
    : cloudMode
      ? (selected?.connection_mode === "cloud" ? selected.base_url : selected?.own_cloud_base_url ?? baseUrl)
      : (selected?.own_local_base_url || (selected?.connection_mode === "local" ? selected.own_base_url : "") || LOCAL_PROVIDER_BASE_URL_DEFAULTS[formProvider] || "");
  const formModel = following
    ? (selected?.model ?? model)
    : cloudMode
      ? (selected?.connection_mode === "cloud" ? selected.model : selected?.own_cloud_model || (selected ? "" : model))
      : (selected?.own_local_model || (selected?.connection_mode === "local" ? selected.own_model : "") || "");

  const accessDirty = () => modelAccessDraft[role] !== undefined && modelAccessDraft[role] !== savedAccessMode(role);
  const isPrimaryTranslation = role === "translation" && !secondaryConnection;

  const topActions: HTMLElement[] = [];
  if (role !== "translation") {
    topActions.push(createButton({
      label: t("返回主力模型"),
      size: "mini",
      variant: "ghost",
      onClick: () => {
        setModelRole("translation");
        setModelPillSettingsRole("translation");
        renderBody();
      },
    }));
  }
  topActions.push(
    exportBtn,
    createButton({ label: t("导入配置"), icon: "down", size: "mini", onClick: () => importModelConfig() }),
  );

  // ---- 首屏主卡：聚焦 3 要素（服务商 → API 密钥 → 默认模型），粘贴即测通并自动保存 ----
  const connSec = sec({
    title: isPrimaryTranslation
      ? t("主力翻译模型")
      : secondaryConnection
        ? t("{0} · {1}", MODEL_ROLE_SHORT_LABELS[role] || role, tx(secondaryConnection.display_label || secondaryConnection.label) || t("备用连接"))
        : t("模型配置 · {0}", MODEL_ROLE_SHORT_LABELS[role] || role),
    desc: isPrimaryTranslation
      ? t("选择服务商并粘贴 API 密钥，自动拉取可用模型并验证保存；Excel、Word、PPT、PDF 与 CAD 默认共用此模型。")
      : [t("{0}当前使用的连接。", MODEL_ROLE_SHORT_LABELS[role] || role), MODEL_ROLE_PURPOSES[role] ?? ""]
        .filter(Boolean)
        .join(isChineseLocale() ? "" : " "),
    actions: topActions,
    className: "model-primary-sec",
  });
  const detailCard = connSec.root;
  const detailBody = document.createElement("div");
  detailBody.className = "conn-form";
  detailBody.dataset.modelForm = role;
  connSec.body.append(detailBody);

  // 连接方式（收纳在「高级」折叠区中，切回云端/本地/跟随时即刻自动保存）。
  const accessOptions = accessModeOptions(role);
  const onAccessChange = (value: string) => {
    modelAccessDraft[role] = value;
    renderBody();
    if (!selected) return;
    void reRenderAfter(async () => {
      await ensureFormSavedBeforeCatalog();
      showToast({ message: t("已自动保存 · {0}", new Date().toLocaleTimeString(localeTag(), { hour: "2-digit", minute: "2-digit" })) });
    }, { preserveDraft: false });
  };
  const accessControl: HTMLElement = accessOptions.length <= 5
    ? createSegmented({
      options: accessOptions.map((option) => ({ value: option.value, label: option.short })),
      value: access,
      ariaLabel: t("连接方式"),
      onChange: onAccessChange,
      motionKey: `models.access.${role}`,
    })
    : createDropdown({ options: accessOptions, value: access, onChange: onAccessChange }).root;
  if (accessControl.classList.contains("seg")) {
    const buttons = accessControl.querySelectorAll<HTMLButtonElement>("button");
    accessOptions.forEach((option, index) => { if (buttons[index]) buttons[index].title = option.label; });
  }
  const accessBar = createField(t("连接方式"), accessControl);
  accessBar.classList.add("access-field", "span2");
  const accessLabel = accessBar.querySelector("label")!;
  accessLabel.append(hintBadge(t("选择「跟随」时，将沿用另一用途主用连接的服务商、地址和密钥，只需单独选择模型。")));
  const accessDirtyChip = createChip({ label: t("未保存"), tone: "warn" });
  if (accessDirty()) accessLabel.append(accessDirtyChip);

  const coreGrid = document.createElement("div");
  coreGrid.className = "grid2 model-core-grid";

  let onProviderChange: (value: string) => void = () => {};
  let openConnAdvancedFold: (() => void) | null = null;
  setApplyProviderDerivedState(() => {});
  const providerFieldHandle = selectField(
    cloudMode ? t("服务商") : t("本地运行器"),
    providers.map((item) => ({ value: item, label: providerLabel(item) })),
    formProvider,
    (value) => onProviderChange(value),
    { disabled: following },
  );
  const providerSelectEl = providerFieldHandle.select;
  providerSelectEl.id = "settings-model-provider";
  providerSelectEl.dataset.formScope = `${role}|${cloudMode ? "cloud" : "local"}|${selected?.id ?? ""}`;
  coreGrid.append(providerFieldHandle.root);

  const keyLink = document.createElement("button");
  keyLink.type = "button";
  keyLink.className = "resume-link";
  keyLink.textContent = t("获取 ↗ API 密钥");
  providerFieldHandle.root.querySelector("label")?.append(keyLink);
  const keyPage = () => (cloudMode && !following
    ? apiKeyPageFor(providerSelectEl.value, baseUrlField?.input.value ?? formBaseUrl)
    : "");
  const paintKeyLink = () => {
    const url = keyPage();
    keyLink.hidden = !url;
    keyLink.title = url;
  };
  keyLink.addEventListener("click", () => {
    const url = keyPage();
    if (url) void openExternalUrl(url);
  });

  const baseUrlDisabledByProvider = cloudMode && providerBaseUrlDisabled.has(formProvider);
  const baseUrlField = textField(
    "Base URL",
    baseUrlDisabledByProvider ? "" : formBaseUrl,
    () => undefined,
    {
      placeholder: baseUrlDisabledByProvider ? disabledBaseUrlPlaceholder() : "https://.../v1",
      disabled: following || baseUrlDisabledByProvider,
    },
  );
  baseUrlField.input.id = "settings-model-base-url";
  const baseUrlLabel = baseUrlField.root.querySelector("label");
  let baseUrlHint: HTMLElement | null = null;
  const paintBaseUrlHint = (providerId: string) => {
    baseUrlHint?.remove();
    baseUrlHint = null;
    const hint = cloudMode && !following ? baseUrlHintFor(providerId) : "";
    if (hint && baseUrlLabel) {
      baseUrlHint = hintBadge(hint);
      baseUrlLabel.append(baseUrlHint);
    }
  };
  const baseUrlCombo = document.createElement("div");
  baseUrlCombo.className = "combo";
  baseUrlField.input.parentElement?.insertBefore(baseUrlCombo, baseUrlField.input);
  baseUrlCombo.append(baseUrlField.input);
  const baseUrlCaret = document.createElement("button");
  baseUrlCaret.type = "button";
  baseUrlCaret.className = "combo-caret";
  baseUrlCaret.setAttribute("aria-label", t("展开常用地址"));
  baseUrlCaret.title = t("从常用地址中选择");
  baseUrlCaret.append(icon("chev", { size: "sm" }));
  baseUrlCombo.append(baseUrlCaret);
  let baseUrlOptionsProvider = formProvider;
  baseUrlCaret.addEventListener("click", () => {
    const options = baseUrlOptionsFor(baseUrlOptionsProvider);
    if (!options.length || baseUrlField.input.disabled) return;
    openMenu(
      baseUrlCombo,
      options.map((option) => ({
        label: option.label,
        description: option.url,
        onSelect: () => {
          baseUrlField.input.value = option.url;
          baseUrlField.input.dispatchEvent(new Event("input", { bubbles: true }));
          baseUrlField.input.dispatchEvent(new Event("change", { bubbles: true }));
        },
      })),
      { width: baseUrlCombo.getBoundingClientRect().width, maxHeight: 280 },
    );
  });
  const paintBaseUrlOptions = (providerId: string) => {
    baseUrlOptionsProvider = providerId;
    baseUrlCaret.hidden = !(cloudMode && !following && baseUrlOptionsFor(providerId).length);
    baseUrlCombo.classList.toggle("no-caret", baseUrlCaret.hidden);
  };
  paintBaseUrlHint(formProvider);
  paintBaseUrlOptions(formProvider);
  setApplyProviderDerivedState((value) => {
    if (!cloudMode) return;
    paintBaseUrlHint(value);
    paintBaseUrlOptions(value);
    if (providerBaseUrlDisabled.has(value)) {
      baseUrlField.input.disabled = true;
      baseUrlField.input.placeholder = disabledBaseUrlPlaceholder();
      return;
    }
    baseUrlField.input.disabled = following;
    baseUrlField.input.placeholder = "https://.../v1";
  });
  onProviderChange = (value) => {
    if (!cloudMode) {
      const localDefault = LOCAL_PROVIDER_BASE_URL_DEFAULTS[value];
      if (localDefault) baseUrlField.input.value = localDefault;
      return;
    }
    applyProviderDerivedState(value);
    baseUrlField.input.value = providerBaseUrlDisabled.has(value)
      ? ""
      : providerBaseUrlDefaults[value] ?? "";
    if (value !== "custom_openai") modelNameField.input.value = "";
    // 切换到「自定义配置」或带多个可选地址的服务商时，自动展开「高级」让地址触手可及。
    if (value === "custom_openai" || baseUrlOptionsFor(value).length > 0) {
      openConnAdvancedFold?.();
    }
    paintKeyLink();
  };

  let apiKeyField: HTMLInputElement | null = null;
  if (cloudMode) {
    const preview = text(selected?.api_key_preview);
    const keyInput = document.createElement("input");
    keyInput.type = "password";
    keyInput.autocomplete = "off";
    keyInput.placeholder = apiKeyPlaceholder(selected, following, preview);
    keyInput.disabled = following;
    keyInput.id = "settings-model-api-key";
    apiKeyField = keyInput;
    const keyField = fieldWithHint(
      t("API 密钥"),
      keyInput,
      t("粘贴后将自动保存并验证连接；留空表示沿用已保存的密钥。密钥仅保存在本机密钥存储中，不随配置导出（选择「导出（含密钥）」时除外）。"),
    );
    coreGrid.append(keyField);
  }

  const modelNameField = textField(
    isPrimaryTranslation ? t("默认模型") : t("模型名称"),
    formModel,
    () => undefined,
    {
      placeholder: cloudMode ? t("输入模型 ID") : t("例如 qwen2.5:7b"),
      hint: t("点击右侧箭头可展开候选列表；列表中没有的模型也可手动输入。"),
    },
  );
  modelNameField.input.id = "settings-model-name";
  const catalogConnection = modelCatalogConnectionForRole(role);
  const renderedBaseUrl = baseUrlField.input.value;
  const catalogStillMatches = () => modelCatalogConnection[role] === catalogConnection
    && providerSelectEl.value === formProvider
    && baseUrlField.input.value === renderedBaseUrl;
  const currentCatalog = () => (catalogStillMatches() ? modelCatalog[role] || [] : []);
  attachModelNameDropdown(modelNameField.input, currentCatalog);
  baseUrlField.input.addEventListener("input", paintKeyLink);
  paintKeyLink();

  // 自定义接口或本地模型需要首屏直接填 Base URL；主流云端服务商已有默认地址，Base URL 收纳进「高级」保持首屏 3 要素极简。
  const showBaseUrlInPrimary = !cloudMode || formProvider === "custom_openai";
  coreGrid.append(modelNameField.root);
  if (showBaseUrlInPrimary) {
    coreGrid.append(baseUrlField.root);
  } else {
    modelNameField.root.classList.add("span2");
  }

  // 全服务商自适应思考档位（C-13 ① 方案 1）：位于首屏「默认模型 / 模型名称」正下方。
  // 普通非思考模型或空模型时完全隐藏（0 高度、0 占位）；支持思考的模型平滑浮现真实档位胶囊，点选即自动保存。
  let currentThinkingValue = text(selected?.own_thinking, "auto");
  const thinkingSegHost = document.createElement("div");
  const thinkingRow = createField(t("思考档位"), thinkingSegHost);
  thinkingRow.id = "settings-model-thinking-row";
  thinkingRow.classList.add("thinking-tier-field", "span2");
  thinkingRow.dataset.thinkingRow = "true";
  thinkingRow.hidden = true;
  thinkingRow.querySelector("label")?.append(
    hintBadge(t("控制模型回复前的推理深度。文档翻译通常选择推荐档位更快、更省费用，且格式更稳定。")),
  );
  coreGrid.append(thinkingRow);

  const selectedServerCap = (() => {
    const rawCap = (selected as unknown as JsonObject | null)?.thinking_capability;
    if (!rawCap || typeof rawCap !== "object" || Array.isArray(rawCap)) return null;
    const capObj = rawCap as Record<string, unknown>;
    if (typeof capObj.supported !== "boolean") return null;
    return capObj as unknown as ThinkingCapability;
  })();

  let lastThinkingSig = "";
  let saveThinkingSelection: (() => void) | null = null;
  const paintThinkingRow = (animate = false) => {
    if (following) {
      thinkingRow.hidden = true;
      lastThinkingSig = "";
      clearElement(thinkingSegHost);
      return;
    }
    const activeProvider = providerSelectEl.value;
    const activeBaseUrl = baseUrlField.input.value;
    const activeModel = modelNameField.input.value.trim();
    const liveCatalogCaps = catalogStillMatches() ? modelCatalogCapabilities[role] : null;
    let effectiveCaps = liveCatalogCaps;
    if (
      (!effectiveCaps || !effectiveCaps[activeModel])
      && selectedServerCap
      && activeModel
      && activeModel === formModel
      && activeProvider === formProvider
      && activeBaseUrl === renderedBaseUrl
    ) {
      effectiveCaps = { ...(effectiveCaps || {}), [activeModel]: selectedServerCap };
    }
    const capability = detectThinkingCapability({
      provider: activeProvider,
      baseUrl: activeBaseUrl,
      model: activeModel,
      catalogCapabilities: effectiveCaps,
    });
    const options = resolveThinkingPillOptions(capability);
    if (!capability.supported || !options.length) {
      thinkingRow.hidden = true;
      lastThinkingSig = "";
      clearElement(thinkingSegHost);
      return;
    }
    const activeValue = resolveActiveThinkingValue(currentThinkingValue, capability);
    const sig = `${options.map((o) => `${o.value}:${o.label}`).join("|")}=${activeValue}`;
    const wasHidden = thinkingRow.hidden;
    if (sig === lastThinkingSig && !wasHidden) return;
    lastThinkingSig = sig;
    const segControl = createSegmented({
      options: options.map((option) => ({ value: option.value, label: option.label })),
      value: activeValue,
      ariaLabel: t("思考档位"),
      motionKey: `models.thinking.${role}.${selected?.id ?? ""}`,
      onChange: (value) => {
        currentThinkingValue = value;
        lastThinkingSig = `${options.map((o) => `${o.value}:${o.label}`).join("|")}=${value}`;
        saveThinkingSelection?.();
      },
    });
    segControl.id = "settings-model-thinking";
    segControl.classList.add("thinking-seg");
    const buttons = segControl.querySelectorAll<HTMLButtonElement>("button");
    options.forEach((option, index) => {
      if (!buttons[index]) return;
      buttons[index].title = option.title;
      buttons[index].dataset.thinkingLevel = option.value;
    });
    clearElement(thinkingSegHost);
    thinkingSegHost.append(segControl);
    thinkingRow.hidden = false;
    if (animate && wasHidden && motionAllowed() && typeof thinkingRow.animate === "function") {
      thinkingRow.animate(
        [
          { opacity: 0, transform: "translateY(-4px)" },
          { opacity: 1, transform: "translateY(0)" },
        ],
        { duration: 180, easing: "ease-out" },
      );
    }
  };
  paintThinkingRow(false);
  modelNameField.input.addEventListener("input", () => paintThinkingRow(true));
  modelNameField.input.addEventListener("change", () => paintThinkingRow(true));
  providerSelectEl.addEventListener("change", () => paintThinkingRow(true));
  baseUrlField.input.addEventListener("input", () => paintThinkingRow(true));
  baseUrlField.input.addEventListener("change", () => paintThinkingRow(true));

  detailBody.append(coreGrid);

  // ---- 高级字段（收纳进「高级」折叠区：连接方式、接口地址、协议、连接名称） ----
  const advancedGrid = document.createElement("div");
  advancedGrid.className = "grid2";
  advancedGrid.append(accessBar);
  if (!showBaseUrlInPrimary) {
    baseUrlField.root.classList.add("span2");
    advancedGrid.append(baseUrlField.root);
  }

  let apiModeSelect: HTMLSelectElement | null = null;
  let apiModeRoot: HTMLElement | null = null;
  const currentApiMode = text(
    following ? followConnection?.api_mode || selected?.api_mode : selected?.connection_mode === "cloud" ? selected.api_mode : selected?.own_cloud_api_mode || (selected ? "auto" : rolePayload.api_mode),
    "auto",
  );
  if (cloudMode) {
    const apiModeField = selectField(
      t("文本请求协议"),
      [
        { value: "auto", label: t("自动识别") },
        { value: "chat", label: "Chat Completions" },
        { value: "responses", label: "Responses" },
      ],
      currentApiMode,
      () => undefined,
      { disabled: following, hint: t("如不确定，请选择「自动识别」；仅在服务商明确要求时手动指定。") },
    );
    apiModeSelect = apiModeField.select;
    apiModeRoot = apiModeField.root;
    advancedGrid.append(apiModeRoot);
  }

  const labelField = textField(t("连接名称"), selected?.label ?? "", () => undefined, { placeholder: t("例如 主账号 / 备用厂商") });
  const connectionLabelField = labelField.input;
  connectionLabelField.id = "settings-model-connection-label";
  labelField.root.classList.add("span2");
  advancedGrid.append(labelField.root);

  const connAdvancedBody = document.createElement("div");
  connAdvancedBody.className = "model-adv-body";
  connAdvancedBody.append(advancedGrid);

  if (role !== "cleaner") {
    const rateNote = document.createElement("p");
    rateNote.className = "sec-note rate-pointer";
    rateNote.append(document.createTextNode(t("速率与批次节奏在「翻译参数」中设置。")));
    const goto = document.createElement("button");
    goto.type = "button";
    goto.className = "resume-link";
    goto.textContent = t("前往");
    goto.addEventListener("click", () => openSettingsPage("rate", role === "translation" ? "excel" : "pdf"));
    rateNote.append(goto);
    connAdvancedBody.append(rateNote);
  }

  const advMetaParts: string[] = [];
  if (access === "local") advMetaParts.push(t("本地模型"));
  else if (following) advMetaParts.push(t("跟随{0}", MODEL_ROLE_SHORT_LABELS[sourceRole] || sourceRole));
  if (cloudMode && !following && formBaseUrl && formBaseUrl !== (providerBaseUrlDefaults[formProvider] ?? "")) {
    advMetaParts.push(t("自定义地址"));
  }
  if (cloudMode && currentApiMode !== "auto") {
    advMetaParts.push(currentApiMode === "responses" ? "Responses" : "Chat Completions");
  }
  const connAdvancedFold = settingsFold(`model-conn-advanced:${role}`, {
    title: t("高级"),
    meta: advMetaParts.length ? advMetaParts.join(" · ") : t("连接方式、接口地址与协议"),
    content: connAdvancedBody,
  });
  connAdvancedFold.dataset.modelAdvanced = "connection";
  openConnAdvancedFold = () => {
    if (!connAdvancedFold.classList.contains("open")) {
      connAdvancedFold.querySelector<HTMLElement>(".fold-h")?.click();
    }
  };

  // ---- 内联状态行 + 轻量次级动作按钮（无冗余「保存配置」蓝色主按钮） ----
  const formFoot = document.createElement("div");
  formFoot.className = "conn-foot";
  const statusRow = document.createElement("div");
  statusRow.className = "conn-status";
  const autoSaveNote = document.createElement("span");
  autoSaveNote.className = "conn-saved";
  const statusReasonNote = document.createElement("div");
  statusReasonNote.className = "conn-reason";
  let autoVerifying = false;

  const paintStatus = (connection: PoolConnection | null) => {
    const availabilitySource: JsonObject = connection
      ? { availability_status: connection.availability_status, availability_message: connection.availability_message, availability_checked_at: connection.availability_checked_at, config_problem: connection.config_problem ?? "", image_input: connection.image_input ?? "" }
      : rolePayload;
    const configProblem = text(availabilitySource.config_problem);
    const availability = text(availabilitySource.availability_status, "unknown");
    const availabilityTone = autoVerifying
      ? ""
      : availability === "available" ? "done" : availability === "unavailable" || configProblem ? "error" : "";
    const availabilityLabel = autoVerifying
      ? t("正在保存并验证…")
      : configProblem
        ? t("不可用")
        : availability === "available" ? t("已连通并保存") : availability === "unavailable" ? t("测试失败") : t("未测试");
    const checkedAt = formatCheckedAt(text(availabilitySource.availability_checked_at));
    const matches = catalogStillMatches();
    const list = currentCatalog();
    const availChip = statusChip(availabilityLabel, availabilityTone);
    availChip.title = tx(text(availabilitySource.availability_message, t("当前配置尚未测试。"))) + (checkedAt ? ` · ${checkedAt}` : "");
    const catalogChip = statusChip(list.length ? t("{0} 个可用模型", list.length) : t("未获取列表"), list.length ? "done" : "");
    catalogChip.title = matches ? (tx(modelCatalogMessage[role]) || t("尚未获取当前连接的模型列表。")) : t("粘贴密钥后将自动获取，或点击右侧「获取模型列表」。");
    clearElement(statusRow);
    statusRow.append(availChip, catalogChip);
    if (role === "pdf_review" && !configProblem && availability !== "unknown") {
      const imageInput = text(availabilitySource.image_input);
      const imageLabel = imageInput === "yes"
        ? t("能识别图片")
        : imageInput === "no"
          ? t("不能识别图片")
          : imageInput === "unseen"
            ? t("图片可能未送到模型")
            : availability === "available" ? t("未确认能否识别图片") : "";
      if (imageLabel) {
        const imageChip = statusChip(imageLabel, imageInput === "yes" ? "done" : imageInput ? "error" : "");
        imageChip.title = imageInput
          ? t("测试连接时发了一张写着字的图，模型读出了图里的字才算能识别图片。")
          : t("这次测试结果来自旧版本，没有确认模型能否识别图片。点击「测试连接」重新测试。");
        statusRow.append(imageChip);
      }
    }
    statusRow.append(autoSaveNote);

    const statusParts: HTMLElement[] = [];
    if (availability === "unavailable") {
      const reason = text(availabilitySource.availability_message, t("上次测试未记录原因，请重新测试。"))
        .replace(/^[^：]{0,16}连接测试失败：/, ""); // i18n-ignore 匹配后端原文里的旧前缀，去掉后再 tx()
      const failure = document.createElement("span");
      failure.style.color = "var(--warn)";
      failure.textContent = `${tx(reason)}${checkedAt ? t("（{0}）", checkedAt) : ""}`;
      statusParts.push(failure);
      if (role === "image" && !pdfUsesTextRoutes()) statusParts.push(buildUseTextRoutesButton());
    }
    if (!list.length && !autoVerifying && availability !== "available") {
      const note = document.createElement("span");
      note.textContent = matches && modelCatalogMessage[role]
        ? tx(modelCatalogMessage[role])
        : t("粘贴 API 密钥后将自动拉取模型列表并测试连通。");
      statusParts.push(note);
    }
    statusReasonNote.hidden = !statusParts.length;
    clearElement(statusReasonNote);
    statusReasonNote.append(
      ...statusParts.flatMap((part, index) => (index ? [document.createTextNode(" · "), part] : [part])),
    );
  };
  paintStatus(selected);

  const readModelForm = (): ModelFormSubmission => ({
    role,
    access,
    sourceRole,
    secondaryId,
    selectedId: selected?.id ?? "",
    provider: providerSelectEl.value,
    baseUrl: baseUrlField.input.value,
    model: modelNameField.input.value,
    apiKey: apiKeyField?.value ?? "",
    connectionLabel: connectionLabelField.value,
    apiMode: apiModeSelect?.value ?? "auto",
    thinking: currentThinkingValue,
  });
  setSubmitModelForm(() => {
    const form = readModelForm();
    return queueModelFormSave(() => saveModel(form, { silent: true }));
  });

  // 高级折叠区里的用途卡与连接列表（需要在 syncAfterSave 中就地更新）。
  let seg = buildRoleSeg();
  let listCard = buildConnectionListCard(role);

  const syncAfterSave = (sentApiKey: string) => {
    if (!detailCard.isConnected || modelRole !== role) return;
    const fresh = activeConnection(role);
    if ((fresh?.id ?? "") !== (selected?.id ?? "")) return;
    const nextSeg = buildRoleSeg();
    seg.replaceWith(nextSeg);
    seg = nextSeg;
    const nextList = buildConnectionListCard(role);
    listCard.replaceWith(nextList);
    listCard = nextList;
    if (accessDirty()) {
      if (!accessDirtyChip.isConnected) accessLabel.append(accessDirtyChip);
    } else {
      accessDirtyChip.remove();
    }
    paintStatus(fresh);
    if (apiKeyField) {
      if (sentApiKey && apiKeyField.value === sentApiKey) apiKeyField.value = "";
      apiKeyField.placeholder = apiKeyPlaceholder(fresh, following, text(fresh?.api_key_preview));
    }
  };

  let lastAutoVerifiedKey = "";

  // 粘贴/填写密钥后一站式：保存 → 拉取可用模型 → （有模型时）测试连通性，全程内联反馈。
  const runAutoSaveAndVerify = (opts: { fetchCatalog: boolean; testConnectivity: boolean }): void => {
    const form = readModelForm();
    void queueModelFormSave(async () => {
      autoVerifying = true;
      autoSaveNote.textContent = t("正在保存并验证连接…");
      paintStatus(activeConnection(role));
      try {
        await saveModel(form, { silent: true });
        syncAfterSave(form.apiKey);
        let fetchedCount = 0;
        if (opts.fetchCatalog && form.selectedId) {
          try {
            const cat = await client.request<{
              ok: boolean;
              models: string[];
              message: string;
              capabilities?: Record<string, ThinkingCapability>;
            }>(
              `/api/models/catalog/${encodeURIComponent(role)}`,
              { method: "POST", body: JSON.stringify({ refresh: true, connection_id: form.selectedId }) },
            );
            modelCatalog[role] = cat.models;
            if (cat.capabilities) modelCatalogCapabilities[role] = cat.capabilities;
            modelCatalogMessage[role] = cat.message;
            modelCatalogConnection[role] = modelCatalogConnectionForRole(role);
            fetchedCount = cat.models.length;
            paintThinkingRow(true);
          } catch {
            // 部分自定义网关不提供 /models 接口，不影响后续测试连接。
          }
        }
        const currentModel = modelNameField.input.value.trim();
        let testedOk = false;
        if (opts.testConnectivity && currentModel && form.selectedId) {
          try {
            const testRes = await client.request<{ ok: boolean; message: string }>(
              `/api/models/connectivity/${encodeURIComponent(role)}`,
              { method: "POST", body: JSON.stringify({ connection_id: form.selectedId }) },
            );
            testedOk = Boolean(testRes.ok);
            await refreshModelRoles();
          } catch {
            await refreshModelRoles();
          }
        }
        autoVerifying = false;
        const clock = new Date().toLocaleTimeString(localeTag(), { hour: "2-digit", minute: "2-digit" });
        if (testedOk) {
          autoSaveNote.textContent = t("已连通并保存 · {0}", clock);
        } else if (fetchedCount > 0 && !currentModel) {
          autoSaveNote.textContent = t("已保存 · 获取到 {0} 个模型，请选择默认模型", fetchedCount);
        } else {
          autoSaveNote.textContent = t("已自动保存 · {0}", clock);
        }
        syncAfterSave("");
      } catch (error) {
        autoVerifying = false;
        autoSaveNote.textContent = "";
        paintStatus(activeConnection(role));
        showToast({ message: t("自动保存失败：{0}", errorMessage(error)), error: true });
      }
    });
  };

  const saveFormNow = (verifyAfter = false) => {
    if (verifyAfter) {
      runAutoSaveAndVerify({ fetchCatalog: false, testConnectivity: true });
      return;
    }
    const form = readModelForm();
    void queueModelFormSave(async () => {
      try {
        await saveModel(form, { silent: true });
        syncAfterSave(form.apiKey);
        autoSaveNote.textContent = t("已自动保存 · {0}", new Date().toLocaleTimeString(localeTag(), { hour: "2-digit", minute: "2-digit" }));
      } catch (error) {
        autoSaveNote.textContent = "";
        showToast({ message: t("自动保存失败：{0}", errorMessage(error)), error: true });
      }
    });
  };
  saveThinkingSelection = () => saveFormNow(false);

  const autoSaveOnBlur = (event: Event) => {
    const field = event.currentTarget as HTMLInputElement | HTMLSelectElement;
    if (field.disabled) return;
    if (field === apiKeyField) {
      const value = apiKeyField.value.trim();
      if (!value) return;
      if (value === lastAutoVerifiedKey) {
        lastAutoVerifiedKey = "";
        return;
      }
      lastAutoVerifiedKey = value;
      queueMicrotask(() => runAutoSaveAndVerify({ fetchCatalog: true, testConnectivity: true }));
      return;
    }
    if (field === modelNameField.input) {
      const hasKeyOrLocal = !cloudMode || Boolean(activeConnection(role)?.has_api_key) || Boolean(apiKeyField?.value.trim());
      const shouldVerify = Boolean(modelNameField.input.value.trim()) && hasKeyOrLocal;
      queueMicrotask(() => saveFormNow(shouldVerify));
      return;
    }
    queueMicrotask(() => saveFormNow(false));
  };

  if (apiKeyField) {
    apiKeyField.addEventListener("paste", () => {
      window.setTimeout(() => {
        if (!apiKeyField || apiKeyField.disabled) return;
        const pasted = apiKeyField.value.trim();
        if (!pasted) return;
        lastAutoVerifiedKey = pasted;
        runAutoSaveAndVerify({ fetchCatalog: true, testConnectivity: true });
      }, 0);
    });
  }

  for (const field of [providerSelectEl, baseUrlField.input, modelNameField.input, connectionLabelField, apiKeyField, apiModeSelect]) {
    field?.addEventListener("change", autoSaveOnBlur);
  }

  const formActions = fieldRow([
    createBusyButton({
      label: t("获取模型列表"),
      busyLabel: t("获取中…"),
      busyKey: `catalog:${role}:${selected?.id ?? ""}`,
      variant: "ghost",
      size: "mini",
      onClick: () => reRenderAfter(async () => {
        await ensureFormSavedBeforeCatalog();
        const result = await client.request<{
          ok: boolean;
          models: string[];
          message: string;
          capabilities?: Record<string, ThinkingCapability>;
        }>(
          `/api/models/catalog/${encodeURIComponent(role)}`,
          { method: "POST", body: JSON.stringify({ refresh: true, connection_id: selected?.id ?? "" }) },
        );
        modelCatalog[role] = result.models;
        if (result.capabilities) modelCatalogCapabilities[role] = result.capabilities;
        modelCatalogMessage[role] = result.message;
        modelCatalogConnection[role] = modelCatalogConnectionForRole(role);
        showToast({ message: result.models.length ? t("已获取 {0} 个模型，可通过模型名称右侧的箭头选择。", result.models.length) : tx(result.message), error: !result.ok });
      }, { preserveDraft: false }),
    }),
    createBusyButton({
      label: t("测试连接"),
      busyLabel: t("测试中…"),
      busyKey: `test:${role}:${selected?.id ?? ""}`,
      variant: "ghost",
      size: "mini",
      onClick: () => reRenderAfter(async () => {
        await ensureFormSavedBeforeCatalog();
        const result = await client.request<{ ok: boolean; message: string }>(
          `/api/models/connectivity/${encodeURIComponent(role)}`,
          { method: "POST", body: JSON.stringify({ connection_id: selected?.id ?? "" }) },
        );
        showToast({ message: tx(result.message), error: !result.ok });
        await refreshModelRoles();
      }, { preserveDraft: false }),
    }),
  ]);
  formActions.classList.add("acts");
  formFoot.append(statusRow, formActions);
  detailBody.append(formFoot, statusReasonNote, connAdvancedFold);
  host.append(connSec.root);

  // ---- 高级 · 分用途独立模型与备用故障转移（默认折叠；有自定义时摘要行轻提示防迷路） ----
  const { customRoleCount, backupConnectionCount } = summarizeRoleOverridesAndFailover(modelRoles);
  const failoverMetaParts: string[] = [];
  if (customRoleCount > 0) failoverMetaParts.push(t("已自定义 {0} 项用途覆盖", customRoleCount));
  if (backupConnectionCount > 0) failoverMetaParts.push(t("已配置 {0} 条备用连接", backupConnectionCount));
  const failoverMeta = failoverMetaParts.length
    ? failoverMetaParts.join(" · ")
    : t("按用途指定专用模型、备用连接故障转移");

  const failoverContent = document.createElement("div");
  failoverContent.className = "model-failover-body";
  const rolesHint = document.createElement("p");
  rolesHint.className = "sec-note";
  rolesHint.textContent = t("默认所有文本类文档共用主力模型；如需为扫描件/图片重绘、逐页审核或记忆库清洗单独指定模型，可在此切换用途。");
  const poolHead = document.createElement("div");
  poolHead.className = "model-pool-head";
  const poolTitle = document.createElement("b");
  poolTitle.textContent = t("{0}的连接列表", MODEL_ROLE_SHORT_LABELS[role] || role);
  poolHead.append(poolTitle, buildAddConnectionButton(role));
  failoverContent.append(rolesHint, seg, poolHead, listCard);

  // A-06：移除页底冗余的「分散到不同连接」独立区块；仅在真正配置了多条连接时收纳在此折叠区底部。
  if (backupConnectionCount > 0) {
    const spreadSw = createSwitch({
      checked: Boolean(settings?.spread_tasks_across_connections),
      onChange: (checked) => void reRenderAfter(() => persistSettings({ spread_tasks_across_connections: checked })),
    });
    spreadSw.setAttribute("aria-label", t("多个任务同时运行时分散到不同连接"));
    failoverContent.append(optRow({
      title: t("多个任务同时运行时分散到不同连接"),
      hint: t("关闭时，所有任务均使用主用连接，其他连接仅作故障切换备用；开启后，同时运行的任务各自占用一条空闲连接。"),
      desc: t("多个任务共用同一条连接时，请求会叠加，可能被服务商限速，费用也会增加。"),
      control: spreadSw,
    }));
  }

  const failoverSec = sec({ className: "roles-sec" });
  const failoverFold = settingsFold("model-roles-failover", {
    title: t("高级 · 分用途模型与备用连接"),
    meta: failoverMeta,
    open: role !== "translation" || Boolean(secondaryConnection),
    content: failoverContent,
  });
  failoverFold.dataset.modelAdvanced = "roles-failover";
  failoverSec.body.append(failoverFold);
  host.append(failoverSec.root);

  // BUG-12：点击「+ 新增连接」后自动平滑滚入编辑表单并聚焦首个必填输入框。
  if (pendingNewConnectionFocus) {
    pendingNewConnectionFocus = false;
    requestAnimationFrame(() => {
      if (!detailBody.isConnected) return;
      detailBody.scrollIntoView({ behavior: motionAllowed() ? "smooth" : "auto", block: "nearest" });
      const target = (showBaseUrlInPrimary && !baseUrlField.input.disabled && !baseUrlField.input.value.trim())
        ? baseUrlField.input
        : (apiKeyField && !apiKeyField.disabled)
          ? apiKeyField
          : !modelNameField.input.disabled
            ? modelNameField.input
            : null;
      target?.focus();
    });
  }
}

function apiKeyPlaceholder(connection: PoolConnection | null, following: boolean, preview: string): string {
  // 跟随行的 has_api_key 来自来源连接。草稿刚从跟随切到云端时，不能把来源的
  // 掩码冒充为当前行已存的独立密钥。
  if (following) return t("跟随时使用来源连接的密钥");
  return connection?.connection_mode === "cloud" && connection.has_api_key
    ? t("{0}（已保存 · 留空则不改）", preview || "••••••")
    : t("粘贴该连接的 API 密钥");
}

// 选中另一条连接（点行、点行内「测试」、新增、删除、设为主用、导入）时调用。
// 「连接方式」草稿只属于原来那条连接：以前只有点行会丢它，点别的行的「测试」或者新增
// 连接后草稿原样留着，新选中的连接一打开就顶着上一条的「未保存 · 本地模型」，下一次
// 失焦自动保存就把它真的切成了本地。
function selectConnection(role: string, connectionId: string | null): void {
  if (connectionId) selectedConnection[role] = connectionId;
  else delete selectedConnection[role];
  delete modelAccessDraft[role];
}

function buildRoleSeg(): HTMLElement {
  const seg = document.createElement("div");
  seg.className = "roles";
  seg.setAttribute("role", "tablist");
  for (const role of MODEL_ROLE_ORDER) {
    const payload = record(modelRoles[role]);
    const card = document.createElement("button");
    card.type = "button";
    card.className = role === modelRole ? "role on" : "role";
    card.setAttribute("role", "tab");
    card.setAttribute("aria-selected", String(role === modelRole));
    const b = document.createElement("b");
    b.textContent = MODEL_ROLE_SHORT_LABELS[role] || role;
    // 卡片上是短名称（写全、放不下就折行），完整名字悬停可见。
    b.title = MODEL_ROLE_LABELS[role] || role;
    const primary = roleConnections(role)[0];
    const problem = text(primary?.config_problem ?? payload.config_problem);
    const primarySource = primary?.source_role || text(payload.source_role, "independent");
    const following = primary?.connection_mode === "follow";
    const modelName = primary ? primary.model : text(payload.model);
    const scope = following
      ? t("跟随{0}", MODEL_ROLE_SHORT_LABELS[primarySource] || primarySource)
      : MODEL_ROLE_SCOPES[role] || "";
    const modeSummary = modelName || (following ? "" : primary?.connection_mode === "local" ? t("本地模型") : primary ? t("云端 API") : t("未配置"));
    const span = document.createElement("span");
    span.className = "role-sub";
    const summary = document.createElement("i");
    summary.textContent = [scope, modeSummary].filter(Boolean).join(" · ");
    span.append(summary);
    // 有连接但模型名还空着：跟随行尤其容易漏——卡片写着「跟随…」看起来已经配好，
    // 真用到这个用途时才报错。在卡片上直接标出来；放不下时它换到摘要下面一行。
    if (problem) {
      // 别的用途改了连接，这个用途跟着用不了：卡片上直接标出来，原因放在悬停提示里。
      const unusable = document.createElement("em");
      unusable.textContent = t("不可用");
      span.append(unusable);
    } else if (primary && !modelName) {
      const missing = document.createElement("em");
      missing.textContent = t("缺少模型名称");
      span.append(missing);
    }
    span.title = [
      summary.textContent,
      problem ? tx(problem) : primary && !modelName ? t("缺少模型名称") : "",
    ].filter(Boolean).join(" · ");
    card.append(b, span);
    card.addEventListener("click", () => {
      if (modelRole === role) return;
      const draft = snapshotModelFormDraft();
      if (draft) modelFormDrafts[modelRole] = draft;
      setModelRole(role);
      setModelPillSettingsRole(modelRole);
      renderBody();
      const roleDraft = modelFormDrafts[role];
      // 草稿只用一次。留着它的话，之后每次切回这个角色都会把那一刻的旧值再糊一遍，
      // 盖掉期间已经保存（或被导入、被跟随来源改动）的新值，下一次失焦又把旧值写回去。
      delete modelFormDrafts[role];
      if (roleDraft) restoreModelFormDraft(roleDraft);
      // 用途卡就是这一页的页签：卡片原地不动，下面换成这个用途的连接，和翻译参数换文件类型同一种。
      riseBelow(".roles-sec");
    });
    seg.append(card);
  }
  return seg;
}

function buildAddConnectionButton(role: string): HTMLButtonElement {
  return createButton({
    label: t("新增连接"), size: "mini", icon: "plus",
    onClick: () => void reRenderAfter(async () => {
      const payload = await client.request<JsonObject>(
        `/api/models/roles/${encodeURIComponent(role)}/connections`,
        { method: "POST", body: JSON.stringify({ label: "", connection_mode: "cloud", base_url: "" }) },
      );
      modelRoles[role] = payload;
      const added = Array.isArray(payload.connections) ? payload.connections : [];
      if (added.length) selectConnection(role, text(record(added[added.length - 1]).id));
      pendingNewConnectionFocus = true;
      showToast({ message: t("已新增一条连接，填写信息后将自动保存并验证。") });
    }, { preserveDraft: false }), // 表单切到了新连接的空白字段，不该把旧连接的草稿糊上去
  });
}

function buildConnectionListCard(role: string): HTMLElement {
  const selected = activeConnection(role);
  const connections = roleConnections(role);
  const list = document.createElement("div");
  list.className = "conn-list";
  if (!connections.length) {
    list.append(createEmptyState({ title: t("尚无连接"), description: t("点击右上角的「新增连接」开始配置。"), icon: "gear" }));
    return list;
  }
  for (const [index, connection] of connections.entries()) {
    const tone = connection.availability_status === "available"
      ? "ok" : connection.availability_status === "unavailable" ? "warn" : "mute";
    const dot = document.createElement("span");
    dot.className = `cd ${tone}`;
    const name = document.createElement("b");
    name.className = FIT_CLIP;
    name.textContent = tx(connection.display_label) || t("连接 {0}", index + 1);
    // 灰字「服务商 · 模型」：跟随行显示的是来源连接的服务商。
    const meta = document.createElement("span");
    meta.className = `conn-meta ${FIT_CLIP}`;
    meta.textContent = [providerLabel(connection.provider), connection.model].filter(Boolean).join(" · ");
    meta.title = meta.textContent;
    const chips: HTMLElement[] = [];
    if (index === 0) chips.push(createChip({ label: t("主用"), tone: "tint" }));
    // 没起名的跟随行，名称本身就是「跟随…」（见 saveModel），再挂一个同样文字的胶囊是重复。
    // 两边比的都是显示文字：name 显示的是 tx(display_label)，这里同样是翻译后的说法。
    const followChip = t("跟随{0}", MODEL_ROLE_LABELS[connection.source_role || ""] || connection.source_role || t("其他用途"));
    if (connection.connection_mode === "follow" && name.textContent !== followChip) chips.push(createChip({ label: followChip, tone: "tint" }));
    if (connection.connection_mode === "local") chips.push(createChip({ label: t("本地"), tone: "mute" }));
    if (!connection.has_api_key && !LOCAL_PROVIDERS.includes(connection.provider)) {
      chips.push(createChip({ label: t("无密钥"), tone: "warn" }));
    }
    // 测试结论：通过是绿的，没通过才是需要人处理的橙色；没测过不挂。
    if (connection.availability_status === "available") chips.push(createChip({ label: t("测试通过"), tone: "ok" }));
    else if (connection.availability_status === "unavailable") chips.push(createChip({ label: t("未通过"), tone: "warn" }));
    const actions = document.createElement("div");
    actions.className = "acts";
    actions.append(...chips, createBusyButton({
      label: t("测试"), busyLabel: t("测试中…"), busyKey: `test:${role}:${connection.id}`, size: "mini", variant: "ghost",
      onClick: (e) => { e.stopPropagation(); return testConnectionRow(role, connection.id); },
    }));
    if (index > 0) {
      actions.append(createButton({
        label: t("设为主用"), size: "mini", variant: "ghost",
        onClick: (e) => { e.stopPropagation(); void promoteConnection(role, connection.id); },
      }));
    }
    if (connections.length > 1) {
      actions.append(createButton({
        label: t("删除"), size: "mini", variant: "danger",
        onClick: (e) => { e.stopPropagation(); confirmDeleteConnection(role, connection); },
      }));
    }
    const row = connRow([dot, name, meta, actions], {
      selected: Boolean(selected && selected.id === connection.id),
      onClick: () => {
        selectConnection(role, connection.id);
        renderBody();
      },
    });
    list.append(row);
  }
  return list;
}

async function ensureFormSavedBeforeCatalog(): Promise<void> {
  // 「获取模型列表」和「测试连接」两个后端路由都只认**已保存**的配置（api/app.py 里
  // 明写着不接收表单草稿）。所以这里必须先把表单交上去，再去调它们——这个函数以前只
  // 做了 refreshModelRoles()，等于把服务端的旧值又拉了一遍，用户刚换的密钥根本没上去，
  // 「测试连接」测的是旧密钥，永远失败。
  if (submitModelForm) await submitModelForm();
  await refreshModelRoles();
}

// 除 role 以外各用途主用连接眼下用不了的原因（没有问题的用途不列）。
function otherRoleProblems(role: string): Record<string, string> {
  const problems: Record<string, string> = {};
  for (const other of MODEL_ROLE_ORDER) {
    if (other === role) continue;
    const primary = roleConnections(other)[0];
    const problem = text(primary?.config_problem ?? record(modelRoles[other]).config_problem);
    if (problem) problems[other] = problem;
  }
  return problems;
}

async function saveModel(
  form: ModelFormSubmission,
  opts: { silent?: boolean } = {},
): Promise<void> {
  const role = form.role;
  if (!form.selectedId) throw new Error(t("请先新增或选择一条连接。"));
  const following = form.sourceRole !== "independent";
  const connectionMode = following ? "follow" : form.access;
  const body: JsonObject = {
    connection_mode: connectionMode,
    source_role: form.sourceRole,
    label: form.connectionLabel || (following ? `跟随${MODEL_ROLE_LABELS_ZH[form.sourceRole] || form.sourceRole}` : ""), // i18n-ignore 存进设置的连接名用中文原文，显示时 tx()
    model: form.model,
  };
  // 跟随行的端点属于来源连接。把界面上展示的有效端点一并提交，会把它写进本行的
  // 独立配置，并在切回云端时覆盖用户原先保存的服务商与地址。
  if (!following) {
    body.provider = form.provider;
    body.base_url = form.baseUrl;
    body.api_mode = form.apiMode;
    body.thinking = form.thinking;
    if (form.apiKey && connectionMode === "cloud") body.api_key = form.apiKey;
  }
  const problemsBefore = otherRoleProblems(role);
  modelRoles[role] = await client.request<JsonObject>(
    `/api/models/roles/${encodeURIComponent(role)}/connections/${encodeURIComponent(form.selectedId)}`,
    { method: "PUT", body: JSON.stringify(body) },
  );
  // 这一行可能是别的用途跟随的来源：换了服务商或改成本地模型后，跟随它的用途也许就用
  // 不了了（例如 DeepSeek 不能生成图片，图像翻译模型跟着失效）。这次保存照常生效，但必须当场
  // 告诉用户哪个用途受了影响，不能等他跑任务时才发现。
  await refreshModelRoles();
  for (const [otherRole, problem] of Object.entries(otherRoleProblems(role))) {
    if (problemsBefore[otherRole] === problem) continue;
    showToast({ message: t("已保存。{0}", tx(problem)), duration: 8000 });
  }
  // 只丢掉「这次交上去的那份」连接方式草稿。失焦保存是排队执行的：用户点「本地模型」
  // 单选框时，先触发的是上一个输入框的失焦保存（带着旧的连接方式），它落盘时用户已经
  // 选好了新方式——以前这里不分青红皂白地删草稿，界面上的「本地」就被悄悄撤回成云端。
  if (modelAccessDraft[role] === form.access) delete modelAccessDraft[role];
  if (form.apiKey && connectionMode === "cloud" && !form.secondaryId) {
    // 保留旧版 provider 作用域的回退密钥，供尚未单独存过 Key 的旧角色继续使用。
    await client.request(`/api/keys/${form.provider}`, { method: "PUT", body: JSON.stringify({ api_key: form.apiKey, base_url: form.baseUrl }) });
  }
  // 模型列表不在这里清：它按「服务商 + Base URL」记在 modelCatalogConnection 里，端点
  // 变了自然对不上、不再显示；只改模型名或连接名称时，刚获取的列表应当继续可选。
  await refreshSettings();
  // keys.json 的惰性自愈恰好发生在上面这次保存里；恢复事件落盘后若没人重新拉
  // /api/data/health，本次会话内横幅永远不露面——丢 Key 的提示必须在丢的那一刻
  // 给。失败静默，语义与 bootstrap 那次一致。
  void refreshDataHealth(mountToken);
  if (!opts.silent) showToast({ message: t("连接已保存。密钥仅写入本机密钥存储。") });
}

async function testConnectionRow(role: string, connectionId: string): Promise<void> {
  if (activeConnection(role)?.id !== connectionId) selectConnection(role, connectionId);
  // 走 reRenderAfter 而不是裸 renderBody()：测试这条连接不该把用户刚敲的字冲掉。
  // 若这一下同时切换了连接，草稿的 scope 对不上，会自动丢弃而不是搬到新连接上。
  await reRenderAfter(async () => {
    const result = await client.request<{ ok: boolean; message: string }>(
      `/api/models/connectivity/${encodeURIComponent(role)}`,
      { method: "POST", body: JSON.stringify({ connection_id: connectionId }) },
    );
    showToast({ message: tx(result.message), error: !result.ok });
    await refreshModelRoles();
  });
}

async function promoteConnection(role: string, connectionId: string): Promise<void> {
  await reRenderAfter(async () => {
    const current = roleConnections(role).map((item) => item.id);
    const ordered = [connectionId, ...current.filter((item) => item !== connectionId)];
    modelRoles[role] = await client.request<JsonObject>(
      `/api/models/roles/${encodeURIComponent(role)}/connections/reorder`,
      { method: "POST", body: JSON.stringify({ ordered_ids: ordered }) },
    );
    await refreshSettings();
    showToast({ message: t("已设为主用连接。") });
  }, { preserveDraft: false }); // 主用连接换人，表单跟着切到新连接，旧连接的草稿（含刚粘的密钥）绝不能糊过去
}

async function deleteConnection(role: string, connectionId: string): Promise<void> {
  await reRenderAfter(async () => {
    modelRoles[role] = await client.request<JsonObject>(
      `/api/models/roles/${encodeURIComponent(role)}/connections/${encodeURIComponent(connectionId)}`,
      { method: "DELETE" },
    );
    selectConnection(role, null);
    // 删掉的可能是主用连接，跟随它的角色、顶栏模型药丸和翻译角色的旧字段都跟着变。
    await refreshSettings();
    clearModelCatalog(role, t("连接已变更，请重新获取模型列表。"));
    // 删除连接会经由 save_connection_key 写 keys.json，同样可能触发惰性自愈。
    void refreshDataHealth(mountToken);
    showToast({ message: t("连接已删除，其密钥也已从本机移除。") });
  }, { preserveDraft: false }); // 表单会切回默认连接，不该把被删连接的草稿糊上去
}

function confirmDeleteConnection(role: string, connection: PoolConnection): void {
  const name = tx(connection.display_label || connection.label) || t("这条连接");
  openModal({
    tone: "danger", icon: "trash",
    sourceLabel: t("设置 · 模型服务 · {0}", MODEL_ROLE_LABELS[role] || role),
    title: t("删除「{0}」？", name),
    body: [
      t("此操作仅移除当前用途中的「{0}」，不会修改其跟随的来源连接。", name),
      connection.primary ? t("删除主用连接后，列表中的下一条连接会成为主用。") : t("其他连接不受影响。"),
    ],
    actions: [
      { label: t("取消") },
      { label: t("确认删除"), variant: "danger-solid", onClick: () => void deleteConnection(role, connection.id) },
    ],
  });
}

// 后端 core/config_crypto.py 在文件被改过一个字节（AAD 绑定了到期日和正文哈希）时
// 原样抛出的这句话。要求原文照抄，不能换成界面自己的措辞。
const CORRUPT_IMPORT_DETAIL = "此文件在传输过程中已损坏或被修改，未导入任何内容。请让发送方重新发送。"; // i18n-ignore 与后端原文比较，显示时 tx()

// 三条导入路径（正常 / 过期 / 版本太旧）提交的 payload 是同一份，连接列表一律整份
// 替换。别再写「不删除未提及配置」：本机在这些角色下自己加的连接会连同它们保存的
// Key 一起消失，说成「只合并」等于骗人。过期与版本太旧那两条路径的按钮写着「仅导入
// 配置」，更需要这句话——「仅」字很容易被读成「影响有限」。
const replacesConnectionsNotice = (): string =>
  t("文件中所含用途的连接列表将整体替换本机现有连接（本机添加的连接及已保存的密钥将被清除）；文件中未包含的用途保持不变。");

// 有效期选项与 core/config_crypto.py::DEFAULT_VALID_DAYS 对齐：0 = 长期有效。
const VALID_DAYS_OPTIONS: { label: string; value: number }[] = localized(() => ([
  { label: t("7 天"), value: 7 },
  { label: t("30 天（推荐）"), value: 30 },
  { label: t("90 天"), value: 90 },
  { label: t("长期有效"), value: 0 },
]));
const DEFAULT_VALID_DAYS = 30;

/** 路径用等宽字体展示，和「文件」「模型」这类普通文案区分开。 */
function monoText(value: string): HTMLElement {
  const span = document.createElement("span");
  span.textContent = value;
  span.style.fontFamily = "var(--mono)";
  span.style.fontSize = "11.5px";
  span.style.wordBreak = "break-all";
  return span;
}

/** kv 行的「一段文字 + 一个 chip」组合，例如「3 个作用域 [已自动解开]」。 */
function textAndChip(prefix: string, chip: HTMLElement): HTMLElement {
  const span = document.createElement("span");
  span.append(document.createTextNode(prefix), chip);
  return span;
}

/** 复用既有的 dl.kv（app.css 里已有，别处的更新检查弹窗也在用），不引入样张自带的带边框变体。 */
function buildKvList(rows: [string, string | HTMLElement][]): HTMLDListElement {
  const dl = document.createElement("dl");
  dl.className = "kv";
  for (const [key, value] of rows) {
    const dt = document.createElement("dt");
    dt.textContent = key;
    const dd = document.createElement("dd");
    // 值里有保存路径，截断会砍掉文件名——用户最需要看到的那一段。照 .kv dd 默认的折行写全。
    if (typeof value === "string") dd.textContent = value;
    else dd.append(value);
    dl.append(dt, dd);
  }
  return dl;
}

/** 对应样张的 .banner.warn / .banner.tint：图标 + 一段说明文字，没有独立标题。 */
function buildInlineBanner(tone: "warn" | "tint", message: string): HTMLElement {
  // 结构对齐既有的 .banner.warn 用法（workspace.ts::buildOutsideCellBanner）：icon() 自己
  // 带 className "ico"，不用额外包一层 span。样张里的「→」在图标集里没有对应符号，
  // 借「ext」（跳转/指向另一处的箭头）凑近似语义；tint 是这次新增的中性变体。
  const banner = document.createElement("div");
  banner.className = `banner ${tone}`;
  banner.append(icon(tone === "warn" ? "warn" : "ext", { className: "ico" }));
  const tx = document.createElement("span");
  tx.className = "tx";
  tx.textContent = message;
  banner.append(tx);
  return banner;
}

/** 距离某个 ISO 时间点还剩几天，向上取整：只要还没到点就至少算「还剩 1 天」，
 *  不会在还剩 11 小时的时候显示「还剩 0 天」——那读起来像是已经过期了。 */
function daysFromNow(iso: string): number {
  const target = new Date(iso).getTime();
  if (Number.isNaN(target)) return 0;
  return Math.max(0, Math.ceil((target - Date.now()) / 86400000));
}

/** 某个 ISO 时间点已经过去几天，向下取整；不满一天返回 0，由调用方改口说「刚刚」。 */
function daysSince(iso: string): number {
  const target = new Date(iso).getTime();
  if (Number.isNaN(target)) return 0;
  return Math.max(0, Math.floor((Date.now() - target) / 86400000));
}

/** 导出回执上的「在访达中显示」：复用「本地数据目录」按钮同款的 open_local_path 调用。 */
async function revealSavedFile(path: string): Promise<void> {
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    await invoke("open_local_path", { path, reveal: true });
  } catch (error) {
    showToast({ message: errorMessage(error), error: true });
  }
}

function buildRolesList(preview: ModelImportPreview): HTMLUListElement {
  const list = document.createElement("ul");
  list.style.margin = "0 0 8px";
  list.style.paddingLeft = "18px";
  list.style.fontSize = "12.5px";
  if (preview.roles.length) {
    for (const item of preview.roles) {
      const li = document.createElement("li");
      // fields 是后端的设置键名（base_url、cloud_model 之类），对用户没有意义，只报数量。
      li.textContent = (MODEL_ROLE_LABELS[item.role] || item.role) + t("：") + (item.fields.length ? t("{0} 项设置", item.fields.length) : t("无具体设置"));
      list.append(li);
    }
  } else {
    const li = document.createElement("li");
    li.textContent = t("没有需要导入的模型设置。");
    list.append(li);
  }
  return list;
}

async function exportModelConfig(includeApiKey: boolean): Promise<void> {
  if (includeApiKey) {
    openExportWithKeyConfirmModal();
    return;
  }
  try {
    const response = await client.request<ModelConfigExportResponse>("/api/model-config/export");
    // 写进文件的只有 document。回执（哪条连接的密钥带走了、哪条被扣下了）只给本机
    // 用户看：混进导出文件等于额外附送一份本机连接清单给对方。
    // 成功 toast 必须等真的写完盘：文件里带着密钥，谎报「已导出」比不导出更糟。
    // 含不含 Key 都用 .xltcfg（maple 2026-12-01）：拖进窗口按后缀就能认出是模型配置
    // （config-drop.ts）。内容仍是纯 JSON；9.2.5 起导入框就接受 .xltcfg，只有 9.2.4 及更早
    // 的版本选不中它，那些版本的用户把后缀改成 .json 即可导入。
    const saved = await saveJsonFile("translator-model-config.xltcfg", response.document);
    if (!saved) return; // 用户在保存框里取消：静默返回，不弹任何提示
    showToast({ message: t("模型配置已导出到 {0}；默认不包含 API 密钥。", saved) });
  } catch (error) {
    showToast({ message: t("导出失败：{0}", errorMessage(error)), error: true });
  }
}

/** 「导出含 Key」确认弹窗：选有效期 + 明确的传播风险警告，替换掉原来那句 window.confirm。 */
function openExportWithKeyConfirmModal(): void {
  let validDays = DEFAULT_VALID_DAYS;
  const selectField = createSelectField({
    label: t("文件有效期"),
    options: VALID_DAYS_OPTIONS.map((option) => ({ value: String(option.value), label: option.label })),
    value: String(DEFAULT_VALID_DAYS),
    onChange: (value) => {
      validDays = Number(value);
    },
  });
  const field = selectField.root;
  field.style.marginTop = "16px";

  const note = document.createElement("p");
  note.className = "note";
  note.style.marginTop = "-4px";
  note.textContent = t("过期后文件中的密钥将无法解开，但配置部分仍可导入。");

  let handle: ModalHandle;
  handle = openModal({
    tone: "tint",
    icon: "gear",
    sourceLabel: t("设置 · 模型服务 · 导出（含密钥）"),
    title: t("导出（含密钥）"),
    body: [
      t("密钥将加密后写入文件。接收方使用本软件导入时会自动解开，无需口令，也无需联网。"),
      buildInlineBanner("warn", t("任何持有本软件的人都能解开此文件。请仅发送给应持有这些密钥的人员，请勿发送至公开群组或网盘。")),
      field,
      note,
    ],
    actions: [
      { label: t("取消"), variant: "default" },
      {
        label: t("选择保存位置"), variant: "primary", keepOpen: true,
        onClick: async () => {
          try {
            const response = await client.request<ModelConfigExportResponse>(
              `/api/model-config/export?include_api_key=true&confirm_sensitive=true&valid_days=${validDays}`,
            );
            const saved = await saveJsonFile("translator-model-config.xltcfg", response.document);
            if (!saved) return; // 用户在保存框里取消：静默返回，不弹任何提示，确认弹窗留在原地
            // 弹窗切换到「导出完成」内容前，先关掉这一层——两个弹窗不叠放。
            handle.close();
            const withheld = (response.api_key_report?.connections ?? []).filter((row) => row.status === "withheld_imported");
            const withheldMemories = response.api_key_report?.provider_memories ?? [];
            // 加密之后回执还多担一件事：告诉用户这份文件哪天到期，这正是他要转告收件人
            // 的信息，一句 toast 放不下。原有的「哪些密钥被扣下」触发条件一并保留——
            // 本机的密钥全都是导入来的时，它们会被全部扣下，文件里一把密钥都不剩，
            // sealed 因此是 false，可这恰恰是最需要逐条列清楚的一次导出。
            if (response.sealed || withheld.length || withheldMemories.length) {
              openApiKeyExportReportModal(saved, response);
              return;
            }
            showToast({ message: t("模型配置已导出到 {0}；本机尚未保存 API 密钥，文件中不含任何密钥。", saved) });
          } catch (error) {
            // 不带前缀的话，写盘失败时弹出来的会是 Rust 那一层的系统错误原文，
            // 用户看不出这是「导出」这件事出的错。
            showToast({ message: t("导出失败：{0}", errorMessage(error)), error: true });
          }
        },
      },
    ],
  });
}

/** 有密钥被扣下、或密钥已加密写入时的导出回执；两种情况分享同一个「已随文件导出/没有导出的
 * 密钥」列表逻辑（这段逻辑本来就有，不动），只在顶部按是否加密加一段 kv 摘要。 */
function openApiKeyExportReportModal(savedPath: string, response: ModelConfigExportResponse): void {
  const report = response.api_key_report;
  const { sealed, expires_at: expiresAt, sealed_key_count: sealedKeyCount } = response;
  const rows = report.connections ?? [];
  const withheld = rows.filter((row) => row.status === "withheld_imported");
  const exported = rows.filter((row) => row.status === "exported");
  const memories = report.provider_memories ?? [];
  const describe = (row: ApiKeyExportRow) => `${tx(row.role_label) || row.role}${t("：")}${tx(row.connection)}`;
  const buildList = (items: ApiKeyExportRow[], describeRow: (row: ApiKeyExportRow) => string, gap: string) => {
    const list = document.createElement("ul");
    list.style.margin = `0 0 ${gap}`;
    list.style.paddingLeft = "18px";
    list.style.fontSize = "12.5px";
    for (const row of items) {
      const li = document.createElement("li");
      li.textContent = describeRow(row);
      list.append(li);
    }
    return list;
  };

  const body: (string | HTMLElement)[] = [];
  if (sealed) {
    body.push(buildKvList([
      [t("文件"), monoText(savedPath)],
      // 数的是后端密封前实际数出来的密钥处数，不是回执里的连接行数：角色「换服务商时
      // 记住的配置」里的密钥也会被一起加密带走，按连接行数报会少算，和收件人导入时
      // 看到的作用域数对不上。
      [t("密钥"), textAndChip(t("{0} 个密钥已加密写入 ", sealedKeyCount), createChip({ label: t("已加密"), tone: "ok" }))],
      [t("有效期至"), expiresAt ? t("{0}（剩余 {1} 天）", formatReleaseDate(expiresAt), daysFromNow(expiresAt)) : t("长期有效")],
    ]));
  } else {
    body.push(t("配置已导出到 {0}。", savedPath));
  }
  if (withheld.length) {
    body.push(
      t("以下 {0} 条连接的密钥未写入文件，因为这些密钥是从他人的配置文件导入本机的：", withheld.length),
      buildList(withheld, describe, "8px"),
    );
  }
  if (memories.length) {
    // 这些不是连接列表里的条目，而是角色换服务商时留下的记忆，用「服务商 + 地址」来指认。
    body.push(
      t("另有 {0} 处「换服务商时记住的配置」中的密钥同样为导入所得，也未写入文件：", memories.length),
      buildList(memories, (row) => `${tx(row.role_label) || row.role}${t("：")}${providerLabel(row.provider ?? "")}${t("（{0}）", tx(row.connection))}`, "8px"),
    );
  }
  if (withheld.length || memories.length) {
    body.push(t("此举是为避免继续传播他人的密钥。接收方导入此配置后，需自行填写上述密钥。如果这些密钥属于您，请在对应位置重新填写并保存，之后导出时将包含这些密钥。"));
  }
  if (exported.length) {
    body.push(t("已随文件导出的密钥（{0} 条连接，请将文件存放在安全位置）：", exported.length), buildList(exported, describe, "0"));
  } else if (!sealed) {
    body.push(t("本次导出的文件不含任何密钥，接收方导入后需自行填写所有连接的密钥。"));
  }

  openModal({
    tone: sealed ? "ok" : "warn",
    icon: sealed ? "check" : "warn",
    wide: true,
    sourceLabel: t("设置 · 模型服务 · 导出（含密钥）"),
    title: sealed ? t("已导出，密钥已加密") : t("部分密钥没有导出"),
    body,
    actions: [
      { label: t("在文件夹中显示"), onClick: () => void revealSavedFile(savedPath), keepOpen: true },
      { label: t("知道了"), variant: "primary" },
    ],
  });
}

function importModelConfig(): void {
  pickJsonFile(previewModelConfigImport, t("模型配置导入预览失败"), "application/json,.json,.xltcfg");
}

/** 读出来的模型配置先给后端看一遍，再弹预览；选文件导入和拖进窗口（config-drop.ts）共用。失败时抛出。 */
export async function previewModelConfigImport(fileName: string, payload: JsonObject): Promise<void> {
  let preview: Omit<ModelImportPreview, "fileName" | "payload">;
  try {
    preview = await client.request<Omit<ModelImportPreview, "fileName" | "payload">>(
      "/api/model-config/import/preview",
      { method: "POST", body: JSON.stringify(payload) },
    );
  } catch (error) {
    // 后端在这句原话上给的是 422：文件被篡改或损坏，AAD 校验没过。这种情况有专门的
    // 弹窗（样张界面 8），不走调用方（pickJsonFile、拖入）的通用红色 toast。
    if ((error instanceof ApiError ? error.rawMessage : errorMessage(error)) === CORRUPT_IMPORT_DETAIL) {
      openImportCorruptModal();
      return;
    }
    throw error;
  }
  setModelImportPreview({ fileName, payload, ...preview });
  openImportPreviewModal();
}

function openImportCorruptModal(): void {
  openModal({
    tone: "danger",
    icon: "close",
    sourceLabel: t("设置 · 模型服务 · 导入配置"),
    title: t("文件校验未通过"),
    // 第二句不是客套话：校验不过意味着文件可能是被人改过的（比如把某条连接的服务
    // 地址换成别人的服务器），「确认文件来源」是这条路径上用户唯一能做的安全动作。
    body: [tx(CORRUPT_IMPORT_DETAIL), t("如重新发送后仍然报错，请向发送方确认文件来源。")],
    actions: [{ label: t("知道了"), variant: "primary" }],
  });
}

/** 实际提交导入。四条分支路径（正常/旧版明文/过期/版本太旧）末尾都调这个，
 * 只是「仅导入配置」两条路径提交的 payload 和「确认替换并导入」是同一份——
 * 有效期只锁密钥，配置部分从不因为过期或版本不支持被拦下（决策见样张底部）。 */
async function runModelConfigImport(preview: ModelImportPreview, handle: ModalHandle): Promise<void> {
  try {
    const result = await client.request<{ imported_key_count: number }>("/api/model-config/import", {
      method: "POST", body: JSON.stringify(preview.payload),
    });
    setModelImportPreview(null);
    // 连接列表整份换掉了：旧连接的选中项、连接方式草稿和表单草稿都不再有主人。
    for (const role of MODEL_ROLE_ORDER) {
      selectConnection(role, null);
      delete modelFormDrafts[role];
    }
    await refreshSettings();
    // 导入写入密钥作用域时同样走 keys.json 的写路径，可能触发惰性自愈。
    void refreshDataHealth(mountToken);
    for (const role of Object.keys(modelRoles)) clearModelCatalog(role, t("导入后请重新获取当前连接的模型列表。"));
    renderBody();
    handle.close();
    const unsealedKeys = preview.seal_status === "unsealed" && result.imported_key_count > 0;
    const keysClause = result.imported_key_count > 0
      ? (unsealedKeys
        ? t("；同时解开并写入 {0} 个密钥", result.imported_key_count)
        : t("；同时写入 {0} 个密钥", result.imported_key_count))
      : "";
    showToast({ message: t("配置已导入。文件中所含用途的连接列表已全部替换{0}。请重新测试这些用途的连接。", keysClause) });
  } catch (error) {
    showToast({ message: errorMessage(error), error: true });
  }
}

function openImportPreviewModal(): void {
  const preview = modelImportPreview;
  if (!preview) return;
  switch (preview.seal_status) {
    case "expired":
      openImportExpiredModal(preview);
      return;
    case "unsupported":
      openImportUnsupportedModal(preview);
      return;
    default:
      // "unsealed" 和 "plaintext" 共用同一个正常预览弹窗，只是 plaintext 且确实带着
      // 密钥时（排除「不含 Key」导出被重新导入、sealed_key_count === 0 的边界情况）
      // 多加一条「明文」警告。
      openImportNormalModal(preview);
  }
}

function openImportNormalModal(preview: ModelImportPreview): void {
  const showPlaintextWarning = preview.legacy_plaintext && preview.sealed_key_count > 0;
  const kvRows: [string, string | HTMLElement][] = [
    [t("文件"), monoText(preview.fileName)],
    [t("包含"), t("{0} 个用途", preview.roles.length)],
  ];
  if (preview.sealed_key_count > 0) {
    kvRows.push([t("密钥"), textAndChip(
      t("{0} 个密钥 ", preview.sealed_key_count),
      showPlaintextWarning
        ? createChip({ label: t("明文"), tone: "warn" })
        : createChip({ label: t("已自动解开"), tone: "ok" }),
    )]);
    if (!showPlaintextWarning) {
      kvRows.push([t("有效期至"), preview.expires_at
        ? t("{0}（剩余 {1} 天）", formatReleaseDate(preview.expires_at), daysFromNow(preview.expires_at))
        : t("长期有效")]);
    }
  }

  const body: (string | HTMLElement)[] = [buildKvList(kvRows)];
  if (showPlaintextWarning) {
    body.push(buildInlineBanner("warn", t("此文件由旧版本导出，密钥以明文保存，任何人用文本编辑器打开即可看到。可正常导入，建议导入后立即删除此文件。")));
  }
  body.push(
    replacesConnectionsNotice(),
    buildRolesList(preview),
    t("导入后，这些用途将标记为「未测试」，不会自动发送任何请求。"),
  );

  let handle: ModalHandle;
  handle = openModal({
    tone: "tint",
    icon: "down",
    wide: true,
    sourceLabel: t("设置 · 模型服务 · 导入配置"),
    title: t("预览导入模型配置"),
    body,
    actions: [
      { label: t("取消"), variant: "default" },
      {
        // 按钮和 toast 都跟着正文的口径走：连接列表是整份替换的，再说「合并」会让用户
        // 以为本机自己加的连接还在，而它们连同已保存的 Key 已经没了。
        label: t("确认替换并导入"), variant: "primary", keepOpen: true,
        onClick: () => runModelConfigImport(preview, handle),
      },
    ],
  });
}

function openImportExpiredModal(preview: ModelImportPreview): void {
  const elapsedDays = preview.expires_at ? daysSince(preview.expires_at) : 0;
  let handle: ModalHandle;
  handle = openModal({
    tone: "warn",
    icon: "warn",
    wide: true,
    sourceLabel: t("设置 · 模型服务 · 导入配置"),
    title: t("此文件已过期"),
    body: [
      t("文件有效期至 {0}（{1}），其中的密钥已无法解开。", preview.expires_at ? formatReleaseDate(preview.expires_at) : t("未知"), elapsedDays > 0 ? t("已过去 {0} 天", elapsedDays) : t("刚刚过期")),
      buildKvList([
        [t("包含"), t("{0} 个用途", preview.roles.length)],
        [t("密钥"), textAndChip(t("{0} 个密钥 ", preview.sealed_key_count), createChip({ label: t("已失效，无法解开"), tone: "warn" }))],
      ]),
      buildInlineBanner("tint", t("连接和模型名称仍可正常导入，导入后需手动填写各连接的密钥。如需密钥，请让发送方重新导出。")),
      // 「仅导入配置」提交的 payload 和正常导入的完全一样，连接列表照样整份替换。
      // 不写这一句，「仅」字会让人以为影响有限，而本机自己加的连接和它们的 Key
      // 已经没了，用户只能在事后的 toast 里第一次看到这件事。
      replacesConnectionsNotice(),
    ],
    actions: [
      { label: t("取消"), variant: "default" },
      { label: t("仅导入配置（替换现有连接）"), variant: "primary", keepOpen: true, onClick: () => runModelConfigImport(preview, handle) },
    ],
  });
}

function openImportUnsupportedModal(preview: ModelImportPreview): void {
  let handle: ModalHandle;
  handle = openModal({
    tone: "warn",
    icon: "restart",
    wide: true,
    sourceLabel: t("设置 · 模型服务 · 导入配置"),
    title: t("需要更新软件才能解开密钥"),
    body: [
      t("此文件由更高版本的 Translator 导出，当前版本（{0}）无法解开其中的密钥。", PACKAGE_VERSION),
      buildInlineBanner("tint", t("请更新到最新版本后重新导入，或先仅导入配置，之后手动填写密钥。")),
      replacesConnectionsNotice(), // 同过期弹窗：「仅」字不代表影响有限，见那边的注释
    ],
    actions: [
      { label: t("仅导入配置（替换现有连接）"), keepOpen: true, onClick: () => runModelConfigImport(preview, handle) },
      { label: t("前往更新"), variant: "primary", onClick: () => navigate("settings", { page: "about" }) },
    ],
  });
}

export async function exportDocumentConfig(): Promise<void> {
  try {
    const payload = await client.request<JsonObject>("/api/document-config/export");
    const saved = await saveJsonFile("translator-document-config.xltparams", payload);
    if (!saved) return; // 用户在保存框里取消：静默返回
    showToast({ message: t("已导出文档翻译配置到 {0}；不含模型、密钥和本机输出目录。", saved) });
  } catch (error) {
    showToast({ message: t("导出失败：{0}", errorMessage(error)), error: true });
  }
}

/** 翻译参数和提示词文件都能从这里导入（内容是同一种），所以两个后缀都接受。 */
export const DOCUMENT_CONFIG_ACCEPT = "application/json,.json,.xltparams,.xltprompt";

export function importDocumentConfig(): void {
  pickJsonFile(previewDocumentConfigImport, t("文档翻译配置导入预览失败"), DOCUMENT_CONFIG_ACCEPT);
}

/** 翻译参数、提示词文件的导入预览；选文件导入和拖进窗口（config-drop.ts）共用。失败时抛出。 */
export async function previewDocumentConfigImport(fileName: string, payload: JsonObject): Promise<void> {
  const preview = await client.request<{ areas: string[]; app_version: string }>(
    "/api/document-config/import/preview",
    { method: "POST", body: JSON.stringify(payload) },
  );
  openDocumentImportPreviewModal(fileName, payload, preview.areas);
}

export function openDocumentImportPreviewModal(fileName: string, payload: JsonObject, areas: string[]): void {
  const list = document.createElement("ul");
  list.style.margin = "0 0 8px";
  list.style.paddingLeft = "18px";
  list.style.fontSize = "12.5px";
  for (const area of areas.length ? areas : [t("没有可识别的配置变更。")]) {
    const li = document.createElement("li");
    li.textContent = tx(area);
    list.append(li);
  }
  let handle: ModalHandle;
  handle = openModal({
    tone: "warn",
    icon: "gear",
    sourceLabel: t("设置 · 翻译参数 · 导入配置"),
    title: t("预览导入文档翻译配置"),
    body: [
      t("{0} · 仅覆盖文件中列出的设置项，其余设置保持不变。", fileName),
      list,
      t("此配置包不含模型、密钥和本机输出目录，导入后这些内容保持不变。"),
    ],
    actions: [
      { label: t("取消"), variant: "default" },
      {
        label: t("确认导入"), variant: "primary", keepOpen: true,
        onClick: async () => {
          try {
            await client.request("/api/document-config/import", { method: "POST", body: JSON.stringify(payload) });
            await refreshSettings();
            renderBody();
            handle.close();
            showToast({ message: t("文档翻译配置已导入。") });
          } catch (error) {
            showToast({ message: errorMessage(error), error: true });
          }
        },
      },
    ],
  });
}

export function pickJsonFile(
  onPicked: (fileName: string, payload: JsonObject) => Promise<void>,
  failureLabel: string,
  accept = "application/json,.json",
): void {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = accept;
  input.onchange = async () => {
    const file = input.files?.[0];
    if (!file) return;
    try {
      await onPicked(file.name, JSON.parse(await file.text()) as JsonObject);
    } catch (error) {
      showToast({ message: `${failureLabel}${t("：")}${errorMessage(error)}`, error: true });
    }
  };
  input.click();
}

/**
 * 诊断包导出。落盘、取消、报错三种结局都在这里说清楚：
 * 只有真的写进磁盘才弹成功 toast，用户按取消就什么都不弹。
 *
 * 原来这里另有一份自己 invoke `sidecar_info` 的 `fetchWithToken` + `downloadBinary`，
 * 和 ApiClient 里的实现逐行重复；现在统一走 client.saveBinaryDownload()。
 */
export async function exportDiagnostics(path: string, fallbackFilename: string): Promise<void> {
  try {
    await ensureConnected();
    const saved = await client.saveBinaryDownload(path, fallbackFilename);
    if (!saved) return; // 用户取消：静默
    showToast({ message: t("诊断包已保存到：{0}", saved) });
  } catch (error) {
    showToast({ message: t("导出诊断失败：{0}", errorMessage(error)), error: true });
  }
}
