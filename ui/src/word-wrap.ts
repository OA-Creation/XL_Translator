// 中文按词换行：界面上的中文只在词和词之间、标点后面换行，不把「程序自动」拆成「程序自 / 动」。
//
// 浏览器默认在任意两个汉字之间都能断行。Chromium 的 word-break: auto-phrase 只支持日文，
// macOS 的 WKWebView 也没有按词断的写法，所以这里自己分词（Intl.Segmenter，Chromium 和
// WebKit 都自带中文词典），在词与词之间插 <wbr>，再配合 app.css 里 body 的
// word-break: keep-all（汉字之间默认不断，只在 <wbr>、空格、标点处断）。
// 一个词本身比一整行还宽时，overflow-wrap: break-word 兜底照常在字间断开，不会伸出框外。
//
// 做法：盯着整页 DOM（MutationObserver），新出现或改了字的文字节点里有汉字就切开：
//   原文字节点留着，只保留第一个词组，后面的词组接成 <wbr> + 新文字节点。
//   原节点被代码改了字（nodeValue / textContent）时，先收回后面接的节点再重切。
// textContent / innerText 读出来和原文一样（<wbr> 没有文字）。morph.ts 原地更新前会先调
// restoreWordBreaks 把切开的节点并回原样，再按原来的规则比较。

const HAN = /\p{Script=Han}/u;
/** 不能放在行首的：中文和英文的收尾标点、后引号、省略号、破折号、百分号。 */
const NO_LINE_START = /^[，。、；：？！）」』》〉】〕〗”’…—～·%‰,.;:?!)\]}'"]/u;
/** 不能放在行尾的：开头的括号和引号。 */
const NO_LINE_END = /[（「『《〈【〔〖“‘([{]$/u;
/** 单独成词时跟着前一个词走的字（「翻译的」「好了」不在「的」「了」前断）。 */
const CLINGY = /^[的了着过吗呢吧啊呀嘛地得们]$/u;
/** 单独成词时和后一个词连着的字（「未 / 开始」「已 / 完成」不在中间断）。 */
const PREFIX = /[未已]/u;
/** 这些地方的字不动：代码、可编辑区、图形里的字。 */
const SKIP = "script, style, textarea, pre, code, svg, [contenteditable], .no-word-wrap";
/**
 * 界面常用词，分词词典会切开它们（「单元 / 格」「工作 / 表」「审 / 校」），这里整个不拆。
 * 新加界面用词被切开时（ui_text_fit_check 的「中文词中间断行」看不出来，词典认为那是词界），往这里加。
 */
export const KEEP_WORDS = [
  "单元格", "工作表", "工作簿", "工作区", "记忆库", "术语表", "文本框", "文件夹", "页眉", "页脚", // i18n-ignore
  "审校", "进行中", "排队中", "翻译中", "读取中", "处理中", "导入中", "导出中", // i18n-ignore
];
const KEEP_RE = new RegExp(KEEP_WORDS.join("|"), "gu");

interface Split {
  /** 切开前的全文。 */
  full: string;
  /** 切开后原节点里留的第一段。 */
  first: string;
  /** 接在原节点后面的 <wbr> 和文字节点。 */
  extras: Node[];
}

const splits = new WeakMap<Text, Split>();
/** 切出来的后几段文字节点：本身不再切。 */
const pieces = new WeakSet<Text>();

let segmenter: Intl.Segmenter | null | undefined;
function getSegmenter(): Intl.Segmenter | null {
  if (segmenter === undefined) {
    segmenter = typeof Intl !== "undefined" && "Segmenter" in Intl ? new Intl.Segmenter("zh", { granularity: "word" }) : null;
  }
  return segmenter;
}

/** 把一段文字切成可以分行的几段：只在至少一边是汉字的词界处断，且守住行首行尾禁则。 */
export function phraseChunks(text: string): string[] {
  const seg = getSegmenter();
  if (!seg || !HAN.test(text)) return [text];
  // KEEP_WORDS 里每个词内部的位置都不许断。
  const keep = new Set<number>();
  for (const match of text.matchAll(KEEP_RE)) {
    for (let i = 1; i < match[0].length; i += 1) keep.add((match.index ?? 0) + i);
  }
  const chunks: string[] = [];
  let current = "";
  for (const { segment, index } of seg.segment(text)) {
    if (!current) {
      current = segment;
      continue;
    }
    const prevChar = current.slice(-1);
    const nextChar = segment[0];
    const breakable =
      (HAN.test(prevChar) || HAN.test(nextChar)) &&
      !/\s/u.test(prevChar) &&
      !/\s/u.test(nextChar) &&
      !NO_LINE_START.test(segment) &&
      !NO_LINE_END.test(current) &&
      !CLINGY.test(segment) &&
      !PREFIX.test(prevChar) &&
      !keep.has(index) &&
      // 数字和后面的量词、单位连着（「7 项」「3页」）。
      !(/\p{N}$/u.test(current) && HAN.test(nextChar) && segment.length === 1);
    if (breakable) {
      chunks.push(current);
      current = segment;
    } else {
      current += segment;
    }
  }
  if (current) chunks.push(current);
  return chunks;
}

/**
 * 本来就不换行的元素（white-space: nowrap / pre，表头、状态徽章、按钮）里不插断行点：
 * Chromium（Windows 版的 WebView2 同内核）在 nowrap 里也会在 <wbr> 处断行，
 * 「单元格外内容」「未开始」就被拆成两三行。white-space 会继承，看父元素的计算样式就够。
 */
function noWrap(parent: Element): boolean {
  const style = getComputedStyle(parent);
  const mode = (style as CSSStyleDeclaration & { textWrapMode?: string }).textWrapMode;
  if (mode === "nowrap") return true;
  return /^(nowrap|pre)$/.test(style.whiteSpace);
}

function skipped(node: Text): boolean {
  const parent = node.parentElement;
  return !parent || parent.closest(SKIP) !== null;
}

function unsplit(node: Text, info: Split): void {
  for (const extra of info.extras) extra.parentNode?.removeChild(extra);
  splits.delete(node);
}

function splitText(node: Text): void {
  if (pieces.has(node) || !node.isConnected) return;
  const value = node.nodeValue ?? "";
  const info = splits.get(node);
  if (info) {
    if (value === info.first) return;
    // 代码改了这个节点的字：后面接的旧词组作废。
    unsplit(node, info);
  }
  if (value.length < 2 || !HAN.test(value) || skipped(node)) return;
  const chunks = phraseChunks(value);
  if (chunks.length < 2) return;
  const doc = node.ownerDocument;
  const extras: Node[] = [];
  const fragment = doc.createDocumentFragment();
  for (const chunk of chunks.slice(1)) {
    const piece = doc.createTextNode(chunk);
    pieces.add(piece);
    extras.push(doc.createElement("wbr"), piece);
  }
  fragment.append(...extras);
  node.nodeValue = chunks[0];
  node.parentNode?.insertBefore(fragment, node.nextSibling);
  splits.set(node, { full: value, first: chunks[0], extras });
}

/** 收集 root 里要切的文字节点（不改 DOM）。 */
function collect(root: Node, into: Text[]): void {
  if (root.nodeType === Node.TEXT_NODE) {
    into.push(root as Text);
    return;
  }
  if (root.nodeType !== Node.ELEMENT_NODE && root.nodeType !== Node.DOCUMENT_FRAGMENT_NODE) return;
  if (root instanceof Element && root.closest(SKIP)) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!pieces.has(node as Text) && HAN.test(node.nodeValue ?? "")) into.push(node as Text);
  }
}

/**
 * 一批一起切：先把每个节点要不要切都判断完（只读样式，浏览器算一次样式），再统一改 DOM。
 * 边判断边插 <wbr> 会让每个节点的 getComputedStyle 都重算一遍样式，长表格会卡。
 */
function splitAll(nodes: Text[]): void {
  const nowrapCache = new Map<Element, boolean>();
  const keep = nodes.filter((node) => {
    const parent = node.parentElement;
    if (!parent) return true;
    let flag = nowrapCache.get(parent);
    if (flag === undefined) {
      flag = noWrap(parent);
      nowrapCache.set(parent, flag);
    }
    if (flag) {
      // 不切，但代码改过字的旧切法要收回，免得留着上一版的后半截。
      const info = splits.get(node);
      if (info && node.nodeValue !== info.first) unsplit(node, info);
    }
    return !flag;
  });
  keep.forEach(splitText);
}

/** 把 parent 下一层切开的文字节点并回原样（morph.ts 比较子节点前调用）。 */
export function restoreWordBreaks(parent: Node): void {
  for (const child of Array.from(parent.childNodes)) {
    if (child.nodeType !== Node.TEXT_NODE) continue;
    const info = splits.get(child as Text);
    if (!info) continue;
    unsplit(child as Text, info);
    (child as Text).nodeValue = info.full;
  }
}

let observer: MutationObserver | null = null;

/** 立刻切好 root 里的字。要按内容大小定位的浮层在量尺寸前调用：等监听来切，切完行数会变，位置就偏了。 */
export function applyWordBreaks(root: Node): void {
  if (!observer) return;
  const nodes: Text[] = [];
  collect(root, nodes);
  splitAll(nodes);
}

export function installWordWrap(root: HTMLElement = document.body): void {
  if (observer || !getSegmenter()) return;
  observer = new MutationObserver((records) => {
    const nodes: Text[] = [];
    for (const record of records) {
      if (record.type === "characterData") {
        nodes.push(record.target as Text);
      } else {
        record.addedNodes.forEach((node) => collect(node, nodes));
      }
    }
    splitAll(nodes);
    // 自己插 <wbr> 产生的变动不用再看一遍。
    observer?.takeRecords();
  });
  const nodes: Text[] = [];
  collect(root, nodes);
  splitAll(nodes);
  observer.observe(root, { childList: true, characterData: true, subtree: true });
}
