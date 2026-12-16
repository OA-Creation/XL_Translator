// node --test ui/tests/pdf_image_review_ui.test.mjs
// PDF 图像翻译复核页开关（默认开）与完成页 image_review 提示（review_pages / notice_page / 缺失）。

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

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.className = "";
    this.textContent = "";
    this.children = [];
    this.attrs = new Map();
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      add: (c) => { this.className = `${this.className} ${c}`.trim(); },
      remove: () => {},
      toggle: () => {},
    };
  }
  setAttribute(k, v) { this.attrs.set(k, String(v)); }
  append(...nodes) {
    for (const n of nodes) if (n !== null && n !== undefined) this.children.push(n);
  }
  appendChild(node) {
    if (node !== null && node !== undefined) this.children.push(node);
    return node;
  }
  addEventListener() {}
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const child of this.children) {
      if (child instanceof FakeElement) child.findAll(pred, out);
    }
    return out;
  }
}

const store = new Map();
globalThis.window = {
  localStorage: {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
  },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  addEventListener: () => {},
  removeEventListener: () => {},
};
globalThis.document = {
  documentElement: { lang: "zh-CN", classList: { toggle: () => {}, add: () => {}, remove: () => {} } },
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  createTextNode: (text) => ({ nodeType: 3, textContent: String(text ?? "") }),
  addEventListener: () => {},
  removeEventListener: () => {},
  querySelector: () => null,
};

const { setLocale } = await import("../src/i18n/index.ts");
const { createTaskResultCard, formatImageReviewHint, parseImageReview } = await import("../src/task-panels.ts");

test("formatImageReviewHint: review_pages mode in zh", async () => {
  await setLocale("zh");
  assert.equal(
    formatImageReviewHint({ image_review: { mode: "review_pages", source_pages: [2, 5] } }),
    "有 2 页附了复核页：原文第 2、5 页",
  );
  assert.equal(
    formatImageReviewHint({ image_review: { mode: "review_pages", source_pages: [5, 2, 2] } }),
    "有 2 页附了复核页：原文第 2、5 页",
  );
  assert.equal(
    formatImageReviewHint({ image_review: { mode: "review_pages", source_pages: [3] } }),
    "有 1 页附了复核页：原文第 3 页",
  );
});

test("formatImageReviewHint: notice_page mode in zh", async () => {
  await setLocale("zh");
  const hint = formatImageReviewHint({ image_review: { mode: "notice_page", source_pages: [2, 5] } });
  assert.equal(hint, "有 2 页由图像重绘翻译（原文第 2、5 页），请核对页内数字，PDF 开头已附提示页");
  assert.match(hint, /图像重绘/);
  assert.match(hint, /数字/);
  assert.match(hint, /提示页/);
  assert.match(hint, /2、5/);
});

test("formatImageReviewHint: missing or invalid field returns empty string", async () => {
  await setLocale("zh");
  for (const input of [
    undefined,
    null,
    {},
    { image_review: null },
    { image_review: {} },
    { image_review: { mode: "review_pages", source_pages: [] } },
    { image_review: { mode: "notice_page", source_pages: [0, -1, 1.5, "2"] } },
    { image_review: { mode: "unknown_mode", source_pages: [2] } },
  ]) {
    assert.equal(parseImageReview(input), null);
    assert.equal(formatImageReviewHint(input), "");
  }
});

test("formatImageReviewHint: English and French locales", async () => {
  await setLocale("en");
  assert.equal(
    formatImageReviewHint({ image_review: { mode: "review_pages", source_pages: [2, 5] } }),
    "2 pages have review pages attached: source pages 2, 5",
  );
  assert.equal(
    formatImageReviewHint({ image_review: { mode: "review_pages", source_pages: [2] } }),
    "1 page has a review page attached: source page 2",
  );
  const enNotice = formatImageReviewHint({ image_review: { mode: "notice_page", source_pages: [2, 5] } });
  assert.match(enNotice, /redrawing the image/i);
  assert.match(enNotice, /numbers/i);
  assert.match(enNotice, /notice page/i);
  assert.match(enNotice, /2, 5/);

  await setLocale("fr");
  const frReview = formatImageReviewHint({ image_review: { mode: "review_pages", source_pages: [2, 5] } });
  assert.match(frReview, /2 pages/);
  assert.match(frReview, /2, 5/);
  const frNotice = formatImageReviewHint({ image_review: { mode: "notice_page", source_pages: [2] } });
  assert.match(frNotice, /1 page/);
  assert.match(frNotice, /chiffres/);
  assert.match(frNotice, /avis/);
  await setLocale("zh");
});

test("createTaskResultCard renders .res-note only when note is present", async () => {
  await setLocale("zh");
  const withNote = createTaskResultCard({
    title: "已生成 1 个文件",
    subtitle: "全部页面已生成",
    note: "有 2 页附了复核页：原文第 2、5 页",
  });
  const notes = withNote.findAll((el) => el.className.includes("res-note"));
  assert.equal(notes.length, 1);
  assert.equal(notes[0].textContent, "有 2 页附了复核页：原文第 2、5 页");

  const withoutNote = createTaskResultCard({
    title: "已生成 1 个文件",
    subtitle: "全部页面已生成",
  });
  assert.equal(withoutNote.findAll((el) => el.className.includes("res-note")).length, 0);
});

test("PDF settings subpage defines pdf.image_review_pages switch defaulting to ON", () => {
  const settingsSource = readFileSync(resolvePath(UI_SRC, "views/settings.ts"), "utf8");
  assert.match(settingsSource, /pdfParamsSettings\(\)\.image_review_pages !== false/);
  assert.match(settingsSource, /saveSettingPath\("pdf\.image_review_pages"/);
  assert.match(settingsSource, /图像翻译页附复核页/);
});
