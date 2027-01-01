// 和本机后端（Python 引擎）通信的唯一入口：带令牌的请求、事件流、各接口的类型。视图不直接 fetch。
import { invoke } from "@tauri-apps/api/core";
import { saveBinaryFile } from "./save-file";
import type { FileProgressSnapshot } from "./file-progress";
import { tx } from "./i18n";

export type SidecarInfo = {
  port: number;
  token: string;
  // 打包应用里引擎可执行文件的路径（帮助页「接入智能体」用）；开发构建没有。
  executable?: string;
};

/** 引擎可执行文件的路径，供帮助页拼 MCP 配置和命令行示例；只取路径，不取令牌。 */
export async function sidecarExecutable(): Promise<string> {
  try {
    const info = await invoke<SidecarInfo>("sidecar_info");
    return String(info.executable ?? "");
  } catch {
    return "";
  }
}

export type TaskStatus = {
  task_id: string;
  // `ext:<id>`：运行时注册的翻译类型，名称和图标按描述符取（见 surface-descriptors.ts）。
  surface: "excel" | "word" | "pdf" | "cad" | "cleaner" | "tm_clean" | `ext:${string}`;
  source_label?: string;
  state: "preflight" | "running" | "pausing" | "paused" | "stopping" | "finalizing" | "done" | "completed_with_issues" | "error" | "stopped" | "interrupted";
  terminal: boolean;
  created_at?: number;
  updated_at?: number;
  model_snapshot?: Record<string, unknown>;
  /** 中途换过连接的用途现在实际在用的连接和模型；没换过的用途不在里面。 */
  live_connections?: Record<string, { connection_id?: string; connection_label?: string; model?: string }>;
  task_snapshot?: Record<string, unknown>;
  resource_groups?: Array<Record<string, unknown>>;
  logs?: Array<Record<string, unknown>>;
  // list_tasks() 的 active 数组走 _status_payload(include_result=False)（api/task_manager.py），
  // 报文里根本没有 "result" 这个键——不是 null，是键缺失，JS 里读到的就是 undefined。
  // 只有 recent（历史记录）和单任务详情接口才总带这个键。之前这里写死非可选、只留 null，
  // 等于告诉调用方“这个字段永远在”，把“缺键”和“存在但为 null”混成一回事；调用方一旦按
  // `!== null` 做类型收窄就会在 undefined 上直接调用属性而炸。全仓库现有读取都经过下面
  // 的 record() 兜底、对 undefined/null 一视同仁，运行时没受影响，但类型声明本身是假的。
  result?: Record<string, unknown> | null;
  /** Current per-file status snapshot; absent on older or non-file tasks. */
  file_progress?: FileProgressSnapshot;
  progress?: Record<string, unknown>;
  /** 用户经接口按过停止。缺键（旧历史记录）按「是」处理；false 表示 runner 自行收尾
   *  （如 Word 持续限流），界面要显示后端给的原因。 */
  stop_requested?: boolean;
};

/** CAD 插件与 ODA 能力状态；后端未提供时前端按 unavailable 处理。 */
export type CadCapabilityStatus = {
  plugin: "missing" | "installing" | "enabled" | "error";
  oda: "missing" | "connected" | "incompatible";
  platform?: { system: string; arch: string };
  platform_supported?: boolean;
  enabled?: boolean;
  installed?: boolean;
  converter?: string | null;
  converter_found?: boolean;
  official_download_url?: string;
  oda_bundled?: boolean;
  license_action?: string;
  version?: string;
  detail?: string;
  converter_version?: string | null;
  /** managed：一键安装的（可卸载）；external：用户自己装的（只连接）。 */
  source?: "managed" | "external" | "";
  managed_installed?: boolean;
  one_click_supported?: boolean;
  install?: ComponentInstallProgress;
};

/** 文字识别组件状态；后端未提供时前端按 unavailable 处理。 */
export type OcrPluginStatus = {
  state: "connected" | "missing" | "invalid";
  /** managed：一键安装；manual：用户选的安装位置；system：系统里自动找到的。 */
  source?: "managed" | "manual" | "system" | "";
  path: string;
  version?: string | null;
  languages: string[];
  has_latin: boolean;
  message?: string;
  managed_installed?: boolean;
  one_click_supported?: boolean;
  download_bytes?: number;
  /** ppocr：一键安装的识别模型（中文、日文、西文，加上韩文、西里尔文、阿拉伯文语言包）；tesseract：只认西文，可更新。 */
  engine?: "ppocr" | "tesseract" | "";
  /** 装的是没有语言包的旧版识别模型：可更新。 */
  outdated?: boolean;
  /** 识别模型要用「PDF 处理组件」里的 NumPy、OpenCV：没装它时不能一键安装。 */
  needs_pdf_component?: boolean;
  /** 缺少 PDF 处理组件时，一键安装是否能自动补齐它。 */
  dependency_one_click_supported?: boolean;
  dependency_one_click_reason?: string;
  /** 当前 sidecar 的运行时信息；用于解释为什么当前环境不能自动安装。 */
  recognition_one_click_supported?: boolean;
  one_click_reason?: string;
  runtime_python?: string;
  runtime_platform?: string;
  runtime_architecture?: string;
  install?: ComponentInstallProgress;
};

/** 插件页「一键安装」的进度（后台安装，页面轮询）。 */
export type ComponentInstallProgress = {
  running: boolean;
  phase: "" | "download" | "dependency_download" | "dependency_extract" | "dependency_verify"
    | "extract" | "verify" | "done" | "failed";
  done: number;
  total: number;
  error: string;
  /** 用户自己取消的：不算失败。 */
  cancelled?: boolean;
  finished: number;
};
export type PdfComponentInstallProgress = ComponentInstallProgress;

/** 「PDF 处理组件」（pdf2docx + PyMuPDF）状态：一键安装的，或用户自己装的 pdf2docx。 */
export type Pdf2DocxPluginStatus = {
  state: "connected" | "missing" | "invalid";
  /** managed：一键安装的；manual：选择安装位置连接的。 */
  source?: "" | "managed" | "manual";
  path: string;
  message?: string;
  managed_installed?: boolean;
  manual_path?: string;
  one_click_supported?: boolean;
  download_bytes?: number;
  install?: PdfComponentInstallProgress;
  /** 组件里的 PyMuPDF 能否加载（原位替换要用）。 */
  inplace?: boolean;
  inplace_message?: string;
  pymupdf_version?: string;
};

/** 「段落重排组件」（BabelDOC）状态：只能一键安装。 */
export type BabeldocPluginStatus = {
  state: "connected" | "missing";
  installed: boolean;
  version?: string;
  outdated?: boolean;
  path?: string;
  /** 装着，但它要用的「PDF 处理组件」没装（或被卸载了）。 */
  needs_pdf_component?: boolean;
  one_click_supported?: boolean;
  one_click_reason?: string;
  download_bytes?: number;
  /** 缺少「PDF 处理组件」时一键安装要先补的大小。 */
  dependency_bytes?: number;
  install?: ComponentInstallProgress;
};

/** 「PDF 组件」大类「全部安装」的进度：phase 是「项:阶段」（如 babeldoc:download），done/total 按全部要下载的字节算。 */
export type PdfComponentsItem = "pdf" | "babeldoc" | "ocr";
export type PdfComponentsProgress = Omit<ComponentInstallProgress, "phase"> & {
  phase: string;
  items: Partial<Record<PdfComponentsItem, { status: "pending" | "running" | "done" | "failed" | "cancelled"; error: string }>>;
};
export type PdfComponentsStatus = {
  missing: PdfComponentsItem[];
  download_bytes: number;
  one_click_supported: boolean;
  unsupported: PdfComponentsItem[];
  /** 装着、但不是当前测过的那一版：打开软件时提示可更新。 */
  outdated?: PdfComponentsItem[];
  outdated_bytes?: number;
  install: PdfComponentsProgress;
};

/** 三种界面语言的同一段文字（描述符里的标签、文件名词等）。 */
export type LocalizedText = Partial<Record<"zh" | "en" | "fr", string>>;

/** 板块类型描述符（GET /api/surfaces），一个翻译页面一条。见 api/surfaces/base.py Surface.describe。 */
export type SurfaceDescriptor = {
  key: string;
  /** 随应用发布的四个页面和记忆库清洗；界面仍用自己编译期的表画它们。 */
  builtin: boolean;
  label: LocalizedText;
  file_noun: LocalizedText;
  /** 一个文件时的叫法（英文、法文单数）；旧版后端或清单没写时没有。 */
  file_noun_one?: LocalizedText;
  icon: string;
  /** 一两句话说明这个类型翻什么、哪些内容不翻；格式适配器的清单里有才有，页面「选项」标题旁的「?」显示它。 */
  description?: LocalizedText;
  /** 格式适配器清单自带的内置规则（没有时为空，用应用通用的那份）；「翻译参数」里这个类型的页签用作默认值。 */
  prompt?: string;
  extensions: string[];
  capabilities: {
    requires_source: boolean;
    can_pause: boolean;
    pause_mode: "immediate" | "file_boundary";
    can_resume: boolean;
    can_end_paused: boolean;
    bilingual: boolean;
    translation_only: boolean;
  };
  /** 各阶段名，与进度权重一一对应；按整体百分比报进度的页面（CAD）为空。 */
  phases: LocalizedText[];
  /** 运行设置里的选项；内置页面为空。开关（toggle）的 default 是布尔值；多选一（choice）的 default
   *  是 choices 里某一项的 value；数字（number）的 default 是数字，单位是 unit（units 为空时不带单位）。 */
  options: Array<{
    key: string;
    kind: "toggle" | "choice" | "number";
    label: LocalizedText;
    help: LocalizedText;
    default: boolean | string | number;
    choices?: Array<{ value: string; label: LocalizedText }>;
    min?: number | null;
    max?: number | null;
    units?: Array<{ value: string; label: LocalizedText }>;
    unit?: string;
    /** 从属于前面的选项：那些选项取列出的值时才显示，画在它下面。 */
    show_when?: Record<string, Array<boolean | string>>;
  }>;
  /** 由格式适配器生成的类型才有（api/surfaces/adapter.py）：来自清单的 id、版本和来源。 */
  adapter?: { id: string; version: string; origin: "bundled" | "installed"; license: string; repo: string };
  /** 格式适配器生成的类型才有：没在「扩展」页拨过时是否显示在侧栏（随应用提供、清单要求的才为 true）。 */
  visible_by_default?: boolean;
  /** 格式适配器生成的类型才有：侧栏默认顺序里紧跟在哪个类型后面（如 "word"）；空表示排在最后。 */
  sidebar_after?: string;
};

/** 「添加扩展…」检查一个文件夹或 zip 的结果（POST /api/extensions/preview），确认弹窗照它画。 */
export type ExtensionPreview = {
  id: string;
  key: string;
  version: string;
  label: LocalizedText;
  extensions: string[];
  license: string;
  repo: string;
  source: string;
  kind: "folder" | "zip";
  file_count: number;
  sample_count: number;
  size: number;
  sha256: string;
  /** 后端原话（中文），显示前用 tx() 翻。 */
  warnings: string[];
  action: "install" | "upgrade" | "downgrade" | "reinstall";
  installed_version: string;
};

/** 已装的扩展（GET /api/extensions/installed）；ok 为 false 时装坏了，原因在 problem。 */
export type InstalledExtension = {
  id: string;
  key: string;
  version: string;
  label?: LocalizedText;
  ok: boolean;
  problem: string;
  registered: boolean;
};

/** 扩展安装任务（POST install / registry/install 之后轮询 install-progress）。 */
export type ExtensionInstallProgress = Omit<ComponentInstallProgress, "phase"> & {
  phase: "" | "download" | "verify" | "install" | "done" | "failed";
  label?: string;
  result?: { id: string; version: string; label?: LocalizedText } | null;
};

/** 扩展列表里的一个条目（GET /api/extensions/registry），字段同扩展列表仓库的 schema。 */
export type RegistryExtension = {
  id: string;
  name: LocalizedText;
  summary: LocalizedText;
  extensions: string[];
  author: string;
  repo: string;
  license: string;
  version: string;
  size: number;
  status: "official" | "reviewed";
  state: "available" | "installed" | "update" | "incompatible" | "bundled";
  installed_version: string;
  /** 后端原话（中文）。 */
  incompatible_reason: string;
};

export type ExtensionRegistry = {
  entries: RegistryExtension[];
  fetched_at: number;
  /** 联网失败、用的是缓存（或什么都没有）。 */
  stale: boolean;
  error: string;
  registry_home: string;
  template_home: string;
};

export type SseEvent = {
  id: number;
  type: string;
  data: Record<string, unknown>;
};

export type TaskPreflight = {
  requires_confirmation: boolean;
  confirmation_token?: string;
  risk?: Record<string, unknown>;
  candidate_snapshot?: Record<string, unknown>;
};

export type TaskList = {
  active: TaskStatus[];
  recent: TaskStatus[];
};

/** GET /api/tasks/{task_id}/pdf-pages 里单页快照。pending_action 为空串表示没有排队中的操作；
 *  运行中排上的有空位就执行，暂停中排上的等继续翻译——见 PdfPagesSnapshot.actionable 的说明。 */
export type PdfPage = {
  page_number: number;
  status: string;
  review_status: string;
  attempts: number;
  placeholder: boolean;
  /** 每一版都没画全、没有采用的失败页：PDF 里放的是原页。 */
  incomplete?: boolean;
  error: string;
  review_summary: string;
  pending_action: "" | "regenerate" | "skip";
  user_skipped: boolean;
  /** 已从队列取出、正在重新生成（不能再取消）。这时 status 可能是 pending，先看这一项。 */
  retry_active?: boolean;
  /** 按「跳过 A3 及更大的页面」的尺寸判定被跳过——原始矢量内容整页直传到输出，没有译文也没有页图。
   *  和 user_skipped（用户在逐页面板里手动跳过）是两回事，展示上也必须分开：这个不是异常。 */
  skipped_oversize: boolean;
  /** 「原位替换文字（Beta）」：这一页按设置走了原位替换。done = 已替换并装进输出；
   *  kept_original = 没成功（出错/自检不过/没有可替换的字），输出里是原页。 */
  inplace_requested?: boolean;
  inplace_status?: "" | "done" | "kept_original" | "stopped";
  /** 原位替换正在做这一页（识别、翻译或写回）；还没轮到的页为 false。 */
  inplace_active?: boolean;
  inplace_written?: number;
  inplace_kept?: number;
  inplace_review?: number;
  /** 空间不足仍写入译文、已标记复核的处数。 */
  inplace_overflow?: number;
  /** 接口放弃、没拿到译文而保留原文的处数（也在 inplace_review_items 里，kind 为 untranslated）。 */
  inplace_untranslated?: number;
  /** 译文已写入、但未采用记忆库中设定的译法的处数（也在 inplace_review_items 里，kind 为 term）。 */
  inplace_term_review?: number;
  inplace_review_items?: { text: string; reason: string; detail?: string; kind?: string; box_px?: number[] }[];
  inplace_message?: string;
  /** 首选方式用不了、保底也用不了而保留原样的原因（比如没有设置图像翻译模型）。 */
  kept_reason?: string;
  /** 按设置原样保留的真实原因（大幅面开了跳过开关、图纸或扫描页选了原样保留）；旧记录为空。 */
  kept_by_setting?: string;
  /** 自动识别里判断为空白页、按原页放进输出的页（同时也是 skipped_oversize）。 */
  blank_page?: boolean;
  /** 首选方式用不了、改用整页图像翻译的原因。 */
  route_note?: string;
  /** 混合文件里转 Word 翻译的正文页（Beta）："" | done | failed | stopped。 */
  word_requested?: boolean;
  word_status?: string;
  word_message?: string;
  /** 段落重排（BabelDOC）译好、通过了逐页检查的页："" | done；没通过的页改转 Word，写在 route_note。 */
  babeldoc_status?: string;
  babeldoc_message?: string;
  /** 本地质检给这一页挂了疑点（版式/文本比例异常之类），译文仍然采用了。跟 review_status 无关：
   *  质检在送审之前跑，审核判「通过」也不会把它清掉，所以两个信号要分别显示。 */
  quality_flagged: boolean;
  quality_message: string;
  /** 译文太长、按应急比例强行缩排过。同样是「采用了但建议看一眼」，跟质检疑点并列。 */
  emergency_ratio_normalized: boolean;
  has_source_image: boolean;
  has_translated_image: boolean;
  /** 这一页留着上一版译文（上一次单页重生成把旧译图顶下来时留的，只留紧邻一版）。
   *  对比弹窗靠它决定要不要出「当前版／上一版」切换和「换回这一版」。 */
  has_previous_image: boolean;
  /** 逐页复核用（core/formats/pdf/pdf_page_checks.py）。以前版本的后台没有这几项。 */
  checked?: boolean;
  can_check?: boolean;
  /** 用户看的是哪一版：标「没问题」时带回去，页变过就不算数。 */
  version?: string;
  doubts?: PdfPageDoubt[];
  /** 疑点的框是在多大的图上量的（宽、高，像素）；没有时就是页图本身的大小。 */
  box_space?: number[] | null;
  /** 几页一起重新排版后页数变了：译文图是位置最近的一页，不一定正好对应。 */
  nearest_page?: boolean;
  /** 审核有没有做成：not_run 这一页没审成，no_model 整个任务没有能用的审核模型，partial 只核对了一部分。 */
  check_state?: "" | "not_run" | "no_model" | "partial";
  check_notes?: string[];
};

/** 一处疑点。框是页图上的像素，对不上页图的没有框。 */
export type PdfPageDoubt = {
  id: number;
  severity: "error" | "check";
  kind: string;
  source: string;
  printed: string;
  note: string;
  source_box: number[] | null;
  box: number[] | null;
};

/** PDF 翻译方式（Beta）：设置面板用的本机条件。 */
export type PdfRouteCapabilities = {
  image_model_ready: boolean;
  image_model_message: string;
  word_component: boolean;
  /** 「PDF 处理组件」里的 PyMuPDF 能否加载：原位替换要用。 */
  inplace_component?: boolean;
  inplace_component_message?: string;
  office_engine: string;
  office_message: string;
  inplace_target_ok: boolean;
  /** 原位替换写不了的目标语言（基础代码，如 ar、th）：这些文字要连写排版。 */
  inplace_unsupported_targets?: string[];
  /** 「段落重排组件」（BabelDOC）装好了没有：装了时按页自动选择的文字页先用它。 */
  babeldoc_component?: boolean;
};

/** 一份 PDF 里按页自动选择会怎样处理的各类页（空白页不算；图纸含放不进 Word 的大页）。 */
export type PdfPageKindCounts = { text: number; drawing: number; scan: number };

/** 逐页复核里的一处改正：某条疑点（编号），或译文里现在写的字，应当改成什么。 */
export type PdfPageCorrection = { doubt?: number; find?: string; value: string };

export type PdfPageFile = {
  name: string;
  relative_path: string;
  source_type: string;
  status: string;
  error: string;
  page_count: number;
  /** 翻译方式（Beta 分支）：读文件时的判断 text / drawing / scan / mixed（整页图像翻译时为空）。 */
  document_kind?: string;
  translated_docx_path?: string;
  /** 输出 PDF 里附的复核页和「没问题」标记对不上：离开复核时更新。 */
  review_pages_out_of_step?: boolean;
  pages: PdfPage[];
};

/** CAD 重新写图：逐张图纸的结果（复核译文写回 CAD 任务时用）。 */
export type CadReviewRewriteResult = {
  file: string;
  name: string;
  ok: boolean;
  message: string;
  changed?: number;
  untranslated?: number;
  layout_unresolved?: number;
};

/** 任务详情「复核译文」（api/review_edit_service.py）。Word、Excel、扩展格式、CAD、PDF 共用一套。 */
export type ReviewEditPdfScope = {
  total_pages: number;
  editable_pages: number;
  image_pages: number;
  other_uneditable_pages: number;
  supported_routes: string[];
  babeldoc_pages?: number;
  inplace_pages?: number;
  babeldoc_component_installed?: boolean;
};

export type ReviewEditWarning = {
  file?: string;
  page?: number;
  row_id?: string;
  reason?: string;
  message?: string;
};

export type ReviewEditRow = {
  key: string;
  source: string;
  /** 模型给的译文（CAD：第一次写进图纸的译文）。 */
  model: string;
  /** 现在的译文：改过就是改后的；保留原文时等于原文。 */
  current: string;
  kept: boolean;
  /** 改过、还没写回。 */
  pending: boolean;
  /** 以前写回过的修改。 */
  applied: boolean;
  review: boolean;
  /** 翻译时被标成需复核（写回以后也还是 true）：复核页列表只列这些。 */
  flagged: boolean;
  /** 点了「没问题」：复核是误报，译文不改。 */
  confirmed: boolean;
  reason: string;
  count?: number | null;
  issue?: Record<string, unknown> | null;
  /** 内部位置（正文段落 12、Sheet1!B3、第 3 页）；没有时为空。 */
  location?: string;
  /** PDF 页码（1-based）；非 PDF 格式缺省。 */
  page?: number;
  /** PDF 原位替换行 ID（如 R0012）。 */
  row_id?: string;
  /** PDF 页面路由（inplace / screenshot 等）。 */
  route?: string;
  /** 是否可原位改写；缺省按 true 处理，false 表示物理不可安全擦除重写或缺少对应组件。 */
  writable?: boolean;
  /** 不可改写原因（优先级高于 reason，便于在保留复核原因的同时说明不可写原因）。 */
  unwritable_reason?: string;
  /** 段落重排（BabelDOC）段落中受保护的公式占位符列表（如 ["{v1}"]）。 */
  protected_tokens?: string[];
  /** 段落重排（BabelDOC）原文是否包含行内样式（上下标/粗斜体等）。 */
  has_inline_styles?: boolean;
  before: string[];
  after: string[];
  order: number;
  /** 「按要求重译」这一条的状态（没有时为 null）。 */
  ask?: ReviewAsk | null;
};

/** 「按要求重译」（api/review_ask_service.py）：一条在等、回来待确定或失败的重译。 */
export type ReviewAskWarning = { text: string; args: string[] };
export type ReviewAskSuggestion = {
  id: string;
  /** memory 记忆库固定译法；keep 保护片段；forbid 核对不能出现；requirement 附加要求（存用户原话）。 */
  kind: "memory" | "keep" | "forbid" | "requirement";
  source: string;
  target: string;
  text: string;
  checked: boolean;
  /** 记忆库里原来的不同译法（「会把原来的 X 改成 Y」）。 */
  replaces: string;
  /** 各生效范围下会被改掉的原译法；没有的范围不改任何一条。 */
  replaces_in?: Record<string, string>;
};
export type ReviewAskScope = {
  default: { kind: "folder" | "file" | "all"; value: string };
  folders: string[];
  file: string;
};
export type ReviewAskBatchItem = {
  file: string;
  key: string;
  file_name: string;
  source: string;
  current: string;
  translation: string;
  location: string;
  order?: number;
};
export type ReviewAsk = {
  file: string;
  key: string;
  request: string;
  state: "running" | "ready" | "failed";
  before: string;
  translation?: string;
  note?: string;
  error?: string;
  failed_request?: string;
  warnings?: ReviewAskWarning[];
  unchanged?: boolean;
  suggestions?: ReviewAskSuggestion[];
  only_here?: boolean;
  scope?: ReviewAskScope;
  similar?: { count: number; terms: string[]; adopted?: number };
  history?: { request: string; translation: string }[];
  batch?: { state: "running" | "ready" | "failed"; total?: number; items?: ReviewAskBatchItem[]; error?: string; missing?: number };
};

export type ReviewEditFile = {
  key: string;
  /** 改过的词记进记忆库时默认的生效范围（这份文件所在的文件夹）。 */
  memory_scope?: string;
  name?: string;
  output_name?: string;
  page_count?: number;
  editable_page_numbers?: number[];
  image_page_numbers?: number[];
  rows: ReviewEditRow[];
};

export type ReviewEditRewriteState = {
  active: boolean;
  ok?: boolean;
  message?: string;
  count?: number;
  remembered?: number;
  files?: string[];
  /** 翻译时没有生成译文、这次跳过的文件名。 */
  skipped_files?: string[];
  /** CAD：逐张图纸的结果。 */
  results?: CadReviewRewriteResult[];
  /** PDF：写回后改后空间偏紧 / 未能写入的统计与行级警告。 */
  overflow_count?: number;
  skipped_count?: number;
  warnings?: ReviewEditWarning[];
  updated_pages?: Record<string, number[]>;
  finished_at?: number;
};

export type ReviewEditTotals = { rows: number; review: number; pending: number; applied: number };

export type ReviewEditPage = {
  task_id: string;
  kind: "generic" | "cad" | "pdf";
  target_lang: string;
  rewritable: boolean;
  reason: string;
  pdf_scope?: ReviewEditPdfScope;
  overflow_count?: number;
  skipped_count?: number;
  warnings?: ReviewEditWarning[];
  files: ReviewEditFile[];
  totals: ReviewEditTotals;
  rewrite: ReviewEditRewriteState;
  max_len: number;
  /** 正在按要求重译的条数（有时「按修改更新译文」灰着）。 */
  asking?: number;
};

export type ReviewEditSummary =
  | { available: false; reason?: string }
  | {
      available: true;
      kind?: "generic" | "cad" | "pdf";
      rewritable: boolean;
      reason: string;
      pdf_scope?: ReviewEditPdfScope;
      editable_pages_by_file?: Record<string, number[]>;
      overflow_count?: number;
      skipped_count?: number;
      warnings?: ReviewEditWarning[];
      updated_pages?: Record<string, number[]>;
      totals: ReviewEditTotals;
      rewrite: ReviewEditRewriteState;
      max_len: number;
    };

/** actionable（= 运行中或暂停中，且还没开始生成输出文件）是页级操作按钮唯一的可用性开关，不要用 task 本身的 state/terminal
 *  代替——这份快照的 state/terminal/actionable 是后端针对页操作单独算出来的。 */
export type PdfPagesSnapshot = {
  task_id: string;
  state: string;
  terminal: boolean;
  actionable: boolean;
  /** 这次任务有没有开逐页审核。卡片副标题按它改口，否则关着审核时会写「审核模型逐页检查」
   *  而同一张表里每一行都是「未审核」。 */
  review_enabled: boolean;
  /** 终态任务的单页重生成走的是另一条路：不排队、立刻跑、跑完覆盖输出文件。所以可用性
   *  也另算——actionable 说的是「没结束，可以排队页操作」，这一条说的是「已结束，但还能
   *  把某一页重跑一遍」。两个开关不会同时为真。 */
  rerun_actionable: boolean;
  /** 现在能不能标「没问题」。以前版本的后台没有这一项。 */
  check_actionable?: boolean;
  /** 终态没有 SSE 可用（事件流在终态就结束了），这份快照是界面唯一的重生成进度来源。 */
  rerun: PdfPageRerunState;
  files: PdfPageFile[];
};

/** 单页操作被接下后的回应。cancelled：撤掉了哪个操作，空串表示已经没有在排队的。applies_on：now 有空位就跑；resume 等继续翻译；running 这一页已经在重新生成。 */
export type PdfPageActionAccepted = { accepted: { applies_on?: "now" | "resume" | "running"; cancelled?: string } };

export type PdfPageRerunState = {
  active: boolean;
  relative_path: string;
  page_number: number;
  error: string;
};

export type StreamOptions = {
  lastEventId?: number;
  onConnectionState?: (state: "connected" | "reconnecting") => void;
  signal?: AbortSignal;
};

/** 错误响应的 detail 一般是一句中文；但 FastAPI 自己的请求校验失败（422）给的是一个
 *  对象数组，直接 String() 出来就是「[object Object]」。那种情况换成一句人话。 */
function errorDetail(payload: { detail?: unknown }, fallback: string): string {
  const detail = payload.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) return "提交的内容格式不正确，本次操作未生效。"; // i18n-ignore 作为后端原话进 ApiError，构造时由 tx() 翻译，rawMessage 保留中文
  return fallback;
}

/** 后端的错误响应除了 detail 还可能带一个 reason（稳定的机器码）。有出路的拦截靠它区分：
 *  比对中文句子太脆，改一个字界面就认不出来了。 */
export class ApiError extends Error {
  readonly status: number;
  readonly reason: string;
  /** 后端原话（中文）。message 已按界面语言翻好；要按句子内容判断时用这个。 */
  readonly rawMessage: string;

  constructor(message: string, status: number, reason = "") {
    super(tx(message));
    this.name = "ApiError";
    this.status = status;
    this.reason = reason;
    this.rawMessage = message;
  }
}

/** 从任意 catch 到的东西里取 reason，取不到就是空串。 */
export function apiErrorReason(error: unknown): string {
  return error instanceof ApiError ? error.reason : "";
}

/** 后端读不了设置文件时的 reason（多半被杀毒、备份软件短暂占用），这时它不给默认值。 */
export const SETTINGS_UNREADABLE = "settings_file_unreadable";
const SETTINGS_RETRY_DELAYS_MS = [1000, 2000];

export class ApiClient {
  #baseUrl = "";
  #token = "";

  async connect(): Promise<void> {
    const info = await invoke<SidecarInfo>("sidecar_info");
    this.#baseUrl = `http://127.0.0.1:${info.port}`;
    this.#token = info.token;
    await this.request("/health");
  }

  /**
   * timeoutMs：等这么久还没拿到完整答复就不再等，抛 reason 为 "timeout" 的 ApiError。
   * 后台那边不一定停下，只是界面不再无限转圈；调用方按 reason 换成自己那一页的说法。
   */
  async request<T>(
    path: string,
    options: RequestInit & { timeoutMs?: number } = {},
  ): Promise<T> {
    // 只重试读取：启动时占用几秒很常见，等一下就能画出用户真正的设置。保存照样立刻报错。
    for (const delay of options.method ? [] : SETTINGS_RETRY_DELAYS_MS) {
      try {
        return await this.#requestOnce<T>(path, options);
      } catch (error) {
        if (apiErrorReason(error) !== SETTINGS_UNREADABLE) throw error;
        await new Promise((resolve) => setTimeout(resolve, delay));
      }
    }
    return this.#requestOnce<T>(path, options);
  }

  async #requestOnce<T>(path: string, options: RequestInit & { timeoutMs?: number }): Promise<T> {
    const { timeoutMs, ...init } = options;
    const headers = new Headers(init.headers);
    headers.set("X-Translator-Token", this.#token);
    if (init.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    let timedOut = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    if (timeoutMs && timeoutMs > 0) {
      const controller = new AbortController();
      const outer = init.signal;
      if (outer) {
        if (outer.aborted) controller.abort();
        else outer.addEventListener("abort", () => controller.abort(), { once: true });
      }
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs);
      init.signal = controller.signal;
    }
    try {
      const response = await fetch(`${this.#baseUrl}${path}`, {
        ...init,
        headers,
      });
      if (!response.ok) {
        const fallback = `${response.status} ${response.statusText}`;
        const payload = await response.json().catch(() => ({ detail: fallback }));
        throw new ApiError(
          errorDetail(payload, fallback),
          response.status,
          typeof payload.reason === "string" ? payload.reason : "",
        );
      }
      if (response.status === 204) {
        return undefined as T;
      }
      return (await response.json()) as T;
    } catch (error) {
      if (timedOut) throw new ApiError("等待超时，没有收到答复。", 0, "timeout"); // i18n-ignore 作为后端原话进 ApiError，构造时由 tx() 翻译
      throw error;
    } finally {
      if (timer !== undefined) clearTimeout(timer);
    }
  }

  /**
   * 取一个二进制响应，弹原生保存框写到用户选定的路径。返回写入的路径，null = 用户取消。
   *
   * 保存框里的默认文件名优先用后端 Content-Disposition 里的那个，拿不到才退回调用方
   * 给的兜底名——诊断包的名字带时间戳和场景，是后端算出来的。
   * `init` 用于需要 POST 请求体才能生成的包（例如反馈页「保存为 ZIP」）。
   *
   * 不能用 `<a download>` 交给 WebView 下载：macOS 的 WKWebView 会静默丢弃它，
   * 原因见 save-file.ts 顶部注释。
   */
  async saveBinaryDownload(path: string, fallbackFilename: string, init: RequestInit = {}): Promise<string | null> {
    const headers = new Headers(init.headers);
    headers.set("X-Translator-Token", this.#token);
    if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
    const response = await fetch(`${this.#baseUrl}${path}`, { ...init, headers });
    if (!response.ok) {
      const fallback = `${response.status} ${response.statusText}`;
      const payload = await response.json().catch(() => ({ detail: fallback }));
      throw new Error(errorDetail(payload, fallback));
    }
    const disposition = response.headers.get("Content-Disposition") || "";
    const filename = disposition.match(/filename="?([^";]+)"?/i)?.[1] || fallbackFilename;
    return saveBinaryFile(filename, await response.arrayBuffer());
  }

  async streamTask(
    taskId: string,
    onEvent: (event: SseEvent) => void,
    options: StreamOptions = {},
  ): Promise<number> {
    let lastEventId = options.lastEventId ?? 0;
    let attempt = 0;
    while (!options.signal?.aborted) {
      const headers = new Headers({ "X-Translator-Token": this.#token });
      if (lastEventId) {
        headers.set("Last-Event-ID", String(lastEventId));
      }
      let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
      try {
        const response = await fetch(`${this.#baseUrl}/api/tasks/${taskId}/events`, {
          headers,
          signal: options.signal,
        });
        if (!response.ok || !response.body) {
          throw new Error("Could not open the task event stream.");
        }

        options.onConnectionState?.("connected");

        reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let eventId = 0;
        let eventType = "message";
        let dataLines: string[] = [];
        let terminal = false;
        const emit = () => {
          if (!dataLines.length) {
            return;
          }
          const event = {
            id: eventId,
            type: eventType,
            data: JSON.parse(dataLines.join("\n")) as Record<string, unknown>,
          };
          lastEventId = Math.max(lastEventId, event.id);
          onEvent(event);
          terminal = ["done", "completed_with_issues", "error", "stopped", "interrupted"].includes(event.type);
          eventId = 0;
          eventType = "message";
          dataLines = [];
        };

        while (!terminal) {
          const chunk = await reader.read();
          if (chunk.done) {
            emit();
            break;
          }
          // Only actual stream data counts as progress. Resetting on any 200
          // would turn a stream that dies right after the headers (e.g. the
          // task is gone server-side) into an infinite fast reconnect loop.
          if (chunk.value?.length) {
            attempt = 0;
          }
          buffer += decoder.decode(chunk.value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() ?? "";
          for (const rawLine of lines) {
            const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
            if (!line) {
              emit();
            } else if (line.startsWith("id: ")) {
              eventId = Number(line.slice(4));
            } else if (line.startsWith("event: ")) {
              eventType = line.slice(7);
            } else if (line.startsWith("data: ")) {
              dataLines.push(line.slice(6));
            }
          }
        }
        if (terminal) {
          return lastEventId;
        }
        // 干净的 200 但连一个终态事件都没见到（比如快照竞态把本地状态短暂打回非终态，
        // 调用方拿着这份「还在跑」的判断重新打开流，而服务端这边任务其实已经结束，
        // 于是连接一建立就直接关闭、body 是空的）——这条路径不抛异常，如果这里不检查
        // 重试上限，就会绕开下面 catch 块里 attempt >= 7 的封顶，变成每隔至多 5 秒
        // 重连一次、永不停止的死循环。抛出后交给下面同一个 catch 走同样的封顶逻辑。
        if (attempt >= 7) {
          throw new Error("Task event stream closed without ever reaching a terminal event.");
        }
      } catch (error) {
        if (options.signal?.aborted) {
          return lastEventId;
        }
        if (attempt >= 7) {
          throw error;
        }
      } finally {
        if (reader) {
          // 终态事件可能先于 EOF 到达。中止请求后流也可能已报错，此时只需解锁。
          void reader.cancel().catch(() => undefined);
          reader.releaseLock();
        }
      }
      const { signal } = options;
      if (signal?.aborted) return lastEventId;
      options.onConnectionState?.("reconnecting");
      if (signal?.aborted) return lastEventId;
      await new Promise<void>((resolve) => {
        const finish = () => {
          window.clearTimeout(timer);
          signal?.removeEventListener("abort", finish);
          resolve();
        };
        const timer = window.setTimeout(finish, Math.min(5_000, 300 * (2 ** attempt)));
        signal?.addEventListener("abort", finish, { once: true });
      });
      if (signal?.aborted) return lastEventId;
      attempt += 1;
    }
    return lastEventId;
  }

  async preflightTask(payload: Record<string, unknown>): Promise<TaskPreflight> {
    return this.request<TaskPreflight>("/api/tasks/preflight", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  }

  async listTasks(): Promise<TaskList> {
    return this.request<TaskList>("/api/tasks");
  }

  /** 最近 200 条以外的旧任务，一次一页；字段只够列表用，整条记录用 getTask() 取。 */
  async listArchivedTasks(before: number | null): Promise<{ tasks: TaskStatus[]; next_before: number | null }> {
    return this.request(`/api/tasks/archived${before === null ? "" : `?before=${before}`}`);
  }

  async fetchSurfaces(): Promise<SurfaceDescriptor[]> {
    const payload = await this.request<{ surfaces?: SurfaceDescriptor[] }>("/api/surfaces");
    return Array.isArray(payload.surfaces) ? payload.surfaces : [];
  }

  async installedExtensions(): Promise<{ extensions: InstalledExtension[]; install: ExtensionInstallProgress }> {
    return this.request("/api/extensions/installed");
  }

  /** 检查文件夹或 zip，不改动任何东西；检查不通过时抛 ApiError（rawMessage 里多条问题用「；」连接）。 */
  async previewExtension(path: string): Promise<ExtensionPreview> {
    return this.request<ExtensionPreview>("/api/extensions/preview", { method: "POST", body: JSON.stringify({ path }) });
  }

  /** 用户在确认弹窗里点了「安装」之后调用；sha256 是 preview 给的，文件在两步之间变了就不装。 */
  async installExtension(path: string, sha256: string): Promise<ExtensionInstallProgress> {
    return this.request<ExtensionInstallProgress>("/api/extensions/install", {
      method: "POST",
      body: JSON.stringify({ path, sha256, confirmed: true }),
    });
  }

  async installRegistryExtension(id: string): Promise<ExtensionInstallProgress> {
    return this.request<ExtensionInstallProgress>("/api/extensions/registry/install", {
      method: "POST",
      body: JSON.stringify({ id, confirmed: true }),
    });
  }

  async extensionInstallProgress(): Promise<ExtensionInstallProgress> {
    return this.request<ExtensionInstallProgress>("/api/extensions/install-progress");
  }

  async uninstallExtension(id: string): Promise<void> {
    await this.request(`/api/extensions/${encodeURIComponent(id)}/uninstall`, { method: "POST", body: JSON.stringify({}) });
  }

  async extensionRegistry(force = false): Promise<ExtensionRegistry> {
    return force
      ? this.request<ExtensionRegistry>("/api/extensions/registry/refresh", { method: "POST", body: JSON.stringify({}) })
      : this.request<ExtensionRegistry>("/api/extensions/registry");
  }

  async getCadCapability(): Promise<CadCapabilityStatus> {
    return this.request<CadCapabilityStatus>("/api/plugins/cad");
  }

  async installCadPlugin(): Promise<CadCapabilityStatus> {
    return this.request<CadCapabilityStatus>("/api/plugins/cad/install", { method: "POST", body: JSON.stringify({}) });
  }
  async uninstallCadPlugin(): Promise<CadCapabilityStatus> {
    return this.request<CadCapabilityStatus>("/api/plugins/cad/uninstall", { method: "POST", body: JSON.stringify({}) });
  }
  async refreshCadCapability(): Promise<CadCapabilityStatus> { return this.getCadCapability(); }

  async officialCadDownload(): Promise<{ authorization_url?: string; url?: string }> {
    return this.request<{ authorization_url?: string; url?: string }>("/api/plugins/cad/official-download", { method: "POST", body: JSON.stringify({}) });
  }

  async connectCadOda(path: string): Promise<CadCapabilityStatus> {
    return this.request<CadCapabilityStatus>("/api/plugins/cad/oda", { method: "POST", body: JSON.stringify({ path }) });
  }

  async startCadConverterInstall(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/cad/one-click-install", { method: "POST", body: JSON.stringify({}) });
  }

  async cadConverterInstallProgress(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/cad/install-progress");
  }

  async cancelCadConverterInstall(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/cad/cancel-install", { method: "POST", body: JSON.stringify({}) });
  }

  async removeCadConverter(): Promise<CadCapabilityStatus> {
    return this.request<CadCapabilityStatus>("/api/plugins/cad/remove-converter", { method: "POST", body: JSON.stringify({}) });
  }

  pdfRouteCapabilities(): Promise<PdfRouteCapabilities> {
    return this.request<PdfRouteCapabilities>("/api/pdf/route-capabilities");
  }

  /** 所选 PDF 各有几页文字页、图纸、扫描页；读不了的文件为 null。 */
  async pdfPageKinds(paths: string[]): Promise<Record<string, PdfPageKindCounts | null>> {
    const result = await this.request<{ counts?: Record<string, PdfPageKindCounts | null> }>("/api/pdf/page-kinds", {
      method: "POST",
      body: JSON.stringify({ paths }),
    });
    return result.counts ?? {};
  }

  async getOcrCapability(): Promise<OcrPluginStatus> {
    return this.request<OcrPluginStatus>("/api/plugins/ocr");
  }

  async refreshOcrCapability(): Promise<OcrPluginStatus> { return this.getOcrCapability(); }

  async officialOcrDownload(): Promise<{ authorization_url?: string; url?: string }> {
    return this.request<{ authorization_url?: string; url?: string }>("/api/plugins/ocr/official-download", { method: "POST", body: JSON.stringify({}) });
  }

  async connectOcrTesseract(path: string): Promise<OcrPluginStatus> {
    return this.request<OcrPluginStatus>("/api/plugins/ocr/install", { method: "POST", body: JSON.stringify({ path }) });
  }

  async uninstallOcrPlugin(target: "managed" | "manual" | "" = ""): Promise<OcrPluginStatus> {
    return this.request<OcrPluginStatus>("/api/plugins/ocr/uninstall", { method: "POST", body: JSON.stringify({ target }) });
  }

  async startOcrComponentInstall(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/ocr/one-click-install", { method: "POST", body: JSON.stringify({}) });
  }

  async ocrComponentInstallProgress(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/ocr/install-progress");
  }

  async cancelOcrComponentInstall(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/ocr/cancel-install", { method: "POST", body: JSON.stringify({}) });
  }

  async getPdf2DocxCapability(): Promise<Pdf2DocxPluginStatus> {
    return this.request<Pdf2DocxPluginStatus>("/api/plugins/pdf2docx");
  }

  async officialPdf2DocxDownload(): Promise<{ authorization_url?: string; url?: string }> {
    return this.request<{ authorization_url?: string; url?: string }>("/api/plugins/pdf2docx/official-download", { method: "POST", body: JSON.stringify({}) });
  }

  async connectPdf2Docx(path: string): Promise<Pdf2DocxPluginStatus> {
    return this.request<Pdf2DocxPluginStatus>("/api/plugins/pdf2docx/install", { method: "POST", body: JSON.stringify({ path }) });
  }

  async uninstallPdf2DocxPlugin(target: "" | "managed" | "manual" = ""): Promise<Pdf2DocxPluginStatus> {
    return this.request<Pdf2DocxPluginStatus>("/api/plugins/pdf2docx/uninstall", { method: "POST", body: JSON.stringify({ target }) });
  }

  async getBabeldocCapability(): Promise<BabeldocPluginStatus> {
    return this.request<BabeldocPluginStatus>("/api/plugins/babeldoc");
  }

  async startBabeldocInstall(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/babeldoc/one-click-install", { method: "POST", body: JSON.stringify({}) });
  }

  async babeldocInstallProgress(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/babeldoc/install-progress");
  }

  async cancelBabeldocInstall(): Promise<ComponentInstallProgress> {
    return this.request<ComponentInstallProgress>("/api/plugins/babeldoc/cancel-install", { method: "POST", body: JSON.stringify({}) });
  }

  async uninstallBabeldocPlugin(): Promise<BabeldocPluginStatus> {
    return this.request<BabeldocPluginStatus>("/api/plugins/babeldoc/uninstall", { method: "POST", body: JSON.stringify({}) });
  }

  async officialBabeldocDownload(): Promise<{ authorization_url?: string; url?: string }> {
    return this.request<{ authorization_url?: string; url?: string }>("/api/plugins/babeldoc/official-download", { method: "POST", body: JSON.stringify({}) });
  }

  async getPdfComponentsStatus(): Promise<PdfComponentsStatus> {
    return this.request<PdfComponentsStatus>("/api/plugins/pdf-components");
  }

  /** onlyOutdated：只更新装着的旧版（打开软件时的「可更新」提示），不装用户没装过的。 */
  async startPdfComponentsInstall(onlyOutdated = false): Promise<PdfComponentsProgress> {
    return this.request<PdfComponentsProgress>("/api/plugins/pdf-components/install-all", {
      method: "POST",
      body: JSON.stringify(onlyOutdated ? { only_outdated: true } : {}),
    });
  }

  async pdfComponentsInstallProgress(): Promise<PdfComponentsProgress> {
    return this.request<PdfComponentsProgress>("/api/plugins/pdf-components/install-progress");
  }

  async cancelPdfComponentsInstall(): Promise<PdfComponentsProgress> {
    return this.request<PdfComponentsProgress>("/api/plugins/pdf-components/cancel-install", { method: "POST", body: JSON.stringify({}) });
  }

  async startPdfComponentInstall(): Promise<PdfComponentInstallProgress> {
    return this.request<PdfComponentInstallProgress>("/api/plugins/pdf2docx/one-click-install", { method: "POST", body: JSON.stringify({}) });
  }

  async pdfComponentInstallProgress(): Promise<PdfComponentInstallProgress> {
    return this.request<PdfComponentInstallProgress>("/api/plugins/pdf2docx/install-progress");
  }

  async cancelPdfComponentInstall(): Promise<PdfComponentInstallProgress> {
    return this.request<PdfComponentInstallProgress>("/api/plugins/pdf2docx/cancel-install", { method: "POST", body: JSON.stringify({}) });
  }

  async controlTask(taskId: string, action: "pause" | "resume" | "stop" | "retry"): Promise<TaskStatus> {
    return this.request<TaskStatus>(`/api/tasks/${taskId}/${action}`, { method: "POST", body: JSON.stringify({}) });
  }

  async getTask(taskId: string): Promise<TaskStatus> {
    return this.request<TaskStatus>(`/api/tasks/${taskId}`);
  }

  async getTaskResult(taskId: string): Promise<TaskStatus> {
    return this.request<TaskStatus>(`/api/tasks/${taskId}/results`);
  }

  async getReviewEdit(taskId: string): Promise<ReviewEditPage> {
    return this.request<ReviewEditPage>(`/api/tasks/${taskId}/review-edit`);
  }

  async getReviewEditSummary(taskId: string): Promise<ReviewEditSummary> {
    return this.request<ReviewEditSummary>(`/api/tasks/${taskId}/review-edit/summary`);
  }

  /** 改一条（马上存盘）。undo：撤销这条；keepSource：这条保留原文。 */
  async saveReviewEdit(
    taskId: string,
    file: string,
    key: string,
    change: { value?: string; undo?: boolean; keepSource?: boolean; confirm?: boolean },
  ): Promise<{ pending: number; current?: string; kept?: boolean }> {
    return this.request(`/api/tasks/${taskId}/review-edit/edits`, {
      method: "PUT",
      body: JSON.stringify({ file, key, value: change.value ?? "", undo: !!change.undo, keep_source: !!change.keepSource, confirm: !!change.confirm }),
    });
  }

  async undoAllReviewEdits(taskId: string): Promise<{ pending: number }> {
    return this.request(`/api/tasks/${taskId}/review-edit/edits`, { method: "DELETE" });
  }

  /** 按修改写回：后台进行，结果从 getReviewEdit().rewrite 读。 */
  async rewriteReviewEdits(taskId: string): Promise<{ accepted: unknown }> {
    return this.request(`/api/tasks/${taskId}/review-edit/rewrite`, { method: "POST" });
  }

  /** 按要求重译一条：后台请模型，结果从 getReviewEdit() 每行的 ask 读。 */
  async askReviewEdit(taskId: string, file: string, key: string, request: string, uiLang: string): Promise<{ ask: ReviewAsk }> {
    return this.request(`/api/tasks/${taskId}/review-edit/ask`, {
      method: "POST",
      body: JSON.stringify({ file, key, request, ui_lang: uiLang }),
    });
  }

  async cancelReviewAsk(taskId: string, file: string, key: string): Promise<{ ask: ReviewAsk | null }> {
    return this.request(`/api/tasks/${taskId}/review-edit/ask/cancel`, { method: "POST", body: JSON.stringify({ file, key }) });
  }

  /** accept：点了「确定」（按 picks 存词条、规则）；否则「退回重译前」。 */
  async settleReviewAsk(
    taskId: string,
    file: string,
    key: string,
    accept: boolean,
    picks: { id: string; scope: string }[] = [],
  ): Promise<{ saved: { memory: number; rules: number } }> {
    return this.request(`/api/tasks/${taskId}/review-edit/ask/settle`, {
      method: "POST",
      body: JSON.stringify({ file, key, accept, picks }),
    });
  }

  async undoReviewAskSaved(taskId: string): Promise<{ undone: number }> {
    return this.request(`/api/tasks/${taskId}/review-edit/ask/undo-saved`, { method: "POST" });
  }

  async startReviewAskBatch(taskId: string, file: string, key: string, uiLang: string): Promise<{ accepted: boolean }> {
    return this.request(`/api/tasks/${taskId}/review-edit/ask/batch`, {
      method: "POST",
      body: JSON.stringify({ file, key, ui_lang: uiLang }),
    });
  }

  async adoptReviewAskBatch(taskId: string, file: string, key: string, items: { file: string; key: string }[]): Promise<{ adopted: number }> {
    return this.request(`/api/tasks/${taskId}/review-edit/ask/batch/adopt`, {
      method: "POST",
      body: JSON.stringify({ file, key, items }),
    });
  }

  async dropReviewAskBatch(taskId: string, file: string, key: string): Promise<{ ok: boolean }> {
    return this.request(`/api/tasks/${taskId}/review-edit/ask/batch/drop`, { method: "POST", body: JSON.stringify({ file, key }) });
  }

  async importReviewEdits(taskId: string, data: string): Promise<{ rows: number }> {
    return this.request(`/api/tasks/${taskId}/review-edit/import`, {
      method: "POST",
      body: JSON.stringify({ data }),
    });
  }

  async getPdfPages(taskId: string): Promise<PdfPagesSnapshot> {
    return this.request<PdfPagesSnapshot>(`/api/tasks/${taskId}/pdf-pages`);
  }

  async regeneratePdfPage(taskId: string, file: string, page: number): Promise<PdfPageActionAccepted> {
    return this.request<PdfPageActionAccepted>(`/api/tasks/${taskId}/pdf-pages/regenerate`, {
      method: "POST",
      body: JSON.stringify({ file, page }),
    });
  }

  /** 撤回还在排队的「重新生成」或「跳过」，撤回后这一页回到原状。 */
  async cancelPdfPageAction(taskId: string, file: string, page: number): Promise<PdfPageActionAccepted> {
    return this.request<PdfPageActionAccepted>(`/api/tasks/${taskId}/pdf-pages/cancel`, {
      method: "POST",
      body: JSON.stringify({ file, page }),
    });
  }

  /** 终态任务专用：regeneratePdfPage 是「排队」，这一条是「现在就重跑
   *  这一页，并把输出文件重新合成一遍」。 */
  async rerunPdfPage(taskId: string, file: string, page: number, fix?: { corrections: PdfPageCorrection[]; version: string }): Promise<void> {
    await this.request(`/api/tasks/${taskId}/pdf-pages/rerun`, {
      method: "POST",
      body: JSON.stringify({ file, page, ...fix }),
    });
  }

  /** 终态任务专用：把这一页换回上一版译文，并按新的页图重新装配输出文件。
   *  不调用模型、不计费；后端做完才返回，所以这个 await 会一直等到输出文件换好。 */
  async restorePdfPagePrevious(taskId: string, file: string, page: number): Promise<void> {
    await this.request(`/api/tasks/${taskId}/pdf-pages/restore-previous`, {
      method: "POST",
      body: JSON.stringify({ file, page }),
    });
  }

  /** 终态任务专用：用户看过这一页，点了「没问题」（checked=false 是撤回）。不调用模型。 */
  async checkPdfPage(taskId: string, file: string, page: number, checked: boolean, version: string): Promise<void> {
    await this.request(`/api/tasks/${taskId}/pdf-pages/check`, {
      method: "POST",
      body: JSON.stringify({ file, page, checked, version }),
    });
  }

  /** 离开逐页复核时：点过「没问题」的页，附在输出 PDF 里的复核页去掉，撤回的放回来。不调用模型。 */
  async syncPdfReviewPages(taskId: string, file: string): Promise<{ changed: boolean }> {
    return this.request<{ changed: boolean }>(`/api/tasks/${taskId}/pdf-pages/review-pages`, {
      method: "POST",
      body: JSON.stringify({ file }),
    });
  }

  async skipPdfPage(taskId: string, file: string, page: number): Promise<PdfPageActionAccepted> {
    return this.request<PdfPageActionAccepted>(`/api/tasks/${taskId}/pdf-pages/skip`, {
      method: "POST",
      body: JSON.stringify({ file, page }),
    });
  }

  /** 页图是二进制响应，走独立 fetch（而不是 request<T>，它固定 response.json()）；
   *  鉴权头与 request() 保持一致。file 是任务内相对路径，可能含斜杠/中文，调用方不必自行编码。 */
  async getPdfPageImage(taskId: string, file: string, page: number, kind: "source" | "translated" | "previous"): Promise<Blob> {
    const url = `${this.#baseUrl}/api/tasks/${taskId}/pdf-pages/image?file=${encodeURIComponent(file)}&page=${page}&kind=${kind}`;
    const response = await fetch(url, { headers: { "X-Translator-Token": this.#token } });
    if (!response.ok) {
      const fallback = `${response.status} ${response.statusText}`;
      const payload = await response.json().catch(() => ({ detail: fallback }));
      throw new Error(errorDetail(payload, fallback));
    }
    return response.blob();
  }
}
