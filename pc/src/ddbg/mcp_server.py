"""Model Context Protocol (MCP) server exposing DroidDeck-PC-Bridge to AI Agents."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import urllib.parse

from ddbg import __version__
from ddbg.adb import (
    LOGCAT_PRESETS,
    AdbError,
    AdbInputSession,
    check_input_permission,
    ensure_forward,
    find_adb,
    get_screen_size,
    list_devices,
    pick_device,
    screencap,
)
from ddbg.analyzer import analyze_logs, analyze_text
from ddbg.client import AgentClient
from ddbg.config import DdbgConfig
from ddbg.presets import list_presets, resolve_preset_env
from ddbg.sync import sync_app

try:
    from mcp.server.mcpserver import Image, MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - fallback for mcp v1
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]
    from mcp.server.fastmcp import Image  # type: ignore[no-redef]

    class ToolError(PermissionError):  # type: ignore[no-redef]
        pass


_SHORTCUT_KEYCODES: dict[str, str] = {
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "recents": "KEYCODE_APP_SWITCH",
    "enter": "KEYCODE_ENTER",
    "esc": "KEYCODE_ESCAPE",
    "escape": "KEYCODE_ESCAPE",
    "tab": "KEYCODE_TAB",
    "backspace": "KEYCODE_DEL",
    "space": "KEYCODE_SPACE",
    "up": "KEYCODE_DPAD_UP",
    "down": "KEYCODE_DPAD_DOWN",
    "left": "KEYCODE_DPAD_LEFT",
    "right": "KEYCODE_DPAD_RIGHT",
    "power": "KEYCODE_POWER",
}


def _is_loopback_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def _extract_port(url: str, default: int = 18080) -> int:
    parsed = urllib.parse.urlsplit(url)
    return parsed.port or default


def create_mcp_server(
    *,
    agent_url: str | None = None,
    token: str | None = None,
    no_adb: bool = False,
    read_only: bool = False,
    allow_input: bool = True,
    cfg: DdbgConfig | None = None,
) -> MCPServer:
    """Build and return the configured DroidDeck-PC-Bridge MCP server."""
    active_cfg = cfg or DdbgConfig.load()
    target_url = (agent_url or active_cfg.agent_url).rstrip("/")
    target_token = token if token is not None else active_cfg.token

    input_sessions: dict[str, AdbInputSession] = {}
    verified_input_serials: set[str] = set()

    def _get_adb_and_serial() -> tuple[str, str]:
        if no_adb:
            raise RuntimeError("ADB is disabled (--no-adb).")
        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            raise RuntimeError("ADB binary not found on PC.")
        dev = pick_device(adb_path, active_cfg.serial)
        return adb_path, dev.serial

    def _client() -> AgentClient:
        if not no_adb and _is_loopback_url(target_url):
            adb_path = find_adb(active_cfg.adb_path)
            if adb_path:
                try:
                    dev = pick_device(adb_path, active_cfg.serial)
                    ensure_forward(
                        adb_path,
                        local_port=_extract_port(target_url, active_cfg.local_port),
                        remote_port=active_cfg.remote_port,
                        serial=dev.serial,
                    )
                except AdbError:
                    pass
        return AgentClient(target_url, token=target_token)

    def _get_input_session(adb_path: str, serial: str) -> AdbInputSession:
        sess = input_sessions.get(serial)
        if sess is None or sess.adb_path != adb_path:
            sess = AdbInputSession(adb_path, serial=serial)
            input_sessions[serial] = sess
        return sess

    def _require_writable(tool_name: str) -> None:
        if read_only:
            raise ToolError(f"{tool_name} is disabled because `ddbg mcp` is running in --read-only mode.")

    server = MCPServer(
        name="DroidDeck-PC-Bridge",
        instructions=(
            "Cross-device Proton/Wine debugging bridge for DroidDeck on Android (USB or LAN). "
            "Use ddbg_status first to check device/agent connectivity, ddbg_push to upload .exe files, "
            "ddbg_run to execute them via DroidDeck-Proton, ddbg_analyze to diagnose failures, "
            "ddbg_screenshot to inspect GUI rendering, and ddbg_input to interact with the screen."
        ),
    )

    @server.tool(description="Check ADB device connectivity, port forwarding, and DroidDeck agent status (Protons, snapshot, disk, active runs).")
    def ddbg_status() -> dict[str, object]:
        result: dict[str, object] = {
            "version": __version__,
            "agent_url": target_url,
            "read_only": read_only,
            "allow_input": allow_input and not read_only,
            "adb": {"enabled": not no_adb, "found": False, "devices": [], "error": None},
            "agent": {"online": False, "info": None, "error": None},
        }
        if not no_adb:
            adb_path = find_adb(active_cfg.adb_path)
            if adb_path:
                result["adb"]["found"] = True  # type: ignore[index]
                try:
                    devs = list_devices(adb_path)
                    result["adb"]["devices"] = [  # type: ignore[index]
                        {"serial": d.serial, "state": d.state, "model": d.model, "device": d.device}
                        for d in devs
                    ]
                except AdbError as exc:
                    result["adb"]["error"] = str(exc)  # type: ignore[index]
        try:
            with _client() as client:
                info = client.info()
            result["agent"] = {"online": True, "info": info, "error": None}
        except Exception as exc:
            result["agent"] = {"online": False, "info": None, "error": str(exc)}
        return result

    @server.tool(description="List built-in Proton/Wine/DXVK debugging environment presets.")
    def ddbg_presets() -> list[dict[str, object]]:
        return [p.to_dict() for p in list_presets()]

    @server.tool(description="List uploaded apps in the DroidDeck workspace, or inspect the file manifest of a specific app.")
    def ddbg_list_apps(app: str | None = None) -> dict[str, object]:
        with _client() as client:
            if app:
                files = client.get_manifest(app)
                return {"app": app, "files": files, "file_count": len(files)}
            apps = client.list_apps()
            return {"apps": apps}

    @server.tool(description="List recent Proton/Wine runs recorded by the DroidDeck device agent.")
    def ddbg_list_runs(limit: int = 20) -> list[dict[str, object]]:
        with _client() as client:
            runs = client.list_runs()
        return runs[: max(1, min(limit, 100))]

    @server.tool(description="Fetch archived log output for a completed or active run (returns the last `tail` lines to save tokens).")
    def ddbg_get_logs(run_id: str, tail: int = 200) -> dict[str, object]:
        with _client() as client:
            meta = client.get_run(run_id)
            raw = client.get_run_log(run_id)
        lines = raw.splitlines()
        limit = max(1, min(tail, 2000))
        sliced = lines[-limit:] if len(lines) > limit else lines
        return {
            "run_id": run_id,
            "status": meta.get("status"),
            "exit_code": meta.get("exit_code"),
            "total_lines": len(lines),
            "returned_lines": len(sliced),
            "truncated": len(lines) > len(sliced),
            "log": "\n".join(sliced),
        }

    @server.tool(description="Run the rule-based Proton/Wine/Vulkan diagnostic analyzer on a remote run ID or raw log text.")
    def ddbg_analyze(
        run_id: str | None = None,
        text: str | None = None,
        exit_code: int | None = None,
        status: str | None = None,
    ) -> dict[str, object]:
        resolved_exit = exit_code
        resolved_status = status
        if run_id:
            with _client() as client:
                meta = client.get_run(run_id)
                log_text = client.get_run_log(run_id)
            if resolved_exit is None and meta.get("exit_code") is not None:
                resolved_exit = int(meta["exit_code"])  # type: ignore[arg-type]
            if resolved_status is None and meta.get("status") is not None:
                resolved_status = str(meta["status"])
        elif text is not None:
            log_text = text
        else:
            raise ValueError("Provide either `run_id` or `text`.")
        diags = analyze_text(log_text, exit_code=resolved_exit, status=resolved_status)
        return {
            "count": len(diags),
            "diagnostics": [d.to_dict() for d in diags],
        }

    @server.tool(description="Capture recent filtered Android host logcat lines. Presets: droiddeck, vulkan, fex, activity, all.")
    def ddbg_logcat(preset: str = "droiddeck", lines: int = 120, query: str = "") -> dict[str, object]:
        adb_path, serial = _get_adb_and_serial()
        limit = max(10, min(lines, 1000))
        proc = subprocess.run(
            [adb_path, "-s", serial, "logcat", "-d", "-v", "time", "-t", str(limit * 4)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "adb logcat failed")
        preset_info = LOGCAT_PRESETS.get(preset, LOGCAT_PRESETS["droiddeck"])
        preset_re = re.compile(preset_info["pattern"], re.IGNORECASE) if preset_info["pattern"] else None
        query_re: re.Pattern[str] | None = None
        if query.strip():
            try:
                query_re = re.compile(query.strip(), re.IGNORECASE)
            except re.error:
                query_re = re.compile(re.escape(query.strip()), re.IGNORECASE)
        matched: list[str] = []
        for raw_line in proc.stdout.splitlines():
            if preset_re and not preset_re.search(raw_line):
                continue
            if query_re and not query_re.search(raw_line):
                continue
            matched.append(raw_line)
        tail_lines = matched[-limit:]
        return {
            "serial": serial,
            "preset": preset,
            "returned_lines": len(tail_lines),
            "log": "\n".join(tail_lines),
        }

    @server.tool(description="Capture a PNG screenshot of the connected Android / DroidDeck screen via ADB.")
    def ddbg_screenshot() -> Image:
        adb_path, serial = _get_adb_and_serial()
        png = screencap(adb_path, serial=serial)
        return Image(data=png, format="png")

    @server.tool(description="Incrementally sync a local Windows .exe file or directory to a DroidDeck app using SHA256 diffing (supports transport='auto'|'files'|'tar').")
    def ddbg_push(local_path: str, app: str, clean: bool = False, transport: str = "auto") -> dict[str, object]:
        _require_writable("ddbg_push")
        src = Path(local_path).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"Local path not found: {local_path}")
        if transport not in ("auto", "files", "tar"):
            raise ValueError("transport must be 'auto', 'files', or 'tar'")
        with _client() as client:
            res = sync_app(client, app, src, clean=clean, transport=transport)  # type: ignore[arg-type]
        return {
            "app": app,
            "transport_used": res.transport_used,
            "uploaded_files": res.uploaded_files,
            "uploaded_bytes": res.uploaded_bytes,
            "skipped_files": res.skipped_files,
            "skipped_bytes": res.skipped_bytes,
            "deleted_files": res.deleted_files,
        }

    @server.tool(
        description=(
            "Run a pushed Windows .exe on DroidDeck via Proton/Wine. "
            "Set wait=True (default) to collect exit code, log tail, and automatic diagnostics. "
            "Set wait=False for long-running GUI apps so you can inspect screenshots or inject input."
        )
    )
    def ddbg_run(
        app: str,
        exe: str,
        args: list[str] | None = None,
        proton: str | None = None,
        prefix: str = "default",
        mode: str = "gui",
        verb: str = "wine",
        wrap: str = "direct",
        wrap_args: list[str] | None = None,
        presets: list[str] | None = None,
        env: dict[str, str] | None = None,
        timeout: float | None = 60.0,
        wait: bool = True,
        max_log_lines: int = 300,
    ) -> dict[str, object]:
        _require_writable("ddbg_run")
        env_map = resolve_preset_env(presets or [], env or {})
        with _client() as client:
            meta = client.start_run(
                app=app,
                exe=exe,
                args=args or [],
                proton=proton,
                prefix=prefix,
                mode=mode,
                verb=verb,
                wrap=wrap,
                wrap_args=wrap_args or [],
                env=env_map,
                timeout=timeout,
            )
            run_id = str(meta["run_id"])
            if not wait:
                return {"run_id": run_id, "status": "running", "meta": meta}

            captured: list[str] = []
            status = "unknown"
            exit_code: int | None = None
            duration_ms = 0
            for ev in client.stream_run(run_id):
                if ev.event in ("stdout", "stderr", "proton_log"):
                    captured.append(str(ev.data.get("line", "")))
                elif ev.event == "exit":
                    status = str(ev.data.get("status", "exited"))
                    raw_code = ev.data.get("exit_code")
                    exit_code = int(raw_code) if raw_code is not None else None
                    duration_ms = int(ev.data.get("duration_ms") or 0)
                    break

        diags = analyze_logs(captured, exit_code=exit_code, status=status)
        limit = max(1, min(max_log_lines, 2000))
        tail = captured[-limit:] if len(captured) > limit else captured
        return {
            "run_id": run_id,
            "status": status,
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "total_log_lines": len(captured),
            "truncated": len(captured) > len(tail),
            "log_tail": "\n".join(tail),
            "diagnostics": [d.to_dict() for d in diags],
        }

    @server.tool(description="Terminate an active run on DroidDeck and stop its Wine/FEX process group via wineserver -k.")
    def ddbg_kill(run_id: str) -> dict[str, object]:
        _require_writable("ddbg_kill")
        with _client() as client:
            return client.kill_run(run_id)

    @server.tool(description="Manage isolated Wine/Proton prefixes. action: 'list', 'reset', or 'delete'.")
    def ddbg_prefix_manage(action: str, name: str = "default") -> dict[str, object]:
        act = action.strip().lower()
        with _client() as client:
            if act == "list":
                return {"prefixes": client.list_prefixes()}
            _require_writable(f"ddbg_prefix_manage({act})")
            if act == "reset":
                return client.reset_prefix(name)
            if act == "delete":
                return client.delete_prefix(name)
        raise ValueError("action must be 'list', 'reset', or 'delete'")

    @server.tool(
        description=(
            "Inject touch or keyboard input into the Android / DroidDeck screen via persistent ADB shell. "
            "action: 'tap', 'swipe', 'text', 'keyevent', or shortcut ('back', 'home', 'recents', 'enter', 'esc', 'tab', 'backspace'). "
            "Set normalized=True to pass coordinates in [0.0, 1.0]."
        )
    )
    def ddbg_input(
        action: str,
        x: float | None = None,
        y: float | None = None,
        x2: float | None = None,
        y2: float | None = None,
        duration_ms: int = 180,
        text: str = "",
        keycode: str = "",
        normalized: bool = False,
    ) -> dict[str, object]:
        _require_writable("ddbg_input")
        if not allow_input:
            raise ToolError("ddbg_input is disabled (--no-input).")
        adb_path, serial = _get_adb_and_serial()
        if serial not in verified_input_serials:
            ok_perm, perm_err = check_input_permission(adb_path, serial)
            if not ok_perm:
                raise ToolError(perm_err or "ADB input injection is blocked by Android permissions.")
            verified_input_serials.add(serial)
        sess = _get_input_session(adb_path, serial)
        act = action.strip().lower()

        def _to_px(vx: float | None, vy: float | None) -> tuple[int, int]:
            if vx is None or vy is None:
                raise ValueError(f"Action {act!r} requires x and y coordinates.")
            if normalized:
                sw, sh = get_screen_size(adb_path, serial=serial)
                px = max(0, min(sw - 1, int(round(vx * sw))))
                py = max(0, min(sh - 1, int(round(vy * sh))))
                return px, py
            return int(round(vx)), int(round(vy))

        if act == "tap":
            px, py = _to_px(x, y)
            sess.tap(px, py)
            return {"ok": True, "action": "tap", "x": px, "y": py}
        if act == "swipe":
            px1, py1 = _to_px(x, y)
            px2, py2 = _to_px(x2, y2)
            sess.swipe(px1, py1, px2, py2, duration_ms=duration_ms)
            return {"ok": True, "action": "swipe", "x1": px1, "y1": py1, "x2": px2, "y2": py2, "duration_ms": duration_ms}
        if act == "text":
            sess.text(text)
            return {"ok": True, "action": "text", "length": len(text)}
        if act == "keyevent":
            if not keycode:
                raise ValueError("Action 'keyevent' requires `keycode`.")
            sess.keyevent(keycode)
            return {"ok": True, "action": "keyevent", "keycode": keycode}
        if act in _SHORTCUT_KEYCODES:
            kc = _SHORTCUT_KEYCODES[act]
            sess.keyevent(kc)
            return {"ok": True, "action": act, "keycode": kc}
        raise ValueError(f"Unsupported input action: {action!r}")

    @server.tool(
        description="List saved Exe Launcher profiles stored on the DroidDeck device (visible directly in the DroidDeck Desktop Launcher App)."
    )
    def ddbg_list_profiles() -> list[dict[str, object]]:
        with _client() as client:
            return client.list_profiles()

    @server.tool(
        description=(
            "Save a verified working Proton/Wine launch recipe to the DroidDeck on-device Exe Launcher "
            "so the user can launch this .exe directly from DroidDeck desktop without a PC."
        )
    )
    def ddbg_save_profile(
        name: str,
        app: str | None = None,
        exe: str | None = None,
        exe_path: str | None = None,
        args: list[str] | None = None,
        proton: str | None = None,
        prefix: str = "default",
        mode: str = "gui",
        verb: str = "wine",
        wrap: str = "direct",
        wrap_args: list[str] | None = None,
        presets: list[str] | None = None,
        env: dict[str, str] | None = None,
        notes: str = "",
        profile_id: str | None = None,
    ) -> dict[str, object]:
        _require_writable("ddbg_save_profile")
        resolved_env = resolve_preset_env(presets or [], env or {})
        payload: dict[str, object] = {
            "name": name,
            "app": app,
            "exe": exe,
            "exe_path": exe_path,
            "args": args or [],
            "proton": proton,
            "prefix": prefix,
            "mode": mode,
            "verb": verb,
            "wrap": wrap,
            "wrap_args": wrap_args or [],
            "presets": presets or [],
            "env": resolved_env,
            "notes": notes,
        }
        if profile_id:
            payload["id"] = profile_id
        with _client() as client:
            return client.save_profile(payload)

    @server.tool(description="Launch a saved Exe Launcher profile on the DroidDeck device by its profile_id.")
    def ddbg_launch_profile(profile_id: str) -> dict[str, object]:
        _require_writable("ddbg_launch_profile")
        with _client() as client:
            return client.launch_profile(profile_id)

    return server


def run_mcp_stdio(
    *,
    agent_url: str | None = None,
    token: str | None = None,
    no_adb: bool = False,
    read_only: bool = False,
    allow_input: bool = True,
) -> None:
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    srv = create_mcp_server(
        agent_url=agent_url,
        token=token,
        no_adb=no_adb,
        read_only=read_only,
        allow_input=allow_input,
    )
    srv.run(transport="stdio")
