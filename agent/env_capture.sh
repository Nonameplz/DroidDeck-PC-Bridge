#!/usr/bin/env bash
# Capture a real DroidDeck / Steam session environment snapshot for dd_agent.py.
# Usage in Steam launch options:
#   ~/Storage/Download/DroidDeck-Bridge/env_capture.sh %command%
# Or standalone in a DroidDeck terminal:
#   ~/Storage/Download/DroidDeck-Bridge/env_capture.sh
set -euo pipefail

WORKSPACE="${DDBG_WORKSPACE:-${HOME:-/root}/.local/share/dd-bridge}"
SNAPSHOT_PATH="${DDBG_SNAPSHOT_PATH:-${WORKSPACE}/env_snapshot.json}"
AGENT_URL="${DDBG_AGENT_URL:-http://127.0.0.1:${DDBG_PORT:-18080}}"
AGENT_TOKEN="${DDBG_TOKEN:-}"

mkdir -p "$(dirname "${SNAPSHOT_PATH}")"

DDBG_SNAPSHOT_PATH="${SNAPSHOT_PATH}" \
DDBG_AGENT_URL="${AGENT_URL}" \
DDBG_AGENT_TOKEN="${AGENT_TOKEN}" \
python3 - <<'PY' || true
import json
import os
from pathlib import Path
import urllib.request

EXACT_EXCLUDE = {
    "_",
    "SHLVL",
    "PWD",
    "OLDPWD",
    "PS1",
    "PS2",
    "PS3",
    "PS4",
    "PROMPT_COMMAND",
    "LS_COLORS",
    "TERM",
    "TERM_PROGRAM",
    "TERM_PROGRAM_VERSION",
    "TERM_SESSION_ID",
    "COLORTERM",
    "WINDOWID",
    "SHELL_SESSION_ID",
    "UID",
    "EUID",
    "PPID",
    "GROUPS",
    "RANDOM",
    "SECONDS",
    "LINENO",
    "HOSTNAME",
    "HOSTTYPE",
    "OSTYPE",
    "MACHTYPE",
    "COLUMNS",
    "LINES",
    # Per-run Proton/Steam overrides managed by dd_agent.py
    "SteamAppId",
    "SteamGameId",
    "STEAM_COMPAT_APP_ID",
    "STEAM_COMPAT_DATA_PATH",
    "PROTON_LOG",
    "PROTON_LOG_DIR",
    "WINEPREFIX",
    "WINEDEBUG",
}

PREFIX_EXCLUDE = (
    "DDBG_",
    "BASH_",
    "KONSOLE_",
    "SSH_",
    "GPG_",
    "HIST",
    "LESS_",
    "VSCODE_",
    "STEAM_FOSSILIZE_",
    "SteamTenfoot",
)

def should_keep(key: str) -> bool:
    if not key or key in EXACT_EXCLUDE:
        return False
    for prefix in PREFIX_EXCLUDE:
        if key.startswith(prefix):
            return False
    return True

captured = {k: v for k, v in sorted(os.environ.items()) if should_keep(k)}
out_path = Path(os.environ["DDBG_SNAPSHOT_PATH"])
tmp_path = out_path.with_suffix(".json.tmp")
tmp_path.write_text(json.dumps(captured, indent=2, ensure_ascii=False), encoding="utf-8")
os.replace(tmp_path, out_path)
print(f"[dd-env-capture] saved {len(captured)} variables to {out_path}", flush=True)

agent_url = os.environ.get("DDBG_AGENT_URL", "").rstrip("/")
if agent_url:
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("DDBG_AGENT_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{agent_url}/api/env/snapshot",
        data=json.dumps({"env": captured}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if 200 <= resp.status < 300:
                print(f"[dd-env-capture] synced snapshot to {agent_url}", flush=True)
    except Exception:
        # Agent may be stopped or require a token; disk snapshot is already saved.
        pass
PY

if [ "$#" -gt 0 ]; then
    exec "$@"
fi
