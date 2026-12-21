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
  choice: { kind: "pick" | "typed" | "unsure"; value: string } | null;
};
type Numbers = {
  file: string;
  page: number;
  items: Reading[];
  pending: number;
  unsure: number;
  confirmed: boolean;
};

export const numberNotices = new WeakMap<PdfPagesSnapshot, string>();
const pages = new WeakMap<PdfPage, Numbers>();
const endpoint = (id: string) => `/api/tasks/${id}/pdf-pages/numbers`;

export async function loadNumbers(client: ApiClient, id: string, snapshot: PdfPagesSnapshot) {
  if (!snapshot.terminal) return;
  try {
    const data = await client.request<{ enabled: boolean; pages: Numbers[]; recovery?: string[] }>(endpoint(id));
    if (!data.enabled) return;
    if (data.recovery?.length) numberNotices.set(snapshot, data.recovery.map(note => tx(note)).join(" "));
    const files = new Map(snapshot.files.map(file => [file.relative_path, new Map(file.pages.map(p => [p.page_number, p]))]));
    for (const entry of data.pages) {
      const page = files.get(entry.file)?.get(entry.page);
      if (page && entry.items.length) pages.set(page, entry);
    }
  } catch (error) {
    // Older sidecars can still display the regular comparison.
    if (error instanceof ApiError && error.status === 404) return;
    numberNotices.set(snapshot, redactedText((error as Error).message, t("数字确认记录暂时无法读写，请稍后重试。")));
  }
}

export function hasNumbers(page: PdfPage) {
  return pages.has(page);
}

export function numberBadge(page: PdfPage) {
  const entry = pages.get(page);
  if (!entry) return "";
  const count = entry.pending + entry.unsure;
  return count ? t("数字待确认 {0} 处", count) : entry.confirmed ? "" : t("待确认本页");
}

function line(...children: (Node | string)[]) {
  const row = el("div", "scan-line");
  row.append(...children);
  return row;
}

export function numberPanel(page: PdfPage, id: string, client: () => Promise<ApiClient>,
  updated: (entry: Numbers) => PdfPage | undefined) {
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
      layer.children[index].classList.add("active");
    }
    const img = crop.querySelector("img");
    if (!img || !sourceImage) return;
    const [x, y, r, b] = data.items[index].box;
    const width = Math.min(sourceImage.clientWidth, sourceImage.clientHeight * sourceImage.naturalWidth / sourceImage.naturalHeight);
    img.style.width = width * zoom / 100 + "px";
    img.style.transform = `translate(${-50*(x+r)}%, ${-50*(y+b)}%)`;
  }

  async function save(kind?: string, value = "") {
    if (busy) return;
    busy = true;
    const { file, page: number } = data;
    const payload = kind ? { file, page: number, item_id: data.items[index].id, kind, value } : { file, page: number };
    try {
      const api = await client();
      data = await api.request<Numbers>(endpoint(id) + (kind ? "/choose" : "/confirm"), {
        method: "POST", body: JSON.stringify(payload),
      });
      pages.set(page, data);
      const current = updated(data);
      if (current) pages.set(current, data);
      if (kind && kind !== "clear" && data.pending) {
        do index = (index + 1) % data.items.length;
        while (data.items[index].choice);
      }
      if (modal.isConnected && !modal.closest("[data-leaving]")) {
        paint();
        focus();
      }
    } catch (error) {
      showToast({ message: tx(redactedText((error as Error).message)), error: true });
    } finally {
      busy = false;
    }
  }

  const action = (label: string, onClick: () => Promise<void>) =>
    createBusyButton({ label, busyLabel: label, size: "mini", onClick });

  function paint() {
    const { items, pending, unsure, confirmed } = data;
    const item = items[index];
    const choices = [item.current, ...item.alternatives];
    const title = el("strong");
    title.textContent = t("逐处确认数字");
    const tabs = line();
    tabs.classList.add("scan-tabs");
    items.forEach(({ current, choice }, i) => {
      const mark = !choice ? String(i+1) : choice.kind === "unsure" ? "?" : "✓";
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
    const active = tabs.children[index] as HTMLElement;
    tabs.scrollLeft = active.offsetLeft - tabs.offsetLeft - (tabs.clientWidth - active.offsetWidth) / 2;
    locate();

    const changes = items.flatMap(({ current, choice }) =>
      choice && choice.kind !== "unsure" && current !== choice.value ? [current + " → " + choice.value] : []);
    const headline = el("strong");
    headline.textContent = pending ? t("还有 {0} 处待确认", pending) : changes.length
      ? t("本页有 {0} 处改动", changes.length) : unsure ? t("暂不确定") : t("所有读法均与当前译文一致");
    const hint = el("div");
    hint.textContent = confirmed ? t("已记录本页选择") : pending
      ? t("选完本页所有数字后再确认。仅重新生成数字有改动的页。")
      : changes.length ? t("只重新生成第 {0} 页，按页计费。当前译文将保留为「上一版」。", data.page)
      : t("确认后保留这一页，不调用模型。");
    summary.replaceChildren(headline, "　" + changes.join(t("、")), hint);
    if (unsure) summary.append(t("有 {0} 处暂不确定，仍需复核。", unsure));
    const label = changes.length && !pending && !confirmed ? t("确认本页并重新生成") : t("确认本页");
    const next = createBusyButton({ label, busyLabel: label, variant: "primary", disabled: !!pending || confirmed, onClick: () => save() });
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
  return { panel, mount, image };
}
