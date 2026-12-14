// Run: node agent/testing/settings-instant-open.cjs
// Requires Node >= 22.13. No browser, HTTP server or real network: executes the real
// bootstrap / loadAndRenderPage / revalidateInBackground / write-tracking client from
// ui/src/views/settings.ts against a scripted fetch.
// Checks: a second visit paints from cache before any request answers; the background
// refresh redraws only when data changed; a refresh that overlaps a save is thrown away
// and read again; a redraw waits while an input in the page has focus.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const { stripTypeScriptTypes } = require('node:module');
const repoRoot = path.resolve(__dirname, '../..');
const artifacts = path.resolve(repoRoot, process.env.PRODUCT_TRANSLATE_SELF_TEST_ARTIFACTS || '.runtime/self-tests/settings-instant-open');
fs.mkdirSync(artifacts, { recursive: true });
const settingsSrc = fs.readFileSync(path.join(repoRoot, 'ui/src/views/settings.ts'), 'utf8');
const api = fs.readFileSync(path.join(repoRoot, 'ui/src/api-client.ts'), 'utf8').replace(/^import .*;\n/gm, '').replace(/^export /gm, '');
function slice(startMarker) {
  const start = settingsSrc.indexOf(startMarker);
  assert(start >= 0, `missing ${startMarker}`);
  const end = settingsSrc.indexOf('\n}\n', start) + 3;
  return settingsSrc.slice(start, end);
}
const code = `${api}
let writeEpoch = 0; let pendingWrites = 0; let writesIdleWaiters = [];
${slice('function writesIdle(')}
${slice('class SettingsApiClient extends ApiClient')}
const client = new SettingsApiClient();
let mountToken = 1; let currentPage = "models"; let renderedPage = null; let bodyHost = {};
let data = { v: 1 }; let shown = null; const renders = []; let editing = false; const focusWaiters = [];
let loaded = false; let prefetchPromise = null;
const sharedDataLoaded = () => loaded;
const pageDataLoaded = () => true; const pageHasLiveData = () => false;
const refreshPageData = async () => {}; const refreshDataHealth = () => {};
const loadUpdateState = async () => {}; const ensureConnected = async () => {};
const showToast = () => {}; const createEmptyState = () => null; const clearElement = () => {}; const t = (s) => s;
const errorMessage = (e) => String(e); const LOADING_STATE_DELAY_MS = 200; const REVALIDATE_ATTEMPTS = 3;
const window = { setTimeout, clearTimeout };
function renderBody() { shown = JSON.stringify(data); renderedPage = currentPage; renders.push(shown); }
const reRenderAfter = async (fn) => { await fn(); renderBody(); };
const viewDataSignature = () => JSON.stringify(data);
const fetchRevalidateSnapshot = async () => ({ bundle: await client.request('/api/settings') });
const applyRevalidateSnapshot = (snap) => { data = snap.bundle; };
const loadSharedData = async () => { data = await client.request('/api/settings'); loaded = true; };
const whenNotEditing = () => editing ? new Promise((r) => focusWaiters.push(r)) : Promise.resolve();
${slice('async function bootstrap(')}
${slice('async function loadAndRenderPage(')}
${slice('async function revalidateInBackground(')}
globalThis.h = { bootstrap, client, get renders() { return renders; }, get data() { return data; }, set loaded(v) { loaded = v; }, set data(v) { data = v; },
  set editing(v) { editing = v; }, blur() { editing = false; for (const r of focusWaiters.splice(0)) r(); }, get pendingWrites() { return pendingWrites; } };
`;
const tick = () => new Promise((resolve) => setImmediate(resolve));
async function settle() { for (let i = 0; i < 20; i++) await tick(); }
function deferred() { let resolve; const promise = new Promise((a) => { resolve = a; }); return { promise, resolve }; }
function harness() {
  const queue = [];
  const fetch = (url, init = {}) => { const d = deferred(); queue.push({ url, method: (init.method || 'GET').toUpperCase(), body: init.body, d }); return d.promise; };
  const context = { fetch, Headers, AbortController, TextDecoder, setTimeout, clearTimeout, console, Response, setImmediate };
  vm.createContext(context);
  vm.runInContext(stripTypeScriptTypes(code), context);
  const answer = (index, body) => { const [req] = queue.splice(index, 1); req.d.resolve(new Response(JSON.stringify(body))); return req; };
  return { h: context.h, queue, answer };
}
async function main() {
  const checks = [];
  // 1. 第二次进来：没有任何请求回来之前就画好了；后台读到的一样，不重画。
  {
    const { h, queue, answer } = harness();
    h.loaded = true; h.data = { v: 1 };
    const boot = h.bootstrap(1); await settle();
    assert.equal(h.renders.length, 1, 'cached visit paints immediately');
    assert.equal(queue.length, 1, 'one background refresh in flight');
    answer(0, { v: 1 }); await boot; await settle();
    assert.equal(h.renders.length, 1, 'unchanged data: no redraw');
    checks.push('cached visit paints before any request answers', 'unchanged background data does not redraw');
  }
  // 2. 后台读到的不一样：原地重画一次。
  {
    const { h, answer } = harness();
    h.loaded = true; h.data = { v: 1 };
    h.bootstrap(1); await settle();
    answer(0, { v: 2 }); await settle();
    assert.equal(JSON.stringify([...h.renders]), JSON.stringify(['{"v":1}', '{"v":2}']));
    checks.push('changed background data redraws once');
  }
  // 3. 后台读的同时有一次保存：读到的旧值扔掉，等保存回来后重读。
  {
    const { h, queue, answer } = harness();
    h.loaded = true; h.data = { v: 1 };
    h.bootstrap(1); await settle();
    const save = h.client.request('/api/settings', { method: 'PUT', body: '{"v":3}' }); await settle();
    assert.equal(h.pendingWrites, 1);
    answer(0, { v: 1 }); await settle();               // 背景读先回来（保存之前的值）
    assert.equal(h.renders.length, 1, 'stale read is not applied');
    answer(0, { v: 3 }); await save; h.data = { v: 3 };  // 保存回来，页面按保存结果更新
    await settle();
    assert.equal(queue.length, 1, 'refresh is read again after the save');
    assert.equal(queue[0].method, 'GET');
    answer(0, { v: 3 }); await settle();
    assert.equal(h.data.v, 3, 'saved value kept');
    checks.push('refresh overlapping a save is discarded and read again after the save');
  }
  // 4. 用户正在输入框里打字：等失焦才重画。
  {
    const { h, answer } = harness();
    h.loaded = true; h.data = { v: 1 };
    h.bootstrap(1); await settle();
    h.editing = true;
    answer(0, { v: 4 }); await settle();
    assert.equal(h.renders.length, 1, 'no redraw while editing');
    h.blur(); await settle();
    assert.equal(h.renders.length, 2, 'redraw after focus leaves');
    checks.push('redraw waits until the focused input is left');
  }
  // 5. 第一次进来（没有缓存）：数据读回来就画，不再后台重读一遍。
  {
    const { h, queue, answer } = harness();
    const boot = h.bootstrap(1); await settle();
    assert.equal(h.renders.length, 0);
    answer(0, { v: 5 }); await boot; await settle();
    assert.equal(h.renders.length, 1); assert.equal(queue.length, 0);
    checks.push('cold visit renders once data arrives, no duplicate refresh');
  }
  fs.writeFileSync(path.join(artifacts, 'result.json'), JSON.stringify({ passed: true, checks }, null, 2) + '\n');
  console.log('PASS: ' + checks.join('; '));
}
main().catch((error) => {
  fs.writeFileSync(path.join(artifacts, 'result.json'), JSON.stringify({ passed: false, error: String(error.stack || error) }, null, 2) + '\n');
  console.error(error);
  process.exitCode = 1;
});
