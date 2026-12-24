// 各页「使用说明」的内容（maple 2026-12-05）。外壳、翻页、看过没有在 guide.ts。
//
// 翻译页（Excel、Word、PDF、CAD、扩展翻译页）：
//   1. 怎么用：三步图 + 一两句「结果在哪、怎么改」；
//   2. 默认设置：会翻 / 不会翻 / 输出，按右栏现在的设置生成（workspace.ts 通过 setGuideFactsProvider 提供），
//      每项写明在右栏哪里改；
//   3. PDF「翻译方式」、CAD「常用设置」：原来的首次使用指引（guide-methods.ts）。
// 我的规则：新建一条规则的四步 + 例子 / 五种类型 / 规则怎么生效。记忆库、扩展：怎么用 / 默认设置或已内置。
//
// 文字口径：每屏三四句以内、用词和界面一致；介绍内容大改时把 VERSIONS 里那一页加一。

import { navigate } from "./router";
import { icon } from "./icons";
import { t, localized } from "./i18n";
import { isExtSurface, localizedText, surfaceDescriptor, surfaceDescriptors } from "./surface-descriptors";
import { buildCadBody, buildPdfBody, el, statusDot, type Go } from "./guide-methods";
import { defaultArt, optionArt } from "./guide-defaults-art";
import { extensionSteps, librarySteps, ruleKindArt, ruleSteps, smallIcon, stepWindows } from "./guide-art";

/** 有使用说明的页面：内置四个翻译页、我的规则、记忆库、扩展，以及运行时注册的翻译类型 `ext:<id>`。 */
export type GuideId = string;

export interface GuideScreen {
  key: string;
  /** 上方分屏标签上的短名。 */
  tab: string;
  title: string;
  lead?: string;
  build(pane: HTMLElement): void;
}

export interface GuideContent {
  /** 弹窗左上角的小标题：哪一页的说明。 */
  label: string;
  screens: GuideScreen[];
}

const BUILTIN_PAGES = ["excel", "word", "pdf", "cad", "rules", "library", "extensions"];

/** 各页说明的版本号。PDF、CAD 从 10-27 版的一屏指引改成三屏，记为第 2 版。 */
const VERSIONS: Record<string, number> = { excel: 1, word: 1, pdf: 2, cad: 2, rules: 1, library: 1, extensions: 1 };

export function hasGuide(id: string): boolean {
  return BUILTIN_PAGES.includes(id) || isExtSurface(id);
}

export function isTranslatePage(id: string): boolean {
  return ["excel", "word", "pdf", "cad"].includes(id) || isExtSurface(id);
}

export function guideVersion(id: GuideId): number {
  return VERSIONS[id] ?? 1;
}

// ---------------------------------------------------------------------------
// 右栏现在的设置（workspace.ts 提供）
// ---------------------------------------------------------------------------

export interface GuideFacts {
  /** 右栏的开关（含「高级」里的）：key、界面上的名字、现在开没开。 */
  toggles: { key: string; label: string; on: boolean }[];
  /** 运行时注册的类型的多选一：名字和现在选的那一项。 */
  choices: { label: string; value: string }[];
  pdfRoute: "auto" | "image";
  /** PDF「审核档位」：off / brief / standard / strict。 */
  pdfReviewLevel: string;
  cadDisplay: string;
  /** CAD「锁定不翻译」里填了几个图块名、图层名。 */
  cadLocked: number;
}

let factsProvider: ((surface: string) => GuideFacts | null) | null = null;

export function setGuideFactsProvider(provider: (surface: string) => GuideFacts | null): void {
  factsProvider = provider;
}

function facts(surface: string): GuideFacts {
  return factsProvider?.(surface) ?? { toggles: [], choices: [], pdfRoute: "auto", pdfReviewLevel: "brief", cadDisplay: "translation", cadLocked: 0 };
}

// ---------------------------------------------------------------------------
// 小部件
// ---------------------------------------------------------------------------

/** 一排带编号的步骤卡：图 + 一句话。 */
function stepCards(svgs: string[], captions: string[]): HTMLElement {
  const row = el("div", `g-steprow n${svgs.length}`);
  svgs.forEach((art, i) => {
    const cardEl = el("div", "g-stepcard");
    const pic = el("div");
    pic.style.display = "contents";
    pic.innerHTML = art;
    const cap = el("div", "g-stepcap");
    cap.append(el("span", "g-num", String(i + 1)), el("span", undefined, captions[i]));
    cardEl.append(pic, cap);
    row.append(cardEl);
  });
  return row;
}

function tips(lines: string[]): HTMLElement {
  const list = el("div", "g-tips");
  for (const line of lines) {
    const row = el("div", "g-tipline");
    row.append(icon("spark", { size: "sm" }), el("span", undefined, line));
    list.append(row);
  }
  return list;
}

/** 一排图标卡：每项一个小图 + 一句话（maple 12-05：能配图的地方都配图）。 */
function iconCards(items: { icon: string; title: string; text?: string }[], cls = ""): HTMLElement {
  const grid = el("div", `g-icards ${cls}`.trim());
  for (const item of items) {
    const cardEl = el("div", "g-icard");
    const pic = el("div");
    pic.style.display = "contents";
    pic.innerHTML = smallIcon(item.icon);
    const words = el("div");
    words.append(el("b", undefined, item.title));
    if (item.text) words.append(el("span", undefined, item.text));
    cardEl.append(pic, words);
    grid.append(cardEl);
  }
  return grid;
}

/** 栏目标题前带一个小图标。 */
function iconHead(name: string, title: string): HTMLElement {
  const head = el("div", "g-ihead");
  const pic = el("div");
  pic.style.display = "contents";
  pic.innerHTML = smallIcon(name);
  head.append(pic, el("h4", undefined, title));
  return head;
}

interface Item {
  text: string;
  /** 在哪里改（右栏的位置），不写就是改不了的固定做法。 */
  where?: string;
  /** 配图（guide-defaults-art 里的 id）。 */
  art?: string;
  /** 配图画哪种结果：会翻 / 开着 / 双语 = true。不写时按所在栏决定。 */
  shows?: boolean;
}

function itemList(items: Item[], state: "ok" | "idle"): HTMLElement {
  const list = el("ul", "g-items");
  for (const item of items) {
    const li = el("li");
    li.append(statusDot(state));
    const text = el("div");
    text.append(el("span", undefined, item.text));
    if (item.where) text.append(el("small", "g-where", item.where));
    li.append(text);
    list.append(li);
  }
  return list;
}

/** 一张图文卡：标签（会翻译 / 保持原样 / 输出）+ 原文 → 结果小图 + 一句话 + 在哪改。 */
function defCard(item: Item, kind: "yes" | "no" | "out", chip: string): HTMLElement {
  const cardEl = el("div", `g-defcard ${kind}`);
  const pic = el("div");
  pic.style.display = "contents";
  pic.innerHTML = defaultArt(item.art ?? "", item.shows ?? kind !== "no", { sourceSuffix: "_原文", review: t("需复核"), name: item.text }); // i18n-ignore 表名后缀固定是「_原文」（core/xlsx_patcher.py），不随界面语言变
  const words = el("div", "g-defwords");
  words.append(el("b", undefined, item.text));
  if (item.where) words.append(el("small", "g-where", item.where));
  cardEl.append(el("span", `g-defchip ${kind}`, chip), pic, words);
  return cardEl;
}

/** 第二屏：每项一张「原文 → 结果」图文卡（maple 12-05 13:59），先会翻译的，再保持原样的，最后是输出。 */
function defaultsPane(pane: HTMLElement, on: Item[], off: Item[], output: Item[], note?: string): void {
  const grid = el("div", "g-defcards");
  for (const item of on) grid.append(defCard(item, "yes", t("会翻译")));
  for (const item of off) grid.append(defCard(item, "no", t("保持原样")));
  for (const item of output) grid.append(defCard(item, "out", t("输出")));
  pane.append(grid);
  pane.append(el("p", "g-foot-note", note ?? t("这一屏按您现在的设置显示；在右栏改了设置，这里也跟着变。")));
}

/** 右栏位置：「高级 → 翻译批注」这类。 */
const advanced = (label: string): string => t("右栏：{0}", t("{0} → {1}", t("高级"), label));
const rightField = (label: string): string => t("右栏：{0}", label);

/** 按开关现在的状态把一项放进「会翻」或「不会翻」。inverse：开关开着时反而不翻（如「保护封面和目录」）。 */
function sortToggle(f: GuideFacts, key: string, text: string, on: Item[], off: Item[], art: string, inverse = false): void {
  const toggle = f.toggles.find((item) => item.key === key);
  if (!toggle) return;
  const translated = inverse ? !toggle.on : toggle.on;
  (translated ? on : off).push({ text, where: advanced(toggle.label), art });
}

function toggleOn(f: GuideFacts, key: string): boolean | undefined {
  return f.toggles.find((item) => item.key === key)?.on;
}

function toggleLabel(f: GuideFacts, key: string): string {
  return f.toggles.find((item) => item.key === key)?.label ?? key;
}

// ---------------------------------------------------------------------------
// 翻译页
// ---------------------------------------------------------------------------

const PAGE_LABEL: Record<string, string> = localized(() => ({
  excel: t("Excel 表格翻译"),
  word: t("Word 文档翻译"),
  pdf: t("PDF 与图片翻译"),
  cad: t("CAD 图纸翻译"),
  rules: t("我的规则"),
  library: t("记忆库"),
  extensions: t("扩展"),
}));

/** 侧栏里这一页大致排第几（示意图里亮哪一格）。 */
const SIDE_INDEX: Record<string, number> = { excel: 0, word: 1, pdf: 3, cad: 4 };
const FILE_EXT: Record<string, string> = { excel: "XLSX", word: "DOCX", pdf: "PDF", cad: "DWG" };

function howToScreen(surface: string): GuideScreen {
  const noun: Record<string, string> = {
    excel: t("表格"),
    word: t("文档"),
    pdf: t("PDF 或图片"),
    cad: t("DWG / DXF 图纸"),
  };
  const fileNoun = isExtSurface(surface) ? localizedText(surfaceDescriptor(surface)?.file_noun, t("文件")) : noun[surface];
  const ext = isExtSurface(surface)
    ? (surfaceDescriptor(surface)?.extensions[0] ?? "").replace(/^\./, "").toUpperCase().slice(0, 4) || "FILE"
    : FILE_EXT[surface];
  const captions: [string, string, string] = [
    t("把{0}拖进窗口，或在路径栏选择文件、文件夹", fileNoun),
    surface === "pdf" ? t("在右栏选目标语言；翻译方式默认按页自动选择") : t("在右栏选目标语言和输出方式"),
    t("点击「开始翻译」，完成后点击「打开输出文件夹」"),
  ];
  const extra: Record<string, string> = {
    excel: t("要统一某个词的译法，在「记忆库」里新增词条；要让某类内容不翻译，在「我的规则」里新建规则。"),
    word: t("要统一某个词的译法，在「记忆库」里新增词条；要让某类内容不翻译，在「我的规则」里新建规则。"),
    pdf: t("某一页不满意时，可以在结果里单独重新翻译这一页。"),
    cad: t("翻译完成后，可在「任务」中打开「查看与修改译文」，逐条修改后写回图纸，无需再次调用模型。"),
  };
  return {
    key: "how",
    tab: t("怎么用"),
    title: t("三步完成翻译"),
    build: (pane) => {
      pane.append(
        stepCards(stepWindows(ext, isExtSurface(surface) ? 2 : SIDE_INDEX[surface] ?? 0, captions), captions),
        tips([
          t("译文默认放回源文件夹，另存为带语言后缀的新文件，源文件不会被改动。"),
          extra[surface] ?? extra.excel,
        ]),
      );
    },
  };
}

function defaultsScreen(surface: string): GuideScreen {
  return {
    key: "defaults",
    tab: t("默认设置"),
    title: t("默认会翻译什么"),
    build: (pane) => {
      const f = facts(surface);
      if (surface === "excel") excelDefaults(pane, f);
      else if (surface === "word") wordDefaults(pane, f);
      else if (surface === "pdf") pdfDefaults(pane, f);
      else if (surface === "cad") cadDefaults(pane, f);
      else extDefaults(pane, surface, f);
    },
  };
}

function outputModeItem(f: GuideFacts, bilingual: string, only: string, art: string): Item {
  const both = !toggleOn(f, "translationOnly");
  return { text: both ? bilingual : only, where: rightField(t("输出")), art, shows: both };
}

function excelDefaults(pane: HTMLElement, f: GuideFacts): void {
  const on: Item[] = [{ text: t("单元格里的文字"), art: "xl-cell" }, { text: t("文本框和形状里的文字"), art: "xl-shape" }];
  const off: Item[] = [{ text: t("纯数字、日期、编号和网址"), art: "xl-number" }];
  sortToggle(f, "translateSheetNames", t("工作表名称（公式里的引用一起改）"), on, off, "xl-sheetname");
  sortToggle(f, "formulaBackfill", t("公式单元格（按显示内容写成文字）"), on, off, "xl-formula");
  sortToggle(f, "translateComments", t("批注"), on, off, "xl-comment");
  sortToggle(f, "translateOutputFilename", t("文件名"), on, off, "filename-xlsx");
  const output = [outputModeItem(f, t("双语对照：译文写在原文下一行，同一个单元格"), t("仅译文：单元格里只留译文"), "xl-bilingual")];
  if (toggleOn(f, "keepOriginal")) output.push({ text: t("另存一份原文工作表，表名后加「_原文」"), where: advanced(toggleLabel(f, "keepOriginal")), art: "xl-keeporiginal" });
  if (toggleOn(f, "reviewMark")) output.push({ text: t("需复核的单元格加底色"), where: advanced(toggleLabel(f, "reviewMark")), art: "xl-reviewmark" });
  defaultsPane(pane, on, off, output);
}

function wordDefaults(pane: HTMLElement, f: GuideFacts): void {
  const on: Item[] = [{ text: t("正文、标题和表格"), art: "wd-body" }, { text: t("文本框、脚注和尾注"), art: "wd-boxes" }];
  const off: Item[] = [{ text: t("页码、纯数字和编号"), art: "wd-pagenum" }];
  sortToggle(f, "translateHeadersFooters", t("页眉页脚"), on, off, "wd-header");
  sortToggle(f, "protectFrontMatter", t("封面和目录（正文第一个章节标题之前的内容）"), on, off, "wd-cover", true);
  sortToggle(f, "translateOutputFilename", t("文件名"), on, off, "filename-docx");
  const output = [outputModeItem(f, t("双语对照：每段原文下面接一段译文"), t("仅译文：原文换成译文"), "wd-bilingual")];
  output.push({ text: t("自动编号、样式和图片保持原样"), art: "wd-numbering" });
  if (toggleOn(f, "wordHighlight")) output.push({ text: t("需复核的段落加高亮"), where: advanced(toggleLabel(f, "wordHighlight")), art: "wd-highlight" });
  defaultsPane(pane, on, off, output);
}

function pdfDefaults(pane: HTMLElement, f: GuideFacts): void {
  const route = rightField(t("翻译方式"));
  const on: Item[] = f.pdfRoute === "image"
    ? [{ text: t("每一页都用图像翻译（需配置图像模型）"), where: route, art: "pdf-imageall" }]
    : [
      { text: t("文字页、表格页：重新排版"), where: route, art: "pdf-reflow" },
      { text: t("图纸和大幅面页：原位替换"), art: "pdf-inplace" },
      { text: t("扫描件、拍照页：图像翻译（需配置图像模型）"), art: "pdf-scan" },
    ];
  const off: Item[] = [{ text: t("公式和插图"), art: "pdf-formula" }];
  sortToggle(f, "pdfImages", t("图片文件（PNG、JPG 等）"), on, off, "pdf-imagefile");
  sortToggle(f, "translateOutputFilename", t("文件名"), on, off, "filename-pdf");
  const output: Item[] = [{ text: t("合成一份 PDF，页序和原文一致"), art: "pdf-merge" }];
  if (toggleOn(f, "pdfCompressed")) output.push({ text: t("另生成一份体积更小的压缩 PDF"), where: advanced(toggleLabel(f, "pdfCompressed")), art: "pdf-compress" });
  if (toggleOn(f, "pdfBilingual")) output.push({ text: t("另生成一份原文和译文并排的双语对照 PDF"), where: advanced(toggleLabel(f, "pdfBilingual")), art: "pdf-bilingual" });
  const review = f.pdfReviewLevel === "standard" || f.pdfReviewLevel === "strict";
  output.push({
    text: review ? t("每页由统一与复核模型检查一遍（另有费用）")
      : f.pdfReviewLevel === "off" ? t("画完直接用，不核对。数字画错也不会提示。")
      : t("审核档位默认为「简略」：只在本机核对，不调用审核模型"),
    where: rightField(t("审核档位")),
    art: "pdf-review",
    shows: review,
  });
  defaultsPane(pane, on, off, output);
}

function cadDefaults(pane: HTMLElement, f: GuideFacts): void {
  const lock = advanced(t("锁定不翻译"));
  const on: Item[] = [{ text: t("单行文字、多行文字、标注和引线里的文字"), art: "cad-text" }];
  const off: Item[] = [{ text: t("线条、尺寸数字和图层"), art: "cad-lines" }];
  sortToggle(f, "cadBlockText", t("图块里的文字（含属性）"), on, off, "cad-block");
  if (f.cadLocked > 0) off.push({ text: t("已锁定的 {0} 个图块或图层", f.cadLocked), where: lock, art: "cad-frame" });
  else on.push({ text: t("图框和标题栏里的文字（可锁定不翻译）"), where: lock, art: "cad-frame" });
  sortToggle(f, "translateOutputFilename", t("文件名"), on, off, "filename-dwg");
  const display: Record<string, string> = {
    translation: t("仅译文：原文换成译文"),
    source_first: t("双语对照：原文在上，译文在下"),
    translation_first: t("双语对照：译文在上，原文在下"),
    layered: t("分图层：原文、仅译文、双语各一个图层，可切换"),
  };
  const output: Item[] = [{ text: display[f.cadDisplay] ?? display.translation, where: rightField(t("输出")), art: "cad-display", shows: f.cadDisplay !== "translation" && f.cadDisplay in display }];
  if (toggleOn(f, "cadFitLayout")) output.push({ text: t("译文放不下时自动缩小"), where: advanced(toggleLabel(f, "cadFitLayout")), art: "cad-fit" });
  output.push({ text: t("DXF 图纸直接翻译；DWG 图纸需要「图纸转换工具」"), art: "cad-dwg" });
  defaultsPane(pane, on, off, output);
}

/** 扩展翻译页：说明来自描述符（翻什么、不翻什么），下面每个右栏选项一张卡，画出它现在的开关 / 选的值。
 *  扩展的开关含义各不相同（不一定是「翻不翻某样东西」），所以不分会翻 / 不会翻。 */
function extDefaults(pane: HTMLElement, surface: string, f: GuideFacts): void {
  const description = localizedText(surfaceDescriptor(surface)?.description);
  if (description) pane.append(el("p", "g-desc", description));
  const grid = el("div", "g-defcards");
  const addCard = (art: string, title: string, state: string, where: string): void => {
    const cardEl = el("div", "g-defcard out");
    const pic = el("div");
    pic.style.display = "contents";
    pic.innerHTML = art;
    const words = el("div", "g-defwords");
    words.append(el("b", undefined, title), el("span", undefined, state), el("small", "g-where", where));
    cardEl.append(pic, words);
    grid.append(cardEl);
  };
  for (const toggle of f.toggles) {
    if (toggle.key === "untranslated") continue;
    const where = toggle.key === "translationOnly" ? rightField(t("输出")) : advanced(toggle.label);
    addCard(optionArt("toggle", toggle.on, "", toggle.label), toggle.label, toggle.on ? t("已开启") : t("已关闭"), where);
  }
  for (const choice of f.choices) addCard(optionArt("choice", true, choice.value, choice.label), choice.label, choice.value, advanced(choice.label));
  if (grid.childElementCount) pane.append(grid);
  pane.append(el("p", "g-foot-note", t("这一屏按您现在的设置显示；在右栏改了设置，这里也跟着变。")));
}

function translateGuide(surface: string, go: Go): GuideContent {
  const label = isExtSurface(surface) ? localizedText(surfaceDescriptor(surface)?.label, surface.slice(4)) : PAGE_LABEL[surface];
  const screens = [howToScreen(surface), defaultsScreen(surface)];
  if (surface === "pdf") {
    screens.push({
      key: "methods",
      tab: t("翻译方式"),
      title: t("PDF 翻译方式一览"),
      // 不加导语：下面「按页自动选择」那一条已经讲了同样的话，最小窗口里省出这一行才放得下。
      build: (pane) => buildPdfBody(pane, go),
    });
  }
  if (surface === "cad") {
    screens.push({
      key: "methods",
      tab: t("常用设置"),
      title: t("CAD 图纸翻译一览"),
      lead: t("Translator 直接修改图纸中的文字，线条、尺寸和图层保持不变。下面三项设置的默认值适用于大多数图纸。"),
      build: (pane) => buildCadBody(pane, go),
    });
  }
  return { label, screens };
}

// ---------------------------------------------------------------------------
// 我的规则
// ---------------------------------------------------------------------------

const KIND_NAMES = localized(() => [t("保留原文"), t("保护片段"), t("附加要求"), t("核对"), t("免于复核")]);

function rulesGuide(go: Go): GuideContent {
  const kinds = KIND_NAMES;
  const create: GuideScreen = {
    key: "create",
    tab: t("新建规则"),
    title: t("新建一条规则"),
    lead: t("规则让特定写法按您的要求处理。下面以「说明书里的型号 KX-2041 不翻译」为例，四步完成。"),
    build: (pane) => {
      const captions = [
        t("点击「新建规则」"),
        t("类型选「{0}」：型号保持不变，句子的其余部分照常翻译", kinds[1]),
        t("匹配内容填 KX-####，匹配方式选「格式匹配」，# 代表一位数字"),
        t("在测试框里粘贴一句原文，确认型号被匹配到，然后保存"),
      ];
      pane.append(
        stepCards(ruleSteps({
          create: t("新建规则"),
          kinds,
          pick: 1,
          match: t("匹配内容"),
          mode: t("格式匹配"),
          save: t("保存"),
          test: t("测试"),
        }), captions),
        tips([t("保存后规则立即启用，之后的翻译任务都会用到；在列表里随时可以关掉、修改或删除。")]),
      );
    },
  };
  const types: GuideScreen = {
    key: "kinds",
    tab: t("五种类型"),
    title: t("五种规则类型"),
    lead: t("新建规则时从下面五种里选一种。每张图上面是原文，下面是翻译后的结果。"),
    build: (pane) => {
      const rows: [string, string, string, string][] = [
        ["keep", "nt", kinds[0], t("整段不翻译，原样保留")],
        ["protect", "pr", kinds[1], t("只保留匹配的片段，其余照常翻译")],
        ["require", "rq", kinds[2], t("给模型多加一条要求")],
        ["check", "ck", kinds[3], t("译文不符合时标记需复核")],
        ["exempt", "ps", kinds[4], t("不再因指定的检查标记需复核")],
      ];
      const grid = el("div", "g-kindcards");
      for (const [kind, cls, name, when] of rows) {
        const cardEl = el("div", "g-kindcard");
        const pic = el("div");
        pic.style.display = "contents";
        pic.innerHTML = ruleKindArt(kind, { note: t("表头用名词短语"), review: t("需复核"), name });
        cardEl.append(el("span", `mrk g-kchip ${cls}`, name), pic, el("p", undefined, when));
        grid.append(cardEl);
      }
      pane.append(grid);
    },
  };
  const works: GuideScreen = {
    key: "defaults",
    tab: t("生效方式"),
    title: t("规则怎么生效"),
    build: (pane) => {
      const lib = el("div", "g-tip");
      const link = el("button", "g-link", t("{0} ↗", t("打开记忆库")));
      link.type = "button";
      link.addEventListener("click", go(() => navigate("library")));
      lib.append(icon("spark", { size: "sm" }), el("span", undefined, t("术语和固定译法请在「记忆库」中设置。")), link);
      pane.append(iconCards([
        { icon: "empty", title: t("一开始是空的"), text: t("每条规则都由您自己新建或导入。") },
        { icon: "laptop", title: t("只存在这台电脑上"), text: t("规则文件保存在本机。") },
        { icon: "pack", title: t("导入的默认不启用"), text: t("逐条检查后再打开。") },
        { icon: "panel", title: t("翻译时可以只这次不用"), text: t("翻译页右栏「我的规则」显示已启用几条。") },
      ], "four"), lib);
    },
  };
  return { label: PAGE_LABEL.rules, screens: [create, types, works] };
}

// ---------------------------------------------------------------------------
// 记忆库
// ---------------------------------------------------------------------------

function libraryGuide(): GuideContent {
  const how: GuideScreen = {
    key: "how",
    tab: t("怎么用"),
    title: t("记忆库怎么用"),
    lead: t("翻译过的句子会存起来，下次直接复用：译法前后一致，也更省钱。"),
    build: (pane) => {
      const captions: [string, string, string] = [
        t("翻译 Excel、Word 后，译过的句子自动存进记忆库"),
        t("下次遇到相同的句子，直接用存好的译法"),
        t("在这里修改译法或新增词条；固定的词条始终按您的译法翻译"),
      ];
      pane.append(
        stepCards(librarySteps(captions), captions),
        tips([t("点击「新增词条」，可以先把公司名、专业术语的固定译法存进来。")]),
      );
    },
  };
  const defaults: GuideScreen = {
    key: "defaults",
    tab: t("默认设置"),
    title: t("默认会存什么、用在哪里"),
    build: (pane) => {
      pane.append(iconCards([
        { icon: "save", title: t("自动保存"), text: t("Excel、Word 译过的句子") },
        { icon: "reuse", title: t("优先复用"), text: t("翻译 Excel、Word 和 CAD 图纸时") },
        { icon: "pin", title: t("固定词条始终采用"), text: t("手动新增的词条在句中出现时也采用；清洗和自动更新都不改它") },
        { icon: "mixed", title: t("不保存"), text: t("语言混杂或识别不准的内容：照常翻译，只是不存") },
      ], "four"), el("p", "g-foot-note", t("记忆库按语言对分开保存；右上角可以切换语言对。")));
    },
  };
  return { label: PAGE_LABEL.library, screens: [how, defaults] };
}

// ---------------------------------------------------------------------------
// 扩展
// ---------------------------------------------------------------------------

function extensionsGuide(go: Go): GuideContent {
  const extTypes = surfaceDescriptors().filter((item) => !item.builtin && isExtSurface(item.key));
  const typeNames = ["Excel", "Word", ...extTypes.map((item) => localizedText(item.label, item.key.slice(4)))];
  const how: GuideScreen = {
    key: "how",
    tab: t("怎么用"),
    title: t("扩展怎么用"),
    lead: t("扩展让 Translator 支持更多文件类型。打开后侧栏会多出一页，用法和 Word 页一样。"),
    build: (pane) => {
      const captions: [string, string, string] = [
        t("在「文件类型」里打开要用的类型；没有的点击「添加扩展…」安装"),
        t("侧栏出现新的一页"),
        t("把文件拖进去，选好语言后开始翻译"),
      ];
      pane.append(stepCards(extensionSteps({ tab: t("文件类型"), add: t("添加扩展…"), types: typeNames }, captions), captions));
    },
  };
  const builtin: GuideScreen = {
    key: "builtin",
    tab: t("已内置"),
    title: t("已经内置了什么"),
    build: (pane) => {
      const types = el("div", "g-col yes");
      types.append(iconHead("file", t("文件类型")));
      const typeItems: Item[] = extTypes.map((item) => ({
        text: localizedText(item.label, item.key.slice(4)),
        where: item.extensions.join(" "),
      }));
      types.append(itemList(typeItems.length ? typeItems : [{ text: t("PPT、文本、字幕") }], "ok"));
      const comps = el("div", "g-col yes");
      comps.append(iconHead("plug", t("组件")), itemList([
        { text: t("PDF 处理组件、段落重排组件：PDF 翻译用") },
        { text: t("文字识别组件：图纸 PDF 里变成线条的文字要用它识别") },
        { text: t("图纸转换工具：读写 DWG 图纸") },
      ], "ok"), el("p", "g-foot-note", t("缺哪个组件时，页面会提示一键安装。")));
      const agents = el("div", "g-col yes");
      const link = el("button", "g-link", t("{0} ↗", t("智能体接入")));
      link.type = "button";
      link.addEventListener("click", go(() => navigate("extensions", { tab: "agents" })));
      agents.append(iconHead("agent", t("智能体接入")), itemList([{ text: t("让 Claude 等 AI 助手直接调用 Translator 翻译文件。") }], "ok"), link);
      const cols = el("div", "g-cols three");
      cols.append(types, comps, agents);
      pane.append(cols);
    },
  };
  return { label: PAGE_LABEL.extensions, screens: [how, builtin] };
}

// ---------------------------------------------------------------------------

export function guideContent(id: GuideId, go: Go): GuideContent {
  if (id === "rules") return rulesGuide(go);
  if (id === "library") return libraryGuide();
  if (id === "extensions") return extensionsGuide(go);
  return translateGuide(id, go);
}
