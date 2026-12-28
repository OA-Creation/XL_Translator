"""Internal on/off switches for the translation upgrade (design doc §13.1).

These are not user settings.  Each new behaviour of the upgrade ships behind
one switch so it can be turned back off without a code change if it misbehaves
in the field.  The default is what ships; the environment variable
``TRANSLATOR_SWITCH_<NAME>`` (``1/0``, ``on/off``, ``true/false``) overrides it
for tests, measurements and emergency rollback.

Once a behaviour has been on in a release without trouble its switch is removed with the old code path
(design doc §10.3 / §13.1, 5.6).  A removed switch's environment variable is simply ignored.  Removed on 2026-12-04,
after 11.0.0 shipped with them on:

- the eight ``unified_core_*`` switches (#487, #489): every format runs through ``core.translation_core`` only;
- ``concurrency_recovery``, ``persistent_transport``, ``streaming_receive``, ``docx_fast_text``,
  ``document_terms_fast``: speed and transport only, translations unchanged.

Removed on 2026-12-14, after 11.2.0 and 11.3.0 shipped with them on (issue #666), format and filter switches:
``pdf_reflow_core``, ``pdf_reflow_glued_words``, ``pdf_reflow_url_gaps``, ``pdf_inline_math``,
``pdf_inplace_column_uniform``, ``pdf_inplace_cell_stack``, ``pdf_inplace_underline_clear``,
``pdf_layout_inplace_first``, ``pdf_inplace_range_words``, ``pdf_inplace_question_heading``,
``pdf_inplace_spread_join``, ``pdf_inplace_column_edge``, ``grid_context``, ``cad_cyrillic_font``, ``office_charts``,
``word_heading_sentence_rule``, ``untranslated_source_words``.

Removed on 2026-12-14 (issue #666), core and flow switches: ``ordered_batching``, ``ordered_columns``,
``numbered_return``, ``context_pack``, ``context_neighbours``, ``context_column_strict``, ``adaptive_batch``,
``full_review``, ``full_review_retry``, ``full_review_by_file``, ``skip_target_language``, ``dedup_across_files``,
``resume_ledger``, ``document_terms_rounds``, ``typography_rules``, ``strong_last_retry``, ``user_rules``,
``user_rules_skip_memory`` and the seven ``align_*`` switches.

What is left: four experiment knobs that stay off (``skeleton_first``, ``json_output``, ``sampling_temperature``,
``tm_fuzzy_examples``) so the ruler can measure them again, switches turned on in verification batches 7–9 and the
CAD layout promotion (kept one release as rollback), and switches waiting for a verification batch or decision
(docs/VERIFICATION_BATCHES.md).
"""

from __future__ import annotations

import os

# 先翻骨架（细则 6.4）：标题、表头、表名先翻一轮，正文批里附上它们的已定译文。
# 实验 E6 没证明有用（表头离开了正文批，D 组反而掉分），保持关。
SKELETON_FIRST = "skeleton_first"
# 带编号返回时，兼容 OpenAI 的接口加「只返回 JSON」参数（细则 5.4）。E1 量过没有帮助，保持关。
JSON_OUTPUT = "json_output"
# 翻译请求固定较低的采样温度（细则 Q6，实验 E5，core.sampling）。2026-12-03 量过 0.2 和 0：
# gpt-6-luna 几遍之间没更一致、盲评变差，保持关（细则 7.7）。
SAMPLING_TEMPERATURE = "sampling_temperature"
# 记忆库里相似的句子当参考例子（细则第十一节 Q8，core.tm_fuzzy）：翻每批之前给批里每句找记忆库里最相似的
# 一两条旧译文（整句不同），随批附上当参考，用户改过的优先，不直接套用。2026-12-05 尺子量过没变好（附了参考的段落
# 盲评略差，模型照抄参考句式，细则 Q8 实验记录）。maple 2026-12-05 定：保持关，只作程序内部开关，不在界面或设置里
# 给用户看，不登记批测；以后有新想法再改。
TM_FUZZY_EXAMPLES = "tm_fuzzy_examples"
# PDF 按页自动选择：扫描页要整页图像翻译、却没有图像翻译模型时，不再整页保留原样，改走原位替换（core/pdf_vector）：
# 本地文字识别（PP-OCR）找出每行字，有能看图的文本模型时逐框再读一遍，译文走统一核心；每行按底色盖住原文、写上
# 译文；底色不干净（压在照片、印章、手写上）的行不盖，保留原文列入「需复核」。会改译文（以前这类页没有译文），
# 批测第 7 批（2026-12-14）不变差后默认开。有图像模型时扫描页照旧整页图像翻译。
PDF_SCAN_OVERLAY_FALLBACK = "pdf_scan_overlay_fallback"
# PDF 扫描件叠的看不见的文字层（可搜索 PDF，core/pdf_vector/hidden_text.py）：除了渲染模式 3，字照常画但被后画的
# 整页扫描图盖住的（ABBYY「文字在页面图像下面」）、透明度为 0 的（没装 PDF 处理组件时也认）也不算看得见的字；扫描
# 图上另有少量看得见的字（扫描后加的页脚、水印字）的页仍是扫描页。这些页以前按文字页段落重排或转 Word，译文写在
# 扫描图上面、原图里的字没盖住；现在按扫描页走：有图像模型整页图像翻译，没有时（开关 pdf_scan_overlay_fallback）
# 识别后盖字。盖字时只拿掉看不见的那层字，看得见的字留着照常翻。会改译文；批测第 7 批（2026-12-14）不变差后默认开。
PDF_SCAN_HIDDEN_TEXT = "pdf_scan_hidden_text"
# PDF 段落重排（BabelDOC）静默跳过旋转 90°/270° 的竖排文字行（反馈 #43：发票左侧竖排的阿拉伯文窄条原样留着），
# 逐页检查以前只看横排成句行、看不见它们，判通过。开着时这类行原样留在译文里就判「有段落没有翻译」，退回别的
# 方式（原位替换能处理竖排）。会改走法；批测第 7 批（2026-12-14）不变差后默认开。
PDF_CHECK_ROTATED_UNTRANSLATED = "pdf_check_rotated_untranslated"
# PDF 段落重排检查补齐旋转行漏检（反馈 #43 复验）：发票/单据侧栏竖排「阿文/外文+发票号/日期」数字占比常达
# 35%–51%，超过旧阈值 20% 被跳过，且 BabelDOC 写回时把旋转行拆碎成逐字逆序断行导致整行子串匹配失配。开着时：
# 放宽数字占比上限至 60%（仍要求 ≥3 词且含 ≥2 个 ≥3 字母实词、排除 arXiv 边注，避免竖排页码和表格纯数字列误报），
# 整行未命中时按同区域旋转译文行的外文字母多重集留存率（≥75%）判漏翻。会改走法；批测第 9 批（2026-12-15）不变差后默认开（反馈 #43）。
PDF_CHECK_ROTATED_MIXED = "pdf_check_rotated_mixed"
# PDF 混合扫描页（反馈 #43 第 2 页）：整页/大面积不透明底图（≥50% 页面积）里嵌入大块扫描文档区域、顶层只叠
# 少量可见文字（≤400 字符、正文面积占比 <8%，掩码掉可见文字后图内仍检出白底黑字多行文档墨迹）时，按扫描页处理
# （有图像模型整页图像翻译，无图像模型配合 pdf_scan_overlay_fallback 走识别后盖字，且保留顶层可见文字照常翻译）。
# 避免把纯色/花边底图、插图、封面照片的普通文字页误判为扫描页。会改走法与译文；批测第 9 批（2026-12-15）不变差后默认开（反馈 #43）。
PDF_SCAN_MIXED_PAGE = "pdf_scan_mixed_page"
# PDF 原位替换、扫描页逐框读字：目录和条文里的条目不再接成一段（core.pdf_vector.extract.entry_starts），上一行
# 以条目号开头（「6.4」「Appendix A」）或以引导点加页码结尾、下一行又以条目号开头（「6.5」「6. 5」「Appendix B」）
# 时下一行是另一条；以前标题和引导点被识别成两截，标题像排满了一行，「6.4…」「6.5…」并成一条译、写在一行里。
# 以虚词结尾（「…Performance of」）、下一行缩进的接成一条（悬挂缩进最多 10 个行高，不要求排满），不再留下「检验of」。
# 看图模型逐框读出的字里的 HTML 转义（「&nbsp;61」）还原成字（core.pdf_page_text_list.read_boxes_with_model），
# 本地识别读到的字本来就有的不动。会改译文；批测第 8 批（2026-12-15）不变差后默认开（事项 178）。
PDF_INPLACE_TOC_ENTRIES = "pdf_inplace_toc_entries"

# CAD 仅译文：四周没有格线的多行文字（说明、图名、引出注释）译文变长时也防溢出（core.cad_loose_mtext）。
# 以前只管格子里的多行文字，格子外的不缩也不报告：没设宽度的一行伸过旁边的文字、线，设了宽度的多折几行压到下面。
# 现在按单行文字那套边界缩字宽/字高（顶、中对齐的一行缩后插入点下移，基线不动），设了宽度的按下方（上方）最近的
# 文字和线缩，到最小比例仍放不下进报告。只改大小，不改译文；批测第 7 批（2026-12-14）不变差后默认开。
CAD_LOOSE_MTEXT_FIT = "cad_loose_mtext_fit"

# CAD 仅译文：「对齐」「布满」（72=3/5）的单行文字不再整条跳过防溢出（core.cad_aligned_text）。以前这类文字由
# CAD 撑满原来两点之间，长译文「对齐」的缩成极小的字、「布满」的压成一条；现在按两点间距÷译文自然宽度算压缩比，
# 比默认缩放比例还小的改普通左对齐、字高不变，交给常规防溢出缩，放不下进报告；「对齐」明显变短的改居中保原字高。
# 只改摆放，不改译文；批测第 7 批（2026-12-14）不变差后默认开。
CAD_ALIGNED_TEXT_FIT = "cad_aligned_text_fit"

# CAD 补漏翻（core.cad_translation.extract_cad_text_units，CAD_translator 调研 2026-12-12 第 4 节）。会改译文；
# 下面三个和合并拆开文字、字间空格、图层上下文都在批测第 7 批（2026-12-14）不变差后默认开。
#: 不是当前布局的那些布局（图块里的 *Paper_Space0、*Paper_Space1……）上的文字也翻；以前只翻模型空间和当前布局。
CAD_OTHER_LAYOUTS = "cad_other_layouts"
#: 尺寸标注：带 <> 又有真实词的替代文字（「<> 通长」）冻结 <> 后翻；标注图上显示的那份（组码 2 指向的 *D 匿名图块）
#: 跟着替代文字的译文一起改；弧长标注、大半径标注也翻替代文字。以前带 <> 的整条跳过，*D 图块里还是原文。
CAD_DIMENSION_TEXT = "cad_dimension_text"
#: 多重引线：内容是图块的，图块属性的值也翻；改过字的多重引线删掉存在里面的旧图形缓存（代理图形），
#: 别的看图软件不再显示旧字。
CAD_MLEADER_TEXT = "cad_mleader_text"
#: 拆开写的文字先合成整句再翻（仅译文时）：上下拆成几行的短标签（「设备 / 基坑」）合成一句翻，译文按各行原来的
#: 宽度拆回；一个字一个实体排在同一条基线上（或竖着一列）的，合成一句翻，译文写进一个字，其余几个字删掉。
CAD_TEXT_MERGE = "cad_text_merge"
#: 汉字之间的空格（「设 计」「图　　名」）去掉后再去重、查记忆库、送模型（源语言是中文或自动识别时）；
#: 写回仍按各自原文的位置。以前「设 计」「设计」算两条，各问一次，译法可能不一样。
CAD_CJK_SPACES = "cad_cjk_spaces"
#: 按图层列出要翻的短标签，随每批翻译请求附上：图层名多半标着专业，同一个词在不同专业意思不同时模型按图层理解。
#: 同一个词在不同图层仍只翻一次。
CAD_LAYER_CONTEXT = "cad_layer_context"

#: CAD 排版第 2 步（maple 2026-12-14 确认的排版方案）：双语时也把拆开写的文字合成一个翻译单元（同一行左右挨着的、
#: 上下拆行的、逐字的），译文按整组的位置排；原图已经带着目标语言对照的（中文旁的法文、法文旁的中文）不再翻一遍；
#: GBK 字节被当西文存的老编码中文还原后翻译，原文乱码改写成还原的中文；规则拿不准的已有译文成对批量问
#: 「统一与复核」的模型核对（core.cad_pair_check，一般每张图 1–2 次请求）。会改译文；批测第 7 批 7b 不变差、
#: 第六/七/八次全量图纸复测通过，2026-12-15 由 cola 代 maple 拍板于 11.4.0 默认开。
CAD_LAYOUT_UNITS = "cad_layout_units"
#: Excel 和 Word：模型明显译错语种的自然句重译一次，没改好或句子带数字就保留初稿；
#: 这些句子（重译成功的也算）都标需复核、不进记忆库。
#: 只有出问题的句子多一次请求。2026-12-24 用 Claude Haiku 测过（自编样本），结果见 docs/VERIFICATION_BATCHES.md。
TASK_TARGET_LANGUAGE_CHECK = "task_target_language_check"
#: 同上，用于文件流程（PPT、文本、字幕、扩展格式）和 PDF 段落重排。
FILE_TARGET_LANGUAGE_CHECK = "file_target_language_check"
#: 文件流程给同一块里的可靠邻文和已定译法，待批测。没有块元数据时不附上下文。
FILE_CONTEXT_PACK = "file_context_pack"
#: PPTX text bodies and explicit text paragraphs supply same-block metadata, pending verification.
FILE_ADAPTER_BLOCKS = "file_adapter_blocks"
#: 译文必须是目标语言（R6.10）：中译法译成了英文这类，带着「必须译成目标语言」重译一次，还不是就列需复核。
#: 多一次模型请求（只有出问题的那几条）；批测第 7 批 7b 不变差、第六/七/八次全量图纸复测通过，
#: 2026-12-15 由 cola 代 maple 拍板于 11.4.0 默认开。
CAD_TARGET_LANGUAGE_CHECK = "cad_target_language_check"

#: 图纸写回前核对单位、括号和条款号，只标需复核，不重译。
CAD_DETERMINISTIC_QA = "cad_deterministic_qa"
#: CAD 排版第 3 步（maple 2026-12-14 确认的排版方案）：双语时标签、表格格、引线标注改由新排版核心排
#: （core/cad_layout_core.py）：译文默认在原文下方、字高 0.8 倍、太宽按词换行（2 倍原文宽）、只硬性不压字和不出格，
#: 一格一段的原文和译文格内上下排，引线标注的译文贴肩线下。第 4 步：大段说明整块放原文块右侧并排或下方，
#: 表格里的译文先排进同一格（格里原文同比缩小，最小 0.7 倍），排不下而旁边有空白才另画一张并排译文表。
#: 会改排版；批测第 7 批 7b 不变差、第六/七/八次全量图纸复测通过，2026-12-15 由 cola 代 maple 拍板于 11.4.0 默认开。
CAD_LAYOUT_CORE = "cad_layout_core"
#: 记忆库整段复用（一格、一个标签单独就是这条词条）时首字母按习惯大写（core.tm_case.fit_standalone_case）：
#: 记忆库里存的「système aéraulique」单独成行时写成「Système aéraulique」；缩写、单位、带数字的不改，原文本身
#: 小写开头的拉丁文字照原文。词条提示词「必须采用」那句同时写明可按语法调整大小写。会改译文；批测第 7 批（2026-12-14）不变差后默认开。
TM_STANDALONE_CASE = "tm_standalone_case"
#: 订阅账号登录（#661：CLIProxyAPI 组件下载、代理进程、OAuth 登录与订阅连接）。功能没做完，默认关；关着时
#: 不下载组件、不起代理进程，相关接口返回「订阅登录未开启」。不改译文，不登记批测；做完后由 maple 决定何时打开。
#: 除 TRANSLATOR_SWITCH_SUBSCRIPTION_ACCOUNTS_ENABLED 外，TRANSLATOR_ENABLE_SUBSCRIPTION=1 也能打开。
SUBSCRIPTION_ACCOUNTS_ENABLED = "subscription_accounts_enabled"
SUBSCRIPTION_DISABLED_MESSAGE = "订阅登录未开启。"
#: PDF 图像重绘同行指标值核对（core/formats/pdf/pdf_image_metric_check.py）：对带比较符/公差符
#: （≥ ≤ > < ± 及全角/ASCII 变体）或明确指标/结果列内的数值按行配对核对，补抓同页数字碰撞漏检的
#: 2–3 位错数（如 ≥40 误印成 ≥10）。11.4.1 默认关；待实测误报率后再决定是否开启。
PDF_IMAGE_METRIC_LINE_CHECK = "pdf_image_metric_line_check"
# 每页写回前只标记关键信息差异。
PAGE_KEY_INFO = "page_key_info"
# 扫描页逐处确认数字。数据、面板和重绘共用此开关。
SCAN_NUMBER_CONFIRM = "scan_number_confirm"
#: 图纸页把几何邻文只附给译文复查，不改变首轮翻译请求。
PAGE_REVIEW_CONTEXT = "page_review_context"

#: 智能模式下，按图纸页为可信文字层里的重复词定译法。
PAGE_DOCUMENT_TERMS = "page_document_terms"

#: 同上，用于 PDF 原位替换，只看可信的文字层，识别出来的字不重译。
PAGE_TARGET_LANGUAGE_CHECK = "page_target_language_check"

#: 第二版翻译提示词（core/prompt_v2.py）：规则去重、按语言对取舍，文档说明分栏，复查和审校共用同一份约定。
#: 会改译文；原型，新旧对比结果出来、maple 定了才考虑打开。
PROMPT_V2 = "prompt_brief"

#: 下面三个都在第二版提示词打开时才起作用，分开是为了能分别量效果。
#: 内置规则后面再附常见错误的对错写法和理由（core/prompt_examples.py），提示词变长。
PROMPT_EXAMPLES = "prompt_examples"
#: 每批请求带上更多原文：短文档带全文，长文档放宽前后文的字数；文档说明也可以写得更长。
PROMPT_FULL_TEXT = "prompt_full_text"
#: PDF 原位替换：只有两三个字母的短格子（GO、ml）也交给模型判断译不译，提示词改用第二版的规则。
PDF_SHORT_LABELS = "pdf_short_labels"

_DEFAULTS: dict[str, bool] = {
    PROMPT_V2: False,
    PROMPT_EXAMPLES: False,
    PROMPT_FULL_TEXT: False,
    PDF_SHORT_LABELS: False,
    PAGE_TARGET_LANGUAGE_CHECK: True,
    PAGE_DOCUMENT_TERMS: True,
    PAGE_KEY_INFO: True,
    SCAN_NUMBER_CONFIRM: False,
    PAGE_REVIEW_CONTEXT: True,
    JSON_OUTPUT: False,
    SAMPLING_TEMPERATURE: False,
    SKELETON_FIRST: False,
    TM_FUZZY_EXAMPLES: False,
    CAD_LOOSE_MTEXT_FIT: True,
    CAD_ALIGNED_TEXT_FIT: True,
    PDF_SCAN_OVERLAY_FALLBACK: True,
    PDF_INPLACE_TOC_ENTRIES: True,
    PDF_SCAN_HIDDEN_TEXT: True,
    PDF_CHECK_ROTATED_UNTRANSLATED: True,
    PDF_CHECK_ROTATED_MIXED: True,
    PDF_SCAN_MIXED_PAGE: True,
    CAD_OTHER_LAYOUTS: True,
    CAD_DIMENSION_TEXT: True,
    CAD_MLEADER_TEXT: True,
    CAD_TEXT_MERGE: True,
    CAD_CJK_SPACES: True,
    CAD_LAYER_CONTEXT: True,
    CAD_LAYOUT_UNITS: True,
    CAD_TARGET_LANGUAGE_CHECK: True,
    CAD_DETERMINISTIC_QA: True,
    FILE_TARGET_LANGUAGE_CHECK: True,
    FILE_CONTEXT_PACK: False,
    FILE_ADAPTER_BLOCKS: False,
    TASK_TARGET_LANGUAGE_CHECK: True,
    CAD_LAYOUT_CORE: True,
    TM_STANDALONE_CASE: True,
    SUBSCRIPTION_ACCOUNTS_ENABLED: False,
    PDF_IMAGE_METRIC_LINE_CHECK: False,
}

_TRUE = {"1", "true", "on", "yes"}
_FALSE = {"0", "false", "off", "no"}


def env_name(name: str) -> str:
    return f"TRANSLATOR_SWITCH_{name.upper()}"


def is_enabled(name: str) -> bool:
    """Return whether the internal switch ``name`` is on right now."""
    raw = str(os.environ.get(env_name(name), "") or "").strip().casefold()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return _DEFAULTS.get(name, False)


def subscription_accounts_enabled() -> bool:
    """Return whether subscription-account login (#661) is switched on."""
    raw = str(os.environ.get("TRANSLATOR_ENABLE_SUBSCRIPTION", "") or "").strip().casefold()
    return raw in _TRUE or is_enabled(SUBSCRIPTION_ACCOUNTS_ENABLED)
