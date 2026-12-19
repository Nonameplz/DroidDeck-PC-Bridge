#!/usr/bin/env bash
# Install DroidDeck-PC-Bridge as a standalone Desktop App on DroidDeck KDE Plasma
# Creates ~/Desktop/DroidDeck-PC-Bridge.desktop and ~/.local/share/applications/DroidDeck-PC-Bridge.desktop
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_HOME="${HOME}/.local/share/dd-bridge/app"
DESKTOP_DIR="${HOME}/Desktop"
APPS_MENU_DIR="${HOME}/.local/share/applications"

find_file() {
  local name="$1"
  local cand
  for cand in \
    "${SCRIPT_DIR}/${name}" \
    "${SCRIPT_DIR}/../agent/${name}" \
    "${SCRIPT_DIR}/../droiddeck/${name}" \
    "${HOME}/Storage/Download/DroidDeck-Bridge/${name}" \
    "/sdcard/Download/DroidDeck-Bridge/${name}"; do
    if [[ -f "${cand}" ]]; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done
  return 1
}

AGENT_SRC="$(find_file dd_agent.py || true)"
APP_SRC="$(find_file dd_bridge_app.py || true)"
ICON_SRC="$(find_file droiddeck-bridge.svg || true)"

if [[ -z "${AGENT_SRC}" || -z "${APP_SRC}" ]]; then
  echo "[dd-bridge-app] ERROR: dd_agent.py or dd_bridge_app.py not found." >&2
  echo "Run 'ddbg deploy' on PC first." >&2
  exit 1
fi

# Stop any older running dd_bridge_app.py / dd_agent.py so port 18080 is freed cleanly
python3 - <<'PY' 2>/dev/null || true
import urllib.request
try:
    req = urllib.request.Request("http://127.0.0.1:18088/ui/shutdown", method="POST", data=b"{}")
    urllib.request.urlopen(req, timeout=1).read()
except Exception:
    pass
PY
pkill -f "dd_bridge_app\.py" 2>/dev/null || true
pkill -f "dd_agent\.py" 2>/dev/null || true
sleep 1

mkdir -p "${APP_HOME}" "${DESKTOP_DIR}" "${APPS_MENU_DIR}"
cp "${AGENT_SRC}" "${APP_HOME}/dd_agent.py"
cp "${APP_SRC}" "${APP_HOME}/dd_bridge_app.py"
chmod +x "${APP_HOME}/dd_agent.py" "${APP_HOME}/dd_bridge_app.py"

ICON_LINE="utilities-terminal"
if [[ -n "${ICON_SRC}" ]]; then
  cp "${ICON_SRC}" "${APP_HOME}/droiddeck-bridge.svg"
  ICON_LINE="${APP_HOME}/droiddeck-bridge.svg"
fi

DESKTOP_CONTENT="[Desktop Entry]
Type=Application
Version=1.0
Name=DroidDeck Bridge
Name[zh_CN]=DroidDeck 联调助手
Comment=DroidDeck-PC-Bridge LAN/USB Proton Debugging Control Center
Comment[zh_CN]=DroidDeck-PC-Bridge 跨设备联调连接控制中心
Exec=/usr/bin/env python3 ${APP_HOME}/dd_bridge_app.py
Icon=${ICON_LINE}
Terminal=false
Categories=Development;Utility;
StartupNotify=true
"

printf '%s' "${DESKTOP_CONTENT}" > "${DESKTOP_DIR}/DroidDeck-PC-Bridge.desktop"
printf '%s' "${DESKTOP_CONTENT}" > "${APPS_MENU_DIR}/DroidDeck-PC-Bridge.desktop"
chmod +x "${DESKTOP_DIR}/DroidDeck-PC-Bridge.desktop" "${APPS_MENU_DIR}/DroidDeck-PC-Bridge.desktop"

if command -v gio >/dev/null 2>&1; then
  gio set "${DESKTOP_DIR}/DroidDeck-PC-Bridge.desktop" metadata::trusted true 2>/dev/null || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "${APPS_MENU_DIR}" 2>/dev/null || true
fi

echo "[dd-bridge-app] Installed Desktop App to:"
echo "  - ${DESKTOP_DIR}/DroidDeck-PC-Bridge.desktop"
echo "  - ${APPS_MENU_DIR}/DroidDeck-PC-Bridge.desktop"

if [[ -n "${DISPLAY:-}" && "${DDBG_NO_LAUNCH:-0}" != "1" ]]; then
  nohup python3 "${APP_HOME}/dd_bridge_app.py" >/dev/null 2>&1 < /dev/null &
  echo "[dd-bridge-app] Launched DroidDeck Bridge Desktop App."
fi
