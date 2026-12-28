#!/usr/bin/env node
/**
 * 动画统一规范（2026-12）的静态检查，不开浏览器，几十毫秒跑完。
 *
 * 1. 样式文件里的动画、过渡时长只能引用 tokens.css 的档位（var(--t-*)）。
 *    例外：循环动画（infinite）的周期不是动效时长，可以写死；animation-delay 不管（错落、接着播用的）；
 *    「减少动效」那一段的 1ms / 0ms；行尾注释写了 motion-ok 并说明原因的。
 * 2. 弹窗、弹出层、提示条、气泡不许直接 .remove()：一律走 motion.ts 的 leaveAndRemove，关上时才有退场。
 *    暂时放过的文件写在 PENDING 里，并写明原因和什么时候接上。
 * 3. 转圈只用 app.css 里共用的画法，减少动效时照转。
 *
 * 用法（仓库根目录或 ui/）：node tests/ui_motion_static.test.mjs
 */
import { readFileSync, readdirSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SRC = path.join(ROOT, "ui", "src");

function walk(dir, ext, out = []) {
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) walk(full, ext, out);
    else if (name.endsWith(ext)) out.push(full);
  }
  return out;
}

const problems = [];
const rel = (file) => path.relative(ROOT, file);

// ---------------------------------------------------------------------------
// 1. 写死的时长
// ---------------------------------------------------------------------------
const TIME = /(?<![\w-])(-?\d*\.?\d+)(ms|s)\b/g;

/** 一条 transition / animation 声明里每一段（逗号分开）的「时长」= 第一个时间值；第二个是延迟，不管。 */
function hardCodedDurations(property, value) {
  if (/infinite/.test(value)) return [];
  const found = [];
  for (const part of value.split(/,(?![^(]*\))/)) {
    if (property.endsWith("-delay")) continue;
    const withoutCalc = part.replace(/calc\([^)]*\)/g, "");
    const first = [...withoutCalc.matchAll(TIME)][0];
    if (first) found.push(first[0]);
  }
  return found;
}

for (const file of walk(SRC, ".css")) {
  const raw = readFileSync(file, "utf8").split("\n");
  const text = readFileSync(file, "utf8").replace(/\/\*[\s\S]*?\*\//g, (comment) => comment.replace(/[^\n]/g, " "));
  const lines = text.split("\n");
  lines.forEach((line, index) => {
    // 行尾写了 motion-ok 注释的是「停留多久」这类不是动效时长的值（例如强调描边停 2 秒再淡掉）。
    if (/motion-reduced/.test(line) || /motion-ok/.test(raw[index] ?? "")) return;
    for (const match of line.matchAll(/(?:^|[;{\s])((?:transition|animation)(?:-duration|-delay)?)\s*:\s*([^;{}]+)/g)) {
      const [, property, value] = match;
      for (const literal of hardCodedDurations(property, value)) {
        problems.push(`${rel(file)}:${index + 1} ${property} 写死了 ${literal}，请改用 var(--t-fast / --t-base / --t-page / --t-slow / --t-pop / --t-out-*)`);
      }
    }
  });
}

// ---------------------------------------------------------------------------
// 2. 浮层直接 .remove()
// ---------------------------------------------------------------------------
/** 暂时还没接上退场的文件。等对应的 PR 合并后接上，再从这里删掉。 */
const PENDING = new Map([
]);
// 认得出 overlay.remove()、activeTip.element.remove()、scanToasts.get(x)?.remove()、tipEl.remove() 这些写法。
const FLOATING = /\b\w*(overlay|toast|menu|pop|popover|panel|tip|backdrop|dialog)s?(El|Node)?(\.element|\.get\([^)]*\))?\??\.remove\(\)/i;

for (const file of walk(SRC, ".ts")) {
  if (PENDING.has(rel(file))) continue;
  readFileSync(file, "utf8").split("\n").forEach((line, index) => {
    if (/^\s*(\/\/|\*)/.test(line)) return;
    const match = line.match(FLOATING);
    if (match) problems.push(`${rel(file)}:${index + 1} ${match[0]} 会让浮层一帧消失，请改用 leaveAndRemove（motion.ts）`);
  });
}

// motion.ts 的 LEAVE_MS 和 tokens.css 的 --t-out-* 要同值。
const tokens = readFileSync(path.join(SRC, "styles", "tokens.css"), "utf8");
const motion = readFileSync(path.join(SRC, "motion.ts"), "utf8");
const leave = motion.match(/LEAVE_MS = \{([^}]*)\}/)?.[1] ?? "";
for (const [kind, token] of [["modal", "modal"], ["popover", "pop"], ["toast", "toast"], ["tip", "tip"]]) {
  const js = leave.match(new RegExp(`${kind}:\\s*(\\d+)`))?.[1];
  const css = tokens.match(new RegExp(`--t-out-${token}:\\s*(\\d+)ms`))?.[1];
  if (!js || js !== css) problems.push(`motion.ts LEAVE_MS.${kind}=${js} 和 tokens.css --t-out-${token}=${css} 不一致`);
}

// ---------------------------------------------------------------------------
// 3. 转圈只用 app.css 里共用的画法（圈画在 ::before 上、外面留空），不各画各的：圈直接画在转动元素的边框上，
//    macOS 的 WebKit 会把它裁平一两边。减少动效时这些转圈也要照转。
// ---------------------------------------------------------------------------
const appCss = readFileSync(path.join(SRC, "styles", "app.css"), "utf8");
const ringRule = appCss.match(/:is\(([^{}]*)\)::before\s*\{[^}]*--spin-ring/)?.[1] ?? "";
const reducedRule = appCss.match(/motion-reduced \*:not\(([^)]*)\)/)?.[1] ?? "";
const listed = (list, selector) => list.split(",").some((item) => selector.endsWith(item.trim()) && item.trim());
for (const file of walk(SRC, ".css")) {
  const css = readFileSync(file, "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
  for (const [, name, frames] of css.matchAll(/@keyframes\s+([\w-]+)\s*\{((?:[^{}]*\{[^{}]*\})*)/g)) {
    if (name !== "ut-sp" && /rotate\((360deg|1turn)\)/.test(frames)) problems.push(`${rel(file)} @keyframes ${name} 又画了一种转圈，请用 ut-sp`);
  }
  for (const [, selectors, body] of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    if (!/animation[^;]*\but-sp\b/.test(body)) continue;
    for (const selector of selectors.split(",").map((item) => item.trim())) {
      if (!listed(ringRule, selector)) problems.push(`${rel(file)} ${selector} 在转，但没有用 app.css 里转圈的共用画法`);
      if (!listed(reducedRule, selector)) problems.push(`${rel(file)} ${selector} 在转，但「减少动效」时会停住`);
    }
  }
}

if (problems.length) {
  console.error(`动画规范静态检查：${problems.length} 处不合格\n${problems.map((item) => `  ✗ ${item}`).join("\n")}`);
  process.exit(1);
}
console.log("动画规范静态检查：全部合格");
