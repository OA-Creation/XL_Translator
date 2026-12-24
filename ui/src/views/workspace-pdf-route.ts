/**
 * 工作台：PDF 页的「翻译方式」区（按页自动选择 / 整页图像翻译）和本机条件、所选文件页面类型的查询。
 */
import { type PdfPageKindCounts, type PdfRouteCapabilities } from "../api-client";
import { createDropdown, createField, createHintBadge, createSegmented, createSwitchRow, type SelectFieldOption } from "../components";
import { openGuide } from "../guide";
import { isChineseLocale, localized, t } from "../i18n";
import { goConnectModel, textModelMissing } from "../model-missing";
import { navigate } from "../router";
import { el } from "./workspace-util";
import { type FileItem, type PdfReviewLevel, type PdfRoute, type SurfaceState, client, handlePdfRouteChange, rerender } from "./workspace";

/** 本机条件：后端 /api/pdf/route-capabilities 给；查不到时不提示。每次进 PDF 页重查一次
 *  （在插件页装好组件、在设置里配好图像模型再回来，提示要跟着消失），重查期间沿用旧值。 */
let pdfRouteCaps: PdfRouteCapabilities | null = null;
let pdfRouteCapsLoading = false;
let pdfRouteCapsStale = true;

/** 所选 PDF 各有几页文字页、图纸、扫描页（后端 /api/pdf/page-kinds，按路径记）。null = 数不出来。 */
const pageKinds = new Map<string, PdfPageKindCounts | null>();
const pageKindsLoading = new Set<string>();

/** 下次进 PDF 页时重查本机条件和页面类型（文件可能在外面改过；后端按修改时间缓存，重查很快）。 */
export function markPdfRouteCapsStale(): void {
  pdfRouteCapsStale = true;
  pageKinds.clear();
}

function ensurePdfRouteCaps(): void {
  if (pdfRouteCapsLoading || (pdfRouteCaps && !pdfRouteCapsStale)) return;
  pdfRouteCapsLoading = true;
  pdfRouteCapsStale = false;
  client.pdfRouteCapabilities()
    .then((caps) => {
      const changed = JSON.stringify(caps) !== JSON.stringify(pdfRouteCaps);
      pdfRouteCaps = caps;
      if (changed) rerender("pdf");
    })
    .catch(() => undefined)
    .finally(() => {
      pdfRouteCapsLoading = false;
    });
}

function ensurePageKinds(files: FileItem[]): void {
  const missing = files
    .filter((file) => file.source_type !== "image")
    .map((file) => file.path)
    .filter((path) => !pageKinds.has(path) && !pageKindsLoading.has(path));
  if (!missing.length) return;
  for (const path of missing) pageKindsLoading.add(path);
  client.pdfPageKinds(missing)
    .then((counts) => {
      for (const path of missing) pageKinds.set(path, counts[path] ?? null);
      rerender("pdf");
    })
    .catch(() => undefined)
    .finally(() => {
      for (const path of missing) pageKindsLoading.delete(path);
    });
}

/** 所选文件合起来的页面类型；还在数时 loading 为 true。独立图片按扫描页算（交给图像模型）。 */
function selectedPageKinds(files: FileItem[]): { counts: PdfPageKindCounts; loading: boolean; unknown: number } {
  const counts: PdfPageKindCounts = { text: 0, drawing: 0, scan: 0 };
  let loading = false;
  let unknown = 0;
  for (const file of files) {
    if (file.source_type === "image") {
      counts.scan += 1;
      continue;
    }
    if (!pageKinds.has(file.path)) {
      loading = true;
      continue;
    }
    const found = pageKinds.get(file.path);
    if (!found) {
      unknown += 1;
      continue;
    }
    counts.text += found.text;
    counts.drawing += found.drawing;
    counts.scan += found.scan;
  }
  return { counts, loading, unknown };
}

function buildRouteRow(opts: {
  label: string;
  hint: string;
  /** 提示末尾的蓝色链接（「翻译方式」的「查看图文说明」）。 */
  hintAction?: { label: string; onClick: () => void };
  options: SelectFieldOption[];
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
}): HTMLElement {
  const row = el("div", "selrow");
  const name = el("span", "selrow-label");
  name.textContent = opts.label;
  row.append(name, createHintBadge(opts.hint, "hint", opts.hintAction));
  const dropdown = createDropdown({
    options: opts.options,
    value: opts.value,
    disabled: opts.disabled,
    // className 还会拼成菜单的类名（compact-menu），只能是一个词；宽版另加类。
    className: "compact",
    onChange: opts.onChange,
  });
  dropdown.root.classList.add("wide");
  dropdown.input.setAttribute("aria-label", opts.label);
  row.append(dropdown.root);
  return row;
}

// 缺组件的提示右下角带一个「安装 ↗ 组件」，直接跳到「扩展 → 组件」并定位到那张卡片。
function note(text: string, warn = false, link?: { label: string; onClick: () => void }): HTMLElement {
  const node = el("div", warn ? "route-note warn" : "route-note");
  node.textContent = text;
  if (link) {
    const go = el("button", "linklike route-note-link");
    go.type = "button";
    go.textContent = link.label;
    go.addEventListener("click", link.onClick);
    node.append(go);
  }
  return node;
}

const installComponents = (label: string) => ({ label, onClick: () => navigate("plugins", { focus: "pdf" }) });

export interface PdfRouteSummaryResult {
  text: string;
  warn: boolean;
  action?: "connect_model" | "install_pdf" | "setup_image_model";
}

/** 将本机 PDF 能力与当前所选文件收敛为一句人话概况，不再平铺多行工程路由矩阵与内部模块名。 */
export function summarizePdfRoutePlan(input: {
  textMissing: boolean;
  caps: PdfRouteCapabilities | null;
  counts: PdfPageKindCounts;
  loading: boolean;
  known: boolean;
  fileCount: number;
}): PdfRouteSummaryResult {
  const { textMissing, caps, counts, loading, known, fileCount } = input;
  if (textMissing) {
    return {
      text: t("尚未连接翻译模型，连接后即可按页自动翻译。"),
      warn: true,
      action: "connect_model",
    };
  }
  if (caps && !caps.word_component) {
    return {
      text: t("首次翻译文字与图纸页需安装 PDF 组件。"),
      warn: true,
      action: "install_pdf",
    };
  }
  const total = counts.text + counts.drawing + counts.scan;
  if (caps && !caps.image_model_ready && known && counts.scan > 0) {
    return {
      text: t("共 {0} 页（含 {1} 页扫描页）；未配置图像模型，扫描页将原样保留。", total, counts.scan),
      warn: true,
      action: "setup_image_model",
    };
  }
  if (fileCount > 0 && loading) {
    return { text: t("正在识别所选 PDF 的页面类型…"), warn: false };
  }
  if (known) {
    if (total === 0) return { text: t("全是空白页，原样保留"), warn: false };
    if (counts.scan > 0 && counts.drawing > 0) {
      return {
        text: t("共 {0} 页（含 {1} 页图纸、{2} 页扫描页），已按页自动匹配最佳方式。", total, counts.drawing, counts.scan),
        warn: false,
      };
    }
    if (counts.scan > 0) {
      return {
        text: t("共 {0} 页（含 {1} 页扫描页），已按页自动匹配最佳方式。", total, counts.scan),
        warn: false,
      };
    }
    if (counts.drawing > 0) {
      return {
        text: t("共 {0} 页（含 {1} 页图纸），已按页自动匹配最佳方式。", total, counts.drawing),
        warn: false,
      };
    }
    return { text: t("共 {0} 页正文与表格，已就绪。", total), warn: false };
  }
  return { text: t("自动区分正文、图纸与扫描页，按页匹配最佳排版方式。"), warn: false };
}

/** 「关闭」在英法界面里是「关上窗口」的意思，这里要的是「不开」。 */
function offLabel(): string {
  if (isChineseLocale()) return t("关闭");
  const off = t("已关闭");
  return off.charAt(0).toUpperCase() + off.slice(1);
}

/** 「审核档位」四档，只管图像翻译的页（maple 2026-12-24）；选中哪档，下面用一行话说明它做什么。 */
const PDF_REVIEW_LEVELS: Array<{ value: PdfReviewLevel; label: string; note: string }> = localized(() => ([
  { value: "off", label: offLabel(), note: t("画完直接用，不核对。数字画错也不会提示。") },
  { value: "brief", label: t("简略"), note: t("在本机核对数字、单位和漏译，不请模型审核。") },
  { value: "standard", label: t("标准"), note: t("核对后再请模型看一遍，看得懂的小瑕疵放过。") },
  { value: "strict", label: t("严格"), note: t("核对后再请模型看一遍，小瑕疵也重新生成。") },
]));

export function pdfReviewLevelOf(value: unknown): PdfReviewLevel {
  return PDF_REVIEW_LEVELS.find((level) => level.value === value)?.value ?? "brief";
}

export function buildPdfReviewLevel(st: SurfaceState, active: boolean): HTMLElement {
  const seg = createSegmented({
    options: PDF_REVIEW_LEVELS.map(({ value, label }) => ({ value, label })),
    value: st.pdfReviewLevel,
    disabled: active,
    ariaLabel: t("审核档位"),
    motionKey: "pdf-review-level",
    onChange: (value) => void handlePdfRouteChange(st, "pdfReviewLevel", "pdf.review_level", pdfReviewLevelOf(value), t("审核档位")),
  });
  const field = createField(t("审核档位"), seg);
  field.classList.add("review-level");
  field.querySelector("label")?.append(createHintBadge(t("只用于图像翻译的页，文字页和图纸有自己的检查。简略用本机的文字识别组件，没安装时大部分数字核对做不了。标准和严格还会请统一与复核模型逐页审核，另有费用。重新生成后仍有问题的页，采用问题最少的一版并标记待复核。")));
  const note = el("div", "review-level-note");
  note.textContent = PDF_REVIEW_LEVELS.find((level) => level.value === st.pdfReviewLevel)?.note ?? "";
  field.append(note);
  return field;
}

export function buildPdfRouteSection(st: SurfaceState, active: boolean): HTMLElement {
  // 右栏首屏收敛为：翻译方式 + 1 句人话概况 + 同时输出 Word。
  const wrap = el("div", "route-block");
  wrap.append(buildRouteRow({
    label: t("翻译方式"),
    hint: t("按页自动选择：程序看每一页是什么、选合适的方式，最后拼回一份 PDF。全部用图像翻译：每页交给图像模型重新生成。"),
    hintAction: { label: t("查看图文说明"), onClick: () => openGuide("pdf", "methods") },
    options: [
      { value: "auto", label: t("按页自动选择"), tag: t("推荐"), description: t("文字和表格重新排版，图纸只换文字，扫描页用图像翻译，最后拼回一份 PDF") },
      { value: "image", label: t("全部用图像翻译"), description: t("每一页都交给图像模型重新生成，适合整份扫描件和照片；费用较高") },
    ],
    value: st.pdfRoute,
    disabled: active,
    onChange: (value) => void handlePdfRouteChange(st, "pdfRoute", "pdf.translation_route", value as PdfRoute),
  }));
  if (st.pdfRoute !== "auto") return wrap;

  ensurePdfRouteCaps();
  const files = st.files.filter((file) => st.selected.has(file.path));
  ensurePageKinds(files);
  const { counts, loading, unknown } = selectedPageKinds(files);
  const known = files.length > 0 && !loading && unknown < files.length;
  const summary = summarizePdfRoutePlan({
    textMissing: textModelMissing(),
    caps: pdfRouteCaps,
    counts,
    loading,
    known,
    fileCount: files.length,
  });
  const link = summary.action === "connect_model"
    ? { label: t("去连接 ↗"), onClick: goConnectModel }
    : summary.action === "install_pdf"
      ? installComponents(t("安装 ↗ 组件"))
      : summary.action === "setup_image_model"
        ? { label: t("去设置 ↗"), onClick: () => navigate("settings", { page: "models", role: "image" }) }
        : undefined;
  wrap.append(note(summary.text, summary.warn, link));

  const sw = createSwitchRow({
    label: t("同时输出 Word"),
    hint: t("除了 PDF 再给一份可以修改的 Word。文件里有扫描页、图纸，或文字页直接在原 PDF 上排版（装了「段落重排组件」）时不另出 Word。"),
    checked: st.pdfAlsoSaveWord,
    disabled: active,
    onChange: (checked) => void handlePdfRouteChange(st, "pdfAlsoSaveWord", "pdf.also_save_word", checked),
  });
  sw.classList.add("sub");
  wrap.append(sw);
  return wrap;
}
