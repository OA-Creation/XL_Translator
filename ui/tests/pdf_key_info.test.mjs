import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import test from "node:test";

// Exercise the actual workspace renderers without loading the desktop shell.
const src = readFileSync(new URL("../src/views/workspace-pdf-pages.ts", import.meta.url), "utf8");
const body = src.slice(src.indexOf("function hasVisibleKeyInfoReview"), src.indexOf("export function appendAroundEm"));
const { reviewResultChip, pageNote } = Function(
  "createChip", "inplacePending", "t", "tx", "isChineseLocale", "pageIsUnreviewed", "redactedText",
  stripTypeScriptTypes(body).replace(/^export /gm, "") + "\nreturn {reviewResultChip, pageNote}"
)(x => x, p => p.inplace_requested && !p.inplace_status,
  (text, ...args) => text.replace(/\{(\d+)\}/g, (_, i) => args[i]), x => `<${x}>`.replace(/^<([^没看].*)>$/, "$1"), () => false, p => p.check_state === "not_run", x => x);

test("adopted in-place pages display warnings and discarded candidates stay hidden", () => {
  const page = {status: "skipped_oversize", skipped_oversize: true, inplace_requested: true,
    inplace_status: "done", inplace_review_items: [{kind: "key_info", text: "XB4070256"}]};
  assert.equal(reviewResultChip(page, false).tone, "warn");
  assert.match(pageNote(page, false, false), /XB4070256/);
  assert.doesNotMatch(pageNote({...page, inplace_status: "kept_original"}, false, false), /XB4070256/);
});
test("pending placeholders stay grey and failed placeholders stay red", () => {
  const page = {status: "placeholder_pending", placeholder: false};
  assert.equal(reviewResultChip(page, false).tone, "mute");
  assert.equal(reviewResultChip({...page, placeholder: true}, false).tone, "dgr");
});
test("image notes use one separator", () => {
  const note = pageNote({status: "success", inplace_review_items: [{kind: "key_info", text: "ED"}]}, false, false);
  assert.match(note, /关键信息需核对/);
  assert.doesNotMatch(note, /。。/);
});
test("a sentence translated again says so instead of key information", () => {
  const retried = {kind: "key_info", text: "ED", reason: "已自动重译，请核对意思"};
  const page = {status: "success", inplace_review_items: [retried]};
  assert.equal(reviewResultChip(page, false).label, "待复核");
  assert.match(pageNote(page, false, false), /已自动重译，请核对意思：ED/);
  assert.doesNotMatch(pageNote(page, false, false), /关键信息/);
  const both = {...page, inplace_review_items: [retried, {kind: "key_info", text: "N1"}]};
  assert.equal(reviewResultChip(both, false).label, "关键信息需核对");
  assert.match(pageNote(both, false, false), /关键信息需核对：N1。.*已自动重译，请核对意思：ED/);
});
test("each check note is translated on its own, and an unreviewed page is never green", () => {
  const page = {status: "success", review_status: "skipped", check_state: "not_run", has_previous_image: true,
    check_notes: ["没能请模型审核这一页。请自己对照看一眼。", "看图模型没读成。"]};
  assert.equal(pageNote(page, false, true), "<没能请模型审核这一页。请自己对照看一眼。> <看图模型没读成。>");
  assert.equal(reviewResultChip(page, false, true).tone, "mute");
  assert.equal(pageNote({...page, check_state: ""}, false, false), "译文页已生成。");
});
test("corrections nobody could look for are named next to every other result", () => {
  const page = {status: "success", check_state: "partial", check_notes: ["没读出译图上的字。"]};
  assert.equal(pageNote({...page, review_status: "passed"}, false, true), "<没读出译图上的字。>");
  assert.equal(pageNote({...page, review_status: "skipped"}, false, false), "<没读出译图上的字。>");
  assert.equal(pageNote({...page, review_status: "failed", review_summary: "数字变了。"}, false, true), "数字变了。<没读出译图上的字。>");
  assert.match(pageNote({...page, quality_flagged: true, quality_message: "名称不清"}, false, true), /名称不清.*没读出译图上的字/);
});
