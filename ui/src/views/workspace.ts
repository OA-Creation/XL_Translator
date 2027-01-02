// V9 翻译工作区 —— Excel / Word / PDF / CAD 四个视图共用的布局模板 + 任务生命周期状态机。
// 四页「同构」：col-l/col-r 的板块顺序、位置、命名完全一致，只有内容（开关列表、统计
// 字段、文件表列）按 surface 不同。excel.ts / word.ts / pdf.ts / cad.ts 只是薄封装，
// 具体渲染、扫描、启动/停止/暂停、SSE 订阅、设置持久化全部在这里实现一次。
//
// 新增一个内置翻译板块时，不要另写页面：把它加进 BuiltinSurface，补齐下面各张按 surface
// 索引的表（TS 会把漏掉的表全部报出来），再在 computeStats / buildTableHeadRow /
// buildTableRow / buildPayload 里补它自己的那一支。布局、文案、扫描→预检→开始→监听→收尾的
// 流程都自动一致。
//
// 运行时注册的类型（键为 `ext:<id>`，以后的格式扩展）走同一套模板，但没有编译期的表：
// 名称、图标、文件名词、开关都经 surfaceLabel / surfaceToggles 等访问函数从描述符
// （GET /api/surfaces）取，各处 `isExtSurface(surface)` 的分支给它们通用的统计格、文件表列
// 和请求字段。每个板块的状态（stateOf）和请求序号等运行时数据按需建在 Map 里。
//
// 状态机（每个 surface 独立一份，模块级 Map 持久化，跨 mount/unmount 保留）：
//   setup（未扫描 / 已扫描待开始） --scan--> setup（文件已填充）
//   setup --start（可能经 xls/doc 兼容确认、并行风险确认）--> running
//   running --stop--> running（等终态事件）--终态事件--> setup（横幅显示）
//   running --pause（PDF；CAD 在下一批请求之前暂停）--> paused
//   paused --resume（PDF / CAD）--> running
//   paused --end-paused（仅 PDF）--> running（等终态事件，同上落回 setup+横幅）
// 「right column 运行时锁定」「完成横幅 + 复位」等细节见下方实现与文件尾的架构说明。

import { buildUserRulesField, userRulesPayload, userRulesRecipePart } from "./workspace-user-rules";
import { onRulesChanged } from "../user-rules";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";

import { ApiClient, apiErrorReason, SETTINGS_UNREADABLE, type PdfPagesSnapshot, type SseEvent, type TaskStatus } from "../api-client";
import { consumePendingRestartWarning } from "../update-controller";
import { openRestartBeforeTaskModal } from "../update-toast";
import {
  createBusyButton, createButton,
  createChip,
  createEmptyState,
  createField,
  createFold,
  createHintBadge,
  createLanguageField,
  createDropdown,
  createSegmented,
  createSelectField,
  createSwitchRow,
  closeLanguagePopover,
  closeMenu,
  hideHint,
  openMenu,
  openModal,
  showToast,
  type ChipTone,
  type LanguageOption,
  type ModalHandle,
  type StatusTone,
  dismissToast,
} from "../components";
import { icon, type IconName } from "../icons";
import { navigate, type ViewParams } from "../router";
import { setTopbar } from "../shell";
import { maybeAutoShowGuide } from "../guide";
import { setGuideFactsProvider, type GuideFacts } from "../guide-pages";
import { stopConfirmBody, taskStateWord } from "../task-state-labels";
// 任务中心是活动任务徽标的权威来源；新任务刚提交时要主动通知它，别等它自己巡检。
import { noteTaskStarted } from "./tasks";
import { fileProgressLabel, fileProgressTone, reduceFileProgress, type FileProgress } from "../file-progress";
import { markMorphBoundary, morphNode } from "../morph";
import { createTaskControlFoot, createTaskListPanel, createTaskLogLines, createTaskResultCard, createTaskRunBox, formatImageReviewHint, type TaskPipeStep } from "../task-panels";
import { createTaskFeedbackButton, openTaskFeedback, type TaskFeedbackOptions } from "../task-feedback";
import { normalizeUserPath, showPathWithMiddleEllipsis } from "../path-input";
import { dispatchPaths, ownerSurfaceOf } from "../drop-dispatch";

import { buildPdfDonePanel } from "./workspace-pdf-done";
import { buildDoneMain, buildDoneSide, canReviewHere, closeDoneReview, mountDoneReview, pickingFiles } from "./workspace-pdf-review";
import { buildPdfRunPanel, releasePdfThumbs, showPdfPanelTab } from "./workspace-pdf-grid";
import {
  fetchPdfPagesSnapshot,
  pdfBatchRerunState,
  type PdfReviewStart,
  schedulePdfSnapshotRefresh,
  stopPdfRerunTicker,
} from "./workspace-pdf-pages";
import { el, formatSizeKb, formatTime, hasOwn, localizedLanguageOptions, nestedPatch, num, record, redactedText, text, type JsonObject } from "./workspace-util";
import { currentLocale, isChineseLocale, fmtNum, isSingularCount, t, tx, localized } from "../i18n";
import { extSurfaceIcon, extSurfaceLabel, isExtSurface, localizedText, refreshTranslateSideItems, surfaceDescriptor, type ExtSurface } from "../surface-descriptors";
import "./workspace.css";
import { FIT_CLIP, fitPlaceholder } from "../text-fit";
import { buildResumeInlineBar, canAutoResume } from "./workspace-resume-modal";
import { showRevisionModal } from "./workspace-revision-modal";
import { showStartBlockedModal } from "./workspace-start-blocked";
import { buildPdfReviewLevel, buildPdfRouteSection, pdfReviewLevelOf, markPdfRouteCapsStale } from "./workspace-pdf-route";
import { buildConnectModelBanner, onModelRoles } from "../model-missing";
import { buildOutputLocation } from "./workspace-output-location";
import { buildSourceCountBar, cancelSourceInspection, countsPending, ensureCountedBeforeStart, inspectPendingAfterScan, pendingCountText } from "./workspace-source-stats";
import { appearOnce } from "../motion";

// ---------------------------------------------------------------------------
// 类型
// ---------------------------------------------------------------------------

/** 随应用发布的四个翻译页面：文案、开关、流程都写在下面编译期的表和 `surface === "…"` 分支里。 */
export type BuiltinSurface = "excel" | "word" | "pdf" | "cad";
/** 内置四页，加上运行时注册的类型（键为 `ext:<id>`，按描述符 GET /api/surfaces 画）。 */
export type Surface = BuiltinSurface | ExtSurface;


/** Word 未接受的修订怎么处理（后端 core/word_revisions.py 的 revision_mode）。 */
export type RevisionMode = "skip" | "translate";

/** 扫描接口返回的文件条目；字段是后端各 surface 联合，具体用到哪些看 surface。 */
export type FileItem = JsonObject & {
  path: string;
  file_id?: string;
  name?: string;
  relative_path?: string;
  size_kb?: number;
  format?: string;
  sheet_count?: number;
  sheets?: string[];
  text_cell_count?: number;
  paragraph_count?: number;
  translatable_count?: number;
  table_count?: number;
  page_count?: number;
  /** PDF「大幅面页」计数（两个方向都超过 A4 约 15%）。null 是后端明确表达的「这个文件数不出来」
   *  （加密、结构损坏），不是 0；字段缺失表示这个 surface / 这版后端不产出。三态含义见
   *  oversizedPageStats() 上方的整段说明，处理方式与 Excel 的 image_count 完全一致。 */
  oversized_page_count?: number | null;
  source_type?: string;
  /** CAD：图纸里的文字实体总数 / 其中需要翻译的候选数（已是目标语言的不算）。
   *  DWG 扫描时不转换（转换工具一张图要几秒到几分钟），这两个数是 null、counts_pending
   *  为 true：开始翻译后由任务转换并统计，界面写「开始后统计」，不写 0。 */
  text_count?: number | null;
  candidate_count?: number | null;
  counts_pending?: boolean;
  needs_conversion?: boolean;
  /** CAD：文件字节数。逐张统计只在图纸不大时自动进行（见 autoCountCadAfterScan）。 */
  size?: number | null;
  uncertain_count?: number | null;
  // 以下几个是 Excel 的「单元格外内容」计数，见下方 outsideCellStats() 的整段说明。
  // null 是后端明确表达的「这个文件数不出来」，不是 0；字段缺失则是「这一版后端不产出」。
  image_count?: number | null;
  shape_text_count?: number | null;
  comment_count?: number | null;
  anchor_frozen_count?: number;
  /** Word：扫描时数出的「未接受的修订」处数（w:ins + w:del，有可见文字的）。大于 0 时
   *  文件旁边挂一枚「有 N 处未接受的修订」，点「开始翻译」还要先问一句怎么处理。
   *  老后端不产出这个字段，缺失按 0 处理。 */
  tracked_change_count?: number;
  /** 运行时注册的类型：适配器 scan 数出的单元数，和给用户看的整句提示（「3 张图片中的文字未翻译」）。 */
  unit_count?: number | null;
  warnings?: string[];
};

type ScanSkippedItem = { path?: string; relative_path?: string; name?: string; reason?: string };

// --- 续译：扫描响应里的 previous_output ------------------------------------
// 后端在源目录旁（或自定义输出根目录下）找 `{文件夹名}_翻译输出_{时间戳}`（四种界面语言的名字都认），按当前目标
// 语言的产物命名规则逐个文件比对。没有命中时整个字段是 null，前端一个字都不提。

type ResumeFileStatus = "full" | "partial" | "none" | "found" | "diverged";

type ResumeCandidate = { dir: string; label: string; timestamp: string };

type ResumeFileInfo = {
  /** 与 items[].path 对应的源文件绝对路径，逐行标注靠它连接。 */
  path: string;
  status: ResumeFileStatus;
  matched_output: string | null;
  /** excel = 待补格数，word = 待补段数；PDF 不给这个字段，用 page_done / page_total。 */
  untranslated_count: number | null;
  page_done: number | null;
  page_total: number | null;
};

type ResumeSummary = {
  full: number;
  partial: number;
  none: number;
  /** 找到产物但判定不出完整度：按「已有译文」展示，但不算进「上次已全部翻完」。 */
  found: number;
  /** 源文件在上次翻译后有改动：底稿当不了续译起点，续译时该文件整份重翻。 */
  diverged: number;
  page_done: number | null;
  page_total: number | null;
  last_task_stopped: boolean | null;
  last_time_label: string | null;
};

/** PPT、文本、字幕按续译记录接着翻（core/ledger_resume_detection.py）：已定稿几段、还差几段。 */
type ResumeLedger = { done: number; left: number; interrupted: boolean };

export interface PreviousOutput {
  target_lang: string;
  candidates: ResumeCandidate[];
  selected_dir: string | null;
  files: ResumeFileInfo[];
  summary: ResumeSummary;
  /** 只有按续译记录检测时有；Excel、Word、PDF 认上次的产物，这里是 null。 */
  ledger: ResumeLedger | null;
}

type TogglePathKind = "none" | "flat" | "output";

/** 运行时注册的类型在「高级」里的多选一（描述符 options 里 kind 为 "choice" 的项）。 */
interface ChoiceDef {
  key: string;
  label: string;
  hint: string;
  default: string;
  choices: Array<{ value: string; label: string }>;
}

/** 运行时注册的类型在「高级」里让人输入的数字（kind 为 "number"），有单位时旁边带单位下拉。 */
interface NumberDef {
  key: string;
  label: string;
  hint: string;
  default: number;
  min: number;
  max: number | null;
  /** 为空时不带单位，值按数字发出；否则按「数字连单位」的文字发出，如 "2pt"。 */
  units: Array<{ value: string; label: string }>;
  unit: string;
}

interface NumberValue {
  value: number;
  unit: string;
}

interface ToggleDef {
  key: string;
  label: string;
  hint: string;
  default: boolean;
  pathKind: TogglePathKind;
  /** flat: 完整点路径（如 "excel_review.mark_review_items"）；output: 只给 key 本身，前缀由 outputSettingPath() 解析。 */
  path?: string;
  /** 与另一个开关互斥：本开关打开时另一个自动关闭，反之亦然（Excel 的「用 Excel 调整行高」/「保持行高，缩小字号」）。 */
  exclusiveWith?: string;
}

const EXCEL_TOGGLES: ToggleDef[] = localized(() => ([
  { key: "untranslated", label: t("仅补译未翻译内容"), hint: t("仅翻译尚无译文的内容，已翻译部分保持不变。"), default: false, pathKind: "none" },
  { key: "translationOnly", label: t("仅显示译文"), hint: t("开启后工作表中仅保留译文。是否另存原文，由下方「另存原文工作表」决定。"), default: false, pathKind: "output", path: "output_translation_only" },
  { key: "translateOutputFilename", label: t("翻译文件名"), hint: t("将输出文件名翻译为目标语言；关闭时沿用原文件名。"), default: false, pathKind: "output", path: "translate_output_filename" },
  { key: "translateSheetNames", label: t("翻译工作表名称"), hint: t("同时翻译工作表标签名，并同步更新公式中引用的表名；无法安全重命名的工作表保留原名。"), default: true, pathKind: "output", path: "translate_sheet_names" },
  { key: "keepOriginal", label: t("另存原文工作表"), hint: t("在每张工作表旁保留一份未翻译的原文副本，表名后加「_原文」。"), default: true, pathKind: "output", path: "keep_original_sheets" },
  { key: "translateComments", label: t("翻译批注"), hint: t("同时翻译单元格批注。双语时译文接在原批注下一行，作者署名保留不译。"), default: false, pathKind: "output", path: "translate_comments" },
  { key: "formulaBackfill", label: t("翻译公式单元格"), hint: t("公式单元格按当前显示内容写为双语文本，此后不再自动计算。关闭时公式单元格保持原样，不予翻译。"), default: true, pathKind: "output", path: "formula_display_value_backfill" },
  { key: "excelAutofit", label: t("用 Excel 调整行高"), hint: t("需要本机安装 Excel。开启后由 Excel 按译文重新计算行高，结果更准确；Excel 不可用时保留估算行高，并在结果中提示。"), default: false, pathKind: "output", path: "enable_excel_autofit", exclusiveWith: "lockRowHeight" },
  { key: "lockRowHeight", label: t("保持行高，缩小字号"), hint: t("保持行高不变，译文超出时缩小字号；缩至最小字号仍无法容纳的单元格标记为需复核。不能与「用 Excel 调整行高」同时使用。"), default: false, pathKind: "output", path: "lock_row_height", exclusiveWith: "excelAutofit" },
  { key: "reviewMark", label: t("标记需复核内容"), hint: t("为保留原文或原文疑似夹杂错误外文的单元格添加底色，便于人工检查。已确认无问题的内容仅记入报告，不添加底色。"), default: true, pathKind: "flat", path: "excel_review.mark_review_items" },
]));

const WORD_TOGGLES: ToggleDef[] = localized(() => ([
  { key: "untranslated", label: t("仅补译未翻译内容"), hint: t("仅翻译尚无译文的内容，已翻译部分保持不变。"), default: false, pathKind: "none" },
  { key: "translationOnly", label: t("仅显示译文"), hint: t("开启后输出文件只保留译文；关闭时保留原文与译文。"), default: false, pathKind: "output", path: "output_translation_only" },
  { key: "translateOutputFilename", label: t("翻译文件名"), hint: t("将输出文件名翻译为目标语言；关闭时沿用原文件名。"), default: false, pathKind: "output", path: "translate_output_filename" },
  { key: "wordHighlight", label: t("标记需复核内容"), hint: t("为保留原文或质量校验未通过的段落加高亮，便于人工复核。"), default: true, pathKind: "flat", path: "word_review.highlight_unresolved" },
  { key: "protectFrontMatter", label: t("保护封面和目录"), hint: t("从文档开头到正文第一个章节标题之前的内容（封面、批准页、目录、前言）不翻译。章节标题按「第一章」「1 概述」「1.1」「（一）」和 Word 标题样式识别；未找到正文起点时不启用，并在日志中说明。"), default: true, pathKind: "none" },
  { key: "translateHeadersFooters", label: t("翻译页眉页脚"), hint: t("开启后同时翻译页眉页脚，译文以「 / 」接在原文同一行，以免页眉增高导致正文下移。页码和目录类页眉页脚不翻译。"), default: false, pathKind: "none" },
]));

const PDF_TOGGLES: ToggleDef[] = localized(() => ([
  { key: "translateOutputFilename", label: t("翻译文件名"), hint: t("将输出文件名翻译为目标语言；关闭时沿用原文件名。"), default: false, pathKind: "output", path: "translate_output_filename" },
  { key: "pdfCompressed", label: t("生成压缩 PDF"), hint: t("在常规输出之外，另生成一份体积更小的 PDF。全部是矢量页（如原位替换、重新排版）时压不小，不另生成。"), default: true, pathKind: "flat", path: "pdf.generate_compressed_pdf" },
  { key: "pdfBilingual", label: t("生成双语对照 PDF"), hint: t("另生成一份原文和译文并排的 PDF：每页左边原文、右边译文，便于逐页核对。各种翻译方式都适用。"), default: false, pathKind: "flat", path: "pdf.generate_bilingual_pdf" },
  { key: "pdfImages", label: t("也翻译图片文件"), hint: t("开启后，扫描时将 PNG、JPG、WebP、BMP、TIFF 图片一并纳入翻译；关闭时仅处理 PDF。"), default: true, pathKind: "flat", path: "pdf.include_images" },
  // 判定条件只看纸张尺寸，和内容是不是图纸无关，所以开关名必须是尺寸口径——叫「跳过图纸」
  // 会让人以为程序在识别图纸内容，遇到 A3 的宣传册被跳过时只会当成程序出错。
  // 翻译方式选「按页自动选择」时大幅面页另有处理，这个开关不显示（见 buildColRight）。
  { key: "skipOversizedPages", label: t("跳过 A3 及更大的页面"), hint: t("长、宽均超出 A4 约 15% 以上的页面（A3 及更大，横向、纵向均适用）不翻译，按原样写入输出文件，清晰度不变。工程图纸常用此类幅面。略大于 A4 的页面（如带扫描白边）不受影响。"), default: true, pathKind: "flat", path: "pdf.skip_oversized_pages" },
]));

// CAD 的开关全部写在 cad_output 下（outputSettingPathPrefix 解析到 cad_output）。
// 回读校验、乱码扫描、实体数核对、残留外文扫描是质量保护，始终开启，不做成开关。
const CAD_TOGGLES: ToggleDef[] = localized(() => ([
  { key: "translateOutputFilename", label: t("翻译文件名"), hint: t("将输出文件名翻译为目标语言；关闭时沿用原文件名。"), default: false, pathKind: "output", path: "translate_output_filename" },
  { key: "cadBlockText", label: t("翻译图块内文字"), hint: t("同时翻译图块中的文字（含属性文字）；关闭时仅翻译直接绘制在图纸上的文字。"), default: true, pathKind: "output", path: "include_block_text" },
  { key: "cadKeepWorkDxf", label: t("另存一份 DXF"), hint: t("在输出图纸之外，另存一份翻译后的 DXF，便于在其他软件中核对。"), default: false, pathKind: "output", path: "keep_work_dxf" },
  { key: "cadCopyRelated", label: t("复制同名附属文件"), hint: t("把与图纸同名的其他文件（如 .ctb、.pdf 说明）一并复制到输出目录。"), default: false, pathKind: "output", path: "copy_related_files" },
  { key: "cadFitLayout", label: t("超长译文自动缩小"), hint: t("译文比原文长、会压到旁边的文字或伸出图框时，先把字压窄，再缩小字号。「初始字号比例」是第一次缩到原文字号的多少；仍放不下时每次再缩 0.1，直到「最小字号比例」。缩到最小仍放不下时照样写入译文，并列入报告，请人工复核。比例按目标语言分两套，分别保存：目标语言为中文时默认 100% / 40%（不预先缩小），其他语言默认 70% / 40%。"), default: true, pathKind: "output", path: "fit_layout" },
]));

const TOGGLES: Record<BuiltinSurface, ToggleDef[]> = { excel: EXCEL_TOGGLES, word: WORD_TOGGLES, pdf: PDF_TOGGLES, cad: CAD_TOGGLES };

// 「补充要求」选「无」时存的值（同 config.NO_EXTRA_PROMPT）：只发内置规则。显示走 tx()。
const NO_EXTRA_PROMPT = "无"; // i18n-ignore 发回后端的值
/** 「译文存放」没存过时的默认值，与后端 config.DEFAULT_OUTPUT_MODE 一致（v43 起直接放回源文件夹）。 */
const DEFAULT_OUTPUT_MODE = "source_folder" as const;

const SURFACE_LABEL: Record<BuiltinSurface, string> = { excel: "Excel", word: "Word", pdf: "PDF", cad: "CAD" };
const SURFACE_ICON: Record<BuiltinSurface, IconName> = { excel: "excel", word: "word", pdf: "pdf", cad: "cad" };
// 和任务中心卡片标题一样的叫法（「Excel · 报价单.xlsx」）。
const SURFACE_SHORT_NAME: Record<BuiltinSurface, string> = { excel: "Excel", word: "Word", pdf: "PDF", cad: "CAD" };
const SURFACE_PAGE_TITLE: Record<BuiltinSurface, string> = localized(() => ({ excel: t("Excel 表格翻译"), word: t("Word 文档翻译"), pdf: t("PDF 与图片翻译"), cad: t("CAD 图纸翻译") }));
const SURFACE_FILE_NOUN: Record<BuiltinSurface, string> = localized(() => ({ excel: t("表格文件"), word: t("文档"), pdf: t("PDF / 图片文件"), cad: t("DWG / DXF 图纸") }));

/** 「5 个 PDF / 图片文件」——名词以西文字母开头时补一个空格，否则会挤成「5 个PDF」。 */
export function fileNounPhrase(surface: Surface, count: number): string {
  if (isExtSurface(surface)) {
    // 清单里的名词是复数（presentations）；一个文件时用单数，清单没写单数就说「1 file」。
    const locale = currentLocale();
    if (isSingularCount(count) && (locale === "en" || locale === "fr")) {
      const one = surfaceDescriptor(surface)?.file_noun_one?.[locale];
      return one ? t("{0} 个{1}", count, one) : t("{0} 个文件", count);
    }
    return t("{0} 个{1}", count, nounAfterCjk(surfaceFileNoun(surface)));
  }
  switch (surface) {
    case "excel": return t("{0} 个表格文件", count);
    case "word": return t("{0} 个文档", count);
    case "pdf": return t("{0} 个 PDF / 图片文件", count);
    default: return t("{0} 个 DWG / DXF 图纸", count);
  }
}
const SURFACE_BANNER_EMPTY: Record<BuiltinSurface, { title: string; description: string }> = localized(() => ({
  excel: { title: t("可开始下一批"), description: t("上一任务的结果已归档，选择新来源即可继续。") },
  word: { title: t("可开始下一批"), description: t("上一任务的结果已归档，选择新来源即可继续。") },
  pdf: { title: t("可开始下一批"), description: t("上一任务的结果已归档，选择新来源即可继续。") },
  cad: { title: t("可开始下一批"), description: t("上一任务的结果已归档，选择新来源即可继续。") },
}));

// 上面这些表只有内置四页。运行时注册的类型（`ext:<id>`）没有编译期的表，下面的访问函数
// 对内置四页照旧查表，对 `ext:` 键按描述符取：名称、图标、文件名词、开关都来自描述符，
// 句式沿用内置页面的同一套文案。

/** 中文句子里接在「个」「的」后面的名词，以西文字母或数字开头时前面补一个空格。 */
function nounAfterCjk(noun: string): string {
  return isChineseLocale() && /^[A-Za-z0-9]/.test(noun) ? ` ${noun}` : noun;
}

export function surfaceLabel(surface: Surface): string {
  return isExtSurface(surface) ? extSurfaceLabel(surface) : SURFACE_LABEL[surface];
}

export function surfaceIcon(surface: Surface): IconName {
  return isExtSurface(surface) ? extSurfaceIcon(surface) : SURFACE_ICON[surface];
}

function surfaceShortName(surface: Surface): string {
  return isExtSurface(surface) ? extSurfaceLabel(surface) : SURFACE_SHORT_NAME[surface];
}

function surfacePageTitle(surface: Surface): string {
  return isExtSurface(surface) ? extSurfaceLabel(surface) : SURFACE_PAGE_TITLE[surface];
}

function surfaceFileNoun(surface: Surface): string {
  return isExtSurface(surface)
    ? localizedText(surfaceDescriptor(surface)?.file_noun, t("文件"))
    : SURFACE_FILE_NOUN[surface];
}

function surfaceBannerEmpty(surface: Surface): { title: string; description: string } {
  return isExtSurface(surface) ? SURFACE_BANNER_EMPTY.excel : SURFACE_BANNER_EMPTY[surface];
}

/** 运行设置里的开关。运行时注册的类型的开关来自描述符的 options：不落盘（pathKind "none"），
 *  值随开始任务的请求放在 `options` 里发出（见 buildPayload）。 */
function surfaceToggles(surface: Surface): ToggleDef[] {
  if (!isExtSurface(surface)) return TOGGLES[surface];
  return (surfaceDescriptor(surface)?.options ?? [])
    .filter((option) => option.kind === "toggle")
    .map((option) => ({
      key: option.key,
      label: localizedText(option.label, option.key),
      hint: localizedText(option.help),
      default: Boolean(option.default),
      pathKind: "none",
    }));
}

/** 运行设置里的多选一，只有运行时注册的类型有；和开关一样不落盘，值随开始任务的请求发出。 */
function surfaceChoices(surface: Surface): ChoiceDef[] {
  if (!isExtSurface(surface)) return [];
  return (surfaceDescriptor(surface)?.options ?? [])
    .filter((option) => option.kind === "choice" && (option.choices ?? []).length > 0)
    .map((option) => {
      const choices = (option.choices ?? []).map((choice) => ({ value: choice.value, label: localizedText(choice.label, choice.value) }));
      const fallback = choices[0].value;
      return {
        key: option.key,
        label: localizedText(option.label, option.key),
        hint: localizedText(option.help),
        default: choices.some((choice) => choice.value === option.default) ? String(option.default) : fallback,
        choices,
      };
    });
}

/** 运行设置里让人输入的数字，同样只有运行时注册的类型有、不落盘，值随开始任务的请求发出。 */
function surfaceNumbers(surface: Surface): NumberDef[] {
  if (!isExtSurface(surface)) return [];
  return (surfaceDescriptor(surface)?.options ?? [])
    .filter((option) => option.kind === "number")
    .map((option) => {
      const units = (option.units ?? []).map((unit) => ({ value: unit.value, label: localizedText(unit.label, unit.value) }));
      return {
        key: option.key,
        label: localizedText(option.label, option.key),
        hint: localizedText(option.help),
        default: typeof option.default === "number" ? option.default : 0,
        min: typeof option.min === "number" ? option.min : 0,
        max: typeof option.max === "number" ? option.max : null,
        units,
        unit: units.some((unit) => unit.value === option.unit) ? String(option.unit) : units[0]?.value ?? "",
      };
    });
}

/** 运行时注册的类型里从属于别的选项的（描述符 show_when）：所依的选项现在的值都在列出的值里、
 *  它们自己也显示着时才显示。内置页面没有描述符选项，一律显示。 */
function extOptionShown(surface: Surface, st: SurfaceState, key: string, seen: Set<string> = new Set()): boolean {
  if (!isExtSurface(surface) || seen.has(key)) return true;
  const options = surfaceDescriptor(surface)?.options ?? [];
  const option = options.find((item) => item.key === key);
  if (!option?.show_when) return true;
  seen.add(key);
  return Object.entries(option.show_when).every(([parentKey, wanted]) => {
    const parent = options.find((item) => item.key === parentKey);
    if (!parent) return true;
    const current = parent.kind === "toggle"
      ? st.toggles.get(parentKey) ?? Boolean(parent.default)
      : st.choices.get(parentKey) ?? String(parent.default);
    return wanted.includes(current) && extOptionShown(surface, st, parentKey, seen);
  });
}

/** 从属的选项挪到所依的选项正下方（同一个上级的按清单顺序往下排），加 opt-sub 缩进显示。 */
function nestDependentOptions(surface: Surface, rows: Map<string, HTMLElement>): void {
  if (!isExtSurface(surface)) return;
  const lastUnder = new Map<string, HTMLElement>();
  for (const option of surfaceDescriptor(surface)?.options ?? []) {
    const parentKey = Object.keys(option.show_when ?? {})[0];
    const row = rows.get(option.key);
    const anchor = parentKey ? lastUnder.get(parentKey) ?? rows.get(parentKey) : undefined;
    if (!row || !anchor) continue;
    row.classList.add("opt-sub");
    anchor.after(row);
    lastUnder.set(parentKey, row);
  }
}

/** 数字显示和发出时最多保留三位小数，不带多余的 0（2、1.5）。 */
function formatOptionNumber(value: number): string {
  return String(Math.round(value * 1000) / 1000);
}

function numberOptionValue(def: NumberDef, current: NumberValue | undefined): number | string {
  const value = current?.value ?? def.default;
  return def.units.length ? `${formatOptionNumber(value)}${current?.unit ?? def.unit}` : value;
}

// ---------------------------------------------------------------------------
// 每个 surface 的本地状态（模块级，跨 mount/unmount 存活，与 tasks.ts 的后台徽标循环
// 各自独立——见文件尾「架构偏离说明」）。
// ---------------------------------------------------------------------------

export interface LocalTask {
  task: TaskStatus;
  /** seq 是全局单调递增的行号，只用来在整页重建后认出「重建前顶在视口口沿的是哪一行」
   *  （见 captureLogScroll / restoreLogScroll）。数组索引不行——满 200 条后每来一条
   *  就从头部丢一条，同一条日志的索引会一直变小。 */
  logs: Array<{ seq: number; eventId: number; time: string; level: string; message: string }>;
  /** 进度卡标题：这一阶段里具体在做什么（状态句，或 CAD 进度事件的后半句）。 */
  phaseName: string;
  /** 当前阶段名（读取文件 / 翻译 / 调整行高 / 生成文件），进度卡标题前的小标签。 */
  stageName: string;
  percent: number;
  /** 当前阶段序号 / 总阶段数（progress 事件的 phase_index / phase_total）。只用来把
   *  阶段内进度折算成整条进度；进度卡上不再写「阶段 2 / 4」，各页阶段总数不一样。 */
  phaseIndex: number;
  phaseTotal: number;
  /** 收到过的阶段名，按 phase_index 记：流水线上已经过去的步要写它们的真名。 */
  stageNames: Map<number, string>;
  streamState: "connected" | "reconnecting";
  watcher?: AbortController;
  /** 最后一次收到任何事件的时刻。一批请求发出去到回来之间引擎不说话，界面得自己
   *  报一句「还在等」，否则十几秒没动静看起来和卡死一模一样。 */
  lastEventAt: number;
  fileProgress: Map<string, FileProgress>;
  wordRecovery?: JsonObject;
  pdfPageRecovery?: JsonObject;
  pdfReview?: JsonObject;
  /** 逐页拉取的快照（GET /pdf-pages）。没有逐页 SSE——收到聚合事件或任务状态变化时重新拉取一次，
   *  见 fetchPdfPagesSnapshot() 与它的调用点清单。终态后不清空，保留最后一次结果供「查看对比」使用。 */
  pdfPagesSnapshot?: PdfPagesSnapshot;
  pdfPagesUnavailable?: boolean;
  /** 任务结束后最近一次单页重新生成的结果，横幅第一句照实说（见 notePdfPageRerunSettled）。
   *  needsReview：新结果仍没过检查（占位、审核没过、有疑点）。 */
  lastPageRerun?: { pageNumber: number; ok: boolean; needsReview: boolean };
}

/** 结果的三种口气：全部产出、产出了但有事要说、没能产出。 */
type ResultTone = "ok" | "warn" | "fail";

interface BannerInfo {
  title: string;
  subtitle: string;
  /** 图像翻译复核页 / 提示页的单行说明（存在 task.result.image_review 时显示）。 */
  note?: string;
  tone: ResultTone;
  /** 顶栏那颗徽章的字。和横幅同一份判断，不再靠对副标题做正则猜结论。 */
  statusLabel: string;
  /** 没有任何产出时不给「打开输出目录」——那个目录里没有用户要的东西。 */
  hasOutput: boolean;
  /** 本次任务需人工复核的条目/页数；大于 0 时完成卡提供「复核这 N 处」一键直达按钮。 */
  reviewCount?: number;
  /** 停止、失败、有文件没生成、改存到桌面这类：完成页里直接复核时也要把原来的标题和小结写出来。 */
  unusual?: boolean;
}

interface FileOutcome {
  produced: boolean;
  label: string;
  detail: string;
  /** 不给就按 produced 决定（绿 / 红）。停止后只翻了一部分的文件给 warn。 */
  tone?: "warn";
}

export interface SurfaceState {
  sourcePath: string;
  /** 「浏览 → 选择文件」一次挑了多个文件时的原始清单；sourcePath 存它们共同的上级
   *  目录（任务的 source_path 要能被后端重扫，selected_paths 再收窄到这几个文件）。
   *  手输路径、选文件夹、只选一个文件时都是空数组。 */
  sourcePaths: string[];
  files: FileItem[];
  skipped: ScanSkippedItem[];
  scanSummary: JsonObject;
  selected: Set<string>;
  toggles: Map<string, boolean>;
  /** 运行时注册的类型的多选一（见 surfaceChoices），键是选项的 key。 */
  choices: Map<string, string>;
  /** 运行时注册的类型让人输入的数字（见 surfaceNumbers），键是选项的 key。 */
  numbers: Map<string, NumberValue>;
  targetLang: string;
  sourceLang: string;
  domainPreset: string;
  /** 译文存放方式：直接放回源文件夹（默认），或单独建任务文件夹。 */
  outputMode: "task_folder" | "source_folder";
  useCustomOutputDir: boolean;
  customOutputDir: string;
  task: LocalTask | null;
  /** Older persisted tasks omit source paths; their results remain viewable but cannot start a new run. */
  historyOnly: boolean;
  hasEverCompleted: boolean;
  showBanner: boolean;
  bannerInfo: BannerInfo | null;
  /** 上一次任务的逐文件结果，键是文件名（扫描项的 `name` 与 file_results[].name 同源，
   *  都来自 FileItem.name）。任务结束后清单不再清空，这份结果用来在「状态」列上标出
   *  哪几个文件真的产出了、哪几个没有。
   *
   *  绝对不能用 source_path 做键：它在 api/task_manager.py 的隐私过滤里被置空，
   *  经过 API 回来永远是 null，映射会是空的（9.2.6 就是这么错的）。 */
  fileOutcomes: Map<string, FileOutcome>;
  /** Excel 完成汇总里那句「哪些内容没被翻译」。finishTask 会清空 st.files，
   *  所以必须在清空前把要说的数据快照下来，跟着完成横幅一起展示。 */
  excelDoneNotice: ExcelDoneNotice | null;
  allowXlsFallback: boolean;
  allowDocFallback: boolean;
  /** 本机是否装了 LibreOffice（扫描时探测一次）。只用来切换兼容转换弹窗的文案——
   *  装了之后兼容转换也能保留公式/样式，不再是「必然变纯数值」。 */
  libreofficeAvailable: boolean;
  /** 右栏「高级」折叠块的开合。每次开关变化都会整块重绘右栏，不记下来的话用户刚展开就被收回去。
   *  每次进入这一页时按 enterAdvancedFold 重新定：第一次进入展开，之后收起。 */
  advancedOpen: boolean;
  /** 本次启动里用户亲手开合过「高级」：之后进出这一页都照用户留下的样子，不再按默认收起。 */
  advancedTouched: boolean;
  /** 进行中看「文件」还是「运行日志」，同样要跨重绘记住。 */
  runTab: "files" | "log";
  /** 本次扫描检测到的历史产物；没有检测结果时为 null。每次扫描整体重置。 */
  resumeInfo: PreviousOutput | null;
  /** 用户对这份检测结果的决定。null = 弹窗还没弹或还没回应。 */
  resumeDecision: "resume" | "fresh" | null;
  /** 检测发生时的目标语言。产物文件名里带语言名，换了目标语言这份检测就对不上号了——
   *  与当前 targetLang 不一致时整套续译状态作废（见 resumeState()）。 */
  resumeDetectedLang: string;
  /** 提示条上的「×」：本次扫描内不再出现这条提示（重新弹窗也不恢复）。 */
  resumeNoticeDismissed: boolean;
  /** 在后台读取（拖入混合文件夹时分到这一页、人不在这一页）时检测到上次的结果：
   *  续译弹窗等人进到这一页再弹，不在别的页面上突然冒出来。 */
  resumePromptPending: boolean;
  /** 进入续译前「仅补译未翻译内容」开关的原值，「改为全部重译」时还原回去。 */
  resumeToggleRestore: boolean | null;
  renderer: (() => void) | null;
  lastTaskId?: string;
  lastOutputPath?: string;
  /** CAD：图纸转换工具（ODA）的连接状态，挂载时和每次扫描时刷新。DWG 必须先转成 DXF
   *  才能读写，没连上时 DXF 照常可翻，DWG 在清单里标「需连接转换工具」。 */
  cadCapability: JsonObject | null;
  /** CAD：「从断点继续」选中的上一次输出目录。CAD 的续译不经过扫描检测，而是从
   *  已停止任务的完成横幅进入；开始翻译时作为 resume_output_dir 发出，任务开始后清空。 */
  cadResumeDir: string;
  /** PDF 翻译方式：auto 按页自动选择（默认，程序逐页选方式）/ image 整页图像翻译。
   *  只有 pdf surface 用，见 settings.py PdfSettings 与 core/pdf_routes.py。 */
  pdfRoute: PdfRoute;
  /** 整份文件都转 Word 翻译时，除了 PDF 另存一份 Word。 */
  pdfAlsoSaveWord: boolean;
  /** 审核档位：关闭；标准、严格请模型审核。 */
  pdfReviewLevel: PdfReviewLevel;
  /** Word 未接受的修订怎么处理：skip（默认，保持原文）/ translate（连修订一起翻，标记保留）。
   *  每次点「开始翻译」弹一次窗，选择对整批生效（样张②/④）。 */
  revisionMode: RevisionMode;
}

function freshToggles(surface: Surface): Map<string, boolean> {
  const map = new Map<string, boolean>();
  for (const toggle of surfaceToggles(surface)) map.set(toggle.key, toggle.default);
  return map;
}

function freshChoices(surface: Surface): Map<string, string> {
  return new Map(surfaceChoices(surface).map((choice) => [choice.key, choice.default]));
}

function freshNumbers(surface: Surface): Map<string, NumberValue> {
  return new Map(surfaceNumbers(surface).map((number) => [number.key, { value: number.default, unit: number.unit }]));
}

function freshState(surface: Surface): SurfaceState {
  return {
    sourcePath: "",
    sourcePaths: [],
    files: [],
    skipped: [],
    scanSummary: {},
    selected: new Set(),
    toggles: freshToggles(surface),
    choices: freshChoices(surface),
    numbers: freshNumbers(surface),
    targetLang: surface === "pdf" || surface === "cad" ? "zh" : surface === "word" ? "fr" : "en",
    sourceLang: "auto",
    domainPreset: NO_EXTRA_PROMPT,
    outputMode: DEFAULT_OUTPUT_MODE,
    useCustomOutputDir: false,
    customOutputDir: "",
    task: null,
    historyOnly: false,
    hasEverCompleted: false,
    showBanner: false,
    bannerInfo: null,
    fileOutcomes: new Map(),
    excelDoneNotice: null,
    allowXlsFallback: false,
    allowDocFallback: false,
    libreofficeAvailable: false,
    advancedOpen: false,
    advancedTouched: false,
    runTab: "files",
    resumeInfo: null,
    resumeDecision: null,
    resumeDetectedLang: "",
    resumeNoticeDismissed: false,
    resumePromptPending: false,
    resumeToggleRestore: null,
    renderer: null,
    cadCapability: null,
    cadResumeDir: "",
    pdfRoute: "auto",
    pdfAlsoSaveWord: false,
    pdfReviewLevel: "standard",
    revisionMode: "skip",
  };
}

const states = new Map<Surface, SurfaceState>();

/** 某个板块的本地状态，第一次用到时按默认值建一份；运行时注册的类型同样如此。 */
export function stateOf(surface: Surface): SurfaceState {
  let st = states.get(surface);
  if (!st) {
    st = freshState(surface);
    if (isExtSurface(surface)) applyExtSettings(surface, st);
    states.set(surface, st);
  }
  return st;
}

type WorkspaceContext = Pick<SurfaceState, "sourcePath" | "sourcePaths" | "files" | "skipped" | "scanSummary" | "selected">;
// Source paths stay in this window, outside sanitized task history/diagnostics.
const taskContexts = new Map<string, WorkspaceContext>();

function rememberTaskContext(st: SurfaceState, taskId: string): void {
  if (st.historyOnly || !st.sourcePath || !st.files.length) return;
  taskContexts.set(taskId, {
    sourcePath: st.sourcePath,
    sourcePaths: [...st.sourcePaths],
    files: [...st.files],
    skipped: [...st.skipped],
    scanSummary: { ...st.scanSummary },
    selected: new Set(st.selected),
  });
  if (taskContexts.size > 200) taskContexts.delete(taskContexts.keys().next().value!);
}

/** New input must not reuse a completed task's progress, pages, banner or results. */
function clearWorkspaceInput(surface: Surface, invalidate = true): void {
  const st = stateOf(surface);
  if (invalidate) nextToken(mountTokens, surface);
  nextToken(scanTokens, surface);
  scanBusy.delete(surface);
  stopSilenceTicker(surface);
  stopPdfRerunTicker(surface);
  st.task?.watcher?.abort();
  st.task = null;
  st.files = [];
  st.skipped = [];
  st.scanSummary = {};
  st.selected = new Set();
  st.fileOutcomes = new Map();
  st.showBanner = false;
  st.bannerInfo = null;
  st.excelDoneNotice = null;
  st.revisionMode = "skip";
  st.lastTaskId = undefined;
  st.lastOutputPath = undefined;
  st.historyOnly = false;
  st.cadResumeDir = "";
  resetResumeState(st);
}

/**
 * 来源路径只记在本窗口内存里（任务中心和历史记录不带路径）。窗口重载后接管一个还在
 * 跑或暂停着的任务，内存里的那份没了：以前来源栏是空的，还提示「未保留原始来源路径」，
 * 跑完想再翻一次得重新选。后端还握着这个任务时，向它要回来源，再按原路径静默重扫一遍
 * 把清单和统计补齐，勾选只保留这个任务实际处理的那几份。拿不到就照旧按历史任务显示。
 */
async function recoverTaskContext(surface: Surface, taskId: string): Promise<WorkspaceContext | undefined> {
  const st = stateOf(surface);
  try {
    const c = await getClient();
    const source = await c.request<{ source_path?: string; files?: { path?: string }[] }>(
      `/api/tasks/${encodeURIComponent(taskId)}/source`,
    );
    const path = normalizeUserPath(text(source.source_path));
    if (!path) return undefined;
    const taskFiles = new Set((source.files ?? []).map((item) => normalizeUserPath(text(item.path))).filter(Boolean));
    const scanState = { ...st, sourcePaths: [] } as SurfaceState;
    const response = await c.request<JsonObject>("/api/sources/scan", {
      method: "POST",
      body: JSON.stringify(scanPayload(surface, scanState, path)),
    });
    const result = record(response.result) && Object.keys(record(response.result)).length ? record(response.result) : response;
    const items = Array.isArray(result.items) ? (result.items as FileItem[]) : [];
    if (!items.length) return undefined;
    const selected = items.filter((item) => !taskFiles.size || taskFiles.has(normalizeUserPath(item.path)));
    const context: WorkspaceContext = {
      sourcePath: path,
      sourcePaths: [],
      files: items,
      skipped: Array.isArray(result.skipped) ? (result.skipped as ScanSkippedItem[]) : [],
      scanSummary: record(result.summary),
      selected: new Set((selected.length ? selected : items).map((item) => item.path)),
    };
    taskContexts.set(taskId, context);
    return context;
  } catch {
    // 任务早已不在内存里（后端重启过、记录被回收）或来源已被移走：按历史任务显示即可。
    return undefined;
  }
}

async function openWorkspaceTask(surface: Surface, taskId: string, isCurrent: () => boolean): Promise<void> {
  // Hide the previous task immediately, including on lookup failure.
  const st = stateOf(surface);
  clearWorkspaceInput(surface, false);
  st.sourcePath = "";
  st.sourcePaths = [];
  const c = await getClient();
  const task = await c.getTask(taskId);
  if (!isCurrent()) return;
  if (task.surface !== surface) throw new Error(t("此任务不属于当前工作区。"));
  const context = taskContexts.get(taskId) ?? await recoverTaskContext(surface, taskId);
  if (!isCurrent()) return;
  st.sourcePath = context?.sourcePath ?? "";
  st.sourcePaths = [...(context?.sourcePaths ?? [])];
  st.skipped = [...(context?.skipped ?? [])];
  st.scanSummary = { ...(context?.scanSummary ?? {}) };
  st.historyOnly = !context;
  // Old records deliberately exclude original paths. Show their own file results,
  // never borrow the current source list or invent paths for a new translation.
  const progress = [...reduceFileProgress(new Map(), task.file_progress).values()];
  const entries = progress.length ? progress : terminalFileResults(record(task.result)).map(record);
  st.files = context ? [...context.files] : entries.map((entry, index) => {
    const name = text(entry.name, text(entry.relative_path, t("文件 {0}", index + 1)));
    const format = name.split(".").pop()?.toLowerCase();
    return {
      path: `history:${taskId}:${index}`,
      file_id: text(entry.file_id),
      name,
      relative_path: text(entry.relative_path),
      format: format && ["xlsx", "xls", "docx", "doc", "pdf", "png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff", "dwg", "dxf"].includes(format)
        ? format : "",
    };
  });
  st.selected = context ? new Set(context.selected) : new Set(st.files.map((file) => file.path));
  focusTask(surface, task);
  st.task!.logs = (task.logs ?? []).map((log) => ({
    seq: nextLogSeq++, eventId: num(log.event_id, 0),
    time: typeof log.timestamp === "number" ? formatTime(log.timestamp) : "",
    level: text(log.level, "INFO"), message: redactedText(log.message),
  }));
  bootstrapAdopted.add(surface);
  if (task.terminal) finishTask(surface, task);
  else watchTask(surface);
  if (surface === "pdf") await fetchPdfPagesSnapshot(surface, taskId);
}

// ---------------------------------------------------------------------------
// API 客户端 + 全局设置/语言目录（本视图独立持有一份，不复用 tasks.ts 的实例——
// 各视图自包含，减少跨模块耦合，见文件尾说明）。
// ---------------------------------------------------------------------------

export const client = new ApiClient();
let connectPromise: Promise<void> | null = null;
export async function getClient(): Promise<ApiClient> {
  if (!connectPromise) {
    const attempt = client.connect();
    // 与 ensureBootstrap 同理，而且这一层更致命：connect() 里那记 /health 撞上还没起来的
    // 后端就会 reject，缓存住之后**整个工作区的每一个请求**都会立刻失败，连「重试」也修不好
    // ——重试第一步就是 getClient()。失败即置空，让下一次调用真的重连。
    attempt.catch(() => {
      if (connectPromise === attempt) connectPromise = null;
    });
    connectPromise = attempt;
  }
  await connectPromise;
  return client;
}

let settings: JsonObject = {};
// 读到过用户的设置没有。没读到时页面只画说明：按备用值画出来的控件一改，会盖掉用户的设置，
// 点开始还会按错的语言翻译。
let settingsLoaded = false;
let bootstrapFailure: { title: string; message: string } | null = null;
// 语言目录整条留着（含后端给的 aliases），可搜索选择器要靠 aliases 匹配英文名。
let languageOptions: { source: LanguageOption[]; target: LanguageOption[] } = { source: [], target: [] };
let bootstrapPromise: Promise<void> | null = null;
let bootstrapAdopted = new Set<Surface>();

async function ensureBootstrap(): Promise<void> {
  if (!bootstrapPromise) {
    const attempt = (async () => {
      const c = await getClient();
      const [settingsPayload, languagesPayload] = await Promise.all([
        c.request<JsonObject>("/api/settings"),
        c.request<{ source_options: LanguageOption[]; target_options: LanguageOption[] }>("/api/languages"),
      ]);
      settings = settingsPayload;
      languageOptions = { source: languagesPayload.source_options ?? [], target: languagesPayload.target_options ?? [] };
      applySettingsToStates();
      settingsLoaded = true;
      // 启动时多半也没读到：侧栏的类型和顺序跟着补上。
      if (bootstrapFailure) refreshTranslateSideItems(settings);
      bootstrapFailure = null;
    })();
    // 失败的 promise 绝不能留在缓存里。设置和语言目录都靠这一趟拿，缓存住一个 rejected
    // promise，等于把「后端冷启动慢了一秒」变成「这个窗口的语言选择器永久瘫痪」——而且
    // 瘫得很像功能本身有毛病：按钮回落成裸代码（en 而不是「英文」），浮层过滤空目录后
    // 显示「没有匹配的语言，换个说法试试」，把加载失败说成用户搜错了词。
    // 置空之后，下一次挂载（切个页面再切回来）或空态里的「重试」会重新拉。
    attempt.catch((error) => {
      const unreadable = apiErrorReason(error) === SETTINGS_UNREADABLE;
      bootstrapFailure = {
        title: unreadable ? t("有数据暂时无法读取") : t("无法连接本地翻译引擎"),
        message: redactedText((error as Error)?.message, t("初始化工作区失败。")),
      };
      if (bootstrapPromise === attempt) bootstrapPromise = null;
    });
    bootstrapPromise = attempt;
  }
  await bootstrapPromise;
}

/** 用户的设置读到了没有；读不到时返回要告诉用户的原因，读到了返回空。 */
export async function settingsProblem(): Promise<string> {
  await ensureBootstrap().catch(() => undefined);
  return settingsLoaded ? "" : bootstrapFailure?.message ?? t("初始化工作区失败。");
}

/** 没读到设置时代替整个工作区：原因和「重试」，没有任何能改、能开始的东西。 */
function renderSettingsMissing(container: HTMLElement, surface: Surface, retry: () => void): void {
  if (!bootstrapFailure) return; // 还在读，留着「正在加载工作区」
  setTopbar({ title: surfacePageTitle(surface) });
  const card = createEmptyState({ title: bootstrapFailure.title, description: bootstrapFailure.message, icon: "warn" });
  card.style.flex = "1";
  card.append(createButton({ label: t("重试"), onClick: retry }));
  container.replaceChildren(card);
}

/** 进入工作台时默认收起「高级」，除非本次启动里用户亲手展开/收起过。 */
export function enterAdvancedFold(_surface: Surface, st: SurfaceState): void {
  if (!st.advancedTouched) {
    st.advancedOpen = false;
  }
}

/** 丢掉已缓存的引导结果，下一次 ensureBootstrap 重新拉设置与语言目录。 */
function resetBootstrap(): void {
  bootstrapPromise = null;
}

/** 语言目录空态里「重试」的动作：重新引导，成功就把这一片重画出来。 */
async function reloadBootstrap(surface: Surface): Promise<void> {
  resetBootstrap();
  try {
    await ensureBootstrap();
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("重新加载语言列表失败。")), error: true });
    return;
  }
  stateOf(surface).renderer?.();
}

function applyPdfRouteSettings(st: SurfaceState, pdf: JsonObject): void {
  // 早先的原位替换、转 Word 由后端并入按页自动选择，这里只认两种；没写时同后端默认，按页自动选择。
  st.pdfRoute = text(pdf.translation_route) === "image" ? "image" : "auto";
}

// 设置页「PDF 改用按页自动选择」改了 PDF 翻译方式：这里缓存的设置跟着换，回到 PDF 页
// 看到的就是新方式（事件名见 settings-models.ts PDF_ROUTES_CHANGED_EVENT）。
window.addEventListener("xlt:pdf-routes-changed", (event) => {
  if (!settingsLoaded) return; // 进页面时会整份读到
  const pdf = record((event as CustomEvent<unknown>).detail);
  settings = { ...settings, pdf: { ...record(settings.pdf), ...pdf } };
  applyPdfRouteSettings(stateOf("pdf"), pdf);
  markPdfRouteCapsStale();
});

function applySettingsToStates(): void {
  for (const surface of ["excel", "word", "pdf", "cad"] as Surface[]) {
    const st = stateOf(surface);
    st.sourcePath = normalizeUserPath(st.sourcePath || text(settings[`last_${surface}_source_folder`]));
    if (surface === "pdf") {
      const pdf = record(settings.pdf);
      st.targetLang = text(pdf.target_lang, "zh");
      applyPdfRouteSettings(st, pdf);
      st.pdfAlsoSaveWord = pdf.also_save_word === true;
      st.pdfReviewLevel = pdfReviewLevelOf(pdf.review_level);
    } else {
      const fallbackTarget = surface === "word" ? "fr" : surface === "cad" ? "zh" : text(settings.target_lang, "en");
      st.targetLang = text(settings[`${surface}_target_lang`], fallbackTarget);
      st.sourceLang = text(settings[`${surface}_source_lang`], "auto");
    }
    if (surface !== "pdf") {
      st.domainPreset = text(settings[`${surface}_domain_preset`], NO_EXTRA_PROMPT);
    }
    for (const toggle of surfaceToggles(surface)) {
      if (toggle.pathKind === "flat" && toggle.path) {
        st.toggles.set(toggle.key, Boolean(readPath(settings, toggle.path)));
      } else if (toggle.pathKind === "output") {
        const configured = readOutputPath(surface, toggle.path as string);
        st.toggles.set(toggle.key, configured === undefined ? toggle.default : Boolean(configured));
      }
    }
    // 互斥对两边都为真：老版本切换互斥开关时只落盘自己那一半，磁盘上会留下
    // 两个都是 true 的脏数据。照后端的实际裁决显示——task_runner 里
    // need_autofit = enable_excel_autofit and not lock_row_height，锁定行高赢。
    // 界面必须跟裁决一致，不能两个都亮着让人以为设置被改乱了。
    if (st.toggles.get("excelAutofit") && st.toggles.get("lockRowHeight")) {
      st.toggles.set("excelAutofit", false);
    }
    const outputSettings = outputRecord(surface);
    st.outputMode = oneOf(text(outputSettings.output_mode), ["task_folder", "source_folder"] as const, DEFAULT_OUTPUT_MODE);
    st.useCustomOutputDir = Boolean(outputSettings.use_custom_output_dir);
    st.customOutputDir = text(outputSettings.custom_output_dir);
  }
  for (const [surface, st] of states) {
    if (isExtSurface(surface)) applyExtSettings(surface, st);
  }
}

/** 运行时注册的类型的设置在 settings.extensions[<id>]（v39 起），键里不带 `ext:`。 */
function extSettingsRecord(surface: ExtSurface): JsonObject {
  return record(record(settings.extensions)[surface.slice("ext:".length)]);
}

/** 写 settings.extensions[<id>].<name> 的补丁。id 里可能有点号，不能走 nestedPatch 的点路径。 */
export function extSettingsPatch(surface: ExtSurface, name: string, value: unknown): JsonObject {
  return { extensions: { [surface.slice("ext:".length)]: { [name]: value } } };
}

/** 没存过时与后端 ExtensionSettings 的默认值一致：译成英文、自动识别源语言、补充要求「无」、直接放回源文件夹。 */
function applyExtSettings(surface: ExtSurface, st: SurfaceState): void {
  const saved = extSettingsRecord(surface);
  st.targetLang = text(saved.target_lang, "en");
  st.sourceLang = text(saved.source_lang, "auto");
  st.domainPreset = text(saved.domain_preset, NO_EXTRA_PROMPT);
  st.useCustomOutputDir = Boolean(saved.use_custom_output_dir);
  st.customOutputDir = text(saved.custom_output_dir);
  st.outputMode = oneOf(text(saved.output_mode), ["task_folder", "source_folder"] as const, DEFAULT_OUTPUT_MODE);
}

/** 运行时注册的类型的目标语言、源语言和补充要求也能在「设置 · 翻译参数」里该类型的页签改，
 *  所以这类页面每次挂载都按磁盘上的设置重新取一次；任务进行中不动，免得右栏和正在跑的任务对不上。 */
async function reloadExtSettings(surface: ExtSurface, st: SurfaceState): Promise<void> {
  try {
    const c = await getClient();
    settings = await c.request<JsonObject>("/api/settings");
  } catch {
    return;
  }
  if (st.task && !st.task.task.terminal) return;
  applyExtSettings(surface, st);
}

/** Excel / Word / CAD 的补充要求也能在「设置 · 翻译参数」里改（选中即生效、改名、新增、删除），
 *  开始翻译时后端读的是磁盘上那一份：每次进页面都重新取，右栏写的才是真正会用的那条。 */
async function reloadDomainPreset(surface: "excel" | "word" | "cad", st: SurfaceState): Promise<void> {
  const before = settings;
  try {
    const c = await getClient();
    const latest = await c.request<JsonObject>("/api/settings");
    if (settings === before) settings = latest; // 不一样：读的途中这边存过或别的页读过，那份更新
  } catch {
    return;
  }
  syncDomainPreset(surface, st);
}

/** 右栏的补充要求跟着 settings 走；任务进行中不动（写的是这次任务用的），结束时由 finishTask 再对一次。 */
function syncDomainPreset(surface: Surface, st: SurfaceState): void {
  const key = `${surface}_domain_preset`;
  if (surface === "pdf" || isExtSurface(surface) || !(key in settings) || (st.task && !st.task.task.terminal)) return;
  st.domainPreset = text(settings[key], NO_EXTRA_PROMPT);
}

/** 记住上次用的来源目录（内置四页各有一个 last_<页面>_source_folder）。运行时注册的类型没有这一项。 */
async function persistLastSourceFolder(surface: Surface, path: string): Promise<void> {
  if (isExtSurface(surface)) return;
  await persistSettings({ [`last_${surface}_source_folder`]: path });
}

function readPath(obj: JsonObject, path: string): unknown {
  let cursor: unknown = obj;
  for (const part of path.split(".")) {
    if (!cursor || typeof cursor !== "object") return undefined;
    cursor = (cursor as JsonObject)[part];
  }
  return cursor;
}

/** excel_output/word_output 有旧版 output 兜底（main.ts 的 excelOutputSettings 同款逻辑）；pdf_output、cad_output 没有。 */
export function outputRecord(surface: Surface): JsonObject {
  // 运行时注册的类型的输出位置与其他设置一起放在 settings.extensions[<id>]。
  if (isExtSurface(surface)) return extSettingsRecord(surface);
  if (surface === "pdf" || surface === "cad") return record(settings[`${surface}_output`]);
  const isolated = record(settings[`${surface}_output`]);
  return Object.keys(isolated).length ? isolated : record(settings.output);
}

export function outputSettingPathPrefix(surface: Surface): string {
  if (surface === "pdf" || surface === "cad") return `${surface}_output`;
  return hasOwn(settings, `${surface}_output`) ? `${surface}_output` : "output";
}

function readOutputPath(surface: Surface, key: string): unknown {
  return outputRecord(surface)[key];
}

async function persistSettings(patch: JsonObject): Promise<void> {
  const c = await getClient();
  settings = await c.request<JsonObject>("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
}

/** 开关/领域/输出目录这几处设置都是「先改界面再落盘」，落盘发射后不管：PUT 失败时
 *  界面已经显示了新值，磁盘上还是旧值，之后任务读的是磁盘（比如「锁定行高时缩字号」
 *  这一类互斥开关），于是出现「界面显示关、实际按开跑」的假象，用户全程不知道保存
 *  失败过。这里统一收口：失败就把 revert 传回来的旧值改回界面并重绘，同时报一句
 *  尽量简短的事实性 toast，不替用户下「这意味着什么」的结论。 */
export async function persistSettingsOrRevert(surface: Surface, patch: JsonObject, revert: () => void, what: string): Promise<void> {
  try {
    await persistSettings(patch);
  } catch (error) {
    revert();
    rerender(surface);
    showToast({ message: redactedText((error as Error)?.message, t("{0}未能保存，已恢复为原设置。", what)), error: true });
  }
}

// ---------------------------------------------------------------------------
// mount / unmount
// ---------------------------------------------------------------------------

const mountTokens = new Map<Surface, number>();

/** 给这个板块的请求序号加一并返回新值；旧序号对应的异步结果据此作废。 */
function nextToken(tokens: Map<Surface, number>, surface: Surface): number {
  const next = (tokens.get(surface) ?? 0) + 1;
  tokens.set(surface, next);
  return next;
}

const userRulesWatch = new Map<Surface, () => void>();
const modelRolesWatch = new Map<Surface, () => void>();

export function mountWorkspace(container: HTMLElement, params: ViewParams, surface: Surface): void {
  const st = stateOf(surface);
  const token = nextToken(mountTokens, surface);
  const isCurrent = () => token === mountTokens.get(surface) && st.renderer !== null;
  const taskId = text(params.taskId);
  st.renderer = () => {
    if (settingsLoaded) renderInto(container, surface);
    else renderSettingsMissing(container, surface, () => {
      container.replaceChildren();
      mountWorkspace(container, params, surface);
    });
  };
  // 规则库读到或改了之后，右栏「我的规则」和配方句跟着变。
  userRulesWatch.get(surface)?.();
  userRulesWatch.set(surface, onRulesChanged(() => rerender(surface)));
  // 模型连上或断开后，顶部「还差一步」和 PDF 右栏的说明跟着变。
  modelRolesWatch.get(surface)?.();
  modelRolesWatch.set(surface, onModelRoles(() => rerender(surface)));
  if (surface === "pdf") markPdfRouteCapsStale();
  // 中途切走再回来时任务还在跑（st.task 是模块级状态），静默计时器得跟着这一屏重新起。
  if (st.task && !st.task.task.terminal) startSilenceTicker(surface);
  renderLoading(container, surface);
  ensureBootstrap()
    .then(() => {
      if (!isCurrent()) return;
      enterAdvancedFold(surface, st);
      return taskId ? openWorkspaceTask(surface, taskId, isCurrent) : adoptExistingTask(surface, isCurrent);
    })
    .then(() => {
      if (!isCurrent() || surface === "pdf") return;
      return isExtSurface(surface) ? reloadExtSettings(surface, st) : reloadDomainPreset(surface, st);
    })
    .then(() => {
      if (!isCurrent()) return;
      // 「停」配对的「起」：unmountWorkspace 会停掉 PDF 逐页重跑的轮询计时器（高-10），
      // 但 adoptExistingTask 只在首次发现任务时拉一次快照——st.task 已经存在的情形（切走
      // 再切回这一屏）它会直接早返回，不会重新拉快照，于是重跑期间切走再切回来，面板会
      // 永远停在离开那一刻的页码上、逐页按钮全灰，直到重启应用（B1-1）。这里补上：只要是
      // PDF 且已经有任务，每次挂载都重新拉一次快照；fetchPdfPagesSnapshot 内部看到
      // rerun.active 会自己把计时器重新起起来，跟 adoptExistingTask 里的调用是同一套逻辑。
      if (surface === "pdf" && st.task) void fetchPdfPagesSnapshot(surface, st.task.task.task_id);
      // 用户可能刚在插件页连好转换工具再切回来，所以每次挂载都重新查一次。
      if (surface === "cad") void refreshCadCapability(isCurrent);
      if (st.renderer) renderInto(container, surface);
      st.resumePromptPending = false;
      void maybeAutoShowGuide(surface, () => !isCurrent() || Boolean(st.task && !st.task.task.terminal));
    })
    .catch((error) => {
      if (!isCurrent()) return;
      if (settingsLoaded) showToast({ message: redactedText((error as Error)?.message, t("初始化工作区失败。")), error: true });
      st.renderer?.();
    });
}

// 使用说明第二屏「默认会翻译什么」按右栏现在的设置生成（guide-pages.ts）。
setGuideFactsProvider((key): GuideFacts | null => {
  const surface = key as Surface;
  if (!isExtSurface(surface) && !(surface in TOGGLES)) return null;
  if (!settingsLoaded) return null;
  const st = stateOf(surface);
  return {
    toggles: surfaceToggles(surface).map((toggle) => ({ key: toggle.key, label: toggle.label, on: Boolean(st.toggles.get(toggle.key)) })),
    choices: surfaceChoices(surface).map((choice) => {
      const value = st.choices.get(choice.key) ?? choice.default;
      return { label: choice.label, value: choice.choices.find((item) => item.value === value)?.label ?? value };
    }),
    pdfRoute: st.pdfRoute === "image" ? "image" : "auto",
    pdfReviewLevel: st.pdfReviewLevel,
    cadDisplay: cadChoice("display_mode", CAD_DISPLAY_MODES, "source_first"),
    cadLocked: surface === "cad" ? cadLockNames("blocks").length + cadLockNames("layers").length : 0,
  };
});

/** CAD：查询图纸转换工具的连接状态。失败不打断页面——没有结果时按「未知」处理，
 *  扫描时后端会再回一次最新状态。 */
async function refreshCadCapability(isCurrent: () => boolean): Promise<void> {
  try {
    const c = await getClient();
    const capability = await c.getCadCapability();
    if (!isCurrent()) return;
    stateOf("cad").cadCapability = record(capability);
    rerender("cad");
  } catch {
    // 查询失败时保持原状；扫描接口会带回 capability。
  }
}

function cadConverterReady(st: SurfaceState): boolean {
  return text(record(st.cadCapability).oda) === "connected";
}

export function unmountWorkspace(surface: Surface): void {
  nextToken(mountTokens, surface);
  userRulesWatch.get(surface)?.();
  userRulesWatch.delete(surface);
  modelRolesWatch.get(surface)?.();
  modelRolesWatch.delete(surface);
  // 「已扫描到 N 个文件」只说这一页：人切到别的页面后不再挂着（别的提示不动，
  // 有些是故意「做完再跳页」时弹给下一页看的）。
  const scanToast = scanToasts.get(surface);
  if (scanToast) dismissToast(scanToast);
  scanToasts.delete(surface);
  stateOf(surface).renderer = null;
  // 离开这一屏后没人看那句「已等待 N 秒」，计时器再走就是白转（rerender 也已经是空操作）。
  // 任务本身不受影响：事件流由 watchTask 维护，回到这一屏时 startSilenceTicker 会重新起。
  stopSilenceTicker(surface);
  // PDF 逐页重跑的轮询计时器同理必须在这里清掉：它是 setTimeout 链而不是随 DOM 走的
  // 东西，不主动停就会在用户切到设置、记忆库等完全不相干的页面之后继续每隔几秒拉一次
  // 快照——拉失败时那条报错 toast 会跟着用户跨页面弹，直到应用重启（高-10）。回到这一屏
  // 时 fetchPdfPagesSnapshot 看到 snapshot.rerun.active 仍会自己把计时器重新起起来。
  stopPdfRerunTicker(surface);
  if (surface === "pdf") {
    releasePdfThumbs();
    closeDoneReview();
  }
  // 提示气泡、语言选择器浮层、「浏览」按钮的锚定菜单都挂在 document.body 上，不随 container
  // 一起被清掉。不主动关就会留下一个悬在半空的面板，而且模块级的「当前展开项」指针还指着已死的闭包。
  hideHint();
  closeLanguagePopover();
  closeMenu();
}

function renderLoading(container: HTMLElement, surface: Surface): void {
  setTopbar({ title: surfacePageTitle(surface), status: { label: t("加载中"), tone: "idle" }, subtitle: t("正在连接后台服务…") });
  const card = createEmptyState({ title: t("正在加载工作区"), description: t("首次连接后台可能需要几秒。"), icon: surfaceIcon(surface) });
  card.style.flex = "1";
  container.append(card);
}


/** 首次打开某 surface 时，如果后端已有一个仍在跑的该类任务且本地还没聚焦任何任务，
 *  自动接管并订阅——对应 main.ts 的 workspaceTask() 在无显式聚焦时退回"最近一个活动任务"。
 *
 *  bootstrapAdopted 只在这次 listTasks() 真的问出结果（不管有没有活动任务）之后才写入，
 *  绝不在发起网络调用之前就标记。原来的写法是「先标记、再请求、请求失败就静默吞掉」——
 *  一次网络抖动就把这个 surface 永久钉在「没有任务」的假设上：bootstrapAdopted 是
 *  模块级、跨挂载持续存在的 Set，之后不管切页面多少次再切回来，看到的都只是空的工作区，
 *  实际后端还在跑的任务再也不会被自动接管。跟 ensureBootstrap() 一个道理：失败的尝试
 *  不能留在缓存里，得让下一次挂载能够重试。 */
async function adoptExistingTask(surface: Surface, isCurrent: () => boolean): Promise<void> {
  if (bootstrapAdopted.has(surface)) return;
  const st = stateOf(surface);
  if (st.task) {
    bootstrapAdopted.add(surface);
    return;
  }
  try {
    // Each mount owns its lookup. A rapid remount must not reuse an obsolete
    // promise whose guard belongs to the previous mount.
    const c = await getClient();
    const list = await c.listTasks();
    if (!isCurrent()) return;
    const candidate = list.active.find((t) => t.surface === surface);
    if (candidate) await openWorkspaceTask(surface, candidate.task_id, isCurrent);
    if (isCurrent()) bootstrapAdopted.add(surface);
  } catch {
    // 接管失败不影响正常使用——用户可以照常扫描发起新任务；下次挂载这个 surface 会重试。
  }
}

// ---------------------------------------------------------------------------
// 顶部渲染入口：整页按当前 phase 重建（DOM 规模很小，重建比增量 patch 更简单可靠）。
// ---------------------------------------------------------------------------

// 运行日志的滚动位置：旧版本没有这套逻辑，这里是新写的。整页每次重建都会把 .log
// 连同其它 DOM 一起扔掉重建，浏览器不会替你记滚动条——不记就记，不然用户往上翻看历史时
// 一来新日志就被强制拽回底部。只有「用户本来就停在底部」（容差 8px）才在重建后继续贴底，
// 否则原样恢复重建前的位置。
const LOG_SCROLL_STICK_TOLERANCE = 8;

/**
 * 还原滚动位置不能直接照抄 scrollTop。日志攒到 LOG_VIEW_LIMIT 条以后，每来一条新日志
 * 就同时丢掉最旧一条、追加最新一条：scrollHeight 一点没变，可整段内容却往上挪了一行。
 * 这时把 scrollTop 原样写回去，用户看到的内容就一行一行往上漂——他往上翻历史，日志
 * 每来一条就把他顶走一行，等于「不抢滚动位置」这条规矩在满 200 条之后彻底失效。
 * 距离底部（scrollHeight - scrollTop - clientHeight）同样救不了，因为它在这种情况下
 * 也完全不变。
 *
 * 所以改成锚点还原：记下重建前顶在视口口沿的那一行是第几条（seq 全局单调递增）、以及
 * 它的上沿相对视口上沿差多少像素；重建后把同一条日志摆回同样的位置。行高不一致
 * （长消息会折行）也不影响，因为量的是这一行本身的实际位置，不是「几行 × 行高」。
 */
interface LogScrollState {
  atBottom: boolean;
  scrollTop: number;
  /** 视口顶部那一行的日志序号；日志为空时为 null。 */
  anchorSeq: number | null;
  /** 锚点行上沿减去视口上沿，通常是 0 或负数（这一行被视口切掉了一截）。 */
  anchorOffset: number;
}

function captureLogScroll(container: HTMLElement): LogScrollState | null {
  const prev = container.querySelector<HTMLElement>(".log");
  if (!prev) return null;
  const distanceFromBottom = prev.scrollHeight - prev.scrollTop - prev.clientHeight;
  let anchorSeq: number | null = null;
  let anchorOffset = 0;
  const viewTop = prev.getBoundingClientRect().top;
  for (const line of Array.from(prev.children) as HTMLElement[]) {
    const seq = line.dataset.seq;
    if (seq === undefined) continue;
    const rect = line.getBoundingClientRect();
    // 第一条下沿还在视口里的行，就是用户眼下看到的最上面那行。
    if (rect.bottom > viewTop) {
      anchorSeq = Number(seq);
      anchorOffset = rect.top - viewTop;
      break;
    }
  }
  return { atBottom: distanceFromBottom <= LOG_SCROLL_STICK_TOLERANCE, scrollTop: prev.scrollTop, anchorSeq, anchorOffset };
}

function restoreLogScroll(container: HTMLElement, prevScroll: LogScrollState | null): void {
  logResizeObserver?.disconnect();
  const next = container.querySelector<HTMLElement>(".log");
  if (!next) return;
  // 没有旧状态（比如第一次渲染日志卡片）按贴底处理，最新的日志本来就该先看到。
  if (!prevScroll || prevScroll.atBottom) {
    stickLogToBottom(next);
    return;
  }
  if (prevScroll.anchorSeq !== null) {
    const anchor = next.querySelector<HTMLElement>(`[data-seq="${prevScroll.anchorSeq}"]`);
    if (anchor) {
      next.scrollTop += anchor.getBoundingClientRect().top - next.getBoundingClientRect().top - prevScroll.anchorOffset;
      return;
    }
    // 锚点行已经被 200 条上限挤掉了：用户正在看的那段日志已经不在缓冲区里，
    // 退到现存最旧的一条，而不是沿用旧 scrollTop——那会把他丢到一段没看过的位置。
    next.scrollTop = 0;
    return;
  }
  next.scrollTop = prevScroll.scrollTop;
}

let logResizeObserver: ResizeObserver | null = null;

/** 贴底不能只在重建那一刻设一次 scrollTop：页面插进去以后，下面的文件状态条换了文案
 *  （比如暂停时变成两行）或者逐页表又长了几行，日志区会再被压矮一截。这时 scrollTop
 *  没变、可视高度变小，最后一行就被底下的文件状态条盖住半截；下一次重建量到的离底
 *  距离又超过了容差，从此就不再贴底。所以用户没主动往上翻之前，日志区每次变高变矮都
 *  重新贴一次底。 */
function stickLogToBottom(log: HTMLElement): void {
  log.scrollTop = log.scrollHeight;
  logResizeObserver?.disconnect();
  if (typeof ResizeObserver === "undefined") return;
  let stick = true;
  log.addEventListener("scroll", () => {
    stick = log.scrollHeight - log.scrollTop - log.clientHeight <= LOG_SCROLL_STICK_TOLERANCE;
  }, { passive: true });
  logResizeObserver = new ResizeObserver(() => {
    if (stick && log.isConnected) log.scrollTop = log.scrollHeight;
  });
  logResizeObserver.observe(log);
}

/** 整页重建前记下各滚动区的位置，重建后放回去。
 *
 *  每来一个任务事件页面都会整体重画一次；没有这一步，用户往下翻到第 30 页的逐页表、
 *  页码格子、右栏设置，下一个事件一到就被弹回顶部。要保位置的滚动区在创建时打上
 *  `data-keep-scroll="<名字>"`，名字在页面内唯一即可。日志区另有「贴底跟随」的规则，
 *  由 captureLogScroll / restoreLogScroll 单独处理。 */
function captureKeptScrolls(container: HTMLElement): Map<string, number> {
  const positions = new Map<string, number>();
  for (const node of container.querySelectorAll<HTMLElement>("[data-keep-scroll]")) {
    if (node.scrollTop > 0) positions.set(node.dataset.keepScroll ?? "", node.scrollTop);
  }
  return positions;
}

function restoreKeptScrolls(container: HTMLElement, positions: Map<string, number>): void {
  if (!positions.size) return;
  for (const node of container.querySelectorAll<HTMLElement>("[data-keep-scroll]")) {
    const top = positions.get(node.dataset.keepScroll ?? "");
    if (top !== undefined) node.scrollTop = top;
  }
}

function renderInto(container: HTMLElement, surface: Surface): void {
  const logScroll = captureLogScroll(container);
  const keptScrolls = captureKeptScrolls(container);
  const keptFocus = captureKeptFocus(container);
  const st = stateOf(surface);
  const active = Boolean(st.task && !st.task.task.terminal);

  updateTopbar(surface, st, active);

  // 主栏从上到下：路径栏 → 状态区（空 / 读取中 / 待开始 / 进行中 / 已完成）→ 统计条 → 智能提示
  // → 文件列表；右栏是配方句、四个控件和「高级」。完成结果不再是横跨两栏的横幅，而是主栏
  // 状态区里的结果卡，右栏位置不随任务结束上下跳。
  const ws = markMorphBoundary(el("div", "ws"));
  ws.append(buildColLeft(surface, st, active), buildColRight(surface, st, active));
  // 已经画着这一页时原地更新（morph.ts）：进度框、进度条、流水线、「停止」按钮这些节点留着，
  // 只改宽度和文字，流光动画不从头播，鼠标停在按钮上的悬停色也不断。带监听器的部分照旧换新的。
  const current = container.firstElementChild;
  if (container.childNodes.length === 1 && current instanceof HTMLElement && current.classList.contains("ws")) {
    container.removeAttribute("style");
    morphNode(current, ws);
  } else {
    while (container.firstChild) container.removeChild(container.firstChild);
    container.removeAttribute("style");
    container.append(ws);
  }
  if (surface === "pdf") mountDoneReview(container, st.task, reviewsHere(surface, st), openTaskOutput(st));
  restoreLogScroll(container, logScroll);
  restoreKeptScrolls(container, keptScrolls);
  restoreKeptFocus(container, keptFocus);
}

/** 整页重建时输入框会被换成新的一个：打着 `data-keep-focus="<名字>"` 的输入框正在输入
 *  时，重建后把焦点和光标放回同名的新输入框，否则逐张统计每回来一张图纸，正在写的锁定
 *  名单就被打断一次。输入的内容本身由各自的草稿状态保住。 */
function captureKeptFocus(container: HTMLElement): { name: string; start: number | null; end: number | null } | null {
  const active = document.activeElement;
  if (!(active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement)) return null;
  if (!container.contains(active) || !active.dataset.keepFocus) return null;
  return { name: active.dataset.keepFocus, start: active.selectionStart, end: active.selectionEnd };
}

function restoreKeptFocus(container: HTMLElement, kept: { name: string; start: number | null; end: number | null } | null): void {
  if (!kept) return;
  const next = container.querySelector<HTMLInputElement | HTMLTextAreaElement>(`[data-keep-focus="${kept.name}"]`);
  if (!next || next.disabled) return;
  next.focus();
  if (kept.start !== null && kept.end !== null) next.setSelectionRange(kept.start, kept.end);
}

export function rerender(surface: Surface): void {
  const st = stateOf(surface);
  st.renderer?.();
  for (const listener of changeListeners) listener(surface);
}

/** 页面之外也要跟着变的地方（「翻译」页的本批文件卡片）在这里登记；返回取消登记的函数。 */
const changeListeners = new Set<(surface: Surface) => void>();

export function onWorkspaceChange(listener: (surface: Surface) => void): () => void {
  changeListeners.add(listener);
  return () => changeListeners.delete(listener);
}

function updateTopbar(surface: Surface, st: SurfaceState, active: boolean): void {
  if (st.showBanner && st.bannerInfo) {
    // 状态直接来自任务终态和逐文件结果（见 finishTask 的 resultTone）。以前这里靠
    // 对副标题正则匹配「需复核」来决定颜色，于是失败的任务也顶着一个绿色「已完成」。
    const info = st.bannerInfo;
    setTopbar({
      title: surfacePageTitle(surface),
      status: { label: info.statusLabel, tone: info.tone === "fail" ? "danger" : info.tone },
    });
    return;
  }
  if (scanBusy.has(surface)) {
    setTopbar({
      title: surfacePageTitle(surface),
      status: { label: t("读取中"), tone: "run" },
    });
    return;
  }
  if (active && st.task) {
    const state = st.task.task.state;
    const meta = runningStatusMeta(state);
    const fileCount = st.selected.size || st.files.length;
    // 补充要求选「无」时不写：单独一个「无」挂在语言后面，看不出指的是什么。
    const domainSuffix = surface !== "pdf" && st.domainPreset && st.domainPreset !== NO_EXTRA_PROMPT
      ? " · " + t("补充要求：{0}", st.domainPreset)
      : "";
    // PDF 没有源语言选择，只说目标语言；其余三页同一句式。
    const subtitle = surface === "pdf"
      ? t("{0} · 译成{1}", fileNounPhrase(surface, fileCount), targetLabel(st))
      : `${fileNounPhrase(surface, fileCount)} · ${sourceLabel(st)} → ${targetLabel(st)}${domainSuffix}`;
    setTopbar({ title: surfacePageTitle(surface), status: meta, subtitle });
    return;
  }
  // 点了开始、任务还没建好：后端要把选中的文件重新读一遍再核对连接，大文档要好几秒。
  // 这段时间顶栏还写「待开始」，看上去像没点上，用户会再点一次。
  if (submittingSurfaces.has(surface) && st.files.length > 0) {
    setTopbar({
      title: surfacePageTitle(surface),
      status: { label: t("正在启动"), tone: "run" },
      subtitle: t("正在读取 {0}并检查模型连接，大文件需要几秒钟", fileNounPhrase(surface, st.selected.size || st.files.length)),
    });
    return;
  }
  if (st.files.length > 0) {
    setTopbar({
      title: surfacePageTitle(surface),
      status: { label: t("已扫描 · 待开始"), tone: "run" },
    });
    return;
  }
  setTopbar({ title: surfacePageTitle(surface), status: { label: t("待选择来源"), tone: "idle" } });
}

function runningStatusMeta(state: TaskStatus["state"]): { label: string; tone: StatusTone } {
  switch (state) {
    case "paused":
      return { label: t("已暂停"), tone: "pause" };
    case "pausing":
      return { label: t("正在暂停"), tone: "pause" };
    case "stopping":
      return { label: t("正在停止"), tone: "warn" };
    case "finalizing":
      return { label: t("正在收尾"), tone: "warn" };
    default:
      return { label: t("翻译中"), tone: "run" };
  }
}

function sourceLabel(st: SurfaceState): string {
  if (st.sourceLang === "auto") return t("自动识别");
  return tx(languageOptions.source.find((o) => o.code === st.sourceLang)?.display_name ?? st.sourceLang);
}
function targetLabel(st: SurfaceState): string {
  return tx(languageOptions.target.find((o) => o.code === st.targetLang)?.display_name ?? st.targetLang);
}

// ---------------------------------------------------------------------------
// 完成横幅
// ---------------------------------------------------------------------------

/** 到任务记录里复核；PDF 直接打开逐页复核，停在点的那一页或第一处问题。 */
function openReview(surface: Surface, st: SurfaceState, start?: PdfReviewStart): void {
  navigate("tasks", surface === "pdf" ? { taskId: st.lastTaskId, review: start ?? true } : { taskId: st.lastTaskId });
}

/** PDF 完成页直接逐页复核（workspace-pdf-review.ts）；没有产出、没有逐页记录的照旧是结果卡和旧面板。 */
function reviewsHere(surface: Surface, st: SurfaceState): boolean {
  return surface === "pdf" && !scanBusy.has(surface) && st.showBanner && Boolean(st.bannerInfo?.hasOutput) && canReviewHere(st.task);
}

function taskFeedbackOptions(surface: Surface, st: SurfaceState): TaskFeedbackOptions {
  const task = st.task?.task;
  const label = text(record(task).source_label);
  const tone = st.bannerInfo?.tone;
  return {
    taskId: st.lastTaskId ?? "",
    taskLabel: label ? `${surfaceShortName(surface)} · ${tx(label)}` : surfacePageTitle(surface),
    hasProblem: tone === "fail" || (tone === "warn" && task?.state !== "stopped"),
  };
}

/** 路径先记下：打开前要等一小会儿，这期间可能已经换了文件。 */
function openTaskOutput(st: SurfaceState): () => void {
  const path = st.lastOutputPath;
  return () => openTaskLocalFile(path, true);
}

function buildReviewHere(surface: Surface, st: SurfaceState, local: LocalTask): HTMLElement[] {
  const info = st.bannerInfo!;
  return buildDoneMain(local, {
    title: info.unusual ? info.title : undefined,
    note: [info.unusual ? info.subtitle : "", info.note].filter(Boolean).join(" · "),
    openOutput: openTaskOutput(st),
    another: () => {
      clearWorkspaceInput(surface);
      st.sourcePath = "";
      st.sourcePaths = [];
      rerender(surface);
    },
    menu: [
      { label: info.tone === "fail" ? t("查看失败原因") : t("查看报告"), onSelect: () => navigate("tasks", { taskId: st.lastTaskId }) },
      ...(st.lastTaskId ? [{ label: t("反馈此任务"), onSelect: () => openTaskFeedback(taskFeedbackOptions(surface, st)) }] : []),
    ],
  }, buildTableCard(surface, st));
}

function buildResultCard(surface: Surface, st: SurfaceState): HTMLElement {
  const info = st.bannerInfo!;
  const actions: HTMLElement[] = [];
  // Excel / Word 停止后已经写出了一部分：直接从这里接着翻，不用先去「重新读取」才能
  // 看到续译入口。
  // 后端数不出剩余内容时不给 unstarted_text_count：那不是「全部翻完」，照样给入口。
  const lastTask = st.task?.task;
  const lastOutputDir = text(record(lastTask?.result).output_dir);
  const unfinishedRaw = record(record(lastTask?.result).kpi).unstarted_text_count;
  const unfinishedTexts = num(unfinishedRaw);
  const unfinishedUnknown = typeof unfinishedRaw !== "number";
  if ((surface === "excel" || surface === "word") && lastTask?.state === "stopped" && info.hasOutput && (unfinishedTexts > 0 || unfinishedUnknown) && st.files.length) {
    actions.push(createButton({
      label: t("继续翻译"),
      icon: "play",
      variant: "primary",
      size: "mini",
      disabled: submittingSurfaces.has(surface),
      onClick: () => void resumeAfterStop(surface, st, lastOutputDir),
    }));
  }
  // CAD 停止后可以从断点继续：已验证的文件直接复用，不用整批重跑。
  if (surface === "cad" && lastTask?.state === "stopped" && lastOutputDir && st.files.length) {
    actions.push(createButton({
      label: t("从断点继续"),
      icon: "play",
      size: "mini",
      onClick: () => {
        st.cadResumeDir = lastOutputDir;
        st.showBanner = false;
        rerender(surface);
        showToast({ message: t("已选择断点，点击「开始翻译」继续。") });
      },
    }));
  }
  // 存在需复核项且有产出时，完成卡提供「复核这 N 处」主按钮一键直达任务复核页。
  const reviewCount = info.reviewCount ?? 0;
  if (info.tone !== "fail" && info.hasOutput && reviewCount > 0 && st.lastTaskId) {
    actions.push(createBusyButton({
      label: t("复核这 {0} 处", fmtNum(reviewCount)),
      busyLabel: t("复核这 {0} 处", fmtNum(reviewCount)),
      busyKey: `review:${st.lastTaskId}`,
      icon: "check",
      variant: "primary",
      size: "mini",
      onClick: () => openReview(surface, st),
    }));
  }
  // 一个文件都没产出时不给「打开输出文件夹」：点进去只有空目录，等于骗他跑一趟。
  if (info.hasOutput) {
    actions.push(createButton({
      label: t("打开输出文件夹"),
      icon: "folder",
      size: "mini",
      onClick: () => openTaskLocalFile(st.lastOutputPath, true),
    }));
  }
  actions.push(createButton({
    label: info.tone === "fail" ? t("查看失败原因") : t("查看报告"),
    icon: "doc-file",
    size: "mini",
    onClick: () => navigate("tasks", { taskId: st.lastTaskId }),
  }));
  // 结果不对就地反馈，不用先去任务中心找这一次任务。停止是用户自己按的，不算异常。
  if (st.lastTaskId) {
    actions.push(createTaskFeedbackButton({ ...taskFeedbackOptions(surface, st), size: "mini" }));
  }
  return createTaskResultCard({
    title: info.title,
    subtitle: info.subtitle,
    note: info.note,
    tone: info.tone,
    actions,
    onClose: () => {
      // 关掉结果多半是要再翻一次：换到文件清单去勾选。
      if (st.lastTaskId) showPdfPanelTab(st.lastTaskId, "other");
      st.showBanner = false;
      rerender(surface);
    },
    // 进这一页播一次；之后事件、改选项引起的整页重画不再弹。
    entrance: { slot: `ws-result:${surface}`, identity: `${mountTokens.get(surface) ?? 0}:${st.lastTaskId ?? ""}` },
  });
}

// ---------------------------------------------------------------------------
// 左栏
// ---------------------------------------------------------------------------

function buildColLeft(surface: Surface, st: SurfaceState, active: boolean): HTMLElement {
  const col = markMorphBoundary(el("div", "ws-main"));
  col.dataset.keepScroll = "ws-main";
  const local = st.task;
  if (local && reviewsHere(surface, st)) {
    col.append(...buildReviewHere(surface, st, local));
    appendDropOverlay(surface, col);
    return col;
  }
  col.append(buildSrcBar(surface, st, active));
  if (active && local) {
    const cards: HTMLElement[] = [];
    if (surface === "word") {
      const recoveryCard = buildWordRecoveryCard(local);
      if (recoveryCard) cards.push(recoveryCard);
    }
    // PDF 有逐页结果后，进度压成一条，日志收进逐页面板的标签里。
    const pagePanel = surface === "pdf" ? buildPdfRunPanel(surface, local, () => buildLogBody(local)) : null;
    if (pagePanel) cards.push(pagePanel);
    else cards.push(buildRunPanel(surface, st, local));
    col.append(buildRunBox(surface, local, Boolean(pagePanel)), ...cards);
    return col;
  }
  if (st.historyOnly) {
    const note = el("p", "ws-note");
    note.textContent = t("此历史任务未保留来源路径。结果仍可查看；如需重新翻译，请先选择来源并读取。");
    col.append(note);
  }
  // 没连文本翻译模型：最上面先说还差一步（和首页同一句、同一个按钮）。PDF 全用图像翻译时用不到它。
  if (!(surface === "pdf" && st.pdfRoute === "image")) {
    const missing = buildConnectModelBanner();
    if (missing) col.append(missing);
  }
  // 拖入的是混合文件夹时，读取中、读取后都在最上面说同一批的其他类型去了哪。
  const dispatchNote = buildDispatchNote(surface);
  if (dispatchNote) col.append(dispatchNote);
  if (scanBusy.has(surface)) {
    col.append(...buildScanSkeleton(surface, st));
    return col;
  }
  // 什么都还没有（没读过、读失败、上次结果已关掉）时整块是投放区，不摆一排「—」的统计格。
  if (!st.files.length && !st.skipped.length && !(st.showBanner && st.bannerInfo)) {
    col.append(buildDropZone(surface, st));
    return col;
  }
  // PDF 结束后和进行中同一个样子：结果下面是逐页面板，文件清单在面板的标签里。
  const tableCard = buildTableCard(surface, st);
  const donePanel = surface === "pdf" && local?.task.terminal ? buildPdfDonePanel(surface, local, st.files.length, tableCard, (file, page) => openReview(surface, st, { file, page })) : null;
  if (st.showBanner && st.bannerInfo) {
    col.append(buildResultCard(surface, st));
    // 结果卡只说做了什么，这一张说没做什么（图片里的字、批注）。
    if (surface === "excel" && st.excelDoneNotice) col.append(buildExcelDoneCard(st.excelDoneNotice));
  }
  if (st.files.length && !donePanel) col.append(buildStatsRow(surface, st));
  const readyNote = buildReadyNote(surface, st);
  if (readyNote) col.append(readyNote);
  if (surface === "cad") {
    const notice = buildCadConverterBanner(st);
    if (notice) col.append(notice);
    const resumeNote = buildCadResumeNote(st);
    if (resumeNote) col.append(resumeNote);
  }
  // 单元格外内容的说明只属于 Excel：Word / PDF 没有这条限制，不该出现这段提示。
  if (surface === "excel") {
    const notice = buildOutsideCellBanner(st);
    if (notice) col.append(notice);
  }
  // 续译改为非阻断内联续译条贴在文件表正上方（默认走断点续译，可一键切换「重新完整翻译」）。
  const resumeInlineBar = buildResumeInlineBar(surface, st);
  if (resumeInlineBar) col.append(resumeInlineBar);
  col.append(donePanel ?? tableCard);
  // 拖着文件经过清单时盖上的投放区（drop-glow 把清单区换成它来点亮），平时不显示。
  appendDropOverlay(surface, col);
  if (surface === "pdf" && local?.task.terminal && local.pdfPagesUnavailable) {
    const note = el("p", "ws-note");
    note.textContent = t("此历史任务的逐页记录已不可用。文件结果仍可在完整报告中查看。");
    col.append(note);
  }
  return col;
}

/** 路径栏：一整个圆角输入框，左边文件夹图标，框内右侧「选择」和「重新读取」。
 *  任务进行中整条禁用；回车 = 重新读取。 */
function buildSrcBar(surface: Surface, st: SurfaceState, active: boolean): HTMLElement {
  const bar = el("div", active ? "src disabled" : "src");
  const scanning = scanBusy.has(surface);
  bar.append(icon("folder"));
  const input = el("input");
  input.type = "text";
  input.value = st.sourcePath;
  // 英文、法文的窄窗口里整句放不下：换短说法，整句进悬停提示（拖入的说明在下面的空白区里）。
  fitPlaceholder(input, t("拖入文件或文件夹，或粘贴路径后回车"), t("粘贴路径后回车"));
  input.setAttribute("aria-label", t("来源路径"));
  input.spellcheck = false;
  input.autocomplete = "off";
  input.disabled = active;
  const rescanBtn = createButton({
    // 读取在飞时两个入口都锁住：再点一次只会多一个在途请求，
    // 而先发后到的那个会把清单换成上一个路径的内容（见 runScan 的请求序号）。
    label: scanning ? t("正在读取…") : t("重新读取"),
    icon: "restart",
    variant: "ghost",
    size: "mini",
    disabled: scanning || active,
    onClick: () => submitSourcePath(surface),
  });
  rescanBtn.hidden = !st.sourcePath.trim();
  input.addEventListener("input", () => {
    const value = input.value;
    const normalized = normalizeUserPath(value);
    // 正在手打、末尾刚敲了一个空格时不改输入框，不然带空格的文件名打不出来。
    if (normalized !== value && normalized !== value.trimEnd()) input.value = normalized;
    if (normalized === st.sourcePath && !st.sourcePaths.length) return;
    const needsRender = !!st.task || !!st.files.length || st.showBanner || scanBusy.has(surface);
    const caret = input.selectionStart;
    clearWorkspaceInput(surface);
    st.sourcePath = normalized;
    // 手输/粘贴就不再是"刚才多选的那几个文件"了，多选清单必须一起作废。
    st.sourcePaths = [];
    // 这一栏不整页重建时「重新读取」得自己出现。
    rescanBtn.hidden = !normalized;
    if (needsRender) {
      rerender(surface);
      const next = document.querySelector<HTMLInputElement>(".ws .src input");
      next?.focus();
      if (caret !== null) next?.setSelectionRange(caret, caret);
    }
  });
  input.addEventListener("change", () => {
    void persistLastSourceFolder(surface, st.sourcePath);
  });
  // 粘贴路径后按回车直接读取，和点「重新读取」等价；输入法组字时的回车不算。
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing || scanBusy.has(surface) || !st.sourcePath.trim()) return;
    event.preventDefault();
    submitSourcePath(surface);
  });
  // 「选择」和下拉键盘提示（↑↓ 选择）共用一条词条，英法那里是小写；按钮上的首字母大写由 createButton 统一处理。
  const pickBtn = createButton({
    label: t("选择"),
    icon: "doc-file",
    variant: "ghost",
    size: "mini",
    disabled: scanning || active,
    title: scanning ? t("正在读取当前路径，完成后方可选择新来源。") : undefined,
    onClick: () => openSourceMenu(pickBtn, surface, st),
  });
  bar.append(input, pickBtn, rescanBtn);
  // 路径太长时省略中间，点进去编辑时是完整路径。
  showPathWithMiddleEllipsis(input, () => st.sourcePath);
  return bar;
}

function openSourceMenu(anchor: HTMLElement, surface: Surface, st: SurfaceState): void {
  openMenu(anchor, [
    { label: t("选择文件"), description: t("可多选，只读取并翻译选中的文件"), onSelect: () => void pickSource(surface, st, false) },
    { label: t("选择文件夹"), description: t("读取文件夹及其子文件夹中的全部可翻译文件"), onSelect: () => void pickSource(surface, st, true) },
  ]);
}

function appendDropOverlay(surface: Surface, col: HTMLElement): void {
  const overlay = buildDropOverlay(surface);
  if (!overlay) return;
  col.classList.add("can-drop-over");
  col.append(overlay);
}

/** 已有清单时的投放区：只在拖着文件经过时出现，盖住路径栏以下的部分，松手或拖走就收起。 */
function buildDropOverlay(surface: Surface): HTMLElement | null {
  const words = dropOverlayText(surface);
  if (!words) return null;
  const zone = el("div", "drop drop-over");
  zone.setAttribute("aria-hidden", "true");
  const big = el("div", "big");
  big.append(icon(canAppendSource(surface) ? "plus" : surfaceIcon(surface), { size: "lg" }));
  const title = el("b");
  title.textContent = words.title;
  const desc = el("p");
  desc.textContent = words.body;
  zone.append(big, title, desc);
  return zone;
}

const DROP_TITLE: Record<BuiltinSurface, string> = localized(() => ({
  excel: t("拖入 Excel 表格"),
  word: t("拖入 Word 文档"),
  pdf: t("拖入 PDF 或图片"),
  cad: t("拖入 CAD 图纸"),
}));

/** 空状态的投放区。拖放和光效在后续版本接上，这里先给两个按钮和一句说明。 */
function buildDropZone(surface: Surface, st: SurfaceState): HTMLElement {
  const zone = el("div", "drop");
  const big = el("div", "big");
  big.append(icon(surfaceIcon(surface), { size: "lg" }));
  const title = el("b");
  title.textContent = isExtSurface(surface) ? t("拖入{0}", nounAfterCjk(surfaceFileNoun(surface))) : DROP_TITLE[surface];
  const desc = el("p");
  // 只列支持的格式：能拖文件夹，下面的「选择文件夹」已经说了。
  const extensions = sourceFileFilter(surface, st).extensions.filter((ext) => ext !== "*").map((ext) => `.${ext}`).join(" ");
  desc.textContent = extensions;
  desc.hidden = !extensions;
  const acts = el("div", "acts");
  acts.append(
    createButton({ label: t("选择文件"), icon: "doc-file", variant: "primary", onClick: () => void pickSource(surface, st, false) }),
    createButton({ label: t("选择文件夹"), icon: "folder", onClick: () => void pickSource(surface, st, true) }),
  );
  zone.append(big, title, desc, acts);
  return zone;
}

/** 读取中：统计条的位置放骨架块，列表的位置放两行骨架。 */
function buildScanSkeleton(surface: Surface, st: SurfaceState): HTMLElement[] {
  const sum = el("div", "sum");
  sum.setAttribute("aria-busy", "true");
  for (const stat of computeStats(surface, st)) {
    const cell = el("div", "st");
    const value = el("b");
    value.append(el("span", "sk"));
    const label = el("span");
    label.textContent = stat.label;
    cell.append(value, label);
    sum.append(cell);
  }
  const card = createTaskListPanel({
    title: t("文件"),
    header: (head) => {
      const note = el("span");
      note.textContent = t("正在读取…");
      head.append(note);
    },
  });
  const rows = el("div", "sk-rows");
  rows.append(el("div", "sk"), el("div", "sk"));
  card.append(rows);
  return [sum, card];
}

const PDF_IMAGE_EXTENSIONS = ["png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"];

/**
 * 每个类型页认的扩展名（小写、不带点），与后端 scanner 的 SUPPORTED_*_SUFFIXES 一一对应；
 * 扩展类型取描述符。PDF 页总是带上图片——图片要不要一起翻由页面开关决定，但拖进来的图片
 * 只能交给这一页。「翻译」入口页按它分配拖入的文件。
 */
export function surfaceFileExtensions(surface: Surface): string[] {
  if (surface === "excel") return ["xlsx", "xls"];
  if (surface === "word") return ["docx", "doc"];
  if (surface === "cad") return ["dwg", "dxf"];
  if (isExtSurface(surface)) return (surfaceDescriptor(surface)?.extensions ?? []).map((ext) => ext.toLowerCase());
  return ["pdf", ...PDF_IMAGE_EXTENSIONS];
}

/** 单文件选择时的扩展名过滤。 */
function sourceFileFilter(surface: Surface, st: SurfaceState): { name: string; extensions: string[] } {
  if (surface === "excel") return { name: t("Excel 表格"), extensions: surfaceFileExtensions(surface) };
  if (surface === "word") return { name: t("Word 文档"), extensions: surfaceFileExtensions(surface) };
  if (surface === "cad") return { name: t("CAD 图纸"), extensions: surfaceFileExtensions(surface) };
  if (isExtSurface(surface)) {
    const extensions = surfaceFileExtensions(surface);
    return { name: surfaceFileNoun(surface), extensions: extensions.length ? extensions : ["*"] };
  }
  const images = st.toggles.get("pdfImages") ? PDF_IMAGE_EXTENSIONS : [];
  return { name: images.length ? t("PDF 与图片") : "PDF", extensions: ["pdf", ...images] };
}

/** 取路径的上级目录。 */
function parentDirOf(path: string): string {
  const normalized = path.replace(/[\\/]+$/, "");
  const cut = Math.max(normalized.lastIndexOf("/"), normalized.lastIndexOf("\\"));
  return cut > 0 ? normalized.slice(0, cut) : normalized;
}

/**
 * 打开系统选择框。Tauri 的 dialog 插件把「选目录」和「选文件」做成两个互斥模式
 * （directory:true 时 filters 直接被忽略），所以这里由「选择」菜单或投放区的两个按钮先定模式再调用；
 * 后端 scan 两种路径都支持，单文件走 Path.is_file() 分支；选文件时可以一次挑多个，
 * 后端按每个路径各扫一次再合并成一份清单。
 */
async function pickSource(surface: Surface, st: SurfaceState, directory: boolean): Promise<void> {
  let picked: unknown;
  try {
    picked = directory
      ? await open({ title: t("选择来源文件夹"), directory: true, multiple: false })
      // 选文件不限数量，只限类型：filters 管类型，multiple 让用户一次挑几份。
      : await open({ title: t("选择{0}", surfaceFileNoun(surface)), directory: false, multiple: true, filters: [sourceFileFilter(surface, st)] });
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("选择来源失败。")), error: true });
    return;
  }
  const pickedList = (Array.isArray(picked) ? picked : [picked]).filter(
    (item): item is string => typeof item === "string" && item.trim().length > 0,
  );
  if (!pickedList.length) return;
  await applySourcePaths(surface, pickedList);
}

/**
 * 路径栏回车或点「重新读取」：路径是另一种类型的文件（在 Excel 页贴了 .docx）时交给它自己的
 * 类型页去读，不在这一页报「不支持」；其余照常在这一页读取。
 */
function submitSourcePath(surface: Surface): void {
  const path = normalizeUserPath(stateOf(surface).sourcePath);
  const owner = path ? ownerSurfaceOf(path) : null;
  if (owner && owner !== surface) {
    void dispatchPaths([path]);
    return;
  }
  void runScan(surface);
}

/**
 * 从别处交过来的路径（拖入、「翻译」入口页分配）：等同于填进路径栏后回车。这一页正有任务
 * 在跑时不替换来源，返回 false（前台时提示一句）。前台调用方先 navigate 到这一页再调；
 * background 为真时人不在这一页：照样读取，但不弹「已扫描到」的提示，续译弹窗等人进来再弹。
 */
export async function openSourcePaths(surface: Surface, paths: string[], options: { background?: boolean; append?: boolean } = {}): Promise<boolean> {
  const list = paths.filter((item) => item.trim().length > 0);
  if (!list.length) return false;
  const st = stateOf(surface);
  try {
    await ensureBootstrap();
    // 刚挂载的页面可能还没接管后台正在跑的任务；先接管，再判断能不能换来源。
    await adoptExistingTask(surface, () => true);
  } catch {
    // 初始化失败时页面自己会报错；读到过设置就照常往下走，读取会再报一次具体原因。
  }
  if (!settingsLoaded) return false;
  if (st.task && !st.task.task.terminal) {
    if (!options.background) showToast({ message: t("{0}正在翻译，完成后再放入新的文件。", surfaceLabel(surface)), error: true });
    return false;
  }
  if (batchRedrawing(surface)) {
    if (!options.background) showToast({ message: t("正在批量重新生成，完成或停止后再换文件。"), error: true });
    return false;
  }
  if (options.append && canAppendSource(surface)) {
    await appendSourcePaths(surface, list, options.background);
    return true;
  }
  await applySourcePaths(surface, list, options.background);
  return true;
}

/**
 * 页面上已经有一份还没开始翻译的清单：再拖进来的文件加到这份清单里，不换掉它。
 * 翻译中、读取中、刚翻译完（显示结果）和只剩历史记录时都不算——翻译完再拖入就是新的一批。
 */
export function canAppendSource(surface: Surface): boolean {
  const st = stateOf(surface);
  if (!st.files.length || st.historyOnly || scanBusy.has(surface)) return false;
  if (st.task) return false;
  return !(st.showBanner && st.bannerInfo);
}

/** 拖入时盖在清单上的那层提示要说的话；不能拖入（没有清单、正在翻译）时为 null。 */
export function dropOverlayText(surface: Surface): { title: string; body: string } | null {
  const st = stateOf(surface);
  if (canAppendSource(surface)) {
    return {
      title: t("松手添加到当前列表"),
      body: t("已有的 {0} 个文件（已选 {1} 个）会保留，新拖入的文件追加在后面。", st.files.length, st.selected.size),
    };
  }
  const active = st.task && !st.task.task.terminal;
  if (active || scanBusy.has(surface) || st.historyOnly || !st.files.length) return null;
  return { title: t("松手开始新的一批"), body: t("新拖入的文件会替换当前列表，已完成的译文不受影响。") };
}

function isPathWithin(child: string, parent: string): boolean {
  if (child === parent) return true;
  const base = parent.replace(/[\\/]+$/, "");
  return child.startsWith(`${base}/`) || child.startsWith(`${base}\\`);
}

/**
 * 把新拖入的路径并进当前清单的来源：已经在清单里的（同一个文件，或在已有文件夹里面的）不重复加；
 * 新拖入的是已有来源的上级文件夹时，用它代替被它包住的那几个。来源根（sourcePath）不变，
 * 所以输出位置和续译都照旧；根外的文件由任务启动时各扫一次补进来（task_manager）。
 * 原来没勾的文件重新读取后仍然不勾，新加的默认勾上。
 */
async function appendSourcePaths(surface: Surface, list: string[], background = false): Promise<void> {
  const st = stateOf(surface);
  const existing = (st.sourcePaths.length ? st.sourcePaths : [st.sourcePath]).map(normalizeUserPath).filter(Boolean);
  const incoming = [...new Set(list.map(normalizeUserPath).filter(Boolean))].filter((path) => !existing.some((source) => isPathWithin(path, source)));
  if (!incoming.length) {
    if (!background) showToast({ message: t("拖入的文件已经在列表里了。") });
    return;
  }
  const merged = [...existing.filter((source) => !incoming.some((path) => isPathWithin(source, path))), ...incoming];
  const unchecked = new Set(st.files.map((item) => item.path).filter((path) => !st.selected.has(path)));
  const root = st.sourcePath;
  clearWorkspaceInput(surface);
  st.sourcePath = root;
  st.sourcePaths = merged;
  rerender(surface);
  await runScan(surface, undefined, background, unchecked);
}

// ---------------------------------------------------------------------------
// 拖入混合文件夹：各类型分到各自页面后，每一页上都说一句同一批还有哪几类，点一下切过去。
// ---------------------------------------------------------------------------

interface DispatchBatch {
  /** 分到的每一页 → 这一页拿到的文件数。 */
  counts: Map<Surface, number>;
  /** 分配时交给每一页的来源；这一页之后换了来源，这一页就不再算在这一批里。 */
  sources: Map<Surface, string>;
  /** 拖入的那个文件夹（拖入多个时取共同的上级），卡片标题上写它的名字。 */
  root: string;
  /** 「全部开始」之后：这一批共用的输出文件夹和各页的任务。 */
  outputDir: string;
  taskIds: Map<Surface, string>;
}

let dispatchBatch: DispatchBatch | null = null;

/** drop-dispatch 分完之后登记这一批（只有一类时不登记）；之前那一批的提示一并清掉。 */
export function setDispatchBatch(batch: { surface: Surface; count: number; paths: string[] }[]): void {
  const previous = dispatchBatch;
  dispatchBatch = batch.length > 1
    ? {
        counts: new Map(batch.map((item) => [item.surface, item.count])),
        sources: new Map(batch.map((item) => [item.surface, normalizeUserPath(sourcePathFor(item.paths))])),
        root: normalizeUserPath(sourcePathFor([...new Set(batch.flatMap((item) => item.paths))])),
        outputDir: "",
        taskIds: new Map(),
      }
    : null;
  for (const surface of new Set([...(previous?.counts.keys() ?? []), ...(dispatchBatch?.counts.keys() ?? [])])) rerender(surface);
}

/** 这一页把拖入的文件加进了原有清单（来源根没变）：这一批按这一页现在的来源和文件数算。 */
export function keepInDispatchBatch(surface: Surface): void {
  if (!dispatchBatch?.counts.has(surface)) return;
  const st = stateOf(surface);
  dispatchBatch.sources.set(surface, normalizeUserPath(st.sourcePath));
  dispatchBatch.counts.set(surface, st.files.length);
  for (const member of dispatchBatch.counts.keys()) rerender(member);
}

/** 这一页没接住（正在翻译）：从这一批里拿掉，别的页面不再说它「已放到对应页面」。 */
export function dropFromDispatchBatch(surface: Surface): void {
  if (!dispatchBatch) return;
  dispatchBatch.counts.delete(surface);
  dispatchBatch.sources.delete(surface);
  const rest = [...dispatchBatch.counts.keys()];
  if (rest.length < 2) dispatchBatch = null;
  for (const other of rest) rerender(other);
}

/** 这一批里还算数的页面：来源没被换掉的。 */
function dispatchBatchMembers(): Surface[] {
  if (!dispatchBatch) return [];
  const batch = dispatchBatch;
  return [...batch.counts.keys()].filter((surface) => normalizeUserPath(stateOf(surface).sourcePath) === batch.sources.get(surface));
}

/** 卡片上的「×」和页面提示条上的「×」：这一批不再提示。 */
export function clearDispatchBatch(): void {
  const shown = dispatchBatch ? [...dispatchBatch.counts.keys()] : [];
  dispatchBatch = null;
  for (const member of shown) rerender(member);
}

export interface BatchRow {
  surface: Surface;
  /** 这一页读到的文件数（分配时数的）。 */
  found: number;
  /** 「全部开始」会交出去的文件数；0 表示这一类这次不参与。 */
  count: number;
  phase: "reading" | "ready" | "skip" | "running" | "finished";
  /** 这一行右侧那颗状态的字和颜色。 */
  label: string;
  tone: "ok" | "warn" | "tint" | "mute" | "dgr";
  /** 补一句为什么（不参与的原因、要先处理的事）；没有时为空。 */
  note: string;
  /** 这句话是要人处理的事（橙色），不只是说明。 */
  noteWarn: boolean;
  percent: number;
}

export interface BatchView {
  root: string;
  outputDir: string;
  rows: BatchRow[];
}

/** 「翻译」页本批文件卡片要画的东西；没有混合拖入的一批时为 null。 */
export function dispatchBatchView(): BatchView | null {
  if (!dispatchBatch) return null;
  const batch = dispatchBatch;
  // 已经开始的那几页即使后来换了来源，卡片也照样报它们的结果；没开始的按页面现状算。
  const members = [...batch.counts.keys()].filter((surface) => batch.taskIds.has(surface) || dispatchBatchMembers().includes(surface));
  if (!members.length) return null;
  return { root: batch.root, outputDir: batch.outputDir, rows: members.map((surface) => batchRow(surface, batch)) };
}

/** 这一页这次会交出去的文件：勾选的那些；CAD 没连上转换工具时 DWG 开不了工，先拿掉。 */
function batchSelection(surface: Surface, st: SurfaceState): FileItem[] {
  return st.files.filter((f) => st.selected.has(f.path) && !isRisky(surface, f));
}

function batchRow(surface: Surface, batch: DispatchBatch): BatchRow {
  const st = stateOf(surface);
  const found = batch.counts.get(surface) ?? 0;
  const row: BatchRow = { surface, found, count: 0, phase: "skip", label: "", tone: "mute", note: "", noteWarn: false, percent: 0 };
  const taskId = batch.taskIds.get(surface);
  const local = st.task;
  if (taskId) {
    if (local && local.task.task_id === taskId && !local.task.terminal) {
      const meta = runningStatusMeta(local.task.state);
      return { ...row, phase: "running", label: `${meta.label} ${Math.round(local.percent)}%`, tone: "tint", percent: local.percent };
    }
    if (local && local.task.task_id === taskId && st.bannerInfo) {
      const info = st.bannerInfo;
      return { ...row, phase: "finished", label: info.statusLabel, tone: info.tone === "fail" ? "dgr" : info.tone === "warn" ? "warn" : "ok", percent: 100 };
    }
    return { ...row, phase: "finished", label: t("已开始"), tone: "mute" };
  }
  if (local && !local.task.terminal) return { ...row, label: t("正在翻译"), tone: "warn", note: t("这一类已有任务在进行，本次不包含。") };
  if (scanBusy.has(surface)) return { ...row, phase: "reading", label: t("读取中"), tone: "tint" };
  if (!st.files.length) return { ...row, label: t("未读取到文件"), tone: "mute" };
  if (surface !== "pdf" && st.sourceLang !== "auto" && st.sourceLang === st.targetLang) {
    return { ...row, label: t("需先设置"), tone: "warn", note: t("源语言与目标语言相同，请到这一页重新选择。"), noteWarn: true };
  }
  const selection = batchSelection(surface, st);
  const blocked = st.files.filter((f) => st.selected.has(f.path) && isRisky(surface, f)).length;
  if (!selection.length) {
    if (blocked) return { ...row, label: t("需先设置"), tone: "warn", note: t("{0} 个 DWG 需先连接图纸转换工具。", blocked), noteWarn: true };
    return { ...row, label: t("未勾选文件"), tone: "mute" };
  }
  return {
    ...row,
    phase: "ready",
    count: selection.length,
    label: t("待开始"),
    tone: "tint",
    note: blocked ? t("{0} 个 DWG 需先连接图纸转换工具，本次只翻译 DXF。", blocked) : "",
    noteWarn: blocked > 0,
  };
}

/** 「全部开始」里这一页的请求：和本页「开始翻译」同一份设置（在这一页上选了「接着上次继续」
 *  也照样带上，上次的结果只用来读，新结果写进这一批的输出文件夹）。输出位置由后端统一定，
 *  这一页的自选输出位置不起作用。 */
export function batchStartPayload(surface: Surface): JsonObject {
  const st = stateOf(surface);
  const payload = buildPayload(surface, st);
  payload.selected_paths = batchSelection(surface, st).map((f) => normalizeUserPath(f.path));
  return payload;
}

/** 后端建好了这一批的任务：接到各页上，卡片开始报进度。 */
export function adoptBatchTasks(outputDir: string, tasks: TaskStatus[]): void {
  if (dispatchBatch) {
    dispatchBatch.outputDir = outputDir;
    for (const task of tasks) dispatchBatch.taskIds.set(task.surface as Surface, task.task_id);
  }
  for (const task of tasks) adoptStartedTask(task.surface as Surface, task);
}

/** 这几页的「译文存放」是否都是单独的翻译文件夹——只有这时，「全部开始」才把整批写进同一个新建的
 *  输出文件夹（与后端 TaskManager.start_batch 的 share_batch_output 同一口径）。 */
export function batchOutputModes(surfaces: Surface[]): Set<SurfaceState["outputMode"]> {
  return new Set(surfaces.map((surface) =>
    oneOf(text(outputRecord(surface).output_mode), ["task_folder", "source_folder"] as const, DEFAULT_OUTPUT_MODE)));
}

export function openOutputFolder(path: string): void {
  void openTaskLocalFile(path, true);
}

function buildDispatchNote(surface: Surface): HTMLElement | null {
  const members = dispatchBatchMembers();
  if (!members.includes(surface)) return null;
  const others = members.filter((other) => other !== surface);
  if (!others.length) return null;
  const bar = el("div", "resume-dismiss dispatch-note");
  bar.append(icon("spark", { size: "sm" }));
  const words = el("span");
  const [before, after = ""] = t("同一批文件还有 {0}，已在对应页面读取。", "\u0000").split("\u0000");
  words.append(document.createTextNode(before));
  others.forEach((other, index) => {
    if (index) words.append(document.createTextNode(isChineseLocale() ? "、" : ", "));
    const go = el("button", "resume-link");
    go.type = "button";
    go.textContent = fileNounPhrase(other, dispatchBatch?.counts.get(other) ?? 0);
    go.title = surfacePageTitle(other);
    go.addEventListener("click", () => navigate(other));
    words.append(go);
  });
  words.append(document.createTextNode(after));
  const close = el("button", "resume-link mute");
  close.type = "button";
  close.textContent = "×";
  close.setAttribute("aria-label", t("不再提示"));
  close.addEventListener("click", clearDispatchBatch);
  // 回「翻译」页的本批文件卡片：在那里一键全部开始。
  const back = el("button", "resume-link");
  back.type = "button";
  back.textContent = t("返回本批文件");
  back.addEventListener("click", () => navigate("home"));
  const acts = el("div", "acts");
  acts.append(back, close);
  bar.append(words, acts);
  return bar;
}

/** 多选时任务的来源记第一个的上级目录，单选就是它自己（与 applySourcePaths 一致）。
 * 跨文件夹多选/拖入时其他文件不在它下面：后端开始任务时把它们各扫一次补进来（api/task_manager.py）。 */
export function sourcePathFor(pickedList: string[]): string {
  return pickedList.length > 1 ? parentDirOf(pickedList[0]) : pickedList[0];
}

async function applySourcePaths(surface: Surface, pickedList: string[], background = false): Promise<void> {
  const st = stateOf(surface);
  clearWorkspaceInput(surface);
  // 多选时 sourcePath 记它们共同的上级目录：任务启动要用它重扫，selected_paths 再收窄
  // 回这几个文件；清单和统计仍然只显示选中的这几份（扫描只扫这几个路径）。
  st.sourcePaths = pickedList.length > 1 ? pickedList : [];
  const displayPath = sourcePathFor(pickedList);
  // 先落地到界面（含解锁「扫描」），再去写设置：记住上次目录失败不该把刚选好的路径丢掉。
  st.sourcePath = displayPath;
  rerender(surface);
  // 这一页换了来源，同一批其他页上的分配提示就不该再提它。
  if (dispatchBatch?.counts.has(surface)) for (const other of dispatchBatch.counts.keys()) if (other !== surface) rerender(other);
  try {
    await persistLastSourceFolder(surface, displayPath);
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("已选择来源，但未能记住上次使用的目录。")), error: true });
  }
  // 选完路径就直接读取，不用用户再点一次——手输/粘贴路径的场景不走这个函数，
  // 不受影响。复用 runScan 本身，扫描失败的提示和点按钮时完全一样。
  await runScan(surface, undefined, background);
}

interface StatCell {
  label: string;
  value: string;
  /** 数字标红（既有用法：旧版 .xls 计数）。 */
  warn?: boolean;
  /** 整格变黄（样张 .stat.attn）：这一格里的东西需要用户知道。 */
  attn?: boolean;
  /** 数字压成弱色（样张 .v.dash）：取值为 0 或「—」，没有信息量。 */
  dim?: boolean;
  /** 数字下面的一行小字（样张 .stat .sub）。 */
  sub?: string;
  /** 小字下面的蓝色跳转（缺组件时直达安装页）。 */
  link?: { label: string; onClick: () => void };
}

/** 读取完成后统计条错落浮现一次；之后勾选文件、改开关引起的重绘不再重播。 */
const freshStats = new Set<Surface>();

/** 统计条：每类 4 块（大数字 + 小标签 + 可选小注），右边一句安静的说明。 */
function buildStatsRow(surface: Surface, st: SurfaceState): HTMLElement {
  const stats = computeStats(surface, st);
  const sum = el("div", freshStats.delete(surface) ? "sum stag" : "sum");
  for (const [index, stat] of stats.entries()) {
    const cell = el("div", stat.attn ? "st attn" : "st");
    cell.style.setProperty("--i", String(index));
    const value = el("b", "num");
    value.textContent = !st.historyOnly || index === 0 ? stat.value : "—";
    if (stat.warn) value.classList.add("warn");
    if (stat.dim) value.classList.add("dash");
    const label = el("span");
    label.textContent = stat.label;
    cell.append(value, label);
    if (stat.sub) {
      const sub = el("small");
      sub.textContent = stat.sub;
      cell.append(sub);
    }
    if (stat.link) {
      const go = el("button", "st-link");
      go.type = "button";
      go.textContent = stat.link.label;
      go.addEventListener("click", stat.link.onClick);
      cell.append(go);
    }
    sum.append(cell);
  }
  const quiet = quietNote(surface, st);
  if (quiet) {
    const note = el("div", "qn warn");
    note.style.setProperty("--i", String(stats.length));
    note.append(icon("warn", { size: "sm" }));
    const words = el("span");
    words.textContent = quiet.text;
    note.append(words);
    sum.append(note);
  }
  return sum;
}

/** 统计条右边那句：Excel 有旧版 .xls 时提醒开始时要选转换方式（以前单独占一格），
 *  其余时候不说。 */
function quietNote(surface: Surface, st: SurfaceState): { text: string; warn: true } | null {
  if (surface === "excel") {
    const xls = st.files.filter((f) => isRisky(surface, f)).length;
    if (xls > 0) return { text: t("{0} 个旧版 .xls，开始时选择转换方式", xls), warn: true };
  }
  return null;
}

/** 待开始时的一行提示：读到了多少要翻的内容。 */
function buildReadyNote(surface: Surface, st: SurfaceState): HTMLElement | null {
  if (st.showBanner || st.historyOnly || !st.files.length) return null;
  const files = st.files.filter((f) => st.selected.has(f.path));
  // 还有文件在逐个统计：合计不全，先不报数（清单上方的统计条在说进度）。
  if (surface !== "cad" && files.some(countsPending)) return null;
  let template: string;
  let count: number;
  if (surface === "pdf") {
    count = files.reduce((sum, f) => sum + num(f.page_count), 0);
    template = t("读取完成，{0} 页待翻译。", "\u0000");
  } else if (surface === "excel" || surface === "word" || surface === "cad" || isExtSurface(surface)) {
    if (isExtSurface(surface)) {
      count = files.reduce((sum, f) => sum + num(f.unit_count), 0);
    } else if (surface === "cad") {
      // DWG 开始后才统计文字；一张都没数出来时不报数。
      const counted = files.filter((f) => !cadCountsPending(f) && !isRisky(surface, f));
      if (!counted.length) return null;
      count = counted.reduce((sum, f) => sum + num(f.candidate_count, num(f.text_count)), 0);
    } else {
      // Word 报真正要翻的条数（含表格里的字、不含空段落和纯数字段落）；老的 .doc 转换前数不出来，退回段落数。
      count = files.reduce((sum, f) => sum + num(surface === "excel" ? f.text_cell_count : (f.translatable_count ?? f.paragraph_count)), 0);
    }
    template = t("读取完成，{0} 处待翻译。", "\u0000");
  } else {
    return null;
  }
  if (!files.length || count <= 0) return null;
  return smartLine(template, fmtNum(count));
}

/** .smart：星形图标 + 一句话，占位处的数字加粗。template 里用 \u0000 标出数字的位置。 */
function smartLine(template: string, value: string): HTMLElement {
  const line = el("div", "smart");
  line.append(icon("spark", { size: "sm" }));
  const body = el("div");
  const [before, after = ""] = template.split("\u0000");
  const strong = el("span", "k");
  strong.textContent = value;
  body.append(document.createTextNode(before), strong, document.createTextNode(after));
  line.append(body);
  return line;
}

function computeStats(surface: Surface, st: SurfaceState): StatCell[] {
  const files = st.files;
  // 读取时没数的文件不在合计里，小字说还有几个在统计（数完一个合计就跟着涨）。
  const pendingCount = surface === "cad" ? 0 : files.filter(countsPending).length;
  const pendingSub = pendingCount ? t("另有 {0} 个文件统计中", pendingCount) : undefined;
  if (surface === "excel") {
    const cells = files.reduce((sum, f) => sum + num(f.text_cell_count), 0);
    const sheets = files.reduce((sum, f) => sum + num(f.sheet_count, f.sheets?.length ?? 0), 0);
    // 固定四格；旧版 .xls 的数量放到统计条右边那句说明里（见 quietNote）。
    return [
      { label: t("文件"), value: String(files.length) },
      { label: t("工作表"), value: String(sheets) },
      { label: t("文本单元格"), value: fmtNum(cells), sub: pendingSub },
      outsideCellStat(outsideCellStats(files), st),
    ];
  }
  if (surface === "word") {
    const paragraphs = files.reduce((sum, f) => sum + num(f.paragraph_count), 0);
    const tables = files.reduce((sum, f) => sum + num(f.table_count), 0);
    const doc = files.filter((f) => isRisky(surface, f)).length;
    return [
      { label: t("文件"), value: String(files.length) },
      { label: t("段落"), value: fmtNum(paragraphs), sub: pendingSub },
      { label: t("表格"), value: String(tables) },
      { label: t("旧版 .doc"), value: String(doc), warn: doc > 0 },
    ];
  }
  if (surface === "cad") {
    // 合计只加扫描时数出来的（DXF）；DWG 开始后才统计，另起一行小字说明还有几张没算进来。
    // 没连转换工具的 DWG 开不了工，不算进「开始后统计」；DWG 总数在「需转换的 DWG」那一格。
    const counted = files.filter((f) => !cadCountsPending(f));
    const pending = files.filter((f) => cadCountsPending(f) && !isRisky(surface, f)).length;
    const texts = counted.reduce((sum, f) => sum + num(f.text_count), 0);
    const candidates = counted.reduce((sum, f) => sum + num(f.candidate_count, num(f.text_count)), 0);
    const noneCounted = counted.length === 0;
    // DWG 每次翻译都要经转换工具读写，装好了也一样要转；这一格数的是 DWG 本身，
    // 小字说转换工具的状态。没连上时给一个直达「扩展 → 组件」的蓝色链接。
    const dwg = files.filter((f) => f.format === "dwg").length;
    const converterKnown = Boolean(st.cadCapability);
    const converterReady = cadConverterReady(st);
    const missing = dwg > 0 && converterKnown && !converterReady;
    const pendingNote = pending
      ? noneCounted
        ? t("{0} 张 DWG 开始后统计", pending)
        : t("另有 {0} 张 DWG 开始后统计", pending)
      : undefined;
    return [
      { label: t("文件"), value: String(files.length) },
      { label: t("文字实体"), value: noneCounted ? "—" : fmtNum(texts), dim: noneCounted, sub: pendingNote },
      {
        label: t("待翻译"),
        value: noneCounted ? "—" : fmtNum(candidates),
        dim: noneCounted,
        sub: texts > candidates ? t("不含纯数字、编号和已是目标语言的文字") : undefined,
      },
      {
        label: t("需转换的 DWG"),
        value: String(dwg),
        warn: missing,
        dim: dwg === 0,
        sub: dwg === 0 || !converterKnown ? undefined : converterReady ? t("转换工具已就绪") : t("尚未连接转换工具"),
        link: missing ? { label: t("安装 ↗ 转换工具"), onClick: () => navigate("plugins", { focus: "oda" }) } : undefined,
      },
    ];
  }
  if (isExtSurface(surface)) {
    // 运行时注册的类型只有扫描接口共有的字段：文件数、适配器数出的单元数、大小、跳过项。
    const sizeKb = files.reduce((sum, f) => sum + num(f.size_kb), 0);
    const units = files.reduce((sum, f) => sum + num(f.unit_count), 0);
    return [
      { label: t("文件"), value: String(files.length) },
      { label: t("待翻译"), value: fmtNum(units), dim: units === 0 && !pendingCount, sub: pendingSub },
      { label: t("总大小"), value: formatSizeKb(sizeKb) },
      { label: t("跳过项"), value: String(st.skipped.length), dim: st.skipped.length === 0 },
    ];
  }
  const pages = files.reduce((sum, f) => sum + num(f.page_count), 0);
  const images = files.filter((f) => f.source_type === "image").length;
  // 与 Excel 那格同样的约定：oversizedPageStat 在整批文件都不产出该字段时返回 null，过滤掉即可。
  // 跳过项不占格：文件列表下面那一行「读取时跳过 N 项」已经说了。
  // 「大幅面页」只对整页图像翻译有意义（那里有「跳过 A3 及更大的页面」开关）；按页自动选择先看
  // 内容再看尺寸，大页面照常原位替换，这一格会让人以为它们不翻（maple 2026-10-21）。
  const pdfStats: (StatCell | null)[] = [
    { label: t("文件"), value: String(files.length) },
    { label: t("总页数"), value: String(pages) },
    st.pdfRoute === "auto" ? null : oversizedPageStat(oversizedPageStats(files)),
    { label: t("独立图片"), value: String(images) },
  ];
  return pdfStats.filter((stat): stat is StatCell => stat !== null);
}

function isRisky(surface: Surface, f: FileItem): boolean {
  if (surface === "excel") return f.format === "xls" || Boolean(f.needs_conversion);
  if (surface === "word") return f.format === "doc" || Boolean(f.needs_conversion);
  // DWG 要先经转换工具转成 DXF；转换工具没连上时这些文件开不了工。
  if (surface === "cad") return Boolean(f.needs_conversion) && !cadConverterReady(stateOf("cad"));
  return false;
}

/** CAD：这张图纸的文字数扫描时没数（DWG），开始翻译后由任务统计。老后端不带 counts_pending，按计数是否为 null 判断。 */
function cadCountsPending(f: FileItem): boolean {
  return Boolean(f.counts_pending) || (f.format === "dwg" && f.text_count === null);
}

export function fileLabel(f: FileItem): string {
  return text(f.name, f.relative_path ?? f.path.split("/").pop() ?? f.path);
}

// ---------------------------------------------------------------------------
// Excel「单元格外内容」——嵌入图片里的字、文本框/形状里的字
//
// 图片里的字一律不翻译；文本框和形状里的字始终翻译；批注按「翻译批注」开关决定。
// 不翻的部分写入器逐字节原样保留。本节负责把「哪些没翻」说出来——用户看到「翻译完成」
// 时，默认理解是「整个文件都翻了」，而实际上图片里的字一个都没动，不说清楚就是误导。
//
// 三种状态必须区分开，绝不能合并：
//   数字   —— 扫描阶段数清楚了，例如 6 张图片；
//   null   —— 后端明说「数不出来」。目前只有 .xls：这些部件要先经 Excel COM 转成
//             .xlsx 才看得见，扫描阶段够不着。显示成「0」或「没有图片」是撒谎。
//   字段缺失 —— 这一版后端/这个 surface 根本不产出该字段，按「不适用」处理：不显示，
//             也不计入「未知」，免得在 Word/PDF 或老后端上凭空冒出一片「未知」。
// ---------------------------------------------------------------------------

type MaybeCount = number | "unknown" | "n/a";

function maybeCount(file: FileItem, key: "image_count" | "shape_text_count" | "comment_count" | "oversized_page_count"): MaybeCount {
  if (!hasOwn(file, key)) return "n/a";
  const value = file[key];
  return typeof value === "number" && Number.isFinite(value) ? value : "unknown";
}

interface OutsideCellStats {
  /** 已数清的图片总数（未知的文件不参与求和）。 */
  images: number;
  /** 已数清的含文字文本框/形状总数。 */
  shapes: number;
  /** 已数清的带批注单元格总数。批注文字同样不翻译，原样保留。 */
  comments: number;
  /** 至少有一项数不出来的文件数——对应后端 summary 的 *_unknown_files，不能吞掉。 */
  unknownFiles: number;
  /** 两个字段里至少有一个不是 n/a 的文件数。全批次都是 0，说明这批文件根本不产出这两个
   *  字段（不是「数出来是 0」），outsideCellStat 靠它把「字段缺失」跟「确认为 0」分开，
   *  不能像现在这样合并成同一个分支。 */
  presentFiles: number;
}

function outsideCellStats(files: FileItem[]): OutsideCellStats {
  const stats: OutsideCellStats = { images: 0, shapes: 0, comments: 0, unknownFiles: 0, presentFiles: 0 };
  for (const file of files) {
    // 「统计中」的文件还没数，不是「数不出来」：不算进未知，数完再算。
    if (countsPending(file)) continue;
    const images = maybeCount(file, "image_count");
    const shapes = maybeCount(file, "shape_text_count");
    const comments = maybeCount(file, "comment_count");
    if (typeof images === "number") stats.images += images;
    if (typeof shapes === "number") stats.shapes += shapes;
    if (typeof comments === "number") stats.comments += comments;
    if (images === "unknown" || shapes === "unknown" || comments === "unknown") stats.unknownFiles += 1;
    if (images !== "n/a" || shapes !== "n/a" || comments !== "n/a") stats.presentFiles += 1;
  }
  return stats;
}

/** 只留下按当前开关不会被翻译的那几类：文本框始终翻译，不算进去；开了「翻译批注」
 *  就不再把批注算进去。图片里的字始终不翻。 */
function untranslatedOutside(stats: OutsideCellStats, st: SurfaceState): OutsideCellStats {
  return {
    ...stats,
    shapes: 0,
    comments: st.toggles.get("translateComments") ? 0 : stats.comments,
  };
}

/** 有没有确凿数出来的东西。为 false 时可能是「确认没有」，也可能是「全都没数出来」。 */
function hasKnownOutside(stats: OutsideCellStats): boolean {
  return stats.images > 0 || stats.shapes > 0 || stats.comments > 0;
}

/** 「9 张图片、4 个文本框、3 条批注」；全为 0 时返回空串。 */
function outsideCellPhrase(stats: Pick<OutsideCellStats, "images" | "shapes" | "comments">): string {
  const parts: string[] = [];
  if (stats.images > 0) parts.push(t("{0} 张图片", fmtNum(stats.images)));
  if (stats.shapes > 0) parts.push(t("{0} 个文本框", fmtNum(stats.shapes)));
  if (stats.comments > 0) parts.push(t("{0} 条批注", fmtNum(stats.comments)));
  return parts.join(t("、"));
}

/** 接入点 1 · 扫描统计条里的「图片 / 文本框」格。这一格始终在（Excel 统计条固定五格，
 *  以前字段缺失时整格消失，扫描前后格数在 4 和 5 之间跳）；数不出来就写「—」。 */
function outsideCellStat(stats: OutsideCellStats, st: SurfaceState): StatCell {
  const label = t("图片 / 文本框 / 批注");
  const unknownNote = stats.unknownFiles > 0 ? t("{0} 个 .xls 未统计", stats.unknownFiles) : "";
  const n = (value: number) => fmtNum(value);
  if (hasKnownOutside(stats)) {
    const note = st.toggles.get("translateComments")
      ? t("图片不翻译，原样保留")
      : t("图片和批注不翻译，原样保留");
    return {
      label,
      value: `${n(stats.images)} / ${n(stats.shapes)} / ${n(stats.comments)}`,
      attn: hasKnownOutside(untranslatedOutside(stats, st)),
      sub: unknownNote ? `${note} · ${unknownNote}` : note,
    };
  }
  // 一个都没数出来时不能写「0 / 0 / 0」——那是「确认没有」的说法。留「—」并说明原因。
  if (stats.unknownFiles > 0) {
    return { label, value: "—", dim: true, sub: t("{0} 个 .xls 需转换后才能统计", stats.unknownFiles) };
  }
  // 这几个字段在整批文件上都不存在（不是数出来是 0，例如还没扫描、扫描失败）——不该显示
  // 「0 / 0 / 0」把「不知道」说成「没有」，写「—」。
  if (stats.presentFiles === 0) return { label, value: "—", dim: true };
  // 「0 / 0 / 0」本身已说明没有，不再在下面另起一行写「无」（单独一行显得空，maple 2026-10-25）。
  return { label, value: "0 / 0 / 0", dim: true };
}

// ---------------------------------------------------------------------------
// CAD 专属提示：转换工具状态、从断点继续。样式沿用 Excel「单元格外内容」那条横幅。
// ---------------------------------------------------------------------------

/** 转换工具没连上时的提示。只有 DXF 也照常可翻，所以只在清单里真有 DWG、或还没扫描时出现。 */
function buildCadConverterBanner(st: SurfaceState): HTMLElement | null {
  if (!st.cadCapability || cadConverterReady(st)) return null;
  const blocked = st.files.filter((f) => isRisky("cad", f)).length;
  if (st.files.length && blocked === 0) return null;
  const banner = el("div", "banner warn");
  banner.append(icon("warn", { className: "ico" }));
  const tx = el("div", "tx");
  const title = el("div", "tt");
  title.textContent = blocked
    ? t("有 {0} 个 DWG 图纸需要先连接图纸转换工具", blocked)
    : t("尚未连接图纸转换工具");
  const body = el("div", "bd");
  body.textContent = text(record(st.cadCapability).oda) === "incompatible"
    ? t("检测到的转换工具无法使用。DWG 需要转换工具才能读写；DXF 不受影响，可直接翻译。")
    : t("DWG 需要转换工具才能读写；DXF 不受影响，可直接翻译。连接后请返回此处重新扫描。");
  tx.append(title, body);
  banner.append(tx);
  banner.append(createButton({ label: t("打开组件"), onClick: () => navigate("plugins", { focus: "oda" }) }));
  appearOnce(banner, "cad-converter", banner.textContent ?? "");
  return banner;
}

/** 「从断点继续」已选好时，在清单上方说清这次会接着哪一次的输出继续，并给一个撤销入口。 */
function buildCadResumeNote(st: SurfaceState): HTMLElement | null {
  if (!st.cadResumeDir) return null;
  const banner = el("div", "banner");
  banner.append(icon("folder", { className: "ico" }));
  const tx = el("div", "tx");
  const title = el("div", "tt");
  title.textContent = t("将从上次停止的位置继续");
  const body = el("div", "bd");
  body.textContent = t("已验证的文件直接复用，其余文件重新翻译。上次输出：{0}", st.cadResumeDir);
  tx.append(title, body);
  banner.append(tx);
  banner.append(createButton({
    label: t("改为全部重译"),
    onClick: () => {
      st.cadResumeDir = "";
      rerender("cad");
    },
  }));
  return banner;
}

/** 接入点 2 · 扫描后、任务清单上方的说明横幅。没有可说的就返回 null，不占版面。 */
function buildOutsideCellBanner(st: SurfaceState): HTMLElement | null {
  if (!st.files.length) return null;
  const stats = untranslatedOutside(outsideCellStats(st.files), st);
  const known = hasKnownOutside(stats);
  if (!known && stats.unknownFiles === 0) return null;

  const banner = el("div", "banner warn");
  banner.append(icon("warn", { className: "ico" }));
  const tx = el("div", "tx");
  const title = el("div", "tt");
  title.textContent = known
    ? t("此批文件中有 {0}不会被翻译", outsideCellPhrase(stats))
    : t("有 {0} 个 .xls 文件暂时无法统计图片、文本框和批注", stats.unknownFiles);
  const body = el("div", "bd");
  const reasons: string[] = [];
  if (stats.images > 0) reasons.push(t("图片中的文字需要 OCR，暂不支持。"));
  if (stats.comments > 0) reasons.push(t("「翻译批注」已关闭，批注不处理，需要时可在右侧选项中打开。"));
  body.textContent = known
    ? reasons.join("") + t("这些内容将按原样保留，不会丢失或变形。")
    : t("图片中的文字不翻译，将按原样保留。");
  if (stats.unknownFiles > 0) {
    body.textContent += t("另有 {0} 个 .xls 文件需先转换为 .xlsx 才能统计，其中图片里的文字同样不会被翻译。", stats.unknownFiles);
  }
  tx.append(title, body);
  banner.append(tx);
  banner.append(createButton({ label: t("查看是哪些文件"), onClick: () => showOutsideCellModal(st) }));
  appearOnce(banner, "outside-cell", banner.textContent ?? "");
  return banner;
}

function showOutsideCellModal(st: SurfaceState): void {
  const lines: string[] = [];
  for (const file of st.files) {
    const images = maybeCount(file, "image_count");
    const shapes = maybeCount(file, "shape_text_count");
    const comments = maybeCount(file, "comment_count");
    if (images === "unknown" || shapes === "unknown" || comments === "unknown") {
      lines.push(fileLabel(file) + " — " + t("未知（.xls 需转换后才能统计）"));
      continue;
    }
    const phrase = outsideCellPhrase({
      images: typeof images === "number" ? images : 0,
      shapes: 0,
      comments: typeof comments === "number" && !st.toggles.get("translateComments") ? comments : 0,
    });
    if (phrase) lines.push(`${fileLabel(file)} — ${phrase}`);
  }
  openModal({
    tone: "warn",
    icon: "warn",
    sourceLabel: t("扫描结果 · 单元格外内容"),
    title: t("这些文件里有不参与翻译的内容"),
    body: lines.length ? lines : [t("没有检测到图片或文本框。")],
    actions: [{ label: t("关闭") }],
  });
}

/** 运行时注册的类型：适配器 scan 给的提示（整句，如「3 张图片中的文字未翻译」），和 Excel 的
 *  「N 张图片」同一种标记；按整句翻译成界面语言，认不出的原样显示。没有提示时是一道短横。 */
function buildScanWarningChips(file: FileItem): HTMLElement[] {
  const warnings = Array.isArray(file.warnings) ? file.warnings.filter((item) => typeof item === "string" && item.trim()) : [];
  if (!warnings.length) {
    const dash = el("span", "dash");
    dash.textContent = "—";
    return [dash];
  }
  return warnings.map((warning) => createChip({ label: tx(warning), className: "oob" }));
}

/** 接入点 3 · 任务清单每行的「单元格外内容」标记。 */
function buildOutsideCellChips(file: FileItem): HTMLElement[] {
  const images = maybeCount(file, "image_count");
  const shapes = maybeCount(file, "shape_text_count");
  const comments = maybeCount(file, "comment_count");
  const chips: HTMLElement[] = [];
  if (typeof images === "number" && images > 0) {
    chips.push(createChip({ label: "🖼 " + t("{0} 张图片", fmtNum(images)), className: "oob" }));
  }
  if (typeof shapes === "number" && shapes > 0) {
    chips.push(createChip({ label: "▭ " + t("{0} 个文本框", fmtNum(shapes)), className: "oob" }));
  }
  if (typeof comments === "number" && comments > 0) {
    chips.push(createChip({ label: "💬 " + t("{0} 条批注", fmtNum(comments)), className: "oob" }));
  }
  // 未知和已知可以并存（真出现时两条都要说），所以是追加而不是二选一。
  if (images === "unknown" || shapes === "unknown" || comments === "unknown") {
    chips.push(createChip({ label: "? " + t("未知（.xls 需转换后才能统计）"), className: "oob mut" }));
  }
  if (chips.length) return chips;
  const dash = el("span", "dash");
  dash.textContent = "—";
  return [dash];
}

// ---------------------------------------------------------------------------
// PDF「大幅面页」——两个方向都超过 A4 约 15% 的页面（A3 及以上）
//
// 「跳过 A3 及更大的页面」开着时这些页不送翻译模型，原始矢量内容整页直传到输出 PDF。
// 判定只看纸张尺寸，跟页面内容是不是图纸无关——界面上的措辞一律用尺寸口径，不要写成
// 「图纸」，否则 A3 的宣传册被跳过时用户只会当成程序判错了。
//
// 三态和 Excel 的 image_count 完全同一套规矩，不再重复解释：数字 / null（数不出来，
// 例如加密或结构损坏的 PDF）/ 字段缺失（不适用）。「数不出来」永远不能渲染成 0。
// ---------------------------------------------------------------------------

interface OversizedPageStats {
  /** 已数清的大幅面页总数（数不出来的文件不参与求和）。 */
  pages: number;
  /** 幅面数不出来的文件数——对应后端 summary 的 oversized_page_count_unknown_files。 */
  unknownFiles: number;
  /** 产出了该字段的文件数。为 0 说明这批文件根本不产出（不是「数出来是 0」），整格不渲染。 */
  presentFiles: number;
}

/** 独立图片输入没有「页」的概念，后端给的 oversized_page_count 恒为 null（就是字段默认值，
 *  不是「数不出来」）。不排掉的话每张图片都会被记成一个「幅面未知的文件」。后端 summary
 *  里 pdf_items 那层过滤就是同一件事，两边必须一致。 */
function hasOversizedPageInfo(file: FileItem): boolean {
  return file.source_type !== "image" && hasOwn(file, "oversized_page_count");
}

function oversizedPageStats(files: FileItem[]): OversizedPageStats {
  const stats: OversizedPageStats = { pages: 0, unknownFiles: 0, presentFiles: 0 };
  for (const file of files) {
    if (!hasOversizedPageInfo(file)) continue;
    const count = maybeCount(file, "oversized_page_count");
    if (count === "n/a") continue;
    stats.presentFiles += 1;
    if (count === "unknown") stats.unknownFiles += 1;
    else stats.pages += count;
  }
  return stats;
}

/** 扫描统计条里的「大幅面页」格。字段整批缺失时返回 null，由 computeStats 过滤掉。 */
function oversizedPageStat(stats: OversizedPageStats): StatCell | null {
  if (stats.presentFiles === 0) return null;
  const label = t("大幅面页");
  const unknownNote = stats.unknownFiles > 0 ? t("其中 {0} 个文件无法确认幅面", stats.unknownFiles) : "";
  if (stats.pages > 0) {
    return {
      label,
      value: fmtNum(stats.pages),
      attn: true,
      // 「图纸没翻译、以为程序出错」最直接的原因在这里：直接给出切换到按页自动选择的入口。
      sub: unknownNote || t("这些页面默认原样保留。如需翻译图纸，请把翻译方式改为「按页自动选择」。"),
      link: unknownNote ? undefined : { label: t("改为「按页自动选择」"), onClick: () => void handlePdfRouteChange(stateOf("pdf"), "pdfRoute", "pdf.translation_route", "auto") },
    };
  }
  // 一页都没数出来时不能写 0——那是「确认没有」的说法。
  if (stats.unknownFiles > 0) return { label, value: "—", dim: true, sub: unknownNote };
  return { label, value: "0", dim: true, sub: t("全部为 A4 及以下") };
}

/** 文件表「页数 / 尺寸」列里跟在页数后面的那半句；没什么可说时返回空串。 */
function oversizedPageNote(file: FileItem): { text: string; warn: boolean } | null {
  if (!hasOversizedPageInfo(file)) return null;
  const count = maybeCount(file, "oversized_page_count");
  if (count === "n/a") return null;
  if (count === "unknown") return { text: t("幅面未知"), warn: false };
  if (count <= 0) return null;
  // 「1 页 · 1 页 A3+」读起来像两件事。整份都是大幅面时直接说「整份都是 A3+」，
  // 部分时说「其中 N 页 A3+」，都跟在总页数后面，语义才连得上。
  const pages = num(file.page_count);
  if (pages > 0 && count >= pages) return { text: t("整份都是 A3+"), warn: true };
  return { text: t("其中 {0} 页 A3+", count), warn: true };
}

/** 整份文件都是大幅面页——开着跳过开关选它等于什么都不会翻，扫描阶段就得说。 */
function isAllOversized(file: FileItem): boolean {
  if (!hasOversizedPageInfo(file)) return false;
  const count = maybeCount(file, "oversized_page_count");
  const pages = num(file.page_count);
  return typeof count === "number" && pages > 0 && count >= pages;
}

/** 接入点 4 · 翻译完成后的结果说明所需的数据快照。 */
interface ExcelDoneNotice {
  fileCount: number;
  cellCount: number;
  stats: OutsideCellStats;
  anchorFrozen: number;
}

/**
 * anchor_frozen_count（调行高时被冻结锚点、改成固定尺寸的悬浮图片数）只有一个真实来源：
 * file_results[].anchor_frozen_count（core/task_runner.py 约 1235 行产出，经
 * _sanitize_task_data 后 int 0 也完整保留)。不对不存在的异形 payload 形状（summary/kpi/
 * 结果根/files/results/items）做兜底——分发前不写没有对应真实用户的兼容代码，这些位置
 * 在这个仓库里本来就不产出该字段；真缺失时按 0 处理（那句话不出现),不要猜别的字段名,
 * 免得字段哪天改名时 UI 悄悄挪到别处继续显示旧值、把改名的问题藏起来。
 */
function anchorFrozenTotal(result: JsonObject): number {
  const entries = result.file_results;
  if (!Array.isArray(entries)) return 0;
  return entries.reduce((sum: number, entry) => sum + num(record(entry).anchor_frozen_count), 0);
}

function buildExcelDoneNotice(st: SurfaceState, result: JsonObject): ExcelDoneNotice | null {
  // 只统计真正送去翻译的那些文件；用户取消勾选的不该出现在完成汇总里。
  const files = st.files.filter((f) => st.selected.has(f.path));
  const stats = untranslatedOutside(outsideCellStats(files), st);
  const anchorFrozen = anchorFrozenTotal(result);
  if (!hasKnownOutside(stats) && stats.unknownFiles === 0 && anchorFrozen === 0) return null;
  return {
    fileCount: files.length,
    cellCount: files.reduce((sum, f) => sum + num(f.text_cell_count), 0),
    stats,
    anchorFrozen,
  };
}

function buildExcelDoneCard(notice: ExcelDoneNotice): HTMLElement {
  const box = el("div", "done");
  box.append(icon("warn", { className: "ico" }));
  const tx = el("div");
  const title = el("div", "tt");
  // 「翻译完成 · N 个文件」以前写在这里，和上面那张横幅的标题说的是同一件事。这张卡
  // 只负责一件事：说清哪些内容按设定没有翻译。
  title.textContent = t("按设定未翻译的内容 · 本批 {0} 个文件、{1} 个文本单元格", notice.fileCount, fmtNum(notice.cellCount));
  const body = el("div", "bd");
  const phrase = outsideCellPhrase(notice.stats);
  if (phrase) {
    body.append(document.createTextNode(t("另有 ")));
    const em = el("em");
    em.textContent = phrase;
    body.append(em, document.createTextNode(t("中的文字未翻译，已原样保留。")));
  }
  if (notice.stats.unknownFiles > 0) {
    body.append(document.createTextNode(t("{0} 个 .xls 文件的图片、文本框和批注未能统计，其中图片里的文字同样未翻译。", notice.stats.unknownFiles)));
  }
  if (notice.anchorFrozen > 0) {
    body.append(document.createTextNode(t("{0} 张悬浮图片已固定尺寸，避免行高变化时被拉伸。", fmtNum(notice.anchorFrozen))));
  }
  tx.append(title, body);
  box.append(tx);
  return box;
}

function buildFmtBadge(label: string, warn: boolean): HTMLElement {
  const span = el("span", warn ? "fmt warn" : "fmt");
  span.textContent = label;
  return span;
}

function buildTableCard(surface: Surface, st: SurfaceState): HTMLElement {
  const card = createTaskListPanel({
    title: t("文件"),
    header: (head) => {
      if (!st.files.length) return;
      const countSpan = el("span");
      countSpan.textContent = t("已选 {0} / {1}", st.selected.size, st.files.length);
      const tools = el("div", "tc-tools");
      // 完成后在列表上也给一个「打开输出文件夹」，不用回到结果卡去找。
      if (st.showBanner && st.bannerInfo?.hasOutput) {
        tools.append(createButton({
          label: t("打开输出文件夹"),
          icon: "folder",
          variant: "ghost",
          size: "mini",
          onClick: () => openTaskLocalFile(st.lastOutputPath, true),
        }));
      }
      const selectAll = el("span", "linklike");
      selectAll.textContent = t("全选");
      selectAll.addEventListener("click", () => {
        st.selected = new Set(st.files.map((f) => f.path));
        rerender(surface);
      });
      const selectNone = el("span", "linklike");
      selectNone.textContent = t("全不选");
      selectNone.addEventListener("click", () => {
        st.selected = new Set();
        rerender(surface);
      });
      tools.append(selectAll, selectNone);
      head.append(countSpan, tools);
    },
  });
  if (!st.files.length) {
    // 全部输入都被跳过时，清单是空的但原因是明摆着的——扫描到了文件，只是一个都不能翻。
    // 这时候还说「拖入文件开始」等于把刚发生的事抹掉，人会以为路径选错了反复重扫。
    const allSkipped = st.skipped.length > 0;
    // 只跳过一项（路径写错、文件损坏最常见）时把原因直接写出来，不用再点一次报告。
    const onlySkipped = st.skipped.length === 1 ? st.skipped[0] : null;
    const copy = allSkipped
      ? {
          title: onlySkipped
            ? t("「{0}」未能加入清单", text(onlySkipped.name, text(onlySkipped.relative_path, onlySkipped.path)))
            : t("扫描到的 {0} 项均未能加入清单", st.skipped.length),
          description: onlySkipped
            ? t("{0}。处理后请重新扫描。", tx(redactedText(onlySkipped.reason, t("原因未知")).replace(/[。.]?$/, "")))
            : t("点击下方「查看扫描报告」可查看各项原因；处理后请重新扫描。"),
        }
      : st.bannerInfo?.tone === "fail"
        ? { title: t("上一个任务未能完成"), description: t("失败原因见任务中心的完整报告；也可重新选择来源后重试。") }
        : surfaceBannerEmpty(surface);
    const empty = createEmptyState({ title: copy.title, description: copy.description, icon: surfaceIcon(surface) });
    card.append(empty);
    const skipRow = buildSkipNoticeRow(surface, st);
    if (skipRow) card.append(skipRow);
    return card;
  }

  const countBar = surface === "cad" ? buildCadCountBar(st) : buildSourceCountBar(surface, st);
  if (countBar) card.append(countBar);

  const tableWrap = el("div");
  tableWrap.style.cssText = "flex:1;overflow:auto";
  tableWrap.dataset.keepScroll = "files";
  const table = el("table", "tbl ws-files");
  table.append(buildTableHeadRow(surface));
  const resumeFiles = resumeFileMap(st);
  for (const file of st.files) {
    table.append(buildTableRow(surface, st, file, resumeFiles.get(file.path)));
  }
  tableWrap.append(table);
  card.append(tableWrap);

  const skipRow = buildSkipNoticeRow(surface, st);
  if (skipRow) card.append(skipRow);

  return card;
}

/** 「扫描时跳过 N 项」那一条。清单有内容和一个都没纳入时都要出现，所以单独拿出来。 */
function buildSkipNoticeRow(surface: Surface, st: SurfaceState): HTMLElement | null {
  if (!st.skipped.length) return null;
  const skipRow = el("div", "tc-head");
  skipRow.style.cssText = "border-top:1px solid var(--line);border-bottom:0";
  const warnIcon = icon("warn", { size: "sm" });
  warnIcon.style.color = "var(--warn)";
  const label = el("span");
  const names = st.skipped.slice(0, 2).map((s) => text(s.name, text(s.relative_path, s.path))).filter(Boolean);
  const extra = st.skipped.length > names.length;
  const nameList = names.join(t("、"));
  label.textContent = !names.length
    ? t("扫描时跳过 {0} 项", st.skipped.length)
    : extra
      ? t("扫描时跳过 {0} 项：{1} 等", st.skipped.length, nameList)
      : t("扫描时跳过 {0} 项：{1}", st.skipped.length, nameList);
  const skipTools = el("div", "tc-tools");
  const reportLink = el("span", "linklike");
  reportLink.textContent = t("查看扫描报告");
  reportLink.addEventListener("click", () => showSkipReportModal(surface, st));
  skipTools.append(reportLink);
  skipRow.append(warnIcon, label, skipTools);
  return skipRow;
}

function buildTableHeadRow(surface: Surface): HTMLTableRowElement {
  const row = el("tr");
  const check = el("th");
  check.style.width = "34px";
  row.append(check);
  const th = (label: string, numeric = false) => {
    const cell = el("th");
    if (numeric) cell.className = "num";
    const parts = label.split("\u200b");
    // 可折行的表头每一截各自不断开：Mac 的 WebKit 会把「页数」拆成两行，keep-all 拦不住。
    if (parts.length > 1) parts.forEach((part, index) => {
      if (index) cell.append("\u200b");
      const piece = el("span", "th-piece");
      piece.textContent = part;
      cell.append(piece);
    });
    else cell.textContent = label;
    return cell;
  };
  if (surface === "excel") {
    // 「​」是窄窗口下表头唯一允许折行的位置（workspace.css 的 .ws-files th 用 keep-all）。
    row.append(th(t("文件")), th(t("格式")), th(t("工作表"), true), th(t("文本​单元格"), true), th(t("单元格外​内容")), th(t("状态")));
  } else if (surface === "word") {
    row.append(th(t("文件")), th(t("格式")), th(t("段落"), true), th(t("表格"), true), th(t("状态")));
  } else if (surface === "cad") {
    row.append(th(t("文件")), th(t("格式")), th(t("文字实体"), true), th(t("待翻译"), true), th(t("状态")));
  } else if (isExtSurface(surface)) {
    row.append(th(t("文件")), th(t("格式")), th(t("待翻译"), true), th(t("提示")), th(t("状态")));
  } else {
    row.append(th(t("文件")), th(t("类型")), th(t("大小")), th(t("页数 / ​尺寸")), th(t("状态")));
  }
  return row;
}

function buildTableRow(surface: Surface, st: SurfaceState, file: FileItem, resume?: ResumeFileInfo): HTMLTableRowElement {
  const row = el("tr");
  const checkCell = el("td");
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.className = "ck";
  checkbox.checked = st.selected.has(file.path);
  checkbox.addEventListener("change", () => {
    if (checkbox.checked) st.selected.add(file.path);
    else st.selected.delete(file.path);
    rerender(surface);
  });
  checkCell.append(checkbox);
  row.append(checkCell);

  // Word：扫描时就标出「这个文件有几处未接受的修订」，挂在文件名右边（样张①）。
  // 没有修订的文件什么都不显示——每个文件都挂一句「无修订」，真正要注意的那一行反而
  // 找不出来了。老后端不产出 tracked_change_count，缺失按 0 处理。
  const revisionCount = surface === "word" && !st.historyOnly ? num(file.tracked_change_count) : 0;
  if (revisionCount > 0) {
    const nameCell = el("td", "fname");
    const nameLine = el("div", "fname-line");
    const nameText = el("span", FIT_CLIP);
    nameText.textContent = fileLabel(file);
    nameText.title = file.relative_path || fileLabel(file);
    nameLine.append(nameText);
    nameLine.append(createChip({ label: t("有 {0} 处未接受的修订", fmtNum(revisionCount)), tone: "warn" }));
    nameCell.append(nameLine);
    row.append(nameCell);
  } else {
    // 文件名单行显示、放不下就省略号，悬停看全名——窄窗口下以前折成两行，整行被撑高。
    const nameCell = el("td", `fname ${FIT_CLIP}`);
    nameCell.textContent = fileLabel(file);
    nameCell.title = file.relative_path || fileLabel(file);
    row.append(nameCell);
  }

  if (surface === "cad") {
    const fmtCell = el("td");
    fmtCell.append(buildFmtBadge((file.format ?? "").toUpperCase(), isRisky(surface, file)));
    // 没连转换工具的 DWG 读不出内容，计数是 0 不代表图纸里没字——写「—」，不写 0。
    const unreadable = st.historyOnly || isRisky(surface, file);
    // DWG 扫描时不转换，文字数在开始翻译后由任务统计（运行日志里有每张图纸的转换用时）。
    const pending = !unreadable && cadCountsPending(file);
    const textCell = el("td", pending ? "num pending" : "num");
    const candidateCell = el("td", pending ? "num pending" : "num");
    if (pending) {
      textCell.textContent = t("开始后统计");
      candidateCell.textContent = t("开始后统计");
      textCell.title = t("DWG 图纸在开始翻译后转换并统计文字");
      candidateCell.title = textCell.title;
    } else {
      textCell.textContent = unreadable ? "—" : fmtNum(num(file.text_count));
      candidateCell.textContent = unreadable ? "—" : fmtNum(num(file.candidate_count, num(file.text_count)));
    }
    row.append(fmtCell, textCell, candidateCell);
  } else if (surface === "excel" || surface === "word") {
    const fmtCell = el("td");
    fmtCell.append(buildFmtBadge((file.format ?? "").toUpperCase(), isRisky(surface, file)));
    row.append(fmtCell);
    // 读取时没数的文件（大文件、文件太多）：计数格写「统计中…」，逐个统计数完再填上。
    const pending = !st.historyOnly && countsPending(file);
    const numCell1 = el("td", pending ? "num pending" : "num");
    numCell1.textContent = st.historyOnly ? "—" : pending ? pendingCountText(surface) : surface === "excel" ? String(num(file.sheet_count, file.sheets?.length ?? 0)) : String(num(file.paragraph_count));
    const numCell2 = el("td", pending ? "num pending" : "num");
    numCell2.textContent = st.historyOnly ? "—" : pending ? pendingCountText(surface) : surface === "excel" ? fmtNum(num(file.text_cell_count)) : String(num(file.table_count));
    row.append(numCell1, numCell2);
    if (surface === "excel") {
      const outsideCell = el("td");
      if (!pending) for (const chip of buildOutsideCellChips(file)) outsideCell.append(chip);
      row.append(outsideCell);
    }
  } else if (isExtSurface(surface)) {
    const fmtCell = el("td");
    fmtCell.append(buildFmtBadge((file.format ?? "").toUpperCase(), false));
    const pending = !st.historyOnly && countsPending(file);
    const unitCell = el("td", pending ? "num pending" : "num");
    unitCell.textContent = pending ? pendingCountText(surface) : st.historyOnly || typeof file.unit_count !== "number" ? "—" : fmtNum(file.unit_count);
    const noteCell = el("td");
    const notes = el("div", "scan-notes");
    for (const chip of buildScanWarningChips(file)) notes.append(chip);
    noteCell.append(notes);
    row.append(fmtCell, unitCell, noteCell);
  } else {
    const typeCell = el("td");
    typeCell.append(buildFmtBadge((file.format ?? file.source_type ?? "").toUpperCase(), false));
    row.append(typeCell);
    const sizeCell = el("td");
    sizeCell.textContent = st.historyOnly ? "—" : formatSizeKb(file.size_kb);
    row.append(sizeCell);
    const dimCell = el("td");
    if (file.source_type === "image") {
      dimCell.textContent = "—";
    } else {
      dimCell.append(document.createTextNode(file.page_count === undefined && st.historyOnly ? "—" : t("{0} 页", num(file.page_count))));
      // 同上：「其中 N 页 A3+」「整份都是 A3+」只在整页图像翻译下提示。
      const note = st.pdfRoute === "auto" ? null : oversizedPageNote(file);
      if (note) {
        dimCell.append(document.createTextNode(" · "));
        const span = el("span");
        span.style.color = note.warn ? "var(--warn)" : "var(--ink-3)";
        if (note.warn) span.style.fontWeight = "var(--fw-600)";
        span.textContent = note.text;
        dimCell.append(span);
      }
    }
    row.append(dimCell);
  }

  const statusCell = el("td", "fstatus");
  const liveProgress = file.file_id ? st.task?.fileProgress.get(file.file_id) : undefined;
  const outcome = (file.file_id ? st.fileOutcomes.get(file.file_id) : undefined) ?? st.fileOutcomes.get(fileOutcomeKey(fileLabel(file)));
  if (!st.selected.has(file.path)) {
    statusCell.append(createChip({ label: t("未勾选"), tone: "mute" }));
  } else if (liveProgress) {
    statusCell.append(createChip({ label: fileProgressLabel(liveProgress, st.task?.task.state), tone: fileProgressTone(liveProgress, st.task?.task.state) }));
  } else if (outcome) {
    // 跑过之后这一列说的是结果，不再说开跑前的预判——那时候的「需先转换」已经成了旧闻。
    const chip = createChip({
      label: outcome.label,
      tone: outcome.tone ?? (outcome.produced ? "ok" : "dgr"),
      icon: outcome.produced && !outcome.tone ? undefined : "warn",
    });
    if (outcome.detail) chip.title = outcome.detail;
    statusCell.append(chip);
  } else if (resume) {
    // 选了「接着上次继续」之后，这一列说的是「这份文件本次会怎么处理」，比开跑前的
    // 格式预判更贴近用户此刻要确认的事。
    statusCell.append(resumeChip(surface, resume));
  } else if (isRisky(surface, file)) {
    statusCell.append(createChip({ label: surface === "cad" ? t("需连接转换工具") : t("需先转换"), tone: "warn", icon: "warn" }));
  } else if (surface === "pdf" && st.pdfRoute !== "auto" && isAllOversized(file)) {
    // 不看开关状态：开关在右栏，用户可能来回切，而「这份文件整份都是大幅面」是文件本身的
    // 事实。开着跳过时它一页都不会翻，提前说出来比跑完再发现强。
    statusCell.append(createChip({ label: t("整份均为大幅面"), tone: "warn", icon: "warn" }));
  } else {
    // 这一列以前对「一切正常、等着开跑」的文件是空白的，看上去像信息没加载出来。
    statusCell.append(createChip({ label: t("未开始"), tone: "mute" }));
  }
  row.append(statusCell);
  return row;
}

function showSkipReportModal(surface: Surface, st: SurfaceState): void {
  const body: (string | HTMLElement)[] = st.skipped.length
    ? st.skipped.map((s) => text(s.name, text(s.relative_path, s.path)) + " — " + tx(redactedText(s.reason, t("原因未知"))))
    : [t("没有被跳过的项目。")];
  openModal({
    tone: "warn",
    icon: "warn",
    title: t("扫描报告 · {0}", surfaceLabel(surface)),
    body,
    actions: [{ label: t("关闭") }],
  });
}

// ---------------------------------------------------------------------------
// 左栏 · 运行中：进度卡 / 恢复卡（聚合数据，PDF 见下方数据缺口说明）/ 日志+逐文件卡
// ---------------------------------------------------------------------------

function buildRunBox(surface: Surface, local: LocalTask, compact: boolean): HTMLElement {
  let note: string | undefined;
  if (local.streamState === "reconnecting") {
    note = t("与后台服务的连接暂时中断，正在自动重新连接；已有进度不会丢失，也不会重复处理。");
  } else {
    const silence = silenceSeconds(local);
    const waiting = !local.task.terminal
      && local.task.state !== "paused"
      && local.task.state !== "pausing"
      && silence >= SILENCE_NOTICE_SECONDS;
    // 安全停止时不再发新请求，安静的这段多半是在写文件，只说「等接口」会误导。
    // 进了「生成文件」阶段也一样：页都翻完了，再说「此批内容已发送至模型」就是旧闻
    // （PDF 已生成 322 / 322 页、正在装配输出文件时，这句还挂着）。
    if (waiting) {
      const writing = local.stageName === DEFAULT_STAGE_LAST;
      note = local.task.state === "stopping"
        ? t("已等待 {0} 秒：正在收尾，待进行中的请求返回后将已翻译的内容写入文件。大文档耗时较长，程序仍在正常运行。", silence)
        : writing
          ? t("已等待 {0} 秒：正在生成输出文件，大文件耗时较长，程序仍在正常运行。", silence)
          : t("已等待 {0} 秒：此批内容已发送至模型，正在等待返回译文，程序仍在正常运行。", silence);
    }
  }
  return createTaskRunBox({
    compact,
    steps: pipelineSteps(surface, local),
    stage: local.stageName,
    phase: redactedText(local.phaseName, ""),
    percent: local.percent,
    state: local.task.state,
    monitor: buildMonChips(surface, local),
    note,
  });
}

/** 进度下面的面板：「文件」和「运行日志」两个页签，和 PDF 的逐页面板同一个样子。 */
function buildRunPanel(surface: Surface, st: SurfaceState, local: LocalTask): HTMLElement {
  const card = markMorphBoundary(el("div", "card pdf-run run-files"));
  const tabs = el("div", "pdf-run-tabs");
  const rows = runFileRows(local);
  tabs.append(createSegmented({
    options: [{ value: "files", label: [t("文件"), rows.length].join(" ") }, { value: "log", label: t("运行日志") }],
    value: st.runTab,
    ariaLabel: t("文件"),
    motionKey: "run-tab",
    tabs: true,
    onChange: (value) => {
      st.runTab = value === "log" ? "log" : "files";
      rerender(surface);
    },
  }));
  if (st.runTab === "log") {
    const body = el("div", "log-body");
    body.append(buildLogLines(local));
    card.append(tabs, body);
  } else {
    card.append(tabs, buildRunFiles(local, rows));
  }
  return card;
}

/** 没收到事件的阶段先按后端的固定叫法占位（task_runner / word_task_runner / pdf_image_translation
 *  的 phase_name），收到了就用事件里的真名。中间几段没有固定叫法，收到了才出现。 */
const DEFAULT_STAGE_FIRST = "读取文件"; // i18n-ignore 后端原文阶段名，显示时走 tx()
const DEFAULT_STAGE_SECOND = "翻译"; // i18n-ignore 后端原文阶段名
const DEFAULT_STAGE_LAST = "生成文件"; // i18n-ignore 后端原文阶段名
const DEFAULT_STAGE_EXCEL_ROW_HEIGHT = "调整行高"; // i18n-ignore 后端原文阶段名（Excel 开了调整行高时的第 3 段）

/** 流水线的步骤：任务事件里的真实阶段（phase_index / phase_total），相邻同名的并成一步
 *  （PDF 的第 3、4 段都叫「生成文件」）。没有阶段数的任务（CAD、扩展类型）不画流水线。 */
function pipelineSteps(surface: Surface, local: LocalTask): TaskPipeStep[] | undefined {
  const total = local.phaseTotal;
  const current = local.phaseIndex;
  if (total < 2 || current < 1) return undefined;
  const groups: Array<{ name: string; first: number; last: number }> = [];
  for (let index = 1; index <= total; index += 1) {
    const name = local.stageNames.get(index)
      ?? (index === 1 ? DEFAULT_STAGE_FIRST
        : index === total ? DEFAULT_STAGE_LAST
          : index === 2 ? DEFAULT_STAGE_SECOND
            : surface === "excel" && total === 4 && index === 3 ? DEFAULT_STAGE_EXCEL_ROW_HEIGHT : "");
    if (!name) continue;
    const last = groups[groups.length - 1];
    if (last && last.name === name) last.last = index;
    else groups.push({ name, first: index, last: index });
  }
  return groups.map((group) => ({
    label: tx(group.name),
    state: current > group.last ? "done" : current >= group.first ? "now" : "todo",
  }));
}

function buildMonChips(surface: Surface, local: LocalTask): HTMLElement[] {
  const chip = (label: string, tone: ChipTone) => createChip({ label, tone });
  // 计数为 0 的临时状态不占位：一排「重试中 0 · 已恢复 0 · 未恢复 0」既说明不了
  // 任何事，又让人以为程序正在做这三件事。只有真的发生过才出现。
  const chipIfAny = (chips: HTMLElement[], value: number, label: string, tone: ChipTone) => {
    if (value > 0) chips.push(chip(label, tone));
  };
  if (surface === "word" && local.wordRecovery) {
    const r = local.wordRecovery;
    const chips: HTMLElement[] = [];
    chipIfAny(chips, num(r.retry_round), t("第 {0} 轮重译", num(r.retry_round)), "tint");
    chipIfAny(chips, num(r.semantic_processing_count), t("复查中 {0}", num(r.semantic_processing_count)), "tint");
    chipIfAny(chips, num(r.semantic_accepted_count), t("复查后采用 {0}", num(r.semantic_accepted_count)), "ok");
    const unresolved = num(r.retry_unresolved_count, num(r.unresolved_count));
    chipIfAny(chips, unresolved, t("仍未完成 {0}", unresolved), "warn");
    return chips;
  }
  if (surface === "pdf" && local.pdfPageRecovery) {
    const r = local.pdfPageRecovery;
    const chips: HTMLElement[] = [];
    // completed_pages 是「跑完的页」，占位页（生成失败后塞回原页）也算在里面。
    // 直接拿它当「已生成」会把失败页说成生成成功，所以先扣掉占位页，失败数另开一格。
    // 大幅面页同理：跳过翻译、原样保留，也算「跑完」，但不是「已生成」。
    const failed = num(r.placeholder_page_count);
    const skipped = num(r.skipped_oversize_page_count);
    const generated = Math.max(0, num(r.completed_pages) - failed - skipped);
    const toGenerate = Math.max(0, num(r.total_pages) - skipped);
    if (hasOwn(r, "completed_pages")) chips.push(chip(t("已生成 {0} / {1} 页", generated, toGenerate), "ok"));
    chipIfAny(chips, skipped, t("原样保留 {0} 页", skipped), "mute");
    chipIfAny(chips, failed, t("生成失败 {0} 页", failed), "dgr");
    chipIfAny(chips, num(r.retrying_page_count), t("重试中 {0}", num(r.retrying_page_count)), "warn");
    chipIfAny(chips, num(r.recovered_page_count), t("已恢复 {0}", num(r.recovered_page_count)), "mute");
    return chips;
  }
  return [];
}

function buildWordRecoveryCard(local: LocalTask): HTMLElement | null {
  const r = local.wordRecovery;
  if (!r || !Object.keys(r).length) return null;
  const card = el("div", "card");
  card.style.padding = "13px 16px";
  const head = el("div", "tc-head");
  head.style.cssText = "padding:0 0 8px;border:0";
  const b = el("b");
  b.textContent = t("自动重译与复查");
  head.append(b);
  card.append(head);
  const note = el("p", "ws-note");
  // ws-note 默认居中（给空态用的），这张卡和其他卡片一样左对齐。
  note.style.textAlign = "left";
  note.textContent = t("译文为空、明显不完整或未通过质量检查的段落将自动重译；重译后仍存疑、经模型复查后才采用的译文不会写入记忆库。");
  card.append(note);
  return card;
}

// ---------------------------------------------------------------------------
// 运行卡片文件列表上的「这个文件到底跳过了什么」标签
//
// 两个功能都在悄悄地少翻内容，用户看到「已完成」时默认理解是「整个文件都翻了」。跳了
// 多少必须逐文件说出来，而且失败要跟成功长得不一样——「开了保护但没找到正文起点」和
// 「开了保护跳过了 23 段」都表现为「已完成」，含义却相反。
//
// 不按 surface 分支，改看 payload 里有没有对应字段：Word 的条目带 front_matter，PDF 的
// 带 skipped_oversize_page_count。字段哪天没了标签自己消失，不会显示旧值。
// ---------------------------------------------------------------------------

/** file_results 里对应某个源文件的那一条。Word 给 source_path（全路径），PDF 只给 name。 */
function fileResultFor(result: JsonObject, path: string): JsonObject | null {
  const entries = result.file_results;
  if (!Array.isArray(entries)) return null;
  const base = path.split("/").pop() ?? path;
  for (const entry of entries) {
    const item = record(entry);
    if (text(item.source_path) === path || text(item.name) === base) return item;
  }
  return null;
}

/** file_results 上某个数值字段的合计。字段不存在的条目按 0 计——不猜别的字段名。 */
/** 终态结果里的逐文件行。正常完成走 `file_results`，中止和失败走 `files`——这是终态
 *  契约的键名（core/task_runner.py 的 StoppedMsg / ErrorMsg 都只给 `files`）。只认前者
 *  的话，一个中途停下来的任务在清单和小结里都看不出哪几个文件已经写出来、有几页是占位。 */
function terminalFileResults(result: JsonObject): JsonObject[] {
  for (const key of ["file_results", "files"]) {
    const entries = result[key];
    if (Array.isArray(entries) && entries.length) return entries.map(record);
  }
  return [];
}

/** 逐文件行上某个数值字段的合计，只算真的写出了文档的文件。页级小结说的是「打开输出能看到什么」：一个整份都失败的
 *  文件根本没有输出 PDF，它那几页占位图只作为失败素材留在报告里。把它们也算进「N 页已放失败
 *  占位页」，用户按这个数去输出目录里数，永远差几页——这一句本来就是为了让数字对得上才改的。
 *  没生成的文件另有「N 个文件没能生成」那一句交代，逐文件那一行还写着失败原因。 */
function producedFileResultTotal(result: JsonObject, key: string): number {
  return terminalFileResults(result)
    .filter((entry) => fileResultProduced(entry))
    .reduce((sum: number, entry) => sum + num(entry[key]), 0);
}

/** 所有文件实际被「保护封面和目录」跳过的段落合计；没找到正文起点的文件本来就是 0。
 *  同样只算写出了文档的文件——没生成的文件里「保护了几段」没有任何意义。 */
function frontMatterTotal(result: JsonObject): number {
  const entries = terminalFileResults(result).filter((entry) => fileResultProduced(entry));
  return entries.reduce((sum: number, entry) => {
    const fm = record(entry.front_matter);
    return fm.requested && fm.found ? sum + num(fm.protected_paragraph_count) : sum;
  }, 0);
}

function buildFileSkipChips(result: JsonObject, path: string): HTMLElement[] {
  const item = fileResultFor(result, path);
  if (!item) return [];
  const chips: HTMLElement[] = [];

  const frontMatter = record(item.front_matter);
  if (frontMatter.requested) {
    if (frontMatter.found) {
      chips.push(createChip({ label: t("跳过开头 {0} 段", num(frontMatter.protected_paragraph_count)), tone: "tint" }));
    } else {
      // 一段都没保护，全文照常翻译了。这不是错误，但和用户开这个开关的预期不符，必须显眼。
      chips.push(createChip({ label: t("未识别到正文起点"), tone: "warn", icon: "warn" }));
    }
  }

  const oversized = num(item.skipped_oversize_page_count);
  // 按设置原样保留的页：大幅面开了跳过开关，或图纸、扫描页选了原样保留，不一定是 A3+（反馈 #34）。
  if (oversized > 0) chips.push(createChip({ label: t("原样保留 {0} 页", oversized), tone: "tint" }));

  // Word 保留自动编号（core/word_numbering.py）：双语里出现第 5 级及以下时，译文那几级的
  // 号是写死的文字，以后改原文不会跟着变——只在真出现时提醒，整句放在悬停提示里。
  const numbering = record(item.numbering);
  if (text(numbering.notice)) {
    const chip = createChip({ label: t("第 5 级及以下的译文编号是文字"), tone: "warn", icon: "warn" });
    chip.title = t("本文档有超过 4 级的编号，第 5 级及以下的译文编号已写成文字，原文增删条款后不会自动更新，需要手动改。");
    chips.push(chip);
  }

  // Word 修订的处理结果（状态⑤）：跑完之后这一行要说清这份文件当时是跳过还是连修订
  // 一起翻的——运行日志会滚走，任务记录里留一句才查得到。
  const revisions = record(item.revisions);
  const revisionCount = num(revisions.count);
  if (revisionCount > 0) {
    const translated = text(revisions.mode) === "translate";
    chips.push(createChip({
      label: translated
        ? t("翻译了 {0} 处修订（保留修订标记）", fmtNum(revisionCount))
        : t("跳过了 {0} 处修订（保持原文）", fmtNum(revisionCount)),
      tone: translated ? "tint" : "mute",
    }));
  }

  return chips;
}

// 界面上只需要滚动查看，不需要把整条历史都塞进 DOM——200 条封顶，够回溯最近的操作，
// 完整记录另外随诊断归档，不靠这里兜底。
const LOG_VIEW_LIMIT = 200;

/** 日志行号发号器（模块级、跨 surface 共用，只要不重号就够用）。 */
let nextLogSeq = 1;

/** 运行日志的内容：日志行 + 每个文件一行状态。放在折叠块里，或 PDF 逐页面板的标签里。 */
function buildLogLines(local: LocalTask): HTMLElement {
  return createTaskLogLines({
    entries: local.logs.map((entry) => ({ seq: entry.seq, time: entry.time, message: entry.message, level: entry.level })),
    limit: LOG_VIEW_LIMIT,
  });
}

/** 这次任务的文件和各自的进度；还没有进度时先列出选中的文件。 */
function runFileRows(local: LocalTask) {
  const rows = [...local.fileProgress.values()];
  if (!rows.length) {
    const state = stateOf(local.task.surface as Surface);
    for (const file of state.files) {
      if (!state.selected.has(file.path) || !file.file_id) continue;
      rows.push({ file_id: file.file_id, name: file.name ?? file.path.split(/[\\/]/).pop() ?? file.path, relative_path: file.relative_path ?? "", state: "waiting", phase: "", completed: 0, total: 0, result: {}, revision: 0 });
    }
  }
  return rows;
}

/** 文件很多时这一块自己滚，不把整页撑长。 */
function buildRunFiles(local: LocalTask, rows: ReturnType<typeof runFileRows>): HTMLElement {
  const fileList = el("div", "log-files");
  fileList.dataset.keepScroll = "log-files";
  const result = record(local.task.result);
  for (const progress of rows) {
    const row = el("div", "filerow");
    row.append(createChip({ label: fileProgressLabel(progress, local.task.state), tone: fileProgressTone(progress, local.task.state) }));
    const nm = el("span", `nm ${FIT_CLIP}`);
    nm.textContent = progress.name || progress.relative_path;
    // 名字太长时单行省略，鼠标停上去看全名（带相对路径，同名文件分得清）。
    nm.title = progress.relative_path || progress.name;
    row.append(nm);
    for (const chip of buildFileSkipChips(result, progress.relative_path || progress.name)) row.append(chip);
    fileList.append(row);
  }
  return fileList;
}

/** PDF 逐页面板里的「运行日志」页签：日志下面带着文件清单。 */
function buildLogBody(local: LocalTask): HTMLElement {
  const body = el("div", "log-body");
  body.append(buildLogLines(local));
  const rows = runFileRows(local);
  if (rows.length) body.append(buildRunFiles(local, rows));
  return body;
}

// ---------------------------------------------------------------------------
// 右栏
// ---------------------------------------------------------------------------

export const ADD_CUSTOM_LANGUAGE_CODE = "+";
const LANG_RECENT_STORAGE_PREFIX = "xl.lang-recent.";

function safeLocalizedLanguageOptions(options: LanguageOption[]): LanguageOption[] {
  return typeof localizedLanguageOptions === "function" ? localizedLanguageOptions(options) : options;
}

/** 从「最近使用」缓存里摘掉「+ 添加自定义语言…」占位代码，避免它出现在最近使用分组里。 */
function clearRecentLangEntry(recentKey: string, code: string): void {
  try {
    const raw = window.localStorage.getItem(LANG_RECENT_STORAGE_PREFIX + recentKey);
    if (!raw) return;
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return;
    const filtered = parsed.filter((item) => item !== code);
    window.localStorage.setItem(LANG_RECENT_STORAGE_PREFIX + recentKey, JSON.stringify(filtered));
  } catch {
    // 隐私模式或受限存储忽略。
  }
}

/** 目标语言下拉选项末尾附加「+ 添加自定义语言…」快捷项，用在哪儿就在哪儿建。 */
export function targetLanguageOptionsWithAdd(options: LanguageOption[]): LanguageOption[] {
  return [
    ...safeLocalizedLanguageOptions(options),
    {
      code: ADD_CUSTOM_LANGUAGE_CODE,
      display_name: t("+ 添加自定义语言…"),
      aliases: ["+", "add", "custom", "自定义", "添加", "personnalisé"], // i18n-ignore 供中英法关键词搜索
      builtin: true,
    },
  ];
}

function openAddCustomLanguageModal(surface: Surface, st: SurfaceState): void {
  const nameInput = el("input") as HTMLInputElement;
  nameInput.type = "text";
  nameInput.placeholder = t("例如 越南语");
  const nameField = createField(t("显示名称"), nameInput);

  const descArea = el("textarea", "domain-prompt") as HTMLTextAreaElement;
  descArea.rows = 3;
  const descField = createField(t("语言说明"), descArea);

  const body = el("div");
  body.style.display = "flex";
  body.style.flexDirection = "column";
  body.style.gap = "8px";
  body.append(nameField, descField);

  let handle: ModalHandle;
  handle = openModal({
    tone: "tint",
    icon: "book",
    sourceLabel: t("{0} · 目标语言", surfaceLabel(surface)),
    title: t("新增自定义目标语言"),
    body: [t("自定义语言只能作为目标语言使用；创建后将自动选为当前目标语言。"), body],
    actions: [
      { label: t("取消") },
      {
        label: t("保存"),
        variant: "primary",
        keepOpen: true,
        onClick: async () => {
          const name = nameInput.value.trim();
          if (!name) {
            showToast({ message: t("请输入自定义语言名称。"), error: true });
            return;
          }
          try {
            const c = await getClient();
            const created = await c.request<JsonObject>("/api/languages/custom", {
              method: "POST",
              body: JSON.stringify({ name, description: descArea.value.trim() }),
            });
            resetBootstrap();
            await ensureBootstrap();
            const newCode = text(created.code);
            if (newCode) {
              st.targetLang = newCode;
              await persistSettings(
                isExtSurface(surface)
                  ? extSettingsPatch(surface, "target_lang", newCode)
                  : surface === "pdf"
                    ? nestedPatch("pdf.target_lang", newCode)
                    : { [`${surface}_target_lang`]: newCode },
              );
            }
            handle.close();
            rerender(surface);
            showToast({ message: t("自定义目标语言已添加。") });
          } catch (error) {
            showToast({ message: redactedText((error as Error)?.message, t("新增自定义目标语言失败。")), error: true });
          }
        },
      },
    ],
  });
}

function buildSourceLanguageField(surface: Exclude<Surface, "pdf">, st: SurfaceState, active: boolean): HTMLElement {
  // /api/languages 的 source_options 头一项本来就是「自动识别」，只有后端没给时才补。
  const sourceLangOptions: LanguageOption[] = languageOptions.source.some((o) => o.code === "auto")
    ? languageOptions.source
    : [{ code: "auto", display_name: t("自动识别"), aliases: ["auto", "自动识别", "自动检测", t("自动识别")] }, ...languageOptions.source]; // i18n-ignore 中文别名供搜索匹配
  const sourceField = createLanguageField({
    label: t("源语言"),
    options: safeLocalizedLanguageOptions(sourceLangOptions),
    value: st.sourceLang,
    disabled: active,
    recentKey: `${surface}-source`,
    onReload: () => void reloadBootstrap(surface),
    onChange: (value) => {
      st.sourceLang = value;
      void persistSettings(isExtSurface(surface) ? extSettingsPatch(surface, "source_lang", value) : { [`${surface}_source_lang`]: value });
      rerender(surface);
      if (surface === "cad") rescanAfterScanInputChange(surface);
    },
  });
  return sourceField.root;
}

function buildTermsRulesShortcut(): HTMLElement {
  const row = el("div", "ws-terms-row");
  const link = el("button", "linklike ws-terms-link") as HTMLButtonElement;
  link.type = "button";
  link.textContent = t("管理术语与规则 ↗");
  link.addEventListener("click", () => navigate("library"));
  row.append(icon("book", { size: "sm" }), link);
  return row;
}

function buildExcelReviewColorsField(active: boolean): HTMLElement {
  const wrap = el("div", "ws-review-colors");
  const review = record(settings.excel_review);
  const colors = record(review.mark_colors);
  const row = el("div", "ws-review-colors-row");
  const marks: { key: string; label: string; fallback: string }[] = [
    { key: "unresolved", label: t("保留原文复核"), fallback: "FCE4D6" },
    { key: "foreign_noise", label: t("疑似原文异常"), fallback: "F4CCCC" },
  ];
  for (const mark of marks) {
    const item = el("label", "ws-review-color-item");
    const hex = text(colors[mark.key], mark.fallback).replace(/^#/, "");
    const input = el("input", "ws-swatch-input") as HTMLInputElement;
    input.type = "color";
    input.value = `#${hex}`;
    input.disabled = active;
    input.setAttribute("aria-label", mark.label);
    input.addEventListener("change", () => {
      const nextHex = input.value.replace(/^#/, "").toUpperCase();
      const prevReview = record(settings.excel_review);
      const prevColors = record(prevReview.mark_colors);
      const nextColors = { ...prevColors, [mark.key]: nextHex };
      settings = { ...settings, excel_review: { ...prevReview, mark_colors: nextColors } };
      void persistSettingsOrRevert("excel", { excel_review: { mark_colors: nextColors } }, () => {
        settings = { ...settings, excel_review: { ...prevReview, mark_colors: prevColors } };
      }, t("复核标记颜色"));
    });
    const span = el("span");
    span.textContent = mark.label;
    item.append(input, span);
    row.append(item);
  }
  wrap.append(row);
  return wrap;
}

function buildColRight(surface: Surface, st: SurfaceState, active: boolean): HTMLElement {
  // 只有「运行中」才锁定右栏。未读取不是锁定理由：这些设置是长期设置，
  // 用户本来就该在挑文件之前先把它们调好。
  const side = markMorphBoundary(el("aside", active ? "ws-side locked" : "ws-side"));
  if (st.task && reviewsHere(surface, st)) {
    const { tabs, issues } = buildDoneSide(st.task);
    side.append(tabs);
    if (issues) {
      side.append(issues);
      return side;
    }
  }
  const scroll = el("div", active ? "ws-side-scroll dis" : "ws-side-scroll");
  scroll.dataset.keepScroll = "run-settings";

  // recentKey 按 surface + 方向分开：Excel 的目标语言和 Word 的目标语言是两套习惯，
  // 混在一起会让「最近使用」总是显示另一个页面刚选过的语种。
  const targetField = createLanguageField({
    label: t("目标语言"),
    options: targetLanguageOptionsWithAdd(languageOptions.target),
    value: st.targetLang,
    disabled: active,
    recentKey: `${surface}-target`,
    onReload: () => void reloadBootstrap(surface),
    onChange: (value) => {
      if (value === ADD_CUSTOM_LANGUAGE_CODE) {
        clearRecentLangEntry(`${surface}-target`, ADD_CUSTOM_LANGUAGE_CODE);
        targetField.picker.setValue(st.targetLang);
        openAddCustomLanguageModal(surface, st);
        return;
      }
      st.targetLang = value;
      void persistSettings(isExtSurface(surface) ? extSettingsPatch(surface, "target_lang", value) : surface === "pdf" ? nestedPatch("pdf.target_lang", value) : { [`${surface}_target_lang`]: value });
      // CAD 和 PDF 原位替换的字号比例按目标语言分两套，换语言后右栏要显示另一套
      // （PDF 原位替换「暂不支持该目标语言」的提示也跟着目标语言）。
      if (surface === "cad" || (surface === "pdf" && pdfUsesInplace(st))) rerender(surface);
      // 历史产物的文件名里带目标语言，换了语言这份检测就对不上号了。静默作废，不弹提示：
      // 用户此刻在做的是选语言，不是在处理续译。
      if (st.resumeInfo && st.resumeDetectedLang && st.resumeDetectedLang !== value) {
        resetResumeState(st);
        rerender(surface);
      }
      if (surface === "cad") rescanAfterScanInputChange(surface);
    },
  });
  scroll.append(targetField.root);

  if (surface === "pdf") {
    // PDF 首屏：翻译方式 + 1 句人话概况 + 同时输出 Word / 跳过大幅面 + 审核档位。
    scroll.append(buildPdfRouteSection(st, active));
    scroll.append(buildPdfReviewLevel(st, active));
    if (st.pdfRoute === "image") {
      const skipOversizedToggle = PDF_TOGGLES.find((toggle) => toggle.key === "skipOversizedPages");
      if (skipOversizedToggle) {
        scroll.append(createSwitchRow({
          label: skipOversizedToggle.label,
          hint: skipOversizedToggle.hint,
          checked: Boolean(st.toggles.get(skipOversizedToggle.key)),
          disabled: active,
          onChange: (checked) => void handleToggleChange("pdf", st, skipOversizedToggle, checked),
        }));
      }
    }
  }

  const outputMode = buildOutputModeField(surface, st, active);
  if (outputMode) scroll.append(outputMode);
  // 运行时注册的类型的补充要求存在 settings.extensions[<id>].domain_preset，与「设置 · 翻译参数」里该类型的页签同一项。
  if (surface !== "pdf") scroll.append(buildDomainField(surface, st, active));
  const userRules = buildUserRulesField(active, () => undefined);
  if (userRules) scroll.append(userRules);
  scroll.append(buildTermsRulesShortcut());

  const advanced = buildAdvancedFold(surface, st, active);
  if (advanced) scroll.append(advanced);

  side.append(scroll, buildRightFoot(surface, st, active));
  return side;
}

/** 配方句的内容：语言一段（lead），输出方式等（parts），我的规则（rules，不用时为空）。
 *  「翻译」页的本批文件卡片把三样接成一句（surfaceRecipeSummary）。 */
function recipeParts(surface: Surface, st: SurfaceState): { lead: string; parts: string[]; rules: string } {
  const from = st.sourceLang === "auto" ? t("自动识别") : sourceLabel(st);
  // 「→」前用不换行空格：语言名太长要折行时，箭头留在第一行末尾，不跑到下一行开头。
  const lead = surface === "pdf" ? t("译成{0}", targetLabel(st)) : `${from}\u00a0→ ${targetLabel(st)}`;
  const parts: string[] = [];
  if (surface === "pdf") parts.push(st.pdfRoute === "auto" ? t("按页自动选择") : t("全部用图像翻译"));
  if (surfaceToggles(surface).some((toggle) => toggle.key === "translationOnly")) {
    parts.push(st.toggles.get("translationOnly") ? t("仅译文") : t("双语对照"));
  }
  if (surface === "cad") {
    const cadDisplayMode = cadChoice("display_mode", CAD_DISPLAY_MODES, "source_first");
    if (cadDisplayMode === "translation") {
      parts.push(t("仅译文"));
    } else if (cadDisplayMode === "layered") {
      parts.push(t("分图层"));
    } else {
      parts.push(t("双语对照"));
      parts.push(cadNotesLayoutRecipePart(normalizeCadNotesLayoutMode(cadOutputValue("notes_layout_mode"))));
    }
  }
  if (surface !== "pdf") {
    // 「无」单独挂在后面看不出指的是什么，写成「无补充要求」。
    parts.push(st.domainPreset && st.domainPreset !== NO_EXTRA_PROMPT ? st.domainPreset : t("无补充要求"));
  }
  return { lead, parts, rules: userRulesRecipePart() };
}

export function surfaceRecipeSummary(surface: Surface): string {
  const recipe = recipeParts(surface, stateOf(surface));
  return [recipe.lead, ...recipe.parts, recipe.rules].filter(Boolean).join(" · ");
}

/** 「输出：双语对照 / 仅译文」。从开关「仅显示译文」提上来做成分段控件；没有这个开关的类型不显示。 */
function buildOutputModeField(surface: Surface, st: SurfaceState, active: boolean): HTMLElement | null {
  if (surface === "cad") return buildCadOutputField(st, active);
  const toggle = surfaceToggles(surface).find((item) => item.key === "translationOnly");
  if (!toggle) return null;
  const seg = createSegmented({
    options: [
      { value: "bilingual", label: t("双语对照") },
      { value: "only", label: t("仅译文") },
    ],
    value: st.toggles.get(toggle.key) ? "only" : "bilingual",
    disabled: active,
    ariaLabel: t("输出"),
    onChange: (value) => void handleToggleChange(surface, st, toggle, value === "only"),
  });
  const field = createField(t("输出"), seg);
  field.querySelector("label")?.append(createHintBadge(toggle.hint));
  return field;
}

export const CAD_V3_BILINGUAL_TIP_DISMISSED_KEY = "xl.cad.v3_bilingual_tip_dismissed";

export function isCadV3BilingualTipDismissed(): boolean {
  try {
    return window.localStorage.getItem(CAD_V3_BILINGUAL_TIP_DISMISSED_KEY) === "1";
  } catch {
    return false;
  }
}

export function dismissCadV3BilingualTip(): void {
  try {
    window.localStorage.setItem(CAD_V3_BILINGUAL_TIP_DISMISSED_KEY, "1");
  } catch {
    // 无痕或受限存储环境忽略持久化失败。
  }
}

export function shouldShowCadV3BilingualTip(mode: string, dismissed = isCadV3BilingualTipDismissed()): boolean {
  return mode === "translation" && !dismissed;
}

function buildCadV3BilingualBanner(active: boolean): HTMLElement | null {
  if (isCadV3BilingualTipDismissed()) return null;
  const bar = el("div", "cad-v3-tip");
  const copy = el("span", "cad-v3-tip-text");
  copy.textContent = t("DWG 双语等大排版已升级，是否切换为双语对照？");
  const actions = el("div", "cad-v3-tip-actions");
  const switchBtn = el("button", "cad-v3-tip-switch") as HTMLButtonElement;
  switchBtn.type = "button";
  switchBtn.textContent = t("一键切换");
  switchBtn.disabled = active;
  switchBtn.addEventListener("click", () => {
    dismissCadV3BilingualTip();
    persistCadOutput("display_mode", "source_first", t("输出"));
  });
  const closeBtn = el("button", "cad-v3-tip-close") as HTMLButtonElement;
  closeBtn.type = "button";
  closeBtn.textContent = "×";
  closeBtn.setAttribute("aria-label", t("不再提示"));
  closeBtn.title = t("不再提示");
  closeBtn.addEventListener("click", () => {
    dismissCadV3BilingualTip();
    bar.remove();
  });
  actions.append(switchBtn, closeBtn);
  bar.append(copy, actions);
  return bar;
}

/**
 * CAD「输出：双语对照 / 仅译文」，和 Excel、Word 同一个控件；选双语时下面再出「原文在上 /
 * 译文在上」。存的仍是 cad_output.display_mode 的三个值（translation / source_first /
 * translation_first），以前它在「高级 → 显示方式」里，用户找不到（maple 2026-10-27）。
 */
function buildCadOutputField(st: SurfaceState, active: boolean): HTMLElement {
  const mode = cadChoice("display_mode", CAD_DISPLAY_MODES, "source_first");
  const seg = createSegmented({
    options: [
      { value: "bilingual", label: t("双语对照") },
      { value: "only", label: t("仅译文") },
      { value: "layered", label: t("分图层") },
    ],
    value: mode === "translation" ? "only" : mode === "layered" ? "layered" : "bilingual",
    disabled: active,
    ariaLabel: t("输出"),
    motionKey: "cad-output",
    onChange: (value) => {
      dismissCadV3BilingualTip();
      const next = value === "only" ? "translation" : value === "layered" ? "layered" : "source_first";
      if (next !== mode) persistCadOutput("display_mode", next, t("输出"));
    },
  });
  const field = createField(t("输出"), seg);
  // 三个选项各说一句：以前只讲双语，选了「分图层」再看会以为译文还在原图层里（maple 2026-12-13）。
  field.querySelector("label")?.append(createHintBadge(t("双语对照：译文和原文在同一图层，单行文字另起一行写译文（字高为原文的 0.8 倍），多行文字、标注和引线在同一个框里换行。仅译文：译文直接替换原文。分图层：原文、仅译文、双语各写一个图层，打开图纸时开哪层就看哪一版。再次翻译同一张图时会先清掉上次写入的译文。")));
  const banner = shouldShowCadV3BilingualTip(mode) ? buildCadV3BilingualBanner(active) : null;
  if (banner) field.prepend(banner);
  if (mode === "translation") return field;
  if (mode === "layered") {
    field.append(buildCadLayeredOptions(st, active));
    return field;
  }
  const order = createSegmented({
    options: [
      { value: "source_first", label: t("原文在上") },
      { value: "translation_first", label: t("译文在上") },
    ],
    value: mode,
    disabled: active,
    ariaLabel: t("双语排列"),
    motionKey: "cad-output-order",
    onChange: (value) => persistCadOutput("display_mode", value, t("输出")),
  });
  const notesLayout = normalizeCadNotesLayoutMode(cadOutputValue("notes_layout_mode"));
  // 四个选项一行放不下（右栏常见宽度下「图框外副栏」会被挤成一字一行、把标题压住），排成两行两列。
  const notesSeg = createSegmented({
    options: cadNotesLayoutOptions(),
    columns: 2,
    value: notesLayout,
    disabled: active,
    ariaLabel: t("设计说明排版"),
    motionKey: "cad-notes-layout",
    onChange: (value) => {
      const next = normalizeCadNotesLayoutMode(value);
      if (next !== notesLayout) persistCadOutput("notes_layout_mode", next, t("设计说明排版"));
    },
  });
  const notesField = createField(t("设计说明排版"), notesSeg);
  notesField.querySelector("label")?.append(createHintBadge(
    cadNotesLayoutOptions().map(({ value, label }) => t("{0}：{1}", label, cadNotesLayoutNote(normalizeCadNotesLayoutMode(value)))).join("\n"),
  ));
  // 只在双语时出现，缩进挂在「输出」下面，读起来是它的下级。
  const sub = el("div", "cad-order");
  sub.append(order, notesField);
  field.append(sub);
  return field;
}

/**
 * 「分图层」的下级选项：打开图纸默认显示哪一版（复制布局也用这一版），发给对方前是否把另外两层冻结并锁住。
 * 存在 cad_output.layered_default / layered_lock_others（maple 2026-12-12）。
 */
function buildCadLayeredOptions(st: SurfaceState, active: boolean): HTMLElement {
  const shown = cadChoice("layered_default", CAD_LAYERED_DEFAULTS, "bilingual");
  const names = cadLayerNames(st.sourceLang, st.targetLang);
  // 原文是「自动识别」时，原文图层名要等读了图纸才知道：只写确定的那个名字，不出现占位符和代码（maple 2026-12-13）。
  const layersHint = names.sourceKnown
    ? t("图纸里写三个图层：{0} 放原文、{1} 放仅译文、{2} 放双语，各自排版完整。存盘时只显示下面「默认显示」选的那一层，另外两层不显示，在图层状态管理器里可以切换。有布局的图纸会给每个布局多复制一份，显示所选那一版。", names.source, names.translation, names.bilingual)
    : t("图纸里写三个图层：原文层、仅译文层 {0}、双语层，名字都以 XLT_ 开头，各自排版完整。存盘时只显示下面「默认显示」选的那一层，另外两层不显示，在图层状态管理器里可以切换。有布局的图纸会给每个布局多复制一份，显示所选那一版。", names.translation);
  const seg = createSegmented({
    options: [
      // 默认是双语，放在第一个（maple 2026-12-13）。
      { value: "bilingual", label: t("双语") },
      { value: "translation", label: t("仅译文") },
    ],
    value: shown,
    disabled: active,
    ariaLabel: t("默认显示"),
    motionKey: "cad-layered-default",
    onChange: (value) => {
      if (value !== shown) persistCadOutput("layered_default", value, t("默认显示"));
    },
  });
  const shownField = createField(t("默认显示"), seg);
  shownField.querySelector("label")?.append(createHintBadge(layersHint));
  const lock = createSwitchRow({
    label: t("发给对方前锁定"),
    hint: t("不打开时，另外两层只是关闭：对方在 CAD 里一键打开全部图层，就会看到几版文字叠在一起。打开后，另外两层冻结并锁住，一键全开也不会显示；要切换得先在图层管理器里解冻。"),
    checked: cadOutputValue("layered_lock_others") === true,
    disabled: active,
    onChange: (checked) => persistCadOutput("layered_lock_others", checked, t("发给对方前锁定")),
  });
  const sub = el("div", "cad-order");
  sub.append(shownField, lock);
  return sub;
}

function buildDomainField(surface: Exclude<Surface, "pdf">, st: SurfaceState, active: boolean): HTMLElement {
  const field = createSelectField({
    label: t("补充要求"),
    // 「无」放在第一项：只发内置规则，不加任何补充要求。
    options: domainOptionsFor(surface, st.domainPreset).map((v) => ({ value: v, label: v === NO_EXTRA_PROMPT ? tx(v) : v })),
    value: st.domainPreset,
    disabled: active,
    onChange: (value) => {
      const prev = st.domainPreset;
      st.domainPreset = value;
      rerender(surface);
      const patch = isExtSurface(surface) ? extSettingsPatch(surface, "domain_preset", value) : { [`${surface}_domain_preset`]: value };
      void persistSettingsOrRevert(surface, patch, () => { st.domainPreset = prev; }, t("补充要求"));
    },
  });
  // 即使当前选的是「无」也保留入口：进入设置后会落到「＋ 新增补充要求」，
  // 让用户可以从空配置直接写一条自己的补充要求。
  const link = el("span", "linklike field-link");
  link.textContent = t("编辑 ↗");
  link.addEventListener("click", () => navigate("settings", {
    page: "params",
    paramsSurface: surface,
    domainPreset: st.domainPreset,
  }));
  field.root.querySelector("label")?.append(link);
  return field.root;
}

/** 数字输入框，有单位时右边接一个单位下拉。打的字认不出就还原成原来的值，越界的贴着边界
 *  夹住（和设置页的 numberField 一样）；逗号当小数点。只改状态，不重画：开始翻译时现读。 */
function buildNumberField(def: NumberDef, st: SurfaceState, active: boolean): HTMLElement {
  const current = (): NumberValue => st.numbers.get(def.key) ?? { value: def.default, unit: def.unit };
  const row = el("div", "num-unit");
  const input = el("input", "num-unit-value");
  input.type = "text";
  input.inputMode = "decimal";
  input.autocomplete = "off";
  input.value = formatOptionNumber(current().value);
  input.disabled = active;
  input.setAttribute("aria-label", def.label);
  input.addEventListener("change", () => {
    const typed = input.value.trim().replace(",", ".");
    const parsed = Number(typed);
    if (!typed || !Number.isFinite(parsed)) {
      input.value = formatOptionNumber(current().value);
      return;
    }
    let value = Math.max(def.min, parsed);
    if (def.max !== null) value = Math.min(def.max, value);
    value = Math.round(value * 1000) / 1000;
    input.value = formatOptionNumber(value);
    st.numbers.set(def.key, { ...current(), value });
  });
  row.append(input);
  if (def.units.length) {
    const unit = createDropdown({
      options: def.units,
      value: current().unit,
      disabled: active,
      // className 还会拼成菜单的类名，只能是一个词。
      className: "unit",
      onChange: (value) => st.numbers.set(def.key, { ...current(), unit: value }),
    });
    unit.input.setAttribute("aria-label", def.label);
    row.append(unit.root);
  }
  const field = createField(def.label, row);
  if (def.hint) field.querySelector("label")?.append(createHintBadge(def.hint));
  return field;
}

/** 「高级」折叠块（默认收起）：源语言、其余开关、Excel 复核色板、CAD 核心写回与锁定、PDF 压缩与重排、输出位置。 */
export function buildAdvancedFold(surface: Surface, st: SurfaceState, active: boolean): HTMLElement | null {
  const content = el("div", "adv");
  const typeHelp = isExtSurface(surface) ? localizedText(surfaceDescriptor(surface)?.description) : "";
  if (typeHelp) {
    const typeSec = el("div", "rp-sec");
    const label = surfaceLabel(surface);
    // 「Excel 选项」中间有空格；名字是汉字时（「文本选项」）不加。
    typeSec.textContent = /[A-Za-z0-9]$/.test(label) ? t("{0} 选项", label) : t("{0}选项", label);
    typeSec.append(createHintBadge(typeHelp));
    content.append(typeSec);
  }

  // 非 PDF 工作台默认自动识别原文，手动指定源语言统一收纳进「高级」。
  if (surface !== "pdf") {
    content.append(buildSourceLanguageField(surface, st, active));
  }

  const resumeAuto = Boolean(activeResumeDir(st));
  // 运行时注册的类型的各选项画出来的那一行，从属的选项最后挪到所依的选项下面（nestDependentOptions）。
  const optionRows = new Map<string, HTMLElement>();
  for (const toggle of surfaceToggles(surface)) {
    // 「仅显示译文」提到上面做成了「输出」分段控件。
    if (toggle.key === "translationOnly") continue;
    // CAD V3 引擎自动接管字号自适应与工作 DXF，高级区仅保留专业核心方向盘。
    if (surface === "cad" && (toggle.key === "cadFitLayout" || toggle.key === "cadKeepWorkDxf")) continue;
    // PDF 图像路由的「跳过 A3+」已前置为首屏主开关；「生成压缩 PDF」完整保留在此处。
    if (surface === "pdf" && toggle.key === "skipOversizedPages") continue;
    if (!extOptionShown(surface, st, toggle.key)) continue;
    // 「断点续译」时补译是这次任务的定义，不是一个可选项：payload 无论如何都按补译发
    // （见 buildPayload），锁住开关并提示，想全译点文件表上方内联续译条的「重新完整翻译」。
    const lockedByResume = resumeAuto && toggle.key === "untranslated";
    const row = createSwitchRow({
      label: toggle.label,
      hint: lockedByResume
        ? t("{0}已启用断点续译并自动开启；如需重新完整翻译，请点击文件列表上方提示条中的「重新完整翻译」。", toggle.hint)
        : toggle.hint,
      checked: Boolean(st.toggles.get(toggle.key)),
      disabled: active || lockedByResume,
      onChange: (checked) => void handleToggleChange(surface, st, toggle, checked),
    });
    if (lockedByResume) {
      const badge = el("span", "resume-auto");
      badge.textContent = t("已自动开启");
      row.insertBefore(badge, row.querySelector(".sw"));
    }
    content.append(row);
    optionRows.set(toggle.key, row);
    // Excel 复核标记自定义颜色完整保留收纳在此处，仅在「标记需复核内容」开启时展开。
    if (surface === "excel" && toggle.key === "reviewMark" && Boolean(st.toggles.get("reviewMark"))) {
      content.append(buildExcelReviewColorsField(active));
    }
  }

  for (const choice of surfaceChoices(surface)) {
    if (!extOptionShown(surface, st, choice.key)) continue;
    const field = createSelectField({
      label: choice.label,
      hint: choice.hint,
      options: choice.choices,
      value: st.choices.get(choice.key) ?? choice.default,
      disabled: active,
      onChange: (value) => {
        st.choices.set(choice.key, value);
        rerender(surface);
      },
    }).root;
    content.append(field);
    optionRows.set(choice.key, field);
  }
  for (const number of surfaceNumbers(surface)) {
    if (!extOptionShown(surface, st, number.key)) continue;
    const field = buildNumberField(number, st, active);
    content.append(field);
    optionRows.set(number.key, field);
  }
  nestDependentOptions(surface, optionRows);

  if (surface === "cad") content.append(...buildCadWritebackFields(active), ...buildCadLockFields(st, active));
  if (surface === "pdf" && pdfUsesInplace(st)) content.append(...buildPdfInplaceFields(st, active));
  // 输出位置是各页自己的设置项（运行时注册的类型存在 settings.extensions[<id>]）。
  content.append(createField(t("输出位置"), buildOutputLocation(surface, st, active)));

  const count = content.querySelectorAll(":scope > .swrow, :scope > .field").length;
  if (!count && !typeHelp) return null;
  const foldMeta = surface !== "pdf" && st.sourceLang !== "auto"
    ? t("源语言：{0} · 共 {1} 项", sourceLabel(st), count)
    : t("{0} 项 · 已按常用场景设好", count);
  const fold = createFold({
    title: t("高级"),
    meta: foldMeta,
    content,
    open: st.advancedOpen,
    onToggle: (open) => {
      st.advancedOpen = open;
      st.advancedTouched = true;
    },
  });
  fold.root.classList.add("adv-fold");
  return fold.root;
}

/** 这个开关落盘要写的补丁；pathKind "none" 不落盘，返回 null。 */
function togglePatch(surface: Surface, toggle: ToggleDef, checked: boolean): JsonObject | null {
  if (toggle.pathKind === "flat" && toggle.path) return nestedPatch(toggle.path, checked);
  if (toggle.pathKind === "output" && toggle.path) return nestedPatch(`${outputSettingPathPrefix(surface)}.${toggle.path}`, checked);
  return null;
}

/** 两份 nestedPatch 合并成一份（同前缀的嵌套对象拼在一起），一次 PUT 写完。 */
function mergePatches(base: JsonObject, extra: JsonObject): JsonObject {
  const out: JsonObject = { ...base };
  for (const [key, value] of Object.entries(extra)) {
    const existing = out[key];
    if (existing && typeof existing === "object" && !Array.isArray(existing) && value && typeof value === "object" && !Array.isArray(value)) {
      out[key] = mergePatches(existing as JsonObject, value as JsonObject);
    } else {
      out[key] = value;
    }
  }
  return out;
}

async function handleToggleChange(surface: Surface, st: SurfaceState, toggle: ToggleDef, checked: boolean): Promise<void> {
  const prevChecked = Boolean(st.toggles.get(toggle.key));
  const prevPartner = toggle.exclusiveWith ? Boolean(st.toggles.get(toggle.exclusiveWith)) : undefined;
  st.toggles.set(toggle.key, checked);
  let patch = togglePatch(surface, toggle, checked);
  if (toggle.exclusiveWith) {
    if (checked) st.toggles.set(toggle.exclusiveWith, false);
    // 互斥对每次都两半一起落盘，开、关都写。只写自己那一半的话，磁盘上会留下
    // 「两个都开」的脏数据，下次启动水合出来就是「设置被默认替代掉」的样子——
    // 正是用户报的那个 bug。老版本已经留下的脏数据也靠这一步顺手治好：水合时
    // 界面按后端裁决只亮一个，用户随便动一下这对开关，写盘的就是界面上的两个值。
    const partner = surfaceToggles(surface).find((t) => t.key === toggle.exclusiveWith);
    const partnerPatch = partner ? togglePatch(surface, partner, Boolean(st.toggles.get(partner.key))) : null;
    if (partnerPatch) patch = patch ? mergePatches(patch, partnerPatch) : partnerPatch;
  }
  if (patch) {
    await persistSettingsOrRevert(surface, patch, () => {
      st.toggles.set(toggle.key, prevChecked);
      if (toggle.exclusiveWith && prevPartner !== undefined) st.toggles.set(toggle.exclusiveWith, prevPartner);
    }, toggle.label);
  }
  rerender(surface);
  if (SCAN_INPUT_TOGGLES.has(toggle.key)) rescanAfterScanInputChange(surface);
}

/** 这几个开关会改变扫描结果本身（PDF 收不收独立图片、CAD 数不数图块里的字）。 */
const SCAN_INPUT_TOGGLES = new Set(["pdfImages", "cadBlockText"]);

/** 扫描结果依赖的输入变了，就按「选完来源自动扫描」的同一规矩自动重扫一次。
 *  以前 CAD 改了目标语言，「待翻译」还停在旧语言的数字，要用户自己点「重新扫描」。
 *  还没选来源、或任务正在跑时什么都不做。 */
function rescanAfterScanInputChange(surface: Surface): void {
  const st = stateOf(surface);
  if (!normalizeUserPath(st.sourcePath)) return;
  if (st.task && !st.task.task.terminal) return;
  // 设置已经存下，下次开始前会重新读取；现在读会让正在批量重画的页停下。
  if (batchRedrawing(surface)) return;
  void runScan(surface);
}

function domainOptionsFor(surface: Exclude<Surface, "pdf">, current: string): string[] {
  const custom = isExtSurface(surface) ? extSettingsRecord(surface).domain_custom_prompts : settings[`${surface}_domain_custom_prompts`];
  const customNames = custom && typeof custom === "object" && !Array.isArray(custom)
    ? Object.keys(custom as JsonObject)
    : [];
  const options = [NO_EXTRA_PROMPT, ...customNames];
  if (current && !options.includes(current)) options.push(current);
  return options;
}

// ---------------------------------------------------------------------------
// PDF 翻译方式只有两种（maple 2026-11-28）：按页自动选择（默认，程序逐页选方式、拼回一份 PDF）
// 或整页图像翻译。按页自动选择下没有子选项，「翻译方式」下面一行写这批文件会怎样处理，本机
// 条件不够（没配图像模型、没装组件、没有 Word）时用琥珀色字说明后果。落盘见 settings.py PdfSettings。
// ---------------------------------------------------------------------------

export type PdfRoute = "image" | "auto";
export type PdfReviewLevel = "off" | "standard" | "strict";

function oneOf<T extends string>(value: string, allowed: readonly T[], fallback: T): T {
  return (allowed as readonly string[]).includes(value) ? (value as T) : fallback;
}

/** 按页自动选择里图纸和大幅面页由程序用原位替换（core/pdf_routes.py page_route）。 */
function pdfUsesInplace(st: SurfaceState): boolean {
  return st.pdfRoute === "auto";
}

/** 翻译方式下拉和「同时输出 Word」共用的落盘：先改界面，PUT 失败再改回去（和其它开关同一套规矩，
 *  见 persistSettingsOrRevert 顶部的说明）。 */
export async function handlePdfRouteChange<K extends "pdfRoute" | "pdfAlsoSaveWord" | "pdfReviewLevel">(
  st: SurfaceState,
  stateKey: K,
  settingPath: string,
  value: SurfaceState[K],
  label = t("翻译方式"),
): Promise<void> {
  const prev = st[stateKey];
  st[stateKey] = value;
  rerender("pdf");
  await persistSettingsOrRevert(
    "pdf",
    nestedPatch(settingPath, value),
    () => { st[stateKey] = prev; },
    label,
  );
}

/** 这一页的任务正在批量重新生成失败的页。 */
function batchRedrawing(surface: Surface): boolean {
  const batch = pdfBatchRerunState[surface];
  return Boolean(batch && batch.taskId === stateOf(surface).task?.task.task_id);
}

function buildRightFoot(surface: Surface, st: SurfaceState, active: boolean): HTMLElement {
  if (!active) {
    const busy = submittingSurfaces.has(surface);
    // 完成后：「再翻译一次」= 按当前来源重新读取，读完直接开始。
    if (st.showBanner && st.bannerInfo && !busy) {
      // 只勾了几个（或 PDF 完成页里打开了文件清单在挑）：同样先重新读取，停过的能接着翻，但只翻勾着的。
      const picking = st.selected.size < st.files.length || (reviewsHere(surface, st) && pickingFiles());
      // 重新读取会换掉这个任务，排在后面的页就不再重画。
      const batch = batchRedrawing(surface);
      return createTaskControlFoot({ idle: {
        label: picking ? t("开始翻译（{0} 个文件）", st.selected.size) : t("再翻译一次"),
        icon: picking ? undefined : "restart",
        variant: picking ? "primary" : "default",
        disabled: !normalizeUserPath(st.sourcePath) || scanBusy.has(surface) || batch || (picking && !st.selected.size),
        onClick: () => void translateAgain(surface, st, picking ? new Set(st.selected) : undefined),
      } });
    }
    const disabled = st.selected.size === 0 || !st.sourcePath.trim() || scanBusy.has(surface) || busy;
    return createTaskControlFoot({ idle: {
      label: busy
        ? t("正在启动…")
        : submitFailures.has(surface) ? t("重试启动") : disabled ? t("开始翻译") : t("开始翻译（{0} 个文件）", st.selected.size),
      disabled,
      onClick: () => void startTask(surface, st),
    } });
  }

  const task = st.task!;
  // 只有 PDF 和 CAD 支持暂停：PDF 停止提交新页面，CAD 停止发出新的一批翻译请求（单张图纸也能停）。
  // Excel / Word 不给暂停按钮——后端会直接拒绝，按了只会弹一条报错。
  const pausable = surface === "pdf" || surface === "cad" || (isExtSurface(surface) && Boolean(surfaceDescriptor(surface)?.capabilities.can_pause));
  return createTaskControlFoot({
    idle: { label: t("开始翻译"), disabled: true, onClick: () => undefined },
    active: {
      paused: pausable && task.task.state === "paused",
      pausing: pausable && task.task.state === "pausing",
      onResume: () => void resumeTask(surface, st),
      onPause: pausable ? () => void pauseTask(surface, st) : undefined,
      onStop: () => confirmStopTask(surface, st),
      pauseLabel: t("暂停"),
      finishPaused: surface === "pdf" && task.task.state === "paused"
        ? { label: t("结束任务"), onClick: () => void confirmEndPaused(st), note: t("结束后将保存已完成的页面，并生成相应报告") }
        : undefined,
      stopLabel: t("停止"),
    },
  });
}

/** 「再翻译一次」：重新读取再开始。读到上次的产出时会先弹「接着上次继续」的选择，
 *  这时等用户选完自己点「开始翻译」，不替他做这个决定。 */
async function translateAgain(surface: Surface, st: SurfaceState, only?: Set<string>): Promise<void> {
  // 读取途中又换了来源或设置：那是另一份清单，不替用户开始。
  if (!await runScan(surface, undefined, false, undefined, only)) return;
  if (st.resumeInfo || !st.selected.size || (st.task && !st.task.task.terminal)) return;
  await startTask(surface, st);
}

// ---------------------------------------------------------------------------
// 续译（接着上次继续）
//
// 扫描完成 → 后端给出 previous_output → 弹窗二选一 → 决定写进 SurfaceState，
// 由文件表上方的横幅/提示条、状态列的芯片、右栏开关的角标一起把决定说清楚，
// 最后在 buildPayload() 里变成 resume_output_dir（+ excel/word 的 untranslated_only）。
// 两种选择都写进新的时间戳输出目录，历史产物只读不改。
// ---------------------------------------------------------------------------

function numOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function parsePreviousOutput(raw: unknown): PreviousOutput | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const obj = raw as JsonObject;
  const summaryRaw = record(obj.summary);
  const candidates: ResumeCandidate[] = (Array.isArray(obj.candidates) ? obj.candidates : [])
    .map((item) => record(item))
    .filter((item) => text(item.dir))
    .map((item) => ({ dir: text(item.dir), label: text(item.label, text(item.timestamp)), timestamp: text(item.timestamp) }));
  const files: ResumeFileInfo[] = (Array.isArray(obj.files) ? obj.files : [])
    .map((item) => record(item))
    .filter((item) => text(item.path))
    .map((item) => ({
      path: text(item.path),
      status: (["full", "partial", "none", "found", "diverged"] as const).includes(item.status as ResumeFileStatus)
        ? (item.status as ResumeFileStatus)
        : "found",
      matched_output: text(item.matched_output) || null,
      untranslated_count: numOrNull(item.untranslated_count),
      page_done: numOrNull(item.page_done),
      page_total: numOrNull(item.page_total),
    }));
  const ledgerRaw = obj.ledger && typeof obj.ledger === "object" && !Array.isArray(obj.ledger) ? record(obj.ledger) : null;
  return {
    target_lang: text(obj.target_lang),
    ledger: ledgerRaw
      ? { done: num(ledgerRaw.done), left: num(ledgerRaw.left), interrupted: ledgerRaw.interrupted === true }
      : null,
    candidates,
    selected_dir: text(obj.selected_dir) || null,
    files,
    summary: {
      full: num(summaryRaw.full),
      partial: num(summaryRaw.partial),
      none: num(summaryRaw.none),
      found: num(summaryRaw.found),
      diverged: num(summaryRaw.diverged),
      page_done: numOrNull(summaryRaw.page_done),
      page_total: numOrNull(summaryRaw.page_total),
      last_task_stopped: typeof summaryRaw.last_task_stopped === "boolean" ? summaryRaw.last_task_stopped : null,
      last_time_label: text(summaryRaw.last_time_label) || null,
    },
  };
}

/** 检测结果里有没有值得开口的命中。none 不算——那只是「这个文件没翻过」。 */
export function resumeHitCount(info: PreviousOutput): number {
  return info.summary.full + info.summary.partial + info.summary.found + info.summary.diverged;
}

/**
 * 当前仍然有效的检测结果。产物文件名里带目标语言，用户改了目标语言之后这份检测就
 * 对不上号了：这里直接判空，横幅、芯片、角标、payload 全都跟着一起消失，不额外弹提示。
 */
export function resumeState(st: SurfaceState): PreviousOutput | null {
  const info = st.resumeInfo;
  if (!info) return null;
  if (st.resumeDetectedLang && st.resumeDetectedLang !== st.targetLang) return null;
  return info;
}

/** 真的要按「接着上次继续」跑这一次任务吗。没有底稿目录就不算数。 */
function activeResumeDir(st: SurfaceState): string | null {
  if (st.resumeDecision !== "resume") return null;
  const info = resumeState(st);
  return info?.selected_dir ?? null;
}

/** 每次扫描（含切换历史目录的重扫）都把续译状态整体归零，不留上一次的残留。 */
function resetResumeState(st: SurfaceState): void {
  restoreUntranslatedToggle(st);
  st.resumeInfo = null;
  st.resumeDecision = null;
  st.resumeDetectedLang = "";
  st.resumeNoticeDismissed = false;
}

/** 进入续译时把「仅补译未翻译内容」自动打开，原值留着还原用（这个开关不落盘，只影响本次）。 */
function forceUntranslatedToggle(surface: Surface, st: SurfaceState): void {
  if (surface === "pdf") return;
  if (st.resumeToggleRestore === null) st.resumeToggleRestore = Boolean(st.toggles.get("untranslated"));
  st.toggles.set("untranslated", true);
}

function restoreUntranslatedToggle(st: SurfaceState): void {
  if (st.resumeToggleRestore === null) return;
  st.toggles.set("untranslated", st.resumeToggleRestore);
  st.resumeToggleRestore = null;
}

export function chooseResume(surface: Surface, st: SurfaceState): void {
  st.resumeDecision = "resume";
  st.resumeNoticeDismissed = false;
  forceUntranslatedToggle(surface, st);
  rerender(surface);
}

export function chooseFresh(surface: Surface, st: SurfaceState): void {
  st.resumeDecision = "fresh";
  restoreUntranslatedToggle(st);
  rerender(surface);
}

export function basename(path: string): string {
  const parts = path.split("/").filter(Boolean);
  return parts.length ? parts[parts.length - 1] : path;
}

/** 补译数量的量词按 surface 换：Excel 数格、Word 数段、PDF 数页。 */
function resumePendingLabel(surface: Surface, file: ResumeFileInfo): string {
  if (surface === "pdf") {
    const total = file.page_total;
    const done = file.page_done;
    if (total !== null && done !== null && total > done) return t("部分翻译 · 补 {0} 页", total - done);
    return t("部分翻译 · 补剩余页");
  }
  const count = file.untranslated_count;
  if (count === null || count <= 0) return t("部分翻译 · 补缺失内容");
  return surface === "excel" ? t("部分翻译 · 补 {0} 个单元格", fmtNum(count)) : t("部分翻译 · 补 {0} 段", count);
}

function resumeChip(surface: Surface, file: ResumeFileInfo): HTMLElement {
  // found（找到产物但判定不出完整度）按「已有译文」说：底稿照样接得上，补译由后端逐项判。
  if (file.status === "full" || file.status === "found") return createChip({ label: t("已有译文 · 原样保留"), tone: "ok" });
  if (file.status === "partial") return createChip({ label: resumePendingLabel(surface, file), tone: "warn" });
  // 源文件在上次翻译后有改动：上次产物当不了底稿，后端会整份重翻这个文件。
  if (file.status === "diverged") return createChip({ label: t("源文件已变化 · 整份重译"), tone: "warn" });
  // 「首次翻译」是状态不是承诺：整个任务按补译方式跑，这个文件因为没有任何已有
  // 译文，事实上就是从头翻——但不能写「全量翻译」，那跟右栏亮着的「仅补译未翻译
  // 内容」开关自相矛盾。
  return createChip({ label: t("无译文 · 首次翻译"), tone: "tint" });
}

/** 状态列查表用；决策不是「继续」时返回空表，状态列照旧走原来的分支。 */
function resumeFileMap(st: SurfaceState): Map<string, ResumeFileInfo> {
  const map = new Map<string, ResumeFileInfo>();
  if (st.resumeDecision !== "resume") return map;
  const info = resumeState(st);
  if (!info) return map;
  for (const file of info.files) map.set(file.path, file);
  return map;
}

// 续译内联提示条已统一迁移至 workspace-resume-modal.ts（buildResumeInlineBar）。

// ---------------------------------------------------------------------------
// 扫描
// ---------------------------------------------------------------------------

/**
 * 扫描请求序号。换目录时上一次扫描往往还在路上（「浏览」选完就自动扫，用户又点了一次
 * 「扫描」也一样），两个响应谁后到谁覆盖 st.files；先发的那个后到，界面就变成
 * 「路径栏显示 B、文件清单是 A」。用户点开始翻译，后端按 B 重扫再和前端交上来的选中
 * 路径取交集，结果只翻了两边都有的那一部分，界面上不报任何错。
 * 只有序号仍等于最新一次的响应才允许写回状态。
 */
const scanTokens = new Map<Surface, number>();
/** 读取（扫描）最多等这么久：后台卡住时界面不能一直停在「读取中」，开始按钮也一直灰着。 */
const SCAN_TIMEOUT_MS = 5 * 60_000;
/** 有扫描在飞时置灰「扫描」「浏览」，避免用户连点又多造一个在途请求。 */
const scanBusy = new Set<Surface>();
/** 这一页最近弹的「已扫描到」提示；离开这一页时收掉（unmountWorkspace）。 */
const scanToasts = new Map<Surface, HTMLElement>();

// 改这里填的字段时，同步改后端的 Surface.saved_scan_defaults（api/surfaces/*.py）：命令行和 MCP
// 没有这个页面，靠它补出同样的值（tests/test_saved_request_defaults.py 钉着两边）。
export function scanPayload(surface: Surface, st: SurfaceState, path: string): JsonObject {
  const payload: JsonObject = {
    surface,
    path,
    // 多选文件时按这几个路径各扫一次再合并；清单里就只有用户挑的那几份。
    paths: st.sourcePaths.map(normalizeUserPath),
    include_images: surface === "pdf" && Boolean(st.toggles.get("pdfImages")),
  };
  if (surface === "cad") {
    // CAD 的「待翻译」数取决于语言对：已经是目标语言的文字不算候选。
    payload.source_language = st.sourceLang;
    payload.target_language = st.targetLang;
    payload.include_block_text = Boolean(st.toggles.get("cadBlockText"));
    // 锁定的图块和图层不计入待翻译，和翻译时的口径一致。
    payload.locked_blocks = cadLockText("blocks");
    payload.locked_layers = cadLockText("layers");
  }
  return payload;
}

/** preferredResumeDir：用户在弹窗里换了历史输出目录，带着它重扫一遍拿新的逐文件比对结果。
 *  only：只勾这几个，这次新读到的文件也不勾。返回这一次读取的结果有没有用上（没被后来的读取取代、没出错）。 */
export async function runScan(surface: Surface, preferredResumeDir?: string, _background = false, keepUnchecked?: Set<string>, only?: Set<string>): Promise<boolean> {
  const st = stateOf(surface);
  const path = normalizeUserPath(st.sourcePath);
  if (!path) return false;
  st.sourcePath = path;
  if (st.task && !st.task.task.terminal) return false;
  clearWorkspaceInput(surface);
  st.resumePromptPending = false;
  const token = nextToken(scanTokens, surface);
  scanBusy.add(surface);
  if (surface === "cad") cancelCadInspection(st);
  else cancelSourceInspection(surface);
  rerender(surface);
  try {
    const c = await getClient();
    const payload = scanPayload(surface, st, path);
    if (preferredResumeDir) payload.preferred_resume_dir = preferredResumeDir;
    const response = await c.request<JsonObject>("/api/sources/scan", { method: "POST", body: JSON.stringify(payload), timeoutMs: SCAN_TIMEOUT_MS });
    if (token !== scanTokens.get(surface)) return false; // 已被更晚的扫描取代，这份结果一个字都不能落地
    const result = record(response.result) && Object.keys(record(response.result)).length ? record(response.result) : response;
    const items = Array.isArray(result.items) ? (result.items as FileItem[]) : [];
    const skipped = Array.isArray(result.skipped) ? (result.skipped as ScanSkippedItem[]) : [];
    st.files = items;
    st.skipped = skipped;
    st.scanSummary = record(result.summary);
    freshStats.add(surface);
    // 只有 Excel 扫描才带 risk.libreoffice_available；Word/PDF 没这个字段，record()
    // 在缺字段时给回 {}，取值自然落回 false，不用按 surface 分支特判。
    st.libreofficeAvailable = Boolean(record(result.risk).libreoffice_available);
    if (surface === "cad" && Object.keys(record(response.capability)).length) st.cadCapability = record(response.capability);
    st.selected = new Set(items.map((f) => f.path).filter((path) => only ? only.has(path) : !keepUnchecked?.has(path)));
    st.showBanner = false;
    // 新清单配旧结果没有意义：上一次跑的是别的文件。
    st.fileOutcomes = new Map();
    // 续译状态整体跟着这一次扫描重置，再按新的检测结果重建。
    resetResumeState(st);
    const detected = parsePreviousOutput(result.previous_output);
    // selected_dir 为空说明后端定不出唯一的底稿目录（比如跨多个文件夹多选）。任务只认
    // 一个 resume_output_dir，没有它「接着上次继续」根本兑现不了——这种检测结果连弹窗
    // 都不该弹，弹了就是在承诺一件做不到的事。
    if (detected && detected.selected_dir && resumeHitCount(detected) > 0) {
      st.resumeInfo = detected;
      st.resumeDetectedLang = detected.target_lang || st.targetLang;
      // 非阻断内联续译：可续译时默认直接走断点续译，不再弹阻断弹窗。
      if (canAutoResume(surface, detected)) {
        st.resumeDecision = "resume";
        st.resumeNoticeDismissed = false;
        forceUntranslatedToggle(surface, st);
      } else {
        st.resumeDecision = "fresh";
        st.resumeNoticeDismissed = false;
      }
    }
    // 「记住上次目录」失败不能牵连扫描结果：清单已经拿到了，没道理因为写设置出错就清空它。
    try {
      await persistLastSourceFolder(surface, path);
    } catch {
      // 下次进入这个界面得重新选路径而已，不值得打断当前流程。
    }
    if (token !== scanTokens.get(surface)) return false;
    // 一个都没跳过时不提「跳过 0 个」；西文名词前后都要留空格。
    const skipCount = skipped.length;
    const toastMessage = isExtSurface(surface)
      ? (skipCount > 0 ? t("已扫描到 {0}，跳过 {1} 个。", fileNounPhrase(surface, items.length), skipCount) : t("已扫描到 {0}。", fileNounPhrase(surface, items.length)))
      : surface === "pdf"
      ? (skipCount > 0 ? t("已扫描到 {0} 个 PDF / 图片输入，跳过 {1} 个。", items.length, skipCount) : t("已扫描到 {0} 个 PDF / 图片输入。", items.length))
      : surface === "cad"
        ? (skipCount > 0 ? t("已扫描到 {0} 个 DWG / DXF 图纸，跳过 {1} 个。", items.length, skipCount) : t("已扫描到 {0} 个 DWG / DXF 图纸。", items.length))
        : (skipCount > 0
          ? t("已扫描到 {0} 个 {1} 文件，跳过 {2} 个。", items.length, surfaceLabel(surface), skipCount)
          : t("已扫描到 {0} 个 {1} 文件。", items.length, surfaceLabel(surface)));
    // 后台读取（人在别的页面）：读到多少由那一页上的分配提示说，不另弹提示；续译弹窗等人进来。
    // 读取期间人已经切到这一页的，照常弹；在这一页点了读取、读完前已经走开的，不追到别的页面去弹。
    const here = st.renderer !== null;
    if (here) scanToasts.set(surface, showToast({ message: toastMessage }));
    if (surface === "cad") autoCountCadAfterScan(st, token);
    else inspectPendingAfterScan(surface, st);
    return true;
  } catch (error) {
    if (token !== scanTokens.get(surface)) return false;
    // 扫描失败必须把上一次的清单清掉：留着旧结果，用户看到的是「路径 B + B 之外的文件」，
    // 会当成 B 目录的内容直接开翻。宁可空着让他重扫，也不能拿上一次的结果冒充这一次。
    st.files = [];
    st.skipped = [];
    st.scanSummary = {};
    st.selected = new Set();
    resetResumeState(st);
    const message = apiErrorReason(error) === "timeout"
      ? t("读取超过 5 分钟仍没有结果，已停止等待。可以点「重新读取」再试；文件很多时，分几批选择。")
      : redactedText((error as Error)?.message, t("扫描失败。"));
    showToast({ message, error: true });
    return false;
  } finally {
    if (token === scanTokens.get(surface)) {
      scanBusy.delete(surface);
      rerender(surface);
    }
  }
}

/**
 * 只做续译检测、不动清单：和「重新扫描」走同一个接口、同一套比对，但不重置文件清单、
 * 勾选和横幅。preferredResumeDir 给了就以它为底稿目录（停止横幅上的「接着翻译」用
 * 刚停下那次任务的输出目录）。检测不到或请求失败都返回 null。
 */
async function detectPreviousOutputForStart(
  surface: Surface,
  st: SurfaceState,
  preferredResumeDir?: string,
): Promise<PreviousOutput | null> {
  const path = normalizeUserPath(st.sourcePath);
  if (!path) return null;
  try {
    const c = await getClient();
    const payload = scanPayload(surface, st, path);
    if (preferredResumeDir) payload.preferred_resume_dir = preferredResumeDir;
    // 只查续译、不要计数：只列文件，一个都不现数（core/source_stats.py）。
    payload.counts = "none";
    const response = await c.request<JsonObject>("/api/sources/scan", { method: "POST", body: JSON.stringify(payload) });
    const result = record(response.result) && Object.keys(record(response.result)).length ? record(response.result) : response;
    const detected = parsePreviousOutput(result.previous_output);
    if (!detected || !detected.selected_dir || resumeHitCount(detected) === 0) return null;
    return detected;
  } catch {
    return null;
  }
}

/** 停止横幅上的「接着翻译」：以刚停下那次的输出为底稿，直接按「接着上次继续」启动。 */
async function resumeAfterStop(surface: Surface, st: SurfaceState, outputDir: string): Promise<void> {
  // 扫描要跑一个来回：整段占住提交锁，连点「接着翻译」或这时再点「开始翻译」都不会
  // 再起一条流程。锁在启动前放开，startTask 里的预检提交会自己再拿。
  if (submittingSurfaces.has(surface)) return;
  submittingSurfaces.add(surface);
  rerender(surface);
  let detected: PreviousOutput | null = null;
  try {
    detected = await detectPreviousOutputForStart(surface, st, outputDir || undefined);
  } finally {
    submittingSurfaces.delete(surface);
    rerender(surface);
  }
  if (!detected) {
    showToast({ message: t("未找到上次停止时写出的文件，请点击「重新读取」后重试。"), error: true });
    return;
  }
  st.resumeInfo = detected;
  st.resumeDetectedLang = detected.target_lang || st.targetLang;
  st.showBanner = false;
  chooseResume(surface, st);
  await startTask(surface, st);
}

// ---------------------------------------------------------------------------
// 启动任务（含 xls/doc 兼容确认、并行风险确认）
// ---------------------------------------------------------------------------

// 改这里按设置或开关默认值填的字段时，同步改后端的 Surface.saved_request_defaults
// （api/surfaces/*.py）：命令行和 MCP 没有这个页面，靠它补出同样的值，同一份文件翻出来
// 才和在应用里一样（tests/test_saved_request_defaults.py 钉着两边）。
function buildPayload(surface: Surface, st: SurfaceState): JsonObject {
  const payload: JsonObject = {
    surface,
    source_path: normalizeUserPath(st.sourcePath),
    selected_paths: st.files.filter((f) => st.selected.has(f.path)).map((f) => normalizeUserPath(f.path)),
    untranslated_only: Boolean(st.toggles.get("untranslated")),
    target_lang: st.targetLang,
    ...userRulesPayload(),
  };
  // 「接着上次继续」：底稿目录跟着请求走，Excel / Word 一律按补译跑。这里不读开关的 UI
  // 状态——开关只是把这个决定显示出来，真正保证补译的是这一行。
  const resumeDir = activeResumeDir(st);
  if (resumeDir) {
    payload.resume_output_dir = resumeDir;
    if (surface !== "pdf") payload.untranslated_only = true;
  }
  if (surface !== "pdf") payload.source_lang = st.sourceLang;
  if (surface === "excel") payload.allow_xls_fallback = st.allowXlsFallback;
  if (surface === "word") {
    payload.allow_doc_fallback = st.allowDocFallback;
    payload.protect_front_matter = Boolean(st.toggles.get("protectFrontMatter"));
    payload.translate_headers_footers = Boolean(st.toggles.get("translateHeadersFooters"));
    // 未接受的修订怎么处理：开始前弹窗问过才有意义，默认 skip（旧行为，不动修订里的原文）。
    payload.revision_mode = st.revisionMode;
  }
  if (surface === "pdf") payload.include_images = Boolean(st.toggles.get("pdfImages"));
  if (isExtSurface(surface)) {
    payload.options = Object.fromEntries([
      ...surfaceToggles(surface).map((toggle) => [toggle.key, st.toggles.get(toggle.key) ?? toggle.default]),
      ...surfaceChoices(surface).map((choice) => [choice.key, st.choices.get(choice.key) ?? choice.default]),
      ...surfaceNumbers(surface).map((number) => [number.key, numberOptionValue(number, st.numbers.get(number.key))]),
    ]);
  }
  if (surface === "cad") {
    // 已经是目标语言的文字不再送翻译——与扫描时「待翻译」的口径一致。
    payload.untranslated_only = true;
    payload.cad_translate_output_filename = Boolean(st.toggles.get("translateOutputFilename"));
    payload.cad_include_block_text = Boolean(st.toggles.get("cadBlockText"));
    payload.cad_keep_work_dxf = Boolean(st.toggles.get("cadKeepWorkDxf"));
    payload.cad_copy_related_files = Boolean(st.toggles.get("cadCopyRelated"));
    payload.cad_fit_layout = Boolean(st.toggles.get("cadFitLayout"));
    const fit = cadFitScales(st.targetLang);
    payload.cad_fit_default_scale = fit.defaultScale;
    payload.cad_fit_min_scale = fit.minScale;
    payload.cad_display_mode = cadChoice("display_mode", CAD_DISPLAY_MODES, "source_first");
    payload.cad_notes_layout_mode = normalizeCadNotesLayoutMode(cadOutputValue("notes_layout_mode"));
    payload.cad_translation_font = cadChoice("translation_font", CAD_FONT_CHOICES, "compatible");
    payload.cad_output_version = cadChoice("output_version", CAD_OUTPUT_VERSIONS, "source");
    payload.cad_outside_order = cadOutsideOrder().join(",");
    // 没存过（旧设置）按默认开。
    payload.cad_shrink_source = cadOutputValue("shrink_source") !== false;
    payload.cad_layered_default = cadChoice("layered_default", CAD_LAYERED_DEFAULTS, "bilingual");
    payload.cad_layered_lock_others = cadOutputValue("layered_lock_others") === true;
    payload.cad_locked_blocks = cadLockText("blocks");
    payload.cad_locked_layers = cadLockText("layers");
    if (st.useCustomOutputDir && st.customOutputDir.trim()) payload.cad_output_dir = normalizeUserPath(st.customOutputDir);
    if (st.cadResumeDir) payload.resume_output_dir = normalizeUserPath(st.cadResumeDir);
  }
  return payload;
}

async function startTask(surface: Surface, st: SurfaceState): Promise<void> {
  if (!st.sourcePath.trim() || !st.selected.size) return;
  // 开始翻译后不再逐张统计：任务自己会转换（扫描时已转好的直接从缓存取）。
  if (surface === "cad" && cadInspect.running) cancelCadInspection(st);
  // 更新已装好但还没重启时,新任务的组件加载可能按旧偏移读到新二进制而失败,
  // 报错文案还会带偏方向(高-12)——第一次新建任务先拦一下,提醒重启。
  // 「仍要开始」重新走 startTask:警告已消费,这次会直接放行,后续守卫照常跑。
  if (consumePendingRestartWarning()) {
    openRestartBeforeTaskModal(() => void startTask(surface, st));
    return;
  }
  if (surface !== "pdf" && st.sourceLang !== "auto" && st.sourceLang === st.targetLang) {
    showToast({ message: t("源语言与目标语言相同，请重新选择。"), error: true });
    return;
  }
  if (surface === "cad") {
    const blocked = st.files.filter((f) => st.selected.has(f.path) && isRisky("cad", f)).length;
    if (blocked > 0) {
      openModal({
        tone: "warn",
        icon: "warn",
        title: t("需要先连接图纸转换工具"),
        body: [
          t("所选文件中有 {0} 个 DWG 图纸。DWG 需先通过转换工具转换为 DXF，才能翻译和写回。", blocked),
          t("可在「扩展 → 组件」中连接图纸转换工具后重新扫描，或取消勾选这些 DWG，仅翻译 DXF。"),
        ],
        actions: [{ label: t("取消") }, { label: t("打开组件"), variant: "primary", onClick: () => navigate("plugins", { focus: "oda" }) }],
      });
      return;
    }
  }
  if (surface === "excel") {
    const riskyCount = st.files.filter((f) => st.selected.has(f.path) && isRisky("excel", f)).length;
    if (riskyCount > 0 && !st.allowXlsFallback) {
      showCompatibilityModal(surface, st, riskyCount);
      return;
    }
  }
  if (surface === "word") {
    const riskyCount = st.files.filter((f) => st.selected.has(f.path) && isRisky("word", f)).length;
    if (riskyCount > 0 && !st.allowDocFallback) {
      showCompatibilityModal(surface, st, riskyCount);
      return;
    }
    // 修订处数要先数出来：读取时没数的文件（大文档）先数完再问。
    if (!(await countBeforeStart(surface, st))) return;
    // 未接受的修订：开始前必须让用户决定怎么处理（样张②/④）。默认跳过，最不容易出错。
    if (!nextRevisionDecision(st)) return;
  }
  await submitAfterResumeCheck(surface, st);
}

/** 开始前的续译检测，再预检提交。
 *  上一次任务没有干净地跑完（停止、失败、中断、有问题）又直接点「开始翻译」：先做一遍
 *  「重新扫描」那套续译检测。以前续译弹窗只在重新扫描后出现，停止后点开始会整份从头
 *  重翻，已经付过钱的部分再花一遍。确实有翻了一半的文件才弹窗，其余照常开始。
 *  .xls / .doc 转换方式弹窗的按钮也走这里——直接预检提交会把这道检测绕过去。 */
export async function submitAfterResumeCheck(surface: Surface, st: SurfaceState): Promise<void> {
  const lastState = st.task?.task.terminal ? st.task.task.state : null;
  if ((surface === "excel" || surface === "word") && st.resumeDecision === null && lastState && lastState !== "done") {
    if (submittingSurfaces.has(surface)) return;
    submittingSurfaces.add(surface);
    rerender(surface);
    let detected: PreviousOutput | null = null;
    try {
      detected = await detectPreviousOutputForStart(surface, st);
    } finally {
      submittingSurfaces.delete(surface);
      rerender(surface);
    }
    if (detected && detected.summary.partial > 0) {
      st.resumeInfo = detected;
      st.resumeDetectedLang = detected.target_lang || st.targetLang;
      // 直接默认走断点续译，不弹阻断弹窗；用户如需重翻可在文件表顶部内联条一键切换。
      if (canAutoResume(surface, detected)) {
        st.resumeDecision = "resume";
        st.resumeNoticeDismissed = false;
        forceUntranslatedToggle(surface, st);
      }
    }
  }
  await preflightAndSubmit(surface, st);
}

/** 转换方式选完以后接着走启动流程：Word 还要先问未接受的修订怎么处理，不能跳过这一问。 */
async function continueAfterCompatibility(surface: Surface, st: SurfaceState): Promise<void> {
  if (surface === "word" && !(await countBeforeStart(surface, st))) return;
  if (surface === "word" && !nextRevisionDecision(st)) return;
  void submitAfterResumeCheck(surface, st);
}

/** 开始前把选中的、读取时没数的文件数完（只有 Word 需要）。期间占住提交锁，按钮显示忙。 */
async function countBeforeStart(surface: Surface, st: SurfaceState): Promise<boolean> {
  if (submittingSurfaces.has(surface)) return false;
  submittingSurfaces.add(surface);
  rerender(surface);
  let finished = false;
  try {
    finished = await ensureCountedBeforeStart(surface, st);
  } finally {
    submittingSurfaces.delete(surface);
    rerender(surface);
  }
  if (!finished) showToast({ message: t("统计已停止，未开始翻译。") });
  return finished;
}

function showCompatibilityModal(surface: Surface, st: SurfaceState, count: number): void {
  const legacyExt = surface === "excel" ? ".xls" : ".doc";
  const finalExt = surface === "excel" ? ".xlsx" : ".docx";
  const appName = surface === "excel" ? "Excel" : "Word";
  openModal({
    tone: "warn",
    icon: "warn",
    title: t("{0} 转换方式确认", legacyExt),
    body:
      surface === "excel"
        ? [
            t("已选择 {0} 个旧版 .xls 文件，最终结果统一输出为 .xlsx。", count),
            t("源文件不会被修改：公式、宏和样式均完整保留在原 .xls 文件中，可随时打开对照。以下选择仅影响翻译输出的新文件。"),
            t("优先高保真：使用本机 Excel 转换，样式、合并单元格、图片和图表完整带入输出；若未安装 Excel、未允许 Translator 控制 Excel 或某个文件转换失败，该文件将标记为失败，其他文件照常处理，不会自动改用兼容转换。"),
            st.libreofficeAvailable
              ? t("允许兼容转换：未安装 Excel 时也可翻译。已在本机检测到 LibreOffice，将使用其进行转换，公式、样式和合并单元格通常可以保留（图表、图片可能有差异）。此选择仅对本次任务生效。")
              : t("允许兼容转换：未安装 Excel 时也可翻译，但输出文件中的公式将变为计算结果，样式、合并单元格、图片和图表不会保留。此选择仅对本次任务生效。安装免费的 LibreOffice 后，兼容转换也可保留公式与样式。"),
          ]
        : [
            t("已选择 {0} 个旧版 {1} 文件。最终结果统一输出为 {2}，源文件不会被改写。", count, legacyExt, finalExt),
            t("优先高保真：使用本机 {0} 转换，排版完整保留；若未安装 {0}、未允许 Translator 控制 {0} 或某个文件转换失败，该文件将标记为失败，其他文件照常处理，不会自动改用兼容转换。", appName),
            t("允许兼容转换：高保真转换不可用时继续翻译，但复杂样式、合并单元格、图片、图表和宏可能无法完整保留。此选择仅对本次任务生效。"),
          ],
    // 主按钮给「优先高保真」：它是不会损失内容的那一个。默认高亮有损选项，等于
    // 替用户默认接受丢样式、丢图片、丢宏——回车一按就丢了，而且事后看不出丢了什么。
    actions: [
      { label: t("取消") },
      {
        label: t("允许兼容转换"),
        onClick: () => {
          if (surface === "excel") st.allowXlsFallback = true;
          else st.allowDocFallback = true;
          void continueAfterCompatibility(surface, st);
        },
      },
      {
        label: t("优先高保真"),
        variant: "primary",
        onClick: () => {
          if (surface === "excel") st.allowXlsFallback = false;
          else st.allowDocFallback = false;
          void continueAfterCompatibility(surface, st);
        },
      },
    ],
  });
}

// ---------------------------------------------------------------------------
// Word：未接受的修订（样张②③④）
//
// 扫描时已经数出每个文件有几处未接受的修订。点「开始翻译」时如果有选中文件带着
// 修订，就不能替他做主——「先处理修订」和「修订一起翻译」差着原件会不会被改动，
// 所以先问一句，默认「跳过修订，只翻译其余部分」（不改动修订内容，最不容易出错）。
// ---------------------------------------------------------------------------

/** 这批里被选中、且带未接受修订的文件，按「修订处数从多到少」排。 */
function filesWithRevisions(st: SurfaceState): Array<{ file: FileItem; count: number }> {
  return st.files
    .filter((file) => st.selected.has(file.path))
    .map((file) => ({ file, count: num(file.tracked_change_count) }))
    .filter((entry) => entry.count > 0)
    .sort((a, b) => b.count - a.count);
}

/** 开始前的修订处理决定。返回 true 表示可以接着走启动流程；false 表示弹窗已经开了，
 *  等用户在弹窗里决定（决定完会自己接着往下走）。 */
function nextRevisionDecision(st: SurfaceState): boolean {
  const entries = filesWithRevisions(st);
  if (!entries.length) {
    // 这次没有要问的：上一次在弹窗里选的「修订一起翻译」不能带到这一批。
    st.revisionMode = "skip";
    return true;
  }
  showRevisionModal(st, entries);
  return false;
}

/** 预检加提交合起来要跑好几个来回，这段时间里按钮还是可点的。第二次点击最终会被
 *  后端的串行化挡下来返回 409，用户看到的是一条看不懂的报错——所以在这里就拦住。 */
const submittingSurfaces = new Set<Surface>();
const submitFailures = new Set<Surface>();

export async function preflightAndSubmit(
  surface: Surface,
  st: SurfaceState,
  overrides: JsonObject = {},
): Promise<void> {
  if (submittingSurfaces.has(surface)) return;
  // 真要提交了才停掉逐个统计（任务自己会读每个文件）；前面的检查拦下来的话统计照常继续。
  if (surface !== "cad") cancelSourceInspection(surface);
  submittingSurfaces.add(surface);
  submitFailures.delete(surface);
  rerender(surface);
  const payload = { ...buildPayload(surface, st), ...overrides };
  try {
    const c = await getClient();
    const preflight = await c.preflightTask(payload);
    // 多任务共用同一条连接时直接放行由后端调度器分配速率，不再弹出阻断确认框。
    const token = preflight.requires_confirmation ? (preflight.confirmation_token ?? "") : "";
    await sendTaskStart(surface, st, payload, token);
    if (preflight.requires_confirmation) {
      showToast({ message: t("与运行中任务共用连接，将自动分配请求速率。") });
    }
  } catch (error) {
    noteStartFailure(surface, error);
    showStartBlockedModal(surface, st, payload, error);
  } finally {
    submittingSurfaces.delete(surface);
    rerender(surface);
  }
}

/** 模型还没配好时后端给的拦截原因（api/task_contracts.py 的 REASON_*_MODEL_MISSING），
 *  值是「设置 › 模型服务」里对应的角色。 */
export const MODEL_MISSING_ROLE: Record<string, string> = {
  translation_model_missing: "translation",
  image_model_missing: "image",
  // 逐页审核用统一与复核的模型（v44 起没有单独的审核设置卡）。
  pdf_review_model_missing: "cleaner",
};

/** 开始前检查拦下、弹窗里给了出路的几种原因（workspace-start-blocked.ts）：任务还没开始，
 *  算不上启动失败。缺「PDF 处理组件」那条在弹窗里点「取消」后，按钮曾变成「重试启动」，
 *  看着像出过错（Mac 验证 #33）。 */
const START_BLOCK_REASONS = new Set([
  "pdf_component_missing",
  "pdf_component_missing_no_image",
  "pdf_review_no_image_input",
  "pdf_review_image_unseen",
  "pdf_review_model_unavailable",
]);

/** 启动没成功时记一笔，开始按钮会改叫「重试启动」。没配模型、开始前检查拦下的都不算：
 *  那一次什么都还没试过，按钮照旧叫「开始翻译」，出路在弹窗的按钮里。 */
function noteStartFailure(surface: Surface, error: unknown): void {
  const reason = apiErrorReason(error);
  if (MODEL_MISSING_ROLE[reason] || START_BLOCK_REASONS.has(reason)) submitFailures.delete(surface);
  else submitFailures.add(surface);
}

async function sendTaskStart(surface: Surface, st: SurfaceState, payload: JsonObject, confirmationToken = ""): Promise<void> {
  try {
    const c = await getClient();
    const body = confirmationToken ? { ...payload, confirmation_token: confirmationToken } : payload;
    const task = await c.request<TaskStatus>("/api/tasks", { method: "POST", body: JSON.stringify(body) });
    adoptStartedTask(surface, task);
  } catch (error) {
    noteStartFailure(surface, error);
    // 真正启动这一步会把前置校验再跑一遍（设置可能在弹窗开着的时候被改了），所以同一批
    // 「有出路的拦截」也会从这里出来，走同一个弹窗。
    showStartBlockedModal(surface, st, payload, error);
  }
}

/** 任务建好之后接到这一页上：进度、逐文件状态、事件订阅。本页开始和「翻译」页一起开始都走这里。 */
export function adoptStartedTask(surface: Surface, task: TaskStatus): void {
  const st = stateOf(surface);
  submitFailures.delete(surface);
  focusTask(surface, task);
  noteTaskStarted(task);
  st.showBanner = false;
  st.fileOutcomes = new Map();
  st.cadResumeDir = "";
  initFileStages(st);
  if (task.terminal) finishTask(surface, task);
  else {
    rerender(surface);
    watchTask(surface);
  }
  if (surface === "pdf") void fetchPdfPagesSnapshot(surface, task.task_id);
}

function focusTask(surface: Surface, task: TaskStatus): void {
  const st = stateOf(surface);
  rememberTaskContext(st, task.task_id);
  // 切回页面或重开程序接管一个跑到一半的任务时，进度从任务快照里接上，而不是从 0 重新爬。
  const progress = record(task.progress);
  const phase = splitPhaseName(redactedText(progress.phase_name, ""));
  st.task?.watcher?.abort();
  st.task = {
    task,
    logs: [],
    phaseName: phase.detail,
    stageName: phase.stage,
    percent: Math.min(100, Math.max(0, num(progress.overall_percent, 0))),
    phaseIndex: num(progress.phase_index, 0),
    phaseTotal: num(progress.phase_total, 0),
    stageNames: new Map(phase.stage && num(progress.phase_index) > 0 ? [[num(progress.phase_index), phase.stage]] : []),
    streamState: "connected",
    lastEventAt: Date.now(),
    fileProgress: reduceFileProgress(new Map(), task.file_progress),
  };
  st.lastTaskId = task.task_id;
  startSilenceTicker(surface);
}

/** 静默计时器：任务在跑但没有事件进来时，每 5 秒重画一次，让「已等待 N 秒」这句话
 *  自己走动。任务一到终态就停——不留一个空转的 interval。 */
const silenceTickers = new Map<Surface, number>();

function startSilenceTicker(surface: Surface): void {
  if (silenceTickers.has(surface)) return;
  silenceTickers.set(surface, window.setInterval(() => {
    const local = stateOf(surface).task;
    if (!local || local.task.terminal) {
      stopSilenceTicker(surface);
      return;
    }
    // 只有真的静默下来才重画；有事件在流动时 rerender 已经被事件驱动了。
    if (silenceSeconds(local) >= SILENCE_NOTICE_SECONDS) rerender(surface);
  }, 5000));
}

function stopSilenceTicker(surface: Surface): void {
  const handle = silenceTickers.get(surface);
  if (handle !== undefined) {
    window.clearInterval(handle);
    silenceTickers.delete(surface);
  }
}

/** 多久没消息才值得说一句。低于这个数的空白属于正常节奏，报出来只是噪音。 */
const SILENCE_NOTICE_SECONDS = 20;

function silenceSeconds(local: LocalTask): number {
  return Math.max(0, Math.round((Date.now() - local.lastEventAt) / 1000));
}

function initFileStages(st: SurfaceState): void {
  const local = st.task;
  if (!local) return;
  for (const file of st.files) {
    if (st.selected.has(file.path) && file.file_id && !local.fileProgress.has(file.file_id)) {
      local.fileProgress.set(file.file_id, { file_id: file.file_id, name: file.name ?? "", relative_path: file.relative_path ?? "", state: "waiting", phase: "", completed: 0, total: 0, result: {}, revision: 0 });
    }
  }
}

// ---------------------------------------------------------------------------
// SSE 订阅
// ---------------------------------------------------------------------------

function watchTask(surface: Surface): void {
  const st = stateOf(surface);
  const local = st.task;
  if (!local || local.watcher || local.task.terminal) return;
  const watcher = new AbortController();
  local.watcher = watcher;
  const taskId = local.task.task_id;
  void (async () => {
    try {
      const c = await getClient();
      await c.streamTask(taskId, (event) => {
        if (stateOf(surface).task === local) handleTaskEvent(surface, taskId, event);
      }, {
        signal: watcher.signal,
        onConnectionState: (state) => {
          if (stateOf(surface).task !== local) return;
          const wasReconnecting = stateOf(surface).task!.streamState === "reconnecting";
          stateOf(surface).task!.streamState = state;
          rerender(surface);
          if (wasReconnecting && state === "connected") void refetchTask(surface, taskId).catch(() => undefined);
        },
      });
      if (stateOf(surface).task === local && !local.task.terminal) {
        await refetchTask(surface, taskId);
      }
    } catch {
      if (stateOf(surface).task !== local) return;
      await refetchTask(surface, taskId).catch(() => {
        if (stateOf(surface).task === local) markTaskInterrupted(surface, taskId);
      });
    } finally {
      if (local.watcher === watcher) local.watcher = undefined;
    }
  })();
}

/** 终态任务的结果被单页重新生成 / 换回上一版改过之后，重新取一次任务，横幅和文件行跟着换。 */
export async function refreshTerminalTask(surface: Surface, taskId: string): Promise<void> {
  try {
    await refetchTask(surface, taskId);
  } catch {
    // 取不到就留着旧横幅：逐页表本身已经是新快照，下次打开任务会再取。
  }
}

async function refetchTask(surface: Surface, taskId: string): Promise<void> {
  const local = stateOf(surface).task;
  const c = await getClient();
  const task = await c.getTask(taskId);
  if (!local || stateOf(surface).task !== local || local.task.task_id !== taskId) return;
  if (stateOf(surface).task!.task.terminal && !task.terminal && stateOf(surface).task!.task.state !== "interrupted") return;
  stateOf(surface).task!.task = task;
  stateOf(surface).task!.fileProgress = reduceFileProgress(stateOf(surface).task!.fileProgress, task.file_progress);
  // 终态前把最后一次逐页快照拉齐，保证「查看对比」在任务结束后仍能用上最新数据。
  if (surface === "pdf") await fetchPdfPagesSnapshot(surface, taskId);
  if (task.terminal) finishTask(surface, task);
  else rerender(surface);
}

function markTaskInterrupted(surface: Surface, taskId: string): void {
  const st = stateOf(surface);
  const local = st.task;
  if (!local || local.task.task_id !== taskId) return;
  local.task = { ...local.task, state: "interrupted", terminal: true };
  local.phaseName = t("翻译服务意外重启或应用异常退出，此任务无法继续。已生成的文件仍保留在输出目录中；如有需要，请重新开始翻译。");
  showToast({ message: t("与后台服务的连接已断开，此任务已标记为应用中断。"), error: true });
  finishTask(surface, local.task);
  if (surface === "pdf") void fetchPdfPagesSnapshot(surface, taskId, { silent: true });
}

function handleTaskEvent(surface: Surface, taskId: string, event: SseEvent): void {
  const st = stateOf(surface);
  const local = st.task;
  if (!local || local.task.task_id !== taskId) return;
  local.lastEventAt = Date.now();
  const data = event.data;
  switch (event.type) {
    case "log": {
      // 同一任务的快照和事件流按编号递增。只跳过旧日志，其他事件仍需重放。
      if (event.id > 0 && event.id <= (local.logs.at(-1)?.eventId ?? 0)) return;
      local.logs.push({
        seq: nextLogSeq++, eventId: event.id,
        time: formatTime(num(data.ts, 0) || undefined),
        level: text(data.level, "info"), message: redactedText(data.message ?? data.text, ""),
      });
      // 数组本身也要封顶，不然长任务跑几个小时会攒出一条越来越长的内存记录——界面只展示
      // 最近 LOG_VIEW_LIMIT 条，这里索性同步截断，省得两处上限不一致。
      if (local.logs.length > LOG_VIEW_LIMIT) local.logs.splice(0, local.logs.length - LOG_VIEW_LIMIT);
      break;
    }
    case "progress": {
      if (data.phase_name !== undefined) {
        // 阶段名只进标签；标题留给状态句（「正在查找记忆库里已有的译文…」），不再被
        // 光秃秃的「翻译」两个字来回覆盖。CAD 没有状态句，后半句随进度事件一起来。
        const phase = splitPhaseName(redactedText(data.phase_name, ""));
        if (phase.stage) local.stageName = phase.stage;
        if (phase.detail && !holdsStatePhase(local)) local.phaseName = phase.detail;
      }
      const done = num(data.step_done);
      const total = num(data.step_total);
      if (local.task.state === "stopping") {
        // 停止时 Excel / Word 会把没翻完的部分跳过、直接进入最后的写文件阶段，后端按阶段
        // 权重折算，进度条会从 29% 一下跳到 80%，然后在那儿停十几秒——看上去像快跑完了。
        // 停止期间进度条留在点停止时的位置，标题改说正在做什么。
        // 认阶段名而不是「最后一个阶段」：Excel 开了调整行高时共 4 个阶段，写文件是第 3 个。
        const writing = splitPhaseName(redactedText(data.phase_name, "")).stage === "生成文件"; // i18n-ignore 比较后端原文阶段名
        if ((surface === "excel" || surface === "word") && writing && total > 0) {
          local.phaseName = t("正在停止：写入已翻译的部分（{0}/{1} 个文件）", Math.min(done, total), total);
        }
        break;
      }
      // step_done/step_total 是**当前阶段**的步数。直接拿它当总进度，扫描一结束进度条
      // 就满格，后面还有翻译和生成两个阶段要跑——用户看到 100% 却还在等，只能理解成卡住。
      // 事件里带着 phase_index/phase_total，用它把阶段内进度折算到整条进度上。
      const phaseIndex = num(data.phase_index);
      const phaseTotal = num(data.phase_total);
      if (phaseIndex > 0) local.phaseIndex = phaseIndex;
      if (phaseTotal > 0) local.phaseTotal = phaseTotal;
      const stageName = splitPhaseName(redactedText(data.phase_name, "")).stage;
      if (phaseIndex > 0 && stageName) local.stageNames.set(phaseIndex, stageName);
      const withinPhase = total > 0 ? Math.min(1, done / total) : 0;
      const overall = Number(data.overall_percent);
      if (Number.isFinite(overall)) {
        // 后端按各页面每个阶段的实际耗时比例折算好的总进度（api/task_manager.py
        // 的 _PHASE_WEIGHTS）。按阶段平均分的话，PDF 整个翻页过程都卡在 25%~50%。
        local.percent = Math.min(100, Math.max(0, overall));
      } else if (phaseTotal > 0 && phaseIndex > 0) {
        local.percent = Math.min(100, ((phaseIndex - 1 + withinPhase) / phaseTotal) * 100);
      } else if (total > 0) {
        local.percent = withinPhase * 100;
      }
      break;
    }
    case "status": {
      const phase = statusPhaseText(redactedText(data.phase_desc, local.phaseName));
      // 说的正是当前暂停/停止状态的句子（「正在停止任务：等待 2 页完成…」）照常显示。
      if (!holdsStatePhase(local) || STATE_PHASE_KEYWORD[local.task.state]?.test(phase)) local.phaseName = phase;
      break;
    }
    case "file_progress": {
      local.fileProgress = reduceFileProgress(local.fileProgress, data as unknown as FileProgress);
      if (surface === "pdf") schedulePdfSnapshotRefresh(surface, taskId);
      break;
    }
    // 这几个事件都带着后端已经改好的任务状态（data.state），必须同步到本地：
    // 底栏按钮、进度条颜色、顶栏、文件状态全都看 local.task.state。
    case "stopping":
      syncEventState(local, data, "stopping");
      // 这个事件只在用户要求停止时才有。任务状态是开始时拿到的那份，stop_requested 还是 false；
      // 不在这里记下，结束横幅就认不出「是用户自己停的」，会把剩余数量说两遍（Excel 还说成「段」）。
      if (!local.task.terminal) local.task = { ...local.task, stop_requested: true };
      local.phaseName = t("正在停止…");
      break;
    case "pausing":
      syncEventState(local, data, "pausing");
      local.phaseName = surface === "cad" || isExtSurface(surface) ? t("正在暂停：待已发送的请求返回后暂停") : t("正在暂停：已开始的页面完成后暂停");
      break;
    case "paused":
      syncEventState(local, data, "paused");
      local.phaseName = surface === "cad" || isExtSurface(surface) ? t("已暂停，不再发出新的翻译请求") : t("已暂停，不再开始新的页面");
      if (surface === "pdf") void fetchPdfPagesSnapshot(surface, taskId);
      break;
    case "resumed":
      syncEventState(local, data, "running");
      local.phaseName = surface === "cad" || isExtSurface(surface) ? t("正在继续翻译") : t("正在继续提交页面");
      if (surface === "pdf") void fetchPdfPagesSnapshot(surface, taskId);
      break;
    case "word_recovery":
      local.wordRecovery = data;
      break;
    case "pdf_page_recovery":
      local.pdfPageRecovery = data;
      // 跑起来之后每处理完一页都会来一条，合并刷新，别一条一个请求。
      schedulePdfSnapshotRefresh(surface, taskId);
      break;
    case "pdf_review":
      local.pdfReview = data;
      // 跑起来之后每处理完一页都会来一条，合并刷新，别一条一个请求。
      schedulePdfSnapshotRefresh(surface, taskId);
      break;
    case "pdf_page_action":
      // 没有聚合本地状态需要更新——这个事件纯粹是「去拉一次逐页快照」的信号。
      if (surface === "pdf") void fetchPdfPagesSnapshot(surface, taskId);
      break;
    case "done":
    case "completed_with_issues":
    case "error":
    case "stopped":
    case "interrupted": {
      local.task = { ...local.task, state: event.type as TaskStatus["state"], terminal: true, result: (data as JsonObject) ?? local.task.result };
      local.fileProgress = reduceFileProgress(local.fileProgress, (data as JsonObject).file_progress as never);
      // Per-file terminal state remains authoritative; task completion never promotes every file.
      if (surface === "pdf") void fetchPdfPagesSnapshot(surface, taskId);
      finishTask(surface, local.task);
      return;
    }
    default:
      break;
  }
  rerender(surface);
}

/** 暂停中/已暂停/正在停止时，进度卡片标题说的是这个状态本身（「已暂停提交新页面」）。
 *  这期间已提交的页还会陆续完成、继续发进度和状态句，不能让它们把标题改回「正在翻译…」，
 *  否则顶栏写着已暂停，卡片却像还在跑。 */
const STATE_PHASE_KEYWORD: Partial<Record<TaskStatus["state"], RegExp>> = {
  pausing: /暂停/, // i18n-ignore 对后端原文判断
  paused: /暂停/, // i18n-ignore 对后端原文判断
  stopping: /停止/, // i18n-ignore 对后端原文判断
};

function holdsStatePhase(local: LocalTask): boolean {
  const state = local.task.state;
  return state === "pausing" || state === "paused" || state === "stopping";
}

/** 后端的状态句都带着「状态：」前缀和「[阶段 2/3]」「[收尾中]」这样的标记（给命令行
 *  日志用的）。进度卡片的标题本身就是状态，阶段名另有标签，这些前缀在卡片上全是重复。 */
function statusPhaseText(value: string): string {
  return value.replace(/^\s*状态[:：]\s*/, "").replace(/^\s*\[(?:阶段\s*\d+\s*\/\s*\d+|收尾中)\]\s*/, ""); // i18n-ignore 去掉后端原文的前缀和阶段标记
}

/** progress 事件的 phase_name：Excel / Word / PDF 只有阶段名（「翻译」），CAD 是
 *  「阶段名 · 具体一步：第 i / N 个文件」（core/cad_task_runner.py 的 _progress）。 */
function splitPhaseName(value: string): { stage: string; detail: string } {
  const text = value.trim();
  const cut = text.indexOf(" · ");
  if (cut < 0) return { stage: text, detail: "" };
  return { stage: text.slice(0, cut).trim(), detail: text.slice(cut + 3).trim() };
}

function syncEventState(local: LocalTask, data: JsonObject, fallback: TaskStatus["state"]): void {
  if (local.task.terminal) return;
  const state = text(data.state, fallback) as TaskStatus["state"];
  local.task = { ...local.task, state };
}

function finishTask(surface: Surface, task: TaskStatus): void {
  const st = stateOf(surface);
  st.hasEverCompleted = true;
  closeStopModal(surface);
  syncDomainPreset(surface, st);
  // 任务一到终态就把续译状态整体清零：resume_output_dir 指向的是这次任务开始前的产物
  // 目录，这次任务自己刚写出的新产物根本不在那个目录里。不清空的话续译横幅还挂着
  // 「接着上次继续」，用户点「开始翻译」会把 buildPayload() 里的旧 resume_output_dir
  // 原样带上，把刚生成的内容当成「还没翻」重新翻一遍——重复花钱；而且文件表这时已经在
  // 显示这次任务的完成芯片，续译横幅还说着上一次的话，两处对不上。
  resetResumeState(st);
  // 开始时停掉的逐个统计（或刷新后恢复出来、还没数的行）：任务结束了接着数，
  // 不然这些行一直写「未统计」，要人点「继续统计」。只认真实的清单（历史记录没有原始路径）。
  if (!st.historyOnly) inspectPendingAfterScan(surface, st);
  const result = record(task.result);
  // 终态结果契约（core/*_task_runner.py 的 DoneMsg/ErrorMsg/StoppedMsg）没有 `summary`
  // 对象，也没有顶层 generated_count/review_count/auto_fixed_count——这些字段名在后端
  // 从未存在过。真实字段：`file_results[].success`（逐文件是否成功写出，三个 surface
  // 都有）、`review.total_count`（Excel/Word 才有；PDF 的 review 契约字段留空）、
  // `kpi.auto_recovered_text_count`（仅 Word 的严格重试/语义复核有这个概念）。缺失的
  // 字段一律按 0 处理，不用占位数字冒充「全部通过」。
  const fileResults = terminalFileResults(result);
  // 「产出了」不等于 success===true：需复核的文件同样写出了双语文件（后端给的
  // status 是 needs_review、output 是真实路径），把它算成失败会让横幅报出比输出
  // 目录里少的数字。反过来，失败的条目 output 是空字符串——这才是判断依据。
  st.fileOutcomes = new Map();
  let produced = 0;
  let failed = 0;
  // 同名（不同后缀）的文件会让「哪一行是哪个结果」无法判断，例如 report.xls 和
  // report.xlsx 的 name 都是 report。这种情况下宁可让那一行留在「未开始」，也不能
  // 在状态列上蒙一个可能张冠李戴的结论。
  const ambiguousNames = new Set<string>();
  const seenNames = new Set<string>();
  for (const file of st.files) {
    const key = fileOutcomeKey(fileLabel(file));
    if (!key) continue;
    if (seenNames.has(key)) ambiguousNames.add(key);
    seenNames.add(key);
  }
  for (const entry of fileResults) {
    const item = record(entry);
    const ok = fileResultProduced(item);
    if (ok) produced += 1;
    // 用户按停止时还没做完的文件不是失败，算在「还有 N 个没跑到」里：CAD 记为
    // status=stopped，Excel / Word 记为 status=unstarted。以前只认前者，Excel 停止后
    // 同一批文件会被说两遍——「3 个文件没能生成 · 还有 3 个文件没跑到」。
    else if (!fileResultNotReached(item)) failed += 1;
    const key = fileOutcomeKey(text(item.name));
    const fileId = text(item.file_id);
    if (key && !ambiguousNames.has(key)) {
      const pending = fileResultPendingReview(item);
      // 整份未翻译的文件不能只写「已生成」：文档确实写出来了，可里面一个字都没翻。
      // 这一行的说明沿用后端给的原话（`fully_skipped_oversize_message`）。
      const untranslated = ok && fileResultUntranslated(item);
      const notReached = !ok && fileResultNotReached(item);
      // 停止后写出的文件只翻了一部分（后端按续译检测同一口径数的格/段数）。绿色「已生成」
      // 会让人以为翻完了。
      const unfinished = ok && !untranslated ? num(item.unfinished_text_count) : 0;
      // 空表、只有数字的表：文件照样写出来了，但里面本来就没有要翻的字，得说一声。
      const nothingToTranslate = ok && !untranslated && item.source_text_count === 0;
      const label = notReached
        ? t("停止前未处理")
        : !ok
        ? t("未生成")
        : untranslated
          ? t("已生成 · 整份未翻译")
          : unfinished > 0
            ? (surface === "excel" ? t("部分翻译 · 剩余 {0} 个单元格", fmtNum(unfinished)) : t("部分翻译 · 剩余 {0} 段", fmtNum(unfinished)))
            : pending > 0
              ? t("已生成 · {0} 处需复核", pending)
              : nothingToTranslate
                ? t("已生成 · 没有需要翻译的文字")
                : t("已生成");
      st.fileOutcomes.set(key, {
        produced: ok,
        label,
        tone: ok && !untranslated && (unfinished > 0 || pending > 0) ? "warn" : undefined,
        detail: unfinished > 0
          ? t("停止时该文件尚未翻译完成，未翻译的部分保留原文；点击上方「继续翻译」即可仅补译这些部分。")
          : (ok && !untranslated) || notReached
            ? ""
            : tx(redactedText(text(item.error, text(item.detail)), t("没有说明原因。"))),
      });
    }
    if (fileId) {
      if (key && !ambiguousNames.has(key)) {
        const outcome = st.fileOutcomes.get(key);
        if (outcome) st.fileOutcomes.set(fileId, outcome);
      }
    }
  }
  // stopped 不能跟 error/interrupted 分开对待：PDF 任务停在预处理阶段（还没真正开始
  // 翻译第一页）时，file_results 会是空数组——一个字节都没写出来过。Excel/Word 的停止
  // 路径无论如何都会给每个文件补一条 unstarted 记录，fileResults 从不为空，不会走到
  // 这个兜底分支；只有 PDF 这条路会。此时唯一诚实的数字是 0，不是「选中了多少个文件」
  // ——选中只代表打算翻，不代表已经产出，退回 st.selected.size 会把「已停止」说成
  // 「已生成 N 个文件、全部通过」，实际一个文件都没写出来。
  const stateNotProduced = task.state === "error" || task.state === "interrupted" || task.state === "stopped";
  const generated = fileResults.length > 0 ? produced : stateNotProduced ? 0 : st.selected.size;
  // total_count 数的是全部结果项，里面混着用户不用管的两类：severity=resolved（后端
  // 已经自动修好）和 severity=info（按设计如此、去 Word 里刷一下就行的提示，比如自动
  // 目录）。照抄总数，一份只有目录提示的正常文档会在这一屏顶着黄横幅写「1 处需复核」，
  // 而同一个任务在任务中心已经显示成「提示 1」——同一件事两屏两种说法。
  // counts 只有 Word 那一路按 severity 分桶，Excel 按 category 分桶；认不出分桶就按
  // 总数算，宁可多报也不漏报。
  const reviewCounts = record(record(result.review).counts);
  const countsBucketed = ["needs_review", "resolved", "info"].some((key) => key in reviewCounts);
  // counts 只有 Word 那一路按 severity 分桶（Excel 按 category 分桶，PDF 不填）。
  // 分不出桶就退回逐条 issue 自己带的 severity——Excel 的 quality_issues 同样带
  // severity，任务中心正是照它把「提示」从待办里摘出去的（tasks.ts 的 reviewRows）。
  // 这一步不做的话，一次只触发了「残留序号已自动修复」的 Excel 任务，在任务中心是
  // 中性的「提示 1」，切到这一屏却是黄底的「完成但有问题」——同一件事两屏两种说法，
  // 正是这次要消灭的那类矛盾。
  const issues = Array.isArray(result.issues) ? result.issues.map((raw) => text(record(raw).severity)) : [];
  const issuesBucketed = issues.length > 0 && issues.every((severity) => severity !== "");
  const severityBucketed = countsBucketed || issuesBucketed;
  // PPT、字幕没有 issues，说明写在 review.items 里。
  const marks = record(result.review).items;
  const noted = issues.length || !Array.isArray(marks) ? issues : marks.map((raw) => text(record(raw).severity));
  const hints = countsBucketed
    ? num(reviewCounts.info)
    : noted.filter((severity) => severity === "info").length;
  // 待办数只认一个来源，不许把 issues 加进来：Excel 里判「同格译文不是这一格的译文」
  // 既写一条 issue、又给那一格上底色（core/task_runner.py 的 _set_excel_review_mark），
  // 两边一相加，一格问题会被说成两处。issues 只用来判「还有没有待办」，不用来计数。
  const openIssues = countsBucketed ? 0 : issues.filter(
    (severity) => severity !== "resolved" && severity !== "info",
  ).length;
  const review = countsBucketed
    ? Math.max(0, num(record(result.review).total_count) - num(reviewCounts.resolved) - hints)
    : num(record(result.review).total_count);
  const autoFixed = num(record(result.kpi).auto_recovered_text_count);
  const outputPath = text(result.output_dir, st.sourcePath);
  st.lastOutputPath = outputPath;
  const clauses: string[] = [];
  // 结束后单页重新生成过：先说这一页现在怎样。重新生成成功时任务结果、需复核计数已经
  // 按新页刷新（api/task_manager.py 的 _apply_page_action_patch），下面几句跟着变；
  // 新结果仍没过检查、或重新生成没成功（保留了上一版）就照实说，不说「已重新生成」了事。
  const rerun = surface === "pdf" ? st.task?.lastPageRerun : undefined;
  if (rerun) {
    clauses.push(
      !rerun.ok
        ? t("第 {0} 页重新生成未成功，已保留上一版", rerun.pageNumber)
        : rerun.needsReview
          ? t("第 {0} 页已重新生成，仍需复核", rerun.pageNumber)
          : t("第 {0} 页已重新生成", rerun.pageNumber),
    );
  }
  // 「按设定没翻的内容」要跟在生成结果后面一起说。横幅只给总数，逐文件的明细在运行卡片
  // 的文件列表上（buildFileSkipChips），完整边界在任务日志和报告里。
  const skippedOversizePages = producedFileResultTotal(result, "skipped_oversize_page_count");
  const protectedParagraphs = frontMatterTotal(result);
  // PDF 的问题是按页记的，而且那一路不填 review.total_count（那是 Excel / Word 的字段）。
  // 只看 review 的话，一份「4 页全是占位页」的任务小结照样会写「全部通过」，而下面的
  // 清单同时写着「已生成 · 4 处需复核」——同一屏上两句话互相打脸。
  // 相加的两个数必须互不重叠。review_failed_page_count 和 quality_flagged_page_count 都会
  // 和 placeholder_page_count 撞在同一页上（审核没通过的页有一半是直接退回占位页的，质检
  // 标记也留在退回前的最后一次尝试上），三个一相加就会把一页坏页说成两三页。后端为此单独
  // 给了 suspect_adopted_page_count——「有疑点但仍然采用」的页，与占位页严格互斥。
  const placeholderPages = producedFileResultTotal(result, "placeholder_page_count");
  const suspectPages = producedFileResultTotal(result, "suspect_adopted_page_count");
  const pageProblems = placeholderPages + suspectPages;
  // 同样只算真的写出了文档的文件：横幅那句是「其中 N 个文件整份都是 A3+」，「其中」指的是
  // 已生成的那几个。一份全是 A3+ 却在合成输出时失败的文件既没生成、又满足「整份未翻译」，
  // 不过滤就会出现「1 个文件没能生成 · 其中 1 个文件整份都是 A3+」——没有「其中」可言。
  const untranslatedFiles = terminalFileResults(result).filter(
    (entry) => fileResultProduced(entry) && fileResultUntranslated(entry),
  ).length;
  // 没能生成的文件排在最前面：其余小结说的都是「做到了什么」，这一句说的是
  // 「有东西没拿到」，它决定用户下一步要不要重跑。
  if (failed > 0) clauses.push(t("{0} 个文件未能生成", failed));
  // 接口一直限流时后端会先把翻好的部分写出去、其余保留原文（rate_limited_partial）。
  // 只说「N 处需复核」，用户会以为是译文质量问题挨格去看；要直说是限流没翻完、等会儿续译。
  const rateLimited = Array.isArray(result.issues)
    ? result.issues.map(record).find((issue) => text(issue.type) === "rate_limited_partial")
    : undefined;
  if (rateLimited) clauses.push(t("服务持续限流，{0} 处尚未翻译，请稍后使用「继续上次翻译」补译", num(rateLimited.count)));
  // 审核模型在任务中途确认不能识别图片，后面的页没再送审（core/image_input_check.py 的保底）。
  // 这时不能说「全部通过」：没审的页谁也没判过。
  const reviewSwitchedOff = Array.isArray(result.issues)
    && result.issues.map(record).some((issue) => text(issue.kind) === "review_no_image_input");
  if (reviewSwitchedOff) clauses.push(t("逐页审核模型不能识别图片，之后的页面未审核"));
  const notCheckedPages = surface === "pdf" && !reviewSwitchedOff ? producedFileResultTotal(result, "not_checked_page_count") : 0;
  if (notCheckedPages > 0) clauses.push(t("{0} 页未能审核，请自己对照看一眼", notCheckedPages));
  // CAD 的待复核是按文件记的（逐文件 status=needs_review），没有 review.total_count。
  const reviewFiles = surface === "cad"
    ? fileResults.filter((entry) => fileResultProduced(entry) && fileResultPendingReview(entry) > 0).length
    : 0;
  if (reviewFiles > 0) clauses.push(t("{0} 个文件需复核", reviewFiles));
  // 占位页不是原页：那是程序自己画的一张失败占位页（白底红框、写着这一页没能生成译图），
  // 源页内容一个像素都不在上面。说成「已保留原页」会让用户去输出 PDF 里找原文。
  // 真正原样保留的只有「跳过 A3+」那一路——它从源 PDF 矢量直传，说法在下面那句。
  if (placeholderPages > 0) clauses.push(t("{0} 页未能生成译文，已插入占位页", placeholderPages));
  if (suspectPages > 0) clauses.push(t("{0} 页译文有疑点，已采用但建议复核", suspectPages));
  if (skippedOversizePages > 0) clauses.push(t("{0} 页按设置原样保留", skippedOversizePages));
  // 整份都被跳过的文件必须单独点名：它的输出文档跟源文件逐字节一样，一个字都没翻。
  // 后端为此把这种文件的 success 判成 false（见 _file_record_to_result），也在
  // _record_needs_review 里把它算作需复核；界面只说「跳过 N 页」的话，用户会以为
  // 那是一份翻好的文件里少翻了几页，而实际上整份都没动。
  // 「全部为 A3+」只说真被幅面跳过的文件。原位替换一处没换上、转 Word 失败等别的原因整份没翻的，
  // 只说没翻，原因在文件行和任务报告里——以前一律说成 A3+，A3 图纸识别失败也被说成幅面问题（反馈 #20）。
  const oversizeOnlyFiles = terminalFileResults(result).filter(
    (entry) => fileResultProduced(entry) && fileResultAllOversize(entry),
  ).length;
  if (oversizeOnlyFiles > 0) {
    clauses.push(t("其中 {0} 个文件每页都按设置原样保留，未翻译任何内容", oversizeOnlyFiles));
  }
  if (untranslatedFiles > oversizeOnlyFiles) {
    clauses.push(t("其中 {0} 个文件未翻译任何内容", untranslatedFiles - oversizeOnlyFiles));
  }
  if (protectedParagraphs > 0) clauses.push(t("保护开头 {0} 段未翻译", protectedParagraphs));
  if (review > 0) clauses.push(t("{0} 处需复核", review));
  // 提示不是待办，但也不能不说。Excel 的提示多是已自动修好的残留、只记录不改的写法差异，
  // Word 的自动目录要回 Word 按一下 F9——各条该怎么办写在报告里，这里只报条数、指去报告，
  // 不说「需手动处理」：绿色结果卡上挂这四个字，读起来像还有事要做（maple 10-17 定）。
  if (hints > 0) clauses.push(t("{0} 条提示，详见报告", hints));
  // 中途换过连接就明说：这一半译文出自另一家服务商，用户回头比质量、查账单都要知道。
  // 详细的切换时刻和原因在任务中心的快照行里。
  const switchCount = num(record(result.connections).switch_count);
  if (switchCount > 0) {
    const finalLabel = text(record(result.connections).final_label);
    clauses.push(finalLabel ? t("中途切换了连接，后续部分由「{0}」完成", finalLabel) : t("中途切换连接 {0} 次", switchCount));
  }
  if (autoFixed > 0) clauses.push(t("{0} 处已自动处理", autoFixed));
  // 停止且真有内容没跑到时，横幅要报出「还剩多少」——不然用户只知道自己点了停止，
  // 不知道停在了哪、值不值得重新跑。字段名照抄任务中心已经在用的口径（tasks.ts）：
  // PDF 按页算（kpi.unstarted_page_count，core/pdf_image_translation.py 的 _done_kpi），
  // Excel/Word 按文件算（kpi.unstarted_file_count，core/task_runner.py 的
  // _build_result_contract）。两个字段不会同时非零，谁非空就报谁；旧任务记录没有这
  // 两个字段时 num() 按 0 处理，不会显示这一句——不是新字段就必须报数。
  // Word 是先整批翻完再逐个写文件，停止时每个文件都会写出来，「没跑到的文件」恒为 0；
  // 没翻到的是段落（kpi.unstarted_text_count），它们保留原文留给续译。不报这个数，
  // 横幅会在三分之二段落还是原文时写「其余全部通过」。
  const unfinishedRaw = record(result.kpi).unstarted_text_count;
  const unfinishedTexts = task.state === "stopped" ? num(unfinishedRaw) : 0;
  // Excel / Word 停止后数不出产物里还剩多少原文时，后端不写这个键（不是 0）。
  // 不知道就不能说「全部翻完」「全部通过」。
  const unfinishedUnknown = task.state === "stopped"
    && (surface === "excel" || surface === "word")
    && typeof unfinishedRaw !== "number";
  if (task.state === "stopped") {
    const unfinishedPages = num(record(result.kpi).unstarted_page_count);
    const unfinishedFiles = num(record(result.kpi).unstarted_file_count);
    if (unfinishedPages > 0) clauses.push(t("尚有 {0} 页未处理", unfinishedPages));
    else if (unfinishedFiles > 0) clauses.push(t("尚有 {0} 个文件未处理", unfinishedFiles));
    if (unfinishedTexts > 0) clauses.push(t("尚有 {0} 段未翻译，已保留原文，可继续翻译", unfinishedTexts));
  }
  // 按了「安全停止」、但在飞的页刚好全部跑完时，任务照常走完成分支。不点这一句的话，
  // 屏幕上只剩「已完成 · 全部通过」，用户不知道自己那一下有没有截掉内容（只有运行日志
  // 里有一条 WARN）。
  const stopInfo = record(result.stop);
  if (stopInfo.requested === true && stopInfo.truncated === false) {
    clauses.push(t("请求停止时所有页面均已完成，没有内容被截断"));
  }
  // 「全部通过」是一句承诺，只有真的一个问题都没有才能说。有文件没生成时一个字都不提，
  // 有需复核/占位页/已自动处理时说「其余」。
  // 「其余」也得真的有其余：4 页 PDF 四页全是占位页时，前面几句已经把每一页都点了名，
  // 再补一句「其余全部通过」是在给一个不存在的剩余部分背书。
  // 分母跟分子取同一批文件（只算写出了文档的），否则一个整份失败的文件会把总页数抬高，
  // 「问题页是否已覆盖全部页」就永远判不成立。
  // 跳过的 A3+ 页也算「这一页没翻」。少了它，一份 4 页里 2 页跳过、2 页退回占位页的文件
  // （每一页都没翻）仍会落到「其余全部通过」——正是上面这句注释要防的那件事。
  const totalPages = producedFileResultTotal(result, "page_count");
  const untranslatedPages = pageProblems + skippedOversizePages;
  // 没审核的页前面也点过名了，同样不算「其余」。
  const everyPageHasProblem = totalPages > 0 && untranslatedPages + notCheckedPages >= totalPages;
  // PDF 没开逐页审核时谁也没判过「通过」：逐文件的 review_enabled 一个都不为真（旧记录
  // 没有这个键，也按没开算——说「已生成」不会错，说「通过」可能是错的）。
  const pdfUnreviewed = surface === "pdf"
    && (reviewSwitchedOff || !fileResults.some((entry) => record(entry).review_enabled === true));
  if (failed === 0 && generated > 0 && !everyPageHasProblem && untranslatedFiles === 0 && reviewFiles < generated && unfinishedTexts === 0 && !unfinishedUnknown) {
    const hasOther = review > 0 || autoFixed > 0 || pageProblems > 0 || hints > 0 || openIssues > 0 || reviewFiles > 0 || notCheckedPages > 0;
    clauses.push(
      pdfUnreviewed
        ? hasOther ? t("其余页面已生成") : task.state === "stopped" ? t("已处理到的页面均已生成") : t("全部页面已生成")
        : hasOther
          ? t("其余全部通过")
          // 停止时还有文件没跑到，光说「全部通过」会让人以为整批都好了。
          : task.state === "stopped" ? t("已生成的全部通过") : t("全部通过"),
    );
  }
  // 首选位置写不进、改存到了桌面（core/runner_base.py 的 output_fallback）：放在最前面说，
  // 不然用户去源文件旁边找不到译文。「打开输出目录」按钮照样指向实际写出的位置。
  const savedToDesktop = text(result.output_fallback) === "desktop" && text(result.output_dir) !== "";
  const desktopClause = savedToDesktop ? t("首选位置无法写入，已改存到桌面：{0}", outputPath) : "";
  if (desktopClause) clauses.unshift(desktopClause);
  else if (generated > 0) clauses.push(t("输出至 {0}", outputPath));
  const baseTone = resultTone(
    task.state,
    generated,
    failed,
    review + pageProblems + untranslatedFiles + openIssues + unfinishedTexts,
    severityBucketed,
  );
  // 改存到桌面不是译文问题，但用户得知道文件不在原来的位置：绿色横幅改黄色，状态词后面点明。
  const tone: ResultTone = savedToDesktop && baseTone === "ok" ? "warn" : baseTone;
  // 完成汇总要用扫描期的图片/文本框计数。任务失败时不出这张卡：那种情况下
  // 「哪些没翻」根本说不准，横幅已经说了任务未完成。
  st.excelDoneNotice = surface === "excel" && tone !== "fail" ? buildExcelDoneNotice(st, result) : null;
  // 横幅已经判成绿色（零待办，最多剩几条「回 Word 按 F9」这类提示），状态词还写
  // 「完成但有问题」的话，同一行里绿勾和「有问题」互相打脸，后缀又是空的，用户只能
  // 去猜到底哪里有问题。有没有问题以 tone 为准。
  const stateWord = tone === "ok" && task.state === "completed_with_issues"
    ? terminalStateWord("done")
    : terminalStateWord(task.state);
  const reason = tx(redactedText(result.message, ""));
  const reviewCount = completionReviewCount(surface, result);
  const imageReviewNote = tone !== "fail" ? formatImageReviewHint(result) : "";
  if (task.state === "stopped") {
    // 停止是用户自己的操作，不是失败：不报红、不弹错误 toast、按钮也不叫「查看失败原因」。
    // 后端的停止说明（如 CAD 的「已完成文件和断点均已保留」）只在这里出现一次。
    // Excel / Word 只说一句话：后端说明、「N 段保留原文待续译」和输出路径以前一起堆在
    // 横幅上，同一个剩余数说两遍，后面还跟着三行路径（「打开输出目录」按钮就在右边）。
    // 不是用户按的停止（Word 持续限流时自行收尾）：后端说明里是原因，必须原样给出，
    // 换成「已翻好的内容写进了文件」那句会让人以为是自己点了停止。
    const userStopped = task.stop_requested !== false;
    const condensed = userStopped && (surface === "excel" || surface === "word")
      ? stoppedSummarySentence(surface, generated, failed, unfinishedUnknown ? null : unfinishedTexts, review)
      : "";
    st.bannerInfo = {
      title: generated > 0 ? t("{0} · 已生成 {1} 个文件", stateWord, generated) : t("{0} · 没有生成文件", stateWord),
      // 停止那一句只说进度；改存到桌面这件事得另外点明，不然用户去原位置找不到文件。
      subtitle: condensed ? [desktopClause, condensed].filter(Boolean).join(" · ") : [reason, ...clauses].filter(Boolean).join(" · "),
      note: imageReviewNote || undefined,
      tone,
      statusLabel: savedToDesktop ? [stateWord, t("已改存到桌面")].join(" · ") : stateWord,
      hasOutput: generated > 0,
      reviewCount,
    };
  } else if (tone === "fail") {
    const detail = reason || (generated > 0
      ? t("任务在结束前中断，已生成的文件仍保留在输出目录。")
      : t("任务未生成任何文件，原因请查看下方日志或完整报告。"));
    st.bannerInfo = {
      title: generated > 0 ? t("{0} · 已生成 {1} 个文件", stateWord, generated) : t("{0} · 没有生成文件", stateWord),
      // 零产出也要拼 clauses：停止在阶段 2 之前时 generated 为 0，而「还有 N 页/
      // 个文件没跑到」恰恰在 clauses 里——那正是最需要报数的一次（其余 clauses
      // 在零产出时本来就都是空的，拼上无害）。
      subtitle: [detail, ...clauses].join(" · "),
      tone,
      statusLabel: generated > 0 ? t("{0} · 部分生成", stateWord) : stateWord,
      hasOutput: generated > 0,
      reviewCount: 0,
    };
  } else {
    // 后缀要指着「让这条横幅变黄的那件事」说，按报黄的顺序排：未生成 → 需复核 → 提示
    // （提示本身不报黄，排最后）。已自动处理的条目不报黄、也不进后缀：绿色横幅上挂着
    // 「有自动处理」读起来还是像有事要做，条数在小结里已经写了。
    const suffix = failed > 0
      ? t("有文件未生成")
      : review > 0 || pageProblems > 0 || openIssues > 0
        ? t("需复核")
        : hints > 0
          ? t("有提示")
          : savedToDesktop
            ? t("已改存到桌面")
            : "";
    st.bannerInfo = {
      title: stateWord === t("已完成")
        ? t("已生成 {0} 个文件", generated)
        : generated > 0
          ? t("{0} · 已生成 {1} 个文件", stateWord, generated)
          : t("{0} · 尚未生成文件", stateWord),
      subtitle: clauses.join(" · "),
      note: imageReviewNote || undefined,
      tone,
      statusLabel: suffix ? `${stateWord} · ${suffix}` : stateWord,
      // 停止或失败时一个文件都没写出，后端会把空的输出文件夹删掉、output_dir 置空；
      // 这时再给「打开输出目录」，点进去要么是空文件夹，要么是源文件夹。
      hasOutput: generated > 0 || text(result.output_dir) !== "",
      reviewCount,
    };
  }
  st.bannerInfo.unusual = tone === "fail" || task.state === "stopped" || failed > 0 || savedToDesktop || Boolean(rateLimited) || reviewSwitchedOff || untranslatedFiles > 0;
  st.showBanner = true;
  // 清单、勾选、来源路径都保留：任务结束正是用户要重跑失败文件、或换个设置再来一遍的
  // 时候。以前这里全部清空，等于把「再来一次」的入口一起删了，他只能重新选路径重扫。
  // 页面开着时横幅已经把原因原话写出来了，再弹一条同样的提示就是一句话说两遍。
  // 只有用户在别的页面时才用提示告诉他任务失败了。
  if (tone === "fail" && !st.renderer) {
    showToast({ message: reason || t("任务未能顺利完成。"), error: true });
  }
  rerender(surface);
}

/** 按位置去重计算开放的 issue 条数，使 PDF 同页多条判定与任务详情「需要复核的位置」合并口径一致。 */
function countUniqueOpenIssues(rawIssues: unknown[]): number {
  const seen = new Set<string>();
  let anonymous = 0;
  for (const raw of rawIssues) {
    const entry = record(raw);
    const severity = text(entry.severity);
    if (severity === "resolved" || severity === "info") continue;
    const file = text(entry.file) || text(entry.source_relative_path) || text(entry.relative_path) || text(entry.path);
    const location = text(entry.location_label) || text(entry.location);
    const excerptRaw = text(entry.excerpt) || text(entry.snippet) || text(entry.source_excerpt) || text(entry.text) || text(entry.source_text);
    const excerpt = excerptRaw.length > 80 ? `${excerptRaw.slice(0, 77)}…` : excerptRaw;
    if (!file && !location && !excerpt) {
      anonymous += 1;
      continue;
    }
    seen.add([file, location, excerpt, severity].join("\u0000"));
  }
  return seen.size + anonymous;
}

/** 完成卡「复核这 N 处」按钮的待复核计数，口径与任务详情「需要复核的位置」一致。
 *  PDF 的失败占位页与有疑点页（pageProblems）已包含在 issues / review 中，不能再与后者相加，
 *  否则同一页会被重复计数；按位置去重后与 pageProblems 取大值。非 PDF 维持原口径。 */
export function completionReviewCount(surface: Surface, result: JsonObject): number {
  const reviewCounts = record(record(result.review).counts);
  const countsBucketed = ["needs_review", "resolved", "info"].some((key) => key in reviewCounts);
  const rawIssues = Array.isArray(result.issues) ? result.issues : [];
  const severities = rawIssues.map((raw) => text(record(raw).severity));
  const hints = countsBucketed
    ? num(reviewCounts.info)
    : severities.filter((severity) => severity === "info").length;
  const review = countsBucketed
    ? Math.max(0, num(record(result.review).total_count) - num(reviewCounts.resolved) - hints)
    : num(record(result.review).total_count);
  const pageProblems = producedFileResultTotal(result, "placeholder_page_count")
    + producedFileResultTotal(result, "suspect_adopted_page_count");
  if (surface === "pdf") {
    const openIssues = countsBucketed ? 0 : countUniqueOpenIssues(rawIssues);
    return Math.max(review > 0 ? review : openIssues, pageProblems);
  }
  const openIssues = countsBucketed
    ? 0
    : severities.filter((severity) => severity !== "resolved" && severity !== "info").length;
  // 公式项（core/xlsx_formula_text.py）不对应任何 issue：除它以外没有复核标记时，issue 照样要数。
  const marked = review - num(reviewCounts.formula_text_mismatch);
  return review + pageProblems + (marked <= 0 ? openIssues : 0);
}

/** Excel / Word 停止横幅的那一句话：写出了什么、还剩多少、下一步点哪里。 */
function stoppedSummarySentence(
  surface: Surface,
  generated: number,
  failed: number,
  unfinished: number | null,
  review: number,
): string {
  if (generated === 0) return t("停止时尚无已翻译的内容，未生成文件。");
  const excel = surface === "excel";
  // 整句做词条（英法语序和中文不同，不能拼半句）：正文三种 × 有没有复核尾巴。
  // null：后端没能数出剩余多少，不报数，也不说「全部翻完」。
  const body = unfinished === null
    ? review > 0
      ? t("已翻译内容已写入文件，未翻译部分保留原文；点击「继续翻译」可从停止处继续。另有 {0} 处需复核。", review)
      : t("已翻译内容已写入文件，未翻译部分保留原文；点击「继续翻译」可从停止处继续。")
    : unfinished > 0
      ? excel
        ? review > 0
          ? t("已翻译内容已写入文件，尚有 {0} 个单元格未翻译、保留原文；点击「继续翻译」可从停止处继续。另有 {1} 处需复核。", fmtNum(unfinished), review)
          : t("已翻译内容已写入文件，尚有 {0} 个单元格未翻译、保留原文；点击「继续翻译」可从停止处继续。", fmtNum(unfinished))
        : review > 0
          ? t("已翻译内容已写入文件，尚有 {0} 段未翻译、保留原文；点击「继续翻译」可从停止处继续。另有 {1} 处需复核。", fmtNum(unfinished), review)
          : t("已翻译内容已写入文件，尚有 {0} 段未翻译、保留原文；点击「继续翻译」可从停止处继续。", fmtNum(unfinished))
      : review > 0
        ? t("停止前已全部翻译完成，另有 {0} 处需复核。", review)
        : t("停止前已全部翻译完成。");
  return failed > 0 ? t("{0} 个文件未能生成；其余{1}", failed, body) : body;
}

/** 这个文件是因为用户停止才没做（CAD：stopped；Excel / Word：unstarted），而不是失败。 */
function fileResultNotReached(entry: unknown): boolean {
  const status = text(record(entry).status);
  return status === "stopped" || status === "unstarted";
}

/** 逐文件结果是否真的写出了文件。 */
/** 状态列的连接键：扫描项与 file_results 两边字段不一致——PDF 的 `name` 是带扩展名的
 *  文件名，Excel / Word 的 `name` 是不含扩展名的主干名，而 Word 那一路除了 `name` 什么
 *  都没有（source_path 会被隐私过滤置空）。所以两边统一归一成「去掉已知文档扩展名的
 *  文件名」，只要算法一致就能对上。
 *
 *  只削掉认识的扩展名：`报价.v2` 这种带点的主干名不能被当成扩展名削掉，否则同一个文件
 *  两边算出来的键会不一样。 */
const KNOWN_DOC_EXT_RE = /\.(?:xlsx|xlsm|xls|docx|doc|pdf|png|jpe?g|webp|bmp|tiff?|dwg|dxf)$/i;

function fileOutcomeKey(raw: unknown): string {
  const value = text(raw).trim();
  if (!value) return "";
  let base = value.replace(/\\/g, "/").split("/").pop() ?? "";
  // 反复削到削不动为止。两边给的字符串本来就差一层扩展名（扫描项是主干名、逐文件结果是
  // 带扩展名的文件名），只削一次的话 `合同.doc.pdf` 一边算出「合同」、另一边算出「合同.doc」，
  // 键对不上，那一行跑完还写着「未开始」——正是这一版要修的老毛病本身。
  while (KNOWN_DOC_EXT_RE.test(base)) base = base.replace(KNOWN_DOC_EXT_RE, "");
  return base.trim();
}

/** 这个文件里还有多少处需要人去看。三条路的字段各不相同：
 *  - Excel：后端逐文件给 review_count（位置计数，见 core/task_runner.py）
 *  - Word：issues[] 里只有 severity=needs_review 才是待办，resolved 是已经自动恢复好的
 *  - PDF：退回占位页的页数，加上「有疑点但仍然采用」的页数（后端算好的互斥计数，
 *    见 core/pdf_image_translation.py 的 suspect_adopted_page_count）。口径跟后端判
 *    needs_review 的那套一致，否则一份有占位页的文件在这一行是干干净净的「已生成」，
 *    而任务中心的同一份文件挂着「需复核」徽章。
 *  9.2.6 判的是 `status === "needs_review"`——Excel 实际给 `succeeded`，Word 根本没有
 *  这个字段，所以这个标签从来没出现过。 */
function fileResultPendingReview(item: JsonObject): number {
  const direct = num(item.review_count);
  if (direct > 0) return direct;
  const issues = Array.isArray(item.issues) ? item.issues : [];
  let pending = 0;
  for (const raw of issues) {
    if (text(record(raw).severity) === "needs_review") pending += 1;
  }
  if (pending > 0) return pending;
  const pages = num(item.placeholder_page_count) + num(item.suspect_adopted_page_count);
  if (pages > 0) return pages;
  // CAD：逐条未解决的文字 + 写回后仍像外文的残留文字。
  if (item.status === "needs_review") {
    const stats = record(item.stats);
    const unresolved = Array.isArray(item.unresolved) ? item.unresolved.length : 0;
    return Math.max(1, unresolved + num(stats.residual_foreign_text_count) + num(stats.replacement_characters));
  }
  return 0;
}

function fileResultProduced(item: JsonObject): boolean {
  if (item.success === true) return true;
  if (item.status === "failed" || item.status === "stopped") return false;
  return Boolean(text(item.output) || text(item.compressed_output) || text(item.output_path));
}

/** 整份都被「跳过 A3+」跳过的文件：输出文档写出来了，但内容跟源文件逐字节一样，一个字都没翻。
 *  后端把它的 success 判成 false 并算进 needs_review（`_file_record_to_result` /
 *  `_record_is_fully_skipped_oversize`），可它有输出路径，`fileResultProduced` 仍会算「已生成」。
 *  不单独认出来的话，这一行就是干干净净一句「已生成」，而任务中心给同一份文件挂着「需复核」。 */
function fileResultUntranslated(item: JsonObject): boolean {
  return item.untranslated === true || fileResultAllOversize(item);
}

/** 整份每一页都因幅面被跳过（`fileResultUntranslated` 的一种，横幅单独点名幅面）。 */
function fileResultAllOversize(item: JsonObject): boolean {
  if (item.all_pages_skipped_oversize === true) return true;
  const pages = num(item.page_count);
  return pages > 0 && num(item.skipped_oversize_page_count) >= pages;
}

/** 状态词只有一份，跟任务中心共用（见 ui/src/task-state-labels.ts）。这里以前另存了一份
 *  switch，四个终态里没有一个跟任务中心写的一样，同一个任务在两屏上是两种说法。 */
function terminalStateWord(state: TaskStatus["state"]): string {
  return taskStateWord(state);
}

/** 终态 + 逐文件结果一起决定横幅的口气；只看 state 会把「一个文件都没生成」画成绿色。 */
function resultTone(
  state: TaskStatus["state"],
  generated: number,
  failed: number,
  review: number,
  settled: boolean,
): ResultTone {
  if (state === "error" || state === "interrupted") return "fail";
  // 停止是用户主动的，哪怕一个文件都还没写出来也不算失败。
  if (state === "stopped") return "warn";
  if (generated === 0) return "fail";
  if (failed > 0) return "warn";
  // 已自动处理的条目不报黄：后端已经修好，用户不用再管。黄色只留给「还有要人处理的
  // 地方」——以前严格重试补回了几段译文的 Word 任务，横幅会顶着橙色「完成但有问题 ·
  // 有自动处理」，用户以为还有事要做；任务中心对同样的任务却显示绿色「已完成」，
  // 两屏说法也对不上。条数照旧写在小结里。
  if (review > 0) return "warn";
  // 后端只要给出任何一条结果项，任务终态就是 completed_with_issues，这一行过去无条件
  // 报黄——包括一条待办都没有、只剩「去 Word 里按 F9 刷新目录」这类提示的任务。真正
  // 该报黄的情况上面几行已经全部拦下。
  // 放行的条件是「后端按 severity 分了桶」，不是「有提示」：一份问题全被自动修好
  // （severity=resolved）、连提示都没有的任务同样零待办，只认 hints>0 会让它顶着
  // 黄横幅写「全部通过」，颜色和文字互相打脸。分不出桶（Excel / PDF 那两路）说明
  // 「零待办」这个结论不可信，照旧报黄。
  if (state === "completed_with_issues") return settled ? "ok" : "warn";
  return "ok";
}

// ---------------------------------------------------------------------------
// 停止 / 暂停 / 继续 / 结束暂停
// ---------------------------------------------------------------------------

/** 正在展示的「安全停止」确认框。任务自己走到终态时要把它关掉——见 closeStopModal。 */
const stopModals = new Map<Surface, ModalHandle>();

function closeStopModal(surface: Surface): void {
  // 任务已经结束了，再问「要不要停止当前任务」没有意义：这个框以前会一直浮在结果横幅
  // 上面，用户只能自己去点「继续执行」把它关掉，而那个按钮的字面意思正好相反。
  stopModals.get(surface)?.close();
  stopModals.delete(surface);
}

function confirmStopTask(surface: Surface, st: SurfaceState): void {
  const taskId = st.task?.task.task_id;
  if (!taskId) return;
  closeStopModal(surface);
  stopModals.set(surface, openModal({
    tone: "warn",
    icon: "stop",
    sourceLabel: t("停止运行中的任务"),
    title: t("停止当前任务？"),
    body: [stopConfirmBody(surface)],
    actions: [
      { label: t("继续执行"), dismiss: true, onClick: () => { stopModals.delete(surface); } },
      { label: t("停止"), variant: "danger-solid", onClick: () => { stopModals.delete(surface); void stopTask(taskId); } },
    ],
  }));
}

async function stopTask(taskId: string): Promise<void> {
  try {
    const c = await getClient();
    await c.request(`/api/tasks/${taskId}/stop`, { method: "POST" });
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("停止任务失败。")), error: true });
  }
}

/** 暂停 / 继续的接口会回传最新任务状态，直接用它更新界面——不能只等事件流：
 *  以前这里把返回值丢掉，而事件处理又只改了提示文字，任务状态一直停在 running，
 *  暂停后底栏还是「暂停」按钮，「继续」永远不出现。 */
function applyControlResponse(surface: Surface, taskId: string, status: TaskStatus): void {
  const local = stateOf(surface).task;
  if (!local || local.task.task_id !== taskId || local.task.terminal) return;
  local.task = { ...local.task, state: status.state };
  rerender(surface);
}

async function pauseTask(surface: Surface, st: SurfaceState): Promise<void> {
  const taskId = st.task?.task.task_id;
  if (!taskId) return;
  try {
    const c = await getClient();
    applyControlResponse(surface, taskId, await c.controlTask(taskId, "pause"));
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("暂停失败。")), error: true });
  }
}

async function resumeTask(surface: Surface, st: SurfaceState): Promise<void> {
  const taskId = st.task?.task.task_id;
  if (!taskId) return;
  try {
    const c = await getClient();
    applyControlResponse(surface, taskId, await c.controlTask(taskId, "resume"));
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("继续任务失败。")), error: true });
  }
}

/** 不能用 window.confirm：桌面版里 plugin-dialog 把它换成了异步函数，返回的 Promise 恒为真，等于没问。 */
function confirmEndPaused(st: SurfaceState): void {
  const taskId = st.task?.task.task_id;
  if (!taskId) return;
  openModal({
    tone: "warn",
    icon: "warn",
    title: t("结束任务"),
    body: [t("结束后将不再翻译剩余页面，已完成的页面和报告将保留。确定要结束此任务吗？")],
    actions: [
      { label: t("取消"), variant: "default" },
      { label: t("结束任务"), variant: "danger-solid", onClick: () => endPausedTask(taskId) },
    ],
  });
}

async function endPausedTask(taskId: string): Promise<void> {
  try {
    const c = await getClient();
    await c.request(`/api/tasks/${taskId}/end-paused`, { method: "POST" });
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("无法结束任务，请重试。")), error: true });
  }
}

async function openTaskLocalFile(path: string | undefined, reveal: boolean): Promise<void> {
  if (!path) {
    showToast({ message: t("没有可打开的输出路径。"), error: true });
    return;
  }
  try {
    await invoke("open_local_path", { path, reveal });
  } catch (error) {
    showToast({ message: redactedText((error as Error)?.message, t("打开路径失败。")), error: true });
  }
}

// ---------------------------------------------------------------------------
// CAD：译文写回（显示方式、译文字体、缩小字号的比例）与锁定不翻译的图块/图层
//
// 这些都存在 cad_output 下，改了就存；任务开始时随请求发出（buildPayload）。锁定名单
// 会改变「待翻译」数，改完按「选完来源自动扫描」的规矩重扫一次。
//
// 逐张统计：DWG 扫描时只列出、不转换。图纸不多（≤10 张、每张 ≤50 MB）时扫描完自动一张
// 一张地转换统计，每回来一张更新一行；多了就在清单上方给一个「全部统计」按钮，由用户决
// 定要不要等。转换结果存在应用数据目录的缓存里，开始翻译时直接复用，不会再转一遍。
// 「扫描图块名」走同一个接口，顺带把每张图里装着文字的图块和图层收集起来，列成可搜索、
// 可勾选的清单，勾上就写进锁定名单。
// ---------------------------------------------------------------------------

const CAD_DISPLAY_MODES = ["translation", "source_first", "translation_first", "layered"] as const;
/** 分图层时打开图纸默认显示哪一版（core.cad_layers）。 */
const CAD_LAYERED_DEFAULTS = ["bilingual", "translation"] as const;
export const CAD_NOTES_LAYOUT_MODES = ["auto", "dual_column", "interleaved", "sidecar"] as const;
export type CadNotesLayoutMode = (typeof CAD_NOTES_LAYOUT_MODES)[number];
const CAD_FONT_CHOICES = ["compatible", "original"] as const;
const CAD_OUTPUT_VERSIONS = ["source", "2018", "2013", "2010", "2007", "2004", "2000"] as const;
const CAD_DEFAULT_SCALES = ["1", "0.9", "0.8", "0.7", "0.6", "0.5"];
const CAD_MIN_SCALES = ["0.7", "0.6", "0.5", "0.4", "0.3"];
/** 分栏说明的英文挪到图框外时试图框四边的顺序，默认下、右、左、上（同后端 core.cad_columns.OUTSIDE_SIDES）。 */
const CAD_OUTSIDE_SIDES = ["below", "right", "left", "above"] as const;
type CadOutsideSide = (typeof CAD_OUTSIDE_SIDES)[number];
const CAD_AUTO_COUNT_MAX_FILES = 10;
const CAD_AUTO_COUNT_MAX_BYTES = 50 * 1024 * 1024;

type CadLockKind = "blocks" | "layers";
/** sample：图块里的前几段文字。转换工具会把图框这类块改名成「$TD_AUDIT_GENERATED_(187B)」，
 *  光看名字认不出，列在名字下面帮着认。 */
type CadContainer = { name: string; texts: number; files: number; sample: string };

interface CadInspectState {
  /** 每次开始/取消统计都加一；回来的结果对不上号就丢掉。 */
  token: number;
  running: boolean;
  done: number;
  total: number;
  /** 收集到的图块和图层（按名字合并多张图）以及它们来自哪些图纸。 */
  blocks: Map<string, CadContainer>;
  layers: Map<string, CadContainer>;
  inspected: Set<string>;
  failures: Map<string, string>;
  /** 收集结果属于哪一次选择的来源；换了来源就清空。 */
  sourceKey: string;
  search: string;
  /** 锁定名单输入框里打了一半、还没变成标签的字。重绘会换掉输入框，靠它把字放回去。 */
  pending: Record<CadLockKind, string>;
}

const cadInspect: CadInspectState = {
  token: 0,
  running: false,
  done: 0,
  total: 0,
  blocks: new Map(),
  layers: new Map(),
  inspected: new Set(),
  failures: new Map(),
  sourceKey: "",
  search: "",
  pending: { blocks: "", layers: "" },
};

function cadOutputValue(key: string): unknown {
  return outputRecord("cad")[key];
}

function cadScale(key: string, fallback: number): number {
  const value = Number(cadOutputValue(key));
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

/** 字号比例按目标语言分两套存（同后端 cad_output.fit_*_scale 与 fit_*_scale_zh）：
 *  译成中文很少超长、超出也只长两三成，默认 100%（不预先缩小，放不下时逐档缩）；译成其他语言默认先缩到 70%。 */
function cadFitKeys(targetLang: string): { defaultKey: string; minKey: string; defaultFallback: number; minFallback: number } {
  const zh = /^(zh|cn)/i.test(targetLang.trim());
  return zh
    ? { defaultKey: "fit_default_scale_zh", minKey: "fit_min_scale_zh", defaultFallback: 1, minFallback: 0.4 }
    : { defaultKey: "fit_default_scale", minKey: "fit_min_scale", defaultFallback: 0.7, minFallback: 0.4 };
}

function cadFitScales(targetLang: string): { defaultScale: number; minScale: number } {
  const keys = cadFitKeys(targetLang);
  return {
    defaultScale: cadScale(keys.defaultKey, keys.defaultFallback),
    minScale: cadScale(keys.minKey, keys.minFallback),
  };
}

function cadChoice<T extends string>(key: string, choices: readonly T[], fallback: T): T {
  const value = cadOutputValue(key);
  return typeof value === "string" && (choices as readonly string[]).includes(value) ? (value as T) : fallback;
}

export function normalizeCadNotesLayoutMode(value: unknown): CadNotesLayoutMode {
  if (typeof value === "string") {
    const cleaned = value.trim().toLowerCase();
    if ((CAD_NOTES_LAYOUT_MODES as readonly string[]).includes(cleaned)) {
      return cleaned as CadNotesLayoutMode;
    }
  }
  return "auto";
}

export function cadNotesLayoutOptions(): { value: CadNotesLayoutMode; label: string }[] {
  return [
    { value: "auto", label: t("自动择优") },
    { value: "dual_column", label: t("左右双栏") },
    { value: "interleaved", label: t("上下穿插") },
    { value: "sidecar", label: t("图框外副栏") },
  ];
}

/**
 * 「分图层」写进图纸的三个图层名，和 core/cad_layers.py 的 layer_names 同一套规则：取语言代码前半段、大写；
 * 原文和译文代码相同（简体译繁体）时带上地区。原文是「自动识别」时后端按图纸文字取代码，界面上还不知道，
 * sourceKnown 为假，只有 translation 可用。
 */
export function cadLayerNames(sourceLang: string, targetLang: string): { source: string; translation: string; bilingual: string; sourceKnown: boolean } {
  const head = (lang: string) => (String(lang || "").trim().split(/[-_]/)[0] || "").toUpperCase();
  const known = Boolean(sourceLang) && sourceLang.toLowerCase() !== "auto";
  let source = known ? head(sourceLang) : "";
  let target = head(targetLang) || "TRN";
  if (known && source === target) {
    source = sourceLang.toUpperCase().replace(/_/g, "-");
    target = String(targetLang).toUpperCase().replace(/_/g, "-");
    if (source === target) source = "SRC";
  }
  return {
    source: known ? `XLT_${source}` : "",
    translation: `XLT_${target}`,
    bilingual: known ? `XLT_${source}-${target}` : "",
    sourceKnown: known,
  };
}

export function cadNotesLayoutNote(mode: CadNotesLayoutMode): string {
  switch (mode) {
    case "dual_column":
      return t("原文与译文左右并排、逐条等高对齐。局部横向空间不足时，自动移至图框外侧，仍保持左右双栏等大样式。");
    case "interleaved":
      return t("按条款逐条上下等大穿插，触底或超 45 行自动均衡换列；图内空间不足时移至图框外侧，仍保持上下穿插样式。");
    case "sidecar":
      return t("原图框内说明原位不动，仅加轻量编号标记，统一在图框外侧生成 1:1 等大双语副栏（打印时请注意扩大打印窗口）。");
    case "auto":
    default:
      return t("每块说明先试排再打分择优：优先图内 1:1 左右双栏或上下穿插，图内放不下自动移至图框外，不压图、不缩字。");
  }
}

export function cadNotesLayoutRecipePart(mode: CadNotesLayoutMode): string {
  switch (mode) {
    case "dual_column":
      return t("说明左右双栏");
    case "interleaved":
      return t("说明上下穿插");
    case "sidecar":
      return t("说明图框外副栏");
    case "auto":
    default:
      return t("设计说明自动择优");
  }
}

/** 存的图框外放置顺序补齐成四边（同后端 outside_order）：认不出的丢掉，重复的只留第一次，没写到的按默认顺序补在后面。 */
function cadOutsideOrder(): CadOutsideSide[] {
  const order: CadOutsideSide[] = [];
  for (const part of text(cadOutputValue("outside_order")).split(",")) {
    const side = part.trim().toLowerCase();
    if ((CAD_OUTSIDE_SIDES as readonly string[]).includes(side) && !order.includes(side as CadOutsideSide)) {
      order.push(side as CadOutsideSide);
    }
  }
  return [...order, ...CAD_OUTSIDE_SIDES.filter((side) => !order.includes(side))];
}

function cadLockNames(kind: CadLockKind): string[] {
  return splitLockNames(text(cadOutputValue(kind === "blocks" ? "locked_blocks" : "locked_layers")));
}

/** 发给后端的锁定名单：已存的标签，加上输入框里还没按回车的字（点「开始翻译」前不一定按过回车）。 */
function cadLockText(kind: CadLockKind): string {
  return mergeLockNames(cadLockNames(kind), splitLockNames(cadInspect.pending[kind])).join(", ");
}

/** 锁定名单按逗号、顿号、分号、斜杠、换行拆开（与后端 parse_lock_patterns 一致），比较时不分大小写。
 *  AutoCAD 的图块名、图层名里不允许出现这些符号，拆开不会误伤。 */
const LOCK_SEPARATORS = /[,;/\n\r\t，、；]+/;

function splitLockNames(value: string): string[] {
  return value.split(LOCK_SEPARATORS).map((part) => part.trim()).filter(Boolean);
}

function mergeLockNames(base: string[], extra: string[]): string[] {
  const out = [...base];
  for (const name of extra) {
    if (!out.some((part) => part.toUpperCase() === name.toUpperCase())) out.push(name);
  }
  return out;
}

function persistCadOutput(key: string, value: unknown, what: string, after?: () => void): void {
  const previous = cadOutputValue(key);
  // 先改本地设置再落盘，重绘时界面马上显示新值；失败时改回去。
  settings = { ...settings, cad_output: { ...outputRecord("cad"), [key]: value } };
  rerender("cad");
  void persistSettingsOrRevert("cad", nestedPatch(`cad_output.${key}`, value as JsonObject[string]), () => {
    settings = { ...settings, cad_output: { ...outputRecord("cad"), [key]: previous } };
  }, what).then(() => after?.());
}

function saveCadLock(kind: CadLockKind, names: string[]): void {
  const key = kind === "blocks" ? "locked_blocks" : "locked_layers";
  const value = names.join(", ");
  if (value === text(cadOutputValue(key))) return;
  persistCadOutput(key, value, kind === "blocks" ? t("锁定的图块") : t("锁定的图层"), () => rescanAfterScanInputChange("cad"));
}

function buildCadWritebackFields(active: boolean): HTMLElement[] {
  const nodes: HTMLElement[] = [];
  const sec = el("div", "rp-sec");
  sec.textContent = t("译文写回");
  nodes.push(sec);

  // CAD 高级区收敛为核心方向盘：译文字体 + 输出图纸版本（字号自适应与图框外四边顺序由 V3 引擎自动接管，
  // 底层仍沿用已保存值或默认最优值发往后端，不破坏 payload 契约）。
  const font = createSelectField({
    label: t("译文字体"),
    hint: t("图纸里的字体常常缺法文重音字母或中文。选「AutoCAD 自带字体」时，译文改用每台装了 AutoCAD 的电脑都有的字体写入（西文 simplex，中文 gbenor + gbcbig），在别人的电脑上也能正常显示；没翻译的文字不改。"),
    options: [
      { value: "compatible", label: t("AutoCAD 自带字体（推荐）") },
      { value: "original", label: t("沿用原文字体") },
    ],
    value: cadChoice("translation_font", CAD_FONT_CHOICES, "compatible"),
    disabled: active,
    onChange: (value) => persistCadOutput("translation_font", value, t("译文字体")),
  });
  nodes.push(font.root);

  const version = createSelectField({
    label: t("输出图纸版本"),
    hint: t("只对 DWG 图纸生效。「跟随原图」时译好的图纸和原图同一版本（比 2000 更早的存成 2000），用旧版 AutoCAD 的人也能打开；DXF 图纸始终保持原来的版本。"),
    options: [
      { value: "source", label: t("跟随原图（推荐）") },
      ...CAD_OUTPUT_VERSIONS.slice(1).map((year) => ({ value: year, label: t("AutoCAD {0} 格式", year) })),
    ],
    value: cadChoice("output_version", CAD_OUTPUT_VERSIONS, "source"),
    disabled: active,
    onChange: (value) => persistCadOutput("output_version", value, t("输出图纸版本")),
  });
  nodes.push(version.root);
  return nodes;
}

/** 兼容导出：字号比例仍按目标语言分两套读写（cadFitKeys），V3 默认由引擎自动接管不再平铺在 CAD 高级区。 */
export function buildCadScaleFields(st: SurfaceState, active: boolean): HTMLElement {
  const keys = cadFitKeys(st.targetLang);
  const { defaultScale, minScale } = cadFitScales(st.targetLang);
  const scaleLabel = (value: string) => `${Math.round(Number(value) * 100)}%`;
  const group = el("div", "rp-sub");
  const row = el("div", "rp-pair");
  const first = createSelectField({
    label: t("初始字号比例"),
    options: CAD_DEFAULT_SCALES.map((value) => ({ value, label: scaleLabel(value) })),
    value: CAD_DEFAULT_SCALES.find((value) => Number(value) === defaultScale) ?? String(keys.defaultFallback),
    disabled: active,
    onChange: (value) => {
      const scale = Number(value);
      persistCadOutput(keys.defaultKey, scale, t("初始字号比例"));
      if (cadScale(keys.minKey, keys.minFallback) > scale) persistCadOutput(keys.minKey, scale, t("最小字号比例"));
    },
  });
  const last = createSelectField({
    label: t("最小字号比例"),
    options: CAD_MIN_SCALES.filter((value) => Number(value) <= defaultScale).map((value) => ({ value, label: scaleLabel(value) })),
    value: CAD_MIN_SCALES.find((value) => Number(value) === minScale) ?? String(Math.min(defaultScale, 0.4)),
    disabled: active,
    onChange: (value) => persistCadOutput(keys.minKey, Number(value), t("最小字号比例")),
  });
  row.append(first.root, last.root);
  group.append(row);
  return group;
}

// PDF 原位替换的译文字体和两档字号比例：规则与 CAD「译文写回」相同（放不下先压窄、再按 0.1 一档缩小，
// 到最小比例仍放不下才往下方空白处换行），比例同样按目标语言分两套存在 settings.pdf 里。
const PDF_INPLACE_FONTS = ["sans", "original"] as const;

function pdfSettingValue(key: string): unknown {
  return record(settings.pdf)[key];
}

function persistPdfSetting(key: string, value: unknown, what: string): void {
  const previous = pdfSettingValue(key);
  settings = { ...settings, pdf: { ...record(settings.pdf), [key]: value } };
  rerender("pdf");
  void persistSettingsOrRevert("pdf", nestedPatch(`pdf.${key}`, value as JsonObject[string]), () => {
    settings = { ...settings, pdf: { ...record(settings.pdf), [key]: previous } };
  }, what);
}

function buildPdfInplaceFields(st: SurfaceState, active: boolean): HTMLElement[] {
  const sec = el("div", "rp-sec");
  sec.textContent = t("原位替换排版");
  sec.append(createHintBadge(t("译文比原文长、会压到旁边的文字或伸出格子时，先把字压窄，再缩小字号。「初始字号比例」是第一次缩到原文字号的多少；仍放不下时每次再缩 0.1，直到「最小字号比例」；之后按「放不下时」的选择处理，并在结果中列出需复核的位置。比例按目标语言分两套，分别保存：目标语言为中文时默认 100% / 40%（不预先缩小），其他语言默认 70% / 40%。")));

  const overflowPolicy = createSelectField({
    label: t("放不下时"),
    hint: t("先压窄、缩小或换行；仍放不下时，选择继续写入译文，或优先保持版式并保留原文。两种选择都会在结果中标记需复核的位置。"),
    options: [
      { value: "write_translation", label: t("优先写入译文"), description: t("仍放不下也写入，结果中标记建议复核") },
      { value: "preserve_original", label: t("优先保持版式（保持原文）"), description: t("仍放不下时保留原文，结果中标记建议复核") },
    ],
    value: text(pdfSettingValue("inplace_overflow_policy"), "write_translation"),
    disabled: active,
    onChange: (value) => persistPdfSetting("inplace_overflow_policy", value, t("放不下时")),
  });

  const fontValue = pdfSettingValue("inplace_font");
  const font = createSelectField({
    label: t("译文字体"),
    hint: t("译文用电脑自带的字体写入，按目标语言挑选能显示全部译文的字体；原文加粗的，译文也加粗。选「跟随原文风格」时，原文是衬线体（如 Times New Roman、宋体）的，译文也用衬线体。电脑上没有能显示某处译文的字体时，那一处保留原文，列入报告。"),
    options: [
      { value: "sans", label: t("无衬线字体（推荐）") },
      { value: "original", label: t("跟随原文风格") },
    ],
    value: typeof fontValue === "string" && (PDF_INPLACE_FONTS as readonly string[]).includes(fontValue) ? fontValue : "sans",
    disabled: active,
    onChange: (value) => persistPdfSetting("inplace_font", value, t("译文字体")),
  });

  // 键名与 CAD 同一套（fit_default_scale(_zh) / fit_min_scale(_zh)），前面加 inplace_。
  const keys = cadFitKeys(st.targetLang);
  const defaultKey = `inplace_${keys.defaultKey}`;
  const minKey = `inplace_${keys.minKey}`;
  const scaleOf = (key: string, fallback: number): number => {
    const value = Number(pdfSettingValue(key));
    return Number.isFinite(value) && value > 0 ? value : fallback;
  };
  const defaultScale = scaleOf(defaultKey, keys.defaultFallback);
  const minScale = scaleOf(minKey, keys.minFallback);
  const scaleLabel = (value: string) => `${Math.round(Number(value) * 100)}%`;
  const row = el("div", "rp-pair");
  const first = createSelectField({
    label: t("初始字号比例"),
    options: CAD_DEFAULT_SCALES.map((value) => ({ value, label: scaleLabel(value) })),
    value: CAD_DEFAULT_SCALES.find((value) => Number(value) === defaultScale) ?? String(keys.defaultFallback),
    disabled: active,
    onChange: (value) => {
      const scale = Number(value);
      persistPdfSetting(defaultKey, scale, t("初始字号比例"));
      // 最小比例不能大于初始比例（后端也这样收），界面先对齐。
      if (scaleOf(minKey, keys.minFallback) > scale) persistPdfSetting(minKey, scale, t("最小字号比例"));
    },
  });
  const last = createSelectField({
    label: t("最小字号比例"),
    options: CAD_MIN_SCALES.filter((value) => Number(value) <= defaultScale).map((value) => ({ value, label: scaleLabel(value) })),
    value: CAD_MIN_SCALES.find((value) => Number(value) === minScale) ?? String(Math.min(defaultScale, 0.4)),
    disabled: active,
    onChange: (value) => persistPdfSetting(minKey, Number(value), t("最小字号比例")),
  });
  row.append(first.root, last.root);
  return [sec, overflowPolicy.root, font.root, row];
}

function buildCadLockFields(st: SurfaceState, active: boolean): HTMLElement[] {
  const nodes: HTMLElement[] = [];
  const sec = el("div", "rp-sec");
  sec.textContent = t("锁定不翻译");
  nodes.push(sec);

  const intro = el("p", "rp-note");
  intro.textContent = t("这些图块和图层里的文字保持原样。输入名字后按回车添加，可以一次粘贴多行。");
  nodes.push(intro);

  const makeField = (kind: CadLockKind, label: string, hint: string, placeholder: string): HTMLElement => {
    const field = createField(label, buildCadLockInput(kind, placeholder, active));
    field.querySelector("label")?.append(createHintBadge(hint));
    return field;
  };
  nodes.push(makeField(
    "blocks",
    t("图块名"),
    t("这些图块里的文字（含块属性和嵌套在里面的图块）保持原样，常用于图框、标题栏、会签栏、公司标志。* 代表任意字符，如 TK* 锁定所有以 TK 开头的图块。不分大小写。"),
    t("例如：TK*、图框A1"),
  ));
  nodes.push(makeField(
    "layers",
    t("图层名"),
    t("这些图层上的文字保持原样。图块里画在 0 图层上的文字跟随图块所在的图层。* 代表任意字符，不分大小写。"),
    t("例如：签字、TITLE*"),
  ));

  const selected = st.files.filter((f) => st.selected.has(f.path) && !isRisky("cad", f));
  const remaining = selected.filter((f) => !cadInspect.inspected.has(f.path));
  const scanRow = el("div", "rp-action");
  scanRow.append(createButton({
    label: cadInspect.running ? t("停止") : t("从图纸中挑选"),
    size: "mini",
    icon: cadInspect.running ? undefined : "search",
    disabled: active || (!cadInspect.running && remaining.length === 0),
    title: !cadInspect.running && selected.length > 0 && remaining.length === 0 ? t("已勾选的图纸都已扫描") : undefined,
    onClick: () => {
      if (cadInspect.running) cancelCadInspection(st);
      else void inspectCadDrawings(st, remaining.map((f) => f.path));
    },
  }));
  const note = el("span", "rp-action-note");
  note.textContent = cadInspect.running
    ? t("正在读取第 {0} / {1} 张图纸…", Math.min(cadInspect.done + 1, cadInspect.total), cadInspect.total)
    : cadInspect.inspected.size
      ? t("已扫描 {0} 张图纸", cadInspect.inspected.size)
      : selected.length
        ? t("读取已勾选的 {0} 张图纸，列出其中带文字的图块和图层", selected.length)
        : t("勾选图纸后，可从图纸里列出的图块和图层中勾选");
  scanRow.append(note);
  nodes.push(scanRow);

  if (cadInspect.blocks.size || cadInspect.layers.size) nodes.push(buildCadContainerList(active));
  return nodes;
}

/** 锁定名单编辑框：一个名字一枚标签。回车或输入分隔符（逗号、顿号、分号）把打的字变成标签，
 *  一次粘贴多行会拆成多枚；输入框为空时按退格删掉最后一枚，点标签上的 × 删掉这一枚。 */
function buildCadLockInput(kind: CadLockKind, placeholder: string, active: boolean): HTMLElement {
  const box = el("div", "tag-input");
  const names = cadLockNames(kind);
  for (const name of names) {
    const tag = el("span", "tag");
    const label = el("span", `tag-label ${FIT_CLIP}`);
    label.textContent = name;
    label.title = name;
    tag.append(label);
    if (!active) {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "tag-x";
      remove.textContent = "×";
      remove.title = t("移除 {0}", name);
      remove.setAttribute("aria-label", t("移除 {0}", name));
      // 按下时不让输入框失焦：失焦会先提交打了一半的字并重绘，这一下点击就落空了。
      remove.addEventListener("mousedown", (event) => event.preventDefault());
      remove.addEventListener("click", (event) => {
        event.stopPropagation();
        saveCadLock(kind, cadLockNames(kind).filter((part) => part !== name));
      });
      tag.append(remove);
    }
    box.append(tag);
  }

  const input = document.createElement("input");
  input.type = "text";
  input.value = cadInspect.pending[kind];
  input.placeholder = names.length ? t("继续添加…") : placeholder;
  input.disabled = active;
  input.dataset.keepFocus = `cad-lock-${kind}`;
  input.setAttribute("aria-label", kind === "blocks" ? t("图块名") : t("图层名"));
  const add = (typed: string[], rest: string) => {
    cadInspect.pending[kind] = rest;
    input.value = rest;
    if (typed.length) saveCadLock(kind, mergeLockNames(cadLockNames(kind), typed));
  };
  input.addEventListener("input", () => {
    if (!LOCK_SEPARATORS.test(input.value)) {
      cadInspect.pending[kind] = input.value;
      return;
    }
    // 分隔符前面的部分立刻变成标签，最后一段留在框里接着打。
    const parts = input.value.split(LOCK_SEPARATORS);
    const rest = (parts.pop() ?? "").trimStart();
    add(parts.map((part) => part.trim()).filter(Boolean), rest);
  });
  input.addEventListener("paste", (event) => {
    const pasted = event.clipboardData?.getData("text") ?? "";
    if (!LOCK_SEPARATORS.test(pasted)) return;
    // 单行输入框会把粘进来的换行吞掉，多行名单得自己拆。
    event.preventDefault();
    add(splitLockNames(`${input.value}\n${pasted}`), "");
  });
  input.addEventListener("keydown", (event) => {
    // 中文输入法选词时的回车不算提交。
    if (event.isComposing) return;
    if (event.key === "Enter") {
      event.preventDefault();
      add(splitLockNames(input.value), "");
    } else if (event.key === "Backspace" && !input.value && names.length) {
      event.preventDefault();
      saveCadLock(kind, names.slice(0, -1));
    }
  });
  input.addEventListener("blur", () => {
    if (input.value.trim()) add(splitLockNames(input.value), "");
  });
  box.addEventListener("click", () => input.focus());
  box.append(input);
  return box;
}

function buildCadContainerList(active: boolean): HTMLElement {
  const wrap = el("div");
  wrap.style.cssText = "border:1px solid var(--line-2);border-radius:8px;padding:8px;margin-bottom:11px";
  const search = document.createElement("input");
  search.type = "text";
  search.placeholder = t("搜索图块或图层名…");
  search.value = cadInspect.search;
  search.dataset.keepFocus = "cad-lock-search";
  search.style.cssText = "width:100%;height:28px;border:1px solid var(--line-2);border-radius:6px;background:var(--surface);color:var(--ink);font:inherit;font-size:12px;padding:0 8px;margin-bottom:6px";
  search.addEventListener("input", () => {
    cadInspect.search = search.value;
    rerender("cad");
  });
  wrap.append(search);

  const list = el("div");
  list.dataset.keepScroll = "cad-lock-list";
  list.style.cssText = "max-height:220px;overflow:auto;font-size:12px";
  const query = cadInspect.search.trim().toUpperCase();
  const groups: Array<[CadLockKind, string, Map<string, CadContainer>]> = [
    ["blocks", t("图块"), cadInspect.blocks],
    ["layers", t("图层"), cadInspect.layers],
  ];
  let shown = 0;
  for (const [kind, title, items] of groups) {
    const matches = [...items.values()]
      .filter((item) => !query || item.name.toUpperCase().includes(query) || item.sample.toUpperCase().includes(query))
      .sort((a, b) => b.texts - a.texts || a.name.localeCompare(b.name));
    if (!matches.length) continue;
    const head = el("div");
    head.style.cssText = "font-size:11px;color:var(--ink-3);margin:6px 0 2px";
    head.textContent = `${title}（${matches.length}）`;
    list.append(head);
    const current = cadLockNames(kind).map((part) => part.toUpperCase());
    for (const item of matches) {
      const row = el("label");
      row.style.cssText = "display:flex;align-items:center;gap:6px;padding:2px 0;cursor:pointer";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.checked = current.includes(item.name.toUpperCase());
      box.disabled = active;
      box.addEventListener("change", () => toggleCadLockName(kind, item.name, box.checked));
      const name = el("span", FIT_CLIP);
      name.style.flex = "1";
      name.textContent = item.name;
      name.title = item.sample ? `${item.name}\n${item.sample}` : item.name;
      if (item.sample) {
        const sample = el("span", FIT_CLIP);
        sample.style.cssText = "display:block;font-size:11px;color:var(--ink-3)";
        sample.textContent = item.sample;
        name.append(sample);
      }
      const count = el("span");
      count.style.cssText = "color:var(--ink-3);font-size:11px;white-space:nowrap";
      count.textContent = item.files > 1
        ? t("{0} 处文字 · {1} 张图", fmtNum(item.texts), item.files)
        : t("{0} 处文字", fmtNum(item.texts));
      row.append(box, name, count);
      list.append(row);
      shown += 1;
    }
  }
  if (!shown) {
    const empty = el("div");
    empty.style.cssText = "color:var(--ink-3);padding:6px 0";
    empty.textContent = t("没有匹配的图块或图层");
    list.append(empty);
  }
  wrap.append(list);
  return wrap;
}

function toggleCadLockName(kind: CadLockKind, name: string, checked: boolean): void {
  const wanted = name.toUpperCase();
  const kept = cadLockNames(kind).filter((part) => part.toUpperCase() !== wanted);
  if (checked) kept.push(name);
  saveCadLock(kind, kept);
}

function cancelCadInspection(st: SurfaceState): void {
  cadInspect.token += 1;
  cadInspect.running = false;
  // 换了来源，收集到的图块和图层就不再属于这一批图纸。
  const key = `${normalizeUserPath(st.sourcePath)}\n${st.sourcePaths.join("\n")}`;
  if (key !== cadInspect.sourceKey) {
    cadInspect.sourceKey = key;
    cadInspect.blocks = new Map();
    cadInspect.layers = new Map();
    cadInspect.inspected = new Set();
    cadInspect.failures = new Map();
    cadInspect.search = "";
  }
}

/** 扫描完，DWG 不多也不大时自动逐张统计；否则留给清单上方的「全部统计」按钮。 */
function autoCountCadAfterScan(st: SurfaceState, scanToken: number): void {
  if (scanToken !== scanTokens.get("cad")) return;
  const pending = cadPendingFiles(st);
  if (!pending.length || pending.length > CAD_AUTO_COUNT_MAX_FILES) return;
  if (!pending.every((f) => typeof f.size === "number" && f.size <= CAD_AUTO_COUNT_MAX_BYTES)) return;
  void inspectCadDrawings(st, pending.map((f) => f.path));
}

function cadPendingFiles(st: SurfaceState): FileItem[] {
  return st.files.filter((f) => cadCountsPending(f) && !isRisky("cad", f));
}

async function inspectCadDrawings(st: SurfaceState, paths: string[]): Promise<void> {
  if (!paths.length || (st.task && !st.task.task.terminal)) return;
  const token = ++cadInspect.token;
  cadInspect.running = true;
  cadInspect.done = 0;
  cadInspect.total = paths.length;
  rerender("cad");
  try {
    const c = await getClient();
    for (const path of paths) {
      if (token !== cadInspect.token) return;
      try {
        const response = await c.request<JsonObject>("/api/cad/inspect", {
          method: "POST",
          body: JSON.stringify({
            path,
            source_language: st.sourceLang,
            target_language: st.targetLang,
            include_block_text: Boolean(st.toggles.get("cadBlockText")),
            locked_blocks: cadLockText("blocks"),
            locked_layers: cadLockText("layers"),
          }),
        });
        if (token !== cadInspect.token) return;
        const file = st.files.find((f) => f.path === path);
        if (file) {
          file.text_count = numOrNull(response.text_count);
          file.candidate_count = numOrNull(response.candidate_count);
          file.uncertain_count = numOrNull(response.uncertain_count);
          file.counts_pending = false;
        }
        if (!cadInspect.inspected.has(path)) {
          cadInspect.inspected.add(path);
          mergeCadContainers(cadInspect.blocks, response.blocks);
          mergeCadContainers(cadInspect.layers, response.layers);
        }
        cadInspect.failures.delete(path);
      } catch (error) {
        if (token !== cadInspect.token) return;
        // 一张读不了不影响其余的：这一行保持「开始后统计」，任务里会给出具体原因。
        cadInspect.failures.set(path, redactedText((error as Error)?.message, t("图纸读取失败。")));
      }
      cadInspect.done += 1;
      rerender("cad");
    }
  } finally {
    if (token === cadInspect.token) {
      cadInspect.running = false;
      const failed = cadInspect.failures.size;
      if (failed) showToast({ message: t("{0} 张图纸未能读取，将在开始翻译后再试。", failed), error: true });
      rerender("cad");
    }
  }
}

function mergeCadContainers(target: Map<string, CadContainer>, raw: unknown): void {
  if (!Array.isArray(raw)) return;
  for (const item of raw) {
    const entry = record(item);
    const name = text(entry.name);
    if (!name) continue;
    const existing = target.get(name);
    if (existing) {
      existing.texts += num(entry.texts);
      existing.files += 1;
      existing.sample ||= text(entry.sample);
    } else {
      target.set(name, { name, texts: num(entry.texts), files: 1, sample: text(entry.sample) });
    }
  }
}

/** 文件清单上方：还有 DWG 没统计时给「全部统计」，统计中显示进度和「停止」。 */
function buildCadCountBar(st: SurfaceState): HTMLElement | null {
  const pending = cadPendingFiles(st);
  if (!cadInspect.running && !pending.length) return null;
  const bar = el("div");
  bar.style.cssText = "display:flex;align-items:center;gap:10px;padding:6px 12px;font-size:12px;color:var(--ink-2);border-bottom:1px solid var(--line)";
  const label = el("span");
  label.style.flex = "1";
  label.textContent = cadInspect.running
    ? t("正在转换并统计第 {0} / {1} 张图纸，可以先调整设置", Math.min(cadInspect.done + 1, cadInspect.total), cadInspect.total)
    : t("{0} 张 DWG 尚未统计文字数。现在统计会逐张转换，转换结果在翻译时直接使用。", pending.length);
  bar.append(label);
  bar.append(createButton({
    label: cadInspect.running ? t("停止统计") : t("全部统计"),
    size: "mini",
    onClick: () => {
      if (cadInspect.running) {
        cancelCadInspection(st);
        rerender("cad");
      } else {
        void inspectCadDrawings(st, pending.map((f) => f.path));
      }
    },
  }));
  return bar;
}
