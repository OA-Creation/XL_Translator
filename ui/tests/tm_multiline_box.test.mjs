// node --test ui/tests/tm_multiline_box.test.mjs
// 记忆库里含换行的词条：编辑窗口和「清洗建议」窗口不能用单行 <input>，它会把换行去掉（HTML 标准：
// type=text 的值要去掉换行），一保存原文、译文就粘成一行。
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import test from "node:test";

const source = readFileSync(new URL("../src/views/library.ts", import.meta.url), "utf8");

function functionSource(name) {
  const found = source.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n\\}`));
  assert.ok(found, `library.ts 里找不到 function ${name}`);
  return found[0];
}

// 只模拟这里要用的一点：单行框的值会去掉换行，多行框不会。
const documentStub = {
  createElement: (tag) => ({
    tag,
    content: "",
    set value(next) { this.content = tag === "input" ? next.replace(/[\r\n]/g, "") : next; },
    get value() { return this.content; },
  }),
};

test("含换行的词条原样进出编辑框，单行的仍用单行框", () => {
  const code = stripTypeScriptTypes(functionSource("createTmTextBox"));
  const createTmTextBox = new Function("document", `${code}; return createTmTextBox;`)(documentStub);
  assert.equal(createTmTextBox("Nom de\nl'équipement").value, "Nom de\nl'équipement");
  assert.equal(createTmTextBox("设备").tag, "input");
});

test("编辑词条和清洗建议的原文、译文都用它", () => {
  const editor = functionSource("openAddEditModal");
  assert.match(editor, /createTmTextBox\(editing\?\.source_text/);
  assert.match(editor, /createTmTextBox\(editing\?\.target_text/);
  assert.match(functionSource("openCleanReviewModal"), /createTmTextBox\(text\(suggestion\.new_target\)\)/);
});
