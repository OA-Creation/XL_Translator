// node --test ui/tests/end_paused_confirm.test.mjs
// 桌面版里 tauri-plugin-dialog 把 window.confirm 换成异步函数（init-iife.js），返回值恒为真；
// 用它做确认等于没有确认。「结束任务」（暂停的 PDF 任务）必须先弹应用自己的对话框。

import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";

const SRC = fileURLToPath(new URL("../src/", import.meta.url));
const read = (name) => readFileSync(`${SRC}${name}`, "utf8");

/** 取出 names 里的顶层函数，去掉类型，配上桩，返回其中存在的第一个。 */
function load(file, names, stubs) {
  const source = read(file);
  const found = names.flatMap((name) => new RegExp(`^(?:async )?function ${name}\\([\\s\\S]*?^}`, "m").exec(source)?.[0] ?? []);
  const entry = /function (\w+)/.exec(found[0])[1];
  return new Function(...Object.keys(stubs), `${stripTypeScriptTypes(found.join("\n"))}\nreturn ${entry};`)(...Object.values(stubs));
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

for (const [file, names, arg] of [
  ["views/tasks.ts", ["confirmEndPausedPdfTask", "endPausedPdfTask"], "t1"],
  ["views/workspace.ts", ["confirmEndPaused", "endPausedTask"], { task: { task: { task_id: "t1" } } }],
]) {
  test(`${file}: ending a paused PDF task waits for the answer`, async () => {
    const sent = [];
    const dialogs = [];
    const confirmEnd = load(file, names, {
      t: (text) => text,
      openModal: (options) => { dialogs.push(options); return { close() {} }; },
      getClient: async () => ({ request: async (path) => { sent.push(path); return {}; } }),
      tasks: new Map([["t1", { task: { surface: "pdf" } }]]),
      touch: () => {},
      showToast: () => {},
      redactedText: (text) => text,
      window: { confirm: async () => false }, // 桌面版的样子：异步
    });
    confirmEnd(arg);
    await settle();
    assert.deepEqual(sent, [], "没回答之前不能发请求");
    assert.equal(dialogs.length, 1);
    await dialogs[0].actions.at(-1).onClick();
    await settle();
    assert.deepEqual(sent, ["/api/tasks/t1/end-paused"]);
  });
}

test("no source file asks with window.confirm", () => {
  const users = readdirSync(SRC, { recursive: true }).filter((name) => name.endsWith(".ts") && /window\.confirm\(/.test(read(name)));
  assert.deepEqual(users, []);
});
