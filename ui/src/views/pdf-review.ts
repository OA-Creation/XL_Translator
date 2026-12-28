// PDF 翻译完在页面里直接复核（样子 maple 2026-12-28 按样图定，没有单独的窗口）：左边是页码、原文译文两页，
// 右边逐条列出这一页的问题，看过点「没问题」。这里给出左右两块，由所在的页面摆放。
//
// 逐页状态自己取，不依赖工作区当前开着哪个任务。标记、重新生成、换回上一版都由后端立刻写进记录；
// 离开时通知外面刷新计数和报告。

import type { ApiClient, PdfPage, PdfPageCorrection, PdfPageDoubt, PdfPageFile, PdfPagesSnapshot, ReviewEditSummary } from "../api-client";
import { createBusyButton, createButton, createChip, createMenuButton, createSegmented, openModal, showToast } from "../components";
import { fmtNum, t, tx } from "../i18n";
import { notifyReviewRewriteComplete, onReviewRewriteComplete, resolveEditablePagesForFile, shouldShowPdfPageEditButton } from "../review-edit/pdf-helpers";
import { navigate } from "../router";
import { pageCorrectionDrafts } from "../review-edit/drafts";
import { FIT_CLIP } from "../text-fit";
import { cellOf } from "./workspace-pdf-grid";
import { createPageView, type PageSide } from "./pdf-page-view";
import { askPdfPageRerun, checkNoteText, fileProducedOutput, noPageImageReason, pageIsUnfinished, pageNeedsLook, pageNote, reviewResultChip } from "./workspace-pdf-pages";
import { el, redactedText } from "./workspace-util";
import "./workspace-pdf-grid.css";
import "./pdf-review.css";

type Entry = { key: string; file: PdfPageFile; page: PdfPage };
type Pane = PageSide | "previous";
/** 一页上还没重画的改正：疑点编号 → 改成什么，和疑点之外的几处。只对看着的那一版有效。 */
type Draft = { version: string; doubts: Map<number, string>; others: { find: string; value: string }[] };

export interface PdfReviewOptions {
  client: ApiClient;
  taskId: string;
  /** 先停在这一页；不给就从第一处问题开始。 */
  start?: { file: PdfPageFile; page: PdfPage };
  /** 文字页「改文字」：打开已有的编辑窗，写回以后这里自己刷新。 */
  editText: (file: PdfPageFile, page: PdfPage) => void;
  /** 都看完以后主按钮做什么。 */
  finish: { label: string; run: () => void };
  /** 逐页状态变了：外面的「N 页要看」跟着变。 */
  onChange?: (todo: number, total: number) => void;
  /** 用户停止的任务：没轮到的页写「停止前未处理」。 */
  stopped?: boolean;
  /** 在这里重画、换回了一页：外面的结果和报告也要刷新。 */
  onRedrawn?: () => void;
  /** 外面正在批量重新生成时，这里不能动的原因。 */
  locked?: () => string;
}

export interface PdfReview {
  main: HTMLElement;
  side: HTMLElement;
  /** 手上最新的逐页状态：在这里重画过的页，外面那份还没跟上。 */
  snapshot(): PdfPagesSnapshot;
  /** 外面知道有变化：先按现在的画，再重新取一次。 */
  refresh(): void;
  /** 标记过的页现在就从输出文件附的复核页里去掉，不等离开。 */
  settle(): Promise<void>;
  close(): void;
}

const POLL_MS = 2000;
/** 每个任务最近一次开的复核：离开后还在等着收尾时又打开了，就由新的那次离开时收尾。 */
const opened = new Map<string, object>();
/** 说过的「复核页没有更新」：任务和原因。 */
const toldReasons = new Set<string>();

const pageKey = (file: PdfPageFile, page: PdfPage): string => JSON.stringify([file.relative_path, page.page_number]);
const hasTranslation = (page: PdfPage): boolean => Boolean(page.can_check);

/** 有逐页记录、能在页面里复核的任务：以前版本的记录没有逐页版本号。正在重画的页暂时也没有。 */
export function hasPageRecords(snapshot: PdfPagesSnapshot): boolean {
  return snapshot.terminal && snapshot.files.some((file) => file.pages.some((page) => page.version || snapshot.rerun.active));
}

function doubtTitle(doubt: PdfPageDoubt): string {
  switch (doubt.kind) {
    case "number": return t("数字不一样");
    case "unit":
    case "unit_mismatch": return t("单位不一样");
    case "missing_number":
    case "missing_value": return t("译文里没找到");
    case "extra_number":
    case "unverified_number":
    case "invented_sentence": return t("原文里没有");
    case "residual_source_text":
    case "untranslated": return t("没有翻译");
    case "overflow": return t("超出原位");
    case "term": return t("没用记忆库里的译法");
    case "correction": return t("改正的内容没找到");
    case "key_info": return t("关键信息需核对");
    case "review": return t("审核意见");
    case "page": return t("整页");
    default: return t("请对照原文看一眼");
  }
}

/** 后端在没有值的一边填的占位字和固定说明：标题已经说了，不当成文件里的字来显示。
 *  只认这几句，不按括号猜：漏在译图里的原文也可能整句带括号。 */
const PLACEHOLDER = /^（(缺失|缺失或已改动|未知|单位不一致|原文无此[^（）]*|原文待核对|整页|日期字段|原文金额|签发日期(，原文被印章遮挡)?|原图水印)）$|^(请对照原文核对|残留原文未翻译)$/;

/** 只有一边的是文字页的原文，照原样显示。 */
function shownValue(doubt: PdfPageDoubt, value: string): string {
  return doubt.printed.trim() && PLACEHOLDER.test(value.trim()) ? "" : value.trim();
}

/** 疑点里写着字的才能照着改；说整页的，用「改别的地方」。 */
function canCorrect(doubt: PdfPageDoubt): boolean {
  return doubt.kind !== "page" && Boolean(shownValue(doubt, doubt.source) || shownValue(doubt, doubt.printed));
}

/** 一个数值，可以带单位。只有它照抄就对：别的原文是外文，或是软件写的说明，不能抄进译文。 */
const PLAIN_VALUE = /^[-+±~≈<>≤≥]?\s*\d[\d\s.,:/×-]*(%|‰|°C?|[kMGmcdµ]?(m|g|N|Pa|W|V|A|Hz|J|L|l|t)[²³]?(\/[a-z]{1,3}[²³]?)?)?$/;

/** 能照抄的先替他填好；要翻译的，先放现在的译文。 */
function firstGuess(doubt: PdfPageDoubt): string {
  const source = shownValue(doubt, doubt.source);
  // 「改正的内容没找到」列的是他上次自己写的。
  return doubt.kind === "correction" || PLAIN_VALUE.test(source) ? source : shownValue(doubt, doubt.printed);
}

/** 重画后靠这个名字认出同一个按钮。 */
function named<T extends HTMLElement>(button: T, stop: string): T {
  button.dataset.stop = stop;
  return button;
}

/** 快照由调用方先取好（要靠它决定能不能这样复核）。 */
export function createPdfReview(options: PdfReviewOptions, first: PdfPagesSnapshot): PdfReview {
  const { client, taskId, stopped = false } = options;
  const turn = {};
  opened.set(taskId, turn);
  let snapshot = first;
  let entries: Entry[] = [];
  let selected = options.start ? pageKey(options.start.file, options.start.page) : "";
  let doubtId = 0;
  let previous = false;
  /** 展开了全部页码。 */
  let allCells = false;
  let busy = false;
  let closed = false;
  let timer = 0;
  let asked = 0;
  /** 刚改过、还没取到新快照：取不到就接着取，不停在旧结果上。 */
  let stale = false;
  /** 原文译文两页现在画的是什么：轮询回来没变就不重画，放大后滚到的位置才留得住。 */
  let shown = "";
  /** 键盘焦点最后停在哪个按钮；用鼠标点了别处就不算。 */
  let lastStop: string | undefined;
  /** 在这里重新生成的那一页；没成时把原因写在它那里。 */
  let redrawn = "";
  /** 在这里标记过或撤回过。 */
  let touched = false;
  const drafts = (pageCorrectionDrafts.get(taskId) as Map<string, Draft> | undefined) ?? new Map<string, Draft>();
  pageCorrectionDrafts.set(taskId, drafts);
  let listed = ""; // 右栏的疑点列表是照什么画的
  let texts: ReviewEditSummary | null = null;

  const main = el("div", "rvw-main");
  const side = el("div", "rvw-side");
  side.tabIndex = -1;
  side.setAttribute("role", "region");
  side.setAttribute("aria-label", t("复核译文"));
  const noModel = el("div", "rvw-no-model");
  const map = el("div", "rvw-map");
  const bar = el("div", "rvw-bar");
  const panes = el("div", "rvw-panes");
  main.append(noModel, map, bar, panes);
  const view = createPageView();
  const roots = [main, side];
  const within = (node: Node | null): boolean => roots.some((root) => root.contains(node));
  for (const root of roots) {
    // 在正写着的那一格里点一下，焦点没变，还算在这一格上。
    root.addEventListener("mousedown", (event) => { lastStop = (event.target as HTMLElement).closest<HTMLElement>("input")?.dataset.stop; }, true);
    root.addEventListener("focusin", (event) => { lastStop = (event.target as HTMLElement).dataset.stop; });
    // 按住回车不放，不能一路把后面的页都标成「没问题」。
    root.addEventListener("keydown", (event) => { if (event.key === "Enter" && event.repeat) event.preventDefault(); }, true);
  }

  const todo = (): Entry[] => {
    const open = entries.filter(({ page }) => pageNeedsLook(page));
    return [...open.filter(({ page }) => cellOf(page) === "dgr"), ...open.filter(({ page }) => cellOf(page) !== "dgr")];
  };
  const current = (): Entry => entries.find((entry) => entry.key === selected) ?? entries[0];
  const redrawing = ({ file, page }: Entry): boolean =>
    snapshot.rerun.active && snapshot.rerun.relative_path === file.relative_path && snapshot.rerun.page_number === page.page_number;

  function accept(next: PdfPagesSnapshot): void {
    const finished = snapshot.rerun.active && !next.rerun.active;
    snapshot = next;
    entries = next.files.flatMap((file) => file.pages.map((page) => ({ key: pageKey(file, page), file, page })));
    stale = false;
    // 这一页换了一版，照旧版写的改正就不算了；没重画成时版本不变，写的还在。正在重画时的版本是半途的，不看。
    if (!next.rerun.active) for (const { key, page } of entries) if (page.version && drafts.get(key)?.version !== page.version) drafts.delete(key);
    const { active, relative_path, page_number } = next.rerun;
    // 刚结束的一小会儿，后端还说在跑但已经清掉页码。
    if (active && page_number > 0) redrawn = JSON.stringify([relative_path, page_number]);
    window.clearTimeout(timer);
    if (active) timer = window.setTimeout(() => void reload(true), POLL_MS);
    // 批量重新生成由外面自己跟着。
    if (finished && !options.locked?.()) options.onRedrawn?.();
  }

  async function reload(quiet = false): Promise<void> {
    const mine = ++asked;
    try {
      const next = await client.getPdfPages(taskId);
      // 晚到的旧快照不能盖掉后来取的。
      if (closed || mine !== asked) return;
      accept(next);
      render();
    } catch (error) {
      if (closed || mine !== asked) return;
      if (!quiet) showToast({ message: redactedText((error as Error)?.message, t("刷新逐页状态失败。")), error: true });
      // 正在重新生成时接着问，否则界面会一直停在「正在重新生成」。
      window.clearTimeout(timer);
      if (stale || snapshot.rerun.active) timer = window.setTimeout(() => void reload(true), POLL_MS * 5);
    }
  }

  function goTo(key: string): void {
    selected = key;
    doubtId = 0;
    previous = false;
    view.reset();
    shown = "";
  }

  function select(key: string): void {
    goTo(key);
    render();
  }

  /** 从当前页往后找下一处要处理的，到末尾再从头找。 */
  function nextTodo(from: string): Entry | undefined {
    const order = [...todo(), ...entries.filter(({ page }) => !pageNeedsLook(page))];
    const at = order.findIndex((entry) => entry.key === from);
    return [...order.slice(at + 1), ...order.slice(0, Math.max(at, 0))].find(({ page }) => pageNeedsLook(page));
  }

  /** 正在存的那一次：打开输出文件夹前先等它。 */
  let saving: Promise<void> = Promise.resolve();
  function run(action: () => Promise<void>, failed: string, lock = false): Promise<void> {
    if (!busy) saving = save(action, failed, lock);
    return saving;
  }

  async function save(action: () => Promise<void>, failed: string, lock: boolean): Promise<void> {
    busy = true;
    // 从确认框里发起的，这里的按钮要马上锁住；其余由按钮自己转圈。
    if (lock) render();
    try {
      await action();
      stale = true;
    } catch (error) {
      showToast({ message: tx(redactedText((error as Error)?.message, failed)), error: true });
    }
    busy = false;
    if (!closed) {
      // 先按已经存下的画：刷新取不到时，也不停在旧页上。
      render();
      await reload();
    }
    // 等的时候离开了：离开那次通知取到的还是旧结果，再收尾一次；这次没成的，前面标记过的页也要更新。
    else void settleOutput();
  }

  async function mark({ key, file, page }: Entry, checked: boolean): Promise<void> {
    const next = checked ? nextTodo(key) : undefined;
    await run(async () => {
      await client.checkPdfPage(taskId, file.relative_path, page.page_number, checked, page.version ?? "");
      // 等的时候列表可能换成了新取的那份，记在现在这份上。
      (entries.find((entry) => entry.key === key)?.page ?? page).checked = checked;
      touched = true;
      // 等的时候用户自己换了页，就不再替他换。
      if (next && selected === key) goTo(next.key);
    }, t("标记失败。"));
  }

  function confirmRedraw({ key, file, page }: Entry): void {
    askPdfPageRerun(page.page_number, () => {
      void run(async () => {
        await client.rerunPdfPage(taskId, file.relative_path, page.page_number);
        redrawn = key;
        previous = false;
        snapshot.rerun = { active: true, relative_path: file.relative_path, page_number: page.page_number, error: "" };
      }, t("重新生成失败。"), true);
    });
  }

  function addOther(entry: Entry): void {
    editDraft(entry, ({ others }) => { others.push({ find: "", value: "" }); }, `find:${drafts.get(entry.key)?.others.length ?? 0}`);
  }

  async function redrawFixed({ key, file, page }: Entry, ready: PdfPageCorrection[]): Promise<void> {
    await run(async () => {
      await client.rerunPdfPage(taskId, file.relative_path, page.page_number, { corrections: ready, version: page.version ?? "" });
      redrawn = key;
      previous = false;
      snapshot.rerun = { active: true, relative_path: file.relative_path, page_number: page.page_number, error: "" };
    }, t("重新生成失败。"), true);
  }

  function confirmRestore({ file, page }: Entry): void {
    openModal({
      tone: "warn",
      icon: "warn",
      title: t("换回第 {0} 页的上一版？", page.page_number),
      body: [t("该页将换回上一版译文，当前版本将成为新的「上一版」，可随时再次换回。输出文件将重新合成，不调用模型，不产生费用；如已对外发送，请重新发送。")],
      actions: [
        { label: t("取消") },
        {
          label: t("换回上一版"),
          variant: "primary",
          onClick: () => {
            void run(async () => {
              await client.restorePdfPagePrevious(taskId, file.relative_path, page.page_number);
              previous = false;
              // 手上的图和疑点是换回之前的，不能再当成现在的。
              page.version = "";
              page.doubts = [];
              showToast({ message: t("已换回上一版，输出文件已重新合成。") });
              options.onRedrawn?.();
            }, t("换回上一版失败。"), true);
          },
        },
      ],
    });
  }

  // -------------------------------------------------------------------------
  // 画面
  // -------------------------------------------------------------------------

  /** 重画会换掉按钮：焦点还给同一个按钮。它没有了、或换成了别的意思，就停在右栏，不落到主按钮上，
   *  免得再按一次回车把还没看的页标成「没问题」。 */
  function keepFocus(draw: () => void): void {
    const stop = lastStop;
    const held = document.activeElement;
    // 按钮在忙时被锁住，浏览器会先把焦点丢回 body，也算还在这个按钮上。
    const lost = !held || held === document.body || within(held);
    draw();
    if (!stop || !lost || (held !== document.body && held?.isConnected)) return;
    const again = roots.flatMap((root) => [...root.querySelectorAll<HTMLButtonElement | HTMLInputElement>("[data-stop]")]).find((node) => node.dataset.stop === stop && !node.disabled);
    (again ?? side).focus({ preventScroll: true });
    // 正在打字时重画的：光标还在原来的位置。
    if (again?.tagName === "INPUT") again.closest(".rvw-doubt")?.scrollIntoView({ block: "nearest" });
    if (again?.tagName === "INPUT" && held !== document.body && held?.tagName === "INPUT") {
      const { selectionStart, selectionEnd } = held as HTMLInputElement;
      (again as HTMLInputElement).setSelectionRange(selectionStart, selectionEnd);
    }
  }

  const render = (): void => keepFocus(draw);

  function draw(): void {
    if (closed || !entries.length) return;
    const open = todo();
    if (!entries.some((entry) => entry.key === selected)) selected = (open[0] ?? entries[0]).key;
    options.onChange?.(open.length, entries.length);
    renderNoModel();
    renderMap(open);
    renderBody(open);
  }

  /** 没有能用的审核模型：整个任务说一次，不在每一页上重复提醒。 */
  function renderNoModel(): void {
    const count = entries.filter(({ page }) => page.check_state === "no_model").length;
    noModel.hidden = !count;
    if (!count) return;
    const note = el("span");
    note.textContent = t("没有能用的审核模型，{0} 页译文没有审核。设好以后，新任务会自动审核。", fmtNum(count));
    noModel.replaceChildren(note, named(createButton({
      label: t("去设置"), size: "mini", onClick: () => navigate("settings", { page: "models", role: "cleaner" }),
    }), "models"));
  }

  /** 一行页码，要看的在前；「全部页码」展开成整块。 */
  function renderMap(open: Entry[]): void {
    const scroll = map.querySelector(".rvw-cells")?.scrollTop ?? 0;
    const rest = entries.filter((entry) => !open.includes(entry));
    const cells = el("div", "rvw-cells");
    cells.style.setProperty("--digits", String(Math.max(2, ...entries.map(({ page }) => String(page.page_number).length))));
    if (open.length) cells.append(...group(t("要看 {0} 页", fmtNum(open.length)), "todo", open));
    if (rest.length) cells.append(...group(open.length ? t("其余 {0} 页", fmtNum(rest.length)) : t("共 {0} 页", fmtNum(rest.length)), "", rest));
    const more = named(createMenuButton({ label: t("全部页码"), size: "mini", variant: "ghost", onClick: () => {
      allCells = !allCells;
      render();
    } }), "cells");
    more.classList.toggle("open", allCells);
    more.setAttribute("aria-expanded", String(allCells));
    map.classList.toggle("open", allCells);
    const row = el("div", "rvw-map-row");
    row.append(cells, more);
    map.replaceChildren(row);
    if (allCells) {
      const legend = el("div", "pdf-map-legend");
      legend.textContent = [t("红：没有译文　橙：有问题"), snapshot.review_enabled ? t("绿：通过，或你点过「没问题」　灰：未审核") : t("绿：已生成，或你点过「没问题」")].join("　");
      map.append(legend);
      cells.scrollTop = scroll;
    } else keepCellInSight();
  }

  /** 只露出一行时，让眼前这一页的格子在那一行里；放得下就不给「全部页码」。 */
  function keepCellInSight(): void {
    const cells = map.querySelector<HTMLElement>(".rvw-cells");
    if (!cells || allCells) return;
    const cell = cells.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (cell) cells.scrollTop = cell.offsetTop - 4;
    map.classList.toggle("fits", cells.scrollHeight <= cells.clientHeight + 2);
  }

  function group(label: string, extra: string, list: Entry[]): HTMLElement[] {
    const name = el("b", extra);
    name.textContent = label;
    const nodes: HTMLElement[] = [name];
    let lastFile = "";
    for (const entry of list) {
      const { key, file, page } = entry;
      if (snapshot.files.length > 1 && file.relative_path !== lastFile) {
        lastFile = file.relative_path;
        const fileName = el("span", `pdf-map-file ${FIT_CLIP}`);
        fileName.textContent = file.name;
        nodes.push(fileName);
      }
      const cell = el("button", `pdf-cell ${cellKind(entry)}`);
      cell.type = "button";
      cell.dataset.stop = `cell:${key}`;
      cell.textContent = String(page.page_number);
      cell.title = [t("第 {0} 页", page.page_number), chipOf(entry).textContent].join(" · ");
      cell.setAttribute("aria-label", cell.title);
      cell.setAttribute("aria-pressed", String(key === selected));
      cell.addEventListener("click", () => select(key));
      nodes.push(cell);
    }
    return nodes;
  }

  const cellKind = (entry: Entry): string => redrawing(entry) ? "run" : entry.page.checked ? "ok"
    : pageNeedsLook(entry.page) && cellOf(entry.page) !== "dgr" ? "warn" : cellOf(entry.page);
  const failedPage = ({ page }: Entry): boolean => page.status === "failed" || page.placeholder;
  const issueCount = ({ page }: Entry): number => (pageNeedsLook(page) && hasTranslation(page) ? page.doubts?.length ?? 0 : 0);

  function chipOf(entry: Entry): HTMLElement {
    if (redrawing(entry)) return createChip({ label: t("重新生成中"), tone: "tint" });
    if (failedPage(entry) && !entry.page.user_skipped) return createChip({ label: t("翻译失败"), tone: "dgr" });
    const count = issueCount(entry);
    return count ? createChip({ label: t("{0} 处问题", fmtNum(count)), tone: "warn" }) : reviewResultChip(entry.page, stopped, snapshot.review_enabled);
  }

  function renderBar(entry: Entry): void {
    const { page } = entry;
    const title = el("b");
    title.textContent = t("第 {0} 页", page.page_number);
    const route = el("span", `rvw-route ${FIT_CLIP}`);
    // 没有问题时，状态本身写的就是这几个字。
    if (issueCount(entry)) route.textContent = page.inplace_status === "done" ? t("原位替换") : page.word_status === "done" || page.babeldoc_status === "done" ? t("重新排版") : "";
    const words = el("span", "rvw-page-name");
    words.append(title, chipOf(entry), route);
    // 放大按钮不跟着重画：键盘焦点停在上面时不丢。
    if (view.controls.parentElement !== bar) bar.replaceChildren(words, view.controls);
    else bar.firstElementChild?.replaceWith(words);
  }

  function renderBody(open: Entry[]): void {
    const entry = current();
    const noImage = noPageImageReason(entry.page);
    renderBar(entry);
    renderSide(entry, open);
    const { page, key } = entry;
    const now = JSON.stringify([key, page.version, page.checked, page.status, previous, redrawing(entry), busy, snapshot.rerun.active, [...images].map(([kind, image]) => [kind, image.url, image.error])]);
    if (now === shown) return;
    view.controls.hidden = Boolean(noImage);
    if (noImage) {
      releaseImages();
      const empty = el("div", "rvw-plain");
      empty.textContent = noImage;
      panes.replaceChildren(empty);
    } else {
      panes.replaceChildren(buildPane(entry, "source"), buildPane(entry, previous ? "previous" : "translated"));
    }
    shown = now;
    view.fit();
  }

  function renderSide(entry: Entry, open: Entry[]): void {
    const { file, page } = entry;
    const others = open.filter((item) => item !== entry);
    const head = el("div", "rvw-side-head");
    const title = el("b");
    title.textContent = t("第 {0} 页", page.page_number);
    const count = el("span");
    count.textContent = redrawing(entry) ? "" : failedPage(entry) ? t("失败") : issueCount(entry) ? t("{0} 处", fmtNum(issueCount(entry))) : "";
    head.append(title, count);

    const draft = draftOf(entry);
    const foot = buildFoot(entry);
    // 列表没变就不动它：正在打字（输入法正在组字）时，每两秒一次的刷新不能把输入框换掉。
    // 离开期间没重画成的，后端不再记得是哪一页：哪一页都写。
    const failure = (!redrawn || redrawn === entry.key) && !redrawing(entry) ? snapshot.rerun.error : "";
    const now = JSON.stringify([entry.key, page.version, page.checked, page.doubts, canFix(entry), draft && [...draft.doubts.keys()], draft?.others.length,
      redrawing(entry), failure, snapshot.review_enabled, page.status, page.incomplete, others.map((item) => [item.key, chipOf(item).textContent])]);
    const before = side.querySelector(".rvw-doubts");
    if (before && now === listed) {
      side.querySelector(".rvw-side-head")?.replaceWith(head);
      side.querySelector(".rvw-foot")?.replaceWith(foot);
      return;
    }
    const samePage = listed.startsWith(JSON.stringify([entry.key]).slice(0, -1));
    listed = now;

    const list = el("div", "rvw-doubts");
    if (snapshot.files.length > 1) list.append(paragraph(file.name));
    if (failure) {
      list.append(paragraph(t("上次重新生成未成功：{0}", tx(redactedText(failure))), "rvw-error"));
    }
    if (page.checked) list.append(paragraph(t("你看过这一页，点了「没问题」。")));
    const doubts = page.incomplete ? [] : page.doubts ?? [];
    if (page.incomplete) list.append(buildIncomplete(page));
    for (const doubt of doubts) list.append(buildDoubt(entry, doubt));
    draft?.others.forEach((_other, index) => list.append(buildOther(entry, index)));
    if (!page.checked && !page.incomplete) {
      // 疑点已经逐条列在上面，下面只补「没审核」「没读到改正」这类说明
      const note = doubts.length ? checkNoteText(page) : pageNote(page, stopped, snapshot.review_enabled);
      if (note || !doubts.length) list.append(paragraph(note));
    }

    for (const item of others) list.append(buildOtherPage(item));

    const scroll = samePage ? before?.scrollTop ?? 0 : 0;
    side.replaceChildren(head, list, foot);
    list.scrollTop = scroll;
  }

  /** 每一版都没画全的页：审核模型说的缺了什么，和「没放进 PDF」写在一起。 */
  function buildIncomplete(page: PdfPage): HTMLElement {
    const card = el("div", "rvw-doubt error whole");
    const name = el("div", "rvw-doubt-head");
    const mark = el("i");
    mark.textContent = "!";
    const label = el("b");
    label.textContent = t("整页没画完整");
    name.append(mark, label);
    const said = (page.doubts ?? []).filter((doubt) => doubt.kind === "review" && doubt.note).map((doubt) => tx(redactedText(doubt.note)));
    card.append(name, ...said.map((text) => paragraph(text)), paragraph(t("这张图没有放进 PDF。")));
    return card;
  }

  function buildOtherPage(entry: Entry): HTMLElement {
    const row = el("button", "rvw-other");
    row.type = "button";
    row.dataset.stop = `other:${entry.key}`;
    const cell = el("span", `pdf-cell ${cellKind(entry)}`);
    cell.textContent = String(entry.page.page_number);
    const label = el("span", FIT_CLIP);
    label.textContent = [snapshot.files.length > 1 ? entry.file.name : "", chipOf(entry).textContent].filter(Boolean).join(" · ");
    const arrow = el("em");
    arrow.textContent = "›";
    row.append(cell, label, arrow);
    row.addEventListener("click", () => select(entry.key));
    return row;
  }

  function paragraph(text: string, extra = ""): HTMLElement {
    const node = el("p", `rvw-note ${extra}`.trim());
    node.textContent = text;
    return node;
  }

  const canRedraw = ({ file, page }: Entry): boolean => !page.skipped_oversize && !pageIsUnfinished(page) && fileProducedOutput(file);
  const canFix = (entry: Entry): boolean => canRedraw(entry) && hasTranslation(entry.page) && !redrawing(entry) && Boolean(entry.page.version);
  const draftOf = (entry: Entry): Draft | undefined => (canFix(entry) ? drafts.get(entry.key) : undefined);

  function editDraft(entry: Entry, change: (draft: Draft) => void, stop: string): void {
    const draft = drafts.get(entry.key) ?? { version: entry.page.version ?? "", doubts: new Map(), others: [] };
    change(draft);
    if (draft.doubts.size || draft.others.length) drafts.set(entry.key, draft);
    else drafts.delete(entry.key);
    lastStop = stop;
    render();
  }

  /** 写完整了、可以交给图像模型的几处。 */
  function corrections({ page }: Entry, { doubts, others }: Draft): PdfPageCorrection[] {
    const shownNow = (id: number): string => page.doubts?.find((doubt) => doubt.id === id)?.printed.trim() ?? "";
    // 和现在的译文一样的不算改正。
    return [
      ...[...doubts].map(([doubt, value]) => ({ doubt, value: value.trim() })).filter(({ doubt, value }) => value !== shownNow(doubt)),
      ...others.map(({ find, value }) => ({ find: find.trim(), value: value.trim() })).filter(({ find, value }) => find && find !== value),
    ].filter(({ value }) => value);
  }

  function inputRow(label: string, value: string, stop: string, onInput: (value: string) => void, undo?: HTMLElement): HTMLElement {
    const row = el("label", "rvw-value rvw-edit");
    const tag = el("span");
    tag.textContent = label;
    const input = el("input");
    input.type = "text";
    input.value = value;
    input.maxLength = 500;
    input.dataset.stop = stop;
    input.addEventListener("input", () => {
      onInput(input.value);
      side.querySelector(".rvw-foot")?.replaceWith(buildFoot(current()));
    });
    row.append(tag, input);
    if (undo) row.append(undo);
    return row;
  }

  function buildOther(entry: Entry, index: number): HTMLElement {
    const other = draftOf(entry)?.others[index] ?? { find: "", value: "" };
    const card = el("div", "rvw-doubt fix");
    const undo = named(createButton({ label: t("不改"), size: "mini", onClick: () => editDraft(entry, ({ others }) => { others.splice(index, 1); }, t("改别的地方")) }), `drop:${index}`);
    card.append(
      inputRow(t("译文"), other.find, `find:${index}`, (value) => { other.find = value; }),
      inputRow(t("改成"), other.value, `other:${index}`, (value) => { other.value = value; }, undo),
    );
    return card;
  }

  function buildDoubt(entry: Entry, doubt: PdfPageDoubt): HTMLElement {
    const draft = draftOf(entry);
    const fixing = draft?.doubts.has(doubt.id);
    const card = el("div", `rvw-doubt ${doubt.severity}${doubt.id === doubtId ? " on" : ""}${fixing ? " fix" : ""}`);
    const name = el("button", "rvw-doubt-head");
    name.type = "button";
    name.dataset.stop = `doubt:${doubt.id}`;
    const number = el("i");
    number.textContent = String(doubt.id);
    const label = el("b");
    label.textContent = doubtTitle(doubt);
    name.append(number, label);
    const top = el("div", "rvw-doubt-top");
    top.append(name);
    card.append(top);
    for (const [side, value] of [[t("原文"), doubt.source], [t("译文"), doubt.printed]] as const) {
      if (!shownValue(doubt, value)) continue;
      const row = el("div", "rvw-value");
      const tag = el("span");
      tag.textContent = side;
      const content = el("div");
      content.textContent = shownValue(doubt, value);
      row.append(tag, content);
      card.append(row);
    }
    if (fixing) {
      const undo = named(createButton({ label: t("不改"), size: "mini", onClick: () => editDraft(entry, ({ doubts }) => { doubts.delete(doubt.id); }, `fix:${doubt.id}`) }), `keep:${doubt.id}`);
      card.append(inputRow(t("改成"), draft?.doubts.get(doubt.id) ?? "", `value:${doubt.id}`, (value) => { draft?.doubts.set(doubt.id, value); }, undo));
    } else if (canFix(entry) && canCorrect(doubt)) {
      const fix = named(createButton({
        label: t("改正"),
        size: "mini",
        onClick: () => editDraft(entry, ({ doubts }) => { doubts.set(doubt.id, firstGuess(doubt)); }, `value:${doubt.id}`),
      }), `fix:${doubt.id}`);
      top.append(fix);
    }
    if (doubt.note) card.append(paragraph(tx(redactedText(doubt.note))));
    // 审核意见按模型抄下的字去找位置；找不到就不画框，免得框错地方。
    if (doubt.kind === "review" && !doubt.source_box && !doubt.box) card.append(paragraph(t("没找到准确位置，图上没有画框。")));
    card.addEventListener("click", () => {
      doubtId = doubt.id;
      for (const node of roots.flatMap((root) => [...root.querySelectorAll<HTMLElement>(".rvw-doubt, .rvw-box")])) node.classList.remove("on");
      card.classList.add("on");
      for (const node of panes.querySelectorAll<HTMLElement>(`.rvw-box[data-id="${doubt.id}"]`)) node.classList.add("on");
      view.reveal(doubt.id);
    });
    return card;
  }

  function showReason(page: PdfPage): void {
    openModal({
      tone: "warn",
      icon: "warn",
      title: t("第 {0} 页为什么失败", page.page_number),
      body: [...new Set([tx(redactedText(page.error)), pageNote(page, false, snapshot.review_enabled), page.attempts ? t("一共画了 {0} 次。", fmtNum(page.attempts)) : ""])].filter(Boolean),
      actions: [{ label: t("关闭"), variant: "primary" }],
    });
  }

  function buildFoot(entry: Entry): HTMLElement {
    const { file, page } = entry;
    const foot = el("div", "rvw-foot");
    const next = nextTodo(entry.key);
    const held = options.locked?.() ?? "";
    const locked = busy || snapshot.rerun.active || Boolean(held);
    const markable = snapshot.check_actionable !== false;
    const wait = held ? held : snapshot.rerun.active ? t("有页面正在重新生成，请待完成后再操作其他页面。") : "";
    const main = (label: string, onClick: () => unknown, disabled = false, title = ""): void => {
      foot.append(named(createBusyButton({ label, busyLabel: label, variant: "primary", disabled, title, onClick }), label));
    };
    const extra = (label: string, onClick: () => unknown, disabled = false, title = ""): void => {
      foot.append(named(createBusyButton({ label, busyLabel: label, disabled, title, onClick }), label));
    };
    const redrawReason = wait || (snapshot.rerun_actionable ? "" : t("该任务的逐页记录已清理，无法再重新生成单页。"));
    const lookingBack = previous ? t("现在看的是上一版，请先切回当前版。") : "";
    const draft = draftOf(entry);
    if (draft) {
      const ready = corrections(entry, draft);
      foot.append(paragraph(t("只重画这一页，请图像模型画 1 张图。旧的一版留着，可以换回。")));
      main(ready.length ? t("按 {0} 处改正重画这一页", fmtNum(ready.length)) : t("写好改成什么，再重画这一页"), () => redrawFixed(entry, ready),
        locked || previous || !ready.length || !snapshot.rerun_actionable, wait || lookingBack || redrawReason);
      extra(t("改别的地方"), () => addOther(entry), locked, wait);
      extra(t("取消改正"), () => editDraft(entry, ({ doubts, others }) => { doubts.clear(); others.length = 0; }, t("改别的地方")));
      return foot;
    }
    const needsLook = pageNeedsLook(page);
    const redrawFirst = needsLook && !hasTranslation(page) && canRedraw(entry);

    if (redrawFirst) main(t("重新生成这一页"), () => confirmRedraw(entry), locked || !snapshot.rerun_actionable, redrawReason);
    else if (needsLook && hasTranslation(page)) {
      main(next ? t("没问题，看下一页") : t("没问题"), () => mark(entry, true), locked || !markable || previous,
        wait || lookingBack || (markable ? "" : t("该任务的逐页记录已清理，只能查看，不能标记。")));
    } else if (next) main(t("看下一处要处理的页"), () => select(next.key));
    else main(options.finish.label, options.finish.run);

    if (redrawFirst && next) extra(t("先看下一页"), () => select(next.key));
    if (failedPage(entry) && page.error) extra(t("查看原因"), () => showReason(page));
    if (canRedraw(entry) && !redrawFirst) extra(t("重新生成"), () => confirmRedraw(entry), locked || !snapshot.rerun_actionable, redrawReason);
    const editable = texts?.available && shouldShowPdfPageEditButton({
      terminal: snapshot.terminal, file, page, reviewSummary: texts,
      editablePageNumbers: resolveEditablePagesForFile(texts, file, snapshot.files),
    });
    if (editable) extra(t("改文字"), () => options.editText(file, page), locked, wait);
    if (editable && next && needsLook) extra(t("看下一页"), () => select(next.key));
    if (canFix(entry)) extra(t("改别的地方"), () => addOther(entry), locked || !snapshot.rerun_actionable, redrawReason);
    if (page.checked) extra(t("撤回「没问题」"), () => mark(entry, false), locked || !markable, wait);
    return foot;
  }

  // -------------------------------------------------------------------------
  // 页图：要带鉴权头，先取成 blob。只留眼前这一页的，换页、换版本就放掉。
  // -------------------------------------------------------------------------

  let images = new Map<string, { url: string; error: string }>();
  let imagesOf = "";

  function releaseImages(): void {
    for (const image of images.values()) if (image.url) URL.revokeObjectURL(image.url);
    images = new Map();
    imagesOf = "";
  }

  function loadImage({ key, file, page }: Entry, kind: Pane): { url: string; error: string } {
    const owner = `${key}:${page.version ?? page.attempts}`;
    if (imagesOf !== owner) releaseImages();
    imagesOf = owner;
    const known = images.get(kind);
    if (known) return known;
    const image = { url: "", error: "" };
    const mine = images;
    mine.set(kind, image);
    void (async () => {
      try {
        const url = URL.createObjectURL(await client.getPdfPageImage(taskId, file.relative_path, page.page_number, kind));
        if (closed || images !== mine) {
          URL.revokeObjectURL(url);
          return;
        }
        image.url = url;
      } catch (error) {
        image.error = redactedText((error as Error)?.message, t("图片加载失败"));
      }
      if (!closed && images === mine) keepFocus(() => renderBody(todo()));
    })();
    return image;
  }

  function buildPane(entry: Entry, kind: Pane): HTMLElement {
    const { page } = entry;
    const place: PageSide = kind === "source" ? "source" : "translated";
    const pane = el("div", "rvw-pane");
    const top = el("div", "rvw-pane-head");
    const label = el("span");
    label.textContent = kind === "source" ? t("原文") : t("译文");
    top.append(label);
    if (kind !== "source" && page.has_previous_image && !redrawing(entry)) {
      const versions = createSegmented({
        options: [{ value: "translated", label: t("当前版") }, { value: "previous", label: t("上一版") }],
        value: kind,
        ariaLabel: t("译文"),
        motionKey: "rvw-version",
        onChange: (value) => {
          keepFocus(() => {
            previous = value === "previous";
            renderBody(todo());
          });
        },
      });
      versions.querySelectorAll("button").forEach((button, index) => named(button, `version:${index}`));
      top.append(versions);
      if (previous) {
        top.append(named(createButton({ label: busy ? t("换回中…") : t("换回上一版"), size: "mini", disabled: busy || snapshot.rerun.active, onClick: () => confirmRestore(entry) }), "restore"));
      }
    }
    if (kind === "translated" && page.nearest_page) {
      const note = el("span", FIT_CLIP);
      note.textContent = note.title = t("重新排版后页数变了，这里是位置最近的一页。");
      top.append(note);
    }
    pane.append(top);
    const empty = (...nodes: Node[]): HTMLElement => {
      const box = el("div", "rvw-empty");
      box.append(...nodes);
      pane.append(view.frame(place, box));
      return pane;
    };
    if (kind === "translated" && page.placeholder && !redrawing(entry)) {
      const title = el("b");
      title.textContent = t("这一页没有译文");
      return empty(title, paragraph(page.incomplete ? t("画出来的图不完整，已经不用。PDF 里这一页先放原文，并写明「未翻译」。") : pageNote(page, false, snapshot.review_enabled)));
    }
    const has = kind === "source" ? page.has_source_image : kind === "previous" || page.has_translated_image;
    const waiting = kind !== "source" && redrawing(entry);
    const image = has && !waiting ? loadImage(entry, kind) : undefined;
    if (!image?.url) {
      return empty(document.createTextNode( waiting ? t("正在重新生成该页")
        : !has ? (kind === "source" ? t("该页尚无原文页图") : t("该页尚无译文页图"))
        : image?.error || t("加载中…")));
    }
    const stage = el("div", "pgv-stage");
    const picture = el("img");
    picture.draggable = false;
    picture.alt = [label.textContent, t("第 {0} 页", page.page_number)].join(" · ");
    picture.addEventListener("load", () => {
      // 疑点说的是当前版；看上一版时两边都不画框。
      if (!previous) addBoxes(stage, picture, page, kind);
      view.fit();
    });
    picture.src = image.url;
    stage.append(picture);
    stage.tabIndex = 0;
    stage.setAttribute("role", "button");
    stage.setAttribute("aria-label", t("放大"));
    named(stage, `picture:${kind}`);
    pane.append(view.frame(place, stage));
    return pane;
  }

  function addBoxes(stage: HTMLElement, picture: HTMLImageElement, page: PdfPage, kind: Pane): void {
    // 现转的页图（原位替换）大小会变，框按量它的那张图的大小算比例。
    const [wide, high] = page.box_space ?? [picture.naturalWidth, picture.naturalHeight];
    for (const doubt of page.doubts ?? []) {
      const box = kind === "source" ? doubt.source_box : doubt.box;
      if (!box || !picture.naturalWidth) continue;
      const [left, top, right, bottom] = box;
      const mark = el("i", `rvw-box ${doubt.severity}${doubt.id === doubtId ? " on" : ""}${page.checked ? " seen" : ""}`);
      mark.dataset.id = String(doubt.id);
      mark.style.left = `${(left / wide) * 100}%`;
      mark.style.top = `${(top / high) * 100}%`;
      mark.style.width = `${((right - left) / wide) * 100}%`;
      mark.style.height = `${((bottom - top) / high) * 100}%`;
      const number = el("u");
      number.textContent = String(doubt.id);
      mark.append(number);
      stage.append(mark);
    }
  }

  // -------------------------------------------------------------------------

  function close(): void {
    if (closed) return;
    closed = true;
    if (!drafts.size) pageCorrectionDrafts.delete(taskId);
    window.clearTimeout(timer);
    resized?.disconnect();
    releaseImages();
    stopListening();
    // 还有请求没回来时，等它回来再收尾（见 run）；外面先照现在的刷新一次。
    if (busy) notifyReviewRewriteComplete(taskId);
    else void settleOutput();
  }

  /** 有页在重画、在写回文字时等它结束：它只管自己那一份文件，也可能没成。又打开了就不等了。 */
  async function whenIdle(): Promise<PdfPagesSnapshot | null> {
    let missed = 0;
    while (opened.get(taskId) === turn) {
      try {
        const now = await client.getPdfPages(taskId);
        // 批量重新生成的两页之间也算没空：这时更新会让下一页发不出去。
        if (!now.rerun.active && !options.locked?.()) return opened.get(taskId) === turn ? now : null;
        missed = 0;
      } catch (error) {
        missed += 1;
        if (missed >= 5) throw error;
      }
      await new Promise((resolve) => window.setTimeout(resolve, POLL_MS));
    }
    return null;
  }

  /** 离开以后：输出文件里附的复核页跟上标记，外面的计数、报告、逐页表也刷新，和改完文字写回后是同一条路。 */
  async function settleOutput(): Promise<void> {
    notifyReviewRewriteComplete(taskId);
    if (!touched && !snapshot.files.some((file) => file.review_pages_out_of_step)) return;
    try {
      const now = await whenIdle();
      if (!now) return;
      const behind = now.files.filter((file) => file.review_pages_out_of_step);
      let changed = false;
      let failed: unknown;
      for (const file of behind) {
        try {
          changed = (await client.syncPdfReviewPages(taskId, file.relative_path)).changed || changed;
        } catch (error) {
          failed ??= error;
        }
      }
      if (changed) notifyReviewRewriteComplete(taskId);
      if (failed) throw failed;
      if (changed) showToast({ message: t("输出文件里附的复核页已更新。") });
    } catch (error) {
      const message = tx(redactedText((error as Error)?.message, t("输出文件里附的复核页没有更新。")));
      // 这次打开软件后已经说过的原因，只是打开看看再离开时不重复提示。
      const reason = JSON.stringify([taskId, message]);
      if (touched || !toldReasons.has(reason)) showToast({ message, error: true });
      toldReasons.add(reason);
    }
  }

  const stopListening = onReviewRewriteComplete((id) => {
    if (!closed && id === taskId) void reload(true);
  });
  const resized = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => {
    view.fit();
    keepCellInSight();
  });
  resized?.observe(panes);
  accept(first);
  render();
  void client.getReviewEditSummary(taskId).then((summary) => {
    texts = summary;
    if (!closed) keepFocus(() => renderSide(current(), todo()));
  }, () => {
    // 取不到就不给「改文字」，其余照常。
  });
  function refresh(): void {
    if (closed) return;
    render();
    void reload(true);
  }

  let settling: Promise<void> | null = null;
  async function settle(): Promise<void> {
    if (busy) await saving;
    // 正在更新的那一次可能没赶上刚存的标记：等它完，再看一遍。
    while (settling) await settling;
    // 批量重新生成也在改同一份文件：等它结束、离开时再更新。
    if (closed || options.locked?.() || (!touched && !snapshot.files.some((file) => file.review_pages_out_of_step))) return;
    settling = settleOutput().finally(() => { settling = null; });
    return settling;
  }
  return { main, side, snapshot: () => snapshot, refresh, settle, close };
}

/** 任务记录里的复核：盖住列表和详情，上面一条是「返回任务」。返回关掉它的办法。 */
export function openPdfReviewPage(
  host: HTMLElement, options: Omit<PdfReviewOptions, "finish" | "onChange"> & { title: string; actions: HTMLElement[]; onClose: () => void }, first: PdfPagesSnapshot,
): () => void {
  const page = el("div", "rvw-page");
  const head = el("div", "rvw-head");
  const name = el("b", FIT_CLIP);
  name.textContent = name.title = options.title;
  const state = el("span");
  let review: PdfReview | null = null;
  const close = (): void => {
    if (!review) return;
    review.close();
    review = null;
    page.remove();
    host.classList.remove("reviewing");
    options.onClose();
  };
  const back = createButton({ label: ["‹", t("返回任务")].join(" "), size: "mini", variant: "ghost", onClick: close });
  const actions = el("span", "rvw-head-actions");
  actions.append(...options.actions);
  head.append(back, name, state, actions);
  review = createPdfReview({
    ...options,
    finish: { label: t("返回任务"), run: close },
    onChange: (todo) => state.replaceChildren(createChip(todo ? { label: t("{0} 页要看", fmtNum(todo)), tone: "warn" } : { label: t("都看完了"), tone: "ok" })),
  }, first);
  review.main.prepend(head);
  page.append(review.main, review.side);
  host.classList.add("reviewing");
  host.append(page);
  review.side.focus({ preventScroll: true });
  return close;
}
