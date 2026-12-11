// node --test ui/tests/preflight_components_103_w7.test.mjs
// Item 103 Wave 2 W7 UI 单元测试（B-04）：
// - workspace-start-blocked.ts：ODA / PDF 缺组件拦截弹窗就地一键安装、进度条展示、完成后自动续跑
// - plugins.ts：PDF 完整排版引擎统一黑盒呈现 + 全部 window.confirm 替换为统一 openModal
// - home.ts：移除首页无关组件缺失（「图纸转换工具：未安装」）焦虑行

import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import { dirname, resolve as resolvePath } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const UI_SRC = resolvePath(HERE, "../src");

const STUBBED = /\.css$|^@tauri-apps\/|^opencc-js/;
const STUB_SOURCE = `const noop = () => {};
export const invoke = async () => undefined;
export const isTauri = () => false;
export const save = async () => null;
export const open = async () => null;
export default noop;`;

function expandGlob(source, path) {
  return source.replace(
    /import\.meta\.glob(<[^>]*>)?\((["'])([^"']+)\2(?:,\s*\{[^}]*\})?\s*\)/g,
    (_match, _generic, _quote, pattern) => {
      const folder = resolvePath(dirname(path), dirname(pattern));
      const suffix = pattern.slice(dirname(pattern).length + 1).replace(/^\*/, "");
      const entries = readdirSync(folder)
        .filter((name) => name.endsWith(suffix))
        .map((name) => {
          const url = JSON.stringify(pathToFileURL(resolvePath(folder, name)).href);
          const attribute = name.endsWith(".json") ? ', { with: { type: "json" } }' : "";
          return `["${pattern.replace("*", name)}", (await import(${url}${attribute})).default]`;
        });
      return `Object.fromEntries([${entries.join(", ")}])`;
    },
  );
}

const submittedCalls = [];

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (STUBBED.test(specifier)) return { url: `xlt-stub:${specifier}`, shortCircuit: true, format: "module" };
    if (specifier.startsWith("xlt-stub:")) return { url: specifier, shortCircuit: true, format: "module" };
    // 拦截 workspace-start-blocked.ts 对 ./workspace 的依赖，捕获自动续跑的 preflightAndSubmit。
    if (specifier === "./workspace" && context.parentURL?.endsWith("workspace-start-blocked.ts")) {
      return { url: "xlt-mock:workspace", shortCircuit: true, format: "module" };
    }
    if ((specifier.startsWith("./") || specifier.startsWith("../")) && context.parentURL?.startsWith("file:")) {
      const base = new URL(specifier, context.parentURL);
      const candidates = [];
      if (/\.(ts|mts|js|mjs|json)$/.test(base.pathname)) candidates.push(base.href);
      candidates.push(`${base.href}.ts`, `${base.href.replace(/\/$/, "")}/index.ts`);
      for (const candidate of candidates) {
        const path = fileURLToPath(candidate);
        if (!existsSync(path) || !statSync(path).isFile()) continue;
        return { url: candidate, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url === "xlt-mock:workspace") {
      return {
        format: "module",
        shortCircuit: true,
        source: `
          export const MODEL_MISSING_ROLE = { translation_model_missing: "translation", image_model_missing: "image", pdf_review_model_missing: "pdf_review" };
          export async function preflightAndSubmit(surface, st, payload) {
            globalThis.__submittedCalls.push({ surface, st, payload });
          }
        `,
      };
    }
    if (url.startsWith("xlt-stub:")) return { format: "module", shortCircuit: true, source: STUB_SOURCE };
    if (url.startsWith("file:") && url.endsWith(".json")) {
      const data = readFileSync(fileURLToPath(url), "utf8");
      return { format: "module", shortCircuit: true, source: `export default ${data};` };
    }
    if (url.startsWith("file:") && url.endsWith(".ts")) {
      const path = fileURLToPath(url);
      let source = readFileSync(path, "utf8");
      source = expandGlob(source, path);
      source = source.replaceAll("import.meta.env.DEV", "false");
      return nextLoad(url, { ...context, source });
    }
    return nextLoad(url, context);
  },
});

globalThis.__submittedCalls = submittedCalls;

const unrefTimeout = (fn, ms, ...args) => {
  const id = globalThis.setTimeout(fn, ms, ...args);
  id.unref?.();
  return id;
};
const windowListeners = new Map();
const docListeners = new Map();
function addMapListener(map, type, fn) {
  if (!map.has(type)) map.set(type, new Set());
  map.get(type).add(fn);
}
function removeMapListener(map, type, fn) {
  map.get(type)?.delete(fn);
}
function dispatchMapEvent(map, event) {
  for (const fn of [...(map.get(event.type) ?? [])]) fn(event);
}

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.className = "";
    this.children = [];
    this.attrs = new Map();
    this.dataset = {};
    this.style = {
      setProperty(k, v) { this[k] = String(v); },
    };
    this.listeners = new Map();
    this.parentElement = null;
    this.isConnected = false;
    this._text = "";
    this.disabled = false;
    this.tabIndex = 0;
  }
  get classList() {
    const el = this;
    const tokens = () => el.className.split(/\s+/).filter(Boolean);
    return {
      add(...cls) {
        const set = new Set(tokens());
        for (const c of cls) set.add(c);
        el.className = [...set].join(" ");
      },
      remove(...cls) {
        const set = new Set(tokens());
        for (const c of cls) set.delete(c);
        el.className = [...set].join(" ");
      },
      toggle(c, force) {
        const has = tokens().includes(c);
        const next = force === undefined ? !has : Boolean(force);
        if (next) this.add(c);
        else this.remove(c);
        return next;
      },
      contains(c) {
        return tokens().includes(c);
      },
    };
  }
  get childNodes() {
    return this.children;
  }
  get textContent() {
    return this._text || this.children.map((c) => (typeof c === "string" ? c : c.textContent ?? c.data ?? "")).join("");
  }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  set innerHTML(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node == null) continue;
      if (node instanceof FakeElement) {
        node.parentElement = this;
        node.isConnected = this.isConnected;
      }
      this.children.push(node);
    }
  }
  appendChild(node) { this.append(node); return node; }
  prepend(...nodes) { this.children.unshift(...nodes); }
  remove() {
    if (!this.parentElement) return;
    const idx = this.parentElement.children.indexOf(this);
    if (idx >= 0) this.parentElement.children.splice(idx, 1);
    this.parentElement = null;
    this.isConnected = false;
  }
  setAttribute(k, v) { this.attrs.set(k, String(v)); }
  getAttribute(k) { return this.attrs.get(k) ?? null; }
  removeAttribute(k) { this.attrs.delete(k); }
  addEventListener(type, fn) { addMapListener(this.listeners, type, fn); }
  removeEventListener(type, fn) { removeMapListener(this.listeners, type, fn); }
  click() {
    if (this.disabled) return;
    dispatchMapEvent(this.listeners, { type: "click", target: this, preventDefault() {}, stopPropagation() {} });
  }
  focus() { globalThis.document.activeElement = this; }
  contains(node) {
    if (node === this) return true;
    for (const child of this.children) {
      if (child instanceof FakeElement && child.contains(node)) return true;
    }
    return false;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null; }
  querySelectorAll(sel) {
    const clean = sel.replace(/:scope\s*>\s*/g, "");
    const lastPart = clean.split(">").pop().trim();
    const tagMatch = lastPart.match(/^([a-zA-Z][\w-]*)/);
    const wantedTag = tagMatch ? tagMatch[1].toUpperCase() : null;
    const classes = [...lastPart.matchAll(/\.([\w-]+)/g)].map((m) => m[1]);
    const out = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (!(child instanceof FakeElement)) continue;
        const tagOk = !wantedTag || child.tagName === wantedTag;
        const clsOk = classes.every((c) => child.classList.contains(c));
        if (tagOk && clsOk) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
}

const fakeBody = new FakeElement("body");
fakeBody.isConnected = true;

globalThis.Element = FakeElement;
globalThis.HTMLElement = FakeElement;
globalThis.Node = { TEXT_NODE: 3 };
globalThis.window = {
  localStorage: { getItem: () => null, setItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  setTimeout: unrefTimeout,
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
  requestAnimationFrame: (cb) => unrefTimeout(() => cb(Date.now()), 0),
  addEventListener: (t, fn) => addMapListener(windowListeners, t, fn),
  removeEventListener: (t, fn) => removeMapListener(windowListeners, t, fn),
  dispatchEvent: (ev) => dispatchMapEvent(windowListeners, ev),
};
globalThis.requestAnimationFrame = globalThis.window.requestAnimationFrame;
globalThis.document = {
  documentElement: { lang: "zh-CN", dataset: {}, classList: { toggle: () => {}, add: () => {}, remove: () => {} } },
  body: fakeBody,
  activeElement: fakeBody,
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  createTextNode: (data) => ({ nodeType: 3, data: String(data), textContent: String(data) }),
  addEventListener: (t, fn) => addMapListener(docListeners, t, fn),
  removeEventListener: (t, fn) => removeMapListener(docListeners, t, fn),
  dispatchEvent: (ev) => dispatchMapEvent(docListeners, ev),
  querySelector: (sel) => fakeBody.querySelector(sel),
  querySelectorAll: (sel) => fakeBody.querySelectorAll(sel),
};

const blockedMod = await import("../src/views/workspace-start-blocked.ts");
const { ApiError } = await import("../src/api-client.ts");
const { setLocale, t } = await import("../src/i18n/index.ts");

function readUi(rel) {
  return readFileSync(resolvePath(UI_SRC, rel), "utf8");
}

async function flushMicrotasks(ms = 35) {
  await new Promise((r) => setTimeout(r, ms));
}

test("B-04: PDF start-blocked modal installs inline with progress and auto-resubmits original task", async () => {
  await setLocale("zh");
  fakeBody.children = [];
  submittedCalls.length = 0;

  let pollCount = 0;
  const mockClient = {
    async startPdfComponentsInstall() {
      return { running: true, phase: "pdf:download", done: 10 * 1048576, total: 50 * 1048576, error: "", cancelled: false, items: {} };
    },
    async pdfComponentsInstallProgress() {
      pollCount += 1;
      if (pollCount === 1) {
        return { running: true, phase: "pdf:extract", done: 48 * 1048576, total: 50 * 1048576, error: "", cancelled: false, items: {} };
      }
      return { running: false, phase: "done", done: 50 * 1048576, total: 50 * 1048576, error: "", cancelled: false, items: {} };
    },
    async cancelPdfComponentsInstall() { return { running: false, phase: "cancelled", done: 0, total: 0, error: "", cancelled: true, items: {} }; },
    async getPdf2DocxCapability() { return { state: "connected", path: "/managed/pdf" }; },
    async startCadConverterInstall() { throw new Error("unexpected"); },
    async cadConverterInstallProgress() { throw new Error("unexpected"); },
    async cancelCadConverterInstall() { throw new Error("unexpected"); },
    async getCadCapability() { throw new Error("unexpected"); },
  };
  blockedMod.setStartBlockedInstallTestHooks({ clientFactory: async () => mockClient, pollIntervalMs: 5 });

  const st = {};
  const payload = { surface: "pdf", source_path: "/tmp/spec.pdf", target_lang: "zh" };
  blockedMod.showStartBlockedModal("pdf", st, payload, new ApiError("缺少 PDF 组件", 422, "pdf_component_missing"));

  const modal = fakeBody.querySelector(".modal");
  assert.ok(modal, "应弹出缺失组件弹窗");
  const buttons = modal.querySelector(".macts").querySelectorAll("button");
  const primaryBtn = buttons[buttons.length - 1];
  assert.equal(primaryBtn.textContent, "一键安装并开始翻译");

  // 点击主按钮后立刻进入安装中并锁防连点，安装完自动提交原任务。
  primaryBtn.click();
  assert.equal(primaryBtn.disabled, true);
  assert.equal(primaryBtn.getAttribute("aria-busy"), "true");

  await flushMicrotasks(60);
  assert.equal(pollCount, 2);
  assert.equal(submittedCalls.length, 1);
  assert.deepEqual(submittedCalls[0].payload, payload);

  blockedMod.setStartBlockedInstallTestHooks(null);
});

test("B-04: CAD ODA start-blocked modal installs inline, updates cadCapability, and auto-resubmits", async () => {
  await setLocale("zh");
  fakeBody.children = [];
  submittedCalls.length = 0;

  let started = false;
  const mockClient = {
    async startPdfComponentsInstall() { throw new Error("unexpected"); },
    async pdfComponentsInstallProgress() { throw new Error("unexpected"); },
    async cancelPdfComponentsInstall() { throw new Error("unexpected"); },
    async getPdf2DocxCapability() { throw new Error("unexpected"); },
    async startCadConverterInstall() {
      started = true;
      return { running: true, phase: "download", done: 20 * 1048576, total: 40 * 1048576, error: "", cancelled: false };
    },
    async cadConverterInstallProgress() {
      return { running: false, phase: "done", done: 40 * 1048576, total: 40 * 1048576, error: "", cancelled: false };
    },
    async cancelCadConverterInstall() { return { running: false, phase: "cancelled", done: 0, total: 0, error: "", cancelled: true }; },
    async getCadCapability() { return { enabled: true, oda: "connected", source: "managed", platform_supported: true }; },
  };
  blockedMod.setStartBlockedInstallTestHooks({ clientFactory: async () => mockClient, pollIntervalMs: 5 });

  const st = { cadCapability: null };
  const payload = { surface: "cad", source_path: "/tmp/plan.dwg", target_lang: "en" };
  blockedMod.showStartBlockedModal("cad", st, payload, new ApiError("缺少 ODA", 422, "cad_capability_missing"));

  const modal = fakeBody.querySelector(".modal");
  assert.ok(modal);
  const buttons = modal.querySelector(".macts").querySelectorAll("button");
  const primaryBtn = buttons[buttons.length - 1];
  assert.equal(primaryBtn.textContent, "一键安装并开始翻译");

  primaryBtn.click();
  await flushMicrotasks(50);

  assert.equal(started, true);
  assert.equal(st.cadCapability?.oda, "connected");
  assert.equal(submittedCalls.length, 1);
  assert.deepEqual(submittedCalls[0].payload, payload);

  blockedMod.setStartBlockedInstallTestHooks(null);
});

test("B-04: inline install failure shows inline error, allows retry, and never submits", async () => {
  await setLocale("zh");
  fakeBody.children = [];
  submittedCalls.length = 0;

  const mockClient = {
    async startPdfComponentsInstall() {
      return { running: false, phase: "failed", done: 0, total: 0, error: "下载超时", cancelled: false, items: {} };
    },
    async pdfComponentsInstallProgress() { throw new Error("unexpected"); },
    async cancelPdfComponentsInstall() { return { running: false, phase: "cancelled", done: 0, total: 0, error: "", cancelled: true, items: {} }; },
    async getPdf2DocxCapability() { return { state: "missing", path: "" }; },
    async startCadConverterInstall() { throw new Error("unexpected"); },
    async cadConverterInstallProgress() { throw new Error("unexpected"); },
    async cancelCadConverterInstall() { throw new Error("unexpected"); },
    async getCadCapability() { throw new Error("unexpected"); },
  };
  blockedMod.setStartBlockedInstallTestHooks({ clientFactory: async () => mockClient, pollIntervalMs: 5 });

  blockedMod.showStartBlockedModal("pdf", {}, { surface: "pdf" }, new ApiError("缺组件", 422, "pdf_component_missing_no_image"));
  const modal = fakeBody.querySelector(".modal");
  const buttons = modal.querySelector(".macts").querySelectorAll("button");
  const primaryBtn = buttons[buttons.length - 1];
  primaryBtn.click();
  await flushMicrotasks(40);

  assert.equal(submittedCalls.length, 0);
  assert.equal(primaryBtn.disabled, false);
  assert.equal(primaryBtn.textContent, "重试安装并开始");
  assert.match(modal.querySelector(".blocked-inline-error").textContent, /下载超时/);

  blockedMod.setStartBlockedInstallTestHooks(null);
});

test("B-04: plugins.ts unifies PDF components into one engine card and removes all window.confirm calls", () => {
  const src = readUi("views/plugins.ts");
  assert.doesNotMatch(src, /window\.confirm\(/, "卸载确认必须改用统一 openModal，禁用浏览器原生 window.confirm");
  assert.match(src, /confirmUninstallModal\(/);
  assert.match(src, /title\.textContent = t\("PDF 完整排版引擎"\)/);
  assert.match(src, /t\("高级明细"\)/);
  // 默认收起态不再平铺三张底层子组件芯片
  const groupCard = src.split("function renderPdfGroupCard()", 2)[1].split("function actionButtons()", 2)[0];
  assert.doesNotMatch(groupCard, /plugins-group-chip/);
});

test("B-04: home.ts removes irrelevant ODA drawing-converter missing status from Home ready panel", () => {
  const src = readUi("views/home.ts");
  assert.doesNotMatch(src, /图纸转换工具/);
  assert.doesNotMatch(src, /getCadCapability/);
});

test("i18n: ui-103-w7-preflight.json provides zh/en/fr translations for new component & preflight copy", async () => {
  await setLocale("en");
  assert.equal(t("一键安装并开始翻译"), "Install and start translating");
  assert.equal(t("PDF 完整排版引擎"), "PDF Full Layout Engine");

  await setLocale("fr");
  assert.equal(t("一键安装并开始翻译"), "Installer et lancer la traduction");
  assert.equal(t("PDF 完整排版引擎"), "Moteur complet de mise en page PDF");

  await setLocale("zh");
});
