# 架构说明

> **现行文档** · 管：代码分层、目录速查、改什么去哪里 · 对应代码：整个仓库。改了目录结构、统一核心、扩展协议要同步改这里（`scripts/check_docs.py` 把关）

给第一次接手这个仓库的人看：代码分几层、一次翻译任务怎么从按钮走到写出文件、
改某类东西该去哪里找。具体到「新增一个翻译板块」的步骤见
[ADDING_A_TRANSLATION_PAGE.md](ADDING_A_TRANSLATION_PAGE.md)。

## 三层

```
┌──────────────── Tauri 壳（src-tauri/，Rust） ────────────────┐
│  启动、退出、文件对话框、拉起并看护 Python 侧车                  │
│   ┌──────────── 界面（ui/，原生 TypeScript + Vite） ─────────┐  │
│   │  views/*.ts 页面  ·  api-client.ts 唯一的 HTTP 出口       │  │
│   └───────────────────────────┬─────────────────────────────┘  │
└───────────────────────────────┼────────────────────────────────┘
                                │ HTTP + 每次启动生成的令牌（SSE 推进度）
┌───────────────────────────────▼────────────────────────────────┐
│  Python 侧车（api/ → core/ → engines/）                          │
│   api/   FastAPI 路由、任务管理、板块注册表                       │
│   core/  翻译流程本身：读文档、记忆库、调模型、修复、写文件          │
│   engines/ 各家模型接口的薄封装                                   │
│   settings.py / config.py  用户设置 / 不可变常量                  │
└─────────────────────────────────────────────────────────────────┘
```

- 界面不直接读写文件，也不直接调模型；一切都经 `ui/src/api-client.ts` 发给侧车。
- 侧车由 `api/launcher.py` 启动，Rust 侧在 `src-tauri/src/main.rs` 里拉起它、传端口和令牌，
  退出时先请它自己收尾（Unix 发 SIGTERM，Windows 调 `POST /api/system/shutdown`），再按
  `main.rs` 顶部注释里的预算等它退出。两边的超时数值是成对的，改一边要改另一边。
- 用户数据（`settings.json`、`keys.json`、`tm.db`、任务历史）都在 `APP_DATA_DIR`，
  测试或本地调试用环境变量 `TRANSLATOR_APP_DATA_DIR` 指到隔离目录（`core/app_paths.py`）。

## 目录速查

| 位置 | 内容 |
|---|---|
| `api/app.py` | 只做装配：生命周期、CORS、令牌中间件、异常处理，然后按顺序调用各路由模块的 `register(app)` |
| `api/routes/` | 按领域分的路由：`tasks`、`settings`、`keys`、`models`、`subscriptions`（`api/routes/subscriptions.py`）、`subscription_component`（`api/routes/subscription_component.py`）、`tm`、`domains`、`cad`、`config_transfer`、`maintenance`。路由的声明顺序有意义（Starlette 按顺序匹配），`app.py` 里的注册顺序不要随意调换 |
| `api/*_plugin.py`、`api/component_install_job.py` | 扩展「组件」页的插件检测与一键安装后台任务（CAD、BabelDOC、OCR、pdf2docx、PDF 组件大类），供 `api/routes/` 与前端插件页调用 |
| `api/review_edit_service.py`、`api/review_ask_service.py`、`core/review_edit/` | 翻完后「复核译文」与小窗「按要求重译」的接口、旁听记录、重放写回与记忆库入库；Word、Excel、扩展格式和 CAD 共用，见下文「复核译文」 |
| `api/schemas.py` | 所有请求体的 Pydantic 模型 |
| `api/surfaces/` | **板块注册表**：每个翻译页面一个 `Surface` 子类（excel、word、pdf、cad，外加 TM 清洗）；运行时注册的类型（`ext:<id>`）也登记在这里，见下文「类型描述符与通用路径」 |
| `api/routes/surfaces.py` | `GET /api/surfaces`：每个已注册页面的类型描述符 |
| `cli/` | 命令行（`types`、`scan`、`translate`、`status`、`stop`）和 MCP 服务器（`mcp`），见下文「命令行与 MCP 入口」 |
| `core/engine_client.py`、`core/engine_file.py` | 连上正在运行的引擎或自己拉起一个；引擎写的连接文件 `run/engine.json` |
| `api/task_manager.py` | 任务生命周期：准备、互斥与资源占用、启动执行器、把执行器消息转成任务事件、历史落盘、暂停/继续/停止 |
| `api/task_event_stream.py` | 几个任务共用的一条事件流：浏览器内核最多同时开 6 条连接，不能每个任务占一条 |
| `api/task_contracts.py` | 执行器协议 `Runner`、`TaskOptions`、任务异常 |
| `core/runner_base.py` | 所有执行器共用的「后台线程 + 消息队列」外壳 `BaseTaskRunner` |
| `translator_adapter/` | 格式适配器要 import 的协议类型（只依赖标准库），见下文「格式适配器」 |
| `adapters/` | 随应用提供的格式适配器，一个类型一个目录；目前有 `text`（纯文本与 Markdown） |
| `core/format_adapter.py`、`core/adapter_runner.py`、`api/surfaces/adapter.py` | 适配器清单与加载、通用执行器、按清单生成的页面 |
| `core/adapter_install.py`、`core/adapter_subprocess_host.py`、`api/extension_install_job.py`、`api/routes/extensions.py` | 用户添加的扩展：安装前检查、安装登记、子进程宿主、后台安装任务和路由，见下文「安装与子进程宿主」 |
| `core/adapter_registry.py` | 扩展列表（注册中心）的客户端，见下文「扩展列表」 |
| `cli/adapter_commands.py`、`cli/adapter_template/` | `adapter new / test / install / uninstall / pack` 和扩展模板（与模板仓库逐字节一致） |
| `core/literal_rules.py` | 原位替换（P4.1）与段落重排共用的字面值照抄提示词，`core/formats/pdf/babeldoc_component.py` 保留同名导出 `LITERAL_RULES` |
| `core/translation_core/` | **统一翻译核心**：所有格式共用的中间一段（记忆库、上下文、提示词、送模型、检查、修复、存记忆库）。`registry.py` 是全部工序的登记表，`hooks.py` 是九个接入点，四种走法各一个 `*_flow.py`，工序的实现在 `rules_*.py`。见下文「统一翻译核心」 |
| `core/internal_switches.py` | 全部内部开关和默认值（每个开关只在一处判断）；清理计划在 `TRANSLATION_UPGRADE_DESIGN_2026-12-02.md` 13.1 |
| `core/text_translation_service.py` | 共享的文本翻译接线 `TextTranslationService`（速率与重试、引擎、提示词、分批请求、记忆库），CAD、PDF 原位替换和格式适配器在用 |
| `core/machine_load.py` | 内存、别的程序占的 CPU 紧不紧张；紧张时本地文字识别少开线程，松下来 30 秒后升回去（`core/formats/pdf/ppocr_component.py` 每识别一张图问一次），内存紧时 PDF 少开新页（已在做的页做完） |
| `core/surface_settings.py` | 按页面取设置：内置页面读平铺字段，运行时注册的类型读 `settings.extensions` |
| `core/task_runner_messages.py` | 执行器发给任务管理器的消息类型（进度、状态、日志、完成、出错、已停止……） |
| `core/task_runner.py`、`core/excel_*.py`、`core/xlsx_*.py`、`core/xls_converter.py`、`core/sheet_regions.py`、`core/openpyxl_compat.py`、`core/bilingual_writer.py` | Excel 执行器及专属处理：`.xls` 转换、openpyxl 兼容、工作表切表、富文本/名称/批注/补丁写回、双语导出、覆盖与自动列宽（仅 Excel 执行器与 `api/surfaces/excel.py` 使用） |
| `core/word_task_runner.py`、`core/word_*.py`、`core/docx_fast_text.py`、`core/table_grid.py`、`core/markup_wrappers.py`、`core/markup_links.py` | Word 执行器及专属处理：`.doc` 转换、快速段读写、分批、段内标记、文本框/脚注、编号、修订、打开后先拆掉智能标记、自定义 XML、书写方向的外壳，拆开行内内容控件（存盘前套回）、把用域写的超链接换成普通超链接、页眉页脚避图、版面修复、恢复补译池、覆盖与复核位置（仅 Word 执行器与 `api/surfaces/word.py` 使用） |
| `core/pptx_*.py`、`core/ppt_converter.py`、`core/slide_review_positions.py`、`core/drawingml_marks.py`、`core/office_graphics.py`、`core/ooxml_package_check.py`、`core/legacy_office_converter.py`、`core/xlsx_charts.py`、`core/word_charts.py` | 图表、SmartArt 与 PPT/旧版 Office 支撑：PPT 取字/缩字/图表/SmartArt/幻灯片复核位置（`adapters/pptx/`、Word、Excel 共用，包读法是 `core/opc_package.py` 的 `OpcParts`）；`core/office_graphics.py` 在 Word、Excel 里找到它们，`core/xlsx_charts.py`、`core/word_charts.py` 各自写回；另有 DrawingML 段内标记、写后 OOXML 部件核对与 `.xls`/`.doc` 静默转换 |
| `core/formats/pdf/`（`pdf_image_translation.py`、`pdf_*.py`、`pdf_vector/`、`pdf2docx_*.py`、`babeldoc_*.py`、`ocr_*.py`、`ppocr_*.py`、`wrapped_lines.py`、`review_edit/pdf_*.py`） | PDF 与图片格式专属包：逐页流水线（按页出图、原位替换、段落重排、转 Word、复核、单页重跑、路由判定、截图/审图、PDF 复核台账与重渲染写回、折行续行及 PDF/OCR/BabelDOC 外部组件） |
| `core/formats/pdf/pdf_inplace_pool.py` | 原位替换的逐页写回与自检进程池，主进程按页翻译、按序收取结果，失败时串行重试 |
| `core/formats/pdf/pdf_review_levels.py` | 「审核档位」三档（设置 `pdf.review_level`，新装默认标准），只管图像翻译的页：关闭（画完直接用）、标准和严格（没过就重画再审）；标准档的审核要求和问题分轻重（重画 / 标待复核 / 放过）也在这里，严格档的要求在 `pdf_review.py`。标不标由审核模型决定，本地文字识别不做标记、不重画，只有按确认过的数字重画的页才在本机核对。审核模型没答上来或回复两次都读不懂时，不算有问题，页上写明没核对（`pdf_page_check_notes.py`）。审核一直没过时交问题最少的一版。`pdf.review_enabled` 由档位决定，留给旧版软件和旧配置 |
| `core/formats/pdf/pdf_review_list.py` | 审核图像页时把「原文 => 译文」清单一起交给审核模型：公司名、编号、日期、金额和清单、原图都对不上的算没过，小字看不清的要说出来（标准档标待复核）。没有清单的页照旧只看两张图 |
| `core/formats/pdf/pdf_review_locate.py` | 按审核模型抄下来的那几个字，在本地认出的字里找到位置，给出复核框的坐标；只认位置，不判断对错。比较时不计重音、大小写和一般标点，数字之间的分隔要对得上；8 个字以上时 o/0、l/i/1 算同一个字。表格里靠那一行第一格分清；找不到或分不清是哪一处就不给框。 |
| `core/formats/pdf/pdf_review_marks.py` | 审核模型说的问题怎样变成复核标记：用 `pdf_review_locate.py` 给两张页图各找一个框，写成复核页的条目；找不到位置的标记照样列出，只是没有框。 |
| `core/formats/pdf/pdf_repair_wording.py` | 自动改图像页的数字前，看从原文页裁来的那块带不带原文的词：译图那里没有的词最多一个（单位、货币或短标签）才贴；再多就是一句话，不贴，译文留着，原值和印出值列为一条待复核。不列单位词表，不分语言。 |
| `core/formats/pdf/pdf_page_pictures.py` | 没有页图的页（原位替换、重新排版、原样保留）的页图：看的时候用 PyMuPDF 从源 PDF 副本和译好的 PDF 现转，存在过程文件夹的 `.page_pictures` 里，文件变了才重转；逐页快照只说有没有，不转图。没装「PDF 处理组件」就没有图。`box_space` 是原位替换疑点框的坐标范围。 |
| `core/formats/pdf/pdf_page_checks.py` | 逐页复核的一页：把贴回复检、原位替换和逐页审核留下的问题列成一份疑点清单（快照的 `doubts`，框是页图像素，没有把握对上页图的不给框），以及「没问题」（`POST /pdf-pages/check`，只给已结束的任务，不调用模型）。标记记在页记录的 `checked` 上，检查结论不删；计数、复核原因、复核清单和报告都按 `open_record` 看，点过的页没有疑点。请求带上所见那一版的 `version`，页变过就拒绝；重新生成、改过文字的页要重新看，换回上一版时连同标记一起换回。重开后按 `pdf_reopen.py` 存的状态重建任务再记。 |
| `core/formats/pdf/pdf_page_check_notes.py` | 图像翻译的页核对有没有做成：审核模型没看过（没连上、回复读不懂），这次任务没有能用的审核模型（界面整个任务只提示一次），按确认过的数字重画、在本机核对的页则是译图或原文的字没读出来、没装本地识别（整页没核对），带数字的原文行没进核对基线（没核对全），原文由本地识别读出。记在页记录的 `check_notes` 上，快照给出 `check_state` 和 `check_notes` 文字。只是说明，不进疑点、计数、「待复核」和重画。 |
| `core/formats/pdf/pdf_scan_numbers.py` / `core/review_edit/number_choices.py` / `core/review_edit/number_redraw.py` | 扫描页数字确认（`scan_number_confirm` 默认关闭）。按已有行框估算每个数字的位置和原图裁剪范围（左上角为原点，坐标除以宽高），按最终图像像素匹配已有译图及贴回复检结果。任务结束时写入任务复核目录的 scan-numbers.json，重生成或换回后按位置和读法重新匹配。无法匹配的选择和损坏记录先备份，列表的 recovery 字段给出备份位置。仅当开关开启时注册逐页接口下的 numbers，负责列出、选择和确认，暂不确定仍需复核，改动页按文件和页码区分。每页的 redraw_state 说明确认过的数字到了哪一步：redrawing 正在重画、failed 没重画成（原因在 redraw_error）、not_applied 已确认但还没写进译文、unverified 写进去了但没能自动核对；用户按「已核对」后记 checked（numbers/check，带上所见页图和处数，对不上就拒绝），不再算 unverified，可撤销，重画、换回或改选择都会清掉它。失败原因存在 failure 字段，开始重画时先记成「中途退出」，结束再改。模型返回的图一到手就存成任务复核目录的 scan-paid-*.img，没交付成时重试直接用它，图被判不合格、换了选择或写成功后不再用。改页图和 PDF 之前先写 scan-redraw.json（各文件的备份和这一页原来的记录），退不回去时留着，下次操作前先退完，改名为 scan-redraw.done.json 才算写成；启动时看到没改名的就全部退回。软件重开后仍能接着选和重画：任务结束和每次改页后，`core/formats/pdf/pdf_reopen.py` 把重装 PDF 要用的状态存成任务复核目录的 scan-runner.pickle（不受开关影响，每个结束的 PDF 任务都存；不含模型连接和密钥），确认时任务不在内存里就由 `api/pdf_reopen.py` 按它和历史记录重建，模型连接用当前设置；替换或删除已交付的 PDF、译图和附带的 Word 都经过 `core/output_guard.py`：写之前先登记临时文件的大小、修改时间和内容摘要，动手前核对（撤销时每次重试前都重新核对），留过的备份按文件路径分别记，对不上或没登记过的先在旁边留一份「重画前」（不受开关影响，登记存成任务复核目录的 delivered-outputs.json）；普通重生成中途退出，只有那份文件不能再接着重画；没有这份状态或过程文件已清理时不调用模型，直接说明原因。 |
| `core/formats/pdf/pdf_inplace_pages.py` / `core/formats/pdf/pdf_image_generation.py` / `core/formats/pdf/pdf_page_actions.py` | PDF 执行器的三块：原位替换逐页、生图与审图尝试（含默认关闭的诊断环境变量 `TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO`，可设页码如 `2`、`1,2`、`all`/`*` 及可选 `:stretch` 后缀，命中时将本轮译图转为 `1024×1024` 并每次记录 `WARN` 日志以验证比例修正兜底；macOS 复测时先完全退出 `Translator.app`，再运行 `open -n --env TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO=2 /Applications/Translator.app` 或 `TRANSLATOR_DIAG_FORCE_EMERGENCY_RATIO=2 /Applications/Translator.app/Contents/MacOS/translator` 经侧车继承，测完退出重开即恢复）、单页重译与换回 |
| `core/formats/pdf/pdf_page_text_list.py` / `core/formats/pdf/pdf_image_list_prompt.py` | 整页图像翻译前先读准这一页的字（文字层；扫描页本地识别定位、看图模型逐框读）、走统一核心翻好，「原文 => 译文」清单写进图像模型的提示词（#277，固定步骤，没有开关） |
| `core/formats/pdf/pdf_output_publish.py` | 首次交付 PDF 和附带的 Word 时独占创建文件。遇到重名只撤回本次已创建的文件，由 PDF 执行器给整组重新编号后重试。 |
| `core/formats/pdf/deep_gray.py` | 16 位及以上的灰度图片按比例降到 8 位（读原图、判断截图、写回时都经过它） |
| `core/formats/pdf/pdf_bilingual.py` | PDF 双语对照输出：在最终装配后把原文页和译文页并排拼到同一页（左原文、右译文），与翻译方式无关；设置 `pdf.generate_bilingual_pdf`，复核写回后跟着重拼 |
| `core/formats/pdf/pdf_vector/user_unit.py` | 页面单位放大（/UserUnit）的页：原位替换和「更新译文」处理前拿掉、写完放回，读和写用同一套坐标 |
| `core/formats/pdf/pdf_vector/form_fields.py` | PDF 表单里填的内容和页面自己的字分开取：不送翻，列成「表单里填的内容没有翻译」 |
| `core/formats/pdf/pdf_navigation.py` | 书签和链接：装配、双语版、「更新译文」重拼以后，按页的去向从原来那份补上 |
| `core/formats/pdf/pdf_bookmark_titles.py` | 书签标题的译文：先沿用正文已翻好的，其余整份一批翻；不可靠的保留原文 |
| `core/formats/pdf/pdf_annot_overlay.py` | 表单里填的内容和批注：单独画一层盖到双语版两边；放不上去的记下来，由任务日志、报告和复核写回说明 |
| `core/formats/pdf/pdf_scan_scene.py` | 扫描件开始时写不出整份文档说明：读出前几页的字后写一份，整份共用（翻译和图像模型） |
| `core/formats/pdf/pdf_reader_rest.py` | 看图读字的服务断了：先歇着，隔 1、2、5 分钟用一页真的去试；没有备用连接时扫描页整个任务最多等 10 分钟，再用本机识别的字 |
| `core/formats/pdf/pdf_reflow_core.py` | PDF 段落重排（BabelDOC）的页接统一核心：先取段、按文件走核心、再拿定稿排版；调用在 `core/formats/pdf/pdf_babeldoc_pages.py` |
| `core/formats/pdf/pdf_layers.py` | PDF 默认关着的图层：在图层对象上记下开关，逐页拷贝、装配后补回目录；有这种图层的文字页走原位替换 |
| `core/formats/pdf/pdf_unseen_text.py` | PDF 里看不见的字（渲染模式 3、全透明）不送翻：画出这一页，字的位置上没有任何笔迹才算；扫描图、线条字上叠的文字层照旧用 |
| `core/formats/pdf/pdf_leftover_words.py` | PDF 逐页检查（`core/formats/pdf/pdf_babeldoc_check.py`）用：译成中日韩文时译文同一行里夹着没翻的原文虚词 |
| `core/formats/pdf/pdf_image_metric_check.py` | PDF 图像重绘同行指标值核对（默认关，开关 `pdf_image_metric_line_check`）：按行配对核对带比较符/公差符或指标/结果列内的数值与符号，接入 `core/formats/pdf/pdf_image_ocr_patch.py` |
| `core/formats/pdf/pdf_word_*.py` | PDF「转成 Word 再翻译」的路由、分段与排版后处理（公式、分栏、网格、底色、上下标、字号收缩、折行修正等），仅 PDF 执行器内部使用 |
| `core/formats/cad/`（`cad_task_runner.py`、`cad_translation.py`、`cad_*.py`、`oda_component_install.py`）+ `api/cad_plugin.py` | CAD 格式专属包：执行器、DWG/DXF 处理、ODA 组件与外部 CAD 插件探测，以及 CAD 扫描体检（`core/formats/cad/cad_scan.py`）、控制码保护、拆句合并（`core/formats/cad/cad_text_merge.py`）、分栏（`core/formats/cad/cad_columns.py`）、已有译文配对核对（`core/formats/cad/cad_pair_check.py`）、图块里的文字占位（`core/formats/cad/cad_block_texts.py`，给排版核心当障碍）、填充和椭圆的边线（`core/formats/cad/cad_fill_shapes.py`）、尺寸公式识别（`core/formats/cad/cad_dimension_formula.py`）、原图看不见的文字译文也不露出来（`core/formats/cad/cad_hidden_layers.py`）、多行尺寸标注的译文分行（`core/formats/cad/cad_dimension_lines.py`）、多行块属性的两份文字（`core/formats/cad/cad_multiline_attribute.py`）、写回时逐句核对有没有丢字（`core/formats/cad/cad_write_check.py`）、单行文字的转义（`core/formats/cad/cad_single_line.py`）、排版写回与对照表复核（`core/formats/cad/cad_review.py`） |
| `core/formats/` | 格式专属包根命名空间（当前收拢 `core/formats/cad/` 与 `core/formats/pdf/`，由 `scripts/check_format_isolation.py` 按包名把关隔离） |
| `core/parse_cache.py`、`core/*_parse_cache.py` | 共用两级解析缓存底座（`SharedParseCache`，各格式适配层见下四行）：L1 进程内有界内存（轻对象槽 64 MiB / 重对象槽 `min(1.5 GiB, 15% RAM)` 10 分钟空闲过期）+ L2 本机内容寻址磁盘缓存（`<APP_DATA_DIR>/cache/parse-v1/`，SQLite WAL 索引 + Tier A 512 MiB/30 天 + Tier B 2 GiB/14 天，默认总上限 2.5 GiB + 低磁盘保护，零磁盘 `pickle`，默认开启，`TRANSLATOR_PARSE_CACHE=0` 强制关闭（`1` 强制开启））；`core/maintenance.py` 接入 `clear("parse_cache")` 与 `reset_all_local_data()`（含各格式登记的旧缓存目录），首期在 `data_overview()["parse_cache"]` 顶层暴露（与 `process_retention` 同例，后续独立 UI PR 再迁入 `categories` 并补确认文案）。各格式只经统一接口接入：`get_or_compute`（解析结果）、`get_or_build_file_copy`（转换出的文件）、`register_disk_policy` / `disk_cache_allowed` / `mark_disk_denied`（加密等禁盘探测与衍生路径跨格式传播）、`task_scope()`（禁盘文件的内存条目随任务释放）、`register_memory_cache_clearer` / `register_legacy_cache_dir`（清理登记）、`code_fingerprint` / `parser_version`（版本指纹）；开关关时这些接口直接调用解析函数，不碰缓存 |
| `core/formats/cad/cad_cache.py` + `core/formats/cad/cad_parse_cache.py` + `core/formats/cad/cad_types.py` | CAD 读图与转换共用缓存（PR 2，事项 184）：`core/formats/cad/cad_types.py` 放零依赖共享数据结构（`CadTextRun`、`CadTextUnit`、`CadProxyProbeResult`）；`CadDxfCache` 通过单一 `_backend()` 分派接入 `SharedParseCache.get_or_build_file_copy`（Tier B `cad.dxf_convert`，支持 `ACAD2018` 与分栏 `ACAD2007`），关闭时回退旧 `cad-dxf-v1`；`core/formats/cad/cad_parse_cache.py` 维护 `.cadpack` 编解码、旧 `cad-dxf-v1` 目录清理登记（由 `core/maintenance.py` 顶层确保生效）、L1 `cad.records_mem` 与 `CadFactsSession` 会话对象（开关判断收敛于缓存模块内，CAD 取字规则唯一归属 `core/formats/cad/cad_translation.py`） |
| `core/formats/pdf/pdf_parse_cache.py` | PDF 共用解析缓存适配层（基于 `core/parse_cache.py`）：统一 `count_page_kinds`、`pdf_component_need`、`classify_document` 共享 `pdf.doc_kinds`（Tier A），缓存单页文字层/OCR 提取 `pdf.page_extract`（Tier A，原位替换与整页图前读字共用）、`convert_pdf_to_docx` 后处理成品 `pdf.word_docx`（Tier B）及 300 DPI 原页渲染图 `pdf.page_png`（Tier B）；受加密 PDF 经 `register_disk_policy` 禁盘（L2 零落盘，`task_scope()` 退出时释放 L1 内存条目） |
| `core/formats/pdf/pdf_outlined_text.py` | 认出「看得见的字多半画成了曲线、文字层只有一小条」的 PDF 页：这类页按图纸处理并识别文字；只有几行这样的版式页照旧原位替换，也识别（`core/formats/pdf/pdf_routes.py` 的 `classify_page`、`needs_ocr`） |
| `core/formats/pdf/pdf_routes_types.py` | PDF 逐页分类数据类型（`PageKind`），独立叶子模块避免 `core/formats/pdf/pdf_routes.py` 与 `core/formats/pdf/pdf_parse_cache.py` 循环导入 |
| `core/office_parse_cache.py` + `core/adapter_parse_cache.py` | Office（Word / Excel / PPT）与通用格式适配器共用解析缓存（经 `core/parse_cache.py` 统一接口 `get_or_compute` / `get_or_build_file_copy` / `register_disk_policy` / `task_scope` / `code_fingerprint` / `parser_version` 接入）：Word 缓存 `.doc→.docx`（`word.doc_convert`，Tier B）、预处理成品（`word.prepared`，Tier B）与单次只读 `Document` 提取的结构事实（`word.parse_facts`，Tier A，`WordFactsSession`）；Excel 缓存 `.xls→.xlsx`（`excel.xls_convert`，Tier B）与选项无关的工作簿事实（`excel.parse_facts`，Tier A，`ExcelFactsView`）；PPT 缓存 `ppt.ppt_convert`（Tier B）与 `adapter.parse_facts`（Tier A，含 PPT `slide_titles`）；通用格式适配器提取缓存与 `wrap_adapter_host` 代理留在中立模块 `core/adapter_parse_cache.py` 保持格式隔离；受密码保护 Office 文件（及衍生临时件）经 `register_disk_policy` 禁盘（L2 零落盘）且 L1 随 `task_scope()` 释放；接入点不判断开关，关时直接调原函数 |
| `core/formats/cad/cad_layers.py` | CAD「分图层（可切换）」：原文、仅译文、双语各写一个图层（如 `XLT_ZH`、`XLT_FR`、`XLT_ZH-FR`），存三个图层状态，按所选那版复制布局并在视口里冻结其余图层；重译前先还原 |
| `core/formats/cad/cad_note_edits.py` | 对照表重新写回时用：设计说明里改了一行、合成的整句没跟着改时标需复核；「项目 …… 值」改了整行就照整行写 |
| `core/drawing/` | 图纸类格式（CAD 与 PDF 原位替换）共用的零格式依赖中立包：`core/drawing/fit.py` 提供 `FitSettings`、`default_fit_settings`、`DEFAULT_FIT_SETTINGS`、`DEFAULT_FIT_SETTINGS_ZH`、`is_chinese_target`、`scale_parts`、`pick_scale`、`scale_splits`（由 `settings.py`、`api/`、PDF 与 CAD 共同调用，`core/formats/cad/cad_layout.py` 与 `core/formats/cad/cad_geometry.py` 保留同名重导出兼容既有引用） |
| `core/formats/cad/cad_geometry.py` | CAD 零依赖共用几何与 MTEXT 原语：文字宽估算、实体/线段/视口解析（`collect_entities`、`extract_geometry`、`Segments`、`CellIndex`、`RoomFinder`）、局部坐标换算（`to_local` / `from_local`）与 MTEXT 分段/折行/写回辅助 |
| `core/formats/cad/cad_spatial_index.py` | CAD 2D 空间索引与有向包围盒（OBB）原语：`OrientedBox`、多层粗网格 `CoarseBoxIndex`、障碍碰撞网格 `SpatialGridIndex` 与线段网格 `SegmentBoxIndex`（供 `cad_bilingual_v3`、`cad_layout_core`、`cad_layout_units`、`cad_text_merge` 共享） |
| `core/tm_*.py`、`core/term_engine.py`、`core/term_session.py` | 翻译记忆库与词条会话：查询、入库前清洗、AI 清洗、体检、冲突裁决、导入解析、相似句参考（Q8 实验，开关 `tm_fuzzy_examples` 默认关）及单次任务的词条匹配与统计，所有格式共用 |
| `core/user_rules/` | 「我的规则」规则库、生效筛选、样例检查、混合语言与单次任务命中会话，供界面与统一翻译核心共用 |
| `core/residual_*.py` | 译文残留中文体检、确定性修复、修复阶梯，供统一核心与各执行器共用 |
| `core/language_preflight.py`、`core/mixed_language.py`、`core/language_registry.py`、`core/zh_hant/` | 自动识别源语言、混合语言段落、目标语言注册排序、繁体中文判定与简转繁，全格式共用 |
| `core/document_profile.py`、`core/document_terms.py`、`core/context_pack.py`、`core/grid_context.py`、`core/batch_tiers.py`、`core/numbered_batch.py`、`core/unit_ledger.py`、`core/unit_order.py`、`core/file_reads.py`（读过的表结构留给下一步）、`core/header_footer_channel.py`、`core/translation_filter.py`、`core/translation_protocol.py` | 翻译前准备与分批骨架：自动识别场景、全文统一词、上下文包、表格行列上下文、自适应批大小、编号分批、单元台账与顺序、页眉页脚通道、过滤与返回协议，供统一核心与执行器共用 |
| `core/prompt_v2.py`、`core/prompt_examples.py` | 第二版翻译提示词（内部开关 `prompt_brief`、`prompt_examples`、`pdf_short_labels`，默认开，关上回到第一版）：内置规则、返回格式、文档说明、复查约定、改稿写法各一份，对错示例按语言方向挑一套 |
| `core/aligned_quality_steps.py`、`core/full_review.py`、`core/full_review_step.py`、`core/review_context.py`、`core/review_quiz.py`、`core/translation_review.py`、`core/translation_coverage.py`、`core/coverage_arbitration.py`、`core/line_labels.py`、`core/key_info_check.py`、`core/length_anomaly.py`、`core/number_units.py`（只有数字和单位的文字）、`core/nothing_translated.py`、`core/strong_retry.py`、`core/target_language_check.py`、`core/language_retry_guard.py`（错语重译的上限、熔断、限流等待）、`core/post_write_check.py` | 通用质量检查、模型复查、全文审校、覆盖率与补译仲裁、关键信息/长度/目标语/全失败校验、强模型重译与写后核对，由统一核心与各执行器调用 |
| `core/typography_*.py`、`core/math_words.py`、`core/pinyin_readings.py`、`core/font_metrics.py`、`core/text_box_fit.py` | 语言排印规则与词表、公式词判定、汉字读音表、字体测量与文本框缩字估算，跨格式中立辅助（PDF 折行续行判断在 `core/formats/pdf/wrapped_lines.py`） |
| `core/formats/pdf/babeldoc_*.py`、`core/formats/pdf/ocr_*.py`、`core/formats/cad/oda_component_install.py`、`core/formats/pdf/ppocr_*.py`、`core/install_failures.py` | 可选外部组件（BabelDOC、Tesseract OCR、PP-OCR、ODA）的清单、一键安装、运行时调用与失败诊断记录 |
| `core/staged_output.py` | 在目标所在卷独占创建暂存文件，退出时清理未发布的副本。是否允许替换由各格式决定。 |
| `core/busy_files.py` | Windows 上替换、删除文件被短暂占用时有限次重试（共约 1.5 秒）。设置、密钥和解析缓存用它。 |
| `core/key_undo.py` | 刚保存的密钥可以撤回：旧密钥只在内存里留 10 秒（界面显示 8 秒），凭证交给 `POST /api/keys/undo`，由 `settings.restore_keys` 原样放回；界面在 `ui/src/key-undo.ts`（提示条和 ⌘Z / Ctrl+Z）。 |
| `core/file_scanner.py`、`core/source_stats.py`、`core/source_layout.py`、`core/phase_progress.py`、`core/task_history.py`、`core/task_history_archive.py`、`core/task_logger.py`、`core/process_artifacts.py`、`core/process_cleanup.py`（完整重置清任务过程文件夹）、`core/resume_detection.py`、`core/source_side_content.py`（接着翻时认出图片、页眉、批注等变过）、`core/output_metadata.py`、`core/output_name_translation.py`、`core/safe_filename.py`、`core/path_utils.py` | 任务通用设施：扫描与统计、输出相对布局与命名、阶段进度、历史与日志、过程产物目录、续译检测、元信息与跨平台安全路径。任务历史不限条数：最近 200 条在 JSON 文件里（每次保存整份重写），更早的转进旁边的归档库 |
| `core/document_config.py`、`core/config_file_detect.py`、`core/config_crypto.py`、`core/_embedded_key.py`、`core/diagnostics.py`、`core/feedback.py`、`core/feedback_task_record.py`、`core/raw_error_digest.py`、`core/user_facing_errors.py`、`core/startup_imports.py`、`core/startup_timing.py`、`core/repo_stars.py` | 配置包导入导出与加密、诊断包与反馈、错误脱敏与用户文案、懒加载与启动耗时记录、GitHub Star 计数 |
| `core/model_*.py`、`core/engine_dispatcher.py`、`core/failover_engine.py`、`core/connection_outage.py`、`core/api_scheduler.py`、`core/api_config_check.py`、`core/connectivity_check.py`、`core/connection_switch_report.py` | 模型配置、角色、吞吐量、连通性/配置检查、失败切换（连不上、没余额才换；本地模型不换到这台电脑以外，`core/local_endpoint.py` 的 `switchable_connections`）、运行中切换汇报与全局并发调度 |
| `core/http_pool.py`、`core/text_transport.py`、`core/request_stop.py`（停止信号）、`core/concurrent_calls.py`、`core/system_proxy.py`、`core/prompt_cache.py`、`core/sampling.py`、`core/thinking_capabilities.py`、`core/call_ledger.py`、`core/request_log.py`、`core/request_progress.py` | 模型请求传输与观测：常驻 HTTP 连接池、OpenAI 协议协商、并发调用、系统代理、提示词缓存、采样温度、思考档位映射、调用账本与请求进度日志 |
| `core/batch_errors.py` | 编号解析、普通响应解析与上下文包共用的批次格式异常，旧模块继续导出原名称 |
| `core/image_generation.py`、`core/image_input_check.py`、`core/image_input_verdict.py`、`core/image_requests.py`、`core/network_wait.py` | 图像模型连通、看图能力预检与图片发包统一入口、断网时等待恢复（PDF 整页图翻译与看图复核使用） |
| `core/outage_stop.py`、`core/active_outage_watch.py` | 翻译任务一直连不上模型服务、又没有备用连接时：没接通的请求一起等（约 90 秒），还不通就走任务自己的「停止」并写明原因；每个任务一份，随线程传给嵌套的任务 |
| `core/light_review.py` | 轻度复核模型：没设置时跟随文本翻译，用不了时逐页审核改用统一与复核 |
| `core/subscription_component.py`、`core/subscription_proxy.py`、`core/subscription_accounts.py`、`core/subscription_auth_store.py` | 实验性 OAuth 订阅账号登录：受管 `CLIProxyAPI` 按需下载与 SHA-256 校验、本机 `127.0.0.1` 随机端口进程宿主（关闭 Web 面板）、`/v8/management` OAuth 授权与单账号 `acct_<id>` 前缀路由、凭据隔离目录与 OS 权限收紧（见下文「订阅账号连接」） |
| `core/subscription_gate.py`、`core/mode_policy.py` | `core/subscription_gate.py` 是 `subscription_accounts_enabled()` 开关的唯一入口，同时统一订阅目标解析（开关 → 角色 → 主连接字段与回退）；`core/mode_policy.py` 为通用层（`core/local_endpoint.py`、`core/model_api_identity.py`、`core/surface_rate.py`）提供按连接模式登记的中性扩展口，`core/subscription_gate.py` 导入时登记 `"subscription"` 模式的非本机豁免、按账号建池键和每账号并发上限 |
| `core/model_api_identity.py`、`core/task_resources.py`、`core/rate_lanes.py`、`core/adaptive_concurrency.py` | 并发池：云端连接按同一地址（`upstream_url_key` 归一，主机名不分大小写、去掉 `/chat/completions` 等）加同一密钥共用一个池，「自动」档从 20 起逐步加到最多 64；订阅连接豁免本机地址误判（`core/local_endpoint.py`）并按 `("subscription", sub_provider, sub_account_id, "")` 建池，每账号默认上限 10、硬上限 50（`OA` 不突破）；池内看图和生图合计最多 32、生图最多 16（`rate_lanes.lane_fits`）；本地模型固定 3 |
| `core/subscription_concurrency.py` | 订阅账号连接的限流、周期额度、授权失效分类和按账号的冷却/需重新登录表。通用的 `core/api_concurrency_control.py`（`register_limit_policy_resolver`）和 `core/connection_pool.py`（`register_connection_policy`）只留登记口，`core/subscription_accounts.py` 导入时登记；没登记时两者按 API Key 连接的规则走 |
| `engines/*_engine.py` | `TranslationEngine` 基类（`engines/base_engine.py`）和各厂商实现（含 `engines/subscription_engine.py` 的 `SubscriptionOpenAIEngine` 与 `build_subscription_engine`），由 `core/engine_dispatcher.py` 按厂商/模式构建 |
| `ui/src/views/workspace.ts` | 四个翻译页共用的页面模板；`excel.ts`、`word.ts`、`pdf.ts`、`cad.ts` 只是一行封装，运行时注册的类型由 `extension.ts` 按键生成同样的封装 |
| `ui/src/views/home.ts`、`drop-dispatch.ts`、`drop-glow.ts` | 「翻译」入口页；拖入窗口的路径经 `POST /api/sources/classify`（`core/source_classify.py`，按扩展名计数）分到文件最多的类型页；投放区的光 |
| `ui/src/surface-descriptors.ts` | 启动时拉一次类型描述符，按当前界面语言取名称、图标、文件名词 |
| `ui/src/components.ts`、`task-panels.ts` | 共享界面组件 |
| `tests/` | pytest；`test_*_contracts.py` 是「结构约定」测试，失败时提示信息会说该补哪里 |

## 一次任务怎么跑

以在 Word 页点「开始」为例：

1. **扫描**：选好来源后界面自动调 `POST /api/sources/scan`。路由按请求里的 `surface`
   找到注册表里的 `WordSurface`，调用它的 `scan_sources()` 列出可翻译文件。
2. **预检与启动**：`POST /api/tasks` → `TaskManager.start_task()` → `_prepare_task()`：
   - `surface.validate_preflight()` 检查目标语言、模型配置等，不合格直接拒绝；
   - `surface.snapshot()` 把这次用到的设置冻结进任务快照（之后改设置不影响已开始的任务）；
   - 算任务指纹（同样的输入不会重复开两个任务），占用连接与文件资源。
3. **构建执行器**：`surface.build_runner(RunnerRequest)` 返回 `WordTaskRunner`。
   任务管理器调用 `runner.start()`，执行器在自己的后台线程里跑 `_run()`。`_run()` 取完全部文件的文字后，
   中间的翻译交给统一翻译核心（`TaskCoreFlow`，见下文「统一翻译核心」），核心交回后再逐个写文件。
4. **回传进度**：执行器只往队列里放消息（`core/task_runner_messages.py`）。任务管理器的
   泵线程（`_pump_runner`）循环 `get_message()`，在 `_handle_message()` 里转成任务事件，
   按 `surface.phase_weights` 折算总进度，追加进事件流并定期写历史。
5. **界面显示**：界面把全部任务的订阅合进一条 `GET /api/task-events`（SSE，`api/task_event_stream.py`），按事件更新进度卡片、
   逐文件状态和日志。
6. **结束**：执行器最后发 `DoneMsg` / `StoppedMsg` / `ErrorMsg` 之一，任务管理器写最终历史、
   释放资源；除 PDF（要保留执行器做单页复核和重跑）外，执行器随即释放。

暂停、继续、结束暂停：只有 `Surface.can_pause` 等标志为真的板块才开放，执行器需要提供
同名方法（`pause()`、`resume()`、`end_paused()`）。

## 类型描述符与通用路径

内置的四个翻译页面随应用发布，前端为它们写了编译期的表和 `surface === "…"` 分支。以后
新增的文件类型（格式适配器）不随应用发布，在运行时注册，前后端都不为它写专门代码，走一条
通用路径。格式适配器（见下文「格式适配器」）就是按这条路径注册的。

- **注册**：`api/surfaces/__init__.py` 的 `register_surface(surface)`，只接受键为 `ext:<id>`、
  `builtin = False` 的 `Surface`，不能顶替或冒充内置页面；`unregister_surface(key)` 移除，
  对内置键无效。注册之后，扫描、开始任务、进度权重、暂停 / 继续都和内置页面一样从注册表取；
  请求里的 `surface` 按已注册的键精确匹配。续译检测（`previous_output`）只对内置页面做。
- **描述符**：`GET /api/surfaces` 按注册顺序列出每个页面的 `Surface.describe()`：
  `key`、`builtin`、`label`（中英法三语）、`file_noun`（三语）、`file_noun_one`（英法单数，可空）、`icon`（`ui/src/icons.ts` 的图标名）、
  `extensions`（小写、不带点）、`capabilities`（`requires_source`、`can_pause`、`pause_mode`、
  `can_resume`、`can_end_paused`、`bilingual`、`translation_only`）、`phases`（各阶段的三语名称，
  与 `phase_weights` 一一对应）、`options`（运行设置里的选项：`key`、`kind`（`"toggle"` 开关；`"choice"` 多选一，
  另有 `choices: [{value, label}]`；`"number"` 输入的数字，另有 `min`、`max`、`units: [{value, label}]`、`unit`）、
  `label`、`help`、`default`，从属于前面某个选项时另有 `show_when: {key: [取值…]}`）。
- **设置**：每个运行时类型一份 `settings.extensions[<id>]`（`ExtensionSettings`，schema v39）：
  `target_lang`、`source_lang`、`domain_preset`、`smart_context`、`domain_custom_prompts`、
  `options`、`prompt`（v40：用户改过的内置规则，空表示用默认）；`pinned`、`order` 是 v39 的侧栏设置，v40 起
  由 `translation_types` 管（`order` 只在升级时读一次）。按页面取设置一律经 `core/surface_settings.py` 的
  `surface_setting` / `set_surface_setting`，内置页面读平铺字段（`excel_target_lang` …），调用方不用分辨。
- **侧栏顺序与显示**：`settings.translation_types`（`TranslationTypesSettings`，v40）一张表管全部翻译类型
  （内置四种与 `ext:`）：`order` 是类型键的顺序（没列到的按描述符顺序排在后面，空即默认顺序，所以新类型排在
  最后），`visible` 是拨过「显示在侧栏」的类型；没拨过的按 `shows(key, visible_by_default=…)` 的默认：内置四种
  显示，扩展类型按页面的 `Surface.visible_by_default`（随应用提供、清单写了 `visible_by_default` 的才显示，如 PPT；
  「文本」不显示），在「扩展」页打开。清单写了 `sidebar_after` 的随应用提供类型在默认顺序里插在那个类型后面
  （`orderedTypeKeys`；用户排过的顺序里各类型的先后不动，只把新类型插进去）。v39 升级时调过的 `order` 换成整张表的顺序，`pinned` 不沿用。
  不显示只影响侧栏：视图照常注册，任务中心「打开工作区」、命令行和 MCP 照常可用。`PUT /api/settings` 拒绝
  让全部类型都不显示（422），界面同样拦。
- **模型与速率**：`page_key = "adapter"` 的任务只占文本翻译模型（`task_model_roles_for_page`）；
  速率与重试没有单独一组时按模型吞吐量取（`core/surface_rate.py`）。
- **文本翻译**：`TextTranslationService` 把「按翻译参数取速率与重试、建文档翻译引擎、拼提示词
  （补充要求、文档说明、固定术语）、分批请求、记忆库整段复用与词条附批」接好；只需要「抽文字 →
  翻译 → 写回」的格式，执行器用它即可，不必再抄一遍 CAD 的接线。
- **开关值**：开始任务时放在请求的 `options` 字典里（`TaskStartRequest.options` →
  `TaskOptions.options`），执行器从 `RunnerRequest.options.options` 读。
- **界面**：`app.ts` 拿到描述符后为每个 `ext:` 类型注册一个视图（`views/extension.ts`，不显示的也注册），
  再按 `translation_types` 重排侧栏「翻译」组（`refreshTranslateSideItems`，显示与否看 `isTypeVisible`，与
  后端 `shows()` 同一规则）；启动时打开的 Excel 不显示了就换到侧栏第一项。工作区模板里
  `` Surface = BuiltinSurface | `ext:${string}` ``：名称、图标、文件名词、空状态和开关经访问函数
  （`surfaceLabel`、`surfaceToggles` 等）从描述符取；统计格（文件数、总大小、跳过项）和文件表列
  （文件、格式、大小、状态）是通用的一套；右栏显示配方摘要和语言，描述符里的开关放在「高级」折叠里
  （清单有 `description` 时折叠顶部先给类型说明），补充要求和输出位置不显示，按默认输出位置写。任务中心的图标、
  名称、可暂停和「打开工作区」也按描述符。
- **「扩展」页与翻译参数**：侧栏的「扩展」页（路由 `extensions`，`views/extensions-page.ts`）
  一张表列出全部翻译类型（内置四种与 `ext:`），每行「显示在侧栏」开关和上移、下移，写
  `translation_types`，改完即时重排侧栏；表下一张「更多文件类型」说明卡（可自制、上传分享、下载他人的扩展；
  入口按钮与安装、浏览由阶段 E/F 接在后面）。「插件」页（运行组件）是另一页。「设置 → 翻译参数」的页签是
  内置四种加每个 `ext:` 类型各一个（标签用类型名，顺序同「扩展」页，隐藏的也保留）：目标语言、源语言写
  `extensions.<id>`；提示词卡片走 `/api/domains/ext:<id>`（只认已注册的类型），其中「内置规则」可以改
  （存 `extensions.<id>.prompt`，与默认相同或清空存成空），「恢复默认」回到清单的 `prompt`，没有则是
  通用的那份；速率与重试只有一句说明。发给模型的基础段由 `engine_dispatcher.core_prompt_for`
  依次取：用户改过的 → 清单 → 通用的那份，再接补充要求、文档说明和固定术语；内置四种始终是通用的那份。
  通用的那份在 `prompt_brief` 关着时是 `CORE_TRANSLATION_PROMPT`，开着时是 `core/prompt_v2.py` 按原文语言和目标语言
  取舍的规则，清单开头照抄 `CORE_TRANSLATION_PROMPT` 的那段也换成它（`prompt_v2.extension_prompt`）。页签里显示的
  取自 `GET /api/domains/builtin-prompts` 的 `rules`，和发出去的是同一份；用户改过、规则已不完整的，
  发送时在后面另接一段兜底（`prompt_v2.extension_backstop`），和返回格式一样不在页签里显示。
  翻译参数配置包带 `extensions` 节（不含侧栏的 `pinned` / `order`），导入时按类型逐项合并；单独导出的
  提示词文件只带各类型的语言和提示词。
- **测试**：`tests/fixtures/sample_surface.py` 注册仅测试用的 `ext:sample`（扫描 `.txt`，原样写出，
  开关「转为大写」，可暂停），`tests/test_runtime_surface.py` 用真实路由走通整条路径。它不随应用发布。

### 格式适配器

只需要「从文件里取出文字、把译文写回去」的格式，不写 `Surface` 子类，也不写执行器，而是写一个
格式适配器：一个目录、两个文件。页面、模型调用、记忆库、重试、复核、进度和任务中心都由应用负责。

```
adapters/<id>/
  adapter.json   清单：是什么类型、处理哪些文件、页面上显示什么
  adapter.py     scan（可省）、extract、write 三个函数，只用标准库和 translator_adapter
```

随应用提供的适配器在应用进程里加载，可以导入应用模块和 lxml（重活放在 `core/` 里，`adapter.py` 只是薄壳）；
`adapter test` 对它们用 `InProcessAdapterHost` 试样例（`cli/adapter_commands.py` 的 `is_bundled_adapter`）。
用户装进来的仍只能用标准库和 `translator_adapter`。

- **协议**（`translator_adapter/`，只依赖标准库，不 import 应用；`ADAPTER_API_VERSION = 2`，以后只做加法。
  第 2 版（2026-12，统一核心 5.4）加了可选的 `TextUnit.block`、`TextUnit.parent`，`kind` 改用
  `translator_adapter.labels` 这张词表（旧叫法照认）；写 `1` 的适配器不改照常能用，`SUPPORTED_ADAPTER_API_VERSIONS = (1, 2)`）：
  - `extract(path[, options]) -> list[TextUnit]`。`TextUnit` 的字段：`id`（文件内唯一，`write` 靠它放回译文）、
    `text`、`context`（给人看的位置，如「第 12 行」，写进需复核清单；空着时清单写 `id`）、`kind`
    （`paragraph`、`heading`、`list_item`、`table_cell` 等，取值见 `translator_adapter/labels.py`；登记表的规则按它挑）、
    `block` / `parent`（第 2 版：这段属于文件的哪一块、这块属于哪个更大的块；模型复查时的前后文只从同一块取，都不填时整个文件算一块）、`locked`（原样写回、不送模型，
    如代码块）、`protected`（`text` 里必须原样回来的片段，如行内代码、链接地址）、`marked`（段内格式标记：
    格式与主体不同的几截用 `<g1>…</g1>` 包住，去掉标记须与 `text` 一字不差，否则 `validate_units` 清空它；
    标记写法和校验与 Word 共用 `core/word_inline_marks.py`）。
  - `scan(path[, options]) -> ScanItem(unit_count, warnings)`：扫描时显示的单元数；省略时按 `extract` 数未锁定的单元。
    `scan`、`extract` 接受第二个参数时宿主传入与 `write` 相同的 `options`（`inspect.signature` 判断；子进程宿主随
    JSON 请求带上），只收路径的旧适配器照旧调用。
  - `write(path, units, mode, out_path, options) -> OutputFile(path, review_count, review_items)`：`units` 是
    `TranslatedUnit(id, text, translation, status, marked_translation)`（`translation` 与 `text` 相同表示保留原文；
    `marked_translation` 是带段内格式标记的译文，空表示按整段写法写回），`mode` 为
    `translation_only` 或 `bilingual`，`options` 是本次任务的开关值加上 `target_lang`（`TARGET_LANG_OPTION_KEY`，与 `bilingual` 同为保留键）；
    `review_items` 是写回时要人看的地方（`ReviewItem(reason, id, context)`），执行器逐条追加进需复核清单（保留译文），
    该文件的需复核数取 `review_count` 与条目数中大的；返回 `None` 视为已写到 `out_path`。
  - 适配器不调模型、不碰记忆库、不读密钥、不联网。
- **清单**（`core/format_adapter.py` 的 `AdapterManifest`，未知字段一律拒绝）：`id`（小写字母、数字、`_`、`-`，
  页面键为 `ext:<id>`，设置在 `settings.extensions[<id>]`）、`version`、`adapter_api_version`（须在
  `SUPPORTED_ADAPTER_API_VERSIONS` 内）、`label` 与 `file_noun`（中英法三语必填）、`description`（三语，可省，
  页面「?」里的说明）、`prompt`（这种文件的内置规则，可省，最长 4000 字，省略时用通用的那份；描述符带出，
  用户可在翻译参数里改写）、`icon`（`ui/src/icons.ts` 的图标名）、`extensions`、`capabilities`（`bilingual`、
  `translation_only`，至少一个）、`options`（开关；`bilingual` 留给应用）、`license`、`repo`、`min_app_version`，
  以及只对随应用提供的类型生效的 `visible_by_default`（没拨过时也显示在侧栏）和 `sidebar_after`（侧栏默认顺序里
  紧跟哪个类型），描述符同名带出（装进来的扩展一律为 false / 空）。
  两种输出都支持时，应用给页面加「双语对照」开关（默认关），执行器据此选 `mode`。
- **加载**：`create_app` 调 `register_bundled_adapters()`（`api/surfaces/adapter.py`），把 `adapters/` 下每个合格
  目录注册成一个 `AdapterSurface`；清单不合格或缺 `adapter.py` 的写日志跳过，不影响启动。`InProcessAdapterHost`
  第一次用到时从源码加载 `adapter.py`，不读也不写 `__pycache__`（安装包签过名，不能往里写文件）；适配器抛出
  的异常一律换成 `AdapterError`，返回值按协议类型核对（`id` 非空且不重复，`protected` 只留原文里确有的片段）。
  打包时 spec 只收每个目录的 `adapter.json` 与 `adapter.py`。用户装进来的适配器走子进程，见下文「安装与子进程宿主」。
- **执行器**（`core/adapter_runner.py` 的 `AdapterTaskRunner`，不认识任何具体格式）对每个文件调 `extract`、`write`，
  中间交给统一翻译核心按文件走的那份（`core/translation_core/pipeline.py` 的 `CoreFlow`，见下文「统一翻译核心」）。
  一个文件走下来大致是：
  1. `extract` 取单元；锁定的和不含文字的不送模型。
  2. 原文语言为「自动」时识别这个文件的原文语言（用于记忆库语言对和日志，提示词仍按「自动」）。
  3. 「自动识别场景」开启时读一遍生成文档说明。
  4. 记忆库整段命中的直接采用；其余把 `protected` 片段换成 `⟦n⟧` 标记，经 `TextTranslationService`
     分批送模型（速率与重试按文本翻译模型的吞吐量，`core/surface_rate.py` 的 `extension_rate`）。带 `marked` 的
     单元由 `InlineMarkEngine` 换成带标记的原文发出（记忆库词条包在它外面，按纯文本查词核对）。
     仅译文模式下原文是中文时，「中文 + 外文」的内容先分出来，与 Excel、Word 同一套规则单独翻
     （`split_mixed_language_sources` / `translate_mixed_language_texts(translation_only=True)`，不用记忆库）：
     模型认为已有双语的整体再翻一遍（`collapse_echoed_repeat`），翻不出的保留原文；译文里仍夹着外文、原文疑似
     夹杂错误外文的保留译文；都计入需复核。原文语言为「自动」时按这个文件的语言预检结果判断有没有中文。
  5. 还原标记，做残留原文体检（`run_residual_pass`），按单元记进 `UnitLedger`。带段内格式的单元：模型带回的
     标记去掉后与定稿一致就直接用，否则（记忆库命中、混合内容那一路、标记丢了、体检改过）用 `place_marks` 让模型
     只补标记，补不上的 `marked_translation` 留空。
  6. `write` 到 `{来源文件夹}_翻译输出_{时间}/`（「翻译输出」随界面语言变成 Translation / Traduction / 翻譯輸出，
     起名和认名都在 `core/output_dir_names.py`；页面「输出位置」选了自定义时放在那个文件夹里，
     `settings.extensions[<id>].use_custom_output_dir` / `custom_output_dir`）下与来源相同的相对路径，文件名
     `{原名}_{目标语言}[_双语].{扩展名}`。

  进度按文件大小加权直接给总百分比，不会每换一个文件就从头走一遍；文件之间、批次之间都能暂停；停止时
  正在翻的文件已有译文就照样写出，后面的文件记为「未开始」；一个文件读写出错只算它失败，全部失败才报错。
- **复核口径**：下面几种单元记为需复核，写进输出目录的 `需复核清单.txt`（已有同名文件时加 `_2`；UTF-8 带 BOM，
  制表符分隔四列：文件、单元、原文、原因），任务结果的 `review.items` 带前 200 条给任务中心的结果表，`review.report_path`
  是清单路径。停止时还没翻的不算复核。

  | 情况 | 写回 |
  |---|---|
  | 未获得译文（接口放弃，`⟦n⟧` 标记丢失、重复，或模型原样还回要翻的原文、质量校验退回原文；判据同 Excel、Word 的未译源文 `looks_like_source_text`） | 原文 |
  | 受保护片段没能原样保留 | 原文 |
  | 译文里仍有原文 | 译文 |
  | 记忆库设定的译法没被采用 | 译文 |
  | 仅译文：已含两种语言的内容未能翻成目标语言、夹杂多种语言的内容未能确认 | 原文 |
  | 仅译文：译文中仍夹带未翻译的外文、原文疑似夹杂错误外文 | 译文 |
- **测试**：`tests/fixtures/adapters/echo`（每行一个单元，`#!` 行锁定，`{{name}}` 受保护，仅测试用）；
  `tests/test_format_adapter.py` 测清单、宿主和描述符，`tests/test_adapter_runner.py` 用假引擎测执行器，
  末尾一项经真实路由跑到结束。
- **随应用提供的「文本」**（`adapters/text/`，只用标准库）：`.txt` 按空行分段（超过 1500 字的段按行分成几个单元）；
  `.md` 的 YAML 头、代码块（围栏和缩进）、HTML 块、表格分隔行、链接定义锁定，标题、列表项、表格单元格、
  脚注各成一个单元（单元里不含 `#`、列表符号），行内代码、链接地址、网址、邮箱受保护。读入时识别
  UTF-8（带不带 BOM）、UTF-16 和 GB18030，写回保持原换行符与 BOM（GB18030 写成 UTF-8 带 BOM）；其他编码（Big5、
  Shift-JIS、EUC-KR、不带 BOM 的 UTF-16 等）报「无法识别文件编码」，不当成 GB18030 翻译。
  双语对照把译文放在原文下一行：段落和引用另起一段；列表项和脚注紧挨原文、用行末「\」硬换行，不空行，紧凑列表保持紧凑（原文本身以「\」结尾时改用两个空格）；表格单元格和标题内用「原文 / 译文」。`tests/test_text_adapter.py`
  对 `samples/` 做往返测试，并用假引擎经执行器跑通。

### 安装与子进程宿主

用户也可以自己添加格式适配器（界面上叫「扩展」）：在「扩展」页选一个 zip 或文件夹，或从扩展列表安装，
或用命令行 `adapter install`。作者说明见 [EXTENSIONS.md](EXTENSIONS.md)。

- **安装前检查**（`core/adapter_install.py` 的 `inspect_package` / `preview`，什么都不改）：zip 先解到临时目录
  （拒绝穿越路径和符号链接，zip 上限 32 MB）；读清单；`id` 不得与随应用提供的类型相同；只允许 `.py`、`.json`、
  `.md`、`.txt` 和 `LICENSE`（`samples/` 下不限），拒绝原生库和可执行文件；合计 ≤ 2 MB、≤ 200 个文件；静态扫描
  全部 `.py` 的 import 和调用，联网、启动其他程序、加载原生代码、动态执行代码的写法一律拒绝（`FORBIDDEN_MODULES`、
  `FORBIDDEN_BUILTINS`、`os.system` 等）；`adapter_api_version` 和 `min_app_version` 须兼容。没写许可证、没有样例只是告警。
  `preview` 返回确认框要显示的内容和 `sha256`（zip 是文件哈希，文件夹是按文件名和内容算的树哈希）。
  这些检查只拦明显越界的写法，**不是沙箱**。
- **安装**（`install(confirmed=True, expected_sha256=…)`）：须先确认；文件在 `preview` 之后变了就拒绝。复制到
  `<应用数据>/plugins/adapters/<id>/<版本>-<随机串>/`（先复制到同一目录下的临时文件夹、核对哈希再改名换上，
  登记成功后删掉旧版本的目录；`samples/` 不复制），登记在 `plugins/adapters/installed.json`
  （id、版本、三语名称、目录、来源、`origin`（local / registry）、哈希、大小、安装时间）。同一 id 再装一次就是
  更新或重装；类型还有任务在进行或已暂停时拒绝更新和卸载（`api/extension_install_job.py` 的 `_busy_check`）。
  卸载删目录和登记项，保留 `settings.extensions[<id>]`，重装后恢复。
- **注册**：`api/extension_install_job.py` 的 `activate` 把装好的扩展注册成 `AdapterSurface(origin="installed")`，
  立即出现在 `GET /api/surfaces`；应用启动时 `register_installed_adapters()` 逐个注册，坏的跳过并写日志，
  `GET /api/extensions/installed` 带 `ok: false` 和原因列出来。第一次装上的类型写
  `translation_types.visible["ext:<id>"] = true`，用户拨过它的开关时不动。
- **子进程宿主**（`core/adapter_subprocess_host.py` 的 `SubprocessAdapterHost`，与 `InProcessAdapterHost` 同一个接口，
  只有 `make_host` 一处决定用它）：每次 `scan` / `extract` / `write` 起一个
  `translator-sidecar --adapter-host <目录> <动作>`（源码运行时是 `scripts/launch_sidecar.py`），请求 JSON 走 stdin，
  结果是 stdout 上带 `RESULT_PREFIX` 的一行 JSON；适配器自己 `print` 的内容转到 stderr，写进日志（「[扩展 名称]」）。
  时限：`scan` 30 秒，`extract`、`write` 每个文件 120 秒，超时杀进程。异常、非零退出、超时都只让这个文件失败，
  原因写进任务结果（如「扩展进程异常退出（代码 7）」）。子进程的环境变量只留 `PATH`、语言和 Windows 系统变量，
  没有应用数据目录和任何密钥；工作目录和 `TMPDIR` 是用完即删的临时目录；Windows 上不弹控制台窗口。
  这是崩溃隔离：子进程仍以用户身份运行，能读写用户的文件。翻译引擎的安装包收了几乎全部标准库
  （`packaging/sidecar/translator_sidecar.spec`），扩展能 import 常见的标准库模块；`scripts/frozen_smoke.py`
  在打包产物上跑一遍子进程宿主和 `adapter new / test / pack`。
- **接口**（`api/routes/extensions.py`）：`GET installed`、`POST preview {path}`、`POST install {path, sha256, confirmed}`、
  `GET install-progress`、`POST cancel-install`、`POST {id}/uninstall`，以及下文扩展列表的三个。安装在后台
  （`ExtensionInstallJob`，同一时间只装一个），界面和命令行轮询 `install-progress`，`result` 是登记项。

### 扩展列表

审核过的扩展列在 [XL_Translator-extensions](https://github.com/KlaraGraff/XL_Translator-extensions)：每个扩展一个
`extensions/<id>.json`（字段见那里的 `schema/entry.schema.json`），合并到 main 后工作流重建 `index.json`。
扩展包（zip）放在作者自己仓库的 Release 里；随应用提供的「文本」作为写法示例也列在里面（`packages/` 下）。

- **客户端**（`core/adapter_registry.py`）：`fetch_index` 先取
  `https://cdn.jsdelivr.net/gh/KlaraGraff/XL_Translator-extensions@main/index.json`；它失败或 3 秒内没有
  结果（`FALLBACK_DELAY_SECONDS`）就同时取下一个地址，先拿到的为准，只走 HTTPS。地址顺序是 jsDelivr 的
  cdn、gcore、fastly、testingcf 四个节点（同一文件，国内连 cdn 节点和 GitHub 时好时坏），最后是
  raw.githubusercontent.com（`core/component_download.with_cdn_mirrors`）。结果缓存在 `<应用数据>/cache/extensions-index.json`，
  24 小时内不联网（「刷新」强制联网）；联网失败而有缓存时返回缓存并带 `stale: true`；都没有时返回空列表和
  一句原因，不抛错。不合规的条目跳过，只列 `status` 为 `official` / `reviewed` 的。每个条目另带 `state`：
  `available`、`installed`、`update`、`incompatible`（原因在 `incompatible_reason`）、`bundled`（随应用提供，
  不能再装一份）。
- **从列表安装**（`install_from_registry`）：按条目的 `download` 地址依次下载到
  `<应用数据>/cache/extension-downloads/`（`core/component_download.py`，大小和 SHA-256 必须与条目一致；
  一个地址 15 秒没有新数据就换下一个；jsDelivr 或 GitHub 原始地址自动补上 jsDelivr 的其它节点，
  GitHub Release 等地址原样），
  再走与本地添加相同的 `preview`（id、版本须与条目一致）和安装。确认在前端，与本地添加是同一个确认框。
- **接口**：`GET /api/extensions/registry`、`POST /api/extensions/registry/refresh`、
  `POST /api/extensions/registry/install {id, confirmed}`（与本地安装共用 `install-progress`）。
- **扩展列表这一侧**：PR 上的检查（`scripts/check_entries.py`）下载每个地址、核对大小和 SHA-256，用 Translator
  main 的 `python -m cli adapter test <zip> --json` 做与安装相同的检查并在样例上试运行，再核对 id、版本、扩展名；
  维护者阅读源码后合并并填写审核信息。作者那边的 `scripts/pack.py`（模板仓库，与 `cli/adapter_template/` 逐字节一致，
  由 `tests/test_cli_adapter.py` 钉住）打出 zip、`.sha256` 和条目。

## 命令行与 MCP 入口

窗口之外，同一个侧车可执行文件带子命令时是命令行：`translator-sidecar types | scan | translate |
status | stop`（源码里 `./.venv/bin/python3 -m cli …`）。`scripts/launch_sidecar.py` 看到
`cli.main.COMMANDS` 里的子命令就交给 `cli/main.py`，否则照旧作为翻译引擎运行。命令行自己不翻译，
和界面一样只调侧车的 HTTP 接口，所以任务进任务中心，互斥、记忆库、历史都与窗口里发起的相同。

- **连接文件**：引擎打出 `PORT=… TOKEN=…` 握手后写 `APP_DATA_DIR/run/engine.json`：`port`、`token`、
  `pid`、`version`、`started_at`（`core/engine_file.py`；目录 0700、文件 0600，先写临时文件再替换）。
  `begin_shutdown` 和 `server.run` 返回后删除，只删 `pid` 是自己的那份。写不进去只记一条警告，
  命令行改为自己起引擎。
- **连上或拉起**（`core/engine_client.py` 的 `connect`）：读连接文件 → 进程还在 → 带令牌
  `GET /health` 通过，就连上正在运行的应用；否则起一个引擎子进程（冻结时是侧车自身，源码时
  `python -m api.launcher`），解析同一行握手（规则与 `main.rs` 一致，测试钉住），并把
  `TRANSLATOR_SIDECAR_PARENT_PID` 设为命令行自己，命令结束引擎随之退出；这时 `translate` 不带
  `--wait` 也会等任务结束。自起引擎的 stderr 在 `run/cli-engine.log`。`EngineClient` 封装
  `surfaces`、`scan`、`preflight`、`start`、`tasks`、`task`、`results`、`events`（SSE，断线按
  `Last-Event-ID` 续）、`stop`。
- **类型与选项**（`cli/flow.py`，MCP 共用）：全部来自 `GET /api/surfaces`。单个文件按扩展名取第一个
  声明它的类型，文件夹或多个文件取文件最多的类型，`--type` 指定；`--option 名称=值` 对内置类型按
  `TaskStartRequest` 的字段类型转换，对 `ext:` 类型按描述符里开关的类型放进 `options`。运行时注册的
  类型不需要为命令行写任何代码。
- **已保存的默认值**：命令行的请求总带 `apply_saved_defaults: true`，引擎把没给的字段补成界面会发的值：
  各页面的 `Surface.saved_request_defaults` / `saved_scan_defaults`（Word 保护封面目录、PDF 是否含图片、
  CAD 整组输出设置；`ext:` 类型取描述符开关的默认值），只补请求里没有的字段，`options` 逐键合并，
  预检响应里的 `options` 是实际要用的值。界面不带这个字段，行为不变；
  `tests/test_saved_request_defaults.py` 把各页面的钩子钉在 `workspace.ts` 的 `buildPayload` /
  `scanPayload` 上，改一边要改另一边。
- **需要确认的拦截**：窗口里能点「继续」的三种预检拦截（无 Excel 的 .xls、无 Word 的 .doc、PDF 复核
  模型不可用）在 422 里带 `accept`，即再发一次时加上就能继续的字段；前两种 `reason` 为
  `needs_confirmation`，PDF 那条保留界面在用的 `pdf_review_model_unavailable`。与正在运行的任务共用
  模型连接走预检的 `requires_confirmation` + `confirmation_token`。命令行默认停下（退出码 4），
  `--yes` 逐个接受，最多四种；`translate --dry-run` 只扫描和预检，输出 JSON。
- **退出码**：0 任务完成（部分文件失败也算），1 什么都没生成（全部失败、出错或被停止），2 参数或
  输入被拒，3 连不上也起不来引擎，4 需要确认。结果写 stdout，诊断写 stderr；`--json` 输出一个对象，
  `--json-lines` 每个事件一行。
- **MCP**（`cli/mcp_server.py`，官方 `mcp` SDK 的 `MCPServer`，只有 stdio）：`translator-sidecar mcp`
  把命令行的动作做成七个工具：`list_types`、`scan_sources`、`start_translation`、`get_task`、
  `wait_task`（最多等 `timeout_seconds`，默认 50 秒，没结束就再调用）、`stop_task`、
  `get_task_result`（输出文件、复核数和前 50 处复核位置）。全部经 `cli/flow.py` 和
  `EngineClient`，不另写逻辑。引擎在第一次需要时才连接或拉起（列工具不起引擎），父进程是 MCP 进程，
  会话结束引擎随之退出；连着的应用关掉后，只读工具重连一次，开始任务不重发。`start_translation`
  遇到需要确认的拦截不自动接受：返回 `needs_confirmation`、`message` 和 `accept`，智能体问过用户后带上
  `accept` 再调一次，或在用户事先同意时传 `accept_all`。服务期间 SDK 把文件描述符 1 指到 stderr，
  stdout 只走协议。
- **测试**：`tests/fixtures/cli_engine.py` 是注册了 `ext:sample`、用回声引擎代替模型的真实
  `api.launcher`，`tests/test_cli.py` 和 `tests/test_mcp_server.py` 用它充当已打开的应用走通各子命令和
  七个工具；冻结冒烟（`scripts/frozen_smoke.py`）在冻结包里跑一次 `types`，再用 SDK 客户端拉起
  `mcp`、列出七个工具并调一次 `list_types`。跑批测试用
  `agent/testing/seed_test_model.py` 在隔离数据目录里指定测试模型，命令行没有换模型的参数。

## 统一翻译核心

`core/translation_core/`（细则见 `TRANSLATION_UPGRADE_DESIGN_2026-12-02.md` 第十节，工序编号见
`UNIFIED_CORE_STEP_INVENTORY_2026-12-02.md`）。2026-12 起所有格式的「取完文字之后、写回之前」那一段都走这里，
各格式原来自己的那一份流程在 5.6 删掉了，没有开关能退回旧流程。

- **分工**：格式（执行器或格式适配器）只管取文字、逐条定下格式自己才懂的取舍、写回；记忆库、上下文、提示词、
  送模型、检查、修复、全文级处理、存记忆库由核心按登记表跑。规则之间不互相调用，只读写 job 上的字段。
- **九个接入点**（`hooks.py` 的 `Hook`）：①翻不翻 ②遮和还 ③上下文 ④附加要求 ⑤逐条检查 ⑥修复 ⑦全文级
  ⑧写回前核对 ⑨进不进记忆库。主流程里访问它们的位置（`Position`）是定死的。
- **登记表**（`registry.py` 的 `REGISTRY`）：一张从上到下明写的表，每道工序一行：编号、名字、一句话说明、
  位置、实现函数、适用条件（`When`：内部开关、输出方式、约束、标签、目标语言）、来历、覆盖它的测试、走法。
  开工时按条件挑出「本次工序单」（`step_sheet`）。条件里**不写文件类型**；确实只对某种格式成立的写进
  `FORMAT_EXCEPTIONS` 并写明原因。`check_registry` 和契约测试盯着这些规矩。
- **四种走法**（`DedupScope`，即「同一句话只翻一次」的范围），共用一张登记表：

  | 走法 | 主流程 | job | 谁在用 |
  |---|---|---|---|
  | 按文件 `FILE` | `pipeline.py` `CoreFlow` | `job.py` `FileJob` | 格式适配器：PPT、文本、字幕、用户装的扩展（`core/adapter_runner.py`） |
  | 整个任务 `TASK` | `task_flow.py` `TaskCoreFlow` | `task_job.py` `TaskJob` | Excel（`TaskRunner._run_core_translation`）、Word（`WordTaskRunner._run`） |
  | 每页 `PAGE` | `page_flow.py` `PageCoreFlow` | `page_job.py` `PageJob` | PDF 原位替换（`core/formats/pdf/pdf_vector/classify.py`）；整页图像翻译出图前先翻文字（`core/formats/pdf/pdf_page_text_list.py`） |
  | 每张图纸 `DRAWING` | `drawing_flow.py` `DrawingCoreFlow` | `drawing_job.py` `DrawingJob` | CAD（`core/formats/cad/cad_translation.py`） |

- **图纸接入点①（已有译文第 2 层核对 `R1.16`）**：CAD 规则层几何配对留在 `core/formats/cad/cad_layout_units.py` / `core/formats/cad/cad_pair_check.py`，拿不准的成对条目经 `DrawingJob.pair_checks` 交由 `DrawingCoreFlow.select()` 跑登记在 `Position.TEXT_ROUTE`（接入点①）的 `rules_drawing.check_existing_translations`（条件：开关 `cad_layout_units`、双语模式；提示词与分批协议在中立模块 `core/translation_core/pair_check.py`，模型对话入口取自 `ServiceQualitySteps.cleaner_chat`），核对结果写回 `DrawingJob.pair_check_result`，执行器不直接调模型。
- **每页走法不 import 格式模块**：这一页格式专属的判断（基本提示词、文字规整、数字、译文算不算原样退回、相邻文字、
  要不要再问一次、请求失败时日志里那句话）由格式构建 `PageJob` 时放进 `fmt`（`page_job.py` 的 `PageFormat`，
  PDF 原位替换由 `classify.page_format` 构建）；送模型（`translate_with_retry`）在 `core/translation_core/page_send.py`。
- **工序的实现**在 `rules_text.py` / `rules_units.py`（按文件）、`rules_task.py`、`rules_page.py`、`rules_drawing.py`。
  有些同编号的工序在几种走法里还是各写一份（清单里的 ◐，登记成编号相同的几行）；整个任务那份里残留修复、
  标题统一、关键信息核对、存记忆库等几道的实现还住在 Excel、Word 执行器里，经 job 的 `shell`（`_ExcelCoreShell`、
  `_WordCoreShell`）调到。把它们逐道合成一份、搬进 `rules_*.py` 是排着的后续工作。
- **续译记账**在 `resume_ledger.py`（接了按文件和整个任务两种走法，Excel、Word 由
  `open_for_task` 开记录）：模型每批的回答、每个文件的
  定稿记进任务过程文件夹的 `translation_checkpoint.jsonl`；「继续上次翻译」时定稿直接用，回答由 `ReplayEngine` 交回、照常过检查。
  PDF 原位替换、CAD 里带过复查标记（写最后一版、复查后采用）或停止时还没复查的句子另记一行 `review`，续译时它们记过的都不用、重新问。
  扫描时读这份记录认出「上次没翻完」的在 `core/ledger_resume_detection.py`（弹窗和 Excel、Word 同一个）。
- **一批图纸里一样的长句**（30 字起，`drawing_flow.py` 的 `REUSE_MIN_CHARS`）沿用前一张的定稿，不再送；短词和要复核的
  仍按每张图纸各自送。
- **确定性检查**：`qa_checks.py` 只依赖标准库，核对工程单位、成对括号和条款号。`rules_qa.py` 另传入数字和小数检查，
  负责重译与自愈。图纸走法沿用自己的数字检查，去掉控制码后调用同一份纯文本检查，只标需复核。
- **新加一道工序**：写进对应的 `rules_*.py`，在 `registry.py` 按主流程先后登记一行，**不要写进执行器**。
  会改译文、还没做完测过的放在 `core/internal_switches.py` 的开关后面、默认关，并登记到 `VERIFICATION_BATCHES.md` 等批测；做完测过的默认打开。

### Excel、Word 执行器还剩什么

| 阶段 | Excel（`core/task_runner.py`） | Word（`core/word_task_runner.py`） |
|---|---|---|
| 1 提取 | `_collect_file_texts`（每个文件一次） | `_collect_file_texts`（每个文件一次） |
| 自动识别源语言 | `_preflight_source_languages` | `_preflight_source_languages` |
| 2 翻译（记忆库、送模型、修复、全文级、存记忆库） | `_run_core_translation` → `TaskCoreFlow` | `_run` 里建 `TaskJob` → `TaskCoreFlow` |
| 页眉页脚 | — | `_resolve_header_footer_lines`（核心交回后格式自己拼回） |
| 3 写文件 | `_write_file_output`（每个文件一次） | `_write_file_output`（每个文件一次） |
| 4 自动列宽 | `_run_autofit_phase`（需要 Excel） | — |

几条贯穿各执行器的规矩：

- **先定稿再入库**：记忆库只存最终译文（修复、标题统一之后的版本），所以写库排在修复之后。
- **停止不丢已付费结果**：模型返回之后才收到停止的，照样写库、写文件，只是不再发新请求。
- **阶段方法的参数全部写成关键字参数**，传进去什么、返回什么在签名里一目了然；
  共享的列表和字典是按引用传入、就地修改的，与拆分前的行为一致。

### 复核译文：翻完以后改译文、按修改写回

任务详情「需要复核的位置」标题行的「复核译文」（`ui/src/views/tasks-review-edit.ts`，接口 `api/review_edit_service.py`）。Word、Excel、扩展格式和 CAD 共用一个页面。

- **翻的时候旁听**（`core/review_edit/record.py`）：任务开始前给执行器挂一个记录器，核心交回时记下核心改过的状态，核心以外的模型调用记下问答；任务结束（终态之前）存成译文记录（`core/review_edit/ledger.py`，放在数据目录 `review-edits/<任务>/`）。只旁听，不改译文：记和不记输出逐字节相同（`tests/test_review_edit.py`）。
- **写回是重放**（`core/review_edit/replay.py`、`rewrite.py`）：用原任务的设置和文件再建一个同样的执行器，核心直接给出记下的结果并换上改过的句子，其余模型调用按记录作答；写出来等于「直接用改后译文翻一次」，不调用模型。核心以外的每一步（每个文件认出的语言、文件名、页眉、编号写法）直接记结果（`replay.recall`），不靠请求内容的指纹，重开软件、升级、改设置或记忆库变了都还找得到；以前的任务没有这份，语言从任务结果里取，其余按指纹找；页眉不查现在的记忆库。这样推出来的页眉、编号格式要用改之前的译文重放一遍、和现有成品对得上才写回（`core/word_rewrite_check.py`），对不上就拒绝。记录里缺的问答一律拒绝写回，不去问模型。重新生成的文件按原文件路径对回各自的成品，不按成品名（不同文件夹里会有同名文件，成品名也可能带 `_2`）；对不上就拒绝。原文件翻译后改过（sha256）、输出文件被占用时不写；覆盖前留一份上一版。
- **记忆库**（`core/review_edit/memory.py`）：短的（≤ 记忆库「短词」长度）存成手动维护、始终采用；长句只整段复用；保留原文的不存。CAD 对照表也按这条存。
- CAD 仍走 `api/cad_review_service.py` 的对照表和重新写图，只是接到同一套接口上。
- **和删除记录互斥**（`core/review_edit/cleanup.py` 的 `DATA_LOCK`）：正在按修改更新译文时不能删这条记录；记录删掉以后，晚到的保存一律拒绝。
- **删记录时清掉复核数据**（同一个文件）：先放标记 `.delete-requested`，再删历史，最后删 `review-edits/<任务>/` 里认得出名字的文件；没删完的下次启动凭标记接着删，没有标记的目录不碰。不认识的文件、符号链接、证明不了是软件写出的 `previous/` 都留下。数字重画恢复不了时整个不删。新增落盘文件要把名字加进 `_NAMES`。完整重置用同一套删法，但不管历史里有没有这个任务；跨任务的 `history.jsonl` 整份删，没删掉时 `review-edits/` 自己留着标记，删掉以前不记新的。任务过程文件夹 `logs/process/` 由 `core/process_cleanup.py` 按同样的规矩清（只删软件建的文件夹，没删完的带标记，下次启动接着删，不能续译；另一个引擎正在翻译时拒绝重置，靠过程文件夹里记的进程认）；别的文件删不掉时跳过、其余照删，接口用 `left_count` 报还剩几个。数据目录里新加写入位置，要进 `core/maintenance.py` 的 `_reset_paths` 或 `KEPT_AFTER_RESET`。维护页的「清空复核数据」也是同一套，只是任务记录还在，所以标记另用 `.clear-requested`：有它的任务不能再打开复核，下次启动接着删。

## 模型接入方式（云端 API / 国内套餐预设 / OAuth 订阅账号）

模型接入按认证与传输路径清晰分为三条线，避免把 API Key 套餐和 OAuth 本地代理混为一谈（见 `config.py`、`settings.py`、`core/model_roles.py`）：

| 路径 | 认证与端点 | 并发与容错 | 凭据与适用角色 |
|---|---|---|---|
| **云端 API（OpenAI 兼容，默认推荐）** | 标准 API 密钥直连官方或兼容端点（`engines/openai_engine.py` 等） | 按 `(mode, "", base_url, sha256(key))` 建池；自动档 20→64；支持连接池自动故障切换 | 密钥存 `keys.json`（POSIX `0600` / Windows `icacls`）；适用于全部角色 |
| **国内 7 家订阅套餐预设（云端 API · 零代理）** | 阿里百炼、火山方舟、智谱 GLM、Kimi Code、MiniMax、腾讯云（混元 / TokenHub）、百度千帆（连同小米 MiMo）的 Coding Plan / Token Plan 专属 API 密钥 + 专属 Base URL，配置在 `config.py` 的 `CLOUD_PROVIDER_BASE_URL_OPTIONS` / `CLOUD_PROVIDER_BASE_URL_HINTS` | 复用云端 API 路径与零代理直连，限流与额度判定和普通云端 API 相同（订阅账号的新分类不作用于 API Key 连接） | 与云端 API 共享 `keys.json` 隔离存储，不引入任何代理组件 |
| **OAuth 订阅账号登录（实验性，默认关）** | 开关 `core/internal_switches.py` 的 `subscription_accounts_enabled`（`TRANSLATOR_ENABLE_SUBSCRIPTION=1` 打开）经 `core/subscription_gate.py` 唯一把门；关时不注册 `/api/subscriptions/*`、不下载不启动代理、订阅连接直接报「订阅登录未开启」，`core/subscription_concurrency.py` 的 `subscription_rules_apply` 让所有连接按原判法分类。受管开源组件 `CLIProxyAPI` v8（MIT），由 `core/subscription_component.py` 按需下载并校验 SHA-256，`core/subscription_proxy.py` 懒启动并仅绑定 `127.0.0.1` 随机端口、关闭自带 Web 面板，经 `core/subscription_accounts.py` 分配单账号 `acct_<id>` 前缀路由，由 `engines/subscription_engine.py`（`SubscriptionOpenAIEngine`）经 `OpenAIEngine.rebind()` 完成令牌刷新重绑与授权/额度错误分类 | `core/subscription_gate.py` 经 `core/mode_policy.py` 中性登记口为 `core/local_endpoint.py`（豁免本机误判）、`core/model_api_identity.py`（按账号成池）、`core/surface_rate.py`（每账号上限默认 10、范围 1–50、`min(10, ceiling)` 平滑起步、`OA` 不突破 50）提供模式规则；`core/subscription_concurrency.py` 经中性登记口接入 `core/api_concurrency_control.py` + `core/connection_pool.py` 区分短时 429 降速重试（`Retry-After` 上限 90s / 最低档宽限 180s）、周期额度耗尽冷却切备用、以及认证失效标记 `sign_in_required` 无重试风暴 | 仅限「文本翻译」（`translation`）与「统一与复核」（`cleaner`），图像用途（`image` / `pdf_review`）拒绝订阅模式；单次风险提示记入本地 `subscription_risk_ack`；OAuth 凭据独立存于 `APP_DATA_DIR/subscription-auth/`（`core/subscription_auth_store.py`，`0600` / `icacls`），配置导出永远跳过（`api/routes/config_transfer.py`），日志与诊断自动脱敏 |

### 订阅账号连接

- **开关**：`core/internal_switches.py` 的 `subscription_accounts_enabled`（默认关，唯一入口 `core/subscription_gate.py`）；关时不注册路由、不下载也不拉起代理，所有连接走原 API Key 规则。
- **凭据目录**：唯一归属 `core/subscription_auth_store.py`（`APP_DATA_DIR/subscription-auth/`，POSIX `0700`/`0600` 与 Windows `icacls` 收紧），配置导出永远跳过，日志与诊断自动脱敏。
- **模块分工**：
  - `core/subscription_gate.py`：总开关与订阅目标解析，导入时向 `core/mode_policy.py` 登记 `"subscription"` 模式规则。
  - `core/subscription_component.py`：受管 `CLIProxyAPI` 组件探测、按需下载与 SHA-256 校验。
  - `core/subscription_proxy.py`：本机 `127.0.0.1` 随机端口代理进程宿主（懒启动、关闭 Web 面板）。
  - `core/subscription_accounts.py`：OAuth 授权、账号清单与单账号 `acct_<id>` 前缀路由，导入时登记并发/限流策略。
  - `core/subscription_concurrency.py`：订阅限流、周期额度与授权失效分类，以及按账号的冷却/需重新登录状态。
  - `engines/subscription_engine.py`：`SubscriptionOpenAIEngine` 与 `build_subscription_engine`（由 `core/engine_dispatcher.py` 构建）。
  - `api/routes/subscriptions.py`、`api/routes/subscription_component.py`：账号登录/管理与代理组件安装的 HTTP 路由（仅开关开启时注册）。

## 改什么去哪里

| 想做的事 | 去哪里 |
|---|---|
| 新增一个内置翻译板块 | [ADDING_A_TRANSLATION_PAGE.md](ADDING_A_TRANSLATION_PAGE.md) |
| 支持一种新文件格式（只需取字和写回） | 上文「格式适配器」：在 `adapters/<id>/` 写 `adapter.json` 和 `adapter.py`，不新增内置板块 |
| 让一种需要特殊流程的格式在运行时出现在界面上 | 上文「类型描述符与通用路径」：写一个 `builtin = False`、键为 `ext:<id>` 的 `Surface`，用 `register_surface` 注册 |
| 新加一道翻译工序（检查、修复、全文级处理、记忆库规则……） | 上文「统一翻译核心」：实现写进 `core/translation_core/rules_*.py`，在 `registry.py` 登记，不写进执行器 |
| 新增一个 HTTP 接口 | 对应领域的 `api/routes/<领域>.py`，请求体放 `api/schemas.py` |
| 新增一个设置项 | `settings.py`，必须带默认值（见 `AGENTS.md` 旧数据兼容规则） |
| 新增一家模型厂商 | `engines/` 加一个 `TranslationEngine` 子类，再在 `core/engine_dispatcher.py` 里按厂商构建它。厂商名还散在 `config.py`、`core/model_catalog.py`、`model_config.py`、`api_config_check.py`、`connectivity_check.py` 和设置页 `ui/src/views/settings-models.ts`，拿已有厂商名（如 `ollama`）全仓搜一遍逐处补上 |
| 改进度条各阶段占比 | 对应 `api/surfaces/<板块>.py` 的 `phase_weights` |
| 改某个板块开始前的检查 | 对应 `Surface.validate_preflight()` |
| 改界面通用组件 | `ui/src/components.ts`、`task-panels.ts`，颜色间距用 `styles/tokens.css` 变量。规范见 [UI_DESIGN.md](UI_DESIGN.md) |
| 改某一页的界面 | 下文「界面文件速查」找到对应文件；弹窗、菜单、按钮用共用件，不在页面里另写 |
| 写或改文档 | 现行文档放 `docs/` 顶层并在开头写明管什么；做完的方案、记录移到 `docs/archive/`；改完跑 `python scripts/check_docs.py` |

## 检查与测试

- 本地（本机极速开发合并模式）：在独立 `git worktree` 中通过 `mac-ci-turn <命令>` 排队执行编译与无头检查（`powershell -ExecutionPolicy Bypass -File .\quality_gate.ps1` 或 ruff、`./.venv/bin/python3 -m pytest tests`、界面 `cd ui && npm run check`），严禁弹窗抢前台焦点；真窗口 / 抢焦点 GUI 测试只在 Tart 虚拟机里跑，不在宿主机跑（maple 本人当场发起的本机界面测试除外）。
- 每个 PR、合并队列和推到 `main` 时，GitHub Actions（`.github/workflows/pr-checks.yml`）仅运行 Linux / Windows 快速检查（Python 3.11 ruff/pytest、Node 24 TypeScript 检查等，汇总为 `CI passed`；日常不跑 GitHub Mac CI，旧 `macci` 自托管运行器已停用），全绿后走 `auto-merge`（squash）合入 `main`。
- 正式发版统一经确认后通过 `.github/workflows/release.yml` / push 版本 tag 触发 GitHub 云端 `.github/workflows/build-distributions.yml`（云端 `macos-15` 签名公证 + `windows-latest` NSIS 打包），不用本机编正式发版包。
- Windows 完整 pytest（`.github/workflows/windows-tests.yml`）：每晚一次、打测试包和正式发布时各一次，
  不进每个 PR；每晚失败自动在私有反馈仓库开 / 更新 issue「Windows 完整测试失败（每晚定时）」。
- 依赖漏洞检查（`.github/workflows/dependency-audit.yml`）：每周一次，对发布用的 Python 依赖跑 pip-audit、
  对界面依赖跑 npm audit；改这些依赖的 PR 也跑；每周失败自动在私有反馈仓库开 / 更新 issue「依赖有已公开漏洞（每周检查）」。
- 插件上游检查（`.github/workflows/component-updates.yml`，`scripts/component_upstream_check.py`）：每周一次，查一键安装的
  插件（BabelDOC、PDF 处理组件、文字识别组件）在上游有没有新版本。BabelDOC 出新版就改 `scripts/babeldoc_component_manifest.py`
  里的版本号、重新生成清单、开升级 PR 并触发全套检查；升级 PR 创建失败时在私有反馈仓库报错，其他组件在同一仓库开 / 更新 issue「插件上游有新版本（每周检查）」。
  故意不跟的包写在脚本的 `HOLD` 里。用户端始终只装清单里测过、锁了 SHA-256 的版本。
- 质量测试（`.github/workflows/quality-bench.yml`）每次跑完用 `scripts/clean_bench_branches.py` 删掉超过 7 天的
  `quality-bench-results/<run_id>` 分支，别的分支不碰。
- 打版本标签前另跑 `bash scripts/run_release_env_tests.sh`（见 `AGENTS.md` 第 8 条）。
- 升级 tauri 或其插件时按 `TAURI_UPGRADE_CHECKLIST.md` 逐条复核。

## 界面文件速查

界面是原生 TypeScript，没有框架。规范见 [UI_DESIGN.md](UI_DESIGN.md)。下表由脚本从每个文件开头的注释生成，
新增文件时在文件第一行写清它管什么，再运行 `python scripts/check_docs.py --fix`。

<!-- 界面文件速查：由 scripts/check_docs.py --fix 生成，不要手改 -->
| 文件 | 管什么 |
|---|---|
| `ui/src/api-client.ts` | 和本机后端（Python 引擎）通信的唯一入口：带令牌的请求、事件流、各接口的类型 |
| `ui/src/app.ts` | V9 应用入口 —— 注入图标 sprite、挂载外壳、注册顶层视图、初始化主题、默认进入 Excel |
| `ui/src/cmdk.ts` | 全局搜索面板（V10.3「流光」）：Mac 按 ⌘K、Windows 按 Ctrl+K，或点侧栏顶部的搜索入口 （shell.ts 派发 document 事件 "xl:cmdk"… |
| `ui/src/components.ts` | V9 共享组件工厂 —— 纯函数，返回 DOM 元素，不引框架 |
| `ui/src/config-drop.ts` | 配置文件拖进窗口即导入（maple 2026-12-01）：拖到窗口任何位置（包括翻译文件的框）都行 |
| `ui/src/dev-tauri-shim.ts` | 浏览器开发调试用的 Tauri IPC 垫片 —— 仅在 `npm run dev` 且页面不在 Tauri WebView 里时生效（import.meta.env.DEV 在生… |
| `ui/src/drop-dispatch.ts` | 拖入即分配（界面焕新阶段 2）：拖进窗口、或在「翻译」入口页选中的文件和文件夹，按扩展名数一数， 每一类交给各自的类型页读取（文件夹整个交给每一页，各页只挑自己认的文件） |
| `ui/src/drop-glow.ts` | 投放区的光（界面焕新阶段 2）：作用在「翻译」入口页的 .hero 和类型页空状态的 .drop |
| `ui/src/feedback-shared.ts` | 反馈页和「反馈此任务」弹窗共用的部分：发送与进度、邮箱检查、只问一次的邮箱确认、 勾选原文件 / 译文时的隐私说明 |
| `ui/src/file-progress.ts` | 文件进度状态：工作区和任务页共用的「每个文件翻到哪一步」的状态处理（带版本号，旧消息不覆盖新状态） |
| `ui/src/guide-art.ts` | 各页「使用说明」第一屏的示意图（maple 2026-12-05）：代码画的小窗口，跟随深浅色，字很少 |
| `ui/src/guide-defaults-art.ts` | 翻译页「默认会翻译什么」：每项一张「原文 → 结果」小图（maple 2026-12-05 13:59：要像「我的规则」那样一看就懂） |
| `ui/src/guide-methods.ts` | 各页「使用说明」里 PDF、CAD 的「方式区别 / 常用设置」一屏（原来的 PDF / CAD 首次使用指引， maple 2026-10-27 拍板，2026-12-05 挪到… |
| `ui/src/guide-pages.ts` | 各页「使用说明」的内容（maple 2026-12-05） |
| `ui/src/guide.ts` | 各页「使用说明」（maple 2026-12-05 定的方案；前身是 2026-10-27 的 PDF / CAD 首次使用指引） |
| `ui/src/icons.ts` | V9 图标库 —— 从 docs/archive/mockups/2026-08-06_v9_full_redesign.html 的 <symbol> 定义原样迁移 |
| `ui/src/key-undo.ts` | 刚保存的密钥可以撤回：底部提示条带「撤回」按钮，8 秒内也可以按 ⌘Z（Windows 是 Ctrl+Z） |
| `ui/src/markdown.ts` | 更新说明的极简 Markdown 渲染器 |
| `ui/src/model-missing.ts` | 还没连文本翻译模型时的「还差一步：连接翻译模型」：首页「已就绪」一栏和各翻译页顶部说同一句话、给同一个按钮 |
| `ui/src/model-pill.ts` | 顶栏右侧「当前模型」药丸的数据来源 |
| `ui/src/morph.ts` | 原地更新：把新建好的一棵 DOM 套到页面上已有的那棵上，能留的旧节点留着，只改属性和文字 |
| `ui/src/motion.ts` | 动效开关与参数（V10.3「流光」） |
| `ui/src/palette.ts` | 配色方案（设置 → 外观与语言 → 配色方案） |
| `ui/src/path-input.ts` | Normalize a path pasted from a shell, chat, or a file manager. |
| `ui/src/platform.ts` | 平台判断与快捷键文字 |
| `ui/src/plugin-update-toast.ts` | 打开软件时的「组件可更新」提示卡片（maple 2026-12-12：弹提示，一键更新，不静默更新） |
| `ui/src/quickstart.ts` | 快速开始向导 —— 端口自 main.ts 的 quick-start 模态（main.ts:1934，触发逻辑见 main.ts:3422-3440、3989-3993） |
| `ui/src/router.ts` | V9 视图路由 —— 极简版：一个挂载容器 + 一张视图注册表，负责 mount/unmount 切换 |
| `ui/src/running-models.ts` | 顶栏「正在用的模型」：有任务在跑时，模型药丸不再按所在页面猜，而是把所有运行中任务 实际在用的模型按用途汇总、去重（maple 2026-12-01 选的方案一） |
| `ui/src/save-file.ts` | 导出落盘：原生保存对话框 + Rust 侧写盘命令 |
| `ui/src/shell.ts` | 应用外壳（V10.3「流光」）—— 灰色画布上一条无边框的导航栏（.side）和一张白色圆角舞台 （.stage = .topbar + .content） |
| `ui/src/surface-descriptors.ts` | 板块类型描述符（GET /api/surfaces）的内存缓存：启动时拉一次，之后同步读取 |
| `ui/src/task-event-stream.ts` | 全部任务的事件共用一条连接：浏览器内核对本机后端最多同时开 6 条，每个订阅各占一条时，几类任务一起跑「停止」就发不出去 |
| `ui/src/task-feedback.ts` | 「反馈此任务」弹窗：任务中心详情和翻译结果横幅上的快捷反馈，不用离开当前页面 |
| `ui/src/task-panels.ts` | 任务面板共用件：进度条区、运行日志、文件行、统计格 |
| `ui/src/task-state-labels.ts` | 任务状态词的唯一出处：各页显示「运行中」「已停止」等状态时都从这里取 |
| `ui/src/text-fit.ts` | 界面文字放不下时的两种排法（规则见 docs/UI_TEXT_FIT.md） |
| `ui/src/update-controller.ts` | 更新流程的单一状态源 |
| `ui/src/update-service.ts` | 应用内更新的能力层 —— 把 Tauri updater / process 插件包成一组窄接口， 让设置页只关心「能不能自己更新 / 下到多少了 / 装完没有」 |
| `ui/src/update-toast.ts` | 顶部居中的更新提示卡片 |
| `ui/src/user-rules.ts` | 「我的规则」的共用数据：规则库、是否可用（内部开关）、「本次使用」开关 |
| `ui/src/views/cad.ts` | CAD 图纸翻译视图 —— 薄封装 |
| `ui/src/views/excel.ts` | Excel 工作区视图 —— 薄封装 |
| `ui/src/views/extension.ts` | 运行时注册的翻译类型（键为 `ext:<id>`）的视图 —— 和 excel.ts / cad.ts 一样是 workspace.ts 的薄封装，只是 surface 要到描述符… |
| `ui/src/views/extensions-hub.ts` | 「扩展」页（V10.3）：原来的「扩展」「插件」「MCP」三页合成一页三个页签—— 文件类型（extensions-page）、组件（plugins）、智能体接入（mcp） |
| `ui/src/views/extensions-install.ts` | 「扩展」页翻译类型列表下面的两段：「更多文件类型」（添加扩展、制作与分享的入口）和「浏览扩展」 （扩展列表里审核过的扩展） |
| `ui/src/views/extensions-page.ts` | 「扩展」页：侧栏「翻译」组里有哪些翻译类型、按什么顺序 |
| `ui/src/views/feedback.ts` | 反馈视图 —— 用户写一段话，自己勾选要附上的内容，然后发送或保存为 ZIP |
| `ui/src/views/help.ts` | 帮助视图：版式和设置页一样（settings.css 的 .set-row）——左边一列帮助分类（带滑动的选中底）， 右边只显示选中分类的内容，分类里的几小节从上往下排，节与节之间… |
| `ui/src/views/home-batch.ts` | 「翻译」页的「本批文件」卡片：拖入的文件夹里混着几种文件时，各类已在各自的页面读取（drop-dispatch.ts）， 这里每类一行，写着这一页的设置（这里不改设置，点「去设置」… |
| `ui/src/views/home.ts` | 「翻译」入口页（界面焕新阶段 2）：把文件交给 Translator，按类型自动进入对应工作区 |
| `ui/src/views/library-checkup.ts` | 记忆库体检（tm_clean 任务的 checkup 模式）：确认框、建议复核、采纳与撤销 |
| `ui/src/views/library.ts` | 记忆库视图（对应样张屏⑦）—— 语言对/搜索/增删改/导入导出/记忆库体检/译法冲突（可交给模型判断） |
| `ui/src/views/mcp.ts` | MCP 视图 —— 让智能体（Claude Code、Cursor、Claude Desktop 等）调用 Translator 翻译文件 |
| `ui/src/views/pdf-page-view.ts` | 原文、译文两页并排看（样子 maple 2026-12-28 按样图定）：整页放进框里，能放大、拖动；「左右同步」开着时两边一起动 |
| `ui/src/views/pdf-review.ts` | PDF 翻译完在页面里直接复核（样子 maple 2026-12-28 按样图定，没有单独的窗口）：左边是页码、原文译文两页， 右边逐条列出这一页的问题，看过点「没问题」 |
| `ui/src/views/pdf.ts` | PDF 与图片翻译视图 —— 薄封装 |
| `ui/src/views/plugins.ts` | 插件管理视图 —— 管理三种可选插件的安装、检测与连接： 1. |
| `ui/src/views/prompt-anatomy.ts` | 设置 · 翻译参数 · 提示词设置标题旁的「?」：弹窗说明提示词由哪几段组成 |
| `ui/src/views/rules.ts` | 「我的规则」页（工作包 6.1，界面 maple 2026-12-04 定稿）：按规则包分组列出规则， 整包和单条开关、类型筛选、新建/编辑规则（带测试和范围检查）、规则包导入导出 |
| `ui/src/views/settings-cleanup.ts` | 设置 · 数据与维护：「清理记录」——勾好要清的，点一次「清理所选」 |
| `ui/src/views/settings-flow.ts` | 设置 · 翻译流程：给用户看的「一份文件翻译时经过哪些步骤、各格式有没有这一步」 |
| `ui/src/views/settings-models.ts` | 设置视图 · 子页①「模型服务」：各模型角色的接入方式、连接池、模型表单（含草稿保存 与失焦自动提交）、模型列表获取与测试连接，以及模型配置和 API Key 的导入导出 |
| `ui/src/views/settings-rate.ts` | 设置 · 翻译参数：各文件类型的「速率与重试」（v38 起），以及记忆库卡片 |
| `ui/src/views/settings-subscription.ts` | 设置视图 · 订阅账号登录（OAuth 消费级订阅，Issue #661 / PR-5） |
| `ui/src/views/settings.ts` | 设置视图 —— 五个子页：模型服务 / 翻译参数 / 外观与语言 / 数据与维护 / 更新与关于 |
| `ui/src/views/task-terms.ts` | 任务详情里的「记忆库」一节：读结果里的 terms（core/term_session.py 的 finish()） |
| `ui/src/views/tasks-full-review.ts` | 任务详情里的「全文审校改动」一节（翻译升级工作包 4，细则 9.10） |
| `ui/src/views/tasks-review-ask.ts` | 复核小窗「按要求重译」的几块：输入栏、回来后的删增标注和说明、「同样的问题」、「以后的文件也这样译吗」卡片、一起改对照单 |
| `ui/src/views/tasks-review-edit.ts` | 任务详情 ·「复核译文」：逐条看译文、直接改，改完「按修改写回」 |
| `ui/src/views/tasks-review-position.ts` | 复核表「位置」列的章节写法（后端 core/word_positions.py 给结构化的 position，这里按界面语言拼） |
| `ui/src/views/tasks-user-rules.ts` | 任务详情「我的规则」一节：这次任务用到的每条规则命中几次、怎么处理的（result.user_rules， 由 core/user_rules/session.RuleSessio… |
| `ui/src/views/tasks.ts` | 任务中心视图 —— 列表 + 任务详情，唯一全量任务视图（对应样张屏⑥） |
| `ui/src/views/tm-switches.ts` | 记忆库的三个开关（settings.tm）的名称、说明和默认值，只在记忆库页的「更多 · 记忆库设置」里、 打开高级模式后显示 |
| `ui/src/views/word.ts` | Word 工作区视图 —— 薄封装 |
| `ui/src/views/workspace-output-location.ts` | 工作台：「输出位置」区（输出到哪里、文件名怎么起）和它的设置保存 |
| `ui/src/views/workspace-pdf-done.ts` | PDF 任务结束后的逐页面板：和进行中同一个样子（workspace-pdf-grid.ts），这里管结束后能做什么： 单页重新生成、改文字、把失败的几页一起重新生成 |
| `ui/src/views/workspace-pdf-grid.ts` | PDF 任务的逐页面板：上面是全部页码的格子（要处理的排最前），下面固定看一页（原因、原文译文 对照、操作按钮），旁边的标签里进行中是运行日志，结束后是文件清单 |
| `ui/src/views/workspace-pdf-numbers.ts` | PDF 扫描页数字确认面板、原文放大和双栏定位，按页保存逐处选择 |
| `ui/src/views/workspace-pdf-page-actions.ts` | 翻译工作区 · PDF 任务没结束时对单页的操作：立即重试 / 重新生成、跳过、取消 |
| `ui/src/views/workspace-pdf-pages.ts` | 翻译工作区 · PDF 任务结束后单页和批量重新生成、页对比弹窗、每页的结果和说明文字，以及逐页快照拉取 |
| `ui/src/views/workspace-pdf-review.ts` | PDF 完成页里直接复核（样子 maple 2026-12-28 按样图定）：左边一条结果和逐页对照，右栏两个标签「问题 / 翻译设置」 |
| `ui/src/views/workspace-pdf-route.ts` | 工作台：PDF 页的「翻译方式」区（按页自动选择 / 整页图像翻译）和本机条件、所选文件页面类型的查询 |
| `ui/src/views/workspace-resume-modal.ts` | 工作台：「上次翻到一半」的续译弹窗 |
| `ui/src/views/workspace-revision-modal.ts` | 工作台：Word 文件里有未接受的修订时，开始前问怎么处理的弹窗 |
| `ui/src/views/workspace-source-stats.ts` | 工作台：读取时没数的文件（「统计中」），读取完以后一个一个地数 |
| `ui/src/views/workspace-start-blocked.ts` | 工作台：点「开始翻译」被拦下（缺模型、缺组件等）时的说明弹窗 |
| `ui/src/views/workspace-user-rules.ts` | 翻译页右栏「我的规则」一格（工作包 6.1）：已启用 N 条 · 本次使用 开关 · 管理 ↗ |
| `ui/src/views/workspace-util.ts` | 翻译工作区（workspace.ts 及其拆出去的子模块）共用的小工具：建 DOM 节点、从后端 的松散 JSON 里安全取值、脱敏、格式化 |
| `ui/src/views/workspace.ts` | V9 翻译工作区 —— Excel / Word / PDF / CAD 四个视图共用的布局模板 + 任务生命周期状态机 |
| `ui/src/window-chrome.ts` | 窗口顶部：不用系统那条单独的标题栏，让灰色画布一直铺到窗口顶上 |
| `ui/src/word-wrap.ts` | 中文按词换行：界面上的中文只在词和词之间、标点后面换行，不把「程序自动」拆成「程序自 / 动」 |
<!-- 界面文件速查结束 -->

样式：`ui/src/styles/tokens.css`（档位）、`ui/src/styles/app.css`（共用件样式）、`ui/src/views/*.css`（各页自己的）。
界面文字：`ui/src/i18n/`（词表在 `catalog/`，用词约定在 `GLOSSARY.md`）。

## 其他文档

| 文档 | 管什么 |
|---|---|
| 根目录 `AGENTS.md` | 所有改动都要守的规则，开头有「改哪里先读哪份」 |
| `.claude/rules/` | 按改到的文件自动读入的细则（CI、Mac、发版、界面、代码位置、攒批、文档） |
| `.claude/agents/` | 只读审查员、截图对样稿、翻译跑批三个子任务定义 |
| [UI_DESIGN.md](UI_DESIGN.md)、[UI_TEXT_FIT.md](UI_TEXT_FIT.md) | 界面规范、文字放不下时怎么排 |
| [ADDING_A_TRANSLATION_PAGE.md](ADDING_A_TRANSLATION_PAGE.md)、[EXTENSIONS.md](EXTENSIONS.md) | 新增内置板块、制作扩展 |
| [VERIFICATION_BATCHES.md](VERIFICATION_BATCHES.md) | 攒批验证和待批测的开关 |
| [TAURI_DISTRIBUTION_WORKFLOW.md](TAURI_DISTRIBUTION_WORKFLOW.md)、[TAURI_UPGRADE_CHECKLIST.md](TAURI_UPGRADE_CHECKLIST.md) | 打包发版、升级 tauri |
| [KNOWN_ISSUES.md](KNOWN_ISSUES.md)、[CHANGELOG.md](CHANGELOG.md)、`docs/adr/` | 已知问题、更新日志、架构决定 |
| [TRANSLATION_UPGRADE_DESIGN_2026-12-02.md](TRANSLATION_UPGRADE_DESIGN_2026-12-02.md) 等带日期的三份 | 翻译升级的设计记录，开头写了哪些部分仍然有效 |
| [archive/](archive/README.md) | 历史文档：旧审计、做完的方案、验收记录、样稿。**描述的是当时的代码，不要据此改代码** |

文档由 `scripts/check_docs.py` 把关（PR 检查里跑）：现行文档指向的文件必须存在，`docs/` 顶层每份文档开头写明
管什么，上面的界面文件速查和代码一致，`core/`、`api/`、`engines/` 下的模块须在现行文档登记，改了关键代码要同步改对应文档。做完的方案和记录移到 `docs/archive/`。
