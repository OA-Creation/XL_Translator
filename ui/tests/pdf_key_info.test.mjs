import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import test from "node:test";

// Exercise the actual workspace renderers without loading the desktop shell.
const src = readFileSync(new URL("../src/views/workspace-pdf-pages.ts", import.meta.url), "utf8");
const body = src.slice(src.indexOf("function hasVisibleKeyInfoReview"), src.indexOf("function buildReviewRow"));
const { reviewResultChip, pageNote } = Function(
  "createChip", "inplacePending", "t", "tx",
  stripTypeScriptTypes(body).replace(/^export /gm, "") + "\nreturn {reviewResultChip, pageNote}"
)(x => x, p => p.inplace_requested && !p.inplace_status,
  (text, ...args) => text.replace(/\{(\d+)\}/g, (_, i) => args[i]), x => x);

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
