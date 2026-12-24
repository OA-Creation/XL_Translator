#!/bin/bash
# Runs on the Mac that has Tart. It only starts disposable virtual machines named e2e-translator-*;
# it installs nothing on the Mac, opens no window and changes no keychain. See README.md.
#   mac_host.sh check
#   mac_host.sh prepare <base machine or image>
#   mac_host.sh one <version> <update|counter>
#   mac_host.sh clean
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${E2E_OUT:?set E2E_OUT to an empty folder outside the repository}"
READY=e2e-translator-ready
SHARE="/Volumes/My Shared Files/e2e"

power() { pmset -g batt | grep -q "AC Power" || { echo "stopped: the Mac is on battery"; exit 3; }; }

exists() { tart list --source local --quiet | grep -qx "$1"; }

boot() { # name
  mkdir -p "$OUT/share"
  cp "$HERE"/{common.py,driver_macos.py,proxy_addon.py} "$OUT/share/"
  tart run "$1" --no-graphics --no-audio --no-clipboard --dir="e2e:$OUT/share" >"$OUT/$1.tart.txt" 2>&1 &
  for _ in $(seq 60); do
    if tart exec "$1" true 2>/dev/null; then return 0; fi
    sleep 2
  done
  echo "stopped: the machine did not answer"; return 1
}

drop() { # name; only machines made by this script
  case "$1" in e2e-translator-*) ;; *) echo "refused: $1"; return 1 ;; esac
  tart stop "$1" 2>/dev/null || true
  if exists "$1"; then tart delete "$1"; fi
}

case "${1:-}" in
check)
  power
  command -v tart; tart --version
  tart list
  df -h / | tail -1
  ;;
prepare)
  power
  if exists "$READY"; then echo "already prepared"; exit 0; fi
  tart clone "${2:?name a base machine from 'check'}" e2e-translator-building
  trap 'drop e2e-translator-building' EXIT
  boot e2e-translator-building
  tart exec e2e-translator-building /bin/zsh -lc '
    set -e
    command -v python3.12 >/dev/null || brew install --quiet python@3.12
    python3.12 -m venv ~/e2e-venv
    ~/e2e-venv/bin/pip install --quiet mitmproxy==12.1.2 certifi pyobjc-framework-ApplicationServices
    ~/e2e-venv/bin/python -c "from ApplicationServices import AXIsProcessTrusted; print(\"accessibility:\", AXIsProcessTrusted())"
    sw_vers -productVersion; sudo -n true && echo "sudo: ok"'
  tart stop e2e-translator-building
  tart clone e2e-translator-building "$READY"
  ;;
one)
  power
  version="${2:?version}"; mode="${3:?update or counter}"
  name="e2e-translator-$version-$mode"
  exists "$READY" || { echo "run prepare first"; exit 1; }
  drop "$name"
  trap 'drop "$name"' EXIT
  tart clone "$READY" "$name"
  boot "$name"
  code=0
  tart exec "$name" /bin/zsh -lc \
    "mkdir -p ~/e2e && cp '$SHARE'/*.py ~/e2e/ && cd ~/e2e && ~/e2e-venv/bin/python driver_macos.py --version $version --mode $mode --out ~/e2e-out; c=\$?; mkdir -p '$SHARE/$version-$mode'; cp -R ~/e2e-out/. '$SHARE/$version-$mode/'; exit \$c" \
    2>&1 | tee "$OUT/$version-$mode.txt" || code=$?
  echo "exit $code; results in $OUT/share/$version-$mode"
  exit "$code"
  ;;
clean)
  tart list --source local --quiet | grep '^e2e-translator-' | while read -r name; do drop "$name"; done
  ;;
*)
  sed -n '2,9p' "$0"; exit 2
  ;;
esac
