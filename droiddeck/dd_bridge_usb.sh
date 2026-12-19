#!/usr/bin/env bash
# One-click launcher: Start DroidDeck-PC-Bridge in USB loopback mode (127.0.0.1:18080)
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "${SCRIPT_DIR}/dd_bridge_control.sh" usb
