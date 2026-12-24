// 设置 · 翻译参数：各文件类型的「速率与重试」（v38 起），以及记忆库卡片。
//
// 同一组五项（同时请求数、每批条数、每批字符上限、失败重试次数、单段重试次数），Word 另有
// 「每批最多公式数」；
// 按文件类型保存在 settings.rate.<类型>；PDF 整页图像翻译另有三项，存在
// settings.pdf。留空（null）表示按文本翻译模型是云端还是本地取默认值，所以框里
// 显示的数、可填的上限都来自 GET /api/settings/rate，而不是在这里写死。

import { createButton, createChip, createSwitch } from "../components";
import { t } from "../i18n";
import { isExtSurface, surfaceDescriptors } from "../surface-descriptors";
import { tmSwitchDefs } from "./tm-switches";
import {
  client,
  type JsonObject,
  num,
  numberField,
  optRow,
  persistSettings,
  record,
  refreshSettings,
  renderBody,
  reRenderAfter,
  saveSettingPath,
  sec,
  secNote,
  sectionLabel,
  settings,
  settingsFold,
} from "./settings";

export type RateSurface = "excel" | "word" | "pdf_text" | "cad";
export type RateTab = "excel" | "word" | "pdf" | "cad";
export type RateRhythm = "steady" | "auto" | "fast" | "custom";
export type RatePreset = "steady" | "auto" | "fast";
/** 节奏卡片的排列顺序：默认的「自动」排第一个（没改过设置的新装和老用户都落在它上面）。 */
export const RATE_PRESET_ORDER: readonly RatePreset[] = ["auto", "steady", "fast"];

/** GET /api/settings/rate 的返回；每个文件类型一份已存值、默认值、范围和实际值。 */
export let rateOverview: JsonObject | null = null;
/** 这次打开应用以后读过一次（不论成败）。读过就可以先按手上这份画，再在后台刷新。 */
export let rateOverviewLoaded = false;

/** 读不到返回 null：按已存值显示，不让整页变成错误页；保存仍走 PUT /api/settings。 */
export async function fetchRateOverview(): Promise<JsonObject | null> {
  try {
    return await client.request<JsonObject>("/api/settings/rate");
  } catch (error) {
    console.debug("速率概览读取失败：", error); // i18n-ignore 控制台日志，不面向用户
    return null;
  }
}

export function applyRateOverview(value: JsonObject | null): void {
  rateOverview = value;
  rateOverviewLoaded = true;
}

export async function refreshRateOverview(): Promise<void> {
  applyRateOverview(await fetchRateOverview());
}

// 「?」说明：默认值写明云端、本地两种情况和范围（解锁隐藏上限时范围以实际为准）。
const HINT_CONCURRENCY = () => t("同时向模型服务发送的请求数。留空即「自动」：云端模型从 20 起，请求顺利时逐步加到最多 64，被限速时自动减少；本地模型固定 3。填写数字则固定按该值发送，被限速时同样自动降低。填写范围：云端 1–50，本地 1–5。");
const HINT_CHARS = () => t("一批内容的原文总字数上限（不含提示词），达到上限即另起一批；单条超过上限时单独成一批。默认：云端模型 1000，本地模型 800。范围 800–12000。");
const HINT_REQUEST_RETRY = () => t("模型服务暂时不可用、请求超时或回答中断时，同一批内容自动重新发送的次数。默认 2，范围 0–5。仍失败的内容保留原文，并在结果中标记。");
const HINT_ITEM_RETRY = () => t("模型返回的译文缺失或不完整、拆分为更小的批次后仍未获得译文时，该条内容单独重新翻译的最多次数。默认 3，范围 0–8；设为 0 时不单独重试，直接保留原文并标记需复核。");

const HINT_FORMULA_BATCH = () => t("译文中的公式位置未完整返回时，将按分句分组请模型补全，每组最多包含的公式数。数值越小，位置越准确，但请求次数越多。默认 5，范围 1–10。");

type RateFieldKey = "concurrency" | "batch_items" | "batch_chars" | "request_retry" | "item_retry" | "formula_batch";
type FieldDef = { key: string; label: string; hint: string };

function textRateFields(surface: RateSurface): FieldDef[] {
  const batchHint = {
    excel: t("每次请求最多包含的单元格数。默认：云端模型 20，本地模型 10。范围：云端 10–30，本地 5–20。"),
    word: t("每次请求最多包含的段落数。默认 8，范围 1–8。"),
    pdf_text: t("每次请求最多包含的文字条数。默认：云端模型 20，本地模型 10；经 Word 重新排版的页面每批最多 8 段。范围：云端 10–30，本地 5–20。"),
    cad: t("每次请求最多包含的文字条目数。默认：云端模型 20，本地模型 10。范围：云端 10–30，本地 5–20。"),
  }[surface];
  const charsHint = {
    excel: HINT_CHARS(),
    word: t("一批内容的原文总字数上限（不含提示词）；超出部分自动分批，过长的段落自动拆分。默认：云端模型 1000，本地模型 800。范围 800–12000。"),
    pdf_text: t("一批内容的原文总字数上限（不含提示词），达到上限即另起一批；经 Word 重新排版时过长的段落自动拆分。默认：云端模型 1000，本地模型 800。范围 800–12000。"),
    cad: HINT_CHARS(),
  }[surface];
  const itemHint = {
    excel: HINT_ITEM_RETRY(),
    word: t("译文为空、不完整（包括公式位置缺失）或未通过质量检查时，该段重新翻译的最多次数。默认 3，范围 1–8。"),
    pdf_text: t("模型返回的译文缺失或不完整、拆分为更小的批次后仍未获得译文时，该条内容单独重新翻译的最多次数。默认 3，范围 0–8；设为 0 时不单独重试，直接保留原文并标记需复核。经 Word 重新排版的页面至少重新翻译 1 次。"),
    cad: HINT_ITEM_RETRY(),
  }[surface];
  const fields: FieldDef[] = [
    { key: "concurrency", label: t("同时请求数"), hint: HINT_CONCURRENCY() },
    { key: "batch_items", label: t("每批条数"), hint: batchHint },
    { key: "batch_chars", label: t("每批字符上限"), hint: charsHint },
    { key: "request_retry", label: t("失败重试次数"), hint: HINT_REQUEST_RETRY() },
    { key: "item_retry", label: t("单段重试次数"), hint: itemHint },
  ];
  // 反馈 #19：公式位置没回齐时按分句分组补，每组最多几个公式。只有 Word 用。
  if (surface === "word") fields.push({ key: "formula_batch", label: t("每批最多公式数"), hint: HINT_FORMULA_BATCH() });
  return fields;
}

function pdfImageFields(): FieldDef[] {
  return [
    { key: "page_generation_concurrency", label: t("同时生成页数"), hint: t("同时用图像模型生成的页数。留空即「自动」：云端模型最多 16 页，和同一地址、同一密钥的其他请求共用额度，被限速时一起自动减少；本地模型固定 3。填写范围 1–20。") },
    { key: "page_retry_attempts", label: t("单页重试次数"), hint: t("单页翻译失败后的最多重试次数。默认 1，范围 0–8。") },
    { key: "review_concurrency", label: t("同时审核页数"), hint: t("审核档位为「标准」或「严格」时，同时看图审核的页数。留空即「自动」：云端模型最多 32 页，生成和审核合计也最多 32 页，和同一地址、同一密钥的其他请求共用额度；本地模型固定 3。填写范围 1–20。其他档位不使用。") },
  ];
}

// 只在没拿到概览时兜底（显示用的数）。云端「自动」档的并发不是固定值，见 rate_overview 的 auto。
const FALLBACK_TEXT: Record<RateFieldKey, number> = {
  concurrency: 30, batch_items: 20, batch_chars: 1000, request_retry: 2, item_retry: 3, formula_batch: 5,
};
const FALLBACK_PDF: Record<string, number> = {
  page_generation_concurrency: 10, page_retry_attempts: 1, review_concurrency: 10,
};
const UNLIMITED = 2 ** 31 - 1;

function surfaceOverview(
  key: string,
  source: JsonObject | null = rateOverview,
): { stored: JsonObject; effective: JsonObject; bounds: JsonObject; auto: JsonObject } {
  const surface = record(record(source?.surfaces)[key]);
  return {
    stored: record(surface.stored),
    effective: record(surface.effective),
    bounds: record(surface.bounds),
    // 「自动」档自动递增的 [起始, 上限]（core/surface_rate.py rate_overview）；填了固定值时没有。
    auto: record(surface.auto),
  };
}

/** 这一项在「自动」档时的起始值和上限；固定值时返回 null。 */
function autoRange(auto: JsonObject, key: string): [number, number] | null {
  const range = auto[key];
  if (!Array.isArray(range) || range.length !== 2) return null;
  const start = num(range[0], 0);
  const max = num(range[1], 0);
  return start > 0 && max > 0 ? [start, max] : null;
}

function clampToBounds(target: number, range: unknown, fallbackMin: number, fallbackMax: number): number {
  const arr = Array.isArray(range) ? range : [];
  const min = num(arr[0], fallbackMin);
  const rawMax = num(arr[1], fallbackMax);
  const max = rawMax && rawMax < UNLIMITED ? rawMax : fallbackMax;
  return Math.max(min, Math.min(max, target));
}

function rhythmConcurrencyTarget(
  preset: "steady" | "fast",
  mode: string,
  bounds: JsonObject,
): number {
  const local = mode === "local";
  if (preset === "steady") {
    return clampToBounds(local ? 1 : 10, bounds.concurrency, 1, local ? 5 : 50);
  }
  return clampToBounds(local ? 5 : 45, bounds.concurrency, 1, local ? 5 : 50);
}

function pdfImageConcurrencyTarget(
  preset: "steady" | "fast",
  mode: string,
  bounds: JsonObject,
  key: "page_generation_concurrency" | "review_concurrency",
): number {
  const local = mode === "local";
  if (preset === "steady") {
    return clampToBounds(local ? 1 : 4, bounds[key], 1, local ? 5 : 20);
  }
  return clampToBounds(local ? 5 : 16, bounds[key], 1, local ? 5 : 20);
}

/** 根据已保存的设置值识别当前处于哪一档节奏；手动改了批次或重试时返回 custom。 */
export function detectRateRhythm(tab: RateTab, overview: JsonObject | null = rateOverview): RateRhythm {
  const textKey: RateSurface = tab === "pdf" ? "pdf_text" : tab;
  const { stored, bounds } = surfaceOverview(textKey, overview);
  const textMode = overview?.mode === "local" ? "local" : "cloud";

  // 只要用户手动设定了批次、字符上限、重试或公式分批，就不归类到预设档位，避免误导。
  const manualKeys: RateFieldKey[] = ["batch_items", "batch_chars", "request_retry", "item_retry", "formula_batch"];
  for (const key of manualKeys) {
    if (stored[key] !== null && stored[key] !== undefined) return "custom";
  }

  const concurrency = stored.concurrency ?? null;
  const steadyConcurrency = rhythmConcurrencyTarget("steady", textMode, bounds);
  const fastConcurrency = rhythmConcurrencyTarget("fast", textMode, bounds);

  if (tab !== "pdf") {
    if (concurrency === null) return "auto";
    if (concurrency === steadyConcurrency) return "steady";
    if (concurrency === fastConcurrency) return "fast";
    return "custom";
  }

  const pdfImage = surfaceOverview("pdf_image", overview);
  const imageMode = overview?.image_mode === "local" ? "local" : "cloud";
  const pageRetry = pdfImage.stored.page_retry_attempts;
  if (pageRetry !== null && pageRetry !== undefined && pageRetry !== FALLBACK_PDF.page_retry_attempts) {
    return "custom";
  }
  const pageConc = pdfImage.stored.page_generation_concurrency ?? null;
  const reviewConc = pdfImage.stored.review_concurrency ?? null;

  if (concurrency === null && pageConc === null && reviewConc === null) return "auto";
  const steadyPage = pdfImageConcurrencyTarget("steady", imageMode, pdfImage.bounds, "page_generation_concurrency");
  const steadyReview = pdfImageConcurrencyTarget("steady", imageMode, pdfImage.bounds, "review_concurrency");
  if (concurrency === steadyConcurrency && pageConc === steadyPage && reviewConc === steadyReview) return "steady";
  const fastPage = pdfImageConcurrencyTarget("fast", imageMode, pdfImage.bounds, "page_generation_concurrency");
  const fastReview = pdfImageConcurrencyTarget("fast", imageMode, pdfImage.bounds, "review_concurrency");
  if (concurrency === fastConcurrency && pageConc === fastPage && reviewConc === fastReview) return "fast";
  return "custom";
}

/** 是否存在手动填写的每批条数或字符上限（这类手填值会让后端 AdaptiveSizer 暂停自适应）。 */
export function hasManualBatchOverride(tab: RateTab, overview: JsonObject | null = rateOverview): boolean {
  const textKey: RateSurface = tab === "pdf" ? "pdf_text" : tab;
  const { stored } = surfaceOverview(textKey, overview);
  return (stored.batch_items !== null && stored.batch_items !== undefined)
    || (stored.batch_chars !== null && stored.batch_chars !== undefined);
}

/** 生成三档节奏对应的 /api/settings 补丁；三档均保持 batch_items/batch_chars 为 null，确保 AdaptiveSizer 持续生效。 */
export function rhythmPatchFor(tab: RateTab, preset: RatePreset, overview: JsonObject | null = rateOverview): JsonObject {
  const textKey: RateSurface = tab === "pdf" ? "pdf_text" : tab;
  const { bounds } = surfaceOverview(textKey, overview);
  const textMode = overview?.mode === "local" ? "local" : "cloud";
  const textRate: JsonObject = {
    concurrency: preset === "auto" ? null : rhythmConcurrencyTarget(preset, textMode, bounds),
    batch_items: null,
    batch_chars: null,
    request_retry: null,
    item_retry: null,
    formula_batch: null,
  };
  if (tab !== "pdf") {
    return { rate: { [tab]: textRate } };
  }
  const pdfImage = surfaceOverview("pdf_image", overview);
  const imageMode = overview?.image_mode === "local" ? "local" : "cloud";
  return {
    rate: { pdf_text: textRate },
    pdf: {
      page_generation_concurrency: preset === "auto"
        ? null
        : pdfImageConcurrencyTarget(preset, imageMode, pdfImage.bounds, "page_generation_concurrency"),
      page_retry_attempts: FALLBACK_PDF.page_retry_attempts,
      review_concurrency: preset === "auto"
        ? null
        : pdfImageConcurrencyTarget(preset, imageMode, pdfImage.bounds, "review_concurrency"),
    },
  };
}

function throughputUnlocked(): boolean {
  return Boolean(record(record(settings).engine).concurrency_unlocked);
}

/** 存一项再取一次概览：实际值和默认值都由后端按当前模型算，界面不自己推。 */
async function saveRateValue(path: string, value: number | null): Promise<void> {
  await saveSettingPath(path, value);
  await refreshRateOverview();
}

async function resetRateValues(patch: JsonObject): Promise<void> {
  await persistSettings(patch);
  await refreshRateOverview();
}

/**
 * 隐藏的解锁码：在「同时请求数」里输入 OA 回车，取消并发和批次上限。原来挂在
 * 模型服务页的同名输入框上，速率挪到这里后跟着挪过来。
 */
function attachUnlockCode(input: HTMLInputElement, current: number): void {
  if (throughputUnlocked()) return;
  // 文本框而不是数字框：数字框里打不进字母。数字以外的输入显示成掩码。
  input.type = "text";
  input.inputMode = "numeric";
  input.addEventListener("input", () => {
    const nextType = /^\d*$/.test(input.value) ? "text" : "password";
    if (input.type !== nextType) input.type = nextType;
  });
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || input.value.trim().toUpperCase() !== "OA") return;
    event.preventDefault();
    input.value = String(current);
    input.type = "text";
    void (async () => {
      try {
        await client.request("/api/models/throughput/unlock", { method: "POST", body: JSON.stringify({ code: "OA" }) });
        await refreshSettings();
        await refreshRateOverview();
        renderBody();
      } catch {
        // 隐藏入口没有单独的反馈位置。
      }
    })();
  });
}

function rateGrid(
  fields: FieldDef[],
  overviewKey: string,
  fallback: Record<string, number>,
  pathOf: (key: string) => string,
): HTMLDivElement {
  const { effective, bounds, auto } = surfaceOverview(overviewKey);
  const grid = document.createElement("div");
  grid.className = "grid3";
  for (const def of fields) {
    const ramp = autoRange(auto, def.key);
    const value = num(effective[def.key], fallback[def.key] ?? 1);
    const range = Array.isArray(bounds[def.key]) ? (bounds[def.key] as unknown[]) : [];
    const min = num(range[0], 0);
    const rawMax = num(range[1], 0);
    const max = rawMax && rawMax < UNLIMITED ? rawMax : undefined;
    const field = numberField(
      def.label,
      value,
      (next) => void reRenderAfter(() => saveRateValue(pathOf(def.key), next), { rerenderOnError: true }),
      { min, max, integer: true, hint: def.hint },
    );
    const input = field.querySelector("input");
    if (input && ramp) {
      // 「自动」档不设固定值：框留空，灰字显示自动范围；填了数字就改成固定值。
      input.value = "";
      // 图像请求在池里只有上限（没有单独的起始值），只写「最多」。
      input.placeholder = overviewKey === "pdf_image"
        ? t("自动，最多 {0}", ramp[1])
        : t("自动 {0}–{1}", ramp[0], ramp[1]);
      input.dataset.rateAuto = `${ramp[0]}-${ramp[1]}`;
    }
    if (input && def.key === "concurrency") attachUnlockCode(input, ramp ? ramp[0] : value);
    grid.append(field);
  }
  return grid;
}

/** 组标题右侧的「恢复默认值」：把这一组的数值清空，回到按模型取的默认值。 */
function resetButton(resetPatch: JsonObject): HTMLButtonElement {
  return createButton({
    label: t("恢复默认值"),
    size: "mini",
    variant: "ghost",
    onClick: () => void reRenderAfter(() => resetRateValues(resetPatch), { rerenderOnError: true }),
  });
}

function textRateGrid(surface: RateSurface): HTMLDivElement {
  return rateGrid(textRateFields(surface), surface, FALLBACK_TEXT, (key) => `rate.${surface}.${key}`);
}

function textResetPatch(surface: RateSurface): JsonObject {
  const reset: JsonObject = {};
  for (const key of Object.keys(FALLBACK_TEXT)) reset[key] = null;
  return { rate: { [surface]: reset } };
}

/** PDF 两组各自的小标题：标题、一句灰色适用范围，右侧「恢复默认值」。 */
function groupTitle(title: string, subtitle: string, reset: HTMLButtonElement): HTMLDivElement {
  const head = sectionLabel(title);
  head.classList.add("rate-head");
  const small = document.createElement("small");
  small.className = "rate-sub";
  small.textContent = subtitle;
  head.append(small, reset);
  return head;
}

/**
 * 「翻译参数」各页签共用的「速率与重试」一节的内容：
 * 首屏展示三档节奏选择（稳妥 / 自动（推荐）/ 快速），默认保持后端 AdaptiveSizer 自适应分批生效；
 * 原有全量精细数值框（24+ 项，含 PDF 整页图像与文字两组及 OA 解锁码）完整收纳进下方「高级参数」折叠区。
 */
export function renderRateSection(tab: RateTab): { actions: HTMLElement[]; parts: HTMLElement[] } {
  const parts: HTMLElement[] = [];
  const actions: HTMLElement[] = [];

  const activeRhythm = detectRateRhythm(tab, rateOverview);
  const manualBatch = hasManualBatchOverride(tab, rateOverview);

  const rhythmGrid = document.createElement("div");
  rhythmGrid.className = "rate-rhythm-grid";
  rhythmGrid.setAttribute("role", "radiogroup");
  rhythmGrid.setAttribute("aria-label", t("请求节奏"));

  const presetText: Record<RatePreset, { title: string; badge?: string; desc: string }> = {
    auto: { title: t("自动"), badge: t("推荐"), desc: t("并发自动递增，限速时退让") },
    steady: { title: t("稳妥"), desc: t("降低并发，优先防限流") },
    fast: { title: t("快速"), desc: t("提高并发，加快大文件处理") },
  };
  const presets = RATE_PRESET_ORDER.map((id) => ({ id, ...presetText[id] }));

  for (const preset of presets) {
    const selected = activeRhythm === preset.id;
    const card = document.createElement("button");
    card.type = "button";
    card.className = selected ? "rate-rhythm-card on" : "rate-rhythm-card";
    card.setAttribute("role", "radio");
    card.setAttribute("aria-checked", String(selected));
    card.dataset.rhythm = preset.id;

    const head = document.createElement("span");
    head.className = "rate-rhythm-head";
    const title = document.createElement("b");
    title.textContent = preset.title;
    head.append(title);
    if (preset.badge) head.append(createChip({ label: preset.badge, tone: selected ? "tint" : "mute" }));

    const desc = document.createElement("small");
    desc.textContent = preset.desc;
    card.append(head, desc);

    card.addEventListener("click", () => {
      if (activeRhythm === preset.id) return;
      void reRenderAfter(() => resetRateValues(rhythmPatchFor(tab, preset.id, rateOverview)), { rerenderOnError: true });
    });
    rhythmGrid.append(card);
  }
  parts.push(rhythmGrid);

  if (activeRhythm === "auto") {
    const textKey: RateSurface = tab === "pdf" ? "pdf_text" : tab;
    const textRamp = autoRange(surfaceOverview(textKey).auto, "concurrency");
    parts.push(secNote(textRamp
      ? t("已启用自动：同时请求数不设固定值，从 {0} 起，请求顺利时逐步加到最多 {1}，被限速时自动减少；同一地址、同一密钥的请求共用这个额度。每批大小也按模型响应自动调节。更改即时保存，不影响运行中的任务。", textRamp[0], textRamp[1])
      : t("已启用自适应分批：程序将按模型响应自动调节每批大小与并发；更改即时保存，不影响运行中的任务。")));
    if (tab === "pdf") {
      const imageAuto = surfaceOverview("pdf_image").auto;
      const pageRamp = autoRange(imageAuto, "page_generation_concurrency");
      const reviewRamp = autoRange(imageAuto, "review_concurrency");
      if (pageRamp && reviewRamp) {
        parts.push(secNote(t("同一地址、同一密钥的文字和图像请求共用这个额度；图像请求另有上限，不会挤掉文字翻译：看图审核和生图合计最多 {0}，其中生图最多 {1}。", reviewRamp[1], pageRamp[1])));
      } else if (pageRamp) {
        parts.push(secNote(t("同一地址、同一密钥的文字和图像请求共用这个额度；生图另有上限，最多 {0}，不会挤掉文字翻译。", pageRamp[1])));
      }
    }
  } else if (activeRhythm === "custom") {
    parts.push(secNote(manualBatch
      ? t("当前使用高级参数中的自定义值（手动设定每批大小将暂停自适应分批；点选「自动」即可恢复）。")
      : t("当前使用高级参数中的自定义值；点选上方任意档位可快速切换。")));
  } else {
    parts.push(secNote(t("已按所选档位调整并发，自适应分批继续生效；更改即时保存，不影响运行中的任务。")));
  }

  // 高级参数折叠区：完整保留全部原有精细调参框（并发、批次、字符上限、重试、Word 公式批次、PDF 图像 3 项）。
  const advancedContent = document.createElement("div");
  advancedContent.className = "rate-advanced-body";
  if (tab === "pdf") {
    advancedContent.append(secNote(t("翻译方式为「全部用图像翻译」时仅使用第一组设置；为「按页自动选择」时，各页按程序选的方式使用对应的一组。")));
    advancedContent.append(groupTitle(
      t("图像翻译"),
      t("翻译方式为「全部用图像翻译」，或「按页自动选择」中用图像翻译的页面"),
      resetButton({ pdf: { page_generation_concurrency: null, page_retry_attempts: FALLBACK_PDF.page_retry_attempts, review_concurrency: null } }),
    ));
    advancedContent.append(rateGrid(pdfImageFields(), "pdf_image", FALLBACK_PDF, (key) => `pdf.${key}`));
    advancedContent.append(groupTitle(
      t("文字翻译"),
      t("「按页自动选择」中重新排版或原位替换（含文字识别）的页面"),
      resetButton(textResetPatch("pdf_text")),
    ));
    advancedContent.append(textRateGrid("pdf_text"));
  } else {
    const head = groupTitle(
      t("并发、批次与重试"),
      t("留空或恢复默认将由程序自适应分批"),
      resetButton(textResetPatch(tab)),
    );
    advancedContent.append(head, textRateGrid(tab));
  }
  advancedContent.append(secNote(t("更改即时保存，不影响运行中的任务。")));

  const advancedFold = settingsFold(`rate-advanced:${tab}`, {
    title: t("高级参数"),
    meta: activeRhythm === "custom" ? t("已自定义") : t("并发、批次与重试细项"),
    content: advancedContent,
  });
  advancedFold.dataset.rateAdvanced = tab;
  parts.push(advancedFold);

  return { actions, parts };
}

// ---------------------------------------------------------------------------
// 记忆库卡片：开关在上、数值收纳在「高级参数」折叠区。开关和记忆库页右上角「设置」里的是
// 同一项（tm.*），高级模式只决定记忆库页显示多少信息，只在那边切换。
// ---------------------------------------------------------------------------

export function renderTmParamsCard(): HTMLElement {
  const tm = record(settings?.tm);
  const { root, body } = sec({
    title: t("记忆库"),
    desc: surfaceDescriptors().some((item) => isExtSurface(item.key))
      ? t("适用于 Excel、Word、PDF、CAD 和扩展类型")
      : t("适用于 Excel、Word、PDF、CAD"),
  });

  for (const def of tmSwitchDefs()) {
    const checked = typeof tm[def.key] === "boolean" ? Boolean(tm[def.key]) : def.fallback;
    const sw = createSwitch({
      checked,
      onChange: (next) => void reRenderAfter(() => saveSettingPath(`tm.${def.key}`, next), { rerenderOnError: true }),
    });
    sw.setAttribute("aria-label", def.label);
    body.append(optRow({ title: def.label, hint: def.hint, control: sw }));
  }

  const grid = document.createElement("div");
  grid.className = "grid2 rate-tm-grid";
  grid.append(numberField(
    t("未采用设定译法时重试次数"),
    num(tm.term_retry_attempts, 2),
    (v) => void reRenderAfter(() => saveSettingPath("tm.term_retry_attempts", v), { rerenderOnError: true }),
    { min: 0, max: 5, integer: true, hint: t("译文未采用设定译法时，段落自动重新翻译的最多次数。默认 2，范围 0–5；仍未采用的位置将在输出文件中标记需复核，设为 0 时不重新翻译，直接标记。") },
  ));
  grid.append(numberField(
    t("每批词条上限"),
    num(tm.term_batch_budget, 20),
    (v) => void reRenderAfter(() => saveSettingPath("tm.term_batch_budget", v), { rerenderOnError: true }),
    { min: 5, max: 100, integer: true, hint: t("单批内容涉及的词条超过此数时，将自动拆分为更小的批次，确保相关词条均随内容发送。默认 20，范围 5–100。") },
  ));
  const tmAdvancedCustom = (tm.term_retry_attempts !== undefined && tm.term_retry_attempts !== 2)
    || (tm.term_batch_budget !== undefined && tm.term_batch_budget !== 20);
  body.append(settingsFold("tm-rate-advanced", {
    title: t("高级参数"),
    meta: tmAdvancedCustom ? t("已自定义") : t("词条重试与每批上限"),
    content: grid,
  }));
  return root;
}
