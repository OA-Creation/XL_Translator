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

What is left: switches that change translations, kept one more release as a rollback and then removed together
(§13.1 has the list and the rule), and three experiment knobs that stay off (``skeleton_first``, ``json_output``,
``sampling_temperature``) so the ruler can measure them again.
"""

from __future__ import annotations

import os

# 有序组批：待译文字按原文先后、按章节 / 表格区分批（工作包 2a，core.unit_order）。
# 尺子证明不变差后默认开（2026-12-02，细则 4.4 执行记录）。
ORDERED_BATCHING = "ordered_batching"
# 有序组批里，放不进一批的把握「高」的表按列排（关掉就一律按行；实验 E3 定）。
ORDERED_COLUMNS = "ordered_columns"
# 带编号返回：请求每条带编号、返回编号到译文的对照，缺哪条只补哪条（工作包 2b，core.numbered_batch）。
# 尺子留出的一半判定不变差后默认开（2026-12-02，细则 5.5 后的执行记录）。
NUMBERED_RETURN = "numbered_return"
# 上下文包（工作包 3a，core.context_pack）：每批附上位置和表头（档位 1）。
# 尺子量过（档位 2，留出的一半判定不变差、调参的一半盲评变好）后默认开（2026-12-03，细则 6.5 后的执行记录）。
CONTEXT_PACK = "context_pack"
# 上下文包再加前后几条原文（档位 2，要 context_pack 也开着）。
CONTEXT_NEIGHBOURS = "context_neighbours"
# 先翻骨架（细则 6.4）：标题、表头、表名先翻一轮，正文批里附上它们的已定译文。
# 实验 E6 没证明有用（表头离开了正文批，D 组反而掉分），保持关。
SKELETON_FIRST = "skeleton_first"
# 带编号返回时，兼容 OpenAI 的接口加「只返回 JSON」参数（细则 5.4）。E1 量过没有帮助，保持关。
JSON_OUTPUT = "json_output"
# 批的大小按模型自适应（工作包 3b，core.batch_tiers）。2026-12-02 尺子 E1 量过两轮
# （tests/quality_bench/results，e1raw / e1raw-r2）：gpt-6-luna 到第 3 档不变差，默认开；
# 没量过的模型照旧第 1 档。
ADAPTIVE_BATCH = "adaptive_batch"
# 翻译请求固定较低的采样温度（细则 Q6，实验 E5，core.sampling）。2026-12-03 量过 0.2 和 0：
# gpt-6-luna 几遍之间没更一致、盲评变差，保持关（细则 7.7）。
SAMPLING_TEMPERATURE = "sampling_temperature"
# 全文审校（工作包 4，core.full_review）：翻译和各道检查都做完后，按窗口通读译文、只改窗口里看得出的问题。
# maple 2026-12-02 定为默认开（细则 0.3 第 4 条）。
FULL_REVIEW = "full_review"
# 全文审校的窗口没审成（读超时、服务端出错、答案读不出）时隔一会再问（core.full_review.WINDOW_RETRY_DELAYS）。
# 限流本来就按共享退避重发，不在此列。会让中转站忙时多审几个窗口、改动译文，所以先关着等批测
# （docs/VERIFICATION_BATCHES.md，2026-12-03 中转站忙时尺子里一份文档 7 个窗口读超时没审）。
FULL_REVIEW_RETRY = "full_review_retry"
# 全文审校接进「按文件」的走法（R7.7，core.translation_core.rules_text.full_review）：PPT、文本、字幕和装的
# 扩展格式翻完、各道修复做完后也按窗口通读一遍（以前只有 Excel、Word 有）。整体审查 12-05 第 6 条。
# 会改译文：先默认关，等批测（docs/VERIFICATION_BATCHES.md）。``full_review`` 关着时这个也不起作用。
FULL_REVIEW_BY_FILE = "full_review_by_file"
# 「按文件」的走法跳过已经是目标语言的内容（R1.2，core.translation_core.rules_text.skip_target_language）：
# PPT、文本、字幕中译英时，原本就是英文的段落不再发给模型改写，原样写回。判断和 Excel、Word、CAD 用同一套
# （core.translation_coverage、core.text_language），拿不准的照常翻。整体审查 12-05 第 15 条③。
# 会改译文：先默认关，等批测（docs/VERIFICATION_BATCHES.md）。
SKIP_TARGET_LANGUAGE = "skip_target_language"
# 「按文件」的走法一个任务里同一句只翻一次（core.translation_core.pipeline.CoreFlow 的 DedupScope.TASK）：一批 PPT、
# 文本、字幕里，前面文件定了稿的句子后面的文件直接沿用，不再问模型（以前每个文件各翻一遍，同一句可能两种译法）。
# 整体审查 12-05 第 15 条②。会改译文：先默认关，等批测（docs/VERIFICATION_BATCHES.md）。
DEDUP_ACROSS_FILES = "dedup_across_files"
# 「按文件」的走法续译记账（core.translation_core.resume_ledger）：PPT、文本、字幕翻译时把模型每批的回答和每个文件的
# 定稿记进任务过程文件夹；停止、出错、额度用完后「继续上次翻译」，定稿的直接用、付过钱的回答不再付一次。
# 整体审查 12-05 第 15 条①（maple 12-05 15:49、16:03 定）。不开时不记不读、输出不变；开了接着翻的译文
# 会和重新翻的不同，先默认关，等批测（docs/VERIFICATION_BATCHES.md）。
RESUME_LEDGER = "resume_ledger"

# 长文档的统一用词按规模加量（细则第十一节 Q3，core.document_terms.term_rounds）：每 3 万折算字多定一轮词，
# 最多 6 轮，后一轮带上前几轮已定的词。不到 3 万折算字的文档不受影响。2026-12-03 用 7.2 万折算字的长样本 zh-x2
# 量过（细则 Q3 执行记录）：术语前后不一三对都少了一截，盲评三对平均在波动内，默认开。
DOCUMENT_TERMS_ROUNDS = "document_terms_rounds"

# 拉齐扩展格式（PPT、文本、字幕）、CAD、Excel 缺的质量工序（工作包 5.0 之后，maple 2026-12-02
# 选「现在开拉齐工作包」）。编号对应 docs/UNIFIED_CORE_STEP_INVENTORY_2026-12-02.md。
# 每项先关着做，尺子量过不变差再改成默认开：2026-12-02 量过（tests/quality_bench/results，align-off / align-on），
# 全部默认开。
#: R9.1 / R9.2：扩展格式、CAD 把整句最终译文存进记忆库（入库口同样拦带残留的）。
ALIGN_STORE_SENTENCES = "align_store_sentences"
#: R3.2：扩展格式、CAD 复查时带前后各 3 条原文。
ALIGN_REVIEW_CONTEXT = "align_review_context"
#: R5.12：CAD 核对证件号、日期、人名，对不上的标需复核。
ALIGN_CAD_KEY_INFO = "align_cad_key_info"
#: R7.1：扩展格式「自动识别场景」时先为反复出现的词定统一译法。
ALIGN_DOCUMENT_TERMS = "align_document_terms"
#: R6.2：扩展格式、CAD 译文里残留原文时带着残留片段请模型补译（修复阶梯）。
ALIGN_RESIDUAL_REPAIR = "align_residual_repair"
#: R1.1：扩展格式不送单独成段的型号代码、标准号、网址路径。
ALIGN_SKIP_LITERALS = "align_skip_literals"
#: R5.15：Excel、扩展格式写完后读一遍成品，查还有没有未译原文、译文有没有写丢。
ALIGN_POST_WRITE_CHECK = "align_post_write_check"

# 统一翻译核心（工作包 5.1–5.5）每种格式各有一个切回旧流程的开关（unified_core_*）；旧流程和这 8 个开关
# 在 5.6（2026-12-04）一起删了，现在所有格式只有统一核心这一条。

# 排印规则（细则第十一节 Q7，core.typography_rules / core.typography_step）：定稿前按目标语言把标点和空格
# 归一（法文问号前的不换行空格、中文里的半角标点……），不调模型。统一核心、Excel、Word、PDF 原位替换、
# CAD 共用这一个开关。2026-12-03 尺子量过（tests/quality_bench/results/runs/q7-on、q7-on-formats，
# 另把规则套到 main-1203r2 三遍和 51-on 存下的译文上重新计分：检查点、术语 0 变化），默认开。
TYPOGRAPHY_RULES = "typography_rules"

# 最后一轮重译换更强的模型（细则第十一节 Q4，core.strong_retry）：规则没过、重译到最后一轮的条目，
# 用户配了另一个清洗模型时交给它。2026-12-03 量过（尺子 q4-on、定向实验 results/q4/q4-r1）：
# 尺子上一次都没走到最后一轮、译文和没这个功能时一样，定向实验 luna 第一轮就全改对；不变差，默认开（细则 Q4 执行记录）。
STRONG_LAST_RETRY = "strong_last_retry"

# 段落重排（BabelDOC）的提示词多一句（core.babeldoc_component.reflow_rules）：PDF 里读出来的字有时词间少了空格
# （「modelpredicted」「3.2days」「at3.0」），照「数字、单位、编号原样抄」的规则，模型把它们当成编号原样留下，
# 译文里出现「出现在at3.0 days」；「Fig. 1」也被当成引用标记没翻。告诉模型这是读 PDF 丢了空格、按分开的词翻，
# days 这类单位词和 Fig. 1、Table 2 这类图表号照常翻，只有 mm、°C 这类单位符号原样。README 样本论文第 2 页，
# 2026-12-03。会改译文：默认关，等批测（docs/VERIFICATION_BATCHES.md）。
PDF_REFLOW_GLUED_WORDS = "pdf_reflow_glued_words"
# 图纸短格子认行和列（core.grid_context）：PDF 原位替换、CAD 给「合」「分」这类短文字附上同一行左右、
# 同一列往上（表头）的文字。以前只看紧挨着的文字，表格一格宽、一行高，常常什么都找不到。
GRID_CONTEXT = "grid_context"
# 上下文包：整批都在同一列才说「本批所在的列」，否则逐条说（core.context_pack）。会改 Excel/Word 的
# 提示词，按攒批验证规则先默认关，跟下一批全样本尺子一起量。
CONTEXT_COLUMN_STRICT = "context_column_strict"
# 我的规则（工作包 6.1，细则 10.8，core.user_rules）：用户自己加的保留原文、保护片段、附加要求、核对、
# 免于复核。没有用户规则时译文逐字节不变；有规则时按用户的意思改译文。maple 2026-12-04 定合并后直接
# 默认开（没有规则时开关开、关输出相同，五种格式已对过）。关着时界面上不显示「我的规则」。
USER_RULES = "user_rules"
# PDF 原位替换：句中公式（λ_n、h_eq、Q̇ 这类小公式）在译文里照抄的，把原文那一小块原样贴过去，下标、斜体、
# 字母上的点都留着；以前用译文字体重写成「heqH/k」「λn」（core.pdf_vector.inline_math，README 样本论文，
# 2026-12-04）。只改怎么画，送去翻译的文字和译文都不变。
PDF_INLINE_MATH = "pdf_inline_math"
# PDF 原位替换：放不下时同一表格列的各行统一用这一列最小的缩放比例（表头不并组，写不下的行不拉低整列），
# 以前每格各缩各的，同一列 100%、70%、60% 混在一起（core.pdf_vector.column_uniform）。只改字号，不改译文。
# maple 2026-12-05 定默认开，仍随下一批批测看效果（docs/VERIFICATION_BATCHES.md）。
PDF_INPLACE_COLUMN_UNIFORM = "pdf_inplace_column_uniform"
# Word 只靠文字形状认标题（不是标题样式）时，以句末标点结尾的不算标题（core.word_document._detect_heading_level）。
# 以前「7 pattes à scellement.」被当成第 7 章，后面整段挂错章。这个判断也决定有序组批怎么分章节、上下文包写的
# 标题路径、封面保护到哪，会改译文；批测第 3 批（2026-12-06）不变差后默认开（docs/VERIFICATION_BATCHES.md）。复核表的位置显示不跟开关，
# 一直用新判定（core/word_positions.py）。
WORD_HEADING_SENTENCE_RULE = "word_heading_sentence_rule"
# PDF 段落重排（BabelDOC）的页接进统一翻译核心（core/pdf_reflow_core.py，整体审查 12-05 第 1 条）：BabelDOC 只取段和
# 排版，段落走和 PPT、文本同一条「按文件」的核心，我的规则、记忆库整句复用、统一用词、前后文复查、残留修复、
# 排印规则、关键信息核对、存记忆库都生效。会改译文：批测第 4 批（2026-12-07）通过后默认开（docs/VERIFICATION_BATCHES.md）；
# 设置「翻译流程」表的 PDF 文字页那一列随它（core/translation_core/user_flow.py）。
PDF_REFLOW_CORE = "pdf_reflow_core"
# Excel、Word 里图表和 SmartArt 的文字（core/office_graphics.py，取字和写回和 PPT 共用 core/pptx_charts.py、
# core/pptx_smartart.py）：以前不翻也不提示，翻完图表标题、坐标轴还是原文。Excel 图表里链接到格子的系列名、
# 类别名照格子写完的译文写。会改译文（多翻了这些字），先默认关等批测（docs/VERIFICATION_BATCHES.md）。
OFFICE_CHARTS = "office_charts"

# 记忆库里相似的句子当参考例子（细则第十一节 Q8，core.tm_fuzzy）：翻每批之前给批里每句找记忆库里最相似的
# 一两条旧译文（整句不同），随批附上当参考，用户改过的优先，不直接套用。2026-12-05 尺子量过没变好（附了参考的段落
# 盲评略差，模型照抄参考句式，细则 Q8 实验记录）。maple 2026-12-05 定：保持关，只作程序内部开关，不在界面或设置里
# 给用户看，不登记批测；以后有新想法再改。
TM_FUZZY_EXAMPLES = "tm_fuzzy_examples"
# 「我的规则」命中的句子不直接复用记忆库里自动存的旧整句（「按要求重译」交接单第 6 条，maple 12-06）：我的规则第一期定过
# 记忆库直接复用的整句不过规则，用户加了新规则再重新翻译时，这些句子可能不按新规则。开着时这种句子交给模型带着规则重新翻；
# 用户手动维护的整句照用。会改译文；批测第 3 批（2026-12-06）不变差后默认开（docs/VERIFICATION_BATCHES.md）。
USER_RULES_SKIP_MEMORY = "user_rules_skip_memory"
# PDF 原位替换：表格里一格之内上下摞着的几行短字（表头「Prix / Unitaire / H.T en / Dhs」）并成一条送去翻译
# （core.pdf_vector.extract._join_cell_stacks）。以前一行一条：「H.T en」没有三个字母以上的词，当成代号原样留着，
# 「Prix」「Dhs」各翻各的（报价单 12-07）。会改译文；批测第 4 批（2026-12-07）不变差后默认开（docs/VERIFICATION_BATCHES.md）。
PDF_INPLACE_CELL_STACK = "pdf_inplace_cell_stack"
# 译成中文时，译文里还照抄着原文的小写词典词（「06 décembre」「Deux cent quatre mille dirham」）算没过自动检查，
# 交模型复查（core.translation_filter._untranslated_source_words，报价单 12-07）。会改译文；批测第 5 批（2026-12-08）不变差后默认开（docs/VERIFICATION_BATCHES.md）。
UNTRANSLATED_SOURCE_WORDS = "untranslated_source_words"
# PDF 原位替换：原文带下划线的行（日期、签名栏），译文往上挪到不压线（core.pdf_vector.underline，报价单 12-07，
# maple 12-07 选「修」）。只改摆放，不改译文和字号；批测第 5 批（2026-12-08）不变差后默认开（docs/VERIFICATION_BATCHES.md）。
PDF_INPLACE_UNDERLINE_CLEAR = "pdf_inplace_underline_clear"
# 版式页先原位替换（maple 2026-12-07「都按推荐做」）：按页自动选择、译成中日韩时，正文行占页面不到 12% 的文字页
# （幻灯片、宣传页、封面）先原位替换，没过检查再段落重排；都没过打平时先用原位替换。论文、报告这类成段正文的页
# 和译成拉丁文字时照旧先段落重排。会换掉这类页的译文和排版，批测第 5 批（2026-12-08）不变差后默认开（docs/VERIFICATION_BATCHES.md）。
PDF_LAYOUT_INPLACE_FIRST = "pdf_layout_inplace_first"
# PDF 原位替换：数字或编号中间夹着要译的连接短词（「20 à 25%」「CL08. à CL11.」）的行送去翻译
# （core.pdf_vector.classify._range_word，RTCM 翻译示例 12-07）。以前没有三个字母以上的词就当代号原样留下，
# 译文里留着法文「à」。会改译文；批测第 5 批（2026-12-08）不变差后默认开（docs/VERIFICATION_BATCHES.md）。
PDF_INPLACE_RANGE_WORDS = "pdf_inplace_range_words"
# PDF 原位替换：上下两行大写标题、下一行以问号结尾（「QUI FAIT / QUOI ?」「COMMENT S'APPLIQUE / LE RTCM ?」）
# 并成一条送去翻译（core.pdf_vector.extract.continues）。以前各翻各的，「由谁负责 / 什么？」断得别扭，
# 「如何实施 / RTCM是什么？」意思也错了（RTCM 翻译示例 12-07）。会改译文；批测第 5 批（2026-12-08）不变差后默认开。
PDF_INPLACE_QUESTION_HEADING = "pdf_inplace_question_heading"
# PDF 段落重排（BabelDOC）译成中日韩文时，交给它的段落里挨着网址、邮箱的空格换成它照样排出空白的字
# （core.babeldoc_component.keep_url_gaps）。以前分几行的网址并成一段后，排版时空格被丢掉，三个网址连成一串
# （RTCM 翻译示例封面 12-07）。不改译文文字，只改排版；批测第 5 批（2026-12-08）不变差后默认开。
PDF_REFLOW_URL_GAPS = "pdf_reflow_url_gaps"
# PDF 原位替换：两端对齐、PDF 里一个词一截存的行接回整行时，比这一行两头和别的整行对不对齐用实际位置（差 1 磅、
# 大字差一成字号以内算齐），不先取整（core.pdf_vector.extract._join_spread_lines）。以前取整后差了一点，rtcm-bee
# 第 2 页大写段落第一行被拆成一个词一截分开翻（「UNE 大 部分 DE SE 课程 EST 插座」，12-07）。会改译文；批测第 5 批（2026-12-08）不变差后默认开。
PDF_INPLACE_SPREAD_JOIN = "pdf_inplace_spread_join"
# PDF 原位替换：排满一栏（至少两行右边对齐）的段落，单栏页上译文也最多排到原文右边，多出来的往下换行
# （core.pdf_vector.writeback._column_end_along）。以前单栏页只受整页墨迹框限制，幻灯片右上角的日期把框撑宽，
# 一段译文写到页边（rtcm-bee 第 2 页，12-07）。只改摆放，不改译文；批测第 5 批（2026-12-08）不变差后默认开。
PDF_INPLACE_COLUMN_EDGE = "pdf_inplace_column_edge"
# CAD 译成俄文等西里尔、希腊字母时，译文改用 Arial（core.cad_writeback.compatible_font / inline_font）。以前
# 「推荐字体」没有这类语言的字体，退回原样式；中文图纸原样式带中文大字体，AutoCAD 把这些字母按全角汉字宽度画，
# 字距大、排版估宽又按半角算，叠在一起（反馈 #42）。「原字体」也一样换。只改字体，不改译文；批测第 6 批（2026-12-08）不变差后默认开。
CAD_CYRILLIC_FONT = "cad_cyrillic_font"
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
# PDF 原位替换、扫描页逐框读字：目录和条文里的条目不再接成一段（core.pdf_vector.extract.entry_starts），上一行
# 以条目号开头（「6.4」「Appendix A」）或以引导点加页码结尾、下一行又以条目号开头（「6.5」「6. 5」「Appendix B」）
# 时下一行是另一条；以前标题和引导点被识别成两截，标题像排满了一行，「6.4…」「6.5…」并成一条译、写在一行里。
# 以虚词结尾（「…Performance of」）、下一行缩进的接成一条（悬挂缩进最多 10 个行高，不要求排满），不再留下「检验of」。
# 看图模型逐框读出的字里的 HTML 转义（「&nbsp;61」）还原成字（core.pdf_page_text_list.read_boxes_with_model），
# 本地识别读到的字本来就有的不动。会改译文，先默认关，等批测（事项 178）。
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

# CAD 仅译文：有明确边界的短标签（单行文字），译文要缩到默认比例以下才放得下的，写回前把可用宽度折成字符数，
# 带原文、当前译文、上限请模型改短一次（core.fit_shorten，登记成 R6.9）。不超上限、数字代号不少、过了图纸的
# 数字检查和关键信息核对才采用，报告里标「为放下而改短」并列需复核，不进记忆库。多一次模型请求；批测第 7 批（2026-12-14）不变差后默认开。
CAD_SHORTEN_TO_FIT = "cad_shorten_to_fit"
#: CAD 排版第 2 步（maple 2026-12-14 确认的排版方案）：双语时也把拆开写的文字合成一个翻译单元（同一行左右挨着的、
#: 上下拆行的、逐字的），译文按整组的位置排；原图已经带着目标语言对照的（中文旁的法文、法文旁的中文）不再翻一遍；
#: GBK 字节被当西文存的老编码中文还原后翻译，原文乱码改写成还原的中文；规则拿不准的已有译文成对批量问
#: 「统一与复核」的模型核对（core.cad_pair_check，一般每张图 1–2 次请求）。会改译文：默认关，等批测。
CAD_LAYOUT_UNITS = "cad_layout_units"
#: 译文必须是目标语言（R6.10）：中译法译成了英文这类，带着「必须译成目标语言」重译一次，还不是就列需复核。
#: 多一次模型请求（只有出问题的那几条）；默认关，等批测。
CAD_TARGET_LANGUAGE_CHECK = "cad_target_language_check"
#: CAD 排版第 3 步（maple 2026-12-14 确认的排版方案）：双语时标签、表格格、引线标注改由新排版核心排
#: （core/cad_layout_core.py）：译文默认在原文下方、字高 0.8 倍、太宽按词换行（2 倍原文宽）、只硬性不压字和不出格，
#: 一格一段的原文和译文格内上下排，引线标注的译文贴肩线下。第 4 步：大段说明整块放原文块右侧并排或下方，
#: 表格里的译文先排进同一格（格里原文同比缩小，最小 0.7 倍），排不下而旁边有空白才另画一张并排译文表。
#: 会改排版：默认关，等批测。
CAD_LAYOUT_CORE = "cad_layout_core"
#: 记忆库整段复用（一格、一个标签单独就是这条词条）时首字母按习惯大写（core.tm_case.fit_standalone_case）：
#: 记忆库里存的「système aéraulique」单独成行时写成「Système aéraulique」；缩写、单位、带数字的不改，原文本身
#: 小写开头的拉丁文字照原文。词条提示词「必须采用」那句同时写明可按语法调整大小写。会改译文；批测第 7 批（2026-12-14）不变差后默认开。
TM_STANDALONE_CASE = "tm_standalone_case"
_DEFAULTS: dict[str, bool] = {
    ORDERED_BATCHING: True,
    ORDERED_COLUMNS: True,
    ALIGN_STORE_SENTENCES: True,
    ALIGN_REVIEW_CONTEXT: True,
    ALIGN_CAD_KEY_INFO: True,
    ALIGN_DOCUMENT_TERMS: True,
    ALIGN_RESIDUAL_REPAIR: True,
    ALIGN_SKIP_LITERALS: True,
    ALIGN_POST_WRITE_CHECK: True,
    NUMBERED_RETURN: True,
    JSON_OUTPUT: False,
    ADAPTIVE_BATCH: True,
    SAMPLING_TEMPERATURE: False,
    CONTEXT_PACK: True,
    CONTEXT_NEIGHBOURS: True,
    SKELETON_FIRST: False,
    TYPOGRAPHY_RULES: True,
    FULL_REVIEW: True,
    FULL_REVIEW_RETRY: True,
    FULL_REVIEW_BY_FILE: True,
    SKIP_TARGET_LANGUAGE: True,
    DEDUP_ACROSS_FILES: True,
    RESUME_LEDGER: True,
    STRONG_LAST_RETRY: True,
    DOCUMENT_TERMS_ROUNDS: True,
    PDF_REFLOW_GLUED_WORDS: True,
    GRID_CONTEXT: True,
    CONTEXT_COLUMN_STRICT: True,
    USER_RULES: True,
    PDF_INLINE_MATH: True,
    PDF_INPLACE_COLUMN_UNIFORM: True,
    WORD_HEADING_SENTENCE_RULE: True,
    PDF_REFLOW_CORE: True,
    OFFICE_CHARTS: True,
    TM_FUZZY_EXAMPLES: False,
    USER_RULES_SKIP_MEMORY: True,
    PDF_INPLACE_CELL_STACK: True,
    UNTRANSLATED_SOURCE_WORDS: True,
    PDF_INPLACE_UNDERLINE_CLEAR: True,
    PDF_LAYOUT_INPLACE_FIRST: True,
    PDF_INPLACE_RANGE_WORDS: True,
    PDF_INPLACE_QUESTION_HEADING: True,
    CAD_CYRILLIC_FONT: True,
    CAD_LOOSE_MTEXT_FIT: True,
    CAD_ALIGNED_TEXT_FIT: True,
    PDF_REFLOW_URL_GAPS: True,
    PDF_INPLACE_SPREAD_JOIN: True,
    PDF_INPLACE_COLUMN_EDGE: True,
    PDF_SCAN_OVERLAY_FALLBACK: True,
    PDF_INPLACE_TOC_ENTRIES: False,
    PDF_SCAN_HIDDEN_TEXT: True,
    PDF_CHECK_ROTATED_UNTRANSLATED: True,
    CAD_OTHER_LAYOUTS: True,
    CAD_DIMENSION_TEXT: True,
    CAD_MLEADER_TEXT: True,
    CAD_TEXT_MERGE: True,
    CAD_CJK_SPACES: True,
    CAD_LAYER_CONTEXT: True,
    CAD_SHORTEN_TO_FIT: True,
    CAD_LAYOUT_UNITS: False,
    CAD_TARGET_LANGUAGE_CHECK: False,
    CAD_LAYOUT_CORE: False,
    TM_STANDALONE_CASE: True,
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
