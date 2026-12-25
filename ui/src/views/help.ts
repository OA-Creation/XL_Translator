// 帮助视图：版式和设置页一样（settings.css 的 .set-row）——左边一列帮助分类（带滑动的选中底），
// 右边只显示选中分类的内容，分类里的几小节从上往下排，节与节之间一条发丝线。
// 卡片和问题上的入口按钮用 router.navigate 深链到对应视图 / 设置子页，不复刻旧版的
// 模态 / onboarding 流程。旧版六张说明卡的正文都还在：前三张是三步，后三张进常见问题。
// 深链 navigate("help", { section: "flow" | "prompt" }) 直接打开「工作原理」并展开对应项；
// navigate("help", { category }) 打开指定分类。

import type { ViewParams } from "../router";
import { navigate } from "../router";
import { setTopbar } from "../shell";
import { ApiClient } from "../api-client";
import { clearElement, createButton, createFold } from "../components";
import { icon, type IconName } from "../icons";
import { showQuickStart, translateTypeButtons } from "../quickstart";
import { guideList, openGuideOnPage } from "../guide";
import { t, localized } from "../i18n";
import { motionAllowed, riseIn } from "../motion";
import { isMac } from "../platform";
import { renderFlowPage } from "./settings-flow";
import { docPromptAnatomy, openPromptAnatomy, pdfPromptAnatomy, type PromptAnatomy } from "./prompt-anatomy";
import "./settings.css";
import "./help.css";


export type HelpCategory = "start" | "files" | "memory" | "tasks" | "faq" | "how" | "privacy";

interface CategorySpec {
  id: HelpCategory;
  iconName: IconName;
  label: string;
}

// 左栏分类（照设置页 NAV_ITEMS）。名称写全，196px 放不下就折两行（settings.css .si-lb）。
const CATEGORIES: CategorySpec[] = localized(() => ([
  { id: "start", iconName: "play", label: t("开始使用") },
  { id: "files", iconName: "doc-file", label: t("文件与格式") },
  { id: "memory", iconName: "book", label: t("记忆库") },
  { id: "tasks", iconName: "tasks", label: t("任务与运行") },
  { id: "faq", iconName: "help", label: t("常见问题") },
  { id: "how", iconName: "blocks", label: t("工作原理") },
  { id: "privacy", iconName: "lock", label: t("更新与隐私") },
]));

const CATEGORY_IDS: readonly HelpCategory[] = ["start", "files", "memory", "tasks", "faq", "how", "privacy"];

function isCategory(value: unknown): value is HelpCategory {
  return typeof value === "string" && (CATEGORY_IDS as readonly string[]).includes(value);
}

interface StepSpec {
  iconName: IconName;
  title: string;
  body: string;
  foot: (host: HTMLElement) => void;
}

interface FaqSpec {
  /** 归到哪个分类；常见问题分类里列出全部问题。 */
  category: HelpCategory;
  title: string;
  body: string;
  foot?: (host: HTMLElement) => void;
}

const STEPS: StepSpec[] = localized(() => ([
  {
    iconName: "gear",
    title: t("配置翻译模型"),
    body: t("填写服务商、模型和 API 密钥后，点击「测试连接」确认配置可用。文本翻译、图像翻译、统一与复核可分别使用不同的模型；逐页审核用「统一与复核」里的轻度复核模型。"),
    foot: (host) => {
      host.append(createButton({ label: t("打开模型配置"), size: "mini", onClick: () => navigate("settings", { page: "models" }) }));
    },
  },
  {
    iconName: "doc-file",
    title: t("把文件交给 Translator"),
    // 类型清单：scripts/check_docs.py 查这句列全了左边栏默认显示的翻译类型。
    body: t("拖入 Excel、Word、PPT、PDF、图片或 CAD 图纸（DWG / DXF），自动进入对应工作区并读取内容；也可以在路径栏选择文件或文件夹。源语言默认自动识别，PDF 和图片仅需选择目标语言。"),
    foot: (host) => {
      host.append(
        createButton({ label: t("前往翻译"), size: "mini", variant: "primary", onClick: () => navigate("home") }),
        translateTypeButtons((id) => navigate(id), "ghost"),
      );
    },
  },
  {
    iconName: "book",
    title: t("记忆库"),
    body: t("Excel、Word、PPT 和 CAD 图纸翻好的整句会存进记忆库，之后翻译这些文件时优先复用。固定词条始终按您设定的译法翻译；语言混杂或识别不准确的内容照常翻译，但不会保存到记忆库。"),
    foot: (host) => {
      host.append(createButton({ label: t("打开记忆库"), size: "mini", onClick: () => navigate("library") }));
    },
  },
]));

function faqs(): FaqSpec[] {
  const list: FaqSpec[] = [
    {
      category: "tasks",
      title: t("任务、停止与并行"),
      // 429 是 HTTP 状态码，界面上不给用户看内部代号，说清后果就够了。
      body: t("不同类型的任务可同时进行。两个任务使用同一条模型连接时，将先提示可能出现变慢、排队或超时，且两项任务均会计费；确认后才会开始第二个任务。"),
      foot: (host) => {
        host.append(createButton({ label: t("打开任务"), size: "mini", onClick: () => navigate("tasks") }));
      },
    },
    // 各页使用说明的另一个入口（第一次进那一页时会自动弹一次，见 guide.ts）。
    {
      category: "start",
      title: t("各页面的使用说明"),
      body: t("每一页都有图文说明：怎么用、默认会翻译什么，以及不同方式的区别。在各页右上角点击「使用说明」也能打开。"),
      foot: (host) => {
        for (const item of guideList()) {
          host.append(createButton({ label: item.label, size: "mini", onClick: () => openGuideOnPage(item.id) }));
        }
      },
    },
    {
      category: "files",
      title: t("输出与兼容格式"),
      body: t("标准 .xlsx、.docx、PDF、图片和 DXF 图纸无需安装 Office。旧版 .xls / .doc 可通过本机 Office 高质量转换；如未安装或未授权，将先询问是否改用兼容转换。DWG 图纸需先在「扩展 → 组件」中连接图纸转换工具。"),
    },
  ];
  // 用本机 Office 转旧版文件时，macOS 会弹窗问是否允许 Translator 控制 Excel / Word；
  // 当时点了「不允许」，之后转换就一直失败。这里写的是事后怎么改回来。
  // 标题直接写用户碰到的现象，不写「自动化权限」这种系统术语；Windows 没有这项设置，不显示。
  if (isMac()) {
    list.push({
      category: "files",
      title: t("转换旧版文件时提示没有权限？"),
      body: t("用本机 Office 转换旧版 .xls / .doc 时，macOS 会询问是否允许 Translator 控制 Excel 或 Word。如果当时选了「不允许」，转换会失败。可在「系统设置 → 隐私与安全性 → 自动化」（macOS 12 为「系统偏好设置 → 安全性与隐私 → 隐私 → 自动化」）中为 Translator 勾选 Microsoft Excel 或 Word，然后重试。"),
    });
  }
  list.push({
    category: "privacy",
    title: t("更新、支持与隐私"),
    // 应用内更新会下载、验签、就地替换；Windows 上没有 DMG。帮助页说错更新怎么工作，
    // 用户就会在真的替换应用时以为出了别的事。
    body: t("可在设置中检查更新：下载后先验证签名再安装，重启时间由您决定（Windows 将打开安装程序，安装完成后自动重新打开应用）。诊断信息仅在您主动导出时生成，不包含 API 密钥、原文、译文、提示词或文件路径。反馈仅在您点击「发送」后上传，附带哪些日志和文件由您逐项选择。"),
    foot: (host) => {
      host.append(
        createButton({ label: t("维护与诊断"), size: "mini", onClick: () => navigate("settings", { page: "data" }) }),
        createButton({ label: t("检查更新"), size: "mini", onClick: () => navigate("settings", { page: "about" }) }),
        // 以前跳到公开的 GitHub Issues：用户得有账号，贴出来的日志谁都看得到。
        createButton({ label: t("反馈问题"), icon: "message", size: "mini", onClick: () => navigate("feedback") }),
      );
    },
  });
  return list;
}

/** 一小节：标题 + 正文 + 底部按钮，样式同设置页的 .sec（节间一条发丝线）。 */
function section(title: string | null, ...children: Node[]): HTMLElement {
  const sec = document.createElement("section");
  sec.className = "sec";
  if (title) {
    const head = document.createElement("div");
    head.className = "sh";
    const heading = document.createElement("h3");
    heading.textContent = title;
    head.append(heading);
    sec.append(head);
  }
  const content = document.createElement("div");
  content.className = "sec-b";
  content.append(...children);
  sec.append(content);
  return sec;
}

function paragraph(text: string): HTMLParagraphElement {
  const body = document.createElement("p");
  body.className = "help-text";
  body.textContent = text;
  return body;
}

function footer(fill: (host: HTMLElement) => void): HTMLElement {
  const foot = document.createElement("div");
  foot.className = "foot";
  fill(foot);
  return foot;
}

/** 常见问题里的一条，单独成节（各分类里用）。 */
function faqSection(spec: FaqSpec): HTMLElement {
  const parts: Node[] = [paragraph(spec.body)];
  if (spec.foot) parts.push(footer(spec.foot));
  return section(spec.title, ...parts);
}

function buildHero(): HTMLElement {
  const hero = document.createElement("div");
  hero.className = "hhero";
  const copy = document.createElement("div");
  copy.className = "hhero-copy";
  const heading = document.createElement("h2");
  heading.textContent = t("欢迎使用 Translator");
  const description = document.createElement("p");
  // 类型清单：scripts/check_docs.py 查这句列全了左边栏默认显示的翻译类型。
  description.textContent = t("把 Excel、Word、PPT、PDF、图片和 CAD 图纸交给它，保留版式，中外文双向互译。帮助内容随应用提供，无需联网。");
  copy.append(heading, description);
  const actions = document.createElement("div");
  actions.className = "acts";
  actions.append(
    createButton({ label: t("快速开始"), icon: "play", onClick: () => void showQuickStart() }),
    createButton({ label: t("反馈"), icon: "message", variant: "ghost", onClick: () => navigate("feedback") }),
  );
  hero.append(copy, actions);
  return hero;
}

function buildSteps(): HTMLElement {
  const steps = document.createElement("div");
  steps.className = "steps";
  for (const [index, spec] of STEPS.entries()) {
    const card = document.createElement("div");
    card.className = "xcard";
    const top = document.createElement("div");
    top.className = "top";
    const badge = document.createElement("span");
    badge.className = "xi";
    badge.append(icon(spec.iconName, { size: "sm" }));
    const name = document.createElement("b");
    name.textContent = `${index + 1}. ${spec.title}`;
    top.append(badge, name);
    const body = document.createElement("p");
    body.textContent = spec.body;
    card.append(top, body, footer(spec.foot));
    steps.append(card);
  }
  return section(t("三步开始"), steps);
}

/** 记忆库分类：第三步的说明和入口。 */
function buildMemory(): HTMLElement {
  const spec = STEPS[2];
  return section(spec.title, paragraph(spec.body), footer(spec.foot));
}

/** 常见问题分类：全部问题的折叠列表（问题本身也归在各自的分类里，这里方便一次扫完）。 */
function buildFaqList(): HTMLElement {
  const list = document.createElement("div");
  list.className = "help-faq";
  for (const spec of faqs()) {
    const content = document.createElement("div");
    content.className = "help-faq-b";
    content.append(paragraph(spec.body));
    if (spec.foot) content.append(footer(spec.foot));
    list.append(createFold({ title: spec.title, content, open: false }).root);
  }
  return section(null, list);
}

const helpClient = new ApiClient();

type HelpPromptSurface = "excel" | "word" | "pdf" | "cad";

async function openHelpPromptAnatomy(surface: HelpPromptSurface, label: string): Promise<void> {
  let settingsObj: Record<string, unknown> = {};
  let corePromptText = "";
  try {
    await helpClient.connect();
    const [loadedSettings, builtin] = await Promise.all([
      helpClient.request<Record<string, unknown>>("/api/settings"),
      helpClient.request<{ core_prompt?: string }>("/api/domains/builtin-prompts"),
    ]);
    settingsObj = loadedSettings && typeof loadedSettings === "object" ? loadedSettings : {};
    corePromptText = typeof builtin?.core_prompt === "string" ? builtin.core_prompt : "";
  } catch {
    // 引擎未就绪时仍展示结构剖析示意图，不阻断查阅。
  }
  let anatomy: PromptAnatomy;
  if (surface === "pdf") {
    const pdf = (settingsObj.pdf && typeof settingsObj.pdf === "object" ? settingsObj.pdf : {}) as Record<string, unknown>;
    anatomy = pdfPromptAnatomy({
      smartContext: pdf.smart_context !== false,
      reviewEnabled: pdf.review_enabled === true,
      route: pdf.translation_route === "image" ? "image" : "auto",
    });
  } else {
    const tm = (settingsObj.tm && typeof settingsObj.tm === "object" ? settingsObj.tm : {}) as Record<string, unknown>;
    const presetRaw = settingsObj[`${surface}_domain_preset`];
    const preset = typeof presetRaw === "string" ? presetRaw : "";
    const promptsMap = (settingsObj[`${surface}_domain_custom_prompts`] && typeof settingsObj[`${surface}_domain_custom_prompts`] === "object"
      ? settingsObj[`${surface}_domain_custom_prompts`]
      : {}) as Record<string, Record<string, string>>;
    const entry = preset && preset !== "无" ? promptsMap[preset] : undefined; // i18n-ignore 后端「无」占位值
    const extraText = entry
      ? (entry._base || Object.values(entry).find((value) => typeof value === "string" && value.trim()) || "")
      : "";
    anatomy = docPromptAnatomy({
      surface,
      corePrompt: corePromptText,
      extraName: preset,
      extraText,
      smartContext: settingsObj[`${surface}_smart_context`] !== false,
      termRetries: typeof tm.term_retry_attempts === "number" ? tm.term_retry_attempts : 2,
    });
  }
  openPromptAnatomy(label, anatomy);
}

function buildReference(section: unknown): { root: HTMLElement; focus: HTMLElement | null } {
  const list = document.createElement("div");
  list.className = "help-faq help-ref";

  const flowOpen = section === "flow";
  const flowHost = document.createElement("div");
  flowHost.className = "help-flow-wrap";
  let flowLoaded = false;
  const ensureFlowLoaded = () => {
    if (flowLoaded) return;
    flowLoaded = true;
    renderFlowPage(flowHost);
  };
  const flowFold = createFold({
    title: t("翻译流程（各格式处理步骤）"),
    meta: t("只读参考"),
    content: flowHost,
    open: flowOpen,
    onToggle: (open) => {
      if (open) ensureFlowLoaded();
    },
  });
  flowFold.root.dataset.helpSection = "flow";
  if (flowOpen) ensureFlowLoaded();

  const promptOpen = section === "prompt";
  const promptBody = document.createElement("div");
  promptBody.className = "help-faq-b";
  const promptDesc = paragraph(t("查看每次发给模型的提示词组成（内置规则、补充要求、返回格式、文档说明、本批词条与待翻译内容），按当前设置实时展示。"));
  const promptActs = document.createElement("div");
  promptActs.className = "foot help-prompt-acts";
  const surfaces: { id: HelpPromptSurface; label: string }[] = [
    { id: "excel", label: "Excel" },
    { id: "word", label: "Word" },
    { id: "pdf", label: "PDF" },
    { id: "cad", label: "CAD" },
  ];
  for (const item of surfaces) {
    promptActs.append(createButton({
      label: t("查看 {0} 提示词组成", item.label),
      size: "mini",
      onClick: () => void openHelpPromptAnatomy(item.id, item.label),
    }));
  }
  promptBody.append(promptDesc, promptActs);
  const promptFold = createFold({
    title: t("提示词组成剖析"),
    meta: t("发送顺序与内容说明"),
    content: promptBody,
    open: promptOpen,
  });
  promptFold.root.dataset.helpSection = "prompt";

  list.append(flowFold.root, promptFold.root);
  const focus = flowOpen ? flowFold.root : promptOpen ? promptFold.root : null;
  return { root: list, focus };
}

/** 上次停在哪个分类：切走再回来、切换界面语言重画时都回到这里。 */
let currentCategory: HelpCategory = "start";
let bodyHost: HTMLElement | null = null;
let navEls: Map<HelpCategory, HTMLButtonElement> | null = null;
let navIndicator: HTMLElement | null = null;
let navResizeHandler: (() => void) | null = null;

function renderCategory(params: ViewParams = {}): void {
  const body = bodyHost;
  if (!body) return;
  clearElement(body);
  body.scrollTop = 0;
  const parts: HTMLElement[] = [];
  let focus: HTMLElement | null = null;
  const faqList = faqs();
  switch (currentCategory) {
    case "start": {
      parts.push(buildHero(), buildSteps());
      for (const spec of faqList) if (spec.category === "start") parts.push(faqSection(spec));
      break;
    }
    case "memory":
      parts.push(buildMemory());
      break;
    case "faq":
      parts.push(buildFaqList());
      break;
    case "how": {
      const reference = buildReference(params.section);
      parts.push(section(null, reference.root));
      focus = reference.focus;
      break;
    }
    default:
      for (const spec of faqList) if (spec.category === currentCategory) parts.push(faqSection(spec));
  }
  body.append(...parts);
  riseIn(parts, "page");
  if (focus) {
    const target = focus;
    requestAnimationFrame(() => {
      if (target.isConnected) {
        target.scrollIntoView({ behavior: motionAllowed() ? "smooth" : "auto", block: "start" });
      }
    });
  }
}

function highlightNav(): void {
  if (!navEls) return;
  for (const [id, el] of navEls) {
    el.classList.toggle("on", id === currentCategory);
    el.setAttribute("aria-selected", String(id === currentCategory));
  }
  moveNavIndicator();
}

function moveNavIndicator(): void {
  const on = navEls?.get(currentCategory);
  if (!navIndicator || !on) return;
  navIndicator.style.transform = `translateY(${on.offsetTop}px)`;
  navIndicator.style.height = `${on.offsetHeight}px`;
  navIndicator.style.opacity = "1";
}

export function mount(container: HTMLElement, params: ViewParams): void {
  setTopbar({
    // 这里不放状态胶囊：别的页面的胶囊显示的是真实状态（任务数、扫描进度），
    // 帮助页原来挂一个固定的「本地离线」，看着像应用断网了。
    title: t("帮助"),
    subtitle: t("使用说明、常见问题与工作原理"),
  });

  if (params.section === "flow" || params.section === "prompt") {
    currentCategory = "how";
  } else if (isCategory(params.category)) {
    currentCategory = params.category;
  }

  container.classList.add("help");
  container.style.display = "flex";
  container.style.flexDirection = "column";
  container.style.minHeight = "0";

  const nav = document.createElement("div");
  nav.className = "set-nav";
  nav.setAttribute("role", "tablist");
  nav.setAttribute("aria-orientation", "vertical");
  nav.setAttribute("aria-label", t("帮助分类"));
  const indicator = document.createElement("span");
  indicator.className = "set-ind";
  indicator.setAttribute("aria-hidden", "true");
  nav.append(indicator);
  navIndicator = indicator;
  const navMap = new Map<HelpCategory, HTMLButtonElement>();
  for (const item of CATEGORIES) {
    const el = document.createElement("button");
    el.type = "button";
    el.className = "si";
    el.setAttribute("role", "tab");
    el.dataset.helpCategory = item.id;
    const label = document.createElement("span");
    label.className = "si-lb";
    label.textContent = item.label;
    el.append(icon(item.iconName), label);
    el.addEventListener("click", () => {
      if (currentCategory === item.id) return;
      currentCategory = item.id;
      highlightNav();
      renderCategory();
    });
    navMap.set(item.id, el);
    nav.append(el);
  }
  navEls = navMap;

  const body = document.createElement("div");
  body.className = "set-body help-body";
  body.setAttribute("role", "tabpanel");
  bodyHost = body;

  // 左 224px 分类 + 右侧按节排列的正文，和设置页同一套 .set-row。
  const row = document.createElement("div");
  row.className = "set-row";
  row.append(nav, body);
  container.append(row);

  highlightNav();
  renderCategory(params);
  // 挂上以后才量得到各项位置；第一次放到位不带过渡，下一帧才加 .ready（同设置页）。
  requestAnimationFrame(() => {
    if (navIndicator !== indicator) return;
    moveNavIndicator();
    if (motionAllowed()) requestAnimationFrame(() => indicator.classList.add("ready"));
  });
  navResizeHandler = () => moveNavIndicator();
  window.addEventListener("resize", navResizeHandler);
}

/** 原地重画（切换界面语言）时停在当前分类。 */
export function remountParams(): ViewParams {
  return { category: currentCategory };
}

export function unmount(): void {
  bodyHost = null;
  navEls = null;
  navIndicator = null;
  if (navResizeHandler) {
    window.removeEventListener("resize", navResizeHandler);
    navResizeHandler = null;
  }
}
