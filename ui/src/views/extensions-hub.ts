// 「扩展」页（V10.3）：原来的「扩展」「插件」「MCP」三页合成一页三个页签——
// 文件类型（extensions-page）、组件（plugins）、智能体接入（mcp）。三个面板仍是原来的模块，
// 以嵌入模式挂在页签下面的面板里（顶栏由这里设），同一时刻只挂一个。
// 旧 id 由路由别名转过来：navigate("plugins") → 「组件」，navigate("mcp") → 「智能体接入」。

import { clearElement, type View, type ViewParams } from "../router";
import { createSegmented } from "../components";
import { setTopbar } from "../shell";
import { t } from "../i18n";
import { EASE_OUT, motionAllowed } from "../motion";
import * as extensionsPageView from "./extensions-page";
import * as pluginsView from "./plugins";
import * as mcpView from "./mcp";
import "./extensions-hub.css";

type HubTab = "types" | "components" | "agents";

const TABS: HubTab[] = ["types", "components", "agents"];

const PANELS: Record<HubTab, { view: View; label: () => string }> = {
  types: { view: extensionsPageView, label: () => t("文件类型") },
  components: { view: pluginsView, label: () => t("组件") },
  agents: { view: mcpView, label: () => t("智能体接入") },
};

/** 会话内记住上次的页签：从侧栏再进来时停在原处。 */
let activeTab: HubTab = "types";
let panelEl: HTMLDivElement | null = null;
let panelAnimation: Animation | null = null;

function isHubTab(value: unknown): value is HubTab {
  return typeof value === "string" && (TABS as string[]).includes(value);
}

export function mount(container: HTMLElement, params: ViewParams): void {
  if (isHubTab(params.tab)) activeTab = params.tab;
  setTopbar({ title: t("扩展"), subtitle: t("文件类型、可选组件与智能体接入都在这里管理") });
  container.classList.add("xhub");

  const tabs = createSegmented({
    options: TABS.map((tab) => ({ value: tab, label: PANELS[tab].label() })),
    value: activeTab,
    ariaLabel: t("扩展"),
    tabs: true,
    onChange: (value) => {
      if (isHubTab(value)) selectTab(value);
    },
  });
  for (const [index, button] of [...tabs.querySelectorAll("button")].entries()) {
    button.id = `xhub-tab-${TABS[index]}`;
    button.setAttribute("aria-controls", "xhub-panel");
  }

  panelEl = document.createElement("div");
  panelEl.className = "xhub-panel";
  panelEl.id = "xhub-panel";
  panelEl.setAttribute("role", "tabpanel");

  container.append(tabs, panelEl);
  // focus：跳过来时要定位的组件卡片（navigate("plugins", { focus: "pdf" })），只在这次挂载时用。
  mountPanel(activeTab, false, params.focus);
}

export function unmount(): void {
  // 「组件」面板靠 unmount 停掉检测轮询，切走时必须调到。
  PANELS[activeTab].view.unmount?.();
  panelAnimation?.cancel();
  panelAnimation = null;
  panelEl = null;
}

/** 换界面语言后停在同一页签。 */
export function remountParams(): ViewParams {
  return { tab: activeTab };
}

function selectTab(tab: HubTab): void {
  if (tab === activeTab || !panelEl) return;
  PANELS[activeTab].view.unmount?.();
  activeTab = tab;
  mountPanel(tab, motionAllowed());
}

function mountPanel(tab: HubTab, animate: boolean, focus?: unknown): void {
  const panel = panelEl;
  if (!panel) return;
  panelAnimation?.cancel();
  panelAnimation = null;
  clearElement(panel);
  // 面板会被嵌入的视图加上自己的类（plugins-content 等）；每次换页签回到基类，免得叠在一起。
  panel.className = "xhub-panel";
  panel.setAttribute("aria-labelledby", `xhub-tab-${tab}`);
  PANELS[tab].view.mount(panel, focus === undefined ? { embedded: true } : { embedded: true, focus });
  if (animate) {
    panelAnimation = panel.animate(
      [{ opacity: 0, transform: "translateY(6px)" }, { opacity: 1, transform: "none" }],
      { duration: 160, easing: EASE_OUT },
    );
  }
}
