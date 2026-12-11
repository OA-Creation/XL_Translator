// node --test ui/tests/shell_rules_modals_103_w4.test.mjs
// Item 103 Wave 1 W4 单元测试：
// BUG-02 / C-07 / B-07 / C-03 / BUG-04 / A-08 / BUG-05 / BUG-10 / BUG-11 / BUG-13。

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

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (STUBBED.test(specifier)) return { url: `xlt-stub:${specifier}`, shortCircuit: true, format: "module" };
    if (specifier.startsWith("xlt-stub:")) return { url: specifier, shortCircuit: true, format: "module" };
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
    if (url.startsWith("xlt-stub:")) return { format: "module", shortCircuit: true, source: STUB_SOURCE };
    if (url.startsWith("file:") && url.endsWith(".json")) {
      const data = readFileSync(fileURLToPath(url), "utf8");
      const parsed = JSON.parse(data);
      const RESERVED = new Set(["default", "private", "public", "package", "class", "export", "import", "type"]);
      const named =
        parsed && typeof parsed === "object" && !Array.isArray(parsed)
          ? Object.entries(parsed)
              .filter(([key]) => /^[A-Za-z_$][\w$]*$/.test(key) && !RESERVED.has(key))
              .map(([key, val]) => `export const ${key} = ${JSON.stringify(val)};`)
              .join("\n")
          : "";
      return { format: "module", shortCircuit: true, source: `export default ${data};\n${named}` };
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

// 轻量无头 DOM 桩（不拉起浏览器窗口，计时器 unref 避免阻滞进程退出）。
const unrefTimeout = (fn, ms, ...args) => {
  const id = globalThis.setTimeout(fn, ms, ...args);
  id.unref?.();
  return id;
};
const unrefInterval = (fn, ms, ...args) => {
  const id = globalThis.setInterval(fn, ms, ...args);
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
    this.style = {};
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
  get childElementCount() {
    return this.children.filter((c) => c instanceof FakeElement).length;
  }
  get firstElementChild() {
    return this.children.find((c) => c instanceof FakeElement) ?? null;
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
  appendChild(node) {
    this.append(node);
    return node;
  }
  prepend(...nodes) {
    this.children.unshift(...nodes);
  }
  before(node) {
    if (!this.parentElement) return;
    const idx = this.parentElement.children.indexOf(this);
    if (idx >= 0) this.parentElement.children.splice(idx, 0, node);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  remove() {
    if (!this.parentElement) return;
    const idx = this.parentElement.children.indexOf(this);
    if (idx >= 0) this.parentElement.children.splice(idx, 1);
    this.parentElement = null;
    this.isConnected = false;
  }
  setAttribute(k, v) {
    this.attrs.set(k, String(v));
  }
  getAttribute(k) {
    return this.attrs.get(k) ?? null;
  }
  removeAttribute(k) {
    this.attrs.delete(k);
  }
  addEventListener(type, fn) {
    addMapListener(this.listeners, type, fn);
  }
  removeEventListener(type, fn) {
    removeMapListener(this.listeners, type, fn);
  }
  click() {
    dispatchMapEvent(this.listeners, { type: "click", target: this, preventDefault() {}, stopPropagation() {} });
  }
  focus() {
    globalThis.document.activeElement = this;
  }
  contains(node) {
    if (node === this) return true;
    for (const child of this.children) {
      if (child instanceof FakeElement && child.contains(node)) return true;
    }
    return false;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] ?? null;
  }
  querySelectorAll(sel) {
    const classes = [...sel.matchAll(/\.([\w-]+)/g)].map((m) => m[1]);
    const out = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (!(child instanceof FakeElement)) continue;
        if (classes.length && classes.every((c) => child.classList.contains(c))) out.push(child);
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
  setInterval: unrefInterval,
  clearInterval: globalThis.clearInterval.bind(globalThis),
  requestAnimationFrame: (cb) => unrefTimeout(() => cb(Date.now()), 0),
  addEventListener: (t, fn) => addMapListener(windowListeners, t, fn),
  removeEventListener: (t, fn) => removeMapListener(windowListeners, t, fn),
  dispatchEvent: (ev) => dispatchMapEvent(windowListeners, ev),
};
globalThis.requestAnimationFrame = globalThis.window.requestAnimationFrame;
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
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

const rulesMod = await import("../src/views/rules.ts");
const homeBatchMod = await import("../src/views/home-batch.ts");
const blockedMod = await import("../src/views/workspace-start-blocked.ts");
const { ApiError } = await import("../src/api-client.ts");
const shellMod = await import("../src/shell.ts");
const guideMod = await import("../src/guide.ts");
const { setLocale, t } = await import("../src/i18n/index.ts");

function readUi(rel) {
  return readFileSync(resolvePath(UI_SRC, rel), "utf8");
}

// ── BUG-02 + C-07：新建规则弹窗吸底与一句话快捷建规则 ──────────────────

test("BUG-02: rules modal uses flex column layout with independent scrollable body and sticky footer", () => {
  const css = readUi("views/rules.css");
  assert.match(css, /\.modal\.mr-dlg\s*\{[^}]*display:\s*flex;\s*flex-direction:\s*column;[^}]*max-height:\s*calc\(100vh - 48px\);[^}]*overflow:\s*hidden;/);
  assert.match(css, /\.mr-dlg-body\s*\{[^}]*flex:\s*1;\s*min-height:\s*0;\s*overflow-y:\s*auto;/);
  assert.match(css, /\.mr-dlg\s+\.dlg-acts\s*\{[^}]*flex-shrink:\s*0;/);

  const ts = readUi("views/rules.ts");
  assert.match(ts, /el\("div",\s*"mr-dlg-head"\)/);
  assert.match(ts, /el\("div",\s*"mr-dlg-body"\)/);
  assert.match(ts, /dlgBody\.append\(sec\)/);
  assert.match(ts, /modal\.append\(acts\)/);
});

test("C-07: parseQuickRuleDraft turns one-sentence natural language into structured rule drafts and matching samples", () => {
  const code = rulesMod.parseQuickRuleDraft("KX-#### 不翻译");
  assert.equal(code.draft.kind, "protect");
  assert.equal(code.draft.match.mode, "pattern");
  assert.equal(code.draft.match.value, "KX-####");
  assert.equal(code.sample, "KX-1111");

  const brand = rulesMod.parseQuickRuleDraft("CIVISAFE 保留原文");
  assert.equal(brand.draft.kind, "protect");
  assert.equal(brand.draft.match.mode, "contains");
  assert.equal(brand.draft.match.value, "CIVISAFE");
  assert.equal(brand.sample, "CIVISAFE");

  const whole = rulesMod.parseQuickRuleDraft("整段保留 DRAFT ONLY");
  assert.equal(whole.draft.kind, "keep");
  assert.equal(whole.draft.match.value, "DRAFT ONLY");

  const req = rulesMod.parseQuickRuleDraft("遇到表头时要求：使用名词短语");
  assert.equal(req.draft.kind, "require");
  assert.equal(req.draft.match.value, "表头");
  assert.equal(req.draft.requirement, "使用名词短语");
  assert.equal(req.sample, "表头");

  const absent = rulesMod.parseQuickRuleDraft("译文中不应出现 TBD");
  assert.equal(absent.draft.kind, "check");
  assert.equal(absent.draft.expect_kind, "absent");
  assert.equal(absent.draft.expect.value, "TBD");

  const fr = rulesMod.parseQuickRuleDraft("Ne pas traduire REF-@@##");
  assert.equal(fr.draft.kind, "protect");
  assert.equal(fr.draft.match.mode, "pattern");
  assert.equal(fr.draft.match.value, "REF-@@##");
  assert.equal(fr.sample, "REF-AA11");
});

// ── B-07：记忆库解除三层高级门锁 ─────────────────────────────────────────

test("B-07: memory library exposes folder/project scope and bidirectional sync directly without advancedMode lock", () => {
  const lib = readUi("views/library.ts");
  const addEdit = lib.split("function openAddEditModal(", 2)[1].split("function openDeleteModal(", 2)[0];
  const beforeAdv = addEdit.split("if (advancedMode)", 2)[0];

  // scopeField 和 syncRow 必须在 if (advancedMode) 之前直接进入首屏弹窗主体
  assert.match(beforeAdv, /const scopeField = createTextField\(/);
  assert.match(beforeAdv, /const syncRow = createSwitchRow\(/);
  assert.match(beforeAdv, /scopeField\.root,\s*\n\s*syncRow,/);
  // 提交 PUT / POST 时不再用 advancedMode 门控 scope
  assert.doesNotMatch(addEdit, /scope:\s*advancedMode\s*\?/);

  // 主表格列默认展示「生效范围」，不藏在 advancedMode 里
  const tableFn = lib.split("function renderTable(", 2)[1].split("function updateSelectionUi(", 2)[0];
  assert.match(tableFn, /\{ id: "scope", label: t\("生效范围"\), width: "120px" \}/);
  const colsBeforeAdv = tableFn.split("...(advancedMode", 2)[0];
  assert.ok(colsBeforeAdv.includes('{ id: "scope"'), "生效范围列应在默认表格列中直接展示");
});

// ── C-03 + BUG-04 + A-08：停掉弹窗轰炸 ──────────────────────────────────

test("C-03: guide.ts never auto-opens 3-screen tutorials on entering pages while keeping manual openGuide", async () => {
  const src = readUi("guide.ts");
  assert.doesNotMatch(src, /if \(!isTranslatePage\(id\)\)\s*void maybeAutoShowGuide/);
  assert.match(src, /setGuideEntry\(\{ label: t\("使用说明"\), onClick: \(\) => openGuide\(id\) \}\)/);

  // 调用 maybeAutoShowGuide 不应向 document.body 插入任何 .modal.guide
  const beforeCount = fakeBody.children.length;
  await guideMod.maybeAutoShowGuide("excel", () => false);
  await guideMod.maybeAutoShowGuide("rules", () => false);
  assert.equal(fakeBody.children.length, beforeCount);
});

test("BUG-04: quickstart modal merges duplicate skip/done buttons into one dismissable action supporting Escape", () => {
  const src = readUi("quickstart.ts");
  assert.doesNotMatch(src, /label:\s*t\("跳过"\)/);
  assert.match(src, /\{\s*label:\s*t\("完成"\),\s*variant:\s*"primary",\s*dismiss:\s*true,\s*onClick:\s*\(\)\s*=>\s*finish\(\)\s*\}/);
  assert.match(src, /wide:\s*true/);
});

test("C-03: switching output location to source_folder applies directly without blocking confirmation modal", () => {
  const src = readUi("views/workspace-output-location.ts");
  assert.doesNotMatch(src, /openModal\(/);
  assert.doesNotMatch(src, /确认直接放回源文件夹/);
  assert.match(src, /不会覆盖源文件/);
});

test("A-08: drop-dispatch admits supported hidden file types directly without confirmation modal", () => {
  const src = readUi("drop-dispatch.ts");
  assert.doesNotMatch(src, /openModal\(/);
  assert.doesNotMatch(src, /askToTurnOn/);
  assert.doesNotMatch(src, /要开启「\{0\}」翻译吗/);
  assert.match(src, /translation_types:\s*\{\s*visible:\s*visiblePatch\s*\}/);
});

// ── BUG-05 + BUG-10 + BUG-11 + BUG-13：壳层与拦截缺陷清零 ────────────────

test("BUG-05: toast-stack z-index sits below overlay (200), keeps pointer-events none, and avoids topbar overlap", () => {
  const css = readUi("styles/app.css");
  const overlayZ = Number(css.match(/\.overlay\s*\{[^}]*z-index:\s*(\d+)/)?.[1]);
  const toastZ = Number(css.match(/\.toast-stack\s*\{[^}]*z-index:\s*(\d+)/)?.[1]);
  assert.ok(Number.isFinite(overlayZ) && Number.isFinite(toastZ));
  assert.ok(toastZ < overlayZ, `toast-stack z-index (${toastZ}) must be lower than .overlay (${overlayZ})`);
  assert.match(css, /\.toast-stack\s*\{[^}]*pointer-events:\s*none;/);
  assert.match(css, /\.toast-slot\.ts-toast\s*\{[^}]*bottom:\s*18px;[^}]*pointer-events:\s*none;/);
});

test("BUG-10: home-batch flags unconfigured model rows neutrally without touching per-format settings", () => {
  assert.equal(homeBatchMod.batchRowNeedsModel("excel", true, true), true);
  assert.equal(homeBatchMod.batchRowNeedsModel("word", true, true), true);
  assert.equal(homeBatchMod.batchRowNeedsModel("cad", true, true), true);
  assert.equal(homeBatchMod.batchRowNeedsModel("pdf", true, true), true);
  assert.equal(homeBatchMod.batchRowNeedsModel("pdf", true, false), false);
  assert.equal(homeBatchMod.batchRowNeedsModel("excel", false, true), false);

  const src = readUi("views/home-batch.ts");
  // 未配模型时不再误标蓝，且严格保留各格式独立 recipeSummary 与「去设置 ↗」
  assert.match(src, /createChip\(\{\s*label:\s*t\("待配模型"\),\s*tone:\s*"mute"\s*\}\)/);
  assert.match(src, /surfaceRecipeSummary\(row\.surface\)/);
  assert.match(src, /onModelRoles\(repaint\)/);
});

test("BUG-11: topbar disconnected status pill avoids fit-clip and 130px truncation across zh/en/fr", async () => {
  const root = new FakeElement("div");
  root.isConnected = true;
  fakeBody.append(root);
  shellMod.mountShell(root);

  await setLocale("fr");
  shellMod.setModelPill({ label: t("未连接模型"), tone: "idle" });
  const pillFr = shellMod.modelPillElement();
  assert.ok(pillFr);
  assert.ok(pillFr.classList.contains("is-status"));
  const statusSpan = pillFr.querySelector(".pill-status");
  assert.ok(statusSpan, "disconnected status should render in .pill-status instead of clipped .pill-name");
  assert.equal(statusSpan.textContent, "Aucun modèle connecté");
  assert.equal(pillFr.querySelector(".pill-name"), null);
  assert.equal(pillFr.querySelector(".fit-clip"), null);

  // 真实模型名照常走 .pill-name.fit-clip
  shellMod.setModelPill({ label: "claude-sonnet-4-6-very-long-model-id", tone: "ok" });
  const pillModel = shellMod.modelPillElement();
  assert.ok(pillModel.querySelector(".pill-name"));
  assert.ok(pillModel.querySelector(".fit-clip"));

  await setLocale("zh");
  root.remove();
});

test("BUG-13: local model missing name/base-url guidance never asks for an API key", async () => {
  await setLocale("zh");
  const localErr = new ApiError("请先填写本地模型名称。", 400, "translation_model_missing");
  const localBaseErr = new ApiError("请先填写本地模型 Base URL。", 400, "translation_model_missing");
  const ollamaErr = new Error("请先填写 Ollama 模型名称。");
  const cloudErr = new ApiError("DeepSeek 尚未填写 API 密钥。", 400, "translation_model_missing");

  assert.equal(blockedMod.isLocalModelMissingError(localErr), true);
  assert.equal(blockedMod.isLocalModelMissingError(localBaseErr), true);
  assert.equal(blockedMod.isLocalModelMissingError(ollamaErr), true);
  assert.equal(blockedMod.isLocalModelMissingError(cloudErr), false);

  const localHintZh = blockedMod.missingModelGuidance(localErr);
  assert.match(localHintZh, /无需 API 密钥/);
  const cloudHintZh = blockedMod.missingModelGuidance(cloudErr);
  assert.match(cloudHintZh, /模型名称和 API 密钥/);

  await setLocale("fr");
  const localHintFr = blockedMod.missingModelGuidance(localErr);
  assert.match(localHintFr, /aucune clé API/i);
  await setLocale("zh");
});
