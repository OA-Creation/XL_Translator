// 记忆库体检（tm_clean 任务的 checkup 模式）：确认框、建议复核、采纳与撤销。
// 后端见 core/tm_checkup.py：按原文分组送「统一与复核」模型，规则先行；建议按动作类型分组，
// 有把握的默认勾选；采纳前整库备份，每次采纳可一键撤销。

import { navigate } from "../router";
import { createButton, createChip, openModal, showToast, type ChipTone, type ModalHandle } from "../components";
import type { ApiClient } from "../api-client";
import { t, fmtNum, localized } from "../i18n";
import { consumePendingRestartWarning } from "../update-controller";
import { openRestartBeforeTaskModal } from "../update-toast";

type JsonObject = Record<string, unknown>;

export interface CheckupHost {
  getClient(): Promise<ApiClient>;
  langPair(): string;
  /** 「中文 → 法语」这样给人看的语言对名称。 */
  pairLabel(): string;
  /** 采纳或撤销后刷新背后的列表和提示条。 */
  afterChange(): Promise<void>;
}

export interface CheckupFinding {
  id: number;
  entry_id: number;
  source_text: string;
  action: string;
  old: JsonObject;
  new: JsonObject;
  reason: string;
  confident: boolean;
  origin: string;
  manual: boolean;
}

export interface CheckupFindings {
  findings: CheckupFinding[];
  lastApply: { apply_id: string; count: number } | null;
}

interface CheckupScope {
  groups_all: number;
  groups_new: number;
  entries_all: number;
  entries_new: number;
  batches_all: number;
  batches_new: number;
  checked_before: number;
}

// 和后端 ACTIONS 的顺序一致：先删、再并、再改译文……
const ACTION_ORDER = ["delete", "merge", "fix_target", "fix_note", "split", "fix_usage", "fix_scope"];

const ACTION_LABELS: Record<string, string> = localized(() => ({
  delete: t("建议删除"),
  merge: t("合并重复译法"),
  fix_target: t("改译文"),
  fix_note: t("改备注（适用场景）"),
  split: t("按场景拆成两条"),
  fix_usage: t("改采用方式"),
  fix_scope: t("改生效范围"),
}));

const USAGE_NAMES: Record<string, string> = localized(() => ({
  always: t("始终采用"),
  scene: t("按场景选用"),
  segment: t("仅整段复用"),
}));

const OUTCOME_INFO: Record<string, { tone: ChipTone; label: string; reason?: string }> = localized(() => ({
  applied: { tone: "ok", label: t("已采纳") },
  stale: { tone: "warn", label: t("已跳过"), reason: t("体检后词条又被改过，没有覆盖") },
  pinned: { tone: "warn", label: t("已跳过"), reason: t("词条已固定") },
  missing: { tone: "warn", label: t("已跳过"), reason: t("词条已被删除") },
  conflict: { tone: "warn", label: t("已跳过"), reason: t("同一原文已有这个备注，改了会重复") },
  invalid: { tone: "warn", label: t("已跳过"), reason: t("建议内容不完整") },
  done: { tone: "mute", label: t("已处理过") },
}));

function str(value: unknown): string {
  return typeof value === "string" ? value : value == null ? "" : String(value);
}

function num(value: unknown): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function noteName(value: unknown): string {
  const note = str(value);
  return note ? note : t("（无备注）");
}

function scopeName(value: unknown): string {
  const scope = str(value);
  return scope ? scope : t("全部文件");
}

/** 一条建议具体改什么，写成一行人话。 */
export function describeFinding(finding: CheckupFinding): string {
  const oldTarget = str(finding.old.target);
  switch (finding.action) {
    case "delete":
      return t("删除这条：{0}", oldTarget);
    case "merge":
      return t("「{0}」并入「{1}」，这条删除", oldTarget, str(finding.new.into_target));
    case "fix_target":
      return `${oldTarget} → ${str(finding.new.target)}`;
    case "fix_note":
      return t("备注：{0} → {1}", noteName(finding.old.note), noteName(finding.new.note));
    case "split":
      return t("「{0}」留给「{1}」；新增「{2}」用于「{3}」", oldTarget, noteName(finding.new.note), str(finding.new.new_target), noteName(finding.new.new_note));
    case "fix_usage":
      return t("采用方式：{0} → {1}", USAGE_NAMES[str(finding.old.usage)] ?? str(finding.old.usage), USAGE_NAMES[str(finding.new.usage)] ?? str(finding.new.usage));
    case "fix_scope":
      return t("生效范围：{0} → {1}", scopeName(finding.old.scope), scopeName(finding.new.scope));
    default:
      return oldTarget;
  }
}

function parseFinding(raw: unknown): CheckupFinding {
  const item = (raw && typeof raw === "object" ? raw : {}) as JsonObject;
  const asObject = (value: unknown): JsonObject => (value && typeof value === "object" ? (value as JsonObject) : {});
  return {
    id: num(item.id),
    entry_id: num(item.entry_id),
    source_text: str(item.source_text),
    action: str(item.action),
    old: asObject(item.old),
    new: asObject(item.new),
    reason: str(item.reason),
    confident: item.confident === true,
    origin: str(item.origin),
    manual: item.manual === true,
  };
}

export async function fetchCheckupFindings(host: CheckupHost): Promise<CheckupFindings> {
  const client = await host.getClient();
  const payload = await client.request<JsonObject>(`/api/tm/checkup/findings?lang_pair=${encodeURIComponent(host.langPair())}`);
  const findings = Array.isArray(payload.findings) ? payload.findings.map(parseFinding) : [];
  const last = payload.last_apply && typeof payload.last_apply === "object" ? (payload.last_apply as JsonObject) : null;
  return {
    findings,
    lastApply: last && str(last.apply_id) ? { apply_id: str(last.apply_id), count: num(last.count) } : null,
  };
}

async function fetchScope(host: CheckupHost, includeManual: boolean): Promise<CheckupScope> {
  const client = await host.getClient();
  const payload = await client.request<JsonObject>(
    `/api/tm/checkup/scope?lang_pair=${encodeURIComponent(host.langPair())}&include_manual=${includeManual ? "true" : "false"}`,
  );
  return {
    groups_all: num(payload.groups_all),
    groups_new: num(payload.groups_new),
    entries_all: num(payload.entries_all),
    entries_new: num(payload.entries_new),
    batches_all: num(payload.batches_all),
    batches_new: num(payload.batches_new),
    checked_before: num(payload.checked_before),
  };
}

// ---------------------------------------------------------------------------
// 开始体检
// ---------------------------------------------------------------------------

/** 「记忆库体检？」确认框：只查新增或改过的 / 全部重查，是否也检查手动维护的。 */
export async function confirmCheckup(host: CheckupHost): Promise<void> {
  let includeManual = false;
  let scope: CheckupScope;
  try {
    scope = await fetchScope(host, includeManual);
  } catch (error) {
    showToast({ message: t("记忆库体检未能开始：{0}", errorMessage(error)), error: true });
    return;
  }
  let onlyNew = scope.checked_before > 0;

  const intro = document.createElement("p");
  intro.textContent = t("将由「统一与复核」配置的模型按原文分组检查「{0}」：该不该留在记忆库、译文/备注/采用方式/生效范围是否合适、同一原文的几条译法会不会互相打架。先按固定规则查一遍，规则查出的问题不调用模型。", host.pairLabel());

  const choices = document.createElement("div");
  choices.className = "chk-choices";
  const newRadio = document.createElement("input");
  const allRadio = document.createElement("input");
  const newLabel = document.createElement("span");
  const allLabel = document.createElement("span");
  for (const [radio, label, value] of [[newRadio, newLabel, true], [allRadio, allLabel, false]] as const) {
    radio.type = "radio";
    radio.name = "tm-checkup-range";
    radio.addEventListener("change", () => {
      if (radio.checked) onlyNew = value;
      updateStart();
    });
    const row = document.createElement("label");
    row.className = "chk-choice";
    row.append(radio, label);
    choices.append(row);
  }
  const manualBox = document.createElement("input");
  manualBox.type = "checkbox";
  manualBox.className = "ck";
  const manualRow = document.createElement("label");
  manualRow.className = "chk-choice";
  const manualText = document.createElement("span");
  manualText.textContent = t("也检查手动维护的条目（只给建议，默认不勾，不会自动改）");
  manualRow.append(manualBox, manualText);
  choices.append(manualRow);

  const note = document.createElement("p");
  note.className = "chk-note";
  note.textContent = t("此操作将调用模型，按批数产生费用。体检只生成建议，由你勾选后才写入；写入前自动备份记忆库，可一键撤销。");

  function renderChoices(): void {
    newLabel.textContent = t("只查新增或改过的：{0} 组，约 {1} 次调用", fmtNum(scope.groups_new), fmtNum(scope.batches_new));
    allLabel.textContent = t("全部重查：{0} 组，约 {1} 次调用", fmtNum(scope.groups_all), fmtNum(scope.batches_all));
    newRadio.checked = onlyNew;
    allRadio.checked = !onlyNew;
  }
  renderChoices();

  manualBox.addEventListener("change", () => {
    includeManual = manualBox.checked;
    void fetchScope(host, includeManual)
      .then((next) => {
        scope = next;
        renderChoices();
        updateStart();
      })
      .catch(() => undefined);
  });

  const handle = openModal({
    tone: "warn",
    icon: "book",
    title: t("记忆库体检？"),
    body: [intro, choices, note],
    actions: [
      { label: t("取消"), variant: "default" },
      {
        label: t("开始体检"),
        variant: "primary",
        onClick: () => void startCheckup(host, { onlyNew, includeManual }),
      },
    ],
  });

  function updateStart(): void {
    const groups = onlyNew ? scope.groups_new : scope.groups_all;
    const buttons = handle.element.querySelectorAll<HTMLButtonElement>(".macts button");
    const start = buttons[buttons.length - 1];
    if (start) {
      start.disabled = groups === 0;
      start.title = groups === 0 ? t("没有新增或改过的条目，可选「全部重查」") : "";
    }
  }
  updateStart();
}

async function startCheckup(
  host: CheckupHost,
  options: { onlyNew: boolean; includeManual: boolean },
  confirmationToken = "",
): Promise<void> {
  if (consumePendingRestartWarning()) {
    openRestartBeforeTaskModal(() => void startCheckup(host, options));
    return;
  }
  const payload: JsonObject = {
    surface: "tm_clean",
    source_path: host.langPair(),
    lang_pair: host.langPair(),
    tm_job: "checkup",
    tm_only_new: options.onlyNew,
    tm_include_manual: options.includeManual,
  };
  try {
    const client = await host.getClient();
    if (!confirmationToken) {
      const preflight = await client.preflightTask(payload);
      if (preflight.requires_confirmation) {
        openModal({
          tone: "warn",
          icon: "warn",
          title: t("与正在运行的任务共用同一条连接"),
          body: [t("体检将与正在运行的任务使用同一条 API 连接，可能变慢或排队；如该连接按用量计费，两项任务都将产生费用。")],
          actions: [
            { label: t("取消"), variant: "default" },
            { label: t("仍要开始"), variant: "primary", onClick: () => void startCheckup(host, options, preflight.confirmation_token ?? "") },
          ],
        });
        return;
      }
    }
    const task = await client.request<{ task_id: string }>("/api/tasks", {
      method: "POST",
      body: JSON.stringify(confirmationToken ? { ...payload, confirmation_token: confirmationToken } : payload),
    });
    showToast({ message: t("记忆库体检已开始，可在任务中心查看进度。") });
    navigate("tasks", { taskId: task.task_id });
  } catch (error) {
    showToast({ message: t("记忆库体检未能开始：{0}", errorMessage(error)), error: true });
  }
}

// ---------------------------------------------------------------------------
// 复核建议
// ---------------------------------------------------------------------------

function findingTags(finding: CheckupFinding): HTMLElement[] {
  const tags: HTMLElement[] = [];
  if (finding.origin === "rule") tags.push(createChip({ label: t("规则"), tone: "tint" }));
  if (finding.manual) tags.push(createChip({ label: t("手动维护"), tone: "warn" }));
  if (!finding.confident) tags.push(createChip({ label: t("没把握"), tone: "mute" }));
  return tags;
}

function findingRow(finding: CheckupFinding, check: HTMLInputElement | null, outcome?: string): HTMLElement {
  const row = document.createElement("div");
  row.className = "chk-row";
  if (check) row.append(check);
  const info = document.createElement("div");
  info.className = "info";
  const title = document.createElement("strong");
  title.textContent = finding.source_text;
  const detail = document.createElement("span");
  detail.className = "detail";
  detail.textContent = describeFinding(finding);
  info.append(title, detail);
  if (finding.reason) {
    const reason = document.createElement("small");
    reason.textContent = finding.reason;
    info.append(reason);
  }
  const tail = document.createElement("div");
  tail.className = "tags";
  if (outcome !== undefined) {
    const meta = OUTCOME_INFO[outcome] ?? { tone: "mute" as ChipTone, label: t("已提交") };
    tail.append(createChip({ label: meta.label, tone: meta.tone }));
    if (meta.reason) {
      const why = document.createElement("small");
      why.textContent = meta.reason;
      tail.append(why);
    }
  } else {
    tail.append(...findingTags(finding));
  }
  if (tail.childElementCount) info.append(tail);
  row.append(info);
  return row;
}

/** 打开体检建议：按动作类型分组，每组可「全部采纳」；有把握的默认勾选。 */
export async function openCheckupReview(host: CheckupHost): Promise<void> {
  let data: CheckupFindings;
  try {
    data = await fetchCheckupFindings(host);
  } catch (error) {
    showToast({ message: t("加载体检建议失败：{0}", errorMessage(error)), error: true });
    return;
  }
  const findings = data.findings;
  const checks = new Map<number, HTMLInputElement>();
  const body: HTMLElement[] = [];

  if (data.lastApply && data.lastApply.count > 0) {
    const last = document.createElement("div");
    last.className = "chk-last";
    const label = document.createElement("span");
    label.textContent = t("上次体检采纳了 {0} 条修改。", fmtNum(data.lastApply.count));
    const applyId = data.lastApply.apply_id;
    last.append(
      label,
      createButton({ label: t("撤销上次采纳"), size: "mini", onClick: () => void undoCheckup(host, applyId, () => handle.close()) }),
    );
    body.push(last);
  }

  if (!findings.length) {
    const empty = document.createElement("p");
    empty.textContent = t("没有待处理的体检建议。");
    body.push(empty);
  }

  const groups = new Map<string, CheckupFinding[]>();
  for (const finding of findings) {
    const list = groups.get(finding.action) ?? [];
    list.push(finding);
    groups.set(finding.action, list);
  }
  const ordered = [...groups.keys()].sort((a, b) => {
    const ia = ACTION_ORDER.indexOf(a);
    const ib = ACTION_ORDER.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });

  for (const action of ordered) {
    const items = groups.get(action) ?? [];
    const section = document.createElement("div");
    section.className = "chk-group";
    const head = document.createElement("label");
    head.className = "chk-group-head";
    const all = document.createElement("input");
    all.type = "checkbox";
    all.className = "ck";
    const name = document.createElement("strong");
    name.textContent = t("{0}（{1}）", ACTION_LABELS[action] ?? action, fmtNum(items.length));
    const hint = document.createElement("span");
    hint.textContent = t("全部采纳");
    head.append(all, name, hint);
    section.append(head);
    const groupChecks: HTMLInputElement[] = [];
    const syncAll = () => {
      const on = groupChecks.filter((box) => box.checked).length;
      all.checked = on === groupChecks.length;
      all.indeterminate = on > 0 && on < groupChecks.length;
    };
    for (const finding of items) {
      const check = document.createElement("input");
      check.type = "checkbox";
      check.className = "ck";
      check.checked = finding.confident;
      check.setAttribute("aria-label", finding.source_text);
      check.addEventListener("change", syncAll);
      groupChecks.push(check);
      checks.set(finding.id, check);
      section.append(findingRow(finding, check));
    }
    all.addEventListener("change", () => {
      for (const box of groupChecks) box.checked = all.checked;
      all.indeterminate = false;
    });
    syncAll();
    body.push(section);
  }

  const selected = (): CheckupFinding[] => findings.filter((item) => checks.get(item.id)?.checked);

  const handle: ModalHandle = openModal({
    tone: "tint",
    icon: "book",
    title: findings.length ? t("体检建议 {0} 条", fmtNum(findings.length)) : t("体检建议"),
    body,
    wide: true,
    actions: findings.length
      ? [
          { label: t("稍后再看"), variant: "default", dismiss: true },
          {
            label: t("不采纳勾选的"),
            variant: "default",
            keepOpen: true,
            onClick: async () => {
              const picked = selected();
              if (!picked.length) {
                showToast({ message: t("尚未勾选任何建议。") });
                return;
              }
              try {
                const client = await host.getClient();
                const result = await client.request<{ dismissed: number }>("/api/tm/checkup/dismiss", {
                  method: "POST",
                  body: JSON.stringify({ finding_ids: picked.map((item) => item.id) }),
                });
                handle.close();
                showToast({ message: t("已忽略 {0} 条建议。", fmtNum(num(result.dismissed))) });
                await host.afterChange();
                if (findings.length > picked.length) void openCheckupReview(host);
              } catch (error) {
                showToast({ message: t("操作失败：{0}", errorMessage(error)), error: true });
              }
            },
          },
          {
            label: t("采纳勾选的"),
            variant: "primary",
            keepOpen: true,
            onClick: async () => {
              const picked = selected();
              if (!picked.length) {
                showToast({ message: t("尚未勾选任何建议。请勾选后再采纳；如暂不处理，请点击「稍后再看」。") });
                return;
              }
              try {
                const client = await host.getClient();
                const result = await client.request<JsonObject>("/api/tm/checkup/apply", {
                  method: "POST",
                  body: JSON.stringify({ finding_ids: picked.map((item) => item.id) }),
                });
                renderApplyResult(picked, result);
                await host.afterChange().catch(() => undefined);
              } catch (error) {
                showToast({ message: t("采纳失败：{0}", errorMessage(error)), error: true });
              }
            },
          },
        ]
      : [{ label: t("关闭"), variant: "primary" }],
  });

  function renderApplyResult(picked: CheckupFinding[], result: JsonObject): void {
    const mbody = handle.element.querySelector<HTMLDivElement>(".mbody");
    const acts = handle.element.querySelector<HTMLDivElement>(".macts");
    if (!mbody || !acts) return;
    const outcomes = new Map<number, string>();
    if (Array.isArray(result.outcomes)) {
      for (const item of result.outcomes) {
        const entry = (item && typeof item === "object" ? item : {}) as JsonObject;
        outcomes.set(num(entry.id), str(entry.outcome));
      }
    }
    const applied = num(result.applied);
    const skipped = num(result.skipped);
    const applyId = str(result.apply_id);
    const left = findings.length - picked.length;

    mbody.replaceChildren();
    const heading = handle.element.querySelector<HTMLHeadingElement>("h3");
    if (heading) heading.textContent = t("体检结果");
    const summary = document.createElement("p");
    summary.className = "chk-summary";
    const parts = [t("已采纳 {0} 条", fmtNum(applied))];
    if (skipped) parts.push(t("{0} 条跳过", fmtNum(skipped)));
    if (left) parts.push(t("{0} 条未勾选，留待下次处理", fmtNum(left)));
    summary.textContent = t("{0}。", parts.join(t("；")));
    mbody.append(summary);
    if (applied) {
      const backup = document.createElement("p");
      backup.className = "chk-note";
      backup.textContent = t("改之前已自动备份记忆库；如结果不对，可以撤销这次修改。");
      mbody.append(backup);
    }
    for (const finding of picked) mbody.append(findingRow(finding, null, outcomes.get(finding.id) ?? ""));

    acts.replaceChildren();
    if (applyId) {
      acts.append(
        createButton({ label: t("撤销这次修改"), onClick: () => void undoCheckup(host, applyId, () => handle.close()) }),
      );
    }
    acts.append(createButton({ label: t("完成"), variant: "primary", onClick: () => handle.close() }));
  }
}

async function undoCheckup(host: CheckupHost, applyId: string, close: () => void): Promise<void> {
  try {
    const client = await host.getClient();
    const result = await client.request<{ undone: number; skipped: number }>("/api/tm/checkup/undo", {
      method: "POST",
      body: JSON.stringify({ apply_id: applyId }),
    });
    close();
    showToast({
      message: result.skipped
        ? t("已撤销 {0} 条；{1} 条在采纳后又被改过，没有覆盖。", fmtNum(num(result.undone)), fmtNum(num(result.skipped)))
        : t("已撤销 {0} 条修改，这些词条已还原。", fmtNum(num(result.undone))),
    });
    await host.afterChange();
  } catch (error) {
    showToast({ message: t("撤销失败：{0}", errorMessage(error)), error: true });
  }
}
