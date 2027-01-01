// 界面异步流程的行为测试（CODE_AUDIT_2026-08-31.md 第 1323-1326 行「预算内没查完的」三项）。
//
// 这三条以前只有静态读码结论，没有任何可执行的证据：
//   1. ui/src/api-client.ts saveBinaryDownload：保存框默认名直接用服务端
//      Content-Disposition 里的 filename，拿不到才退回调用方给的兜底名。
//   2. ui/src/views/workspace-pdf-pages.ts runPdfBatchRerun：单页 rerunPdfPage 抛错时
//      只弹 toast，随后跳过 waitForRerunSlot、batch.done 照常 +1，继续发下一页。
//   3. ui/src/views/tasks.ts watchTask：streamTask 内部 7 次退避后抛出，catch 里
//      getTask 成功且非终态就 setTimeout(0) 再开一轮 watchTask——跨轮没有上限。
//
// 这里不启浏览器、不连后端、不碰 ui/node_modules：用 node 自带的类型擦除直接加载
// ui/src 的 .ts（加载钩子见下），给 Tauri 接口 / 原生保存框 / fetch / 定时器全部打桩，
// 然后驱动真实函数，断言它们实际发出的请求顺序和实际传给保存框的文件名。
//
// 运行：node tests/ui_async_flows.mjs [场景名]（不带参数跑全部场景）
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { dirname, resolve as resolvePath } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const UI = fileURLToPath(new URL("../ui/src/", import.meta.url));

// ---------------------------------------------------------------------------
// 加载钩子：把 ui/src 的 .ts 当成 ES 模块加载
//   - 相对导入不带扩展名（仓库用 moduleResolution=bundler，node 不会自己猜），补 .ts / index.ts；
//   - import.meta.glob("./catalog/*.json") 是 Vite 专有语法，展开成显式 import；
//   - import.meta.env 只在 Vite 里有，换成一个最小的常量对象；
//   - @tauri-apps/* 与 opencc-js 用桩代替（真正的 Tauri IPC 由 __TAURI_INTERNALS__ 兜住）；
//   - .css 一律当空模块（样式与这里的断言无关）。
// ---------------------------------------------------------------------------
const STUBBED = /\.css$|^@tauri-apps\/|^opencc-js/;
const STUB_SOURCE = `const noop = () => {};
export const invoke = async (cmd, args) => globalThis.__TAURI_INTERNALS__.invoke(cmd, args);
export const isTauri = () => true;
export const save = async (options) => globalThis.__TAURI_INTERNALS__.invoke("plugin:dialog|save", { options });
export const open = async (options) => globalThis.__TAURI_INTERNALS__.invoke("plugin:dialog|open", { options });
export const check = async () => null;
export const relaunch = async () => undefined;
export default noop;`;

/** 把 import.meta.glob("./catalog/*.json", { eager: true, import: "default" }) 展开成显式默认导入。 */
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
        // 只给解析结果，格式交给 node 的默认处理（.ts 的类型擦除、.json 的 JSON 模块），
        // 免得手写 "module-typescript" 这种内部格式名，换 node 版本就碎。
        return { url: candidate, shortCircuit: true };
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.startsWith("xlt-stub:")) return { format: "module", shortCircuit: true, source: STUB_SOURCE };
    if (url.startsWith("file:") && url.endsWith(".json")) {
      // package.json 的 version 在两个视图里是命名导入，其余 json 只要默认导出。
      const data = readFileSync(fileURLToPath(url), "utf8");
      return {
        format: "module",
        shortCircuit: true,
        source: `export const version = ${JSON.stringify(JSON.parse(data).version ?? "")};\nexport default ${data};`,
      };
    }
    if (url.startsWith("file:") && url.endsWith(".ts")) {
      const path = fileURLToPath(url);
      let source = readFileSync(path, "utf8");
      if (path === resolvePath(UI, "views/workspace.ts")) source += "\nexport { openWorkspaceTask };";
      source = expandGlob(source, path);
      source = source.replace(/import\.meta\.env(\.[A-Za-z_]+)?/g, "({ DEV: false, PROD: true, MODE: 'production' })");
      return { format: "module", shortCircuit: true, source: stripTypeScriptTypes(source, { mode: "strip" }) };
    }
    return nextLoad(url, context);
  },
});

// ---------------------------------------------------------------------------
// 假 DOM：只实现界面代码真正用到的节点操作（append / classList / 事件 / 文本）。
// 不引 jsdom：仓库没有前端测试运行时，为一个文件装一套 DOM 实现不值得。
// ---------------------------------------------------------------------------
const noop = () => {};
const realSetTimeout = globalThis.setTimeout;
const sleep = (ms) => new Promise((resolve) => realSetTimeout(resolve, ms));

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.style = { setProperty: noop, removeProperty: noop, cssText: "" };
    this.classes = new Set();
    this.classList = {
      add: noop,
      remove: (name) => this.classes.delete(name),
      toggle: (name, on) => void (on ? this.classes.add(name) : this.classes.delete(name)),
      contains: () => false,
    };
    this.dataset = {};
    this.attributes = {};
    this.textContent = "";
    this.className = "";
    this._handlers = {};
    this.disabled = false;
    this.colSpan = 0;
    this.type = "";
    this.checked = false;
  }
  append(...nodes) {
    for (const node of nodes) this.children.push(node);
  }
  prepend(...nodes) {
    this.children.unshift(...nodes);
  }
  appendChild(node) {
    this.children.push(node);
    return node;
  }
  insertBefore(node) {
    this.children.push(node);
    return node;
  }
  removeChild(node) {
    this.children.splice(this.children.indexOf(node), 1);
    return node;
  }
  replaceChildren(...nodes) {
    this.children = nodes;
  }
  removeChild(node) {
    this.children = this.children.filter((child) => child !== node);
  }
  remove() {}
  replaceWith() {}
  get childNodes() {
    return this.children;
  }
  addEventListener(type, handler) {
    (this._handlers[type] ??= []).push(handler);
  }
  removeEventListener() {}
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  getAttribute(name) {
    return this.attributes[name] ?? null;
  }
  removeAttribute(name) {
    delete this.attributes[name];
  }
  querySelector() {
    return null;
  }
  querySelectorAll() {
    return [];
  }
  scrollIntoView() {}
  contains() {
    return false;
  }
  focus() {}
  setSelectionRange() {}
  click() {
    for (const handler of this._handlers.click ?? []) {
      handler({ currentTarget: this, preventDefault: noop, stopPropagation: noop, stopImmediatePropagation: noop });
    }
  }
  getBoundingClientRect() {
    return { top: 0, left: 0, width: 0, height: 0, bottom: 0, right: 0 };
  }
  get childNodes() {
    return this.children;
  }
  get firstChild() {
    return this.children[0] ?? null;
  }
  get lastChild() {
    return this.children.at(-1) ?? null;
  }
}

const documentStub = {
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_namespace, tag) => new FakeNode(tag),
  createTextNode: (text) => ({ nodeType: 3, textContent: text, _text: text }),
  addEventListener: noop,
  removeEventListener: noop,
  querySelector: () => null,
  querySelectorAll: () => [],
  getElementById: () => null,
  body: new FakeNode("body"),
  documentElement: new FakeNode("html"),
  head: new FakeNode("head"),
  activeElement: null,
};
globalThis.document = documentStub;
// morph.ts 加载时就取走 EventTarget 的原版 addEventListener，绑「能沿用的点击」也走它。
globalThis.EventTarget = globalThis.Element = FakeNode;
globalThis.window = globalThis;
window.addEventListener = noop;
window.removeEventListener = noop;
window.matchMedia = () => ({
  matches: false,
  addEventListener: noop,
  removeEventListener: noop,
  addListener: noop,
  removeListener: noop,
});
globalThis.localStorage = { getItem: () => null, setItem: noop, removeItem: noop };

// 可控定时器：界面代码用 window.setTimeout 退避重连、等重跑槽位，真等 2 秒一轮太慢；
// 而且「无限重连」这类缺口本来就是「跑不完」才暴露的，所以改成手动逐个执行。
const timers = [];
let timerSeq = 0;
window.setTimeout = (fn, ms) => {
  timers.push({ id: ++timerSeq, fn, ms });
  return timerSeq;
};
window.clearTimeout = (id) => {
  const index = timers.findIndex((timer) => timer.id === id);
  if (index >= 0) timers.splice(index, 1);
};
window.setInterval = () => 0;
window.clearInterval = noop;

/** 执行队首定时器（按注册顺序，忽略延迟），返回是否真的执行了一个。 */
async function runTimer() {
  const timer = timers.shift();
  if (!timer) return false;
  timer.fn();
  await sleep(0);
  return true;
}

/** 连跑至多 n 个定时器，返回实际执行个数。 */
async function runTimers(count) {
  let ran = 0;
  while (ran < count && (await runTimer())) ran += 1;
  return ran;
}

// Tauri IPC 桩：sidecar_info 给固定端口；原生保存框记下默认文件名后返回「用户取消」。
const dialogs = [];
window.__TAURI_INTERNALS__ = {
  invoke: async (command, args) => {
    if (command === "sidecar_info") return { port: 1, token: "test-token" };
    if (command === "plugin:dialog|save") {
      dialogs.push(args?.options ?? {});
      return null;
    }
    return null;
  },
  transformCallback: () => 0,
  unregisterCallback: noop,
};

const okResponse = (payload, headers = {}) => ({
  ok: true,
  status: 200,
  statusText: "OK",
  headers: { get: (name) => headers[String(name).toLowerCase()] ?? null },
  json: async () => payload,
  arrayBuffer: async () => new ArrayBuffer(0),
});
const failedResponse = (status, detail) => ({
  ok: false,
  status,
  statusText: "ERR",
  headers: { get: () => null },
  json: async () => ({ detail }),
  arrayBuffer: async () => new ArrayBuffer(0),
});

const findAll = (node, predicate, found = []) => {
  if (!node || typeof node !== "object") return found;
  if (predicate(node)) found.push(node);
  for (const child of node.children ?? []) findAll(child, predicate, found);
  return found;
};
const textOf = (node) =>
  (typeof node?.textContent === "string" ? node.textContent : node?._text ?? "") +
  (node?.children ?? []).map(textOf).join("");
const buttonsIn = (node) => findAll(node, (candidate) => candidate.tagName === "BUTTON");
const toasts = () =>
  findAll(documentStub.body, (node) => typeof node.className === "string" && node.className.includes("toast")).map(textOf);

// ---------------------------------------------------------------------------
// 场景 1：saveBinaryDownload 的默认文件名
// ---------------------------------------------------------------------------
async function save_binary_download_prefers_server_filename() {
  globalThis.fetch = async (url) => {
    const path = String(url);
    if (path.endsWith("/with-name")) {
      return okResponse({}, { "content-disposition": 'attachment; filename="translator-diagnostic-2026.zip"' });
    }
    if (path.endsWith("/with-path")) {
      return okResponse({}, { "content-disposition": 'attachment; filename="../../escape.zip"' });
    }
    return okResponse({});
  };
  const { ApiClient } = await import(pathToFileURL(resolvePath(UI, "api-client.ts")).href);
  const client = new ApiClient();
  await client.connect();

  await client.saveBinaryDownload("/with-name", "fallback.zip");
  assert.equal(
    dialogs.at(-1)?.defaultPath,
    "translator-diagnostic-2026.zip",
    "服务端给了 filename 时，保存框默认名必须用它——诊断包名字里的时间戳和场景是后端算的",
  );

  await client.saveBinaryDownload("/without-name", "fallback.zip");
  assert.equal(dialogs.at(-1)?.defaultPath, "fallback.zip", "没有 Content-Disposition 时必须退回调用方给的兜底名");

  // 钉住「原样使用」这件事本身：审计已判定本地 sidecar 可信、不构成可上报缺陷。
  // 将来若允许接远端服务，这条会先红，提醒先做文件名清洗，而不是悄悄带着路径分隔符进保存框。
  await client.saveBinaryDownload("/with-path", "fallback.zip");
  assert.equal(dialogs.at(-1)?.defaultPath, "../../escape.zip", "当前实现原样采用服务端文件名（本地 sidecar 可信）");
}

// ---------------------------------------------------------------------------
// 场景 2：runPdfBatchRerun 单页失败后跳过 waitForRerunSlot，直接发下一页
// ---------------------------------------------------------------------------
async function batch_rerun_skips_the_slot_wait_after_a_failure() {
  const requests = [];
  globalThis.fetch = async (url, init) => {
    const path = String(url);
    const method = init?.method ?? "GET";
    requests.push({ method, path, body: init?.body });
    if (path.endsWith("/health") || path.endsWith("/api/tasks")) return okResponse({});
    if (path.endsWith("/pdf-pages") && method === "GET") {
      return okResponse({
        task_id: "task-1",
        state: "done",
        terminal: true,
        actionable: false,
        review_enabled: false,
        rerun_actionable: true,
        rerun: { active: false, relative_path: "", page_number: 0, error: "" },
        files: [],
      });
    }
    if (path.endsWith("/pdf-pages/rerun")) {
      const page = JSON.parse(init?.body ?? "{}").page;
      // 第一页失败、第二页成功：失败那一页要是不等槽位就往下发，第二页会紧跟在后面。
      return page === 1 ? failedResponse(500, "rerun failed") : okResponse({});
    }
    return okResponse({});
  };

  const page = (number) => ({
    page_number: number,
    status: "failed",
    review_status: "skipped",
    attempts: 1,
    placeholder: false,
    error: "",
    review_summary: "",
    pending_action: "",
    user_skipped: false,
    skipped_oversize: false,
    quality_flagged: false,
  });
  const snapshot = {
    task_id: "task-1",
    state: "done",
    terminal: true,
    actionable: false,
    review_enabled: false,
    rerun_actionable: true,
    rerun: { active: false, relative_path: "", page_number: 0, error: "" },
    files: [
      {
        relative_path: "a.pdf",
        name: "a.pdf",
        page_count: 2,
        status: "completed",
        error: "",
        pages: [page(1), page(2)],
      },
    ],
  };

  const { buildPdfDonePanel } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-done.ts")).href);
  const { stateOf } = await import(pathToFileURL(resolvePath(UI, "views/workspace.ts")).href);
  stateOf("pdf").task = {
    task: { task_id: "task-1", surface: "pdf", state: "done", terminal: true },
    logs: [],
    phaseName: "",
    stageName: "",
    percent: 100,
    phaseIndex: 0,
    phaseTotal: 0,
    stageNames: new Map(),
    streamState: "connected",
    lastEventAt: 0,
    fileProgress: new Map(),
    pdfPagesSnapshot: snapshot,
  };

  const card = buildPdfDonePanel("pdf", stateOf("pdf").task, 1, document.createElement("div"));
  assert.ok(card, "终态任务应当渲染出逐页面板");
  const batchButton = buttonsIn(card).find((button) => textOf(button).includes("重新生成"));
  assert.ok(batchButton, "卡片上应当有「仅重新生成这 N 页」按钮");
  batchButton.click();
  await sleep(0);
  const confirm = buttonsIn(documentStub.body).find((button) => textOf(button) === "重新生成这 2 页");
  assert.ok(confirm, "确认弹窗里应当有「重新生成这 2 页」按钮");
  confirm.click();
  await sleep(20);

  const rerunPosts = requests.filter((request) => request.path.endsWith("/pdf-pages/rerun"));
  assert.deepEqual(
    rerunPosts.map((request) => JSON.parse(request.body).page),
    [1, 2],
    "第一页失败后仍然发第二页——这是当前实现的缺口行为，测试钉住它，改行为时先改这里",
  );
  const firstSnapshot = requests.findIndex((request) => request.path.endsWith("/pdf-pages") && request.method === "GET");
  const secondPost = requests.findIndex(
    (request) => request.path.endsWith("/pdf-pages/rerun") && JSON.parse(request.body).page === 2,
  );
  assert.ok(firstSnapshot === -1 || firstSnapshot > secondPost, "两页 POST 之间没有快照请求：失败分支跳过了 waitForRerunSlot");
  assert.ok(
    toasts().some((message) => message.includes("rerun failed")),
    "失败那一页要弹出错误 toast（详情来自后端 detail）",
  );

  // 剩下第二页的等待槽位定时器跑完，整批应当收尾，不会自己卡住。
  await runTimers(8);
  assert.equal(
    requests.filter((request) => request.path.endsWith("/pdf-pages/rerun")).length,
    2,
    "整批只有这两页，收尾后不该再发请求",
  );
}

// ---------------------------------------------------------------------------
// 场景：任务运行中直接「立即重试」，连点两下只发一次请求
// ---------------------------------------------------------------------------
async function running_page_retry_is_sent_once() {
  const posts = [];
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  globalThis.fetch = async (url, init) => {
    const path = String(url);
    if ((init?.method ?? "GET") === "POST") {
      posts.push(path);
      await held;
      return okResponse({ accepted: { applies_on: "now" } });
    }
    return okResponse({});
  };
  const page = (number, extra = {}) => ({ page_number: number, status: "success", placeholder: false, error: "",
    pending_action: "", user_skipped: false, skipped_oversize: false, ...extra });
  const failed = { status: "placeholder_pending", placeholder: true };
  const file = { relative_path: "a.pdf", name: "a.pdf", source_type: "pdf", pages: [] };
  const snapshot = { task_id: "retry", state: "running", terminal: false, actionable: true, files: [file] };
  const { pageActionButtons, pageActionItems, pageActionsNote } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-page-actions.ts")).href);
  const buttons = (value, shot = snapshot) => pageActionButtons("pdf", "retry", shot, file, value);
  const labels = (value, shot) => buttons(value, shot).map(textOf);

  assert.equal(pageActionsNote(snapshot), "", "运行中能直接操作，不再叫人先暂停");
  assert.deepEqual(labels(page(1, failed)), ["立即重试", "跳过该页"]);
  assert.deepEqual(labels(page(1, { ...failed, pending_action: "regenerate" })), ["取消重试", "跳过该页"]);
  assert.deepEqual(labels(page(1)), ["重新生成"]);
  assert.deepEqual(labels(page(1, { status: "rendered" })), [], "第一次还没跑完的页没有操作");
  assert.ok(buttons(page(1, { status: "pending", retry_active: true })).every((item) => item.disabled), "重试中按不动");
  const writing = { ...snapshot, actionable: false };
  assert.ok(buttons(page(1, failed), writing).every((item) => item.disabled));
  assert.ok(pageActionsNote(writing).includes("正在生成输出文件"));

  const [retry] = buttons(page(1, failed));
  retry.click();
  retry.click();
  await sleep(0);
  assert.ok(buttons(page(1, failed)).every((item) => item.disabled), "请求在路上时按钮按不动");
  release();
  await sleep(20);
  assert.equal(posts.length, 1, "连点两下只发一次");
  assert.ok(posts[0].endsWith("/pdf-pages/regenerate"));
  assert.ok(!buttons(page(1, failed))[0].disabled, "回来之后恢复");

  // 已经译好的页：运行中会马上计费并换掉现有译文，先确认。
  buttons(page(2))[0].click();
  await sleep(0);
  assert.equal(posts.length, 1, "确认前不发请求");

  // 逐页面板走同一套规则：没跑完的页没有按钮，已经排队的只能取消，不说「继续翻译后执行」。
  const { buildPdfRunPanel } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-grid.ts")).href);
  const panel = (...pages) => {
    const local = {
      task: { task_id: "retry", surface: "pdf", state: "running", terminal: false },
      pdfPagesSnapshot: { ...snapshot, review_enabled: true, rerun: { active: false }, files: [{ ...file, page_count: pages.length, pages }] },
    };
    return textOf(buildPdfRunPanel("pdf", local, () => new FakeNode("div")));
  };
  const queuedText = panel(page(1, { ...failed, pending_action: "regenerate" }));
  assert.ok(queuedText.includes("取消重试") && queuedText.includes("已排队"));
  const skipText = panel(page(1, { ...failed, pending_action: "skip" }));
  assert.ok(skipText.includes("取消跳过") && skipText.includes("第 1 页将跳过。") && !skipText.includes("继续翻译后执行"));
  const items = (value) => pageActionItems("retry", snapshot, file, value);
  assert.deepEqual(items(page(1, { status: "rendered" })), []);
  assert.ok(!panel(page(1, { status: "rendered" })).includes("重新生成"));
}

// ---------------------------------------------------------------------------
// 场景 3：watchTask 在事件流持续失败时跨轮无限重连
// ---------------------------------------------------------------------------
async function watch_task_reconnects_across_rounds_without_a_cap() {
  let streamAttempts = 0;
  let taskReads = 0;
  globalThis.fetch = async (url) => {
    const path = String(url);
    if (path.endsWith("/api/tasks")) return okResponse({ active: [], recent: [] });
    if (path.includes("/api/task-events?")) {
      streamAttempts += 1;
      return failedResponse(503, "stream down");
    }
    if (/\/api\/tasks\/[^/]+$/.test(path)) {
      taskReads += 1;
      // 事件流永远坏、任务详情永远「还在跑」——正是审计说的无上限重连场景。
      return okResponse({ task_id: "t-watch", surface: "excel", state: "running", terminal: false });
    }
    return okResponse({});
  };

  const { focusTask } = await import(pathToFileURL(resolvePath(UI, "views/tasks.ts")).href);
  focusTask({ task_id: "t-watch", surface: "excel", state: "running", terminal: false, logs: [] });
  await sleep(20);
  await runTimers(40);

  assert.ok(taskReads >= 2, "每轮耗尽后 catch 里要拉一次任务详情决定是否续连");
  assert.ok(
    streamAttempts >= 14,
    `事件流一直 503 时应当已经跨轮重连（至少 14 次尝试），实际 ${streamAttempts} 次——不足说明没跑满两轮`,
  );
  return `${streamAttempts} 次事件流尝试 / ${taskReads} 次任务详情`;
}

// ④ 顶栏「正在用的模型」（ui/src/running-models.ts）：运行中任务按用途汇总、去重，
//    中途换到备用连接的那一行标出来，药丸写「主模型 +N」。
async function running_models_summary() {
  const { summarizeRunningModels, runningPillSummary } = await import(
    pathToFileURL(resolvePath(UI, "running-models.ts")).href
  );
  const word = {
    surfaceLabel: () => "Word",
    modelSnapshot: { translation: { model: "gpt-6-luna", pool_connection_id: "c-main", pool_connection_label: "主连接" } },
    liveConnections: {},
  };
  const pdf = {
    surfaceLabel: () => "PDF",
    modelSnapshot: {
      image: { model: "gpt-image-2.6-sunburst", pool_connection_id: "c-pixel", pool_connection_label: "pixel" },
      pdf_review: { model: "gpt-6.1-sol", pool_connection_id: "c-pixel2", pool_connection_label: "pixel" },
      translation: { model: "gpt-6-luna", pool_connection_id: "c-main", pool_connection_label: "主连接" },
    },
    liveConnections: {},
  };
  const excel = {
    surfaceLabel: () => "Excel",
    modelSnapshot: { translation: { model: "gpt-6-luna", pool_connection_id: "c-main", pool_connection_label: "主连接" } },
    // 这个任务的文本翻译中途换到了备用连接，备用上配的是另一个模型。
    liveConnections: { translation: { connection_id: "c-club", connection_label: "apiclub", model: "deepseek-v4" } },
  };
  const local = {
    surfaceLabel: () => "CAD",
    modelSnapshot: { translation: { model: "qwen3.6-35b", mode: "local", pool_connection_id: "c-local" } },
    // 换回了开始时那条：不算换过。
    liveConnections: { translation: { connection_id: "c-local", connection_label: "Ollama", model: "qwen3.6-35b" } },
  };

  // 没有任务、只有老记录（没有模型快照）：不接管药丸。
  assert.equal(runningPillSummary(summarizeRunningModels([])), null);
  assert.equal(runningPillSummary(summarizeRunningModels([{ surfaceLabel: () => "Word", modelSnapshot: undefined }])), null);

  // 只有一个模型：药丸只写名字，不带「+N」。
  assert.deepEqual(runningPillSummary(summarizeRunningModels([word])), { label: "gpt-6-luna", extra: 0, switched: false });

  const rows = summarizeRunningModels([word, pdf]);
  assert.deepEqual(rows.map((row) => [row.role, row.model]), [
    ["translation", "gpt-6-luna"],
    ["image", "gpt-image-2.6-sunburst"],
    ["pdf_review", "gpt-6.1-sol"],
  ], "按用途排：文本翻译、图像翻译、图像翻译审核");
  assert.deepEqual(rows[0].tasks, [{ label: "Word", count: 1 }, { label: "PDF", count: 1 }], "同模型同连接的任务合成一行，分类型计数");
  assert.equal(rows[0].connectionLabel, "主连接");
  assert.deepEqual(runningPillSummary(rows), { label: "gpt-6-luna", extra: 2, switched: false });

  const switched = summarizeRunningModels([word, excel]);
  assert.equal(switched.length, 2, "换了备用连接的任务单独一行");
  assert.deepEqual(
    switched.map((row) => [row.model, row.connectionLabel, row.switched]),
    [["gpt-6-luna", "主连接", false], ["deepseek-v4", "apiclub", true]],
  );
  assert.deepEqual(runningPillSummary(switched), { label: "gpt-6-luna", extra: 1, switched: true });

  const back = summarizeRunningModels([local]);
  assert.equal(back[0].switched, false, "换回开始时那条连接不算换过");
  assert.match(back[0].model, /qwen3\.6-35b/);
  assert.notEqual(back[0].model, "qwen3.6-35b", "本地模型和空闲时一样带「本地 · 」前缀");
  return `${rows.length} 行 / 药丸 ${runningPillSummary(rows).label} +${runningPillSummary(rows).extra}`;
}

async function reopening_workspace_aborts_previous_stream() {
  const streams = [];
  globalThis.fetch = async (url, init) => {
    const path = String(url);
    if (path.includes("/api/task-events?")) {
      const signal = init.signal;
      const body = new ReadableStream({
        start(controller) {
          signal?.addEventListener("abort", () => controller.error(signal.reason), { once: true });
        },
      });
      streams.push({ signal, body });
      return { ok: true, body };
    }
    const id = path.match(/\/api\/tasks\/([^/]+)$/)?.[1];
    return okResponse(id ? { task_id: id, surface: "excel", state: "running", terminal: false } : {});
  };
  const { openWorkspaceTask } = await import(pathToFileURL(resolvePath(UI, "views/workspace.ts")).href);
  for (const [index, id] of ["first", "first", "second"].entries()) {
    await openWorkspaceTask("excel", id, () => true);
    await sleep(0);
    assert.equal(streams.length, index + 1);
    assert.equal(streams[index].body.locked, true);
    if (index) {
      assert.equal(streams[index - 1].signal?.aborted, true, "重开或切换任务必须中止旧请求");
      assert.equal(streams[index - 1].body.locked, false, "旧读取器必须释放");
      assert.equal(streams[index].signal.aborted, false);
    }
  }
}

async function aborted_stream_never_retries() {
  const { ApiClient } = await import(pathToFileURL(resolvePath(UI, "api-client.ts")).href);
  const client = new ApiClient();
  globalThis.fetch = async () => okResponse({});
  await client.connect();

  for (const mode of ["reject", "eof", "backoff"]) {
    const controller = new AbortController();
    const states = [];
    const before = timers.length;
    let calls = 0;
    globalThis.fetch = async (_, { signal }) => {
      calls++;
      if (mode === "reject") {
        return new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)));
      }
      if (mode === "backoff") return failedResponse(503, "offline");
      return new Response(new ReadableStream({
        start(stream) {
          stream.enqueue(new TextEncoder().encode("sub: 0\nevent: sub_open\ndata: {}\n\n"));
          signal.addEventListener("abort", () => stream.close());
        },
      }));
    };
    const result = client.streamTask("abort", noop, {
      signal: controller.signal,
      lastEventId: 42,
      onConnectionState: (state) => states.push(state),
    });
    await sleep(0);
    if (mode === "backoff") assert.equal(timers.length, before + 1);
    controller.abort();
    await sleep(0);
    assert.deepEqual(states, mode === "reject" ? [] : [mode === "eof" ? "connected" : "reconnecting"], mode);
    assert.equal(timers.length, before, mode);
    assert.equal(await result, 42);
    assert.equal(calls, 1, mode);
  }
}

// 几个页面、几个任务的订阅合用一条连接：换连接时从各自收到的地方接上，一条任务没了不连累别的。
async function task_streams_share_one_connection() {
  const { ApiClient } = await import(pathToFileURL(resolvePath(UI, "api-client.ts")).href);
  globalThis.fetch = async () => okResponse({});
  const [page, list] = [new ApiClient(), new ApiClient()];
  await page.connect();
  await list.connect();

  const opened = [];
  const open = () => opened.filter(({ signal }) => !signal.aborted);
  globalThis.fetch = async (url, { signal }) => {
    const subs = new URL(url).searchParams.getAll("sub");
    let stream;
    const body = new ReadableStream({ start(controller) { stream = controller; } });
    const send = (text) => stream.enqueue(new TextEncoder().encode(text));
    signal.addEventListener("abort", () => stream.error(signal.reason), { once: true });
    opened.push({
      signal, subs, send,
      event: (sub, id, type = "log") => send(`sub: ${sub}\nid: ${id}\nevent: ${type}\ndata: {"n":${id}}\n\n`),
      close: () => stream.close(),
    });
    subs.forEach((_, index) => send(`sub: ${index}\nevent: sub_open\ndata: {}\n\n`));
    return new Response(body);
  };
  const seen = {};
  const states = {};
  const watch = (client, name, task, options = {}) => client.streamTask(task, (event) => (seen[name] ??= []).push(event.id), {
    ...options, onConnectionState: (state) => (states[name] ??= []).push(state),
  });

  // 三类任务，页面和任务中心各订一份。
  const ends = ["a", "b", "c"].flatMap((task) => [watch(page, `page-${task}`, task), watch(list, `list-${task}`, task)]);
  await sleep(0);
  assert.equal(opened.length, 1, "同一刻的六个订阅只开一条连接");
  assert.deepEqual(opened[0].subs, ["a:0", "a:0", "b:0", "b:0", "c:0", "c:0"]);
  opened[0].event(0, 1);
  opened[0].event(1, 1);
  opened[0].send("sub: 0\nid: 2\nevent: log\nda"); // 换连接时只到了半条
  await sleep(0);

  // 再开一个任务：换一条连接，收过的不重发，半条的重新来。
  const late = watch(page, "page-d", "d", { lastEventId: 7 });
  await sleep(0);
  assert.equal(open().length, 1, "任何时候只占一条连接");
  assert.deepEqual(opened[1].subs, ["a:1", "a:1", "b:0", "b:0", "c:0", "c:0", "d:7"]);
  opened[1].event(0, 2);
  opened[1].event(1, 2);
  await sleep(0);
  assert.deepEqual(seen["page-a"], [1, 2]);
  assert.deepEqual(seen["list-a"], [1, 2]);
  assert.deepEqual(states["page-a"], ["connected", "connected"], "换连接不显示成「重新连接」");

  // 一个任务结束、一个任务没了，别的照收。
  opened[1].event(0, 3, "done");
  opened[1].event(1, 3, "done");
  opened[1].send("sub: 6\nevent: sub_missing\ndata: {}\n\n");
  opened[1].event(2, 1);
  await sleep(0);
  assert.equal(await ends[0], 3);
  assert.equal(await ends[1], 3);
  assert.deepEqual(states["page-d"], ["connected", "reconnecting"]);
  assert.deepEqual(seen["page-b"], [1]);
  assert.equal(opened.length, 2);

  // 连接断了：各自从收到的地方重连，还是合在一条里。
  opened[1].close();
  await sleep(0);
  assert.equal(states["page-b"].at(-1), "reconnecting");
  await runTimers(5);
  await sleep(0);
  const last = opened.at(-1);
  assert.equal(open().filter((item) => item === last).length, 1);
  assert.deepEqual([...last.subs].sort(), ["b:0", "b:1", "c:0", "c:0", "d:7"]);
  last.subs.forEach((_, index) => last.event(index, 9, "stopped"));
  await sleep(0);
  assert.deepEqual(await Promise.all([...ends, late]), [3, 3, 9, 9, 9, 9, 9]);
  assert.equal(last.signal.aborted, true, "没人订阅时关掉连接");
}

// 设置文件被占用时的后端桩和页面桩，下面几个场景共用。
function blockedSettings(answers) {
  const state = { busy: true, sent: [], host: new FakeNode("div") };
  globalThis.fetch = async (url, init) => {
    const path = new URL(url).pathname;
    if (init?.method) state.sent.push(`${init.method} ${path} ${init.body ?? ""}`);
    if (state.busy && /^\/api\/(settings|models\/roles|languages|domains|tm\/language-pairs|sources\/inspect)/.test(path)) {
      const detail = "暂时无法读取设置文件";
      return { ...failedResponse(409, detail), json: async () => ({ detail, reason: "settings_file_unreadable" }) };
    }
    return okResponse(structuredClone(answers[path] ?? {})); // 和真后端一样，每次给新的一份
  };
  document.getElementById = (id) => findAll(state.host, (node) => node.id === id)[0] ?? null;
  const HTMLSelectElement = class {
    static [Symbol.hasInstance](node) { return node?.tagName === "SELECT"; }
  };
  Object.assign(globalThis, {
    requestAnimationFrame: noop, dispatchEvent: noop, EventTarget: FakeNode, Element: FakeNode, HTMLElement: FakeNode, HTMLSelectElement,
    HTMLInputElement: class {}, HTMLTextAreaElement: class {}, ResizeObserver: class { observe() {} disconnect() {} },
  });
  FakeNode.prototype.querySelector = function (selector) {
    const named = (node) => node.tagName === selector.toUpperCase() || `.${node.className}`.replace(" ", " .").includes(selector);
    return findAll(this, (node) => node !== this && named(node))[0] ?? null;
  };
  FakeNode.prototype.dispatchEvent = function (event) {
    for (const handler of this._handlers[event.type] ?? []) handler({ type: event.type, detail: event.detail, currentTarget: this, target: this });
    return true;
  };
  state.settle = async () => {
    for (let i = 0; i < 12; i += 1) { await sleep(0); await runTimers(20); }
  };
  return state;
}
const loadUi = (name) => import(pathToFileURL(resolvePath(UI, name)).href);

// 不画表单、不写回；放开以后重画填回草稿也不算用户改动（以前会清空连接）。
async function unreadable_settings_are_never_saved_back() {
  const connection = {
    id: "c1", label: "公司账号", provider: "deepseek", model: "my-model", base_url: "http://127.0.0.1:9/v1",
    connection_mode: "cloud", api_mode: "auto", thinking: "auto", enabled: true,
  };
  const role = { source: "independent", source_options: [], access: "cloud", connections: [connection], ...connection };
  const page = blockedSettings({
    "/api/settings": { ui: 1 },
    "/api/models/roles": { roles: { translation: role, cleaner: role, image: role } },
    "/api/tasks": { active: [] },
    "/api/languages": { languages: [], source_options: [], target_options: [] },
  });
  const { host, sent, settle } = page;
  const view = await loadUi("views/settings.ts");
  view.mount(host, { page: "models" });
  await settle();
  const provider = () => document.getElementById("settings-model-provider");
  assert.equal(provider(), null, "没读到设置就不能画表单");
  assert.match(textOf(host), /有数据暂时无法读取/);
  assert.doesNotMatch(textOf(host), /无法连接本地翻译引擎/);
  view.openSettingsPage("data");
  await settle();
  assert.match(textOf(host), /重置/, "读不了时仍要能进「数据与维护」重置");

  page.busy = false;
  view.openSettingsPage("models");
  await settle();
  assert.equal(provider().value, "deepseek");
  await view.reRenderAfter(async () => undefined);
  await settle();
  assert.deepEqual(sent, [], "重画填回草稿不是用户改的，不能保存");
  provider().dispatchEvent(new Event("change"));
  await settle();
  assert.equal(sent.length, 1, "用户自己改的照样自动保存");
}

// 每类翻译页：没读到设置时只有说明和「重试」，放开后重试显示用户自己的设置。
async function translation_pages_wait_for_the_settings() {
  const extensions = ["pptx", "text", "subtitle", "vendor.other"];
  const page = blockedSettings({
    "/api/surfaces": { surfaces: extensions.map((id) => ({ key: `ext:${id}`, builtin: false, extensions: [`.${id}`], label: { zh: id } })) },
    "/api/tasks": { active: [] },
    "/api/languages": {
      source_options: [{ code: "auto", display_name: "自动识别" }],
      target_options: [{ code: "de", display_name: "德语" }, { code: "en", display_name: "英文" }],
    },
    "/api/settings": {
      excel_target_lang: "de", word_target_lang: "de", cad_target_lang: "de", pdf: { target_lang: "de" }, excel_output: {},
      cad_output: { locked_layers: "A-WALL, A-DOOR" },
      extensions: Object.fromEntries(extensions.map((id) => [id, { target_lang: "de" }])),
    },
  });
  await (await loadUi("surface-descriptors.ts")).loadSurfaceDescriptors();
  const workspace = await loadUi("views/workspace.ts");
  const controls = (node) => findAll(node, (item) => ["BUTTON", "INPUT", "SELECT", "TEXTAREA"].includes(item.tagName));
  const surfaces = ["excel", "word", "pdf", "cad", ...extensions.map((id) => `ext:${id}`)];
  const hosts = new Map();
  for (const surface of surfaces) {
    const host = new FakeNode("div");
    hosts.set(surface, host);
    workspace.mountWorkspace(host, {}, surface);
    await page.settle();
    workspace.rerender(surface); // 规则、模型状态读回来时会触发重画
    assert.deepEqual(controls(host).map(textOf), ["重试"], surface);
    assert.match(textOf(host), /有数据暂时无法读取.*暂时无法读取设置文件/, surface);
    const opened = workspace.openSourcePaths(surface, ["/tmp/a"]);
    await page.settle();
    assert.equal(await opened, false, surface);
  }
  assert.deepEqual(page.sent, [], "没读到设置时不能读取文件、保存或开始");

  page.busy = false;
  for (const surface of surfaces) {
    controls(hosts.get(surface))[0].click();
    await page.settle();
    assert.equal(workspace.stateOf(surface).targetLang, "de", surface);
    assert.ok(controls(hosts.get(surface)).length > 1, surface);
  }
  assert.equal(workspace.outputSettingPathPrefix("excel"), "excel_output");
  assert.equal(workspace.outputRecord("cad").locked_layers, "A-WALL, A-DOOR");
  assert.deepEqual(page.sent, []);
}

// 补充要求在「设置 · 翻译参数」里换过后，回到翻译页写的就是引擎会用的那条；任务进行中不动。
async function domain_preset_follows_settings() {
  Object.assign(window, { cancelAnimationFrame: noop });
  const answers = { "/api/languages": {}, "/api/tasks": { active: [] } };
  const page = blockedSettings(answers);
  page.busy = false;
  const save = (name) => {
    answers["/api/settings"] = Object.fromEntries(["excel", "word", "cad"].flatMap((surface) => [
      [`${surface}_domain_preset`, name], [`${surface}_domain_custom_prompts`, { 电气图纸: {}, [name]: {} }],
    ]));
  };
  save("电气图纸");
  const workspace = await loadUi("views/workspace.ts");
  const visit = async (surface) => {
    const host = new FakeNode("div");
    workspace.mountWorkspace(host, {}, surface);
    await page.settle();
    workspace.unmountWorkspace(surface);
    assert.ok(textOf(host).includes("补充要求"), surface);
    return workspace.stateOf(surface).domainPreset;
  };
  for (const surface of ["excel", "word", "cad"]) {
    save("电气图纸");
    assert.equal(await visit(surface), "电气图纸", surface);
    save("合同");
    assert.equal(await visit(surface), "合同", surface);
  }
  workspace.stateOf("excel").task = { task: { task_id: "t", surface: "excel", state: "running", terminal: false }, logs: [], fileProgress: new Map() };
  save("医疗");
  await visit("excel").catch(() => undefined);
  assert.equal(workspace.stateOf("excel").domainPreset, "合同");
  // 任务结束后再翻译用的是设置里的那条，右栏跟着换。
  const ended = { task_id: "t", surface: "excel", state: "done", terminal: true, result: {} };
  workspace.adoptStartedTask("excel", ended);
  await page.settle();
  assert.equal(workspace.stateOf("excel").domainPreset, "医疗");
  // 两页挨着打开、读取重叠：后一页也要换。
  save("机械");
  workspace.mountWorkspace(new FakeNode("div"), {}, "word");
  workspace.mountWorkspace(new FakeNode("div"), {}, "cad");
  await page.settle();
  assert.deepEqual(["word", "cad"].map((surface) => workspace.stateOf(surface).domainPreset), ["机械", "机械"]);
}

// 「我的规则」：语言和补充要求没读到时不开编辑窗口，免得只剩「全部」可选。
async function rule_editor_waits_for_its_choices() {
  const page = blockedSettings({
    "/api/user-rules": { packs: [], enabled_count: 0 },
    "/api/tm/language-pairs": { target_options: [{ code: "de", display_name: "德语" }] },
  });
  const rules = await loadUi("views/rules.ts");
  rules.mount(page.host, {});
  await page.settle();
  const add = () => buttonsIn(page.host).find((button) => textOf(button) === "新建规则").click();
  const editors = () => findAll(document.body, (node) => node.className === "modal mr-dlg");
  add();
  await page.settle();
  assert.equal(editors().length, 0);
  assert.match(toasts().join(), /暂时无法读取设置文件/);
  page.busy = false;
  add();
  await page.settle();
  assert.match(textOf(editors()[0]), /德语/);
}

// 改规则第一次没存上（文件被占用），再点一次「保存」：存下的要是改过的那条，不能关了窗口却没存。
async function rule_edit_survives_a_failed_save() {
  Object.assign(window, { cancelAnimationFrame: noop });
  const saved = { packs: [{ id: "p1", name: "我的包", enabled: true, imported: false, imported_at: "", rules: [{
    id: "r1", name: "", enabled: true, kind: "keep", match: { mode: "contains", value: "ACME", ignore_case: false }, requirement: "", hint: "",
    when: { surfaces: [], target_langs: [], presets: [] }, expect: { mode: "regex", value: "", ignore_case: false }, expect_kind: "present", exempt: [],
  }] }], enabled_count: 1 };
  const page = blockedSettings({
    "/api/user-rules": saved,
    "/api/tm/language-pairs": { target_options: [{ code: "de", display_name: "德语" }] },
    "/api/user-rules/test": { ok: true, count: 1, lines: [{ text: "ACME", spans: [[0, 4]] }] },
    "/api/user-rules/range-check": { too_wide: false, matched: 1, total: 10, examples: [] },
  });
  page.busy = false;
  const answer = globalThis.fetch;
  const puts = [];
  globalThis.fetch = async (url, init) => {
    if (init?.method !== "PUT") return answer(url, init);
    puts.push(JSON.parse(init.body).packs[0].rules.map((rule) => rule.match.value));
    return puts.length === 1 ? failedResponse(409, "规则文件正被其他程序占用") : okResponse({ ...JSON.parse(init.body), enabled_count: 1 });
  };
  const rules = await loadUi("views/rules.ts");
  rules.mount(page.host, {});
  await page.settle();
  findAll(page.host, (node) => node._handlers?.dblclick)[0].dispatchEvent(new Event("dblclick"));
  await page.settle();
  const editor = findAll(document.body, (node) => node.className === "modal mr-dlg")[0];
  const value = findAll(editor, (node) => node.tagName === "INPUT" && node.value === "ACME")[0];
  value.value = "ACME-2";
  value.dispatchEvent(new Event("input"));
  await page.settle();
  const save = buttonsIn(editor).find((button) => textOf(button).startsWith("保存"));
  for (let round = 0; round < 2; round += 1) {
    save.dispatchEvent(new Event("click"));
    await page.settle();
  }
  assert.deepEqual(puts, [["ACME-2"], ["ACME-2"]]);
}

// 逐个统计文件时设置被占用：文件还在清单里、还勾选着，放开后点「继续统计」能数完；真坏的文件照旧移走。
async function busy_settings_keep_files_in_the_list() {
  const surfaces = ["pptx", "text", "subtitle", "vendor.other"];
  const paths = ["/tmp/a/1", "/tmp/a/2", "/tmp/a/bad"];
  const page = blockedSettings({
    "/api/surfaces": { surfaces: surfaces.map((id) => ({ key: `ext:${id}`, builtin: false, extensions: [`.${id}`], label: { zh: id } })) },
    "/api/languages": { source_options: [{ code: "auto", display_name: "自动识别" }], target_options: [{ code: "de", display_name: "德语" }] },
    "/api/settings": { extensions: Object.fromEntries(surfaces.map((id) => [id, { target_lang: "de" }])) },
    "/api/sources/scan": { items: paths.map((path) => ({ path, name: path.slice(7), relative_path: path.slice(7), counts_pending: true })), skipped: [] },
  });
  const answer = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const response = await answer(url, init);
    if (new URL(url).pathname === "/api/sources/scan") page.busy = true; // 读取一返回就被占用
    if (new URL(url).pathname !== "/api/sources/inspect" || !response.ok) return response;
    const { file } = JSON.parse(init.body);
    return file.endsWith("bad") ? failedResponse(400, "文件已损坏") : okResponse({ item: { path: file, segment_count: 7 } });
  };
  await (await loadUi("surface-descriptors.ts")).loadSurfaceDescriptors();
  const workspace = await loadUi("views/workspace.ts");
  for (const surface of surfaces.map((id) => `ext:${id}`)) {
    Object.assign(page, { busy: false, sent: [] });
    const host = new FakeNode("div");
    workspace.mountWorkspace(host, {}, surface);
    await page.settle();
    await Promise.all([workspace.openSourcePaths(surface, ["/tmp/a"]), page.settle()]);
    const st = workspace.stateOf(surface);
    assert.equal(page.sent.filter((line) => line.includes("/api/sources/inspect")).length, 1, "读不到设置就停下，不接着逐个失败");
    assert.deepEqual(st.files.map((file) => [file.path, file.counts_pending]), paths.map((path) => [path, true]), surface);
    assert.deepEqual([...st.selected], paths, surface);
    assert.deepEqual(st.skipped, [], surface);
    assert.match(toasts().at(-1), /统计没能继续/);

    page.busy = false;
    buttonsIn(host).find((button) => textOf(button) === "继续统计").click();
    await page.settle();
    assert.deepEqual(st.files.map((file) => [file.path, file.counts_pending]), paths.slice(0, 2).map((path) => [path, false]), surface);
    assert.deepEqual([...st.selected], paths.slice(0, 2), surface);
    assert.deepEqual(st.skipped.map((file) => file.path), [paths[2]], surface);
  }
}

// ⑤ 任务中心：最近 200 条以外的旧任务一页一页取来，先画 200 行、滚到底再接着画；点开旧任务单独取整条记录。
async function task_center_shows_archived_tasks() {
  globalThis.HTMLElement = FakeNode;
  globalThis.Element = FakeNode;
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  const older = (index) => ({ task_id: `old${index}`, surface: "excel", state: "done", terminal: true, source_label: `旧文件${index}.xlsx`, created_at: 1000 - index });
  const requests = [];
  globalThis.fetch = async (url) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, "");
    requests.push(path);
    if (path === "/api/tasks") return okResponse({ active: [], recent: [{ ...older(0), task_id: "recent", created_at: 5000 }] });
    if (path === "/api/tasks/archived") return okResponse({ tasks: Array.from({ length: 200 }, (_, index) => older(index)), next_before: 7 });
    if (path === "/api/tasks/archived?before=7") return okResponse({ tasks: [older(200), older(201), { ...older(0), task_id: "recent" }], next_before: null });
    if (path === "/api/tasks/old201") return okResponse({ ...older(201), model_snapshot: { translation: { label: "文本翻译", model: "full-record-model" } } });
    return okResponse({});
  };
  const { mount, unmount } = await import(pathToFileURL(resolvePath(UI, "views/tasks.ts")).href);
  const container = new FakeNode("div");
  mount(container, {});
  for (let round = 0; round < 5; round += 1) {
    await sleep(10);
    await runTimers(20);
  }
  const [list, detail] = container.children;
  const rows = () => [...new Set(findAll(list, (node) => node.dataset?.taskId).map((node) => node.dataset.taskId))];
  assert.equal(requests.filter((path) => path.startsWith("/api/tasks/archived")).length, 2, "两页各取一次");
  assert.equal(rows().length, 200, "先画 200 行");
  assert.equal(rows()[0], "recent");

  Object.assign(list, { scrollTop: 9000, clientHeight: 800, scrollHeight: 10000 });
  for (const handler of list._handlers.scroll) handler();
  assert.equal(findAll(list, (node) => node.className === "tk-rows")[0].classes.has("stag"), false, "接着画的行不排队浮现");
  assert.equal(rows().length, 203, "滚到底部附近接着画完，和最近记录重复的那条只画一次");

  findAll(list, (node) => node.dataset?.taskId === "old201")[0].click();
  await sleep(10);
  assert.ok(requests.includes("/api/tasks/old201"), "点开旧任务要取整条记录");
  assert.ok(textOf(detail).includes("full-record-model"), "详情按整条记录画");
  unmount();
}

// ⑥ 归档读不了要说一声并自动重试；取到一半清空了任务记录，回来的那一页不能把旧任务加回来。
async function archived_tasks_retry_and_clear() {
  globalThis.HTMLElement = FakeNode;
  globalThis.Element = FakeNode;
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  const polls = [];
  window.setInterval = (fn) => polls.push(fn);
  const old = (index) => ({ task_id: `old${index}`, surface: "excel", state: "done", terminal: true, created_at: 100 - index });
  const archivedCalls = [];
  let answer = async () => failedResponse(409, "locked");
  globalThis.fetch = async (url) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, "");
    if (path === "/api/tasks") return okResponse({ active: [], recent: [] });
    if (path.startsWith("/api/tasks/archived")) {
      archivedCalls.push(path);
      return answer();
    }
    return okResponse({});
  };
  const { mount, unmount, forgetClearedTasks } = await import(pathToFileURL(resolvePath(UI, "views/tasks.ts")).href);
  const shown = (container) => new Set(findAll(container, (node) => node.dataset?.taskId).map((node) => node.dataset.taskId));
  const settle = async () => {
    await sleep(10);
    await runTimers(20);
  };
  const first = new FakeNode("div");
  mount(first, {});
  await settle();
  assert.ok(toasts().some((message) => message.includes("较早的任务记录暂时读不了")), "读不了要说一声");
  for (const poll of polls) poll();
  await settle();
  assert.equal(archivedCalls.length, 1, "30 秒内不跟着巡检反复问");

  const realNow = Date.now;
  Date.now = () => realNow() + 31_000;
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  answer = async () => (archivedCalls.length === 2 ? okResponse({ tasks: [old(1)], next_before: 5 }) : held);
  for (const poll of polls) poll();
  await settle();
  assert.deepEqual(archivedCalls.slice(1), ["/api/tasks/archived", "/api/tasks/archived?before=5"], "到点后自动接着取");
  assert.ok(shown(first).has("old1"));

  forgetClearedTasks();
  release(okResponse({ tasks: [old(2)], next_before: null }));
  answer = async () => okResponse({ tasks: [], next_before: null });
  await settle();
  unmount();
  const second = new FakeNode("div");
  mount(second, {});
  await settle();
  assert.deepEqual([...shown(second)], [], "清空后旧任务不再出现，在途的那一页也不算");
  unmount();
  Date.now = realNow;
}

// ⑦ 复核摘要一时没读到，不能记成「打不开」：过一会儿再读，读到了按钮就出现，等的时候不反复问。
async function review_buttons_come_back_after_a_failed_summary() {
  globalThis.requestAnimationFrame = noop;
  globalThis.HTMLElement = FakeNode;
  globalThis.Element = FakeNode;
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  const available = { available: true, kind: "word", rewritable: true, reason: "", totals: { rows: 3, edited: 0 }, rewrite: null };
  const task = (id) => ({ task_id: id, surface: "word", state: "done", terminal: true, created_at: id === "oldengine" ? 2 : 1 });
  const asked = [];
  const answers = {
    busy: [() => failedResponse(409, "占用"), () => { throw new TypeError("network"); }, () => okResponse(available)],
    oldengine: [() => failedResponse(404, "Not Found")],
    moving: [],
    stale: [],
    pages: [() => failedResponse(409, "占用"), () => okResponse(available)],
  };
  globalThis.fetch = async (url) => {
    const path = String(url).replace(/^https?:\/\/[^/]+/, "");
    const id = /^\/api\/tasks\/(\w+)\/review-edit\/summary$/.exec(path)?.[1];
    if (id) {
      asked.push(id);
      return (answers[id].shift() ?? (() => okResponse(available)))();
    }
    if (path.startsWith("/api/tasks/archived")) return okResponse({ tasks: [], next_before: null });
    if (path === "/api/tasks") return okResponse({ active: [], recent: ["busy", "oldengine", "moving", "stale"].map(task) });
    const one = /^\/api\/tasks\/(busy|oldengine|moving|stale)$/.exec(path)?.[1];
    return okResponse(one ? task(one) : {});
  };
  const timesAsked = (id) => asked.filter((item) => item === id).length;
  const { mount, unmount } = await import(pathToFileURL(resolvePath(UI, "views/tasks.ts")).href);
  const container = new FakeNode("div");
  mount(container, {});
  await sleep(10);
  await runTimers(20);
  const [list, detail] = container.children;
  const choose = async (id) => {
    findAll(list, (node) => node.dataset?.taskId === id)[0].click();
    await sleep(10);
  };
  const button = () => buttonsIn(detail).find((node) => textOf(node).includes("复核译文"));

  await choose("busy");
  assert.equal(timesAsked("busy"), 1);
  assert.equal(button(), undefined);
  await choose("oldengine");
  await choose("busy");
  assert.equal(timesAsked("busy"), 1, "还没到重试的时候，重画详情不能又问一次");
  for (let round = 0; round < 6 && !button(); round += 1) {
    await runTimers(5);
    await sleep(10);
  }
  assert.ok(button(), "读到以后按钮要出现，不用重开软件");
  assert.equal(timesAsked("busy"), 3);
  await choose("oldengine");
  await runTimers(5);
  await sleep(10);
  assert.equal(timesAsked("oldengine"), 1, "没有这个接口的旧引擎不反复问");

  // 更新译文时一直读不到：越问越慢，不会每秒问个不停。
  answers.moving.push(
    () => okResponse({ ...available, rewrite: { active: true } }),
    ...Array.from({ length: 6 }, () => () => failedResponse(500, "x")),
  );
  timers.length = 0;
  await choose("moving");
  const waits = [];
  while (timesAsked("moving") < 7) {
    const before = timesAsked("moving");
    const ms = timers[0].ms;
    await runTimer();
    await sleep(10);
    if (timesAsked("moving") > before) waits.push(ms);
  }
  assert.deepEqual(waits, [1000, 2000, 4000, 8000, 16000, 30000]);

  // 改了译文后刷新失败，重试前切走了：回来要重读，不能一直显示旧的条数。
  answers.stale.push(
    () => okResponse({ ...available, totals: { rows: 3, review: 0, pending: 1, applied: 0 } }),
    () => failedResponse(409, "占用"),
    () => okResponse({ ...available, totals: { rows: 3, review: 0, pending: 2, applied: 0 } }),
  );
  timers.length = 0;
  await choose("stale");
  const { notifyReviewRewriteComplete } = await import(pathToFileURL(resolvePath(UI, "review-edit/pdf-helpers.ts")).href);
  notifyReviewRewriteComplete("stale");
  await sleep(10);
  assert.equal(timesAsked("stale"), 2);
  assert.ok(button(), "刷新失败时按钮和上次的条数留着");
  await choose("oldengine");
  await runTimers(5);
  assert.equal(timesAsked("stale"), 2, "没在看就先不问");
  await choose("stale");
  await sleep(10);
  assert.equal(timesAsked("stale"), 3, "回来时重读");
  await choose("oldengine");
  await choose("stale");
  assert.equal(timesAsked("stale"), 3, "读到以后不再问");
  unmount();

  // PDF 页面卡片上的「改文字」是另一份缓存，同样的规矩。
  const { buildPdfDonePanel } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-done.ts")).href);
  const { stateOf } = await import(pathToFileURL(resolvePath(UI, "views/workspace.ts")).href);
  const page = { page_number: 1, status: "success", review_status: "passed", inplace_status: "done", inplace_requested: true, inplace_review: 1 };
  stateOf("pdf").task = {
    task: { task_id: "pages", surface: "pdf", state: "done", terminal: true },
    logs: [], stageNames: new Map(), fileProgress: new Map(),
    pdfPagesSnapshot: {
      task_id: "pages", state: "done", terminal: true, actionable: false, review_enabled: true, rerun_actionable: true,
      rerun: { active: false, relative_path: "", page_number: 0, error: "" },
      files: [{ relative_path: "a.pdf", name: "a.pdf", page_count: 1, status: "completed", error: "", pages: [page] }],
    },
  };
  answers.pages[1] = () => okResponse({ ...available, kind: "pdf", editable_pages_by_file: { "a.pdf": [1] } });
  const editable = () => buttonsIn(buildPdfDonePanel("pdf", stateOf("pdf").task, 1, document.createElement("div"))).some((node) => textOf(node) === "改文字");
  assert.equal(editable(), false);
  await sleep(10);
  assert.equal(editable(), false);
  assert.equal(timesAsked("pages"), 1, "还没到重试的时候，重画卡片不能又问一次");
  for (let round = 0; round < 6 && !editable(); round += 1) {
    await runTimers(5);
    await sleep(10);
  }
  assert.ok(editable(), "读到以后「改文字」要出现");
  assert.equal(timesAsked("pages"), 2);
}

// 打完字直接点「记入记忆库」：只用于这份文件所在的文件夹，不能记成对所有文件生效；没存下就不记。
async function review_term_is_kept_for_this_project_only() {
  const row = { key: "r1", source: "甲方 Client 负责", model: "The Client pays", current: "The Client pays", kept: false, pending: false, applied: false, review: true, flagged: true, confirmed: false, reason: "", page: null, before: [], after: [], order: 0, ask: null };
  const page = () => ({ task_id: "t", kind: "cad", target_lang: "en", rewritable: true, reason: "", max_len: 25, asking: 0, rewrite: { active: false }, totals: { rows: 1, review: 1, pending: 0, applied: 0 }, files: [{ key: "a", memory_scope: "ProjB", name: "a.docx", output_name: "a.docx", rows: [{ ...row }] }] });
  const remembered = [];
  let fail = true;
  const client = {
    getReviewEdit: async () => page(),
    saveReviewEdit: async () => {
      if (fail) throw new Error("磁盘满了");
      return { pending: 1 }; // 图纸存下修改后不回提示
    },
    request: async (path, init) => { if (path === "/api/tm/entries") remembered.push(JSON.parse(init.body).scope); return { status: "written" }; },
  };
  Object.assign(globalThis, { requestAnimationFrame: noop, ResizeObserver: undefined });
  const { openReviewEditor } = await loadUi("views/tasks-review-edit.ts");
  FakeNode.prototype.querySelector = function (selector) { return findAll(this, (node) => node !== this && `.${node.className}`.replaceAll(" ", " .").split(" ").includes(selector))[0] ?? null; };
  openReviewEditor({ client: async () => client, taskId: "t", title: "t", describe: () => null, onChange: noop, onClose: noop });
  await sleep(10);
  const find = (name) => findAll(documentStub.body, (node) => String(node.className).split(" ").includes(name))[0];
  const box = find("rve-input");
  box.value = "The Employer pays";
  for (const handler of box._handlers.input) handler();
  await runTimers(5); // 提示条等停下打字才出现
  const press = async () => {
    const remember = buttonsIn(find("rve-term-bar")).find((node) => textOf(node) === "记入记忆库");
    for (const handler of remember._handlers.click) handler({ detail: 1, preventDefault: noop, stopPropagation: noop });
    await sleep(10);
  };
  await press();
  assert.deepEqual(remembered, []);
  fail = false;
  await press();
  assert.deepEqual(remembered, ["ProjB"]);
}

// 短句里只改了译文的一个词：不能把整句原文和这个词配成一对，先问对应哪个原文词。
async function review_short_source_asks_for_the_word() {
  const row = { key: "r1", source: "钢筋混凝土梁", model: "Reinforced concrete beam", current: "Reinforced concrete beam", kept: false, pending: false, applied: false, review: true, flagged: true, confirmed: false, reason: "", page: null, before: [], after: [], order: 0, ask: null };
  const page = () => ({ task_id: "t", kind: "word", target_lang: "en", rewritable: true, reason: "", max_len: 25, asking: 0, rewrite: { active: false }, totals: { rows: 1, review: 1, pending: 0, applied: 0 }, files: [{ key: "a", name: "a.docx", output_name: "a.docx", rows: [{ ...row }] }] });
  const remembered = [];
  const client = {
    getReviewEdit: async () => page(),
    saveReviewEdit: async () => ({ pending: 1 }),
    request: async (path, init) => { if (path === "/api/tm/entries") remembered.push(JSON.parse(init.body)); return { status: "written" }; },
  };
  Object.assign(globalThis, { requestAnimationFrame: noop, ResizeObserver: undefined });
  const { openReviewEditor } = await loadUi("views/tasks-review-edit.ts");
  FakeNode.prototype.querySelector = function (selector) { return findAll(this, (node) => node !== this && `.${node.className}`.replaceAll(" ", " .").split(" ").includes(selector))[0] ?? null; };
  openReviewEditor({ client: async () => client, taskId: "t", title: "t", describe: () => null, onChange: noop, onClose: noop });
  await sleep(10);
  const find = (name) => findAll(documentStub.body, (node) => String(node.className).split(" ").includes(name))[0];
  const box = find("rve-input");
  box.value = "Reinforced concrete girder";
  for (const handler of box._handlers.input) handler();
  await runTimers(5); // 提示条等停下打字才出现
  const remember = buttonsIn(find("rve-term-bar")).find((node) => textOf(node) === "记入记忆库");
  for (const handler of remember._handlers.click) handler({ detail: 1, preventDefault: noop, stopPropagation: noop });
  await sleep(10);
  assert.deepEqual(remembered, [], "不能把「钢筋混凝土梁」记成「girder」");
  assert.ok(find("rve-term-src-input"), "先问对应哪个原文词");
}

// 「复核译文」：「改成」里打了字没按「确定」就点「没问题」，走「确定」那条路存下，不记「没问题」。
async function review_fine_button_saves_typed_text() {
  const sent = [];
  let fail = false;
  let release = null; // 非 null 时下一次刷新列表卡住，用来在「存完、还没刷新」时连点
  let hold = false;
  let holdSave = false;
  const row = (key, overrides) => ({
    key, source: `原文${key}`, model: `译${key}`, current: `译${key}`, kept: false, pending: false, applied: false,
    review: true, flagged: true, confirmed: false, reason: "", count: 1, issue: null, location: "", page: null,
    writable: true, before: [], after: [], order: 0, ask: null, ...overrides,
  });
  let rows = [];
  globalThis.fetch = async (url, init) => {
    const path = new URL(url).pathname;
    if (init?.method) {
      // 只留这次真正要求做的那一项。
      const { value, undo, keep_source: keepSource, confirm } = JSON.parse(init.body);
      sent.push(confirm ? { confirm } : undo ? { undo } : keepSource ? { keepSource } : { value });
      if (holdSave) await new Promise((resolve) => (release = resolve));
      return fail ? failedResponse(500, "磁盘满了") : okResponse({ pending: 1, saved: { memory: 0, rules: 0 } });
    }
    if (path.endsWith("/review-edit") && hold) await new Promise((resolve) => (release = resolve));
    return okResponse({
      available: true, kind: "word", rewritable: true, reason: "", max_len: 25, target_lang: "",
      totals: { rows: rows.length, review: rows.length, pending: 0, applied: 0 }, rewrite: { active: false },
      files: [{ key: "a", name: "a.docx", output_name: "a.docx", rows: structuredClone(rows) }],
    });
  };
  Object.assign(globalThis, { requestAnimationFrame: noop, ResizeObserver: undefined });
  const { openReviewEditor } = await loadUi("views/tasks-review-edit.ts");
  const { ApiClient } = await loadUi("api-client.ts");
  const client = new ApiClient();
  await client.connect();

  const open = async (overrides = {}) => {
    sent.length = 0;
    fail = false;
    hold = false;
    holdSave = false;
    rows = [row("1", overrides), row("2"), row("3")];
    documentStub.body.children = [];
    openReviewEditor({ client: async () => client, taskId: "t", title: "t", describe: () => null, onChange: noop, onClose: noop });
    await sleep(10);
  };
  const find = (predicate) => findAll(documentStub.body, predicate)[0];
  const input = () => find((node) => node.tagName === "TEXTAREA" && String(node.className).startsWith("rve-input"));
  const source = () => textOf(find((node) => String(node.className).startsWith("rve-source")));
  const type = (value) => {
    input().value = value;
    for (const handler of input()._handlers.input) handler();
  };
  const fine = () => buttonsIn(documentStub.body).find((node) => textOf(node).includes("没问题"));
  const click = (button, detail = 1) => {
    for (const handler of button._handlers.click) handler({ detail, preventDefault: noop, stopPropagation: noop });
  };
  const sentAfter = async (action) => {
    sent.length = 0;
    action();
    await sleep(10);
    return sent;
  };

  for (const [typed, expected] of [
    ["改好的", [{ value: "改好的" }]],
    ["", [{ undo: true }]],
    ["原文1", [{ keepSource: true }]],
    [" 译1 ", [{ confirm: true }]], // 和现在的译文一样：等于没打字
    [null, [{ confirm: true }]],
  ]) {
    await open();
    if (typed !== null) type(typed);
    assert.deepEqual(await sentAfter(() => click(fine())), expected, `打了 ${JSON.stringify(typed)}`);
    assert.match(source(), /原文2/, "处理完跳到下一条");
  }

  const ask = { state: "ready", request: "短一点", translation: "重译的", note: "", saved: null };
  await open({ ask });
  assert.deepEqual(await sentAfter(() => click(fine())), [{ confirm: true }], "重译结果没动过");
  await open({ ask });
  type("又改过");
  assert.deepEqual((await sentAfter(() => click(fine())))[0], { value: "又改过" });

  await open();
  type("改好的");
  fail = true;
  assert.deepEqual(await sentAfter(() => click(fine())), [{ value: "改好的" }]);
  assert.match(source(), /原文1/, "没存上要留在原行");
  assert.equal(input().value, "改好的");
  assert.ok(toasts().some((text) => text.includes("磁盘满了")), toasts().join());
  fail = false;
  assert.deepEqual(await sentAfter(() => click(fine())), [{ value: "改好的" }], "再点一次存的还是打的字");

  // 连点：存字还没回来时、存完列表还没刷新时、双击的第二下落在下一条上，都不能记「没问题」。
  await open();
  type("改好的");
  hold = true;
  const button = fine();
  assert.deepEqual(await sentAfter(() => { click(button); click(button, 2); }), [{ value: "改好的" }]);
  assert.deepEqual(await sentAfter(() => click(button)), [], "列表还没刷新");
  hold = false;
  release();
  await sleep(10);
  assert.deepEqual(await sentAfter(() => click(fine(), 2)), [], "双击的第二下");
  assert.deepEqual(await sentAfter(() => click(fine())), [{ confirm: true }], "再单击一下照常");

  // 存字途中点「确定」（快捷键同一个函数）、点别的条目：不能换条，存失败后字还在原行。
  await open();
  type("改好的");
  fail = true;
  holdSave = true;
  const byText = (text) => buttonsIn(documentStub.body).find((node) => textOf(node).includes(text));
  const other = byText("原文2");
  await sentAfter(() => click(fine()));
  assert.deepEqual(await sentAfter(() => { click(byText("确定，下一条")); click(other); }), []);
  holdSave = false;
  release();
  await sleep(10);
  assert.match(source(), /原文1/);
  assert.equal(input().value, "改好的");
  fail = false;
  assert.deepEqual(await sentAfter(() => click(fine())), [{ value: "改好的" }]);

  // 「确定」存失败后字也还算没存：接着点「没问题」不能把它记成没问题。
  await open();
  type("改好的");
  fail = true;
  const confirmButton = () => buttonsIn(documentStub.body).find((node) => textOf(node).includes("确定，下一条"));
  await sentAfter(() => click(confirmButton()));
  fail = false;
  assert.deepEqual(await sentAfter(() => click(fine())), [{ value: "改好的" }]);
}

// 「复核译文」：打了还没存上的字，切筛选、重画、没存上、关掉软件再开，都还在。
async function review_typed_text_is_never_dropped() {
  const store = new Map();
  // 键要能用 Object.keys 列出来（清空数据时按前缀删）。
  const storage = new Proxy({}, {
    get: (_, name) => ({
      getItem: (key) => store.get(key) ?? null,
      setItem: (key, value) => void store.set(key, value),
      removeItem: (key) => void store.delete(key),
    })[name],
    ownKeys: () => [...store.keys()],
    getOwnPropertyDescriptor: () => ({ enumerable: true, configurable: true }),
  });
  globalThis.localStorage = storage;
  Object.assign(globalThis, { requestAnimationFrame: noop, ResizeObserver: undefined });
  const keyHandlers = [];
  documentStub.addEventListener = (name, handler) => void (name === "keydown" && keyHandlers.push(handler));

  let sent = [];
  let fail = false;
  let release = null;
  let pending = 0;
  let hold = false;
  let holdList = false; // 存上了，列表还没刷新完
  let releaseList = null;
  let saveBeforeAnswer = false; // 引擎已经存上，回音还没到
  let failList = false; // 存上了，列表没刷新成
  const rows = ["1", "2", "3"].map((key) => ({
    key, source: `原文${key}`, model: `译${key}`, current: `译${key}`, kept: false, pending: false, applied: false,
    review: true, flagged: true, confirmed: false, reason: "", count: 1, issue: null, location: "", page: null,
    writable: true, before: [], after: [], order: 0, ask: null,
  }));
  globalThis.fetch = async (url, init) => {
    const path = new URL(url).pathname;
    if (init?.method) {
      const body = JSON.parse(init.body ?? "{}");
      sent.push(path.endsWith("/edits") ? body.undo ? "撤销" : body.value : path);
      const store = () => {
        const row = rows.find((entry) => entry.key === body.key);
        Object.assign(row, { current: body.undo ? row.written ?? row.model : body.value, pending: true });
      };
      if (saveBeforeAnswer) store();
      if (hold) await new Promise((resolve) => (release = resolve));
      if (fail) return failedResponse(500, "磁盘满了");
      if (init.method === "DELETE") return okResponse({ pending: 0 });
      if (path.endsWith("/edits")) store();
      if (path.endsWith("/settle")) return okResponse({ saved: { memory: 0, rules: 0 } });
      return okResponse({ pending: 1, current: rows.find((row) => row.key === body.key)?.current, kept: false });
    }
    if (failList && path.endsWith("/review-edit")) return failedResponse(500, "读不到");
    if (holdList && path.endsWith("/review-edit")) await new Promise((resolve) => (releaseList = resolve));
    return okResponse({
      available: true, kind: "word", rewritable: true, reason: "", max_len: 25, target_lang: "",
      totals: { rows: 3, review: 3, pending, applied: 0 }, rewrite: { active: false },
      files: [{ key: "a", name: "a.docx", output_name: "a.docx", rows: structuredClone(rows) }],
    });
  };
  const { openReviewEditor } = await loadUi("views/tasks-review-edit.ts");
  const { forgetReviewDrafts } = await loadUi("review-edit/drafts.ts");
  const { ApiClient } = await loadUi("api-client.ts");
  const client = new ApiClient();
  await client.connect();
  const open = async (target = null) => {
    documentStub.body.children = [];
    keyHandlers.length = 0;
    const handle = openReviewEditor({ client: async () => client, taskId: "t", title: "t", target, describe: () => null, onChange: noop, onClose: noop });
    await sleep(10);
    return handle;
  };
  // 直接关软件：旧窗口什么都没存成（打开新窗口时会顺手关掉旧的，让它这一下存不上）。
  const quitAndReopen = async (target) => {
    fail = true;
    await open(target);
    fail = false;
    sent = [];
  };
  const find = (predicate) => findAll(documentStub.body, predicate)[0];
  const input = () => find((node) => node.tagName === "TEXTAREA" && String(node.className).startsWith("rve-input"));
  const source = () => textOf(find((node) => String(node.className).startsWith("rve-source")));
  // 和真浏览器一样：锁着的框打不进字。
  const type = (value) => {
    if (input().readOnly || input().disabled) return;
    input().value = value;
    for (const handler of input()._handlers.input) handler();
  };
  const click = async (text) => {
    const button = buttonsIn(documentStub.body).find((node) => textOf(node).includes(text));
    for (const handler of button._handlers.click) handler({ detail: 1, preventDefault: noop, stopPropagation: noop });
    await sleep(10);
  };
  const press = async (event) => {
    for (const handler of keyHandlers) handler({ ctrlKey: false, metaKey: false, preventDefault: noop, stopPropagation: noop, ...event });
    await sleep(10);
  };
  const stays = (value, why) => {
    assert.match(source(), /原文1/, why);
    assert.equal(input().value, value, why);
  };

  await open();
  type("打到一半");
  await click("已处理");
  stays("打到一半", "切到「已处理」");
  await click("待复核");
  stays("打到一半", "切回「待复核」");
  assert.deepEqual(sent, [], "切筛选不用存");

  fail = true;
  await click("原文2");
  stays("打到一半", "没存上就不切走");
  await click("导出 Excel");
  await click("按修改更新译文");
  assert.deepEqual(sent, ["打到一半", "打到一半", "打到一半"], "没存上就不更新译文");
  stays("打到一半", "没存上");

  // 输入法还在组字：Enter 和 Esc 都是给输入法的。
  sent = [];
  await press({ key: "Enter", ctrlKey: true, isComposing: true });
  await press({ key: "Enter", ctrlKey: true, keyCode: 229 });
  await press({ key: "Escape", isComposing: true });
  assert.deepEqual(sent, []);
  stays("打到一半", "组字");

  // 重开后停在那条，字还在；译文变过的旧草稿不放回。
  await quitAndReopen();
  stays("打到一半", "重开软件");
  rows[0].current = "别处改过";
  await quitAndReopen();
  assert.equal(input().value, "别处改过");
  assert.equal(store.size, 0);

  // 没存上：马上放开，还是原来那个框（光标不动），字还在，接着能打。
  hold = fail = true;
  type("先打的");
  const box = input();
  await click("确定，下一条");
  assert.equal(box.readOnly, true, "存的途中锁住");
  release();
  await sleep(10);
  assert.equal(input(), box);
  assert.equal(box.readOnly, false, "没存上就放开");
  stays("先打的", "没存上");
  hold = fail = false;

  // 从开始存到列表刷新完都锁着：没有新字，点导出也不会写到下一条。
  hold = holdList = true;
  sent = [];
  await click("确定，下一条");
  type("先打的，又接着打");
  release();
  await sleep(10);
  type("先打的，又接着打");
  await click("导出 Excel");
  assert.equal(input().value, "先打的");
  assert.deepEqual(sent, ["先打的"]);
  hold = holdList = false;
  releaseList();
  await sleep(10);
  assert.deepEqual(sent, ["先打的"], "只存了这一条");
  assert.match(source(), /原文2/, "刷新完换到下一条");
  assert.equal(input().readOnly, false, "刷新完放开");
  assert.deepEqual(rows.map((row) => row.current), ["先打的", "译2", "译3"]);
  assert.equal(store.size, 0, "存上以后不留草稿");

  // 重译结果待确定时点「确定」，同样锁到刷新完。
  rows[1].ask = { state: "ready", request: "短一点", translation: "重译的", note: "", saved: null };
  await quitAndReopen();
  await click("原文2");
  holdList = true;
  await click("确定，下一条");
  type("又打的");
  await click("导出 Excel");
  rows[1].ask = null;
  holdList = false;
  releaseList();
  await sleep(10);
  assert.deepEqual(rows.map((row) => row.current), ["先打的", "重译的", "译3"]);
  assert.match(source(), /原文3/);
  assert.equal(input().readOnly, false);

  // 发出去还没等到回音就退出：没存上的放回来，其实已经存上的不留草稿。
  hold = true;
  type("甲");
  await click("确定，下一条");
  await quitAndReopen();
  assert.match(source(), /原文3/);
  assert.equal(input().value, "甲");
  saveBeforeAnswer = true;
  await click("确定，下一条");
  await quitAndReopen();
  hold = saveBeforeAnswer = false;
  assert.equal(rows[2].current, "甲");
  assert.equal(store.size, 0);
  await click("原文2");

  // 没停在这条上时译文在别处改了：旧草稿不放回，不盖掉新译文。
  await quitAndReopen({ file: "", location: "", copyText: "原文3", excerpt: "" });
  assert.match(source(), /原文3/);
  rows[1].current = "导入表格改的";
  await click("撤销这条"); // 借它刷新一遍列表
  type("碰一下");
  await click("已处理");
  await click("原文2");
  assert.equal(input().value, "导入表格改的");
  assert.equal(rows[1].current, "导入表格改的");

  // 重译结果还没确定：手改的存上再切走，回来还是手改的，「确定」存的也是它。
  rows[1].ask = { state: "ready", request: "短一点", translation: "重译的", note: "", saved: null };
  await quitAndReopen({ file: "", location: "", copyText: "原文2", excerpt: "" });
  assert.equal(input().value, "重译的");
  type("在重译上手改");
  await click("原文3");
  assert.match(source(), /原文3/);
  assert.deepEqual(sent, ["在重译上手改"]);
  let picker = null;
  documentStub.createElement = (tag) => {
    const node = new FakeNode(tag);
    if (tag === "input") Object.assign(node, { files: [{}], click: () => (picker = node) });
    return node;
  };
  // 切走以后译文在别处改了，再重开：存过的旧字不再盖回去。
  rows[1].current = "又导入一次";
  await quitAndReopen({ file: "", location: "", copyText: "原文2", excerpt: "" });
  await click("原文3");
  assert.deepEqual(sent, []);
  assert.equal(rows[1].current, "又导入一次");
  // 手改或清空 ×（存完刷新成、没刷新成）× 从导入那一步或切走那一步存上：存过的都不再存第二次，不撤掉导入的译文。
  const importing = async (text) => {
    await click("导入 Excel");
    const change = picker.onchange;
    failList = false;
    globalThis.FileReader = class {
      readAsDataURL() {
        rows[1].current = text; // 前面该存的已经存完，这时才读表格
        type("导入途中打的"); // 锁着，打不进
        this.result = "";
        this.onload();
      }
    };
    change();
    await sleep(10);
    assert.equal(input().readOnly, false, "导入完放开");
  };
  for (const [value, saves] of [["", "撤销"], ["再改一次", "再改一次"]]) {
    for (const lost of [false, true]) {
      for (const leaveFirst of [false, true]) {
        const why = JSON.stringify({ value, lost, leaveFirst });
        Object.assign(rows[1], { current: "上次改的", pending: true, written: "上次写回的" }); // 撤销回到写回的，不是模型译文
        await quitAndReopen({ file: "", location: "", copyText: "原文2", excerpt: "" });
        assert.equal(input().value, "重译的", why);
        type(value);
        failList = lost;
        await click(leaveFirst ? "原文3" : "导出 Excel");
        assert.deepEqual(sent.filter((entry) => !String(entry).startsWith("/")), [saves], why);
        if (leaveFirst) {
          failList = false;
          if (lost) await click("撤销这条"); // 借它刷新一遍列表
          await click("原文2");
          assert.equal(input().value, value, `${why} 切回来还是自己改的`);
        }
        sent = [];
        await importing("表格里的");
        assert.equal(input().value, "重译的", `${why} 导入后旧字不算数`);
        await click("原文3");
        assert.deepEqual(sent.filter((entry) => !String(entry).startsWith("/")), [], `${why} 不再存第二次`);
        assert.equal(rows[1].current, "表格里的", why);
      }
    }
  }
  // 导入没改到这一条：清空的还是清空，切走也不再撤销一次。
  await click("原文2");
  type("");
  await importing("上次写回的");
  assert.equal(input().value, "");
  sent = [];
  await click("原文3");
  assert.deepEqual(sent, []);
  // 「撤销全部」撤成了、列表没刷新成：框里没存的字不再存回去。
  pending = 1;
  await click("撤销这条");
  type("不要了的");
  await click("撤销全部");
  failList = true;
  const confirms = buttonsIn(documentStub.body).filter((node) => textOf(node).includes("撤销全部"));
  for (const handler of confirms.at(-1)._handlers.click) handler({ preventDefault: noop, stopPropagation: noop });
  await sleep(10);
  failList = false;
  sent = [];
  await click("原文3");
  assert.deepEqual(sent, []);
  pending = 0;
  // 存过以后又打字：是新的没存的字，照样存。
  await click("原文2");
  type("清空后又写");
  await click("原文3");
  assert.deepEqual(sent, ["清空后又写"]);

  await click("原文2");
  assert.equal(input().value, "清空后又写");
  sent = [];
  rows[1].ask = null;
  await click("确定，下一条");
  assert.equal(sent[0], "清空后又写");

  // 「放弃未写回改动」没撤成：窗口还开着，打的字不能先丢。
  pending = 1;
  await quitAndReopen();
  type("还没存的");
  fail = true;
  await press({ key: "Escape" });
  await click("放弃未写回改动");
  await click("原文1");
  fail = false;
  assert.equal(input().value, "还没存的");
  assert.ok(store.size > 0);

  type("要清掉的");
  store.set("theme", "dark");
  forgetReviewDrafts();
  assert.deepEqual([...store.keys()], ["theme"], "清空数据只删草稿");
}

// ---------------------------------------------------------------------------
// 场景：PDF 任务进行中的页码格子——要处理的页排最前、所有页都在、自动换页只发生一次
// ---------------------------------------------------------------------------
async function pdf_page_grid_puts_problem_pages_first() {
  globalThis.fetch = async () => okResponse({});
  const { buildPdfRunPanel } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-grid.ts")).href);
  const page = (number, extra = {}) => ({
    page_number: number, status: "success", review_status: "passed", attempts: 1, placeholder: false, error: "",
    review_summary: "", pending_action: "", user_skipped: false, skipped_oversize: false, quality_flagged: false, ...extra,
  });
  const pages = [1, 2, 3, 4, 5, 6].map((number) => page(number));
  const local = {
    task: { task_id: "grid-1", surface: "pdf", state: "running", terminal: false },
    pdfPagesSnapshot: {
      task_id: "grid-1", state: "running", terminal: false, actionable: true, review_enabled: true, rerun_actionable: false,
      rerun: { active: false, relative_path: "", page_number: 0, error: "" },
      files: [{ relative_path: "a.pdf", name: "a.pdf", page_count: 6, status: "running", error: "", pages }],
    },
  };
  let card;
  const draw = () => (card = buildPdfRunPanel("pdf", local, () => new FakeNode("div")));
  const cells = () => buttonsIn(card).filter((node) => node.className.startsWith("pdf-cell"));
  const order = () => cells().map((node) => Number(textOf(node)));
  const selected = () => cells().filter((node) => node.getAttribute("aria-pressed") === "true").map((node) => Number(textOf(node)));
  const kind = (number) => cells().find((node) => Number(textOf(node)) === number).className.split(" ")[1];
  const press = (label) => {
    buttonsIn(card).find((node) => textOf(node) === label).click();
    draw();
  };

  const files = local.pdfPagesSnapshot.files;
  local.pdfPagesSnapshot.files = [];
  assert.equal(draw(), null, "一页都没有时不画面板");
  local.pdfPagesSnapshot.files = files;

  draw();
  assert.deepEqual([order(), selected()], [[1, 2, 3, 4, 5, 6], [1]]);
  pages[2] = page(3, { status: "failed" });
  pages[4] = page(5, { status: "failed" });
  draw();
  assert.deepEqual([order(), selected()], [[3, 5, 1, 2, 4, 6], [3]], "第一处问题一出现就先显示它，其余页都还在");

  // 第 3 页排上重试：还停在这一页，「下一页」去下一处问题。
  pages[2] = page(3, { status: "failed", pending_action: "regenerate" });
  draw();
  assert.deepEqual([order(), selected(), kind(3)], [[5, 3, 1, 2, 4, 6], [3], "queued"]);
  press("下一页");
  assert.deepEqual(selected(), [5]);

  // 正在重试时后端的 status 可能是 pending，也可能还是 failed：都不算「要处理」。
  for (const status of ["pending", "rendered", "failed"]) {
    pages[2] = page(3, { status, retry_active: true });
    draw();
    assert.deepEqual([order()[0], order()[1], kind(3)], [5, 3, "run"]);
  }

  // 记下的那一处先自己好了，就去再后面一处，不跳过。
  pages[2] = page(3, { status: "failed" });
  pages[5] = page(6, { status: "failed" });
  cells().find((node) => textOf(node) === "3").click();
  draw();
  pages[2] = page(3, { status: "failed", pending_action: "regenerate" });
  pages[4] = page(5);
  draw();
  press("下一页");
  assert.deepEqual(selected(), [6]);

  // 走进其余的页以后按顺序往下翻，不再跳回问题页。
  pages[2] = page(3);
  draw();
  for (const number of [1, 2, 3, 4, 5]) {
    press("下一页");
    assert.deepEqual(selected(), [number]);
  }
  pages[2] = page(3, { retry_active: true });
  pages[4] = page(5, { status: "failed" });
  pages[5] = page(6);
  draw();

  // 用户自己点过的页，后来再出问题也不跳走；换任务从头来。
  cells().find((node) => textOf(node) === "6").click();
  pages[0] = page(1, { status: "failed" });
  draw();
  assert.deepEqual([order(), selected()], [[1, 5, 3, 2, 4, 6], [6]]);
  local.task.task_id = "grid-2";
  draw();
  assert.deepEqual(selected(), [1]);
}

// ---------------------------------------------------------------------------
// 场景：PDF 翻译完在页面里复核——要处理的页排最前，点「没问题」带上看到的版本再去下一页，离开时通知外面
// ---------------------------------------------------------------------------
/** 把复核的左右两块放到页面上，像任务记录里那样。 */
async function pdfReviewOnPage() {
  const { createPdfReview, hasPageRecords } = await import(pathToFileURL(resolvePath(UI, "views/pdf-review.ts")).href);
  const openReview = (options, shot) => {
    const review = createPdfReview({ finish: { label: "返回任务", run: noop }, ...options }, shot);
    const root = documentStub.createElement("div");
    root.append(review.main, review.side);
    documentStub.body.append(root);
    return { ...review, root };
  };
  return { openReview, hasPageRecords };
}

async function pdf_review_marks_pages_and_moves_on() {
  const { openReview, hasPageRecords } = await pdfReviewOnPage();
  const { onReviewRewriteComplete } = await import(pathToFileURL(resolvePath(UI, "review-edit/pdf-helpers.ts")).href);
  const page = (number, extra = {}) => ({
    page_number: number, status: "success", review_status: "passed", attempts: 1, placeholder: false, error: "", review_summary: "",
    pending_action: "", user_skipped: false, skipped_oversize: false, quality_flagged: false, has_source_image: false,
    has_translated_image: false, checked: false, can_check: true, version: `v${number}`, doubts: [], ...extra,
  });
  const wrong = { id: 1, severity: "error", kind: "number", source: "20", printed: "（缺失）", note: "", source_box: null, box: null };
  const look = { ...wrong, severity: "check" };
  const pages = [page(1), page(2, { doubts: [wrong] }), page(3, { doubts: [look] }), page(4, { quality_flagged: true }), page(5, { status: "failed", can_check: false })];
  const shot = {
    task_id: "w", state: "done", terminal: true, actionable: false, check_actionable: true, review_enabled: true, rerun_actionable: true,
    rerun: { active: false, relative_path: "", page_number: 0, error: "" },
    files: [{ relative_path: "a.pdf", name: "a.pdf", page_count: 5, status: "needs_review", error: "", pages }],
  };
  assert.equal(hasPageRecords(shot), true);
  assert.equal(hasPageRecords({ ...shot, files: [{ ...shot.files[0], pages: pages.map((item) => ({ ...item, version: undefined })) }] }), false, "以前的任务照旧去任务详情");

  const posts = [];
  let refuse = false;
  let offline = false;
  const client = {
    getPdfPages: async () => {
      if (offline) throw new Error("offline");
      return structuredClone(shot);
    },
    getReviewEditSummary: async () => ({ available: false }),
    checkPdfPage: async (_task, _file, number, checked, version) => {
      if (refuse) throw new Error("这一页刚刚变过，请看过新的一版再标记。");
      posts.push([number, checked, version]);
      pages[number - 1].checked = checked;
      shot.files[0].review_pages_out_of_step = true;
    },
    syncPdfReviewPages: async (_task, file) => {
      if (offline) throw new Error("offline");
      synced.push(file);
      shot.files[0].review_pages_out_of_step = false;
      return { changed: true };
    },
    rerunPdfPage: async (_task, _file, number) => {
      posts.push(["rerun", number]);
      shot.rerun = { active: true, relative_path: "a.pdf", page_number: number, error: "" };
    },
  };
  const synced = [];
  const notified = [];
  const stop = onReviewRewriteComplete((id) => notified.push(id));
  const counts = [];
  const handle = openReview({ onChange: (...count) => counts.push(count), client, taskId: "w", title: "a.pdf", editText: noop }, structuredClone(shot));
  const root = documentStub.body.children.at(-1);
  const cells = () => buttonsIn(root).filter((node) => node.className.startsWith("pdf-cell"));
  const order = () => cells().map((node) => Number(textOf(node)));
  const selected = () => Number(textOf(cells().find((node) => node.getAttribute("aria-pressed") === "true")));
  const button = (label) => buttonsIn(root).find((node) => textOf(node) === label);
  const settle = async () => { for (let i = 0; i < 5; i += 1) await sleep(0); };

  assert.deepEqual([order(), selected(), counts.at(-1)], [[5, 2, 4, 1, 3], 5, [3, 5]], "没有译文的最前，只是「请看一眼」的不算要处理");
  assert.equal(button("没问题，看下一页"), undefined, "没有译文的页不能标没问题");
  // 没有译文：主按钮是「重新生成」，确认后才发；跑着时锁住，跑完自己变。
  button("重新生成这一页").click();
  assert.deepEqual(posts, [], "先问一次，不直接花钱");
  const confirm = buttonsIn(documentStub.body.children.at(-1)).filter((node) => textOf(node) === "重新生成").at(-1);
  timers.length = 0;
  offline = true;
  confirm.click();
  await settle();
  assert.deepEqual([posts.pop(), button("重新生成这一页").disabled], [["rerun", 5], true]);
  assert.ok(textOf(root).includes("重新生成中") && timers.length > 0, "已经发出去了：刷新取不到也显示正在重画，并接着问");
  offline = false;
  shot.rerun = { active: true, relative_path: "", page_number: 0, error: "没有返回页图" };
  await runTimer();
  await settle();
  shot.rerun = { ...shot.rerun, active: false };
  while (await runTimer()) await settle();
  assert.equal(button("重新生成这一页").disabled, false);
  assert.ok(textOf(root).includes("没有返回页图"), "没重画成要说出来");
  button("先看下一页").click();
  assert.equal(selected(), 2);
  assert.ok(!textOf(root).includes("没有返回页图"), "只写在那一页");
  assert.ok(!textOf(root).includes("（缺失）"), "占位字不当成译文显示");
  pages[1].doubts = [{ ...wrong, kind: "untranslated", source: "（见附表）", printed: "" }];

  refuse = true;
  button("没问题，看下一页").click();
  await settle();
  assert.deepEqual([selected(), order()[1]], [2, 2], "没标成就留在这一页");
  assert.ok(textOf(root).includes("（见附表）"), "文件里本来就在括号里的原文照样显示");
  pages[1].doubts = [{ ...wrong, kind: "residual_source_text", source: "残留原文未翻译", printed: "（以下内容为空白）" }];
  button("没问题，看下一页").click();
  await settle();
  assert.ok(textOf(root).includes("（以下内容为空白）") && !textOf(root).includes("残留原文未翻译"), "漏在译图里的原文整句带括号，也要显示");
  refuse = false;
  button("没问题，看下一页").click();
  await settle();
  assert.deepEqual([posts, order(), selected()], [[[2, true, "v2"]], [5, 4, 1, 2, 3], 4]);

  cells().find((node) => textOf(node) === "2").click();
  button("撤回「没问题」").click();
  await settle();
  assert.deepEqual([posts.at(-1), order()], [[2, false, "v2"], [5, 2, 4, 1, 3]]);

  offline = true;
  button("没问题，看下一页").click();
  await settle();
  assert.deepEqual([order(), selected()], [[5, 4, 1, 2, 3], 4], "标好了但刷新取不到：照样换到下一页");
  offline = false;
  cells().find((node) => textOf(node) === "2").click();
  button("撤回「没问题」").click();
  await settle();
  button("没问题，看下一页").click();
  handle.close();
  assert.deepEqual(notified, ["w"], "离开后外面的计数和报告跟着刷新");
  await settle();
  await settle();
  assert.deepEqual([posts.at(-1), notified, synced], [[2, true, "v2"], ["w", "w", "w"], ["a.pdf"]], "关窗时还没标完：标好以后再更新输出文件，再刷新");
  openReview({ client, taskId: "w", title: "a.pdf", editText: noop }, structuredClone(shot)).close();
  await settle();
  assert.equal(synced.length, 1, "没有要更新的，关窗不动输出文件");
  shot.files[0].review_pages_out_of_step = true;
  openReview({ client, taskId: "w", title: "a.pdf", editText: noop }, structuredClone(shot)).close();
  await settle();
  assert.equal(synced.length, 2, "上次没更新成的，下次关窗再试");
  // 关窗时另一份文件在重画，或文字正在写回：等它结束再更新；又打开了窗口，就留给新窗口。
  const reopen = () => openReview({ client, taskId: "w", title: "a.pdf", editText: noop }, structuredClone(shot));
  shot.files[0].review_pages_out_of_step = true;
  shot.rerun = { ...shot.rerun, active: true, relative_path: "b.pdf" };
  timers.length = 0;
  reopen().close();
  await settle();
  assert.deepEqual([synced.length, timers.length], [2, 1], "还在跑：不更新，过一会儿再问");
  const again = reopen();
  timers.length = 1;
  await runTimer();
  await settle();
  assert.deepEqual([synced.length, timers.length], [2, 0], "窗口又开着，旧的不再等");
  again.close();
  await settle();
  shot.rerun = { ...shot.rerun, active: false };
  await runTimer();
  await settle();
  assert.equal(synced.length, 3, "结束后补上");
  // 两份文件，第一份更新不了：第二份照样更新，外面也刷新。最后一次标记没成，前面标好的照样收尾。
  const two = structuredClone(shot);
  two.files.push({ ...structuredClone(two.files[0]), relative_path: "b.pdf", name: "b.pdf" });
  const tried = [];
  const both = {
    ...client,
    getPdfPages: async () => structuredClone(two),
    checkPdfPage: async (_task, _file, number) => {
      if (tried.length) throw new Error("断线");
      tried.push(number);
      two.files.forEach((file) => { file.review_pages_out_of_step = true; });
    },
    syncPdfReviewPages: async (_task, file) => {
      tried.push(file);
      if (file === "a.pdf") throw new Error("a.pdf 在交付后改动过。");
      return { changed: true };
    },
  };
  const before = notified.length;
  const last = openReview({ client: both, taskId: "w", title: "两份", editText: noop }, structuredClone(two));
  const window2 = last.root;
  const good = () => buttonsIn(window2).find((node) => textOf(node) === "没问题，看下一页");
  buttonsIn(window2).filter((node) => node.className.startsWith("pdf-cell")).find((node) => textOf(node) === "4").click();
  good().click();
  await settle();
  buttonsIn(window2).filter((node) => node.className.startsWith("pdf-cell")).find((node) => textOf(node) === "4").click();
  good().click();
  last.close();
  await settle();
  await settle();
  assert.deepEqual([tried, notified.length - before], [[4, "a.pdf", "b.pdf"], 3]);
  openReview({ client, taskId: "w", title: "a.pdf", editText: noop }, structuredClone(shot)).close();
  assert.ok(textOf(documentStub.body.children.at(-1)).includes("没有返回页图"), "关窗期间没重画成的，再打开也看得到原因");
  stop();
}

/** 只勾几个文件重翻：重新读取时新出现的文件不勾；读取被后来的一次取代时说一声「没用上」。 */
async function rescan_keeps_only_the_ticked_files() {
  const { runScan, stateOf } = await loadUi("views/workspace.ts");
  const file = (name) => ({ path: `/in/${name}`, file_id: name, name, relative_path: name, format: "pdf", source_type: "pdf", size_kb: 1, page_count: 1 });
  globalThis.fetch = async (url) => okResponse(new URL(url).pathname.endsWith("/sources/scan")
    ? { result: { items: ["a.pdf", "b.pdf", "new.pdf"].map(file), skipped: [], summary: {} } } : {});
  const st = stateOf("pdf");
  st.sourcePath = "/in";
  assert.equal(await runScan("pdf", undefined, false, undefined, new Set(["/in/b.pdf"])), true);
  assert.deepEqual([[...st.selected], st.files.length], [["/in/b.pdf"], 3]);
  const [first, second] = await Promise.all([runScan("pdf", undefined, false, undefined, new Set(["/in/b.pdf"])), runScan("pdf")]);
  assert.deepEqual([first, second], [false, true]);
}

/** 完成页里直接复核：外面重画时复核不重来；计数跟着标记走；批量重新生成时锁上；收起后不再留着。 */
async function pdf_done_page_reviews_in_place() {
  const { buildDoneMain, buildDoneSide, canReviewHere, closeDoneReview, mountDoneReview, pickingFiles } = await loadUi("views/workspace-pdf-review.ts");
  const { pdfBatchRerunState } = await loadUi("views/workspace-pdf-pages.ts");
  Object.assign(globalThis, { ResizeObserver: undefined });
  Object.assign(window, { cancelAnimationFrame: noop, requestAnimationFrame: noop });
  const doubt = { id: 1, severity: "error", kind: "number", source: "20", printed: "2", note: "", source_box: null, box: null };
  const page = (number, extra = {}) => ({
    page_number: number, status: "success", review_status: "passed", attempts: 1, placeholder: false, error: "", review_summary: "",
    pending_action: "", skipped_oversize: false, has_source_image: false, has_translated_image: false, checked: false, can_check: true,
    version: `v${number}`, doubts: [], ...extra,
  });
  const pages = [page(1), page(2, { doubts: [doubt] }), page(3, { status: "failed", can_check: false }), page(4, { status: "failed", can_check: false })];
  const shot = {
    task_id: "done", state: "done", terminal: true, actionable: false, check_actionable: true, review_enabled: true, rerun_actionable: true,
    rerun: { active: false, relative_path: "", page_number: 0, error: "" },
    files: [{ relative_path: "a.pdf", name: "a.pdf", page_count: 4, status: "needs_review", error: "", pages }],
  };
  const synced = [];
  globalThis.fetch = async (url, init) => {
    const path = new URL(url).pathname;
    if (path.endsWith("/check")) {
      pages[1].checked = JSON.parse(init.body).checked;
      shot.files[0].review_pages_out_of_step = true;
    }
    if (path.endsWith("/review-pages")) synced.push(path);
    return okResponse(path.endsWith("/pdf-pages") ? structuredClone(shot) : { available: false, changed: true });
  };
  const local = { task: { task_id: "done", state: "completed", terminal: true }, pdfPagesSnapshot: structuredClone(shot) };
  assert.equal(canReviewHere(local), true);
  assert.equal(canReviewHere({ ...local, pdfPagesUnavailable: true }), false, "记录清理了：照旧用旧面板");
  assert.equal(canReviewHere({ ...local, task: { ...local.task, terminal: false } }), false);

  let opened = 0;
  const bar = { openOutput: () => { opened += 1; }, another: noop, menu: [] };
  const files = documentStub.createElement("div");
  const draw = () => {
    const main = documentStub.createElement("div");
    main.append(...buildDoneMain(local, bar, files));
    const { tabs, issues } = buildDoneSide(local);
    const side = documentStub.createElement("div");
    side.append(...[tabs, issues].filter(Boolean));
    const root = documentStub.createElement("div");
    root.append(main, side);
    root.querySelector = (query) => findAll(root, (node) => `[data-key="${node.dataset?.key}"]` === query)[0] ?? null;
    mountDoneReview(root, local, true, bar.openOutput);
    return root;
  };
  const settle = async () => { for (let i = 0; i < 8; i += 1) await sleep(1); };
  draw();
  await settle();
  let root = draw();
  const button = (label) => buttonsIn(root).find((node) => textOf(node) === label);
  const cells = () => buttonsIn(root).filter((node) => node.className.startsWith("pdf-cell"));
  assert.ok(textOf(root).includes("完成，3 页要看"));
  cells().find((node) => textOf(node) === "2").click();
  const kept = findAll(root, (node) => node.className === "rvw-main")[0];
  root = draw();
  assert.ok(findAll(root, (node) => node.className === "rvw-main")[0] === kept, "外面重画：还是同一份复核");
  assert.equal(textOf(cells().find((node) => node.getAttribute("aria-pressed") === "true")), "2");

  pdfBatchRerunState.pdf = { taskId: "done", total: 2, done: 0, stopped: false };
  root = draw();
  await settle();
  assert.equal(button("没问题，看下一页").disabled, true, "批量重新生成时不能标");
  assert.equal(button("翻译别的文件").disabled, true, "换掉文件会让后面的页不再重画");
  pdfBatchRerunState.pdf = undefined;
  root = draw();
  await settle();
  assert.equal(button("没问题，看下一页").disabled, false);

  assert.equal(button("翻译别的文件").disabled, false);

  // 刚点完就开文件夹：等这一次存好、附的复核页更新好再开。
  button("没问题，看下一页").click();
  button("打开输出文件夹").click();
  await settle();
  root = draw();
  assert.ok(textOf(root).includes("完成，2 页要看"));
  assert.deepEqual([synced.length, opened], [1, 1], "先更新附的复核页，再打开文件夹");

  assert.equal(pickingFiles(), false);
  button("⋯").click();
  const menu = buttonsIn(documentStub.body);
  assert.ok(menu.some((node) => textOf(node).includes("仅重新生成这 2 页")));
  menu.find((node) => textOf(node) === "文件清单").click();
  root = draw();
  assert.equal(pickingFiles(), true, "挑文件时按勾选开始，不整批重翻");
  assert.ok(findAll(root, (node) => node === files).length);

  mountDoneReview(root, null, false, noop);
  root = draw();
  await settle();
  root = draw();
  assert.ok(findAll(root, (node) => node.className === "rvw-main")[0] !== kept, "收起过的不再用");
  closeDoneReview();
}

/** 任务记录里复核时点「改文字」，再去别的页面：编辑框不留在上面。 */
async function pdf_review_text_editor_closes_on_navigation() {
  const { openPdfTaskReview } = await loadUi("views/workspace-pdf-pages.ts");
  const { mountRouter, navigate, registerView } = await loadUi("router.ts");
  Object.assign(globalThis, { requestAnimationFrame: noop, ResizeObserver: undefined });
  const page = {
    page_number: 1, status: "skipped_oversize", review_status: "", attempts: 0, placeholder: false, error: "", review_summary: "",
    pending_action: "", skipped_oversize: true, inplace_status: "done", inplace_overflow: 1, has_source_image: false,
    has_translated_image: false, checked: false, can_check: true, version: "v1", doubts: [],
  };
  const files = [{ relative_path: "a.pdf", name: "a.pdf", page_count: 1, status: "needs_review", error: "", pages: [page] }];
  globalThis.fetch = async (url) => okResponse(new URL(url).pathname.endsWith("/pdf-pages") ? {
    task_id: "nav", state: "done", terminal: true, actionable: false, check_actionable: true, review_enabled: true, rerun_actionable: true,
    rerun: { active: false, relative_path: "", page_number: 0, error: "" }, files,
  } : {
    available: true, kind: "pdf", rewritable: true, reason: "", editable_pages: 1, max_len: 25, target_lang: "",
    totals: { rows: 0, review: 0, pending: 0, applied: 0 }, rewrite: { active: false }, files: [],
  });
  documentStub.body.children = [];
  registerView("tasks", { mount: noop });
  mountRouter(documentStub.createElement("div"));
  const host = documentStub.createElement("div");
  const opened = await openPdfTaskReview(host, { taskId: "nav", title: "a.pdf", actions: [], onClose: noop }, () => true);
  assert.equal(opened.result, "opened");
  await sleep(10);
  buttonsIn(host).find((node) => textOf(node) === "改文字").click();
  await sleep(10);
  const layers = [...documentStub.body.children];
  assert.equal(layers.length, 1, "编辑框开在页面上面");
  // 退场动画在这里跑不了：只看有没有去撤这一层（撤之前先问还在不在页面上）。
  let closing = 0;
  Object.defineProperty(layers[0], "isConnected", { get: () => { closing += 1; return false; } });
  navigate("tasks");
  assert.ok(closing > 0);
  opened.close();
}

/** 改正：写好几处只发一次，带着看的那一版；没重画成时写的还在，换了一版就不算；离开再回来还在。 */
async function pdf_review_redraws_with_corrections() {
  const { openReview } = await pdfReviewOnPage();
  const { notifyReviewRewriteComplete } = await import(pathToFileURL(resolvePath(UI, "review-edit/pdf-helpers.ts")).href);
  const doubt = { id: 1, severity: "error", kind: "number", source: "20 cm", printed: "2 cm", note: "", source_box: null, box: null };
  const whole = { ...doubt, id: 2, kind: "page", source: "", printed: "" };
  const page = { page_number: 1, status: "success", review_status: "passed", attempts: 1, placeholder: false, error: "", review_summary: "",
    pending_action: "", skipped_oversize: false, quality_flagged: true, has_source_image: false, has_translated_image: false,
    checked: false, can_check: true, version: "v1", doubts: [doubt, whole] };
  const shot = {
    task_id: "w", state: "done", terminal: true, actionable: false, check_actionable: true, review_enabled: true, rerun_actionable: true,
    rerun: { active: false, relative_path: "", page_number: 0, error: "" },
    files: [{ relative_path: "a.pdf", name: "a.pdf", page_count: 1, status: "needs_review", error: "", translated_pdf_path: "a.pdf", pages: [page] }],
  };
  const sent = [];
  let refuse = true;
  const client = {
    getPdfPages: async () => structuredClone(shot),
    getReviewEditSummary: async () => ({ available: false }),
    rerunPdfPage: async (_task, _file, number, fix) => {
      if (refuse) throw new Error("有任务在进行");
      sent.push([number, fix]);
    },
  };
  const opened = openReview({ client, taskId: "w", title: "a.pdf", editText: noop }, structuredClone(shot));
  const root = documentStub.body.children.at(-1);
  const button = (label) => buttonsIn(root).find((node) => textOf(node) === label);
  const inputs = () => findAll(root, (node) => node.tagName === "INPUT");
  const type = (index, value) => { inputs()[index].value = value; for (const run of inputs()[index]._handlers.input) run({}); };
  const settle = async () => { for (let i = 0; i < 8; i += 1) await sleep(0); };

  // 假 DOM 不会查找和替换：右栏的三块照样能单独换。
  const side = findAll(root, (node) => (node.children ?? []).some((child) => child.className === "rvw-foot"))[0];
  side.querySelector = (name) => {
    const node = side.children.find((child) => `.${child.className}` === name);
    if (node) node.replaceWith = (next) => side.children.splice(side.children.indexOf(node), 1, next);
    return node ?? null;
  };
  assert.equal(buttonsIn(root).filter((node) => textOf(node) === "改正").length, 1, "说整页的疑点没有字可改");
  button("改正").click();
  assert.equal(inputs()[0].value, "20 cm", "数字先填原文的");
  type(0, " ");
  assert.equal(button("写好改成什么，再重画这一页").disabled, true);
  type(0, "20 cm ");
  button("改别的地方").click();
  type(1, "干燥");
  assert.ok(button("按 1 处改正重画这一页"), "只写了一半的不算");
  type(2, "很干燥");
  button("按 2 处改正重画这一页").click();
  await settle();
  assert.deepEqual([sent.length, inputs().map((node) => node.value)], [0, ["20 cm ", "干燥", "很干燥"]], "没发成：写的还在");
  const typing = inputs()[0];
  notifyReviewRewriteComplete("w");
  await settle();
  assert.ok(inputs()[0] === typing, "刷新时不换掉正在写的那一格：换了会打断输入法");
  refuse = false;
  Object.assign(shot.rerun, { active: true, relative_path: "a.pdf", page_number: 1 });
  page.version = "half";
  button("按 2 处改正重画这一页").click();
  await settle();
  assert.equal(inputs().length, 0, "正在重画");
  Object.assign(shot.rerun, { active: false, relative_path: "", page_number: 0, error: "断网了" });
  page.version = "v1";
  notifyReviewRewriteComplete("w");
  await settle();
  assert.deepEqual(inputs().map((node) => node.value), ["20 cm ", "干燥", "很干燥"], "开始重画后又没成：写的还在");
  assert.deepEqual(sent, [[1, { corrections: [{ doubt: 1, value: "20 cm" }, { find: "干燥", value: "很干燥" }], version: "v1" }]]);
  page.version = "v2";
  button("取消改正").click();
  assert.equal(inputs().length, 0);
  button("改正").click();
  button("按 1 处改正重画这一页").click();
  await settle();
  assert.equal(inputs().length, 0, "换了一版：照旧版写的改正不算了");
  page.doubts = [
    { ...doubt, kind: "untranslated", source: "Couche de 20 cm", printed: "" },
    { ...doubt, id: 2, kind: "unit_mismatch", source: "20 在译图中同时出现吨与公斤/kg，单位不一致", printed: "20 kg" },
  ];
  page.version = "v3";
  notifyReviewRewriteComplete("w");
  await settle();
  button("改正").click();
  button("改正").click();
  assert.deepEqual(inputs().map((node) => node.value), ["", "20 kg"], "整句外文和软件写的说明都不能抄进译文");
  // 别的页没重画成：这一页显示的没变，正在写的那一格不换。
  Object.assign(shot.rerun, { active: true, relative_path: "b.pdf", page_number: 4, error: "" });
  notifyReviewRewriteComplete("w");
  await settle();
  const half = inputs()[0];
  Object.assign(shot.rerun, { active: false, relative_path: "", page_number: 0, error: "模型不可用" });
  notifyReviewRewriteComplete("w");
  await settle();
  assert.ok(inputs()[0] === half);
  type(0, "20 cm 厚的层");
  // 去了别的页面：写的留着，再打开还在。
  opened.close();
  openReview({ client, taskId: "w", title: "a.pdf", editText: noop }, structuredClone(shot)).close();
  assert.equal(findAll(documentStub.body.children.at(-1), (node) => node.tagName === "INPUT")[0].value, "20 cm 厚的层");
}

/** 页图：重画后要换成新的（次数、状态可能一模一样）；取图失败要说出来，过一会儿再取。 */
async function finished_pdf_panel_survives_a_missing_last_snapshot() {
  globalThis.fetch = async () => okResponse({});
  const { buildPdfDonePanel } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-done.ts")).href);
  const page = (number, extra = {}) => ({
    page_number: number, status: "success", review_status: "passed", attempts: 1, placeholder: false, error: "", review_summary: "",
    pending_action: "", has_source_image: true, has_translated_image: true, version: `v${number}`, ...extra,
  });
  const snapshot = {
    task_id: "end-1", state: "running", terminal: false, review_enabled: true, rerun_actionable: true,
    rerun: { active: false, relative_path: "", page_number: 0, error: "" },
    files: [{ relative_path: "a.pdf", name: "a.pdf", page_count: 2, status: "completed", error: "", pages: [page(1), page(2, { review_status: "failed" })] }],
  };
  const local = { task: { task_id: "end-1", surface: "pdf", state: "completed_with_issues", terminal: true }, pdfPagesSnapshot: snapshot };
  const asked = [];
  const draw = () => buildPdfDonePanel("pdf", local, 1, new FakeNode("div"), (file, one) => asked.push([file.relative_path, one.page_number]));
  const button = (card, label) => buttonsIn(card).find((node) => textOf(node) === label);
  const frames = (card) => buttonsIn(card).filter((node) => node.className === "pdf-thumb-frame").map((node) => Boolean(node.disabled));

  let card = draw();
  assert.ok(card, "最后一次逐页状态没取到时，逐页面板还在");
  assert.ok(card.className.includes("ended"));
  assert.equal(button(card, "重新生成").disabled, true, "取到以前只能看");
  assert.equal(button(card, "复核这一页"), undefined);

  snapshot.terminal = true;
  card = draw();
  assert.equal(Boolean(button(card, "重新生成").disabled), false);
  assert.deepEqual(frames(card), [false, false]);
  button(card, "复核这一页").click();
  assert.deepEqual(asked, [["a.pdf", 2]], "复核的是眼前这一页");
  buttonsIn(card).find((node) => node.className.startsWith("pdf-cell") && textOf(node) === "1").click();
  assert.equal(button(draw(), "复核这一页"), undefined, "没有问题的页不给");
  buttonsIn(card).find((node) => node.className.startsWith("pdf-cell") && textOf(node) === "2").click();

  snapshot.rerun = { active: true, relative_path: "a.pdf", page_number: 2, error: "" };
  card = draw();
  assert.deepEqual([button(card, "复核这一页").disabled, button(card, "查看对比").disabled, ...frames(card)], [true, true, true, true], "正在重画的页打不开旧图");

  // 重新生成已经发出，紧接着那次逐页状态没取到：这一页仍锁着，自己接着取，取到再放开。
  snapshot.rerun = { active: false, relative_path: "", page_number: 0, error: "" };
  const { stateOf } = await import(pathToFileURL(resolvePath(UI, "views/workspace.ts")).href);
  const { confirmPdfPageRerun } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-pages.ts")).href);
  Object.assign(stateOf("pdf"), { task: local, renderer: noop });
  let online = false;
  globalThis.fetch = async (url) => !String(url).endsWith("/pdf-pages") ? okResponse({}) : online ? okResponse(structuredClone(snapshot)) : failedResponse(500, "offline");
  const files = snapshot.files[0];
  confirmPdfPageRerun("pdf", "end-1", files, files.pages[1]);
  buttonsIn(documentStub.body).filter((node) => textOf(node) === "重新生成").at(-1).click();
  await sleep(20);
  card = draw();
  assert.deepEqual([button(card, "复核这一页").disabled, button(card, "重新生成").disabled, ...frames(card)], [true, true, true, true], "没取到状态时不放开旧图");
  online = true;
  await runTimers(4);
  await sleep(20);
  assert.deepEqual(frames(draw()), [false, false], "取到以后放开");
  stateOf("pdf").renderer = null;
}

async function pdf_page_grid_refreshes_page_images() {
  let fetched = 0;
  let offline = false;
  globalThis.fetch = async (url) => {
    if (!String(url).includes("pdf-pages/image")) return okResponse({});
    if (offline) throw new TypeError("network down");
    fetched += 1;
    return new Response(new Blob([`image ${fetched}`]), { status: 200 });
  };
  const { buildPdfRunPanel } = await import(pathToFileURL(resolvePath(UI, "views/workspace-pdf-grid.ts")).href);
  const page = (extra = {}) => ({
    page_number: 1, status: "success", review_status: "passed", attempts: 1, placeholder: false, error: "",
    review_summary: "", pending_action: "", has_source_image: false, has_translated_image: true, ...extra,
  });
  const file = { relative_path: "a.pdf", name: "a.pdf", page_count: 1, status: "running", error: "", pages: [page()] };
  const local = {
    task: { task_id: "grid-images", surface: "pdf", state: "running", terminal: false },
    pdfPagesSnapshot: { task_id: "grid-images", state: "running", terminal: false, actionable: true, review_enabled: true, files: [file] },
  };
  const images = (node) => [...(node.tagName === "IMG" ? [node.src] : []), ...(node.children ?? []).flatMap(images)];
  let card;
  // 取图是异步的，机器忙时 20 毫秒不一定够：没等到该有的结果就再等，最多约 5 秒，由断言报错。
  const draw = async (extra, hasImage = true) => {
    if (extra) file.pages = [page(extra)];
    buildPdfRunPanel("pdf", local, () => new FakeNode("div"));
    for (let waited = 0; ; waited += 20) {
      await sleep(20);
      card = buildPdfRunPanel("pdf", local, () => new FakeNode("div"));
      const image = images(card)[0];
      if (Boolean(image) === hasImage || waited >= 5000) return image;
    }
  };
  const realNow = Date.now;

  const first = await draw();
  assert.ok(first);
  assert.equal(await draw(), first, "没变就沿用同一张");
  assert.equal(fetched, 1);

  assert.equal(await draw({ retry_active: true }, false), undefined, "正在重画时不再显示旧译文");
  const second = await draw({});
  assert.ok(second && second !== first);
  assert.equal(await draw({ has_translated_image: false, status: "pending" }, false), undefined);
  const third = await draw({});
  assert.ok(third && third !== second);

  offline = true;
  assert.equal(await draw({ attempts: 2 }, false), undefined, "新的一版没取到，不能拿旧图顶替");
  offline = false;
  assert.equal(await draw(undefined, false), undefined, "刚失败，不能每次重画都去取");
  try {
    Date.now = () => realNow() + 60_000;
    assert.ok(await draw(), "过一会儿自己重取");
  } finally {
    Date.now = realNow;
  }
}

// 「清理记录」：一次清几项，默认不碰复核数据、记忆库、设置和密钥；有一项没清成要逐项说清楚。
async function cleanup_ticks_clear_only_what_was_confirmed() {
  const guarded = ["keys", "tm", "task_history", "logs", "diagnostics", "review_data"];
  let active = [];
  const overview = {
    app_data_dir: "/tmp/demo", activity_guarded_categories: guarded,
    categories: [
      { id: "task_history", size_bytes: 2048 }, { id: "review_data", size_bytes: 4096, count: 2, kept_versions: 1 },
      { id: "logs", size_bytes: 1024 }, { id: "diagnostics", size_bytes: 3072, count: 6 },
      { id: "tm", size_bytes: 61440, entry_count: 12 }, { id: "settings", size_bytes: 100 }, { id: "keys", key_count: 1 },
    ],
  };
  const page = blockedSettings({});
  const { host, settle } = page;
  const cleared = [];
  let refuse = {};
  let release = null;
  globalThis.fetch = async (url, init) => {
    const path = new URL(url, "http://127.0.0.1").pathname;
    if (path === "/api/maintenance/clear") {
      const body = JSON.parse(init.body);
      cleared.push(body);
      if (release === null) await new Promise((resolve) => { release = resolve; });
      if (refuse[body.category]) return failedResponse(409, refuse[body.category]);
      return okResponse({ kept_versions: body.category === "review_data" ? 1 : undefined });
    }
    if (path === "/api/maintenance/overview") return okResponse(structuredClone(overview));
    if (path === "/api/diagnostics") return okResponse({ records: [], overview: { count: 0, total_size_bytes: 0 } });
    if (path === "/api/tasks") return okResponse({ active });
    if (path === "/api/tm/language-pairs") return okResponse({ source_options: [], target_options: [], recent: ["zh-fr"] });
    return okResponse({});
  };
  const view = await loadUi("views/settings.ts");
  view.mount(host, { page: "data" });
  await settle();
  const boxes = () => Object.fromEntries(findAll(host, (node) => node.className === "clean-tick").map((node) => [textOf(node), node.children[0]]));
  const ticked = () => Object.entries(boxes()).filter(([, box]) => box.checked).map(([name]) => name);
  const tick = (name, on = true) => {
    boxes()[name].checked = on;
    boxes()[name].dispatchEvent({ type: "change" });
  };
  const named = (root, label) => buttonsIn(root).filter((node) => textOf(node) === label).at(-1);
  const modals = () => findAll(document.body, (node) => /^modal( |$)/.test(node.className));
  const press = async (button) => { button.click(); await settle(); };

  assert.deepEqual(ticked(), ["任务记录", "运行日志", "诊断记录"]);
  for (const name of ticked()) tick(name, false);
  assert.equal(named(host, "清理所选").disabled, true, "什么都没勾，不能点");

  for (const name of ["运行日志", "诊断记录", "复核数据", "记忆库"]) tick(name);
  await press(named(host, "清理所选"));
  let modal = modals().at(-1);
  const words = textOf(modal);
  assert.match(words, /清理这 4 项/);
  assert.match(words, /没写回的修改会丢/);
  assert.match(words, /诊断记录3\.0 KiB/, "读不出来的旧记录也会删，按整个记录文件夹的大小");
  assert.match(words, /记忆库12 条/);
  assert.doesNotMatch(words, /API 密钥|任务记录/, "没勾的不出现");
  assert.equal(cleared.length, 0, "确认之前什么都不删");

  refuse = { logs: "日志正被占用。" };
  const confirm = named(modal, "清理");
  confirm.click();
  confirm.click();
  await settle();
  assert.equal(cleared.length, 1, "连点两下只跑一遍");
  assert.equal(named(host, "清理中…").disabled, true, "清的途中不能再点");
  assert.ok(Object.values(boxes()).every((box) => box.disabled));
  release();
  await settle();
  assert.deepEqual(cleared.map((body) => body.category), ["review_data", "tm", "diagnostics", "logs"]);
  assert.ok(cleared.every((body) => body.confirmation === true && body.lang_pair === undefined));
  modal = modals().at(-1);
  assert.match(textOf(modal), /有 1 项没有清理完/);
  assert.match(textOf(modal), /没清完：运行日志。日志正被占用。/);
  assert.match(textOf(modal), /已清理：复核数据、诊断记录、记忆库。/);
  assert.match(textOf(modal), /留下 1 份/);
  assert.deepEqual(ticked(), ["运行日志", "诊断记录"], "复核数据、记忆库清过就不再勾着");

  // 只清一个语言对：请求带上它，结果也写明是哪一个。
  for (const name of ticked()) tick(name, false);
  tick("记忆库");
  await press(named(host, "清理所选"));
  modal = modals().at(-1);
  findAll(modal, (node) => node.type === "radio")[1].dispatchEvent({ type: "change" });
  await press(named(modal, "清理"));
  assert.deepEqual(cleared.splice(4), [{ category: "tm", confirmation: true, lang_pair: "zh-fr" }]);
  assert.match(toasts().at(-1), /已清理：记忆库（zh → fr）。/);

  // 任务记录会带走复核数据，大小也要写上；复核数据自己勾了就不写两遍。
  tick("任务记录");
  await press(named(host, "清理所选"));
  assert.match(textOf(modals().at(-1)), /任务记录2\.0 KiB · 连同复核数据，最多再删 4\.0 KiB/);
  await press(named(modals().at(-1), "取消"));
  assert.equal(cleared.length, 4, "取消就什么都不删");

  // 换到别的子页再回来：又是默认的三项。
  tick("API 密钥");
  view.openSettingsPage("about");
  await settle();
  view.openSettingsPage("data");
  await settle();
  assert.deepEqual(ticked(), ["任务记录", "运行日志", "诊断记录"]);

  // 清的途中切到别的子页：清完不能重画那一页，里面可能有没保存的字。
  release = null;
  await press(named(host, "清理所选"));
  await press(named(modals().at(-1), "清理"));
  view.openSettingsPage("about");
  await settle();
  const typing = new FakeNode("textarea");
  findAll(host, (node) => node.className === "set-body")[0].append(typing);
  release();
  await settle();
  assert.equal(cleared.splice(4).length, 3);
  assert.ok(findAll(host, (node) => node === typing).length, "正在填的那一页没有被重画");
  view.openSettingsPage("data");
  await settle();
  assert.equal(named(host, "清理所选").disabled, false, "清完回来又能用");

  // 点下去才发现有任务在跑：不弹确认框，页面上只剩「设置」能勾。
  const before = modals().length;
  active = [{ task_id: "t1" }];
  await press(named(host, "清理所选"));
  assert.equal(modals().length, before);
  assert.deepEqual(Object.entries(boxes()).filter(([, box]) => !box.disabled).map(([name]) => name), ["设置"]);
  assert.equal(named(host, "清理所选").disabled, true);
  assert.equal(cleared.length, 4);
}

// 记忆库开关：连点按顺序存；失败退回确认存下的值，不退回另一次没存成的点击。
async function memory_switches_save_in_order() {
  const { saveTmSwitch, tmSwitchSavesSettled } = await loadUi("views/tm-switches.ts");
  const key = "apply_in_sentences";
  const offline = async () => { throw new Error("offline"); };
  const first = saveTmSwitch(key, true, false, offline);
  const second = saveTmSwitch(key, false, true, offline);
  assert.equal(await first, null, "后面又点过，由后面那次说了算");
  assert.equal((await second).saved, true, "两次都没存成，退回真正存着的值");

  const sent = [];
  let release;
  const slow = (patch) => new Promise((resolve) => { release = () => { sent.push(patch.tm[key]); resolve(); }; });
  const off = saveTmSwitch(key, true, false, slow);
  const on = saveTmSwitch(key, false, true, async (patch) => { sent.push(patch.tm[key]); });
  await sleep(0);
  assert.deepEqual(sent, [], "前一次没回来，后一次不能先发");
  release();
  await tmSwitchSavesSettled();
  assert.deepEqual([await off, await on, sent], [null, null, [false, true]]);

  const saved = saveTmSwitch(key, true, false, async () => {});
  const failed = saveTmSwitch(key, false, true, offline);
  await saved;
  assert.equal((await failed).saved, false, "第一次存成了，第二次失败要退回第一次的值");
}

const SCENARIOS = {
  cleanup_ticks_clear_only_what_was_confirmed,
  memory_switches_save_in_order,
  domain_preset_follows_settings,
  pdf_page_grid_refreshes_page_images,
  finished_pdf_panel_survives_a_missing_last_snapshot,
  pdf_review_marks_pages_and_moves_on,
  pdf_done_page_reviews_in_place,
  rescan_keeps_only_the_ticked_files,
  review_short_source_asks_for_the_word,
  pdf_review_text_editor_closes_on_navigation,
  pdf_review_redraws_with_corrections,
  pdf_page_grid_puts_problem_pages_first,
  review_typed_text_is_never_dropped,
  review_term_is_kept_for_this_project_only,
  review_fine_button_saves_typed_text,
  review_buttons_come_back_after_a_failed_summary,
  translation_pages_wait_for_the_settings,
  rule_editor_waits_for_its_choices,
  rule_edit_survives_a_failed_save,
  unreadable_settings_are_never_saved_back,
  busy_settings_keep_files_in_the_list,
  archived_tasks_retry_and_clear,
  task_center_shows_archived_tasks,
  aborted_stream_never_retries,
  task_streams_share_one_connection,
  reopening_workspace_aborts_previous_stream,
  running_models_summary,
  save_binary_download_prefers_server_filename,
  batch_rerun_skips_the_slot_wait_after_a_failure,
  running_page_retry_is_sent_once,
  watch_task_reconnects_across_rounds_without_a_cap,
};

const only = process.argv[2];
const selected = only ? [[only, SCENARIOS[only]]] : Object.entries(SCENARIOS);
if (!selected.length || selected.some(([, run]) => typeof run !== "function")) {
  console.error(`未知场景：${only}；可选：${Object.keys(SCENARIOS).join(", ")}`);
  process.exit(2);
}
for (const [name, run] of selected) {
  const detail = await run();
  console.log(`ok - ${name}${detail ? `：${detail}` : ""}`);
}
console.log(`ui async flows: ${selected.length} 个场景通过`);
