# PDF 各路线页数：batch-9b-reflow-on（240 分钟超时部分结果）

模型 gpt-6-luna；每份最多 10 页；段落重排组件已装；开关：`pdf_check_rotated_mixed=1 pdf_scan_mixed_page=1`；run `49479927255`。

> **部分结果说明**：GitHub Actions 作业达到 240 分钟超时上限被取消，未生成自动汇总；本报告由结果分支 `quality-bench-results/49479927255` 中已推送的 11 份逐份 manifest 与作业日志重建。
> 已完成并对比（11 份，共 41 页）：readme-paper, lecture-math, lecture-code, arxiv-attention, bench-zh-a1, bench-zh-c1, bench-zh-l1, bench-fr-a1, bench-fr-c1, bench-en-c1, rtcm-depliant。
> 失败（2 份）：`arxiv-resnet`（单份 3600 秒 `TimeoutExpired` 超时）、`icao-9303-p3`（下载 `HTTP 404`）。
> 未跑完（2 份，因 240 分钟作业超时取消）：rtcm-bee, rtcm-outils。
> 速度说明：多份样本单份耗时达 800–2600 秒（含 `arxiv-resnet` 3600 秒超时），240 分钟作业上限已不够跑完全量 `pdf-routes`。

| 样本 | 方向 | 页数 | 段落重排 | 经 Word（用上了） | 试了 Word 没用上→原位替换 | 原位替换（图纸、大页） | 整页图像 | 原样保留/空白 | 用时（秒） |
|---|---|---|---|---|---|---|---|---|---|
| readme-paper | en-zh | 2 | 1 | 0 | 1 | 0 | 0 | 0 | 1066.4 |
| lecture-math | en-zh | 6 | 5 | 0 | 1 | 0 | 0 | 0 | 1334.0 |
| lecture-code | en-zh | 5 | 0 | 0 | 1 | 4 | 0 | 0 | 2033.7 |
| arxiv-attention | en-zh | 10 | 9 | 0 | 1 | 0 | 0 | 0 | 2593.4 |
| arxiv-resnet | en-zh | 出错：TimeoutExpired: Command '['/opt/hostedtoolcache/Python/3.11.18/x64/bin/python',  | | | | | | | 3600.1 |
| icao-9303-p3 | en-zh | 出错：HTTPError: HTTP Error 404: Not Found | | | | | | | 0.3 |
| bench-zh-a1 | zh-en | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 551.5 |
| bench-zh-c1 | zh-en | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 264.9 |
| bench-zh-l1 | zh-en | 6 | 3 | 3 | 0 | 0 | 0 | 0 | 1303.4 |
| bench-fr-a1 | fr-zh | 2 | 1 | 0 | 0 | 1 | 0 | 0 | 253.8 |
| bench-fr-c1 | fr-zh | 2 | 1 | 0 | 0 | 1 | 0 | 0 | 683.9 |
| bench-en-c1 | en-zh | 2 | 2 | 0 | 0 | 0 | 0 | 0 | 265.1 |
| rtcm-depliant | fr-zh | 2 | 0 | 0 | 0 | 2 | 0 | 0 | 318.0 |
| rtcm-bee | fr-zh | 未跑（240 分钟超时） | — | — | — | — | — | — | — |
| rtcm-outils | fr-zh | 未跑（240 分钟超时） | — | — | — | — | — | — | — |
| **合计（已完成 11 份）** | | 41 | 24（59%） | 5（12%） | 4（10%） | 8（20%） | 0（0%） | 0（0%） | — |

## 每页为什么

- readme-paper 第 1 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留；1 段需复核（见运行日志）
- readme-paper 第 2 页（word_tried）：段落重排没通过检查（列表被并成了一段）；转回后一页变成了几页，改用原位替换
- lecture-math 第 1 页（babeldoc）：原位替换没通过检查（有段落没有翻译、公式里的横线和字错开了）；段落重排也没通过检查（有段落没有翻译），用了问题最少的段落重排结果
- lecture-math 第 2 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- lecture-math 第 3 页（word_tried）：原位替换没通过检查（有段落没有翻译）；段落重排也没通过检查（有段落没有翻译），用了问题最少的原位替换
- lecture-math 第 4 页（babeldoc）：段落重排没通过检查（数字和原文对不上、有段落没有翻译）；经 Word 重新排版没通过检查（数字和原文对不上、文字叠在一起、有段落没有翻译、边框和细线没了）；原位替换也没通过检查（有段落没有翻译），用了问题最少的段落重排结果
- lecture-math 第 5 页（babeldoc）：原位替换没通过检查（有段落没有翻译、公式里的横线和字错开了）；段落重排也没通过检查（有段落没有翻译），用了问题最少的段落重排结果
- lecture-math 第 6 页（babeldoc）：段落重排没通过检查（有段落没有翻译）；经 Word 重新排版没通过检查（数字和原文对不上、文字叠在一起、有段落没有翻译、边框和细线没了）；原位替换也没通过检查（有段落没有翻译），用了问题最少的段落重排结果
- lecture-code 第 5 页（word_tried）：原位替换没通过检查（字缩得太小）；段落重排也没通过检查（数字和原文对不上），用了问题最少的原位替换
- arxiv-attention 第 1 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留；1 段需复核（见运行日志）
- arxiv-attention 第 2 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- arxiv-attention 第 3 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- arxiv-attention 第 4 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留；1 段需复核（见运行日志）
- arxiv-attention 第 5 页（babeldoc）：段落重排没通过检查（公式里的横线和字错开了、字缩得太小）；经 Word 重新排版没通过检查（文字叠在一起、上下标被排成了正文大小）；原位替换也没通过检查（有段落没有翻译、公式里的横线和字错开了），用了问题最少的段落重排结果
- arxiv-attention 第 6 页（babeldoc）：段落重排没通过检查（有段落没有翻译）；经 Word 重新排版没通过检查（文字叠在一起）；原位替换也没通过检查（有段落没有翻译），用了问题最少的段落重排结果
- arxiv-attention 第 7 页（babeldoc）：段落重排没通过检查（数字和原文对不上）；经 Word 重新排版没通过检查（数字和原文对不上、文字叠在一起）；原位替换也没通过检查（数字和原文对不上、有段落没有翻译），用了问题最少的段落重排结果
- arxiv-attention 第 8 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- arxiv-attention 第 9 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- arxiv-attention 第 10 页（word_tried）：段落重排没通过检查（列表被并成了一段）；经 Word 重新排版没通过检查（数字和原文对不上），改用原位替换
- bench-zh-a1 第 1 页（word）：段落重排没通过检查（数字和原文对不上、字缩得太小）；经 Word 重新排版没通过检查（数字和原文对不上）；原位替换也没通过检查（数字和原文对不上、字缩得太小），用了问题最少的经 Word 重新排版结果
- bench-zh-a1 第 2 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-zh-c1 第 1 页（word）：段落重排没通过检查（字缩得太小），改经 Word 重新排版
- bench-zh-c1 第 2 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-zh-l1 第 1 页（word）：段落重排没通过检查（数字和原文对不上、字缩得太小）；经 Word 重新排版没通过检查（数字和原文对不上）；原位替换也没通过检查（数字和原文对不上、字缩得太小），用了问题最少的经 Word 重新排版结果
- bench-zh-l1 第 2 页（word）：段落重排没通过检查（数字和原文对不上、字缩得太小）；经 Word 重新排版没通过检查（数字和原文对不上）；原位替换也没通过检查（数字和原文对不上、字缩得太小），用了问题最少的经 Word 重新排版结果
- bench-zh-l1 第 3 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-zh-l1 第 4 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-zh-l1 第 5 页（word）：段落重排没通过检查（数字和原文对不上、字缩得太小）；经 Word 重新排版没通过检查（数字和原文对不上）；原位替换也没通过检查（数字和原文对不上、字缩得太小），用了问题最少的经 Word 重新排版结果
- bench-zh-l1 第 6 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-fr-a1 第 1 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-fr-c1 第 1 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-en-c1 第 1 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
- bench-en-c1 第 2 页（babeldoc）：这一页在原 PDF 上重新排版（段落重排组件），公式、图和表格线原样保留
