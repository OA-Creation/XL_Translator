#!/usr/bin/env node
/**
 * 弹出层检查：全软件每个能弹出列表或菜单的框和按钮，点一下展开，再点一下必须收起。
 *
 * 为什么要有：12-04 maple 连着发现 CAD 页下拉框、「译文字体」、任务详情「更多」都是点开收不回。
 * 根因在三个共用件（ui/src/components.ts 的 createDropdown、createLanguagePicker、openMenu），
 * 「点外面就关」放过了触发按钮本身，再点就成了「关掉又马上打开」。修好以后用这个脚本兜住：
 * 以后谁新写一个弹出层没处理「再点收起」，这里会报红。
 *
 * 覆盖：各页空白状态、配好模型并翻译完一份 Excel 之后的工作区和任务详情、设置的每个子页。
 * 每页先展开所有「高级」折叠块，再逐个点：下拉框（点框、点右边箭头各查一次）、语言框、
 * 带箭头 / aria-expanded / 「更多」「选择」「导出」这类字样的按钮。点一下没弹出东西的不算弹出触发器，跳过。
 *
 * 同时逐个点开每页的「?」，量气泡箭头有没有对准问号、离问号是不是 8px。
 *
 * 用法（仓库根目录）：node scripts/ui_popup_toggle_check.mjs [--out 目录] [--only-motion | --only-hints]
 * 需要：Python 依赖（requirements.txt）、ui/node_modules、Playwright 和 Chromium。
 * 后端和样例同 ui_text_fit_check.mjs（scripts/ui_text_fit_server.py：临时数据目录 + 本机假模型）。
 * 12-05 起同时查动画（docs 见 motion.ts 的 leaveAndRemove）：打开要有进场、关上要有退场，时长在规范内。
 * 退出码：0 全绿，1 有收不起的或没动画的，2 检查本身出错。
 */
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { mkdtempSync, mkdirSync, openSync, rmSync, writeFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(ROOT, "ui", "package.json"));
const { chromium } = require("playwright");

const args = process.argv.slice(2);
const opt = (name, fallback) => {
  const index = args.indexOf(`--${name}`);
  return index >= 0 && args[index + 1] ? args[index + 1] : fallback;
};
const OUT = path.resolve(opt("out", path.join(ROOT, ".runtime", "self-tests", "ui-popup-toggle")));
const API_PORT = Number(opt("api-port", "18805"));
const UI_PORT = Number(opt("ui-port", "1441"));
const TOKEN = "uipopup";
const PYTHON = process.env.PYTHON || (existsSync(path.join(ROOT, ".venv", "bin", "python3")) ? path.join(ROOT, ".venv", "bin", "python3") : "python");
const UI = `http://127.0.0.1:${UI_PORT}`;
const API = `http://127.0.0.1:${API_PORT}`;

/** 算作「弹出层」的元素：共用下拉列表、语言浮层、锚定菜单、记忆库设置浮层、正在用的模型面板。 */
const POPUP = ".menu, .dropdown-menu, .lang-pop, .tm-settings-pop, .run-models";

const children = [];
function cleanup() {
  for (const child of children) {
    try { child.kill("SIGTERM"); } catch { /* 已退出 */ }
  }
}
process.on("exit", cleanup);

async function api(method, url, body) {
  const response = await fetch(`${API}${url}`, {
    method,
    headers: { "X-Translator-Token": TOKEN, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`${method} ${url} → ${response.status} ${await response.text()}`);
}

async function waitFor(url, label, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(url, { headers: { "X-Translator-Token": TOKEN } });
      if (response.status < 500) return;
    } catch { /* 还没起来 */ }
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  throw new Error(`${label} 没有在 ${timeoutMs / 1000} 秒内启动`);
}

async function startServers(root) {
  const log = openSync(path.join(OUT, "backend.log"), "w");
  const server = spawn(PYTHON, [path.join(ROOT, "scripts", "ui_text_fit_server.py"), "--root", root, "--port", String(API_PORT), "--token", TOKEN, "--origin", UI], {
    cwd: ROOT,
    stdio: ["ignore", "pipe", log],
  });
  children.push(server);
  const info = await new Promise((resolve, reject) => {
    const lines = createInterface({ input: server.stdout });
    lines.once("line", (line) => {
      try { resolve(JSON.parse(line)); } catch (error) { reject(error); }
    });
    server.once("exit", (code) => reject(new Error(`后端提前退出（${code}）`)));
  });
  const vite = spawn(process.execPath, [path.join(ROOT, "ui", "node_modules", "vite", "bin", "vite.js"), "--host", "127.0.0.1", "--port", String(UI_PORT), "--strictPort"], {
    cwd: path.join(ROOT, "ui"),
    env: { ...process.env, VITE_DEV_SIDECAR_PORT: String(API_PORT), VITE_DEV_SIDECAR_TOKEN: TOKEN },
    stdio: ["ignore", "ignore", "inherit"],
  });
  children.push(vite);
  await waitFor(`${API}/api/settings`, "后端");
  await waitFor(UI, "界面开发页");
  return info;
}

/** 开着的弹出层数。正在播退场的（data-leaving，motion.ts leaveAndRemove）不算：它已经关了，只是还在淡出。 */
const popupCount = (page) => page.evaluate((selector) =>
  [...document.querySelectorAll(selector)].filter((el) => !el.dataset.leaving && el.getBoundingClientRect().height > 0).length, POPUP);

/**
 * 动画统一规范（2026-12）：弹出层打开有进场、关上有退场，时长在规范内。
 * phase=open：开着的弹出层身上有一段 ≤ 200ms 的动画；phase=close：刚关的那个打上了 data-leaving，
 * 身上有一段 ≤ 120ms 的退场（规范 100ms）。返回 null 表示合规，否则返回说明。
 */
const popupMotion = (page, phase) => page.evaluate(([selector, which]) => {
  const all = [...document.querySelectorAll(selector)].filter((el) => el.getBoundingClientRect().height > 0);
  const targets = all.filter((el) => (which === "close") === Boolean(el.dataset.leaving));
  if (!targets.length) return which === "close" ? "关上时一帧消失，没有退场" : "找不到弹出层";
  const limit = which === "close" ? 120 : 200;
  for (const el of targets) {
    // 退场只看 JS 播的那段（leaveAndRemove）；还没播完的 CSS 进场不算退场。
    const animations = el.getAnimations().filter((animation) => which === "open" || !("animationName" in animation));
    const durations = animations.map((animation) => Number(animation.effect?.getTiming().duration) || 0);
    if (!durations.length) return which === "close" ? "关上时没有退场动画" : "打开时没有进场动画";
    if (Math.max(...durations) > limit) return `${which === "close" ? "退场" : "进场"} ${Math.max(...durations)}ms 超过 ${limit}ms`;
  }
  return null;
}, [POPUP, phase]);

async function closeOverlays(page) {
  const open = ".overlay:not([data-leaving])";
  for (let i = 0; i < 4 && await page.locator(open).count(); i += 1) {
    await page.keyboard.press("Escape");
    await page.waitForTimeout(250);
    if (!await page.locator(open).count()) break;
    const close = page.locator(`${open} .g-x, ${open} .macts button:not(.pri)`).first();
    if (await close.count()) await close.click({ timeout: 1500 }).catch(() => undefined);
    await page.waitForTimeout(250);
  }
}

async function expandFolds(page) {
  const folds = page.locator(".fold-h[aria-expanded='false']");
  for (let i = await folds.count() - 1; i >= 0; i -= 1) await folds.nth(i).click({ timeout: 1000 }).catch(() => undefined);
  await page.waitForTimeout(200);
}

/** 收起一切再查下一个：Esc，再点窗口左下角的空白。 */
async function settleClosed(page) {
  await page.keyboard.press("Escape");
  await page.mouse.click(2, 890);
  // 等上一个弹出层的退场（100ms）播完，下一项从干净的页面开始。
  await page.waitForTimeout(160);
}

const results = [];
let seq = 0;

async function checkTrigger(page, where, name, locator) {
  try {
    if (!await locator.isVisible({ timeout: 500 }) || await locator.isDisabled({ timeout: 500 })) return;
    await locator.scrollIntoViewIfNeeded({ timeout: 500 });
  } catch { return; }
  await settleClosed(page);
  if (await popupCount(page)) return;
  await locator.click({ timeout: 1500 }).catch(() => undefined);
  // 有的弹出层要先等一个请求（记忆库设置浮层先读设置）：等它出现再看进场，最多等 1 秒。
  const appeared = await page.waitForFunction((selector) =>
    [...document.querySelectorAll(selector)].some((el) => !el.dataset.leaving && el.getBoundingClientRect().height > 0),
  POPUP, { timeout: 1000, polling: "raf" }).then(() => true, () => false);
  if (!appeared) { await settleClosed(page); return; }
  const openProblem = await popupMotion(page, "open");
  await page.waitForTimeout(80);
  await page.waitForTimeout(120);
  await locator.click({ timeout: 1500, force: true }).catch(() => undefined);
  const closeProblem = await popupMotion(page, "close");
  await page.waitForTimeout(80);
  const closed = await popupCount(page) === 0;
  const problem = !closed ? "再点没有收起" : openProblem ?? closeProblem;
  const ok = problem === null;
  results.push({ where, name, ok, problem });
  console.log(`${ok ? "✓" : "✗"} ${where} | ${name}${problem ? ` — ${problem}` : ""}`);
  await settleClosed(page);
}

/** 给当前页上所有候选触发器打上编号（页面会在点击后重画，按编号找回来，找不到就跳过）。 */
async function checkPage(page, where) {
  await closeOverlays(page);
  await expandFolds(page);
  await checkHints(page, where);
  if (args.includes("--only-hints")) return;
  const items = await page.evaluate((start) => {
    let next = start;
    const out = [];
    const visible = (el) => { const rect = el.getBoundingClientRect(); return rect.width > 0 && rect.height > 0; };
    for (const box of document.querySelectorAll(".content .dropdown, .content .lang")) {
      if (!visible(box)) continue;
      const label = (box.closest(".field")?.querySelector("label")?.textContent || box.querySelector("input")?.value || "").trim().slice(0, 16);
      const input = box.querySelector("input");
      const caret = box.querySelector(".dropdown-caret, .lang-caret");
      if (input) { input.dataset.popupCheck = String(++next); out.push([next, `下拉「${label}」点框`]); }
      if (caret && visible(caret)) { caret.dataset.popupCheck = String(++next); out.push([next, `下拉「${label}」点箭头`]); }
    }
    for (const button of document.querySelectorAll(".content button, .content [role=button]:not([data-hint-badge]), .model-pill, .combo-caret")) {
      if (!visible(button) || button.closest(".dropdown, .lang, .fold-h") || button.dataset.popupCheck) continue;
      const text = (button.innerText || button.getAttribute("aria-label") || "").trim().replace(/\s+/g, " ").slice(0, 16);
      const looksLikePopup = button.matches(".combo-caret, .model-pill, [aria-haspopup], [aria-expanded]")
        || Boolean(button.querySelector(".chev"))
        || /更多|选择|导出|导入|常用/.test(text);
      if (!looksLikePopup) continue;
      button.dataset.popupCheck = String(++next);
      out.push([next, `按钮「${text}」`]);
    }
    return out;
  }, seq);
  for (const [id, name] of items) {
    seq = Math.max(seq, id);
    const locator = page.locator(`[data-popup-check="${id}"]`);
    if (await locator.count()) await checkTrigger(page, where, name, locator.first());
  }
}

async function run(info) {
  await api("PUT", "/api/models/roles/translation", { mode: "cloud", provider: "custom_openai", model: "fake-model", base_url: info.model_url });
  await api("PUT", "/api/keys/custom_openai", { api_key: "fake-key", base_url: info.model_url });
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1380, height: 900 } });
    await page.addInitScript(() => localStorage.setItem("translator.locale", "zh"));
    await page.goto(`${UI}/`, { waitUntil: "networkidle" });
    await page.waitForTimeout(800);
    await closeOverlays(page);
    if (args.includes("--only-motion")) {
      await checkSharedMotion(page);
      await checkReducedMotion(browser);
      await checkBusyButtons(page);
      return;
    }
    const side = page.locator(".side .side-item");
    const names = (await side.allInnerTexts()).map((text) => text.trim().split("\n")[0]);

    // 先翻译完一份 Excel：工作区结果栏、任务详情的「更多」才会出现。
    await side.filter({ hasText: "Excel" }).first().click();
    await page.waitForTimeout(600);
    await closeOverlays(page);
    const input = page.locator(".ws-main .src input").first();
    await input.fill(info.samples.excel);
    await input.press("Enter");
    await page.locator(".content .ws-files").first().waitFor({ state: "visible", timeout: 20000 });
    await page.waitForTimeout(600);
    await closeOverlays(page);
    await page.locator(".ws-side .btn.pri.big").last().click({ timeout: 5000 });
    await page.waitForTimeout(800);
    if (await page.locator(".overlay .modal").count()) await page.locator(".overlay .modal .btn.pri").first().click({ timeout: 2000 });
    await page.locator(".content .res").first().waitFor({ state: "visible", timeout: 90000 });
    await checkPage(page, "Excel（翻译完）");

    for (const name of names) {
      await closeOverlays(page);
      const item = side.filter({ hasText: name }).first();
      if (!await item.count()) continue;
      await item.click({ timeout: 3000 }).catch(() => undefined);
      await page.waitForTimeout(700);
      await checkPage(page, name);
      // 设置页的每个子页。
      const tabs = page.locator(".content .set-nav .si");
      const count = await tabs.count();
      for (let i = 1; i < count; i += 1) {
        const label = (await tabs.nth(i).innerText().catch(() => "")).trim().slice(0, 10);
        await tabs.nth(i).click({ timeout: 1000 }).catch(() => undefined);
        await page.waitForTimeout(500);
        await checkPage(page, `${name}/${label}`);
      }
    }
    await checkSharedMotion(page);
    await checkReducedMotion(browser);
    await checkBusyButtons(page);
  } finally {
    await browser.close();
  }
}

/**
 * 当前画面上每个「?」：气泡箭头要正对问号中间，气泡和问号隔 8px（上方或下方）。
 * 等 80 毫秒再量：中文断行点是监听插进去的，晚一步行数变了位置就会偏。
 */
async function checkHints(page, where) {
  const { count, problems } = await page.evaluate(async () => {
    const tips = () => document.querySelector(".tip:not([data-leaving])");
    const closeTip = () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    // 各遍共用：问号还在页面上时量出的毛病是真的，重量也不抹掉；重复的只留一条。
    const problems = new Set();
    /** 从头量一遍，返回量到几个。途中有问号被重画换掉时返回 null：脱离文档的旧节点位置全是 0，量不出东西。 */
    const measure = async () => {
      let count = 0;
      const badges = Array.from(document.querySelectorAll("[data-hint-badge]"));
      for (const badge of badges) {
        if (!badge.getClientRects().length) continue;
        badge.scrollIntoView({ block: "nearest" });
        await new Promise((resolve) => setTimeout(resolve, 30));
        badge.click();
        await new Promise((resolve) => setTimeout(resolve, 80));
        if (!badge.isConnected) return null;
        const tip = tips();
        const name = (badge.getAttribute("aria-label") || "").slice(0, 24);
        if (!tip) { problems.add(`${name}：点了没有气泡`); continue; }
        count += 1;
        const anchor = badge.getBoundingClientRect();
        const box = tip.getBoundingClientRect();
        const arrow = getComputedStyle(tip, "::after");
        // 伪元素默认 content-box：width 不含边框，外框中心要把边框算上。
        const arrowWidth = parseFloat(arrow.width)
          + (arrow.boxSizing === "border-box" ? 0 : parseFloat(arrow.borderLeftWidth) + parseFloat(arrow.borderRightWidth));
        const arrowX = box.left + tip.clientLeft + parseFloat(arrow.left) + parseFloat(arrow.marginLeft) + arrowWidth / 2;
        const off = arrowX - (anchor.left + anchor.width / 2);
        const gap = tip.classList.contains("below") ? box.top - anchor.bottom : anchor.top - box.bottom;
        // 先记下再推问号：下面等的时候问号可能被重画换掉。
        if (Math.abs(off) > 0.3) problems.add(`${name}：箭头偏 ${off.toFixed(1)}px`);
        if (Math.abs(gap - 8) > 1) problems.add(`${name}：离问号 ${gap.toFixed(1)}px，应为 8px`);
        // 气泡开着时把问号推走（上方内容变高、窗格重排），气泡要跟过去。
        const row = badge.parentElement;
        const before = [box.left, box.top];
        row.style.transform = "translate(-40px, 30px)";
        await new Promise((resolve) => setTimeout(resolve, 60));
        const movedTip = tips()?.getBoundingClientRect();
        const movedAnchor = badge.getBoundingClientRect();
        row.style.transform = "";
        if (!badge.isConnected) return null;
        const above = movedTip ? movedAnchor.top - movedTip.bottom : NaN;
        const under = movedTip ? movedTip.top - movedAnchor.bottom : NaN;
        if (!(Math.abs(above - 8) <= 1 || Math.abs(under - 8) <= 1)) problems.add(`${name}：问号移动后气泡留在原处（${before.map(Math.round).join("，")}）`);
        closeTip();
      }
      return badges.every((badge) => badge.isConnected) ? count : null;
    };
    // 「更新与关于」等页第一次打开时，后台数据（如 Star 数）回来会整页重画一次：重画后把整页重量一遍，
    // 一个问号也不漏。一直在重画就报红，不放过。
    for (let round = 0; round < 5; round += 1) {
      const count = await measure();
      if (count !== null) return { count, problems: [...problems] };
      closeTip();
    }
    return { count: 0, problems: [...problems, "量了 5 遍，每遍途中问号都被重画换掉"] };
  });
  if (count || problems.length) record(where, `问号气泡对准（${count} 个）`, problems.length ? problems.join("；") : null);
}

function record(where, name, problem) {
  const ok = problem === null;
  results.push({ where, name, ok, problem });
  console.log(`${ok ? "✓" : "✗"} ${where} | ${name}${problem ? ` — ${problem}` : ""}`);
}

/**
 * 弹窗、提示条、气泡、Ctrl+K 的进出场（共用件 components.ts / cmdk.ts，直接从开发页的模块里调，
 * 和软件里各处调用的是同一份代码）。每样都查：打开有动画且 ≤ 规范，关上打上 data-leaving 并有退场，
 * 退场播完节点被移除。
 */
async function checkSharedMotion(page) {
  await closeOverlays(page);
  const outcome = await page.evaluate(async () => {
    const components = await import("/src/components.ts");
    const cmdk = await import("/src/cmdk.ts");
    const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
    // 循环动画（转圈）不是进出场，不算。
    const longest = (el) => Math.max(0, ...el.getAnimations({ subtree: true })
      .filter((a) => a.effect?.getTiming().iterations !== Infinity)
      .map((a) => Number(a.effect?.getTiming().duration) || 0));
    const check = async (name, open, find, close, limits) => {
      open();
      const el = find();
      if (!el) return [name, "打不开"];
      const enter = longest(el);
      if (!enter) return [name, "打开时没有进场动画"];
      if (enter > limits.enter) return [name, `进场 ${enter}ms 超过 ${limits.enter}ms`];
      await wait(limits.enter + 40);
      close(el);
      if (el.dataset.leaving !== "true") return [name, "关上时一帧消失，没有退场"];
      const leave = longest(el);
      if (!leave) return [name, "关上时没有退场动画"];
      if (leave > limits.leave) return [name, `退场 ${leave}ms 超过 ${limits.leave}ms`];
      await wait(limits.leave + 200);
      if (el.isConnected) return [name, "退场播完没有移除"];
      return [name, null];
    };
    const out = [];
    let modal = null;
    out.push(await check("确认弹窗", () => {
      modal = components.openModal({ icon: "warn", tone: "tint", title: "动画检查", body: ["正文"], actions: [{ label: "关闭" }] });
    }, () => modal?.element.closest(".overlay"), () => modal.close(), { enter: 200, leave: 140 }));
    let toast = null;
    out.push(await check("提示条", () => { toast = components.showToast({ message: "动画检查", duration: 60000 }); },
      () => toast, (el) => components.dismissToast(el), { enter: 200, leave: 160 }));
    out.push(await check("Ctrl+K 搜索框", () => cmdk.openCmdk(), () => document.querySelector(".cmdk:not([data-leaving])"),
      () => cmdk.closeCmdk(), { enter: 200, leave: 140 }));
    const badge = components.createHintBadge("动画检查");
    badge.style.cssText = "position:fixed;left:400px;top:400px";
    document.body.append(badge);
    out.push(await check("问号提示气泡", () => badge.dispatchEvent(new MouseEvent("click", { bubbles: true })),
      () => document.querySelector(".tip:not([data-leaving])"), () => components.hideHint(), { enter: 120, leave: 80 }));
    badge.remove();

    // 复制：原内容缩小淡出、对勾出现，都要有过渡（不是一帧换掉）。
    const copyBtn = components.reserveCopied(components.createButton({ label: "复制" }));
    document.body.append(copyBtn);
    await wait(32);
    components.flashCopied(copyBtn);
    await wait(16);
    const copyNow = copyBtn.querySelector(".copy-now");
    const copyAnims = copyNow ? copyNow.getAnimations() : [];
    const copyLongest = Math.max(0, ...copyAnims.map((a) => Number(a.effect?.getTiming().duration) || 0));
    out.push(["复制换成对勾", !copyAnims.length ? "原内容一帧消失" : copyLongest > 160 ? `换字 ${copyLongest}ms 超过 160ms` : null]);
    copyBtn.remove();

    // 折叠块：点开时内容淡入（不做高度动画）。
    const fold = components.createFold({ title: "高级", content: document.createElement("div") });
    document.body.append(fold.root);
    fold.root.querySelector(".fold-h").click();
    const foldBody = fold.root.querySelector(".fold-b");
    const foldAnim = foldBody.getAnimations();
    out.push(["折叠块展开", !foldAnim.length ? "内容一帧出现" : Math.max(...foldAnim.map((a) => a.effect.getTiming().duration)) > 120 ? "淡入超过 120ms" : null]);
    fold.root.remove();

    // 横幅：第一次出现淡入；同一条跟着重画时不重播。
    const host = document.createElement("div");
    document.body.append(host);
    const makeBanner = (title) => { const b = components.createBanner({ title, subtitle: "x" }); host.replaceChildren(b); return b; };
    const first = makeBanner(`动画检查 ${Date.now()}`);
    const firstDurations = first.getAnimations().map((a) => Number(a.effect?.getTiming().duration) || 0);
    const firstAnimated = firstDurations.length > 0 && Math.max(...firstDurations) <= 200;
    const title = first.querySelector("b").textContent;
    await wait(60);
    const again = makeBanner(title);
    const againAnimated = again.getAnimations().length > 0;
    await wait(260);
    const third = makeBanner(title);
    out.push(["横幅出现淡入", firstAnimated ? null : firstDurations.length ? "淡入超过 200ms" : "一帧出现"]);
    out.push(["横幅重画不重播", third.getAnimations().length ? "重画又淡入一次" : againAnimated ? null : "重画时没有接着播完"]);
    host.remove();

    // 使用说明翻页：下一屏从右边淡入。
    const guide = await import("/src/guide.ts");
    guide.openGuide("excel");
    await wait(260);
    const modalEl = document.querySelector(".modal.guide");
    const nextBtn = modalEl?.querySelector(".g-btns .btn.pri");
    if (!nextBtn || modalEl.querySelectorAll(".g-pane").length < 2) out.push(["使用说明翻页", "打不开或只有一屏"]);
    else {
      nextBtn.click();
      const pane = modalEl.querySelector(".g-pane.on");
      const frames = pane.getAnimations().flatMap((a) => a.effect.getKeyframes());
      out.push(["使用说明翻页", frames.some((f) => String(f.transform).includes("translateX(12px)")) ? null : "换屏没有从右侧滑入"]);
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await wait(200);
    }
    return out;
  });
  for (const [name, problem] of outcome) record("共用件动画", name, problem);
}

/**
 * 要等结果的按钮（components.ts createBusyButton）：点下 100ms 内进入忙碌（转圈 + 换字），
 * 连点两下只发一次请求，结果回来后恢复。请求故意拖 600ms，模拟慢的服务商。
 */
async function checkBusyButtons(page) {
  await closeOverlays(page);
  await page.locator(".side .side-item").filter({ hasText: "设置" }).first().click();
  await page.waitForTimeout(700);
  await closeOverlays(page);
  const cases = [
    { name: "模型服务 · 测试连接", label: "测试连接", url: /\/api\/models\/connectivity\// },
    { name: "模型服务 · 获取模型列表", label: "获取模型列表", url: /\/api\/models\/catalog\// },
  ];
  for (const item of cases) {
    let hits = 0;
    const handler = async (route) => {
      hits += 1;
      await new Promise((resolve) => setTimeout(resolve, 600));
      await route.continue().catch(() => undefined);
    };
    await page.route(item.url, handler);
    try {
      const button = page.locator(".content button.btn").filter({ hasText: item.label }).first();
      if (!await button.count()) { record("忙碌按钮", item.name, "页面上找不到这个按钮"); continue; }
      await button.click();
      const started = Date.now();
      const busy = await page.waitForFunction((label) => [...document.querySelectorAll("button.btn.is-busy")]
        .some((el) => el.querySelector(".busy-now")?.textContent?.includes(label) && el.querySelector(".btn-spin")),
      item.label, { timeout: 100, polling: "raf" }).then(() => true, () => false);
      const delay = Date.now() - started;
      // 再点两下（真实用户着急时的样子）：force 绕过 Playwright 自己的可点性等待。
      await button.click({ force: true, timeout: 500 }).catch(() => undefined);
      await page.locator(".content button.btn").filter({ hasText: item.label }).first().click({ force: true, timeout: 500 }).catch(() => undefined);
      await page.waitForFunction(() => !document.querySelector("button.btn.is-busy"), null, { timeout: 8000 }).catch(() => undefined);
      const stillBusy = await page.locator("button.btn.is-busy").count();
      let problem = null;
      if (!busy) problem = `点下 ${delay}ms 内没有进入忙碌状态`;
      else if (hits === 0) problem = "一次请求都没发出去（多半是连接没配好，检查本身的准备有问题）";
      else if (hits !== 1) problem = `连点三下发了 ${hits} 次请求`;
      else if (stillBusy) problem = "结果回来后没有恢复";
      record("忙碌按钮", item.name, problem);
    } finally {
      await page.unroute(item.url, handler);
    }
    await page.waitForTimeout(400);
    await closeOverlays(page);
  }
}

/** 模拟系统「减弱动态效果」：弹窗和弹出层只淡入淡出（不缩放不位移），转圈照转。 */
async function checkReducedMotion(browser) {
  const page = await browser.newPage({ viewport: { width: 1380, height: 900 }, reducedMotion: "reduce" });
  try {
    await page.addInitScript(() => localStorage.setItem("translator.locale", "zh"));
    await page.goto(`${UI}/`, { waitUntil: "networkidle" });
    await page.waitForTimeout(800);
    await closeOverlays(page);
    const outcome = await page.evaluate(async () => {
      const components = await import("/src/components.ts");
      const moves = (el) => el.getAnimations({ subtree: true }).filter((animation) => animation.effect?.getTiming().iterations !== Infinity).some((animation) => {
        const frames = animation.effect?.getKeyframes?.() ?? [];
        const computed = getComputedStyle(animation.effect?.target ?? el);
        return frames.some((frame) => frame.transform && frame.transform !== "none") || (computed.transform !== "none" && animation.playState === "running" && "animationName" in animation && animation.animationName !== "motion-fade");
      });
      const out = [];
      if (!document.documentElement.classList.contains("motion-reduced")) out.push(["系统减弱动态效果", "<html> 没有 motion-reduced"]);
      const modal = components.openModal({ icon: "warn", tone: "tint", title: "动画检查", body: ["正文"], actions: [{ label: "关闭" }] });
      const overlay = modal.element.closest(".overlay");
      out.push(["弹窗进场只淡入", moves(overlay) ? "有缩放或位移" : overlay.getAnimations({ subtree: true }).length ? null : "连淡入都没有"]);
      modal.close();
      out.push(["弹窗退场只淡出", moves(overlay) ? "有缩放或位移" : overlay.dataset.leaving === "true" ? null : "没有退场"]);
      const spin = document.createElement("span");
      spin.className = "ut-spin";
      document.body.append(spin);
      const turning = spin.getAnimations().find((animation) => animation.effect?.getTiming().iterations === Infinity && Number(animation.effect?.getTiming().duration) >= 300);
      out.push(["转圈照转", turning ? null : "转圈被停掉了"]);
      spin.remove();
      return out;
    });
    for (const [name, problem] of outcome) record("减少动效", name, problem);
  } finally {
    await page.close();
  }
}

async function main() {
  rmSync(OUT, { recursive: true, force: true });
  mkdirSync(OUT, { recursive: true });
  const root = mkdtempSync(path.join(tmpdir(), "ui-popup-"));
  let exitCode = 2;
  try {
    const info = await startServers(root);
    await run(info);
    exitCode = 0;
  } catch (error) {
    console.error(error);
  } finally {
    const bad = results.filter((item) => !item.ok);
    const lines = [
      "# 弹出层「再点收起」检查",
      "",
      `共查 ${results.length} 处，不合格 ${bad.length} 处（点两次收不起，或开关没有动画）。`,
      "",
      ...results.map((item) => `- ${item.ok ? "✓" : "✗"} ${item.where} · ${item.name}${item.problem ? ` — ${item.problem}` : ""}`),
      "",
    ];
    writeFileSync(path.join(OUT, "report.md"), lines.join("\n"));
    console.log(`\n共查 ${results.length} 处，不合格 ${bad.length} 处。报告：${path.join(OUT, "report.md")}`);
    if (exitCode === 0 && bad.length) exitCode = 1;
    if (exitCode === 0 && results.length < 30 && !args.includes("--only-motion") && !args.includes("--only-hints")) {
      console.error(`只查到 ${results.length} 处弹出触发器，少得不正常（页面没打开或选择器失效），按出错处理。`);
      exitCode = 2;
    }
    cleanup();
    rmSync(root, { recursive: true, force: true });
  }
  process.exit(exitCode);
}

await main();
