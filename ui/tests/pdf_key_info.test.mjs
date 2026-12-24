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
