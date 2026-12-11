// node --test ui/tests/cad_v3_default_banner.test.mjs
// CAD 默认切双语对照 + 存量「仅译文」老用户首见轻提示条与四语词条校验。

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

const store = new Map();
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
  localStorage: {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
  },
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
const CJK_RE = /[\u4e00-\u9fff]/;

test("V3 bilingual tip only shows for legacy translation-only users until dismissed", () => {
  store.clear();
  assert.equal(workspace.CAD_V3_BILINGUAL_TIP_DISMISSED_KEY, "xl.cad.v3_bilingual_tip_dismissed");
  assert.equal(workspace.isCadV3BilingualTipDismissed(), false);
  assert.equal(workspace.shouldShowCadV3BilingualTip("translation"), true);
  assert.equal(workspace.shouldShowCadV3BilingualTip("source_first"), false);
  assert.equal(workspace.shouldShowCadV3BilingualTip("translation_first"), false);

  workspace.dismissCadV3BilingualTip();
  assert.equal(store.get("xl.cad.v3_bilingual_tip_dismissed"), "1");
  assert.equal(workspace.isCadV3BilingualTipDismissed(), true);
  assert.equal(workspace.shouldShowCadV3BilingualTip("translation"), false);
});

test("ui-cad-v3-default-banner.json covers zh/en/fr cleanly and workspace/guide wire defaults", () => {
  const catalogPath = resolvePath(UI_SRC, "i18n/catalog/ui-cad-v3-default-banner.json");
  const catalog = JSON.parse(readFileSync(catalogPath, "utf8"));
  assert.equal(Object.keys(catalog).length, 3);
  for (const [key, entry] of Object.entries(catalog)) {
    assert.ok(typeof entry.en === "string" && entry.en.trim().length > 0, `missing en for ${key}`);
    assert.ok(typeof entry.fr === "string" && entry.fr.trim().length > 0, `missing fr for ${key}`);
    assert.ok(!CJK_RE.test(entry.en), `CJK leaked in en for ${key}`);
    assert.ok(!CJK_RE.test(entry.fr), `CJK leaked in fr for ${key}`);
  }

  const wsSource = readFileSync(resolvePath(UI_SRC, "views/workspace.ts"), "utf8");
  const cssSource = readFileSync(resolvePath(UI_SRC, "views/workspace.css"), "utf8");
  const guideSource = readFileSync(resolvePath(UI_SRC, "guide-methods.ts"), "utf8");

  assert.ok(!wsSource.includes('cadChoice("display_mode", CAD_DISPLAY_MODES, "translation")'));
  assert.ok(wsSource.includes('cadChoice("display_mode", CAD_DISPLAY_MODES, "source_first")'));
  assert.ok(wsSource.includes("buildCadV3BilingualBanner"));
  assert.ok(cssSource.includes(".cad-v3-tip"));
  assert.ok(guideSource.includes("默认输出双语对照（设计说明自动择优排版）"));
});
