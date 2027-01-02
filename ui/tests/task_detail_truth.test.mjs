// node --test ui/tests/task_detail_truth.test.mjs
// 任务详情里的两处说法要和实际一致：需复核的个数、用的是哪条连接。

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";

const source = readFileSync(fileURLToPath(new URL("../src/views/tasks.ts", import.meta.url)), "utf8");

/** 取出顶层函数和常量，去掉类型，配上桩；返回 names 里的第一个。 */
function load(names, stubs) {
  const found = names.map((name) =>
    (new RegExp(`^function ${name}\\([\\s\\S]*?^}`, "m").exec(source) ?? new RegExp(`^const ${name}\\b[\\s\\S]*?^};`, "m").exec(source))?.[0] ?? "");
  return new Function(...Object.keys(stubs), `${stripTypeScriptTypes(found.join("\n"))}\nreturn ${names[0]};`)(...Object.values(stubs));
}

const record = (value) => (value && typeof value === "object" ? value : {});
const num = (value) => Number(value) || 0;
const reviewCount = (rows) =>
  load(["reviewCount", "unlocatedReviewCount", "reviewPlaces", "SUMMARY_MARKS"], { record, num, firstNumber: () => null, reviewRows: () => rows })({ result: {} });

const cell = (issueCode, location) => ({ file: "", location, issueCode, needsReview: true });
const summary = (issueCode) => ({ file: "", location: "", issueCode, needsReview: true });

test("Excel: the summary line about marked cells is not one more place", () => {
  assert.equal(reviewCount([summary("key_info"), cell("key_info", "A1"), cell("key_info", "A3")]), 2);
  assert.equal(reviewCount([summary("model_review_draft"), cell("unresolved", "A1")]), 1);
  assert.equal(reviewCount([summary("api_unavailable"), cell("unresolved", "A1")]), 1);
  assert.equal(reviewCount([summary("language_retried_key_info"), cell("language_retried_key_info", "A1")]), 1);
  // 成品体检的汇总行带文件名
  assert.equal(reviewCount([{ ...summary("post_write_untranslated"), file: "a" }, cell("post_write_untranslated", "A1")]), 1);
});

test("Excel: a summary line still counts when no cell is listed for it", () => {
  assert.equal(reviewCount([summary("key_info")]), 1);
  assert.equal(reviewCount([summary("key_info"), cell("foreign_noise", "A1")]), 2);
});

test("the connection line names the connection used, not how many are set up", () => {
  const rows = load(["taskSnapshotRows", "hostOf"], {
    record, num, t: (text, ...args) => args.reduce((out, arg, i) => out.replace(`{${i}}`, arg), text), tx: (text) => text,
    text: (value, fallback = "") => String(value ?? fallback), redactedText: (value) => String(value ?? ""),
    firstText: () => "", languageName: (code) => code, snapshotRoleName: () => "", throughputPhrase: () => "",
    connectionSwitchText: () => "", ledgerUsageText: () => "", ledgerTimingText: () => "",
  })({
    task_snapshot: { connections: [{ pool_connection_label: "主用", pool_connection_count: 2 }] },
  });
  assert.equal(Object.fromEntries(rows)["连接"], "主用");
});
