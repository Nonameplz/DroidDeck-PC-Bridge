#!/usr/bin/env bash
# One-click launcher: Start DroidDeck-PC-Bridge in Wi-Fi LAN mode (0.0.0.0 + Token)
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "${SCRIPT_DIR}/dd_bridge_control.sh" lan
