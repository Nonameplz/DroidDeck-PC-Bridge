"""Decky Loader backend for DroidDeck-PC-Bridge (Phase 3.3).

Embeds the zero-dependency `dd_agent.py` HTTP + SSE debugging server inside
Decky Loader so developers can start/stop the bridge, toggle USB/LAN mode,
inspect the active LAN IP & Bearer Token, and kill lingering Wine/FEX processes
directly from DroidDeck Game Mode.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
from pathlib import Path
import secrets
import threading
from typing import Any

try:
    import decky  # type: ignore[import-not-found]
except ImportError:
    decky = None  # Allows offline testing outside Decky Loader


def _get_logger() -> logging.Logger:
    if decky is not None and hasattr(decky, "logger"):
        return decky.logger
    logger = logging.getLogger("ddbg-decky")
    if not logger.handlers:
        logging.basicConfig(level=logging.INFO)
    return logger


def _get_plugin_dir() -> Path:
    if decky is not None and hasattr(decky, "DECKY_PLUGIN_DIR"):
        return Path(decky.DECKY_PLUGIN_DIR).resolve()
    env_dir = os.environ.get("DECKY_PLUGIN_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return Path(__file__).resolve().parent


def _get_settings_dir() -> Path:
    if decky is not None and hasattr(decky, "DECKY_PLUGIN_SETTINGS_DIR"):
        return Path(decky.DECKY_PLUGIN_SETTINGS_DIR).resolve()
    env_dir = os.environ.get("DECKY_PLUGIN_SETTINGS_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".config" / "ddbg-decky").resolve()


def _load_dd_agent_module():
    plugin_dir = _get_plugin_dir()
    candidates = [
        plugin_dir / "py_modules" / "dd_agent.py",
        plugin_dir.parent / "agent" / "dd_agent.py",
        Path.home() / "Storage" / "Download" / "DroidDeck-Bridge" / "dd_agent.py",
    ]
    for cand in candidates:
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("ddbg_embedded_agent", str(cand))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise FileNotFoundError(
        "Unable to locate dd_agent.py in plugin py_modules/, repo agent/, or ~/Storage/Download/DroidDeck-Bridge/"
    )


class Plugin:
    def __init__(
        self,
        *,
        workspace: Path | None = None,
        steam_dir: Path | None = None,
        settings_dir: Path | None = None,
        mock: bool | None = None,
    ) -> None:
        self._logger = _get_logger()
        self._lock = threading.RLock()
        self._agent_mod = _load_dd_agent_module()

        self._settings_dir = (settings_dir or _get_settings_dir()).resolve()
        self._settings_dir.mkdir(parents=True, exist_ok=True)
        self._settings_file = self._settings_dir / "settings.json"

        self._mock = bool(mock) if mock is not None else os.environ.get("DDBG_DECKY_MOCK") == "1"
        if workspace is not None:
            self._workspace = workspace.resolve()
        elif self._mock:
            self._workspace = (self._settings_dir / "mock-workspace").resolve()
        else:
            self._workspace = (Path.home() / ".local" / "share" / "dd-bridge").resolve()

        self._steam_dir = (
            steam_dir.resolve()
            if steam_dir is not None
            else self._agent_mod.detect_steam_dir(None)
        )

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
            "mode": "usb",  # "usb" | "lan"
            "port": 18080,
            "auto_start": False,
            "token": None,
        }
        if not self._settings_file.is_file():
            return defaults
        try:
            raw = json.loads(self._settings_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                defaults.update(raw)
        except (OSError, ValueError):
            pass
        if defaults["mode"] not in ("usb", "lan"):
            defaults["mode"] = "usb"
        try:
            defaults["port"] = int(defaults["port"])
        except (TypeError, ValueError):
            defaults["port"] = 18080
        defaults["auto_start"] = bool(defaults.get("auto_start", False))
        return defaults

    def _save_settings(self) -> None:
        try:
            self._settings_dir.mkdir(parents=True, exist_ok=True)
            self._settings_file.write_text(
                json.dumps(self._settings, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            self._logger.warning("Failed to persist Decky settings: %s", exc)

    def _is_running_unlocked(self) -> bool:
        return (
            self._server is not None
            and self._server_thread is not None
            and self._server_thread.is_alive()
        )

    def _build_status_unlocked(self) -> dict[str, Any]:
        running = self._is_running_unlocked()
        mode = str(self._settings.get("mode", "usb"))
        port = self._active_port if running and self._active_port is not None else int(self._settings.get("port", 18080))
        bind = self._active_bind if running and self._active_bind else ("0.0.0.0" if mode == "lan" else "127.0.0.1")

        lan_ips = self._agent_mod.detect_lan_ips() if mode == "lan" else []
        token = self._state.token if (running and self._state is not None) else self._settings.get("token")
        if mode != "lan":
            token = None

        connect_cmd: str | None = None
        if mode == "lan" and token:
            primary_ip = lan_ips[0] if lan_ips else "<device-ip>"
            connect_cmd = f"ddbg connect http://{primary_ip}:{port} --token {token}"

        active_runs = 0
        total_runs = 0
        if self._state is not None:
            with self._state._runs_lock:
                total_runs = len(self._state.runs)
                active_runs = sum(1 for r in self._state.runs.values() if r.status == "running")

        protons = [p["name"] for p in self._agent_mod.discover_protons(self._steam_dir, mock=self._mock)]
        wrappers_map = self._agent_mod.detect_wrappers(self._steam_dir, mock=self._mock)
        wrappers = [k for k, v in wrappers_map.items() if v]

        return {
            "running": running,
            "mode": mode,
            "bind": bind,
            "port": port,
            "lan_ips": lan_ips,
            "token": token,
            "connect_cmd": connect_cmd,
            "active_runs": active_runs,
            "total_runs": total_runs,
            "protons": protons,
            "wrappers": wrappers,
            "auto_start": bool(self._settings.get("auto_start", False)),
            "version": getattr(self._agent_mod, "AGENT_VERSION", "0.2.0"),
            "workspace": str(self._workspace),
            "mock": self._mock,
            "last_error": self._last_error,
        }

    def _start_unlocked(
        self,
        mode: str | None = None,
        port: int | None = None,
        custom_token: str | None = None,
    ) -> dict[str, Any]:
        target_mode = (mode or str(self._settings.get("mode", "usb"))).strip().lower()
        if target_mode not in ("usb", "lan"):
            raise ValueError(f"Invalid mode {target_mode!r}; expected 'usb' or 'lan'")

        target_port = int(port) if port is not None else int(self._settings.get("port", 18080))
        if target_port < 0 or target_port > 65535:
            raise ValueError(f"Invalid port: {target_port}")

        if self._is_running_unlocked():
            # Already running with same actual mode and port
            if self._active_mode == target_mode and (target_port == 0 or self._active_port == target_port):
                return self._build_status_unlocked()
            self._stop_unlocked()

        bind = "0.0.0.0" if target_mode == "lan" else "127.0.0.1"
        token: str | None = None
        if target_mode == "lan":
            token = (custom_token or self._settings.get("token") or "").strip() or secrets.token_urlsafe(24)

        self._settings["mode"] = target_mode
        if target_port > 0:
            self._settings["port"] = target_port
        if target_mode == "lan":
            self._settings["token"] = token
        self._save_settings()

        try:
            state = self._agent_mod.AgentState(
                workspace=self._workspace,
                steam_dir=self._steam_dir,
                token=token,
                mock=self._mock,
                lan_mode=(target_mode == "lan"),
            )
            server = self._agent_mod.AgentHTTPServer((bind, target_port), state)
            actual_port = int(server.server_address[1])
            thread = threading.Thread(
                target=server.serve_forever,
                name="ddbg-decky-agent",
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
            self._logger.info(
                "DroidDeck-PC-Bridge agent started on http://%s:%s (mode=%s)",
                bind,
                actual_port,
                target_mode,
            )
        except Exception as exc:
            self._last_error = str(exc)
            self._logger.error("Failed to start dd_agent: %s", exc)
            raise

        return self._build_status_unlocked()

    def _stop_unlocked(self) -> dict[str, Any]:
        if self._state is not None:
            try:
                self._state.kill_all_active()
            except Exception as exc:
                self._logger.warning("Error killing active runs during stop: %s", exc)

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
        self._logger.info("DroidDeck-PC-Bridge agent stopped")
        return self._build_status_unlocked()

    # --- Decky RPC methods exposed to frontend ---

    async def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._build_status_unlocked()

    async def start_agent(
        self,
        mode: str | None = None,
        port: int | None = None,
        custom_token: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                return self._start_unlocked(mode=mode, port=port, custom_token=custom_token)
            except Exception as exc:
                self._last_error = str(exc)
                return self._build_status_unlocked()

    async def stop_agent(self) -> dict[str, Any]:
        with self._lock:
            return self._stop_unlocked()

    async def set_mode(self, mode: str) -> dict[str, Any]:
        with self._lock:
            target = mode.strip().lower()
            if target not in ("usb", "lan"):
                self._last_error = f"Unsupported mode: {mode}"
                return self._build_status_unlocked()

            was_running = self._is_running_unlocked()
            prev_port = self._active_port if was_running else None
            self._settings["mode"] = target
            if target == "lan" and not self._settings.get("token"):
                self._settings["token"] = secrets.token_urlsafe(24)
            self._save_settings()

            if was_running:
                try:
                    return self._start_unlocked(mode=target, port=prev_port)
                except Exception as exc:
                    self._last_error = str(exc)
            return self._build_status_unlocked()

    async def regenerate_token(self) -> dict[str, Any]:
        with self._lock:
            new_token = secrets.token_urlsafe(24)
            self._settings["token"] = new_token
            self._save_settings()
            if self._state is not None and self._settings.get("mode") == "lan":
                self._state.token = new_token
            return self._build_status_unlocked()

    async def set_auto_start(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._settings["auto_start"] = bool(enabled)
            self._save_settings()
            return self._build_status_unlocked()

    async def kill_all_runs(self) -> dict[str, Any]:
        with self._lock:
            killed_runs: list[str] = []
            cleaned_prefixes = 0

            state = self._state
            if state is None:
                state = self._agent_mod.AgentState(
                    workspace=self._workspace,
                    steam_dir=self._steam_dir,
                    token=None,
                    mock=self._mock,
                )

            try:
                killed_runs = state.kill_all_active()
            except Exception as exc:
                self._logger.warning("kill_all_active error: %s", exc)

            # Also run wineserver -k across all workspace prefixes to reap stray Wine/FEX children
            protons = self._agent_mod.discover_protons(self._steam_dir, mock=self._mock)
            primary_proton = protons[0] if protons else None
            if state.prefixes_dir.is_dir():
                for entry in sorted(state.prefixes_dir.iterdir()):
                    if entry.is_dir():
                        try:
                            state.kill_wineserver_for_prefix(entry, primary_proton)
                            cleaned_prefixes += 1
                        except Exception:
                            pass

            status = self._build_status_unlocked()
            status["killed_runs"] = killed_runs
            status["killed_count"] = len(killed_runs)
            status["cleaned_prefixes"] = cleaned_prefixes
            return status

    # --- Decky lifecycle hooks ---

    async def _main(self) -> None:
        self._logger.info("DroidDeck-PC-Bridge Decky plugin initialized (workspace=%s)", self._workspace)
        with self._lock:
            if self._settings.get("auto_start"):
                try:
                    self._start_unlocked()
                except Exception as exc:
                    self._logger.error("Auto-start failed: %s", exc)

    async def _unload(self) -> None:
        with self._lock:
            self._stop_unlocked()
        self._logger.info("DroidDeck-PC-Bridge Decky plugin unloaded")

    async def _migration(self) -> None:
        pass
