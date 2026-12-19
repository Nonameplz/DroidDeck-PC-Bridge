#!/usr/bin/env bash
# DroidDeck (.sh plugin mode) Installer for DroidDeck-PC-Bridge Decky Loader Plugin
# Installs DroidDeck-PC-Bridge into ~/homebrew/plugins/DroidDeck-PC-Bridge/
# from a nearby DroidDeck-PC-Bridge-decky.zip or repository decky-plugin/ directory.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_NAME="DroidDeck-PC-Bridge"

detect_plugins_dir() {
  local cand
  for cand in \
    "${DECKY_PLUGINS_DIR:-}" \
    "${HOME}/homebrew/plugins" \
    "/root/homebrew/plugins" \
    "/home/deck/homebrew/plugins"; do
    if [[ -n "${cand}" && -d "${cand}" ]]; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done
  printf '%s\n' "${HOME}/homebrew/plugins"
}

PLUGINS_DIR="$(detect_plugins_dir)"
TARGET_DIR="${PLUGINS_DIR}/${PLUGIN_NAME}"
mkdir -p "${PLUGINS_DIR}"

find_zip() {
  local cand
  for cand in \
    "${SCRIPT_DIR}/${PLUGIN_NAME}-decky.zip" \
    "${SCRIPT_DIR}/../decky-plugin/${PLUGIN_NAME}-decky.zip" \
    "${HOME}/Storage/Download/DroidDeck-Bridge/${PLUGIN_NAME}-decky.zip" \
    "${HOME}/Storage/Download/${PLUGIN_NAME}-decky.zip"; do
    if [[ -f "${cand}" ]]; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done
  return 1
}

echo "[dd-bridge-install] Target Decky plugins directory: ${PLUGINS_DIR}"

if zip_file="$(find_zip)"; then
  echo "[dd-bridge-install] Installing from zip: ${zip_file}"
  rm -rf "${TARGET_DIR}"
  python3 - "${zip_file}" "${PLUGINS_DIR}" <<'PY'
import sys, zipfile
from pathlib import Path

zip_path = Path(sys.argv[1])
dest = Path(sys.argv[2])
with zipfile.ZipFile(zip_path, "r") as zf:
    zf.extractall(dest)
print(f"[dd-bridge-install] Extracted {len(zf.namelist())} files into {dest}")
PY
elif [[ -f "${SCRIPT_DIR}/../decky-plugin/main.py" && -f "${SCRIPT_DIR}/../decky-plugin/dist/index.js" ]]; then
  echo "[dd-bridge-install] Installing from local repository decky-plugin/"
  rm -rf "${TARGET_DIR}"
  mkdir -p "${TARGET_DIR}/py_modules" "${TARGET_DIR}/dist"
  cp "${SCRIPT_DIR}/../decky-plugin/plugin.json" "${TARGET_DIR}/"
  cp "${SCRIPT_DIR}/../decky-plugin/package.json" "${TARGET_DIR}/"
  cp "${SCRIPT_DIR}/../decky-plugin/main.py" "${TARGET_DIR}/"
  cp "${SCRIPT_DIR}/../decky-plugin/dist/index.js" "${TARGET_DIR}/dist/"
  cp "${SCRIPT_DIR}/../agent/dd_agent.py" "${TARGET_DIR}/py_modules/dd_agent.py"
else
  echo "[dd-bridge-install] ERROR: Neither ${PLUGIN_NAME}-decky.zip nor built decky-plugin/dist/index.js found." >&2
  echo "Run `ddbg deploy` from PC (or `python decky-plugin/scripts/build_package.py`) first." >&2
  exit 1
fi

chmod +x "${TARGET_DIR}/main.py" 2>/dev/null || true
echo "[dd-bridge-install] Installed ${PLUGIN_NAME} to ${TARGET_DIR}."

if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet plugin_loader 2>/dev/null; then
  systemctl restart plugin_loader || true
  echo "[dd-bridge-install] Restarted Decky plugin_loader service."
else
  echo "[dd-bridge-install] Please reload plugins in Decky Settings (or restart DroidDeck Game Mode)."
fi
