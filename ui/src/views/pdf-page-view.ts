// 原文、译文两页并排看（样子 maple 2026-12-28 按样图定）：整页放进框里，能放大、拖动；「左右同步」开着时两边一起动。
//
// 位置记成「框中间对着页面的哪一处」（0 到 1），两张图大小不一样时看的也是同一处。页图和疑点框由调用方放进来。

import { createButton, createSwitch } from "../components";
import { fmtNum, t } from "../i18n";
import { el } from "./workspace-util";

export type PageSide = "source" | "translated";
type Spot = { zoom: number; x: number; y: number };

const STEPS = [1, 1.25, 1.5, 2, 2.5, 3, 4, 6];
const MAX = STEPS[STEPS.length - 1];
/** 点一下页面放大到这么多。 */
const CLICK_ZOOM = 2.5;
const PADDING = 12;

export interface PageView {
  /** 右上角的 − 100% + 整页 和「左右同步」。 */
  controls: HTMLElement;
  /** 把一张页图放进框里；图读出来以后调 fit。 */
  frame(side: PageSide, stage: HTMLElement): HTMLElement;
  /** 按框现在的大小重新摆好。 */
  fit(): void;
  /** 放大着时，把这处疑点移到框中间。 */
  reveal(id: number): void;
  /** 换了一页：回到整页。 */
  reset(): void;
}

export function createPageView(): PageView {
  const frames: Partial<Record<PageSide, HTMLElement>> = {};
  const spots: Record<PageSide, Spot> = { source: { zoom: 1, x: 0.5, y: 0.5 }, translated: { zoom: 1, x: 0.5, y: 0.5 } };
  /** 刚由这里滚到的位置：它带来的滚动事件不当成用户在滚。 */
  const placed = new WeakMap<HTMLElement, [number, number]>();
  let together = true;
  let last: PageSide = "translated";

  const other = (side: PageSide): PageSide => (side === "source" ? "translated" : "source");
  const stageOf = (side: PageSide): HTMLElement | null => (frames[side]?.firstElementChild as HTMLElement | null) ?? null;

  const controls = el("div", "pgv-controls");
  const percent = el("span", "pgv-percent");
  percent.setAttribute("aria-live", "polite");
  const step = (direction: 1 | -1): void => {
    const now = spots[last].zoom;
    const next = direction > 0 ? STEPS.find((value) => value > now + 0.01) : [...STEPS].reverse().find((value) => value < now - 0.01);
    if (next) zoomBoth(next);
  };
  const zoomOut = createButton({ label: "−", size: "mini", title: t("缩小"), onClick: () => step(-1) });
  const zoomIn = createButton({ label: "+", size: "mini", title: t("放大"), onClick: () => step(1) });
  zoomOut.setAttribute("aria-label", t("缩小"));
  zoomIn.setAttribute("aria-label", t("放大"));
  const whole = createButton({ label: t("整页"), size: "mini", onClick: () => zoomBoth(1) });
  const link = el("label", "pgv-link");
  const toggle = createSwitch({ checked: true, onChange: (on) => {
    together = on;
    if (on) follow(last);
    place(other(last));
  } });
  toggle.setAttribute("aria-label", t("左右同步"));
  link.append(t("左右同步"), toggle);
  controls.append(zoomOut, percent, zoomIn, whole, link);

  function follow(side: PageSide): void {
    if (together) spots[other(side)] = { ...spots[side] };
  }

  function place(side: PageSide): void {
    const frame = frames[side];
    const stage = stageOf(side);
    const picture = stage?.querySelector("img");
    if (!frame || !stage || !picture?.naturalWidth) return;
    const { zoom, x, y } = spots[side];
    // 滚动条出来以后框会变窄，按没有滚动条时的大小算，放大缩小才不来回跳。
    const scale = Math.min((frame.offsetWidth - PADDING * 2) / picture.naturalWidth, (frame.offsetHeight - PADDING * 2) / picture.naturalHeight);
    frame.classList.toggle("zoomed", zoom > 1);
    stage.style.width = `${Math.max(1, Math.floor(picture.naturalWidth * scale * zoom))}px`;
    stage.classList.toggle("small", stage.offsetWidth < 360);
    stage.style.visibility = "visible";
    frame.scrollLeft = stage.offsetLeft + x * stage.offsetWidth - frame.clientWidth / 2;
    frame.scrollTop = stage.offsetTop + y * stage.offsetHeight - frame.clientHeight / 2;
    placed.set(frame, [frame.scrollLeft, frame.scrollTop]);
  }

  function fit(): void {
    place("source");
    place("translated");
    percent.textContent = `${fmtNum(Math.round(spots[last].zoom * 100))}%`;
    zoomOut.disabled = whole.disabled = spots.source.zoom <= 1 && spots.translated.zoom <= 1;
    zoomIn.disabled = spots[last].zoom >= MAX;
  }

  function zoomBoth(zoom: number): void {
    for (const spot of Object.values(spots)) {
      spot.zoom = zoom;
      if (zoom <= 1) spot.x = spot.y = 0.5;
    }
    fit();
  }

  /** 以屏幕上的这一点为准放大缩小，它对着的地方不动。 */
  function zoomAt(side: PageSide, wanted: number, clientX: number, clientY: number): void {
    const frame = frames[side];
    const stage = stageOf(side);
    if (!frame || !stage) return;
    const zoom = Math.min(MAX, Math.max(1, wanted));
    const page = stage.getBoundingClientRect();
    if (!page.width || !page.height) return;
    const view = frame.getBoundingClientRect();
    const grow = zoom / spots[side].zoom;
    const x = (clientX - page.left) / page.width - (clientX - view.left - view.width / 2) / (page.width * grow);
    const y = (clientY - page.top) / page.height - (clientY - view.top - view.height / 2) / (page.height * grow);
    last = side;
    spots[side] = zoom <= 1 ? { zoom: 1, x: 0.5, y: 0.5 } : { zoom, x: Math.min(1, Math.max(0, x)), y: Math.min(1, Math.max(0, y)) };
    follow(side);
    fit();
  }

  function scrolled(side: PageSide): void {
    const frame = frames[side];
    const stage = stageOf(side);
    if (!frame || !stage?.offsetWidth || spots[side].zoom <= 1) return;
    const known = placed.get(frame);
    if (known && Math.abs(known[0] - frame.scrollLeft) < 2 && Math.abs(known[1] - frame.scrollTop) < 2) return;
    placed.set(frame, [frame.scrollLeft, frame.scrollTop]);
    last = side;
    spots[side].x = (frame.scrollLeft + frame.clientWidth / 2 - stage.offsetLeft) / stage.offsetWidth;
    spots[side].y = (frame.scrollTop + frame.clientHeight / 2 - stage.offsetTop) / stage.offsetHeight;
    if (!together) return;
    follow(side);
    place(other(side));
  }

  function listen(side: PageSide, frame: HTMLElement, stage: HTMLElement): void {
    let from: { x: number; y: number; left: number; top: number } | null = null;
    let dragged = false;
    stage.addEventListener("pointerdown", (event) => {
      dragged = false;
      if (event.button !== 0 || spots[side].zoom <= 1) return;
      from = { x: event.clientX, y: event.clientY, left: frame.scrollLeft, top: frame.scrollTop };
      stage.setPointerCapture(event.pointerId);
    });
    stage.addEventListener("pointermove", (event) => {
      if (!from) return;
      const [dx, dy] = [event.clientX - from.x, event.clientY - from.y];
      if (Math.abs(dx) + Math.abs(dy) > 3) dragged = true;
      if (!dragged) return;
      frame.classList.add("dragging");
      frame.scrollLeft = from.left - dx;
      frame.scrollTop = from.top - dy;
    });
    const release = (): void => {
      from = null;
      frame.classList.remove("dragging");
    };
    stage.addEventListener("pointerup", release);
    stage.addEventListener("pointercancel", release);
    stage.addEventListener("click", (event) => {
      if (dragged || spots[side].zoom > 1) return;
      zoomAt(side, CLICK_ZOOM, event.clientX, event.clientY);
    });
    stage.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      if (event.repeat) return;
      const { left, top, width } = stage.getBoundingClientRect();
      zoomAt(side, spots[side].zoom > 1 ? 1 : CLICK_ZOOM, left + width / 2, top);
    });
    frame.addEventListener("scroll", () => scrolled(side), { passive: true });
    // 触控板双指张合：Windows 是按着 Ctrl 的滚轮，Mac（WebKit）另有一组手势事件。
    frame.addEventListener("wheel", (event) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      zoomAt(side, spots[side].zoom * Math.exp(-Math.max(-50, Math.min(50, event.deltaY)) * 0.01), event.clientX, event.clientY);
    }, { passive: false });
    let begun = 1;
    type Pinch = Event & { scale: number; clientX: number; clientY: number };
    frame.addEventListener("gesturestart", (event) => {
      event.preventDefault();
      begun = spots[side].zoom;
    });
    frame.addEventListener("gesturechange", (event) => {
      event.preventDefault();
      const { scale, clientX, clientY } = event as Pinch;
      zoomAt(side, begun * scale, clientX, clientY);
    });
  }

  return {
    controls,
    frame(side, stage) {
      const frame = el("div", "pgv-frame");
      frame.append(stage);
      frames[side] = frame;
      if (stage.querySelector("img")) listen(side, frame, stage);
      return frame;
    },
    fit,
    reveal(id) {
      if (spots[last].zoom <= 1) return;
      let shared: Spot | null = null;
      const missing: PageSide[] = [];
      for (const side of ["source", "translated"] as const) {
        const stage = stageOf(side);
        const box = stage?.querySelector<HTMLElement>(`[data-id="${id}"]`);
        if (!stage?.offsetWidth || !box) {
          missing.push(side);
          continue;
        }
        spots[side].x = (box.offsetLeft + box.offsetWidth / 2) / stage.offsetWidth;
        spots[side].y = (box.offsetTop + box.offsetHeight / 2) / stage.offsetHeight;
        shared = spots[side];
      }
      if (shared && together) for (const side of missing) spots[side] = { ...shared };
      fit();
    },
    reset() {
      for (const side of ["source", "translated"] as const) {
        delete frames[side];
        spots[side] = { zoom: 1, x: 0.5, y: 0.5 };
      }
      last = "translated";
      fit();
    },
  };
}
