/**
 * 工作台：点「开始翻译」被拦下（缺模型、缺组件等）时的说明弹窗。
 * 缺少 ODA（DWG 转换）或 PDF 完整排版引擎时，弹窗内支持就地一键安装并在完成后自动开始翻译。
 */
import {
  ApiClient,
  ApiError,
  apiErrorReason,
  type CadCapabilityStatus,
  type ComponentInstallProgress,
  type Pdf2DocxPluginStatus,
  type PdfComponentsProgress,
} from "../api-client";
import { createProgressBar, openModal, setButtonLabel, showToast } from "../components";
import { t, tx } from "../i18n";
import { navigate } from "../router";
import { redactedText, type JsonObject } from "./workspace-util";
import { MODEL_MISSING_ROLE, type Surface, type SurfaceState, preflightAndSubmit } from "./workspace";

export type InlineInstallKind = "pdf" | "oda";

export interface StartBlockedInstallClient {
  startPdfComponentsInstall(): Promise<PdfComponentsProgress>;
  pdfComponentsInstallProgress(): Promise<PdfComponentsProgress>;
  cancelPdfComponentsInstall(): Promise<PdfComponentsProgress>;
  getPdf2DocxCapability(): Promise<Pdf2DocxPluginStatus>;
  startCadConverterInstall(): Promise<ComponentInstallProgress>;
  cadConverterInstallProgress(): Promise<ComponentInstallProgress>;
  cancelCadConverterInstall(): Promise<ComponentInstallProgress>;
  getCadCapability(): Promise<CadCapabilityStatus>;
}

let blockedInstallClientFactory: (() => Promise<StartBlockedInstallClient>) | null = null;
let blockedPollIntervalMs = 600;

/** 仅用于测试注入客户端与轮询间隔。 */
export function setStartBlockedInstallTestHooks(hooks: {
  clientFactory?: (() => Promise<StartBlockedInstallClient>) | null;
  pollIntervalMs?: number;
} | null): void {
  blockedInstallClientFactory = hooks?.clientFactory ?? null;
  blockedPollIntervalMs = hooks?.pollIntervalMs ?? 600;
}

async function blockedCreateInstallClient(): Promise<StartBlockedInstallClient> {
  if (blockedInstallClientFactory) return blockedInstallClientFactory();
  const instance = new ApiClient();
  await instance.connect();
  return instance;
}

/** 识别支持弹窗内就地一键安装并自动续跑的缺失组件拦截码。 */
export function isInstallableComponentReason(reason: string): InlineInstallKind | null {
  if (reason === "pdf_component_missing" || reason === "pdf_component_missing_no_image") return "pdf";
  if (reason === "cad_capability_missing" || reason === "cad_converter_missing") return "oda";
  return null;
}

function blockedMegabytes(bytes: number): string {
  return String(Math.max(1, Math.round(bytes / 1048576)));
}

function blockedProgressSummary(kind: InlineInstallKind, phase: string, done: number, total: number): { text: string; percent: number } {
  const name = kind === "oda" ? t("图纸转换工具") : t("PDF 完整排版引擎");
  if (phase.endsWith("download") || phase === "download") {
    if (total > 0) {
      const pct = Math.max(5, Math.min(92, (done / total) * 90));
      return {
        text: t("正在下载「{0}」：{1} / {2} MB", name, blockedMegabytes(done), blockedMegabytes(total)),
        percent: pct,
      };
    }
    return { text: t("正在下载「{0}」…", name), percent: 12 };
  }
  if (phase.endsWith("extract") || phase === "extract") {
    return { text: t("正在解压「{0}」…", name), percent: 93 };
  }
  if (phase.endsWith("verify") || phase === "verify") {
    return { text: t("正在校验「{0}」能否在本机运行…", name), percent: 97 };
  }
  return { text: t("正在准备「{0}」…", name), percent: 15 };
}

function blockedOpenInlineComponentModal(
  kind: InlineInstallKind,
  surface: Surface,
  st: SurfaceState,
  payload: JsonObject,
  error: unknown,
  imageReady: boolean,
): void {
  const isOda = kind === "oda";
  const progressBox = document.createElement("div");
  progressBox.className = "blocked-inline-install";
  progressBox.style.display = "none";

  const statusText = document.createElement("div");
  statusText.className = "blocked-inline-status";
  const progressBar = createProgressBar({ percent: 0 });
  progressBox.append(statusText, progressBar.root);

  const errorBox = document.createElement("div");
  errorBox.className = "blocked-inline-error";
  errorBox.style.display = "none";

  let installing = false;
  let cancelled = false;
  let pollTimer: number | null = null;
  let activeClient: StartBlockedInstallClient | null = null;
  let modalHandle: ReturnType<typeof openModal> | null = null;

  const clearPoll = () => {
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
  };

  const primaryButton = (): HTMLButtonElement | null => {
    const acts = modalHandle?.element.querySelector(".macts");
    if (!acts) return null;
    const buttons = acts.querySelectorAll("button");
    return (buttons[buttons.length - 1] as HTMLButtonElement | undefined) ?? null;
  };

  const setInstallBusy = (busy: boolean, label?: string) => {
    const btn = primaryButton();
    if (!btn) return;
    btn.disabled = busy;
    if (busy) btn.setAttribute("aria-busy", "true");
    else btn.removeAttribute("aria-busy");
    if (label) setButtonLabel(btn, label);
  };

  const showInlineError = (message: string) => {
    progressBox.style.display = "none";
    errorBox.style.display = "";
    errorBox.textContent = message;
    installing = false;
    setInstallBusy(false, t("重试安装并开始"));
  };

  const cancelAndClose = () => {
    cancelled = true;
    clearPoll();
    if (installing && activeClient) {
      const clientRef = activeClient;
      void (isOda ? clientRef.cancelCadConverterInstall() : clientRef.cancelPdfComponentsInstall()).catch(() => undefined);
    }
    installing = false;
  };

  const startAndResume = async () => {
    if (installing) return;
    installing = true;
    cancelled = false;
    errorBox.style.display = "none";
    progressBox.style.display = "";
    const initial = blockedProgressSummary(kind, "prepare", 0, 0);
    statusText.textContent = initial.text;
    progressBar.setPercent(initial.percent);
    setInstallBusy(true, t("正在安装…"));

    try {
      const client = await blockedCreateInstallClient();
      activeClient = client;
      if (cancelled) return;
      const started = isOda
        ? await client.startCadConverterInstall()
        : await client.startPdfComponentsInstall();
      if (cancelled) return;

      const handleProgress = async (progress: ComponentInstallProgress | PdfComponentsProgress): Promise<void> => {
        if (cancelled) return;
        const summary = blockedProgressSummary(kind, String(progress.phase || ""), Number(progress.done || 0), Number(progress.total || 0));
        statusText.textContent = summary.text;
        progressBar.setPercent(summary.percent);
        if (progress.running) {
          pollTimer = window.setTimeout(() => {
            pollTimer = null;
            void (isOda ? client.cadConverterInstallProgress() : client.pdfComponentsInstallProgress())
              .then((next) => handleProgress(next))
              .catch((pollErr) => {
                if (!cancelled) {
                  showInlineError(redactedText((pollErr as Error)?.message, t("读取安装进度失败，请重试。")));
                }
              });
          }, blockedPollIntervalMs);
          return;
        }
        // 安装任务结束：核验组件已真正就绪后，关闭弹窗并自动继续原翻译任务。
        if (isOda) {
          const cap = await client.getCadCapability();
          if (cancelled) return;
          if (cap.oda === "connected" || progress.phase === "done") {
            st.cadCapability = cap;
            progressBar.setPercent(100);
            installing = false;
            modalHandle?.close();
            showToast({ message: t("图纸转换工具已就绪，正在自动开始翻译…") });
            void preflightAndSubmit(surface, st, payload);
            return;
          }
          showInlineError(progress.error ? tx(progress.error) : t("图纸转换工具未能完成安装，请重试或前往组件页手动配置。"));
          return;
        }
        const pdfCap = await client.getPdf2DocxCapability();
        if (cancelled) return;
        if (pdfCap.state === "connected" || progress.phase === "done") {
          progressBar.setPercent(100);
          installing = false;
          modalHandle?.close();
          showToast({ message: t("PDF 完整排版引擎已就绪，正在自动开始翻译…") });
          void preflightAndSubmit(surface, st, payload);
          return;
        }
        showInlineError(progress.error ? tx(progress.error) : t("PDF 完整排版引擎未能完成安装，请重试或前往组件页手动配置。"));
      };

      await handleProgress(started);
    } catch (installErr) {
      if (!cancelled) {
        showInlineError(redactedText((installErr as Error)?.message, t("无法启动一键安装，请重试或前往组件页手动配置。")));
      }
    }
  };

  const secondaryAction = isOda
    ? { label: t("前往组件页"), onClick: () => { cancelAndClose(); navigate("plugins", { focus: "oda" }); } }
    : imageReady
      ? {
          label: t("用图像翻译继续"),
          onClick: () => {
            cancelAndClose();
            void preflightAndSubmit(surface, st, { ...payload, pdf_image_route_once: true });
          },
        }
      : { label: t("去设置图像模型"), onClick: () => { cancelAndClose(); navigate("settings", { page: "models", role: "image" }); } };

  modalHandle = openModal({
    wide: true,
    tone: "warn",
    icon: "warn",
    title: isOda ? t("需要安装「图纸转换工具」") : t("需要安装「PDF 完整排版引擎」"),
    body: isOda
      ? [
          redactedText((error as Error)?.message, t("翻译 DWG 图纸需要先准备图纸转换工具（ODA File Converter）。")),
          t("点击下方「一键安装并开始翻译」将自动下载并核验签名（ODA 免费提供，非商业用途免费；点击即视为同意 ODA 条款），完成后自动继续本次翻译。"),
          progressBox,
          errorBox,
        ]
      : [
          redactedText((error as Error)?.message, t("所选 PDF 包含需要保持原排版或原位替换的页面，本机尚未安装 PDF 完整排版引擎。")),
          t("点击下方「一键安装并开始翻译」将在本机就地下载安装，完成后自动继续本次翻译，无需跳转页面。"),
          progressBox,
          errorBox,
        ],
    actions: [
      { label: t("取消"), dismiss: true, onClick: () => cancelAndClose() },
      secondaryAction,
      {
        label: t("一键安装并开始翻译"),
        variant: "primary",
        keepOpen: true,
        onClick: () => void startAndResume(),
      },
    ],
  });
}

/** 判断缺模型拦截是否来自本地免密钥服务（Ollama / LM Studio / vLLM / 自定义本地），避免误提示填写 API 密钥。 */
export function isLocalModelMissingError(error: unknown): boolean {
  const raw = error instanceof ApiError ? error.rawMessage : "";
  const msg = error instanceof Error ? error.message : String(error ?? "");
  return /本地模型|ollama|lm\s*studio|vllm|local model|modèle local/i.test(`${raw}\n${msg}`); // i18n-ignore 匹配后端原话与服务商名
}

/** 缺模型拦截弹窗的引导句：本地服务不要求填写 API 密钥，云端服务提示填写模型名与密钥。 */
export function missingModelGuidance(error: unknown): string {
  return isLocalModelMissingError(error)
    ? t("填写或选择本地模型名称（本地服务无需 API 密钥）后，返回此处点击「开始翻译」。")
    : t("填写模型名称和 API 密钥后，返回此处点击「开始翻译」。");
}

/** 前置校验把任务拦下来时给一个弹窗，不给两秒就消失的提示：任务根本没开始这件事得留在
 *  屏幕上。更要紧的是有些拦截本身是有出路的——审核模型上次测试失败那条就写着「或明确
 *  确认继续」，而 9.2.6 只在提示文字里说了这句话，界面上没有任何按钮能确认，看起来就
 *  像开始按钮坏了。 */
export function showStartBlockedModal(surface: Surface, st: SurfaceState, payload: JsonObject, error: unknown): void {
  // 开始前给审核模型发了一张写着字的测试图（core/image_input_check.py）。不能识别图片的
  // 模型审核每一页都会出错，出路是「本次不审核」或换模型；回了话却没读出字的，图片可能
  // 没送到模型，另给一个「仍用它审核」。两种都只影响这一次任务，设置里的开关不动。
  const imageInputReason = apiErrorReason(error);
  if (imageInputReason === "pdf_review_no_image_input" || imageInputReason === "pdf_review_image_unseen") {
    const unseen = imageInputReason === "pdf_review_image_unseen";
    openModal({
      // 三四个按钮、英法文又长：用宽一些的弹窗，按钮尽量排在一行。
      wide: true,
      tone: "warn",
      icon: "warn",
      title: unseen ? t("统一与复核模型可能没看到图片") : t("统一与复核模型看不了图"),
      body: unseen
        ? [
          t("测试时统一与复核模型有回复，但没有读出测试图中的文字。图片可能未送达模型（例如所用的中转服务没有转发图片），这样的审核结果不可信。"),
          t("建议本次跳过逐页审核直接开始，译文照常输出；或在「设置 → 模型服务 → 统一与复核」中更换模型或连接。"),
          t("如确认该模型能识别图片，也可以仍用它审核。"),
        ]
        : [
          t("逐页审核已开启，但统一与复核模型看不了图，这次会跳过逐页审核，译文照常输出。"),
          t("想要逐页审核的话，可以在「设置 → 模型服务 → 统一与复核」中换一个能看图的模型。统一用词等其他用途不受影响。"),
          t("跳过审核只影响这一次任务，设置不会被修改。"),
        ],
      actions: [
        { label: t("取消") },
        { label: t("前往设置更换模型"), onClick: () => navigate("settings", { page: "models", role: "cleaner" }) },
        ...(unseen
          ? [{
            label: t("仍用它审核"),
            onClick: () => void preflightAndSubmit(surface, st, { ...payload, allow_known_review_failure: true }),
          }]
          : []),
        {
          label: t("跳过审核，直接开始"),
          variant: "primary" as const,
          onClick: () => void preflightAndSubmit(surface, st, { ...payload, allow_skip_pdf_review: true }),
        },
      ],
    });
    return;
  }
  if (apiErrorReason(error) === "pdf_review_model_unavailable") {
    openModal({
      wide: true,
      tone: "warn",
      icon: "warn",
      title: t("统一与复核模型上次的看图测试未通过"),
      body: [
        t("逐页审核已开启，但本机最近一次测试统一与复核模型能否看图时失败。如现在开始，页面将正常翻译，但审核步骤很可能在每一页都出错。"),
        t("建议先在「设置 → 模型服务 → 统一与复核」中重新测试，或将审核档位改为「关闭」后再开始。"),
        t("也可以跳过审核直接开始，或忽略测试结果照常审核。两种都只影响本次任务，设置不会被修改。"),
      ],
      actions: [
        { label: t("取消") },
        { label: t("前往设置重新测试"), onClick: () => navigate("settings", { page: "models", role: "cleaner" }) },
        {
          label: t("忽略并开始"),
          onClick: () => void preflightAndSubmit(surface, st, { ...payload, allow_known_review_failure: true }),
        },
        {
          label: t("跳过审核，直接开始"),
          variant: "primary",
          onClick: () => void preflightAndSubmit(surface, st, { ...payload, allow_skip_pdf_review: true }),
        },
      ],
    });
    return;
  }
  const componentReason = apiErrorReason(error);
  const installKind = isInstallableComponentReason(componentReason);
  if (installKind) {
    blockedOpenInlineComponentModal(
      installKind,
      surface,
      st,
      payload,
      error,
      componentReason === "pdf_component_missing",
    );
    return;
  }
  const missingRole = MODEL_MISSING_ROLE[apiErrorReason(error)];
  if (missingRole) {
    // 以前这里和其他拦截一样只有「知道了」：用户读完「尚未填写模型名称」还得自己去找
    // 设置在哪。直接给一个去「设置 › 模型服务」对应角色的主按钮。
    // 只缺审核模型时照样能翻译（新装默认开着审核）：另给一个这次不审核、直接开始的按钮。
    const canSkip = missingRole === "cleaner";
    openModal({
      tone: "warn",
      icon: "warn",
      title: missingRole === "cleaner" ? t("尚未配置统一与复核模型") : t("尚未配置翻译模型"),
      body: [
        redactedText((error as Error)?.message, t("尚未填写翻译所用的模型。")),
        missingModelGuidance(error),
        ...(canSkip ? [t("跳过审核只影响这一次任务，设置不会被修改。")] : []),
      ],
      actions: [
        { label: t("取消") },
        ...(canSkip
          ? [{ label: t("跳过审核，直接开始"), onClick: () => void preflightAndSubmit(surface, st, { ...payload, allow_skip_pdf_review: true }) }]
          : []),
        { label: t("前往设置"), variant: "primary", onClick: () => navigate("settings", { page: "models", role: missingRole }) },
      ],
    });
    return;
  }
  openModal({
    tone: "warn",
    icon: "warn",
    title: t("本次任务未能开始"),
    body: [redactedText((error as Error)?.message, t("任务准备失败，无更多信息。"))],
    actions: [{ label: t("知道了"), variant: "primary" }],
  });
}
