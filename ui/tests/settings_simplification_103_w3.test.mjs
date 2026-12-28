// node --test ui/tests/settings_simplification_103_w3.test.mjs
// 事项 103 · Wave 1 · W3（设置页极简化 + 帮助页承接 + BUG-09/12/14/15）前端单测。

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

const rateMod = await import(pathToFileURL(resolvePath(UI_SRC, "views/settings-rate.ts")).href);
const modelsMod = await import(pathToFileURL(resolvePath(UI_SRC, "views/settings-models.ts")).href);
const i18nMod = await import(pathToFileURL(resolvePath(UI_SRC, "i18n/index.ts")).href);
const zhHantMod = await import(pathToFileURL(resolvePath(UI_SRC, "i18n/zh-hant.ts")).href);

function makeOverview({ mode = "cloud", imageMode = "cloud", stored = {}, pdfImageStored = {} } = {}) {
  const bounds = {
    concurrency: mode === "local" ? [1, 5] : [1, 50],
    batch_items: [1, 30],
    batch_chars: [800, 12000],
    request_retry: [0, 5],
    item_retry: [0, 8],
    formula_batch: [1, 10],
  };
  const emptyStored = {
    concurrency: null,
    batch_items: null,
    batch_chars: null,
    request_retry: null,
    item_retry: null,
    formula_batch: null,
    ...stored,
  };
  return {
    mode,
    image_mode: imageMode,
    surfaces: {
      excel: { stored: emptyStored, effective: {}, bounds },
      word: { stored: emptyStored, effective: {}, bounds },
      cad: { stored: emptyStored, effective: {}, bounds },
      pdf_text: { stored: emptyStored, effective: {}, bounds },
      pdf_image: {
        stored: {
          page_generation_concurrency: null,
          page_retry_attempts: 1,
          review_concurrency: null,
          ...pdfImageStored,
        },
        effective: {},
        bounds: {
          page_generation_concurrency: [1, 20],
          page_retry_attempts: [0, 8],
          review_concurrency: [1, 20],
        },
      },
    },
  };
}

test("速率「自动」是默认档：排第一个，新装/没改过落在自动，手动选过的保留", () => {
  assert.deepEqual([...rateMod.RATE_PRESET_ORDER], ["auto", "steady", "fast"]);
  // 新装与没改过：存的都是 null
  for (const tab of ["excel", "word", "pdf", "cad"]) {
    assert.equal(rateMod.detectRateRhythm(tab, makeOverview({ mode: "cloud" })), "auto", tab);
  }
  // 手动选过稳妥/快速：保留
  assert.equal(rateMod.detectRateRhythm("excel", makeOverview({ mode: "cloud", stored: { concurrency: 10 } })), "steady");
  assert.equal(rateMod.detectRateRhythm("excel", makeOverview({ mode: "cloud", stored: { concurrency: 45 } })), "fast");
  assert.equal(rateMod.detectRateRhythm("excel", makeOverview({ mode: "cloud", stored: { concurrency: 30 } })), "custom");
});

test("C-04/C-11: detectRateRhythm & rhythmPatchFor preserve AdaptiveSizer (batch_items/batch_chars null)", () => {
  const cloudAuto = makeOverview({ mode: "cloud" });
  assert.equal(rateMod.detectRateRhythm("excel", cloudAuto), "auto");
  assert.equal(rateMod.detectRateRhythm("pdf", cloudAuto), "auto");
  assert.equal(rateMod.hasManualBatchOverride("excel", cloudAuto), false);

  for (const preset of ["steady", "auto", "fast"]) {
    const patch = rateMod.rhythmPatchFor("excel", preset, cloudAuto);
    assert.equal(patch.rate.excel.batch_items, null, `${preset} must keep batch_items null for AdaptiveSizer`);
    assert.equal(patch.rate.excel.batch_chars, null, `${preset} must keep batch_chars null for AdaptiveSizer`);
  }
  assert.equal(rateMod.rhythmPatchFor("excel", "steady", cloudAuto).rate.excel.concurrency, 10);
  assert.equal(rateMod.rhythmPatchFor("excel", "auto", cloudAuto).rate.excel.concurrency, null);
  assert.equal(rateMod.rhythmPatchFor("excel", "fast", cloudAuto).rate.excel.concurrency, 45);

  const cloudSteady = makeOverview({ mode: "cloud", stored: { concurrency: 10 } });
  assert.equal(rateMod.detectRateRhythm("excel", cloudSteady), "steady");

  const cloudFast = makeOverview({ mode: "cloud", stored: { concurrency: 45 } });
  assert.equal(rateMod.detectRateRhythm("word", cloudFast), "fast");

  const localSteady = makeOverview({ mode: "local", stored: { concurrency: 1 } });
  assert.equal(rateMod.detectRateRhythm("cad", localSteady), "steady");
  assert.equal(rateMod.rhythmPatchFor("cad", "fast", localSteady).rate.cad.concurrency, 5);

  // 手动填写每批条数或字符上限会触发 custom，并标出 hasManualBatchOverride=true
  const manualBatch = makeOverview({ mode: "cloud", stored: { batch_items: 25 } });
  assert.equal(rateMod.detectRateRhythm("excel", manualBatch), "custom");
  assert.equal(rateMod.hasManualBatchOverride("excel", manualBatch), true);

  // PDF 同步覆盖 pdf_text 与 pdf 图像并发
  const pdfFastPatch = rateMod.rhythmPatchFor("pdf", "fast", cloudAuto);
  assert.equal(pdfFastPatch.rate.pdf_text.concurrency, 45);
  assert.equal(pdfFastPatch.rate.pdf_text.batch_items, null);
  assert.equal(pdfFastPatch.pdf.page_generation_concurrency, 16);
  assert.equal(pdfFastPatch.pdf.review_concurrency, 16);
  const pdfFastOverview = makeOverview({
    mode: "cloud",
    imageMode: "cloud",
    stored: { concurrency: 45 },
    pdfImageStored: { page_generation_concurrency: 16, review_concurrency: 16, page_retry_attempts: 1 },
  });
  assert.equal(rateMod.detectRateRhythm("pdf", pdfFastOverview), "fast");
});

test("C-11: 「高级参数」 preserves all 24+ rate fields, neutral naming, and 4-locale copy", async () => {
  const rateSource = readFileSync(resolvePath(UI_SRC, "views/settings-rate.ts"), "utf8");
  assert.ok(!rateSource.includes("专家故障排查"), "forbidden non-neutral fold name");
  assert.ok(rateSource.includes('title: t("高级参数")'), "must use neutral Advanced Parameters fold");
  for (const field of [
    "concurrency",
    "batch_items",
    "batch_chars",
    "request_retry",
    "item_retry",
    "formula_batch",
    "page_generation_concurrency",
    "page_retry_attempts",
    "review_concurrency",
    "attachUnlockCode",
  ]) {
    assert.ok(rateSource.includes(field), `settings-rate.ts must retain ${field}`);
  }

  // 四语名称严格检查：高级参数 / 進階參數 / Advanced Parameters / Paramètres avancés
  await i18nMod.setLocale("zh");
  assert.equal(i18nMod.t("高级参数"), "高级参数");
  await i18nMod.setLocale("en");
  assert.equal(i18nMod.t("高级参数"), "Advanced Parameters");
  await i18nMod.setLocale("fr");
  assert.equal(i18nMod.t("高级参数"), "Paramètres avancés");
  const zhHantConv = zhHantMod.createTraditionalConverter((s) => s.replace("高级参数", "高階引數"));
  assert.equal(zhHantConv("高级参数"), "進階參數");
  await i18nMod.setLocale("zh");
});

test("Item 117/121: settings-models.ts preserves v11.1.3 classic flat layout and upgrades thinking control", () => {
  // 全服务商开放式代数思考能力识别（含 Claude 5 代、纯推理 o4-mini 与非思考 gpt-4o-mini）
  const claude5 = modelsMod.detectThinkingCapability({ provider: "claude", model: "claude-haiku-5-5" });
  assert.equal(claude5.supported, true);
  assert.deepEqual(claude5.levels, ["auto", "off", "low", "medium", "high"]);
  assert.equal(claude5.recommended, "off");
  assert.deepEqual(
    modelsMod.resolveThinkingPillOptions(claude5).map((p) => p.label),
    ["跟随默认", "关闭（推荐）", "低", "中", "高"],
  );

  const o4 = modelsMod.detectThinkingCapability({ provider: "openai", model: "o4-mini" });
  assert.equal(o4.supported, true);
  assert.deepEqual(
    modelsMod.resolveThinkingPillOptions(o4).map((p) => p.label),
    ["跟随默认", "低（推荐）", "中", "高"],
  );

  const gpt4oMini = modelsMod.detectThinkingCapability({ provider: "openai", model: "gpt-4o-mini" });
  assert.equal(gpt4oMini.supported, false);
  assert.deepEqual(modelsMod.resolveThinkingPillOptions(gpt4oMini), []);

  const modelsSource = readFileSync(resolvePath(UI_SRC, "views/settings-models.ts"), "utf8");
  // 顶部四张用途卡片（.roles）+ 直接平铺的连接列表 + 直接平铺的 Base URL / 协议表单 + 保存配置按钮 + 页底分散开关
  assert.ok(modelsSource.includes('seg.className = "roles"'), "must preserve 4-role card grid");
  assert.ok(modelsSource.includes("buildConnectionListCard(role)"), "must render flat connection pool list");
  assert.ok(modelsSource.includes('baseUrlField.input.id = "settings-model-base-url"'), "must keep flat Base URL field");
  assert.ok(modelsSource.includes('t("文本请求协议")'), "must keep flat text request protocol field");
  assert.ok(modelsSource.includes('label: t("保存配置")'), "must preserve Save Config primary button");
  assert.ok(modelsSource.includes('t("多个任务同时运行时分散到不同连接")'), "must preserve bottom spread-across-connections switch");
  assert.ok(!modelsSource.includes("settingsFold("), "models page must not fold pool, roles, or connection fields");
  assert.ok(!modelsSource.includes('t("深度思考")'), "old DashScope-only dropdown must be upgraded to adaptive thinking pills");
  assert.ok(modelsSource.includes('thinkingRow.id = "settings-model-thinking-row"'), "must render adaptive thinking row inside flat form");
});

test("C-14/C-09/C-12: settings nav slimmed with deep-link compat, flow/prompt in help, 12 palettes untouched", () => {
  const settingsSource = readFileSync(resolvePath(UI_SRC, "views/settings.ts"), "utf8");
  const helpSource = readFileSync(resolvePath(UI_SRC, "views/help.ts"), "utf8");

  // C-14: 设置左导航移除只读「翻译流程」，保留深链重定向与 openSettings("rate") 兼容
  const navBlock = settingsSource.slice(settingsSource.indexOf("const NAV_ITEMS"), settingsSource.indexOf("function highlightNav"));
  assert.ok(!navBlock.includes('id: "flow"'), "flow should no longer occupy settings left nav");
  assert.ok(settingsSource.includes('if (requestedPage === "flow")'), "must redirect legacy flow deep link");
  assert.ok(settingsSource.includes("export function openSettings("), "must export openSettings deep-link alias");
  assert.ok(settingsSource.includes('page === "rate"'), "must support openSettings('rate') deep link");
  assert.ok(settingsSource.includes('dataset.settingsSection = "rate"'));

  // C-14: 帮助页承接翻译流程矩阵与提示词组成剖析
  assert.ok(helpSource.includes("renderFlowPage("), "help page must render translation flow matrix");
  assert.ok(helpSource.includes("openPromptAnatomy("), "help page must host prompt anatomy reference");

  // C-09: 数据页瘦身（过程文件上限与诊断明细收纳为折叠区）
  assert.ok(settingsSource.includes('settingsFold("data-retention"'));
  assert.ok(settingsSource.includes('settingsFold("data-diag-records"'));
  // 清空记忆库、清空诊断并进「清理记录」的勾选（maple 2026-12-24），不再各有一个按钮
  assert.ok(settingsSource.includes("cleanupRows("));
  assert.ok(!settingsSource.includes('settingsFold("data-tm-clear"'));

  // C-12: 严禁删改外观页 12 套浅色×深色配色卡片
  assert.ok(settingsSource.includes("function renderPaletteCard("));
  assert.ok(settingsSource.includes('{ mode: "light", label: t("浅色模式使用") }'));
  assert.ok(settingsSource.includes('{ mode: "dark", label: t("深色模式使用") }'));
  assert.ok(settingsSource.includes("for (const palette of PALETTES)"));
});

test("BUG-09/BUG-14/BUG-15: narrow nav indicator, wide desktop nav column, and localized copy fixes", () => {
  const settingsCss = readFileSync(resolvePath(UI_SRC, "views/settings.css"), "utf8");

  // BUG-15: 桌面设置左栏宽度足以在 1080×700 下单行容纳英文 Appearance & language
  const colMatch = settingsCss.match(/\.set-row\s*\{[^}]*grid-template-columns:\s*(\d+)px/);
  assert.ok(colMatch, "missing .set-row grid-template-columns");
  assert.ok(Number(colMatch[1]) >= 216, `expected .set-row left column >= 216px, got ${colMatch[1]}px`);

  // BUG-09: ≤1000px 隐藏 .set-ind，改为 .si.on 自身高亮
  const narrowBlock = settingsCss.slice(settingsCss.indexOf("@media (max-width: 1000px)"));
  assert.ok(narrowBlock.includes(".set-row .set-nav .set-ind { display: none; }"));
  assert.ok(narrowBlock.includes(".set-row .set-nav .si.on"));

  // BUG-14: 英法外观说明不再混用 Liuguang，英法短词示例改用 Aa（中文键保留「甲」）
  const settingsCatalog = JSON.parse(readFileSync(resolvePath(UI_SRC, "i18n/catalog/ui-settings.json"), "utf8"));
  // 那句外观说明 2026-12-28 删了，配色名还在。
  const paletteCatalog = Object.assign({}, ...readdirSync(resolvePath(UI_SRC, "i18n/catalog"))
    .map((name) => JSON.parse(readFileSync(resolvePath(UI_SRC, "i18n/catalog", name), "utf8"))));
  const paletteDesc = paletteCatalog["流光"];
  assert.ok(paletteDesc.en.includes("Lumen") && !paletteDesc.en.includes("Liuguang"));
  assert.ok(paletteDesc.fr.includes("Lumen") && !paletteDesc.fr.includes("Liuguang"));

  const smartDocEntry = settingsCatalog[
    "开启后，每次翻译前先让文本翻译模型通读这份文档，写一段简短的文档说明：这是什么文档、属于哪个专业，以及「甲」「FM」这类单独出现的短词在这里指什么。这段说明随每批内容一起发送，所以同一个词在不同文档里会按各自的意思翻译。内容较多的文件，还会为文中反复出现的词定下统一译法，各批一致采用。每份文件多调用一到两次模型；某批未采用统一译法时，再重新翻译一次。"
  ];
  assert.ok(smartDocEntry.en.includes("“Aa”") && !smartDocEntry.en.includes("“甲”"));
  assert.ok(smartDocEntry.fr.includes("«\u00a0Aa\u00a0»") && !smartDocEntry.fr.includes("甲"));

  const w3Catalog = JSON.parse(readFileSync(resolvePath(UI_SRC, "i18n/catalog/ui-103-w3-settings.json"), "utf8"));
  assert.equal(w3Catalog["高级参数"].en, "Advanced Parameters");
  assert.equal(w3Catalog["高级参数"].fr, "Paramètres avancés");
  assert.ok(w3Catalog["文本翻译（Excel / Word / PPT / PDF / CAD）"].en.includes("PPT / PDF"));
});
