// 设置 · 翻译流程：给用户看的「一份文件翻译时经过哪些步骤、各格式有没有这一步」。
//
// 表格由后端按统一核心的登记表生成（GET /api/translation-flow，core/translation_core/user_flow.py），
// 跟着内部开关当前的值走：哪道工序开了、关了，表自动跟着变。这里只负责画；
// 每一行的说明、哪一列有没有，都改 user_flow.py，不在这里手写。

import { ApiClient } from "../api-client";
import { t, pickLocalized } from "../i18n";
import "./settings-flow.css";

type Text3 = Partial<Record<"zh" | "en" | "fr", string>>;
type FlowCell = { state: "yes" | "no" | "part"; text?: Text3 };
type FlowTable = {
  intro: Text3;
  note: Text3;
  columns: { key: string; label: Text3 }[];
  stages: { title: Text3; desc: Text3; steps: { name: Text3; ids: string[]; cells: FlowCell[] }[] }[];
};

const flowClient = new ApiClient();
let table: FlowTable | null = null;
let loading: Promise<FlowTable | null> | null = null;

async function loadTable(): Promise<FlowTable | null> {
  if (!loading) {
    loading = flowClient
      .connect()
      .then(() => flowClient.request<FlowTable>("/api/translation-flow"))
      .then((value) => (table = value))
      .catch(() => {
        loading = null;
        return null;
      });
  }
  return loading;
}

function cellEl(value: FlowCell): HTMLTableCellElement {
  const td = document.createElement("td");
  td.className = "flow-cell";
  if (value.state === "yes") {
    td.classList.add("yes");
    td.textContent = "✓";
    td.setAttribute("aria-label", t("有"));
  } else if (value.state === "no") {
    td.classList.add("no");
    td.textContent = "—";
    td.setAttribute("aria-label", t("没有"));
  } else {
    td.classList.add("part");
    td.textContent = pickLocalized(value.text);
  }
  return td;
}

function stageTable(data: FlowTable, stage: FlowTable["stages"][number]): HTMLTableElement {
  const tableEl = document.createElement("table");
  tableEl.className = "flow-table";
  const head = tableEl.createTHead().insertRow();
  const first = document.createElement("th");
  first.textContent = t("步骤");
  head.append(first);
  for (const column of data.columns) {
    const th = document.createElement("th");
    th.textContent = pickLocalized(column.label);
    head.append(th);
  }
  const body = tableEl.createTBody();
  for (const step of stage.steps) {
    const row = body.insertRow();
    const name = document.createElement("td");
    name.className = "flow-name";
    name.textContent = pickLocalized(step.name);
    row.append(name, ...step.cells.map(cellEl));
  }
  return tableEl;
}

function paint(host: HTMLElement, data: FlowTable): void {
  const intro = document.createElement("p");
  intro.className = "help-flow-note";
  intro.textContent = [pickLocalized(data.intro), pickLocalized(data.note)].filter(Boolean).join(" ");
  host.append(intro);
  data.stages.forEach((stage, index) => {
    const part = document.createElement("div");
    part.className = "help-flow-stage";
    const head = document.createElement("div");
    head.className = "help-flow-stage-head";
    const title = document.createElement("b");
    title.textContent = t("{0}. {1}", index + 1, pickLocalized(stage.title));
    head.append(title);
    const descText = pickLocalized(stage.desc);
    if (descText) {
      const desc = document.createElement("span");
      desc.textContent = descText;
      head.append(desc);
    }
    const wrap = document.createElement("div");
    wrap.className = "help-flow-scroll";
    wrap.append(stageTable(data, stage));
    part.append(head, wrap);
    host.append(part);
  });
}

export function renderFlowPage(host: HTMLElement): void {
  if (table) {
    paint(host, table);
    return;
  }
  const wait = document.createElement("p");
  wait.className = "help-flow-note";
  wait.textContent = t("正在加载…");
  host.append(wait);
  void loadTable().then((data) => {
    if (!wait.isConnected) return;
    wait.remove();
    if (data) paint(host, data);
    else {
      const err = document.createElement("p");
      err.className = "help-flow-note";
      err.textContent = t("暂时读不到翻译流程，请稍后再打开这一页。");
      host.append(err);
    }
  });
}
