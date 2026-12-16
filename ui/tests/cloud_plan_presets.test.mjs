// node --test ui/tests/cloud_plan_presets.test.mjs
// 国内 7 家 Coding Plan / Token Plan 套餐预设前端单测（issue #661 / PR-0）。

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve as resolvePath } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const UI_SRC = resolvePath(HERE, "../src");

test("settings.ts registers all 7 domestic providers and preset-aware key link lookup", () => {
  const settingsSrc = readFileSync(resolvePath(UI_SRC, "views/settings.ts"), "utf8");
  for (const provider of ["dashscope", "volcengine", "zhipu", "kimi", "minimax", "tencent", "qianfan", "xiaomi"]) {
    assert.ok(settingsSrc.includes(`"${provider}"`), `CLOUD_PROVIDERS should include ${provider}`);
  }
  assert.ok(settingsSrc.includes("export function baseUrlOptionFor("), "exports baseUrlOptionFor");
  assert.ok(settingsSrc.includes("preferredOption?: BaseUrlOption | null"), "apiKeyPageFor supports selected preset override");
  assert.ok(settingsSrc.includes("key_prefix_hint?: string"), "BaseUrlOption carries key_prefix_hint");
  assert.ok(settingsSrc.includes("is_plan?: boolean"), "BaseUrlOption carries is_plan");
});

test("settings-models.ts wires preset selection, key link switch, key prefix hint, and honest plan notice without collapsing", () => {
  const modelsSrc = readFileSync(resolvePath(UI_SRC, "views/settings-models.ts"), "utf8");
  for (const provider of ["volcengine", "kimi", "minimax", "tencent", "qianfan"]) {
    assert.ok(modelsSrc.includes(`"${provider}"`), `CATALOG_CAPABLE_CLOUD_PROVIDERS should include ${provider}`);
  }
  assert.ok(modelsSrc.includes("selectedBaseUrlOption = option;"), "picking a preset remembers the selected option");
  assert.ok(modelsSrc.includes("baseUrlPlanNote.textContent = t(\"部分编程 / 套餐计划限交互式编程工具使用，大批量翻译可能触发限流。\")"), "renders honest plan notice");
  assert.ok(modelsSrc.includes("baseUrlPlanNote.hidden = !options.some((option) => option.is_plan)"), "shows plan notice only for providers with plan presets");
  assert.ok(modelsSrc.includes("t(\"粘贴 API 密钥（{0} 开头）\", keyPrefixHint)"), "shows key prefix hint in placeholder");
  assert.ok(!modelsSrc.includes("createFold("), "must not add collapsible folds to model settings page");
});

test("ui-provider-presets.json provides en and fr translations for new providers, presets, hints, and notice", () => {
  const catalog = JSON.parse(readFileSync(resolvePath(UI_SRC, "i18n/catalog/ui-provider-presets.json"), "utf8"));
  const required = [
    "火山方舟",
    "腾讯云",
    "百度千帆",
    "粘贴 API 密钥（{0} 开头）",
    "部分编程 / 套餐计划限交互式编程工具使用，大批量翻译可能触发限流。",
    "Coding Plan（国内）",
    "Coding Plan（国际）",
    "方舟 Coding Plan",
    "GLM Coding Plan",
    "Kimi Code 会员",
    "M Plan / Token Plan（国内）",
    "TokenHub Coding Plan",
    "Token Plan 个人版",
    "Token Plan 企业版",
  ];
  for (const key of required) {
    assert.ok(catalog[key], `missing i18n key: ${key}`);
    assert.ok(typeof catalog[key].en === "string" && catalog[key].en.length > 0, `missing en for ${key}`);
    assert.ok(typeof catalog[key].fr === "string" && catalog[key].fr.length > 0, `missing fr for ${key}`);
  }
});
