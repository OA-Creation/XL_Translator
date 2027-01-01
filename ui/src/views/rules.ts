// 「我的规则」页（工作包 6.1，界面 maple 2026-12-04 定稿）：按规则包分组列出规则，
// 整包和单条开关、类型筛选、新建/编辑规则（带测试和范围检查）、规则包导入导出。
// 规则内容只在本机，存在应用数据目录 user_rules.json（core/user_rules/store.py）。

import type { ViewParams } from "../router";
import { navigate } from "../router";
import { setTopbar } from "../shell";
import {
  clearElement,
  createBusyButton,
  createButton,
  createDropdown,
  createSegmented,
  createSwitch,
  createEmptyState,
  createMenuButton,
  openMenu,
  openModal,
  showToast,
  type LanguageOption,
  createHintBadge,
  joinSentences,
} from "../components";
import { icon } from "../icons";
import { t, tx, fmtNum, localized } from "../i18n";
import { saveJsonFile } from "../save-file";
import { fitPlaceholder } from "../text-fit";
import {
  KIND_ORDER,
  loadRules,
  publishRules,
  rulesClient,
  saveRules,
  type MatchMode,
  type RuleErrorDetail,
  type RuleKind,
  type RulePack,
  type RulesView,
  type UserRule,
} from "../user-rules";
import "./rules.css";
import { NOT_LEAVING, leaveAndRemove } from "../motion";

type JsonObject = Record<string, unknown>;

export const KIND_LABELS: Record<RuleKind, string> = localized(() => ({
  keep: t("保留原文"),
  protect: t("保护片段"),
  require: t("附加要求"),
  check: t("核对"),
  exempt: t("免于复核"),
}));

const KIND_DESCRIPTIONS: Record<RuleKind, string> = localized(() => ({
  keep: t("整段文字不翻译"),
  protect: t("匹配的片段保持不变，其余正常翻译"),
  require: t("命中时向模型附加一条要求"),
  check: t("翻译后核对，不符合时标记需复核"),
  exempt: t("不因指定检查标记需复核"),
}));

export const KIND_CLASS: Record<RuleKind, string> = { keep: "nt", protect: "pr", require: "rq", check: "ck", exempt: "ps" };

const MODE_LABELS: Record<MatchMode, string> = localized(() => ({
  contains: t("包含"),
  equals: t("完全相同"),
  pattern: t("格式匹配"),
  regex: t("正则表达式"),
}));

const MODE_HINTS: Record<MatchMode, string> = localized(() => ({
  contains: t("文字中出现这段内容即匹配。"),
  equals: t("整段文字与这段内容完全相同才匹配。"),
  pattern: t("# 表示一位数字，@ 表示一个字母，* 表示任意字符。"),
  regex: t("按正则表达式匹配。不支持嵌套重复和反向引用。"),
}));

const EXEMPT_LABELS: Record<string, string> = localized(() => ({
  same_as_source: t("译文与原文相同"),
  residual: t("残留原文"),
  numbers: t("数字不一致"),
}));

/** 文件类型：与任务的 surface 一致。 */
const SURFACES: { value: string; label: () => string }[] = [
  { value: "excel", label: () => "Excel" },
  { value: "word", label: () => "Word" },
  { value: "pdf", label: () => "PDF" },
  { value: "cad", label: () => "CAD" },
  { value: "ext:pptx", label: () => "PPT" },
  { value: "ext:text", label: () => t("文本") },
  { value: "ext:subtitle", label: () => t("字幕") },
];

const PROMPT_SURFACES = ["excel", "word", "cad"];

let mounted = false;
let root: HTMLElement | null = null;
let data: RulesView | null = null;
let filter: RuleKind | "all" = "all";
let query = "";
let targetOptions: LanguageOption[] = [];
let presetNames: string[] = [];
let choicesProblem: string | null = ""; // null = 选项读到了

// ---------------------------------------------------------------------------
// 页面
// ---------------------------------------------------------------------------

export function mount(container: HTMLElement, _params: ViewParams): void {
  mounted = true;
  root = container;
  container.classList.add("rules-content");
  paintTopbar();
  const loading = createEmptyState({ title: t("正在读取规则…"), icon: "rules" });
  container.append(loading);
  void refresh();
  void loadChoices();
}

export function unmount(): void {
  mounted = false;
  root = null;
}

async function refresh(): Promise<void> {
  try {
    data = await loadRules();
  } catch (error) {
    if (!mounted || !root) return;
    clearElement(root);
    root.append(createEmptyState({ title: t("规则读取失败"), description: errorText(error), icon: "warn" }));
    return;
  }
  if (!mounted) return;
  if (data.recovered_from) {
    showToast({ message: t("规则文件已损坏，已备份到 {0} 并新建空规则库。", data.recovered_from), error: true });
  }
  render();
}

async function loadChoices(): Promise<void> {
  try {
    const client = await rulesClient();
    const pairs = await client.request<{ target_options: LanguageOption[] }>("/api/tm/language-pairs");
    targetOptions = pairs.target_options.filter((option) => option.can_target !== false);
    const names = new Set<string>();
    for (const surface of PROMPT_SURFACES) {
      const domain = await client.request<{ custom_prompts?: Record<string, unknown> }>(`/api/domains/${surface}`);
      for (const name of Object.keys(domain.custom_prompts ?? {})) if (name.trim()) names.add(name.trim());
    }
    presetNames = [...names].sort();
    choicesProblem = null;
    // 适用范围一列要显示语言名称，读到后重画一次。
    if (mounted && data) render();
  } catch (error) {
    choicesProblem = errorText(error);
  }
}

function paintTopbar(): void {
  const count = data?.enabled_count ?? 0;
  setTopbar({
    title: t("我的规则"),
    status: data ? { label: t("已启用 {0} 条", fmtNum(count)), tone: count ? "ok" : "idle" } : undefined,
  });
}

function el<K extends keyof HTMLElementTagNameMap>(tag: K, className = "", text = ""): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function allRules(): UserRule[] {
  return (data?.packs ?? []).flatMap((pack) => pack.rules);
}

function render(): void {
  if (!root || !data) return;
  paintTopbar();
  clearElement(root);
  const page = el("div", "mr");

  const top = el("div", "mr-top");
  const search = el("label", "mr-search");
  search.append(icon("search", { size: "sm" }));
  const input = el("input");
  input.type = "search";
  input.placeholder = t("搜索规则名称或匹配内容…");
  input.value = query;
  input.addEventListener("input", () => {
    query = input.value.trim();
    paintPacks(scroll);
  });
  search.append(input);
  top.append(search, el("div", "sp"));
  top.append(
    createButton({ label: t("新建规则"), icon: "plus", variant: "primary", onClick: () => openEditor(null, null) }),
    createButton({ label: t("导入"), icon: "down", onClick: () => pickImportFile() }),
    createBusyButton({ label: t("导出"), busyLabel: t("导出中…"), busyKey: "export:rules", icon: "upload", onClick: () => exportPacks([]) }),
  );
  const more = createMenuButton({ label: t("更多") });
  more.addEventListener("click", () => openMenu(more, [{ label: t("新建规则包"), onSelect: () => void createPack() }]));
  top.append(more);
  page.append(top);
  page.append(buildQuickRuleBar());

  const filters = el("div", "mr-filters");
  const rules = allRules();
  const chip = (value: RuleKind | "all", label: string, count: number) => {
    const node = el("button", `mr-f${filter === value ? " on" : ""}`);
    node.type = "button";
    node.append(document.createTextNode(label + " "), el("b", "", fmtNum(count)));
    node.addEventListener("click", () => {
      filter = value;
      render();
    });
    return node;
  };
  filters.append(chip("all", t("全部"), rules.length));
  for (const kind of KIND_ORDER) filters.append(chip(kind, KIND_LABELS[kind], rules.filter((rule) => rule.kind === kind).length));
  filters.append(createHintBadge(joinSentences(
    t("多条规则同时命中时，依次按保留原文、保护片段、核对、免于复核处理；同类规则按列表顺序处理。"),
    t("术语和固定译法请在「记忆库」中设置。"),
    t("规则仅在本机生效。"),
  )));
  page.append(filters);

  const scroll = el("div", "mr-scroll");
  paintPacks(scroll);
  page.append(scroll);

  root.append(page);
}

function visible(rule: UserRule): boolean {
  if (filter !== "all" && rule.kind !== filter) return false;
  if (!query) return true;
  const hay = `${rule.name}\n${rule.match.value}\n${rule.requirement}`.toLowerCase();
  return hay.includes(query.toLowerCase());
}

function paintPacks(scroll: HTMLElement): void {
  clearElement(scroll);
  const packs = data?.packs ?? [];
  if (!packs.length || !packs.some((pack) => pack.rules.length)) {
    const empty = createEmptyState({
      title: t("尚无规则"),
      icon: "rules",
    });
    scroll.append(empty);
    if (!packs.length) return;
  }
  for (const pack of packs) {
    const shown = pack.rules.filter(visible);
    if ((filter !== "all" || query) && !shown.length) continue;
    scroll.append(buildPack(pack, shown));
  }
}

function packStatus(pack: RulePack): string {
  const parts = [t("{0} 条", fmtNum(pack.rules.length))];
  if (pack.imported && pack.imported_at) parts.push(t("{0} 导入", pack.imported_at.slice(0, 10)));
  parts.push(pack.enabled ? t("已启用") : t("未启用"));
  return parts.join(" · ");
}

function buildPack(pack: RulePack, rules: UserRule[]): HTMLElement {
  const box = el("div", "mr-pack");
  const head = el("div", "mr-ph");
  head.append(
    createSwitch({ checked: pack.enabled, onChange: (checked) => void mutate(() => { pack.enabled = checked; }) }),
    el("h4", "", pack.name),
    el("span", "cnt", packStatus(pack)),
    el("span", "sp"),
  );
  const exportLink = el("button", "lk linklike", t("导出规则包"));
  exportLink.type = "button";
  exportLink.addEventListener("click", () => void exportPacks([pack.id]));
  const moreBtn = el("button", "more", "⋯");
  moreBtn.type = "button";
  moreBtn.setAttribute("aria-label", t("更多"));
  moreBtn.addEventListener("click", () =>
    openMenu(moreBtn, [
      { label: t("在此包中新建规则"), onSelect: () => openEditor(null, pack) },
      { label: t("重命名"), onSelect: () => renamePack(pack) },
      { label: t("删除规则包"), onSelect: () => deletePack(pack) },
    ]),
  );
  head.append(exportLink, moreBtn);
  box.append(head);
  if (pack.imported && !pack.enabled) {
    const banner = el("div", "mr-banner");
    banner.append(icon("warn", { size: "sm" }), document.createTextNode(t("导入的规则包默认不启用。请逐条检查后再启用。")));
    box.append(banner);
  }
  if (!rules.length) {
    box.append(el("div", "mr-row empty", t("此规则包中没有规则。")));
    return box;
  }
  const header = el("div", "mr-row head");
  for (const label of [t("启用"), t("类型"), t("规则"), t("适用范围"), t("上次任务"), ""]) header.append(el("span", "", label));
  box.append(header);
  for (const rule of rules) box.append(buildRow(pack, rule));
  return box;
}

export function kindChip(kind: RuleKind): HTMLElement {
  return el("span", `mrk ${KIND_CLASS[kind] ?? "nt"}`, KIND_LABELS[kind] ?? kind);
}

/** 规则一行的第二行：匹配方式和内容，附加要求、核对、免于复核再补一句。 */
export function ruleSummary(rule: UserRule): HTMLElement {
  const line = el("div", "pt");
  const em = (text: string) => el("em", "", text);
  line.append(em(MODE_LABELS[rule.match.mode] ?? rule.match.mode), document.createTextNode(` ${rule.match.value}`));
  if (rule.kind === "require" && rule.requirement) line.append(em(t("；要求：")), document.createTextNode(rule.requirement));
  if (rule.kind === "check") {
    line.append(em(rule.expect_kind === "absent" ? t("；译文中不应出现") : t("；译文中应出现")), document.createTextNode(` ${rule.expect.value}`));
  }
  if (rule.kind === "exempt" && rule.exempt.length) {
    line.append(em(t("；不因「{0}」标记需复核", rule.exempt.map((key) => EXEMPT_LABELS[key] ?? key).join(t("、")))));
  }
  return line;
}

export function whenSummary(rule: UserRule): string {
  const parts: string[] = [];
  if (rule.when.target_langs.length) {
    parts.push(t("译成 {0}", rule.when.target_langs.map((code) => targetOptions.find((o) => o.code === code)?.display_name ?? code).join(t("、"))));
  }
  parts.push(
    rule.when.surfaces.length
      ? rule.when.surfaces.map((key) => SURFACES.find((s) => s.value === key)?.label() ?? key).join(t("、"))
      : t("全部文件类型"),
  );
  if (rule.when.presets.length) parts.push(t("补充要求「{0}」", rule.when.presets.join(t("、"))));
  const paths = rule.when.paths ?? [];
  if (paths.length) parts.push(t("只用于路径含「{0}」的文件", paths.join(t("、"))));
  return parts.join(" · ");
}

function lastTaskText(rule: UserRule): string {
  const record = data?.last_task?.[rule.id];
  if (!record) return "—";
  if (rule.kind === "require") return t("应用于 {0} 批", fmtNum(record.hits));
  if (record.flagged) return t("命中 {0} 处，{1} 处需复核", fmtNum(record.hits), fmtNum(record.flagged));
  return t("命中 {0} 处", fmtNum(record.hits));
}

function buildRow(pack: RulePack, rule: UserRule): HTMLElement {
  const row = el("div", `mr-row${!rule.enabled || !pack.enabled ? " dim" : ""}`);
  const body = el("div", "body");
  body.append(el("div", "nm", rule.name || rule.match.value), ruleSummary(rule));
  const moreBtn = el("button", "more", "⋯");
  moreBtn.type = "button";
  moreBtn.setAttribute("aria-label", t("更多"));
  moreBtn.addEventListener("click", () => {
    const index = pack.rules.indexOf(rule);
    openMenu(moreBtn, [
      { label: t("编辑"), onSelect: () => openEditor(rule, pack) },
      ...(index > 0 ? [{ label: t("上移"), onSelect: () => void mutate(() => moveRule(pack, index, -1)) }] : []),
      ...(index < pack.rules.length - 1 ? [{ label: t("下移"), onSelect: () => void mutate(() => moveRule(pack, index, 1)) }] : []),
      { label: t("删除"), onSelect: () => deleteRule(pack, rule) },
    ]);
  });
  row.append(
    createSwitch({ checked: rule.enabled, onChange: (checked) => void mutate(() => { rule.enabled = checked; }) }),
    kindChip(rule.kind),
    body,
    el("div", "when", whenSummary(rule)),
    el("div", "hit", lastTaskText(rule)),
    moreBtn,
  );
  body.addEventListener("dblclick", () => openEditor(rule, pack));
  return row;
}

function moveRule(pack: RulePack, index: number, delta: number): void {
  const [rule] = pack.rules.splice(index, 1);
  pack.rules.splice(index + delta, 0, rule);
}

/** 在一份副本上改，存成功才换上；失败时提示原因、界面不变。 */
async function mutate(change: () => void): Promise<boolean> {
  if (!data) return false;
  const backup = JSON.stringify(data.packs);
  change();
  try {
    data = await saveRules(data.packs);
    render();
    return true;
  } catch (error) {
    data.packs = JSON.parse(backup) as RulePack[];
    render();
    showToast({ message: t("规则保存失败：{0}", errorText(error)), error: true });
    return false;
  }
}

function newId(): string {
  return Math.random().toString(16).slice(2, 14);
}

function defaultPack(): RulePack {
  const packs = data!.packs;
  const found = packs.find((pack) => !pack.imported && pack.name === t("我的规则"))
    ?? packs.find((pack) => !pack.imported && pack.name === "我的规则"); // i18n-ignore
  if (found) return found;
  const pack: RulePack = { id: newId(), name: t("我的规则"), enabled: true, imported: false, imported_at: "", rules: [] };
  packs.unshift(pack);
  return pack;
}

function askName(title: string, initial: string, onDone: (name: string) => void): void {
  const input = el("input", "mr-input");
  input.value = initial;
  input.maxLength = 60;
  const modal = openModal({
    tone: "tint",
    icon: "edit",
    title,
    body: [input],
    actions: [
      { label: t("取消") },
      {
        label: t("确定"),
        variant: "primary",
        onClick: () => {
          const name = input.value.trim();
          if (name) onDone(name);
        },
      },
    ],
  });
  window.setTimeout(() => input.focus(), 0);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && input.value.trim()) {
      onDone(input.value.trim());
      modal.close();
    }
  });
}

async function createPack(): Promise<void> {
  askName(t("新建规则包"), "", (name) => void mutate(() => {
    data!.packs.push({ id: newId(), name, enabled: true, imported: false, imported_at: "", rules: [] });
  }));
}

function renamePack(pack: RulePack): void {
  askName(t("重命名规则包"), pack.name, (name) => void mutate(() => { pack.name = name; }));
}

function deletePack(pack: RulePack): void {
  openModal({
    tone: "danger",
    icon: "trash",
    title: t("删除规则包「{0}」？", pack.name),
    body: [t("将删除其中的 {0} 条规则，此操作不可撤销。", fmtNum(pack.rules.length))],
    actions: [
      { label: t("取消") },
      { label: t("删除"), variant: "danger", onClick: () => void mutate(() => { data!.packs = data!.packs.filter((p) => p !== pack); }) },
    ],
  });
}

function deleteRule(pack: RulePack, rule: UserRule): void {
  openModal({
    tone: "danger",
    icon: "trash",
    title: t("删除规则「{0}」？", rule.name || rule.match.value),
    body: [t("此操作不可撤销。")],
    actions: [
      { label: t("取消") },
      { label: t("删除"), variant: "danger", onClick: () => void mutate(() => { pack.rules = pack.rules.filter((r) => r !== rule); }) },
    ],
  });
}

// ---------------------------------------------------------------------------
// 一句话快速建规则与快捷模板（C-07）
// ---------------------------------------------------------------------------

export interface QuickRulePrefill {
  draft: UserRule;
  sample: string;
}

/** 根据模式和匹配内容自动构造一条可直接命中的测试示例，避免普通用户手填示例。 */
export function buildSampleForMatch(mode: MatchMode, value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return "";
  if (mode === "pattern") {
    return trimmed.replace(/#/g, "1").replace(/@/g, "A").replace(/\*/g, "01");
  }
  if (mode === "contains" || mode === "equals") return trimmed;
  return "";
}

function cleanTargetToken(raw: string): string {
  return raw.trim().replace(/^[「『"“'‘【\[]+|[」』"”'’】\]。.,，;；]+$/g, "").trim();
}

function inferMatchMode(value: string): MatchMode {
  return /[#@*]/.test(value) ? "pattern" : "contains";
}

/**
 * 把一句自然语言或编号/专名快速解析为规则草稿与测试示例。
 * 例：「KX-#### 不翻译」→ 保护片段 + 格式匹配 KX-#### + 示例 KX-1111；
 *     「整段保留 DRAFT」→ 保留原文；
 *     「遇到表头时要求：使用名词短语」→ 附加要求；
 *     「译文中不应出现 TBD」→ 核对（译文中不应出现）。
 */
export function parseQuickRuleDraft(rawText: string): QuickRulePrefill {
  const draft = blankRule();
  const text = rawText.trim();
  if (!text) return { draft, sample: "" };

  // 1) 附加要求：「遇到 X 时要求 Y」「遇到 X，要求 Y」「X 要求：Y」
  const reqMatch = text.match(/^(?:遇到|碰到|包含|当出现)?\s*(.+?)\s*(?:时|后)?(?:，|,)?\s*(?:附加要求|要求|请|需)\s*[:：]?\s*(.+)$/) // i18n-ignore 解析用户输入句式
    ?? text.match(/^when\s+(.+?)\s+require\s*[:：]?\s*(.+)$/i);
  if (reqMatch && reqMatch[1].trim() && reqMatch[2].trim()) {
    const target = cleanTargetToken(reqMatch[1]);
    const requirement = reqMatch[2].trim();
    if (target) {
      draft.kind = "require";
      draft.match = { mode: inferMatchMode(target), value: target };
      draft.requirement = requirement;
      draft.name = target;
      return { draft, sample: buildSampleForMatch(draft.match.mode, target) };
    }
  }

  // 2) 核对：「译文中不应出现 X」「译文不应出现 X」「译文中应出现 X」
  const absentMatch = text.match(/^(?:译文中?|翻译后)?(?:不应出现|不要出现|不能出现|禁止出现)\s*(.+)$/); // i18n-ignore 解析用户输入句式
  if (absentMatch && absentMatch[1].trim()) {
    const target = cleanTargetToken(absentMatch[1]);
    if (target) {
      const mode = inferMatchMode(target);
      draft.kind = "check";
      draft.expect_kind = "absent";
      draft.match = { mode, value: target };
      draft.expect = { mode, value: target };
      draft.name = target;
      return { draft, sample: buildSampleForMatch(mode, target) };
    }
  }
  const presentMatch = text.match(/^(?:译文中?|翻译后)?(?:必须出现|必须包含|应出现|应保留)\s*(.+)$/); // i18n-ignore 解析用户输入句式
  if (presentMatch && presentMatch[1].trim()) {
    const target = cleanTargetToken(presentMatch[1]);
    if (target) {
      const mode = inferMatchMode(target);
      draft.kind = "check";
      draft.expect_kind = "present";
      draft.match = { mode, value: target };
      draft.expect = { mode, value: target };
      draft.name = target;
      return { draft, sample: buildSampleForMatch(mode, target) };
    }
  }

  // 3) 整段保留原文 vs 保护片段（不翻译 / 保留原文 / 保持原样）
  const wholeKeep = /整段|全段|整句|whole\s+segment/i.test(text); // i18n-ignore 解析用户输入句式
  let stripped = text
    .replace(/^(?:请)?(?:把|将)?\s*/g, "") // i18n-ignore 解析用户输入句式
    .replace(/^(?:整段|全段|整句)\s*/g, "") // i18n-ignore 解析用户输入句式
    .replace(/^(?:不翻译|不要翻译|不用翻译|保留原文|保留|保持原样|保护片段|保护|do\s+not\s+translate|don't\s+translate|keep|protect|ne\s+pas\s+traduire)\s*[:：]?\s*/i, "") // i18n-ignore 解析用户输入句式
    .replace(/\s*(?:一律|全部|都)?(?:不翻译|不要翻译|不用翻译|保留原文|保持原样|原样保留|不译|keep\s+as\s+is|do\s+not\s+translate|ne\s+pas\s+traduire)\s*$/i, ""); // i18n-ignore 解析用户输入句式
  const target = cleanTargetToken(stripped || text);
  const mode = inferMatchMode(target);
  draft.kind = wholeKeep ? "keep" : "protect";
  draft.match = { mode, value: target };
  draft.name = target;
  return { draft, sample: buildSampleForMatch(mode, target) };
}

function quickTemplates(): Array<{ label: string; build: () => QuickRulePrefill }> {
  return [
    {
      label: t("编号格式不翻译"),
      build: () => {
        const draft = blankRule();
        draft.kind = "protect";
        draft.match = { mode: "pattern", value: "KX-####" };
        draft.name = t("编号格式不翻译");
        return { draft, sample: "KX-1024" };
      },
    },
    {
      label: t("品牌/公司名保留原文"),
      build: () => {
        const draft = blankRule();
        draft.kind = "protect";
        draft.match = { mode: "contains", value: "" };
        draft.name = t("品牌/公司名保留原文");
        return { draft, sample: "" };
      },
    },
    {
      label: t("命中时附加要求"),
      build: () => {
        const draft = blankRule();
        draft.kind = "require";
        draft.match = { mode: "contains", value: "" };
        draft.name = t("命中时附加要求");
        return { draft, sample: "" };
      },
    },
  ];
}

function buildQuickRuleBar(): HTMLElement {
  const wrap = el("div", "mr-quick");
  const row = el("div", "mr-quick-row");
  const quickInput = el("input", "mr-input");
  quickInput.type = "text";
  quickInput.maxLength = 300;
  fitPlaceholder(quickInput, t("用一句话添加规则，例如：KX-#### 不翻译、CIVISAFE 保留原文、遇到表头要求使用名词短语…"), t("用一句话添加规则，例如：KX-#### 不翻译"));
  const submit = () => {
    const raw = quickInput.value.trim();
    if (!raw) {
      openEditor(null, null);
      return;
    }
    const prefill = parseQuickRuleDraft(raw);
    quickInput.value = "";
    openEditor(null, null, prefill);
  };
  quickInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      submit();
    }
  });
  row.append(
    quickInput,
    createButton({ label: t("快速创建"), icon: "plus", onClick: submit }),
  );
  const tpls = el("div", "mr-quick-tpls");
  tpls.append(el("span", "", t("快捷模板：")));
  for (const tpl of quickTemplates()) {
    const chip = el("button", "mr-quick-tpl", tpl.label);
    chip.type = "button";
    chip.addEventListener("click", () => openEditor(null, null, tpl.build()));
    tpls.append(chip);
  }
  wrap.append(row, tpls);
  return wrap;
}

// ---------------------------------------------------------------------------
// 新建 / 编辑规则
// ---------------------------------------------------------------------------

function blankRule(): UserRule {
  return {
    id: newId(),
    name: "",
    kind: "protect",
    enabled: true,
    match: { mode: "pattern", value: "" },
    when: { target_langs: [], surfaces: [], presets: [], paths: [] },
    requirement: "",
    expect: { mode: "contains", value: "" },
    expect_kind: "present",
    hint: "",
    exempt: ["same_as_source"],
  };
}

interface TestResult {
  ok: boolean;
  count: number;
  error?: RuleErrorDetail;
  lines: { text: string; spans: [number, number][] }[];
}

function openEditor(existing: UserRule | null, pack: RulePack | null, prefill?: QuickRulePrefill): void {
  if (!data) return;
  if (choicesProblem !== null) {
    // 语言和补充要求还没读到：缺了选项的下拉只剩「全部」，会建出范围不对的规则。先重读，读不到就说明原因。
    void loadChoices().then(() => {
      if (!mounted) return;
      if (choicesProblem === null) openEditor(existing, pack, prefill);
      else showToast({ message: choicesProblem, error: true });
    });
    return;
  }
  const draft: UserRule = existing
    ? (JSON.parse(JSON.stringify(existing)) as UserRule)
    : prefill
      ? (JSON.parse(JSON.stringify(prefill.draft)) as UserRule)
      : blankRule();
  let sample = existing ? "" : (prefill?.sample ?? "");
  let lastCount = 0;
  let testTimer = 0;
  let testSeq = 0;
  const opener = document.activeElement as HTMLElement | null;

  const overlay = el("div", "overlay");
  const modal = el("div", "modal mr-dlg");
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  overlay.append(modal);
  const close = () => {
    document.removeEventListener("keydown", onKey);
    const hadFocus = overlay.contains(document.activeElement);
    leaveAndRemove(overlay, "modal", { inner: modal });
    if (hadFocus && opener?.isConnected) opener.focus?.();
  };
  const onKey = (event: KeyboardEvent) => {
    if (event.key === "Escape" && !document.querySelector(`.overlay${NOT_LEAVING} .modal:not(.mr-dlg)`)) close();
  };
  document.addEventListener("keydown", onKey);

  const head = el("div", "mr-dlg-head");
  head.append(
    el("h3", "", existing ? t("编辑规则") : t("新建规则")),
    el("div", "sub", t("规则用于指定特定写法的处理方式，不影响文件读写和模型配置。")),
  );
  modal.append(head);

  const dlgBody = el("div", "mr-dlg-body");
  modal.append(dlgBody);

  const section = (index: number, label: string, note = "") => {
    const sec = el("div", "mr-sec");
    const lb = el("div", "lb");
    lb.append(document.createTextNode(`${index} ${label}`));
    if (note) lb.append(el("span", "n", note));
    sec.append(lb);
    dlgBody.append(sec);
    return sec;
  };

  // 1 规则类型
  const kindSec = section(1, t("规则类型"));
  const kinds = el("div", "kinds");
  kindSec.append(kinds);
  const paintKinds = () => {
    clearElement(kinds);
    for (const kind of KIND_ORDER) {
      const card = el("button", `kind${draft.kind === kind ? " on" : ""}`);
      card.type = "button";
      card.append(el("b", "", KIND_LABELS[kind]), document.createTextNode(KIND_DESCRIPTIONS[kind]));
      card.addEventListener("click", () => {
        draft.kind = kind;
        paintKinds();
        paintExtra();
        scheduleTest();
      });
      kinds.append(card);
    }
  };

  // 2 匹配内容
  const matchSec = section(2, t("匹配内容"));
  const matchRow = el("div", "row2");
  const modeHint = el("div", "hintline");
  const valueInput = el("input", "mr-input mono");
  valueInput.value = draft.match.value;
  valueInput.maxLength = 300;
  valueInput.placeholder = t("例如 KX-####");
  const modeSeg = createSegmented({
    // 保持「包含 / 完全相同 / 格式匹配 / 正则表达式」，和下面「核对内容」那组顺序一致（maple 2026-12-13 确认不挪）。
    options: (Object.keys(MODE_LABELS) as MatchMode[]).map((mode) => ({ value: mode, label: MODE_LABELS[mode] })),
    value: draft.match.mode,
    ariaLabel: t("匹配方式"),
    onChange: (value) => {
      draft.match.mode = value as MatchMode;
      modeHint.textContent = MODE_HINTS[draft.match.mode];
      scheduleTest();
    },
  });
  modeHint.textContent = MODE_HINTS[draft.match.mode];
  valueInput.addEventListener("input", () => {
    draft.match.value = valueInput.value;
    scheduleTest();
  });
  matchRow.append(modeSeg, valueInput);
  matchSec.append(matchRow, modeHint);
  const extra = el("div", "mr-extra");
  matchSec.append(extra);

  const paintExtra = () => {
    clearElement(extra);
    if (draft.kind === "require") {
      const area = el("textarea", "mr-input area");
      area.maxLength = 500;
      area.placeholder = t("要附加的要求，例如：表头使用名词短语，不加句号");
      area.value = draft.requirement;
      area.addEventListener("input", () => { draft.requirement = area.value; });
      extra.append(el("div", "w", t("附加要求")), area);
    } else if (draft.kind === "check") {
      const row = el("div", "row2");
      const expectInput = el("input", "mr-input mono");
      expectInput.value = draft.expect.value;
      expectInput.maxLength = 300;
      expectInput.addEventListener("input", () => { draft.expect.value = expectInput.value; });
      row.append(
        createSegmented({
          options: [
            { value: "present", label: t("译文中应出现") },
            { value: "absent", label: t("译文中不应出现") },
          ],
          value: draft.expect_kind,
          ariaLabel: t("核对方式"),
          onChange: (value) => { draft.expect_kind = value as "present" | "absent"; },
        }),
        createSegmented({
          options: (["contains", "pattern", "regex"] as MatchMode[]).map((mode) => ({ value: mode, label: MODE_LABELS[mode] })),
          value: draft.expect.mode === "equals" ? "contains" : draft.expect.mode,
          ariaLabel: t("匹配方式"),
          onChange: (value) => { draft.expect.mode = value as MatchMode; },
        }),
        expectInput,
      );
      const hint = el("input", "mr-input");
      hint.maxLength = 500;
      hint.placeholder = t("可选，留空时自动生成");
      hint.value = draft.hint;
      hint.addEventListener("input", () => { draft.hint = hint.value; });
      extra.append(el("div", "w", t("核对内容")), row, el("div", "w", t("不符合时的提示")), hint);
    } else if (draft.kind === "exempt") {
      const boxes = el("div", "mr-checks");
      for (const key of Object.keys(EXEMPT_LABELS)) {
        const label = el("label", "mr-check");
        const box = el("input");
        box.type = "checkbox";
        box.checked = draft.exempt.includes(key);
        box.addEventListener("change", () => {
          draft.exempt = box.checked ? [...new Set([...draft.exempt, key])] : draft.exempt.filter((item) => item !== key);
        });
        label.append(box, document.createTextNode(EXEMPT_LABELS[key]));
        boxes.append(label);
      }
      extra.append(el("div", "w", t("免于以下检查")), boxes);
    }
  };

  // 3 适用范围
  const whenSec = section(3, t("适用范围"), t("未设置时适用于所有任务"));
  const when = el("div", "when3");
  const langField = el("div", "w", t("目标语言"));
  const langDrop = createDropdown({
    options: [{ value: "", label: t("全部") }, ...targetOptions.map((o) => ({ value: o.code, label: o.display_name }))],
    value: draft.when.target_langs[0] ?? "",
    onChange: (value) => { draft.when.target_langs = value ? [value] : []; },
  });
  langField.append(langDrop.root);
  const presetField = el("div", "w", t("补充要求"));
  const presetDrop = createDropdown({
    options: [{ value: "", label: t("全部") }, ...presetNames.map((name) => ({ value: name, label: name }))],
    value: draft.when.presets[0] ?? "",
    onChange: (value) => { draft.when.presets = value ? [value] : []; },
  });
  presetField.append(presetDrop.root);
  const surfaceField = el("div", "w wide", t("文件类型"));
  const surfaceChips = el("div", "mr-chips");
  const paintSurfaces = () => {
    clearElement(surfaceChips);
    const all = el("button", `mr-f${draft.when.surfaces.length ? "" : " on"}`, t("全部"));
    all.type = "button";
    all.addEventListener("click", () => { draft.when.surfaces = []; paintSurfaces(); });
    surfaceChips.append(all);
    for (const surface of SURFACES) {
      const on = draft.when.surfaces.includes(surface.value);
      const chip = el("button", `mr-f${on ? " on" : ""}`, surface.label());
      chip.type = "button";
      chip.addEventListener("click", () => {
        draft.when.surfaces = on ? draft.when.surfaces.filter((s) => s !== surface.value) : [...draft.when.surfaces, surface.value];
        paintSurfaces();
      });
      surfaceChips.append(chip);
    }
  };
  surfaceField.append(surfaceChips);
  const pathField = el("div", "w wide", t("生效范围"));
  const pathInput = el("input", "mr-input");
  pathInput.maxLength = 200;
  pathInput.placeholder = t("文件夹名或文件名，多个用逗号隔开；留空用于所有文件");
  pathInput.value = (draft.when.paths ?? []).join(", ");
  pathInput.addEventListener("input", () => {
    draft.when.paths = pathInput.value.split(/[,，、]/).map((part) => part.trim()).filter(Boolean);
  });
  pathField.append(pathInput);
  when.append(surfaceField, langField, presetField, pathField);
  whenSec.append(when);

  // 4 规则名称
  const nameSec = section(4, t("规则名称"), t("可选，留空时自动生成"));
  const nameInput = el("input", "mr-input");
  nameInput.maxLength = 60;
  nameInput.value = draft.name;
  nameInput.addEventListener("input", () => { draft.name = nameInput.value; });
  nameSec.append(nameInput);

  // 5 测试
  const testSec = section(5, t("测试"), t("输入示例文字，查看匹配结果"));
  const tryBox = el("div", "try");
  const sampleInput = el("textarea", "ta");
  sampleInput.placeholder = t("每行一段示例文字");
  sampleInput.value = sample;
  const preview = el("div", "ta preview");
  const result = el("div", "res ink", t("输入示例文字后显示匹配结果。"));
  sampleInput.addEventListener("input", () => {
    sample = sampleInput.value;
    scheduleTest();
  });
  tryBox.append(sampleInput, preview, result);
  testSec.append(tryBox);

  // 底栏
  const acts = el("div", "dlg-acts");
  const note = el("span", "l", t("测试至少匹配 1 处后方可保存。"));
  const right = el("span", "r");
  const cancel = createButton({ label: t("取消"), onClick: close });
  const save = createButton({ label: t("保存"), variant: "primary", disabled: true, onClick: () => void trySave() });
  right.append(cancel, save);
  acts.append(note, right);
  modal.append(acts);

  function scheduleTest(): void {
    window.clearTimeout(testTimer);
    testTimer = window.setTimeout(() => void runTest(), 220);
  }

  async function runTest(): Promise<void> {
    const seq = ++testSeq;
    if (!draft.match.value.trim() || !sample.trim()) {
      lastCount = 0;
      clearElement(preview);
      preview.hidden = true;
      result.className = "res ink";
      result.textContent = draft.match.value.trim() ? t("输入示例文字后显示匹配结果。") : t("请填写匹配内容。");
      save.disabled = true;
      return;
    }
    let payload: TestResult;
    try {
      const client = await rulesClient();
      payload = await client.request<TestResult>("/api/user-rules/test", {
        method: "POST",
        body: JSON.stringify({ rule: draft, sample }),
      });
    } catch (error) {
      if (seq !== testSeq) return;
      result.className = "res bad";
      result.textContent = errorText(error);
      save.disabled = true;
      return;
    }
    if (seq !== testSeq) return;
    clearElement(preview);
    if (!payload.ok) {
      lastCount = 0;
      preview.hidden = true;
      result.className = "res bad";
      result.textContent = payload.error ? tx(payload.error.message) : t("匹配内容有误。");
      save.disabled = true;
      return;
    }
    preview.hidden = false;
    const matched: string[] = [];
    for (const line of payload.lines) {
      const row = el("div");
      let cursor = 0;
      for (const [start, end] of line.spans) {
        row.append(document.createTextNode(line.text.slice(cursor, start)));
        row.append(el("mark", "", line.text.slice(start, end)));
        matched.push(line.text.slice(start, end));
        cursor = end;
      }
      row.append(document.createTextNode(line.text.slice(cursor) || (line.text ? "" : " ")));
      preview.append(row);
    }
    lastCount = payload.count;
    save.disabled = lastCount < 1;
    result.className = lastCount ? "res" : "res ink";
    result.textContent = lastCount ? "✓ " + t("匹配 {0} 处：{1}", fmtNum(lastCount), [...new Set(matched)].slice(0, 6).join(t("、"))) : t("未匹配。");
  }

  async function trySave(): Promise<void> {
    if (lastCount < 1) return;
    save.disabled = true;
    try {
      const client = await rulesClient();
      const range = await client.request<{ too_wide: boolean; too_short?: boolean; matched: number; total: number; examples: string[] }>(
        "/api/user-rules/range-check",
        { method: "POST", body: JSON.stringify({ rule: draft }) },
      );
      if (range.too_wide) {
        save.disabled = false;
        warnWide(range, () => void commit());
        return;
      }
    } catch (error) {
      save.disabled = false;
      result.className = "res bad";
      result.textContent = errorText(error);
      return;
    }
    await commit();
  }

  async function commit(): Promise<void> {
    const ok = await mutate(() => {
      draft.name = draft.name.trim();
      // 上一次没存上时 data.packs 整份换回了备份，打开编辑框时拿到的 pack 已经不在里面：按 id 现找。
      const target = data!.packs.find((item) => item.id === pack?.id) ?? defaultPack();
      const index = existing ? target.rules.findIndex((rule) => rule.id === existing.id) : -1;
      if (index >= 0) target.rules[index] = draft;
      else target.rules.push(draft);
    });
    if (ok) close();
    else save.disabled = false;
  }

  paintKinds();
  paintExtra();
  paintSurfaces();
  preview.hidden = true;
  document.body.append(overlay);
  window.setTimeout(() => valueInput.focus(), 0);
  if (draft.match.value) {
    if (!sample) sample = buildSampleForMatch(draft.match.mode, draft.match.value);
    sampleInput.value = sample;
    scheduleTest();
  }
}

function warnWide(range: { too_short?: boolean; matched: number; total: number; examples: string[] }, proceed: () => void): void {
  const percent = Math.round((range.matched / Math.max(range.total, 1)) * 100);
  const list = el("div", "mr-examples", range.examples.join(t("、")));
  openModal({
    tone: "warn",
    icon: "warn",
    title: t("规则匹配范围过大"),
    body: [
      !range.too_short
        ? t("该规则在内置的 {0} 条样本中匹配 {1} 条（{2}%）。", fmtNum(range.total), fmtNum(range.matched), percent)
        : t("该规则的匹配内容过短，几乎所有文字都会匹配。"),
      ...(range.examples.length && !range.too_short ? [list] : []),
      t("范围过大时，大量文字会按此规则处理，可能遗漏需要复核的内容。建议改用「完全相同」，或填写更具体的匹配内容。"),
    ],
    actions: [
      { label: t("返回修改"), dismiss: true },
      { label: t("仍然保存"), onClick: proceed },
    ],
  });
}

// ---------------------------------------------------------------------------
// 导入导出
// ---------------------------------------------------------------------------

async function exportPacks(packIds: string[]): Promise<void> {
  try {
    const client = await rulesClient();
    const payload = await client.request<{ document: JsonObject; file_name: string }>("/api/user-rules/export", {
      method: "POST",
      body: JSON.stringify({ pack_ids: packIds }),
    });
    const saved = await saveJsonFile(payload.file_name, payload.document);
    if (saved) showToast({ message: t("已导出到 {0}", saved) });
  } catch (error) {
    showToast({ message: t("导出失败：{0}", errorText(error)), error: true });
  }
}

function pickImportFile(): void {
  const input = el("input");
  input.type = "file";
  input.accept = ".xltrules,.json,application/json";
  // 放进文档里再点：有的 WebView 不给游离的文件框发 change。
  input.hidden = true;
  document.body.append(input);
  input.addEventListener("change", async () => {
    const file = input.files?.[0];
    input.remove();
    if (!file) return;
    let payload: JsonObject;
    try {
      payload = JSON.parse(await file.text()) as JsonObject;
    } catch {
      showToast({ message: t("「{0}」无法读取，文件可能已损坏，没有导入。", file.name), error: true });
      return;
    }
    await previewRulesImport(file.name, payload);
  });
  input.click();
}

interface ImportPreview {
  ok: boolean;
  error?: RuleErrorDetail;
  packs: { name: string; rules: UserRule[] }[];
}

/** 导入预览（按钮导入和拖入导入共用）：确认后作为新的规则包导入，默认不启用。 */
export async function previewRulesImport(fileName: string, document_: JsonObject): Promise<void> {
  const client = await rulesClient();
  const preview = await client.request<ImportPreview>("/api/user-rules/import/preview", {
    method: "POST",
    body: JSON.stringify({ document: document_ }),
  });
  if (!preview.ok) {
    showToast({ message: t("「{0}」不是有效的规则包：{1}", fileName, tx(preview.error?.message ?? "")), error: true });
    return;
  }
  const total = preview.packs.reduce((sum, pack) => sum + pack.rules.length, 0);
  const table = el("div", "mr-pack mr-import");
  const head = el("div", "mr-row head");
  for (const label of [t("类型"), t("规则"), t("适用范围")]) head.append(el("span", "", label));
  table.append(head);
  for (const pack of preview.packs) {
    if (preview.packs.length > 1) table.append(el("div", "mr-row group", pack.name));
    for (const rule of pack.rules) {
      const row = el("div", "mr-row");
      const body = el("div", "body");
      body.append(el("div", "nm", rule.name || rule.match.value), ruleSummary(rule));
      row.append(kindChip(rule.kind), body, el("div", "when", whenSummary(rule)));
      table.append(row);
    }
  }
  openModal({
    tone: "tint",
    icon: "rules",
    wide: true,
    sourceLabel: t("文件 · {0}", fileName),
    title: t("导入规则包"),
    body: [
      t("将导入以下 {0} 条规则。导入后默认不启用，请检查后再启用。", fmtNum(total)),
      table,
      t("已有同名规则包时，作为新的规则包导入，不覆盖原有规则。"),
    ],
    actions: [
      { label: t("取消") },
      {
        label: t("导入"),
        variant: "primary",
        onClick: async () => {
          try {
            const view = await client.request<RulesView>("/api/user-rules/import", {
              method: "POST",
              body: JSON.stringify({ document: document_ }),
            });
            publishRules(view);
            data = view;
            if (mounted) render();
            else navigate("rules");
            showToast({ message: t("已导入 {0} 条规则，默认不启用。", fmtNum(total)) });
          } catch (error) {
            showToast({ message: t("导入失败：{0}", errorText(error)), error: true });
          }
        },
      },
    ],
  });
}
