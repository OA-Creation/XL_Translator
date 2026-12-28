<div align="center">

<img src="docs/images/readme/app-icon.png" width="120" alt="Translator icon">

# Translator

**Free, open-source document translation: Excel, Word, PowerPoint, PDF, CAD drawings, subtitles and text files, with translations written straight back into the original file. Need another format? Write an extension.**

[![Latest release](https://img.shields.io/github/v/release/OA-Creation/XL_Translator?label=release&color=C8582F)](https://github.com/OA-Creation/XL_Translator/releases/latest)
[![Platforms](https://img.shields.io/badge/platform-macOS%20%7C%20Windows-4A4A4A)](https://github.com/OA-Creation/XL_Translator/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/OA-Creation/XL_Translator/total?label=downloads&color=4A4A4A)](https://github.com/OA-Creation/XL_Translator/releases)
[![License](https://img.shields.io/github/license/OA-Creation/XL_Translator?label=license&color=4A4A4A)](LICENSE)

[简体中文](README.md) | **English**

[Download for macOS](https://github.com/OA-Creation/XL_Translator/releases/latest) · [Download for Windows](https://github.com/OA-Creation/XL_Translator/releases/latest)

</div>

![Drop a folder: files are listed by type and started together](docs/images/readme/en/app-batch.png)

- **Your file format stays intact**: translations are written back into the original file, keeping layout, equations and numbering as far as possible; bilingual or translation only.
- **Formats are extensible**: Excel, Word, PowerPoint, PDF, CAD, subtitles and text are built in; for anything else, write an extension and it gets the same full translation pipeline.
- **Your choice of model**: cloud or local (OpenAI, Claude, DeepSeek, Ollama and more); files are processed on your machine.
- **Your own rules**: custom translation rules, glossary and translation memory, getting more accurate with use.
- **Free and open source**: GPL-3.0 license. Use, change and share it freely; if you distribute a changed version, you must publish its source code under the same license.

> 中文：开源免费的文档翻译软件，Excel、Word、PPT、PDF、CAD 图纸（DWG/DXF）都能翻，见 [README.md](README.md)。
> Français : logiciel libre de traduction de documents (Excel, Word, PowerPoint, PDF) et de plans AutoCAD (DWG/DXF), par exemple du chinois vers le français.

## Use cases

- **CAD drawing translation**: translate Chinese construction drawings and floor plans (DWG/DXF) into French or English, with title blocks, door and window schedules, notes and dimensions written back in place.
- **Excel translation**: bills of quantities, quotations and material lists, with merged cells and number formats unchanged.
- **Word and PowerPoint translation**: contracts, papers and slide decks, bilingual or translation only.
- **PDF translation**: papers and manuals re-laid out on the original page; scanned pages too (needs a model that can generate images).
- **Offline translation with local models**: Ollama, LM Studio and other local servers keep files on your machine; or bring your own DeepSeek, OpenAI or Claude API key.

## Supported files

Excel, Word, PowerPoint, PDF, CAD, subtitles and text are built in; other formats are added with extensions (last row of the table).

| File | Formats | After translation |
|---|---|---|
| Excel | `.xlsx` `.xls` | Bilingual or translation only; cell formatting kept; sheet names and formula values can be translated |
| Word | `.docx` `.doc` | Bilingual or translation only; equations, automatic numbering, tables, headers and footers kept |
| PowerPoint | `.pptx` `.ppt` `.pptm` `.ppsx` `.potx` `.pps` | Translation only or bilingual; text boxes grow or the font shrinks when text does not fit |
| PDF and images | `.pdf` `.png` `.jpg` and more | Method chosen per page: text pages reflowed or replaced in place; scanned pages are read and translated first, then redrawn by an image model from that translation; all merged into one PDF |
| CAD drawings | `.dxf` `.dwg` | Translation only or bilingual; long text shrinks to stay inside frames and clear of nearby text |
| Subtitles, text | `.srt` `.vtt` `.ass` `.ssa` `.txt` `.md` | Extensions included with the app; subtitle timecodes unchanged |
| Any other format | Write an extension, or install one someone else wrote | Only reading and writing back; same translation quality as the built-in formats (see below) |

### Adding a format with an extension

An extension does two things: it takes the text to translate out of the file, and writes the translations back. Everything in between (translation, line-by-line checks, repair, full review and translation memory) runs through the same pipeline shown below, so a new format gets the same translation quality as Excel and Word from the start.

Extensions are written in Python: an `adapter.json` and an `adapter.py` with two functions, `extract` and `write`. Start from the [extension template](https://github.com/KlaraGraff/XL_Translator-extension-template) and share yours through the [extension list](https://github.com/KlaraGraff/XL_Translator-extensions); see [docs/EXTENSIONS.md](docs/EXTENSIONS.md).

## Results

All of these are output files translated by a real model, with no manual edits. The samples were written for this purpose and are in [tests/quality_bench/readme_samples](tests/quality_bench/readme_samples).

**Research paper (Word, English to Chinese, bilingual)**: inline and display equations kept; each paragraph is followed by its translation.

![Word paper, bilingual](docs/images/readme/result-paper-word.png)

**Research paper (PDF, English to Chinese)**: two-column layout unchanged; inline and display equations kept; text reflowed on the original pages.

![PDF paper, original and translation](docs/images/readme/result-paper-pdf.png)

**Bill of quantities (Excel, English to Chinese, bilingual)**: merged cells, partly bold cells and number formats unchanged.

![Excel bill of quantities, bilingual](docs/images/readme/en/result-boq.png)

**Floor plan (CAD, English to Chinese)**: door and window schedule, notes and labels written back in place; long translations shrink to fit.

![CAD floor plan, original and translation](docs/images/readme/en/result-cad.png)

## How translation quality is kept

- **Read first**: the whole document is read before translating to tell its type and field, so short terms are understood in that field; recurring terms get one translation for the whole document.
- **Every line checked, failures marked**: each translation passes rule checks, and unclear cases go to model review; numbers, codes, dates and names that differ from the original are retranslated, and anything that still fails is marked for review rather than passed silently.
- **A final full review**: after translation, the whole text is read again to make wording and headings consistent.
- **Better with use**: translations are stored in a translation memory, and the entries you maintain always use your translation.

<p align="center">
  <img src="docs/images/readme/flow-en.png" width="100%" alt="Pipeline: read, prepare context, translate, check each line, repair, full review, write back">
</p>

## My rules

Write your own requirements as rules, and every translation follows them without you repeating them:

- **Keep original**: model numbers, grades, codes and the like stay untranslated and are not flagged as untranslated.
- **Protect fragment**: fixed patterns inside a sentence (such as `KX-####`) are kept as is while the rest is translated.
- **Extra instruction**: add guidance for certain content, for example how to write equipment names.
- **Check**: the translation must contain, or must not contain, given text; failures are retranslated and then marked for review.
- **Skip review**: content you have confirmed is no longer marked for review.

Each rule can be limited to language pairs and file types, and before saving it is tested against built-in samples to catch rules that match too widely. Rules export to an `.xltrules` file you can share; drop it onto the window to import.

| | |
|---|---|
| ![My rules](docs/images/readme/en/app-rules.png) | ![New rule](docs/images/readme/en/app-rules-edit.png) |
| Rule list: status, scope and hits in the last task | New rule: try it on a sample sentence before saving |

## Models

Configure model connections under Settings → Models and test the connection before translating. Translator separates model access into distinct modes:

![Settings → Models: text translation, consistency & review and image translation each get their own model](docs/images/readme/en/app-models.png)

| Access mode | Services | Notes |
|---|---|---|
| Cloud API (Recommended, OpenAI-compatible) | OpenAI, Claude, DeepSeek, SiliconFlow, and any OpenAI-compatible API | Pay-as-you-go API keys; default mode with stable high concurrency and automatic backup failover |
| Domestic plan presets (Cloud API · no proxy) | Alibaba Bailian, Volcengine Ark, Zhipu GLM, Kimi Code, MiniMax, Tencent Cloud (Hunyuan / TokenHub), Baidu Qianfan (plus Xiaomi MiMo) | Built-in Coding Plan / Token Plan endpoint presets for 7 Chinese vendors (alongside Xiaomi MiMo): each uses a **dedicated API key + dedicated Base URL** picked from the Base URL dropdown under Cloud API, with no proxy component needed |
| Subscription sign-in (OAuth · Experimental) | ChatGPT (Codex), Kimi OAuth, GitHub Copilot, Claude, Google (Gemini / Antigravity) | Uses an on-demand local `CLIProxyAPI` adapter (MIT, bound to `127.0.0.1` on a random port, web control panel disabled) for browser or device-code login; **available for Text Translation and Consistency & Review only** (Image Translation stays Cloud API only) |
| Local | Ollama, LM Studio, and other OpenAI-compatible local servers | Runs on your computer; documents never leave the device |
| Scanned PDF pages and images | Cloud API model with image generation | Scanned text is read more accurately when the translation model accepts images |

Boundaries and security notes for experimental **Subscription sign-in (OAuth)**:

- **Off by default**: the feature is still in development, so release builds keep it off. The Models page shows no Subscription option, and `CLIProxyAPI` is never downloaded or started. To try it, set the environment variable `TRANSLATOR_ENABLE_SUBSCRIPTION=1` (or `TRANSLATOR_SWITCH_SUBSCRIPTION_ACCOUNTS_ENABLED=1`) before starting the app.
- **Single risk notice**: switching to Subscription sign-in for the first time shows one risk dialog (Cancel / Continue, no checkbox, no second confirmation) explaining provider terms and active ban enforcement by Anthropic (Claude) and Google (Gemini / Antigravity).
- **Per-account concurrency & failover**: each subscription account has its own concurrency cap (default **10**, range 1–50, warning above 10), backs off and retries on short 429 rate limits, cools down and fails over to a backup API-key connection when periodic quota is exhausted, and marks accounts for re-login on invalid auth without a retry storm.
- **Isolated credentials, never exported**: OAuth tokens live in an isolated app-data folder (`0600` on macOS, owner-only `icacls` on Windows), are **never exported** with settings, and are redacted from logs and diagnostics.

Files are read and written on your computer. Only the text to translate (page images for scans and pictures) is sent to the model service you configure. With a local model, documents never leave your computer; for confidential or client files, use a paid Cloud API key or a local model.

## Interface

| | |
|---|---|
| ![Excel](docs/images/readme/en/app-excel.png) | ![PDF and images](docs/images/readme/en/app-pdf.png) |
| Excel: pick files, choose languages and output on the right | PDF: results per page; any page can be regenerated |
| ![CAD drawings](docs/images/readme/en/app-cad.png) | ![Tasks](docs/images/readme/en/app-tasks.png) |
| CAD: write-back options on the right | Tasks: run several at once; a stopped task can finish only what is left |

## Download and install

- macOS (Apple silicon): `Translator_macOS_arm64_<version>.dmg`, macOS 12.0 Monterey or later
- Windows (x64): `Translator_Windows_x64_<version>_Setup.exe`, Windows 10 or later

Download from the [releases page](https://github.com/OA-Creation/XL_Translator/releases/latest). The app checks for updates on launch and updates itself from Settings → Updates & about.

### macOS

Open the DMG and drag `Translator.app` into Applications. If macOS says the developer cannot be verified, choose Open Anyway under System Settings → Privacy & Security.

### Windows

Run `Setup.exe`. It installs for the current user and needs no administrator rights. If SmartScreen shows "Windows protected your PC", choose More info → Run anyway. If the WebView2 runtime is missing, the installer downloads it.

<details>
<summary>Verify the download</summary>

Each installer comes with a `.sha256` file of the same name.

```bash
# macOS
shasum -a 256 -c Translator_macOS_arm64_<version>.dmg.sha256
```

```powershell
# Windows: the hash should match the one in the .sha256 file
Get-FileHash "$env:USERPROFILE\Downloads\Translator_Windows_x64_<version>_Setup.exe" -Algorithm SHA256
```

</details>

## Feedback

Open an issue for general problems; for sensitive files, use Feedback at the bottom left of the app to send them privately. See the [pinned note](https://github.com/OA-Creation/XL_Translator/issues/632).

## AI agents

Translator works as an MCP server for Claude Code, Cursor, Claude Desktop and other agents, and as a command-line tool. Under Extensions → Agent access, click Copy setup instructions and send them to your agent. Manual setup and command-line use: [docs/MCP.md](docs/MCP.md).

## Development

The desktop shell uses Tauri 2 (Rust), the interface TypeScript, and the document engine Python. See the [architecture notes](docs/ARCHITECTURE.md) and the [checklist for adding a built-in file type](docs/ADDING_A_TRANSLATION_PAGE.md).

## License

[GPL-3.0](LICENSE) (version 3 only), with [two additional permissions](ADDITIONAL_PERMISSIONS.md). The extension interface `translator_adapter/` and the extension template `cli/adapter_template/` stay under MIT. <!-- gpl-start -->GPL-3.0 applies from the first version after V11.5.2 on. Earlier versions were released under MIT and stay under MIT.<!-- /gpl-start --> Third-party components: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
