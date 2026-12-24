// 记忆库的三个开关（settings.tm）的名称、说明和默认值，只在记忆库页的「更多 · 记忆库设置」里、
// 打开高级模式后显示。

import { t } from "../i18n";

export interface TmSwitchDef {
  key: string;
  label: string;
  hint: string;
  fallback: boolean;
}

export function tmSwitchDefs(): TmSwitchDef[] {
  return [
    {
      key: "apply_in_sentences",
      label: t("在句中采用设定译法"),
      hint: t("开启后，采用方式为「始终采用」的词条在句中出现时同样采用其译法；关闭时仅在整段文字完全相同时采用。默认开启。"),
      fallback: true,
    },
    {
      key: "auto_save_short_scene",
      label: t("自动保存场景译法"),
      hint: t("开启后，「甲」这类短词出现在新场景中时，以及文中反复出现、已统一译法的词，将自动保存为新词条，并附上标明适用场景的备注；关闭时不自动保存。默认开启。"),
      fallback: true,
    },
    {
      key: "local_scene_candidates",
      label: t("本地模型也按场景选用"),
      hint: t("开启后，本地模型同样会收到「按场景选用」的候选译法；关闭时仅发送「始终采用」的词条。本地模型较易受候选译法干扰，默认关闭。"),
      fallback: false,
    },
  ];
}

// 开关保存排队：按点击顺序一个一个发，最后一次点的值最后落盘。保存失败时退回「确认存下的值」，
// 不是上一次点击时的值（那次可能也没存成）。
let queue: Promise<unknown> = Promise.resolve();
const switches = new Map<string, { latest: number; pending: number; saved: boolean }>();

/** 等已经点下的开关都存完（成功或失败），再读设置才不会读到旧值。 */
export async function tmSwitchSavesSettled(): Promise<void> {
  await queue;
}

/**
 * 保存 tm.<key>。current 是点之前显示的值。存好了，或后面又点过（由后面那次说了算），返回 null；
 * 最后一次没存成时返回错误和应当退回的值。
 */
export function saveTmSwitch(
  key: string,
  current: boolean,
  next: boolean,
  persist: (patch: { tm: Record<string, boolean> }) => Promise<void>,
): Promise<{ error: unknown; saved: boolean } | null> {
  const state = switches.get(key) ?? { latest: 0, pending: 0, saved: current };
  switches.set(key, state);
  if (!state.pending) state.saved = current;
  state.pending += 1;
  state.latest += 1;
  const turn = state.latest;
  const saving = queue.then(async () => {
    try {
      await persist({ tm: { [key]: next } });
      state.saved = next;
      return null;
    } catch (error) {
      return turn === state.latest ? { error, saved: state.saved } : null;
    } finally {
      state.pending -= 1;
    }
  });
  queue = saving;
  return saving;
}
