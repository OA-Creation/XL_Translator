// PDF 任务的逐页面板：上面是全部页码的格子（要处理的排最前），下面固定看一页（原因、原文译文
// 对照、操作按钮），旁边的标签里进行中是运行日志，结束后是文件清单。
//
// 这里只摆放。进行中能按什么在 workspace-pdf-page-actions.ts，结束后的在 workspace-pdf-done.ts。
// 整块每来一个任务事件就重画一次（morph.ts 原地更新），所以选中的页、标签和页图都存在模块里。

import type { PdfPage, PdfPageFile, PdfPagesSnapshot } from "../api-client";
import { createButton, createChip, createSegmented } from "../components";
import { t } from "../i18n";
import { markMorphBoundary, setReusableClick } from "../morph";
import { FIT_CLIP } from "../text-fit";
import { getClient, rerender, type LocalTask, type Surface } from "./workspace";
import { pageActionButtons, pageActionsNote, pageQueued } from "./workspace-pdf-page-actions";
import { noPageImageReason, openPdfPageCompareModal, pageIsProblem, pageIsUnfinished, pageIsUnreviewed, pageNote, reviewResultChip } from "./workspace-pdf-pages";
import { el, redactedText } from "./workspace-util";
import "./workspace-pdf-grid.css";

export type PanelEntry = { key: string; file: PdfPageFile; page: PdfPage };
export type PanelGroup = "todo" | "arranged" | "rest";
export type PanelCell = "dgr" | "warn" | "queued" | "run" | "ok" | "mute" | "unseen" | "idle";

/** 面板的界面状态。换任务时整个作废。 */
interface PanelState {
  taskId: string;
  tab: "pages" | "other";
  selected: string;
  /** 任务已经结束。从进行中变成结束时回到逐页结果。 */
  done: boolean;
  /** 用户自己点过页：之后不再替他换页。 */
  picked: boolean;
  /** 眼前这页还在「要处理」时，它后面（再接上前面）的问题页。它离开这一组后，「下一页」照这个
   *  顺序去还没处理的那一页。换页就作废。 */
  ahead: string[];
}
let panel: PanelState = { taskId: "", tab: "pages", done: false, selected: "", picked: false, ahead: [] };

const pageKey = (file: PdfPageFile, page: PdfPage): string => JSON.stringify([file.relative_path, page.page_number]);

/** 进行中和结束后不同的地方。 */
export interface PanelMode {
  /** 任务已经结束。照任务自己的状态，不照逐页快照：最后一次快照可能没取到。 */
  ended: boolean;
  /** 第二个标签：进行中是运行日志，结束后是文件清单。 */
  other: { label: string; build: () => HTMLElement };
  /** 标签下面、格子上面的提示条，没有就不给。 */
  notices?: HTMLElement[];
  group(page: PdfPage): PanelGroup;
  cell(file: PdfPageFile, page: PdfPage): PanelCell;
  chip(file: PdfPageFile, page: PdfPage): HTMLElement;
  /** 状态旁边的附加按钮。 */
  badge?(file: PdfPageFile, page: PdfPage): HTMLElement | null;
  why(file: PdfPageFile, page: PdfPage): string;
  /** 正在重画：旧译文图作废，不能打开对比。 */
  redrawing(file: PdfPageFile, page: PdfPage): boolean;
  legend: [PanelCell, string][];
  note(file: PdfPageFile, page: PdfPage): string;
  /** 「查看对比」左边的按钮。 */
  lead?(file: PdfPageFile, page: PdfPage): HTMLElement | null;
  actions(file: PdfPageFile, page: PdfPage): HTMLElement[];
}

/** 排上了、正在重试或已跳过的页不用再处理；失败和要复核的页排最前；其余按原顺序接在后面。 */
function groupOf(page: PdfPage): PanelGroup {
  if (page.retry_active || pageQueued(page) || page.user_skipped) return "arranged";
  return page.status === "failed" || page.placeholder || pageIsProblem(page, false) ? "todo" : "rest";
}

export function cellOf(page: PdfPage): PanelCell {
  if (page.retry_active) return "run";
  if (pageQueued(page)) return "queued";
  if (page.user_skipped) return "mute";
  if (page.status === "failed" || page.placeholder) return "dgr";
  if (pageIsProblem(page, false)) return "warn";
  if (page.inplace_active || page.review_status === "retrying" || page.status === "rendered") return "run";
  if (pageIsUnfinished(page)) return "idle";
  return page.skipped_oversize && page.inplace_status !== "done" && page.word_status !== "done" && page.babeldoc_status !== "done" ? "mute"
    : pageIsUnreviewed(page) ? "unseen" : "ok";
}

function pageChip(page: PdfPage, snapshot: PdfPagesSnapshot): HTMLElement {
  if (page.retry_active) return createChip({ label: t("重试中"), tone: "tint" });
  if (pageQueued(page) === "skip") return createChip({ label: t("待执行 · 跳过"), tone: "tint" });
  // 暂停中排上的要等继续翻译，运行中排上的有空位就跑，两种说法分开。
  if (pageQueued(page)) return createChip({ label: snapshot.state === "paused" ? t("待执行 · 重新生成") : t("已排队"), tone: "tint" });
  return reviewResultChip(page, false, snapshot.review_enabled);
}

function runMode(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, buildLog: () => HTMLElement): PanelMode {
  const someUnseen = snapshot.files.some((file) => file.pages.some((page) => groupOf(page) === "rest" && cellOf(page) === "unseen"));
  return {
    ended: false,
    other: { label: t("运行日志"), build: buildLog },
    group: groupOf,
    cell: (_file, page) => cellOf(page),
    chip: (_file, page) => pageChip(page, snapshot),
    // 上次失败的原因在排上重试后就过时了，换成现在的状态。
    why: (_file, page) => page.retry_active ? t("正在重新生成该页")
      : snapshot.state === "running" && pageQueued(page) === "regenerate" ? t("已排队，有空位就重新生成。")
      : snapshot.state === "running" && pageQueued(page) === "skip" ? t("第 {0} 页将跳过。", page.page_number)
      : pageNote(page, false, snapshot.review_enabled),
    redrawing: (_file, page) => Boolean(page.retry_active),
    legend: [["ok", snapshot.review_enabled ? t("通过") : t("已生成")], ["run", t("生成中")], ...(someUnseen ? [["unseen", t("未审核")] as [PanelCell, string]] : []), ["idle", t("未开始")]],
    note: () => pageActionsNote(snapshot),
    actions: (file, page) => pageActionButtons(surface, taskId, snapshot, file, page),
  };
}

/** 进行中的面板。还没有任何一页时返回 null，调用方照旧画运行日志。 */
export function buildPdfRunPanel(surface: Surface, local: LocalTask, buildLog: () => HTMLElement): HTMLElement | null {
  const snapshot = local.pdfPagesSnapshot;
  return snapshot ? buildPdfPagePanel(surface, local.task.task_id, snapshot, runMode(surface, local.task.task_id, snapshot, buildLog)) : null;
}

/** 下次画时先停在哪个标签。 */
export function showPdfPanelTab(taskId: string, tab: PanelState["tab"]): void {
  if (panel.taskId === taskId) panel.tab = tab;
}

export function buildPdfPagePanel(surface: Surface, taskId: string, snapshot: PdfPagesSnapshot, mode: PanelMode): HTMLElement | null {
  const groups: Record<PanelGroup, PanelEntry[]> = { todo: [], arranged: [], rest: [] };
  for (const file of snapshot.files) {
    for (const page of file.pages) groups[mode.group(page)].push({ key: pageKey(file, page), file, page });
  }
  const all = [...groups.todo, ...groups.arranged, ...groups.rest];
  if (!all.length) return null;
  if (panel.taskId !== taskId) panel = { taskId, tab: "pages", done: false, selected: "", picked: false, ahead: [] };
  if (panel.done !== mode.ended) Object.assign(panel, { done: mode.ended, tab: "pages" });

  const card = markMorphBoundary(el("div", mode.ended ? "card pdf-run ended" : "card pdf-run"));
  const tabs = el("div", "pdf-run-tabs");
  tabs.append(createSegmented({
    options: [{ value: "pages", label: [t("逐页结果"), all.length].join(" ") }, { value: "other", label: mode.other.label }],
    value: panel.tab,
    ariaLabel: t("逐页结果"),
    motionKey: "pdf-run-tab",
    tabs: true,
    onChange: (value) => {
      panel.tab = value === "other" ? "other" : "pages";
      rerender(surface);
    },
  }));
  card.append(tabs);
  if (panel.tab === "other") {
    // 看另一个标签时没人盯着页图，中途重画过也不知道；回来时重新取。
    releasePdfThumbs();
    card.append(mode.other.build());
    return card;
  }

  const failedFiles = snapshot.files.filter((file) => !file.pages.length && file.status === "failed");
  for (const file of failedFiles) {
    const row = el("p", "pdf-run-dead");
    row.textContent = [file.name, t("无法打开文件")].join(" · ");
    card.append(row);
  }

  if (mode.notices) card.append(...mode.notices);

  const current = selectPage(groups.todo, all);
  const multiFile = snapshot.files.length > 1;
  const map = markMorphBoundary(el("div", "pdf-map"));
  map.dataset.keepScroll = "pdf-map";
  // 格子一样宽，按最大的页码算，各行才对得齐。
  map.style.setProperty("--digits", String(Math.max(2, ...all.map(({ page }) => String(page.page_number).length))));
  const addGroup = (label: string, entries: PanelEntry[], legend?: HTMLElement): void => {
    if (!entries.length) return;
    const head = el("div", "pdf-map-head");
    const name = el("b");
    name.textContent = label;
    head.append(name);
    if (legend) head.append(legend);
    const cells = buildCells(surface, entries, current.key, multiFile, mode);
    // 矮窗口里每组格子各自滚（workspace-pdf-grid.css），重画后留在原位。
    cells.dataset.keepScroll = `pdf-map-${entries === groups.todo ? "todo" : entries === groups.arranged ? "arranged" : "rest"}`;
    cells.dataset.key = cells.dataset.keepScroll;
    map.append(head, cells);
  };
  map.dataset.groups = String([groups.todo, groups.arranged, groups.rest].filter((entries) => entries.length).length);
  addGroup(t("要处理 {0} 页", groups.todo.length), groups.todo);
  addGroup(t("已安排 {0} 页", groups.arranged.length), groups.arranged);
  addGroup(groups.todo.length + groups.arranged.length ? t("其余 {0} 页", groups.rest.length) : t("共 {0} 页", groups.rest.length), groups.rest, buildLegend(mode.legend));
  card.append(map, buildDetail(surface, taskId, mode, groups.todo, all, current, multiFile));
  return card;
}

/** 当前看哪一页：选中过的页一直留着；用户还没点过时，第一处问题一出现就先显示它，之后不再跳。 */
function selectPage(todo: PanelEntry[], all: PanelEntry[]): PanelEntry {
  let current = all.find((entry) => entry.key === panel.selected);
  if (!panel.picked && todo.length) {
    panel.picked = true;
    current = todo[0];
  }
  current ??= all[0];
  panel.selected = current.key;
  // 趁它还在「要处理」里记下后面的页：等它离开这一组，就数不出「下一页」了。
  const at = todo.indexOf(current);
  if (at >= 0) panel.ahead = [...todo.slice(at + 1), ...todo.slice(0, at)].map((entry) => entry.key);
  return current;
}

function goTo(surface: Surface, key: string): void {
  panel.selected = key;
  panel.picked = true;
  panel.ahead = [];
  rerender(surface);
}

function buildCells(surface: Surface, entries: PanelEntry[], selected: string, multiFile: boolean, mode: PanelMode): HTMLElement {
  const box = markMorphBoundary(el("div", "pdf-map-cells"));
  let lastFile = "";
  for (const { key, file, page } of entries) {
    if (multiFile && file.relative_path !== lastFile) {
      lastFile = file.relative_path;
      const name = el("span", `pdf-map-file ${FIT_CLIP}`);
      name.dataset.key = file.relative_path;
      name.textContent = file.name;
      box.append(name);
    }
    const cell = el("button", `pdf-cell ${mode.cell(file, page)}`);
    cell.type = "button";
    cell.dataset.key = key;
    cell.textContent = String(page.page_number);
    cell.title = [multiFile ? file.name : "", t("第 {0} 页", page.page_number), mode.chip(file, page).textContent].filter(Boolean).join(" · ");
    cell.setAttribute("aria-label", cell.title);
    cell.setAttribute("aria-pressed", String(key === selected));
    setReusableClick(cell, () => goTo(surface, key));
    box.append(cell);
  }
  return box;
}

function buildLegend(kinds: PanelMode["legend"]): HTMLElement {
  const legend = el("span", "pdf-map-legend");
  for (const [kind, label] of kinds) {
    const item = el("span");
    item.append(el("i", kind), label);
    legend.append(item);
  }
  return legend;
}

function buildDetail(surface: Surface, taskId: string, mode: PanelMode, todo: PanelEntry[], all: PanelEntry[], current: PanelEntry, multiFile: boolean): HTMLElement {
  const { file, page } = current;
  const detail = markMorphBoundary(el("div", "pdf-now"));
  // 数字核对窗口关掉后，靠它找回这一页的按钮放焦点（workspace-pdf-pages.ts）。
  detail.dataset.scanPage = JSON.stringify([taskId, file.relative_path, page.page_number]);
  const head = markMorphBoundary(el("div", "pdf-now-head"));
  const title = el("b");
  title.textContent = t("第 {0} 页", page.page_number);
  head.append(title, mode.chip(file, page));
  const badge = mode.badge?.(file, page);
  if (badge) head.append(badge);
  const at = todo.indexOf(current);
  const where = el("span", `pdf-now-where ${FIT_CLIP}`);
  where.textContent = [multiFile ? file.name : "", at >= 0 ? t("要处理的第 {0} / {1} 页", at + 1, todo.length) : ""].filter(Boolean).join(" · ");
  const index = all.indexOf(current);
  const following = at < 0 ? panel.ahead.find((key) => todo.some((entry) => entry.key === key)) : undefined;
  const queued = todo.find((entry) => entry.key === following);
  const step = (label: string, target: PanelEntry | undefined): HTMLElement =>
    createButton({ label, size: "mini", disabled: !target, onClick: () => target && goTo(surface, target.key) });
  const steps = markMorphBoundary(el("span", "pdf-now-steps"));
  steps.append(step(t("上一页"), all[index - 1]), step(t("下一页"), queued ?? all[index + 1]));
  head.append(where, steps);

  const why = el("p", "pdf-now-why");
  why.dataset.keepScroll = `pdf-now:${current.key}`;
  why.textContent = mode.why(file, page);
  detail.append(head, why);

  const noImage = noPageImageReason(page);
  const redrawing = mode.redrawing(file, page);
  const compare = createButton({
    label: t("查看对比"),
    size: "mini",
    disabled: Boolean(noImage) || (panel.done && redrawing),
    title: noImage,
    onClick: () => openPdfPageCompareModal(surface, taskId, file, page),
  });
  compare.classList.add("scan-compare");
  const pair = markMorphBoundary(el("div", "pdf-now-pair"));
  if (!noImage) {
    for (const kind of ["source", "translated"] as const) pair.append(buildThumb(surface, taskId, current, kind, redrawing, compare.disabled));
  } else if (panel.done) {
    const plain = el("p", "pdf-now-plain");
    plain.textContent = noImage;
    pair.append(plain);
  }
  const foot = markMorphBoundary(el("div", "pdf-now-foot"));
  const note = el("span", "pdf-now-note");
  note.textContent = mode.note(file, page);
  const lead = mode.lead?.(file, page);
  foot.append(note, ...(lead ? [lead] : []), compare, ...mode.actions(file, page));
  detail.append(pair, foot);
  return detail;
}

// ---------------------------------------------------------------------------
// 页图：只留眼前这一页的两张。要带鉴权头，所以先取成 blob；重画时沿用同一个地址，图不闪。
// ---------------------------------------------------------------------------

type Kind = "source" | "translated";
type Thumb = { version: string; url: string; error: string; failedAt: number };
/** 取图失败后隔这么久，下一次重画时再取。 */
const THUMB_RETRY_MS = 5000;
let thumbs: { owner: string; images: Partial<Record<Kind, Thumb>> } = { owner: "", images: {} };

/** 离开页面或换页时放掉图片占的内存。 */
export function releasePdfThumbs(owner = ""): void {
  for (const image of Object.values(thumbs.images)) if (image?.url) URL.revokeObjectURL(image.url);
  thumbs = { owner, images: {} };
}

function buildThumb(surface: Surface, taskId: string, { key, file, page }: PanelEntry, kind: Kind, redrawing: boolean, disabled: boolean): HTMLElement {
  const label = kind === "source" ? t("原文") : t("译文");
  const col = markMorphBoundary(el("div", "pdf-thumb"));
  const name = el("span");
  name.textContent = kind === "source" ? label : t("译文（点图放大）");
  const frame = el("button", "pdf-thumb-frame");
  frame.type = "button";
  frame.disabled = disabled;
  frame.dataset.key = `${key}:${kind}`;
  frame.setAttribute("aria-label", [label, t("查看对比")].join(" · "));
  frame.title = t("查看对比");
  setReusableClick(frame, () => openPdfPageCompareModal(surface, taskId, file, page));
  col.append(name, frame);

  const has = kind === "source" ? page.has_source_image : page.has_translated_image;
  // 正在重画：旧译文图作废。画完后次数和状态可能和重画前一模一样，不能只靠版本认。
  if (kind === "translated" && (!has || redrawing)) dropThumb(kind);
  const shown = has && !(kind === "translated" && redrawing) ? loadThumb(surface, taskId, key, file, page, kind) : undefined;
  if (shown?.url) {
    const img = document.createElement("img");
    img.alt = [label, t("第 {0} 页", page.page_number)].join(" · ");
    img.src = shown.url;
    frame.append(img);
  } else {
    const text = el("span");
    text.textContent = kind === "translated" && redrawing ? t("正在重新生成该页") : !has ? (kind === "source" ? t("该页尚无原文页图") : t("该页尚无译文页图")) : shown?.error || t("加载中…");
    frame.append(text);
  }
  return col;
}

function dropThumb(kind: Kind): void {
  const old = thumbs.images[kind];
  if (old?.url) URL.revokeObjectURL(old.url);
  delete thumbs.images[kind];
}

function loadThumb(surface: Surface, taskId: string, key: string, file: PdfPageFile, page: PdfPage, kind: Kind): Thumb {
  const owner = `${taskId}:${key}`;
  if (thumbs.owner !== owner) releasePdfThumbs(owner);
  const images = thumbs.images;
  // 重试画出新图后次数或状态会变；原文图不会变。
  const version = kind === "source" ? "source" : [page.attempts, page.status, page.review_status, page.version ?? ""].join(":");
  const old = images[kind];
  if (old?.version === version && (!old.error || Date.now() - old.failedAt < THUMB_RETRY_MS)) return old;
  const image: Thumb = { version, url: old?.url ?? "", error: "", failedAt: 0 };
  images[kind] = image;
  void (async () => {
    try {
      const client = await getClient();
      const url = URL.createObjectURL(await client.getPdfPageImage(taskId, file.relative_path, page.page_number, kind));
      // 等图的时候换了页，或同一页又画出了更新的一版：这张用不上了。
      if (images[kind] !== image || thumbs.images !== images) {
        URL.revokeObjectURL(url);
        return;
      }
      const previous = image.url;
      image.url = url;
      rerender(surface);
      if (previous) URL.revokeObjectURL(previous);
    } catch (error) {
      if (images[kind] !== image || thumbs.images !== images) return;
      // 旧图不是现在的结果，不能顶替着显示。
      if (image.url) URL.revokeObjectURL(image.url);
      image.url = "";
      image.failedAt = Date.now();
      image.error = redactedText((error as Error)?.message, t("图片加载失败"));
      rerender(surface);
    }
  })();
  return image;
}
