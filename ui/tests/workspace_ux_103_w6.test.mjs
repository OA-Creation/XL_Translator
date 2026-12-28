// node --test ui/tests/workspace_ux_103_w6.test.mjs
// Item 103 Wave 2 · W6 工作台主视图瘦身、PDF/CAD 右栏精简、C-13 收纳、非阻断内联续译、
// 无共享连接劝退弹窗、完成卡一键复核、默认收起高级与 BUG-01/BUG-03 回归验证。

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
      if (path.endsWith("workspace.ts")) source += "\nexport { openWorkspaceTask };";
      source = source.replaceAll("import.meta.env.DEV", "false");
      return nextLoad(url, { ...context, source });
    }
    return nextLoad(url, context);
  },
});

// 极简无头 DOM 桩，用于真实执行 workspace / workspace-pdf-route / workspace-resume-modal 的渲染函数。
class FakeText {
  constructor(text) {
    this.nodeType = 3;
    this.textContent = String(text ?? "");
    this.parentNode = null;
  }
  remove() {
    this.parentNode?.removeChild(this);
  }
}

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = new Map();
    this.listeners = new Map();
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {}, getPropertyValue: () => "", display: "" };
    this._class = "";
    this._text = "";
    this.value = "";
    this.type = "";
    this.disabled = false;
    this.tabIndex = 0;
    this.classList = {
      add: (...names) => {
        const s = new Set(this._words());
        names.filter(Boolean).forEach((n) => s.add(n));
        this._class = [...s].join(" ");
      },
      remove: (...names) => {
        const s = new Set(this._words());
        names.forEach((n) => s.delete(n));
        this._class = [...s].join(" ");
      },
      toggle: (name, force) => {
        const s = new Set(this._words());
        const next = force === undefined ? !s.has(name) : Boolean(force);
        if (next) s.add(name);
        else s.delete(name);
        this._class = [...s].join(" ");
        return next;
      },
      contains: (name) => this._words().includes(name),
    };
  }
  _words() {
    return this._class.split(/\s+/).filter(Boolean);
  }
  get className() {
    return this._class;
  }
  set className(v) {
    this._class = String(v || "");
  }
  get textContent() {
    return this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    const s = String(v ?? "");
    this.children = s ? [new FakeText(s)] : [];
  }
  get firstChild() {
    return this.children[0] ?? null;
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n == null) continue;
      const child = typeof n === "string" ? new FakeText(n) : n;
      if (child.parentNode) child.remove();
      child.parentNode = this;
      this.children.push(child);
    }
  }
  appendChild(n) {
    this.append(n);
    return n;
  }
  prepend(...nodes) {
    const items = nodes
      .filter((n) => n != null)
      .map((n) => {
        const child = typeof n === "string" ? new FakeText(n) : n;
        if (child.parentNode) child.remove();
        child.parentNode = this;
        return child;
      });
    this.children.unshift(...items);
  }
  insertBefore(node, ref) {
    const idx = ref ? this.children.indexOf(ref) : -1;
    if (idx < 0) {
      this.append(node);
      return node;
    }
    if (node.parentNode) node.remove();
    node.parentNode = this;
    this.children.splice(idx, 0, node);
    return node;
  }
  removeChild(node) {
    this.children = this.children.filter((c) => c !== node);
    node.parentNode = null;
    return node;
  }
  remove() {
    this.parentNode?.removeChild(this);
  }
  setAttribute(k, v) {
    this.attrs.set(String(k), String(v));
  }
  setAttributeNS(_ns, k, v) {
    this.setAttribute(k, v);
  }
  getAttribute(k) {
    return this.attrs.has(k) ? this.attrs.get(k) : null;
  }
  removeAttribute(k) {
    this.attrs.delete(k);
  }
  addEventListener(type, fn) {
    (this.listeners.get(type) ?? this.listeners.set(type, []).get(type)).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type);
    if (list) this.listeners.set(type, list.filter((f) => f !== fn));
  }
  click() {
    for (const fn of [...(this.listeners.get("click") ?? [])]) fn({ target: this, preventDefault() {}, stopPropagation() {} });
  }
  focus() {}
  getBoundingClientRect() {
    return { top: 0, left: 0, right: 200, bottom: 24, width: 200, height: 24 };
  }
  querySelectorAll(selector) {
    const parts = String(selector).split(",").map((p) => p.trim());
    const matchOne = (node, sel) => {
      if (!node || node instanceof FakeText) return false;
      if (sel.startsWith(".")) return sel.slice(1).split(".").every((c) => node.classList.contains(c));
      if (sel.startsWith("[")) {
        const [name, rawVal] = sel.slice(1, -1).split("=");
        if (rawVal === undefined) return node.attrs.has(name);
        return node.getAttribute(name) === rawVal.replace(/^["']|["']$/g, "");
      }
      return sel === "*" || node.tagName === sel.toUpperCase();
    };
    if (parts.every((p) => p.startsWith(":scope >"))) {
      const inner = parts.map((p) => p.slice(":scope >".length).trim());
      return this.children.filter((c) => inner.some((s) => matchOne(c, s)));
    }
    const out = [];
    const walk = (node) => {
      for (const child of node.children ?? []) {
        if (child instanceof FakeText) continue;
        if (parts.some((s) => matchOne(child, s))) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] ?? null;
  }
}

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
const storage = new Map();
globalThis.window = {
  localStorage: {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
  },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  setTimeout: unrefTimeout,
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
  setInterval: unrefInterval,
  clearInterval: globalThis.clearInterval.bind(globalThis),
  requestAnimationFrame: (cb) => unrefTimeout(() => cb(Date.now()), 0),
  addEventListener: () => {},
  removeEventListener: () => {},
  getComputedStyle: () => ({ font: "12px sans-serif", paddingLeft: "0", paddingRight: "0" }),
};
globalThis.requestAnimationFrame = globalThis.window.requestAnimationFrame;
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.Element = FakeElement;
globalThis.HTMLElement = FakeElement;
globalThis.document = {
  documentElement: new FakeElement("html"),
  body: new FakeElement("body"),
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  createTextNode: (text) => new FakeText(text),
  addEventListener: () => {},
  removeEventListener: () => {},
  querySelector: () => null,
  querySelectorAll: () => [],
};

const workspace = await import("../src/views/workspace.ts");
const pdfRoute = await import("../src/views/workspace-pdf-route.ts");
const resumeMod = await import("../src/views/workspace-resume-modal.ts");
const { setLocale } = await import("../src/i18n/index.ts");
const { createTraditionalConverter } = await import("../src/i18n/zh-hant.ts");

const CJK_RE = /[\u4e00-\u9fff]/;

test("BUG-01 & BUG-03: CSS eliminates 980px horizontal overflow, stacks narrow workspace cleanly, and pads right sidebar", () => {
  const appCss = readFileSync(resolvePath(UI_SRC, "styles/app.css"), "utf8");
  const wsCss = readFileSync(resolvePath(UI_SRC, "views/workspace.css"), "utf8");

  assert.ok(!appCss.includes("min-width: 980px"), "app.css must not hardcode min-width: 980px on .app-shell");
  assert.ok(appCss.includes("min-width: 0;"), ".app-shell should allow shrinking below 980px");

  const narrowBlock = wsCss.slice(wsCss.indexOf("@media (max-width: 999px)"));
  assert.ok(narrowBlock.includes("overflow-x: hidden"), "narrow .ws must prevent horizontal overflow");
  assert.ok(narrowBlock.includes(".ws-main { flex: none; min-height: auto;"), "narrow .ws-main must not collapse under .ws-side");
  assert.ok(wsCss.includes("padding: 4px 4px 28px;"), ".ws-side-scroll must pad bottom above .rp-foot");
  assert.ok(wsCss.includes("scroll-padding-bottom: 24px;"), ".ws-side-scroll must keep bottom fold clear of .rp-foot");
});

test("C-05 + C-13 ②: PDF route renders 1 plain-language summary without module jargon, and preserves compressed PDF in 高级", async () => {
  await setLocale("zh");
  const cases = [
    pdfRoute.summarizePdfRoutePlan({ textMissing: true, caps: null, counts: { text: 0, drawing: 0, scan: 0 }, loading: false, known: false, fileCount: 0 }),
    pdfRoute.summarizePdfRoutePlan({ textMissing: false, caps: { word_component: false, inplace_component: false, babeldoc_component: false, office_engine: "", image_model_ready: true }, counts: { text: 5, drawing: 0, scan: 0 }, loading: false, known: true, fileCount: 1 }),
    pdfRoute.summarizePdfRoutePlan({ textMissing: false, caps: { word_component: true, inplace_component: true, babeldoc_component: true, office_engine: "word", image_model_ready: false }, counts: { text: 10, drawing: 2, scan: 3 }, loading: false, known: true, fileCount: 1 }),
    pdfRoute.summarizePdfRoutePlan({ textMissing: false, caps: { word_component: true, inplace_component: true, babeldoc_component: true, office_engine: "word", image_model_ready: true }, counts: { text: 18, drawing: 5, scan: 7 }, loading: false, known: true, fileCount: 1 }),
    pdfRoute.summarizePdfRoutePlan({ textMissing: false, caps: { word_component: true, inplace_component: true, babeldoc_component: true, office_engine: "word", image_model_ready: true }, counts: { text: 12, drawing: 0, scan: 0 }, loading: false, known: true, fileCount: 1 }),
    pdfRoute.summarizePdfRoutePlan({ textMissing: false, caps: null, counts: { text: 0, drawing: 0, scan: 0 }, loading: false, known: false, fileCount: 0 }),
  ];

  // 没选文件、什么都不缺时不写话：怎么选由「翻译方式」的「?」说（maple 2026-12-28）。
  assert.equal(cases[5].text, "");
  for (const item of cases.slice(0, 5)) {
    assert.ok(item.text.length > 5);
    assert.ok(!/PyMuPDF|BabelDOC|LibreOffice/i.test(item.text), `internal module name leaked: ${item.text}`);
  }
  assert.equal(cases[0].action, "connect_model");
  assert.equal(cases[1].action, "install_pdf");
  assert.equal(cases[2].action, "setup_image_model");
  assert.ok(cases[3].text.includes("30") && cases[3].text.includes("5") && cases[3].text.includes("7"));

  const pdfRouteSrc = readFileSync(resolvePath(UI_SRC, "views/workspace-pdf-route.ts"), "utf8");
  assert.ok(!pdfRouteSrc.includes("route-plan-head"), "PDF first screen should no longer render complex .route-plan matrix");

  // 「生成压缩 PDF」完整保留在 PDF 高级折叠区，「审核档位」在 PDF 首屏。
  const pdfFold = workspace.buildAdvancedFold("pdf", workspace.stateOf("pdf"), false);
  assert.ok(pdfFold);
  assert.ok(pdfFold.textContent.includes("生成压缩 PDF"), "生成压缩 PDF must stay inside PDF 高级");
  assert.ok(!pdfFold.textContent.includes("审核档位"), "审核档位 belongs on the first screen, not inside PDF 高级");
});

test("C-13 ③: Excel 高级 houses review-mark custom color swatches and toggles visibility with reviewMark switch", async () => {
  await setLocale("zh");
  const st = workspace.stateOf("excel");

  st.toggles.set("reviewMark", true);
  const foldOn = workspace.buildAdvancedFold("excel", st, false);
  const colorsOn = foldOn.querySelector(".ws-review-colors");
  assert.ok(colorsOn, "review color palette must render inside Excel 高级 when reviewMark is ON");
  const inputs = colorsOn.querySelectorAll(".ws-swatch-input");
  assert.equal(inputs.length, 2, "expected 2 custom review color pickers");

  st.toggles.set("reviewMark", false);
  const foldOff = workspace.buildAdvancedFold("excel", st, false);
  assert.equal(foldOff.querySelector(".ws-review-colors"), null, "review color palette must collapse when reviewMark is OFF");
  st.toggles.set("reviewMark", true);
});

test("C-08: CAD 高级 keeps 4 core control areas and drops 4 outside-order dropdowns & scale inputs", async () => {
  await setLocale("zh");
  const cadFold = workspace.buildAdvancedFold("cad", workspace.stateOf("cad"), false);
  assert.ok(cadFold);
  const content = cadFold.textContent;
  assert.ok(content.includes("源语言"), "CAD 高级 keeps source language");
  assert.ok(content.includes("图块名") && content.includes("图层名"), "CAD 高级 keeps lock blocks/layers");
  assert.ok(content.includes("译文字体") && content.includes("输出图纸版本"), "CAD 高级 keeps font & DWG version");
  assert.ok(content.includes("复制同名附属文件") && content.includes("翻译文件名"), "CAD 高级 keeps copy related files & filename translation");

  assert.ok(!content.includes("图框外先放"), "CAD 高级 must drop 4 outside-order dropdowns");
  assert.ok(!content.includes("初始字号比例"), "CAD 高级 must drop scale ratio selectors");
  assert.ok(!content.includes("双语放不下时允许缩小原文"), "CAD 高级 must drop shrink-source switch");
  assert.ok(!content.includes("另存一份 DXF"), "CAD 高级 must drop keep-work-DXF switch");
});

test("B-03 + C-09 + C-07: 高级 defaults collapsed, holds source language with non-auto meta hint, drops .recipe, adds custom language option & terms shortcut", async () => {
  await setLocale("zh");
  const st = workspace.stateOf("word");
  st.advancedOpen = true;
  st.advancedTouched = false;
  workspace.enterAdvancedFold("word", st);
  assert.equal(st.advancedOpen, false, "enterAdvancedFold must default to collapsed on first visit");

  st.sourceLang = "auto";
  const foldAuto = workspace.buildAdvancedFold("word", st, false);
  assert.equal(foldAuto.querySelector(".fold-h")?.getAttribute("aria-expanded"), "false");
  assert.ok(foldAuto.textContent.includes("源语言"), "source language lives inside 高级");
  assert.ok(!foldAuto.querySelector(".fold-meta")?.textContent.includes("源语言："));

  st.sourceLang = "fr";
  const foldManual = workspace.buildAdvancedFold("word", st, false);
  assert.ok(
    foldManual.querySelector(".fold-meta")?.textContent.includes("源语言："),
    "manual non-auto source language must show light hint in 高级 meta",
  );
  st.sourceLang = "auto";

  // Target language options include '+ 添加自定义语言…' at end.
  const opts = workspace.targetLanguageOptionsWithAdd([{ code: "en", display_name: "英文" }]);
  assert.equal(opts.at(-1)?.code, workspace.ADD_CUSTOM_LANGUAGE_CODE);
  assert.equal(opts.at(-1)?.display_name, "+ 添加自定义语言…");

  // Right sidebar removes .recipe top summary card & includes 管理术语与规则 ↗ shortcut; surfaceRecipeSummary preserved.
  const wsSrc = readFileSync(resolvePath(UI_SRC, "views/workspace.ts"), "utf8");
  const colRight = wsSrc.slice(wsSrc.indexOf("function buildColRight"), wsSrc.indexOf("function recipeParts"));
  assert.ok(!colRight.includes("buildRecipe("), "right sidebar must not mount redundant .recipe card");
  assert.ok(colRight.includes("buildTermsRulesShortcut()"), "right sidebar must mount 管理术语与规则 ↗ shortcut");
  assert.ok(workspace.surfaceRecipeSummary("cad").length > 0, "surfaceRecipeSummary export must remain working");
});

test("B-06: inline resume bar replaces blocking modal, defaults resumable batches to resume, and toggles cleanly", async () => {
  await setLocale("zh");
  const resumableInfo = {
    target_lang: "en",
    candidates: [{ dir: "/tmp/out_1", label: "2026-12-10 10:00", timestamp: "20261210_1000" }],
    selected_dir: "/tmp/out_1",
    files: [{ path: "/tmp/a.xlsx", status: "partial", matched_output: "/tmp/out_1/a.xlsx", untranslated_count: 12, page_done: null, page_total: null }],
    summary: { full: 0, partial: 1, none: 0, found: 0, diverged: 0, page_done: null, page_total: null, last_task_stopped: true, last_time_label: "10:00" },
    ledger: null,
  };
  const allDoneInfo = {
    ...resumableInfo,
    summary: { ...resumableInfo.summary, full: 1, partial: 0 },
  };
  const pdfNoPagesInfo = {
    ...resumableInfo,
    summary: { ...resumableInfo.summary, page_total: 0, page_done: 0 },
  };

  assert.equal(resumeMod.canAutoResume("excel", resumableInfo), true);
  assert.equal(resumeMod.canAutoResume("excel", allDoneInfo), false);
  assert.equal(resumeMod.canAutoResume("pdf", pdfNoPagesInfo), false);

  const st = workspace.stateOf("excel");
  st.targetLang = "en";
  st.resumeInfo = resumableInfo;
  st.resumeDetectedLang = "en";
  st.resumeDecision = "resume";
  st.resumeNoticeDismissed = false;

  const resumeBar = resumeMod.buildResumeInlineBar("excel", st);
  assert.ok(resumeBar?.classList.contains("resume-banner"));
  assert.ok(resumeBar.textContent.includes("已自动启用断点续译"));
  assert.ok(resumeBar.textContent.includes("重新完整翻译"));

  // Switch to full retranslate inline without popping any modal.
  resumeBar.querySelector(".resume-link")?.click();
  assert.equal(st.resumeDecision, "fresh");
  const freshBar = resumeMod.buildResumeInlineBar("excel", st);
  assert.ok(freshBar?.classList.contains("resume-dismiss"));
  assert.ok(freshBar.textContent.includes("恢复断点续译"));

  // Verify runScan and submitAfterResumeCheck no longer invoke showResumeModal.
  const wsSrc = readFileSync(resolvePath(UI_SRC, "views/workspace.ts"), "utf8");
  assert.ok(!wsSrc.includes("showResumeModal("), "workspace.ts must not call blocking showResumeModal");
});

test("A-06 & C-06: shared connection modal is removed and completion card offers 复核这 N 处 button", () => {
  const wsSrc = readFileSync(resolvePath(UI_SRC, "views/workspace.ts"), "utf8");
  assert.ok(!wsSrc.includes("function showTaskRiskModal"), "shared API connection blocking modal must be removed");
  assert.ok(
    wsSrc.includes('const token = preflight.requires_confirmation ? (preflight.confirmation_token ?? "") : "";'),
    "preflight confirmation token must pass through automatically without modal",
  );
  const resultCard = wsSrc.slice(wsSrc.indexOf("function buildResultCard"), wsSrc.indexOf("function buildColLeft"));
  assert.ok(resultCard.includes('t("复核这 {0} 处"'), "completion card must provide one-click 复核这 N 处 action");
  assert.ok(
    wsSrc.includes("const reviewCount = completionReviewCount(surface, result);"),
    "finishTask must compute completion card reviewCount via completionReviewCount",
  );
});

test("completionReviewCount keeps counting issues when formula items are the only review items", () => {
  const issues = [1, 2, 3].map((n) => ({ file: `${n}.xlsx`, severity: "needs_review" }));
  const count = (counts, total_count) => workspace.completionReviewCount("excel", { issues, review: { counts, total_count } });
  assert.equal(count({}, 0), 3);
  assert.equal(count({ formula_text_mismatch: 1 }, 1), 4);
  assert.equal(count({ key_info: 5, formula_text_mismatch: 1 }, 6), 6);
});

test("completionReviewCount does not double-count PDF pageProblems and keeps non-PDF counts", () => {
  // PDF summary with review=2 and pageProblems=2 (1 failed + 1 suspect) covering the same two items -> 2.
  assert.equal(
    workspace.completionReviewCount("pdf", {
      review: { total_count: 2 },
      file_results: [
        { output: "/out/doc.pdf", success: true, placeholder_page_count: 1, suspect_adopted_page_count: 1 },
      ],
    }),
    2,
  );

  // Real PDF backend shape: no review object, 2 issues for the 1 failed page + 1 suspect page -> 2 (was 4).
  assert.equal(
    workspace.completionReviewCount("pdf", {
      file_results: [
        { output: "/out/doc.pdf", success: true, placeholder_page_count: 1, suspect_adopted_page_count: 1 },
      ],
      issues: [
        { file: "doc.pdf", location_label: "第 1 页", severity: "needs_review", problem: "失败占位页" },
        { file: "doc.pdf", location_label: "第 2 页", severity: "needs_review", problem: "有疑点" },
      ],
    }),
    2,
  );

  // PDF with an extra issue beyond pageProblems (e.g. page 3 overflow) -> 3, matching task detail list.
  assert.equal(
    workspace.completionReviewCount("pdf", {
      file_results: [
        { output: "/out/doc.pdf", success: true, placeholder_page_count: 1, suspect_adopted_page_count: 1 },
      ],
      issues: [
        { file: "doc.pdf", location_label: "第 1 页", severity: "needs_review", problem: "失败占位页" },
        { file: "doc.pdf", location_label: "第 2 页", severity: "needs_review", problem: "有疑点" },
        { file: "doc.pdf", location_label: "第 3 页", severity: "needs_review", problem: "空间不足" },
      ],
    }),
    3,
  );

  // PDF with two issues on the same page merges to 1 location, matching tasks.ts reviewRows.
  assert.equal(
    workspace.completionReviewCount("pdf", {
      file_results: [
        { output: "/out/doc.pdf", success: true, placeholder_page_count: 1, suspect_adopted_page_count: 1 },
      ],
      issues: [
        { file: "doc.pdf", location_label: "第 1 页", severity: "needs_review", problem: "回退图像翻译" },
        { file: "doc.pdf", location_label: "第 1 页", severity: "needs_review", problem: "失败占位页" },
        { file: "doc.pdf", location_label: "第 2 页", severity: "needs_review", problem: "有疑点" },
      ],
    }),
    2,
  );

  // Stopped PDF without issues array still falls back to pageProblems.
  assert.equal(
    workspace.completionReviewCount("pdf", {
      file_results: [
        { output: "/out/doc.pdf", success: true, placeholder_page_count: 1, suspect_adopted_page_count: 1 },
      ],
    }),
    2,
  );

  // Non-PDF tasks keep their exact current counts.
  assert.equal(
    workspace.completionReviewCount("excel", {
      review: { counts: { missing: 2, residual: 1 }, total_count: 3 },
      issues: [
        { severity: "needs_review" },
        { severity: "needs_review" },
        { severity: "needs_review" },
      ],
      file_results: [{ output: "/out/a.xlsx", success: true }],
    }),
    3,
  );
  assert.equal(
    workspace.completionReviewCount("word", {
      review: { counts: { needs_review: 2, resolved: 1, info: 1 }, total_count: 4 },
      issues: [
        { severity: "needs_review" },
        { severity: "needs_review" },
        { severity: "resolved" },
        { severity: "info" },
      ],
      file_results: [{ output: "/out/a.docx", success: true }],
    }),
    2,
  );
  assert.equal(
    workspace.completionReviewCount("cad", {
      issues: [
        { severity: "needs_review" },
        { severity: "needs_review" },
        { severity: "info" },
      ],
      file_results: [{ output: "/out/a.dwg", success: true }],
    }),
    2,
  );
});

test("ui-103-w6-workspace.json covers zh / en / fr / zh-Hant cleanly with valid punctuation", async () => {
  const catalogPath = resolvePath(UI_SRC, "i18n/catalog/ui-103-w6-workspace.json");
  const catalog = JSON.parse(readFileSync(catalogPath, "utf8"));
  assert.ok(Object.keys(catalog).length >= 20);
  for (const [key, entry] of Object.entries(catalog)) {
    assert.ok(typeof entry.en === "string" && entry.en.trim().length > 0, `missing en for ${key}`);
    assert.ok(typeof entry.fr === "string" && entry.fr.trim().length > 0, `missing fr for ${key}`);
    assert.ok(!CJK_RE.test(entry.en), `CJK leaked in en for ${key}`);
    assert.ok(!CJK_RE.test(entry.fr), `CJK leaked in fr for ${key}`);
    // 法文标点：冒号与分号前必须为不换行空格 U+00A0（排除 URL/时间等）。
    if (entry.fr.includes(":")) assert.ok(entry.fr.includes("\u00a0:"), `fr colon needs NBSP in ${key}`);
    if (entry.fr.includes(";")) assert.ok(entry.fr.includes("\u00a0;"), `fr semicolon needs NBSP in ${key}`);
  }

  await setLocale("en");
  assert.equal(workspace.targetLanguageOptionsWithAdd([]).at(-1)?.display_name, "+ Add custom language…");
  await setLocale("fr");
  assert.equal(workspace.targetLanguageOptionsWithAdd([]).at(-1)?.display_name, "+ Ajouter une langue personnalisée…");

  await setLocale("zh");
  const zhHant = createTraditionalConverter((s) => s.replaceAll("术语", "術語").replaceAll("规则", "規則").replaceAll("翻译", "翻譯"));
  assert.equal(zhHant("管理术语与规则 ↗"), "管理術語与規則 ↗");
});

test("启动响应已失败时显示一次失败横幅并清除旧续译选择", (t) => {
  const st = workspace.stateOf("excel");
  const previous = { ...st };
  t.after(() => Object.assign(st, previous));
  st.resumeInfo = { output_dir: "/previous" };
  st.resumeDecision = "resume";
  const banners = [];
  st.renderer = () => {
    if (st.showBanner) banners.push(st.bannerInfo.tone);
  };

  workspace.adoptStartedTask("excel", {
    task_id: "instant-error", surface: "excel", terminal: true, state: "error",
    result: { message: "测试失败" },
  });

  assert.deepEqual(banners, ["fail"]);
  assert.equal(st.resumeInfo, null);
  assert.equal(st.resumeDecision, null);
  assert.equal(st.task.watcherActive, false);
});

test("批量启动响应已完成时逐页显示结果并保留文件状态", (t) => {
  const tasks = ["excel", "word"].map((surface) => {
    const st = workspace.stateOf(surface);
    const previous = { ...st };
    t.after(() => Object.assign(st, previous));
    const file = { name: surface, file_id: surface, path: "/input/" + surface };
    st.files = [file];
    st.selected = new Set([file.path]);
    return {
      task_id: "batch-" + surface, surface, terminal: true, state: "done",
      result: { output_dir: "/batch", file_results: [{ ...file, success: true, output: "/batch/" + surface }] },
    };
  });

  workspace.adoptBatchTasks("/batch", tasks);

  for (const { surface } of tasks) {
    const st = workspace.stateOf(surface);
    assert.equal(st.showBanner, true);
    assert.equal(st.bannerInfo.hasOutput, true);
    assert.ok(st.task.fileProgress.has(surface));
    assert.ok(st.fileOutcomes.has(surface));
    assert.equal(st.task.watcherActive, false);
  }
});

test("重开运行中任务时只显示一次快照和事件流中编号相同的日志", async (t) => {
  const st = workspace.stateOf("excel");
  const previous = { ...st };
  t.after(() => Object.assign(st, previous));
  const task = {
    task_id: "replay", surface: "excel", terminal: false, state: "running",
    logs: [{ event_id: 1, message: "准备中" }],
  };
  t.mock.method(workspace.client, "connect", async () => {});
  t.mock.method(workspace.client, "getTask", async () => task);
  t.mock.method(workspace.client, "request", async () => ({}));
  const connected = Promise.withResolvers();
  const finished = Promise.withResolvers();
  t.after(() => finished.resolve(3));
  t.mock.method(workspace.client, "streamTask", async (_, emit) => {
    connected.resolve(emit);
    return finished.promise;
  });

  await workspace.openWorkspaceTask("excel", task.task_id, () => true);
  const emit = await connected.promise;
  const log = (id) => emit({ id, type: "log", data: { message: "准备中" } });
  const snapshot = st.task.logs[0];
  log(1);
  assert.deepEqual(st.task.logs, [snapshot]);
  emit({ id: 2, type: "progress", data: { overall_percent: 42 } });
  assert.equal(st.task.percent, 42);
  log(3);
  log(3);
  assert.deepEqual(st.task.logs.map((line) => line.message), ["准备中", "准备中"]);
});
