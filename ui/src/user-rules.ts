// 「我的规则」的共用数据：规则库、是否可用（内部开关）、「本次使用」开关。
// 规则页、翻译页右栏、侧栏、拖入导入都从这里取，改了规则后通知各处重画。

import { ApiClient } from "./api-client";
import { setRulesSideItemVisible } from "./shell";

export type RuleKind = "keep" | "protect" | "require" | "check" | "exempt";
export type MatchMode = "contains" | "equals" | "pattern" | "regex";

export interface RuleMatch {
  mode: MatchMode;
  value: string;
  ignore_case?: boolean;
}

export interface RuleWhen {
  target_langs: string[];
  surfaces: string[];
  presets: string[];
  /** 生效范围：文件路径含其中任一段才用；空 = 所有文件 */
  paths?: string[];
}

export interface UserRule {
  id: string;
  name: string;
  kind: RuleKind;
  enabled: boolean;
  match: RuleMatch;
  when: RuleWhen;
  requirement: string;
  expect: RuleMatch;
  expect_kind: "present" | "absent";
  hint: string;
  exempt: string[];
  [key: string]: unknown;
}

export interface RulePack {
  id: string;
  name: string;
  enabled: boolean;
  imported: boolean;
  imported_at: string;
  rules: UserRule[];
  [key: string]: unknown;
}

export interface RulesView {
  available: boolean;
  packs: RulePack[];
  recovered_from: string;
  last_task: Record<string, { hits: number; flagged: number; at: string }>;
  enabled_count: number;
}

export interface RuleErrorDetail {
  message: string;
  field: string;
  rule_name: string;
}

export const KIND_ORDER: RuleKind[] = ["protect", "keep", "require", "check", "exempt"];

let connectPromise: Promise<ApiClient> | null = null;
export async function rulesClient(): Promise<ApiClient> {
  if (!connectPromise) {
    const instance = new ApiClient();
    connectPromise = instance
      .connect()
      .then(() => instance)
      .catch((error) => {
        connectPromise = null;
        throw error;
      });
  }
  return connectPromise;
}

let last: RulesView | null = null;
const listeners = new Set<(view: RulesView) => void>();

/** 最近一次读到的规则库；还没读过时为 null。 */
export function rulesSnapshot(): RulesView | null {
  return last;
}

export function onRulesChanged(listener: (view: RulesView) => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function publishRules(view: RulesView): RulesView {
  last = view;
  setRulesSideItemVisible(view.available);
  for (const listener of listeners) listener(view);
  return view;
}

export async function loadRules(): Promise<RulesView> {
  const client = await rulesClient();
  return publishRules(await client.request<RulesView>("/api/user-rules"));
}

export async function saveRules(packs: RulePack[]): Promise<RulesView> {
  const client = await rulesClient();
  return publishRules(
    await client.request<RulesView>("/api/user-rules", { method: "PUT", body: JSON.stringify({ packs }) }),
  );
}

/** 「本次使用」：只管这次运行的应用，不存进设置（关掉后下次打开恢复为使用）。 */
let useThisRun = true;
export function rulesUsedThisRun(): boolean {
  return useThisRun;
}
export function setRulesUsedThisRun(value: boolean): void {
  useThisRun = value;
  if (last) for (const listener of listeners) listener(last);
}

/** 翻译页右栏和配方句用：可用、本次使用、且有已启用的规则时的条数；否则 0。 */
export function activeRuleCount(): number {
  if (!last?.available || !useThisRun) return 0;
  return last.enabled_count;
}
