#!/usr/bin/env python3
"""DroidDeck-PC-Bridge Desktop App (dd_bridge_app.py).

Zero-dependency standalone desktop GUI application designed for the DroidDeck
KDE Plasma desktop. Embeds `dd_agent.py` directly and adapts automatically to
the best available GUI backend on the device:
  1. Native Qt window (PyQt6 / PySide6 / PyQt5)
  2. Native Tkinter window (python3-tk)
  3. Built-in Local Control WebApp (pure stdlib HTTP server + browser --app mode)
"""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import urllib.request
from typing import Any

DEFAULT_AGENT_PORT = 18080
DEFAULT_UI_PORT = 18088


def _load_dd_agent_module():
    here = Path(__file__).resolve().parent
    candidates = [
        here / "dd_agent.py",
        here.parent / "agent" / "dd_agent.py",
        Path.home() / "Storage" / "Download" / "DroidDeck-Bridge" / "dd_agent.py",
        Path("/sdcard/Download/DroidDeck-Bridge/dd_agent.py"),
    ]
    for cand in candidates:
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("ddbg_app_agent", str(cand))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise FileNotFoundError(
        "dd_agent.py not found next to dd_bridge_app.py or under ~/Storage/Download/DroidDeck-Bridge/"
    )


class BridgeController:
    """Thread-safe controller embedding dd_agent.py for the desktop app."""

    def __init__(
        self,
        *,
        workspace: Path | None = None,
        steam_dir: Path | None = None,
        mock: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._agent = _load_dd_agent_module()
        self._mock = mock

        if workspace is not None:
            self._workspace = workspace.resolve()
        elif mock:
            self._workspace = (Path.home() / ".dd-bridge-app-mock").resolve()
        else:
            self._workspace = (Path.home() / ".local" / "share" / "dd-bridge").resolve()
        self._workspace.mkdir(parents=True, exist_ok=True)

        self._steam_dir = (
            steam_dir.resolve()
            if steam_dir is not None
            else self._agent.detect_steam_dir(None)
        )
        self._settings_file = self._workspace / "app_settings.json"
        self._settings: dict[str, Any] = self._load_settings()

        self._state = None
        self._server = None
        self._server_thread: threading.Thread | None = None
        self._active_mode: str | None = None
        self._active_bind: str | None = None
        self._active_port: int | None = None
        self._last_error: str | None = None

    def _load_settings(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "mode": "lan",
            "port": DEFAULT_AGENT_PORT,
            "auto_start": True,
            "token": None,
        }
        if self._settings_file.is_file():
            try:
                raw = json.loads(self._settings_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    defaults.update(raw)
            except (OSError, ValueError):
                pass
        if defaults["mode"] not in ("usb", "lan"):
            defaults["mode"] = "lan"
        try:
            defaults["port"] = int(defaults["port"])
        except (TypeError, ValueError):
            defaults["port"] = DEFAULT_AGENT_PORT
        defaults["auto_start"] = bool(defaults.get("auto_start", True))
        return defaults

    def _save_settings(self) -> None:
        try:
            self._settings_file.write_text(
                json.dumps(self._settings, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _is_running_unlocked(self) -> bool:
        return (
            self._server is not None
            and self._server_thread is not None
            and self._server_thread.is_alive()
        )

    def _status_unlocked(self) -> dict[str, Any]:
        running = self._is_running_unlocked()
        mode = str(self._settings.get("mode", "lan"))
        port = self._active_port if (running and self._active_port is not None) else int(self._settings.get("port", DEFAULT_AGENT_PORT))
        bind = self._active_bind if (running and self._active_bind) else ("0.0.0.0" if mode == "lan" else "127.0.0.1")

        lan_ips = self._agent.detect_lan_ips()
        token = self._state.token if (running and self._state is not None) else self._settings.get("token")
        if mode != "lan":
            token = None

        primary_ip = lan_ips[0] if lan_ips else "<手机IP>"
        connect_cmd = (
            f"ddbg connect http://{primary_ip}:{port} --token {token}"
            if (mode == "lan" and token)
            else "ddbg connect usb"
        )

        active_runs = 0
        total_runs = 0
        recent_runs: list[dict[str, Any]] = []
        if self._state is not None:
            with self._state._runs_lock:
                all_runs = sorted(self._state.runs.values(), key=lambda r: r.started_at, reverse=True)
                total_runs = len(all_runs)
                active_runs = sum(1 for r in all_runs if r.status == "running")
                for r in all_runs[:8]:
                    d = r.to_dict()
                    recent_runs.append(
                        {
                            "run_id": d["run_id"],
                            "target": f"{d['app']}/{d['exe']}",
                            "status": d["status"],
                            "exit_code": d["exit_code"],
                            "duration_ms": d["duration_ms"],
                            "proton": d["proton"],
                        }
                    )

        protons = [p["name"] for p in self._agent.discover_protons(self._steam_dir, mock=self._mock)]
        wrappers_map = self._agent.detect_wrappers(self._steam_dir, mock=self._mock)
        wrappers = [k for k, v in wrappers_map.items() if v]

        return {
            "running": running,
            "mode": mode,
            "bind": bind,
            "port": port,
            "lan_ips": lan_ips,
            "primary_ip": primary_ip,
            "token": token,
            "connect_cmd": connect_cmd,
            "active_runs": active_runs,
            "total_runs": total_runs,
            "recent_runs": recent_runs,
            "protons": protons,
            "wrappers": wrappers,
            "auto_start": bool(self._settings.get("auto_start", True)),
            "version": getattr(self._agent, "AGENT_VERSION", "0.2.0"),
            "workspace": str(self._workspace),
            "mock": self._mock,
            "last_error": self._last_error,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_unlocked()

    def start(self, mode: str | None = None, port: int | None = None) -> dict[str, Any]:
        with self._lock:
            target_mode = (mode or str(self._settings.get("mode", "lan"))).strip().lower()
            if target_mode not in ("usb", "lan"):
                self._last_error = f"Invalid mode: {target_mode}"
                return self._status_unlocked()

            target_port = int(port) if port is not None else int(self._settings.get("port", DEFAULT_AGENT_PORT))
            if self._is_running_unlocked():
                if self._active_mode == target_mode and (target_port == 0 or self._active_port == target_port):
                    return self._status_unlocked()
                self._stop_unlocked()

            bind = "0.0.0.0" if target_mode == "lan" else "127.0.0.1"
            token: str | None = None
            if target_mode == "lan":
                token = (str(self._settings.get("token") or "")).strip() or secrets.token_urlsafe(24)

            self._settings["mode"] = target_mode
            if target_port > 0:
                self._settings["port"] = target_port
            if target_mode == "lan":
                self._settings["token"] = token
            self._save_settings()

            try:
                state = self._agent.AgentState(
                    workspace=self._workspace,
                    steam_dir=self._steam_dir,
                    token=token,
                    mock=self._mock,
                    lan_mode=(target_mode == "lan"),
                )
                server = self._agent.AgentHTTPServer((bind, target_port), state)
                actual_port = int(server.server_address[1])
                thread = threading.Thread(
                    target=server.serve_forever,
                    name="ddbg-desktop-agent",
                    daemon=True,
                )
                thread.start()

                self._state = state
                self._server = server
                self._server_thread = thread
                self._active_mode = target_mode
                self._active_bind = bind
                self._active_port = actual_port
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
            return self._status_unlocked()

    def _stop_unlocked(self) -> dict[str, Any]:
        if self._state is not None:
            try:
                self._state.kill_all_active()
            except Exception:
                pass
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass
            try:
                self._server.server_close()
            except Exception:
                pass
        if self._server_thread is not None:
            self._server_thread.join(timeout=3.0)
        self._server = None
        self._server_thread = None
        self._active_mode = None
        self._active_bind = None
        self._active_port = None
        return self._status_unlocked()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            return self._stop_unlocked()

    def set_mode(self, mode: str) -> dict[str, Any]:
        with self._lock:
            target = mode.strip().lower()
            if target not in ("usb", "lan"):
                self._last_error = f"Unsupported mode: {mode}"
                return self._status_unlocked()
            was_running = self._is_running_unlocked()
            prev_port = self._active_port if was_running else None
            self._settings["mode"] = target
            if target == "lan" and not self._settings.get("token"):
                self._settings["token"] = secrets.token_urlsafe(24)
            self._save_settings()
            if was_running:
                return self.start(mode=target, port=prev_port)
            return self._status_unlocked()

    def regenerate_token(self) -> dict[str, Any]:
        with self._lock:
            new_token = secrets.token_urlsafe(24)
            self._settings["token"] = new_token
            self._save_settings()
            if self._state is not None and self._active_mode == "lan":
                self._state.token = new_token
            return self._status_unlocked()

    def set_auto_start(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._settings["auto_start"] = bool(enabled)
            self._save_settings()
            return self._status_unlocked()

    def kill_all(self) -> dict[str, Any]:
        with self._lock:
            killed_runs: list[str] = []
            cleaned_prefixes = 0
            state = self._state or self._agent.AgentState(
                workspace=self._workspace,
                steam_dir=self._steam_dir,
                token=None,
                mock=self._mock,
            )
            try:
                killed_runs = state.kill_all_active()
            except Exception:
                pass
            protons = self._agent.discover_protons(self._steam_dir, mock=self._mock)
            primary_proton = protons[0] if protons else None
            if state.prefixes_dir.is_dir():
                for entry in sorted(state.prefixes_dir.iterdir()):
                    if entry.is_dir():
                        try:
                            state.kill_wineserver_for_prefix(entry, primary_proton)
                            cleaned_prefixes += 1
                        except Exception:
                            pass
            status = self._status_unlocked()
            status["killed_count"] = len(killed_runs)
            status["cleaned_prefixes"] = cleaned_prefixes
            return status

    def maybe_auto_start(self) -> None:
        if self._settings.get("auto_start", True):
            self.start()


# ---------------------------------------------------------------------------
# Backend 1: Native Qt (PyQt6 / PySide6 / PyQt5)
# ---------------------------------------------------------------------------

def _try_run_qt(controller: BridgeController) -> bool:
    qt_widgets = None
    qt_core = None
    for pkg in ("PyQt6", "PySide6", "PyQt5"):
        try:
            qt_widgets = __import__(f"{pkg}.QtWidgets", fromlist=["QApplication"])
            qt_core = __import__(f"{pkg}.QtCore", fromlist=["QTimer", "Qt"])
            break
        except ImportError:
            continue
    if qt_widgets is None or qt_core is None:
        return False

    QApplication = qt_widgets.QApplication
    QMainWindow = qt_widgets.QMainWindow
    QWidget = qt_widgets.QWidget
    QVBoxLayout = qt_widgets.QVBoxLayout
    QHBoxLayout = qt_widgets.QHBoxLayout
    QLabel = qt_widgets.QLabel
    QPushButton = qt_widgets.QPushButton
    QFrame = qt_widgets.QFrame
    QTextEdit = qt_widgets.QTextEdit
    QTimer = qt_core.QTimer

    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(
        """
        QMainWindow, QWidget { background-color: #0f141d; color: #e6edf7; font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; }
        QFrame#card { background-color: #171e2b; border: 1px solid #283449; border-radius: 10px; padding: 10px; }
        QPushButton { background-color: #222d40; border: 1px solid #354764; border-radius: 8px; padding: 10px 14px; font-size: 14px; font-weight: 600; color: #e6edf7; }
        QPushButton:hover { background-color: #2c3b54; }
        QPushButton#primary { background-color: #2563eb; border-color: #3b82f6; }
        QPushButton#primary:hover { background-color: #1d4ed8; }
        QPushButton#danger { background-color: #991b1b; border-color: #dc2626; }
        QPushButton#danger:hover { background-color: #b91c1c; }
        QPushButton#activeMode { background-color: #0ea5e9; color: #06131f; border-color: #38bdf8; }
        QTextEdit { background-color: #0b0f17; border: 1px solid #263246; border-radius: 8px; font-family: monospace; font-size: 12px; color: #cbd5e1; }
        """
    )

    win = QMainWindow()
    win.setWindowTitle("DroidDeck-PC-Bridge 联调控制中心")
    win.resize(680, 620)

    root = QWidget()
    layout = QVBoxLayout(root)
    layout.setContentsMargins(16, 16, 16, 16)
    layout.setSpacing(12)

    # Header card
    header_card = QFrame()
    header_card.setObjectName("card")
    h_lay = QVBoxLayout(header_card)
    lbl_title = QLabel("DroidDeck-PC-Bridge 联调控制中心")
    lbl_title.setStyleSheet("font-size: 18px; font-weight: 700;")
    lbl_status = QLabel("状态加载中...")
    lbl_status.setStyleSheet("font-size: 14px; color: #94a3b8;")
    lbl_env = QLabel("")
    lbl_env.setStyleSheet("font-size: 12px; color: #94a3b8;")
    h_lay.addWidget(lbl_title)
    h_lay.addWidget(lbl_status)
    h_lay.addWidget(lbl_env)
    layout.addWidget(header_card)

    # Controls row
    ctrl_row = QHBoxLayout()
    btn_toggle = QPushButton("启动联调服务")
    btn_toggle.setObjectName("primary")
    btn_lan = QPushButton("Wi-Fi 局域网 (LAN)")
    btn_usb = QPushButton("USB 本地回环")
    ctrl_row.addWidget(btn_toggle, 2)
    ctrl_row.addWidget(btn_lan, 1)
    ctrl_row.addWidget(btn_usb, 1)
    layout.addLayout(ctrl_row)

    # Connection card
    conn_card = QFrame()
    conn_card.setObjectName("card")
    c_lay = QVBoxLayout(conn_card)
    lbl_conn_head = QLabel("PC 连接信息")
    lbl_conn_head.setStyleSheet("font-size: 13px; color: #94a3b8; font-weight: 600;")
    lbl_ip = QLabel("IP: -")
    lbl_ip.setStyleSheet("font-size: 15px; font-family: monospace; color: #38bdf8; font-weight: 700;")
    lbl_token = QLabel("Token: -")
    lbl_token.setStyleSheet("font-size: 14px; font-family: monospace; color: #fde047;")
    lbl_cmd = QLabel("")
    lbl_cmd.setWordWrap(True)
    lbl_cmd.setStyleSheet("font-size: 12px; font-family: monospace; color: #e2e8f0; background: #0b0f17; padding: 8px; border-radius: 6px;")

    conn_btns = QHBoxLayout()
    btn_copy_cmd = QPushButton("复制连接命令")
    btn_copy_tok = QPushButton("复制 Token")
    btn_regen = QPushButton("刷新 Token")
    conn_btns.addWidget(btn_copy_cmd)
    conn_btns.addWidget(btn_copy_tok)
    conn_btns.addWidget(btn_regen)

    c_lay.addWidget(lbl_conn_head)
    c_lay.addWidget(lbl_ip)
    c_lay.addWidget(lbl_token)
    c_lay.addWidget(lbl_cmd)
    c_lay.addLayout(conn_btns)
    layout.addWidget(conn_card)

    # Recent runs box
    runs_box = QTextEdit()
    runs_box.setReadOnly(True)
    runs_box.setMaximumHeight(140)
    layout.addWidget(runs_box)

    # Bottom actions
    foot_row = QHBoxLayout()
    btn_kill = QPushButton("一键强杀残留 Wine / FEX 进程")
    btn_kill.setObjectName("danger")
    lbl_toast = QLabel("")
    lbl_toast.setStyleSheet("font-size: 12px; color: #4ade80;")
    foot_row.addWidget(btn_kill)
    foot_row.addWidget(lbl_toast, 1)
    layout.addLayout(foot_row)

    win.setCentralWidget(root)
    last_state: dict[str, Any] = {}

    def _refresh() -> None:
        nonlocal last_state
        st = controller.get_status()
        last_state = st
        running = st["running"]
        mode = st["mode"]
        if running:
            lbl_status.setText(
                f"● 运行中  |  {mode.upper()}  |  http://{st['bind']}:{st['port']}  |  活跃任务: {st['active_runs']}/{st['total_runs']}"
            )
            lbl_status.setStyleSheet("font-size: 14px; color: #4ade80; font-weight: 700;")
            btn_toggle.setText("停止联调服务")
        else:
            lbl_status.setText("○ 已停止  |  点击左侧按钮启动联调服务")
            lbl_status.setStyleSheet("font-size: 14px; color: #94a3b8;")
            btn_toggle.setText("启动联调服务")

        protons = ", ".join(st["protons"][:2]) or "无"
        wrappers = ", ".join(st["wrappers"]) or "none"
        lbl_env.setText(f"Agent v{st['version']}  ·  Proton: {protons}  ·  Wrappers: {wrappers}")

        btn_lan.setObjectName("activeMode" if mode == "lan" else "")
        btn_usb.setObjectName("activeMode" if mode == "usb" else "")
        btn_lan.style().unpolish(btn_lan)
        btn_lan.style().polish(btn_lan)
        btn_usb.style().unpolish(btn_usb)
        btn_usb.style().polish(btn_usb)

        if mode == "lan":
            ips = ", ".join(f"{ip}:{st['port']}" for ip in st["lan_ips"]) or f"<未检测到局域网IP>:{st['port']}"
            lbl_ip.setText(f"局域网地址: http://{ips}")
            lbl_token.setText(f"Bearer Token: {st['token'] or '(启动后生成)'}")
            lbl_cmd.setText(st["connect_cmd"] or "")
        else:
            lbl_ip.setText(f"USB 本地回环: http://127.0.0.1:{st['port']}")
            lbl_token.setText("鉴权: 已关闭（仅限本机 USB adb forward）")
            lbl_cmd.setText("ddbg connect usb")

        if st["last_error"]:
            lbl_toast.setText(f"错误: {st['last_error']}")
            lbl_toast.setStyleSheet("font-size: 12px; color: #fca5a5;")

        recent = st.get("recent_runs") or []
        if recent:
            lines = [
                f"[{r['status']:<9}] {r['target']}  exit={r['exit_code']}  {r['duration_ms']/1000:.1f}s  ({r['proton']})"
                for r in recent
            ]
            runs_box.setPlainText("\n".join(lines))
        else:
            runs_box.setPlainText("暂无运行记录 — 在 PC 端运行 ddbg ui 或 ddbg run 即可在此查看实时任务。")

    def _set_toast(msg: str) -> None:
        lbl_toast.setText(msg)
        lbl_toast.setStyleSheet("font-size: 12px; color: #4ade80;")

    btn_toggle.clicked.connect(lambda: (controller.stop() if last_state.get("running") else controller.start(), _refresh()))
    btn_lan.clicked.connect(lambda: (controller.set_mode("lan"), _set_toast("已切换到 Wi-Fi LAN 模式"), _refresh()))
    btn_usb.clicked.connect(lambda: (controller.set_mode("usb"), _set_toast("已切换到 USB 本地模式"), _refresh()))
    btn_regen.clicked.connect(lambda: (controller.regenerate_token(), _set_toast("已刷新 Bearer Token"), _refresh()))
    btn_copy_cmd.clicked.connect(lambda: (app.clipboard().setText(last_state.get("connect_cmd") or ""), _set_toast("已复制 PC 连接命令")))
    btn_copy_tok.clicked.connect(lambda: (app.clipboard().setText(last_state.get("token") or ""), _set_toast("已复制 Token")))

    def _on_kill() -> None:
        res = controller.kill_all()
        _set_toast(f"已强杀 {res.get('killed_count', 0)} 个任务，清理 {res.get('cleaned_prefixes', 0)} 个 Prefix")
        _refresh()

    btn_kill.clicked.connect(_on_kill)

    timer = QTimer()
    timer.timeout.connect(_refresh)
    timer.start(2000)

    controller.maybe_auto_start()
    _refresh()
    win.show()

    def _on_about_to_quit() -> None:
        controller.stop()

    app.aboutToQuit.connect(_on_about_to_quit)
    app.exec()
    return True


# ---------------------------------------------------------------------------
# Backend 2: Native Tkinter
# ---------------------------------------------------------------------------

def _try_run_tk(controller: BridgeController) -> bool:
    try:
        import tkinter as tk
    except ImportError:
        return False

    try:
        root = tk.Tk()
    except Exception:
        return False

    root.title("DroidDeck-PC-Bridge 联调控制中心")
    root.geometry("680x580")
    root.configure(bg="#0f141d")

    card_bg = "#171e2b"
    fg = "#e6edf7"
    muted = "#94a3b8"

    status_var = tk.StringVar(value="状态加载中...")
    env_var = tk.StringVar(value="")
    ip_var = tk.StringVar(value="IP: -")
    token_var = tk.StringVar(value="Token: -")
    cmd_var = tk.StringVar(value="")
    toast_var = tk.StringVar(value="")
    last_state: dict[str, Any] = {}

    header = tk.Frame(root, bg=card_bg, padx=14, pady=12)
    header.pack(fill="x", padx=14, pady=(14, 8))
    tk.Label(header, text="DroidDeck-PC-Bridge 联调控制中心", bg=card_bg, fg=fg, font=("sans-serif", 15, "bold")).pack(anchor="w")
    lbl_status = tk.Label(header, textvariable=status_var, bg=card_bg, fg="#4ade80", font=("sans-serif", 11, "bold"))
    lbl_status.pack(anchor="w", pady=(4, 2))
    tk.Label(header, textvariable=env_var, bg=card_bg, fg=muted, font=("sans-serif", 9)).pack(anchor="w")

    btn_row = tk.Frame(root, bg="#0f141d")
    btn_row.pack(fill="x", padx=14, pady=6)
    btn_toggle = tk.Button(btn_row, text="启动联调服务", bg="#2563eb", fg="white", relief="flat", padx=14, pady=8, font=("sans-serif", 11, "bold"))
    btn_lan = tk.Button(btn_row, text="Wi-Fi 局域网", bg="#222d40", fg=fg, relief="flat", padx=12, pady=8, font=("sans-serif", 10, "bold"))
    btn_usb = tk.Button(btn_row, text="USB 本地", bg="#222d40", fg=fg, relief="flat", padx=12, pady=8, font=("sans-serif", 10, "bold"))
    btn_toggle.pack(side="left", fill="x", expand=True, padx=(0, 6))
    btn_lan.pack(side="left", padx=4)
    btn_usb.pack(side="left", padx=(4, 0))

    conn = tk.Frame(root, bg=card_bg, padx=14, pady=12)
    conn.pack(fill="x", padx=14, pady=6)
    tk.Label(conn, text="PC 连接信息", bg=card_bg, fg=muted, font=("sans-serif", 10, "bold")).pack(anchor="w")
    tk.Label(conn, textvariable=ip_var, bg=card_bg, fg="#38bdf8", font=("monospace", 12, "bold")).pack(anchor="w", pady=(4, 2))
    tk.Label(conn, textvariable=token_var, bg=card_bg, fg="#fde047", font=("monospace", 11)).pack(anchor="w", pady=2)
    tk.Label(conn, textvariable=cmd_var, bg="#0b0f17", fg="#e2e8f0", font=("monospace", 10), padx=8, pady=6, wraplength=610, justify="left").pack(fill="x", pady=(6, 8))

    cbtns = tk.Frame(conn, bg=card_bg)
    cbtns.pack(fill="x")

    def _copy(text: str, label: str) -> None:
        root.clipboard_clear()
        root.clipboard_append(text)
        toast_var.set(f"已复制 {label}")

    tk.Button(cbtns, text="复制连接命令", bg="#222d40", fg=fg, relief="flat", padx=10, pady=6, command=lambda: _copy(last_state.get("connect_cmd") or "", "连接命令")).pack(side="left", padx=(0, 6))
    tk.Button(cbtns, text="复制 Token", bg="#222d40", fg=fg, relief="flat", padx=10, pady=6, command=lambda: _copy(last_state.get("token") or "", "Token")).pack(side="left", padx=6)
    tk.Button(cbtns, text="刷新 Token", bg="#222d40", fg=fg, relief="flat", padx=10, pady=6, command=lambda: (controller.regenerate_token(), toast_var.set("已刷新 Token"), _refresh())).pack(side="left", padx=6)

    runs_txt = tk.Text(root, height=7, bg="#0b0f17", fg="#cbd5e1", relief="flat", font=("monospace", 9), padx=8, pady=6)
    runs_txt.pack(fill="both", expand=True, padx=14, pady=6)

    foot = tk.Frame(root, bg="#0f141d")
    foot.pack(fill="x", padx=14, pady=(4, 14))

    def _on_kill() -> None:
        res = controller.kill_all()
        toast_var.set(f"已强杀 {res.get('killed_count', 0)} 个任务 · 清理 {res.get('cleaned_prefixes', 0)} 个 Prefix")
        _refresh()

    tk.Button(foot, text="一键强杀残留 Wine / FEX", bg="#991b1b", fg="white", relief="flat", padx=12, pady=8, font=("sans-serif", 10, "bold"), command=_on_kill).pack(side="left")
    tk.Label(foot, textvariable=toast_var, bg="#0f141d", fg="#4ade80", font=("sans-serif", 10)).pack(side="left", padx=12)

    def _refresh() -> None:
        nonlocal last_state
        st = controller.get_status()
        last_state = st
        running = st["running"]
        mode = st["mode"]
        if running:
            status_var.set(f"● 运行中 | {mode.upper()} | http://{st['bind']}:{st['port']} | 活跃任务: {st['active_runs']}/{st['total_runs']}")
            lbl_status.configure(fg="#4ade80")
            btn_toggle.configure(text="停止联调服务", bg="#475569")
        else:
            status_var.set("○ 已停止 | 点击启动联调服务")
            lbl_status.configure(fg=muted)
            btn_toggle.configure(text="启动联调服务", bg="#2563eb")

        btn_lan.configure(bg="#0ea5e9" if mode == "lan" else "#222d40", fg="#06131f" if mode == "lan" else fg)
        btn_usb.configure(bg="#0ea5e9" if mode == "usb" else "#222d40", fg="#06131f" if mode == "usb" else fg)
        env_var.set(f"Agent v{st['version']} · Proton: {', '.join(st['protons'][:2]) or '无'} · Wrappers: {', '.join(st['wrappers']) or 'none'}")

        if mode == "lan":
            ips = ", ".join(f"{ip}:{st['port']}" for ip in st["lan_ips"]) or f"<未检测到局域网IP>:{st['port']}"
            ip_var.set(f"局域网地址: http://{ips}")
            token_var.set(f"Bearer Token: {st['token'] or '(启动后生成)'}")
            cmd_var.set(st["connect_cmd"] or "")
        else:
            ip_var.set(f"USB 本地回环: http://127.0.0.1:{st['port']}")
            token_var.set("鉴权: 已关闭（仅限本机 USB）")
            cmd_var.set("ddbg connect usb")

        runs_txt.configure(state="normal")
        runs_txt.delete("1.0", "end")
        recent = st.get("recent_runs") or []
        if recent:
            for r in recent:
                runs_txt.insert("end", f"[{r['status']:<9}] {r['target']} exit={r['exit_code']} {r['duration_ms']/1000:.1f}s\n")
        else:
            runs_txt.insert("end", "暂无运行记录 — 在 PC 端运行 ddbg ui 或 ddbg run 即可在此查看实时任务。\n")
        runs_txt.configure(state="disabled")

    btn_toggle.configure(command=lambda: (controller.stop() if last_state.get("running") else controller.start(), _refresh()))
    btn_lan.configure(command=lambda: (controller.set_mode("lan"), toast_var.set("已切至 Wi-Fi LAN"), _refresh()))
    btn_usb.configure(command=lambda: (controller.set_mode("usb"), toast_var.set("已切至 USB 本地"), _refresh()))

    def _tick() -> None:
        _refresh()
        root.after(2000, _tick)

    def _on_close() -> None:
        controller.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    controller.maybe_auto_start()
    _tick()
    root.mainloop()
    return True


# ---------------------------------------------------------------------------
# Backend 3: Built-in Local Control WebApp (100% zero-dependency fallback)
# ---------------------------------------------------------------------------

CONTROL_WEB_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>DroidDeck-PC-Bridge 联调控制中心</title>
<style>
  :root {
    --bg: #0e131c; --card: #171f2e; --card2: #101622; --border: #29364d;
    --text: #e8effa; --muted: #94a3b8; --green: #22c55e; --blue: #38bdf8;
    --yellow: #fde047; --red: #ef4444; --primary: #2563eb;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; padding: 16px; }
  .wrap { max-width: 720px; margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }
  h1 { margin: 0; font-size: 19px; }
  .pill { font-size: 13px; font-weight: 700; padding: 4px 10px; border-radius: 999px; }
  .pill-on { background: rgba(34,197,94,0.18); color: var(--green); }
  .pill-off { background: rgba(148,163,184,0.18); color: var(--muted); }
  .sub { font-size: 12px; color: var(--muted); margin-top: 6px; }
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; }
  button { flex: 1; min-width: 120px; padding: 12px 14px; border-radius: 9px; border: 1px solid #354764; background: #212c40; color: var(--text); font-size: 14px; font-weight: 600; cursor: pointer; }
  button:hover { background: #2b3a54; }
  button.primary { background: var(--primary); border-color: #3b82f6; }
  button.active { background: var(--blue); color: #06131f; border-color: var(--blue); }
  button.danger { background: #991b1b; border-color: #dc2626; }
  .mono-box { background: var(--card2); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-family: ui-monospace, Consolas, monospace; word-break: break-all; margin-top: 6px; }
  .ip { color: var(--blue); font-size: 16px; font-weight: 700; }
  .tok { color: var(--yellow); font-size: 15px; margin-top: 6px; }
  .cmd { color: #dbe7f8; font-size: 12.5px; margin-top: 8px; padding-top: 8px; border-top: 1px dashed var(--border); }
  .runs { max-height: 180px; overflow: auto; font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: #cbd5e1; }
  .run-item { padding: 5px 0; border-bottom: 1px solid rgba(41,54,77,0.5); display: flex; justify-content: space-between; gap: 8px; }
  .toast { min-height: 20px; font-size: 13px; color: var(--green); }
  .err { color: #fca5a5; font-size: 12px; margin-top: 6px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="head">
      <h1>DroidDeck-PC-Bridge 联调控制中心</h1>
      <span id="statusPill" class="pill pill-off">○ 加载中</span>
    </div>
    <div id="envLine" class="sub">正在读取设备环境...</div>
    <div id="errLine" class="err"></div>
  </div>

  <div class="btn-row">
    <button id="toggleBtn" class="primary" onclick="toggleRun()">启动联调服务</button>
    <button id="lanBtn" onclick="switchMode('lan')">Wi-Fi 局域网 (LAN)</button>
    <button id="usbBtn" onclick="switchMode('usb')">USB 本地回环</button>
  </div>

  <div class="card">
    <div style="font-size:13px;color:var(--muted);font-weight:600;">PC 连接信息</div>
    <div class="mono-box">
      <div id="ipText" class="ip">-</div>
      <div id="tokText" class="tok">-</div>
      <div id="cmdText" class="cmd">-</div>
    </div>
    <div class="btn-row" style="margin-top:10px;">
      <button onclick="copyField('connect_cmd', 'PC 连接命令')">复制连接命令</button>
      <button onclick="copyField('token', 'Bearer Token')">复制 Token</button>
      <button onclick="apiPost('/ui/token/regenerate', {}, '已刷新 Bearer Token')">刷新 Token</button>
    </div>
  </div>

  <div class="card">
    <div class="head" style="margin-bottom:6px;">
      <span style="font-size:13px;color:var(--muted);font-weight:600;">最近运行任务</span>
      <span id="runCount" style="font-size:12px;color:var(--muted);">0 / 0</span>
    </div>
    <div id="runsBox" class="runs">暂无运行记录</div>
  </div>

  <div class="btn-row">
    <button class="danger" onclick="killAll()">一键强杀残留 Wine / FEX 进程</button>
    <button onclick="quitApp()">停止服务并退出应用</button>
  </div>
  <div id="toast" class="toast"></div>
</div>

<script>
  let state = null;
  function showToast(msg) {
    document.getElementById('toast').textContent = msg;
  }
  function render(st) {
    state = st;
    const pill = document.getElementById('statusPill');
    const toggleBtn = document.getElementById('toggleBtn');
    if (st.running) {
      pill.textContent = `● 运行中 (${st.mode.toUpperCase()} :${st.port})`;
      pill.className = 'pill pill-on';
      toggleBtn.textContent = '停止联调服务';
      toggleBtn.className = '';
    } else {
      pill.textContent = '○ 已停止';
      pill.className = 'pill pill-off';
      toggleBtn.textContent = '启动联调服务';
      toggleBtn.className = 'primary';
    }
    document.getElementById('lanBtn').className = st.mode === 'lan' ? 'active' : '';
    document.getElementById('usbBtn').className = st.mode === 'usb' ? 'active' : '';
    document.getElementById('envLine').textContent =
      `Agent v${st.version} · Proton: ${(st.protons || []).slice(0,2).join(', ') || '无'} · Wrappers: ${(st.wrappers || []).join(', ') || 'none'}`;
    document.getElementById('errLine').textContent = st.last_error ? `错误: ${st.last_error}` : '';
    if (st.mode === 'lan') {
      const ips = (st.lan_ips || []).map(ip => `http://${ip}:${st.port}`).join('  /  ') || `http://<手机IP>:${st.port}`;
      document.getElementById('ipText').textContent = ips;
      document.getElementById('tokText').textContent = `Token: ${st.token || '(启动后生成)'}`;
      document.getElementById('cmdText').textContent = st.connect_cmd || '';
    } else {
      document.getElementById('ipText').textContent = `http://127.0.0.1:${st.port} (USB 本地回环)`;
      document.getElementById('tokText').textContent = '鉴权: 已关闭（仅本机 adb forward 可访问）';
      document.getElementById('cmdText').textContent = 'ddbg connect usb';
    }
    document.getElementById('runCount').textContent = `活跃 ${st.active_runs} / 总计 ${st.total_runs}`;
    const box = document.getElementById('runsBox');
    if (!st.recent_runs || st.recent_runs.length === 0) {
      box.textContent = '暂无运行记录 — 在 PC 端启动 ddbg ui 或 ddbg run 即可实时显示。';
    } else {
      box.innerHTML = st.recent_runs.map(r =>
        `<div class="run-item"><span>[${r.status}] ${r.target}</span><span>exit=${r.exit_code ?? '-'} · ${(r.duration_ms/1000).toFixed(1)}s</span></div>`
      ).join('');
    }
  }
  async function refresh() {
    try {
      const res = await fetch('/ui/status');
      render(await res.json());
    } catch {}
  }
  async function apiPost(path, body, okMsg) {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json();
    render(data);
    if (okMsg) showToast(okMsg);
    return data;
  }
  async function toggleRun() {
    if (state && state.running) {
      await apiPost('/ui/stop', {}, '联调服务已停止');
    } else {
      await apiPost('/ui/start', {}, '联调服务已启动');
    }
  }
  async function switchMode(m) {
    await apiPost('/ui/mode', { mode: m }, m === 'lan' ? '已切至 Wi-Fi 局域网模式' : '已切至 USB 本地模式');
  }
  async function killAll() {
    const d = await apiPost('/ui/kill-all', {});
    showToast(`已强杀 ${d.killed_count || 0} 个任务 · 清理 ${d.cleaned_prefixes || 0} 个 Prefix`);
  }
  async function copyField(key, label) {
    const val = (state && state[key]) || '';
    if (!val) return;
    try {
      await navigator.clipboard.writeText(val);
      showToast(`已复制 ${label}`);
    } catch {
      showToast(`请手动长按复制 ${label}`);
    }
  }
  async function quitApp() {
    showToast('正在停止服务并关闭...');
    try { await fetch('/ui/shutdown', { method: 'POST' }); } catch {}
    window.close();
  }
  refresh();
  setInterval(refresh, 2000);
</script>
</body>
</html>
"""


class ControlWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], controller: BridgeController) -> None:
        self.controller = controller
        self.shutdown_requested = threading.Event()
        super().__init__(server_address, _ControlWebHandler)


class _ControlWebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ControlWebServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args) -> None:
        pass

    def _send_bytes(self, status: int, content_type: str, raw: bytes) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_json(self, status: int, payload: object) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        data = self.rfile.read(length)
        try:
            obj = json.loads(data.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except ValueError:
            return {}

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", CONTROL_WEB_HTML.encode("utf-8"))
            return
        if self.path == "/ui/status":
            self._send_json(HTTPStatus.OK, self.server.controller.get_status())
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:
        ctrl = self.server.controller
        body = self._read_json()
        if self.path == "/ui/start":
            self._send_json(HTTPStatus.OK, ctrl.start(mode=body.get("mode"), port=body.get("port")))
            return
        if self.path == "/ui/stop":
            self._send_json(HTTPStatus.OK, ctrl.stop())
            return
        if self.path == "/ui/mode":
            self._send_json(HTTPStatus.OK, ctrl.set_mode(str(body.get("mode") or "lan")))
            return
        if self.path == "/ui/token/regenerate":
            self._send_json(HTTPStatus.OK, ctrl.regenerate_token())
            return
        if self.path == "/ui/auto-start":
            self._send_json(HTTPStatus.OK, ctrl.set_auto_start(bool(body.get("enabled", True))))
            return
        if self.path == "/ui/kill-all":
            self._send_json(HTTPStatus.OK, ctrl.kill_all())
            return
        if self.path == "/ui/shutdown":
            ctrl.stop()
            self._send_json(HTTPStatus.OK, {"ok": True})
            self.server.shutdown_requested.set()
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})


def _launch_app_browser(url: str) -> None:
    """Open the local control UI in standalone app-window mode if a browser is available."""
    chromium_bins = ("chromium", "chromium-browser", "google-chrome", "brave-browser", "microsoft-edge")
    for name in chromium_bins:
        exe = shutil.which(name)
        if exe:
            cmd = [exe, f"--app={url}", "--window-size=720,760"]
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                cmd.append("--no-sandbox")
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return

    for name in ("falkon", "firefox", "xdg-open"):
        exe = shutil.which(name)
        if exe:
            subprocess.Popen([exe, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return


def _is_existing_ui_alive(ui_port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{ui_port}/ui/status", timeout=0.4) as resp:
            return resp.status == 200
    except Exception:
        return False


def run_web_backend(controller: BridgeController, ui_port: int = DEFAULT_UI_PORT, open_window: bool = True) -> None:
    url = f"http://127.0.0.1:{ui_port}"
    if ui_port > 0 and _is_existing_ui_alive(ui_port):
        if open_window:
            _launch_app_browser(url)
        return

    controller.maybe_auto_start()
    web_server = ControlWebServer(("127.0.0.1", ui_port), controller)
    actual_url = f"http://127.0.0.1:{web_server.server_address[1]}"
    print(f"DroidDeck-PC-Bridge Desktop Control UI listening on {actual_url}", flush=True)

    def _handle_sig(_sig, _frame) -> None:
        controller.stop()
        threading.Thread(target=web_server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    if open_window:
        _launch_app_browser(actual_url)

    try:
        web_server.serve_forever()
    finally:
        controller.stop()
        web_server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DroidDeck-PC-Bridge standalone desktop control app.")
    parser.add_argument(
        "--backend",
        choices=("auto", "qt", "tk", "web"),
        default="auto",
        help="GUI backend to use (default: auto -> Qt -> Tk -> local WebApp).",
    )
    parser.add_argument("--ui-port", type=int, default=DEFAULT_UI_PORT, help="Local WebApp fallback port.")
    parser.add_argument("--no-browser", action="store_true", help="Do not launch browser in web backend mode.")
    parser.add_argument("--mock", action="store_true", help="Run embedded agent in offline mock mode.")
    parser.add_argument("--workspace", default=None, help="Override dd-bridge workspace path.")
    args = parser.parse_args(argv)

    ws = Path(args.workspace).expanduser() if args.workspace else None
    controller = BridgeController(workspace=ws, mock=args.mock)

    if args.backend == "qt":
        if not _try_run_qt(controller):
            print("Qt backend (PyQt6/PySide6/PyQt5) unavailable.", file=sys.stderr)
            return 1
        return 0
    if args.backend == "tk":
        if not _try_run_tk(controller):
            print("Tkinter backend unavailable.", file=sys.stderr)
            return 1
        return 0
    if args.backend == "web":
        run_web_backend(controller, ui_port=args.ui_port, open_window=not args.no_browser)
        return 0

    # Auto mode: prefer native Qt, then native Tk, then zero-dependency local WebApp
    if _try_run_qt(controller):
        return 0
    if _try_run_tk(controller):
        return 0
    run_web_backend(controller, ui_port=args.ui_port, open_window=not args.no_browser)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
