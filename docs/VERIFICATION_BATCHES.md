# 攒批验证（maple 2026-12-03）

> **现行文档** · 管：攒批验证的流程、待批测的开关名单、每批的记录 · 对应代码：`core/internal_switches.py`、`tests/quality_bench/`

贵的验证（质量尺子的合并判定、测速、打包、Mac 交接单）不再每个 PR 各做一遍，攒成一批统一做「这批之前 vs 这批之后」。
每个 PR 只跑便宜、快的检查，过了就合并。规则摘要在 `AGENTS.md` 的「Per-PR checks and batched verification」，这里是做法和账本。

## 一、每个 PR 必跑（云端，十几分钟内）

1. PR 检查（`pr-checks.yml`）全绿：ruff、pytest、界面类型检查、界面文字检查（改了界面才跑）、Windows 文件名、真模型小样。
2. 至少一个和这次改动直接相关的动态测试（AGENTS.md 硬规则 2）。
3. 代码审查。
4. 不碰译文的改动（提速、重构、界面、日志）：假模型下改前改后输出文件逐字节相同，写进 PR。

都过了就合并（合并规则不变：产品决定仍先问 maple）。

## 二、会改译文的改动

- 新做法放在内部开关后面（`core/internal_switches.py`），**默认关**，照样合并。main 的默认译文始终是量过的。
- 合并的同一个 PR 里，在下面「三、等批测的开关」加一行：开关名、PR、一句话说改了什么、预期在哪组题上变好。
- 调参实验（选档位、定数值、开关值得不值得做）照旧由作者线程自己跑，只看调试那一半（`--half dev`），用 `small=1` 或自己的排队组，不占尺子主排队位。
- 合并前的正式判定（验收那一半，`--half holdout`）不再由作者线程做，挪到批测。

**没法放到开关后面的**（共用提示词措辞、统一核心主流程这类）：每批最多带一个。批测时用 `app_ref` 比这批之前的 main 提交和之后的提交，而不是比开关。

## 三、等批测的开关

| 开关 | PR | 改了什么 | 预期 |
|---|---|---|---|
| `pdf_reflow_core`（**默认开**：第 4 批通过，2026-12-07） | #523（PDF 文字页接进统一核心） | PDF「按页自动选择」里段落重排（BabelDOC）的页：BabelDOC 先只取段，段落走和 PPT、文本同一条「按文件」的统一核心（我的规则、记忆库整句复用、统一用词、前后文复查、残留修复、排印规则、关键信息核对、存记忆库都生效），再拿定稿排版；没过逐页检查的页不再重排第二次，直接转 Word | Linux 尺子量不到（段落重排组件装不上），批测用 `quality-bench.yml` 的 macOS 任务（`command=readme` 或 `pdf-routes`）开、关各一遍：分数不变差，段落重排通过检查的页数不明显变少，用时多出的只是多读一遍版面。改成默认开时同一个 PR 改设置「翻译流程」表的 PDF 文字页说明 |
| `untranslated_source_words`（默认关；第 4 批退回，修后重新排队） | #558；第 4 批退回后修 | 译成中文时，原文没有中文、译文里却照抄着原文的小写法文 / 英文词典词（「06 décembre」「Deux cent quatre mille dirham」）算没过自动检查，交模型复查（复查可以保留）。大写开头的名字、贴着数字的、网址邮箱里的不算 | 尺子法译中、英译中样本不变差；照抄原文单词的漏译变少，模型复查请求略多。误判（该保留的外文被改掉）看复查后译文。**第 4 批退回（12-07）**：开着时 fr-h1@zh 段落 2「招标方为 Régie des eaux」里机构名的 eaux 被判照抄（6 遍 4 遍复查后采用），en-a1@zh、fr-r1@zh 各一段首次翻译无效。改成：括号引号里的原文注释不算，一串外文里有大写词（名字）的除非小写词典词 ≥4 个才算；用第 4 批三份开着的结果回放，旧判定误报 3 处、新判定 0 处。下一批请再带上，重点看这三段不再出复核。**12-07 又加两条**（原位替换整句拆词 PR）：全大写的一串里原文词典词 ≥4 个、带虚词的也算照抄（「UNE GRANDE PARTIE DE SE COURS」）；PDF 逐页检查（`core/pdf_babeldoc_check.py`）译成中日韩文时，译文同一行里夹着 3 个以上没翻的原文虚词（「UNE 大 部分 DE SE 课程 EST」，`core/pdf_leftover_words.py`）算「有段落没有翻译」 |
| `pdf_inplace_underline_clear`（默认关） | 报价单 12-07 下划线 PR | PDF 原位替换：原文一行下面贴着下划线（长短和这行差不多、在字框下半截）时，这一行译文往上挪到墨迹底离线留 0.5 磅，最多挪字高的三分之一；线不动，不改译文和字号。以前中文按行框正中放、基线下移，方块字压在线上 | 尺子 PDF 样本：译文逐字节相同，只有带下划线的行位置变；没有新的和上一行重叠（`writeback.json` 的 `overflow_written` 不变多）。`tests/test_pdf_inplace_underline.py` 钉住开关前后 |
| `pdf_inplace_range_words`（默认关） | RTCM 翻译示例 12-07 PR | PDF 原位替换：数字或编号中间夹着要译的连接短词（法文 à / au / et / ou，英文 to / or 等，按原文语言）的行送去翻译。以前「20 à 25%」「CL08. à CL11.」没有三个字母以上的词，整行当代号原样留下，中文译文里留着「à」 | 尺子 PDF 样本：这类行译成「20 至 25%」「CL08. 至 CL11.」，数字编号不变（关键信息核对不报）；纯代号、编号（「DN50」「R+1」）照旧不译。`tests/test_pdf_inplace_short_lines.py` 钉住开关前后 |
| `pdf_inplace_question_heading`（默认关） | RTCM 翻译示例 12-07 PR | PDF 原位替换：上下两行大写标题、下一行以问号结尾（「QUI FAIT / QUOI ?」）并成一条送去翻译。以前各翻各的：「由谁负责 / 什么？」断得别扭，「COMMENT S'APPLIQUE / LE RTCM ?」译成「如何实施 / RTCM是什么？」意思错了 | 尺子 PDF 样本：折行的大写问句标题整句译、读得通，没有新的写不下（`writeback.json` 的 `overflow_written`）；不是问句的大写标签照旧各是各的。`tests/test_pdf_inplace_short_lines.py` 钉住 |
| `pdf_reflow_url_gaps`（默认关） | RTCM 翻译示例 12-07 PR | PDF 段落重排（BabelDOC）译成中日韩文时，交给它的段落里网址、邮箱和旁边外文之间的空格换成半角宽的空白（U+2002）。以前原文分几行的网址被并成一段，排版时 BabelDOC 丢掉普通空格，封面三个网址连成「…G7Ywww.ademe.frwww.supertaqa.ma」。不改译文文字 | 尺子 PDF 段落重排页（macOS 任务 `command=readme`）：网址之间有空白、不连成一串，段落重排通过检查的页数不变少；中文和网址之间的留白不变。`tests/test_pdf_inplace_short_lines.py` 钉住 |
| `pdf_layout_inplace_first`（默认关） | 版式页先原位替换 12-07 PR | PDF「按页自动选择」译成中日韩文时，正文行占页面不到 12% 的文字页（幻灯片、宣传页、封面，`PageKind.layout`）先原位替换：过了检查就用；没过再只拿这几页段落重排，过了用它；两份都没过比毛病轻重，一样轻用原位替换（`core/pdf_layout_first.py`）。论文、报告和译成拉丁文字时照旧先段落重排 | `pdf-routes` 的 RTCM 法文样本（rtcm-depliant/bee/outils）幻灯片页字体、位置更像原文，检查不过的页不变多；论文样本（arxiv-*、lecture-*）各页走法和译文不变。12-07 实验见 `tests/quality_bench/results/pdf-routes/` 的 cmp-now / cmp-inplace |
| `pdf_inplace_spread_join`（默认关） | 原位替换整句拆词 12-07 PR | PDF 原位替换：两端对齐、PDF 里一个词一截存的行接回整行。比这行两头和别的整行对不对齐改用实际位置（不先取整）；窄栏里词距拉到三四个字高、整栏都是一个词一截的行也接。以前 rtcm-bee 第 2 页大写段落第一行拆成一个词一条翻（「UNE 大 部分 DE SE 课程 EST 插座」），第 4 页窄栏同样拆开 | **要和 `pdf_layout_inplace_first`、`untranslated_source_words` 一起开**：`pdf-routes` 的 RTCM 样本（rtcm-bee/outils）这类段落整句译、不再一词一译；ICAO、论文样本（arxiv-*、fb28）读出的行不变（本机比对：fb28 讲义 5290 行、RFQ、说明书都一行没变，ICAO 只有第 97 页一行代码接成整行）。`tests/test_pdf_spread_words.py` 钉住 |
| `pdf_inplace_column_edge`（默认关） | 原位替换段落排到页边 12-07 PR | PDF 原位替换：排满一栏（至少两行右边对齐）的段落，单栏页上译文最多排到原文右边，多出来的往下换行（`core/pdf_vector/writeback.py` `_column_end_along`）。以前单栏页只受整页墨迹框限制，幻灯片右上角的日期把框撑宽，rtcm-bee 第 2 页一段译文写到页边。只改摆放，不改译文 | 和 `pdf_inplace_spread_join` 一起开：RTCM 幻灯片段落不再越过原文右边；`writeback.json` 写入数、跳过数、`overflow_written` 不变多。本机用固定译文比 7 份样本 27 页：只有 RTCM 5 页摆放变了，写入/跳过/写不下都一样；论文、说明书、RFQ 一页没变 |

攒够 3 到 5 个，或第一个进来满 24 小时，就开一批。发版前不管攒了几个都要清空。

## 四、批测怎么做（批测线程）

尺子主排队位只有一个，所以批测由协调者指定的**一个固定的批测线程**负责，作者线程不自己触发批测。

1. **定这批**：把「三」里的开关挪到「五、批测记录」新的一节，记下 main 的提交号。
2. **同时跑两组**（`quality-bench.yml`，`command=e0`，label 以 `batch-` 开头的各自排队，可以同时跑）：
   - `label=batch-<批号>-off`，`switches` 把这批开关全写成 `=0`；
   - `label=batch-<批号>-on`，`switches` 把这批开关全写成 `=1`。
   - 两组必须同一时段跑：中转站的模型有时一整段时间不稳（12-03 遇到过），不同时段的结果不能比。
   - 带了没法放开关后面的改动时，`off` 组用 `app_ref=<这批之前的 main 提交>`。
   - **裁判和基础清洗用 terra（maple 2026-12-07，不用 sol）**：`gpt-6.1-terra`，翻译仍是 gpt-6-luna。换裁判后分数和此前各批不能直接比，新基线从第 5 批起算；多跑几遍没问题，只要不用 sol。
3. **判定**：`compare batch-<批号>-off batch-<批号>-on --half holdout`，标准照细则 1.3（「没变差」「变好了」）。
4. **没变差**：开一个 PR 把这批开关全改成默认开，记录里写报告路径，合并。
5. **变差了**：
   1. 先同一时段再跑一次 off / on。第二次没变差 → 算模型波动，照第 4 步开。
   2. 两次都变差 → 逐个找：每组只关掉其中一个开关、其余全开（N 个开关就 N 组，label `batch-<批号>-minus-<开关>`，可以同时跑），和 `off` 组比。关掉某一个就不再变差的，就是它。
   3. 找到的开关继续关着，交回原线程修，其余照第 4 步开。不用撤代码，也不用对提交做二分。
   4. 是没法放开关的那个改动出的问题：用 `app_ref` 比它前后两个提交确认，确认后撤回它的 PR（revert），交回原线程。
6. **清理**：开关默认开过一个正式版之后，把开关和旧路径删掉（开关越积越多也是维护成本）。

## 四之一、批测线程操作手册（交接用，2026-12-07）

接手批测的线程先读本文件「二」到「四」、`AGENTS.md` §2（合并做法）和「八」里最近两批的记录。下面是实际怎么做。

**1. 什么时候开批**：「三」里攒够 3 个，或第一个登记满 24 小时。作者线程合并后会发消息来登记；没收到也要自己看「三」。

**2. 触发尺子**（云端拿不到 Actions 产物，结果都推到分支 `quality-bench-results/<run_id>`）：

```bash
R=repos/OA-Creation/XL_Translator/actions/workflows/quality-bench.yml/dispatches
D="A C D D2 E L R formats pdf"   # = 33 份全量；docs 留空只有 Word/Excel 24 份
S="开关甲=0 开关乙=0"            # on 组全写 =1
gh api -X POST $R -f ref=main -f inputs[command]=e0 -f inputs[label]=batch-<n>-off -f "inputs[docs]=$D" -f "inputs[switches]=$S"
# on 组同时触发（label 以 batch- 开头的各自排队，可以同时跑）
```

- PDF 段落重排（BabelDOC）相关开关，Linux e0 量不到，另加：
  - `command=pdf-routes`，`label=batch-<n>-reflow-off/on`，`switches` 同上（Linux 装段落重排组件，公开样本 49 页，看各路线页数）；
  - `command=readme`，`docs=paper.pdf`，`switches=TRANSLATOR_SWITCH_<开关大写>=0/1`（macOS，论文样本，看成品 PDF 和结果分支 readme 目录里的任务报告）。
    readme 全部共用一个排队组，**一次只能排一个**：连点两个，前一个排队中的会被顶掉（cancelled）。前一个完了再点下一个，开关各跑两遍。
- e0 一遍约 45–50 分钟；pdf-routes 约 45–65 分钟；readme 约 20 分钟。

**2b. 用 terra，不用 sol（maple 2026-12-07）**：尺子的盲评裁判和应用里的「基础清洗」都是 `gpt-6.1-terra`（`RELAY_TERRA_API_KEY`），翻译是 gpt-6-luna，不用假模型。轮数不用减，按原规则多跑几遍。换裁判后分数不能和此前各批比，新基线从第 5 批起算，比较一律用同一批同时段的 off / on。不要在批测里加 sol 的步骤；cache-probe、q4、review-ask 这类单独实验才会用到 sol，用之前先告诉 maple 用量。

**3. 比对**：两组都完了，把两个结果分支里的 `tests/quality_bench/results` 取到自己的分支（从 main 新起），提交、推送，再**在这个分支上**触发：

```bash
for n in 1 2 3; do gh api -X POST $R -f ref=<自己的分支> -f inputs[command]=compare -f inputs[label]=batch-<n>-cmp-$n \
  -f inputs[old]=batch-<n>-off-$n -f inputs[new]=batch-<n>-on-$n -f inputs[half]=holdout -f "inputs[extra_args]=--ranges batch-<n>-off"; done
```

compare 的 `label` 也要以 `batch-` 开头，否则占尺子主排队位。报告在结果分支 `tests/quality_bench/results/reports/batch-<n>-off-N__batch-<n>-on-N__holdout.md`，取回同一分支。

**4. 判定**（细则 1.3）：每对报告末尾「合计」一行的结论。三对都是「没变差」或「变好了」→ 开。
- 波动范围来自 off 组三遍之间的差（`--ranges batch-<n>-off`）。经验值：检查点 3–7、术语 1–2、盲评 9–13、需复核 1。
- **盲评噪声最大**：同一配置三遍之间就能差 13，单独一对盲评略出范围、检查点和需复核都正常时，多半是波动，按「四」第 5 步同时段复测一次（label `batch-<n>b-off/on`）。
- **需复核**最灵敏（范围常只有 1）：多出来的条目要打开 `runs/*.json` 里 `jobs[...].review_items` 看是哪句，和开关有没有关系。
- 先想清楚每个开关在尺子上**能不能**改译文（只在有「我的规则」时起作用的、只在 BabelDOC 里起作用的、只改字号的，在 Linux e0 上改不了译文），能改的那个才是变差的嫌疑。
- e0 有样本失败（中转站「模型服务持续提示繁忙」）时 run 报 failure、不自动出波动范围：先 `command=e0-judge label=batch-<n>-off`，再 compare，只比完整的那几遍。

**5. 打开开关的 PR**：`core/internal_switches.py` 的 `_DEFAULTS` 改 `True` 并改注释；按默认关写的旧测试改成「设 `=0` 走旧路、默认走新路」（`grep -rn 开关名 tests`）；「三」里删掉这几行、在「八」加一节记录（main 提交、运行号、三对数字、结论）；`docs/TRANSLATION_UPGRADE_DESIGN_2026-12-02.md` 13.1 表里把它挪到「再晚一个版本」。
本地跑相关测试和 `ruff check config.py settings.py api cli core engines translator_adapter adapters scripts tests`（PR 检查会跑，删了引用别忘了删 import）、`scripts/check_docs.py`。
开 PR（正文开头两行署名照项目规则），然后 `gh api -X PUT repos/OA-Creation/XL_Translator/pulls/<n>/ccr/auto_merge -f merge_method=squash` 进合并队列，必过检查「CI passed」。合并后回复 maple 一句结果。

**6. 没过的开关**：留关，「三」里那行注明原因，`message_thread` 把证据（运行号、结果分支路径、哪句/哪页）交回作者线程。修好后作者线程会回来登记，下一批带上。

**7. PDF 表格类开关**（`pdf_inplace_*`）：尺子 run 的 json 里没有 `writeback.json` 指标。要看时在本地用假模型跑尺子的两份 PDF 表格样本（`zh-d1-pdf`、`fr-d1-pdf`），开关各一遍，读应用数据目录里每页的 `writeback.json` 的 `metrics`（`rows_total`、`written`、`overflow_written`、`column_uniform`）；需要真译文长度时把 `tests/quality_bench/fake_model.fake_translation` 换成从 on 组 run 的 `units` 查真译文。

## 五、测速、打包、Mac

- **测速**：每个提速 PR 只写清「为什么会快」，加逐字节相同（细则 0.6 的四条照旧）。具体数字每批量一次：`startup-bench.yml`（macOS、Windows）加合成大文件计时，这批之前和之后交替跑，各至少 5 次（单次超过 1 分钟的至少 3 次），看中位数、最快、最慢和百分比。确认变慢（两轮中位数都慢于改前最慢一次）→ 按上面第 5 步找出是哪个，关开关或撤回。
- **打包**（`build-distributions.yml` 手动、不签名）：每批跑一次；碰到打包、依赖、启动路径的改动单独跑（见「六」）。
- **Mac（maple 的电脑，L3）**：交接单照 AGENTS.md 攒满 5 项再交，平时不叫。发版前整批做一次。在那台 Mac 上手动跑的验证和测速一律用 `mac-ci-turn <命令>` 排队（占 1 个名额、排在等待的作业前面，跑完自动让出；`--wait 600` 十分钟轮不到就放弃；测速要整机独占用 `mac-ci-turn --alone <命令>`），不要再用「没有 Runner.Worker 进程才开跑」来判断。CI 作业放不放到那台 Mac 由本仓库里从 Lantern 复制来的选路决定（mac-route.yml + mac-health.yml），见 AGENTS.md「maple's Mac as a runner」。
- **真机测速注意**（maple 的经验）：接电源（电池会降速、暂停后台任务）；不合盖、不锁屏（合盖会休眠，防休眠挡不住；锁屏打断界面测试）；测的时候机器不跑别的编译；每轮先看有没有明显异常（比如首次加载远超平时），异常那遍作废重跑；前后版本交替跑，多跑几遍看中位数。

## 六、仍然单独验证、不进批的改动

这些一旦出错会影响所有格式或用户数据，混在批里分不清，也没法简单关掉：

| 类别 | 例子 | 为什么 | 单独验什么 |
|---|---|---|---|
| 存储格式、旧数据迁移 | `settings.json`、`keys.json`、`tm.db`、任务历史的结构，`settings_migrations.py` | 坏了伤用户数据，发出去收不回 | 旧数据读写测试，按 AGENTS.md 旧数据规则 |
| 发版、更新、签名、打包、依赖 | `release.yml`、`build-distributions.yml`、更新器、sidecar 打包、锁文件 | 坏了用户装不上或更新不了 | 运行器上打一次不签名测试包 |
| 全局调度和请求层 | 并发和限流（`core/api_scheduler.py`）、批量翻译函数（`engines/base_engine.py`）、传输和流式、统一核心主流程 | 所有格式都走它，常常没法放开关后面 | 自己跑一次尺子（同一时段对照） |
| 提示词缓存统一优化 | 所有提示词的拼装顺序 | 影响所有译文和花费；11.0.0 前必须做完 | 尺子加账本对比（命中率、token） |
| 尺子本身 | `tests/quality_bench` 的样本、打分、裁判 | 改尺子和用尺子量不能同一批，分不清谁变了 | 改完先在 main 上重跑基线，再开下一批 |

## 七、发版前（不攒）

最后一次全量尺子（E7 总评，三遍，对 10.5.5）、全部平台打包、Mac 交接单清空，「三」里不能有等批测的开关。

## 八、批测记录

（每批一节：批号、日期、main 提交、开关列表、off / on 的运行号、判定报告、结果。）

### 第 1 批（2026-12-04，main e4c9148）

开关：`context_column_strict`（#456）、`full_review_retry`（#461）、`pdf_reflow_glued_words`（#463）。

| 开关 | PR | 改了什么 | 预期 |
|---|---|---|---|
| `context_column_strict` | #456 | 上下文包只在整批都在同一列时说「本批所在的列」，否则逐条说（旁边小表的「合」不再被说成「备注」列） | D 组 zh-d1-08/09（合/分）偶发 Conforme/Phase 变少；其余不变 |
| `full_review_retry` | #461 | 全文审校一个窗口没审成（读超时、服务端出错、答案读不出）隔 5 秒、15 秒各再问一次；关着时照旧直接放弃这个窗口 | 中转站忙的时段少丢审校窗口（12-03 一份 zh-x2 有 7 个窗口读超时没审）→ 用词一致、指代题变好；中转站不忙时和关着一样。用时最多多几分钟 |
| `pdf_reflow_glued_words` | #463 | 段落重排（BabelDOC）的提示词多一句：PDF 读出的字可能少了词间空格（`3.2days`、`at3.0`），按分开的词翻；`days` 这类单位词和 `Fig. 1` 这类图表号照常翻，只有单位符号原样 | 尺子跑在 Linux、没有段落重排组件，只能看到「没变化」；真正的判定用 macOS 上的 README 样本（`quality-bench.yml` 的 `readme`，`switches` 不生效，需在 run.py 环境里开）：12-03 开着跑一遍，「出现在at3.0 days」「3.2days」「Fig. 1」都变成了「3.0天」「图 1」，数字检查照过 |

- 尺子：`e0`，样本 = Word/Excel 全部 + `formats` + `pdf`（33 份，435 个检查点），同一时段跑。
  `batch-1-off`（run 47232720661）开关全 `=0`，`batch-1-on`（run 47232724258）开关全 `=1`。
- 三遍合计检查点：off 402 / 407 / 412，on 410 / 407 / 407；术语一致 off 85 / 85 / 88，on 87 / 86 / 90；需复核 off 25 / 24 / 25，on 25 / 26 / 24。
- 判定（`compare batch-1-off-N batch-1-on-N --half holdout --ranges batch-1-off`，N = 1、2、3）：第 1 对「变好了」（盲评 +7），第 2 对「没变差」，第 3 对「变差了」（盲评 -24，检查点、术语没差）。
- 按第 5 步同一时段复测（main 87c85c1，`batch-1b-off` / `batch-1b-on` / `batch-1b-minus-ccs` / `batch-1b-minus-frr`，各 e0 三遍）：
  off → on 三对「没变差」「变好了」「变好了」（检查点 +1 / +3 / +8，盲评 -1 / +14 / -3）；三遍检查点 off 406 / 407 / 402，on 409 / 412 / 409。
  各关一个的两组和 off 比也都是「没变差」或「变好了」，找不出拖后腿的开关。第一次第 3 对的 -24 算模型波动
  （同一配置三遍之间盲评就差过 13）。报告：`tests/quality_bench/results/reports/batch-1*`。
- `pdf_reflow_glued_words` 只在段落重排（BabelDOC）里生效，Linux 尺子上量不到；靠作者线程 12-03 在 macOS 上的 README 样本验证。
- 结果：三个开关改成默认开（本 PR）。

### 第 2 批（2026-12-05，main 5af4a423）

开关：`office_charts`（#524、#531）、`full_review_by_file`（#521）、`skip_target_language`（#525）、`dedup_across_files`（#527）、
`resume_ledger`（#529、#532、#535）、`word_heading_sentence_rule`。

| 开关 | PR | 改了什么 | 预期 |
|---|---|---|---|
| `office_charts` | #524（Excel 图表）、#531（Word 图表和 SmartArt）、#538 #539（补漏） | Excel、Word 里图表的标题、坐标轴标题、系列名、类别名和 SmartArt 的文字也翻了（以前不翻也不提示）；取字写回和 PPT 同一份。Excel 图表里链接到格子的系列名、类别名照格子写完的译文写 | 尺子里没有图表样本：批测只确认其余不变（所有样本译文逐字节相同或在波动内）。图表本身由 `tests/test_xlsx_charts.py`、`tests/test_word_charts.py` 钉住 |
| `full_review_by_file` | #521（全文审校接 PPT、文本、字幕） | 全文审校（R7.7）登记进「按文件」的走法：PPT、文本、字幕和装的扩展格式翻完、修复做完后也按窗口（同一张幻灯片、同一节）通读一遍，只改窗口里看得出的问题，改动过了把关才采用；记忆库命中的、夹杂多种语言的只读，需复核的不进窗口。任务详情「全文审校改动」一节照 Excel、Word 列出。`full_review` 关着时它也不起作用 | `formats` 组（PPT、文本、字幕）不变差，指代、前后用词一致的检查点可能变好；请求约多 1/3（和 Excel、Word 开审校时相当）。其余格式不受影响 |
| `skip_target_language` | #525（跳过已是目标语言的内容） | 「按文件」的走法（PPT、文本、字幕、扩展）登记 R1.2：已经是目标语言的段落原样写回、不发给模型（中译英 PPT 里本来就是英文的那几页）。判断和 Excel、Word、CAD 同一套：像原文的一定翻，`translation_coverage` 认作译文、`text_language` 又找到目标语言证据的才跳过，拿不准的照常翻；原文语言自动识别、目标中文时只有汉字的照常翻 | `formats` 组不变差；样本里夹着的目标语言段落不再被模型改写（检查点里原样保留的那几条应不变或变好），请求略少 |
| `dedup_across_files` | #527（一批文件里同一句只翻一次） | 「按文件」的走法（PPT、文本、字幕、扩展）一个任务里，前面文件模型翻好、各道检查都过了的句子，后面的文件直接沿用（不再问模型，全文审校只读）；带段内格式的连标记一起沿用。需复核的、复查后才采用的、最后一版的不沿用。暂停、进度、逐个写出不变 | 尺子样本一份一个任务，看不到差别，只确认 `formats` 组不变；真正的好处在多文件任务：合成 6 集字幕式文本（60 句片头片尾重复）请求 24→9、送翻句数 480→180，重复句译法不一 60→0 |
| `resume_ledger` | #529 记账、#532 扫描和弹窗、#535 接 Excel 和 Word | PPT、文本、字幕、扩展和 Excel、Word 把模型每批的回答和每个文件的定稿记进任务过程文件夹；「继续上次翻译」时定稿直接用，付过钱的回答按原来的先后交回、照常过全部检查，没记过的才问模型。目标语言、源语言、提示词、我的规则任一变了不沿用；固定术语变了的句子不沿用定稿。Excel、Word 上次的输出没写出来（软件中途退出、额度用完）时扫描也认得出；开着时 Excel 额度用完不再先把没过检查的译文存进记忆库。不开时不记不读 | 尺子不走续译，开了也只多写一份记录，确认 `formats` 组不变即可；真正要看的是「额度用完后接着翻」和一口气翻完的结果一致（`tests/test_resume_ledger.py` 已用假模型对过逐字节相同） |

- 尺子：`e0`，33 份样本，同一时段跑。`batch-2-off`（run 47543530611）开关全 `=0`，`batch-2-on`（run 47543533529）开关全 `=1`。
- 判定（`compare batch-2-off-N batch-2-on-N --half holdout --ranges batch-2-off`）：「变差了」「变差了」「没变差」。
  检查点 -1 / -2 / -4、盲评 -5 / -4 / +10 都在波动内（4、16）；变差的是需复核 +3 / +3 / +2（波动 1）：
  三遍 off 23 / 24 / 24，on 26 / 27 / 26，多出来的都在 Word 样本（zh-a1「机组的轴线偏差不应大于 0.1 mm/m。」漏译，
  zh-c2「首次翻译未获得有效译文」）。报告 `tests/quality_bench/results/reports/batch-2-off-*`。
- 六个开关里只有 `word_heading_sentence_rule` 管 Word，于是在 Word/Excel 样本（`A C E R`）上同一时段跑三组（main 683842df）：
  `batch-2b-off`（全关）、`batch-2b-whs`（只开 `word_heading_sentence_rule`）、`batch-2b-rest`（其余五个全开）。
  中转站在这段时间持续繁忙，三组的第 2 遍各有几份样本没跑完，只拿完整的第 1、3 遍比（`--ranges batch-2b-off`）：
  - 其余五个：「没变差」「变好了」（检查点 -1 / +0，盲评 +1 / +11，需复核 +0 / +0）。
  - 只开 `word_heading_sentence_rule`：「变好了」「变差了」（第 3 遍需复核 1→4，又是 zh-a1 那句漏译，加一条首次未获译文）。
    这句漏译只在开着它的几遍里出现过（第 2 批 on、2b-whs），全关和其余五个的六遍都没有。
  报告 `tests/quality_bench/results/reports/batch-2b-*`。
- 一起开以后发现一处配合问题，本 PR 顺手修了：`dedup_across_files` 沿用前面文件译文的句子没记进续译记录，
  额度用完后扫描把那份文件算成「翻了一半」（接着翻的结果本来就对，只是弹窗里的数不对）。
- `office_charts` 尺子里没有图表样本；真 Word、真 Excel（含瀑布图、双语）由 maple 的 Mac 12-05 验过（main 4cb1d821）。
- 结果：五个开关改成默认开（本 PR）；`word_heading_sentence_rule` 留关，证据交回作者线程，修好后进下一批。

### 第 3 批（2026-12-06，main cf5159cd）

开关：`pdf_inplace_column_uniform`（#501，已默认开，看表格页）、`word_heading_sentence_rule`（#508，第 2 批退回后复查 #543）、
`pdf_reflow_core`（#523）、`user_rules_skip_memory`（#546）。

| 开关 | PR | 改了什么 | 预期 |
|---|---|---|---|
| `pdf_inplace_column_uniform`（**默认开**，maple 12-05 定） | #501 | PDF 原位替换放不下时，同一表格列各行统一用这一列最小的缩放比例（表头不并组，写不下的行不拉低整列）。只改字号，不改译文 | 尺子分数应不变（译文不变）；看的是尺子 PDF 样本里有表格的页：开、关各出一份，同一列不再大小混杂，且没有新的重叠或写不下（`writeback.json` 的 `metrics.column_uniform`、`overflow_written`）。变差就把开关改回关 |
| `word_heading_sentence_rule`（默认关；第 2 批退回，复查后重新排队） | #508（复核表位置改成章节写法）；第 2 批退回后复查见本格末 | Word 只靠文字形状认标题时（不是标题样式），以句末标点「. 。 ； ;」结尾的不算标题（冒号不算，「1.2 技术要求：」仍是标题）。以前「7 pattes à scellement.」这类数字开头的正文短句被当成第 7 章，有序组批按它分章节、上下文包写错标题路径、封面保护也可能停错地方 | 尺子 Word 样本不变差；含「数字 + 短句 + 句号」正文的法文合同样本，上下文包里的标题路径不再挂错章。复核表的位置显示不跟这个开关，一直用新判定。**第 2 批退回复查（12-05）**：尺子 18 份 Word 样本里没有一段会被这条规则改判（开关前后抽出的段落、章节路径、假模型下 7 种组合 × 英/法的成品逐字节相同，发给模型的请求除下面这处随机顺序外完全相同），所以第 2 批里 zh-a1「机组的轴线偏差…」漏译这类差别是模型波动，不是这个开关造成的；尺子量不出这个开关。顺带修了标题用词复查发给模型的标题顺序每次运行都不同（中文共有词从集合里取），现在按文档先后。下一批请照常带上它看「不变差」；判定改看 `tests/test_word_positions.py` 里两条开关测试（标题判定、抽取的章节路径）。 |
| `pdf_reflow_core`（默认关） | #523（PDF 文字页接进统一核心） | PDF「按页自动选择」里段落重排（BabelDOC）的页：BabelDOC 先只取段，段落走和 PPT、文本同一条「按文件」的统一核心（我的规则、记忆库整句复用、统一用词、前后文复查、残留修复、排印规则、关键信息核对、存记忆库都生效），再拿定稿排版；没过逐页检查的页不再重排第二次，直接转 Word | Linux 尺子量不到（段落重排组件装不上），批测用 `quality-bench.yml` 的 macOS 任务（`command=readme` 或 `pdf-routes`）开、关各一遍：分数不变差，段落重排通过检查的页数不明显变少，用时多出的只是多读一遍版面。改成默认开时同一个 PR 改设置「翻译流程」表的 PDF 文字页说明 |
| `user_rules_skip_memory`（默认关） | 「按要求重译」PR | 「我的规则」（保护片段、附加要求、核对）命中的句子不直接复用记忆库里自动存的旧整句，交给模型带着规则重新翻；手动维护的、始终采用的整句照用。以前用户加了新规则再翻，记忆库里旧整句原样贴回、不按新规则 | 尺子默认没有我的规则，开、关应逐字节相同（只确认不变）；真正的判定看 `tests/test_review_ask.py` 里开关测试（规则命中的旧整句开着时重新翻、关着时照旧复用） |

- 尺子：`e0`，`docs` = `A C D D2 E L R formats pdf`（33 份），同一时段跑，四个开关全 `=0` / 全 `=1`：
  `batch-3-off`（run 47691914857）、`batch-3-on`（run 47691923236），两组都没有样本失败。
- 判定（`compare batch-3-off-N batch-3-on-N --half holdout --ranges batch-3-off`）：三对合计都是「没变差」。
  检查点 -3 / +1 / -3（波动 3），术语 -2 / +1 / +2（波动 1），盲评 -6 / -6 / -9（波动 13），需复核 +1 / +0 / +2（新的不比旧的多）。
  三遍需复核 off 25 / 24 / 25，on 24 / 24 / 23；第 2 批那句 zh-a1「机组的轴线偏差…」漏译六遍都没出现。
  分方向有两处单项出波动：第 2 对英译中盲评 -3（波动 1）、第 3 对法译中盲评 -10（波动 7），另两对同方向在波动内或变好。
  报告 `tests/quality_bench/results/reports/batch-3-off-*`。
- 按道理这几个开关在 Linux 尺子上都改不了译文：`word_heading_sentence_rule` 复查过尺子 Word 样本没有一处标题判定不同，
  `user_rules_skip_memory` 只在有「我的规则」时起作用（尺子没有规则），`pdf_reflow_core` 只在段落重排里起作用（Linux 尺子没装），
  `pdf_inplace_column_uniform` 只改字号。on / off 的差别都是模型波动。
- `pdf_inplace_column_uniform` 表格页：尺子两份 PDF 表格样本（zh-d1-pdf 译英、译法，fr-d1-pdf 译中）用 `batch-3-on-1` 的真译文、
  在云端开关各出一份：每页 `metrics.column_uniform.columns` 都是 0、`overflow_written` 都是 0。这几页每格都放得下，没有要统一缩小的列，
  开关在尺子上不起作用，也没有新的重叠或写不下；效果仍以 #501 自己的样张为准。保持默认开。
- `pdf_reflow_core`：
  - PDF 各路线页数（`pdf-routes`，Linux 装段落重排组件，公开样本 49 页；icao-9303 下载 404，两边都没跑）：
    `batch-3-reflow-off`（run 47691917916）/ `-on`（run 47691926434）段落重排都是 34 页（69%）、经 Word 5 页、原位替换 10 页，没有变少。
    开着时 readme-paper 第 1 页段落重排「数字和原文对不上」改走原位替换，arxiv-resnet 多 1 页段落重排。
  - macOS 论文样本（`readme`，paper.pdf）：关（run 47691920531）第 2 页段落重排没过（列表并段，老问题）→ 原位替换，成品正常；
    开（run 47691929556）同一页原位替换也没过（列表标记 7→3），打平时挑了段落重排的结果，成品里结论三条、参考文献三条挤成一段。
    开着再跑一遍（run 47698483753）原位替换过了，和关着一样。作者线程判断原位替换的输入两边相同，是模型输出不稳，加上打平时挑了
    段落重排；挑选在新线程修。
  - 这批不打开。修好后带进下一批，`readme` 开关各跑两三遍。
- 结果：`word_heading_sentence_rule`、`user_rules_skip_memory` 改成默认开（本 PR）；`pdf_inplace_column_uniform` 照旧默认开；
  `pdf_reflow_core` 留关。

### 第 4 批（2026-12-07，main d4fee4bd）

开关：`pdf_reflow_core`（#523，挑选修复 #555）、`pdf_inplace_cell_stack`（#558）、`untranslated_source_words`（#558）。
（`pdf_inplace_underline_clear` #562 在开批后才登记，留给下一批。）

| 开关 | PR | 改了什么 | 预期 |
|---|---|---|---|
| `pdf_reflow_core`（默认关；第 3 批没开，等原位替换打平时的挑选修好再进下一批） | #523（PDF 文字页接进统一核心） | PDF「按页自动选择」里段落重排（BabelDOC）的页：BabelDOC 先只取段，段落走和 PPT、文本同一条「按文件」的统一核心（我的规则、记忆库整句复用、统一用词、前后文复查、残留修复、排印规则、关键信息核对、存记忆库都生效），再拿定稿排版；没过逐页检查的页不再重排第二次，直接转 Word | Linux 尺子量不到（段落重排组件装不上），批测用 `quality-bench.yml` 的 macOS 任务（`command=readme` 或 `pdf-routes`）开、关各一遍：分数不变差，段落重排通过检查的页数不明显变少，用时多出的只是多读一遍版面。改成默认开时同一个 PR 改设置「翻译流程」表的 PDF 文字页说明 |
| `pdf_inplace_cell_stack`（默认关） | 报价单 12-07 跟进 PR | PDF 原位替换：表格一格里上下摞着的几行短字（每行 ≤3 个词、合起来 ≤60 个字、都有字母、没有以冒号分号结尾的）并成一条送去翻译。以前一行一条：表头「Prix / Unitaire / H.T en / Dhs」里「H.T en」没有三个字母以上的词被当代号原样留下，其余各翻各的 | 尺子 PDF 样本里有表格的页：表头整格译、读得通，没有新的写不下或重叠（`writeback.json` 的 `overflow_written`）；正文、数字格不受影响。`tests/test_pdf_vector.py` 两条开关测试钉住并与不并 |
| `untranslated_source_words`（默认关） | 报价单 12-07 跟进 PR | 译成中文时，原文没有中文、译文里却照抄着原文的小写法文 / 英文词典词（「06 décembre」「Deux cent quatre mille dirham」）算没过自动检查，交模型复查（复查可以保留）。大写开头的名字、贴着数字的、网址邮箱里的不算 | 尺子法译中、英译中样本不变差；照抄原文单词的漏译变少，模型复查请求略多。误判（该保留的外文被改掉）看复查后译文 |

- 尺子：`e0`，`docs` = `A C D D2 E L R formats pdf`（33 份），三个开关全 `=0` / 全 `=1`，同一时段：
  `batch-4-off`（run 47814265014）、`batch-4-on`（run 47814274406），没有样本失败。
- 判定（`--half holdout --ranges batch-4-off`）：第 1 对「变差了」（盲评 -12，波动 9；检查点 +4、需复核 -1），第 2、3 对「没变差」。
- 按第 5 步同一时段复测 `batch-4b-off`（run 47832303059）/ `batch-4b-on`（run 47832307624）：「变好了」（盲评 +19）、
  「变差了」「变差了」——这回是**需复核** -5、-3（波动 2）。三遍需复核 off 25 / 24 / 23，on 25 / 29 / 26。
- 找元凶：三个开关里只有 `untranslated_source_words` 能在 Linux 尺子上改译文（`pdf_reflow_core` 只在段落重排里，
  `pdf_inplace_cell_stack` 在尺子 PDF 表格页上没有可并的格，见下）。多出来的需复核都在译成中文的样本、只在开着时出现：
  fr-h1@zh 正文段落 2「未通过自动检查，复查后采用」（开着 6 遍里 4 遍，关着 0 遍）、en-a1@zh 正文段落 3「首次翻译未获得有效译文」
  （开着 4 遍，关着 0 遍）、fr-r1@zh 正文段落 3 / 6 同类。认定是它，留关，证据交回作者线程。没有再单独跑「各关一个」：
  另两个开关在尺子上改不了译文，结论不会变。报告 `tests/quality_bench/results/reports/batch-4*`。
- `pdf_inplace_cell_stack`：尺子两份 PDF 表格样本（zh-d1-pdf 译英、译法，fr-d1-pdf 译中）本地开关各出一份，每页 `rows_total`、
  `written`、`overflow_written` 两边完全相同，即尺子样本里没有一格摞着几行短字的表头，开关不起作用、也没有坏处。效果以 #558 的报价单样张
  和 `tests/test_pdf_vector.py` 为准。
- `pdf_reflow_core`：
  - PDF 各路线页数（`pdf-routes`）：`batch-4-reflow-off`（run 47814269415）段落重排 34 页、经 Word 5、原位 10；
    `-on`（run 47814279049）段落重排 34、经 Word 6、原位 9，没有变少。readme-paper 两边一样（第 1 页段落重排、第 2 页原位替换）。
  - macOS 论文样本（`readme`，paper.pdf）：关两遍（run 47814283475、47826895455）、开一遍（run 47819641980）第 2 页都是
    段落重排没过 → 原位替换、成品分行正常；第 3 批那次开着列表并段的问题（#555 修了打平时的挑选）没再出现。开着的第二遍
    （run 47832269337）在运行器上被取消，已重新排队。
  - 尺子判定过了；改默认开时按「三」里那行要求同一 PR 改设置「翻译流程」表 PDF 文字页一列（`core/translation_core/user_flow.py`
    的 `pdf_text` 列现在全是不走统一核心时的写法），这一步交给熟悉它的线程做，本 PR 不动它。
- 结果：`pdf_inplace_cell_stack` 改成默认开（本 PR）；`untranslated_source_words` 留关交回；`pdf_reflow_core` 过了，等翻译流程表一起开。

### 不进批：`user_rules`（#491，2026-12-04）

「我的规则」（工作包 6.1）没有规则时开关开、关译文完全相同（云端假模型五种格式已对过，Word 只差压缩包时间戳），
有规则时按用户写的规则改译文，尺子量不到。maple 12-04 20:22 定合并后直接默认开，不等批测。

### 不进批：整页图像翻译先读字、翻好再画（#277，2026-12-06）

整页图像翻译（「全部用图像翻译」、按页自动选给图像模型的页、单独的图片）出图前先读准这一页的字（文字层；扫描页
本地识别只定位、看图模型逐框读），走统一核心翻好，「原文 => 译文」清单写进图像模型的提示词（`core/pdf_page_text_list.py`）。
maple 12-06 01:05 定：提质改进直接做，**不设开关**。尺子在 Actions 上没有图像模型，量不到这一路；验证用 #277 的
实验套件（合成页 + 公开扫描页）在 maple 的 Mac 上比 main 改前、改后各出图，看漏译、编造、数字和读错的字。
没有清单的页（读不出字、文本翻译模型不可用）提示词和以前逐字相同（`tests/test_pdf_page_text_list.py`）。
同一 PR 两处顺带修的 bug：中转站 `/images/edits` 只回 `data[].url` 时下载图片（以前当成没出图、重试白付钱、
最后出占位页）；译成繁體中文时带简体专用字的中文不再算「已是目标语言」（`core/text_language.py`，以前 PDF 原位、
CAD、整页图像的简体字原样留下）。Mac 对照第二轮（main d60131e 对 0c0bbca，10 例各出 1 张）结果见 PR 描述。
后续（同一节，maple 12-06 09:14 要做）：从图上读出来的纯编号、数字以「原文 => 原文」进清单（文字层页不放、提示词不变）。
Mac 第三轮对照（main 8ed3e90 对实验提交，6 个扫描页用例各两遍）：出图上原页编号/数字对上 335/380 → 349/380，
没有一例变差；重度模糊页的日期改前四遍画错三遍（2020.11、2026-11-20、2026-11-16），改后都对。
再后续（maple 12-07 定，同样不设开关）：扫描件没有文字层、开始时写不出整份文档说明的，读出前 3 页（不超过同时
处理的页数）的字后用同一个请求写一份，整份文件的文字翻译和图像模型共用，不再每页各写一段（`core/pdf_scan_scene.py`）。

### 发版 11.1.0 尺子（2026-12-06，main 8ed3e90 对 v11.0.0）

`e0` 三遍、33 份样本，新旧同一时段跑，`compare --half holdout`。「三」里仍默认关的 `word_heading_sentence_rule`、
`pdf_reflow_core`、`user_rules_skip_memory`（和 `tm_fuzzy_examples`）不随 11.1.0 生效，留到下一批，发版只量默认配置。

- 第一轮 `batch-r1110-old`（run 47617676021，`app_ref=v11.0.0`）/ `batch-r1110-new`（run 47617677749）：
  「变好了」「变差了」「没变差」。检查点 +5 / +0 / +2；盲评 -5 / -16 / +6（波动 15），第 2 对盲评刚超；英译中盲评三对 -4 / -2 / -5（en-a1 用词选择）。
- 按第 5 步同一时段复测 `batch-r1110b-old`（run 47636507100）/ `batch-r1110b-new`（run 47636509185）：
  「变好了」「变好了」「变差了」。检查点 -4 / -2 / +0（波动 6）；盲评 +35 / +20 / -8（这轮旧版三遍之间只差 2，波动范围偏窄）；
  英译中盲评 +6 / +0 / +1，第一轮的英译中差距没再出现；中译法检查点 -3 / -1 / -3，丢的是每对不同的样本和题（PPT、文本、Word、表格各一两题），第一轮同一方向是 +2 / +0 / +3。
- 判定：六对合计检查点 +1、盲评 +32，变差的方向两轮各不相同，按第 5 步算模型波动，可以发。报告 `tests/quality_bench/results/reports/batch-r1110*`。
