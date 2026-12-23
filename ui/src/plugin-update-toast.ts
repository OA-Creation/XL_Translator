// 打开软件时的「组件可更新」提示卡片（maple 2026-12-12：弹提示，一键更新，不静默更新）。
//
// 一键安装的插件（PDF 处理组件、段落重排组件、文字识别组件）装着的不是我们当前测过、锁了 SHA-256 的那一版时，
// 启动后在顶部弹一张卡片：「更新」只更新装着的旧版，不顺带装用户没装过的；「稍后」这次运行不再提，下次启动照样提醒。
// 卡片和软件自身的更新提示同一种画法（update-toast.ts 的零件），放在它下面的另一格里。
// 更新走扩展页「全部安装」同一条后台安装（api/pdf_components_plugin.py，only_outdated），扩展页上看到的进度是同一份。

import { ApiClient, type PdfComponentsItem, type PdfComponentsProgress } from "./api-client";
import { onLocaleChange, t, tx } from "./i18n";
import { isLeaving, leaveAndRemove } from "./motion";
import { navigate } from "./router";
import { toastStackSlot } from "./shell";
import { updateCardParts } from "./update-toast";

const { card, head, footer, actionButton, linkButton, spacer } = updateCardParts;

const client = new ApiClient();
const POLL_MS = 1000;
const DONE_MS = 2600;

type Phase = "idle" | "available" | "running" | "done" | "failed";

let host: HTMLElement | null = null;
let phase: Phase = "idle";
let items: PdfComponentsItem[] = [];
let bytes = 0;
let progress: PdfComponentsProgress | null = null;
let starting = false;
let pollTimer = 0;
let doneTimer = 0;
let failure = "";

function itemName(item: PdfComponentsItem): string {
  if (item === "pdf") return t("PDF 处理组件");
  if (item === "babeldoc") return t("段落重排组件");
  return t("文字识别组件");
}

function megabytes(value: number): string {
  return String(Math.max(1, Math.round(value / (1024 * 1024))));
}

/** 启动后查一次；没有要更新的就一声不吭。 */
export async function checkPluginUpdates(): Promise<void> {
  if (!host) {
    host = toastStackSlot("plugin-update");
    onLocaleChange(() => render());
  }
  try {
    // 先连上引擎：不连的话接口地址是空的，请求会发到界面自己这里。
    await client.connect();
    const status = await client.getPdfComponentsStatus();
    if (status.install?.running) return;
    items = status.outdated ?? [];
    bytes = status.outdated_bytes ?? 0;
  } catch (error) {
    console.error("[plugin-update] 查不到插件状态：", error); // i18n-ignore 控制台日志
    return;
  }
  if (items.length === 0 || phase !== "idle") return;
  phase = "available";
  render();
}

function close(): void {
  window.clearTimeout(pollTimer);
  window.clearTimeout(doneTimer);
  phase = "idle";
  render();
}

async function startUpdate(): Promise<void> {
  if (starting) return;
  starting = true;
  render();
  try {
    progress = await client.startPdfComponentsInstall(true);
    phase = "running";
    schedulePoll();
  } catch (error) {
    progress = null;
    phase = "failed";
    failure = error instanceof Error ? error.message : t("组件没有更新好。");
  } finally {
    starting = false;
    render();
  }
}

function schedulePoll(): void {
  window.clearTimeout(pollTimer);
  pollTimer = window.setTimeout(() => void poll(), POLL_MS);
}

async function poll(): Promise<void> {
  try {
    progress = await client.pdfComponentsInstallProgress();
  } catch (error) {
    console.error("[plugin-update] 读不到更新进度：", error); // i18n-ignore 控制台日志
    schedulePoll();
    return;
  }
  if (progress.running) {
    render();
    schedulePoll();
    return;
  }
  if (progress.phase === "failed") {
    phase = progress.cancelled ? "idle" : "failed";
    failure = progress.error || t("组件没有更新好。");
  } else {
    phase = "done";
    doneTimer = window.setTimeout(close, DONE_MS);
  }
  render();
}

function runningItem(): PdfComponentsItem | null {
  const entries = Object.entries(progress?.items ?? {}) as [PdfComponentsItem, { status: string }][];
  return entries.find(([, value]) => value.status === "running")?.[0] ?? null;
}

function renderAvailable(): HTMLElement {
  const el = card();
  el.append(head({
    icon: "down",
    tone: "tint",
    title: items.length === 1 ? t("{0}有新版本", itemName(items[0])) : t("{0} 个组件有新版本", items.length),
    detail: t("约 {0} MB，下载核对后替换旧版", megabytes(bytes)),
    onDismiss: close,
  }));
  const update = actionButton(starting ? t("正在开始…") : t("更新"), () => void startUpdate(), true);
  update.disabled = starting;
  el.append(footer([
    linkButton(t("在扩展页查看"), () => navigate("plugins")),
    spacer(),
    actionButton(t("稍后"), close),
    update,
  ]));
  return el;
}

function renderRunning(): HTMLElement {
  const el = card();
  el.append(head({ icon: "spin", tone: "tint", title: "…", detail: t("更新期间可以继续使用，用到这个组件的任务请等更新完再开始") }));
  const prog = document.createElement("div");
  prog.className = "ut-prog";
  const bar = document.createElement("div");
  bar.append(document.createElement("i"));
  const meta = document.createElement("div");
  meta.className = "ut-meta";
  const right = document.createElement("span");
  right.className = "r";
  meta.append(document.createElement("span"), right);
  prog.append(bar, meta);
  el.append(prog);
  patchRunning(el);
  return el;
}

/** 每秒只改文字和进度条宽度：节点从头到尾是同一批，进度条按规范平滑走到新位置。 */
function patchRunning(el: HTMLElement): void {
  const current = runningItem();
  const title = el.querySelector(".ut-copy b");
  if (title) title.textContent = current ? t("正在更新{0}", itemName(current)) : t("正在更新组件");
  const total = progress?.total ?? 0;
  const percent = total > 0 ? Math.min(100, Math.max(0, ((progress?.done ?? 0) / total) * 100)) : null;
  const bar = el.querySelector<HTMLElement>(".ut-prog > div:first-child");
  const fill = bar?.querySelector<HTMLElement>("i");
  if (bar) bar.className = percent === null ? "ut-bar indet" : "ut-bar";
  if (fill) fill.style.width = percent === null ? "" : `${percent}%`;
  const [left, right] = Array.from(el.querySelectorAll<HTMLElement>(".ut-meta > span"));
  if (left) left.textContent = total > 0 ? t("{0} / {1} MB", megabytes(progress?.done ?? 0), megabytes(total)) : "";
  if (right) right.textContent = percent === null ? "" : `${Math.floor(percent)}%`;
}

function renderDone(): HTMLElement {
  const el = card("slim");
  el.append(head({ icon: "check", tone: "ok", title: t("组件已更新"), onDismiss: close }));
  return el;
}

function renderFailed(): HTMLElement {
  const el = card();
  el.append(head({ icon: "warn", tone: "danger", title: t("组件没有更新好"), detail: tx(failure), onDismiss: close }));
  el.append(footer([
    spacer(),
    actionButton(t("在扩展页查看"), () => {
      close();
      navigate("plugins");
    }, true),
  ]));
  return el;
}

/** 进度态每秒重画一次只换数字，不重放入场动画：节点留着，只换内容。 */
function render(): void {
  if (!host) return;
  const before = Array.from(host.children).filter((node): node is HTMLElement => node instanceof HTMLElement && !isLeaving(node));
  if (phase === "idle") {
    for (const node of before) leaveAndRemove(node, "toast");
    return;
  }
  const existing = before[0];
  if (existing && existing.dataset.phase === phase && phase === "running") {
    patchRunning(existing);
    return;
  }
  const next = phase === "available" ? renderAvailable()
    : phase === "running" ? renderRunning()
      : phase === "done" ? renderDone()
        : renderFailed();
  if (existing && existing.dataset.phase === phase) {
    // 同一张卡片换文字（如「更新」按下变「正在开始…」），不重放入场动画。
    existing.replaceChildren(...Array.from(next.childNodes));
    return;
  }
  next.dataset.phase = phase;
  for (const node of before) node.remove();
  host.append(next);
}
