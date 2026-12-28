<div align="center">

<img src="docs/images/readme/app-icon.png" width="120" alt="Translator 图标">

# Translator

**开源免费的文档翻译软件：Excel、Word、PPT、PDF、CAD 图纸、字幕、文本都能翻，译文直接写回原文件。你要的格式不在其中？写个扩展就能加。**

[![最新版本](https://img.shields.io/github/v/release/OA-Creation/XL_Translator?label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=C8582F)](https://github.com/OA-Creation/XL_Translator/releases/latest)
[![平台](https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-macOS%20%7C%20Windows-4A4A4A)](https://github.com/OA-Creation/XL_Translator/releases/latest)
[![下载量](https://img.shields.io/github/downloads/OA-Creation/XL_Translator/total?label=%E4%B8%8B%E8%BD%BD%E9%87%8F&color=4A4A4A)](https://github.com/OA-Creation/XL_Translator/releases)
[![许可证](https://img.shields.io/github/license/OA-Creation/XL_Translator?label=%E8%AE%B8%E5%8F%AF%E8%AF%81&color=4A4A4A)](LICENSE)

**简体中文** | [English](README.en.md)

[下载 macOS 版](https://github.com/OA-Creation/XL_Translator/releases/latest) · [下载 Windows 版](https://github.com/OA-Creation/XL_Translator/releases/latest)

</div>

![拖入一个文件夹，各类文件按类型列出，一次全部开始](docs/images/readme/app-batch.png)

- **文件格式不变**：译文写回原文件，格式、版式、公式、编号尽量原样保留；可选双语对照或仅译文。
- **格式可以扩展**：内置 Excel、Word、PPT、PDF、CAD、字幕和文本；其他格式写个扩展接入，同样用上全套翻译质量。
- **模型自己选**：云端或本地模型都行（OpenAI、Claude、DeepSeek、Ollama 等），文件在本机处理。
- **按你的规则翻**：自定义翻译规则、术语和记忆库，越用越准。
- **开源免费**：GPL-3.0 许可证，可以免费使用、修改和分发；分发改过的版本时，须以同一许可证公开源代码。

> English: free open-source AI document translator for Excel, Word, PowerPoint, PDF and AutoCAD drawings (DWG/DXF), see [README.en.md](README.en.md).
> Français : logiciel libre de traduction de documents (Excel, Word, PowerPoint, PDF) et de plans AutoCAD (DWG/DXF), par exemple du chinois vers le français.

## 适用场景

- **CAD 图纸翻译**：把中文施工图、平面图（DWG/DXF）翻成法文或英文，图签、门窗表、说明和标注写回原位置。
- **Excel 表格翻译**：工程量清单、报价单、材料表，合并单元格和数字格式不变。
- **Word、PPT 翻译**：合同、论文、汇报材料，可选双语对照。
- **PDF 翻译**：论文、说明书按原版面重排；扫描件也能翻（需要支持图像生成的模型）。
- **本地离线翻译**：用 Ollama、LM Studio 本地模型，文件不出电脑；也可以填自己的 DeepSeek、OpenAI、Claude 等 API 密钥。

## 支持的文件

内置 Excel、Word、PPT、PDF、CAD、字幕和文本；其他格式用扩展接入（见下表最后一行）。

| 文件 | 格式 | 翻译后 |
|---|---|---|
| Excel | `.xlsx` `.xls` | 双语对照或仅译文；保留单元格格式，可翻译工作表名和公式显示值 |
| Word | `.docx` `.doc` | 双语对照或仅译文；公式、自动编号、表格、页眉页脚原样保留 |
| PPT | `.pptx` `.ppt` `.pptm` `.ppsx` `.potx` `.pps` | 仅译文或双语对照；译文放不下时加高文本框或缩小字号 |
| PDF 与图片 | `.pdf` `.png` `.jpg` 等 | 逐页选择方式：文字页重排或原位替换；扫描页先读出文字、翻好，再由图像模型照着译文重绘；最后合成一份 PDF |
| CAD 图纸 | `.dxf` `.dwg` | 仅译文或双语对照；译文过长时自动缩小，不压图框和相邻文字 |
| 字幕、文本 | `.srt` `.vtt` `.ass` `.ssa` `.txt` `.md` | 随应用提供的扩展；字幕时间码不变 |
| 其他格式 | 写一个扩展，或装别人写好的 | 只写读取和写回，翻译效果与内置格式相同（见下） |

### 用扩展接入新格式

扩展只做两件事：从文件里取出要翻译的文字，再把译文写回去。中间的翻译、逐条检查、修复、全文审校和记忆库，都由 Translator 用下面同一套流程完成，所以新格式一接入，就拿到和 Excel、Word 一样的翻译质量。

扩展用 Python 写，一个 `adapter.json` 加一个 `adapter.py`（`extract`、`write` 两个函数）。从[扩展模板](https://github.com/KlaraGraff/XL_Translator-extension-template)开始，写好后可以提交到[扩展列表](https://github.com/KlaraGraff/XL_Translator-extensions)给别人用，步骤见 [docs/EXTENSIONS.md](docs/EXTENSIONS.md)。

## 翻译效果

以下都是用真实模型翻出来的成品文件，没有手改。样本是专门编写的示例文件，放在 [tests/quality_bench/readme_samples](tests/quality_bench/readme_samples)。

**学术论文（Word，英译中，双语对照）**：行内和行间公式原样保留，译文段落紧跟原文。

![Word 论文双语对照](docs/images/readme/result-paper-word.png)

**学术论文（PDF，英译中）**：双栏排版不变，行内和行间公式原样保留，正文按原版面重排成中文。

![PDF 论文原文与译文](docs/images/readme/result-paper-pdf.png)

**工程量清单（Excel，中译法，双语对照）**：合并单元格、单元格内局部加粗和数字格式保持不变。

![Excel 工程量清单双语对照](docs/images/readme/result-boq.png)

**建筑平面图（CAD，中译法）**：门窗表、说明和图中标注写回原位置，过长的译文自动缩小。

![CAD 平面图原图与译图](docs/images/readme/result-cad.png)

## 怎样保证译文质量

- **先读懂再翻译**：翻译前通读全文，判断文档类型和专业，单独出现的短词按专业理解；反复出现的词先定好译法，全文统一。
- **逐条检查，改不好就标出来**：每条译文都过一遍规则检查，拿不准的交给模型复查；数字、编号、日期、人名与原文不一致的会重译，仍不通过的标为需复核，不会悄悄放过。
- **整篇再审一遍**：全部译完后通读整篇译文，统一前后说法和标题写法。
- **越用越准**：翻译过的内容存入记忆库，你维护的词条始终按指定译法。

<p align="center">
  <img src="docs/images/readme/flow-zh.png" width="100%" alt="翻译流程：读取文件、准备上下文、翻译、逐条检查、修复、全文审校、写回原文件">
</p>

## 我的规则

把自己的要求写成规则，每次翻译自动照办，不用每次重复交代：

- **保留原文**：型号、牌号、编号等不翻译，也不会被标为未译。
- **保护片段**：句子里的固定写法（如 `KX-####`）原样保留，其余部分照常翻译。
- **附加要求**：对某类内容补充说明，例如「设备型号后不加量词」。
- **核对**：译文必须包含或不得包含指定内容，不符合的重译，仍不符合标为需复核。
- **免于复核**：你确认无误的内容不再标为需复核。

每条规则可限定语言方向和文件类型，保存前会用内置样例检查范围是否过宽。规则可导出为 `.xltrules` 文件分享给同事，对方拖进窗口即可导入。

| | |
|---|---|
| ![我的规则](docs/images/readme/app-rules.png) | ![新建规则](docs/images/readme/app-rules-edit.png) |
| 规则列表：启用状态、适用范围和上次任务的命中次数 | 新建规则：填写后可直接用一段原文试运行 |

## 模型

在「设置 → 模型服务」配置模型连接，测试通过即可使用。支持以下几种接入方式，按认证方式清晰区隔：

![设置 → 模型服务：文本翻译、统一与复核、图像翻译三个用途，各配各的模型](docs/images/readme/app-models.png)

| 接入方式 | 支持的服务 | 说明 |
|---|---|---|
| 云端 API（推荐，OpenAI 兼容） | OpenAI、Claude、DeepSeek、硅基流动及其他 OpenAI 兼容接口 | 使用官方或兼容 API 密钥按量调用，默认首选；稳定、支持高并发与自动故障转移 |
| 国内订阅套餐预设（云端 API · 零代理） | 阿里百炼、火山方舟、智谱 GLM、Kimi Code、MiniMax、腾讯云（混元 / TokenHub）、百度千帆（以及小米 MiMo） | 共 7 家国内主流 Coding Plan / Token Plan 预设（连同小米 MiMo）：均采用**专属 API 密钥 + 专属 Base URL**，在「云端 API」的 Base URL 下拉中一键切换即可使用，无需安装代理组件 |
| 订阅账号登录（OAuth · 实验性） | ChatGPT（Codex）、Kimi OAuth、GitHub Copilot、Claude、Google（Gemini / Antigravity） | 按需下载本机开源组件 `CLIProxyAPI`（MIT，仅绑定 `127.0.0.1` 随机端口、关闭自带 Web 面板）完成浏览器或设备码授权；**仅用于「文本翻译」与「统一与复核」**（图像翻译仅支持云端 API） |
| 本地模型 | Ollama、LM Studio 及其他 OpenAI 兼容的本地服务 | 模型运行在本机，文档不离开电脑 |
| PDF 扫描页与图片 | 具备图像生成能力的云端 API 模型 | 文本翻译模型能识别图片时，扫描页上的字读得更准 |

关于实验性「订阅账号登录」的边界与安全说明：

- **默认关闭**：这项功能还在开发中，正式版默认关闭，模型服务页不显示「订阅账号」，也不会下载或启动 `CLIProxyAPI`。需要试用时，启动应用前设置环境变量 `TRANSLATOR_ENABLE_SUBSCRIPTION=1`（或 `TRANSLATOR_SWITCH_SUBSCRIPTION_ACCOUNTS_ENABLED=1`）再打开。
- **单次风险提示**：首次切换到「订阅账号」时会弹出一次风险提示（无勾选框、无二次确认窗），明确告知服务商条款限制，以及 Anthropic Claude 与 Google 对第三方复用订阅 OAuth 的主动封号风险。
- **每账号独立并发上限**：默认并发 **10**（可调范围 1–50，超过 10 时提示限流与封号风险）；支持短时 429 降速重试、周期额度耗尽自动冷却并切换备用连接，以及登录失效提示重新登录。
- **凭据隔离且不导出**：OAuth 凭据独立存放于应用数据隔离目录（macOS `0600` / Windows `icacls` 仅限当前用户），**不会随配置导出**，并在运行日志与诊断包中自动脱敏。

文件在本机读取和写入，只把待翻译的文字（扫描页和图片为页面图像）发给你配置的模型服务。使用本地模型时，文档不离开本机；涉及敏感或客户文件时，建议使用付费云端 API 密钥或本地模型。

## 界面

| | |
|---|---|
| ![Excel 翻译](docs/images/readme/app-excel.png) | ![PDF 与图片翻译](docs/images/readme/app-pdf.png) |
| Excel：读取后勾选文件，右侧选语言和输出方式 | PDF：逐页结果，单页可重新生成 |
| ![CAD 图纸翻译](docs/images/readme/app-cad.png) | ![任务](docs/images/readme/app-tasks.png) |
| CAD：译文写回方式在右侧设置 | 任务：多个任务同时运行，停止后可只翻剩下的部分 |

## 下载与安装

- macOS（Apple 芯片）：`Translator_macOS_arm64_<版本>.dmg`，要求 macOS 12.0 Monterey 及以上
- Windows（x64）：`Translator_Windows_x64_<版本>_Setup.exe`，要求 Windows 10 及以上

从[发布页](https://github.com/OA-Creation/XL_Translator/releases/latest)下载。应用启动后会自动检查更新，可在「设置 → 更新与关于」中一键更新。

### macOS 安装与首次打开

打开 DMG，将 `Translator.app` 拖入「应用程序」。若提示「无法验证开发者」，在「系统设置 → 隐私与安全性」中选择「仍要打开」。

### Windows 安装与首次打开

运行 `Setup.exe`，安装到当前用户目录，无需管理员权限。若 SmartScreen 提示「Windows 已保护你的电脑」，选择「更多信息 → 仍要运行」。缺少 WebView2 运行时时，安装程序会自动联网安装。

<details>
<summary>校验安装包</summary>

每个安装包都附有同名的 `.sha256` 文件。

```bash
# macOS
shasum -a 256 -c Translator_macOS_arm64_<版本>.dmg.sha256
```

```powershell
# Windows：输出的哈希值应与 .sha256 文件中的一致
Get-FileHash "$env:USERPROFILE\Downloads\Translator_Windows_x64_<版本>_Setup.exe" -Algorithm SHA256
```

</details>

## 反馈

普通问题欢迎直接提 issue；需要附原文件或涉及隐私的，请用软件左下角「反馈」私密发送。详见[置顶说明](https://github.com/OA-Creation/XL_Translator/issues/632)。

## 接入智能体

Translator 可作为 MCP 服务器，供 Claude Code、Cursor、Claude Desktop 等智能体调用，也可在终端用命令行翻译。在「扩展 → 智能体接入」点「复制接入说明」，发给智能体即可完成配置。手动配置和命令行用法见 [docs/MCP.md](docs/MCP.md)。

## 开发

桌面外壳用 Tauri 2（Rust），界面用 TypeScript，文档处理引擎用 Python。代码结构见[架构说明](docs/ARCHITECTURE.md)，新增内置文件类型见[新增翻译模块清单](docs/ADDING_A_TRANSLATION_PAGE.md)。

## 许可证

[GPL-3.0](LICENSE)（仅第 3 版），另有[两项附加许可](ADDITIONAL_PERMISSIONS.md)。扩展接口 `translator_adapter/` 和扩展模板 `cli/adapter_template/` 仍为 MIT。<!-- gpl-start -->从 V11.5.2 之后的第一个版本起按 GPL-3.0 发布；更早的版本仍按 MIT 发布，许可不变。<!-- /gpl-start -->第三方组件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
