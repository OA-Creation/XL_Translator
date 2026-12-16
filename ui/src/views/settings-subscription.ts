// 设置视图 · 订阅账号登录（OAuth 消费级订阅，Issue #661 / PR-5）。
//
// 负责：
// 1. 单次简洁风险提示弹窗（无勾选框、无二次弹窗；同一段提示内写明 Claude / Google 主动封号风险）；
// 2. 订阅服务商元数据、账号并发上限（默认 10、范围 1–50、超过 10 显示风险提醒）；
// 3. 受管运行组件（CLIProxyAPI）按需下载、进度轮询与卸载；
// 4. OAuth 浏览器登录 / 设备码登录轮询、手动回调兜底、账号状态与本机请求统计（不造假进度条）。

import {
  clearElement,
  createBusyButton,
  createButton,
  createChip,
  flashCopied,
  openModal,
  reserveCopied,
  showToast,
  type ChipTone,
  type ModalHandle,
} from "../components";
import { icon } from "../icons";
import { fmtNum, localeTag, t, tx } from "../i18n";
import {
  client,
  errorMessage,
  fieldWithHint,
  mountToken,
  openExternalUrl,
  optRow,
  record,
  renderBody,
  selectField,
  settings,
  text,
  type PoolConnection,
} from "./settings";

// ---------------------------------------------------------------------------
// 类型与默认值
// ---------------------------------------------------------------------------

export type SubscriptionProviderInfo = {
  id: string;
  label: string;
  auth_flow: "browser" | "device" | string;
  high_risk: boolean;
  default_concurrency: number;
  min_concurrency: number;
  max_concurrency: number;
  warn_concurrency_above: number;
};

export type SubscriptionConcurrencyConfig = {
  default: number;
  min: number;
  max: number;
  warn_above: number;
};

export type SubscriptionAccountInfo = {
  account_id: string;
  auth_id: string;
  name: string;
  provider: string;
  provider_label: string;
  prefix: string;
  email: string;
  label: string;
  display_label: string;
  account_type: string;
  status: string;
  status_message: string;
  disabled: boolean;
  unavailable: boolean;
  requires_sign_in: boolean;
  quota_blocked: boolean;
  recovery_stage: string;
  renewal_state: string;
  next_retry_after: string;
  access_token_expires_at: string;
  last_refresh: string;
  success_count: number;
  failed_count: number;
};

export type SubscriptionComponentInstallProgress = {
  running: boolean;
  phase?: string;
  done?: number;
  total?: number;
  error?: string;
  cancelled?: boolean;
};

export type SubscriptionProxyComponentStatus = {
  /** 后端订阅登录开关（internal_switches.subscription_accounts_enabled）；false 时整块订阅界面不出现。 */
  enabled?: boolean;
  state: string;
  installed: boolean;
  version: string;
  latest_version: string;
  outdated: boolean;
  path: string;
  platform: string;
  one_click_supported: boolean;
  one_click_reason: string;
  download_bytes: number;
  install: SubscriptionComponentInstallProgress;
  proxy?: {
    running?: boolean;
    pid?: number;
    port?: number;
    version?: string;
  };
};

export type SubscriptionOAuthStartResponse = {
  provider: string;
  state: string;
  flow: "browser" | "device" | string;
  auth_url: string;
  user_code: string;
  verification_uri: string;
  expires_in: number;
  target_auth_id: string;
};

export type SubscriptionOAuthPollResponse = {
  state: string;
  status: "wait" | "ok" | "error" | string;
  error: string;
  auth_id: string;
  account: SubscriptionAccountInfo | null;
  models: string[];
  adopted: boolean;
  requires_sign_in: boolean;
};

export type SubscriptionAccountStatusKind =
  | "unsigned"
  | "signed_in"
  | "needs_relogin"
  | "cooling_down"
  | "quota_exhausted"
  | "error";

export type SubscriptionAccountStatusView = {
  kind: SubscriptionAccountStatusKind;
  chipLabel: string;
  chipTone: ChipTone;
  dotTone: "ok" | "warn" | "danger" | "mute";
  detail: string;
  usageText: string;
};

export const DEFAULT_SUBSCRIPTION_PROVIDER = "codex";

export const DEFAULT_SUBSCRIPTION_CONCURRENCY: SubscriptionConcurrencyConfig = {
  default: 10,
  min: 1,
  max: 50,
  warn_above: 10,
};

export const DEFAULT_SUBSCRIPTION_PROVIDERS: SubscriptionProviderInfo[] = [
  {
    id: "codex",
    label: "OpenAI · ChatGPT",
    auth_flow: "browser",
    high_risk: false,
    default_concurrency: 10,
    min_concurrency: 1,
    max_concurrency: 50,
    warn_concurrency_above: 10,
  },
  {
    id: "kimi",
    label: "Kimi（OAuth）", // i18n-ignore 兜底后端原文，显示走 subscriptionProviderOptionLabel
    auth_flow: "device",
    high_risk: false,
    default_concurrency: 10,
    min_concurrency: 1,
    max_concurrency: 50,
    warn_concurrency_above: 10,
  },
  {
    id: "copilot",
    label: "GitHub Copilot",
    auth_flow: "device",
    high_risk: false,
    default_concurrency: 10,
    min_concurrency: 1,
    max_concurrency: 50,
    warn_concurrency_above: 10,
  },
  {
    id: "claude",
    label: "Anthropic · Claude",
    auth_flow: "browser",
    high_risk: true,
    default_concurrency: 10,
    min_concurrency: 1,
    max_concurrency: 50,
    warn_concurrency_above: 10,
  },
  {
    id: "antigravity",
    label: "Google · Gemini / Antigravity",
    auth_flow: "browser",
    high_risk: true,
    default_concurrency: 10,
    min_concurrency: 1,
    max_concurrency: 50,
    warn_concurrency_above: 10,
  },
];

// ---------------------------------------------------------------------------
// 模块状态（与 settings.ts 同生命周期；unmount 时停掉所有轮询计时器）
// ---------------------------------------------------------------------------

let hydratedProviders: SubscriptionProviderInfo[] = DEFAULT_SUBSCRIPTION_PROVIDERS;
let hydratedConcurrency: SubscriptionConcurrencyConfig = { ...DEFAULT_SUBSCRIPTION_CONCURRENCY };
let localRiskAcknowledged = false;
// 订阅登录开关默认关：provider-defaults 返回非空 subscription_providers 才算开（关时后端给空列表），
// 组件状态接口再报 enabled=false 也算关。关时模型服务页不出现任何订阅相关的选项、表单、提示和请求。
let subscriptionFeatureOn = false;

let componentStatus: SubscriptionProxyComponentStatus | null = null;
let componentProbeInFlight = false;
let componentInstallTimer: number | null = null;

let accountsCache: SubscriptionAccountInfo[] = [];
let accountsLoaded = false;
let accountsFetchInFlight = false;

type ActiveOAuthSession = {
  role: string;
  connectionId: string;
  provider: string;
  state: string;
  flow: string;
  authUrl: string;
  userCode: string;
  verificationUri: string;
  expiresAt: number;
  showManualCallback: boolean;
  onCompleted: (result: SubscriptionOAuthPollResponse) => Promise<void> | void;
};

let activeOAuth: ActiveOAuthSession | null = null;
let oauthPollTimer: number | null = null;

// ---------------------------------------------------------------------------
// 纯工具函数（供单测直接调用）
// ---------------------------------------------------------------------------

export function applySubscriptionProviderDefaults(
  providers?: SubscriptionProviderInfo[] | null,
  concurrency?: Partial<SubscriptionConcurrencyConfig> | null,
): void {
  subscriptionFeatureOn = Array.isArray(providers) && providers.length > 0;
  if (Array.isArray(providers) && providers.length) {
    hydratedProviders = providers.map((item) => ({ ...item }));
  } else {
    hydratedProviders = DEFAULT_SUBSCRIPTION_PROVIDERS;
  }
  if (concurrency && typeof concurrency === "object") {
    hydratedConcurrency = {
      default: typeof concurrency.default === "number" ? concurrency.default : DEFAULT_SUBSCRIPTION_CONCURRENCY.default,
      min: typeof concurrency.min === "number" ? concurrency.min : DEFAULT_SUBSCRIPTION_CONCURRENCY.min,
      max: typeof concurrency.max === "number" ? concurrency.max : DEFAULT_SUBSCRIPTION_CONCURRENCY.max,
      warn_above: typeof concurrency.warn_above === "number" ? concurrency.warn_above : DEFAULT_SUBSCRIPTION_CONCURRENCY.warn_above,
    };
  } else {
    hydratedConcurrency = { ...DEFAULT_SUBSCRIPTION_CONCURRENCY };
  }
}

/** 订阅登录开关是否打开（只读已有接口字段，见 subscriptionFeatureOn）。 */
export function isSubscriptionFeatureEnabled(): boolean {
  return subscriptionFeatureOn && componentStatus?.enabled !== false;
}

export function subscriptionProviders(): SubscriptionProviderInfo[] {
  return hydratedProviders;
}

export function subscriptionConcurrencyBounds(): SubscriptionConcurrencyConfig {
  return hydratedConcurrency;
}

export function clampSubscriptionConcurrency(value: unknown): number {
  const bounds = subscriptionConcurrencyBounds();
  const parsed = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(parsed)) return bounds.default;
  const rounded = Math.round(parsed);
  return Math.max(bounds.min, Math.min(bounds.max, rounded));
}

export function isHighSubscriptionConcurrency(value: number): boolean {
  return value > subscriptionConcurrencyBounds().warn_above;
}

export function subscriptionProviderById(providerId: string): SubscriptionProviderInfo {
  const clean = (providerId || "").trim().toLowerCase();
  return hydratedProviders.find((item) => item.id === clean) ?? hydratedProviders[0] ?? DEFAULT_SUBSCRIPTION_PROVIDERS[0];
}

export function subscriptionProviderShortLabel(providerId: string): string {
  const clean = (providerId || "").trim().toLowerCase();
  if (clean === "codex") return "OpenAI · ChatGPT";
  if (clean === "kimi") return t("Kimi（OAuth）");
  if (clean === "copilot") return "GitHub Copilot";
  if (clean === "claude") return "Anthropic · Claude";
  if (clean === "antigravity") return "Google · Gemini / Antigravity";
  const matched = hydratedProviders.find((item) => item.id === clean);
  return matched ? tx(matched.label) : providerId;
}

export function subscriptionProviderOptionLabel(info: SubscriptionProviderInfo): string {
  const base = subscriptionProviderShortLabel(info.id);
  return info.high_risk ? t("{0}（高封号风险）", base) : base;
}

export function subscriptionProviderRiskHint(providerId: string): { text: string; tone: "danger" | "warn" | "mute" } {
  const clean = (providerId || "").trim().toLowerCase();
  if (clean === "claude") {
    return {
      tone: "danger",
      text: t("高封号风险：官方条款明确禁止第三方复用订阅授权并实施主动封号。"),
    };
  }
  if (clean === "antigravity") {
    return {
      tone: "danger",
      text: t("高封号风险：官方主动封禁第三方复用，仅一次申诉、二次永久封禁。"),
    };
  }
  if (clean === "copilot") {
    return {
      tone: "warn",
      text: t("较高风险：非官方合作客户端存在被限制或封禁风险。"),
    };
  }
  if (clean === "kimi") {
    return {
      tone: "mute",
      text: t("也可在「云端 API → Kimi」直接使用专属 API 密钥，无需运行组件。"),
    };
  }
  return {
    tone: "mute",
    text: t("消费级账号默认可能用于模型训练；大批量翻译请留意限流。"),
  };
}

export function formatCooldownTime(iso: string): string {
  const raw = (iso || "").trim();
  if (!raw) return "";
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return raw;
  const now = new Date();
  const sameDay = date.getFullYear() === now.getFullYear()
    && date.getMonth() === now.getMonth()
    && date.getDate() === now.getDate();
  return new Intl.DateTimeFormat(localeTag(), sameDay
    ? { hour: "2-digit", minute: "2-digit" }
    : { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(date);
}

export function findCachedSubscriptionAccount(
  accountId: string,
  provider = "",
): SubscriptionAccountInfo | null {
  const wanted = (accountId || "").trim();
  if (!wanted) return null;
  const cleanProvider = (provider || "").trim().toLowerCase();
  for (const item of accountsCache) {
    if (cleanProvider && item.provider && item.provider.toLowerCase() !== cleanProvider) continue;
    if (wanted === item.account_id || wanted === item.prefix || wanted === item.auth_id || wanted === item.name) {
      return item;
    }
  }
  return null;
}

export function cachedAccountsForProvider(provider: string): SubscriptionAccountInfo[] {
  const clean = (provider || "").trim().toLowerCase();
  return accountsCache.filter((item) => !clean || item.provider.toLowerCase() === clean);
}

/** 将后端账号状态归类为 5.3 节诚实展示的 UI 状态（绝不造假进度条）。 */
export function classifySubscriptionAccountState(
  connection: Pick<PoolConnection, "sub_account_id" | "sub_account_label"> | null,
  account: SubscriptionAccountInfo | null,
): SubscriptionAccountStatusView {
  const boundId = (connection?.sub_account_id || "").trim();
  if (!boundId) {
    return {
      kind: "unsigned",
      chipLabel: t("未登录"),
      chipTone: "warn",
      dotTone: "mute",
      detail: t("登录授权后自动显示真实状态与本机请求统计。"),
      usageText: "",
    };
  }
  if (account) {
    const total = Math.max(0, (account.success_count || 0) + (account.failed_count || 0));
    const usageText = total > 0
      ? t("本机已发 {0} 次请求（成功 {1}）", fmtNum(total), fmtNum(account.success_count || 0))
      : t("本机暂无请求记录");

    if (account.requires_sign_in || account.status === "sign_in_required") {
      return {
        kind: "needs_relogin",
        chipLabel: t("需重新登录"),
        chipTone: "dgr",
        dotTone: "danger",
        detail: t("登录已失效或被撤销，请点击「重新登录」。"),
        usageText,
      };
    }
    if (account.quota_blocked || account.recovery_stage === "quota_blocked") {
      const resetAt = formatCooldownTime(account.next_retry_after);
      return {
        kind: "quota_exhausted",
        chipLabel: t("周期额度已用尽"),
        chipTone: "dgr",
        dotTone: "danger",
        detail: resetAt
          ? t("预计 {0} 恢复；如有备用连接，任务会自动切换。", resetAt)
          : t("周期额度已用尽，请等待恢复或使用备用连接。"),
        usageText,
      };
    }
    if (account.status === "cooling_down") {
      const resetAt = formatCooldownTime(account.next_retry_after);
      return {
        kind: "cooling_down",
        chipLabel: t("冷却中"),
        chipTone: "warn",
        dotTone: "warn",
        detail: resetAt
          ? t("限流冷却中，预计 {0} 恢复。", resetAt)
          : t("服务商限流冷却中，稍后自动恢复。"),
        usageText,
      };
    }
    if (account.disabled || account.unavailable || account.status === "error" || account.status === "disabled") {
      return {
        kind: "error",
        chipLabel: t("状态异常"),
        chipTone: "warn",
        dotTone: "warn",
        detail: account.status_message ? tx(account.status_message) : t("账号当前不可用，请刷新状态或重新登录。"),
        usageText,
      };
    }
    return {
      kind: "signed_in",
      chipLabel: t("已登录"),
      chipTone: "ok",
      dotTone: "ok",
      detail: usageText,
      usageText,
    };
  }
  return {
    kind: "signed_in",
    chipLabel: t("已登录"),
    chipTone: "ok",
    dotTone: "ok",
    detail: t("已绑定本机账号；点击「刷新」可读取最新冷却与请求统计。"),
    usageText: "",
  };
}

// ---------------------------------------------------------------------------
// 单次简洁风险提示（方案 4.1 / 4.2：无勾选框、无二次弹窗）
// ---------------------------------------------------------------------------

export function isSubscriptionRiskAcknowledged(): boolean {
  if (localRiskAcknowledged) return true;
  const ack = record(settings?.subscription_risk_ack);
  return ack.acknowledged === true
    || (typeof ack.version === "number" && ack.version > 0)
    || Boolean(text(ack.acknowledged_at));
}

export function setLocalSubscriptionRiskAcknowledged(value: boolean): void {
  localRiskAcknowledged = value;
}

/** 首次切换到「订阅账号」时弹出一次：仅「取消 / 继续」，无勾选框，无二次确认窗。 */
export function openSubscriptionRiskNoticeModal(opts: {
  onContinue: () => void;
  onCancel?: () => void;
}): ModalHandle {
  const list = document.createElement("ol");
  list.className = "sub-risk-list";

  const addItem = (heading: string, bodyText: string, dangerNote?: string) => {
    const li = document.createElement("li");
    const strong = document.createElement("b");
    strong.textContent = heading;
    li.append(strong, document.createTextNode(bodyText));
    if (dangerNote) {
      const em = document.createElement("span");
      em.className = "sub-risk-danger";
      em.textContent = dangerNote;
      li.append(em);
    }
    list.append(li);
  };

  addItem(
    t("服务商条款与封号风险："),
    t("多数模型服务商限制或禁止在第三方软件中复用消费级订阅授权，使用本功能可能触发限流、临时冻结或封号。"),
    t("其中 Anthropic（Claude Pro/Max）与 Google（Gemini / Antigravity）已明确禁止第三方复用并实施主动封禁（Anthropic 可直接封号，Google 实行「仅一次申诉、二次永久封禁」），使用这两家订阅风险极高。"),
  );
  addItem(
    t("大批量翻译与并发风险："),
    t("文档翻译的请求频次远高于普通对话。系统默认为订阅账号设置并发上限 10（最高可调至 50）；调高并发（尤其是超过 10）会显著提高触发限流或封号的概率。"),
  );
  addItem(
    t("隐私与数据训练差异："),
    t("个人消费级订阅与付费开发者 API 的数据政策通常不同，部分厂商默认可能将消费级内容用于模型训练（除非您在官网手动关闭）。涉密或客户文件强烈建议使用付费 API 密钥或本地模型。"),
  );
  addItem(
    t("可用性无保证："),
    t("厂商随时可能调整或拦截授权接口，Translator 无法保证订阅登录长期可用。"),
  );

  const recBanner = document.createElement("div");
  recBanner.className = "banner tint sub-risk-rec";
  recBanner.append(icon("spark", { className: "ico" }));
  const recText = document.createElement("span");
  recText.className = "tx";
  recText.textContent = t("推荐方式：如需稳定、高并发且符合商业条款的翻译体验，建议优先使用「云端 API（API 密钥）」（含国内主流 Coding Plan / Token Plan 专属预设）。");
  recBanner.append(recText);

  let settled = false;
  let handle: ModalHandle;
  handle = openModal({
    tone: "warn",
    icon: "warn",
    wide: true,
    sourceLabel: t("设置 · 模型服务 · 订阅账号"),
    title: t("关于「订阅账号登录」的风险提示"),
    body: [
      t("「订阅账号登录」为实验性功能，通过本机运行的开源适配组件（CLIProxyAPI）将您的个人订阅账号转为本地接口供 Translator 调用。继续前请注意以下事项："),
      list,
      recBanner,
    ],
    actions: [
      {
        label: t("取消"),
        variant: "default",
        dismiss: true,
        onClick: () => {
          if (settled) return;
          settled = true;
          opts.onCancel?.();
        },
      },
      {
        label: t("继续"),
        variant: "primary",
        keepOpen: true,
        onClick: async () => {
          if (settled) return;
          const ack = await client.request<{ acknowledged?: boolean; version?: number; acknowledged_at?: string }>(
            "/api/subscriptions/risk-ack",
            { method: "POST" },
          );
          localRiskAcknowledged = true;
          if (settings) {
            settings.subscription_risk_ack = {
              acknowledged: ack.acknowledged ?? true,
              version: ack.version ?? 1,
              acknowledged_at: ack.acknowledged_at ?? new Date().toISOString(),
            };
          }
          settled = true;
          handle.close();
          opts.onContinue();
        },
      },
    ],
  });
  return handle;
}

// ---------------------------------------------------------------------------
// 后台状态探测与轮询控制
// ---------------------------------------------------------------------------

export function isSubscriptionComponentInstalled(): boolean {
  return Boolean(componentStatus?.installed);
}

export function stopSubscriptionPolling(): void {
  if (componentInstallTimer !== null) {
    window.clearTimeout(componentInstallTimer);
    componentInstallTimer = null;
  }
  if (oauthPollTimer !== null) {
    window.clearTimeout(oauthPollTimer);
    oauthPollTimer = null;
  }
}

export function ensureSubscriptionUiData(opts: { loadAccounts?: boolean } = {}): void {
  const token = mountToken;
  if (!componentStatus && !componentProbeInFlight) {
    componentProbeInFlight = true;
    void client.request<SubscriptionProxyComponentStatus>("/api/plugins/subscription-proxy")
      .then((status) => {
        if (token !== mountToken) return;
        componentStatus = status;
        if (status.install?.running) pollComponentInstall(token);
        if (opts.loadAccounts && status.installed && !accountsLoaded) {
          void refreshSubscriptionAccounts({ ensureStarted: false });
        }
        renderBody();
      })
      .catch(() => {
        // 组件状态接口暂不可用时不阻塞模型服务页渲染。
      })
      .finally(() => {
        componentProbeInFlight = false;
      });
  } else if (opts.loadAccounts && componentStatus?.installed && !accountsLoaded && !accountsFetchInFlight) {
    void refreshSubscriptionAccounts({ ensureStarted: false });
  }
}

export async function refreshSubscriptionComponentStatus(): Promise<SubscriptionProxyComponentStatus | null> {
  try {
    const status = await client.request<SubscriptionProxyComponentStatus>("/api/plugins/subscription-proxy");
    componentStatus = status;
    return status;
  } catch {
    return componentStatus;
  }
}

export async function refreshSubscriptionAccounts(
  opts: { ensureStarted?: boolean; provider?: string } = {},
): Promise<SubscriptionAccountInfo[]> {
  if (accountsFetchInFlight) return accountsCache;
  accountsFetchInFlight = true;
  const token = mountToken;
  try {
    const query = new URLSearchParams();
    if (opts.provider) query.set("provider", opts.provider);
    if (opts.ensureStarted) query.set("ensure_started", "true");
    const suffix = query.toString() ? `?${query.toString()}` : "";
    const payload = await client.request<{
      accounts?: SubscriptionAccountInfo[];
      risk_ack?: { acknowledged?: boolean; version?: number; acknowledged_at?: string };
    }>(`/api/subscriptions/accounts${suffix}`);
    if (token !== mountToken) return accountsCache;
    if (Array.isArray(payload.accounts)) {
      if (opts.provider) {
        const clean = opts.provider.trim().toLowerCase();
        accountsCache = [
          ...accountsCache.filter((item) => item.provider.toLowerCase() !== clean),
          ...payload.accounts,
        ];
      } else {
        accountsCache = payload.accounts;
      }
      accountsLoaded = true;
    }
    if (payload.risk_ack?.acknowledged) localRiskAcknowledged = true;
    return accountsCache;
  } catch {
    return accountsCache;
  } finally {
    accountsFetchInFlight = false;
  }
}

async function refreshSingleAccountStatus(
  accountId: string,
  provider: string,
): Promise<SubscriptionAccountInfo | null> {
  const query = new URLSearchParams({ ensure_started: "true" });
  if (provider) query.set("provider", provider);
  const payload = await client.request<{ account?: SubscriptionAccountInfo }>(
    `/api/subscriptions/accounts/${encodeURIComponent(accountId)}/status?${query.toString()}`,
  );
  if (payload.account) {
    upsertCachedAccount(payload.account);
    return payload.account;
  }
  return null;
}

function upsertCachedAccount(account: SubscriptionAccountInfo): void {
  const index = accountsCache.findIndex(
    (item) => item.account_id === account.account_id || (account.auth_id && item.auth_id === account.auth_id),
  );
  if (index >= 0) accountsCache[index] = account;
  else accountsCache.push(account);
  accountsLoaded = true;
}

function removeCachedAccount(accountId: string): void {
  accountsCache = accountsCache.filter(
    (item) => item.account_id !== accountId && item.auth_id !== accountId && item.prefix !== accountId,
  );
}

// ---------------------------------------------------------------------------
// 受管组件（CLIProxyAPI）安装与卸载
// ---------------------------------------------------------------------------

function formatMb(bytes: number): string {
  if (!bytes || bytes <= 0) return "";
  return `${Math.max(1, Math.round(bytes / (1024 * 1024)))} MB`;
}

function pollComponentInstall(token: number): void {
  if (componentInstallTimer !== null) {
    window.clearTimeout(componentInstallTimer);
    componentInstallTimer = null;
  }
  componentInstallTimer = window.setTimeout(async () => {
    componentInstallTimer = null;
    if (token !== mountToken) return;
    try {
      const progress = await client.request<SubscriptionComponentInstallProgress>(
        "/api/plugins/subscription-proxy/install-progress",
      );
      if (token !== mountToken) return;
      if (componentStatus) componentStatus = { ...componentStatus, install: progress };
      if (progress.running) {
        renderBody();
        pollComponentInstall(token);
        return;
      }
      await refreshSubscriptionComponentStatus();
      if (token !== mountToken) return;
      if (progress.phase === "done") {
        showToast({ message: t("订阅登录组件已安装并校验通过。") });
      } else if (progress.error) {
        showToast({ message: tx(progress.error), error: !progress.cancelled });
      }
      renderBody();
    } catch {
      // 短暂失败时保留当前显示，避免循环报错
    }
  }, 600);
}

async function startComponentInstall(): Promise<void> {
  const token = mountToken;
  const progress = await client.request<SubscriptionComponentInstallProgress>(
    "/api/plugins/subscription-proxy/install",
    { method: "POST" },
  );
  if (token !== mountToken) return;
  if (componentStatus) {
    componentStatus = { ...componentStatus, install: progress };
  }
  renderBody();
  if (progress.running) {
    pollComponentInstall(token);
  } else {
    await refreshSubscriptionComponentStatus();
    renderBody();
  }
}

async function cancelComponentInstall(): Promise<void> {
  await client.request("/api/plugins/subscription-proxy/cancel-install", { method: "POST" });
  await refreshSubscriptionComponentStatus();
  renderBody();
}

function confirmUninstallComponent(): void {
  openModal({
    tone: "warn",
    icon: "trash",
    sourceLabel: t("设置 · 模型服务 · 订阅登录组件"),
    title: t("卸载订阅登录组件？"),
    body: [
      t("卸载后将停止本地 CLIProxyAPI 代理并移除组件文件；已保存的云端 API 密钥和翻译记录不受影响。"),
      t("如需再次使用订阅账号登录，可随时重新一键下载安装。"),
    ],
    actions: [
      { label: t("取消"), variant: "default", dismiss: true },
      {
        label: t("确认卸载"),
        variant: "danger-solid",
        onClick: async () => {
          const status = await client.request<SubscriptionProxyComponentStatus>(
            "/api/plugins/subscription-proxy/uninstall",
            { method: "POST" },
          );
          componentStatus = status;
          accountsCache = [];
          accountsLoaded = false;
          showToast({ message: t("订阅登录组件已卸载。") });
          renderBody();
        },
      },
    ],
  });
}

/** 底部全局设置节里的紧凑运行组件行（零折叠，与「分散到不同连接」开关同排在页底）。 */
export function buildSubscriptionComponentRow(): HTMLElement {
  const status = componentStatus;
  const installing = Boolean(status?.install?.running);
  const installed = Boolean(status?.installed);

  let desc: string;
  const controls: HTMLElement[] = [];

  if (!status) {
    desc = t("按需下载的本地开源组件（CLIProxyAPI · MIT），仅监听 127.0.0.1；使用云端 API 密钥或国内套餐预设无需安装。");
    controls.push(createBusyButton({
      label: t("检查状态"),
      busyLabel: t("检查中…"),
      busyKey: "sub-comp:probe",
      size: "mini",
      onClick: async () => {
        await refreshSubscriptionComponentStatus();
        renderBody();
      },
    }));
  } else if (installing) {
    const done = status.install.done || 0;
    const total = status.install.total || status.download_bytes || 0;
    const pct = total > 0 ? Math.min(99, Math.round((done / total) * 100)) : 0;
    desc = pct > 0
      ? t("正在下载并校验 CLIProxyAPI… {0}%", pct)
      : t("正在下载并校验 CLIProxyAPI…");
    controls.push(createBusyButton({
      label: t("取消"),
      busyLabel: t("取消中…"),
      busyKey: "sub-comp:cancel",
      size: "mini",
      onClick: () => cancelComponentInstall(),
    }));
  } else if (installed) {
    const ver = status.version || status.latest_version;
    const runningText = status.proxy?.running ? t("本地代理运行中") : t("按需启动（当前待机）");
    desc = ver
      ? t("CLIProxyAPI v{0} · {1} · 仅监听 127.0.0.1，已关闭外部面板。", ver, runningText)
      : t("已安装 · {0} · 仅监听 127.0.0.1。", runningText);
    if (status.outdated && status.one_click_supported) {
      controls.push(createBusyButton({
        label: t("更新"),
        busyLabel: t("更新中…"),
        busyKey: "sub-comp:install",
        size: "mini",
        variant: "primary",
        onClick: () => startComponentInstall(),
      }));
    }
    controls.push(createButton({
      label: t("卸载"),
      size: "mini",
      onClick: () => confirmUninstallComponent(),
    }));
  } else {
    const sizeText = formatMb(status.download_bytes);
    desc = !status.one_click_supported && status.one_click_reason
      ? tx(status.one_click_reason)
      : sizeText
        ? t("未安装 · 仅使用「订阅账号」时按需下载（约 {0}，SHA-256 校验）；云端 API 无需安装。", sizeText)
        : t("未安装 · 仅使用「订阅账号」时按需下载（SHA-256 校验）；云端 API 无需安装。");
    if (status.one_click_supported) {
      controls.push(createBusyButton({
        label: t("下载并启用"),
        busyLabel: t("准备中…"),
        busyKey: "sub-comp:install",
        size: "mini",
        onClick: () => startComponentInstall(),
      }));
    } else {
      controls.push(createBusyButton({
        label: t("查看项目页"),
        busyLabel: t("打开中…"),
        busyKey: "sub-comp:official",
        size: "mini",
        onClick: async () => {
          const info = await client.request<{ url?: string }>("/api/plugins/subscription-proxy/official-download", { method: "POST" });
          if (info.url) await openExternalUrl(info.url);
        },
      }));
    }
  }

  return optRow({
    title: t("订阅登录运行组件"),
    hint: t("订阅账号登录通过本机运行的开源组件 CLIProxyAPI（MIT）完成 OAuth 授权，仅监听 127.0.0.1 随机端口，凭据隔离保存在本机应用数据目录，绝不随配置导出。"),
    desc,
    control: controls,
  });
}

// ---------------------------------------------------------------------------
// OAuth 浏览器登录 & 设备码轮询
// ---------------------------------------------------------------------------

function scheduleOAuthPoll(token: number): void {
  if (oauthPollTimer !== null) {
    window.clearTimeout(oauthPollTimer);
    oauthPollTimer = null;
  }
  oauthPollTimer = window.setTimeout(async () => {
    oauthPollTimer = null;
    const session = activeOAuth;
    if (!session || token !== mountToken) return;
    if (Date.now() > session.expiresAt) {
      activeOAuth = null;
      showToast({ message: t("登录已超时，请重新发起授权。"), error: true });
      renderBody();
      return;
    }
    try {
      const query = new URLSearchParams({
        state: session.state,
        bind_prefix: "true",
        fetch_models: "true",
      });
      const polled = await client.request<SubscriptionOAuthPollResponse>(
        `/api/subscriptions/oauth/status?${query.toString()}`,
      );
      if (token !== mountToken || activeOAuth?.state !== session.state) return;
      if (polled.status === "wait") {
        scheduleOAuthPoll(token);
        return;
      }
      activeOAuth = null;
      if (polled.status === "ok" && polled.account) {
        upsertCachedAccount(polled.account);
        await session.onCompleted(polled);
        showToast({ message: t("订阅账号授权成功：{0}", polled.account.display_label || polled.account.account_id) });
        renderBody();
        return;
      }
      showToast({
        message: polled.error ? tx(polled.error) : t("订阅账号登录失败，请重试。"),
        error: true,
      });
      renderBody();
    } catch (error) {
      if (token !== mountToken || activeOAuth?.state !== session.state) return;
      activeOAuth = null;
      showToast({ message: t("查询登录状态失败：{0}", errorMessage(error)), error: true });
      renderBody();
    }
  }, 1500);
}

async function startOAuthSession(opts: {
  role: string;
  connectionId: string;
  provider: string;
  targetAccountId?: string;
  onCompleted: (result: SubscriptionOAuthPollResponse) => Promise<void> | void;
}): Promise<void> {
  const token = mountToken;
  if (activeOAuth) {
    await cancelActiveOAuthSession({ silent: true });
  }
  const started = await client.request<SubscriptionOAuthStartResponse>("/api/subscriptions/oauth/start", {
    method: "POST",
    body: JSON.stringify({
      provider: opts.provider,
      target_account_id: opts.targetAccountId || "",
      is_webui: true,
    }),
  });
  if (token !== mountToken) return;
  const ttlMs = Math.max(120, started.expires_in || 300) * 1000;
  activeOAuth = {
    role: opts.role,
    connectionId: opts.connectionId,
    provider: started.provider || opts.provider,
    state: started.state,
    flow: started.flow || "browser",
    authUrl: started.auth_url,
    userCode: started.user_code || "",
    verificationUri: started.verification_uri || started.auth_url,
    expiresAt: Date.now() + ttlMs,
    showManualCallback: false,
    onCompleted: opts.onCompleted,
  };
  renderBody();
  if (started.flow !== "device" && started.auth_url) {
    void openExternalUrl(started.auth_url);
  }
  scheduleOAuthPoll(token);
}

async function cancelActiveOAuthSession(opts: { silent?: boolean } = {}): Promise<void> {
  const session = activeOAuth;
  activeOAuth = null;
  if (oauthPollTimer !== null) {
    window.clearTimeout(oauthPollTimer);
    oauthPollTimer = null;
  }
  if (session?.state) {
    try {
      await client.request(
        `/api/subscriptions/oauth/session?state=${encodeURIComponent(session.state)}`,
        { method: "DELETE" },
      );
    } catch {
      // 取消已结束或超时的会话失败可静默忽略
    }
  }
  if (!opts.silent) {
    showToast({ message: t("已取消本次登录授权。") });
    renderBody();
  }
}

async function submitManualCallback(session: ActiveOAuthSession, rawInput: string): Promise<void> {
  const trimmed = rawInput.trim();
  if (!trimmed) {
    showToast({ message: t("请粘贴浏览器回调地址或授权码。"), error: true });
    return;
  }
  const isUrl = /^https?:\/\//i.test(trimmed);
  await client.request("/api/subscriptions/oauth/callback", {
    method: "POST",
    body: JSON.stringify({
      provider: session.provider,
      state: session.state,
      redirect_url: isUrl ? trimmed : "",
      code: isUrl ? "" : trimmed,
    }),
  });
  showToast({ message: t("已提交回调，正在完成授权…") });
  scheduleOAuthPoll(mountToken);
}

// ---------------------------------------------------------------------------
// 订阅账号两列表单字段构造（嵌入 settings-models.ts 的 .grid2，零折叠）
// ---------------------------------------------------------------------------

export type SubscriptionFormResult = {
  providerSelectEl: HTMLSelectElement;
  concurrencyInput: HTMLInputElement;
  getSubAccountId: () => string;
  getSubAccountLabel: () => string;
  getSubMaxConcurrency: () => number;
  providerFieldRoot: HTMLElement;
  authFieldRoot: HTMLElement;
  concurrencyFieldRoot: HTMLElement;
  statusFieldRoot: HTMLElement;
};

export function buildSubscriptionFormFields(opts: {
  role: string;
  selected: PoolConnection | null;
  formSubProvider: string;
  formSubAccountId: string;
  formSubAccountLabel: string;
  formSubConcurrency: number;
  onProviderChanged: (nextProvider: string) => void;
  onConcurrencyChanged: (value: number) => void;
  onAccountBound: (args: {
    provider: string;
    accountId: string;
    accountLabel: string;
    models?: string[];
  }) => Promise<void>;
  onAccountSignedOut: () => Promise<void>;
}): SubscriptionFormResult {
  const { role, selected } = opts;
  let boundAccountId = opts.formSubAccountId;
  let boundAccountLabel = opts.formSubAccountLabel;
  let currentConcurrency = clampSubscriptionConcurrency(opts.formSubConcurrency);

  const providers = subscriptionProviders();
  const providerInfo = subscriptionProviderById(opts.formSubProvider);

  // 1. 订阅服务商下拉（Claude / Google 直接列出，切服务商不弹二次确认窗）
  const providerFieldHandle = selectField(
    t("订阅服务商"),
    providers.map((item) => ({ value: item.id, label: subscriptionProviderOptionLabel(item) })),
    providerInfo.id,
    (value) => {
      const nextHint = subscriptionProviderRiskHint(value);
      paintProviderRiskNote(nextHint);
      // 切换服务商时，原账号不再匹配新服务商；清除旧绑定，等保存后由用户在新服务商下登录。
      if (value !== opts.formSubProvider) {
        boundAccountId = "";
        boundAccountLabel = "";
      }
      opts.onProviderChanged(value);
    },
    {
      hint: t("通过本机受管开源组件（CLIProxyAPI）完成 OAuth 登录。Claude 与 Google 存在极高封号风险；如需稳定高并发，建议使用「云端 API」。"),
    },
  );
  const providerSelectEl = providerFieldHandle.select;
  providerSelectEl.id = "settings-model-provider";
  providerSelectEl.dataset.formScope = `${role}|subscription|${selected?.id ?? ""}`;

  const providerRiskNote = document.createElement("p");
  providerRiskNote.className = "field-note";
  const paintProviderRiskNote = (hint: { text: string; tone: "danger" | "warn" | "mute" }) => {
    providerRiskNote.textContent = hint.text;
    providerRiskNote.classList.toggle("danger", hint.tone === "danger");
    providerRiskNote.classList.toggle("warn", hint.tone === "warn");
  };
  paintProviderRiskNote(subscriptionProviderRiskHint(providerInfo.id));
  providerFieldHandle.root.append(providerRiskNote);

  // 2. 账号授权状态框
  const authHost = document.createElement("div");
  authHost.className = "sub-auth-host";
  const authFieldRoot = fieldWithHint(
    t("账号授权状态"),
    authHost,
    t("授权令牌仅保存在本机受限隔离目录（0600 / Windows 仅当前用户可读），绝不随配置导出，也不会写入诊断包。"),
  );

  const cachedAccount = findCachedSubscriptionAccount(boundAccountId, providerInfo.id);
  const statusView = classifySubscriptionAccountState(
    { sub_account_id: boundAccountId, sub_account_label: boundAccountLabel },
    cachedAccount,
  );
  const matchingOAuth = activeOAuth
    && activeOAuth.role === role
    && activeOAuth.connectionId === (selected?.id ?? "")
    && activeOAuth.provider === providerInfo.id
    ? activeOAuth
    : null;

  const triggerLogin = (targetAccountId = "") => startOAuthSession({
    role,
    connectionId: selected?.id ?? "",
    provider: providerSelectEl.value || providerInfo.id,
    targetAccountId,
    onCompleted: async (polled) => {
      if (!polled.account) return;
      boundAccountId = polled.account.account_id;
      boundAccountLabel = polled.account.display_label || polled.account.email || polled.account.account_id;
      await opts.onAccountBound({
        provider: polled.account.provider || providerSelectEl.value || providerInfo.id,
        accountId: boundAccountId,
        accountLabel: boundAccountLabel,
        models: polled.models,
      });
    },
  });

  const compInstalled = componentStatus === null ? true : componentStatus.installed;
  const compInstalling = Boolean(componentStatus?.install?.running);

  if (componentStatus && !compInstalled) {
    const box = document.createElement("div");
    box.className = "sub-auth-box";
    const idWrap = document.createElement("div");
    idWrap.className = "sub-auth-id";
    const dot = document.createElement("span");
    dot.className = "cd warn";
    const label = document.createElement("span");
    if (compInstalling) {
      const done = componentStatus.install.done || 0;
      const total = componentStatus.install.total || componentStatus.download_bytes || 0;
      const pct = total > 0 ? Math.min(99, Math.round((done / total) * 100)) : 0;
      label.textContent = pct > 0 ? t("正在下载组件… {0}%", pct) : t("正在下载组件…");
    } else {
      const sizeText = formatMb(componentStatus.download_bytes);
      label.textContent = sizeText
        ? t("需先安装运行组件（约 {0}）", sizeText)
        : t("需先安装运行组件");
    }
    idWrap.append(dot, label);
    const acts = document.createElement("div");
    acts.className = "sub-auth-acts";
    if (compInstalling) {
      acts.append(createBusyButton({
        label: t("取消"),
        busyLabel: t("取消中…"),
        busyKey: "sub-comp:cancel",
        size: "mini",
        onClick: () => cancelComponentInstall(),
      }));
    } else if (componentStatus.one_click_supported) {
      acts.append(createBusyButton({
        label: t("下载并启用"),
        busyLabel: t("下载中…"),
        busyKey: "sub-comp:install",
        size: "mini",
        variant: "primary",
        onClick: () => startComponentInstall(),
      }));
    } else {
      acts.append(createBusyButton({
        label: t("查看项目页"),
        busyLabel: t("打开中…"),
        busyKey: "sub-comp:official",
        size: "mini",
        onClick: async () => {
          const info = await client.request<{ url?: string }>("/api/plugins/subscription-proxy/official-download", { method: "POST" });
          if (info.url) await openExternalUrl(info.url);
        },
      }));
    }
    box.append(idWrap, acts);
    authHost.append(box);
  } else if (matchingOAuth) {
    const box = document.createElement("div");
    box.className = "sub-oauth-pending";
    if (matchingOAuth.flow === "device" && matchingOAuth.userCode) {
      const codeRow = document.createElement("div");
      codeRow.className = "sub-device-row";
      const codeLabel = document.createElement("span");
      codeLabel.className = "sub-device-label";
      codeLabel.textContent = t("设备登录码");
      const codeEl = document.createElement("code");
      codeEl.className = "sub-device-code";
      codeEl.textContent = matchingOAuth.userCode;
      const copyBtn = reserveCopied(createButton({
        label: t("复制"),
        icon: "copy",
        size: "mini",
        onClick: () => {
          void navigator.clipboard?.writeText(matchingOAuth.userCode).then(() => flashCopied(copyBtn)).catch(() => {
            showToast({ message: t("无法复制到剪贴板，请手动复制代码。"), error: true });
          });
        },
      }));
      codeRow.append(codeLabel, codeEl, copyBtn);
      box.append(codeRow);
    }
    const actionRow = document.createElement("div");
    actionRow.className = "sub-auth-box";
    const idWrap = document.createElement("div");
    idWrap.className = "sub-auth-id";
    const dot = document.createElement("span");
    dot.className = "cd warn";
    const statusLabel = document.createElement("span");
    statusLabel.textContent = matchingOAuth.flow === "device"
      ? t("请在浏览器输入上方代码完成授权…")
      : t("等待浏览器完成授权…");
    idWrap.append(dot, statusLabel);
    const acts = document.createElement("div");
    acts.className = "sub-auth-acts";
    const openUrl = matchingOAuth.verificationUri || matchingOAuth.authUrl;
    if (openUrl) {
      acts.append(createButton({
        label: matchingOAuth.flow === "device" ? t("打开验证页") : t("重新打开"),
        icon: "ext",
        size: "mini",
        variant: matchingOAuth.flow === "device" ? "primary" : "default",
        onClick: () => void openExternalUrl(openUrl),
      }));
    }
    acts.append(createBusyButton({
      label: t("取消"),
      busyLabel: t("取消中…"),
      busyKey: `sub-oauth:cancel:${matchingOAuth.state}`,
      size: "mini",
      onClick: () => cancelActiveOAuthSession(),
    }));
    actionRow.append(idWrap, acts);
    box.append(actionRow);

    if (matchingOAuth.flow !== "device") {
      if (!matchingOAuth.showManualCallback) {
        const manualToggle = document.createElement("button");
        manualToggle.type = "button";
        manualToggle.className = "resume-link sub-manual-link";
        manualToggle.textContent = t("浏览器未自动跳回？手动粘贴回调链接");
        manualToggle.addEventListener("click", () => {
          matchingOAuth.showManualCallback = true;
          renderBody();
        });
        box.append(manualToggle);
      } else {
        const manualRow = document.createElement("div");
        manualRow.className = "sub-manual-row";
        const cbInput = document.createElement("input");
        cbInput.type = "text";
        cbInput.placeholder = t("粘贴完整回调网址或授权码");
        const submitBtn = createBusyButton({
          label: t("提交"),
          busyLabel: t("提交中…"),
          busyKey: `sub-oauth:cb:${matchingOAuth.state}`,
          size: "mini",
          variant: "primary",
          onClick: () => submitManualCallback(matchingOAuth, cbInput.value),
        });
        manualRow.append(cbInput, submitBtn);
        box.append(manualRow);
      }
    }
    authHost.append(box);
  } else if (boundAccountId) {
    const box = document.createElement("div");
    box.className = "sub-auth-box";
    const idWrap = document.createElement("div");
    idWrap.className = "sub-auth-id";
    const dot = document.createElement("span");
    dot.className = `cd ${statusView.dotTone}`;
    const displayName = cachedAccount?.display_label || boundAccountLabel || boundAccountId;
    const nameEl = document.createElement("span");
    nameEl.className = "sub-auth-name fit-clip";
    nameEl.textContent = displayName;
    nameEl.title = displayName;
    idWrap.append(dot, nameEl);

    const acts = document.createElement("div");
    acts.className = "sub-auth-acts";
    acts.append(createBusyButton({
      label: t("重新登录"),
      busyLabel: t("发起中…"),
      busyKey: `sub-oauth:start:${role}:${selected?.id ?? ""}`,
      size: "mini",
      variant: statusView.kind === "needs_relogin" ? "primary" : "default",
      onClick: () => triggerLogin(boundAccountId),
    }));
    acts.append(createBusyButton({
      label: t("退出"),
      busyLabel: t("退出中…"),
      busyKey: `sub-oauth:signout:${role}:${selected?.id ?? ""}`,
      size: "mini",
      variant: "danger",
      onClick: async () => {
        const targetId = boundAccountId;
        await client.request(
          `/api/subscriptions/accounts/${encodeURIComponent(targetId)}?provider=${encodeURIComponent(providerInfo.id)}&unbind_connections=true`,
          { method: "DELETE" },
        );
        removeCachedAccount(targetId);
        boundAccountId = "";
        boundAccountLabel = "";
        await opts.onAccountSignedOut();
        showToast({ message: t("已退出订阅账号，并已清除本机授权凭据。") });
      },
    }));
    box.append(idWrap, acts);
    authHost.append(box);
  } else {
    const box = document.createElement("div");
    box.className = "sub-auth-box";
    const idWrap = document.createElement("div");
    idWrap.className = "sub-auth-id";
    const dot = document.createElement("span");
    dot.className = "cd";
    const label = document.createElement("span");
    label.textContent = t("尚未授权此订阅账号");
    idWrap.append(dot, label);
    const acts = document.createElement("div");
    acts.className = "sub-auth-acts";
    acts.append(createBusyButton({
      label: providerInfo.auth_flow === "device" ? t("获取设备码") : t("使用浏览器登录"),
      busyLabel: t("发起中…"),
      busyKey: `sub-oauth:start:${role}:${selected?.id ?? ""}`,
      size: "mini",
      variant: "primary",
      onClick: () => triggerLogin(""),
    }));
    box.append(idWrap, acts);
    authHost.append(box);

    // 本机已有同服务商已登录账号时，允许直接选用（如同时给「统一与复核」复用同一账号）
    const existing = cachedAccountsForProvider(providerInfo.id).filter((item) => !item.disabled);
    if (existing.length) {
      const reuseRow = document.createElement("div");
      reuseRow.className = "sub-reuse-row";
      const hint = document.createElement("span");
      hint.className = "field-note";
      hint.textContent = t("或选用本机已登录账号：");
      reuseRow.append(hint);
      for (const acct of existing.slice(0, 3)) {
        reuseRow.append(createBusyButton({
          label: acct.display_label || acct.account_id,
          busyLabel: t("绑定中…"),
          busyKey: `sub-bind:${role}:${acct.account_id}`,
          size: "mini",
          onClick: async () => {
            boundAccountId = acct.account_id;
            boundAccountLabel = acct.display_label || acct.email || acct.account_id;
            await opts.onAccountBound({
              provider: acct.provider || providerInfo.id,
              accountId: boundAccountId,
              accountLabel: boundAccountLabel,
            });
          },
        }));
      }
      authHost.append(reuseRow);
    }
  }

  const authNote = document.createElement("p");
  authNote.className = "field-note";
  authNote.textContent = t("授权完成后自动回填可用模型列表；本软件不保存账号密码。");
  authFieldRoot.append(authNote);

  // 3. 该账号并发上限（默认 10，范围 1–50，超过 10 显示温和的风险提醒）
  const bounds = subscriptionConcurrencyBounds();
  const concurrencyInput = document.createElement("input");
  concurrencyInput.type = "number";
  concurrencyInput.id = "settings-model-sub-concurrency";
  concurrencyInput.min = String(bounds.min);
  concurrencyInput.max = String(bounds.max);
  concurrencyInput.step = "1";
  concurrencyInput.value = String(currentConcurrency);

  const concurrencyNote = document.createElement("p");
  concurrencyNote.className = "field-note";
  const paintConcurrencyNote = (val: number) => {
    const over = isHighSubscriptionConcurrency(val);
    concurrencyNote.classList.toggle("warn", over);
    concurrencyNote.textContent = over
      ? t("当前并发 {0} 超过 {1}，会增加被服务商限流或封号的风险，请确认您的套餐支持较高并发。", val, bounds.warn_above)
      : t("默认 {0}，范围 {1}–{2}；超过 {3} 会增加限流或封号风险。", bounds.default, bounds.min, bounds.max, bounds.warn_above);
  };
  paintConcurrencyNote(currentConcurrency);

  concurrencyInput.addEventListener("input", () => {
    const raw = Number(concurrencyInput.value);
    if (Number.isFinite(raw) && raw > 0) {
      paintConcurrencyNote(Math.round(raw));
    }
  });
  concurrencyInput.addEventListener("change", () => {
    const clamped = clampSubscriptionConcurrency(concurrencyInput.value);
    currentConcurrency = clamped;
    concurrencyInput.value = String(clamped);
    paintConcurrencyNote(clamped);
    opts.onConcurrencyChanged(clamped);
  });

  const concurrencyFieldRoot = fieldWithHint(
    t("该账号并发上限"),
    concurrencyInput,
    t("默认 10，范围 1–50。实际并发取「翻译参数」与「此上限」中的较小值；同一订阅账号跨用途共用此并发上限。"),
  );
  concurrencyFieldRoot.append(concurrencyNote);

  // 4. 账号状态与用量（方案 5.3：实事求是，无虚假进度条）
  const statusBox = document.createElement("div");
  statusBox.className = "sub-status-box";
  const statusSummary = document.createElement("div");
  statusSummary.className = "sub-status-summary";
  const statusBadge = createChip({ label: statusView.chipLabel, tone: statusView.chipTone });
  const statusDetail = document.createElement("span");
  statusDetail.className = "sub-status-text";
  statusDetail.textContent = statusView.detail;
  statusSummary.append(statusBadge, statusDetail);
  statusBox.append(statusSummary);

  if (boundAccountId && compInstalled) {
    statusBox.append(createBusyButton({
      label: t("刷新"),
      busyLabel: t("刷新中…"),
      busyKey: `sub-status:${role}:${boundAccountId}`,
      size: "mini",
      variant: "ghost",
      onClick: async () => {
        try {
          await refreshSingleAccountStatus(boundAccountId, providerInfo.id);
          renderBody();
        } catch (error) {
          showToast({ message: t("刷新账号状态失败：{0}", errorMessage(error)), error: true });
        }
      },
    }));
  }

  const statusFieldRoot = fieldWithHint(
    t("状态与用量"),
    statusBox,
    t("显示本地代理上报的真实授权、冷却状态与本机请求计数；各厂商未公开精确剩余额度，因此不显示估算进度条。建议在连接池中配置云端 API 作备用。"),
  );

  // 懒加载组件状态与已登录账号列表（不触发代理自动拉起）
  ensureSubscriptionUiData({ loadAccounts: true });

  return {
    providerSelectEl,
    concurrencyInput,
    getSubAccountId: () => boundAccountId,
    getSubAccountLabel: () => boundAccountLabel,
    getSubMaxConcurrency: () => clampSubscriptionConcurrency(concurrencyInput.value),
    providerFieldRoot: providerFieldHandle.root,
    authFieldRoot,
    concurrencyFieldRoot,
    statusFieldRoot,
  };
}

/** 供连接池行使用的状态视图（根据当前已缓存账号态诚实展示，无额外请求）。 */
export function subscriptionConnectionStatusView(connection: PoolConnection): SubscriptionAccountStatusView {
  const cached = findCachedSubscriptionAccount(
    connection.sub_account_id || "",
    connection.sub_provider || connection.provider || "",
  );
  return classifySubscriptionAccountState(connection, cached);
}

/** 清空本地测试/重绘状态（单测用）。 */
export function resetSubscriptionUiStateForTests(opts: { componentStatus?: SubscriptionProxyComponentStatus | null } = {}): void {
  stopSubscriptionPolling();
  subscriptionFeatureOn = false;
  hydratedProviders = DEFAULT_SUBSCRIPTION_PROVIDERS;
  hydratedConcurrency = { ...DEFAULT_SUBSCRIPTION_CONCURRENCY };
  localRiskAcknowledged = false;
  componentStatus = opts.componentStatus ?? null;
  componentProbeInFlight = false;
  accountsCache = [];
  accountsLoaded = false;
  accountsFetchInFlight = false;
  activeOAuth = null;
}

export function clearSubscriptionRiskAckNoticeForRefresh(): void {
  const ack = record(settings?.subscription_risk_ack);
  if (ack.acknowledged === true || (typeof ack.version === "number" && ack.version > 0) || Boolean(text(ack.acknowledged_at))) {
    localRiskAcknowledged = true;
  }
}

export { clearElement };
