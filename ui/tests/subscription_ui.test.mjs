// node --test ui/tests/subscription_ui.test.mjs
// 订阅账号登录前端 UI 单测（Issue #661 / PR-5）：
// 覆盖角色白名单、并发上下限与 >10 风险提醒、单次风险提示（无勾选框/无二次弹窗）、
// 账号诚实状态分类（无假进度条）、无折叠硬规则及中英法三语词库完整性。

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

globalThis.window = {
  localStorage: { getItem: () => null, setItem: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  addEventListener: () => {},
  removeEventListener: () => {},
  dispatchEvent: () => true,
  setTimeout: (fn, ms, ...args) => {
    const id = globalThis.setTimeout(fn, ms, ...args);
    id.unref?.();
    return id;
  },
  clearTimeout: globalThis.clearTimeout.bind(globalThis),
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
const subMod = await import(pathToFileURL(resolvePath(UI_SRC, "views/settings-subscription.ts")).href);
const i18nMod = await import(pathToFileURL(resolvePath(UI_SRC, "i18n/index.ts")).href);

test("PR-5: subscription mode is allowed only for translation and cleaner, never for image", () => {
  subMod.resetSubscriptionUiStateForTests();
  subMod.applySubscriptionProviderDefaults(subMod.subscriptionProviders(), null);
  assert.equal(modelsMod.roleSupportsSubscription("translation", { supports_subscription: true }), true);
  assert.equal(modelsMod.roleSupportsSubscription("cleaner", { supports_subscription: true }), true);
  assert.equal(modelsMod.roleSupportsSubscription("image", { supports_subscription: false }), false);
  assert.equal(modelsMod.roleSupportsSubscription("image", { supports_subscription: true }), false);

  const transOpts = modelsMod.accessModeOptions("translation", {
    supports_local: true,
    supports_subscription: true,
    source_role_options: ["independent", "cleaner"],
  });
  assert.equal(transOpts[0].value, "cloud", "Cloud API remains the first default option for translation");
  assert.ok(transOpts.some((o) => o.value === "subscription"), "translation offers subscription");

  const cleanerOpts = modelsMod.accessModeOptions("cleaner", {
    supports_local: true,
    supports_subscription: true,
    source_role_options: ["independent", "translation"],
  });
  assert.ok(cleanerOpts.some((o) => o.value === "subscription"), "cleaner offers subscription");

  const imageOpts = modelsMod.accessModeOptions("image", {
    supports_local: false,
    supports_subscription: false,
    source_role_options: ["independent", "translation"],
  });
  assert.ok(!imageOpts.some((o) => o.value === "subscription"), "image stays Cloud API / follow only");
});

test("PR-5: concurrency defaults to 10, clamps to 1-50, and flags >10 as high risk", () => {
  subMod.resetSubscriptionUiStateForTests();
  const bounds = subMod.subscriptionConcurrencyBounds();
  assert.deepEqual(bounds, { default: 10, min: 1, max: 50, warn_above: 10 });
  assert.equal(subMod.clampSubscriptionConcurrency(undefined), 10);
  assert.equal(subMod.clampSubscriptionConcurrency(0), 1);
  assert.equal(subMod.clampSubscriptionConcurrency(-5), 1);
  assert.equal(subMod.clampSubscriptionConcurrency(10), 10);
  assert.equal(subMod.clampSubscriptionConcurrency(50), 50);
  assert.equal(subMod.clampSubscriptionConcurrency(99), 50);
  assert.equal(subMod.clampSubscriptionConcurrency("24.6"), 25);

  assert.equal(subMod.isHighSubscriptionConcurrency(1), false);
  assert.equal(subMod.isHighSubscriptionConcurrency(10), false);
  assert.equal(subMod.isHighSubscriptionConcurrency(11), true);
  assert.equal(subMod.isHighSubscriptionConcurrency(50), true);
});

test("PR-5: Claude, Google, OpenAI, Kimi, Copilot appear directly in dropdown with honest risk hints", () => {
  subMod.resetSubscriptionUiStateForTests();
  const providers = subMod.subscriptionProviders();
  const ids = providers.map((p) => p.id);
  for (const id of ["codex", "kimi", "copilot", "claude", "antigravity"]) {
    assert.ok(ids.includes(id), `provider dropdown must include ${id}`);
  }
  const claude = providers.find((p) => p.id === "claude");
  const google = providers.find((p) => p.id === "antigravity");
  assert.equal(claude.high_risk, true);
  assert.equal(google.high_risk, true);
  assert.equal(subMod.subscriptionProviderRiskHint("claude").tone, "danger");
  assert.equal(subMod.subscriptionProviderRiskHint("antigravity").tone, "danger");
  assert.equal(subMod.subscriptionProviderRiskHint("copilot").tone, "warn");
  assert.ok(subMod.subscriptionProviderOptionLabel(claude).includes("高封号风险"));
  assert.ok(subMod.subscriptionProviderOptionLabel(google).includes("高封号风险"));
});

test("PR-5: account status hints cover unsigned, signed in, re-login, cooling down, and quota exhausted honestly", () => {
  const unsigned = subMod.classifySubscriptionAccountState({ sub_account_id: "", sub_account_label: "" }, null);
  assert.equal(unsigned.kind, "unsigned");
  assert.equal(unsigned.chipTone, "warn");

  const active = subMod.classifySubscriptionAccountState(
    { sub_account_id: "acct_1", sub_account_label: "alice@example.com" },
    {
      account_id: "acct_1",
      auth_id: "a1",
      name: "codex.json",
      provider: "codex",
      provider_label: "OpenAI · ChatGPT",
      prefix: "acct_1",
      email: "alice@example.com",
      label: "alice@example.com",
      display_label: "alice@example.com (Plus)",
      account_type: "Plus",
      status: "active",
      status_message: "",
      disabled: false,
      unavailable: false,
      requires_sign_in: false,
      quota_blocked: false,
      recovery_stage: "",
      renewal_state: "",
      next_retry_after: "",
      access_token_expires_at: "",
      last_refresh: "",
      success_count: 42,
      failed_count: 1,
    },
  );
  assert.equal(active.kind, "signed_in");
  assert.equal(active.chipTone, "ok");
  assert.ok(active.usageText.includes("43"));

  const relogin = subMod.classifySubscriptionAccountState(
    { sub_account_id: "acct_1", sub_account_label: "alice@example.com" },
    { ...active, requires_sign_in: true, status: "sign_in_required", success_count: 0, failed_count: 1 },
  );
  assert.equal(relogin.kind, "needs_relogin");
  assert.equal(relogin.chipTone, "dgr");
  assert.equal(relogin.dotTone, "danger");

  const cooling = subMod.classifySubscriptionAccountState(
    { sub_account_id: "acct_1", sub_account_label: "alice@example.com" },
    {
      requires_sign_in: false,
      quota_blocked: false,
      recovery_stage: "",
      status: "cooling_down",
      next_retry_after: "2026-12-15T15:20:00Z",
      disabled: false,
      unavailable: true,
      status_message: "",
      success_count: 10,
      failed_count: 2,
    },
  );
  assert.equal(cooling.kind, "cooling_down");
  assert.equal(cooling.chipTone, "warn");

  const exhausted = subMod.classifySubscriptionAccountState(
    { sub_account_id: "acct_1", sub_account_label: "alice@example.com" },
    {
      requires_sign_in: false,
      quota_blocked: true,
      recovery_stage: "quota_blocked",
      status: "cooling_down",
      next_retry_after: "2026-12-15T18:00:00Z",
      disabled: false,
      unavailable: true,
      status_message: "",
      success_count: 120,
      failed_count: 3,
    },
  );
  assert.equal(exhausted.kind, "quota_exhausted");
  assert.equal(exhausted.chipTone, "dgr");
  assert.equal(exhausted.dotTone, "danger");
});

test("PR-5: single risk notice has no checkbox, no second dialog, no fake progress bars, and no folds", () => {
  const subSrc = readFileSync(resolvePath(UI_SRC, "views/settings-subscription.ts"), "utf8");
  const modelsSrc = readFileSync(resolvePath(UI_SRC, "views/settings-models.ts"), "utf8");

  assert.ok(!subSrc.includes("createFold("), "settings-subscription.ts must not use createFold");
  assert.ok(!modelsSrc.includes("createFold("), "settings-models.ts must not use createFold");
  assert.ok(!subSrc.includes("createProgressBar("), "no fake quota progress bars");
  assert.ok(!subSrc.includes('type = "checkbox"') && !subSrc.includes("type=\"checkbox\""), "single risk notice must have no checkbox");
  assert.ok(!subSrc.includes("confirmInput"), "single risk notice must have no confirm input");
  assert.ok(subSrc.includes("/api/subscriptions/risk-ack"), "persists single risk acknowledgment locally");
  assert.ok(subSrc.includes("Anthropic（Claude Pro/Max）") && subSrc.includes("Google（Gemini / Antigravity）"), "mentions Claude and Google active bans in the single notice");

  // Only 2 openModal calls in settings-subscription.ts: risk notice + component uninstall confirm (never a second provider dialog)
  const modalCalls = subSrc.match(/openModal\(/g) || [];
  assert.equal(modalCalls.length, 2, "only risk notice and component uninstall confirm use openModal");

  // Auto-catalog supports signed-in subscription connections only
  assert.equal(
    modelsMod.canAutoFetchModelCatalog({
      following: false,
      accessDirty: false,
      catalogMatched: false,
      connection: { id: "c1", connection_mode: "subscription", sub_account_id: "acct_1", provider: "codex" },
    }),
    true,
  );
  assert.equal(
    modelsMod.canAutoFetchModelCatalog({
      following: false,
      accessDirty: false,
      catalogMatched: false,
      connection: { id: "c1", connection_mode: "subscription", sub_account_id: "", provider: "codex" },
    }),
    false,
  );
});

test("PR-5: ui-subscription.json covers zh/en/fr cleanly and switches locales", async () => {
  const catalog = JSON.parse(readFileSync(resolvePath(UI_SRC, "i18n/catalog/ui-subscription.json"), "utf8"));
  for (const [key, entry] of Object.entries(catalog)) {
    assert.ok(typeof entry.en === "string" && entry.en.trim().length > 0, `missing en for ${key}`);
    assert.ok(typeof entry.fr === "string" && entry.fr.trim().length > 0, `missing fr for ${key}`);
  }
  await i18nMod.setLocale("en");
  assert.equal(i18nMod.t("订阅账号"), "Subscription");
  assert.equal(i18nMod.t("关于「订阅账号登录」的风险提示"), "Risk Notice for Subscription Sign-In");
  await i18nMod.setLocale("fr");
  assert.equal(i18nMod.t("订阅账号"), "Abonnement");
  await i18nMod.setLocale("zh");
});

// 订阅登录开关（后端 subscription_accounts_enabled，默认关）在界面上的接法：关时（provider-defaults 的
// subscription_providers 为空 / 取不到，或组件状态 enabled=false）没有订阅选项、不请求订阅接口、页底没有组件行，
// 连接方式一栏的宽度规则与 main 相同；开时才出现。
const SAVED = { supports_local: true, supports_subscription: true, source_role_options: ["independent", "cleaner"] };
const PROVIDERS = [{ id: "codex", label: "OpenAI · ChatGPT", auth_flow: "browser", high_risk: true }];

function optionValues(role) {
  return modelsMod.accessModeOptions(role, SAVED).map((option) => option.value);
}

test("switch off: empty or missing subscription_providers hides every subscription option", () => {
  for (const providers of [[], null, undefined]) {
    subMod.resetSubscriptionUiStateForTests();
    subMod.applySubscriptionProviderDefaults(providers, null);
    assert.equal(subMod.isSubscriptionFeatureEnabled(), false);
    // 即使某处旧数据还写着 supports_subscription=true，也不给订阅选项。
    assert.equal(modelsMod.roleSupportsSubscription("translation", SAVED), false);
    assert.equal(modelsMod.roleSupportsSubscription("cleaner", SAVED), false);
    assert.deepEqual(optionValues("translation"), ["cloud", "local", "follow:cleaner"]);
  }
});

test("switch off: status enabled=false hides subscription even if providers were returned", () => {
  subMod.resetSubscriptionUiStateForTests({ componentStatus: { enabled: false, state: "missing", installed: false } });
  subMod.applySubscriptionProviderDefaults(PROVIDERS, null);
  assert.equal(subMod.isSubscriptionFeatureEnabled(), false);
  assert.ok(!optionValues("translation").includes("subscription"));
});

test("switch on: non-empty subscription_providers shows the option for text roles only", () => {
  subMod.resetSubscriptionUiStateForTests({ componentStatus: { enabled: true, state: "missing", installed: false } });
  subMod.applySubscriptionProviderDefaults(PROVIDERS, null);
  assert.equal(subMod.isSubscriptionFeatureEnabled(), true);
  assert.deepEqual(optionValues("translation"), ["cloud", "subscription", "local", "follow:cleaner"]);
  assert.equal(modelsMod.roleSupportsSubscription("image", SAVED), false);
  // 后端说这个用途不支持时仍不给。
  assert.equal(modelsMod.roleSupportsSubscription("translation", { supports_subscription: false }), false);
  subMod.resetSubscriptionUiStateForTests();
});

test("models page only probes subscription APIs and adds the component row when the switch is on", () => {
  const source = readFileSync(resolvePath(HERE, "../src/views/settings-models.ts"), "utf8");
  const gate = source.indexOf("const subscriptionFeature = isSubscriptionFeatureEnabled();");
  assert.ok(gate > 0);
  const ensureAt = source.indexOf("ensureSubscriptionUiData({");
  assert.ok(ensureAt > gate && source.slice(gate, ensureAt).includes("if (subscriptionFeature) {"));
  assert.match(source, /\.\.\.\(subscriptionFeature \? \[buildSubscriptionComponentRow\(\)\] : \[\]\)/);
  // 没有订阅选项时连接方式一栏按 main 的规则：四个以上选项才整行。
  assert.match(source, /accessOptions\.length > \(hasSubscriptionOption \? 2 : 3\)/);
});
