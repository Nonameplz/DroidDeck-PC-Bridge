#!/usr/bin/env bash
# DroidDeck-PC-Bridge All-in-One Control Script for DroidDeck (.sh plugin mode)
# Usage:
#   ./dd_bridge_control.sh              # Interactive GUI (kdialog/zenity) or terminal menu
#   ./dd_bridge_control.sh lan          # Start / restart in Wi-Fi LAN mode (0.0.0.0 + Bearer Token)
#   ./dd_bridge_control.sh usb          # Start / restart in USB loopback mode (127.0.0.1)
#   ./dd_bridge_control.sh stop         # Stop agent and terminate active runs
#   ./dd_bridge_control.sh status       # Show status, LAN IP, Token, and PC connect command
#   ./dd_bridge_control.sh new-token    # Regenerate LAN Bearer Token and restart if in LAN mode
#   ./dd_bridge_control.sh kill-all     # Kill all active runs + run wineserver -k across prefixes
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="${DDBG_WORKSPACE:-${HOME}/.local/share/dd-bridge}"
SVC_DIR="${WORKSPACE}/service"
PID_FILE="${SVC_DIR}/agent.pid"
MODE_FILE="${SVC_DIR}/agent.mode"
PORT_FILE="${SVC_DIR}/agent.port"
TOKEN_FILE="${SVC_DIR}/agent.token"
LOG_FILE="${SVC_DIR}/agent.log"
PORT="${DDBG_PORT:-18080}"

mkdir -p "${SVC_DIR}"

find_agent_py() {
  local cand
  for cand in \
    "${SCRIPT_DIR}/dd_agent.py" \
    "${SCRIPT_DIR}/../agent/dd_agent.py" \
    "${HOME}/Storage/Download/DroidDeck-Bridge/dd_agent.py" \
    "/sdcard/Download/DroidDeck-Bridge/dd_agent.py"; do
    if [[ -f "${cand}" ]]; then
      printf '%s\n' "${cand}"
      return 0
    fi
  done
  return 1
}

notify_ui() {
  local title="$1"
  local msg="$2"
  printf '\n=== %s ===\n%s\n' "${title}" "${msg}"
  if [[ ! -t 1 && -n "${DISPLAY:-}" ]]; then
    if command -v kdialog >/dev/null 2>&1; then
      kdialog --title "${title}" --msgbox "${msg}" >/dev/null 2>&1 || true
    elif command -v zenity >/dev/null 2>&1; then
      zenity --info --title="${title}" --text="${msg}" --width=460 >/dev/null 2>&1 || true
    elif command -v notify-send >/dev/null 2>&1; then
      notify-send "${title}" "${msg}" >/dev/null 2>&1 || true
    fi
  fi
}

is_running() {
  if [[ ! -f "${PID_FILE}" ]]; then
    return 1
  fi
  local pid
  pid="$(cat "${PID_FILE}" 2>/dev/null || true)"
  if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
    return 0
  fi
  return 1
}

detect_lan_ip() {
  python3 - <<'PY' 2>/dev/null || true
import socket
for target in (("192.168.1.1", 80), ("10.0.0.1", 80), ("8.8.8.8", 80)):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.2)
        s.connect(target)
        ip = s.getsockname()[0]
        if ip and not ip.startswith(("127.", "169.254.")):
            print(ip)
            raise SystemExit(0)
    except OSError:
        pass
    finally:
        s.close()
PY
}

ensure_token() {
  local force_new="${1:-0}"
  if [[ "${force_new}" == "1" || ! -s "${TOKEN_FILE}" ]]; then
    python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > "${TOKEN_FILE}"
    chmod 600 "${TOKEN_FILE}" 2>/dev/null || true
  fi
  cat "${TOKEN_FILE}"
}

call_kill_all_api() {
  local port="${PORT}"
  [[ -f "${PORT_FILE}" ]] && port="$(cat "${PORT_FILE}" 2>/dev/null || echo "${PORT}")"
  local tok=""
  [[ -f "${TOKEN_FILE}" ]] && tok="$(cat "${TOKEN_FILE}" 2>/dev/null || true)"
  python3 - "${port}" "${tok}" <<'PY' 2>/dev/null || true
import sys, urllib.request
port, tok = sys.argv[1], sys.argv[2]
req = urllib.request.Request(f"http://127.0.0.1:{port}/api/runs/kill-all", method="POST", data=b"{}")
req.add_header("Content-Type", "application/json")
if tok:
    req.add_header("Authorization", f"Bearer {tok}")
try:
    with urllib.request.urlopen(req, timeout=3) as resp:
        print(resp.read().decode("utf-8", errors="replace"))
except Exception:
    pass
PY
}

stop_service() {
  local quiet="${1:-0}"
  call_kill_all_api >/dev/null || true
  if is_running; then
    local pid
    pid="$(cat "${PID_FILE}")"
    kill "${pid}" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      if ! kill -0 "${pid}" 2>/dev/null; then
        break
      fi
      sleep 0.2
    done
    if kill -0 "${pid}" 2>/dev/null; then
      kill -9 "${pid}" 2>/dev/null || true
    fi
  fi
  rm -f "${PID_FILE}"
  if [[ "${quiet}" != "1" ]]; then
    notify_ui "DroidDeck-PC-Bridge" "联调服务已停止，活跃测试任务已清理。"
  fi
}

start_service() {
  local mode="$1"
  local agent_py
  if ! agent_py="$(find_agent_py)"; then
    notify_ui "DroidDeck-PC-Bridge 错误" "未找到 dd_agent.py，请先在 PC 运行 ddbg deploy 下发。"
    exit 1
  fi

  stop_service 1

  local cmd=(python3 "${agent_py}" --port "${PORT}" --workspace "${WORKSPACE}")
  local tok=""
  if [[ "${mode}" == "lan" ]]; then
    tok="$(ensure_token 0)"
    cmd+=(--lan --token "${tok}")
  fi

  : > "${LOG_FILE}"
  nohup "${cmd[@]}" >> "${LOG_FILE}" 2>&1 < /dev/null &
  local pid=$!
  printf '%s\n' "${pid}" > "${PID_FILE}"
  printf '%s\n' "${mode}" > "${MODE_FILE}"
  printf '%s\n' "${PORT}" > "${PORT_FILE}"

  local ok=0
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/api/health', timeout=0.5).read()" >/dev/null 2>&1; then
      ok=1
      break
    fi
    if ! kill -0 "${pid}" 2>/dev/null; then
      break
    fi
    sleep 0.2
  done

  if [[ "${ok}" != "1" ]]; then
    local tail_log
    tail_log="$(tail -n 15 "${LOG_FILE}" 2>/dev/null || true)"
    rm -f "${PID_FILE}"
    notify_ui "DroidDeck-PC-Bridge 启动失败" "Agent 未能正常监听 :${PORT}\n\n${tail_log}"
    exit 1
  fi

  if [[ "${mode}" == "lan" ]]; then
    local ip
    ip="$(detect_lan_ip)"
    [[ -z "${ip}" ]] && ip="<手机IP>"
    notify_ui "DroidDeck-PC-Bridge (Wi-Fi LAN 已启动)" \
      "PID: ${pid}  端口: ${PORT}\n本机 IP: ${ip}\nBearer Token: ${tok}\n\nPC 连接命令:\nddbg connect http://${ip}:${PORT} --token ${tok}\n\n日志: ${LOG_FILE}"
  else
    notify_ui "DroidDeck-PC-Bridge (USB 模式已启动)" \
      "PID: ${pid}  监听: http://127.0.0.1:${PORT}\n请在 PC 连接 USB 后运行 ddbg doctor 或 ddbg ui。\n\n日志: ${LOG_FILE}"
  fi
}

kill_all_wine_fex() {
  call_kill_all_api >/dev/null || true
  local cleaned
  cleaned="$(python3 - "${WORKSPACE}" <<'PY'
import os, subprocess, sys
from pathlib import Path

ws = Path(sys.argv[1])
pfx_root = ws / "prefixes"
steam_compat = Path.home() / ".local" / "share" / "Steam" / "compatibilitytools.d"

wineservers = []
if steam_compat.is_dir():
    for d in sorted(steam_compat.iterdir()):
        for rel in ("files/bin-arm64/wineserver", "files/bin/wineserver"):
            cand = d / rel
            if cand.is_file():
                wineservers.append(str(cand))

count = 0
if pfx_root.is_dir() and wineservers:
    for entry in sorted(pfx_root.iterdir()):
        pfx = entry / "pfx"
        if not pfx.is_dir():
            continue
        env = os.environ.copy()
        env["WINEPREFIX"] = str(pfx)
        for ws_bin in wineservers[:2]:
            try:
                subprocess.run([ws_bin, "-k"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
            except Exception:
                pass
        count += 1
print(count)
PY
)"
  notify_ui "DroidDeck-PC-Bridge 进程清理完成" "已向所有活跃任务发送强杀，并清理 ${cleaned:-0} 个 Wine Prefix 的 wineserver。"
}

show_status() {
  if is_running; then
    local pid mode port ip tok msg
    pid="$(cat "${PID_FILE}")"
    mode="$(cat "${MODE_FILE}" 2>/dev/null || echo "usb")"
    port="$(cat "${PORT_FILE}" 2>/dev/null || echo "${PORT}")"
    if [[ "${mode}" == "lan" ]]; then
      ip="$(detect_lan_ip)"
      [[ -z "${ip}" ]] && ip="<手机IP>"
      tok="$(cat "${TOKEN_FILE}" 2>/dev/null || echo "(none)")"
      msg="状态: 运行中 (PID ${pid})\n模式: Wi-Fi 局域网 (0.0.0.0:${port})\n本机 IP: ${ip}\nToken: ${tok}\n\nPC 连接命令:\nddbg connect http://${ip}:${port} --token ${tok}"
    else
      msg="状态: 运行中 (PID ${pid})\n模式: USB 本地回环 (127.0.0.1:${port})"
    fi
    notify_ui "DroidDeck-PC-Bridge 状态" "${msg}"
  else
    notify_ui "DroidDeck-PC-Bridge 状态" "状态: 未运行\n工作区: ${WORKSPACE}"
  fi
}

interactive_menu() {
  local choice=""
  if [[ ! -t 0 && -n "${DISPLAY:-}" ]]; then
    if command -v kdialog >/dev/null 2>&1; then
      choice="$(kdialog --title "DroidDeck-PC-Bridge" --menu "请选择操作：" \
        lan "启动 Wi-Fi 局域网模式 (LAN + Token)" \
        usb "启动 USB 本地模式 (127.0.0.1)" \
        status "查看当前状态 / IP / Token" \
        new-token "刷新 LAN Bearer Token" \
        kill-all "一键强杀残留 Wine / FEX 进程" \
        stop "停止联调服务" 2>/dev/null || true)"
    elif command -v zenity >/dev/null 2>&1; then
      choice="$(zenity --list --title="DroidDeck-PC-Bridge" --text="请选择操作：" \
        --column="动作" --column="说明" --hide-column=1 --width=460 --height=320 \
        lan "启动 Wi-Fi 局域网模式 (LAN + Token)" \
        usb "启动 USB 本地模式 (127.0.0.1)" \
        status "查看当前状态 / IP / Token" \
        new-token "刷新 LAN Bearer Token" \
        kill-all "一键强杀残留 Wine / FEX 进程" \
        stop "停止联调服务" 2>/dev/null || true)"
    fi
  elif [[ -t 0 ]]; then
    printf '=== DroidDeck-PC-Bridge 控制面板 ===\n'
    printf '  1) 启动 Wi-Fi 局域网模式 (LAN + Token)\n'
    printf '  2) 启动 USB 本地模式 (127.0.0.1)\n'
    printf '  3) 查看当前状态 / IP / Token\n'
    printf '  4) 刷新 LAN Bearer Token\n'
    printf '  5) 一键强杀残留 Wine / FEX 进程\n'
    printf '  6) 停止联调服务\n'
    printf '请选择 [1-6]: '
    read -r pick || true
    case "${pick}" in
      1) choice="lan" ;;
      2) choice="usb" ;;
      3) choice="status" ;;
      4) choice="new-token" ;;
      5) choice="kill-all" ;;
      6) choice="stop" ;;
      *) exit 0 ;;
    esac
  else
    # Non-interactive fallback: toggle LAN start/stop
    if is_running; then
      choice="stop"
    else
      choice="lan"
    fi
  fi

  [[ -z "${choice}" ]] && exit 0
  dispatch "${choice}"
}

dispatch() {
  local action="$1"
  case "${action}" in
    lan)       start_service "lan" ;;
    usb)       start_service "usb" ;;
    stop)      stop_service 0 ;;
    status)    show_status ;;
    new-token)
      ensure_token 1 >/dev/null
      if is_running && [[ "$(cat "${MODE_FILE}" 2>/dev/null || true)" == "lan" ]]; then
        start_service "lan"
      else
        notify_ui "DroidDeck-PC-Bridge" "已生成新 Token: $(cat "${TOKEN_FILE}")"
      fi
      ;;
    kill-all)  kill_all_wine_fex ;;
    *)
      printf 'Usage: %s [lan|usb|stop|status|new-token|kill-all]\n' "$0" >&2
      exit 2
      ;;
  esac
}

if [[ $# -eq 0 ]]; then
  interactive_menu
else
  dispatch "$1"
fi
