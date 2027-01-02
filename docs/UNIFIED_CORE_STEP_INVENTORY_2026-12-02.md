# 统一翻译核心 · 工序清单（工作包 5.0）

> **现行文档（设计记录）** · 管：统一核心动工前四套流程的工序清单和差异（依据当时的 main）。现在有哪些工序以 `core/translation_core/registry.py` 为准

日期：2026-12-02　依据：main `2f2c787`　上级文档：[翻译升级实施细则](TRANSLATION_UPGRADE_DESIGN_2026-12-02.md) 第十节

## 一、这份清单是干什么的

统一翻译核心（工作包 5.1 起）要把 Word、Excel、PPT 和扩展格式、CAD 四套流程搬进同一个主流程。最容易出的事是搬漏某个不起眼的特殊处理（细则 10.5）。所以先**不写代码**，把四套流程现在的每一道工序列出来：

- 它属于主流程骨架，还是细则 10.1 九个接入点里的哪一个；
- 四种格式各自有没有：**●** 用同一个共用模块、**◐** 自己另写一套、**—** 没有；
- 代码在哪；
- 哪些测试走到了它（跑全量测试时按测试记下执行到的代码行，统计每道工序被哪些测试文件走到）；
- 来历：代码注释里写明的反馈编号、maple 的决定，以及这道工序第一次出现的日期和 PR。

一共 **97 道**：骨架 16 道，规则 81 道。PDF「转成 Word」跟 Word 一路，不单列；PDF「原位替换」和扩展格式走的是同一个 `TextTranslationService`，按细则 10.3 在 5.4 接入，这里不列。

## 二、一张图看哪里不一样齐

![图 1](images/unified-core-step-inventory-2026-12-02/fig1_not_aligned.png)

图里只画「至少两种格式都有、但四种没有接齐」的 33 道（2026-12-02 拉齐七道后重画，原来 37 道）。只有一种格式才有的（Word 的页码统一、CAD 的缩字）和四种各写各的（取文字、写回）按设计就是专有，不画。

## 三、搬家前要知道的差异

这些是现状，不是结论。哪条要拉齐、哪条写明「只给某格式」，在 5.2 到 5.5 搬对应格式时逐条定；涉及译文质量的，按细则总则先用尺子量。

1. **相同内容只翻一次，范围不一样（S4）。** Word、Excel 是整个任务去重（跨文件），PPT 和扩展格式只在一个文件里去重，CAD 只在一张图纸里去重。统一核心的「翻译单元」要选一个范围。
2. **整句译文存不存记忆库（R9.1）。** 只有 Word、Excel 把整句最终译文存进记忆库。PPT、扩展格式、CAD 只自动存短词和统一用词，整句不存，下次翻同一份文件还要再花一次调用。（**已拉齐** 2026-12-02，PR #423：扩展格式、CAD 都补上了，尺子量过不变差，默认开。）
3. **分批和失败处理是两套（S9、S10、R5.1）。** Word 走 `word_batching`，其余三种走 `engine_dispatcher`。拆半、重发、截断、超时的规则大体相同，但写了两遍。2b「带编号返回」要改的正是这一层，两套都得改。
4. **规则没过的交给模型复查，Word 另有一套（R5.2 到 R5.4、R5.14）。** Excel、扩展格式、CAD 用 `translation_review.review_and_repair`；Word 用恢复池（`word_recovery_pool`）里的语义仲裁，规则检查也用宽一档的口径。
5. **复查时带前后文只有 Word（R3.2）。** 反馈 #28 加的「前后各 3 条原文」只接在 Word 恢复池上，Excel、扩展格式、CAD 的复查看不到前后文。3a 上下文包会补上。（**扩展格式、CAD 已拉齐** 2026-12-02，PR #423；**Excel 由 3a 补上** 2026-12-03，PR #429，跟内部开关 context_pack。）
6. **翻不翻的判断有三套（R1.1、R1.2）。** Word、Excel 用 `should_translate`；CAD 自己写了一套；PPT 和扩展格式只看「有没有字母」，单独一段的型号代码、标准号照样送去翻（网址、邮箱、行内代码会先遮住，不会被改坏）。（**扩展格式已拉齐** 2026-12-02，PR #423：单独一段的型号代码、标准号不再送翻；CAD 仍是自己那一套。）
7. **关键信息核对（证件号、日期、人名）CAD 没有（R5.12）。**（**已拉齐** 2026-12-02，PR #423。）
8. **反复出现的词先定统一译法，扩展格式没接（R7.1）。** Word、Excel、CAD 都有。（**已拉齐** 2026-12-02，PR #423。）
9. **残留修复阶梯只有 Word、Excel（R6.2）；** 扩展格式只做确定性修复，CAD 只在写完后数一下。（**已拉齐** 2026-12-02，PR #423。）
10. **写完后体检成品只有 Word、CAD（R5.15）。** Excel、扩展格式不查输出文件里还有没有原文。（**已拉齐** 2026-12-02，PR #423：查拿到了译文的原文在成品里还在不在。）
11. **继续上次翻译 PPT 和扩展格式没有（S16）；** Word、Excel、CAD 三套做法各不相同。
12. **超长段落按句子切块只有 Word（R2.6）。** 其余格式一格太长时靠「回答截断就拆批」兜着。
13. **只有 Word 有的全文级工序（R7.2 到 R7.4、R6.8）：** 短句用词统一、标题和页眉页脚用词复查、页码统一、表格一格行数对齐。细则 10.1 说统一核心后通用的要给所有格式，这几道搬家时逐条看哪些能通用。

## 四、测试覆盖

按 `pytest --cov-context=test` 跑全量测试（4,780 条通过），逐道看工序的代码行有没有被执行到。97 道里绝大多数都有测试走到。下面几道的关键分支一次都没被执行过，这次先补了测试（`tests/test_step_inventory_gaps.py`，7 条，不改代码），把现在的行为钉住：

| 工序 | 以前没走到的 | 补的测试钉住什么 |
|---|---|---|
| R1.13 CAD 不送的文字 | 标注测量值「<>」、超长文字两个分支 | 这两类不送翻译、各记进哪个计数；带自己文字的标注照常翻 |
| R5.11 Word 未采用设定译法 | Word 主流程里的落账整段 | 找回片段所在整段、标需复核、进复核清单、不进记忆库；已保留原文的不重复记 |
| R6.5 繁体目标 | 带原文语言回报的接口那一支 | 两种接口返回的简体字都改成繁体，语言回报不变；简体目标不动 |
| R7.5 标题写法归一 | Word、Excel 里真正改写的分支 | 离群的「Troisième section」改成「Section 3」，报告各记一条 |
| R9.1 / R9.6 / R9.4 Word 存记忆库 | 自动识别原文语言时的存库整段 | 按模型回报的语言存进对应语言对、存的是改写后的最终译文；夹杂多种语言的、复查后才采用的不存 |

还有两类只能部分走到，没有补：Excel 真调行高（R8.4）要真 Excel，云端和 CI 都没有，按验证分流归 L3，等 5.2 搬 Excel 时进交接单；四种「写回」（S12、R8.x）各格式已有大量测试，搬家时靠「新旧流程输出逐字节相同」兜底（细则 10.3）。

## 五、给 5.1 的几点建议

- **登记表的字段直接照这张表：** 编号、名字、接入点、适用条件、来历、默认开关、测试。「适用条件」按标签写，不写文件类型的名字（细则 10.6，2026-12-02 晚修订；这张表里四种格式那四列是现状，不是登记表的字段）。逐条的归类见第七节。97 道里规则 81 道，加上上面 13 条差异要定的取舍，就是 5.1 到 5.5 的搬家清单。
- **先搬已经四种都用共用模块的（●●●●）：** 文档说明、记忆库整段套用、词条随批附带、一条都没翻到判失败、带意见改稿、写最后一版标复核、繁体修正。它们不改行为，最适合先证明骨架能跑。
- **两套实现的（S9、S10、R5.1 到 R5.4）在 2b 时先合成一套，** 否则 5.3 搬 Word 时要同时动两套。
- **每搬一组，跑一次「新旧流程输出逐字节比对」，** 再对照这张表把那一行标成「已搬」。

## 六、完整清单

### 主流程（骨架，不是规则）

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| S1 | 检查模型配置、建引擎、按「翻译参数」取速率和重试 | ● | ● | ● | ● | core/surface_rate.py resolve_surface_rate | `test_phase5_word_contracts`、`test_excel_resume` 等 69 个 | 首次 2026-10-14 #102 |
| S2 | 取文字（各格式自己的读取） | ◐ | ◐ | ◐ | ◐ | word_document.extract_word_segments / task_runner._collect_texts / host.extract / cad_translation.extract_cad_text_units | `test_cad_translation`、`test_cad_frame_fit` 等 60 个 | 按设计各格式专有（10.3：只留取文字和写回）；首次 2026-05-13 |
| S3 | 旧格式先转换（.doc / .xls / .ppt / DWG→DXF） | ◐ | ◐ | ◐ | ◐ | _prepare_word_source_for_translation / xls_converter / ppt_converter / SubprocessCadConverter | `test_ppt_converter`、`test_pptx_legacy` 等 6 个 | 首次 2026-06-01 |
| S4 | 相同内容只翻一次（去重范围） | ● | ● | ◐ | ◐ | Word/Excel：整个任务去重；扩展格式：每个文件；CAD：每张图纸 | `test_adapter_runner`、`test_pptx_legacy` 等 32 个 | 范围不一样：Word/Excel 跨文件，PPT/CAD 只在一个文件内（maple 定：只翻一次、处处相同）；首次 2026-05-04 |
| S5 | 原文语言自动识别 | ● | ● | ● | ◐ | language_preflight（Word/Excel 每个文件、扩展每个文件）；CAD 按字形判断，拿不准的翻译时让模型回报语种 | `test_auto_source_unknown`、`test_excel_resume` 等 18 个 | 首次 2026-07-24 |
| S6 | 通读文档写「文档说明」 | ● | ● | ● | ● | core/document_profile.py request_document_profile | `test_auto_source_unknown`、`test_audit_task_runner_fixes` 等 12 个 | 「自动识别场景」；首次 2026-10-12 |
| S7 | 记忆库整段套用 | ● | ● | ● | ● | core/term_session.py TaskTermSession.resolve（PPT/CAD 经 DocumentTermMemory.open） | `test_adapter_runner`、`test_pptx_legacy` 等 51 个 | 首次 2026-10-13 #67 |
| S8 | 术语表整段套用 | — | — | — | ◐ | cad_translation.translate_file glossary_hits | `test_cad_translation`、`test_cad_review` 等 18 个 | 只有 CAD 有术语表文件；首次 2026-10-09 |
| S9 | 分批送模型翻译 | ◐ | ● | ● | ● | Word：word_batching.translate_word_texts；其余：engine_dispatcher.translate_texts（扩展、CAD 经 TextTranslationService） | `test_adapter_runner`、`test_engine_dispatcher` 等 39 个 | Word 一套、其余一套；首次 2026-05-13 |
| S10 | 请求失败处理：临时故障重发、拆半重试、截断拆小、超时拆一次、限流降并发 | ◐ | ● | ● | ● | word_batching._translate_units_with_fallback / engine_dispatcher._translate_batch_with_fallback | `test_engine_dispatcher`、`test_adapter_runner` 等 39 个 | 两套实现，规则大体相同；首次 2026-05-13 |
| S11 | 一条都没翻到就判失败，不写原文副本 | ● | ● | ● | ● | core/nothing_translated.py | `test_adapter_runner`、`test_pptx_legacy` 等 28 个 | 首次 2026-11-26 #312 |
| S12 | 写回文件（各格式自己的写法） | ◐ | ◐ | ◐ | ◐ | write_bilingual_docx / write_bilingual_file / host.write / cad_translation._write_bilingual | `test_word_document`、`test_word_revisions` 等 51 个 | 按设计各格式专有；首次 2026-05-13 |
| S13 | 写入文件属性（XL_Translator 元数据） | ● | ● | ● | ● | core/output_metadata.py | `test_pdf_inplace`、`test_pdf_image_translation` 等 57 个 | 首次 2026-10-26 |
| S14 | 需复核清单 / 质量报告 | ◐ | ◐ | ◐ | ◐ | word_quality_report / Excel 结果合同 issues / 需复核清单.txt / CAD 译文对照表 | `test_word_document`、`test_adapter_runner` 等 7 个 | 四种格式四种报告；首次 2026-05-13 |
| S15 | 停止时已拿到的译文照常写出、记进度 | ● | ● | ● | ● | 各执行器 _record_unfinished_after_stop / ledger skip_reason=stopped | `test_audit_word_stop_write`、`test_excel_stop_partial_output` 等 5 个 | 首次 2026-10-11 |
| S16 | 继续上次翻译（只补没译的） | ◐ | ◐ | — | ◐ | Word：word_coverage 补译计划；Excel：excel_coverage；CAD：断点文件 checkpoint | `test_excel_resume`、`test_word_coverage` 等 29 个 | PPT/扩展格式没有续译；首次 2026-06-09 |

### ① 取文字后：翻不翻

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R1.1 | 空、纯数字符号、型号代码、标准号、网址邮箱路径、没有实词的公式变量不翻 | ● | ● | ● | ◐ | translation_filter.should_translate；CAD 另写 _select_candidates / _has_translatable_content | `test_word_document`、`test_word_revisions` 等 83 个 | 扩展格式各适配器原来只判「有没有字母」，单独的型号、标准号照样送去翻；反馈 #28（公式变量）、FB-20261013-UVW95F（丢了空格的英文）、标准号整列标黄；已拉齐 2026-12-02（PR #423，内部开关 align_skip_literals）；首次 2026-05-04 |
| R1.2 | 已是目标语言的不翻 | ● | ● | — | ◐ | should_translate + drop_file_texts_ruled_out_after_preflight；CAD classify_text_language | `test_auto_source_unknown`、`test_word_already_target_language` 等 9 个 | #283；首次 2026-11-01 #284 |
| R1.3 | 目标繁体、原文没有简体字的不送 | ● | ● | — | — | translation_filter.should_translate | `test_zh_hant` | 首次 2026-10-31 #264 |
| R1.4 | 夹杂多种语言的内容分出来单独翻、不用记忆库 | ● | ● | ● | — | core/mixed_language.py split_mixed_language_sources | `test_excel_resume`、`test_pptx_legacy` 等 46 个 | 扩展格式只在「仅译文」时分流；首次 2026-05-31 |
| R1.5 | 页眉页脚走专用通道（只补缺的那截） | ◐ | — | — | — | word_task_runner._split_header_channel_lines / _resolve_header_footer_lines | `test_header_footer_runner_glue`、`test_phase5_word_contracts` 等 24 个 | 合同页眉里签过的译名不重写；首次 2026-08-15 |
| R1.6 | 前置内容（封面、目录、前言）可选不翻 | ◐ | — | ◐ | — | word_document.find_word_front_matter_boundary；文本适配器锁定 front_matter | `test_word_defect_fixes`、`test_word_coverage` 等 7 个 | 首次 2026-08-06 |
| R1.7 | 自动目录、行内内容控件不翻，报一句提示 | ◐ | — | — | — | word_document.detect_hidden_word_content | `test_word_defect_fixes`、`test_word_resume` 等 24 个 | 首次 2026-08-07 |
| R1.8 | 未接受的修订按设置翻或跳过 | ◐ | — | — | — | core/word_revisions.py（revision_mode） | `test_word_revisions`、`test_word_document` 等 40 个 | 首次 2026-11-01 #285 |
| R1.9 | 「公式显示值回填」关着时公式格不翻 | — | ◐ | — | — | task_runner._collect_texts formula_display_value_backfill | `test_excel_stop_partial_output`、`test_auto_source_unknown` 等 19 个 | 审计 高-12；首次 2026-05-04 |
| R1.10 | 文本框始终翻、批注按开关翻 | ◐ | ◐ | — | — | Excel：xlsx_embedded_text.collect_embedded_units；Word：extract_word_story_segments（文本框、脚注尾注） | `test_xlsx_embedded_text`、`test_excel_resume` 等 29 个 | 首次 2026-10-13 #55 |
| R1.11 | 演讲者备注按开关翻 | — | — | ◐ | — | adapters/pptx translate_notes | `test_pptx_legacy`、`test_pptx_adapter` | 首次 2026-10-18 #161 |
| R1.12 | 锁定的图层和图块、隐藏图层、没用到的图块、属性标签不翻 | — | — | — | ◐ | cad_translation.extract_cad_text_units lock_reason | `test_cad_new_features`、`test_cad_translation` 等 19 个 | 首次 2026-10-12 #39 |
| R1.13 | 标注里的测量值「<>」、超长文字不翻 | — | — | — | ◐ | cad_translation._select_candidates | **本次补** `test_step_inventory_gaps`（以前没走到） | 首次 2026-10-09 |
| R1.14 | 适配器标为锁定的内容原样写回（代码块、HTML、链接定义、表格分隔行） | — | — | ◐ | — | adapter_runner._plan（locked）；adapters/text | `test_adapter_runner`、`test_pptx_legacy` 等 9 个 | 首次 2026-08-13 |
| R1.15 | 补译时认出哪些已有译文、拿不准的请模型仲裁 | ● | ● | — | — | core/coverage_arbitration.py；_arbitrate_coverage_pairs / _arbitrate_excel_coverage_pairs | `test_excel_resume`、`test_word_resume` 等 8 个 | 首次 2026-08-13 |

### ② 送模型前后：遮和还

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R2.1 | 段内格式（加粗、链接等）用 <gN> 标记发出、收回 | ● | ● | ● | — | core/word_inline_marks.py InlineMarkEngine | `test_pptx_legacy`、`test_word_inline_marks` 等 6 个 | 反馈 #19（长段切块也带标记）；首次 2026-10-13 #70 |
| R2.2 | 标记没回齐的（记忆库套用、另一路翻的、修复改过的）让模型只补标记 | ● | ● | ● | — | word_inline_marks.place_marks | `test_word_inline_marks`、`test_pptx_legacy` 等 5 个 | 首次 2026-10-13 #70 |
| R2.3 | 受保护片段（行内代码、链接地址、字幕标签）换成 ⟦n⟧ 再换回 | — | — | ◐ | — | adapter_runner.mask_protected / unmask_protected | `test_pptx_legacy`、`test_adapter_runner` 等 9 个 | 首次 2026-10-14 #115 |
| R2.4 | 段落里的公式句子打标记、写回时补公式位置 | ◐ | — | — | — | word_document._flag_formula_sentences；_place_missing_inline_marks formula_flags | `test_word_inline_marks` | 首次 2026-10-24 #223 |
| R2.5 | 多行文字的格式控制码保留，分段格式文字逐段翻 | — | — | — | ◐ | cad_translation._mtext_runs / _safe_translation / _replace_unit_runs | `test_cad_tables_and_version`、`test_cad_translation` 等 18 个 | 首次 2026-10-09 |
| R2.6 | 超长段落按句子切块分别翻，再拼回 | ◐ | — | — | — | word_batching._split_long_word_text / _join_translated_parts | `test_word_batching`、`test_word_cell_line_realign` 等 16 个 | Excel 和扩展格式没有，超长靠截断后拆批；首次 2026-05-13 |
| R2.7 | 双语图纸里此前写入的译文先恢复成原文再翻 | — | — | — | ◐ | cad_translation restore_previous_run | `test_cad_translation`、`test_cad_review` 等 18 个 | 首次 2026-10-12 #39 |

### ③ 上下文从哪来

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R3.1 | 文档说明随批附带 | ● | ● | ● | ● | document_profile.append_profile | `test_adapter_runner`、`test_pptx_legacy` 等 25 个 | 首次 2026-10-12 |
| R3.2 | 复查时带前后各 3 条原文 | ◐ | ◐ | ● | ● | core/review_context.py contexts_by_file（Word 恢复池）；neighbour_contexts（扩展格式、CAD 复查）；ContextPack.review_contexts（Excel 复查，3a） | `test_audit_word_stop_write`、`test_word_cell_line_realign` 等 20 个 | 反馈 #28（单独一格「pi」说不准）；已拉齐 2026-12-02（PR #423，内部开关 align_review_context）；Excel 2026-12-03（PR #429，内部开关 context_pack）；首次 2026-11-27 #338 |
| R3.3 | 通读时带相邻短文字（同一行的标签） | — | — | — | ◐ | cad_task_runner 通读 neighbor_rows / short_text_rows | `test_document_profile`、`test_concurrent_model_calls` 等 3 个 | 首次 2026-10-12 |
| R3.4 | 位置说明（章节路径、单元格、第几行）只进报告，不给模型 | ◐ | ◐ | ◐ | ◐ | segment_locations / unit.context | `test_phase5_word_contracts`、`test_audit_word_stop_write` 等 23 个 | 现在翻译时模型看不到位置；3a 要用；首次 2026-05-13 |

### ④ 附加要求

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R4.1 | 内置翻译规则 + 用户「补充要求」+ 目标语言说明 | ● | ● | ● | ● | engine_dispatcher.get_system_prompt | `test_adapter_runner`、`test_pptx_legacy` 等 17 个 | 首次 2026-05-04 |
| R4.2 | 扩展类型可改自己的内置规则 | — | — | ◐ | — | engine_dispatcher.core_prompt_for（extensions.<id>.prompt） | `test_adapter_runner`、`test_pptx_legacy` 等 28 个 | 首次 2026-10-14 #120 |
| R4.3 | Word 段落批次规则 / 重试规则（不许合并、摘要，保留数字规格） | ◐ | — | — | — | word_task_runner._build_word_batch_prompt / _build_word_retry_prompt | `test_audit_word_stop_write`、`test_phase5_word_contracts` 等 19 个 | 首次 2026-05-13 |
| R4.4 | 受保护标记 ⟦n⟧ 要原样保留的说明 | — | — | ◐ | — | adapter_runner._PROTECT_HINT | `test_adapter_runner`、`test_pptx_legacy` 等 9 个 | 首次 2026-10-14 #115 |
| R4.5 | 段内格式标记的摆放要求 | ● | ● | ● | — | word_inline_marks（InlineMarkEngine 的提示） | `test_word_inline_marks`、`test_pptx_legacy` 等 6 个 | 首次 2026-10-13 #70 |
| R4.6 | 本批出现的记忆库词条、统一译法随批附上 | ● | ● | ● | ● | core/term_engine.py TermAwareEngine（term_session.wrap） | `test_term_memory_paths`、`test_document_terms` 等 12 个 | 首次 2026-10-13 #67 |
| R4.7 | 表格一格要逐行对应的要求（重译时） | ◐ | — | — | — | word_task_runner._build_cell_lines_retry_prompt | `test_word_cell_line_realign` | 首次 2026-10-27 #237 |
| R4.8 | 夹杂多种语言内容的处理要求 | ● | ● | ● | — | core/mixed_language.py | `test_translation_only_mixed`、`test_run_log_plain_language` 等 7 个 | 首次 2026-05-31 |

### ⑤ 逐条检查

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R5.1 | 返回条数或格式不对：整批作废、拆半重发 | ◐ | ● | ● | ● | word_batching._validate_batch_integrity / engine_dispatcher._validate_batch_integrity | `test_adapter_runner`、`test_engine_dispatcher` 等 36 个 | 2b 要改成只补缺的；首次 2026-05-13 |
| R5.2 | 规则检查：空、和原文相同、该是中文却没中文、数字缺失、紧挨重复的词、只留了非中文片段、残留中文日期单位 | ◐ | ● | ● | ● | translation_filter.validate_translation（Word 恢复池用宽一档的 word_recovery 口径） | `test_translation_review`、`test_date_unit_rules` 等 50 个 | 重复词：法文合同 2026-12-01；首次 2026-05-14 |
| R5.3 | 规则没过的交给模型复查：意思一致就采用 | ◐ | ● | ● | ● | translation_review.review_and_repair（Excel/扩展/CAD）；word_recovery_pool 语义仲裁（Word） | `test_translation_review`、`test_adapter_runner` 等 7 个 | maple 2026-10-31：规则只放行，不过的交模型；首次 2026-10-31 #258 |
| R5.4 | 和原文一样、但原文本来就不是要翻的语言：直接放行 | ◐ | ● | ● | ● | engine_dispatcher._harmless_echo；Word 用 already_in_target_language | `test_translation_review`、`test_adapter_runner` 等 7 个 | 首次 2026-10-31 #258 |
| R5.5 | 中日写法相同的汉字原样返回算对 | ● | ● | — | — | translation_filter.is_same_han_spelling_in_chinese | `test_excel_resume`、`test_word_cell_line_realign` 等 32 个 | 首次 2026-11-01 #286 |
| R5.6 | 模型报原文已是目标语言：不重试、不标复核 | ◐ | ◐ | — | ◐ | Word already_in_target_language；Excel _already_in_target_language；CAD language_translator | `test_auto_source_unknown`、`test_excel_resume` 等 8 个 | 首次 2026-10-11 |
| R5.7 | 目标是拼音文字、译文却冒出汉字：退回重试 | ◐ | — | — | — | word_task_runner._translation_in_unexpected_cjk | `test_audit_word_stop_write`、`test_phase5_word_contracts` 等 14 个 | 首次 2026-10-11 |
| R5.8 | 模型原样还回要翻的原文：算没拿到译文、需复核 | ◐ | ◐ | ◐ | ◐ | Word 恢复池；Excel 未译标记；adapter_runner._echoes_source；CAD _same_as_source | `test_adapter_runner`、`test_pptx_legacy` 等 9 个 | 首次 2026-10-14 #127 |
| R5.9 | 数字要对上（2.5 与 2,5 算同一个数）、不能有乱码 | ● | ● | ● | ● | translation_review.number_problem；CAD 额外 cad_rule_problem + _valid_translation；CAD 只有数字对不上的照写、标需复核并列出两边的数（2026-12-24） | `test_cad_translation`、`test_cad_frame_fit` 等 18 个 | 反馈 #23；首次 2026-10-31 #258 |
| R5.10 | 受保护片段没原样回来：保留原文、需复核 | — | — | ◐ | — | adapter_runner._process_file REASON_PROTECTED | `test_adapter_runner` | 首次 2026-10-14 #115 |
| R5.11 | 「始终采用」的词条没采用：重译 2 次，仍不采用标需复核 | ● | ● | ● | ● | term_engine / term_session.not_applied_texts；Word _mark_terms_not_applied | `term_session` 自身有测；Word 落账这段 **本次补** `test_step_inventory_gaps` | 首次 2026-10-13 #67 |
| R5.12 | 关键信息核对（证件号、日期、人名）：对不上只标需复核 | ● | ● | ● | ● | core/key_info_check.py check_key_info | `test_adapter_runner`、`test_pptx_legacy` 等 44 个 | CAD 原来没有；已拉齐 2026-12-02（PR #423，内部开关 align_cad_key_info）；首次 2026-10-18 #172 |
| R5.13 | 残留原文体检（分级） | ● | ● | ● | ◐ | residual_pipeline.run_residual_pass；CAD 写完后另扫一遍 scan_residual（只计数） | `test_excel_resume`、`test_adapter_runner` 等 53 个 | 首次 2026-08-14 |
| R5.14 | 没过关的单条再单独重发（Word 恢复池严格重试 N 轮；其余逐条重发） | ◐ | ● | ● | ● | word_recovery_pool._WordRecoveryPool；Excel 用 item_retries 逐条重发 | `test_pdf_inplace`、`test_adapter_runner` 等 12 个 | 首次 2026-05-15 |
| R5.15 | 写完后体检成品：还有没有未译原文 | ◐ | ● | ● | ◐ | word_quality_report._append_post_write_coverage_issues；Excel、扩展格式 core/post_write_check.py；CAD verify_roundtrip / 实体数 / 乱码字符 | `test_word_document`、`test_word_already_target_language` 等 4 个 | Excel 和扩展格式原来没有；已拉齐 2026-12-02（PR #423，内部开关 align_post_write_check）；首次 2026-06-25 |
| R5.16 | 适配器自己报的需复核（写回时放不下等） | — | — | ◐ | — | adapter_runner._adapter_review（OutputFile.review_items） | `test_adapter_runner`、`test_pptx_legacy` 等 9 个 | 首次 2026-10-18 #158 |

### ⑥ 修复

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R6.1 | 残留的序号前缀确定性改好（不调模型） | ● | ● | ● | — | residual_pipeline.run_residual_pass fixes | `test_excel_resume`、`test_adapter_runner` 等 53 个 | 首次 2026-08-14 |
| R6.2 | 残留修复阶梯：带着残留片段再请模型补译 | ● | ● | ● | ● | core/residual_repair.py repair_unit（_repair_residuals）；扩展格式、CAD 经 core/aligned_quality_steps.py repair_residuals | `test_residual_repair`、`test_repair_ladder_guardrails` 等 6 个 | 已拉齐 2026-12-02（PR #423，内部开关 align_residual_repair）；首次 2026-08-14 |
| R6.3 | 带着复查意见改稿（不是重抽一次） | ● | ● | ● | ● | translation_review.retranslation_hint | `test_word_echo_review`、`test_word_review_revision` 等 5 个 | 复查意见带进改稿 12-01（#393 #395 #402）；首次 2026-10-31 #258 |
| R6.4 | 改稿几轮仍没过：写入最后一版、标需复核、意见进报告 | ● | ● | ● | ● | review_drafts / draft_translations | `test_translation_review`、`test_excel_rule_review` 等 3 个 | maple 2026-12-01：往往只差一个词；首次 2026-12-01 #395 |
| R6.5 | 目标繁体：模型返回里的简体字改成繁体 | ● | ● | ● | ● | engines/base_engine._wrap_traditional_fix | `test_zh_hant`；带语言回报的那条 **本次补** `test_step_inventory_gaps` | 首次 2026-10-31 #264 |
| R6.6 | 模型把原文重复返回一遍：折叠掉 | ● | ● | ● | — | mixed_language.collapse_echoed_repeat | `test_translation_only_mixed`、`test_adapter_runner_marks` 等 6 个 | 首次 2026-10-13 #97 |
| R6.7 | 仅译文时「已有双语」的整体再翻一遍 | ● | ● | ● | — | Word kept_bilingual；Excel _translate_kept_bilingual；adapter _translate_mixed | `test_translation_only_bilingual`、`test_translation_only_mixed` | FB-20261013-UVW95F；首次 2026-10-13 #87 |
| R6.8 | 表格一格行数对不上：单独重译逐行对应；意思一致的整格写译文 | ◐ | — | — | — | word_task_runner._realign_cell_lines | `test_word_cell_line_realign`、`test_word_resume` 等 22 个 | #237；首次 2026-10-27 #237 |
| R6.9 | ~~图纸仅译文：要缩到默认比例以下才放得下的短标签，按可用宽度折成字数请模型改短一次~~ **已移除（2026-12-15，maple 决定）** | — | — | — | — | 已整体删除（原 `rules_drawing.shorten_to_fit` / `fit_shorten` / `cad_fit_budget` / 开关 `cad_shorten_to_fit`） | 已删 | 2026-12-15 maple 决定移除：翻译准确第一，任何格式都不许为排版牺牲译文（不让模型改短/改写译文），放不下只缩字号，最小字号仍放不下就允许重叠并列「重叠需复核」 |
| R6.10 | 图纸：译文明显不是目标语言的（中译法成了英文、整句还是中文），带着「必须译成目标语言」重译一次；还不是就照旧写回、列「译文不是目标语言」需复核 | — | — | — | ◐ | core/translation_core/rules_drawing.check_target_language；判断 core/cad_layout_units.wrong_target_language | `test_cad_layout_units` | 内部开关 cad_target_language_check（默认开，11.4.0 转正）；CAD 排版方案 2026-12-14 第 8.1 节（图 C 的图签译成英文）；首次 2026-12-14 |
| R5.17 单位 | 程序说译文丢了工程单位时，请模型看是不是真丢：单位还在（「5mm」紧挨着写、译文语言自己的写法）的不重译、不标；真丢的照旧重译（图纸只标）；没问成的照旧由程序检查 | ◐ | ◐ | ◐ | ◐ | core/translation_core/kept_units.py；Word、Excel、按文件、PDF 页在 rules_qa，图纸在 rules_drawing.deterministic_qa | `test_kept_units` | 「5mm」译对了却被标需复核；首次 2027-01-02 |
| R6.14 | 带「万」「亿」的数请模型核对大小：对的不标；不对的带着正确数值重译再核对，仍然不对才标需复核；没问成的照旧由程序检查 | ◐ | ◐ | ◐ | ◐ | core/translation_core/amounts.py；Word、Excel、按文件、PDF 页在 R5.17（rules_qa）里做，图纸是 rules_drawing.check_amounts | `test_scaled_amounts` | 「4.8 万元 → 4,800」以前不提醒，「12.6 万元 → 126,000」以前误标；首次 2027-01-02 |

### ⑦ 全文级的处理

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R7.1 | 反复出现的词先定统一译法 | ● | ● | ● | ● | document_terms（add_document_terms / make_term_picker） | `test_excel_resume`、`test_audit_word_stop_write` 等 27 个 | 扩展格式原来没接；已拉齐 2026-12-02（PR #423，内部开关 align_document_terms）；首次 2026-10-14 #103 |
| R7.2 | 同一句短文字（标题、表头）在不同段落译法不一：统一后重译 | ◐ | — | — | — | word_task_runner._unify_short_text_terms | `test_word_resume`、`test_phase5_word_contracts` 等 23 个 | 首次 2026-10-27 #237 |
| R7.3 | 标题、页眉页脚里含同一个词的几句：请模型复查译法是否一致 | ◐ | — | — | — | word_task_runner._review_title_terms（改动把关 _title_review_change_ok） | `test_word_title_terms`、`test_phase5_word_contracts` 等 22 个 | 首次 2026-10-28 #240 |
| R7.4 | 页眉页脚里只差页码的几行：按第一页写法统一 | ◐ | — | — | — | word_task_runner._numbered_header_footer_fills | `test_word_resume`、`test_word_numbered_footers` 等 22 个 | 首次 2026-10-27 #238 |
| R7.5 | 标题写法全篇按多数派归一 | ● | ● | — | — | _normalize_heading_style（Word/Excel 各包一层） | 判断本身 `test_residual_classifier`；Word、Excel 改写这段 **本次补** `test_step_inventory_gaps` | 首次 2026-10-11 |
| R7.6 | 自动编号的格式文字（「第 %1 条」）翻一次 | ◐ | — | — | — | word_task_runner._numbering_templates | `test_phase5_word_contracts`、`test_audit_word_stop_write` 等 21 个 | 保留 Word 自动编号 #396；首次 2026-12-01 #396 |

### ⑧ 写回前的适配

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R8.1 | 双语对照 / 仅译文两种版式 | ◐ | ◐ | ◐ | ◐ | 各格式写回 | `test_text_adapter`、`test_subtitle_adapter`、`test_word_document`、`test_bilingual_writer`、`test_cad_bilingual_list` | 首次 2026-09-14 |
| R8.2 | 需复核的位置在文件里涂底色 | ◐ | ◐ | — | — | Word review_marks / mark_colors；Excel excel_review_marks | `test_excel_resume`、`test_xlsx_embedded_text` 等 21 个 | PPT/CAD 只在清单、对照表里；首次 2026-05-31 |
| R8.3 | 保留 Word 自动编号（1–4 级） | ◐ | — | — | — | word_numbering / keep_numbering | `test_word_numbering`、`test_word_revisions` 等 35 个 | PR #396；首次 2026-12-01 #396 |
| R8.4 | 行高自动调整 / 保持行高缩小字号 | — | ◐ | — | — | task_runner._run_autofit_phase / lock_row_height | `test_phase4_excel_contracts` 等（真 Excel 调行高只有 Windows/Mac 带 Office 才跑，云端走不到，约一半） | 首次 2026-10-11 |
| R8.5 | 文本框放不下：加高或缩小 | — | ◐ | — | — | core/text_box_fit.py | `test_xlsx_embedded_text`、`test_word_bilingual_format` 等 8 个 | 首次 2026-10-13 #55 |
| R8.6 | 保留原文副本分表、浮动图片锚点固定、超 32767 字截断报告 | — | ◐ | — | — | bilingual_writer.write_bilingual_file | `test_xlsx_patcher`、`test_xlsx_patcher_defects`、`test_phase4_excel_contracts` | 首次 2026-05-04 |
| R8.7 | 放不下时扩框、缩字（写回偏好、间距） | — | — | ◐ | — | core/pptx_fit.py layout_mode | `test_pptx_fit`、`test_pptx_legacy` 等 6 个 | 首次 2026-10-18 #159 |
| R8.8 | 压到邻近文字或伸出图框时缩字宽字高、列表重排、表格格子同步、折两行、同列统一字高 | — | — | — | ◐ | cad_layout / cad_list_layout / fit_table_cells | `test_cad_frame_fit`、`test_cad_review` 等 175 个 | 反馈 #26 等；首次 2026-10-12 |
| R8.9 | 兼容字体缺的字符换同义写法；双语时译前译后一样的不重复写 | — | — | — | ◐ | cad_writeback.shx_safe；_same_as_source | `test_cad_new_features`、`test_cad_bilingual_list` 等 9 个 | 首次 2026-10-12 #39 |
| R8.10 | 输出文件名翻译 | ● | ● | — | ● | core/output_name_translation.py | `test_output_name_translation`、`test_auto_source_unknown` 等 6 个 | 首次 2026-09-23 |
| R8.11 | 工作表名称翻译 | — | ● | — | — | output_name_translation.translate_names（kind=工作表名称） | `test_auto_source_unknown`、`test_excel_resume` 等 23 个 | 首次 2026-09-23 |

### ⑨ 进不进记忆库

| 编号 | 工序 | Word | Excel | PPT·扩展 | CAD | 代码在哪 | 覆盖它的测试 | 来历 |
|---|---|:-:|:-:|:-:|:-:|---|---|---|
| R9.1 | 整句译文写进记忆库（在所有改写之后存最终译文） | ● | ● | ● | ● | _store_final_translations_in_tm；扩展格式、CAD 经 core/aligned_quality_steps.py store_final_sentences | `test_task_runner_tm_write` 等；Word 自动识别语言那条路 **本次补** `test_step_inventory_gaps` | PPT/扩展格式和 CAD 原来不存整句译文，只自动存短词和统一用词；已拉齐 2026-12-02（PR #423，内部开关 align_store_sentences）；首次 2026-10-11 |
| R9.2 | 还带残留的配对在入库口拦下 | ● | ● | ● | ● | core/tm_hygiene.py sanitize_tm_pairs | `test_excel_resume`、`test_audit_word_stop_write` 等 37 个 | 已拉齐 2026-12-02（PR #423，内部开关 align_store_sentences）；首次 2026-08-14 |
| R9.3 | 复查后采用、写最后一版、关键信息对不上、未采用词条的：不存 | ● | ● | ● | ● | no_tm_sources / review_accepted / review_drafts | `test_excel_rule_review`、`test_word_review_revision`、`test_adapter_runner` | 首次 2026-10-13 #67 |
| R9.4 | 夹杂多种语言的不存 | ● | ● | ● | — | mixed_texts 不进写库 | Word **本次补** `test_step_inventory_gaps`；Excel、扩展格式只间接走到 | 首次 2026-05-31 |
| R9.5 | 「自动识别场景」下短词的本次译法存成带备注的新词条 | ● | ● | ● | ● | term_session.auto_save_short_words | `test_phase4_excel_contracts`、`test_phase5_word_contracts` 等 42 个 | 首次 2026-10-13 #67 |
| R9.6 | 按模型报的原文语言决定存进哪个语言对 | ◐ | ◐ | ◐ | ◐ | term_pair_for_text（Word/Excel）/ DocumentTermMemory._pair_resolver | `test_term_memory_paths`、`test_adapter_runner`；Word **本次补** `test_step_inventory_gaps` | 首次 2026-10-13 #67 |

## 七、81 道规则按「它依赖什么」粗分（细则 10.6、10.7）

2026-12-02 晚加的。判据：只要有翻译单元（文字、标签、块、约束）就能做的，是核心的规则；要打开文件结构才能做的，留在格式插件里。这是按上面的清单逐条看的粗分，5.1 到 5.5 搬到哪一条时再逐条定。

| 类别 | 道数 | 去向 | 编号 |
|---|---:|---|---|
| 只看文字本身 | 42 | 核心的登记表，条件不带标签，所有格式通用 | R1.1–R1.4、R1.15；R2.6；R3.1、R3.2；R4.1、R4.3、R4.6、R4.8；R5.1–R5.9、R5.11–R5.14；R6.1–R6.7；R7.1、R7.2、R7.5；R8.10；R9.1–R9.6 |
| 看标签和约束 | 19 | 核心的登记表，条件按标签或约束写；格式贴了标签、声明了约束就生效 | R1.5、R1.6、R1.14；R2.1–R2.3；R3.3、R3.4；R4.2、R4.4、R4.5、R4.7；R5.10、R5.15、R5.16；R6.8；R7.3、R7.4；R8.11 |
| 要动文件结构 | 20 | 留在格式插件的取文字、写回里，清单里照样留户口 | R1.7–R1.13；R2.4、R2.5、R2.7；R7.6；R8.1–R8.9 |

几条说明：

- 「只看文字本身」里现在只有一两种格式才有的（R2.6 超长段落切块、R5.7 译文冒出汉字、R7.2 短句用词统一、R1.2 已是目标语言不翻等），搬进核心后可以给所有格式；每开一种，照规矩先放在开关后面，用尺子量。
- 「看标签和约束」里现在写在 Word 流程里的（R1.5、R4.7、R6.8、R7.3、R7.4），要先把它依赖的东西改成标签或约束（页眉页脚、表格格子、行数要对上），再登记。
- R5.15 写完后体检、S16 继续上次翻译，靠的是格式插件「读上一次的成品」这项可选能力（细则 10.7）。

---

「覆盖它的测试」按执行到这道工序代码行最多的测试文件列前两个；「只走到 N%」表示这道工序的代码行只有一部分被测试执行到。「首次」是这道工序的关键代码第一次出现在仓库里的日期和 PR。清单、覆盖统计和图的生成脚本放在项目共享文件夹 `unified-core-step-inventory/`。
