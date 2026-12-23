// node --test ui/tests/review_loop_103_w2.test.mjs
// Item 103 · Wave 1 · W2 前端复核译文闭环与无头缺陷回归测试：
//   1. B-01：确定性短词 diff（排除整句重译/单字助词/虚词）、0 模型本任务其余 N 处替换匹配、
//            打开复核弹窗保存短词后轻浮现 1 行非阻塞提示条（一键记入记忆库 + 替换其余 N 处）；
//   2. B-02：有未写回改动时按 Esc / 点 × / 点遮罩弹出防丢确认（继续编辑 / 放弃未写回改动 / 写回并关闭）；
//   3. C-06：混合 PDF 复核列表区分文字页与扫描图像页（图像页同台筛选标签 + 预览/重生成入口）；
//   4. BUG-06：failed / cancelled 且 0 产出任务禁开放亮蓝复核与导出/导入主按钮，展示准确文案；
//   5. BUG-07：× 关闭按钮独立锚定于 .rve-head 右侧槽位（不在 .rve-tools 内）、ResizeObserver 重算 textarea 高度、
//              视口高度 <= 720px 时默认折叠前文上下文；
//   6. BUG-08：按 Esc 关闭复核弹窗后，焦点安全还原至触发按钮。

import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import { dirname, resolve as resolvePath } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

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
      const RESERVED = new Set(["private", "default", "class", "function", "return", "export", "import", "package", "public", "static"]);
      const named =
        parsed && typeof parsed === "object" && !Array.isArray(parsed)
          ? Object.entries(parsed)
              .filter(([k]) => /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(k) && !RESERVED.has(k))
              .map(([k, v]) => `export const ${k} = ${JSON.stringify(v)};`)
              .join("\n")
          : "";
      return { format: "module", shortCircuit: true, source: `const _default = ${data};\nexport default _default;\n${named}` };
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

// 轻量无头 DOM 模拟（支持 classList、dataset、事件冒泡、querySelector、activeElement、ResizeObserver 回调触发）。
class MockClassList {
  constructor(el) {
    this.el = el;
  }
  _set() {
    return new Set((this.el.className || "").split(/\s+/).filter(Boolean));
  }
  _save(set) {
    this.el.className = [...set].join(" ");
  }
  add(...names) {
    const s = this._set();
    for (const n of names) if (n) s.add(n);
    this._save(s);
  }
  remove(...names) {
    const s = this._set();
    for (const n of names) s.delete(n);
    this._save(s);
  }
  toggle(name, force) {
    const s = this._set();
    const on = force === undefined ? !s.has(name) : Boolean(force);
    if (on) s.add(name);
    else s.delete(name);
    this._save(s);
    return on;
  }
  contains(name) {
    return this._set().has(name);
  }
}

class MockNode {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this.classList = new MockClassList(this);
    this.children = [];
    this.parentNode = null;
    this.style = {};
    this.dataset = {};
    this.attributes = new Map();
    this.listeners = new Map();
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.title = "";
    this.type = "";
    this.placeholder = "";
    this.tabIndex = 0;
    this.scrollHeight = 88;
    this.offsetHeight = 64;
    this.clientHeight = 60;
    this._text = "";
  }
  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur === doc.body || cur === doc.documentElement) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  get firstElementChild() {
    return this.children.find((c) => c.tagName !== "#TEXT") ?? null;
  }
  setAttribute(k, v) {
    this.attributes.set(k, String(v));
  }
  removeAttribute(k) {
    this.attributes.delete(k);
  }
  getAttribute(k) {
    return this.attributes.get(k) ?? null;
  }
  get innerHTML() {
    return this._text;
  }
  set innerHTML(v) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this._text = String(v ?? "");
  }
  appendChild(node) {
    this.append(node);
    return node;
  }
  removeChild(node) {
    node.remove();
    return node;
  }
  append(...nodes) {
    for (const n of nodes) {
      const child = typeof n === "string" ? Object.assign(new MockNode("#text"), { _text: n }) : n;
      if (child.parentNode) child.remove();
      child.parentNode = this;
      this.children.push(child);
    }
  }
  prepend(...nodes) {
    for (const n of [...nodes].reverse()) {
      const child = typeof n === "string" ? Object.assign(new MockNode("#text"), { _text: n }) : n;
      if (child.parentNode) child.remove();
      child.parentNode = this;
      this.children.unshift(child);
    }
  }
  insertBefore(node, ref) {
    if (node.parentNode) node.remove();
    const idx = this.children.indexOf(ref);
    node.parentNode = this;
    if (idx < 0) this.children.push(node);
    else this.children.splice(idx, 0, node);
  }
  replaceChildren(...nodes) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    this._text = "";
    this.append(...nodes);
  }
  replaceWith(next) {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) {
      next.parentNode = this.parentNode;
      this.parentNode.children.splice(idx, 1, next);
      this.parentNode = null;
    }
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  contains(target) {
    if (!target) return false;
    if (target === this) return true;
    return this.children.some((c) => c.contains(target));
  }
  matches(selector) {
    if (selector.startsWith(".")) {
      return selector
        .split(".")
        .filter(Boolean)
        .every((cls) => {
          if (cls.includes(":not(")) {
            const [base, rest] = cls.split(":not(");
            const excluded = rest.replace(/\)$/, "").replace(/^\./, "");
            return (!base || this.classList.contains(base)) && !this.classList.contains(excluded);
          }
          return this.classList.contains(cls);
        });
    }
    if (selector.startsWith("[") && selector.endsWith("]")) {
      const inner = selector.slice(1, -1);
      const [attr, val] = inner.split("=");
      const key = attr.replace(/^data-/, "").replace(/-([a-z])/g, (_m, c) => c.toUpperCase());
      if (val !== undefined) return this.dataset[key] === val.replace(/^["']|["']$/g, "");
      return key in this.dataset || this.attributes.has(attr);
    }
    return this.tagName === selector.toUpperCase();
  }
  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches?.(selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const c of node.children) {
        if (c.matches(selector)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null;
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type);
    if (!list) return;
    const idx = list.indexOf(fn);
    if (idx >= 0) list.splice(idx, 1);
  }
  dispatchEvent(event) {
    event.target ??= this;
    event.currentTarget = this;
    event.preventDefault ??= () => { event.defaultPrevented = true; };
    event.stopPropagation ??= () => { event.propagationStopped = true; };
    for (const fn of [...(this.listeners.get(event.type) ?? [])]) fn(event);
  }
  click() {
    if (this.disabled) return;
    this.dispatchEvent({ type: "click" });
  }
  focus() {
    doc.activeElement = this;
    this.dispatchEvent({ type: "focus" });
  }
  scrollIntoView() {}
  getBoundingClientRect() {
    return { top: 0, left: 0, width: 400, height: 40, right: 400, bottom: 40 };
  }
}

const docListeners = new Map();
const doc = {
  documentElement: new MockNode("html"),
  body: new MockNode("body"),
  activeElement: null,
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (text) => Object.assign(new MockNode("#text"), { _text: String(text) }),
  querySelector: (sel) => doc.body.querySelector(sel),
  querySelectorAll: (sel) => doc.body.querySelectorAll(sel),
  addEventListener: (type, fn) => {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
  },
  removeEventListener: (type, fn) => {
    const list = docListeners.get(type);
    if (!list) return;
    const idx = list.indexOf(fn);
    if (idx >= 0) list.splice(idx, 1);
  },
  dispatchKey: (key, extra = {}) => {
    const evt = {
      type: "keydown",
      key,
      target: doc.activeElement ?? doc.body,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() { this.propagationStopped = true; },
      ...extra,
    };
    for (const fn of [...(docListeners.get("keydown") ?? [])]) fn(evt);
    return evt;
  },
};
doc.documentElement.append(doc.body);

const resizeObservers = [];
class MockResizeObserver {
  constructor(cb) {
    this.cb = cb;
    this.observed = [];
    this.disconnected = false;
    resizeObservers.push(this);
  }
  observe(target) {
    this.observed.push(target);
  }
  unobserve() {}
  disconnect() {
    this.disconnected = true;
  }
  trigger() {
    if (!this.disconnected) this.cb([], this);
  }
}

globalThis.Element = MockNode;
globalThis.HTMLElement = MockNode;
globalThis.ResizeObserver = MockResizeObserver;
globalThis.document = doc;
globalThis.window = {
  innerWidth: 1280,
  innerHeight: 800,
  localStorage: { getItem: () => null, setItem: () => {} },
  matchMedia: () => ({ matches: true, addEventListener: () => {} }),
  setTimeout: (fn, ms, ...args) => {
    const id = globalThis.setTimeout(fn, ms, ...args);
    id?.unref?.();
    return id;
  },
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
  setInterval: (fn, ms, ...args) => {
    const id = globalThis.setInterval(fn, ms, ...args);
    id?.unref?.();
    return id;
  },
  clearInterval: globalThis.clearInterval.bind(globalThis),
  requestAnimationFrame: (cb) => {
    cb(Date.now());
    return 1;
  },
  addEventListener: () => {},
  removeEventListener: () => {},
};
globalThis.requestAnimationFrame = globalThis.window.requestAnimationFrame;
Object.defineProperty(globalThis, "navigator", {
  value: { platform: "MacIntel", clipboard: { writeText: async () => {} } },
  configurable: true,
});

const reviewEdit = await import("../src/views/tasks-review-edit.ts");
const tasksMod = await import("../src/views/tasks.ts");

function flushAsync() {
  return new Promise((resolve) => setTimeout(resolve, 25));
}

test("BUG-06: failed/cancelled zero-output tasks never enable review-edit primary controls and show accurate reason", () => {
  const failedTask = { state: "error", result: { translated_files: 0, failed_files: 2 } };
  const cancelledTask = { state: "stopped", result: { succeeded_files: 0 } };
  const okTask = { state: "completed_with_issues", result: { translated_files: 1 } };

  // 即使后端误报 available=true 但 rows=0，或 failed + 0 产出 + 不可写，前端守卫一律拒绝开放
  assert.equal(
    tasksMod.canOpenReviewEdit(failedTask, {
      available: true,
      rewritable: false,
      reason: "",
      totals: { rows: 0, review: 0, pending: 0, applied: 0 },
      rewrite: { active: false },
      max_len: 25,
    }),
    false,
  );
  assert.equal(
    tasksMod.canOpenReviewEdit(cancelledTask, { available: false, reason: "任务在生成译文前取消，暂无可复核内容。" }),
    false,
  );
  assert.equal(
    tasksMod.canOpenReviewEdit(okTask, {
      available: true,
      rewritable: true,
      reason: "",
      totals: { rows: 5, review: 2, pending: 0, applied: 0 },
      rewrite: { active: false },
      max_len: 25,
    }),
    true,
  );

  const failedReason = tasksMod.zeroOutputReviewReason(failedTask, { available: false });
  assert.match(failedReason, /失败/);
  assert.match(failedReason, /暂无可复核内容/);
  assert.doesNotMatch(failedReason, /旧版本|不完整/);

  const cancelReason = tasksMod.zeroOutputReviewReason(cancelledTask, { available: false });
  assert.match(cancelReason, /取消/);
  assert.match(cancelReason, /暂无可复核内容/);
});

test("Excel marks without a cell still count when formula items are listed", () => {
  const chip = (review) =>
    tasksMod.taskStatusChip({ state: "completed_with_issues", surface: "excel", result: { translated_files: 1, review } }).label;
  const formula = { file: "a.xlsx", worksheet: "S", cell: "E1", category: "formula_text_mismatch", severity: "needs_review" };
  assert.equal(chip({ counts: { key_info: 5 }, total_count: 5, items: [] }), "需复核 5");
  assert.equal(chip({ total_count: 6, unlocated_count: 5, items: [formula] }), "需复核 6");
  assert.equal(chip({ total_count: 1, items: [formula] }), "需复核 1");
});

test("B-01: deterministic short-term diff extracts single term and excludes whole-sentence/particle noise", () => {
  const hit = reviewEdit.extractSingleTermEdit(
    "模块由镀锌钢管横杆、竖向栏杆以及顶部扶手组成，固定在墙上。",
    "模块由镀锌钢管横杆、竖向护栏以及顶部扶手组成，固定在墙上。",
  );
  assert.deepEqual(hit && { oldFrag: hit.oldFrag, newFrag: hit.newFrag }, { oldFrag: "栏杆", newFrag: "护栏" });

  const latinHit = reviewEdit.extractSingleTermEdit(
    "Install the galvanized handrail along the rooftop platform.",
    "Install the galvanized guardrail along the rooftop platform.",
  );
  assert.deepEqual(latinHit && { oldFrag: latinHit.oldFrag, newFrag: latinHit.newFrag }, {
    oldFrag: "handrail",
    newFrag: "guardrail",
  });

  // 排除整句重译、中文单字助词、英文虚词
  assert.equal(reviewEdit.extractSingleTermEdit("安装镀锌栏杆。", "施工现场保持整洁。"), null);
  assert.equal(
    reviewEdit.extractSingleTermEdit("模块由镀锌钢管的横杆以及顶部扶手组成。", "模块由镀锌钢管之横杆以及顶部扶手组成。"),
    null,
  );
  assert.equal(
    reviewEdit.extractSingleTermEdit("Install the frame for the roof.", "Install the frame with the roof."),
    null,
  );

  const replaced = reviewEdit.replaceFragmentInText("Handrail height and handrail bolts.", "handrail", "guardrail");
  assert.equal(replaced.count, 2);
  assert.equal(replaced.text, "Guardrail height and guardrail bolts.");
});

test("BUG-07 + BUG-08 + B-02 + B-01 + C-06: review editor DOM lifecycle, ResizeObserver, Esc focus restore, unsaved rewrite modal, term bar, mixed PDF image tab", async () => {
  doc.body.replaceChildren();
  resizeObservers.length = 0;
  // 模拟窄高视口 960×620（BUG-07）
  globalThis.window.innerWidth = 960;
  globalThis.window.innerHeight = 620;

  const triggerBtn = doc.createElement("button");
  triggerBtn.textContent = "复核译文";
  doc.body.append(triggerBtn);
  triggerBtn.focus();
  assert.equal(doc.activeElement, triggerBtn);

  const savedCalls = [];
  const tmCalls = [];
  let rewriteCalled = 0;
  let undoAllCalled = 0;
  let pendingCount = 0;

  const makePage = () => ({
    task_id: "t-mixed-pdf",
    kind: "pdf",
    target_lang: "zh",
    rewritable: true,
    reason: "",
    pdf_scope: {
      total_pages: 3,
      editable_pages: 2,
      image_pages: 1,
      other_uneditable_pages: 0,
      supported_routes: ["inplace"],
    },
    files: [
      {
        key: "f1",
        name: "mixed.pdf",
        page_count: 3,
        editable_page_numbers: [1, 2],
        image_page_numbers: [3],
        rows: [
          {
            key: "p1:R1",
            source: "Le garde-corps métallique doit être fixé au mur en béton.",
            model: "金属栏杆必须牢固地固定在混凝土墙面上。",
            current: savedCalls.find((c) => c.key === "p1:R1")?.value ?? "金属栏杆必须牢固地固定在混凝土墙面上。",
            kept: false,
            pending: savedCalls.some((c) => c.key === "p1:R1"),
            applied: false,
            review: true,
            flagged: true,
            confirmed: false,
            reason: "术语待确认",
            page: 1,
            route: "inplace",
            writable: true,
            before: ["前文上下文第一段：屋顶女儿墙施工说明。"],
            after: [],
            order: 0,
            ask: null,
          },
          {
            key: "p2:R2",
            source: "Vérifier la hauteur du garde-corps sur le balcon.",
            model: "核对阳台金属栏杆安装高度。",
            current: savedCalls.find((c) => c.key === "p2:R2")?.value ?? "核对阳台金属栏杆安装高度。",
            kept: false,
            pending: savedCalls.some((c) => c.key === "p2:R2"),
            applied: false,
            review: true,
            flagged: true,
            confirmed: false,
            reason: "术语待确认",
            page: 2,
            route: "inplace",
            writable: true,
            before: [],
            after: [],
            order: 1,
            ask: null,
          },
        ],
      },
    ],
    totals: { rows: 2, review: 2, pending: pendingCount, applied: 0 },
    rewrite: { active: false },
    max_len: 25,
    asking: 0,
  });

  const fakeClient = {
    getReviewEdit: async () => makePage(),
    saveReviewEdit: async (_tid, file, key, change) => {
      savedCalls.push({ file, key, ...change });
      pendingCount = new Set(savedCalls.map((c) => c.key)).size;
      if (key === "p1:R1" && change.value?.includes("护栏")) {
        return {
          pending: pendingCount,
          term_hint: {
            old_frag: "栏杆",
            new_frag: "护栏",
            source_frag: "garde-corps",
            lang_pair: "fr-zh",
            scope: "morocco-project",
            other_count: 1,
            other_matches: [{ file: "f1", key: "p2:R2", after: "核对阳台金属护栏安装高度。" }],
          },
        };
      }
      return { pending: pendingCount };
    },
    undoAllReviewEdits: async () => {
      undoAllCalled += 1;
      savedCalls.length = 0;
      pendingCount = 0;
      return { pending: 0 };
    },
    rewriteReviewEdits: async () => {
      rewriteCalled += 1;
      return { accepted: true };
    },
    request: async (path, init) => {
      if (path === "/api/tm/entries") {
        tmCalls.push(JSON.parse(init.body));
        return { changed: true, status: "written" };
      }
      return {};
    },
    getPdfPages: async () => ({ files: [{ name: "mixed.pdf", relative_path: "mixed.pdf", pages: [] }] }),
    getPdfPageImage: async () => null,
    rerunPdfPage: async () => undefined,
  };

  let closedCalled = 0;
  const handle = reviewEdit.openReviewEditor({
    client: async () => fakeClient,
    taskId: "t-mixed-pdf",
    title: "mixed.pdf",
    describe: () => null,
    onChange: () => {},
    onClose: () => {
      closedCalled += 1;
    },
  });
  await flushAsync();

  // BUG-07a：关闭按钮 × 独立作为 .rve-head 直接子元素，不嵌套在 .rve-tools 里
  const head = doc.querySelector(".rve-head");
  const tools = doc.querySelector(".rve-tools");
  const closeBtn = doc.querySelector(".rve-close");
  assert.ok(head && tools && closeBtn);
  assert.equal(closeBtn.parentNode, head);
  assert.equal(tools.contains(closeBtn), false);

  // BUG-07b：视口 <= 720px 时前文默认折叠为 .rve-ctx-toggle
  const ctxToggle = doc.querySelector(".rve-ctx-toggle");
  assert.ok(ctxToggle, "expected collapsed context toggle on 620px viewport");

  // BUG-07c：textarea 绑定 ResizeObserver，宽度变化后自动重算高度（含边框补偿不裁切）
  const textarea = doc.querySelector(".rve-input");
  assert.ok(textarea);
  assert.ok(resizeObservers.some((obs) => obs.observed.includes(textarea) && !obs.disconnected));
  textarea.scrollHeight = 140;
  resizeObservers.at(-1).trigger();
  assert.equal(textarea.style.height, "146px");

  // C-06：混合 PDF 同台出现「图像页 1」筛选胶囊
  const filterBtns = doc.querySelectorAll(".f");
  const imgTab = filterBtns.find((b) => !b.hidden && b.textContent.includes("图像页"));
  assert.ok(imgTab, "expected PDF image pages filter tab");

  // BUG-08：0 修改时按 Esc 直接关闭并把焦点安全还原至 triggerBtn
  doc.dispatchKey("Escape");
  assert.equal(closedCalled, 1);
  assert.equal(doc.activeElement, triggerBtn);

  // 重新打开测试 B-01（短词 1 行提示条 + 一键记入记忆库 + 0 模型替换其余 1 处）和 B-02（未写回关窗防丢确认）
  triggerBtn.focus();
  closedCalled = 0;
  const handle2 = reviewEdit.openReviewEditor({
    client: async () => fakeClient,
    taskId: "t-mixed-pdf",
    title: "mixed.pdf",
    describe: () => null,
    onChange: () => {},
    onClose: () => {
      closedCalled += 1;
    },
  });
  await flushAsync();

  const input2 = doc.querySelector(".rve-input");
  input2.value = "金属护栏必须牢固地固定在混凝土墙面上。";
  input2.dispatchEvent({ type: "input" });
  // 按 Ctrl+Enter 保存并进入下一条
  doc.dispatchKey("Enter", { ctrlKey: true });
  await flushAsync();

  const termBar = doc.querySelector(".rve-term-bar");
  assert.ok(termBar, "expected non-blocking 1-line term hint bar after short-term save");
  assert.match(termBar.textContent, /栏杆.*护栏/);
  assert.match(termBar.textContent, /garde-corps/);

  // 一键记入记忆库
  const rememberBtn = termBar.querySelectorAll("button").find((b) => b.textContent.includes("记入记忆库"));
  assert.ok(rememberBtn);
  rememberBtn.click();
  await flushAsync();
  assert.equal(tmCalls.length, 1);
  assert.equal(tmCalls[0].source_text, "garde-corps");
  assert.equal(tmCalls[0].target_text, "护栏");
  assert.equal(tmCalls[0].scope, "morocco-project");

  // 一键 0 模型替换本任务其余 1 处
  const termBarAfterMem = doc.querySelector(".rve-term-bar");
  const replaceBtn = termBarAfterMem.querySelectorAll("button").find((b) => b.textContent.includes("替换本任务其余"));
  assert.ok(replaceBtn);
  replaceBtn.click();
  await flushAsync();
  assert.equal(savedCalls.some((c) => c.key === "p2:R2" && c.value === "核对阳台金属护栏安装高度。"), true);

  // B-02：此时有未写回改动，按 Esc 不直接销毁弹窗，而是弹出防丢确认（含 3 个动作）
  doc.dispatchKey("Escape");
  assert.equal(closedCalled, 0, "should prompt before closing when pending edits are not written back");
  const modal = doc.querySelector(".modal");
  assert.ok(modal, "expected unsaved-rewrite confirmation modal");
  const modalButtons = modal.querySelectorAll("button");
  const labels = modalButtons.map((b) => b.textContent);
  assert.ok(labels.some((l) => l.includes("继续编辑")));
  assert.ok(labels.some((l) => l.includes("放弃未写回改动")));
  const writeAndCloseBtn = modalButtons.find((b) => lIncludes(b.textContent, "写回并关闭"));
  assert.ok(writeAndCloseBtn);

  // 点击「写回并关闭」→ 触发 rewriteReviewEdits 并关闭，焦点回到 triggerBtn
  writeAndCloseBtn.click();
  await flushAsync();
  assert.equal(rewriteCalled, 1);
  assert.equal(undoAllCalled, 0);
  assert.equal(closedCalled, 1);
  assert.equal(doc.activeElement, triggerBtn);
  handle.close();
  handle2.close();
});

function lIncludes(text, needle) {
  return String(text || "").includes(needle);
}
