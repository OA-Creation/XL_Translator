// PDF 扫描页数字确认面板、原文放大和双栏定位，按页保存逐处选择。
import { ApiError, type ApiClient, type PdfPage, type PdfPagesSnapshot } from "../api-client";
import { createBusyButton, createButton, showToast } from "../components";
import { t, tx } from "../i18n";
import { el, redactedText } from "./workspace-util";
import "./workspace-pdf-numbers.css";

type Box = [number, number, number, number];
type Reading = {
  id: number;
  current: string;
  unresolved?: boolean;
  alternatives: string[];
  box: Box;
  translated_box?: Box;
  unverified?: boolean;
  choice: { kind: "pick" | "typed" | "unsure"; value: string } | null;
};
type Numbers = {
  file: string;
  page: number;
  items: Reading[];
  pending: number;
  unsure: number;
  confirmed: boolean;
  /** 用户对照译文图核对过没能自动核对的数字。这一页一变就作废。 */
  checked?: boolean;
  image?: string;
  /** 确认过的数字现在到哪一步：正在重画、没重画成、还没写进译文、写进去了但没核对上。 */
  redraw_state?: "" | "redrawing" | "failed" | "not_applied" | "unverified";
  redraw_error?: string;
  /** 这一页的新图已经生成过并存着，再试不用重新生成。 */
  redraw_saved?: boolean;
  /** 软件重开过，这次任务已不能单独重画一页。 */
  redraw_unavailable?: boolean;
};

export const numberNotices = new WeakMap<PdfPagesSnapshot, string>();
const pages = new WeakMap<PdfPage, Numbers>();
/** 每一页最后一次保存的结果和时间。比它早发出的列表请求可能晚到，不能拿来盖掉刚选的。 */
const saves = new Map<string, { at: number; entry: Numbers }>();
const saveKey = (id: string, entry: Numbers) => JSON.stringify([id, entry.file, entry.page]);
const endpoint = (id: string) => `/api/tasks/${id}/pdf-pages/numbers`;

/** 返回 false：这次没取到，而上一份里有正在重画的页，要过一会儿再取一次才知道结果。 */
export async function loadNumbers(client: ApiClient, id: string, snapshot: PdfPagesSnapshot, previous?: PdfPagesSnapshot | null) {
  if (!snapshot.terminal) return true;
  const since = performance.now();
  const files = new Map(snapshot.files.map(file => [file.relative_path, new Map(file.pages.map(p => [p.page_number, p]))]));
  try {
    const data = await client.request<{ enabled: boolean; pages: Numbers[]; recovery?: string[] }>(endpoint(id));
    if (!data.enabled) return true;
    if (data.recovery?.length) numberNotices.set(snapshot, data.recovery.map(note => tx(note)).join(" "));
    for (const entry of data.pages) {
      const page = files.get(entry.file)?.get(entry.page);
      if (!page || !entry.items.length) continue;
      const saved = saves.get(saveKey(id, entry));
      pages.set(page, saved && since < saved.at ? saved.entry : entry);
    }
    return true;
  } catch (error) {
    // Older sidecars can still display the regular comparison.
    if (error instanceof ApiError && error.status === 404) return true;
    numberNotices.set(snapshot, redactedText((error as Error).message, t("数字确认记录暂时无法读写，请稍后重试。")));
    let waiting = false;
    for (const file of previous?.files ?? []) for (const old of file.pages) {
      const entry = pages.get(old);
      const page = files.get(file.relative_path)?.get(old.page_number);
      if (!entry || !page) continue;
      pages.set(page, entry);
      waiting ||= entry.redraw_state === "redrawing";
    }
    return !waiting;
  }
}

export function hasNumbers(page: PdfPage) {
  return pages.has(page);
}

/** 重画后没能自动核对的处。「暂不确定」另外计数，不算在内。 */
function unverified(entry: Numbers) {
  return entry.items.filter(notVerified);
}

function notVerified(item: Reading) {
  return !!item.unverified && item.choice?.kind !== "unsure";
}

/** 用户核对过没能自动核对的数字。「建议复核」是自动检查的结论，和任务小结的页数对应，仍然保留。 */
export function numbersChecked(page: PdfPage) {
  const entry = pages.get(page);
  return !!entry?.checked && !entry.unsure;
}

export function numberBadge(page: PdfPage) {
  const entry = pages.get(page);
  if (!entry) return "";
  const count = entry.pending + entry.unsure;
  if (entry.redraw_state === "redrawing") return "";
  if (entry.redraw_state === "failed") return t("数字没写进译文");
  if (entry.redraw_state === "not_applied") return t("数字改动待写入");
  const unchecked = entry.checked ? 0 : unverified(entry).length;
  if (!count && unchecked) return t("数字没核验 {0} 处", unchecked);
  return count ? t("数字待确认 {0} 处", count) : entry.confirmed ? "" : t("待确认本页");
}

function line(...children: (Node | string)[]) {
  const row = el("div", "scan-line");
  row.append(...children);
  return row;
}

export function numberPanel(page: PdfPage, id: string, client: () => Promise<ApiClient>,
  updated: (entry: Numbers) => PdfPage | undefined, reload: () => void) {
  const initial = pages.get(page);
  if (!initial) return;
  let data: Numbers = initial;
  const first = data.items.findIndex(i => !i.choice);
  let index = first >= 0 ? first : Math.max(0, data.items.findIndex(i => i.choice?.kind === "unsure"));
  let zoom = 300;
  let busy = false;
  const panel = el("aside", "scan-panel");
  const summary = el("div", "scan-summary");
  summary.setAttribute("aria-live", "polite");
  const crop = el("div", "scan-crop");
  const layers = new Map<boolean, HTMLElement>();
  const images = new Map<boolean, HTMLImageElement>();
  let sourceImage: HTMLImageElement | undefined;
  let modal: HTMLElement;
  let confirm: HTMLButtonElement;
  const focus = () => {
    if (document.activeElement === document.body || modal.contains(document.activeElement)) modal.focus();
  };
  function move(next: number) {
    if (busy) return;
    index = (next + data.items.length) % data.items.length;
    paint();
    modal.focus();
  }

  // The image uses object-fit: contain. An SVG with the same intrinsic ratio
  // gets exactly the same letterboxing, even after the window is resized.
  function image(img: HTMLImageElement, source: boolean) {
    images.set(source, img);
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", `0 0 ${img.naturalWidth} ${img.naturalHeight}`);
    img.after(svg);
    const layer = el("div", "scan-layer");
    const foreign = document.createElementNS(svg.namespaceURI, "foreignObject");
    foreign.setAttribute("width", "100%");
    foreign.setAttribute("height", "100%");
    svg.append(foreign);
    foreign.append(layer);
    layers.set(source, layer);
    data.items.forEach((item, i) => {
      const [x, y, r, b] = (!source && item.translated_box) || item.box;
      const box = createButton({ label: "", title: item.current, onClick: () => move(i) });
      box.tabIndex = -1;
      box.style.cssText = `left:${100*x}%;top:${100*y}%;width:${100*(r-x)}%;height:${100*(b-y)}%`;
      box.dataset.number = String(i + 1);
      layer.append(box);
    });
    if (source) {
      sourceImage = img;
      crop.replaceChildren(img.cloneNode());
    }
    locate();
  }

  function locate() {
    for (const layer of layers.values()) {
      layer.querySelector(".active")?.classList.remove("active");
      layer.children[index]?.classList.add("active");
    }
    const img = crop.querySelector("img");
    if (!img || !sourceImage) return;
    const [x, y, r, b] = data.items[index].box;
    const width = Math.min(sourceImage.clientWidth, sourceImage.clientHeight * sourceImage.naturalWidth / sourceImage.naturalHeight);
    img.style.width = width * zoom / 100 + "px";
    img.style.transform = `translate(${-50*(x+r)}%, ${-50*(y+b)}%)`;
  }

  function repaint() {
    if (!modal.isConnected || modal.closest("[data-leaving]")) return;
    paint();
    focus();
  }

  /** 重画结束等后台变化：换上新读法，并说明译文图是不是换了。正在保存或内容没变时不动，免得打断输入。 */
  function refresh(next: PdfPage) {
    let entry = pages.get(next);
    // 只有点了重新生成才知道这次任务还能不能重画，后台刷新不带这个结论，要留着。
    if (entry?.redraw_state === "not_applied" && data.redraw_unavailable) entry = { ...entry, redraw_unavailable: true };
    if (!entry || busy || JSON.stringify(entry) === JSON.stringify(data)) return false;
    const redrawn = entry.image !== data.image;
    data = entry;
    index = Math.min(index, data.items.length - 1);
    for (const [source, img] of images) {
      if (!img.isConnected || (redrawn && !source)) continue;
      img.nextElementSibling?.remove();
      image(img, source);
    }
    repaint();
    return redrawn;
  }

  /** kind 为空时是确认本页；checked 有值时是「已核对」或撤销它，并带上用户眼前看到的是哪一版。 */
  async function save(kind?: string, value = "", checked?: boolean) {
    if (busy) return;
    busy = true;
    const { file, page: number } = data;
    const payload = checked !== undefined
      ? { file, page: number, checked, image: data.image ?? null, item_ids: unverified(data).map(item => item.id) } : kind ? { file, page: number, item_id: data.items[index].id, kind, value } : { file, page: number };
    try {
      const api = await client();
      data = await api.request<Numbers>(endpoint(id) + (checked !== undefined ? "/check" : kind ? "/choose" : "/confirm"), {
        method: "POST", body: JSON.stringify(payload),
      });
      saves.set(saveKey(id, data), { at: performance.now(), entry: data });
      pages.set(page, data);
      const current = updated(data);
      if (current) pages.set(current, data);
      if (kind && kind !== "clear" && data.pending) {
        do index = (index + 1) % data.items.length;
        while (data.items[index].choice);
      }
      repaint();
    } catch (error) {
      showToast({ message: tx(redactedText((error as Error).message)), error: true });
      // 被拒绝多半是这一页在别处改过了：换上最新的页图和数字，不然再按多少次都一样。
      if (checked !== undefined && error instanceof ApiError && error.status < 500) reload();
    } finally {
      busy = false;
    }
  }

  const action = (label: string, onClick: () => Promise<void>) =>
    createBusyButton({ label, busyLabel: label, size: "mini", onClick });

  function paint() {
    const { items, pending, unsure, confirmed, redraw_state: state } = data;
    const redrawing = state === "redrawing";
    const checked = !!data.checked && !state;
    const unchecked = checked ? 0 : unverified(data).length;
    const item = items[index];
    const choices = [item.current, ...item.alternatives];
    const title = el("strong");
    title.textContent = t("逐处确认数字");
    const tabs = line();
    tabs.classList.add("scan-tabs");
    items.forEach((entry, i) => {
      const { current, choice } = entry;
      const mark = !choice ? String(i+1) : choice.kind === "unsure" ? "?" : !checked && notVerified(entry) ? "!" : "✓";
      const tab = createButton({ label: mark + "  " + current, size: "mini", onClick: () => move(i) });
      tab.setAttribute("aria-pressed", String(index === i));
      tabs.append(tab);
    });
    const adjust = (step: number) => createButton({
      label: step < 0 ? "−" : "+", size: "mini", disabled: zoom + step < 200 || zoom + step > 400,
      onClick: () => { zoom += step; move(index); },
    });
    const options = line(t("选择与原文一致的读法"));
    if (item.choice) options.append(action(t("撤销选择"), () => save("clear")));
    panel.replaceChildren(line(title, t("已选 {0} / {1} 处", items.length - pending, items.length)), tabs,
      line(t("原文局部"), line(adjust(-50), zoom + "%", adjust(50))), crop, options);
    choices.forEach((value, i) => {
      const button = action(value + (i ? "" : "　" + (item.unresolved ? t("识别读法") : t("当前译文"))), () => save("pick", value));
      button.classList.add("scan-option");
      button.setAttribute("aria-pressed", String(item.choice?.kind === "pick" && item.choice.value === value));
      if (i < 9) button.dataset.key = String(i + 1);
      panel.append(button);
    });
    const input = el("input");
    input.type = "text";
    input.maxLength = 200;
    input.placeholder = t("其他读法，按原文填写");
    input.setAttribute("aria-label", input.placeholder);
    if (item.choice?.kind === "typed") input.value = item.choice.value;
    const use = action(t("采用"), () => save("typed", input.value.trim()));
    const validate = () => { use.disabled = !/\p{Nd}/u.test(input.value); };
    input.oninput = validate;
    validate();
    input.onkeydown = event => {
      if (event.key === "Enter" && !event.isComposing && !event.repeat) use.click();
    };
    const defer = action(t("暂不确定"), () => save("unsure"));
    defer.setAttribute("aria-pressed", String(item.choice?.kind === "unsure"));
    panel.append(line(input, use), defer, line(t("1–9 选读法　← → 切换位置　Esc 关闭")));
    if (redrawing) {
      for (const control of panel.querySelectorAll<HTMLButtonElement | HTMLInputElement>(".scan-option, .scan-crop ~ .scan-line .btn, .scan-crop ~ .btn, input"))
        control.disabled = true;
    } else if (checked) {
      crop.after(line(t("本页已由你对照译文图核对"), action(t("撤销核对"), () => save("", "", false))));
    } else if (notVerified(item)) {
      const note = line(t("这一处重画后没能自动核对，请对照译文图检查。"));
      note.classList.add("scan-warn");
      crop.after(note);
    }
    const active = tabs.children[index] as HTMLElement;
    tabs.scrollLeft = active.offsetLeft - tabs.offsetLeft - (tabs.clientWidth - active.offsetWidth) / 2;
    locate();

    const changes = items.flatMap(({ current, choice }) =>
      choice && choice.kind !== "unsure" && current !== choice.value ? [current + " → " + choice.value] : []);
    const headline = el("strong");
    const hint = el("div");
    const billed = data.redraw_saved ? t("新页图已经生成并保存，写进译文不再收取生图费用。当前译文将保留为「上一版」。")
      : t("只重新生成第 {0} 页，按页计费。当前译文将保留为「上一版」。", data.page);
    const again = data.redraw_saved ? t("写进译文") : t("重新生成");
    let label = changes.length && !pending ? t("确认本页并重新生成") : t("确认本页");
    let ready = !pending && !confirmed;
    let press = () => save();
    if (redrawing) {
      headline.textContent = t("正在重新生成第 {0} 页", data.page);
      hint.textContent = t("完成后自动更新，可以先关闭窗口。");
    } else if (state === "failed") {
      headline.textContent = t("第 {0} 页没有重新生成成功", data.page);
      hint.textContent = tx(redactedText(data.redraw_error, t("译文没有改动，你的选择已保留。"))) + " "
        + (data.redraw_saved ? t("新页图已经保存，再试不会重复收取生图费用。") : t("再次重新生成会按页计费。"));
      label = again;
      ready = !pending;
    } else if (state === "not_applied") {
      headline.textContent = t("已记录 {0} 处改动，还没写进译文", changes.length);
      hint.textContent = data.redraw_unavailable
        ? t("软件重新打开后，这次任务不能单独重新生成一页。你的选择已保留。")
        : billed;
      label = again;
      ready = !data.redraw_unavailable;
    } else {
      headline.textContent = pending ? t("还有 {0} 处待确认", pending) : changes.length
        ? t("本页有 {0} 处改动", changes.length) : unchecked ? t("有 {0} 处没能自动核对", unchecked)
        : checked ? t("数字已核对") : unsure ? t("暂不确定") : t("所有读法均与当前译文一致");
      hint.textContent = unchecked && confirmed ? t("数字已写进译文。标「!」的没能自动核对，请对照原文和译文图，无误后按「已核对」。")
        : confirmed ? t("已记录本页选择") : pending
        ? t("选完本页所有数字后再确认。仅重新生成数字有改动的页。")
        : changes.length ? billed
        : t("确认后保留这一页，不调用模型。");
      if (state === "unverified" && confirmed) {
        label = t("已核对");
        ready = true;
        press = () => save("", "", true);
      }
    }
    summary.classList.toggle("scan-warn", state === "failed" || state === "not_applied" || state === "unverified");
    summary.replaceChildren(headline, "　" + changes.join(t("、")), hint);
    if (unsure) summary.append(t("有 {0} 处暂不确定，仍需复核。", unsure));
    const next = createBusyButton({ label, busyLabel: label, variant: "primary", disabled: !ready || redrawing, onClick: press });
    confirm.replaceWith(next);
    confirm = next;
  }

  function mount(root: HTMLElement) {
    modal = root;
    const actions = modal.querySelector(".macts")!;
    actions.prepend(summary);
    confirm = el("button");
    actions.append(confirm);
    modal.addEventListener("keydown", event => {
      // Choices and the confirm button are rebuilt on every save. Resolve
      // the current boundaries on Tab, including the text input and footer.
      if (event.key === "Tab") {
        const controls = Array.from(modal.querySelectorAll<HTMLElement>("button:enabled, input:enabled"))
          .filter(node => node.tabIndex >= 0 && node.getClientRects().length && getComputedStyle(node).visibility === "visible");
        const first = controls[0];
        const last = controls[controls.length - 1];
        if (event.target === modal || event.target === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last : first)?.focus();
        }
        return;
      }
      if (event.target instanceof HTMLInputElement || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key.startsWith("Arrow")) {
        event.preventDefault();
        move(index + (["ArrowRight", "ArrowDown"].includes(event.key) ? 1 : -1));
      } else if (/^[1-9]$/.test(event.key) && !event.repeat) {
        panel.querySelector<HTMLButtonElement>(`[data-key="${event.key}"]`)?.click();
      }
    });
    paint();
  }
  return { panel, mount, image, refresh };
}
