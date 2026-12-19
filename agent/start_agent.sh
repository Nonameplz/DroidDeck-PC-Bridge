#!/usr/bin/env bash
# Usage:
#   ./start_agent.sh                 # USB loopback mode (127.0.0.1:18080, no auth)
#   ./start_agent.sh --lan           # Wi-Fi LAN mode (0.0.0.0:18080 + one-time Bearer Token)
#   ./start_agent.sh --lan --token MY_SECRET --port 18080
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "${SCRIPT_DIR}/dd_agent.py" "$@"
