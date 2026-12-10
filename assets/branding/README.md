# App icon「文到 A」

A hand-written「文」top left, a blue「A」bottom right, and one curved arrow
carrying the Chinese over to the foreign letter, on the cool grey of the app's
sidebar (maple, 2026-12-04). Colours come from the app's「流光」theme.

| File | What it is |
| --- | --- |
| `app-icon.svg` | Full drawing, full-bleed 1024 square (48px and up). |
| `app-icon-small.svg` | Heavier drawing for 16–32px; also `ui/src/assets/brand-mark.svg`, the mark in the app's sidebar. |
| `app-icon-dark.svg` | Dark-appearance colours (the same as the dark layer colours in the Icon Composer document). |
| `app-icon.png` | 512px render with the rounded plate. |
| `app-icon-original.png` | The old default icon, kept for reference. |
| `../../src-tauri/icons/Translator.icon` | Icon Composer document for macOS 26: one SVG layer each for「文」, A and the arrow, light, dark and tinted colours and the Liquid Glass settings in `icon.json` (glass edges, soft shadow, a little translucency). |
| `../../src-tauri/icons/Assets.car` | `Translator.icon` compiled by actool (Xcode 26+). Committed, because the release build runs on macOS 15 where actool cannot compile `.icon`; Tauri copies it into the app and sets `CFBundleIconName`. `icon.icns` stays as the icon for macOS 12–15. `Assets.car.source-sha256` records which `Translator.icon` it came from. |
| `macos-renders/` | Apple's own renders (ictool) of every appearance and of the glass variants, plus what Finder shows; refreshed together with `Assets.car`. |

To change the drawing, edit `scripts/app_icon/wen_to_a_mark.py` and run, from the repository root:

```
python3 scripts/app_icon/wen_to_a_mark.py   # SVGs + Translator.icon (needs numpy)
python3 scripts/generate_app_icons.py       # src-tauri/icons/*.png/.icns/.ico and app-icon.png (Pillow only, any OS)
```

`tests/test_app_icon.py` fails when the files and the generator drift apart,
or when `Assets.car` is older than `Translator.icon`. On pull requests, the
`App icon` workflow (`.github/workflows/app-icon.yml`) runs the Ubuntu
source-vs-generator checks only (daily GitHub Mac CI is paused); to recompile
`Assets.car` with Xcode 26+ and refresh `macos-renders/`, run
`scripts/app_icon/macos_icon_previews.sh` locally on a Mac in an isolated
`git worktree` via `mac-ci-turn` and commit the updated files.
