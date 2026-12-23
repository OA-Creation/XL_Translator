// V9 应用入口 —— 注入图标 sprite、挂载外壳、注册顶层视图、初始化主题、默认进入 Excel。

// 必须最先导入：纯浏览器 dev 走查时垫掉 Tauri IPC（生产构建整体剔除）。
import "./dev-tauri-shim";

import "./styles/tokens.css";
import "./styles/palettes.css";
import "./styles/app.css";
import "./styles/latin-locale.css";

import { installLoopingAnimationSync, installReducedMotionSync, withColorFade } from "./motion";
import { injectIconSprite } from "./icons";
import { mountShell, relocalizeShell } from "./shell";
import { applyWindowChromeAttr } from "./window-chrome";
import { mountRouter, navigate, onNavigate, registerView, registerViewAlias, remountCurrentView } from "./router";
import { isTauri } from "@tauri-apps/api/core";
import { dispatchPaths } from "./drop-dispatch";
import { dragEnded, dragOverAt, installDropGlow, resetDropGlow } from "./drop-glow";
import { checkFirstLaunch } from "./quickstart";
import { initGuides } from "./guide";
import { refreshModelPill } from "./model-pill";
import { runBackgroundUpdateCheck, startPeriodicUpdateCheck } from "./update-controller";
import { mountUpdateToast } from "./update-toast";
import { checkPluginUpdates } from "./plugin-update-toast";
import { ApiClient } from "./api-client";
import { isExtSurface, loadSurfaceDescriptors, refreshTranslateSideItems } from "./surface-descriptors";
import type { SurfaceDescriptor } from "./api-client";
import { currentLocale, ensureLocaleReady, isLocale, localeTag, onLocaleChange, setLocale, storeLocale } from "./i18n";
import { installCmdk } from "./cmdk";
import { installTextFit } from "./text-fit";
import { installWordWrap } from "./word-wrap";
import { isMac, isWindows } from "./platform";

import * as homeView from "./views/home";
import * as excelView from "./views/excel";
import { applyPalettes, initPalettes, palettesFromAppearance, storePalettes } from "./palette";
import * as wordView from "./views/word";
import * as pdfView from "./views/pdf";
import * as cadView from "./views/cad";
import * as tasksView from "./views/tasks";
import * as libraryView from "./views/library";
import * as rulesView from "./views/rules";
import { loadRules } from "./user-rules";
import * as settingsView from "./views/settings";
import * as helpView from "./views/help";
import * as feedbackView from "./views/feedback";
import { extensionView } from "./views/extension";
import * as extensionsHubView from "./views/extensions-hub";

const THEME_STORAGE_KEY = "translator.theme";
type ThemePreference = "light" | "dark" | "system";

function resolveTheme(preference: ThemePreference): "light" | "dark" {
  if (preference === "system") {
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  return preference;
}

function readStoredThemePreference(): ThemePreference {
  const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
  return stored === "light" || stored === "dark" || stored === "system" ? stored : "light";
}

function applyTheme(preference: ThemePreference): void {
  document.documentElement.dataset.theme = resolveTheme(preference);
}

/**
 * 主题初始化：读取本地缓存的偏好（浅色 / 深色 / 跟随系统，没有缓存时按默认的浅色）和浅色、深色
 * 各自的配色方案（没有缓存时按默认的流光），并在跟随系统时监听
 * 系统主题变化实时刷新。设置页的「外观与语言」子页后续应在写入后端设置的同时
 * 同步写回 localStorage(THEME_STORAGE_KEY)，保证下次启动前的首屏渲染不用等后端。
 */
function initTheme(): void {
  // 深色主题的字重按平台的字体各调一档（tokens.css 的 --fw-*）。
  document.documentElement.dataset.os = isMac() ? "mac" : isWindows() ? "win" : "other";
  applyTheme(readStoredThemePreference());
  settingsView.applyStoredMotionPreference();
  initPalettes();
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (readStoredThemePreference() === "system") {
      withColorFade(() => applyTheme("system"));
    }
  });
}

/**
 * 启动时按后端设置对齐主题和界面语言。localStorage 只是首屏缓存，后端
 * settings.appearance 才是权威值（重置设置、换了 WebView 数据目录都会让两者不一致）。
 * 语言不一致时原地换语言（setLocale），和在设置页切换走同一条路，不重新加载。
 */
async function syncAppearanceFromBackend(): Promise<void> {
  const client = new ApiClient();
  await client.connect();
  const settings = await client.request<{ appearance?: { theme?: unknown; palette_light?: unknown; palette_dark?: unknown; ui_language?: unknown } }>("/api/settings");
  const appearance = settings.appearance ?? {};
  const theme = appearance.theme;
  if (theme === "light" || theme === "dark" || theme === "system") {
    window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    applyTheme(theme);
  }
  const palettes = palettesFromAppearance(appearance);
  storePalettes(palettes);
  applyPalettes(palettes);
  const language = appearance.ui_language;
  if (isLocale(language) && language !== currentLocale()) {
    storeLocale(language);
    void setLocale(language);
  }
}

/**
 * 侧栏「翻译」组：描述符到了之后给每个运行时注册的类型（格式扩展，键为 `ext:<id>`）注册
 * 一个工作区视图（隐藏的也注册，任务中心「打开工作区」靠它），再按「扩展」页的设置
 * 重排整组（内置四种也能隐藏、调序）。描述符拉不到时只按设置排内置四种。
 */
async function mountTranslationTypes(): Promise<void> {
  const client = new ApiClient();
  await client.connect();
  const settingsRequest = client.request<Record<string, unknown>>("/api/settings");
  settingsRequest.catch(() => undefined); // 读不到设置也要先把扩展的页面注册上
  const items = await loadSurfaceDescriptors().catch((): SurfaceDescriptor[] => []);
  for (const item of items) {
    if (!item.builtin && isExtSurface(item.key)) registerView(item.key, extensionView(item.key));
  }
  refreshTranslateSideItems(await settingsRequest);
}

/**
 * 文件拖进窗口：Tauri 的 onDragDropEvent 全局听一次，拖动经过投放区时点亮边光，松手后按当前页分配
 * （drop-dispatch.ts）。浏览器开发态没有 Tauri 拖放，用 DOM 的 drop 事件，只拿得到文件名；
 * 走查时可以在 dataTransfer 的 text/plain 里放本机绝对路径（每行一个）。
 */
async function installFileDrop(): Promise<void> {
  installDropGlow();
  onNavigate(() => resetDropGlow());
  if (isTauri()) {
    const { getCurrentWebview } = await import("@tauri-apps/api/webview");
    await getCurrentWebview().onDragDropEvent((event) => {
      const payload = event.payload;
      if (payload.type === "enter" || payload.type === "over") {
        // 事件给的是物理像素，换成 CSS 像素再找落在哪个投放区。
        const ratio = window.devicePixelRatio || 1;
        dragOverAt(payload.position.x / ratio, payload.position.y / ratio);
      } else if (payload.type === "drop") {
        dragEnded();
        void dispatchPaths(payload.paths, { append: true });
      } else {
        dragEnded();
      }
    }).catch(() => undefined);
    return;
  }
  if (!import.meta.env.DEV) return;
  document.addEventListener("dragover", (event) => event.preventDefault());
  document.addEventListener("drop", (event) => {
    event.preventDefault();
    const data = event.dataTransfer;
    if (!data) return;
    const typed = data.getData("text/plain").split(/\r?\n/).map((line) => line.trim()).filter((line) => /^(\/|[A-Za-z]:[\\/]|~)/.test(line));
    const names = Array.from(data.files ?? []).map((file) => file.name);
    void dispatchPaths(typed.length ? typed : names, { append: true });
  });
}

/**
 * 换界面语言后原地重画：侧栏改文字，当前页按新语言重新挂载并停在原处，
 * 滚动位置也还原。不重新加载页面，所以没有白屏闪烁，也不会跳回 Excel 页。
 */
function relocalizeInPlace(content: HTMLElement): void {
  const scrolled = scrollPositions(content);
  relocalizeShell();
  remountCurrentView();
  void refreshModelPill();
  restoreScrollPositions(content, scrolled);
}

// 滚动的往往是页面里面的一块（例如设置页的 .set-body），按「类名 + 第几个」记下来。
function scrollKey(el: Element, content: HTMLElement): string {
  const same = [...content.querySelectorAll(el.tagName)].filter((other) => other.className === el.className);
  return `${el.tagName}.${el.className}#${same.indexOf(el)}`;
}

function scrollPositions(content: HTMLElement): Map<string, number> {
  const positions = new Map<string, number>();
  if (content.scrollTop > 0) positions.set("", content.scrollTop);
  for (const el of content.querySelectorAll("*")) {
    if (el.scrollTop > 0) positions.set(scrollKey(el, content), el.scrollTop);
  }
  return positions;
}

// 有的页面挂载后才异步画出内容（设置页要先读设置），内容够高之前设不上，
// 每帧试一次，最多一秒。
function restoreScrollPositions(content: HTMLElement, positions: Map<string, number>): void {
  if (positions.size === 0) return;
  const pending = new Map(positions);
  const deadline = performance.now() + 1000;
  const attempt = (): void => {
    for (const [key, top] of pending) {
      const el = key === ""
        ? content
        : [...content.querySelectorAll("*")].find((candidate) => scrollKey(candidate, content) === key);
      if (!el) continue;
      el.scrollTop = top;
      if (Math.abs(el.scrollTop - top) < 2) pending.delete(key);
    }
    if (pending.size > 0 && performance.now() < deadline) requestAnimationFrame(attempt);
  };
  requestAnimationFrame(attempt);
}

async function reportFirstScreen(): Promise<void> {
  try {
    const client = new ApiClient();
    await client.connect();
    await client.request("/api/startup/first-screen", { method: "POST", body: JSON.stringify({}) });
  } catch {
    // 启动计时取不到就算了，不影响使用。
  }
}

function main(): void {
  document.documentElement.lang = localeTag();
  initTheme();
  injectIconSprite();
  installLoopingAnimationSync();
  installReducedMotionSync();
  installTextFit();
  installWordWrap();

  const root = document.querySelector<HTMLDivElement>("#app");
  if (!root) {
    throw new Error("#app root element not found.");
  }

  // 窗口顶部用哪种样子（Mac 红绿灯嵌进侧栏 / Windows 自绘按钮），要在挂外壳前定下来。
  applyWindowChromeAttr();
  const shell = mountShell(root);
  mountRouter(shell.contentContainer);
  onLocaleChange(() => {
    relocalizeInPlace(shell.contentContainer);
  });
  // 顶部的更新提示卡片。挂载时什么都不画，等到有话说（发现新版、或用户手动检查）才出现。
  mountUpdateToast();

  // 整模块注册：视图文件导出 mount（必需）与 unmount（可选，清理 SSE/定时器），
  // 这里原样接线，视图新增 unmount 时无需回来改注册代码。
  registerView("home", homeView);
  registerView("excel", excelView);
  registerView("word", wordView);
  registerView("pdf", pdfView);
  registerView("cad", cadView);
  registerView("tasks", tasksView);
  registerView("library", libraryView);
  registerView("rules", rulesView);
  registerView("settings", settingsView);
  registerView("help", helpView);
  registerView("feedback", feedbackView);
  registerView("extensions", extensionsHubView);
  registerViewAlias("plugins", "extensions", { tab: "components" });
  registerViewAlias("mcp", "extensions", { tab: "agents" });

  // 各页顶栏「使用说明」跟着换页挂上，第一次进规则、记忆库、扩展页时自动弹（翻译页由 workspace.ts 弹）。
  initGuides();
  navigate("home");
  // 「我的规则」：内部开关打开时侧栏才显示这一项，翻译页右栏也据此显示条数。读不出时不显示。
  void loadRules().catch((error) => console.debug("user rules not loaded", error));
  // 启动三个时间点之三（另两个在引擎里记，见 core/startup_timing.py）：首页画完后告诉引擎一声，
  // 只写进 app.log，不显示。两帧之后才算真画到了屏幕上。
  window.requestAnimationFrame(() => window.requestAnimationFrame(() => void reportFirstScreen()));
  void installFileDrop();

  void syncAppearanceFromBackend().catch(() => undefined);

  // 板块类型描述符：拉一次放进内存，运行时注册的页面（格式扩展）靠它取名称和开关，
  // 并据此注册视图；侧栏「翻译」组按「扩展」页的设置重排。拉取失败也不影响启动。
  void mountTranslationTypes().catch(() => undefined);

  // 顶栏「当前模型」药丸：先按已保存的配置点亮一次，之后由设置页每次保存/测试后刷新。
  void refreshModelPill();

  // 设置页要的数据在启动安顿下来以后先读好，第一次进设置页也不用等（以后每次进都先按手上这份画，
  // 后台再刷新，见 settings.ts 的 bootstrap）。排在首屏和快速开始向导后面，失败了进页面时再读。
  window.setTimeout(() => settingsView.prefetchSettingsData(), 3000);

  // 首次启动检查（main.ts:3989 等价逻辑）：不阻塞首屏渲染，读取到
  // quick_start_completed === false 时自动弹出快速开始向导。
  void checkFirstLaunch().catch(() => undefined);

  // 启动后的后台更新检查，每次启动查一次（启动时没有时间节流，理由见 update-controller）。
  // 延后 8 秒是为了让首屏、sidecar 握手和快速开始向导先各就各位——这件事没有任何紧迫性。
  // 查到新版就在顶部弹一张提示卡片并点亮侧栏红点；没查到就一声不吭。
  // 「这次该不该提示」由后端判断（暂停提醒 / 忽略的版本 / 快速开始还没走完）。
  // 之后应用一直开着时，每隔几个小时再查一次（见 startPeriodicUpdateCheck）。
  window.setTimeout(() => {
    void runBackgroundUpdateCheck();
    startPeriodicUpdateCheck();
  }, 8000);
  // 一键安装的插件装着旧版（不是当前测过的那一版）时，顶部弹一张「可更新」卡片，点「更新」才更新
  // （maple 2026-12-12：弹提示，不静默更新）。排在软件更新检查之后，两张卡片不同时冒出来。
  window.setTimeout(() => void checkPluginUpdates(), 12000);
  installCmdk();
}

// 繁體中文界面先等转换表加载好，首屏直接是繁体。
void ensureLocaleReady().finally(main);
