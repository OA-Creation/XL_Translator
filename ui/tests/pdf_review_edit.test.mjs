// node ui/tests/pdf_review_edit.test.mjs —— PDF 复核译文前端双入口单测：
//   1. findTargetItem 对 PDF 页级汇总行（无 copyText，location = "第 3 页" / page = 3）
//      准确命中该页第一条待复核译文，且同原文按 file.key + row.key 独立区分；
//   2. 混合 PDF 边界说明文案生成逻辑（全文字页不显示多余边界条，含图像页/其他页清晰展示计数）；
//   3. 工作区逐页审核表「改文字」按钮显示判定逻辑：严格只对需复核的可编辑文字页显示，
//      已通过无需复核的文字页与图像翻译页绝不显示；
//   4. row.writable === false 禁用编辑逻辑与 overflow_count / skipped_count 完成提示文案，
//      以及任务详情复核行分类与短页码标规则。

import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import { dirname, resolve as resolvePath } from "node:path";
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
      return {
        format: "module",
        shortCircuit: true,
        source: `export default ${data};`,
      };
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

// 极简 window/document 桩，满足 i18n 与模块初始化（不启动任何 GUI 窗口）。
globalThis.window = {
  localStorage: { getItem: () => null, setItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  setTimeout: globalThis.setTimeout.bind(globalThis),
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
  setInterval: globalThis.setInterval.bind(globalThis),
  clearInterval: globalThis.clearInterval.bind(globalThis),
  requestAnimationFrame: (cb) => globalThis.setTimeout(() => cb(Date.now()), 0),
};
globalThis.requestAnimationFrame = globalThis.window.requestAnimationFrame;
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.document = {
  documentElement: { lang: "zh-CN", classList: { toggle: () => {}, add: () => {}, remove: () => {} } },
  addEventListener: () => {},
  removeEventListener: () => {},
  querySelector: () => null,
};

const helpers = await import("../src/review-edit/pdf-helpers.ts");
const { findTargetItem } = await import("../src/views/tasks-review-edit.ts");
const { setLocale } = await import("../src/i18n/index.ts");

function makeRow(overrides = {}) {
  return {
    key: "p1:R0001",
    source: "COUPURE GÉNÉRALE",
    model: "总断路器",
    current: "总断路器",
    kept: false,
    pending: false,
    applied: false,
    review: false,
    flagged: false,
    confirmed: false,
    reason: "",
    count: 1,
    issue: null,
    location: "第 1 页",
    page: 1,
    row_id: "R0001",
    route: "inplace",
    writable: true,
    before: [],
    after: [],
    order: 0,
    ask: null,
    ...overrides,
  };
}

function makeItem(fileName, rowOverrides = {}, fileOverrides = {}) {
  const file = { key: `fk_${fileName}`, name: fileName, rows: [], ...fileOverrides };
  const row = makeRow(rowOverrides);
  return { file, row, id: `${file.key}\u0000${row.key}` };
}

function makePdfPage(overrides = {}) {
  return {
    page_number: 1,
    status: "skipped_oversize",
    review_status: "skipped",
    attempts: 0,
    placeholder: false,
    error: "",
    review_summary: "",
    pending_action: "",
    user_skipped: false,
    skipped_oversize: true,
    inplace_requested: false,
    inplace_status: "",
    inplace_written: 0,
    inplace_kept: 0,
    inplace_review: 0,
    inplace_overflow: 0,
    inplace_untranslated: 0,
    inplace_term_review: 0,
    inplace_review_items: [],
    inplace_message: "",
    quality_flagged: false,
    quality_message: "",
    emergency_ratio_normalized: false,
    has_source_image: false,
    has_translated_image: false,
    has_previous_image: false,
    ...overrides,
  };
}

// ---------------------------------------------------------------------------
// 1. findTargetItem 对 PDF 页级汇总行定位与逐处独立粒度
// ---------------------------------------------------------------------------
{
  const items = [
    // 第 1 页：正常通过项（同原文）
    makeItem("drawing.pdf", { key: "p1:R0001", page: 1, location: "第 1 页", flagged: false, review: false }),
    // 第 3 页：第 1 条正常通过、第 2 条已处理、第 3 条待复核（同原文）、第 4 条待复核
    makeItem("drawing.pdf", { key: "p3:R0001", page: 3, location: "第 3 页", flagged: false, review: false, source: "NORMAL LINE" }),
    makeItem("drawing.pdf", { key: "p3:R0005", page: 3, location: "第 3 页", flagged: true, review: true, applied: true, source: "HANDLED LINE" }),
    makeItem("drawing.pdf", {
      key: "p3:R0012",
      page: 3,
      location: "第 3 页",
      flagged: true,
      review: true,
      source: "COUPURE GÉNÉRALE",
      issue: { location_label: "第 3 页", position: { kind: "page", page: 3, section_path: ["3. Électricité"] } },
    }),
    makeItem("drawing.pdf", { key: "p3:R0018", page: 3, location: "第 3 页", flagged: true, review: true, source: "OTHER REVIEW" }),
    // 另一文件的第 3 页待复核项
    makeItem("annex.pdf", { key: "p3:R0002", page: 3, location: "第 3 页", flagged: true, review: true, source: "ANNEX REVIEW" }),
  ];

  // 无 copyText，仅 location = "第 3 页"：必须命中第 3 页第一条「待复核」p3:R0012，跳过正常行 R0001 和已处理行 R0005。
  const hitByLocation = findTargetItem(items, { file: "drawing.pdf", copyText: "", excerpt: "", location: "第 3 页" });
  assert.equal(hitByLocation?.row.key, "p3:R0012", "页级汇总行必须命中第 3 页第一条待复核译文");

  // 仅传 page = 3（如工作区「改文字」跳转）且 file 为带目录的 relative_path
  const hitByPage = findTargetItem(items, { file: "pack/drawing.pdf", copyText: "", excerpt: "", location: "", page: 3 });
  assert.equal(hitByPage?.row.key, "p3:R0012", "按 page=3 与相对路径也应命中对应文件第 3 页第一条待复核译文");

  // 同原文不同页（p1:R0001 vs p3:R0012）有不同 id，互不串联
  assert.notEqual(items[0].id, items[3].id, "同原文在不同页必须按 file.key + row.key 独立区分");

  // 多文件任务：点 annex.pdf 第 3 页应命中 annex.pdf 的待复核项，不串到 drawing.pdf
  const hitAnnex = findTargetItem(items, { file: "annex.pdf", copyText: "", excerpt: "", location: "第 3 页" });
  assert.equal(hitAnnex?.row.key, "p3:R0002");
  assert.equal(hitAnnex?.file.name, "annex.pdf");

  // 若该页待复核项全部已处理，则回退命中该页第一条已处理项
  const doneOnlyItems = [
    makeItem("drawing.pdf", { key: "p3:R0001", page: 3, location: "第 3 页", flagged: false, review: false }),
    makeItem("drawing.pdf", { key: "p3:R0005", page: 3, location: "第 3 页", flagged: true, pending: true }),
  ];
  const hitDone = findTargetItem(doneOnlyItems, { file: "drawing.pdf", copyText: "", excerpt: "", location: "第 3 页" });
  assert.equal(hitDone?.row.key, "p3:R0005", "无待复核项时应选中该页第一条已处理项");

  // 英文 location = "Page 3" 也能解析页码
  assert.equal(helpers.parsePageNumberFromLocation("第 3 页"), 3);
  assert.equal(helpers.parsePageNumberFromLocation("Page 12"), 12);
  assert.equal(helpers.parsePageNumberFromLocation("整份文件"), null);
}

// ---------------------------------------------------------------------------
// 2. 混合 PDF 边界说明文案生成逻辑（中 / 英 / 法）
// ---------------------------------------------------------------------------
{
  // 全文字页（无图像页也无其他不可编辑页）：绝不显示多余边界条
  assert.equal(
    helpers.formatPdfScopeNotice({
      total_pages: 5,
      editable_pages: 5,
      image_pages: 0,
      other_uneditable_pages: 0,
      supported_routes: ["inplace"],
    }),
    "",
    "纯可编辑文字 PDF 不应显示多余边界条",
  );
  assert.equal(helpers.formatPdfScopeNotice(null), "");

  // 含图像页（无其他页）
  const mixedImage = helpers.formatPdfScopeNotice({
    total_pages: 12,
    editable_pages: 6,
    image_pages: 6,
    other_uneditable_pages: 0,
    supported_routes: ["inplace"],
  });
  assert.ok(mixedImage.includes("12") && mixedImage.includes("6") && mixedImage.includes("图像翻译页"), mixedImage);
  assert.ok(mixedImage.includes("原样保留"), mixedImage);

  // 仅含其他不可编辑页（如跳过页 / Word 页）
  const mixedOther = helpers.formatPdfScopeNotice({
    total_pages: 10,
    editable_pages: 8,
    image_pages: 0,
    other_uneditable_pages: 2,
    supported_routes: ["inplace"],
  });
  assert.ok(mixedOther.includes("10") && mixedOther.includes("8") && mixedOther.includes("2"), mixedOther);
  assert.ok(!mixedOther.includes("图像翻译页"), mixedOther);

  // 同时含图像页与其他不可编辑页
  const mixedBoth = helpers.formatPdfScopeNotice({
    total_pages: 12,
    editable_pages: 5,
    image_pages: 6,
    other_uneditable_pages: 1,
    supported_routes: ["inplace"],
  });
  assert.ok(
    mixedBoth.includes("12") && mixedBoth.includes("5") && mixedBoth.includes("6") && mixedBoth.includes("1"),
    mixedBoth,
  );

  // 英 / 法单复数切换验证
  await setLocale("en");
  const enScope = helpers.formatPdfScopeNotice({
    total_pages: 2,
    editable_pages: 1,
    image_pages: 1,
    other_uneditable_pages: 0,
    supported_routes: ["inplace"],
  });
  assert.ok(enScope.includes("2 pages") && enScope.includes("1 text page") && enScope.includes("1 page is image-translated"), enScope);

  await setLocale("fr");
  const frScope = helpers.formatPdfScopeNotice({
    total_pages: 3,
    editable_pages: 1,
    image_pages: 2,
    other_uneditable_pages: 0,
    supported_routes: ["inplace"],
  });
  assert.ok(frScope.includes("3 pages") && frScope.includes("1 page texte modifiable") && frScope.includes("2 pages traduites en image"), frScope);
  await setLocale("zh");
}

// ---------------------------------------------------------------------------
// 3. 工作区逐页审核表「改文字」按钮显示判定逻辑（严格只放需要复核的）
// ---------------------------------------------------------------------------
{
  const pdfFile = { source_type: "pdf", status: "needs_review" };
  const imageFile = { source_type: "image", status: "needs_review" };
  const availableSummary = {
    available: true,
    kind: "pdf",
    rewritable: true,
    reason: "",
    totals: { rows: 10, review: 2, pending: 0, applied: 0 },
    rewrite: { active: false },
    max_len: 25,
  };

  // 【红线】已通过、无需复核的原位替换文字页：绝不显示「改文字」！
  const cleanInplacePage = makePdfPage({
    page_number: 1,
    inplace_requested: true,
    inplace_status: "done",
    inplace_written: 18,
    inplace_review: 0,
    inplace_overflow: 0,
    inplace_untranslated: 0,
    inplace_term_review: 0,
    inplace_review_items: [],
  });
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: cleanInplacePage, reviewSummary: availableSummary }),
    false,
    "已通过、无需复核的文字页绝不能显示「改文字」按钮",
  );

  // 原位替换成功且有任一类待复核问题：显示「改文字」
  for (const field of [
    { inplace_review: 1 },
    { inplace_overflow: 2 },
    { inplace_untranslated: 1 },
    { inplace_term_review: 1 },
    { inplace_review_items: [{ text: "foo", reason: "保留原文" }] },
  ]) {
    const flaggedInplacePage = makePdfPage({
      page_number: 3,
      inplace_requested: true,
      inplace_status: "done",
      ...field,
    });
    assert.equal(
      helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: flaggedInplacePage, reviewSummary: availableSummary }),
      true,
      `需要复核的原位替换页应显示「改文字」：${JSON.stringify(field)}`,
    );
  }

  // 图像翻译页（即使审核未通过 / 失败 / 质检有疑点）：绝不显示「改文字」
  const badImagePage = makePdfPage({
    page_number: 4,
    status: "success",
    skipped_oversize: false,
    review_status: "failed",
    quality_flagged: true,
    has_source_image: true,
    has_translated_image: true,
  });
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: badImagePage, reviewSummary: availableSummary }),
    false,
    "图像翻译页绝不能混放「改文字」按钮",
  );

  // 原位替换失败（kept_original）、非终态、文件未产出、老任务（available=false）：均不显示
  const failedInplacePage = makePdfPage({
    page_number: 5,
    inplace_requested: true,
    inplace_status: "kept_original",
    inplace_review: 3,
  });
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: failedInplacePage, reviewSummary: availableSummary }),
    false,
  );
  const flaggedPage = makePdfPage({ page_number: 3, inplace_requested: true, inplace_status: "done", inplace_overflow: 1 });
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: false, file: pdfFile, page: flaggedPage, reviewSummary: availableSummary }),
    false,
    "运行中（非终态）不显示「改文字」",
  );
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: { source_type: "pdf", status: "failed" }, page: flaggedPage, reviewSummary: availableSummary }),
    false,
    "未生成输出的文件不显示「改文字」",
  );
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: flaggedPage, reviewSummary: { available: false } }),
    false,
    "老任务（summary.available=false）不显示「改文字」",
  );

  // 截图原位页：有待复核显示，无待复核不显示
  const shotNeedReview = makePdfPage({
    page_number: 1,
    status: "success",
    skipped_oversize: false,
    route_note: "按截图识别文字并原位替换 12 处，2 处认不准保留原文",
    inplace_review: 2,
    has_translated_image: true,
  });
  const shotClean = makePdfPage({
    page_number: 1,
    status: "success",
    skipped_oversize: false,
    route_note: "按截图识别文字并原位替换 12 处",
    inplace_review: 0,
    has_translated_image: true,
  });
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: imageFile, page: shotNeedReview, reviewSummary: availableSummary }),
    true,
  );
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: imageFile, page: shotClean, reviewSummary: availableSummary }),
    false,
    "已通过无需复核的截图原位页绝不能显示「改文字」",
  );

  // 后续段落重排页：仅在 editablePageNumbers 内且带待复核问题时显示
  const babeldocClean = makePdfPage({ page_number: 6, babeldoc_status: "done", quality_flagged: false });
  const babeldocFlagged = makePdfPage({ page_number: 6, babeldoc_status: "done", quality_flagged: true });
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: babeldocClean, reviewSummary: availableSummary, editablePageNumbers: [6] }),
    false,
  );
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: babeldocFlagged, reviewSummary: availableSummary, editablePageNumbers: [6] }),
    true,
  );
  assert.equal(
    helpers.shouldShowPdfPageEditButton({ terminal: true, file: pdfFile, page: babeldocFlagged, reviewSummary: availableSummary, editablePageNumbers: [2] }),
    false,
  );
}

// ---------------------------------------------------------------------------
// 4. writable === false 禁用编辑逻辑、overflow_count / skipped_count 提示、短页码标、任务复核行分类
// ---------------------------------------------------------------------------
{
  assert.equal(helpers.isRowWritable({ writable: undefined }), true, "writable 缺省按 true 处理");
  assert.equal(helpers.isRowWritable({ writable: true }), true);
  assert.equal(helpers.isRowWritable({ writable: false }), false);

  assert.equal(helpers.unwritableRowReason({ writable: true, reason: "术语未采用" }), "");
  assert.equal(
    helpers.unwritableRowReason({ writable: false, reason: "擦掉原文会连带擦掉旁边的图形，无法原位改写" }),
    "擦掉原文会连带擦掉旁边的图形，无法原位改写",
  );
  assert.equal(
    helpers.unwritableRowReason({ writable: false, reason: "" }),
    "该处无法原位擦除重写，暂不支持修改译文。",
  );

  // 短页码标：PDF 原位页显示 P3，截图原位与非 PDF 不显示
  assert.equal(helpers.shortPageTag({ page: 3, route: "inplace", location: "第 3 页" }, "pdf"), "P3");
  assert.equal(helpers.shortPageTag({ page: 1, route: "screenshot", location: "图片文件" }, "pdf"), "");
  assert.equal(helpers.shortPageTag({ page: 3, route: "inplace", location: "第 3 页" }, "generic"), "");

  // 写回完成提示文案（overflow_count / skipped_count）
  const plainToast = helpers.formatRewriteSuccessToast({ count: 3, overflow_count: 0, skipped_count: 0 });
  assert.equal(plainToast, "已把 3 条修改更新到译文文件，日志里记下了改了哪些。");

  const overflowOnly = helpers.formatRewriteSuccessToast({ count: 2, overflow_count: 2, skipped_count: 0 });
  assert.ok(overflowOnly.includes("2 处改后空间偏紧") && overflowOnly.includes("建议打开文件检查"), overflowOnly);

  const skippedOnly = helpers.formatRewriteSuccessToast({ count: 1 }, { skipped_count: 1 });
  assert.ok(skippedOnly.includes("1 处未能写入，仍是改之前的内容") && skippedOnly.includes("建议打开文件检查"), skippedOnly);

  const bothWarn = helpers.formatRewriteSuccessToast({ count: 4, overflow_count: 2, skipped_count: 1 });
  assert.ok(
    bothWarn.includes("2 处改后空间偏紧") && bothWarn.includes("1 处未能写入，仍是改之前的内容") && bothWarn.includes("建议打开文件检查"),
    bothWarn,
  );

  // CAD 写回完成：每张图纸没有译文的句数加起来说
  assert.equal(helpers.formatCadRewriteToast([{ untranslated: 0 }, {}]), "已更新 2 个译文文件。");
  assert.equal(
    helpers.formatCadRewriteToast([{ untranslated: 4 }, { untranslated: 2 }]),
    "已更新 2 个译文文件，有 6 句没有译文，已标为需复核。",
  );
  assert.equal(
    helpers.formatCadRewriteToast([{ untranslated: 0 }, { kept_copy: true }]),
    "已更新 2 个译文文件。图纸在交付后改动过，已在旁边留了一份。",
  );

  // 任务详情复核表 PDF 行分类（图像翻译页 vs 可编辑文字页 vs 其他不可编辑）
  assert.equal(
    helpers.classifyPdfReviewIssueRow({
      location: "第 3 页",
      rawStatus: "原位替换",
      translatedImagePath: "",
    }),
    "editable",
  );
  assert.equal(
    helpers.classifyPdfReviewIssueRow({
      location: "第 4 页",
      rawStatus: "审核未通过，占位待人工复核",
      translatedImagePath: "/tmp/page_004.png",
    }),
    "image",
  );
  assert.equal(
    helpers.classifyPdfReviewIssueRow({
      location: "第 5 页",
      rawStatus: "原位替换没成功",
      translatedImagePath: "",
    }),
    "other_uneditable",
  );
}

// ---------------------------------------------------------------------------
// 5. 端到端 DOM 行为验证：真实 openReviewEditor 渲染与约束校验
// ---------------------------------------------------------------------------
{
  class FakeClassList {
    constructor(el) { this._el = el; this._set = new Set(); }
    _sync(str) {
      this._set = new Set(String(str || "").split(/\s+/).filter(Boolean));
    }
    add(...names) { names.filter(Boolean).forEach((n) => this._set.add(n)); this._el._className = [...this._set].join(" "); }
    remove(...names) { names.forEach((n) => this._set.delete(n)); this._el._className = [...this._set].join(" "); }
    toggle(name, force) {
      const next = force === undefined ? !this._set.has(name) : Boolean(force);
      if (next) this._set.add(name); else this._set.delete(name);
      this._el._className = [...this._set].join(" ");
      return next;
    }
    contains(name) { return this._set.has(name); }
  }

  class FakeElement {
    constructor(tagName) {
      this.tagName = String(tagName).toUpperCase();
      this._className = "";
      this.classList = new FakeClassList(this);
      this.children = [];
      this.parentNode = null;
      this.dataset = {};
      this.attributes = new Map();
      this.style = { setProperty() {}, removeProperty() {} };
      this.hidden = false;
      this.disabled = false;
      this.value = "";
      this.title = "";
      this.type = "";
      this.scrollHeight = 64;
      this._textContent = "";
      this._listeners = new Map();
    }
    get className() { return this._className; }
    set className(v) { this._className = String(v || ""); this.classList._sync(this._className); }
    get textContent() {
      if (this.children.length) return this.children.map((c) => c.textContent).join("");
      return this._textContent;
    }
    set textContent(v) {
      this._textContent = String(v ?? "");
      this.children = [];
    }
    get firstElementChild() { return this.children[0] ?? null; }
    get isConnected() { return this.parentNode !== null; }
    appendChild(node) { this.append(node); return node; }
    removeChild(node) { node?.remove?.(); return node; }
    contains(node) {
      if (node === this) return true;
      return this.children.some((c) => c === node || c.contains?.(node));
    }
    getBoundingClientRect() { return { top: 0, left: 0, right: 200, bottom: 30, width: 200, height: 30 }; }
    getContext() { return { font: "", measureText: (s) => ({ width: String(s || "").length * 7 }) }; }
    setAttributeNS(_ns, k, v) { this.setAttribute(k, v); }
    removeAttribute(k) { this.attributes.delete(k); }
    append(...nodes) {
      for (const node of nodes) {
        if (node == null) continue;
        if (typeof node === "string") {
          const textNode = new FakeElement("#text");
          textNode._textContent = node;
          textNode.parentNode = this;
          this.children.push(textNode);
        } else {
          node.parentNode = this;
          this.children.push(node);
        }
      }
    }
    prepend(...nodes) {
      const inserted = [];
      for (const node of nodes) {
        if (node == null) continue;
        if (typeof node === "string") {
          const textNode = new FakeElement("#text");
          textNode._textContent = node;
          textNode.parentNode = this;
          inserted.push(textNode);
        } else {
          node.parentNode = this;
          inserted.push(node);
        }
      }
      this.children.unshift(...inserted);
    }
    replaceChildren(...nodes) {
      for (const child of this.children) child.parentNode = null;
      this.children = [];
      this._textContent = "";
      this.append(...nodes);
    }
    replaceWith(node) {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) {
        node.parentNode = this.parentNode;
        this.parentNode.children[idx] = node;
        this.parentNode = null;
      }
    }
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    }
    setAttribute(k, v) {
      this.attributes.set(k, String(v));
      if (k === "class") this.className = String(v);
    }
    getAttribute(k) { return this.attributes.get(k) ?? null; }
    addEventListener(type, fn) {
      const list = this._listeners.get(type) ?? [];
      list.push(fn);
      this._listeners.set(type, list);
    }
    removeEventListener(type, fn) {
      const list = this._listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    }
    focus() {}
    scrollIntoView() {}
    querySelectorAll(selector) {
      const out = [];
      const matches = (el) => {
        if (selector.startsWith(".")) {
          const cls = selector.slice(1).split(".");
          return cls.every((c) => el.classList.contains(c));
        }
        return el.tagName === selector.toUpperCase();
      };
      const walk = (node) => {
        for (const child of node.children) {
          if (matches(child)) out.push(child);
          walk(child);
        }
      };
      walk(this);
      return out;
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  }

  globalThis.Element = FakeElement;
  globalThis.HTMLElement = FakeElement;
  globalThis.window.getComputedStyle = () => ({ font: "12px sans-serif", paddingLeft: "0", paddingRight: "0" });
  globalThis.getComputedStyle = globalThis.window.getComputedStyle;
  const body = new FakeElement("body");
  globalThis.document = {
    documentElement: new FakeElement("html"),
    body,
    activeElement: null,
    createElement: (tag) => new FakeElement(tag),
    createElementNS: (_ns, tag) => new FakeElement(tag),
    createTextNode: (text) => {
      const n = new FakeElement("#text");
      n._textContent = String(text ?? "");
      return n;
    },
    addEventListener: () => {},
    removeEventListener: () => {},
    querySelector: (sel) => body.querySelector(sel),
    querySelectorAll: (sel) => body.querySelectorAll(sel),
  };

  const { openReviewEditor } = await import("../src/views/tasks-review-edit.ts");

  const pdfPagePayload = {
    task_id: "task-pdf-1",
    kind: "pdf",
    target_lang: "zh",
    rewritable: true,
    reason: "",
    pdf_scope: {
      total_pages: 12,
      editable_pages: 5,
      image_pages: 6,
      other_uneditable_pages: 1,
      supported_routes: ["inplace"],
    },
    files: [
      {
        key: "f1",
        name: "pack.pdf",
        page_count: 12,
        editable_page_numbers: [1, 3],
        image_page_numbers: [2, 4, 6, 7, 9, 11],
        rows: [
          // 第 3 页正常通过行：不应出现在默认列表中
          makeRow({ key: "p3:R0001", page: 3, location: "第 3 页", flagged: false, review: false, source: "PASSED ROW" }),
          // 第 3 页不可原位改写的需复核行（writable: false）
          makeRow({
            key: "p3:R0008",
            page: 3,
            location: "第 3 页",
            flagged: true,
            review: true,
            writable: false,
            reason: "擦掉原文会连带擦掉旁边的图形，无法原位改写",
            source: "NEAR GRAPHICS",
            model: "NEAR GRAPHICS",
            current: "NEAR GRAPHICS",
            kept: true,
            issue: { location_label: "第 3 页", position: { kind: "page", page: 3, section_path: ["3. Schéma"] } },
          }),
          // 第 5 页可编辑需复核行
          makeRow({
            key: "p5:R0002",
            page: 5,
            location: "第 5 页",
            flagged: true,
            review: true,
            writable: true,
            reason: "未采用记忆库中的设定译法",
            source: "COUPURE GÉNÉRALE",
            model: "总开关",
            current: "总开关",
          }),
        ],
      },
    ],
    totals: { rows: 3, review: 2, pending: 0, applied: 0 },
    rewrite: { active: false },
    max_len: 25,
  };

  let closedCount = 0;
  const handle = openReviewEditor({
    client: async () => ({ getReviewEdit: async () => pdfPagePayload }),
    taskId: "task-pdf-1",
    title: "pack.pdf",
    target: { file: "pack.pdf", copyText: "", excerpt: "", location: "第 3 页", page: 3 },
    describe: (row) => ({ main: row.location || "第 3 页", sub: "3. Schéma" }),
    onChange: () => {},
    onClose: () => { closedCount += 1; },
  });

  // 等待 load() 异步完成
  await new Promise((resolve) => setTimeout(resolve, 20));

  // 1. 混合 PDF 顶部显示中性边界提示条
  const infoNotice = body.querySelector(".rve-notice.info");
  assert.ok(infoNotice && !infoNotice.hidden, "混合 PDF 应显示顶部中性边界提示条");
  assert.ok(infoNotice.textContent.includes("12") && infoNotice.textContent.includes("6"), infoNotice.textContent);

  // 2. 默认列表严格只列需要复核的 2 条（不包含无需复核通过的 p3:R0001），且带短页码标 P3 / P5
  const listItems = body.querySelectorAll(".rve-item");
  assert.equal(listItems.length, 2, "默认列表严禁把无需复核通过的条目铺进来");
  const pageTags = body.querySelectorAll(".rve-page-tag").map((el) => el.textContent);
  assert.deepEqual(pageTags, ["P3", "P5"]);

  // 3. 自动命中第 3 页第一条待复核（writable === false）：禁用「改成」输入框与「让模型改这句」，展示中文不可改写原因
  const textarea = body.querySelector(".rve-input");
  assert.ok(textarea && textarea.disabled === true, "writable === false 行的「改成」输入框必须禁用");
  const unwritableHint = body.querySelector(".rve-unwritable");
  assert.ok(unwritableHint && unwritableHint.textContent.includes("擦掉原文会连带擦掉旁边的图形"), unwritableHint?.textContent);
  const askInput = body.querySelector(".rva-input");
  const askSend = body.querySelector(".rva-send");
  assert.ok(askInput && askInput.disabled === true, "writable === false 行的「让模型改这句」输入框必须禁用");
  assert.ok(askSend && askSend.disabled === true, "writable === false 行的「重译」按钮必须禁用");

  // 4. 再开一个纯文字 PDF 弹窗：前一个弹窗自动关闭（不叠开），纯文字 PDF 不显示多余边界条
  const pureTextPayload = {
    ...pdfPagePayload,
    pdf_scope: {
      total_pages: 4,
      editable_pages: 4,
      image_pages: 0,
      other_uneditable_pages: 0,
      supported_routes: ["inplace"],
    },
  };
  const handle2 = openReviewEditor({
    client: async () => ({ getReviewEdit: async () => pureTextPayload }),
    taskId: "task-pdf-2",
    title: "pure.pdf",
    describe: (row) => ({ main: row.location || "", sub: "" }),
    onChange: () => {},
    onClose: () => {},
  });
  assert.equal(closedCount, 1, "再次打开复核弹窗应先关闭已有弹窗，避免叠开");
  await new Promise((resolve) => setTimeout(resolve, 20));
  const infoNotice2 = body.querySelectorAll(".rve-notice.info").at(-1);
  assert.ok(infoNotice2 && infoNotice2.hidden === true, "全文字 PDF 不应显示多余边界提示条");

  handle.close();
  handle2.close();

  // 5. 跨视图写回完成通知钩子
  const notified = [];
  const unsub = helpers.onReviewRewriteComplete((id) => notified.push(id));
  helpers.notifyReviewRewriteComplete("task-pdf-1");
  unsub();
  helpers.notifyReviewRewriteComplete("task-pdf-2");
  assert.deepEqual(notified, ["task-pdf-1"]);

  // ---------------------------------------------------------------------------
  // 6. PR 4b：段落重排（BabelDOC）前端入口、复核行分类、公式占位符提示、unwritable_reason 与警告 Toast
  // ---------------------------------------------------------------------------
  {
    // 6.1 工作区：resolveEditablePagesForFile 与需复核 BabelDOC 页「改文字」入口（已通过绝不显示）
    const cleanBabeldocPage = makePdfPage({
      page_number: 2,
      babeldoc_status: "done",
      babeldoc_message: "这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留",
      quality_flagged: false,
    });
    const flaggedBabeldocByMsg = makePdfPage({
      page_number: 4,
      babeldoc_status: "done",
      babeldoc_message: "这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留；2 段需复核（见运行日志）",
      quality_flagged: false,
    });
    const flaggedBabeldocByRoute = makePdfPage({
      page_number: 5,
      babeldoc_status: "done",
      route_note: "段落重排没通过检查；原位替换也没通过检查（字号过小），用了问题最少的段落重排结果",
      quality_flagged: false,
    });
    const singleFile = {
      name: "paper.pdf",
      relative_path: "paper.pdf",
      source_type: "pdf",
      status: "needs_review",
      pages: [cleanBabeldocPage, flaggedBabeldocByMsg, flaggedBabeldocByRoute],
    };
    const singleSummaryShaKey = {
      available: true,
      kind: "pdf",
      rewritable: true,
      reason: "",
      pdf_scope: {
        total_pages: 5,
        editable_pages: 3,
        image_pages: 0,
        other_uneditable_pages: 2,
        supported_routes: ["inplace", "screenshot", "babeldoc"],
        babeldoc_pages: 3,
        inplace_pages: 0,
        babeldoc_component_installed: true,
      },
      editable_pages_by_file: { a1b2c3d4e5f6: [2, 4, 5] },
      totals: { rows: 6, review: 2, pending: 0, applied: 0 },
      rewrite: { active: false },
      max_len: 25,
    };

    const singleEditable = helpers.resolveEditablePagesForFile(singleSummaryShaKey, singleFile, [singleFile]);
    assert.deepEqual(singleEditable, [2, 4, 5], "单文件 sha1 file_key 应直接解析到唯一可编辑页数组");
    assert.equal(helpers.hasBabeldocPageReviewIssue(cleanBabeldocPage), false, "已通过无需复核的 BabelDOC 页不判为待复核");
    assert.equal(helpers.hasBabeldocPageReviewIssue(flaggedBabeldocByMsg), true, "含「需复核」的 babeldoc_message 应判为待复核");
    assert.equal(helpers.hasBabeldocPageReviewIssue(flaggedBabeldocByRoute), true, "含「没通过检查」兜底说明的 BabelDOC 页应判为待复核");
    assert.equal(
      helpers.shouldShowPdfPageEditButton({
        terminal: true,
        file: singleFile,
        page: cleanBabeldocPage,
        reviewSummary: singleSummaryShaKey,
        editablePageNumbers: singleEditable,
      }),
      false,
      "【红线】已通过无需复核的 BabelDOC 页绝不显示「改文字」按钮",
    );
    assert.equal(
      helpers.shouldShowPdfPageEditButton({
        terminal: true,
        file: singleFile,
        page: flaggedBabeldocByMsg,
        reviewSummary: singleSummaryShaKey,
        editablePageNumbers: singleEditable,
      }),
      true,
      "需要复核且在可编辑页内的 BabelDOC 页应显示「改文字」按钮",
    );
    assert.equal(
      helpers.shouldShowPdfPageEditButton({
        terminal: true,
        file: singleFile,
        page: flaggedBabeldocByRoute,
        reviewSummary: singleSummaryShaKey,
        editablePageNumbers: singleEditable,
      }),
      true,
      "兜底采用且待复核的 BabelDOC 页应显示「改文字」按钮",
    );

    // 多文件场景：sha1 key 按候选文件一一对应，不把 fileB 的页码误算给 fileA
    const fileA = {
      name: "alpha.pdf",
      relative_path: "sub/alpha.pdf",
      source_type: "pdf",
      status: "needs_review",
      pages: [
        makePdfPage({ page_number: 1, babeldoc_status: "done", babeldoc_message: "…；1 段需复核（见运行日志）" }),
        makePdfPage({ page_number: 2, babeldoc_status: "done", babeldoc_message: "…；1 段需复核（见运行日志）" }),
      ],
    };
    const fileB = {
      name: "beta.pdf",
      relative_path: "sub/beta.pdf",
      source_type: "pdf",
      status: "needs_review",
      pages: [
        makePdfPage({ page_number: 1, babeldoc_status: "done", quality_flagged: false }),
        makePdfPage({ page_number: 2, babeldoc_status: "done", babeldoc_message: "…；1 段需复核（见运行日志）" }),
      ],
    };
    const multiSummarySha = {
      ...singleSummaryShaKey,
      editable_pages_by_file: { fk_alpha_0001: [1], fk_beta_00002: [2] },
    };
    const alphaEditable = helpers.resolveEditablePagesForFile(multiSummarySha, fileA, [fileA, fileB]);
    const betaEditable = helpers.resolveEditablePagesForFile(multiSummarySha, fileB, [fileA, fileB]);
    assert.deepEqual(alphaEditable, [1]);
    assert.deepEqual(betaEditable, [2]);
    assert.equal(
      helpers.shouldShowPdfPageEditButton({
        terminal: true,
        file: fileA,
        page: fileA.pages[1],
        reviewSummary: multiSummarySha,
        editablePageNumbers: alphaEditable,
      }),
      false,
      "多文件场景下，alpha.pdf 第 2 页不在其可编辑页内时不应误显示「改文字」",
    );

    // 多文件文件名 key 精确匹配：仅 beta.pdf 有条目时，alpha.pdf 不应串取 beta.pdf 的页码
    const multiSummaryByName = {
      ...singleSummaryShaKey,
      editable_pages_by_file: { "beta.pdf": [2] },
    };
    assert.deepEqual(helpers.resolveEditablePagesForFile(multiSummaryByName, fileA, [fileA, fileB]), []);
    assert.deepEqual(helpers.resolveEditablePagesForFile(multiSummaryByName, fileB, [fileA, fileB]), [2]);

    // 6.2 classifyPdfReviewIssueRow：route="babeldoc" / issueKind="reflow_review" / supported_routes 含 "babeldoc"
    const babeldocScope = {
      total_pages: 8,
      editable_pages: 6,
      image_pages: 1,
      other_uneditable_pages: 1,
      supported_routes: ["inplace", "screenshot", "babeldoc"],
    };
    assert.equal(
      helpers.classifyPdfReviewIssueRow({
        location: "第 2 页",
        rawStatus: "重新排版（段落重排组件）",
        translatedImagePath: "",
        route: "babeldoc",
      }),
      "editable",
      "route=babeldoc 必须归为 editable",
    );
    assert.equal(
      helpers.classifyPdfReviewIssueRow({
        location: "第 2 页",
        rawStatus: "",
        translatedImagePath: "",
        issueKind: "reflow_review",
      }),
      "editable",
      "issueKind=reflow_review 必须归为 editable",
    );
    assert.equal(
      helpers.classifyPdfReviewIssueRow({
        location: "第 3 页",
        rawStatus: "重新排版（段落重排组件）",
        translatedImagePath: "",
        pdfScope: babeldocScope,
      }),
      "editable",
      "supported_routes 含 babeldoc 且状态含「段落重排 / 重新排版」的页级行应归为 editable",
    );
    assert.equal(
      helpers.classifyPdfReviewIssueRow({
        location: "第 3 页",
        rawStatus: "重新排版",
        translatedImagePath: "",
        pdfScope: babeldocScope,
      }),
      "editable",
      "supported_routes 含 babeldoc 且状态为「重新排版」的页级行应归为 editable",
    );
    assert.equal(
      helpers.classifyPdfReviewIssueRow({
        location: "整份文件",
        rawStatus: "段落重排",
        translatedImagePath: "",
        pdfScope: babeldocScope,
      }),
      "other_uneditable",
      "位置为「整份文件」时排除，不归为 editable",
    );
    assert.equal(
      helpers.classifyPdfReviewIssueRow({
        location: "第 3 页",
        rawStatus: "重新排版（经 Word）",
        translatedImagePath: "",
        pdfScope: babeldocScope,
      }),
      "other_uneditable",
      "经 Word 重新排版的页不归为 BabelDOC editable",
    );
    assert.equal(
      helpers.classifyPdfReviewIssueRow({
        location: "第 3 页",
        rawStatus: "重新排版",
        translatedImagePath: "",
        pdfScope: { ...babeldocScope, supported_routes: ["inplace"] },
      }),
      "other_uneditable",
      "supported_routes 不含 babeldoc 时「重新排版」保持 other_uneditable",
    );

    // 6.3 unwritable_reason 优先级与三语翻译，以及 protected_tokens 提示渲染
    const missingReasonZh = "未安装「段落重排组件」，请先在「扩展 → PDF 组件」安装后再修改此类页面";
    assert.equal(
      helpers.unwritableRowReason({
        writable: false,
        unwritable_reason: missingReasonZh,
        reason: "原文数字需核对",
      }),
      missingReasonZh,
      "unwritable_reason 优先级必须高于 reason",
    );
    await setLocale("en");
    const missingReasonEn = helpers.unwritableRowReason({
      writable: false,
      unwritable_reason: missingReasonZh,
      reason: "原文数字需核对",
    });
    assert.ok(missingReasonEn.includes("paragraph reflow component") && missingReasonEn.includes("Extensions"), missingReasonEn);
    const tokenHintEn = helpers.formatProtectedTokensHint(["{v1}", "{v2}"]);
    assert.ok(tokenHintEn.includes("{v1}, {v2}") && tokenHintEn.includes("formula placeholders"), tokenHintEn);
    await setLocale("fr");
    const missingReasonFr = helpers.unwritableRowReason({
      writable: false,
      unwritable_reason: missingReasonZh,
      reason: "原文数字需核对",
    });
    assert.ok(missingReasonFr.includes("recomposition par paragraphe"), missingReasonFr);
    const tokenHintFr = helpers.formatProtectedTokensHint(["{v1}"]);
    assert.ok(tokenHintFr.includes("{v1}") && tokenHintFr.includes("formule"), tokenHintFr);
    await setLocale("zh");

    // 真实 DOM：openReviewEditor 对含 protected_tokens 的 BabelDOC 可写行渲染保护提示
    const babeldocPayload = {
      task_id: "task-babeldoc-1",
      kind: "pdf",
      target_lang: "zh",
      rewritable: true,
      reason: "",
      pdf_scope: {
        total_pages: 4,
        editable_pages: 4,
        image_pages: 0,
        other_uneditable_pages: 0,
        supported_routes: ["babeldoc"],
        babeldoc_pages: 4,
        inplace_pages: 0,
        babeldoc_component_installed: true,
      },
      files: [
        {
          key: "fk_bd",
          name: "paper.pdf",
          page_count: 4,
          editable_page_numbers: [1, 2, 3, 4],
          rows: [
            makeRow({
              key: "p2:B0001",
              page: 2,
              row_id: "B0001",
              route: "babeldoc",
              location: "第 2 页",
              flagged: true,
              review: true,
              writable: true,
              protected_tokens: ["{v1}", "{v2}"],
              has_inline_styles: true,
              source: "The energy {v1} satisfies {v2}.",
              model: "能量 {v1} 满足 {v2}。",
              current: "能量 {v1} 满足 {v2}。",
              reason: "复查未通过，已写入最后一版",
            }),
          ],
        },
      ],
      totals: { rows: 1, review: 1, pending: 0, applied: 0 },
      rewrite: { active: false },
      max_len: 25,
    };
    const handleBd = openReviewEditor({
      client: async () => ({ getReviewEdit: async () => babeldocPayload }),
      taskId: "task-babeldoc-1",
      title: "paper.pdf",
      target: { file: "paper.pdf", copyText: "", excerpt: "", location: "第 2 页", page: 2 },
      describe: (row) => ({ main: row.location || "第 2 页", sub: "" }),
      onChange: () => {},
      onClose: () => {},
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
    const tokenHintEl = body.querySelector(".rve-protected-tokens");
    assert.ok(tokenHintEl, "含 protected_tokens 的可写行应在输入框下方渲染公式占位符提示");
    assert.ok(
      tokenHintEl.textContent.includes("{v1}") && tokenHintEl.textContent.includes("{v2}"),
      tokenHintEl.textContent,
    );
    handleBd.close();

    // 6.4 formatRewriteSuccessToast：overflow === 0 && skipped === 0 且 warnings 非空时的提醒（三语）
    const warnToastZh = helpers.formatRewriteSuccessToast({
      count: 2,
      overflow_count: 0,
      skipped_count: 0,
      warnings: [
        { page: 2, reason: "babeldoc_subscripts", message: "第 2 页修改段落的原行内上下标已转为正文样式，建议打开 PDF 检查" },
        { page: 3, reason: "babeldoc_tiny", message: "第 3 页改后空间偏紧，部分字号缩小，建议打开 PDF 检查" },
      ],
    });
    assert.ok(warnToastZh.includes("2 条排版提示") && warnToastZh.includes("建议打开文件检查"), warnToastZh);

    const warnFallbackToast = helpers.formatRewriteSuccessToast(
      { count: 1 },
      { warnings: [{ page: 2, reason: "babeldoc_subscripts" }] },
    );
    assert.ok(warnFallbackToast.includes("1 条排版提示"), warnFallbackToast);

    await setLocale("en");
    const warnToastEn1 = helpers.formatRewriteSuccessToast({ count: 1, warnings: [{ page: 2 }] });
    const warnToastEn2 = helpers.formatRewriteSuccessToast({ count: 1, warnings: [{ page: 2 }, { page: 3 }] });
    assert.ok(warnToastEn1.includes("1 layout note;"), warnToastEn1);
    assert.ok(warnToastEn2.includes("2 layout notes;"), warnToastEn2);

    await setLocale("fr");
    const warnToastFr1 = helpers.formatRewriteSuccessToast({ count: 1, warnings: [{ page: 2 }] });
    const warnToastFr2 = helpers.formatRewriteSuccessToast({ count: 1, warnings: [{ page: 2 }, { page: 3 }] });
    assert.ok(warnToastFr1.includes("1 note de mise en page"), warnToastFr1);
    assert.ok(warnToastFr2.includes("2 notes de mise en page"), warnToastFr2);
    await setLocale("zh");
  }
}

console.log("pdf review-edit UI tests passed");
