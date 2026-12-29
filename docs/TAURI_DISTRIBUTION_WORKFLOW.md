# Tauri 双平台分发流程

> **现行文档** · 管：打包、签名、发版步骤 · 对应代码：`.github/workflows/release.yml`、`.github/workflows/build-distributions.yml`、`scripts/build_tauri_package.py`

正式 Release 同时提供两个原生资产（缺一即整体失败，不允许只发一个平台）：

- `Translator_macOS_arm64_<version>.dmg` 及同名 `.sha256`，面向 macOS 12.0 Monterey 及以上
- `Translator_Windows_x64_<version>_Setup.exe` 及同名 `.sha256`，面向 Windows 10 及以上

不得交叉编译或以 Rosetta 替代原生构建。`arm64` 必须在 Apple Silicon 原生构建机上生成；Windows 安装器必须在原生 x64 Windows 构建机上生成（CI 用 `PROCESSOR_ARCHITECTURE = AMD64` 硬门校验）。不再发布 Intel（x86_64）macOS 安装包。

## 本地测试构建

手动执行只生成明确标记为 `UNSIGNED_TEST` 的 GitHub artifact，不得作为正式下载资产。

macOS（构建机必须是 macOS，且 `MACOS_ARCH` 等于 `uname -m`）：

```bash
MACOS_ARCH="$(uname -m)" \
MACOSX_DEPLOYMENT_TARGET=12.0 \
PYTHON_BIN=./.venv/bin/python3 \
bash scripts/build_macos_package.sh
```

脚本固定使用 Python 3.11 和 `MACOSX_DEPLOYMENT_TARGET=12.0`，在签名与 DMG 生成前扫描整个 `.app`：`LSMinimumSystemVersion` 必须为 `12.0`，所有 Mach-O 的 `minos` 必须不高于 12.0，并且都必须包含当前原生架构。扫描报告保存在 `.runtime/package/macos-reports/`。

Windows（构建机必须是原生 x64 Windows，命令在 Git Bash 中执行）：

```bash
PYTHON_BIN=./.venv/Scripts/python.exe \
./.venv/Scripts/python.exe scripts/build_tauri_package.py --platform windows
```

Windows 构建产出 NSIS 安装器（`installMode: currentUser`，不需要管理员权限；WebView2 采用在线引导安装）。安装器重命名进 `dist/` 并生成 `.sha256`。

两个平台构建前都需要在 `ui/` 执行 `npm ci`，并具备 Rust、Node 与受控 Python 3.11（macOS 另需 Xcode Command Line Tools）。标准发布依赖不允许通过“不受支持 Python”开关绕过。

## 发版步骤（release.yml）

打标签和正式发布都由 `.github/workflows/release.yml` 在 GitHub 上执行，云端会话用 workflow_dispatch 触发即可，不需要本机推 tag 或运行 `gh release edit`。正式发版包统一通过 `release.yml` / push 稳定版本 tag 触发 GitHub 云端 `build-distributions.yml`（云端 `macos-15` Developer ID 签名公证 + `windows-latest` NSIS 打包）编译产出，**不用本机编正式发版包**。每一步都要先得到 maple 的确认。

1. 版本号改动（`app_meta.py` 等五处 + `docs/CHANGELOG.md` 顶部 `## VX.Y.Z`）合进 main，等 main 上的 PR checks 变绿。
   - **第一个 GPL-3.0 版本（只做一次）**：版本号由 maple 定。把它填进 `scripts/gpl_start_version.py` 的 `START_VERSION`，运行 `python scripts/gpl_start_version.py --write` 更新两份 README，和版本号改动一起合入；没填时 `step=tag` 会停下。这一版的发布说明中英文都要写明：「从 VX.Y.Z 起按 GPL-3.0 发布；更早的版本仍按 MIT 发布，许可不变。」 / "GPL-3.0 applies from VX.Y.Z on. Earlier versions stay under MIT."，漏写时 `step=publish` 会停下。
2. 运行 `release.yml`，`step=tag`、`version=X.Y.Z`，分支选 main。工作流核对版本号与 changelog、确认标签不存在、确认该提交的 PR checks 已通过，然后打 `vX.Y.Z` 标签，并以 `release=true` 触发 `build-distributions.yml`，产出**草稿** Release。
   - **锁定指定提交（可选 `commit`）**：当验收通过的提交已经合进 main、而 main 同时继续合入后续 PR 时，可传 `commit=<完整 40 位 SHA>`（仅 `step=tag` 生效，拒绝短 SHA 或非 main 历史提交）。工作流会完整拉取 `origin/main` 并以 `git merge-base --is-ancestor` 校验该提交属于 main 历史，切换到该提交后按同一套规则核对版本元数据、CHANGELOG、标签未占用以及该提交上的绿色 PR checks，随后在该 SHA 上创建 `vX.Y.Z` 标签并以 `--ref vX.Y.Z` 触发 `build-distributions.yml`（构建全程检出该标签对应的锁定提交，而非 main 最新提交）。`commit` 留空时保持原路径不变，直接标记 main 最新提交。
   - **试运行（可选 `dry_run=true`）**：仅 `step=tag` 生效（默认 `false`）。跑完全部校验并打印将要创建的标签与将要触发的构建目标，但在建标签和触发构建两步均受条件与脚本前置守卫双重拦截，不会创建标签也不会触发构建。正式打标签（`dry_run=false`）仍强制要求在 `refs/heads/main` 上运行；仅 `dry_run=true` 允许在非 main 分支预演校验。
   - 用 `GITHUB_TOKEN` 创建的标签不会触发 push 事件，所以这里显式 dispatch 构建；`release=true` 让它走与 tag push 完全相同的判定（只认稳定 `vX.Y.Z` 标签，Apple 密钥齐全才是 formal-release）。
   - 如果标签已建好但构建没触发起来，直接对该标签运行 `build-distributions.yml` 并勾选 `release` 即可，不要删标签重打。
3. 构建完成后，把发布说明写进 `docs/release-notes/vX.Y.Z.md`（写法见该目录的 README），走 PR 合进 main。
4. 运行 `release.yml`，`step=publish`、`version=X.Y.Z`。工作流先用 `scripts/check_release_notes.py` 核对正文（占位句、中英顺序、下载文件名、签名公证状态与 Release 上实际挂着的安装包一致），再替换草稿正文、读回逐字比对，然后才 `--draft=false`，最后用 `scripts/check_release_latest.py` 确认 `releases/latest` 和 `latest.json` 都已指向新版本（GitHub 有缓存，会重试几分钟）。发布成功后接着运行 `feedback-notify.yml`：反馈仓库里带「待通知」标签、通知版本不晚于本版的 issue，按 issue 里留的邮箱发邮件，再标「已通知」并关闭（规则见 `feedback-relay/README.md`「通知用户」）。邮件发不出不影响已发布的版本，issue 保留「待通知」，下次发布再发。

   - 先给个别用户试用时，用 `step=prerelease` 代替 `step=publish`：核对和换正文完全相同，但 Release 发布为 Pre-release——发布页上看得到、能下载，`releases/latest`、`latest.json` 和 README 的下载链接仍是上一个正式版，已安装的应用不会收到更新提示（`core/update_checker.py` 也跳过预发布），工作流最后核对这一点；不发反馈通知邮件（邮件教用户在应用内更新，预发布在应用内看不到）。试用没问题后运行 `step=promote`：再核对、换一次正文，取消 Pre-release 并设为 Latest，确认两处都指向它，然后照常发反馈通知。试用发现问题要重新构建时，用下一个修订号（例如 10.3.2 → 10.3.3），因为已装上预发布的人不会被同版本号的新包更新。

发布之后：

- 修订说明：改 `docs/release-notes/vX.Y.Z.md` 合进 main，运行 `step=notes`。核对规则同上，只换正文，不改变草稿状态。
- 撤回：运行 `step=retract`。只把 Release 改回草稿，产物、标签、正文都保留；改完确认 `releases/latest` 和 `latest.json` 都不再指向它，已安装的应用不会再收到这个版本的更新。有更早的正式版时，这两处自动回到那一版。**没有更早的正式版时不要直接撤回**：两处都会打不开，应用内检查更新会失败，README 的下载链接也拿不到安装包。先在上一版的标签上用私下保存的备份重新建 Release，6 个文件（`latest.json`、`.app.tar.gz`、`.dmg`、`Setup.exe` 和两个 `.sha256`）一个不少，设为 Latest，再撤回有问题的版本。已经更新的用户收不到更低的版本号，要靠更高版本号的修复版。修好后用 `step=publish` 重新发布（签名渠道按安装包文件名判断，不依赖草稿里那行渠道说明）。
- 同号重建：运行 `step=discard`。只接受草稿（已发布的先 `step=retract`）；先建 `archive/v{version}-{短提交号}` 标签指向原提交并读回确认，再删草稿 Release 和 `v{version}` 标签，之后可以用 `step=tag` 以同一版本号重新打标签。草稿按 `tag_name` 从 Release 列表里找（撤回过的草稿用 `gh release view` 按标签查不到）；标签已删、只剩草稿时也能单独清掉。

仓库简介、topics 这类仓库设置不在 `GITHUB_TOKEN` 的权限内，仍需在 GitHub 网页上手动修改。

## 正式发布与临时标签构建

GitHub Actions 只接受稳定标签 `vX.Y.Z`。标签、`app_meta.py`、`src-tauri/tauri.conf.json`、`src-tauri/Cargo.toml` 和 `ui/package.json` 的版本必须完全一致；任一不一致即失败。

发布 job 会下载两个平台的产物，逐一执行 `shasum -a 256 -c` 校验，两平台资产与校验文件齐全后才创建正式 stable GitHub Release。

### macOS 签名与公证

正式 Release 路径必须同时提供以下 GitHub Actions Secrets（名字与 lantern 仓库一致，同一套值可直接复用；注意 secrets 按仓库隔离，需要在每个仓库分别配置）。全部存在时，稳定 tag 才会进入签名、公证和 Release 发布路径：

- `APPLE_CERTIFICATE` — Developer ID Application 证书 .p12 的 base64
- `APPLE_CERTIFICATE_PASSWORD` — 导出 .p12 时设置的密码
- `APPLE_ID` — Apple 开发者账号邮箱
- `APPLE_PASSWORD` — 该账号的 App 专用密码（appleid.apple.com 生成）
- `APPLE_TEAM_ID` — 开发者团队 ID

CI 将证书导入临时 keychain（钥匙串密码 run 内随机生成），签名 sidecar、应用和 DMG，用 `notarytool`（Apple ID + App 专用密码 + Team ID）提交 Apple 公证，staple 后用 Gatekeeper 评估。

如果稳定 tag 缺少任一 Apple Secret，工作流仍然照常发布正式 Release（不再标注 Pre-release），只是 macOS 产物降级为原生 `TEMP_SIGNED_TEST`：应用和 sidecar 使用 ad-hoc 临时签名、DMG 不公证，首次打开需要右键“打开”。Release 说明里会写明这一点，构建日志也会给出 warning。手动 `workflow_dispatch`（不勾选 `release`）仍生成 `UNSIGNED_TEST` artifact，不创建或修改 Release；只有 `release.yml` 在标签上以 `release=true` 触发时才等同于 tag push。

### Windows 签名现状

Windows 安装器暂不做代码签名，正式与测试通道产物同名（名字不随渠道变化）。用户侧以 `.sha256` 校验为准，SmartScreen 提示属预期行为，README 已写明操作路径。引入 Windows 代码签名证书后再升级此节。

## 应用内更新（latest.json）

应用内更新只在**正式发布**（formal-release，即 Apple 密钥齐全的稳定 tag）上产出。临时通道（`temporary-test`）的 macOS 产物是 ad-hoc 签名、未公证的，如果也生成更新包，一旦有人把那个 Release 取消草稿，所有已安装的机器会在没有任何下载动作的情况下被换成未公证版本。因此工作流对更新产物额外加了一道闸：不是正式发布就不把 minisign 私钥交给构建步骤，`build_macos_package.sh` 里还有第二道同样的判断，防止有人在本机带着密钥手动跑。

各平台的更新载荷不一样，是 Tauri v2 更新器决定的，不是可选项：

- macOS：已签名、已公证、已 staple 的 `.app` 打包成 `Translator_macOS_arm64_<version>.app.tar.gz`。DMG 需要人手拖拽，更新器用不了，所以另发一份 tarball。
- Windows：**就是那个 NSIS 安装器 `.exe` 本身**（静默运行）。Tauri v2 对 NSIS 不再另出压缩包 —— 加了 `createUpdaterArtifacts` 也只会给 `.exe` 旁边多一个 `.sig`。

两者都由 `TAURI_SIGNING_PRIVATE_KEY` 签名，构建时在包旁边生成同名 `.sig` 文件。`.sig` 只用来生成 `latest.json`（签名原文写进清单），不上传到 Release。安装包同名的 `.sha256` 则必须上传：已安装的应用找不到它就会判定新版本尚未发布。发布 job 用 `scripts/build_updater_manifest.py` 生成 `latest.json`；该脚本会比对 `.sig` 与 `tauri.conf.json` 里公钥的 key id，因为 Tauri CLI 在密钥不匹配时只打印 warning，不会让构建失败 —— 那种 Release 全绿，却在每个用户的机器上装不上。

### 发布说明的写法约定

Release 正文里第一条 `---` 分隔线**以上**的内容会显示在应用内的「更新与关于」页；分隔线以下的内容只出现在 GitHub 下载页。签名与 SmartScreen 提示、安装包清单、`.sha256` 校验说明一律写在分隔线以下：这些话是讲给还没装上软件的人听的，而看应用内那一页的人早就装好了，更新器也会自己下载、自己验签。

## 发布验收

macOS：正式发布仍需在 macOS 12 arm64 实机完成安装、Gatekeeper、首次启动、sidecar、标准 `.xlsx`/`.docx`/PDF/图片 Mock 流程和卸载重装验收。该实机门不能由 CI 或本地 Mock 替代。

Windows：当前没有 Windows 实机，验收标准为 CI 原生构建通过（含 `PROCESSOR_ARCHITECTURE` 硬门、NSIS 产物唯一性校验、sha256 齐全）加全量自动化测试通过；实机安装观感待有条件时补验，此边界在交付报告中如实标注。

## 升级 tauri

升级 `tauri` 或 `tauri-plugin-*` 时按 [`TAURI_UPGRADE_CHECKLIST.md`](TAURI_UPGRADE_CHECKLIST.md) 逐条复核：退出与更新安装路径上 sidecar 的收尾依赖 tauri 的内部行为，变了不会有编译错误。
