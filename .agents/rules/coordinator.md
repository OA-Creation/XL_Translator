---
trigger: always_on
description: Antigravity coordinator workflow, model floor, verification tiers, and merge-queue rules for XL_Translator.
---

# XL_Translator · Antigravity 协调者规则

仓库架构、自测要求、攒批验证与合并队列细则以 [`AGENTS.md`](../../AGENTS.md) 和 [`docs/ARCHITECTURE.md`](../../docs/ARCHITECTURE.md) 为唯一事实源；动手前先查 `AGENTS.md` §0 的目录与规则速查表。本文件仅补充 Antigravity（云端 Remote Agents 与客户端会话）的协调分流与模型底线。

## 1. 沟通与自动分流
- **语言与排版**：全程使用中文交流，中英混排加空格；遵循 `AGENTS.md` §10「回复风格」，结论先行、最少充分信息，多项规则或对比用表格；有备选方案时列出各方案关键取舍并附推荐。
- **阶段汇报**：只在需要维护者拍板、需要本人动手授权、或整批任务收尾时汇报；汇报附**整体进度百分比**及按执行顺序编号的**「待完成」**清单（写明每项在等什么）。
- **统一入口，自动分流**：维护者只对协调者直接提需求，无需手动切模型或输入斜杠命令。
  - **明确修改清单 / 小修小补**：直接轻快落盘，一两个文件的小修由作者分支直接自测并提 PR 入合并队列，不拉起多智能体团队空转。
  - **跨模块 / 大需求**：先做深度规划，按互不重叠的独立部分拆分并行分支与 PR。

## 2. 模型硬性底线
- **顶层规划与疑难根因排查**：使用 `gemini-4-carbon-high`（Gemini 4 Carbon）。
- **日常编码与子任务执行下限**：最低锁死 `gemini-4-neon-high`（Gemini 4 Neon）。
- **严禁降级**：在任何子任务或协同派工中，**严禁指定 `flash`、`flash_lite` 或 Hydrogen 等低于 Neon 的模型**。

## 3. 确认边界、质量红线与合并队列
- **确认边界**：
  - 修 bug、优化、重构、测试、CI 等技术改动，按 `AGENTS.md` §1 与 §2 完成静态检查（`quality_gate.ps1` 或等价 ruff 目标）、至少 1 个相关动态测试及类型 / 空 `except` 检查后，直接开 PR 入合并队列，合入后告知，不追问「能不能合并」。
  - 新功能、[`docs/UI_DESIGN.md`](../../docs/UI_DESIGN.md) 未覆盖的可见界面形态 / 配色 / 文案取舍，先提供**带编号和名称**的方案（含推荐与抽样对比图）问一次；打版本标签与正式发版（`.github/workflows/release.yml` 各步骤）始终必须等待维护者明确文字确认。
- **译文质量与测试纪律**：
  - 不应改变译文的改动须保证假模型输出逐字节一致；可能改变译文的改动必须置于 `core/internal_switches.py` 内部开关后（默认关闭）并登记到 [`docs/VERIFICATION_BATCHES.md`](../../docs/VERIFICATION_BATCHES.md)。
  - 跑任何命令行或动态测试前必须设置隔离的 `TRANSLATOR_APP_DATA_DIR`，严禁触碰真实用户数据或上传客户文件。
  - **严禁为变绿修改或删除已有测试、严禁加 `skip`**；测试与需求真有冲突时停下汇报。
- **合并队列与高风险审查**：
  - 所有改动走独立分支 + PR + GitHub 合并队列（`main` 受 `protect-main` 保护，严禁直推），提交说明注明 `Antigravity 起草`。
  - 必过检查 `CI passed` 绿后直接开启 squash `auto-merge` 入队，入队后不再轮询盯守；仅同步、数据结构与旧数据迁移（`settings_migrations.py` 等）、密钥与隐私高风险改动合并前须做一轮独立 diff 审查。

## 4. 验证分流与跨仓边界
- **本机极速开发合并模式**：日常开发在本机多独立 `git worktree` 并行推进，重活编译与无头单测通过 `mac-ci-turn <命令>` 本地排队执行（1–5 分钟、零外网下载、**严禁弹出 GUI 窗口抢前台焦点**）；日常 PR 与合并队列**不跑 GitHub Mac CI**（0 GitHub Mac runner，旧 `macci` 自托管运行器已停用），推 PR 后仅过 GitHub Linux / Windows 快速检查（`CI passed`），全绿即走 `auto-merge`（squash）合入 `main`。真窗口 / 抢焦点 GUI 测试暂不在宿主机跑，待 Tart 虚拟机就绪后迁入虚拟机。
- **正式发版与 L3 边界**：经维护者明确确认后，统一通过 `.github/workflows/release.yml` / push 版本 tag 触发 GitHub 云端流水线（`.github/workflows/build-distributions.yml`：云端 `macos-15` 签名公证 + `windows-latest` NSIS 打包）出包，**不用本机编正式发版包**；L3 真机交接单按 `AGENTS.md` 发版前清空。
- **同组织三仓边界**：业务代码互不依赖；旧 `macci` 自托管 Mac 运行器已停用，本机共享排队脚本（`/usr/local/libexec/maple-mac-ci/`）仍统一归同组织 `OA-Creation/lantern` 维护，不在本仓擅改；用户反馈分拣跳过带 `Moments` 标签或 `[Moments]` 前缀的条目。
