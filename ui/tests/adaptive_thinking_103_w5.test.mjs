// node --test ui/tests/adaptive_thinking_103_w5.test.mjs
// Item 103 W5 / Item 121：v11.1.3 平铺表单内全服务商自适应思考档位、开放式代数识别与自动拉取目录前端单测。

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

test("W5/Item 121: detectThinkingCapability matches open-ended generations across providers", () => {
  // 明确非思考模型：隐藏思考行
  for (const [provider, model] of [
    ["openai", "gpt-4o"],
    ["openai", "gpt-4o-mini"],
    ["openai", "gpt-4.1"],
    ["openai", "gpt-6-chat"],
    ["claude", "claude-3-5-haiku-20241022"],
    ["claude", "claude-3-haiku-20240307"],
    ["claude", "claude-haiku-4-0"],
    ["dashscope", "qwen-max"],
    ["dashscope", "qwen-plus"],
    ["dashscope", "qwen4-32b-instruct"],
    ["deepseek", "deepseek-chat"],
    ["zhipu", "glm-4-plus"],
    ["openai", ""],
  ]) {
    const cap = modelsMod.detectThinkingCapability({ provider, model });
    assert.equal(cap.supported, false, `${provider}/${model} must be hidden`);
    assert.deepEqual(cap.levels, []);
  }

  // 混合型（含 Claude 4.5+/5 代及未来代数）：可关闭，推荐 off
  for (const [provider, model, expectedProtocol] of [
    ["claude", "claude-haiku-5-5", "anthropic_thinking"],
    ["claude", "claude-haiku-5.5", "anthropic_thinking"],
    ["claude", "claude-haiku-4-5-20251001", "anthropic_thinking"],
    ["claude", "claude-haiku-6", "anthropic_thinking"],
    ["claude", "claude-sonnet-4-20250514", "anthropic_thinking"],
    ["claude", "claude-sonnet-5", "anthropic_thinking"],
    ["claude", "claude-opus-5-5", "anthropic_thinking"],
    ["dashscope", "qwen3-32b", "dashscope_thinking"],
    ["dashscope", "qwen4-32b", "dashscope_thinking"],
    ["zhipu", "glm-4.5", "zhipu_thinking"],
    ["zhipu", "glm-5", "zhipu_thinking"],
    ["deepseek", "deepseek-v3.2", "openai_effort"],
    ["custom_openai", "gemini-3.5-flash", "openai_effort"],
    ["custom_openai", "doubao-seed-2.0", "doubao_thinking"],
  ]) {
    const cap = modelsMod.detectThinkingCapability({ provider, model });
    assert.equal(cap.supported, true, `${provider}/${model} must support hybrid thinking`);
    assert.deepEqual(cap.levels, ["auto", "off", "low", "medium", "high"]);
    assert.equal(cap.recommended, "off");
    assert.equal(cap.protocol, expectedProtocol);
  }

  // 纯推理可调强度模型：不可关闭，推荐 low
  for (const [provider, model] of [
    ["openai", "o3-mini"],
    ["openai", "o4-mini"],
    ["openai", "o5-mini"],
    ["openai", "gpt-5"],
    ["openai", "gpt-5.4"],
    ["openai", "gpt-6"],
    ["custom_openai", "gemini-2.5-pro"],
    ["custom_openai", "gemini-3.5-pro"],
    ["custom_openai", "grok-4"],
    ["dashscope", "qwen4-thinking"],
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
    ["deepseek", "deepseek-r2"],
    ["dashscope", "qwq-32b"],
    ["custom_openai", "kimi-k2-thinking"],
    ["zhipu", "glm-z2"],
  ]) {
    const cap = modelsMod.detectThinkingCapability({ provider, model });
    assert.equal(cap.supported, false, `${provider}/${model} must not render fake buttons`);
    assert.equal(cap.fixed_thinking, true);
  }

  // Ollama 本地支持 think 开关的模型
  for (const model of ["qwen3:14b", "qwen4:14b", "deepseek-r1:8b", "deepseek-r2:14b"]) {
    const cap = modelsMod.detectThinkingCapability({ provider: "ollama", model });
    assert.equal(cap.supported, true, `ollama/${model} must support toggle`);
    assert.deepEqual(cap.levels, ["auto", "off", "on"]);
    assert.equal(cap.recommended, "off");
  }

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

test("W5/Item 121: resolveThinkingPillOptions & resolveActiveThinkingValue render honest pills and keep legacy compat", async () => {
  await i18nMod.setLocale("zh");

  // Claude 5 代混合型：跟随默认 | 关闭（推荐） | 低 | 中 | 高（默认值「跟随默认」排第一）
  const claude5Cap = modelsMod.detectThinkingCapability({ provider: "claude", model: "claude-haiku-5-5" });
  const claude5Pills = modelsMod.resolveThinkingPillOptions(claude5Cap);
  assert.deepEqual(
    claude5Pills.map((p) => [p.value, p.label]),
    [
      ["auto", "跟随默认"],
      ["off", "关闭（推荐）"],
      ["low", "低"],
      ["medium", "中"],
      ["high", "高"],
    ],
  );
  // 旧版保存的 "on" 映射到中档显示，不报错
  assert.equal(modelsMod.resolveActiveThinkingValue("on", claude5Cap), "medium");
  assert.equal(modelsMod.resolveActiveThinkingValue("off", claude5Cap), "off");

  // 纯推理型（o4-mini）：跟随默认 | 低（推荐） | 中 | 高（无关闭按钮）
  const reasoningCap = modelsMod.detectThinkingCapability({ provider: "openai", model: "o4-mini" });
  const reasoningPills = modelsMod.resolveThinkingPillOptions(reasoningCap);
  assert.deepEqual(
    reasoningPills.map((p) => [p.value, p.label]),
    [
      ["auto", "跟随默认"],
      ["low", "低（推荐）"],
      ["medium", "中"],
      ["high", "高"],
    ],
  );
  assert.equal(modelsMod.resolveActiveThinkingValue("off", reasoningCap), "auto");

  // 非思考型（gpt-4o-mini）：无胶囊
  const plainCap = modelsMod.detectThinkingCapability({ provider: "openai", model: "gpt-4o-mini" });
  assert.deepEqual(modelsMod.resolveThinkingPillOptions(plainCap), []);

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

test("Item 121: canAutoFetchModelCatalog triggers for saved cloud keys and valid local URLs only", () => {
  const baseConn = {
    id: "conn-1",
    label: "",
    display_label: "主连接",
    provider: "claude",
    model: "claude-haiku-5-5",
    base_url: "https://api.anthropic.com/v1",
    availability_status: "available",
    availability_message: "",
    availability_checked_at: "",
    has_api_key: true,
    api_key_preview: "sk-ant...1234",
    primary: true,
  };

  assert.equal(
    modelsMod.canAutoFetchModelCatalog({ following: false, accessDirty: false, catalogMatched: false, connection: baseConn }),
    true,
  );
  assert.equal(
    modelsMod.canAutoFetchModelCatalog({ following: false, accessDirty: false, catalogMatched: true, connection: baseConn }),
    false,
  );
  assert.equal(
    modelsMod.canAutoFetchModelCatalog({ following: true, accessDirty: false, catalogMatched: false, connection: baseConn }),
    false,
  );
  assert.equal(
    modelsMod.canAutoFetchModelCatalog({
      following: false,
      accessDirty: false,
      catalogMatched: false,
      connection: { ...baseConn, has_api_key: false },
    }),
    false,
  );
  assert.equal(
    modelsMod.canAutoFetchModelCatalog({
      following: false,
      accessDirty: false,
      catalogMatched: false,
      connection: { ...baseConn, provider: "ollama", has_api_key: false, base_url: "http://127.0.0.1:11434" },
    }),
    true,
  );
  assert.equal(
    modelsMod.canAutoFetchModelCatalog({
      following: false,
      accessDirty: false,
      catalogMatched: false,
      connection: { ...baseConn, provider: "ollama", has_api_key: false, base_url: "" },
    }),
    false,
  );
});

test("Item 121: settings-models.ts & settings.css keep v11.1.3 flat form + 0-height hidden adaptive thinking row", () => {
  const modelsSource = readFileSync(resolvePath(UI_SRC, "views/settings-models.ts"), "utf8");
  const cssSource = readFileSync(resolvePath(UI_SRC, "views/settings.css"), "utf8");

  // 保持 v11.1.3 平铺结构，严禁折叠
  assert.ok(modelsSource.includes('seg.className = "roles"'));
  assert.ok(modelsSource.includes("buildConnectionListCard(role)"));
  assert.ok(modelsSource.includes('t("多个任务同时运行时分散到不同连接")'));
  assert.ok(!modelsSource.includes("settingsFold("));

  // 旧版仅限阿里百炼深度思考下拉框已替换为全服务商自适应思考档位
  assert.ok(!modelsSource.includes('t("深度思考")'), "old DashScope-only dropdown must be removed");
  assert.ok(!modelsSource.includes('providerSelectEl.value === "dashscope"'), "must not gate thinking UI on dashscope only");
  assert.ok(modelsSource.includes('thinkingRow.id = "settings-model-thinking-row"'));
  assert.ok(modelsSource.includes('segControl.id = "settings-model-thinking"'));
  assert.ok(modelsSource.includes("grid.append(thinkingRow)"));
  assert.ok(modelsSource.includes("saveThinkingSelection?.()"));
  assert.ok(modelsSource.includes("autoCatalogAttempted"));
  assert.ok(cssSource.includes(".thinking-tier-field[hidden] { display: none; }"));
});
