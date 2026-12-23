/**
 * 工作台：读取时没数的文件（「统计中」），读取完以后一个一个地数。
 *
 * 读取（/api/sources/scan）只列文件、顺手数不费事的；大文件或文件太多数不完的，那一行带
 * counts_pending（规则在后端 core/source_stats.py）。这里接着逐个调 /api/sources/inspect：
 * 清单上方有进度和「停止统计」，每数完一个更新一行；数过的后端记住，重新读取直接用。
 * 不影响先改设置、先点开始（Word 例外：开始前要知道修订处数，见 ensureCountedBeforeStart）。
 *
 * CAD 有自己的逐张统计（还要转换 DWG、列图块和图层），不走这里。
 */
import { apiErrorReason, SETTINGS_UNREADABLE } from "../api-client";
import { createButton, showToast } from "../components";
import { t } from "../i18n";
import { el, record, redactedText, type JsonObject } from "./workspace-util";
import { type FileItem, type Surface, type SurfaceState, getClient, rerender, scanPayload, stateOf } from "./workspace";
import { normalizeUserPath } from "../path-input";

interface InspectState {
  /** 每次开始/取消都加一；回来的结果对不上号就丢掉。 */
  token: number;
  running: boolean;
  done: number;
  total: number;
  /** 正在跑的那一轮：开始前要等它数完时接着等（见 ensureCountedBeforeStart）。 */
  current: Promise<boolean> | null;
}

const states = new Map<Surface, InspectState>();

function stateFor(surface: Surface): InspectState {
  let state = states.get(surface);
  if (!state) {
    state = { token: 0, running: false, done: 0, total: 0, current: null };
    states.set(surface, state);
  }
  return state;
}

function taskActive(st: SurfaceState): boolean {
  return Boolean(st.task && !st.task.task.terminal);
}

/** 这一行的计数读取时没数，还在等逐个统计。 */
export function countsPending(file: FileItem): boolean {
  return Boolean(file.counts_pending);
}

/** 正在逐个统计（「统计中…」）还是停了（「未统计」）。 */
export function sourceInspectionRunning(surface: Surface): boolean {
  return stateFor(surface).running;
}

/** 重新读取、换来源、开始任务时调用：手里这一轮作废。 */
export function cancelSourceInspection(surface: Surface): void {
  const state = stateFor(surface);
  state.token += 1;
  state.running = false;
  state.current = null;
}

/** 读取完、任务结束时：有「统计中」的文件就接着数（CAD 不走这里；已经在数就不重开）。 */
export function inspectPendingAfterScan(surface: Surface, st: SurfaceState): void {
  if (surface === "cad" || stateFor(surface).running || taskActive(st)) return;
  const pending = st.files.filter(countsPending).map((file) => file.path);
  if (pending.length) void inspectSourceFiles(surface, st, pending);
}

/**
 * 逐个统计这些文件。数完返回 true；被停止、被新的读取取代返回 false。
 * 一个文件读不了不影响其余的：它从清单移到「读取时跳过」，原因和读取时一样。
 */
export function inspectSourceFiles(surface: Surface, st: SurfaceState, paths: string[]): Promise<boolean> {
  const state = stateFor(surface);
  const token = ++state.token;
  state.running = true;
  state.done = 0;
  state.total = paths.length;
  rerender(surface);
  const run = (async (): Promise<boolean> => {
    let failed = 0;
    try {
      const c = await getClient();
      const source = normalizeUserPath(st.sourcePath);
      for (const path of paths) {
        if (token !== state.token) return false;
        // 任务跑起来了：它自己会读每个文件，这里停下，任务结束后再接着数（finishTask）。
        if (taskActive(st)) return false;
        const file = st.files.find((f) => f.path === path);
        if (file && countsPending(file)) {
          try {
            const response = await c.request<JsonObject>("/api/sources/inspect", {
              method: "POST",
              body: JSON.stringify({ ...scanPayload(surface, st, source), file: path }),
            });
            if (token !== state.token) return false;
            applyInspection(st, file, response);
          } catch (error) {
            if (token !== state.token) return false;
            // 设置文件暂时读不到，不是这个文件坏了：留在清单里，停下来等「继续统计」。
            if (apiErrorReason(error) === SETTINGS_UNREADABLE) throw error;
            failed += 1;
            moveToSkipped(st, file, redactedText((error as Error)?.message, t("无法读取此文件。")));
          }
        }
        state.done += 1;
        rerender(surface);
      }
      return true;
    } catch {
      // 连不上后台（刚重启之类）：停在这里，没数的行写「未统计」，可以点「继续统计」再试。
      if (token === state.token) showToast({ message: t("统计没能继续，可以稍后点「继续统计」再试。"), error: true });
      return false;
    } finally {
      if (token === state.token) {
        state.running = false;
        state.current = null;
        if (failed) showToast({ message: t("{0} 个文件未能读取，已移到「扫描时跳过」。", failed), error: true });
        rerender(surface);
      }
    }
  })();
  state.current = run;
  return run;
}

function applyInspection(st: SurfaceState, file: FileItem, response: JsonObject): void {
  const item = record(response.item);
  if (Object.keys(item).length) {
    // 清单里的名字和相对路径按这次读取的来源算过，保留；其余（计数、提示）换成数出来的。
    const { name, relative_path: relativePath } = file;
    Object.assign(file, item, { name, relative_path: relativePath, counts_pending: false });
    return;
  }
  const skipped = record(response.skipped);
  moveToSkipped(st, file, redactedText(String(skipped.reason ?? ""), t("无法读取此文件。")));
}

function moveToSkipped(st: SurfaceState, file: FileItem, reason: string): void {
  st.files = st.files.filter((f) => f !== file);
  st.selected.delete(file.path);
  st.skipped = [...st.skipped, { path: file.path, relative_path: file.relative_path, name: file.name, reason }];
}

/**
 * 点开始前要先知道计数的页面（Word：未接受的修订要先问怎么处理），把选中的、还没数的
 * 文件数完再往下走。返回 false 表示用户停了或被新的读取取代，这次不开始。
 */
export async function ensureCountedBeforeStart(surface: Surface, st: SurfaceState): Promise<boolean> {
  if (surface !== "word") return true;
  const state = stateFor(surface);
  if (state.current) {
    const finished = await state.current;
    if (!finished) return false;
  }
  const pending = st.files.filter((f) => st.selected.has(f.path) && countsPending(f)).map((f) => f.path);
  if (!pending.length) return true;
  return inspectSourceFiles(surface, st, pending);
}

/** 文件清单上方：正在逐个统计时给进度和「停止统计」；停了还有没数的，给「继续统计」。 */
export function buildSourceCountBar(surface: Surface, st: SurfaceState): HTMLElement | null {
  if (surface === "cad") return null;
  const state = stateFor(surface);
  const pending = st.files.filter(countsPending);
  if (!state.running && !pending.length) return null;
  const bar = el("div", "ws-count-bar");
  const label = el("span");
  label.style.flex = "1";
  label.textContent = state.running
    ? t("正在统计第 {0} / {1} 个文件的内容，可以先调整设置", Math.min(state.done + 1, state.total), state.total)
    : t("{0} 个文件尚未统计内容，不影响开始翻译。", pending.length);
  bar.append(label);
  bar.append(createButton({
    label: state.running ? t("停止统计") : t("继续统计"),
    size: "mini",
    onClick: () => {
      if (state.running) {
        cancelSourceInspection(surface);
        rerender(surface);
      } else {
        void inspectSourceFiles(surface, stateOf(surface), pending.map((f) => f.path));
      }
    },
  }));
  return bar;
}

/** 「统计中」那一行的计数格：正在数写「统计中…」，停了写「未统计」。 */
export function pendingCountText(surface: Surface): string {
  return sourceInspectionRunning(surface) ? t("统计中…") : t("未统计");
}
