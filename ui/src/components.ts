// V9 共享组件工厂 —— 纯函数，返回 DOM 元素，不引框架。
// 类名与结构对应 docs/archive/mockups/2026-08-06_v9_full_redesign.html 的组件样式
// （ui/src/styles/app.css 是该样张 CSS 的应用外壳改造版）。各视图代理直接用这些
// 工厂拼装页面，不必记忆样张里的具体标签结构。

import { fmtNum, isChineseLocale, localeTag, t, tx } from "./i18n";
import { icon, type IconName } from "./icons";
import { EASE_SNAP, NOT_LEAVING, T_BASE, appearOnce, fadeIn, leaveAndRemove, motionAllowed } from "./motion";
import { morphChildren, setReusableClick, syncAttributes } from "./morph";
import { applyWordBreaks } from "./word-wrap";

/** 清空一个元素的子节点；不用 replaceChildren（Safari 15.1 不支持）。 */
export function clearElement(el: HTMLElement): void {
  while (el.firstChild) {
    el.removeChild(el.firstChild);
  }
}

/**
 * 按 key 把 parent 的子节点换成 next，同 key 的旧节点原地留着：属性和内容按 morph.ts 的规则原地
 * 更新（行里的状态灯、进度条只改宽度和文字，节点不换），节点不离开文档，鼠标停在上面的悬停态、
 * 正在播的动画都不会断。整块重建时悬停的那一行会先变回普通底色再淡回悬停色，事件一密就一闪一闪。
 * 留下的是旧节点和它当初绑的监听器：只用在监听器只认 key（如任务 id）的地方。
 */
export function patchKeyedChildren(parent: HTMLElement, next: HTMLElement[], keyOf: (node: HTMLElement) => string | undefined): void {
  const existing = new Map<string, HTMLElement>();
  for (const child of Array.from(parent.children)) {
    const key = child instanceof HTMLElement ? keyOf(child) : undefined;
    if (key !== undefined && !existing.has(key)) existing.set(key, child as HTMLElement);
    else child.remove();
  }
  next.forEach((fresh, index) => {
    const key = keyOf(fresh);
    const old = key === undefined ? undefined : existing.get(key);
    let node = fresh;
    if (old && old.tagName === fresh.tagName) {
      existing.delete(key!);
      node = old;
      if (old.outerHTML !== fresh.outerHTML) {
        syncAttributes(old, fresh);
        morphChildren(old, fresh);
      }
    }
    const at = parent.children[index];
    if (at !== node) parent.insertBefore(node, at ?? null);
  });
  existing.forEach((node) => node.remove());
}

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  options: { className?: string; text?: string; attrs?: Record<string, string> } = {},
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (options.className) {
    node.className = options.className;
  }
  if (options.text !== undefined) {
    node.textContent = options.text;
  }
  if (options.attrs) {
    for (const [key, value] of Object.entries(options.attrs)) {
      node.setAttribute(key, value);
    }
  }
  return node;
}

// ---------------------------------------------------------------------------
// card
// ---------------------------------------------------------------------------

/** .card 容器；children 是可选的初始子节点。 */
export function createCard(children: (HTMLElement | string)[] = [], className?: string): HTMLDivElement {
  const card = el("div", { className: className ? `card ${className}` : "card" });
  appendAll(card, children);
  return card;
}

function appendAll(node: HTMLElement, children: (HTMLElement | string)[]): void {
  for (const child of children) {
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
}

// ---------------------------------------------------------------------------
// chip / status / pill
// ---------------------------------------------------------------------------

export type ChipTone = "ok" | "warn" | "tint" | "mute" | "dgr";

export interface ChipOptions {
  label: string;
  tone?: ChipTone;
  icon?: IconName;
  className?: string;
}

/** .chip 小圆角徽标（结果态、格式标签等）。 */
export function createChip(options: ChipOptions): HTMLSpanElement {
  const classes = ["chip"];
  if (options.tone) classes.push(options.tone);
  if (options.className) classes.push(options.className);
  const chip = el("span", { className: classes.join(" ") });
  if (options.icon) {
    chip.append(icon(options.icon, { size: "sm" }));
  }
  chip.append(document.createTextNode(options.label));
  return chip;
}

export type StatusTone = "idle" | "run" | "ok" | "warn" | "pause" | "danger";

export interface StatusOptions {
  label: string;
  tone: StatusTone;
}

/** .status 顶栏状态徽章（带小圆点），例如「待选择来源」「翻译中」。 */
export function createStatus(options: StatusOptions): HTMLSpanElement {
  const status = el("span", { className: `status ${options.tone}` });
  status.append(el("span", { className: "led" }));
  status.append(document.createTextNode(options.label));
  return status;
}

export interface PillOptions {
  label: string;
  live?: boolean;
  dotColor?: string;
  onClick?: () => void;
}

/** .pill 顶栏右侧药丸（任务中心 / 当前模型）。 */
export function createPill(options: PillOptions): HTMLSpanElement {
  const classes = ["pill"];
  if (options.live) classes.push("live");
  const pill = el("span", { className: classes.join(" ") });
  const dot = el("span", { className: "dot" });
  if (options.dotColor) {
    dot.style.background = options.dotColor;
  }
  pill.append(dot, document.createTextNode(options.label));
  if (options.onClick) {
    pill.style.cursor = "pointer";
    pill.addEventListener("click", options.onClick);
  }
  return pill;
}

// ---------------------------------------------------------------------------
// button
// ---------------------------------------------------------------------------

export type ButtonVariant = "default" | "primary" | "danger" | "danger-solid" | "ghost";
export type ButtonSize = "default" | "big" | "mini";

export interface ButtonOptions {
  label?: string;
  icon?: IconName;
  variant?: ButtonVariant;
  size?: ButtonSize;
  disabled?: boolean;
  title?: string;
  onClick?: (event: MouseEvent) => void;
  /** 整块原地更新（morph.ts）时可以留旧按钮、换上新的 onClick：onClick 只认任务状态，
   *  不抓这次新建的任何节点（例如不拿按钮本身去定位菜单）。 */
  reusable?: boolean;
}

const BUTTON_VARIANT_CLASS: Record<ButtonVariant, string> = {
  default: "",
  primary: "pri",
  danger: "dgr",
  "danger-solid": "dgr-solid",
  ghost: "ghost",
};

const BUTTON_SIZE_CLASS: Record<ButtonSize, string> = {
  default: "",
  big: "big",
  mini: "mini",
};

/** 英文、法文按钮名首字母一律大写：有的词条（「选择」）同时用在句中小写的位置，按钮上要写成「Select」「Choisir」。 */
function buttonLabel(label: string): string {
  return label.charAt(0).toLocaleUpperCase(localeTag()) + label.slice(1);
}

/** 按钮里面的东西：图标（有的话）+ 文字。 */
function buttonFace(options: { icon?: IconName; label?: string }): Node[] {
  const nodes: Node[] = [];
  if (options.icon) nodes.push(icon(options.icon, { size: "sm" }));
  if (options.label) nodes.push(document.createTextNode(buttonLabel(options.label)));
  return nodes;
}

/** .btn 按钮（含 .pri / .dgr / .dgr-solid / .ghost / .big / .mini 变体）。 */
export function createButton(options: ButtonOptions): HTMLButtonElement {
  const classes = ["btn"];
  const variantClass = BUTTON_VARIANT_CLASS[options.variant ?? "default"];
  if (variantClass) classes.push(variantClass);
  const sizeClass = BUTTON_SIZE_CLASS[options.size ?? "default"];
  if (sizeClass) classes.push(sizeClass);
  const button = el("button", { className: classes.join(" ") });
  button.type = "button";
  button.append(...buttonFace(options));
  if (options.title) {
    button.title = options.title;
  }
  button.disabled = Boolean(options.disabled);
  if (options.onClick) {
    if (options.reusable) setReusableClick(button, options.onClick);
    else button.addEventListener("click", options.onClick);
  }
  return button;
}

/** 点了会弹出菜单的按钮（「更多」）：文字在前，小箭头在后。 */
export function createMenuButton(options: Omit<ButtonOptions, "icon">): HTMLButtonElement {
  const button = createButton(options);
  button.classList.add("menu-btn");
  button.append(icon("chev", { size: "sm" }));
  return button;
}

// ---------------------------------------------------------------------------
// busy button（要等结果的按钮：转圈 + 「测试中…」，锁住不能连点）
// ---------------------------------------------------------------------------

/** 正在等结果的按钮，按 busyKey 记在模块里：请求途中整块重画，新画出来的同一个按钮接着转。 */
const busyKeys = new Set<string>();
const busyButtons = new WeakSet<HTMLButtonElement>();

export interface BusyButtonOptions extends Omit<ButtonOptions, "onClick" | "reusable"> {
  /** 等结果时按钮上的字，如「测试中…」。 */
  busyLabel: string;
  /**
   * 「哪一个」按钮：请求途中页面整块重画时，按它认出新画出来的同一个按钮，让它也显示忙碌、也点不动。
   * 同一页里不同对象的同一种按钮要带上对象，如 `test:${role}:${connectionId}`。不给就只管这一个节点。
   */
  busyKey?: string;
  /** 返回 Promise：Promise 结束（成功或失败）按钮才恢复。 */
  onClick: (event: MouseEvent) => unknown;
}

/**
 * 会发请求的按钮。点下当帧就换成「转圈 + busyLabel」并锁住（再点、回车都不会再发一次），
 * onClick 返回的 Promise 结束后恢复原样。两套文字叠在同一格里，宽度从一开始就取较宽的那个，换字时不跳。
 * 结果怎么样由调用方用提示条和状态标签说，按钮只管「在忙」。
 */
export function createBusyButton(options: BusyButtonOptions): HTMLButtonElement {
  const { busyLabel, busyKey, onClick, icon: iconName, label, ...rest } = options;
  const button = createButton(rest);
  const now = el("span", { className: "busy-now" });
  now.append(...buttonFace({ icon: iconName, label }));
  // 「测试中…」画在伪元素上（content: attr(data-label)），不进 textContent：按文字找按钮、读屏都只认原文字。
  // 忙碌时字不变（弹窗按钮）就只换成一个转圈，不再叠一份同样的字：按钮不会因此变宽。
  const mark = el("span", { className: "busy-mark" });
  mark.setAttribute("aria-hidden", "true");
  if (busyLabel !== label) mark.dataset.label = buttonLabel(busyLabel);
  mark.append(el("span", { className: "btn-spin" }));
  const swap = el("span", { className: "busy-swap" });
  swap.append(now, mark);
  button.append(swap);
  if (busyKey) button.dataset.busyKey = busyKey;
  if (busyKey && busyKeys.has(busyKey)) paintBusy(button, true);
  button.addEventListener("click", (event) => {
    if (isButtonBusy(button)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    // 同一件事的其他按钮（如模型页下方的「测试连接」和连接列表里这一行的「测试」）一起转、一起锁。
    const sameKey = (busy: boolean) => {
      if (!busyKey) return;
      for (const other of document.querySelectorAll<HTMLButtonElement>("button[data-busy-key]")) {
        if (other.dataset.busyKey === busyKey) paintBusy(other, busy);
      }
    };
    if (busyKey) busyKeys.add(busyKey);
    paintBusy(button, true);
    sameKey(true);
    const finish = () => {
      if (busyKey) busyKeys.delete(busyKey);
      sameKey(false);
      paintBusy(button, false);
    };
    let result: unknown;
    try {
      result = onClick(event);
    } catch (error) {
      finish();
      throw error;
    }
    // 回调自己没接住的错误在这里落地：按钮照样恢复，并用提示条说出来，不变成没人管的报错。
    void Promise.resolve(result)
      .catch((error: unknown) => showToast({ message: error instanceof Error ? error.message : String(error), error: true }))
      .finally(finish);
  });
  return button;
}

/** 改按钮上的字（如「删除 3 条」）。忙碌按钮只改原文字那一层，不能直接写 textContent：那会把转圈那层一起删掉。 */
export function setButtonLabel(button: HTMLButtonElement, label: string): void {
  const now = button.querySelector<HTMLElement>(":scope > .busy-swap > .busy-now");
  if (!now) {
    button.textContent = buttonLabel(label);
    return;
  }
  const text = Array.from(now.childNodes).find((node) => node.nodeType === Node.TEXT_NODE);
  if (text) text.textContent = buttonLabel(label);
  else now.append(document.createTextNode(buttonLabel(label)));
}

function isButtonBusy(button: HTMLButtonElement): boolean {
  return busyButtons.has(button) || Boolean(button.dataset.busyKey && busyKeys.has(button.dataset.busyKey));
}

function paintBusy(button: HTMLButtonElement, busy: boolean): void {
  if (busy) busyButtons.add(button);
  else busyButtons.delete(button);
  button.classList.toggle("is-busy", busy);
  if (busy) button.setAttribute("aria-busy", "true");
  else button.removeAttribute("aria-busy");
}

// ---------------------------------------------------------------------------
// copy confirmation（复制成功后的小对勾）
// ---------------------------------------------------------------------------

/** 小对勾停留多久：2.5 秒后自动换回原样，不长期占着位置。 */
export const COPIED_HOLD_MS = 2500;
const copiedTimers = new WeakMap<HTMLElement, number>();

/**
 * 给复制按钮或文字链接预留「✓ 已复制」的位置：原内容和「✓ 已复制」叠在同一格里，
 * 宽度一开始就取两者中较宽的那个，换字时按钮不变宽、旁边的东西不挪，行高也不变。
 * 创建按钮时就调用；漏调用时 flashCopied 会补上（那样第一次点会跳一下宽度）。
 */
export function reserveCopied<T extends HTMLElement>(target: T): T {
  if (target.querySelector(":scope > .copy-swap")) return target;
  const now = el("span", { className: "copy-now" });
  now.append(...Array.from(target.childNodes));
  const mark = el("span", { className: "copied-mark" });
  mark.setAttribute("aria-hidden", "true");
  mark.append(icon("check", { size: "sm" }), document.createTextNode(t("已复制")));
  const swap = el("span", { className: "copy-swap" });
  swap.append(now, mark);
  target.append(swap);
  return target;
}

/**
 * 复制成功：按钮或文字链接原地换成「✓ 已复制」，对勾带一点回弹地弹出来，2.5 秒后换回原来的内容。
 * 连点时只重新计时，不会叠出两个对勾。
 */
export function flashCopied(target: HTMLElement): void {
  reserveCopied(target);
  const timer = copiedTimers.get(target);
  if (timer !== undefined) window.clearTimeout(timer);
  target.classList.add("is-copied");
  copiedTimers.set(target, window.setTimeout(() => {
    copiedTimers.delete(target);
    target.classList.remove("is-copied");
  }, COPIED_HOLD_MS));
}

// ---------------------------------------------------------------------------
// switch / switch row
// ---------------------------------------------------------------------------

export interface SwitchOptions {
  checked?: boolean;
  disabled?: boolean;
  onChange?: (checked: boolean) => void;
}

/** .sw 开关（一个 role="switch" 的 button，不是原生 checkbox）。 */
export function createSwitch(options: SwitchOptions = {}): HTMLButtonElement {
  let checked = Boolean(options.checked);
  const button = el("button", { className: checked ? "sw on" : "sw" });
  button.type = "button";
  button.setAttribute("role", "switch");
  button.setAttribute("aria-checked", String(checked));
  button.disabled = Boolean(options.disabled);
  button.addEventListener("click", () => {
    checked = !checked;
    button.classList.toggle("on", checked);
    button.setAttribute("aria-checked", String(checked));
    options.onChange?.(checked);
  });
  return button;
}

export interface SwitchRowOptions extends SwitchOptions {
  label: string;
  hint?: string;
}

/** .swrow：一行「文字 + 可选 ? 提示 + 开关」，右栏本类型选项的标准写法。 */
export function createSwitchRow(options: SwitchRowOptions): HTMLDivElement {
  const row = el("div", { className: "swrow" });
  row.append(document.createTextNode(options.label));
  if (options.hint) {
    row.append(createHintBadge(options.hint));
  }
  row.append(createSwitch(options));
  return row;
}

// ---------------------------------------------------------------------------
// hint badge + tooltip
//
// 原来直接挂 title 属性：WKWebView 的原生 tooltip 要悬停一两秒才出、位置不可控，
// 而且父级一旦 pointer-events:none（运行中锁定的右栏）就彻底不触发——用户实测「怎么
// 做都不显示」。这里换成自绘浮层：悬停即出、点击可钉住、Esc / 点别处 / 滚动即关。
// 浮层挂在 document.body 上（fixed 定位），不受任何祖先 overflow 裁剪。
// ---------------------------------------------------------------------------

interface ActiveTip {
  element: HTMLElement;
  anchor: HTMLElement;
  message: string;
  /** true = 点击钉住，移开鼠标不关；false = 悬停临时显示。 */
  pinned: boolean;
  /** 上次定位时锚点的位置；滚动事件据此判断锚点是不是真的动了。 */
  anchorRect: { left: number; top: number };
}

let activeTip: ActiveTip | null = null;
let hoverTimer = 0;
let tipListenersInstalled = false;
let followFrame = 0;

/** 每个「?」角标对应的提示文字。视图重绘后靠它找到「同一个」角标的新节点。 */
const badgeMessages = new WeakMap<HTMLElement, string>();
/** 提示末尾的蓝色链接（例如「查看图文说明」）。点一下「?」钉住浮层后才点得到。 */
export interface HintAction {
  label: string;
  onClick: () => void;
}
const badgeActions = new WeakMap<HTMLElement, HintAction>();

/** 关闭当前提示浮层；没有打开时是空操作。视图重建前也可以主动调用。 */
export function hideHint(): void {
  window.clearTimeout(hoverTimer);
  window.cancelAnimationFrame(followFrame);
  if (!activeTip) return;
  leaveAndRemove(activeTip.element, "tip");
  activeTip = null;
}

/**
 * 插件页安装进度、运行中的任务等会定时整页重绘，「?」角标每次都换成新节点。
 * 锚点已脱离文档时，按提示文字找重绘后的同一个角标（优先鼠标正停着的那个）；
 * 找不到返回 null。直接拿脱离文档的旧节点定位，算出来是 (0,0)，浮层就会跳到左上角。
 */
function resolveAnchor(anchor: HTMLElement, message: string): HTMLElement | null {
  if (anchor.isConnected) return anchor;
  let fallback: HTMLElement | null = null;
  for (const node of document.querySelectorAll<HTMLElement>("[data-hint-badge]")) {
    if (badgeMessages.get(node) !== message) continue;
    if (node.matches(":hover")) return node;
    if (!fallback) fallback = node;
  }
  return fallback;
}

function followAnchor(): void {
  if (!activeTip || activeTip.anchor.isConnected) return;
  const next = resolveAnchor(activeTip.anchor, activeTip.message);
  if (!next) {
    hideHint();
    return;
  }
  // 换绑到新节点、原地挪位置，不重建浮层：重建会重放淡入动画，每次重绘都闪一下。
  activeTip.anchor = next;
  placeTip(activeTip);
}

/**
 * 气泡开着时每帧看一眼问号还在不在原处。上方内容变高、折叠块展开、窗格重排、字体刚加载完，
 * 都会把问号推走而不触发滚动或重绘，气泡留在原地就离问号很远（实测能差几十到上百像素）。
 */
function watchAnchor(): void {
  window.cancelAnimationFrame(followFrame);
  followFrame = window.requestAnimationFrame(() => {
    if (!activeTip) return;
    followAnchor();
    if (!activeTip) return;
    const rect = activeTip.anchor.getBoundingClientRect();
    if (!rect.width || !rect.height) {
      // 问号被收进折叠块或整页切走：没有地方可指了。
      hideHint();
      return;
    }
    if (rect.left !== activeTip.anchorRect.left || rect.top !== activeTip.anchorRect.top) placeTip(activeTip);
    watchAnchor();
  });
}

function installTipListeners(): void {
  if (tipListenersInstalled) return;
  tipListenersInstalled = true;
  // 捕获阶段：任何祖先容器滚动都要跟着关，否则浮层会停在原地。重绘时内容区先清空、
  // 滚动位置被浏览器夹回去也会发 scroll，那种锚点其实没动，不关。
  window.addEventListener("scroll", () => {
    if (!activeTip) return;
    followAnchor();
    if (!activeTip) return;
    const rect = activeTip.anchor.getBoundingClientRect();
    const moved = Math.abs(rect.left - activeTip.anchorRect.left) > 1
      || Math.abs(rect.top - activeTip.anchorRect.top) > 1;
    if (moved) hideHint();
  }, true);
  window.addEventListener("resize", () => hideHint());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hideHint();
  });
  document.addEventListener("pointerdown", (event) => {
    if (!activeTip) return;
    const target = event.target as Node | null;
    if (target && activeTip.anchor.contains(target)) return;
    // 浮层里带链接时，点链接不能先把浮层关掉。
    if (target && activeTip.element.contains(target)) return;
    hideHint();
  }, true);
  // 换绑后的新角标收不到旧角标的 mouseleave；悬停提示改由这里兜底：鼠标离开角标就关。
  document.addEventListener("pointermove", (event) => {
    if (!activeTip || activeTip.pinned) return;
    const target = event.target as Node | null;
    if (target && activeTip.anchor.contains(target)) return;
    if (target && activeTip.element.contains(target)) return;
    hideHint();
  }, true);
  new MutationObserver(() => followAnchor()).observe(document.body, { childList: true, subtree: true });
}

function placeTip(state: ActiveTip): void {
  const { element: tip, anchor } = state;
  const gap = 8;
  const margin = 8;
  const rect = anchor.getBoundingClientRect();
  state.anchorRect = { left: rect.left, top: rect.top };
  // 先切好中文断行点再量：切完行数可能变，量早了浮层会离问号差一行。
  applyWordBreaks(tip);
  // 回到最左边量，宽度才不受上次位置右边剩多少地方影响。
  tip.style.left = "0px";
  const width = tip.offsetWidth;
  const height = tip.offsetHeight;

  let left = rect.left + rect.width / 2 - width / 2;
  left = Math.max(margin, Math.min(left, window.innerWidth - width - margin));

  let top = rect.top - height - gap;
  const below = top < margin;
  if (below) top = rect.bottom + gap;
  tip.classList.toggle("below", below);

  left = Math.round(left);
  tip.style.left = `${left}px`;
  tip.style.top = `${Math.round(top)}px`;
  // 箭头跟着锚点走，浮层被视口夹住时也不会指偏。不取整，并扣掉左边框：
  // 伪元素的 left 从边框内侧算起。
  const arrowX = Math.max(12, Math.min(rect.left + rect.width / 2 - left, width - 12));
  tip.style.setProperty("--tip-arrow", `${arrowX - tip.clientLeft}px`);
}

const TIP_URL = /https?:\/\/[^\s，。；、）)]+/g;

/**
 * 提示正文两端对齐；里面的网址单独占一行，并且只在「/」后面断行。网址和前文挤在
 * 一行时，放不下的网址会把「官方下载：」那一行的字拉得稀稀拉拉。
 */
function appendTipText(tip: HTMLElement, message: string): void {
  let last = 0;
  for (const match of message.matchAll(TIP_URL)) {
    const index = match.index ?? 0;
    if (index > last) tip.append(message.slice(last, index));
    const url = el("span", { className: "tip-url" });
    // 不用正则后行断言：老版本 WKWebView（Safari 16.4 以前）不支持。
    const parts = match[0].split("/");
    parts.forEach((part, i) => {
      const isLast = i === parts.length - 1;
      url.append(isLast ? part : `${part}/`);
      if (!isLast) url.append(document.createElement("wbr"));
    });
    tip.append(url);
    last = index + match[0].length;
  }
  if (last < message.length) tip.append(message.slice(last));
}

function showHint(anchor: HTMLElement, message: string, pinned: boolean): void {
  installTipListeners();
  const target = resolveAnchor(anchor, message);
  if (!target) return;
  // 同一条提示已经开着（悬停后再点击钉住、重绘后的新角标又收到 mouseenter）：
  // 只更新状态和位置，不重建。
  if (activeTip && activeTip.message === message) {
    window.clearTimeout(hoverTimer);
    activeTip.anchor = target;
    activeTip.pinned = activeTip.pinned || pinned;
    placeTip(activeTip);
    return;
  }
  hideHint();
  const tip = el("div", { className: "tip" });
  appendTipText(tip, message);
  const action = badgeActions.get(target);
  if (action) {
    const link = el("button", { className: "linklike tip-link", text: action.label });
    link.type = "button";
    // 按下时不抢焦点：角标失焦会把浮层关掉，click 就落空了。
    link.addEventListener("mousedown", (event) => event.preventDefault());
    link.addEventListener("click", (event) => {
      event.stopPropagation();
      hideHint();
      action.onClick();
    });
    tip.append(link);
    tip.classList.add("has-link");
  } else {
    tip.setAttribute("role", "tooltip");
  }
  document.body.append(tip);
  activeTip = { element: tip, anchor: target, message, pinned, anchorRect: { left: 0, top: 0 } };
  placeTip(activeTip);
  watchAnchor();
}

/**
 * 「?」提示角标。全软件只有这一种画法（app.css 的 .hint），页面样式只管它放在哪。
 */
export function createHintBadge(message: string, action?: HintAction): HTMLSpanElement {
  const badge = el("span", { className: "hint", text: "?" });
  badge.tabIndex = 0;
  badge.setAttribute("role", "button");
  badge.setAttribute("aria-label", t("说明：{0}", message));
  badge.dataset.hintBadge = "";
  badgeMessages.set(badge, message);
  if (action) badgeActions.set(badge, action);

  const isOpen = () => activeTip?.message === message && activeTip.anchor === badge;
  const toggle = () => {
    if (isOpen()) hideHint();
    else showHint(badge, message, true);
  };

  badge.addEventListener("mouseenter", () => {
    if (activeTip?.message === message) {
      showHint(badge, message, false);
      return;
    }
    window.clearTimeout(hoverTimer);
    hoverTimer = window.setTimeout(() => showHint(badge, message, false), 120);
  });
  badge.addEventListener("mouseleave", () => {
    window.clearTimeout(hoverTimer);
    if (isOpen() && !activeTip?.pinned) hideHint();
  });
  // pointerdown 先于 click，用它记录「按下前是否已展开」，避免悬停已打开时点一下反而闪一下又开。
  let openBeforePress = false;
  badge.addEventListener("pointerdown", () => {
    openBeforePress = isOpen() && Boolean(activeTip?.pinned);
  });
  badge.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (openBeforePress) hideHint();
    else showHint(badge, message, true);
  });
  badge.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      toggle();
    }
  });
  // 延到微任务再判断：被重绘移走的角标可能也会触发 blur，那时浮层已换绑到新角标，不该关。
  badge.addEventListener("blur", (event) => {
    // 焦点移到浮层里的链接（键盘 Tab 过去）时不关。
    const next = event.relatedTarget as Node | null;
    queueMicrotask(() => {
      if (next && activeTip?.element.contains(next)) return;
      if (isOpen()) hideHint();
    });
  });
  return badge;
}

/** 几句说明合进同一个「?」：英法文句号后空一格，中文不空。 */
export function joinSentences(...parts: string[]): string {
  return parts.filter(Boolean).join(isChineseLocale() ? "" : " ");
}

// ---------------------------------------------------------------------------
// 锚定菜单（「浏览」按钮的「文件夹 / 文件」二选一）
// ---------------------------------------------------------------------------

export interface MenuItem {
  label: string;
  description?: string;
  onSelect: () => void;
  /** Optional trailing action used by managed lists such as prompt presets. */
  action?: { label: string; onClick: () => void };
}

/** 同一时刻只允许一个锚定菜单展开；写法与下面语言浮层的 closeActiveLanguagePopover 一致。 */
let closeActiveMenu: (() => void) | null = null;
/** 当前展开的锚定菜单挂在哪个元素上：再点同一个触发按钮就是收起，不是关了再开。 */
let activeMenuAnchor: HTMLElement | null = null;
let closeActiveDropdown: (() => void) | null = null;

/**
 * 关闭当前展开的锚定菜单；没有展开时是空操作。
 * 菜单挂在 document.body 上，不随触发它的视图 container 一起被清掉；视图被程序化切走时
 * （不经用户点击，不会触发菜单自己的 pointerdown 关闭逻辑）需要主动调用，否则会变成孤儿面板。
 */
export function closeMenu(): void {
  closeActiveMenu?.();
  closeActiveDropdown?.();
}

/**
 * Position a fixed popover relative to its trigger.  Every anchored menu uses
 * the same rule: open below first, then flip above when the remaining space is
 * insufficient.  The final position is clamped inside the viewport.
 */
export function placePopover(
  popover: HTMLElement,
  anchor: HTMLElement,
  options: { gap?: number; margin?: number; minWidth?: number } = {},
): "above" | "below" {
  const gap = options.gap ?? 6;
  const margin = options.margin ?? 8;
  const rect = anchor.getBoundingClientRect();
  if (options.minWidth !== undefined) {
    popover.style.minWidth = `${Math.round(options.minWidth)}px`;
  }
  const width = popover.offsetWidth;
  const height = popover.offsetHeight;
  const left = Math.max(margin, Math.min(rect.left, window.innerWidth - width - margin));
  let top = rect.bottom + gap;
  let placement: "above" | "below" = "below";
  if (top + height > window.innerHeight - margin) {
    const above = rect.top - height - gap;
    top = above >= margin ? above : Math.max(margin, window.innerHeight - height - margin);
    placement = "above";
  }
  popover.style.left = `${Math.round(left)}px`;
  popover.style.top = `${Math.round(top)}px`;
  popover.dataset.placement = placement;
  return placement;
}

/**
 * 在 anchor 正下方弹出一个小菜单；点外面、Esc、滚动都会关掉。
 *
 * `width` 用来让菜单和触发它的输入框同宽（模型名称下拉就靠这个），`maxHeight` 给
 * 条目数量不可控的菜单封顶——服务商返回上百个模型 ID 时，不封顶的菜单会长过屏幕，
 * 而定位逻辑只会把它整个往上顶，顶端照样被切掉。
 */
export function openMenu(
  anchor: HTMLElement,
  items: MenuItem[],
  opts: { width?: number; maxHeight?: number } = {},
): void {
  hideHint();
  // 菜单开着时再点同一个触发按钮：收起（像系统菜单那样）。点外面的关闭监听特意放过了锚点，
  // 以前这里会关了立刻再开一份，看上去就是「点了收不回去」。
  if (closeActiveMenu && activeMenuAnchor === anchor) {
    closeActiveMenu();
    return;
  }
  // 连点两次触发按钮之前必须先关掉上一个，否则会在 body 下叠出两份重合的菜单，
  // 各自带一套全局监听，要等下一次外部 pointerdown 才一起清掉。
  closeActiveMenu?.();
  const menu = el("div", { className: "menu" });
  menu.setAttribute("role", "menu");
  if (opts.width) menu.style.width = `${Math.round(opts.width)}px`;
  if (opts.maxHeight) {
    menu.style.maxHeight = `${Math.round(opts.maxHeight)}px`;
    menu.style.overflowY = "auto";
  }

  const close = () => {
    // 退场的 100ms 里菜单已经不算「开着」：这时再点触发按钮直接开一份新的，不用等它播完。
    leaveAndRemove(menu, "popover");
    document.removeEventListener("pointerdown", onOutside, true);
    document.removeEventListener("keydown", onKey);
    window.removeEventListener("scroll", onScroll, true);
    window.removeEventListener("resize", close);
    if (closeActiveMenu === close) {
      closeActiveMenu = null;
      activeMenuAnchor = null;
    }
  };
  // 菜单自己滚动不算「页面滚走了」：捕获阶段的 scroll 监听收得到菜单内部的滚动事件，
  // 不排除掉的话，可滚动的长菜单刚一滑就把自己关了。
  const onScroll = (event: Event) => {
    const target = event.target as Node | null;
    if (target && menu.contains(target)) return;
    close();
  };
  const onOutside = (event: PointerEvent) => {
    const target = event.target as Node | null;
    if (target && (menu.contains(target) || anchor.contains(target))) return;
    close();
  };
  const onKey = (event: KeyboardEvent) => {
    if (event.key === "Escape") close();
  };

  for (const item of items) {
    if (!item.action) {
      const button = el("button", { className: "menu-item" });
      button.type = "button";
      button.setAttribute("role", "menuitem");
      button.append(el("b", { text: item.label }));
      if (item.description) {
        button.append(el("span", { text: item.description }));
      }
      button.addEventListener("click", () => {
        close();
        item.onSelect();
      });
      menu.append(button);
      continue;
    }
    const row = el("div", { className: "menu-item menu-item-row" });
    row.setAttribute("role", "none");
    const main = el("button", { className: "menu-item-main" });
    main.type = "button";
    main.setAttribute("role", "menuitem");
    main.append(el("b", { text: item.label }));
    if (item.description) main.append(el("span", { text: item.description }));
    main.addEventListener("click", () => {
      close();
      item.onSelect();
    });
    const action = el("button", { className: "menu-item-action", text: item.action.label });
    action.type = "button";
    action.setAttribute("aria-label", item.action.label);
    action.addEventListener("click", (event) => {
      event.stopPropagation();
      close();
      item.action?.onClick();
    });
    row.append(main, action);
    menu.append(row);
  }

  document.body.append(menu);
  placePopover(menu, anchor);

  document.addEventListener("pointerdown", onOutside, true);
  document.addEventListener("keydown", onKey);
  window.addEventListener("scroll", onScroll, true);
  window.addEventListener("resize", close);
  closeActiveMenu = close;
  activeMenuAnchor = anchor;
}

// ---------------------------------------------------------------------------
// field / text field / select field
// ---------------------------------------------------------------------------

/** .field：任意控件外面套一个带 label 的包装。 */
export function createField(label: string, control: HTMLElement): HTMLDivElement {
  const field = el("div", { className: "field" });
  field.append(el("label", { text: label }));
  field.append(control);
  return field;
}

export interface TextFieldOptions {
  label: string;
  value?: string;
  placeholder?: string;
  readonly?: boolean;
  disabled?: boolean;
  onInput?: (value: string) => void;
}

export interface TextFieldHandle {
  root: HTMLDivElement;
  input: HTMLInputElement;
}

/** .field > label + input[type=text]。 */
export function createTextField(options: TextFieldOptions): TextFieldHandle {
  const input = el("input", { attrs: { type: "text" } });
  input.value = options.value ?? "";
  if (options.placeholder) input.placeholder = options.placeholder;
  input.readOnly = Boolean(options.readonly);
  input.disabled = Boolean(options.disabled);
  if (options.onInput) {
    input.addEventListener("input", () => options.onInput?.(input.value));
  }
  const root = createField(options.label, input);
  return { root, input };
}

export interface SelectFieldOption {
  value: string;
  label: string;
  /** 下拉菜单里写在名称下面的一句说明；按钮上只显示名称。 */
  description?: string;
  /** 名称后面的小角标（如「Beta」），按钮和菜单里都显示。 */
  tag?: string;
}

export interface SelectFieldOptions {
  label: string;
  options: SelectFieldOption[];
  value?: string;
  disabled?: boolean;
  hint?: string;
  onChange?: (value: string) => void;
}

export interface SelectFieldHandle {
  root: HTMLDivElement;
  select: HTMLSelectElement;
  /** 右侧的展开按钮。 */
  button: HTMLButtonElement;
  /** 可输入的选择框本体（role=combobox）。 */
  input: HTMLInputElement;
  setValue(value: string): void;
}

export interface DropdownOptions {
  options: SelectFieldOption[];
  value?: string;
  disabled?: boolean;
  className?: string;
  onChange?: (value: string) => void;
  /** Optional trailing actions for managed option lists. */
  actionFor?: (option: SelectFieldOption) => { label: string; onClick: () => void } | undefined;
}

export interface DropdownHandle {
  root: HTMLDivElement;
  select: HTMLSelectElement;
  /** 右侧的展开按钮。 */
  button: HTMLButtonElement;
  /** 可输入的选择框本体（role=combobox）。 */
  input: HTMLInputElement;
  setValue(value: string): void;
}

/** 列表超过这么多项才在底部提示键盘用法；两三项的下拉一眼看完，不需要。 */
const COMBO_HINT_MIN_ITEMS = 7;

/** 把 text 里第一处与 query 相同（不分大小写）的片段包成 <mark>，用真实节点而不是 innerHTML。 */
function appendWithMark(host: HTMLElement, text: string, query: string): void {
  const index = query ? text.toLowerCase().indexOf(query.toLowerCase()) : -1;
  if (index < 0) {
    host.append(document.createTextNode(text));
    return;
  }
  host.append(document.createTextNode(text.slice(0, index)));
  host.append(el("mark", { text: text.slice(index, index + query.length) }));
  host.append(document.createTextNode(text.slice(index + query.length)));
}

/** 下拉底部那行键盘提示（↑↓ 选择 · ↵ 确认 · esc 还原）。 */
function comboKeyHints(className: string, lead?: HTMLElement): HTMLDivElement {
  const foot = el("div", { className });
  if (lead) foot.append(lead);
  const keys = el("span", { className: "combo-keys" });
  keys.append(
    el("span", { className: "kbd", text: "↑↓" }),
    document.createTextNode(" " + t("选择") + " "),
    el("span", { className: "kbd", text: "↵" }),
    document.createTextNode(" " + t("确认") + " "),
    el("span", { className: "kbd", text: "esc" }),
    document.createTextNode(" " + t("还原")),
  );
  foot.append(keys);
  return foot;
}

/**
 * 可输入下拉的聚焦规则（V10.3，像浏览器地址栏）：聚焦时不整段选中，光标停在末尾；
 * 第一下键入、粘贴或输入法组字先清空原值再写入，第一下退格 / 删除清空整段并展开全部选项。
 * 以前聚焦就整段高亮，看上去像出了错，想改一个字也得先点一下取消选中。
 * 另外只认组件自己派发的 change（带 data-commit）：浏览器失焦时补发的原生 change 即便值已经
 * 还原也会到，页面正在整体重建时收到会再重建一次。
 */
function armFreshTyping(input: HTMLInputElement): void {
  input.addEventListener("focus", () => {
    input.dataset.fresh = "1";
    requestAnimationFrame(() => {
      if (document.activeElement !== input || !input.dataset.fresh) return;
      const end = input.value.length;
      input.setSelectionRange(end, end);
    });
  });
  input.addEventListener("beforeinput", (event) => {
    if (!input.dataset.fresh) return;
    delete input.dataset.fresh;
    input.value = "";
    if (event.inputType.startsWith("delete")) {
      event.preventDefault();
      input.dispatchEvent(new Event("input"));
    }
  });
  input.addEventListener("compositionstart", () => {
    if (!input.dataset.fresh) return;
    delete input.dataset.fresh;
    input.value = "";
  });
  input.addEventListener("input", () => {
    delete input.dataset.fresh;
  });
  input.addEventListener("blur", () => {
    delete input.dataset.fresh;
  });
  input.addEventListener("change", (event) => {
    if (!input.dataset.commit) event.stopImmediatePropagation();
  });
}

/**
 * 可输入下拉框里的选中项写全（名称不截断，见 text-fit.ts）：输入框只能单行，选项名在英文、法文里
 * 常常比框长。框里平时显示叠在输入框上的一层 .combo-text，放不下就折成两行、框跟着变高；
 * 点进去打字或展开列表时才露出输入框。返回的 sync 在每次改写 input.value 后调用。
 */
function createComboFace(input: HTMLInputElement): { face: HTMLSpanElement; sync: () => void } {
  input.classList.add("combo-input");
  const face = el("span", { className: "combo-face" });
  const text = el("span", { className: "combo-text" });
  text.setAttribute("aria-hidden", "true");
  face.append(input, text);
  return { face, sync: () => { text.textContent = input.value; } };
}

/** 失焦时的「按打的字确认」推到下一轮做。整页重建时正被移除的输入框也会收到 blur，就地选中
 *  会触发 onChange 再重建一次，浏览器报「moved in a 'blur' event handler」；输入框这时已经
 *  不在页面上，只收起列表、不改值。焦点又回到输入框（点了展开按钮）时什么都不做。 */
function deferBlurCommit(input: HTMLInputElement, commit: () => void, close: () => void): void {
  window.setTimeout(() => {
    if (document.activeElement === input) return;
    if (!input.isConnected) close();
    else commit();
  }, 0);
}

/**
 * 可输入的下拉（V10.3）。框本身是一个输入框：点进去或按 ↓ 展开全部选项并高亮当前项；
 * 直接打字就按名称、说明和取值筛选，命中片段高亮；↑↓ 移动、↵ 选中、Esc 还原；Tab 或点到
 * 别处时，打的字与某一项完全相同或只剩一项匹配就选中它，否则还原成原来的值。
 * 隐藏的原生 <select> 仍是取值桥梁：调用方给它赋值再派发 change，框里的文字跟着变。
 * 列表浮层固定定位、挂在 body 上，靠 placePopover 在视口底部向上翻。
 */
export function createDropdown(options: DropdownOptions): DropdownHandle {
  const select = el("select");
  for (const opt of options.options) {
    const optionEl = el("option", { text: opt.label, attrs: { value: opt.value } });
    select.append(optionEl);
  }
  if (options.value !== undefined) {
    select.value = options.value;
  }
  select.disabled = Boolean(options.disabled);
  select.tabIndex = -1;
  select.setAttribute("aria-hidden", "true");
  select.style.display = "none";

  const root = el("div", { className: options.className ? `dropdown ${options.className}` : "dropdown" });
  const field = el("div", { className: "dropdown-btn" });
  const input = el("input", { className: "dropdown-value", attrs: { type: "text" } });
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  input.autocomplete = "off";
  input.spellcheck = false;
  const tagEl = el("em", { className: "opt-tag" });
  const button = el("button", { className: "dropdown-caret" });
  button.type = "button";
  button.tabIndex = -1;
  button.setAttribute("aria-label", t("展开选项"));
  button.append(icon("chev", { className: "chev" }));
  const face = createComboFace(input);
  field.append(face.face, tagEl, button);

  const current = () => options.options.find((item) => item.value === select.value);
  const paint = () => {
    input.value = current()?.label ?? select.value;
    face.sync();
    const tag = current()?.tag;
    tagEl.textContent = tag ?? "";
    tagEl.style.display = tag && !menu ? "" : "none";
    const disabled = Boolean(options.disabled);
    input.disabled = disabled;
    button.disabled = disabled;
    field.classList.toggle("disabled", disabled);
  };
  // Keep the visual trigger in sync when a caller restores a form by assigning
  // to the compatibility select element (settings drafts do this).
  select.addEventListener("change", paint);

  let menu: HTMLDivElement | null = null;
  /** 正在按输入的文字筛选；刚展开（显示全部）时为 false。 */
  let filtering = false;
  let active = 0;
  let shown: SelectFieldOption[] = [];

  const matches = (option: SelectFieldOption, query: string) =>
    [option.label, option.description ?? "", option.value].some((text) => text.toLowerCase().includes(query));
  const visibleOptions = () => {
    const query = input.value.trim().toLowerCase();
    return filtering && query ? options.options.filter((option) => matches(option, query)) : options.options;
  };

  /** 点选或回车选中照旧总是通知调用方（与改版前一致）；Tab/失焦确认时值没变就不通知。 */
  const choose = (option: SelectFieldOption, explicit = true) => {
    const changed = option.value !== select.value;
    select.value = option.value;
    close();
    if (!changed && !explicit) return;
    select.dispatchEvent(new Event("change"));
    options.onChange?.(option.value);
  };

  /** Tab、点到别处、没有高亮项时回车：打的字能确定是哪一项就选它，否则还原。 */
  const commitTyped = () => {
    const typed = input.value.trim().toLowerCase();
    if (filtering && typed) {
      const exact = options.options.find((option) => option.label.toLowerCase() === typed || option.value.toLowerCase() === typed);
      const candidates = visibleOptions();
      const pick = exact ?? (candidates.length === 1 ? candidates[0] : undefined);
      if (pick) {
        choose(pick, false);
        return;
      }
    }
    close();
  };

  const render = () => {
    if (!menu) return;
    clearElement(menu);
    shown = visibleOptions();
    active = Math.max(0, Math.min(active, shown.length - 1));
    const query = filtering ? input.value.trim() : "";
    shown.forEach((option, index) => {
      const selected = option.value === select.value;
      const action = options.actionFor?.(option);
      const name = el("b");
      appendWithMark(name, option.label, query);
      if (option.tag) name.append(el("em", { className: "opt-tag", text: option.tag }));
      let row: HTMLElement;
      if (action) {
        row = el("div", { className: "menu-item menu-item-row" });
        const main = el("button", { className: "menu-item-main" });
        main.type = "button";
        main.tabIndex = -1;
        main.append(name);
        main.addEventListener("click", () => choose(option));
        const remove = el("button", { className: "menu-item-action", text: action.label });
        remove.type = "button";
        remove.tabIndex = -1;
        remove.setAttribute("aria-label", action.label);
        remove.addEventListener("click", (event) => {
          event.stopPropagation();
          close();
          action.onClick();
        });
        row.append(main, remove);
      } else {
        row = el("button", { className: "menu-item" });
        (row as HTMLButtonElement).type = "button";
        row.tabIndex = -1;
        row.append(name);
        if (option.description) {
          const description = el("span");
          appendWithMark(description, option.description, query);
          row.append(description);
        }
        row.addEventListener("click", () => choose(option));
      }
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(selected));
      if (selected) row.classList.add("selected");
      if (index === active) row.classList.add("active");
      menu!.append(row);
    });
    if (!shown.length) {
      menu.append(el("div", { className: "menu-empty", text: t("没有匹配「{0}」的选项", input.value.trim()) }));
    }
    if (options.options.length >= COMBO_HINT_MIN_ITEMS) menu.append(comboKeyHints("menu-hint"));
    placePopover(menu, field, { minWidth: field.getBoundingClientRect().width });
    menu.querySelector<HTMLElement>(".active")?.scrollIntoView({ block: "nearest" });
  };

  const onOutside = (event: PointerEvent) => {
    const target = event.target as Node | null;
    if (target && (menu?.contains(target) || root.contains(target))) return;
    commitTyped();
  };
  const onScroll = (event: Event) => {
    const target = event.target as Node | null;
    if (target && menu?.contains(target)) return;
    close();
  };

  function open(): void {
    if (input.disabled) return;
    if (menu) {
      render();
      return;
    }
    closeActiveDropdown?.();
    closeActiveMenu?.();
    menu = el("div", { className: "menu dropdown-menu" });
    menu.setAttribute("role", "listbox");
    if (options.className) menu.classList.add(`${options.className}-menu`);
    // 点列表时别让输入框失焦：失焦会按「点到别处」处理，列表还没收到 click 就被关掉。
    menu.addEventListener("pointerdown", (event) => event.preventDefault());
    filtering = false;
    active = Math.max(0, options.options.findIndex((option) => option.value === select.value));
    document.body.append(menu);
    root.dataset.open = "true";
    input.setAttribute("aria-expanded", "true");
    tagEl.style.display = "none";
    render();
    document.addEventListener("pointerdown", onOutside, true);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", close);
    closeActiveDropdown = close;
  }

  function close(): void {
    if (menu) {
      leaveAndRemove(menu, "popover");
      menu = null;
      delete root.dataset.open;
      input.setAttribute("aria-expanded", "false");
      document.removeEventListener("pointerdown", onOutside, true);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", close);
      if (closeActiveDropdown === close) closeActiveDropdown = null;
    }
    filtering = false;
    paint();
  }

  armFreshTyping(input);
  input.addEventListener("focus", () => open());
  // 再点一次框收起列表（像系统下拉框）。按下时记住列表是不是本来就开着：第一下点击先聚焦、
  // 聚焦就展开，紧跟着的 click 不能把刚展开的列表又收掉。正在打字筛选时点框只是挪光标，不收。
  let openAtPress = false;
  input.addEventListener("pointerdown", () => {
    openAtPress = Boolean(menu);
  });
  input.addEventListener("click", () => {
    if (!menu) open();
    else if (openAtPress && !filtering) close();
    openAtPress = false;
  });
  input.addEventListener("blur", () => {
    deferBlurCommit(input, () => {
      if (menu) commitTyped();
    }, close);
  });
  input.addEventListener("input", () => {
    filtering = true;
    active = 0;
    open();
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!menu) {
        open();
        return;
      }
      if (!shown.length) return;
      active = (active + (event.key === "ArrowDown" ? 1 : shown.length - 1)) % shown.length;
      render();
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (menu && shown[active]) choose(shown[active]);
      else commitTyped();
    } else if (event.key === "Escape") {
      if (!menu) return;
      // 只收起列表、还原文字；不让 Esc 继续冒泡去关掉外面的弹窗。
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (event.key === "Tab") {
      if (menu) commitTyped();
    }
  });
  // 按下箭头时别让输入框失焦：失焦会先收起列表，随后的 click 看到「没展开」又把它打开，
  // 结果再点箭头也收不回去。
  button.addEventListener("pointerdown", (event) => event.preventDefault());
  button.addEventListener("click", () => {
    if (menu) {
      close();
      return;
    }
    if (document.activeElement === input) open();
    else input.focus();
  });
  field.addEventListener("pointerdown", (event) => {
    // 点框里空白处（标签、内边距）等同点输入框：开着就收起，关着就展开。
    if (event.target === field) {
      event.preventDefault();
      if (menu) close();
      else if (document.activeElement === input) open();
      else input.focus();
    }
  });

  paint();
  root.append(field, select);
  return { root, select, button, input, setValue: (value: string) => { select.value = value; paint(); } };
}

/** .field > label + shared dropdown. */
export function createSelectField(options: SelectFieldOptions): SelectFieldHandle {
  const dropdown = createDropdown(options);
  const root = createField(options.label, dropdown.root);
  if (options.hint) root.querySelector("label")?.append(createHintBadge(options.hint));
  return { root, select: dropdown.select, button: dropdown.button, input: dropdown.input, setValue: dropdown.setValue };
}

// ---------------------------------------------------------------------------
// 可搜索语言选择器
//
// 替代原生 <select>：59 种语言用滚动条找太慢，而且窄容器里 select 会把长语言名截成
// 一条缝（用户实测记忆库工具条「语言名显示不全」）。这里按样张
// docs/archive/mockups/2026-08-06_lang-picker-focus-excel-notice.html 第 ② 节实现：按钮 +
// 浮层，浮层顶部一个搜索框，中文名 / 英文名 / 语言代码三者任一命中即保留。
//
// 浮层挂在 document.body 上、用 position:fixed 定位，不是样张里的 absolute 子节点——
// 右栏 .rp-scroll 是滚动容器，absolute 浮层会被 overflow 切掉，理由详见 app.css 里
// .lang-pop 上方的注释。定位/关闭的写法与本文件的 openMenu 保持一致。
// ---------------------------------------------------------------------------

/**
 * 后端 /api/languages 与 /api/tm/language-pairs 返回的语言条目。
 * 三处视图（工作区右栏、记忆库、设置页自定义语言）共用这一份定义。
 */
export interface LanguageOption {
  code: string;
  display_name: string;
  /**
   * 后端直接给出的搜索别名，已包含中文别名（语/文互换）、英文名与语言代码。
   * 搜索匹配主要靠它，前端不再自己维护一张英文名表。
   */
  aliases?: string[];
  description?: string;
  builtin?: boolean;
  can_source?: boolean;
  can_target?: boolean;
}

/** 源语言里的「自动识别」：既不配语言代码角标，也不算自定义语言。 */
const AUTO_LANG_CODE = "auto";

/** 「最近使用」只落 localStorage：这是纯 UI 偏好，不值得为它开一个后端接口。
 *  键名带前缀分组，主题偏好（theme）已经在用同一个 localStorage 通道。 */
const LANG_RECENT_PREFIX = "xl.lang-recent.";
/** 与样张一致，最近使用最多三项——再多就把「全部语言」挤到需要滚动才看得见。 */
const LANG_RECENT_MAX = 3;

function readRecentLangs(key: string): string[] {
  try {
    const raw = window.localStorage.getItem(LANG_RECENT_PREFIX + key);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === "string") : [];
  } catch {
    // 隐私模式下 localStorage 可能直接抛异常；最近使用没了不影响主流程。
    return [];
  }
}

function pushRecentLang(key: string, code: string): void {
  const next = [code, ...readRecentLangs(key).filter((item) => item !== code)].slice(0, LANG_RECENT_MAX);
  try {
    window.localStorage.setItem(LANG_RECENT_PREFIX + key, JSON.stringify(next));
  } catch {
    /* 同上，写不进去就算了。 */
  }
}

/** 中文名 / 英文名（在 aliases 里）/ 语言代码，命中任一即算匹配。 */
function languageMatches(option: LanguageOption, query: string): boolean {
  if (!query) return true;
  const needle = query.toLowerCase();
  if (option.display_name.toLowerCase().includes(needle)) return true;
  if (tx(option.display_name).toLowerCase().includes(needle)) return true;
  if (option.code.toLowerCase().includes(needle)) return true;
  return (option.aliases ?? []).some((alias) => alias.toLowerCase().includes(needle));
}

/**
 * 把命中片段包成 <b>。只高亮显示名——匹配可能发生在英文别名或代码上，那时显示名里
 * 找不到这段文字，原样输出即可（样张同样处理）。用真实节点而不是 innerHTML，
 * 语言名来自后端，不该走字符串拼 HTML 那条路。
 */
function appendMarkedText(host: HTMLElement, value: string, query: string): void {
  const index = query ? value.toLowerCase().indexOf(query.toLowerCase()) : -1;
  if (index < 0) {
    host.append(document.createTextNode(value));
    return;
  }
  host.append(document.createTextNode(value.slice(0, index)));
  host.append(el("b", { text: value.slice(index, index + query.length) }));
  host.append(document.createTextNode(value.slice(index + query.length)));
}

export interface LanguagePickerOptions {
  options: LanguageOption[];
  value: string;
  disabled?: boolean;
  /**
   * 「最近使用」分组的存储键（例如 "excel-target"、"tm-source"）。
   * 不传就不显示这个分组——一次性的选择器没必要污染最近列表。
   */
  recentKey?: string;
  /** 追加到 .lang 根节点的类名，右栏用 "block" 让按钮铺满一列。 */
  className?: string;
  onChange: (code: string) => void;
  /**
   * 语言目录整个是空的时候，空态里「重试」按钮的动作（通常是重新拉 /api/languages
   * 并重建这一片界面）。不传就只显示说明文字，让用户自己切页面触发重试。
   */
  onReload?: () => void;
}

export interface LanguagePickerHandle {
  root: HTMLDivElement;
  getValue(): string;
  /** 外部改值时同步按钮文案，不回调 onChange。 */
  setValue(code: string): void;
}

/** 同一时刻只允许一个语言浮层展开；换一个按钮点开时先收掉上一个。 */
let closeActiveLanguagePopover: (() => void) | null = null;

/**
 * 关闭当前展开的语言浮层；没有展开时是空操作。
 * 浮层挂在 document.body 上（fixed 定位，避免被祖先 overflow 裁剪），不会随视图卸载自动消失；
 * 视图被程序化切走时（不经过用户点击，不会触发浮层自己的 pointerdown 关闭逻辑）需要主动调用，
 * 否则浮层会变成挂在 body 下的孤儿面板，且 closeActiveLanguagePopover 会一直指向已死的闭包。
 */
export function closeLanguagePopover(): void {
  closeActiveLanguagePopover?.();
}

/**
 * 光秃秃的选择器（无 label），记忆库工具条那种行内用法用它。
 *
 * V10.3 起框本身就是搜索框（与 createDropdown 同一套操作）：点进去展开全部语言并高亮当前
 * 那一门，直接打字按中文名、英文名或代码筛选，↑↓ / ↵ / Esc 同上；Tab 或点到别处时，打的字
 * 与某门语言的名称或代码完全相同、或只剩一项匹配就选中它，否则还原。
 */
export function createLanguagePicker(options: LanguagePickerOptions): LanguagePickerHandle {
  const root = el("div", { className: options.className ? `lang ${options.className}` : "lang" });
  const field = el("div", { className: "lang-btn" });
  const input = el("input", { className: "val", attrs: { type: "text" } });
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  input.autocomplete = "off";
  input.spellcheck = false;
  input.placeholder = t("搜索语言、代码…");
  input.disabled = Boolean(options.disabled);
  const codeBadge = el("span", { className: "code" });
  const caret = el("button", { className: "lang-caret" });
  caret.type = "button";
  caret.tabIndex = -1;
  caret.disabled = Boolean(options.disabled);
  caret.setAttribute("aria-label", t("展开选项"));
  caret.append(icon("chev", { className: "chev" }));
  field.classList.toggle("disabled", Boolean(options.disabled));
  const face = createComboFace(input);
  field.append(face.face, codeBadge, caret);
  root.append(field);

  let current = options.value;
  /** 正在按输入的文字筛选；刚展开（显示全部、带「最近使用」分组）时为 false。 */
  let filtering = false;
  /** 浮层开着时的几个动作，由 openPopover 填上。 */
  let popover: { close: () => void; render: () => void; commit: () => void; key: (event: KeyboardEvent) => void } | null = null;

  const paintButton = () => {
    const found = options.options.find((item) => item.code === current);
    input.value = found ? tx(found.display_name) : current;
    face.sync();
    // 「自动识别」没有真正的语言代码，挂个 auto 角标只会让人以为那是一门语言。
    const showCode = Boolean(found) && current !== AUTO_LANG_CODE;
    codeBadge.textContent = showCode ? current : "";
    codeBadge.style.display = showCode ? "" : "none";
  };
  paintButton();

  const openPopover = () => {
    if (input.disabled) return;
    if (popover) {
      popover.render();
      return;
    }
    closeActiveLanguagePopover?.();

    const pop = el("div", { className: "lang-pop" });
    pop.setAttribute("role", "listbox");
    // 点浮层时别让输入框失焦：失焦会按「点到别处」处理，列表还没收到 click 就被关掉。
    pop.addEventListener("pointerdown", (event) => event.preventDefault());

    const list = el("div", { className: "lang-list" });

    const countLabel = el("span");
    const foot = comboKeyHints("lang-foot", countLabel);

    pop.append(list, foot);
    document.body.append(pop);
    root.dataset.open = "true";
    input.setAttribute("aria-expanded", "true");

    const close = () => {
      leaveAndRemove(pop, "popover");
      popover = null;
      filtering = false;
      delete root.dataset.open;
      input.setAttribute("aria-expanded", "false");
      document.removeEventListener("pointerdown", onOutside, true);
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", close);
      if (closeActiveLanguagePopover === close) closeActiveLanguagePopover = null;
      paintButton();
    };
    const onOutside = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (target && (pop.contains(target) || root.contains(target))) return;
      commit();
    };
    const onScroll = (event: Event) => {
      // 列表自身滚动（含键盘导航触发的 scrollIntoView）不该把浮层关掉，
      // 只有外层容器滚动才会让 fixed 浮层脱离按钮。
      const target = event.target as Node | null;
      if (target && pop.contains(target)) return;
      close();
    };
    closeActiveLanguagePopover = close;

    const place = () => {
      // 语言选择器也走共享定位规则，保证它与普通下拉在视口底部的翻转行为一致。
      placePopover(pop, field, { minWidth: field.getBoundingClientRect().width });
    };

    const pick = (code: string) => {
      current = code;
      if (options.recentKey) pushRecentLang(options.recentKey, code);
      paintButton();
      // 先收浮层再回调：记忆库的 onChange 会整块重建工具条，锚点在那之后就没了。
      close();
      options.onChange(code);
    };

    /** 列表最多这么高（.lang-list 的 CSS 上限，这里要按它算行边界）。 */
    const LIST_MAX_HEIGHT = 264;
    /** .lang-list 的内边距，算最后一行的下边界时要把它加回去。 */
    const LIST_PADDING = 5;

    /** 把列表高度收到某一行的下边界上。
     *
     *  写成一个固定的 264px 时，行高（33px 上下浮动，还夹着「最近使用」这类分组标题）
     *  除不尽，最底下那一行永远被横切一刀，只露出半个字——那不像「下面还有内容」，
     *  像字没渲染完。改成量出每一行的实际下边界，取不超过上限的那一个。 */
    const snapListHeight = () => {
      list.style.maxHeight = "";
      if (list.scrollHeight <= LIST_MAX_HEIGHT) return;
      let height = LIST_MAX_HEIGHT;
      for (const child of Array.from(list.children) as HTMLElement[]) {
        const bottom = child.offsetTop - list.offsetTop + child.offsetHeight + LIST_PADDING;
        if (bottom > LIST_MAX_HEIGHT) break;
        height = bottom;
      }
      list.style.maxHeight = `${height}px`;
    };

    const renderList = () => {
      const query = filtering ? input.value.trim() : "";
      clearElement(list);

      const pool = options.options.filter((item) => languageMatches(item, query));
      // 有查询词时不再分组：用户已经在定向找某一门语言，「最近使用」只会把结果切碎。
      const recentCodes = options.recentKey && !query ? readRecentLangs(options.recentKey) : [];
      const recent = pool.filter((item) => recentCodes.includes(item.code));
      const rest = pool.filter((item) => !recent.includes(item));

      const appendItem = (item: LanguageOption) => {
        const row = el("div", { className: "lang-item" });
        row.setAttribute("role", "option");
        row.dataset.code = item.code;
        row.setAttribute("aria-selected", item.code === current ? "true" : "false");
        const name = el("span", { className: "nm" });
        appendMarkedText(name, tx(item.display_name), query);
        row.append(name);
        // builtin === false 就是设置页加的自定义目标语言；「自动识别」虽然也不是内置
        // 语种，但它是选择器的固有项，不该顶着「自定义」的黄标。
        if (item.builtin === false && item.code !== AUTO_LANG_CODE) {
          row.append(el("span", { className: "tag", text: t("自定义") }));
        }
        row.append(el("span", { className: "cd", text: item.code === AUTO_LANG_CODE ? "" : item.code }));
        row.addEventListener("click", () => pick(item.code));
        list.append(row);
      };

      if (!pool.length) {
        const empty = el("div", { className: "lang-empty" });
        // 「一个都没搜到」和「目录压根没加载出来」是两码事。后者要是也说「换个说法试试」，
        // 等于让用户去调整搜索词来修一个后端没返回数据的故障——怎么试都不会有结果。
        if (!options.options.length) {
          empty.append(el("b", { text: t("无法加载语言列表") }));
          empty.append(
            document.createTextNode(t("这并非搜索词的问题，通常是程序刚启动、尚未就绪，请稍候几秒后点击「重试」。")),
          );
          if (options.onReload) {
            const retry = el("button", { className: "lang-retry", text: t("重试") });
            retry.type = "button";
            retry.addEventListener("click", () => {
              // 先收浮层：重试会重建整片界面，锚点在那之后就没了（同 pick() 的顺序）。
              close();
              options.onReload?.();
            });
            empty.append(retry);
          }
        } else {
          empty.append(el("b", { text: t("没有匹配的语言") }));
          empty.append(document.createTextNode(t("请尝试其他关键词，可按中文名、英文名或语言代码搜索。")));
        }
        list.append(empty);
      } else {
        if (recent.length) {
          list.append(el("div", { className: "lang-group", text: t("最近使用") }));
          recent.forEach(appendItem);
          list.append(el("div", { className: "lang-group", text: t("全部语言") }));
        }
        rest.forEach(appendItem);
      }

      countLabel.textContent = t("共 {0} 项", fmtNum(pool.length));
      snapListHeight();
      // 条目数变了高度就变了，重算一次位置，否则贴着视口底部时会溢出。
      place();
      // 刚展开时高亮当前那一门（回车就是「不改」）；筛选时高亮第一条（回车 = 要搜到的这个）。
      const rows = items();
      const cur = filtering ? rows[0] : rows.find((row) => row.dataset.code === current);
      if (cur) {
        cur.classList.add("cur");
        cur.scrollIntoView({ block: "nearest" });
      }
    };

    const items = () => Array.from(list.querySelectorAll<HTMLElement>(".lang-item"));

    /** Tab、点到别处：打的字能确定是哪一门语言就选它，否则还原。 */
    const commit = () => {
      const typed = input.value.trim().toLowerCase();
      if (filtering && typed) {
        const exact = options.options.find(
          (item) => item.code.toLowerCase() === typed || tx(item.display_name).toLowerCase() === typed || item.display_name.toLowerCase() === typed,
        );
        const candidates = options.options.filter((item) => languageMatches(item, typed));
        const chosen = exact ?? (candidates.length === 1 ? candidates[0] : undefined);
        if (chosen) {
          if (chosen.code === current) close();
          else pick(chosen.code);
          return;
        }
      }
      close();
    };

    const onKey = (event: KeyboardEvent) => {
      const rows = items();
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (!rows.length) return;
        let index = rows.findIndex((row) => row.classList.contains("cur"));
        if (index < 0) index = event.key === "ArrowDown" ? -1 : 0;
        index = (index + (event.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length;
        rows.forEach((row) => row.classList.remove("cur"));
        rows[index].classList.add("cur");
        rows[index].scrollIntoView({ block: "nearest" });
      } else if (event.key === "Enter") {
        event.preventDefault();
        // 没按过方向键就直接回车 = 取第一条，等于「搜到什么就要什么」。
        const chosen = rows.find((row) => row.classList.contains("cur")) ?? rows[0];
        if (chosen?.dataset.code) pick(chosen.dataset.code);
      } else if (event.key === "Escape") {
        // 只收起浮层、还原文字；不让 Esc 继续冒泡去关掉外面的弹窗。
        event.preventDefault();
        event.stopPropagation();
        close();
      } else if (event.key === "Tab") {
        commit();
      }
    };

    popover = { close, render: renderList, commit, key: onKey };
    renderList();
    document.addEventListener("pointerdown", onOutside, true);
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", close);
  };

  armFreshTyping(input);
  input.addEventListener("focus", () => openPopover());
  // 再点一次框收起浮层，规则同 createDropdown。
  let openAtPress = false;
  input.addEventListener("pointerdown", () => {
    openAtPress = Boolean(popover);
  });
  input.addEventListener("click", () => {
    if (!popover) openPopover();
    else if (openAtPress && !filtering) popover.close();
    openAtPress = false;
  });
  input.addEventListener("blur", () => {
    deferBlurCommit(input, () => popover?.commit(), () => popover?.close());
  });
  input.addEventListener("input", () => {
    filtering = true;
    openPopover();
  });
  input.addEventListener("keydown", (event) => {
    if (popover) {
      popover.key(event);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Enter") {
      event.preventDefault();
      openPopover();
    }
  });
  // 按下箭头时别让输入框失焦（同 createDropdown 的箭头）。
  caret.addEventListener("pointerdown", (event) => event.preventDefault());
  caret.addEventListener("click", () => {
    if (popover) {
      popover.close();
      return;
    }
    if (document.activeElement === input) openPopover();
    else input.focus();
  });
  field.addEventListener("pointerdown", (event) => {
    if (event.target === field) {
      event.preventDefault();
      // 点框里空白处等同点输入框：开着就收起，关着就展开。
      if (popover) popover.close();
      else if (document.activeElement === input) openPopover();
      else input.focus();
    }
  });

  return {
    root,
    getValue: () => current,
    setValue: (code: string) => {
      current = code;
      paintButton();
    },
  };
}

export interface LanguageFieldOptions extends LanguagePickerOptions {
  label: string;
}

export interface LanguageFieldHandle {
  root: HTMLDivElement;
  picker: LanguagePickerHandle;
}

/** .field > label + .lang.block：右栏「目标语言 / 源语言」那种带标题的一列。 */
export function createLanguageField(options: LanguageFieldOptions): LanguageFieldHandle {
  const picker = createLanguagePicker({
    ...options,
    className: options.className ? `block ${options.className}` : "block",
  });
  const root = createField(options.label, picker.root);
  return { root, picker };
}

// ---------------------------------------------------------------------------
// fold (collapsible group, 「本次任务」折叠组)
// ---------------------------------------------------------------------------

export interface FoldOptions {
  title: string;
  /** 标题右边的一句灰色小字（「实时」「3 项 · 已按常用场景设好」）。 */
  meta?: string;
  content: HTMLElement;
  open?: boolean;
  /** 用户点击开合时回调。开合状态是元素局部的，重建即丢；调用方想让它跨重绘粘住，靠这个回调把状态收走。 */
  onToggle?(open: boolean): void;
}

export interface FoldHandle {
  root: HTMLDivElement;
  setOpen(open: boolean): void;
}

/** .fold：带 chevron 的折叠分组，样张里「本次任务」用的样式。 */
export function createFold(options: FoldOptions): FoldHandle {
  const root = el("div", { className: "fold" });
  const header = el("div", { className: "fold-h" });
  header.append(document.createTextNode(options.title));
  if (options.meta) header.append(el("span", { className: "fold-meta", text: options.meta }));
  const chevron = icon("chev", { size: "sm" });
  header.append(chevron);
  const body = el("div", { className: "fold-b" });
  body.append(options.content);

  // 开合不做动画：行高过渡在 WKWebView 里每帧都要把整栏重排一遍，右栏控件多时一顿一顿的（2026-10 maple 实测）。
  let open = Boolean(options.open);
  const applyState = () => {
    root.classList.toggle("open", open);
    header.setAttribute("aria-expanded", String(open));
    chevron.style.transform = open ? "rotate(180deg)" : "";
    body.style.display = open ? "" : "none";
  };
  applyState();

  header.setAttribute("role", "button");
  header.tabIndex = 0;
  const toggle = () => {
    open = !open;
    applyState();
    // 只在用户点开时淡入；整块重画（setOpen、重建）不播。
    if (open) fadeIn(body);
    options.onToggle?.(open);
  };
  header.addEventListener("click", toggle);
  header.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    toggle();
  });

  root.append(header, body);
  return { root, setOpen: (next: boolean) => { open = next; applyState(); } };
}

// ---------------------------------------------------------------------------
// segmented control（分段控件：双语对照 / 仅译文、源文件旁 / 自定义）
// ---------------------------------------------------------------------------

export interface SegmentedOption {
  value: string;
  label: string;
}

export interface SegmentedOptions {
  options: SegmentedOption[];
  value: string;
  disabled?: boolean;
  ariaLabel?: string;
  onChange?: (value: string) => void;
  /** 点了以后整页会重画、换成一个新控件的（设置页大多如此）：给个稳定的名字，新控件接着把滑块滑完，
   *  不会在重画那一刻跳到终点。 */
  motionKey?: string;
  /** 每行放几个，放不下一行的（四个选项挤在窄栏里）排成几行几列，滑块在格子间移动。不给就是一行。 */
  columns?: number;
  /** 切换的是整块内容（页签），不是一个选项：读屏按页签念，方向键在页签之间移动。 */
  tabs?: boolean;
}

// 滑块正在滑的那一段，按 motionKey 记：重画出来的新控件读到它就从同一时刻接着播。
const segSlides = new Map<string, { from: number; to: number; count: number; started: number }>();

/** .seg：两三个互斥选项排成一条，白色滑块（.thumb）滑到选中项下面。 */
export function createSegmented(options: SegmentedOptions): HTMLDivElement {
  const count = Math.max(1, options.options.length);
  const columns = Math.min(count, Math.max(1, Math.floor(options.columns ?? count)));
  const root = el("div", { className: `seg n${options.options.length}${columns < count ? " grid" : ""}` });
  root.style.setProperty("--seg-n", String(count));
  if (columns < count) {
    root.style.setProperty("--seg-cols", String(columns));
    root.style.setProperty("--seg-rows", String(Math.ceil(count / columns)));
  }
  // 第 i 项在第几行第几列：滑块按自身宽高平移，格子等宽等高，所以列号、行号乘 100% 正好落到那一格。
  // 页签各有各的宽度，还可能换行：滑块照着那一格量出来的位置放（.thumb 自己已经离边 3px）。
  const at = (i: number) => options.tabs
    ? `translate(${(buttons[i]?.offsetLeft ?? 3) - 3}px, ${(buttons[i]?.offsetTop ?? 3) - 3}px)`
    : `translate(${(i % columns) * 100}%, ${Math.floor(i / columns) * 100}%)`;
  root.setAttribute("role", options.tabs ? "tablist" : "radiogroup");
  if (options.ariaLabel) root.setAttribute("aria-label", options.ariaLabel);
  const thumb = el("span", { className: "thumb" });
  thumb.setAttribute("aria-hidden", "true");
  root.append(thumb);
  const fitThumb = (i: number) => {
    thumb.style.width = `${buttons[i]?.offsetWidth ?? 0}px`;
    thumb.style.height = `${buttons[i]?.offsetHeight ?? 0}px`;
  };
  let current = options.value;
  const buttons = options.options.map((option) => {
    const button = el("button", { text: option.label });
    button.type = "button";
    button.setAttribute("role", options.tabs ? "tab" : "radio");
    button.disabled = Boolean(options.disabled);
    button.addEventListener("click", () => {
      if (option.value === current) return;
      const from = indexOf(current);
      current = option.value;
      // 先记下这一段再通知：onChange 里常常同步重画，新控件创建时就要读到它。
      if (options.motionKey) segSlides.set(options.motionKey, { from, to: indexOf(current), count: options.options.length, started: performance.now() });
      paint(from, 0);
      options.onChange?.(option.value);
    });
    root.append(button);
    return button;
  });
  // 位移用 Web Animations 播：换主题时 app.css 的 .color-fade 会临时把所有 CSS 过渡改成只管颜色，
  // 靠 .thumb 的 CSS 过渡滑块就会直接跳过去。
  const paint = (from?: number, elapsed = 0) => {
    const index = indexOf(current);
    // 选中的字加粗会变宽：先标好选中，再量位置。
    buttons.forEach((button, i) => {
      button.classList.toggle("on", i === index);
      button.setAttribute(options.tabs ? "aria-selected" : "aria-checked", String(i === index));
      if (options.tabs) button.tabIndex = i === index ? 0 : -1;
    });
    const to = at(index);
    thumb.style.transform = to;
    if (options.tabs) fitThumb(index);
    if (from !== undefined && from !== index && motionAllowed()) {
      const slide = thumb.animate([{ transform: at(from) }, { transform: to }], { duration: T_BASE, easing: EASE_SNAP });
      slide.currentTime = elapsed;
    }
  };
  if (options.tabs) {
    if (options.motionKey) {
      // 整块重画会把正有焦点的页签换掉：新画的接着拿焦点，方向键才能一直按下去。
      const key = options.motionKey;
      root.dataset.tabs = key;
      if (document.activeElement?.closest<HTMLElement>("[data-tabs]")?.dataset.tabs === key) {
        queueMicrotask(() => {
          if (root.isConnected && (!document.activeElement || document.activeElement === document.body)) buttons[indexOf(current)]?.focus({ preventScroll: true });
        });
      }
    }
    // ←/→ 移到哪个就选中哪个，Home/End 到两头。
    root.addEventListener("keydown", (event) => {
      const index = indexOf(current);
      const last = buttons.length - 1;
      const next = event.key === "ArrowRight" ? (index === last ? 0 : index + 1)
        : event.key === "ArrowLeft" ? (index === 0 ? last : index - 1)
          : event.key === "Home" ? 0 : event.key === "End" ? last : -1;
      if (next < 0) return;
      event.preventDefault();
      buttons[next].focus();
      buttons[next].click();
    });
  }
  const slide = options.motionKey ? segSlides.get(options.motionKey) : undefined;
  const elapsed = slide ? performance.now() - slide.started : Infinity;
  const resume = () => {
    if (slide && elapsed < T_BASE && slide.to === indexOf(current) && slide.count === options.options.length) paint(slide.from, elapsed);
    else paint();
  };
  if (options.tabs && typeof ResizeObserver === "function") {
    // 放进页面、排好版才量得到每格的位置；窗口变窄换了行也跟着重放。第一次之前先标好选中的是哪个。
    paint();
    let placed = false;
    new ResizeObserver(() => {
      if (placed) paint();
      else resume();
      placed = true;
    }).observe(root);
  } else resume();
  return root;

  function indexOf(value: string): number {
    return Math.max(0, options.options.findIndex((option) => option.value === value));
  }
}

// ---------------------------------------------------------------------------
// progress bar
// ---------------------------------------------------------------------------

export interface ProgressBarOptions {
  percent: number;
  tone?: "accent" | "warn";
}

export interface ProgressBarHandle {
  root: HTMLDivElement;
  setPercent(percent: number): void;
}

/** .bar > i：细进度条，用于运行中卡片与任务中心卡片。 */
export function createProgressBar(options: ProgressBarOptions): ProgressBarHandle {
  const root = el("div", { className: "bar" });
  const fill = el("i");
  if (options.tone === "warn") {
    fill.style.background = "linear-gradient(90deg,var(--warn),#e8a33d)";
  }
  root.append(fill);
  const setPercent = (percent: number) => {
    fill.style.width = `${Math.max(0, Math.min(100, percent))}%`;
  };
  setPercent(options.percent);
  return { root, setPercent };
}

// ---------------------------------------------------------------------------
// banner (完成横幅)
// ---------------------------------------------------------------------------

export interface BannerOptions {
  title: string;
  subtitle?: string;
  icon?: IconName;
  /** 结果口气：绿（全部产出）/ 橙（有事要说）/ 红（没能产出）。默认绿。 */
  tone?: "ok" | "warn" | "fail";
  actions?: HTMLElement[];
  onClose?: () => void;
}

/** .banner：任务终态摘要横幅（样张屏⑤）。 */
export function createBanner(options: BannerOptions): HTMLDivElement {
  // res-warn / res-err 是结果横幅自己的配色类。不复用 .banner.warn——那是扫描说明
  // 横幅的一整套布局（图标 + .tx 正文，顶部对齐），套到这里会把标题和按钮排乱。
  const toneClass = options.tone === "fail" ? " res-err" : options.tone === "warn" ? " res-warn" : "";
  const banner = el("div", { className: `banner${toneClass}` });
  const bi = el("div", { className: "bi" });
  bi.append(icon(options.icon ?? "check"));
  banner.append(bi);

  // min-width:0 + 长串可断行：副标题里带的是输出目录的绝对路径，不给它断行的余地
  // 时整条横幅会被撑宽，右侧「打开输出目录」被挤出可视区域。
  const copy = el("div", { className: "copy" });
  copy.append(el("b", { text: options.title }));
  if (options.subtitle) {
    copy.append(el("div", { className: "sub", text: options.subtitle }));
  }
  banner.append(copy);

  const acts = el("div", { className: "acts" });
  for (const action of options.actions ?? []) {
    acts.append(action);
  }
  if (options.onClose) {
    const closeBtn = createButton({ label: "✕", size: "mini" });
    closeBtn.style.border = "0";
    closeBtn.style.color = "var(--ink-3)";
    closeBtn.addEventListener("click", options.onClose);
    acts.append(closeBtn);
  }
  banner.append(acts);
  // 第一次出现时淡入；同一条横幅跟着页面重画时不重播。
  appearOnce(banner, `banner:${options.title}`, `${options.tone ?? "ok"}|${options.subtitle ?? ""}`);
  return banner;
}

// ---------------------------------------------------------------------------
// empty state
// ---------------------------------------------------------------------------

export interface EmptyStateOptions {
  title: string;
  description?: string;
  icon?: IconName;
}

/** .empty：任务清单 / 工作区的空态占位，也用作视图 stub 的「建设中」内容。 */
export function createEmptyState(options: EmptyStateOptions): HTMLDivElement {
  const empty = el("div", { className: "empty" });
  if (options.icon) {
    const iconEl = icon(options.icon, { size: "lg" });
    iconEl.style.width = "40px";
    iconEl.style.height = "40px";
    iconEl.style.color = "var(--ink-3)";
    empty.append(iconEl);
  }
  empty.append(el("b", { text: options.title }));
  if (options.description) {
    empty.append(el("p", { text: options.description }));
  }
  return empty;
}

// ---------------------------------------------------------------------------
// modal（含危险操作红头样式）
// ---------------------------------------------------------------------------

export type ModalTone = "warn" | "danger" | "tint" | "ok";

export interface ModalAction {
  label: string;
  variant?: ButtonVariant;
  /** 点击后是否保留模态打开（例如需要等待异步请求）。默认点击后自动关闭。 */
  keepOpen?: boolean;
  /**
   * 按 Esc 等于点这个按钮（「什么都不做、关掉弹窗」的那个）。不写时，第一个按钮是「取消」
   * 「关闭」「知道了」就算它；别的叫法（如「继续执行」）要自己标上。没有这样的按钮，Esc 不起作用。
   */
  dismiss?: boolean;
  onClick?: () => void | Promise<void>;
}

export interface ModalConfirmInput {
  /** 输入框占位符，通常就是要求输入的确认词，例如 "RESET"。 */
  placeholder: string;
  /** 只有输入值等于这个字符串时，被 gate 的按钮才会启用。 */
  matchValue: string;
}

export interface ModalOptions {
  /** warn = 黄色警示图标；danger = 红色不可逆操作图标；tint = 中性信息；ok = 绿色完成态。 */
  tone: ModalTone;
  icon: IconName;
  /** 标题上方的一行小字，标出触发来源（例如「设置 · 数据与维护 · 完整本地重置」）。 */
  sourceLabel?: string;
  title: string;
  /** 依次渲染为若干个 <p>（字符串项）或原样插入（元素项，例如 <dl class="kv"> / <ul>）。 */
  body: (string | HTMLElement)[];
  /**
   * 危险操作的输入确认（对应样张「完整本地重置」的 RESET 输入框）。
   * 提供时，actions 数组里最后一个按钮会被 gate，直到输入匹配。
   */
  confirmInput?: ModalConfirmInput;
  actions: ModalAction[];
  /** 内容较多（kv 表格 + 列表）时用更宽的模态，对应样张里的 .modal.wide。 */
  wide?: boolean;
}

export interface ModalHandle {
  element: HTMLDivElement;
  close(): void;
}

/** 打开一个 .overlay > .modal，立即 append 到 document.body。 */
export function openModal(options: ModalOptions): ModalHandle {
  const overlay = el("div", { className: "overlay" });
  const modal = el("div", { className: options.wide ? "modal wide" : "modal" });
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.tabIndex = -1;
  // 弹窗打开前焦点在哪（通常是打开它的那个按钮），关掉后还回去。
  const opener = document.activeElement as HTMLElement | null;

  const mi = el("div", { className: `mi ${options.tone === "danger" ? "dgr" : options.tone}` });
  mi.append(icon(options.icon));
  modal.append(mi);

  // 来源标签是标题上方的一行小字，在弹窗里面——以前浮在弹窗上沿外面，像另一个控件。
  if (options.sourceLabel) {
    modal.append(el("span", { className: "mlabel", text: options.sourceLabel }));
  }

  modal.append(el("h3", { text: options.title }));

  // 正文单独包一层并且只让它滚动：扫描报告这种正文能有几十条，直接铺在 .modal 里
  // 会把整个弹窗撑得比窗口还高，标题和「关闭」按钮一起被挤到视口外——看上去就是卡死。
  const bodyWrap = el("div", { className: "mbody" });
  for (const item of options.body) {
    const p = el("p");
    if (typeof item === "string") {
      p.textContent = item;
    } else {
      p.append(item);
    }
    bodyWrap.append(p);
  }
  modal.append(bodyWrap);

  let closed = false;
  const close = () => {
    // 主按钮还在等结果时用户已经按 Esc 或「取消」关掉了：结果回来再关一次什么都不做。
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKey);
    const hadFocus = overlay.contains(document.activeElement);
    leaveAndRemove(overlay, "modal", { inner: modal });
    // 焦点还在弹窗里才还回去；按钮的回调已经把焦点放到别处（比如新开的弹窗）时不抢。
    if (hadFocus && opener?.isConnected) opener.focus?.();
  };

  const actionButtons: HTMLButtonElement[] = [];
  const actsRow = el("div", { className: "macts" });

  let confirmInputEl: HTMLInputElement | null = null;
  if (options.confirmInput) {
    const hint = el("p", { text: t("输入以确认：") });
    hint.style.fontSize = "12.5px";
    modal.append(hint);
    confirmInputEl = el("input", { attrs: { type: "text" } });
    confirmInputEl.placeholder = options.confirmInput.placeholder;
    modal.append(confirmInputEl);
  }

  options.actions.forEach((action, index) => {
    // 回调要等结果（删除、保存、导入）时按钮转圈锁住，连点、连按回车都只执行一次。
    // 同步的回调在同一轮里就结束，画面上看不到转圈。
    const button = createBusyButton({
      label: action.label,
      busyLabel: action.label,
      variant: action.variant,
      // 回调里抛出的异常必须在这里落地。之前是裸 `await action.onClick()`，回调一抛错
      // （典型是后端 409，例如删除固定词条）就变成 unhandled rejection：close() 不执行、
      // 没有任何提示，用户点了「确认」什么都不发生，只能以为界面卡死。
      // 失败一律保持弹窗打开——用户看得见错误原因，也能改完再点一次。
      // 注意：各视图里自己 try/catch 并 showToast 的回调不会走到这里（它们不 rethrow），
      // 不会出现双份 toast。
      onClick: async () => {
        try {
          await action.onClick?.();
        } catch (error) {
          showToast({ message: error instanceof Error ? error.message : String(error), error: true });
          return;
        }
        if (!action.keepOpen) {
          close();
        }
      },
    });
    const isLast = index === options.actions.length - 1;
    if (isLast && options.confirmInput) {
      button.disabled = true;
    }
    actionButtons.push(button);
    actsRow.append(button);
  });

  if (confirmInputEl && options.confirmInput) {
    const matchValue = options.confirmInput.matchValue;
    const gatedButton = actionButtons[actionButtons.length - 1];
    confirmInputEl.addEventListener("input", () => {
      gatedButton.disabled = confirmInputEl!.value !== matchValue;
    });
  }

  modal.append(actsRow);
  overlay.append(modal);
  document.body.append(overlay);

  // 焦点移进弹窗。以前焦点留在后面那个按钮上：用键盘时再按一次回车，同一个弹窗会再叠出一个，
  // Tab 也会走到被遮住的页面上去。放在弹窗本身而不是某个按钮上，回车不会误触任何操作。
  (confirmInputEl ?? modal).focus();

  // Esc = 点「什么都不做」的那个按钮。只有最上面一层弹窗响应；下拉框自己收起时已拦住 Esc。
  const plainDismiss = [t("取消"), t("关闭"), t("知道了")];
  const dismissIndex = options.actions.findIndex((action, index) =>
    action.dismiss ?? (index === 0 && (!action.variant || action.variant === "default") && !action.keepOpen && plainDismiss.includes(action.label)));
  function onKey(event: KeyboardEvent): void {
    if (!overlay.isConnected) {
      // 调用方没走 close()、直接把弹窗摘掉了。
      document.removeEventListener("keydown", onKey);
      return;
    }
    if (event.key !== "Escape" || event.defaultPrevented) return;
    // 正在退场的弹窗不算：它 140ms 后就没了，挡住下面那层的 Esc 不对。
    const overlays = document.querySelectorAll(`.overlay${NOT_LEAVING}`);
    if (overlays[overlays.length - 1] !== overlay) return;
    const button = actionButtons[dismissIndex];
    if (!button || button.disabled) return;
    event.preventDefault();
    button.click();
  }
  document.addEventListener("keydown", onKey);

  return { element: modal, close };
}

// ---------------------------------------------------------------------------
// toast
// ---------------------------------------------------------------------------

export interface ToastAction {
  label: string;
  /** 按钮后面显示的快捷键（platform.ts 的 shortcutLabel、ariaKeyShortcut）；按键由调用方监听。 */
  shortcut?: string;
  ariaShortcut?: string;
  onClick: () => void;
}

export interface ToastOptions {
  message: string;
  error?: boolean;
  /** 毫秒，默认 3200；带行内操作时默认 6000，让人来得及点。 */
  duration?: number;
  /** 提示条里的行内操作（例如「撤销」）；点过之后提示条立即收起。 */
  action?: ToastAction;
}

/**
 * 顶栏中间的一次性提示条，超时后自动移除（位置见 app.css 的 .ts-toast）。
 *
 * 放进外壳的提示栈（shell.ts 的 .toast-stack），而不是直接扔 document.body：更新卡片
 * 也停在顶部居中，两者各自 fixed 定位就会重叠。栈还没建好时（启动早期）退回 body，
 * 位置略偏但不会把提示吞掉。这里用 DOM 查找而不是 import shell.ts —— shell.ts 反过来
 * 依赖本模块，互相 import 会成环。
 */
/** 返回弹出的提示元素：调用方需要时可以提前收掉它（例如离开页面时收掉这一页自己的提示）。 */
export function showToast(options: ToastOptions): HTMLElement {
  const toast = el("div", { className: options.error ? "toast error" : "toast" });
  if (options.action) {
    toast.classList.add("with-act");
    const text = el("span", { className: "toast-text", text: options.message });
    const action = el("button", { className: "toast-act", text: options.action.label });
    action.type = "button";
    if (options.action.shortcut) action.append(el("kbd", { text: options.action.shortcut }));
    if (options.action.ariaShortcut) action.setAttribute("aria-keyshortcuts", options.action.ariaShortcut);
    action.addEventListener("click", () => {
      dismissToast(toast);
      options.action?.onClick();
    });
    toast.append(text, action);
  } else {
    toast.textContent = options.message;
  }
  (document.querySelector(".toast-stack .ts-toast") ?? document.body).append(toast);
  window.setTimeout(() => {
    dismissToast(toast);
  }, options.duration ?? (options.action ? 6000 : 3200));
  return toast;
}

/** 收起一条提示条：往上淡出，下面的提示条平滑补位。提前收掉 showToast 返回的元素也用它。 */
export function dismissToast(toast: HTMLElement): void {
  leaveAndRemove(toast, "toast", { reflow: true });
}
