#!/usr/bin/env bash
# One-click stopper: Stop DroidDeck-PC-Bridge agent and kill lingering Wine/FEX processes
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "${SCRIPT_DIR}/dd_bridge_control.sh" kill-all
exec bash "${SCRIPT_DIR}/dd_bridge_control.sh" stop
