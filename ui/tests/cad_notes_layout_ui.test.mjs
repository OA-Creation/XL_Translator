// node --test ui/tests/cad_notes_layout_ui.test.mjs
// CAD 右栏「设计说明排版」四选一控件、配方卡短语与四语（zh / zh-Hant / en / fr）i18n 校验。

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

// 极简无头 window/document 桩（不拉起任何 GUI 窗口，计时器均 unref 避免阻滞进程退出）。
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
globalThis.window = {
  localStorage: { getItem: () => null, setItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  setTimeout: unrefTimeout,
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
  setInterval: unrefInterval,
  clearInterval: globalThis.clearInterval.bind(globalThis),
  requestAnimationFrame: (cb) => unrefTimeout(() => cb(Date.now()), 0),
  addEventListener: () => {},
  removeEventListener: () => {},
};
globalThis.requestAnimationFrame = globalThis.window.requestAnimationFrame;
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.document = {
  documentElement: { lang: "zh-CN", classList: { toggle: () => {}, add: () => {}, remove: () => {} } },
  addEventListener: () => {},
  removeEventListener: () => {},
  querySelector: () => null,
};

const workspace = await import("../src/views/workspace.ts");
const { setLocale } = await import("../src/i18n/index.ts");
const { createTraditionalConverter } = await import("../src/i18n/zh-hant.ts");

const CJK_RE = /[\u4e00-\u9fff]/;

test("normalizeCadNotesLayoutMode handles valid, loose, and invalid values", () => {
  assert.deepEqual(
    [...workspace.CAD_NOTES_LAYOUT_MODES],
    ["auto", "dual_column", "interleaved", "sidecar"],
  );
  assert.equal(workspace.normalizeCadNotesLayoutMode("auto"), "auto");
  assert.equal(workspace.normalizeCadNotesLayoutMode("dual_column"), "dual_column");
  assert.equal(workspace.normalizeCadNotesLayoutMode("  INTERLEAVED "), "interleaved");
  assert.equal(workspace.normalizeCadNotesLayoutMode("sidecar"), "sidecar");
  assert.equal(workspace.normalizeCadNotesLayoutMode(""), "auto");
  assert.equal(workspace.normalizeCadNotesLayoutMode("bogus"), "auto");
  assert.equal(workspace.normalizeCadNotesLayoutMode(null), "auto");
  assert.equal(workspace.normalizeCadNotesLayoutMode(undefined), "auto");
  assert.equal(workspace.normalizeCadNotesLayoutMode(123), "auto");
});

test("options, live notes, and recipe phrases localize across zh, en, fr, and zh-Hant", async () => {
  const expectedByLocale = {
    zh: {
      labels: ["自动择优", "左右双栏", "上下穿插", "图框外副栏"],
      recipes: ["设计说明自动择优", "说明左右双栏", "说明上下穿插", "说明图框外副栏"],
    },
    en: {
      labels: ["Auto", "Dual col", "Stacked", "Side panel"],
      recipes: ["Auto notes", "Dual-column notes", "Stacked notes", "Side-panel notes"],
    },
    fr: {
      labels: ["Auto", "2 col.", "Empilé", "Hors cadre"],
      recipes: ["Notes auto", "Notes 2 col.", "Notes empilées", "Notes hors cadre"],
    },
  };

  for (const [locale, expected] of Object.entries(expectedByLocale)) {
    await setLocale(locale);
    const options = workspace.cadNotesLayoutOptions();
    assert.deepEqual(
      options.map((o) => o.value),
      ["auto", "dual_column", "interleaved", "sidecar"],
    );
    assert.deepEqual(
      options.map((o) => o.label),
      expected.labels,
    );

    const notes = workspace.CAD_NOTES_LAYOUT_MODES.map((m) => workspace.cadNotesLayoutNote(m));
    assert.equal(new Set(notes).size, 4, `${locale}: 4 distinct dynamic notes expected`);
    for (const note of notes) {
      assert.ok(note.length > 20, `${locale}: note should be descriptive`);
      if (locale !== "zh") {
        assert.ok(!CJK_RE.test(note), `${locale}: untranslated CJK found in ${note}`);
      }
    }

    const recipes = workspace.CAD_NOTES_LAYOUT_MODES.map((m) => workspace.cadNotesLayoutRecipePart(m));
    assert.deepEqual(recipes, expected.recipes);
  }

  // 法文标点规矩（GLOSSARY.md）：冒号与分号前使用不换行空格 U+00A0。
  await setLocale("fr");
  assert.ok(workspace.cadNotesLayoutNote("auto").includes("\u00a0:"));
  assert.ok(workspace.cadNotesLayoutNote("interleaved").includes("\u00a0;"));

  // 繁體中文（zh-Hant）转换链与用词修正：确认「局部」不被错译成「區域性」。
  await setLocale("zh");
  const zhHantConvert = createTraditionalConverter((text) =>
    text
      .replaceAll("局部", "區域性")
      .replaceAll("设计", "設計")
      .replaceAll("说明", "說明")
      .replaceAll("自动择优", "自動擇優")
      .replaceAll("双栏", "雙欄")
      .replaceAll("图框", "圖框")
      .replaceAll("副栏", "副欄"),
  );
  assert.equal(zhHantConvert(workspace.cadNotesLayoutOptions()[0].label), "自動擇優");
  assert.equal(zhHantConvert(workspace.cadNotesLayoutOptions()[1].label), "左右雙欄");
  assert.equal(zhHantConvert(workspace.cadNotesLayoutOptions()[3].label), "圖框外副欄");
  const convertedDualNote = zhHantConvert(workspace.cadNotesLayoutNote("dual_column"));
  assert.ok(convertedDualNote.includes("局部"));
  assert.ok(!convertedDualNote.includes("區域性"));
});

test("ui-cad-notes-layout.json catalog is complete and compact for 300px/268px right sidebar", () => {
  const catalogPath = resolvePath(UI_SRC, "i18n/catalog/ui-cad-notes-layout.json");
  const catalog = JSON.parse(readFileSync(catalogPath, "utf8"));
  assert.equal(Object.keys(catalog).length, 13);
  for (const [key, entry] of Object.entries(catalog)) {
    assert.ok(typeof entry.en === "string" && entry.en.trim().length > 0, `missing en for ${key}`);
    assert.ok(typeof entry.fr === "string" && entry.fr.trim().length > 0, `missing fr for ${key}`);
    assert.ok(!CJK_RE.test(entry.en), `CJK leaked in en for ${key}`);
    assert.ok(!CJK_RE.test(entry.fr), `CJK leaked in fr for ${key}`);
  }
  // 4 格按钮每个独立西文单词不超过 7 个字符，确保 1080×700 最小窗口右栏不词中折行。
  for (const key of ["自动择优", "左右双栏", "上下穿插", "图框外副栏"]) {
    for (const loc of ["en", "fr"]) {
      for (const word of catalog[key][loc].split(/\s+/)) {
        assert.ok(
          word.length <= 7,
          `${loc} button word ${JSON.stringify(word)} in ${key} exceeds 7 chars`,
        );
      }
    }
  }
});

test("workspace.ts wires 4-option segmented control under .cad-order, hint badge, recipe, and payload", () => {
  const wsSource = readFileSync(resolvePath(UI_SRC, "views/workspace.ts"), "utf8");
  const cssSource = readFileSync(resolvePath(UI_SRC, "views/workspace.css"), "utf8");

  const outputField = wsSource.slice(
    wsSource.indexOf("function buildCadOutputField"),
    wsSource.indexOf("function buildDomainField"),
  );
  // 选「仅译文」时提前返回，.cad-order 连同四选一与说明一起收起。
  assert.ok(outputField.includes('if (mode === "translation") return field;'));
  // 四种排法各做什么，写在标题旁的「?」里（maple 2026-12-28：外侧说明统一收进问号）。
  assert.ok(/notesField\.querySelector\("label"\)\?\.append\(createHintBadge\(\s*cadNotesLayoutOptions\(\)/.test(outputField));
  assert.ok(outputField.includes("options: cadNotesLayoutOptions()"));
  assert.ok(outputField.includes('motionKey: "cad-notes-layout"'));
  assert.ok(outputField.includes('persistCadOutput("notes_layout_mode", next, t("设计说明排版"))'));
  assert.ok(outputField.includes("sub.append(order, notesField);"));

  const recipeFn = wsSource.slice(
    wsSource.indexOf("function recipeParts"),
    wsSource.indexOf("export function surfaceRecipeSummary"),
  );
  assert.ok(recipeFn.includes("cadNotesLayoutRecipePart("));

  const payloadFn = wsSource.slice(
    wsSource.indexOf("function buildPayload"),
    wsSource.indexOf("async function startTask"),
  );
  assert.ok(payloadFn.includes("payload.cad_notes_layout_mode = normalizeCadNotesLayoutMode("));

  assert.ok(cssSource.includes(".cad-order .seg.n4 button"));
});

test("cadLayerNames matches core/cad_layers.py layer_names", () => {
  setLocale("zh");
  const pick = (names) => [names.source, names.translation, names.bilingual, names.sourceKnown];
  assert.deepEqual(pick(workspace.cadLayerNames("fr", "zh")), ["XLT_FR", "XLT_ZH", "XLT_FR-ZH", true]);
  assert.deepEqual(pick(workspace.cadLayerNames("en-US", "fr")), ["XLT_EN", "XLT_FR", "XLT_EN-FR", true]);
  assert.deepEqual(pick(workspace.cadLayerNames("zh-CN", "zh-TW")), ["XLT_ZH-CN", "XLT_ZH-TW", "XLT_ZH-CN-ZH-TW", true]);
  assert.deepEqual(pick(workspace.cadLayerNames("auto", "zh")), ["", "XLT_ZH", "", false]);
});
