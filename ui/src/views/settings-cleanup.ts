// 设置 · 数据与维护：「清理记录」——勾好要清的，点一次「清理所选」。
//
// 每一项仍各发一次 POST /api/maintenance/clear：后端对每一项各自检查有没有任务在跑，
// 其中一项没清成，别的照清，最后逐项说明清了哪些、没清哪些。

import { createBusyButton, createSelectField, openModal, type ModalHandle, showToast } from "../components";
import { fmtNum, t } from "../i18n";
import { forgetReviewDrafts } from "../review-edit/drafts";
import {
  activeTaskCount,
  client,
  diagnosticsOverview,
  errorMessage,
  formatBytes,
  type JsonObject,
  maintenanceCategory,
  maintenanceOverview,
  num,
  optRow,
  record,
  refreshActiveTaskCount,
  refreshMaintenance,
  refreshSettings,
  renderBody,
  reRenderAfter,
  tmPairCatalog,
  tmPairLabel,
} from "./settings";
import { forgetClearedTasks } from "./tasks";

type CleanupId = "task_history" | "review_data" | "logs" | "diagnostics" | "tm" | "settings" | "keys";

/** 页面上的排列顺序。 */
const SHOWN: readonly CleanupId[] = ["task_history", "review_data", "logs", "diagnostics", "tm", "settings", "keys"];
/** 清理的先后：日志放最后，前面几项写进日志的话也一起清掉。 */
const RUN_ORDER: readonly CleanupId[] = ["task_history", "review_data", "tm", "keys", "settings", "diagnostics", "logs"];
/** 默认勾上的。复核数据、记忆库、设置和密钥每次都要用户自己勾，勾过也不记住。 */
const SAFE: readonly CleanupId[] = ["task_history", "logs", "diagnostics"];

let ticked = new Set<CleanupId>(SAFE);
let running = false;

/** 进出「数据与维护」时恢复默认的勾选。 */
export function resetCleanupTicks(): void {
  ticked = new Set(SAFE);
}

function cleanupLabel(id: CleanupId): string {
  switch (id) {
    case "task_history": return t("任务记录");
    case "review_data": return t("复核数据");
    case "logs": return t("运行日志");
    case "diagnostics": return t("诊断记录");
    case "tm": return t("记忆库");
    case "settings": return t("设置");
    case "keys": return t("API 密钥");
  }
}

/** 有任务在跑时不能清的那几项。 */
function blockedNow(id: CleanupId): boolean {
  const guarded = maintenanceOverview?.activity_guarded_categories;
  return activeTaskCount > 0 && Array.isArray(guarded) && guarded.includes(id);
}

function selectedNow(): CleanupId[] {
  return RUN_ORDER.filter((id) => ticked.has(id) && !blockedNow(id));
}

export interface CleanupHost {
  /** 当前这次挂载和子页；读取途中变了，就不再弹确认框。 */
  viewKey: () => string;
  /** 清完以后让顶部的数据横幅和后端对齐。 */
  refreshHealth: () => void;
}

export function cleanupRows(host: CleanupHost): HTMLElement[] {
  const button = createBusyButton({
    label: t("清理所选"), busyLabel: t("读取中…"), busyKey: "cleanup:prepare", size: "mini", variant: "danger",
    disabled: !selectedNow().length,
    onClick: () => prepare(host),
  });
  const grid = document.createElement("div");
  grid.className = "clean-ticks";
  for (const id of SHOWN) {
    const label = document.createElement("label");
    label.className = "clean-tick";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.className = "ck";
    box.disabled = blockedNow(id);
    box.checked = ticked.has(id) && !box.disabled;
    box.addEventListener("change", () => {
      if (box.checked) ticked.add(id);
      else ticked.delete(id);
      button.disabled = !selectedNow().length;
    });
    const name = document.createElement("span");
    name.textContent = cleanupLabel(id);
    label.append(box, name);
    grid.append(label);
  }
  return [
    optRow({ title: t("清理记录"), desc: t("选好要清的，一次清完；源文件和翻译结果不会动"), control: button }),
    grid,
  ];
}

/** 先重读占用和任务数：确认框里的大小要和这时真会删掉的对得上。 */
async function prepare(host: CleanupHost): Promise<void> {
  if (running) {
    showToast({ message: t("正在清理，请稍候。") });
    return;
  }
  const wanted = selectedNow();
  const view = host.viewKey();
  const tasksBefore = activeTaskCount;
  await Promise.all([refreshMaintenance(), refreshActiveTaskCount()]);
  if (host.viewKey() !== view) return;
  if (activeTaskCount !== tasksBefore) renderBody();
  if (wanted.some(blockedNow)) {
    showToast({ message: t("有任务正在运行，暂时无法执行此操作。"), error: true });
    return;
  }
  if (wanted.length) confirmCleanup(host, wanted);
}

function amountText(id: CleanupId): string {
  const info = record(maintenanceCategory(id));
  const size = formatBytes(info.size_bytes);
  switch (id) {
    case "review_data": return [size, t("{0} 个任务", num(info.count, 0))].join(" · ");
    case "diagnostics": {
      const overview = record(diagnosticsOverview);
      return [formatBytes(overview.total_size_bytes), t("{0} 条记录", num(overview.count, 0))].join(" · ");
    }
    // 清空记忆库删的是词条，文件本身还在；数不出条数（文件打不开）时才显示文件大小。
    case "tm": return num(info.entry_count, 0) > 0 ? t("{0} 条", fmtNum(num(info.entry_count, 0))) : size;
    case "keys": return t("{0} 项", num(info.key_count, 0) + num(info.subscription_auth_count, 0));
    case "settings": return "";
    default: return size;
  }
}

function effectText(id: CleanupId): string {
  switch (id) {
    case "task_history":
      return t("任务中心里的记录全部删除。这些任务的复核数据也会一起删，没写回的修改会丢。");
    case "review_data": {
      const kept = num(maintenanceCategory("review_data")?.kept_versions, 0);
      const base = t("除 CAD 图纸外，已有任务都不能再查看和修改译文，没写回的修改会丢。");
      return kept > 0 ? base + t("另有 {0} 份更新前的旧版可能有您手改的内容，会留下。", kept) : base;
    }
    case "logs": return t("Translator 自己的运行日志。");
    case "diagnostics": return t("本机的全部诊断记录。已导出的 ZIP 文件会留下。");
    case "tm": return t("固定的词条也会删除。建议先在记忆库页面导出一份备份。");
    case "settings": return t("全部恢复成默认设置。");
    case "keys": return t("保存的所有服务商密钥都会删除，之后要重新填写。");
  }
}

function confirmCleanup(host: CleanupHost, ids: CleanupId[]): void {
  const list = document.createElement("ul");
  list.className = "clean-list";
  let langPair = "";
  for (const id of SHOWN.filter((item) => ids.includes(item))) {
    const row = document.createElement("li");
    const head = document.createElement("div");
    const name = document.createElement("b");
    name.textContent = cleanupLabel(id);
    const amount = document.createElement("span");
    amount.textContent = amountText(id);
    head.append(name, amount);
    const effect = document.createElement("small");
    effect.textContent = effectText(id);
    row.append(head, effect);
    const pairs = id === "tm" ? tmPairCatalog?.recent ?? [] : [];
    if (pairs.length) {
      row.append(createSelectField({
        label: t("清空范围"),
        options: [{ value: "", label: t("全部语言对") }, ...pairs.map((pair) => ({ value: pair, label: tmPairLabel(pair) }))],
        value: "",
        onChange: (value) => {
          langPair = value;
          amount.textContent = value ? tmPairLabel(value) : amountText("tm"); // 单个语言对有几条，后端没有给
        },
      }).root);
    }
    list.append(row);
  }
  let handle: ModalHandle;
  handle = openModal({
    tone: "danger", icon: "trash",
    sourceLabel: t("设置 · 数据与维护 · {0}", t("清理记录")),
    title: t("清理这 {0} 项？", ids.length),
    body: [t("清理后无法恢复。源文件和翻译结果不会动。"), list],
    actions: [
      { label: t("取消") },
      {
        label: t("清理"), variant: "danger-solid", keepOpen: true,
        onClick: async () => {
          if (running) return;
          running = true;
          try {
            const outcome = await runCleanup(ids, langPair);
            handle.close();
            report(outcome, langPair);
            await reRenderAfter(async () => {
              if (outcome.done.includes("settings")) await refreshSettings();
              await Promise.all([refreshMaintenance(), refreshActiveTaskCount()]);
            });
            host.refreshHealth();
          } finally {
            running = false;
          }
        },
      },
    ],
  });
}

interface CleanupOutcome {
  done: CleanupId[];
  failed: { id: CleanupId; reason: string }[];
  keptVersions: number;
}

/** 逐项清。一项失败不影响下一项。 */
async function runCleanup(ids: CleanupId[], langPair: string): Promise<CleanupOutcome> {
  const outcome: CleanupOutcome = { done: [], failed: [], keptVersions: 0 };
  for (const id of ids) {
    try {
      const result = await client.request<JsonObject>("/api/maintenance/clear", {
        method: "POST",
        body: JSON.stringify({ category: id, confirmation: true, lang_pair: id === "tm" && langPair ? langPair : undefined }),
      });
      if (id === "task_history") forgetClearedTasks();
      if (id === "review_data") {
        forgetReviewDrafts();
        outcome.keptVersions = num(result.kept_versions, 0);
      }
      if (result.review_data_pending) {
        outcome.failed.push({ id, reason: t("有文件正被占用，还没清完。重新打开 Translator 后会接着清。") });
      } else {
        outcome.done.push(id);
      }
    } catch (error) {
      outcome.failed.push({ id, reason: errorMessage(error) });
    }
    if (!SAFE.includes(id)) ticked.delete(id);
  }
  return outcome;
}

function report(outcome: CleanupOutcome, langPair: string): void {
  // 只清了一个语言对时写明是哪一个，不能说成整个记忆库。
  const named = (id: CleanupId) => (id === "tm" && langPair ? t("{0}（{1}）", cleanupLabel(id), tmPairLabel(langPair)) : cleanupLabel(id));
  const done = SHOWN.filter((id) => outcome.done.includes(id)).map(named).join(t("、"));
  const kept = outcome.keptVersions > 0
    ? t("留下 {0} 份更新前的旧版，里面可能有您手改的内容。", outcome.keptVersions)
    : "";
  if (!outcome.failed.length) {
    showToast({ message: [t("已清理：{0}。", done), kept].filter(Boolean).join(" ") });
    return;
  }
  openModal({
    tone: "warn", icon: "warn",
    title: done ? t("有 {0} 项没有清理完", outcome.failed.length) : t("没有清理成功"),
    body: [
      ...outcome.failed.map(({ id, reason }) => t("没清完：{0}。{1}", named(id), reason)),
      ...(done ? [t("已清理：{0}。", done)] : []),
      ...(kept ? [kept] : []),
    ],
    actions: [{ label: t("知道了"), variant: "primary" }],
  });
}
