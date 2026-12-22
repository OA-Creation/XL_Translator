// NODE_PATH=<Playwright node_modules> node ui/tests/pdf_scan_numbers.playwright.mjs
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { mkdirSync } from "node:fs";
import { resolve } from "node:path";
import { createServer } from "vite";

const { chromium } = createRequire(import.meta.url)("playwright");
const out = resolve(".runtime/self-tests/numbers");
mkdirSync(out, { recursive: true });
const server = await createServer({ root: resolve("ui"), server: { host: "127.0.0.1", port: 0, strictPort: false } });
await server.listen();
const base = server.resolvedUrls.local[0];
const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_SHELL });
const tab = await browser.newPage({ viewport: { width: 1380, height: 900 }, reducedMotion: "reduce" });
tab.setDefaultTimeout(4000);
const errors = [];
tab.on("pageerror", e => { console.error(e); errors.push(e); });
let enabled = false;
const file = "阀门检验记录.pdf";
const values = ["V-028", "1.80", "30"];
const entry = {
  page: 2, file, confirmed: false, pending: 3, unsure: 0,
  items: values.map((current, i) => ({
    id: i+1, current, choice: null, alternatives: [["V-023"], ["1.60", "1.68"], ["80"]][i],
    box: [.535, .263+i*.072, .705, .31+i*.072],
    translated_box: [.545, .263+i*.072, .715, .31+i*.072],
  })),
};
const snapshot = {
  terminal: true, rerun_actionable: true, review_enabled: true, rerun: { active: false },
  files: [{ name: file, relative_path: file, status: "completed", output_path: "output.pdf", source_type: "pdf", page_count: 6,
    pages: Array.from({ length: 6 }, (_, i) => ({
      page_number: i+1, status: "done", review_status: "passed", has_source_image: true, has_translated_image: true,
      review_summary: i === 1 ? "试验压力的读法不一致。" : "版式一致，文字完整",
    })) }],
};
function sheet(source) {
  const tr = (a, b) => source ? a : b;
  return `<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="2262" viewBox="0 0 800 1131">
    <rect width="800" height="1131" fill="${tr("#faf9f5","#fff")}"/>
    <g font-family="Arial, sans-serif" font-size="22" fill="#213f50">
    <text x="55" y="85" font-weight="bold">◩　${tr("NORTH BAY　/　TEST LAB","北湾试验室")}</text>
    <path stroke="#21485a" stroke-width="3" d="M55 115H745M55 1030H745"/>
    <text x="55" y="185" font-size="42" font-weight="bold">${tr("Hydrostatic test","水压试验")}</text>
    <text x="55" y="222">${tr("Valve assembly　/　Final inspection","阀门组件　/　出厂检验")}</text>
    <rect x="54" y="250" width="692" height="38" fill="#e2eaef"/>
    <text x="74" y="277" font-size="18">${tr("TEST ITEM","检验项目")}</text>
    <text x="460" y="277" font-size="18">${tr("READING","读数")}</text>
    <path stroke="#93a6b2" stroke-width="2" fill="none" d="M54 250H746V530H54ZM54 288H746M54 369H746M54 450H746M354 250V530M645 250V530"/>
    ${values.map((v,i) => `<g transform="translate(0 ${335+81*i})">
      <text x="74">${tr(["Valve ID","Test pressure","Hold time"][i],["阀门编号","试验压力","保压时间"][i])}</text>
      <text x="${tr(496,504)}" font-family="monospace" font-size="31" text-anchor="middle">${source && i===1?"1.60":v}</text>
      <text x="674">${["—","MPa","min"][i]}</text></g>`).join("")}
    <text x="54" y="588" font-weight="bold">${tr("Test fixture","试验装置")}</text>
    <g fill="none" stroke="#53768a" stroke-width="3">
      <path d="M54 608H746M54 930H746M155 756H645V804H155ZM380 710V650H420V710M304 635H496V650H304Z"/>
      <circle cx="400" cy="780" r="78"/><circle cx="400" cy="780" r="60"/>
      <path d="M350 748L450 812V748L350 812ZM225 725H244V835H225ZM556 725H575V835H556Z"/>
    </g><text x="54" y="980">${tr("Inspected by　　M. Lin","检验员　　M. Lin")}</text>
    <text x="54" y="1072" font-size="16">NORTH BAY　/　INSPECTION RECORD</text></g></svg>`;
}
let confirms = 0;
let delayedChoice;
let unavailable = false;
let recovery = [];
let others = [];
let redraws = false;
let heldList;
const checks = [];
const staleError = "页图或数字记录已经更新，请重新核对。";
const storageError = "数字确认记录暂时无法读写，请稍后重试。";
try {
  await tab.route("**/health", route => route.fulfill({ json: {} }));
  await tab.route(base, route => route.fulfill({ contentType: "text/html", body: '<!DOCTYPE html><meta charset="UTF-8"><main style="width:1100px;margin:120px auto"><h2>PDF 与图片翻译</h2><section style="margin-top:22px"></section></main>' }));
  await tab.route("**/api/tasks/demo/pdf-pages**", async route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/image")) return route.fulfill({ contentType: "image/svg+xml", body: sheet(url.searchParams.get("kind")==="source") });
    if (url.pathname.endsWith("/pdf-pages")) return route.fulfill({ json: snapshot });
    if (unavailable) return route.fulfill({ status: 503, json: { detail: storageError } });
    if (url.pathname.endsWith("/numbers") && heldList) {
      const stale = structuredClone({ enabled, pages: [entry], recovery });
      await heldList;
      return route.fulfill({ json: stale });
    }
    if (url.pathname.endsWith("/numbers")) return enabled
      ? route.fulfill({ json: { enabled, pages: [entry, ...others], recovery } })
      : route.fulfill({ status: 404, json: { detail: "Not Found" } });
    const body = route.request().postDataJSON();
    assert.equal(body.file, file);
    assert.equal(body.page, 2);
    if (url.pathname.endsWith("/check")) {
      checks.push(body);
      if (body.image !== entry.image) return route.fulfill({ status: 400, json: { detail: staleError } });
      Object.assign(entry, { checked: body.checked, redraw_state: body.checked ? "" : "unverified" });
      return route.fulfill({ json: entry });
    }
    if (url.pathname.endsWith("/choose")) {
      if (delayedChoice) await delayedChoice;
      const { item_id, kind, value } = body;
      entry.items[item_id-1].choice = kind==="clear" ? null : { kind, value };
      entry.pending = entry.items.filter(i => !i.choice).length;
      entry.unsure = entry.items.filter(i => i.choice?.kind === "unsure").length;
      entry.confirmed = false;
    } else {
      assert.ok(url.pathname.endsWith("/confirm"));
      assert.equal(entry.pending, 0);
      confirms++;
      entry.confirmed = true;
      if (redraws) {
        Object.assign(entry, { redraw_state: "redrawing", redrawing: true, redraw_error: "" });
        snapshot.rerun = { active: true, relative_path: file, page_number: 2, error: "" };
      }
    }
    return route.fulfill({ json: entry });
  });
  const render = async () => {
    await tab.goto(base);
    await tab.evaluate(async () => {
      window.__TAURI_INTERNALS__ = { invoke: async () => ({ port: Number(location.port), token: "test" }) };
      for (const name of ["tokens","palettes","app","latin-locale"]) await import("/src/styles/"+name+".css");
      const { injectIconSprite } = await import("/src/icons.ts");
      injectIconSprite();
      const { stateOf } = await import("/src/views/workspace.ts");
      const { buildPdfReviewCard, fetchPdfPagesSnapshot } = await import("/src/views/workspace-pdf-pages.ts");
      const st = stateOf("pdf");
      st.task = { task: { task_id: "demo", state: "done", terminal: true } };
      st.renderer = () => document.querySelector("section").replaceChildren(buildPdfReviewCard("pdf", st.task));
      assertLoaded(await fetchPdfPagesSnapshot("pdf", "demo"));
      function assertLoaded(ok) { if (!ok) throw Error("snapshot unavailable"); }
    });
  };
  const text = s => tab.getByText(s, { exact: !s.startsWith("已选") && !s.startsWith("有 1") });
  const press = key => tab.keyboard.press(key);
  const badge = tab.locator(".scan-badge");
  await render();
  assert.equal(await badge.count(), 0);
  assert.equal(await text("Not Found").count(), 0);
  await text("查看对比").nth(1).click();
  assert.equal(await tab.locator(".scan-panel").count(), 0);
  await press("Escape");
  enabled = true;
  unavailable = true;
  await render();
  await text(storageError).waitFor();
  unavailable = false;
  recovery = ["无法读取数字确认记录，已重新建立。原记录已备份到 /demo/scan-numbers-test.bak"];
  entry.image = "a".repeat(64);
  entry.items[0].unresolved = true;
  await render();
  await text(recovery[0]).waitFor();
  await badge.click();
  await tab.getByText(/V-028.*识别读法/).waitFor();
  const checkCycle = async () => {
    const controls = tab.locator(".modal :is(button,input):enabled:visible:not([tabindex='-1'])");
    const count = await controls.count();
    const focused = i => controls.nth(i).evaluate(node => node === document.activeElement);
    await controls.first().focus();
    for (const direction of [1, -1]) {
      for (let step = 1; step <= count; step++) {
        await press(direction > 0 ? "Tab" : "Shift+Tab");
        assert.ok(await focused((count + direction * step) % count), `Tab direction ${direction}, step ${step}/${count}`);
      }
    }
  };
  await checkCycle();
  await press("Escape");
  await tab.locator(".modal").waitFor({ state: "detached" });
  assert.ok(await badge.evaluate(node => node === document.activeElement));
  recovery = [];
  delete entry.image;
  delete entry.items[0].unresolved;
  await render();
  assert.match(await badge.innerText(), /数字待确认 3 处/);
  await tab.screenshot({ path: out+"/review.png" });
  await tab.locator(".pdf-review-card input").check();
  assert.equal(await tab.locator(".pdf-review-card tr:visible").count(), 2);
  await tab.locator(".pdf-review-card input").uncheck();
  await badge.click();
  await tab.locator(".scan-layer .active").nth(1).waitFor();
  assert.ok(await tab.locator(".macts .pri").isDisabled());
  unavailable = true;
  await press("1");
  await text(storageError).waitFor();
  assert.equal(entry.pending, 3);
  unavailable = false;
  await press("1");
  await text("已选 1 / 3 处").waitFor();
  await press("Escape");
  await tab.locator(".modal").waitFor({ state: "detached" });
  assert.ok(await badge.evaluate(node => node === document.activeElement));
  await badge.click();
  await press("2");
  await text("已选 2 / 3 处").waitFor();
  await press("1");
  await text("本页有 1 处改动").waitFor();
  await press("ArrowLeft");
  assert.deepEqual(await tab.locator(".scan-layer .active").evaluateAll(nodes => nodes.map(n => n.dataset.number)), ["2","2"]);
  await tab.waitForFunction(() => document.querySelector(".scan-crop img")?.complete);
  await tab.screenshot({ path: out+"/compare.png" });
  await text("+").click();
  await tab.getByText("350%").waitFor();
  await text("+").click();
  await tab.getByText("400%").waitFor();
  assert.ok(await text("+").isDisabled());
  await text("撤销选择").click();
  await text("已选 2 / 3 处").waitFor();
  await text("暂不确定").click();
  await text("有 1 处暂不确定，仍需复核。").waitFor();
  await text("确认本页").click();
  await text("已记录本页选择").waitFor();
  await render();
  assert.match(await badge.innerText(), /数字待确认 1 处/);
  await badge.click();
  const input = tab.locator(".scan-panel input");
  await input.fill("1.68");
  await input.press("Enter");
  await text("本页有 1 处改动").waitFor();
  assert.equal(entry.items[1].choice.value, "1.68");
  await checkCycle();
  await text("确认本页并重新生成").click();
  await text("已记录本页选择").waitFor();
  assert.equal(await badge.count(), 0);
  assert.equal(confirms, 2);
  await press("Escape");
  await tab.locator(".modal").waitFor({ state: "detached" });
  assert.ok(await text("查看对比").nth(1).evaluate(node => node === document.activeElement));
  const resetChoices = () => {
    entry.pending = entry.items.length;
    entry.confirmed = false;
    entry.unsure = 0;
    for (const item of entry.items) item.choice = null;
  };
  const filter = tab.locator(".pdf-review-card .onlybad input");
  const focused = node => node === document.activeElement && node.getClientRects().length > 0;
  for (const multi of [false, true]) {
    resetChoices();
    if (multi) snapshot.files.push({ ...snapshot.files[0], name: "other.pdf", relative_path: "other.pdf" });
    await render();
    if (!multi) await filter.check();
    await badge.click();
    for (let i = 1; i <= 3; i++) {
      await press("1");
      await text(`已选 ${i} / 3 处`).waitFor();
    }
    await text("确认本页").click();
    await text("已记录本页选择").waitFor();
    await press("Escape");
    await tab.locator(".modal").waitFor({ state: "detached" });
    assert.equal(await filter.isChecked(), !multi);
    assert.ok(await tab.locator("[data-scan-page]").isHidden());
    if (multi) assert.equal(await tab.locator(".grp").first().getAttribute("aria-expanded"), "false");
    assert.ok(await tab.locator(".pdf-review-card table").evaluate(focused), multi ? "collapsed group" : "filtered row");
    if (multi) snapshot.files.pop();
  }

  // Release the response after dismissal, without relying on a timing race.
  for (const moveAway of [false, true]) {
    resetChoices();
    await render();
    let release;
    delayedChoice = new Promise(resolve => { release = resolve; });
    await badge.click();
    const request = tab.waitForRequest("**/numbers/choose");
    await press("1");
    await request;
    await press("Escape");
    await tab.locator(".modal").waitFor({ state: "detached" });
    assert.ok(await badge.evaluate(focused));
    if (moveAway) await filter.focus();
    release();
    await tab.getByText(/数字待确认 2 处/).waitFor();
    assert.ok(await (moveAway ? filter : badge).evaluate(focused), "late choice response");
    delayedChoice = undefined;
  }
  // Keyboard moves made while the response is held must survive the rebuild.
  const lost = [];
  const rows = tab.locator("[data-scan-page]");
  const groups = tab.locator(".grp");
  const editText = tab.getByRole("button", { name: "改文字" });
  await tab.route("**/api/tasks/demo/review-edit/summary", route => route.fulfill({ json: { available: true } }));
  for (const [tabs, target, { key = "Tab", multi, inplace } = {}] of [
    [1, rows.nth(0).locator(".scan-compare")], [2, rows.nth(1).locator(".scan-badge")],
    [1, groups.nth(0), { key: "Shift+Tab", multi: true }], [2, groups.nth(1), { multi: true }],
    [2, editText, { inplace: true }],
  ]) {
    resetChoices();
    others = multi || inplace ? [] : [{ ...structuredClone(entry), page: 4 }];
    if (multi) snapshot.files.push({ ...snapshot.files[0], name: "other.pdf", relative_path: "other.pdf" });
    const plain = snapshot.files[0].pages[2];
    if (inplace) snapshot.files[0].pages[2] = { ...plain, inplace_status: "done", inplace_review: 1 };
    await render();
    if (inplace) await editText.waitFor();
    let release;
    delayedChoice = new Promise(resolve => { release = resolve; });
    await badge.first().click();
    const request = tab.waitForRequest("**/numbers/choose");
    await press("1");
    await request;
    await press("Escape");
    await tab.locator(".modal").waitFor({ state: "detached" });
    assert.ok(await badge.first().evaluate(focused));
    for (let i = 0; i < tabs; i++) await press(key);
    assert.ok(await target.evaluate(focused), `before the response, ${key} x${tabs}`);
    release();
    await tab.getByText(/数字待确认 2 处/).waitFor();
    if (!await target.evaluate(focused))
      lost.push(`${key} x${tabs}${multi ? " multi" : ""}${inplace ? " inplace" : ""}: focus on ${await tab.evaluate(() => document.activeElement.tagName)}`);
    delayedChoice = undefined;
    if (multi) snapshot.files.pop();
    snapshot.files[0].pages[2] = plain;
  }
  assert.deepEqual(lost, []);

  // Redrawing, failed and unverified must be told apart, without reopening the dialog.
  others = [];
  resetChoices();
  redraws = true;
  let images = 0;
  tab.on("request", request => { if (request.url().includes("kind=translated")) images++; });
  const settle = async (state, error = "") => {
    Object.assign(entry, { redraw_state: state, redrawing: false, redraw_error: error });
    snapshot.rerun = { active: false, error };
    await tab.waitForResponse("**/pdf-pages/numbers");
  };
  const primary = tab.locator(".macts .pri");
  await render();
  await badge.click();
  for (const [i, key] of ["2", "1", "1"].entries()) {
    await press(key);
    await text(`已选 ${i+1} / 3 处`).waitFor();
  }
  await text("本页有 1 处改动").waitFor();
  await primary.click();
  await text("正在重新生成第 2 页").waitFor();
  assert.ok(await primary.isDisabled());
  assert.equal(await tab.locator(".scan-option:enabled, .scan-panel input:enabled").count(), 0);
  assert.equal(await badge.count(), 0);
  await settle("failed", "译图中的数字与确认的读法不一致，已保留上一版译文。");
  await text("第 2 页没有重新生成成功").waitFor();
  await tab.getByText(/译图中的数字与确认的读法不一致/).first().waitFor();
  assert.equal(await badge.innerText(), "数字没写进译文 ›");
  assert.ok(await primary.isEnabled());
  assert.equal(await tab.locator(".scan-option:enabled").count(), 2);
  await tab.screenshot({ path: out+"/failed.png" });
  const before = images;
  await primary.click();
  await text("正在重新生成第 2 页").waitFor();
  entry.items[0].alternatives = ["V-028"];
  entry.items[0].current = "V-023";
  entry.items[0].unverified = true;
  entry.image = "b".repeat(64);
  Object.assign(snapshot.files[0].pages[1], { quality_flagged: true, quality_message: "部分数字无法核实，请对照原图复核。" });
  await settle("unverified");
  await text("有 1 处没能自动核对").waitFor();
  assert.equal(await badge.innerText(), "数字没核验 1 处 ›");
  assert.match(await tab.locator(".scan-tabs .btn").first().innerText(), /^!/);
  assert.equal(await primary.innerText(), "已核对");
  await tab.waitForFunction(() => document.querySelectorAll(".pdf-compare-imgwrap > svg").length === 2);
  assert.equal(images, before + 1, "the new page image is loaded once");
  await tab.locator(".scan-tabs .btn").first().click();
  await tab.getByText(/这一处重画后没能自动核对/).waitFor();
  await tab.screenshot({ path: out+"/unverified.png" });
  // A person can settle what the check could not. A failed save changes nothing.
  const row = tab.locator(".pdf-review-card tr").nth(2);
  assert.doesNotMatch(await row.innerText(), /你已核对本页数字/);
  unavailable = true;
  await primary.click();
  await text(storageError).waitFor();
  assert.equal(await badge.innerText(), "数字没核验 1 处 ›");
  assert.ok(await primary.isEnabled());
  unavailable = false;
  await primary.dblclick();
  await tab.getByText(/本页已由你对照译文图核对/).waitFor();
  assert.deepEqual(checks, [{ file, page: 2, checked: true, image: entry.image, item_ids: [1] }]);
  assert.ok(await primary.isDisabled());
  assert.equal(await badge.count(), 0);
  // The automatic result stays, so the row still matches the count in the task summary.
  assert.match(await row.innerText(), /建议复核[^]*你已核对本页数字/);
  assert.match(await tab.locator(".scan-tabs .btn").first().innerText(), /^✓/);
  await tab.screenshot({ path: out+"/checked.png" });
  await text("撤销核对").click();
  await text("有 1 处没能自动核对").waitFor();
  assert.equal(await badge.innerText(), "数字没核验 1 处 ›");
  // The page changed in another window: refused, and the new page is shown at once.
  entry.image = "c".repeat(64);
  const shown = images;
  const answer = tab.waitForResponse("**/numbers/check");
  await primary.click();
  assert.equal((await answer).status(), 400);
  await text(staleError).waitFor();
  while (images === shown) await tab.waitForTimeout(20);
  await primary.click();
  await tab.getByText(/本页已由你对照译文图核对/).waitFor();
  assert.equal(checks.at(-1).image, entry.image);
  delete entry.checked;
  await press("Escape");
  await tab.locator(".modal").waitFor({ state: "detached" });
  // A list requested before a choice may arrive after it. It must not undo the choice or the typing.
  const refetch = () => tab.evaluate(async () => {
    const { fetchPdfPagesSnapshot } = await import("/src/views/workspace-pdf-pages.ts");
    void fetchPdfPagesSnapshot("pdf", "demo");
  });
  resetChoices();
  Object.assign(entry, { redraw_state: "" });
  await render();
  await badge.click();
  let releaseList;
  heldList = new Promise(resolve => { releaseList = resolve; });
  const held = tab.waitForRequest("**/pdf-pages/numbers");
  await refetch();
  await held;
  await press("1");
  await text("已选 1 / 3 处").waitFor();
  await tab.locator(".scan-panel input").fill("9.9");
  const arrived = tab.waitForResponse("**/pdf-pages/numbers");
  heldList = undefined;
  releaseList();
  await arrived;
  await tab.waitForTimeout(100);
  await text("已选 1 / 3 处").waitFor();
  assert.equal(await tab.locator(".scan-panel input").inputValue(), "9.9");
  assert.equal(await badge.innerText(), "数字待确认 2 处 ›");
  // The same late list after the dialog was closed must not bring the old count back.
  await press("Escape");
  await tab.locator(".modal").waitFor({ state: "detached" });
  heldList = new Promise(resolve => { releaseList = resolve; });
  const heldAgain = tab.waitForRequest("**/pdf-pages/numbers");
  await refetch();
  await heldAgain;
  await badge.click();
  await press("ArrowLeft");
  await text("撤销选择").click();
  await text("已选 0 / 3 处").waitFor();
  await press("Escape");
  await tab.locator(".modal").waitFor({ state: "detached" });
  const late = tab.waitForResponse("**/pdf-pages/numbers");
  heldList = undefined;
  releaseList();
  await late;
  await tab.waitForTimeout(100);
  assert.equal(await badge.innerText(), "数字待确认 3 处 ›");
  await badge.click();
  await press("1");
  await text("已选 1 / 3 处").waitFor();
  // The last poll of a redraw fails to read the numbers. The panel must still learn the outcome.
  await tab.locator(".scan-tabs .btn").nth(1).click();
  for (const i of [2, 3]) {
    await press("1");
    await text(`已选 ${i} / 3 处`).waitFor();
  }
  await primary.click();
  await text("正在重新生成第 2 页").waitFor();
  unavailable = true;
  await settle("failed", "数字未能写入，已保留上一版译文。");
  await text("正在重新生成第 2 页").waitFor();
  unavailable = false;
  await text("第 2 页没有重新生成成功").waitFor();
  await tab.getByText(/再次重新生成会按页计费/).waitFor();
  assert.equal(await primary.innerText(), "重新生成");
  // An image that was paid for but not delivered is offered without a second bill.
  entry.redraw_saved = true;
  await refetch();
  await tab.getByText(/再试不会重复收取生图费用/).waitFor();
  assert.equal(await primary.innerText(), "写进译文");
  await tab.screenshot({ path: out+"/saved.png" });
  delete entry.redraw_saved;
  await press("Escape");
  await tab.locator(".modal").waitFor({ state: "detached" });
  // A recorded change that never reached the page can still be applied after reopening.
  Object.assign(entry, { redraw_state: "not_applied" });
  entry.items[0].choice = { kind: "pick", value: "V-028" };
  entry.items[0].unverified = false;
  await render();
  assert.equal(await badge.innerText(), "数字改动待写入 ›");
  await badge.click();
  await text("已记录 1 处改动，还没写进译文").waitFor();
  assert.ok(await primary.isEnabled());
  assert.deepEqual(errors, []);
  console.log("PDF number review passed");
} finally {
  await browser.close();
  await server.close();
}
