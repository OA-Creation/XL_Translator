// node --test ui/tests/adaptive_thinking_103_w5.test.mjs
// Item 103 · Wave 2 · W5 全服务商自适应思考档位（方案 1）前端单测。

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
  addEventListener: () => {},
  removeEventListener: () => {},
  dispatchEvent: () => true,
  setTimeout: unrefTimeout,
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
  setInterval: unrefInterval,
  clearInterval: globalThis.clearInterval.bind(globalThis),
};
globalThis.document = {
  documentElement: { lang: "zh-CN", dataset: {}, classList: { toggle: () => {}, add: () => {}, remove: () => {} } },
  addEventListener: () => {},
  removeEventListener: () => {},
  querySelector: () => null,
  querySelectorAll: () => [],
  getElementById: () => null,
};

const modelsMod = await import(pathToFileURL(resolvePath(UI_SRC, "views/settings-models.ts")).href);
const i18nMod = await import(pathToFileURL(resolvePath(UI_SRC, "i18n/index.ts")).href);

test("W5: detectThinkingCapability matches non-thinking, hybrid, mandatory reasoning, fixed, Ollama & live catalog", () => {
  // 普通非思考模型与空模型：完全隐藏
  for (const [provider, model] of [
    ["openai", ""],
    ["openai", "gpt-4o"],
    ["openai", "gpt-4o-mini"],
    ["openai", "gpt-4.1"],
    ["claude", "claude-3-5-haiku-20241022"],
    ["dashscope", "qwen-max"],
    ["deepseek", "deepseek-chat"],
  ]) {
    const cap = modelsMod.detectThinkingCapability({ provider, model });
    assert.equal(cap.supported, false, `${provider}/${model} must be hidden`);
    assert.deepEqual(cap.levels, []);
  }

  // 混合思考模型：支持 auto/off/low/medium/high，推荐 off
  for (const [provider, model] of [
    ["dashscope", "qwen3-32b"],
    ["claude", "claude-sonnet-4-20250514"],
    ["claude", "claude-3-7-sonnet-20250219"],
    ["custom_openai", "gemini-2.5-flash"],
    ["custom_openai", "gemini-3-flash"],
    ["zhipu", "glm-4.5"],
    ["custom_openai", "doubao-seed-1-6-250615"],
  ]) {
    const cap = modelsMod.detectThinkingCapability({ provider, model });
    assert.equal(cap.supported, true, `${provider}/${model} must show thinking pills`);
    assert.deepEqual(cap.levels, ["auto", "off", "low", "medium", "high"]);
    assert.equal(cap.recommended, "off");
  }

  // 纯推理模型（不可关闭）：绝不出现 off 假选项，推荐 low
  for (const [provider, model] of [
    ["openai", "o1"],
    ["openai", "o3"],
    ["openai", "o4-mini"],
    ["openai", "gpt-5"],
    ["custom_openai", "gemini-2.5-pro"],
  ]) {
    const cap = modelsMod.detectThinkingCapability({ provider, model });
    assert.equal(cap.supported, true, `${provider}/${model} must show effort pills`);
    assert.equal(cap.levels.includes("off"), false, `${provider}/${model} must not offer fake off`);
    assert.deepEqual(cap.levels, ["auto", "low", "medium", "high"]);
    assert.equal(cap.recommended, "low");
  }

  // 固定强制思考无分档模型：不给假按钮
  for (const [provider, model] of [
    ["deepseek", "deepseek-reasoner"],
    ["dashscope", "qwq-32b"],
  ]) {
    const cap = modelsMod.detectThinkingCapability({ provider, model });
    assert.equal(cap.supported, false, `${provider}/${model} must not render fake buttons`);
    assert.equal(cap.fixed_thinking, true);
  }

  // Ollama 本地支持 think 开关的模型
  const ollamaQwen3 = modelsMod.detectThinkingCapability({ provider: "ollama", model: "qwen3:14b" });
  assert.equal(ollamaQwen3.supported, true);
  assert.deepEqual(ollamaQwen3.levels, ["auto", "off", "on"]);
  assert.equal(ollamaQwen3.recommended, "off");

  // 第 1 级接口实时元数据优先于离线规则表
  const liveCap = modelsMod.detectThinkingCapability({
    provider: "custom_openai",
    model: "acme/brand-new-thinking-v9",
    catalogCapabilities: {
      "acme/brand-new-thinking-v9": {
        supported: true,
        levels: ["auto", "off", "low", "medium", "high"],
        recommended: "off",
        protocol: "openai_effort",
        source: "catalog_meta",
      },
    },
  });
  assert.equal(liveCap.supported, true);
  assert.equal(liveCap.source, "catalog_meta");
});

test("W5: resolveThinkingPillOptions & resolveActiveThinkingValue render honest pills and keep legacy compat", async () => {
  await i18nMod.setLocale("zh");

  // 混合型：关闭（推荐） | 低 | 中 | 高 | 跟随默认
  const hybridCap = modelsMod.detectThinkingCapability({ provider: "dashscope", model: "qwen3-32b" });
  const hybridPills = modelsMod.resolveThinkingPillOptions(hybridCap);
  assert.deepEqual(
    hybridPills.map((p) => [p.value, p.label]),
    [
      ["off", "关闭（推荐）"],
      ["low", "低"],
      ["medium", "中"],
      ["high", "高"],
      ["auto", "跟随默认"],
    ],
  );
  // 旧版保存的 "on" 映射到中档显示，不报错
  assert.equal(modelsMod.resolveActiveThinkingValue("on", hybridCap), "medium");
  assert.equal(modelsMod.resolveActiveThinkingValue("off", hybridCap), "off");

  // 纯推理型（o4-mini）：低（推荐） | 中 | 高 | 跟随默认（无关闭按钮）
  const reasoningCap = modelsMod.detectThinkingCapability({ provider: "openai", model: "o4-mini" });
  const reasoningPills = modelsMod.resolveThinkingPillOptions(reasoningCap);
  assert.deepEqual(
    reasoningPills.map((p) => [p.value, p.label]),
    [
      ["low", "低（推荐）"],
      ["medium", "中"],
      ["high", "高"],
      ["auto", "跟随默认"],
    ],
  );
  // 旧连接切到纯推理型若残留 "off"，不选中不存在的假关闭
  assert.equal(modelsMod.resolveActiveThinkingValue("off", reasoningCap), "auto");

  // 英文与法文词条检查
  await i18nMod.setLocale("en");
  assert.equal(i18nMod.t("思考档位"), "Thinking level");
  assert.equal(i18nMod.t("关闭（推荐）"), "Off (Rec.)");
  assert.equal(i18nMod.t("低（推荐）"), "Low (Rec.)");
  await i18nMod.setLocale("fr");
  assert.equal(i18nMod.t("思考档位"), "Niveau de réflexion");
  assert.equal(i18nMod.t("关闭（推荐）"), "Non (Rec.)");
  assert.equal(i18nMod.t("低（推荐）"), "Bas (Rec.)");
  await i18nMod.setLocale("zh");
});

test("W5: settings-models.ts & settings.css follow Plan 1 layout (removed from advanced fold, 0-height hidden primary row)", () => {
  const modelsSource = readFileSync(resolvePath(UI_SRC, "views/settings-models.ts"), "utf8");
  const cssSource = readFileSync(resolvePath(UI_SRC, "views/settings.css"), "utf8");

  // 旧版高级折叠区里的仅限阿里百炼深度思考下拉框已移除
  assert.ok(!modelsSource.includes('t("深度思考")'), "old DashScope-only dropdown must be removed");
  assert.ok(!modelsSource.includes('providerSelectEl.value === "dashscope"'), "must not gate thinking UI on dashscope only");
  // 首屏模型名正下方动态思考档位行 + 胶囊分段控件 + 点选即自动保存
  assert.ok(modelsSource.includes('thinkingRow.id = "settings-model-thinking-row"'));
  assert.ok(modelsSource.includes('segControl.id = "settings-model-thinking"'));
  assert.ok(modelsSource.includes("coreGrid.append(thinkingRow)"));
  assert.ok(modelsSource.includes("saveThinkingSelection?.()"));
  // 不支持时 0 高度隐藏
  assert.ok(cssSource.includes(".thinking-tier-field[hidden] { display: none; }"));
});
