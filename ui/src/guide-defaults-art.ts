// 翻译页「默认会翻译什么」：每项一张「原文 → 结果」小图（maple 2026-12-05 13:59：要像「我的规则」那样一看就懂）。
// 左边是原文，右边是翻译后的样子；保持原样的项右边是灰底、内容不变。
// 示例内容固定为「中文 → 法文」，和规则页、PDF / CAD 的插图一致；跟随深浅色。

import { escapeAttr } from "./guide-methods";
import { fitText } from "./guide-art";

const VB = "0 0 200 80";
const S = 4; // 左（原文）面板 x
const O = 112; // 右（结果）面板 x
const W = 84;

const wrap = (label: string, inner: string): string =>
  `<svg class="g-ill g-def-ill" viewBox="${VB}" role="img" aria-label="${escapeAttr(label)}">${inner}</svg>`;
const arrow = `<path class="gi-arr" d="M93 40h10"/><path class="gi-arrh" d="M109 40l-6 -4v8z"/>`;
const panel = (x: number, cls: string): string => `<rect class="${cls}" x="${x}" y="4" width="${W}" height="72" rx="6"/>`;
const mid = (x: number) => x + W / 2;
const T = (x: number, y: number, text: string, size = 8, cls = "gi-tb", max = 72): string => fitText(x, y, text, size, max, cls, "middle");
const L = (x: number, y: number, text: string, size = 8, cls = "gi-tb", max = 72): string => fitText(x, y, text, size, max, cls, "start");
const outCls = (translated: boolean) => (translated ? "gi-a" : "gi-tb");

/** 一个单元格（表格里的一格），文字居中。 */
function cell(x: number, y: number, w: number, h: number, text: string, cls = "gi-tb", fill = "gi-field", size = 8): string {
  return `<rect class="${fill}" x="${x}" y="${y}" width="${w}" height="${h}" rx="2"/>${T(x + w / 2, y + h / 2 + size * 0.36, text, size, cls, w - 6)}`;
}

/** 小表格：上面一格放示例文字，下面两格是别的内容。 */
function sheet(x: number, text: string, cls = "gi-tb", fill = "gi-field", size = 8): string {
  return `${cell(x + 8, 16, 68, 22, text, cls, fill, size)}
    <rect class="gi-field" x="${x + 8}" y="40" width="33" height="18" rx="2"/><rect class="gi-field" x="${x + 43}" y="40" width="33" height="18" rx="2"/>
    <rect class="gi-bar" x="${x + 14}" y="47" width="20" height="4" rx="2"/><rect class="gi-bar" x="${x + 49}" y="47" width="16" height="4" rx="2"/>`;
}

/** 一页纸（Word / PDF），里面的内容由 inner 画。 */
function page(x: number, inner = "", cls = "gi-paper"): string {
  return `<rect class="${cls}" x="${x + 20}" y="9" width="44" height="62" rx="3"/>${inner}`;
}
const lines = (x: number, y: number, n: number, w = 32, cls = "gi-bar"): string =>
  Array.from({ length: n }, (_, i) => `<rect class="${cls}" x="${x}" y="${y + i * 6}" width="${i === n - 1 ? w * 0.6 : w}" height="3" rx="1.5"/>`).join("");

/** 文件：图标 + 文件名。 */
function file(x: number, ext: string, name: string, cls: string): string {
  const fx = x + 30;
  return `<path class="gi-paper" d="M${fx} 12h18l7 7v26h-25z"/><path class="gi-thin" d="M${fx + 18} 12v7h7"/>
    <rect class="gi-extbg" x="${fx + 2}" y="33" width="21" height="8" rx="2"/>
    <text class="gi-ext" x="${fx + 12.5}" y="39.3" font-size="5.6" text-anchor="middle">${escapeAttr(ext)}</text>
    ${T(mid(x), 62, name, 8, cls, 76)}`;
}

/** 底部工作表标签。 */
function tabs(x: number, names: { text: string; cls: string; on?: boolean }[]): string {
  let cx = x + 6;
  return `<rect class="gi-field" x="${x + 6}" y="12" width="72" height="34" rx="3"/>${lines(x + 12, 19, 4, 58)}
    ${names.map((n) => {
      const w = names.length > 1 ? 35 : 52;
      const s = `<rect class="${n.on ? "gi-ringf" : "gi-field"}" x="${cx}" y="52" width="${w}" height="16" rx="3"/>${T(cx + w / 2, 63, n.text, 7, n.cls, w - 4)}`;
      cx += w + 2;
      return s;
    }).join("")}`;
}

/** CAD：一小块图纸（线条 + 一处文字）。 */
function drawing(x: number, inner: string): string {
  return `<rect class="gi-scan" x="${x + 6}" y="10" width="72" height="60" rx="3"/>
    <path class="gi-wall" d="M${x + 14} 22h28v26h-28z" style="stroke-width:1.2"/><path class="gi-l" d="M${x + 42} 35h30"/>${inner}`;
}

const sw = (x: number, y: number, on: boolean): string =>
  `<rect class="gi-sw${on ? "" : " off"}" x="${x}" y="${y}" width="22" height="12" rx="6"/><circle class="gi-knob" cx="${on ? x + 16 : x + 6}" cy="${y + 6}" r="4.2"/>`;

export interface DefArtLabels {
  /** 「_原文」这类界面上真的会出现的词，跟随界面语言。 */
  sourceSuffix: string;
  review: string;
  name: string;
}

/**
 * id：哪一项；on：这一项现在会不会翻译（输出项里表示开没开或选了哪种）。
 * 返回一整张 SVG。
 */
export function defaultArt(id: string, on: boolean, labels: DefArtLabels): string {
  const out = panel(O, on ? "gi-ok" : "gi-row");
  const src = panel(S, "gi-row");
  const both = (a: string, b: string) => wrap(labels.name, `${src}${a}${arrow}${out}${b}`);
  const c = outCls(on);
  switch (id) {
    // ---------------- Excel ----------------
    case "xl-cell":
      return both(sheet(S, "防火门"), sheet(O, "Porte coupe-feu", "gi-a", "gi-field", 7.5)); // i18n-ignore 示例文字
    case "xl-shape":
      return both(
        `<rect class="gi-field" x="${S + 10}" y="20" width="64" height="40" rx="12"/>${T(mid(S), 44, "注意防潮")}`, // i18n-ignore 示例文字
        `<rect class="gi-field" x="${O + 10}" y="20" width="64" height="40" rx="12"/>${T(mid(O), 44, "Craint l'humidité", 7.5, "gi-a", 58)}`, // i18n-ignore 示例文字
      );
    case "xl-sheetname":
      return both(tabs(S, [{ text: "材料表", cls: "gi-tb", on: true }]), tabs(O, [{ text: on ? "Matériaux" : "材料表", cls: c, on: true }])); // i18n-ignore 示例文字
    case "xl-formula":
      return both(
        `${L(S + 8, 20, "fx  =A2&\"号楼\"", 7, "gi-cap2", 70)}${cell(S + 8, 28, 68, 26, "1号楼")}`, // i18n-ignore 示例文字
        `${L(O + 8, 20, on ? "" : "fx  =A2&\"号楼\"", 7, "gi-cap2", 70)}${cell(O + 8, 28, 68, 26, on ? "Bâtiment 1" : "1号楼", c)}`, // i18n-ignore 示例文字
      );
    case "xl-number":
      return both(
        `${cell(S + 8, 14, 68, 16, "2024-05-01", "gi-code")}${cell(S + 8, 32, 68, 16, "KX-2041", "gi-code")}${cell(S + 8, 50, 68, 16, "www.acme.fr", "gi-code", "gi-field", 7)}`,
        `${cell(O + 8, 14, 68, 16, "2024-05-01", "gi-code")}${cell(O + 8, 32, 68, 16, "KX-2041", "gi-code")}${cell(O + 8, 50, 68, 16, "www.acme.fr", "gi-code", "gi-field", 7)}`,
      );
    case "xl-comment": {
      const note = (x: number, text: string, cls: string) => `${cell(x + 6, 30, 40, 22, "12")}<path class="gi-redf" d="M${x + 40} 30h6v6z"/>
        <rect class="gi-flag" x="${x + 34}" y="10" width="46" height="22" rx="3"/>${T(x + 57, 24, text, 7.5, cls, 42)}`;
      return both(note(S, "请核对", "gi-tb"), note(O, on ? "À vérifier" : "请核对", c)); // i18n-ignore 示例文字
    }
    case "filename-xlsx":
      return both(file(S, "XLSX", "报价单.xlsx", "gi-tb"), file(O, "XLSX", on ? "Devis.xlsx" : "报价单.xlsx", c)); // i18n-ignore 示例文字
    case "filename-docx":
      return both(file(S, "DOCX", "技术方案.docx", "gi-tb"), file(O, "DOCX", on ? "Offre technique.docx" : "技术方案.docx", c)); // i18n-ignore 示例文字
    case "filename-pdf":
      return both(file(S, "PDF", "说明书.pdf", "gi-tb"), file(O, "PDF", on ? "Notice.pdf" : "说明书.pdf", c)); // i18n-ignore 示例文字
    case "filename-dwg":
      return both(file(S, "DWG", "一层平面.dwg", "gi-tb"), file(O, "DWG", on ? "Plan RDC.dwg" : "一层平面.dwg", c)); // i18n-ignore 示例文字
    case "xl-bilingual":
      // on = 双语对照；off = 仅译文
      return wrap(labels.name, `${src}${cell(S + 8, 26, 68, 28, "防火门")}${arrow}${panel(O, "gi-ok")} // i18n-ignore 示例文字
        <rect class="gi-field" x="${O + 8}" y="${on ? 18 : 26}" width="68" height="${on ? 44 : 28}" rx="2"/>
        ${on ? `${T(mid(O), 34, "防火门", 8, "gi-tb")}${T(mid(O), 52, "Porte coupe-feu", 7.5, "gi-a", 62)}` : T(mid(O), 43, "Porte coupe-feu", 7.5, "gi-a", 62)}`); // i18n-ignore 示例文字
    case "xl-keeporiginal":
      return both(tabs(S, [{ text: "Sheet1", cls: "gi-tb", on: true }]), tabs(O, [{ text: "Sheet1", cls: "gi-a", on: true }, { text: `Sheet1${labels.sourceSuffix}`, cls: "gi-tb" }]));
    case "xl-reviewmark":
      return both(sheet(S, "防火门"), `${cell(O + 8, 16, 68, 22, "Porte", "gi-a", "gi-flag")} // i18n-ignore 示例文字
        <rect class="gi-field" x="${O + 8}" y="40" width="33" height="18" rx="2"/><rect class="gi-field" x="${O + 43}" y="40" width="33" height="18" rx="2"/>`); // i18n-ignore 示例文字

    // ---------------- Word ----------------
    case "wd-body":
      return both(
        page(S, `${L(S + 25, 19, "设备说明", 6.5, "gi-tb", 34)}${lines(S + 25, 24, 3)}<rect class="gi-field" x="${S + 25}" y="44" width="34" height="18"/><path class="gi-thin" d="M${S + 25} 53h34M${S + 42} 44v18"/>`), // i18n-ignore 示例文字
        page(O, `${L(O + 25, 19, "Description", 6.5, "gi-a", 34)}${lines(O + 25, 24, 3, 32, "gi-pin")}<rect class="gi-field" x="${O + 25}" y="44" width="34" height="18"/><path class="gi-thin" d="M${O + 25} 53h34M${O + 42} 44v18"/>`),
      );
    case "wd-boxes": {
      const p = (x: number, cls: string, bar: string) => page(x, `${lines(x + 25, 15, 2, 32, bar)}<rect class="gi-field" x="${x + 26}" y="28" width="32" height="16" rx="2" style="stroke:var(--accent)"/>${lines(x + 30, 33, 2, 24, bar)}
        <path class="gi-thin" d="M${x + 25} 56h14"/>${lines(x + 25, 60, 2, 32, bar)}<text class="${cls}" x="${x + 59}" y="20" font-size="6">1</text>`);
      return both(p(S, "gi-tb", "gi-bar"), p(O, "gi-a", "gi-pin"));
    }
    case "wd-header": {
      const p = (x: number, text: string, cls: string) => page(x, `<rect class="gi-seg" x="${x + 21}" y="10" width="42" height="11"/>${T(x + 42, 18, text, 6.5, cls, 38)}${lines(x + 25, 28, 5)}${T(x + 42, 67, "- 3 -", 5.5, "gi-t")}`);
      return both(p(S, "第三章 安装", "gi-tb"), p(O, on ? "Chap. 3 Installation" : "第三章 安装", c)); // i18n-ignore 示例文字
    }
    case "wd-cover": {
      const p = (x: number, title: string, toc: string, cls: string) => page(x, `${T(x + 42, 28, title, 7.5, cls, 38)}<rect class="gi-bar" x="${x + 30}" y="33" width="24" height="2.5"/>${L(x + 25, 50, toc, 6, cls, 34)}${lines(x + 25, 54, 3)}`);
      return both(p(S, "技术方案", "目录", "gi-tb"), p(O, on ? "Offre technique" : "技术方案", on ? "Sommaire" : "目录", c)); // i18n-ignore 示例文字
    }
    case "wd-pagenum": {
      const p = (x: number) => page(x, `${lines(x + 25, 16, 6)}${T(x + 42, 66, "- 3 -", 6.5, "gi-tb")}`);
      return both(p(S), p(O));
    }
    case "wd-bilingual":
      return wrap(labels.name, `${src}${page(S, `${lines(S + 25, 16, 3)}${lines(S + 25, 40, 3)}`)}${arrow}${panel(O, "gi-ok")}
        ${page(O, on ? `${lines(O + 25, 14, 2)}${lines(O + 25, 27, 2, 32, "gi-pin")}${lines(O + 25, 42, 2)}${lines(O + 25, 55, 2, 32, "gi-pin")}` : `${lines(O + 25, 16, 3, 32, "gi-pin")}${lines(O + 25, 40, 3, 32, "gi-pin")}`)}`);
    case "wd-numbering": {
      const p = (x: number, a: string, b: string, cls: string) => page(x, `<text class="gi-hlbar-t" x="${x + 25}" y="22" font-size="6.5" style="fill:var(--accent);font-weight:700">1.1</text>${L(x + 36, 22, a, 6.5, cls, 24)}
        <text x="${x + 25}" y="38" font-size="6.5" style="fill:var(--accent);font-weight:700">1.2</text>${L(x + 36, 38, b, 6.5, cls, 24)}
        <rect class="gi-chk" x="${x + 26}" y="50" width="12" height="12" rx="2"/><path class="gi-tick" d="M${x + 29} 56l2 2l4 -4"/>${lines(x + 42, 54, 1, 16)}`);
      return both(p(S, "安装", "调试", "gi-tb"), p(O, "Pose", "Réglage", "gi-a")); // i18n-ignore 示例文字
    }
    case "wd-highlight":
      return both(page(S, lines(S + 25, 16, 7)), page(O, `${lines(O + 25, 16, 2, 32, "gi-pin")}<rect class="gi-flag" x="${O + 23}" y="27" width="38" height="11" rx="1"/>${lines(O + 25, 31, 1, 32, "gi-pin")}${lines(O + 25, 44, 3, 32, "gi-pin")}`));

    // ---------------- PDF ----------------
    case "pdf-reflow":
      return both(page(S, `${L(S + 25, 19, "说明", 6.5, "gi-tb", 34)}${lines(S + 25, 24, 4)}<rect class="gi-field" x="${S + 25}" y="50" width="34" height="14"/>`), // i18n-ignore 示例文字
        `${page(O, `${L(O + 25, 19, "Notice", 6.5, "gi-a", 34)}${lines(O + 25, 24, 4, 32, "gi-pin")}<rect class="gi-field" x="${O + 25}" y="50" width="34" height="14"/>`)}<rect class="gi-extbg" x="${O + 54}" y="56" width="22" height="10" rx="2"/><text class="gi-ext" x="${O + 65}" y="63.3" font-size="6" text-anchor="middle">DOCX</text>`);
    case "pdf-inplace":
      return both(drawing(S, L(S + 45, 31, "防火门", 7.5, "gi-tb", 30)), drawing(O, L(O + 45, 31, "Porte CF", 7, "gi-a", 30))); // i18n-ignore 示例文字
    case "pdf-scan": {
      const p = (x: number, text: string, cls: string) => `<rect class="gi-scan" x="${x + 20}" y="9" width="44" height="62" rx="3" transform="rotate(-3 ${x + 42} 40)"/>${T(x + 42, 26, text, 7, cls, 38)}${lines(x + 26, 34, 4)}<circle class="gi-l" cx="${x + 54}" cy="60" r="5"/>`;
      return both(p(S, "检验报告", "gi-tb"), p(O, "Rapport d'essai", "gi-a")); // i18n-ignore 示例文字
    }
    case "pdf-imageall": {
      const p = (x: number, text: string, cls: string) => `<rect class="gi-field" x="${x + 10}" y="12" width="64" height="56" rx="3"/><path class="gi-l" d="M${x + 14} 62l14 -16l10 10l8 -6l16 12"/><circle class="gi-l" cx="${x + 60}" cy="26" r="5"/>${T(x + 34, 26, text, 7.5, cls, 36)}`;
      return both(p(S, "出口", "gi-tb"), p(O, "Sortie", "gi-a")); // i18n-ignore 示例文字
    }
    case "pdf-imagefile": {
      const p = (x: number, text: string, cls: string) => `<rect class="gi-field" x="${x + 10}" y="12" width="64" height="56" rx="3"/><path class="gi-l" d="M${x + 14} 62l14 -16l10 10l8 -6l16 12"/>${T(x + 42, 30, text, 7.5, cls, 56)}
        <rect class="gi-extbg" x="${x + 50}" y="14" width="20" height="9" rx="2"/><text class="gi-ext" x="${x + 60}" y="20.6" font-size="5.6" text-anchor="middle">PNG</text>`;
      return both(p(S, "禁止吸烟", "gi-tb"), p(O, on ? "Interdit de fumer" : "禁止吸烟", c)); // i18n-ignore 示例文字
    }
    case "pdf-formula": {
      const p = (x: number) => page(x, `<text class="gi-tb" x="${x + 42}" y="26" font-size="9" text-anchor="middle" font-style="italic">Σ x² / n</text>
        <rect class="gi-bar" x="${x + 27}" y="52" width="6" height="12"/><rect class="gi-bar" x="${x + 36}" y="44" width="6" height="20"/><rect class="gi-bar" x="${x + 45}" y="48" width="6" height="16"/><path class="gi-thin" d="M${x + 25} 64h34"/>`);
      return both(p(S), p(O));
    }
    case "pdf-merge":
      return wrap(labels.name, `${src}${[0, 1, 2].map((i) => `<rect class="gi-paper" x="${S + 14 + i * 12}" y="${12 + i * 6}" width="32" height="44" rx="2"/>${T(S + 30 + i * 12, 40 + i * 6, String(i + 1), 9, "gi-t")}`).join("")}${arrow}${panel(O, "gi-ok")}
        ${page(O, `${lines(O + 25, 16, 5, 32, "gi-pin")}`)}<rect class="gi-extbg" x="${O + 54}" y="56" width="20" height="10" rx="2"/><text class="gi-ext" x="${O + 64}" y="63.3" font-size="6" text-anchor="middle">PDF</text>`);
    case "pdf-compress":
      return wrap(labels.name, `${src}${page(S, lines(S + 25, 16, 6))}${arrow}${panel(O, on ? "gi-ok" : "gi-row")}
        <rect class="gi-paper" x="${O + 14}" y="12" width="30" height="44" rx="2"/>${lines(O + 18, 18, 4, 22)}<rect class="gi-paper" x="${O + 50}" y="30" width="20" height="28" rx="2"/>${lines(O + 53, 35, 3, 14)}
        ${T(O + 29, 68, "12 MB", 7, "gi-t")}${T(O + 60, 68, "3 MB", 7, on ? "gi-a" : "gi-t")}`);
    case "pdf-bilingual":
      return wrap(labels.name, `${src}${page(S, lines(S + 25, 16, 6))}${arrow}${panel(O, on ? "gi-ok" : "gi-row")}
        <rect class="gi-paper" x="${O + 10}" y="14" width="30" height="44" rx="2"/>${lines(O + 14, 20, 5, 22)}<rect class="gi-paper" x="${O + 44}" y="14" width="30" height="44" rx="2"/>${lines(O + 48, 20, 5, 22, "gi-pin")}`);
    case "pdf-review":
      return wrap(labels.name, `${src}${page(S, lines(S + 25, 16, 7, 32, "gi-pin"))}${arrow}${panel(O, on ? "gi-ok" : "gi-row")}
        ${page(O, lines(O + 25, 16, 7, 32, "gi-pin"))}<circle class="gi-db" cx="${O + 56}" cy="48" r="10" style="fill:var(--surface)"/><path class="gi-wall" d="M${O + 63} 55l8 8" style="stroke-width:2.4"/>
        ${on ? `<circle class="gi-okc" cx="${O + 56}" cy="48" r="6"/><path class="gi-tick2" d="M${O + 53} 48l2 2l4 -4"/>` : `<path class="gi-l" d="M${O + 52} 48h8"/>`}`);

    // ---------------- CAD ----------------
    case "cad-text":
      return both(drawing(S, `${L(S + 45, 31, "防火门", 7.5, "gi-tb", 30)}${T(S + 28, 62, "注：门高2.1m", 6.5)}`), drawing(O, `${L(O + 45, 31, "Porte CF", 7, "gi-a", 30)}${T(O + 30, 62, "N.B. : H 2,1 m", 6.5, "gi-a", 40)}`)); // i18n-ignore 示例文字
    case "cad-block": {
      const p = (x: number, text: string, cls: string) => `<rect class="gi-scan" x="${x + 6}" y="10" width="72" height="60" rx="3"/>
        <rect class="gi-miss" x="${x + 14}" y="20" width="56" height="40" rx="3" style="stroke:var(--accent)"/><path class="gi-wall" d="M${x + 22} 50v-20h14" style="stroke-width:1.2"/><path class="gi-l" d="M${x + 22} 30a14 14 0 0 1 14 14"/>${T(x + 54, 46, text, 7.5, cls, 30)}`;
      return both(p(S, "门 D1", "gi-tb"), p(O, on ? "Porte D1" : "门 D1", c)); // i18n-ignore 示例文字
    }
    case "cad-frame": {
      const p = (x: number, text: string, cls: string, locked: boolean) => `<rect class="gi-scan" x="${x + 6}" y="10" width="72" height="60" rx="3"/><path class="gi-l" d="M${x + 14} 18h24v22h-24z"/>
        <rect class="gi-field" x="${x + 34}" y="46" width="40" height="20" rx="1"/>${T(x + 54, 59, text, 7, cls, 36)}${locked ? `<g transform="translate(${x + 64} 34)"><rect class="gi-lock" x="0" y="5" width="9" height="8" rx="2"/><path class="gi-l" d="M2 5V3.3a2.5 2.5 0 0 1 5 0V5" style="stroke:var(--ink-2)"/></g>` : ""}`;
      return both(p(S, "一层平面图", "gi-tb", false), p(O, on ? "Plan RDC" : "一层平面图", c, !on)); // i18n-ignore 示例文字
    }
    case "cad-lines": {
      const p = (x: number) => `<rect class="gi-scan" x="${x + 6}" y="10" width="72" height="60" rx="3"/><path class="gi-wall" d="M${x + 16} 24h52v30h-52z" style="stroke-width:1.2"/>
        <path class="gi-l" d="M${x + 16} 62h52M${x + 16} 59v6M${x + 68} 59v6"/>${T(x + 42, 60, "2400", 7, "gi-code")}<path class="gi-thin" d="M${x + 42} 24v30" style="stroke-dasharray:3 2"/>`;
      return both(p(S), p(O));
    }
    case "cad-display": {
      // on = 双语对照；off = 仅译文
      const body = on
        ? `${L(O + 45, 26, "防火门", 6.5, "gi-tb", 30)}${L(O + 45, 44, "Porte CF", 6.5, "gi-a", 30)}` // i18n-ignore 示例文字
        : L(O + 45, 31, "Porte CF", 7, "gi-a", 30);
      return wrap(labels.name, `${src}${drawing(S, L(S + 45, 31, "防火门", 7.5, "gi-tb", 30))}${arrow}${panel(O, "gi-ok")}${drawing(O, body)}`); // i18n-ignore 示例文字
    }
    case "cad-fit": {
      const p = (x: number, inner: string) => `<rect class="gi-scan" x="${x + 6}" y="10" width="72" height="60" rx="3"/><path class="gi-wall" d="M${x + 14} 26h56v28h-56z" style="stroke-width:1.2"/>${inner}`;
      return both(p(S, T(S + 42, 44, "防火门", 9)), p(O, on ? T(O + 42, 43, "Porte coupe-feu", 7, "gi-a", 50) : `<text class="gi-a" x="${O + 18}" y="44" font-size="9">Porte coupe-feu</text><path class="gi-bad" d="M${O + 66} 18v44"/>`)); // i18n-ignore 示例文字
    }
    case "cad-dwg": {
      const f = (x: number, y: number, ext: string) => `<path class="gi-paper" d="M${x} ${y}h16l6 6v22h-22z"/><rect class="gi-extbg" x="${x + 2}" y="${y + 16}" width="18" height="8" rx="2"/><text class="gi-ext" x="${x + 11}" y="${y + 22.3}" font-size="5.4" text-anchor="middle">${ext}</text>`;
      return wrap(labels.name, `${src}${f(S + 12, 12, "DXF")}${f(S + 50, 12, "DWG")}${f(S + 31, 44, "DWG")}${arrow}${panel(O, "gi-ok")}
        ${f(O + 12, 12, "DXF")}<circle class="gi-okc" cx="${O + 40}" cy="24" r="6"/><path class="gi-tick2" d="M${O + 37} 24l2 2l4 -4"/>
        ${f(O + 12, 44, "DWG")}<rect class="gi-pillok" x="${O + 38}" y="50" width="40" height="16" rx="8"/><path class="gi-l" d="M${O + 46} 55a4 4 0 1 1 0 6M${O + 46} 55l-2 2M${O + 46} 55l2 2" style="stroke:var(--accent)"/><path class="gi-l" d="M${O + 56} 58h16" style="stroke:var(--accent)"/>`);
    }
    default:
      return wrap(labels.name, `${src}${arrow}${out}`);
  }
}

/** 扩展页：一个右栏开关 / 选项，画成开关或下拉框（扩展的选项含义各不相同，不画原文 → 结果）。 */
export function optionArt(kind: "toggle" | "choice", on: boolean, value: string, name: string): string {
  const inner = kind === "toggle"
    ? `<rect class="gi-row" x="40" y="14" width="120" height="52" rx="8"/><g transform="translate(76 24) scale(2)">${sw(0, 4, on)}</g>`
    : `<rect class="gi-row" x="24" y="14" width="152" height="52" rx="8"/><rect class="gi-field" x="38" y="28" width="124" height="24" rx="5"/>${fitText(48, 44, value, 9, 92, "gi-tb")}<path class="gi-l" d="M148 38l4 4l4 -4"/>`;
  return `<svg class="g-ill g-def-ill" viewBox="${VB}" role="img" aria-label="${escapeAttr(name)}">${inner}</svg>`;
}
