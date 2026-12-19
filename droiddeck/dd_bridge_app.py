#!/usr/bin/env python3
"""DroidDeck-PC-Bridge Desktop App & Exe Launcher (dd_bridge_app.py).

Zero-dependency standalone desktop GUI application for DroidDeck KDE Plasma.
Combines:
  1. Exe Launcher: run Windows .exe profiles tuned via PC Web UI / MCP directly
     on the phone (no PC required), and create standalone Desktop shortcuts.
  2. Bridge Control: start/stop the embedded dd_agent.py server, switch USB/LAN
     mode, view IP & Bearer Token, and kill lingering Wine/FEX processes.

Automatically selects the best available GUI backend:
  Native Qt (PyQt6/PySide6/PyQt5) -> Native Tkinter -> Built-in Local WebApp.
Also supports `--launch <profile_id>` for direct desktop shortcut execution.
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
import time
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
    """Thread-safe controller embedding dd_agent.py for both Bridge & Exe Launcher."""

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

        self._state = self._agent.AgentState(
            workspace=self._workspace,
            steam_dir=self._steam_dir,
            token=None,
            mock=self._mock,
            lan_mode=False,
        )
        self._server = None
        self._server_thread: threading.Thread | None = None
        self._active_mode: str | None = None
        self._active_bind: str | None = None
        self._active_port: int | None = None
        self._last_error: str | None = None
        self._profile_runs: dict[str, str] = {}  # profile_id -> run_id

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

    def _scan_uploaded_exes_unlocked(self) -> list[dict[str, str]]:
        items: list[dict[str, str]] = []
        apps_dir = self._state.apps_dir
        if not apps_dir.is_dir():
            return items
        for app_entry in sorted(apps_dir.iterdir(), key=lambda p: p.name.lower()):
            if not app_entry.is_dir():
                continue
            for exe_file in sorted(app_entry.rglob("*.exe")):
                if exe_file.is_file():
                    rel = exe_file.relative_to(app_entry).as_posix()
                    items.append({"app": app_entry.name, "exe": rel, "label": f"{app_entry.name}/{rel}"})
        return items

    def _active_profile_map_unlocked(self) -> dict[str, str]:
        live: dict[str, str] = {}
        with self._state._runs_lock:
            for pid, rid in list(self._profile_runs.items()):
                rec = self._state.runs.get(rid)
                if rec is not None and rec.status == "running":
                    live[pid] = rid
                else:
                    self._profile_runs.pop(pid, None)
        return live

    def _status_unlocked(self) -> dict[str, Any]:
        running = self._is_running_unlocked()
        mode = str(self._settings.get("mode", "lan"))
        port = self._active_port if (running and self._active_port is not None) else int(self._settings.get("port", DEFAULT_AGENT_PORT))
        bind = self._active_bind if (running and self._active_bind) else ("0.0.0.0" if mode == "lan" else "127.0.0.1")

        lan_ips = self._agent.detect_lan_ips()
        token = self._state.token if running else self._settings.get("token")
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
        profiles = self._state.list_profiles()
        active_profiles = self._active_profile_map_unlocked()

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
            "profiles": profiles,
            "active_profiles": active_profiles,
            "uploaded_exes": self._scan_uploaded_exes_unlocked(),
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
                self._stop_server_only_unlocked()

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
                self._state.token = token
                self._state.lan_mode = (target_mode == "lan")
                server = self._agent.AgentHTTPServer((bind, target_port), self._state)
                actual_port = int(server.server_address[1])
                thread = threading.Thread(
                    target=server.serve_forever,
                    name="ddbg-desktop-agent",
                    daemon=True,
                )
                thread.start()

                self._server = server
                self._server_thread = thread
                self._active_mode = target_mode
                self._active_bind = bind
                self._active_port = actual_port
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
            return self._status_unlocked()

    def _stop_server_only_unlocked(self) -> None:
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

    def stop(self, kill_runs: bool = True) -> dict[str, Any]:
        with self._lock:
            if kill_runs:
                try:
                    self._state.kill_all_active()
                except Exception:
                    pass
                self._profile_runs.clear()
            self._stop_server_only_unlocked()
            return self._status_unlocked()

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
            if self._active_mode == "lan":
                self._state.token = new_token
            return self._status_unlocked()

    def set_auto_start(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._settings["auto_start"] = bool(enabled)
            self._save_settings()
            return self._status_unlocked()

    # --- Exe Launcher Profile operations ---

    def save_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            try:
                saved = self._state.save_profile(payload)
                self._last_error = None
                st = self._status_unlocked()
                st["saved_profile"] = saved
                return st
            except Exception as exc:
                self._last_error = str(exc)
                return self._status_unlocked()

    def delete_profile(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                self._state.delete_profile(profile_id)
                self._last_error = None
            except Exception as exc:
                self._last_error = str(exc)
            return self._status_unlocked()

    def launch_profile(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                record = self._state.launch_profile(profile_id)
                self._profile_runs[profile_id] = record.run_id
                self._last_error = None
                st = self._status_unlocked()
                st["launched_run"] = record.to_dict()
                return st
            except Exception as exc:
                self._last_error = str(exc)
                return self._status_unlocked()

    def stop_profile(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            rid = self._profile_runs.get(profile_id)
            if rid:
                try:
                    self._state.kill_run(rid)
                except Exception as exc:
                    self._last_error = str(exc)
                self._profile_runs.pop(profile_id, None)
            return self._status_unlocked()

    def create_desktop_shortcut(
        self,
        profile_id: str,
        *,
        desktop_dir: Path | None = None,
        apps_menu_dir: Path | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                prof = self._state.get_profile(profile_id)
                pid = str(prof["id"])
                name = str(prof.get("name") or pid)
                notes = str(prof.get("notes") or f"Launch {prof.get('exe') or pid} via DroidDeck-PC-Bridge")
                desk = (desktop_dir or (Path.home() / "Desktop")).resolve()
                menu = (apps_menu_dir or (Path.home() / ".local" / "share" / "applications")).resolve()
                desk.mkdir(parents=True, exist_ok=True)
                menu.mkdir(parents=True, exist_ok=True)

                app_script = Path(__file__).resolve()
                icon_candidate = app_script.parent / "droiddeck-bridge.svg"
                icon_line = str(icon_candidate) if icon_candidate.is_file() else "applications-games"

                content = (
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Version=1.0\n"
                    f"Name={name}\n"
                    f"Comment={notes}\n"
                    f"Exec=/usr/bin/env python3 \"{app_script}\" --launch {pid} --workspace \"{self._workspace}\"\n"
                    f"Icon={icon_line}\n"
                    "Terminal=false\n"
                    "Categories=Game;Utility;\n"
                    "StartupNotify=true\n"
                )
                fname = f"ddbg-{pid}.desktop"
                desk_file = desk / fname
                menu_file = menu / fname
                desk_file.write_text(content, encoding="utf-8")
                menu_file.write_text(content, encoding="utf-8")
                for fp in (desk_file, menu_file):
                    try:
                        os.chmod(fp, 0o755)
                    except OSError:
                        pass
                gio = shutil.which("gio")
                if gio:
                    subprocess.run(
                        [gio, "set", str(desk_file), "metadata::trusted", "true"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                self._last_error = None
                st = self._status_unlocked()
                st["shortcut_path"] = str(desk_file)
                return st
            except Exception as exc:
                self._last_error = str(exc)
                return self._status_unlocked()

    def kill_all(self) -> dict[str, Any]:
        with self._lock:
            killed_runs: list[str] = []
            cleaned_prefixes = 0
            try:
                killed_runs = self._state.kill_all_active()
            except Exception:
                pass
            self._profile_runs.clear()
            protons = self._agent.discover_protons(self._steam_dir, mock=self._mock)
            primary_proton = protons[0] if protons else None
            if self._state.prefixes_dir.is_dir():
                for entry in sorted(self._state.prefixes_dir.iterdir()):
                    if entry.is_dir():
                        try:
                            self._state.kill_wineserver_for_prefix(entry, primary_proton)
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

    def run_profile_foreground(self, profile_id: str) -> int:
        """Directly launch a saved profile in foreground (used by standalone .desktop icons)."""
        record = self._state.launch_profile(profile_id)
        done_code = 0

        def _on_sig(_s, _f) -> None:
            try:
                self._state.kill_run(record.run_id)
            except Exception:
                pass

        signal.signal(signal.SIGINT, _on_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _on_sig)

        for ev in record.iter_events():
            if ev is None:
                continue
            if ev["event"] == "exit":
                raw_code = ev.get("exit_code")
                done_code = int(raw_code) if raw_code is not None else 0
                break
        return done_code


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
    QTabWidget = qt_widgets.QTabWidget
    QScrollArea = qt_widgets.QScrollArea
    QLineEdit = qt_widgets.QLineEdit
    QComboBox = qt_widgets.QComboBox
    QTimer = qt_core.QTimer

    app = QApplication.instance() or QApplication(sys.argv)
    app.setStyleSheet(
        """
        QMainWindow, QWidget { background-color: #0f141d; color: #e6edf7; font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; }
        QFrame#card { background-color: #171e2b; border: 1px solid #283449; border-radius: 10px; padding: 10px; }
        QPushButton { background-color: #222d40; border: 1px solid #354764; border-radius: 8px; padding: 8px 12px; font-size: 13px; font-weight: 600; color: #e6edf7; }
        QPushButton:hover { background-color: #2c3b54; }
        QPushButton#primary { background-color: #2563eb; border-color: #3b82f6; }
        QPushButton#green { background-color: #16a34a; border-color: #22c55e; }
        QPushButton#danger { background-color: #991b1b; border-color: #dc2626; }
        QPushButton#activeMode { background-color: #0ea5e9; color: #06131f; border-color: #38bdf8; }
        QLineEdit, QComboBox, QTextEdit { background-color: #0b0f17; border: 1px solid #263246; border-radius: 6px; padding: 6px; color: #e2e8f0; }
        QTabWidget::pane { border: 1px solid #283449; border-radius: 8px; }
        QTabBar::tab { background: #171e2b; color: #94a3b8; padding: 9px 18px; border-top-left-radius: 8px; border-top-right-radius: 8px; font-weight: 600; }
        QTabBar::tab:selected { background: #222d40; color: #38bdf8; }
        """
    )

    win = QMainWindow()
    win.setWindowTitle("DroidDeck 联调助手 & Exe 启动器")
    win.resize(760, 680)

    root = QWidget()
    outer = QVBoxLayout(root)
    outer.setContentsMargins(14, 14, 14, 14)
    outer.setSpacing(10)

    # Compact persistent top bar
    top_bar = QFrame()
    top_bar.setObjectName("card")
    tb_lay = QHBoxLayout(top_bar)
    lbl_top_status = QLabel("联调状态加载中...")
    lbl_top_status.setStyleSheet("font-size: 13px; font-weight: 700;")
    btn_top_kill = QPushButton("强杀全部残留")
    btn_top_kill.setObjectName("danger")
    tb_lay.addWidget(lbl_top_status, 1)
    tb_lay.addWidget(btn_top_kill)
    outer.addWidget(top_bar)

    tabs = QTabWidget()
    outer.addWidget(tabs, 1)

    lbl_toast = QLabel("")
    lbl_toast.setStyleSheet("font-size: 12px; color: #4ade80;")
    outer.addWidget(lbl_toast)

    def _toast(msg: str, err: bool = False) -> None:
        lbl_toast.setText(msg)
        lbl_toast.setStyleSheet(f"font-size: 12px; color: {'#fca5a5' if err else '#4ade80'};")

    # ---- Tab 1: Exe Launcher ----
    tab_launch = QWidget()
    l_lay = QVBoxLayout(tab_launch)
    l_lay.setSpacing(10)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    list_host = QWidget()
    list_lay = QVBoxLayout(list_host)
    list_lay.setSpacing(8)
    list_lay.addStretch()
    scroll.setWidget(list_host)
    l_lay.addWidget(scroll, 1)

    # Quick Add card
    add_card = QFrame()
    add_card.setObjectName("card")
    ac_lay = QVBoxLayout(add_card)
    ac_lay.addWidget(QLabel("快速添加本地 / 已上传 Exe 到启动器"))
    r1 = QHBoxLayout()
    in_name = QLineEdit()
    in_name.setPlaceholderText("显示名称（如 ClickerConquest）")
    cb_target = QComboBox()
    cb_target.setEditable(True)
    cb_target.setPlaceholderText("选择已上传 app/exe 或输入手机本地 .exe 路径")
    r1.addWidget(in_name, 1)
    r1.addWidget(cb_target, 2)
    r2 = QHBoxLayout()
    in_args = QLineEdit()
    in_args.setPlaceholderText("启动参数（如 --rendering-driver vulkan）")
    cb_proton = QComboBox()
    btn_add_prof = QPushButton("+ 保存启动项")
    btn_add_prof.setObjectName("primary")
    r2.addWidget(in_args, 2)
    r2.addWidget(cb_proton, 1)
    r2.addWidget(btn_add_prof)
    ac_lay.addLayout(r1)
    ac_lay.addLayout(r2)
    l_lay.addWidget(add_card)

    tabs.addTab(tab_launch, "🚀 应用启动器")

    # ---- Tab 2: Bridge Control ----
    tab_bridge = QWidget()
    b_lay = QVBoxLayout(tab_bridge)
    b_lay.setSpacing(10)

    ctrl_row = QHBoxLayout()
    btn_toggle = QPushButton("启动联调服务")
    btn_toggle.setObjectName("primary")
    btn_lan = QPushButton("Wi-Fi 局域网 (LAN)")
    btn_usb = QPushButton("USB 本地回环")
    ctrl_row.addWidget(btn_toggle, 2)
    ctrl_row.addWidget(btn_lan, 1)
    ctrl_row.addWidget(btn_usb, 1)
    b_lay.addLayout(ctrl_row)

    conn_card = QFrame()
    conn_card.setObjectName("card")
    c_lay = QVBoxLayout(conn_card)
    lbl_env = QLabel("")
    lbl_env.setStyleSheet("font-size: 12px; color: #94a3b8;")
    lbl_ip = QLabel("IP: -")
    lbl_ip.setStyleSheet("font-size: 15px; font-family: monospace; color: #38bdf8; font-weight: 700;")
    lbl_token = QLabel("Token: -")
    lbl_token.setStyleSheet("font-size: 14px; font-family: monospace; color: #fde047;")
    lbl_cmd = QLabel("")
    lbl_cmd.setWordWrap(True)
    lbl_cmd.setStyleSheet("font-size: 12px; font-family: monospace; color: #e2e8f0; background: #0b0f17; padding: 8px; border-radius: 6px;")

    cbtns = QHBoxLayout()
    btn_copy_cmd = QPushButton("复制连接命令")
    btn_copy_tok = QPushButton("复制 Token")
    btn_regen = QPushButton("刷新 Token")
    cbtns.addWidget(btn_copy_cmd)
    cbtns.addWidget(btn_copy_tok)
    cbtns.addWidget(btn_regen)
    c_lay.addWidget(lbl_env)
    c_lay.addWidget(lbl_ip)
    c_lay.addWidget(lbl_token)
    c_lay.addWidget(lbl_cmd)
    c_lay.addLayout(cbtns)
    b_lay.addWidget(conn_card)

    runs_box = QTextEdit()
    runs_box.setReadOnly(True)
    b_lay.addWidget(runs_box, 1)
    tabs.addTab(tab_bridge, "🔌 联调连接")

    win.setCentralWidget(root)
    last_state: dict[str, Any] = {}
    last_prof_sig = ""

    def _rebuild_profiles_ui(st: dict[str, Any]) -> None:
        nonlocal last_prof_sig
        profiles = st.get("profiles") or []
        active_map = st.get("active_profiles") or {}
        sig = json.dumps({"p": profiles, "a": active_map}, sort_keys=True, ensure_ascii=False)
        if sig == last_prof_sig:
            return
        last_prof_sig = sig

        while list_lay.count():
            item = list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if not profiles:
            empty = QLabel("暂无已保存启动项。\n在 PC 端 Web UI / MCP 调通 .exe 后点「保存到手机启动器」，或在下方快速添加。")
            empty.setStyleSheet("color: #94a3b8; padding: 20px;")
            list_lay.addWidget(empty)
        else:
            for prof in profiles:
                pid = str(prof["id"])
                is_live = pid in active_map
                card = QFrame()
                card.setObjectName("card")
                cl = QVBoxLayout(card)
                top = QHBoxLayout()
                title = QLabel(f"{prof.get('name', pid)}")
                title.setStyleSheet("font-size: 15px; font-weight: 700;")
                badge = QLabel("● 运行中" if is_live else "就绪")
                badge.setStyleSheet(f"color: {'#4ade80' if is_live else '#94a3b8'}; font-weight: 600;")
                top.addWidget(title, 1)
                top.addWidget(badge)
                cl.addLayout(top)

                target_disp = prof.get("exe_path") or f"{prof.get('app')}/{prof.get('exe')}"
                args_disp = " ".join(prof.get("args") or [])
                meta = QLabel(
                    f"目标: {target_disp}  |  Proton: {prof.get('proton') or '默认'}  |  Prefix: {prof.get('prefix') or 'default'}"
                    + (f"\n参数: {args_disp}" if args_disp else "")
                    + (f"\n备注: {prof.get('notes')}" if prof.get("notes") else "")
                )
                meta.setWordWrap(True)
                meta.setStyleSheet("font-size: 12px; color: #94a3b8;")
                cl.addWidget(meta)

                brow = QHBoxLayout()
                if is_live:
                    b_run = QPushButton("■ 停止")
                    b_run.setObjectName("danger")
                    b_run.clicked.connect(lambda _c=False, p=pid: (controller.stop_profile(p), _toast("已停止应用"), _refresh()))
                else:
                    b_run = QPushButton("▶ 启动")
                    b_run.setObjectName("green")
                    b_run.clicked.connect(lambda _c=False, p=pid, n=str(prof.get("name", pid)): (controller.launch_profile(p), _toast(f"已启动 {n}"), _refresh()))

                b_desk = QPushButton("📌 放到桌面")
                b_desk.clicked.connect(lambda _c=False, p=pid: _make_shortcut(p))
                b_del = QPushButton("删除")
                b_del.clicked.connect(lambda _c=False, p=pid: (controller.delete_profile(p), _toast("已删除启动项"), _refresh()))
                brow.addWidget(b_run, 2)
                brow.addWidget(b_desk, 1)
                brow.addWidget(b_del)
                cl.addLayout(brow)
                list_lay.addWidget(card)
        list_lay.addStretch()

    def _make_shortcut(pid: str) -> None:
        res = controller.create_desktop_shortcut(pid)
        if res.get("shortcut_path"):
            _toast(f"已创建桌面图标: {res['shortcut_path']}")
        elif res.get("last_error"):
            _toast(res["last_error"], err=True)

    def _refresh() -> None:
        nonlocal last_state
        st = controller.get_status()
        last_state = st
        running = st["running"]
        mode = st["mode"]
        if running:
            lbl_top_status.setText(
                f"● 联调服务运行中 ({mode.upper()} :{st['port']})  ·  IP: {st['primary_ip']}  ·  活跃任务: {st['active_runs']}"
            )
            lbl_top_status.setStyleSheet("font-size: 13px; color: #4ade80; font-weight: 700;")
            btn_toggle.setText("停止联调服务")
        else:
            lbl_top_status.setText("○ 联调服务已停止（仍可直接运行已保存的应用启动项）")
            lbl_top_status.setStyleSheet("font-size: 13px; color: #94a3b8; font-weight: 600;")
            btn_toggle.setText("启动联调服务")

        btn_lan.setObjectName("activeMode" if mode == "lan" else "")
        btn_usb.setObjectName("activeMode" if mode == "usb" else "")
        for b in (btn_lan, btn_usb):
            b.style().unpolish(b)
            b.style().polish(b)

        protons = st.get("protons") or []
        if cb_proton.count() != len(protons) + 1:
            cur = cb_proton.currentText()
            cb_proton.clear()
            cb_proton.addItem("(自动选默认 Proton)")
            for p in protons:
                cb_proton.addItem(p)
            idx = cb_proton.findText(cur)
            if idx >= 0:
                cb_proton.setCurrentIndex(idx)

        exes = [e["label"] for e in (st.get("uploaded_exes") or [])]
        existing_items = [cb_target.itemText(i) for i in range(cb_target.count())]
        if exes != existing_items:
            cur_t = cb_target.currentText()
            cb_target.clear()
            for e in exes:
                cb_target.addItem(e)
            if cur_t:
                cb_target.setCurrentText(cur_t)

        lbl_env.setText(f"Agent v{st['version']} · Proton: {', '.join(protons[:2]) or '无'} · Wrappers: {', '.join(st['wrappers']) or 'none'}")
        if mode == "lan":
            ips = ", ".join(f"{ip}:{st['port']}" for ip in st["lan_ips"]) or f"<未检测到IP>:{st['port']}"
            lbl_ip.setText(f"局域网地址: http://{ips}")
            lbl_token.setText(f"Bearer Token: {st['token'] or '(启动后生成)'}")
            lbl_cmd.setText(st["connect_cmd"] or "")
        else:
            lbl_ip.setText(f"USB 本地回环: http://127.0.0.1:{st['port']}")
            lbl_token.setText("鉴权: 已关闭（仅本机 USB adb forward）")
            lbl_cmd.setText("ddbg connect usb")

        recent = st.get("recent_runs") or []
        runs_box.setPlainText(
            "\n".join(f"[{r['status']:<9}] {r['target']} exit={r['exit_code']} {r['duration_ms']/1000:.1f}s" for r in recent)
            if recent
            else "暂无运行记录"
        )
        _rebuild_profiles_ui(st)

    def _on_add_profile() -> None:
        raw_t = cb_target.currentText().strip()
        if not raw_t:
            _toast("请先选择已上传的 app/exe 或输入本地 .exe 路径", err=True)
            return
        args_list = [tok for tok in in_args.text().strip().split() if tok]
        proton_sel = cb_proton.currentText()
        proton = None if proton_sel.startswith("(") else proton_sel
        payload: dict[str, Any] = {
            "name": in_name.text().strip(),
            "args": args_list,
            "proton": proton,
            "prefix": "default",
            "mode": "gui",
            "verb": "wine",
        }
        if raw_t.startswith("/") or raw_t.startswith("~"):
            payload["exe_path"] = raw_t
        elif "/" in raw_t:
            a, e = raw_t.split("/", 1)
            payload["app"] = a
            payload["exe"] = e
        else:
            _toast("目标格式需为 <app>/<exe> 或绝对路径 /path/to/app.exe", err=True)
            return
        res = controller.save_profile(payload)
        if res.get("last_error"):
            _toast(res["last_error"], err=True)
        else:
            in_name.clear()
            in_args.clear()
            _toast("已保存到启动器")
            _refresh()

    btn_add_prof.clicked.connect(_on_add_profile)
    btn_toggle.clicked.connect(lambda: (controller.stop() if last_state.get("running") else controller.start(), _refresh()))
    btn_lan.clicked.connect(lambda: (controller.set_mode("lan"), _toast("已切至 Wi-Fi LAN"), _refresh()))
    btn_usb.clicked.connect(lambda: (controller.set_mode("usb"), _toast("已切至 USB 本地"), _refresh()))
    btn_regen.clicked.connect(lambda: (controller.regenerate_token(), _toast("已刷新 Token"), _refresh()))
    btn_copy_cmd.clicked.connect(lambda: (app.clipboard().setText(last_state.get("connect_cmd") or ""), _toast("已复制 PC 连接命令")))
    btn_copy_tok.clicked.connect(lambda: (app.clipboard().setText(last_state.get("token") or ""), _toast("已复制 Token")))
    btn_top_kill.clicked.connect(lambda: (res := controller.kill_all(), _toast(f"已强杀 {res.get('killed_count', 0)} 个任务 · 清理 {res.get('cleaned_prefixes', 0)} 个 Prefix"), _refresh()))

    timer = QTimer()
    timer.timeout.connect(_refresh)
    timer.start(2000)

    controller.maybe_auto_start()
    _refresh()
    win.show()
    app.aboutToQuit.connect(lambda: controller.stop(kill_runs=False))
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

    root.title("DroidDeck 联调助手 & Exe 启动器")
    root.geometry("740x660")
    root.configure(bg="#0f141d")

    card_bg = "#171e2b"
    fg = "#e6edf7"
    muted = "#94a3b8"

    status_var = tk.StringVar(value="加载中...")
    ip_var = tk.StringVar(value="-")
    token_var = tk.StringVar(value="-")
    toast_var = tk.StringVar(value="")
    last_state: dict[str, Any] = {}
    last_sig = ""

    top = tk.Frame(root, bg=card_bg, padx=12, pady=10)
    top.pack(fill="x", padx=12, pady=(12, 6))
    tk.Label(top, textvariable=status_var, bg=card_bg, fg="#4ade80", font=("sans-serif", 11, "bold")).pack(side="left")
    tk.Button(top, text="强杀残留", bg="#991b1b", fg="white", relief="flat", padx=10, pady=4, command=lambda: (res := controller.kill_all(), toast_var.set(f"已强杀 {res.get('killed_count', 0)} 个任务"), _refresh())).pack(side="right")

    # Controls bar
    cbar = tk.Frame(root, bg="#0f141d")
    cbar.pack(fill="x", padx=12, pady=4)
    btn_toggle = tk.Button(cbar, text="启停服务", bg="#2563eb", fg="white", relief="flat", padx=10, pady=6)
    btn_lan = tk.Button(cbar, text="Wi-Fi LAN", bg="#222d40", fg=fg, relief="flat", padx=10, pady=6)
    btn_usb = tk.Button(cbar, text="USB 本地", bg="#222d40", fg=fg, relief="flat", padx=10, pady=6)
    btn_regen = tk.Button(cbar, text="刷新 Token", bg="#222d40", fg=fg, relief="flat", padx=10, pady=6)
    btn_toggle.pack(side="left", padx=(0, 6))
    btn_lan.pack(side="left", padx=4)
    btn_usb.pack(side="left", padx=4)
    btn_regen.pack(side="left", padx=4)

    info_box = tk.Frame(root, bg=card_bg, padx=12, pady=8)
    info_box.pack(fill="x", padx=12, pady=4)
    tk.Label(info_box, textvariable=ip_var, bg=card_bg, fg="#38bdf8", font=("monospace", 11, "bold")).pack(anchor="w")
    tk.Label(info_box, textvariable=token_var, bg=card_bg, fg="#fde047", font=("monospace", 10)).pack(anchor="w")

    tk.Label(root, text="🚀 已保存应用启动器（从 PC Web UI / MCP 调通保存）", bg="#0f141d", fg=fg, font=("sans-serif", 11, "bold")).pack(anchor="w", padx=14, pady=(8, 4))
    prof_container = tk.Frame(root, bg="#0f141d")
    prof_container.pack(fill="both", expand=True, padx=12, pady=4)

    tk.Label(root, textvariable=toast_var, bg="#0f141d", fg="#4ade80", font=("sans-serif", 10)).pack(anchor="w", padx=14, pady=(2, 10))

    def _rebuild_profiles(st: dict[str, Any]) -> None:
        nonlocal last_sig
        profs = st.get("profiles") or []
        active = st.get("active_profiles") or {}
        sig = json.dumps({"p": profs, "a": active}, sort_keys=True, ensure_ascii=False)
        if sig == last_sig:
            return
        last_sig = sig
        for child in prof_container.winfo_children():
            child.destroy()
        if not profs:
            tk.Label(prof_container, text="暂无已保存启动项，请在 PC Web UI 点「保存到手机启动器」。", bg=card_bg, fg=muted, padx=12, pady=16).pack(fill="x")
            return
        for prof in profs[:6]:
            pid = str(prof["id"])
            is_live = pid in active
            card = tk.Frame(prof_container, bg=card_bg, padx=12, pady=8)
            card.pack(fill="x", pady=4)
            target_s = prof.get("exe_path") or f"{prof.get('app')}/{prof.get('exe')}"
            tk.Label(card, text=f"{prof.get('name', pid)}  ({'运行中' if is_live else '就绪'})", bg=card_bg, fg=fg, font=("sans-serif", 11, "bold")).pack(anchor="w")
            tk.Label(card, text=f"{target_s} | {prof.get('proton') or '默认'} | {' '.join(prof.get('args') or [])}", bg=card_bg, fg=muted, font=("monospace", 9)).pack(anchor="w")
            row = tk.Frame(card, bg=card_bg)
            row.pack(fill="x", pady=(6, 0))
            if is_live:
                tk.Button(row, text="■ 停止", bg="#991b1b", fg="white", relief="flat", padx=10, pady=4, command=lambda p=pid: (controller.stop_profile(p), toast_var.set("已停止"), _refresh())).pack(side="left", padx=(0, 6))
            else:
                tk.Button(row, text="▶ 启动", bg="#16a34a", fg="white", relief="flat", padx=12, pady=4, command=lambda p=pid: (controller.launch_profile(p), toast_var.set("已启动"), _refresh())).pack(side="left", padx=(0, 6))
            tk.Button(row, text="📌 放到桌面", bg="#222d40", fg=fg, relief="flat", padx=10, pady=4, command=lambda p=pid: (res := controller.create_desktop_shortcut(p), toast_var.set(f"已创建桌面图标: {res.get('shortcut_path', '')}"))).pack(side="left", padx=4)
            tk.Button(row, text="删除", bg="#222d40", fg="#fca5a5", relief="flat", padx=8, pady=4, command=lambda p=pid: (controller.delete_profile(p), _refresh())).pack(side="right")

    def _refresh() -> None:
        nonlocal last_state
        st = controller.get_status()
        last_state = st
        status_var.set(f"● 运行中 ({st['mode'].upper()} :{st['port']}) · 活跃 {st['active_runs']}" if st["running"] else "○ 联调服务已停止")
        btn_toggle.configure(text="停止服务" if st["running"] else "启动服务")
        ip_var.set(f"LAN: http://{st['primary_ip']}:{st['port']}" if st["mode"] == "lan" else f"USB: http://127.0.0.1:{st['port']}")
        token_var.set(f"Token: {st['token']}" if st["token"] else "Token: (USB 免鉴权)")
        _rebuild_profiles(st)

    btn_toggle.configure(command=lambda: (controller.stop() if last_state.get("running") else controller.start(), _refresh()))
    btn_lan.configure(command=lambda: (controller.set_mode("lan"), _refresh()))
    btn_usb.configure(command=lambda: (controller.set_mode("usb"), _refresh()))
    btn_regen.configure(command=lambda: (controller.regenerate_token(), toast_var.set("已刷新 Token"), _refresh()))

    def _tick() -> None:
        _refresh()
        root.after(2000, _tick)

    root.protocol("WM_DELETE_WINDOW", lambda: (controller.stop(kill_runs=False), root.destroy()))
    controller.maybe_auto_start()
    _tick()
    root.mainloop()
    return True


# ---------------------------------------------------------------------------
# Backend 3: Built-in Local Control WebApp (Launcher + Bridge Control)
# ---------------------------------------------------------------------------

CONTROL_WEB_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>DroidDeck 联调助手 & Exe 启动器</title>
<style>
  :root {
    --bg: #0d121b; --card: #161f2e; --card2: #0f1623; --border: #28364d;
    --text: #e8effa; --muted: #94a3b8; --green: #22c55e; --blue: #38bdf8;
    --yellow: #fde047; --red: #ef4444; --primary: #2563eb;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; padding: 14px; }
  .wrap { max-width: 780px; margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }
  h1 { margin: 0; font-size: 18px; }
  .pill { font-size: 12px; font-weight: 700; padding: 4px 10px; border-radius: 999px; }
  .pill-on { background: rgba(34,197,94,0.18); color: var(--green); }
  .pill-off { background: rgba(148,163,184,0.18); color: var(--muted); }
  .tabs { display: flex; gap: 8px; }
  .tab-btn { flex: 1; padding: 11px; border-radius: 10px; border: 1px solid var(--border); background: var(--card); color: var(--muted); font-size: 14px; font-weight: 700; cursor: pointer; }
  .tab-btn.active { background: #1e2d45; color: var(--blue); border-color: var(--blue); }
  .sub { font-size: 12px; color: var(--muted); margin-top: 4px; }
  .btn-row { display: flex; flex-wrap: wrap; gap: 8px; }
  button { padding: 10px 14px; border-radius: 9px; border: 1px solid #354764; background: #212c40; color: var(--text); font-size: 13.5px; font-weight: 600; cursor: pointer; }
  button:hover { background: #2b3a54; }
  button.grow { flex: 1; min-width: 110px; }
  button.primary { background: var(--primary); border-color: #3b82f6; }
  button.green { background: #16a34a; border-color: #22c55e; }
  button.active { background: var(--blue); color: #06131f; border-color: var(--blue); }
  button.danger { background: #991b1b; border-color: #dc2626; }
  .prof-list { display: flex; flex-direction: column; gap: 10px; }
  .prof-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; }
  .prof-card.live { border-color: var(--green); }
  .prof-name { font-size: 16px; font-weight: 700; }
  .prof-meta { font-size: 12px; color: var(--muted); margin: 6px 0 10px; font-family: ui-monospace, Consolas, monospace; word-break: break-all; line-height: 1.5; }
  .form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
  .form-grid .full { grid-column: 1 / -1; }
  input, select { width: 100%; background: var(--card2); border: 1px solid var(--border); color: var(--text); padding: 9px 10px; border-radius: 8px; font-size: 13px; }
  .mono-box { background: var(--card2); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-family: ui-monospace, Consolas, monospace; word-break: break-all; margin-top: 6px; }
  .ip { color: var(--blue); font-size: 15px; font-weight: 700; }
  .tok { color: var(--yellow); font-size: 14px; margin-top: 6px; }
  .cmd { color: #dbe7f8; font-size: 12px; margin-top: 8px; padding-top: 8px; border-top: 1px dashed var(--border); }
  .runs { max-height: 180px; overflow: auto; font-family: ui-monospace, Consolas, monospace; font-size: 12px; color: #cbd5e1; }
  .run-item { padding: 5px 0; border-bottom: 1px solid rgba(41,54,77,0.5); display: flex; justify-content: space-between; gap: 8px; }
  .toast { min-height: 20px; font-size: 13px; color: var(--green); }
  .err { color: #fca5a5; font-size: 12px; margin-top: 6px; }
  .hidden { display: none; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="head">
      <h1>DroidDeck 联调助手 & Exe 启动器</h1>
      <span id="statusPill" class="pill pill-off">○ 加载中</span>
    </div>
    <div id="envLine" class="sub">正在读取设备环境...</div>
    <div id="errLine" class="err"></div>
  </div>

  <div class="tabs">
    <button id="tabBtnLaunch" class="tab-btn active" onclick="switchTab('launcher')">🚀 应用启动器 (<span id="profCount">0</span>)</button>
    <button id="tabBtnBridge" class="tab-btn" onclick="switchTab('bridge')">🔌 PC 联调连接</button>
  </div>

  <!-- Tab 1: Exe Launcher -->
  <div id="paneLauncher">
    <div id="profList" class="prof-list"></div>

    <details class="card" style="margin-top:12px;">
      <summary style="cursor:pointer;font-weight:700;color:var(--blue);">+ 手动添加本地 / 已上传 Exe 启动项</summary>
      <div class="form-grid">
        <input id="inName" placeholder="显示名称（如 ClickerConquest）" />
        <select id="inProton"></select>
        <input id="inTarget" class="full" list="uploadedExeList" placeholder="选择已上传 app/exe，或输入手机本地 .exe 路径（如 /root/Storage/.../game.exe）" />
        <datalist id="uploadedExeList"></datalist>
        <input id="inArgs" class="full" placeholder="启动参数（如 --rendering-driver vulkan）" />
        <input id="inPrefix" placeholder="Prefix（默认 default）" value="default" />
        <input id="inNotes" placeholder="备注（可选）" />
      </div>
      <div class="btn-row" style="margin-top:10px;">
        <button class="primary grow" onclick="saveNewProfile()">保存启动项</button>
      </div>
    </details>
  </div>

  <!-- Tab 2: Bridge Control -->
  <div id="paneBridge" class="hidden">
    <div class="btn-row" style="margin-bottom:12px;">
      <button id="toggleBtn" class="primary grow" onclick="toggleRun()">启动联调服务</button>
      <button id="lanBtn" class="grow" onclick="switchMode('lan')">Wi-Fi 局域网 (LAN)</button>
      <button id="usbBtn" class="grow" onclick="switchMode('usb')">USB 本地回环</button>
    </div>

    <div class="card">
      <div style="font-size:13px;color:var(--muted);font-weight:600;">PC 连接信息</div>
      <div class="mono-box">
        <div id="ipText" class="ip">-</div>
        <div id="tokText" class="tok">-</div>
        <div id="cmdText" class="cmd">-</div>
      </div>
      <div class="btn-row" style="margin-top:10px;">
        <button class="grow" onclick="copyField('connect_cmd', 'PC 连接命令')">复制连接命令</button>
        <button class="grow" onclick="copyField('token', 'Bearer Token')">复制 Token</button>
        <button class="grow" onclick="apiPost('/ui/token/regenerate', {}, '已刷新 Bearer Token')">刷新 Token</button>
      </div>
    </div>

    <div class="card" style="margin-top:12px;">
      <div class="head" style="margin-bottom:6px;">
        <span style="font-size:13px;color:var(--muted);font-weight:600;">最近运行任务</span>
        <span id="runCount" style="font-size:12px;color:var(--muted);">0 / 0</span>
      </div>
      <div id="runsBox" class="runs">暂无运行记录</div>
    </div>
  </div>

  <div class="btn-row">
    <button class="danger grow" onclick="killAll()">一键强杀残留 Wine / FEX 进程</button>
    <button class="grow" onclick="quitApp()">停止服务并退出应用</button>
  </div>
  <div id="toast" class="toast"></div>
</div>

<script>
  let state = null;
  let lastProfSig = '';
  let currentTab = 'launcher';
  function esc(s) {
    return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
  }
  function showToast(msg) { document.getElementById('toast').textContent = msg; }
  function switchTab(t) {
    currentTab = t;
    document.getElementById('paneLauncher').className = t === 'launcher' ? '' : 'hidden';
    document.getElementById('paneBridge').className = t === 'bridge' ? '' : 'hidden';
    document.getElementById('tabBtnLaunch').className = 'tab-btn' + (t === 'launcher' ? ' active' : '');
    document.getElementById('tabBtnBridge').className = 'tab-btn' + (t === 'bridge' ? ' active' : '');
  }
  function renderProfiles(st) {
    const profs = st.profiles || [];
    const active = st.active_profiles || {};
    document.getElementById('profCount').textContent = String(profs.length);
    const sig = JSON.stringify({p: profs, a: active});
    if (sig === lastProfSig) return;
    lastProfSig = sig;
    const box = document.getElementById('profList');
    if (profs.length === 0) {
      box.innerHTML = `<div class="card" style="color:var(--muted);line-height:1.6;">
        暂无已保存的应用启动项。<br/>
        • 在 PC 端 Web UI 调通应用后，点击左侧 <b>「📌 保存到手机启动器」</b>，应用会立刻出现在这里；<br/>
        • 或点下方 <b>「+ 手动添加」</b> 直接在手机上添加 .exe。
      </div>`;
      return;
    }
    box.innerHTML = profs.map(p => {
      const live = Boolean(active[p.id]);
      const target = p.exe_path || `${p.app}/${p.exe}`;
      const args = (p.args || []).join(' ');
      const envKeys = Object.keys(p.env || {});
      return `<div class="prof-card ${live ? 'live' : ''}">
        <div class="head">
          <div class="prof-name">${esc(p.name || p.id)}</div>
          <span class="pill ${live ? 'pill-on' : 'pill-off'}">${live ? '● 运行中' : '就绪'}</span>
        </div>
        <div class="prof-meta">
          目标: ${esc(target)}<br/>
          Proton: ${esc(p.proton || '自动默认')} · Prefix: ${esc(p.prefix || 'default')} · Verb: ${esc(p.verb || 'wine')}
          ${args ? `<br/>参数: ${esc(args)}` : ''}
          ${envKeys.length ? `<br/>Env: ${esc(envKeys.join(', '))}` : ''}
          ${p.notes ? `<br/>备注: ${esc(p.notes)}` : ''}
        </div>
        <div class="btn-row">
          ${live
            ? `<button class="danger grow" onclick="apiPost('/ui/profiles/stop', {id:'${esc(p.id)}'}, '已停止 ${esc(p.name || p.id)}')">■ 停止</button>`
            : `<button class="green grow" onclick="apiPost('/ui/profiles/launch', {id:'${esc(p.id)}'}, '已启动 ${esc(p.name || p.id)}')">▶ 启动应用</button>`
          }
          <button onclick="makeShortcut('${esc(p.id)}')">📌 放到桌面</button>
          <button onclick="apiPost('/ui/profiles/delete', {id:'${esc(p.id)}'}, '已删除启动项')">删除</button>
        </div>
      </div>`;
    }).join('');
  }
  function render(st) {
    state = st;
    const pill = document.getElementById('statusPill');
    const toggleBtn = document.getElementById('toggleBtn');
    if (st.running) {
      pill.textContent = `● 联调运行中 (${st.mode.toUpperCase()} ${st.primary_ip}:${st.port})`;
      pill.className = 'pill pill-on';
      toggleBtn.textContent = '停止联调服务';
      toggleBtn.className = 'grow';
    } else {
      pill.textContent = '○ 联调已停止';
      pill.className = 'pill pill-off';
      toggleBtn.textContent = '启动联调服务';
      toggleBtn.className = 'primary grow';
    }
    document.getElementById('lanBtn').className = 'grow' + (st.mode === 'lan' ? ' active' : '');
    document.getElementById('usbBtn').className = 'grow' + (st.mode === 'usb' ? ' active' : '');
    document.getElementById('envLine').textContent =
      `Agent v${st.version} · Proton: ${(st.protons || []).slice(0,2).join(', ') || '无'} · Wrappers: ${(st.wrappers || []).join(', ') || 'none'}`;
    document.getElementById('errLine').textContent = st.last_error ? `错误: ${st.last_error}` : '';

    const pSel = document.getElementById('inProton');
    if (pSel.options.length !== (st.protons || []).length + 1) {
      const prev = pSel.value;
      pSel.innerHTML = `<option value="">自动选择默认 Proton</option>` + (st.protons || []).map(x => `<option value="${esc(x)}">${esc(x)}</option>`).join('');
      if (prev) pSel.value = prev;
    }
    document.getElementById('uploadedExeList').innerHTML = (st.uploaded_exes || []).map(e => `<option value="${esc(e.label)}"></option>`).join('');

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
    const rbox = document.getElementById('runsBox');
    if (!st.recent_runs || st.recent_runs.length === 0) {
      rbox.textContent = '暂无运行记录';
    } else {
      rbox.innerHTML = st.recent_runs.map(r =>
        `<div class="run-item"><span>[${esc(r.status)}] ${esc(r.target)}</span><span>exit=${r.exit_code ?? '-'} · ${(r.duration_ms/1000).toFixed(1)}s</span></div>`
      ).join('');
    }
    renderProfiles(st);
  }
  async function refresh() {
    try { render(await (await fetch('/ui/status')).json()); } catch {}
  }
  async function apiPost(path, body, okMsg) {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json();
    render(data);
    if (data.last_error) showToast(`错误: ${data.last_error}`);
    else if (okMsg) showToast(okMsg);
    return data;
  }
  async function saveNewProfile() {
    const target = document.getElementById('inTarget').value.trim();
    if (!target) { showToast('请输入或选择目标 .exe'); return; }
    const args = document.getElementById('inArgs').value.trim().split(/\s+/).filter(Boolean);
    const payload = {
      name: document.getElementById('inName').value.trim(),
      proton: document.getElementById('inProton').value || null,
      prefix: document.getElementById('inPrefix').value.trim() || 'default',
      notes: document.getElementById('inNotes').value.trim(),
      args,
      mode: 'gui',
      verb: 'wine',
    };
    if (target.startsWith('/') || target.startsWith('~')) {
      payload.exe_path = target;
    } else if (target.includes('/')) {
      const idx = target.indexOf('/');
      payload.app = target.slice(0, idx);
      payload.exe = target.slice(idx + 1);
    } else {
      showToast('格式需为 app/exe 或本地绝对路径 /path/to/app.exe');
      return;
    }
    const d = await apiPost('/ui/profiles/save', payload, '已保存到应用启动器');
    if (!d.last_error) {
      document.getElementById('inName').value = '';
      document.getElementById('inTarget').value = '';
      document.getElementById('inArgs').value = '';
      document.getElementById('inNotes').value = '';
    }
  }
  async function makeShortcut(id) {
    const d = await apiPost('/ui/profiles/shortcut', { id });
    if (d.shortcut_path) showToast(`已生成桌面快捷方式: ${d.shortcut_path}`);
  }
  async function toggleRun() {
    if (state && state.running) await apiPost('/ui/stop', {}, '联调服务已停止');
    else await apiPost('/ui/start', {}, '联调服务已启动');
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
    try { await navigator.clipboard.writeText(val); showToast(`已复制 ${label}`); }
    catch { showToast(`请手动复制 ${label}`); }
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
        if self.path == "/ui/profiles/save":
            self._send_json(HTTPStatus.OK, ctrl.save_profile(body))
            return
        if self.path == "/ui/profiles/delete":
            self._send_json(HTTPStatus.OK, ctrl.delete_profile(str(body.get("id") or "")))
            return
        if self.path == "/ui/profiles/launch":
            self._send_json(HTTPStatus.OK, ctrl.launch_profile(str(body.get("id") or "")))
            return
        if self.path == "/ui/profiles/stop":
            self._send_json(HTTPStatus.OK, ctrl.stop_profile(str(body.get("id") or "")))
            return
        if self.path == "/ui/profiles/shortcut":
            self._send_json(HTTPStatus.OK, ctrl.create_desktop_shortcut(str(body.get("id") or "")))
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
    chromium_bins = ("chromium", "chromium-browser", "google-chrome", "brave-browser", "microsoft-edge")
    for name in chromium_bins:
        exe = shutil.which(name)
        if exe:
            cmd = [exe, f"--app={url}", "--window-size=760,780"]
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
    print(f"DroidDeck-PC-Bridge Desktop App & Launcher listening on {actual_url}", flush=True)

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
    parser = argparse.ArgumentParser(description="DroidDeck-PC-Bridge standalone desktop app & Exe launcher.")
    parser.add_argument(
        "--launch",
        default=None,
        help="Directly launch a saved launcher profile ID in foreground (used by desktop shortcuts).",
    )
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

    if args.launch:
        return controller.run_profile_foreground(args.launch)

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

    if _try_run_qt(controller):
        return 0
    if _try_run_tk(controller):
        return 0
    run_web_backend(controller, ui_port=args.ui_port, open_window=not args.no_browser)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
