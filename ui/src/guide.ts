// 各页「使用说明」（maple 2026-12-05 定的方案；前身是 2026-10-27 的 PDF / CAD 首次使用指引）。
//
// 一个通用弹窗，每页最多三屏，可以翻页：
//   1. 怎么用：三步图解 + 一两句「结果在哪、怎么改」；
//   2. 默认会翻 / 不会翻：按当前设置现场生成，每项写明在右栏哪里改；
//   3. 方式区别（只在有选择的页面）：PDF 两种方式、CAD 三项常用设置，原来指引的内容挪到这里。
// 「我的规则」讲怎么新建一条规则和五种类型，「记忆库」「扩展」讲怎么用。各页的内容在 guide-pages.ts。
//
// 什么时候弹（maple 2026-12-05）：不分新老用户，每一页第一次进入时自动弹一次，弹过就记下来，
// 以后不再自动弹（翻译页由 workspace.ts 在任务状态确定后调用 maybeAutoShowGuide；其余页面在这里
// 跟着换页自动处理）。「快速开始」还开着时等它关掉；该页有任务在跑时这次不弹，等下次进入。
// 记录按页存在后端设置 onboarding.guides_seen（页面 id → 版本号），弹过（不论怎样关掉）就写入。
// 内容大改时把 guide-pages.ts 里那一页的版本号加一，所有人会再弹一次。
// 旧的 pdf_guide_seen / cad_guide_seen 当作看过第 1 版；PDF、CAD 现在是第 2 版，所以会再弹一次。
//
// 再次打开：顶栏「使用说明」（这里跟着换页挂上）、帮助页的列表、PDF「翻译方式」问号说明末尾的链接。

import { navigate, currentView, onNavigate, type ViewId } from "./router";
import { icon } from "./icons";
import { t } from "./i18n";
import { setGuideEntry } from "./shell";
import { updatePreferences } from "./quickstart";
import { el, type Go } from "./guide-methods";
import { guideContent, guideVersion, hasGuide, type GuideId, type GuideScreen } from "./guide-pages";
import "./guide.css";
import { flipPanes, leaveAndRemove } from "./motion";

export type { GuideId } from "./guide-pages";

// ---------------------------------------------------------------------------
// 看过记录（按需打开使用说明后写入，不再首次进页自动强弹）
// ---------------------------------------------------------------------------

let activeClose: (() => void) | null = null;

function markSeen(id: GuideId): void {
  const version = guideVersion(id);
  void updatePreferences({ guides_seen: { [id]: version } }).catch(() => undefined);
}

// ---------------------------------------------------------------------------
// 顶栏入口（用户主动点击「使用说明」或帮助页入口时按需打开）
// ---------------------------------------------------------------------------

/** 换页时挂上（或拿掉）顶栏「使用说明」。不再在首次进入页面时自动弹出三屏教程。 */
function onPageChange(id: string): void {
  if (!hasGuide(id)) {
    setGuideEntry(null);
    return;
  }
  setGuideEntry({ label: t("使用说明"), onClick: () => openGuide(id) });
}

let listening = false;

/** app.ts 启动时调用一次：之后每次换页都由这里管顶栏入口。 */
export function initGuides(): void {
  if (listening) return;
  listening = true;
  onNavigate((id) => onPageChange(id));
  const now = currentView();
  if (now) onPageChange(now.id);
}

/**
 * 兼容翻译页挂载调用：已停用首次进页自动强弹教程，保留顶栏「使用说明」与帮助页按需打开。
 */
export async function maybeAutoShowGuide(_id: GuideId, _busy: () => boolean): Promise<void> {
  // 故意留空：禁止首次进入 7 个页面时自动弹出教程打断操作。
}

// ---------------------------------------------------------------------------
// 弹窗外壳
// ---------------------------------------------------------------------------

/**
 * 打开某页的使用说明，可指定先看哪一屏（如 PDF「翻译方式」问号里的链接直接到方式区别）。
 * 任何一种关闭方式（「知道了」、×、Esc、点弹窗外面、点里面的入口）都算看过。
 */
export function openGuide(id: GuideId, screenKey?: string): void {
  activeClose?.();
  const overlay = el("div", "overlay g-ov");
  const modal = el("div", "modal guide");
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.dataset.guide = id;

  const close = (): void => {
    if (activeClose !== close) return;
    activeClose = null;
    document.removeEventListener("keydown", onKey, true);
    leaveAndRemove(overlay, "modal", { inner: modal });
    markSeen(id);
  };
  /** 里面的入口：先关说明，再去对应页面。 */
  const go: Go = (action) => () => {
    close();
    action();
  };

  const content = guideContent(id, go);
  const screens = content.screens;
  let index = Math.max(0, screens.findIndex((screen) => screen.key === screenKey));

  const x = el("button", "g-x");
  x.type = "button";
  x.setAttribute("aria-label", t("关闭"));
  x.append(icon("close", { size: "sm" }));
  x.addEventListener("click", close);

  const label = el("span", "mlabel", content.label);
  const title = el("h3");
  title.id = "g-title";
  modal.setAttribute("aria-labelledby", title.id);
  const lead = el("p", "g-lead");

  // 上方的分屏标签：① 怎么用 ② 默认设置 ③ 方式区别，可直接点。只有一屏时不显示。
  const tabs = el("div", "g-tabs");
  tabs.setAttribute("role", "tablist");
  const tabButtons = screens.map((screen, i) => {
    const button = el("button", "g-tab");
    button.type = "button";
    button.setAttribute("role", "tab");
    button.append(el("span", "g-tab-n", String(i + 1)), el("span", undefined, screen.tab));
    button.addEventListener("click", () => show(i));
    tabs.append(button);
    return button;
  });

  // 各屏叠在同一格里：弹窗高度取最高的一屏，翻页时不跳。
  const body = el("div", "g-body");
  const stack = el("div", "g-stack");
  const panes = screens.map((screen) => {
    const pane = el("div", "g-pane");
    pane.setAttribute("role", "tabpanel");
    screen.build(pane);
    stack.append(pane);
    return pane;
  });
  body.append(stack);

  const foot = el("div", "g-foot");
  const reopen = el("small", undefined, t("之后可点击页面右上角的「使用说明」再次查看。"));
  const buttons = el("div", "g-btns");
  const prev = el("button", "btn", t("上一步"));
  prev.type = "button";
  prev.addEventListener("click", () => show(index - 1));
  const next = el("button", "btn pri");
  next.type = "button";
  next.addEventListener("click", () => (index < screens.length - 1 ? show(index + 1) : close()));
  buttons.append(prev, next);
  foot.append(reopen, buttons);

  let painted = false;
  function show(i: number): void {
    const from = index;
    index = Math.min(screens.length - 1, Math.max(0, i));
    // 翻页有过渡（第一次打开那一屏跟着弹窗一起进场，不另外播）。
    if (painted && from !== index) flipPanes(panes[from], panes[index], index > from ? 1 : -1);
    painted = true;
    const screen: GuideScreen = screens[index];
    title.textContent = screen.title;
    lead.textContent = screen.lead ?? "";
    lead.hidden = !screen.lead;
    panes.forEach((pane, k) => {
      pane.classList.toggle("on", k === index);
      pane.setAttribute("aria-hidden", String(k !== index));
      pane.inert = k !== index;
    });
    tabButtons.forEach((button, k) => {
      button.classList.toggle("on", k === index);
      button.classList.toggle("done", k < index);
      button.setAttribute("aria-selected", String(k === index));
    });
    prev.hidden = index === 0;
    const last = index === screens.length - 1;
    next.textContent = last ? t("知道了") : t("下一步");
    body.scrollTop = 0;
  }

  const onKey = (event: KeyboardEvent): void => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    const typing = event.target instanceof HTMLElement && /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName);
    if (typing) return;
    if (event.key === "ArrowRight" && index < screens.length - 1) show(index + 1);
    if (event.key === "ArrowLeft" && index > 0) show(index - 1);
  };

  // 标题和分屏标签放一行（窄窗口放不下时标签换到下一行），省出高度给正文。
  const head = el("div", "g-head");
  head.append(title);
  if (screens.length > 1) head.append(tabs);
  modal.append(x, label, head, lead, body, foot);
  overlay.append(modal);
  overlay.addEventListener("click", (event) => {
    if (event.target === overlay) close();
  });
  document.addEventListener("keydown", onKey, true);
  document.body.append(overlay);
  show(index);
  fitToScreen(modal, body);
  activeClose = close;
  next.focus({ preventScroll: true });
}

/** 一屏放不下时逐级收紧，尽量不用在弹窗里往下滚（英文、法文比中文长得多，maple 2026-11-28）：
 *  先把插图和间距压小，再把「适合 / 效果」这类小标题并到正文第一行，让正文占满卡片宽度。
 *  不缩字号（docs/UI_TEXT_FIT.md）。本机状态是后填的、字体和窗口也会变，所以正文或里面任何一块
 *  尺寸一变就从头再量一次；量的结果每次都一样，量完不再变，不会来回跳。 */
const FIT_LEVELS = ["g-fit1", "g-fit2"];

function fitToScreen(modal: HTMLElement, body: HTMLElement): void {
  const apply = (): void => {
    // 量的时候关掉过渡：「减少动态效果」下全局给所有属性 1ms 过渡，刚换完样式量到的还是旧尺寸，
    // 会在「收紧」和「放开」之间每帧来回跳。
    modal.classList.add("g-measuring");
    modal.classList.remove(...FIT_LEVELS);
    for (const level of FIT_LEVELS) {
      if (body.scrollHeight <= body.clientHeight + 1) break;
      modal.classList.add(level);
    }
    modal.classList.remove("g-measuring");
  };
  if (typeof ResizeObserver === "undefined") {
    apply();
    return;
  }
  const observer = new ResizeObserver(() => {
    if (!modal.isConnected) {
      observer.disconnect();
      return;
    }
    apply();
  });
  observer.observe(body);
  for (const pane of Array.from(body.querySelectorAll(".g-pane"))) observer.observe(pane);
  apply();
}

/** 帮助页列出的各页说明：有说明、且现在在侧栏里能打开的页面。 */
export function guideList(): { id: GuideId; label: string }[] {
  return guideListIds().map((id) => ({ id, label: guideContent(id, (a) => a).label }));
}

function guideListIds(): GuideId[] {
  return ["excel", "word", "pdf", "cad", "rules", "library", "extensions"];
}

/** 帮助页按钮：先去那一页，再打开说明（说明里讲的「右栏」就在眼前）。 */
export function openGuideOnPage(id: GuideId): void {
  if (currentView()?.id !== id) navigate(id as ViewId);
  openGuide(id);
}
