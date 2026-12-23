// 拖入即分配（界面焕新阶段 2）：拖进窗口、或在「翻译」入口页选中的文件和文件夹，按扩展名数一数，
// 每一类交给各自的类型页读取（文件夹整个交给每一页，各页只挑自己认的文件）。
// 只有一类时人进入那一页；已经在某个类型页上、而拖入的只有这一页认的文件时，人留在当前页，
// 等同于填进路径栏后回车。混了几类时各页都在后台读取，人回到「翻译」页，那里的「本批文件」
// 卡片列出每一类、各页的设置，一个按钮全部开始，结果写进同一个输出文件夹（home-batch.ts）。

import { currentView, navigate, type ViewId } from "./router";
import { showToast } from "./components";
import { t } from "./i18n";
import { importDroppedConfigs, splitConfigPaths } from "./config-drop";
import { isExtSurface, isTypeVisible, refreshTranslateSideItems, surfaceDescriptors } from "./surface-descriptors";
import {
  dropFromDispatchBatch,
  keepInDispatchBatch,
  canAppendSource,
  getClient,
  openSourcePaths,
  settingsProblem,
  setDispatchBatch,
  surfaceFileExtensions,
  surfaceLabel,
  type Surface,
} from "./views/workspace";

const BUILTIN_ORDER: Surface[] = ["excel", "word", "pdf", "cad"];

interface ClassifiedPath {
  path: string;
  kind: "file" | "dir" | "missing";
  suffixes: Record<string, number>;
}

interface Bucket {
  count: number;
  paths: string[];
}

/** 内置四种在前、扩展类型按描述符顺序在后；个数相同时排在前面的胜出。 */
function candidateSurfaces(): Surface[] {
  const ext = surfaceDescriptors().filter((d) => !d.builtin && isExtSurface(d.key)).map((d) => d.key as Surface);
  return [...BUILTIN_ORDER, ...ext];
}

function suffixOf(path: string): string {
  const name = path.split(/[\\/]/).pop() ?? "";
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}

/** 后端数不到（浏览器开发态只有文件名、接口失败）时，按文件名自己的扩展名算。 */
function classifyLocally(paths: string[]): ClassifiedPath[] {
  return paths.map((path) => {
    const suffix = suffixOf(path);
    return { path, kind: suffix ? "file" : "missing", suffixes: suffix ? { [suffix]: 1 } : {} };
  });
}

async function classify(paths: string[]): Promise<ClassifiedPath[]> {
  try {
    const client = await getClient();
    const response = await client.request<{ items: ClassifiedPath[] }>("/api/sources/classify", {
      method: "POST",
      body: JSON.stringify({ paths }),
    });
    // 本机找不到的路径（开发态拖进来的只有文件名）退回按名字判断。
    return response.items.map((item) => (item.kind === "missing" ? classifyLocally([item.path])[0] : item));
  } catch {
    return classifyLocally(paths);
  }
}

function extensionOwners(): Map<string, Surface> {
  const owners = new Map<string, Surface>();
  for (const surface of candidateSurfaces()) {
    for (const ext of surfaceFileExtensions(surface)) if (!owners.has(ext)) owners.set(ext, surface);
  }
  return owners;
}

/** 这个路径按扩展名归哪个类型页；文件夹、没有扩展名或没人认的扩展名返回 null。 */
export function ownerSurfaceOf(path: string): Surface | null {
  const suffix = suffixOf(path);
  return suffix ? extensionOwners().get(suffix) ?? null : null;
}

/** 单独选中的文件里没有任何类型认的那些（文件夹里的杂文件不算）。 */
function unrecognizedFiles(items: ClassifiedPath[]): string[] {
  const owners = extensionOwners();
  return items
    .filter((item) => item.kind === "file" && !Object.keys(item.suffixes).some((suffix) => owners.has(suffix.toLowerCase())))
    .map((item) => item.path.split(/[\\/]/).pop() ?? item.path);
}

function bucketize(items: ClassifiedPath[]): Map<Surface, Bucket> {
  const owners = extensionOwners();
  const buckets = new Map<Surface, Bucket>();
  for (const item of items) {
    const perSurface = new Map<Surface, number>();
    for (const [suffix, n] of Object.entries(item.suffixes)) {
      const owner = owners.get(suffix.toLowerCase());
      if (owner) perSurface.set(owner, (perSurface.get(owner) ?? 0) + n);
    }
    for (const [surface, n] of perSurface) {
      const bucket = buckets.get(surface) ?? { count: 0, paths: [] };
      bucket.count += n;
      // 文件夹整个交给每个相关的类型页：各页的扫描只会挑自己认的文件。
      bucket.paths.push(item.path);
      buckets.set(surface, bucket);
    }
  }
  return buckets;
}

function pickWinner(buckets: Map<Surface, Bucket>, prefer: Surface | null): Surface | null {
  if (prefer && buckets.has(prefer)) return prefer;
  let best: Surface | null = null;
  for (const surface of candidateSurfaces()) {
    const bucket = buckets.get(surface);
    if (bucket && (!best || bucket.count > buckets.get(best)!.count)) best = surface;
  }
  return best;
}

/**
 * 拖入的文件属于受支持但当前未显示在侧栏的类型（如 .srt / .txt）：
 * 直接静默开启侧栏显示并放行进入对应翻译队列，不再弹窗反问。
 */
async function admitHiddenTypes(buckets: Map<Surface, Bucket>): Promise<void> {
  let settings: Record<string, unknown>;
  const client = await getClient().catch(() => null);
  if (!client) return;
  try {
    settings = await client.request<Record<string, unknown>>("/api/settings");
  } catch {
    return;
  }
  const hidden = candidateSurfaces().filter((surface) => buckets.has(surface) && !isTypeVisible(settings, surface));
  if (!hidden.length) return;
  const visiblePatch: Record<string, boolean> = {};
  for (const surface of hidden) visiblePatch[surface] = true;
  try {
    settings = await client.request<Record<string, unknown>>("/api/settings", {
      method: "PUT",
      body: JSON.stringify({ translation_types: { visible: visiblePatch } }),
    });
    refreshTranslateSideItems(settings);
  } catch {
    // 即使设置写入失败，也继续把受支持的文件放行到队列，不阻断用户拖入。
  }
}

function isSurfaceView(id: ViewId | undefined): id is Surface {
  return id !== undefined && (BUILTIN_ORDER.includes(id as Surface) || isExtSurface(id));
}

/**
 * 把一批路径分到合适的类型页。没有可翻译的文件时提示一句，留在当前页（或入口页）。
 * append：拖入窗口时为真。人正停在某个类型页上、那一页已有一份还没开始翻译的清单时，
 * 这一页认的文件加进清单，不换掉它（见 workspace.ts 的 canAppendSource）；其他页照旧换成新来源。
 */
export async function dispatchPaths(paths: string[], options: { append?: boolean } = {}): Promise<void> {
  const all = paths.map((path) => path.trim()).filter(Boolean);
  if (!all.length) return;
  // 配置文件（.xltcfg 等，以及没有翻译类型认的 .json）先挑出来，各自弹导入预览，逐个确认；
  // 其余的照常分配。弹预览会跳到导入按钮所在的页面，所以一起拖进来的翻译文件要等预览都关掉，
  // 回到原来那一页再分配：「停在某个类型页上就加进已有清单」的判断才和没拖配置文件时一样。
  const { configs, rest: list } = splitConfigPaths(all, extensionOwners().has("json"));
  if (configs.length) {
    const origin = currentView();
    const moved = await importDroppedConfigs(configs);
    if (!list.length) return;
    if (moved && origin && currentView()?.id !== origin.id) navigate(origin.id, origin.params);
  }
  // 在任务、设置这类页面上松手：先回到入口页，没有可翻译的文件时就停在那里。
  if (!isSurfaceView(currentView()?.id) && currentView()?.id !== "home") navigate("home");
  const classified = await classify(list);
  const buckets = bucketize(classified);
  const found = buckets.size;
  // 一起放进来的文件里有不认识的类型：说一句哪几个没放入，不让它们悄悄消失。
  const left = unrecognizedFiles(classified);
  if (left.length && found) {
    const names = left.slice(0, 3).join("、");
    showToast({
      message: left.length > 3
        ? t("有 {0} 个文件不是可翻译的类型，没有放入：{1} 等。", left.length, names)
        : t("有 {0} 个文件不是可翻译的类型，没有放入：{1}。", left.length, names),
      duration: 6000,
    });
  }
  await admitHiddenTypes(buckets);
  // 全都选了「这次不用」：什么也不放，也不再提示没有可翻译的文件。
  if (found && !buckets.size) return;
  const here = currentView()?.id;
  const target = pickWinner(buckets, isSurfaceView(here) ? here : null);
  if (!target) {
    showToast({ message: t("没有可翻译的文件。"), error: true });
    return;
  }
  const problem = await settingsProblem();
  if (problem) {
    showToast({ message: problem, error: true });
    return;
  }
  const others = candidateSurfaces().filter((surface) => surface !== target && buckets.has(surface));
  // 先登记这一批，「翻译」页的卡片和各页的提示条一挂上去（读取中也算）就能说同一批还有什么。
  // 「本批文件」卡片按侧栏的顺序列（Excel、Word、PDF、CAD、扩展类型），不按个数。
  setDispatchBatch(candidateSurfaces().filter((surface) => buckets.has(surface)).map((surface) => ({ surface, ...buckets.get(surface)! })));
  const mixed = others.length > 0;
  if (mixed) {
    if (here !== "home") navigate("home");
  } else if (here !== target) {
    navigate(target);
  }
  // 先记下来：读取一开始这一页就不再是「已有清单」了。
  const appending = Boolean(options.append) && target === here && canAppendSource(target);
  const results = await Promise.all([
    openSourcePaths(target, buckets.get(target)!.paths, { background: mixed, append: appending }),
    ...others.map((surface) => openSourcePaths(surface, buckets.get(surface)!.paths, { background: true })),
  ]);
  // 正在翻译的页不换来源：拿出这一批，并说一句哪几页没放进去。
  const busy = [target, ...others].filter((_, index) => !results[index]);
  for (const surface of busy) dropFromDispatchBatch(surface);
  if (appending && results[0]) keepInDispatchBatch(target);
  if (!mixed) return;
  if (busy.length) {
    showToast({
      message: t("{0} 正在翻译，这一类文件没有放入，完成后再拖入一次即可。", busy.map((surface) => surfaceLabel(surface)).join(" / ")),
      error: true,
      duration: 6000,
    });
  }
}
