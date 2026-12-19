"""Local FastAPI bridge server for `ddbg ui`.

Hosts the built React/Vite Web console (`static/`), proxies `/api/*` REST and SSE
calls to the DroidDeck device agent, and exposes PC-local ADB/scrcpy/analyzer tools.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import io
import json
from pathlib import Path
import re
from typing import AsyncIterator
import urllib.parse
import zipfile

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel

from ddbg import __version__
from ddbg.adb import (
    LOGCAT_PRESETS,
    AdbError,
    AdbInputSession,
    adb_connect,
    check_input_permission,
    ensure_forward,
    find_adb,
    get_display_rotation,
    get_screen_size,
    list_devices,
    pick_device,
    screencap,
)
from ddbg.analyzer import analyze_text
from ddbg.config import DdbgConfig
from ddbg.presets import list_presets
from ddbg.remote import StreamMeta, stream_screencap_snapshots, stream_scrcpy_h264
from ddbg.scrcpy import ScrcpyManager, find_scrcpy_server
from ddbg.uhid import ScrcpyUhidController

DEFAULT_STATIC_DIR = Path(__file__).resolve().parent / "static"
_APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class AnalyzeRequest(BaseModel):
    text: str = ""
    exit_code: int | None = None
    status: str | None = None


class ScrcpyStartRequest(BaseModel):
    serial: str | None = None


class ConnectRequest(BaseModel):
    agent_url: str
    token: str | None = None
    adb_address: str | None = None
    no_adb: bool = False
    save: bool = True


_WS_KEY_SHORTCUTS: dict[str, str] = {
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


def _sanitize_rel_path(raw: str) -> str:
    cleaned = raw.replace("\\", "/").lstrip("/")
    if not cleaned:
        raise ValueError("Empty relative path")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"Unsafe relative path: {raw!r}")
    return "/".join(parts)


def _strip_common_root(entries: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    if len(entries) <= 1:
        return entries
    first_parts = [rel.split("/", 1) for rel, _ in entries]
    if all(len(p) == 2 for p in first_parts):
        roots = {p[0] for p in first_parts}
        if len(roots) == 1:
            return [(p[1], data) for p, (_, data) in zip(first_parts, entries)]
    return entries


def create_app(
    *,
    agent_url: str | None = None,
    token: str | None = None,
    no_adb: bool = False,
    static_dir: Path | None = None,
    cfg: DdbgConfig | None = None,
) -> FastAPI:
    active_cfg = cfg or DdbgConfig.load()
    conn_state: dict[str, object] = {
        "agent_url": (agent_url or active_cfg.agent_url).rstrip("/"),
        "token": token if token is not None else active_cfg.token,
        "no_adb": no_adb,
        "serial": active_cfg.serial,
    }
    resolved_static = (static_dir or DEFAULT_STATIC_DIR).resolve()
    scrcpy_mgr = ScrcpyManager(active_cfg.scrcpy_path)
    remote_stream_lock = asyncio.Lock()
    active_remote_tasks: list[asyncio.Task[object]] = []

    def _current_url() -> str:
        return str(conn_state["agent_url"])

    def _current_no_adb() -> bool:
        return bool(conn_state["no_adb"])

    def _current_serial() -> str | None:
        val = conn_state.get("serial")
        return str(val) if val else None

    def _auth_headers() -> dict[str, str]:
        tok = conn_state.get("token")
        return {"Authorization": f"Bearer {tok}"} if tok else {}

    def _try_ensure_forward() -> str | None:
        url_now = _current_url()
        if _current_no_adb() or not _is_loopback_url(url_now):
            return None
        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            return None
        try:
            dev = pick_device(adb_path, _current_serial())
            ensure_forward(
                adb_path,
                local_port=_extract_port(url_now, active_cfg.local_port),
                remote_port=active_cfg.remote_port,
                serial=dev.serial,
            )
            return dev.serial
        except AdbError:
            return None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        _try_ensure_forward()
        try:
            yield
        finally:
            scrcpy_mgr.stop()

    api = FastAPI(title="DroidDeck-PC-Bridge Local UI Server", version=__version__, lifespan=lifespan)

    @api.get("/local/status")
    async def local_status() -> dict[str, object]:
        url_now = _current_url()
        no_adb_now = _current_no_adb()
        serial_now = _current_serial()
        adb_path = None if no_adb_now else find_adb(active_cfg.adb_path)
        devices_info: list[dict[str, object]] = []
        active_device: dict[str, object] | None = None
        adb_error: str | None = None
        forward_active = False

        if adb_path:
            try:
                devices = await asyncio.to_thread(list_devices, adb_path)
                for d in devices:
                    item = {
                        "serial": d.serial,
                        "state": d.state,
                        "model": d.model,
                        "device": d.device,
                        "product": d.product,
                    }
                    devices_info.append(item)
                ready = [d for d in devices if d.state == "device"]
                if ready:
                    picked = next((d for d in ready if d.serial == serial_now), ready[0])
                    active_device = {
                        "serial": picked.serial,
                        "state": picked.state,
                        "model": picked.model,
                        "device": picked.device,
                    }
                    if _is_loopback_url(url_now):
                        await asyncio.to_thread(
                            ensure_forward,
                            adb_path,
                            _extract_port(url_now, active_cfg.local_port),
                            active_cfg.remote_port,
                            picked.serial,
                        )
                        forward_active = True
            except AdbError as exc:
                adb_error = str(exc)

        server_jar, server_ver = await asyncio.to_thread(find_scrcpy_server, active_cfg.scrcpy_path)
        scrcpy_st = scrcpy_mgr.status()
        scrcpy_st["server_available"] = server_jar is not None
        scrcpy_st["version"] = server_ver

        return {
            "version": __version__,
            "agent_url": url_now,
            "has_token": bool(conn_state.get("token")),
            "no_adb": no_adb_now,
            "serial": serial_now,
            "connection_mode": "usb" if (not no_adb_now and _is_loopback_url(url_now)) else "lan",
            "adb_found": adb_path is not None,
            "adb_error": adb_error,
            "forward_active": forward_active,
            "device": active_device,
            "devices": devices_info,
            "scrcpy": scrcpy_st,
            "presets": [p.to_dict() for p in list_presets()],
            "logcat_presets": {
                k: {"label": v["label"], "description": v["description"]}
                for k, v in LOGCAT_PRESETS.items()
            },
        }

    @api.post("/local/connect")
    async def local_connect(body: ConnectRequest) -> dict[str, object]:
        raw_url = body.agent_url.strip().rstrip("/")
        if not raw_url:
            raise HTTPException(status_code=400, detail="agent_url is required")
        if "://" not in raw_url:
            raw_url = f"http://{raw_url}"
            if ":" not in urllib.parse.urlsplit(raw_url).netloc:
                raw_url = f"{raw_url}:18080"

        adb_msg: str | None = None
        new_serial: str | None = None
        if body.adb_address and body.adb_address.strip() and not body.no_adb:
            adb_path = find_adb(active_cfg.adb_path)
            if not adb_path:
                raise HTTPException(status_code=404, detail="ADB binary not found on PC")
            addr = body.adb_address.strip()
            if ":" not in addr:
                addr = f"{addr}:5555"
            try:
                adb_msg = await asyncio.to_thread(adb_connect, adb_path, addr)
                new_serial = addr
            except AdbError as exc:
                raise HTTPException(status_code=502, detail=f"adb connect failed: {exc}") from exc

        conn_state["agent_url"] = raw_url
        conn_state["token"] = body.token.strip() if body.token and body.token.strip() else None
        conn_state["no_adb"] = body.no_adb
        conn_state["serial"] = new_serial

        if body.save:
            active_cfg.agent_url = raw_url
            active_cfg.token = conn_state["token"]  # type: ignore[assignment]
            active_cfg.serial = new_serial
            active_cfg.save()

        await asyncio.to_thread(_try_ensure_forward)
        return {
            "ok": True,
            "agent_url": raw_url,
            "has_token": bool(conn_state["token"]),
            "serial": new_serial,
            "adb_message": adb_msg,
        }

    @api.get("/local/presets")
    async def local_presets() -> dict[str, object]:
        return {"presets": [p.to_dict() for p in list_presets()]}

    @api.post("/local/analyze")
    async def local_analyze(body: AnalyzeRequest) -> dict[str, object]:
        diags = analyze_text(body.text, exit_code=body.exit_code, status=body.status)
        return {"diagnostics": [d.to_dict() for d in diags]}

    @api.post("/local/scrcpy/start")
    async def local_scrcpy_start(body: ScrcpyStartRequest | None = None) -> dict[str, object]:
        serial = body.serial if body and body.serial else _current_serial()
        if not serial and not _current_no_adb():
            adb_path = find_adb(active_cfg.adb_path)
            if adb_path:
                try:
                    serial = (await asyncio.to_thread(pick_device, adb_path, None)).serial
                except AdbError:
                    serial = None
        try:
            return scrcpy_mgr.start(serial=serial)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to launch scrcpy: {exc}") from exc

    @api.post("/local/scrcpy/stop")
    async def local_scrcpy_stop() -> dict[str, object]:
        return scrcpy_mgr.stop()

    @api.post("/local/screencap")
    async def local_screencap() -> Response:
        if _current_no_adb():
            raise HTTPException(status_code=400, detail="ADB is disabled (--no-adb)")
        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            raise HTTPException(status_code=404, detail="ADB executable not found")
        try:
            dev = await asyncio.to_thread(pick_device, adb_path, _current_serial())
            png = await asyncio.to_thread(screencap, adb_path, dev.serial)
            return Response(
                content=png,
                media_type="image/png",
                headers={"Cache-Control": "no-store"},
            )
        except AdbError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @api.get("/local/logcat/stream")
    async def local_logcat_stream(
        request: Request,
        preset: str = "droiddeck",
        query: str = "",
        tail: int = 80,
    ) -> StreamingResponse:
        if _current_no_adb():
            raise HTTPException(status_code=400, detail="ADB is disabled (--no-adb)")
        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            raise HTTPException(status_code=404, detail="ADB executable not found")
        try:
            dev = await asyncio.to_thread(pick_device, adb_path, _current_serial())
        except AdbError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        preset_info = LOGCAT_PRESETS.get(preset, LOGCAT_PRESETS["droiddeck"])
        preset_re = re.compile(preset_info["pattern"], re.IGNORECASE) if preset_info["pattern"] else None
        query_re: re.Pattern[str] | None = None
        if query.strip():
            try:
                query_re = re.compile(query.strip(), re.IGNORECASE)
            except re.error:
                query_re = re.compile(re.escape(query.strip()), re.IGNORECASE)

        tail_clamped = max(10, min(tail, 500))

        async def _iter_logcat() -> AsyncIterator[bytes]:
            proc = await asyncio.create_subprocess_exec(
                adb_path,
                "-s",
                dev.serial,
                "logcat",
                "-v",
                "time",
                "-T",
                str(tail_clamped),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                assert proc.stdout is not None
                yield f"event: meta\ndata: {json.dumps({'serial': dev.serial, 'preset': preset})}\n\n".encode("utf-8")
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        raw = await asyncio.wait_for(proc.stdout.readline(), timeout=1.0)
                    except asyncio.TimeoutError:
                        yield b": keepalive\n\n"
                        continue
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        continue
                    if preset_re and not preset_re.search(line):
                        continue
                    if query_re and not query_re.search(line):
                        continue
                    payload = json.dumps({"line": line}, ensure_ascii=False)
                    yield f"event: logcat\ndata: {payload}\n\n".encode("utf-8")
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        proc.kill()

        return StreamingResponse(
            _iter_logcat(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @api.post("/local/apps/{app_name}/upload-batch")
    async def local_upload_batch(
        app_name: str,
        files: list[UploadFile] = File(...),
        relative_paths: list[str] = Form(default=[]),
    ) -> dict[str, object]:
        if not app_name or app_name in (".", "..") or not _APP_NAME_RE.match(app_name):
            raise HTTPException(status_code=400, detail=f"Invalid app name: {app_name!r}")

        entries: list[tuple[str, bytes]] = []
        for idx, uf in enumerate(files):
            raw_bytes = await uf.read()
            raw_rel = (
                relative_paths[idx]
                if idx < len(relative_paths) and relative_paths[idx]
                else (uf.filename or f"file_{idx}")
            )
            if raw_rel.lower().endswith(".zip") and len(files) == 1:
                try:
                    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            if info.filename.startswith("__MACOSX/") or info.filename.endswith("/.DS_Store"):
                                continue
                            safe_rel = _sanitize_rel_path(info.filename)
                            entries.append((safe_rel, zf.read(info.filename)))
                except (zipfile.BadZipFile, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"Invalid zip archive: {exc}") from exc
            else:
                try:
                    safe_rel = _sanitize_rel_path(raw_rel)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                entries.append((safe_rel, raw_bytes))

        if not entries:
            raise HTTPException(status_code=400, detail="No uploadable files found")

        entries = _strip_common_root(entries)
        encoded_app = urllib.parse.quote(app_name, safe="")
        await asyncio.to_thread(_try_ensure_forward)

        uploaded: list[str] = []
        skipped: list[str] = []
        total_bytes = 0

        try:
            async with httpx.AsyncClient(
                base_url=_current_url(),
                headers=_auth_headers(),
                timeout=httpx.Timeout(300.0, connect=5.0),
                trust_env=False,
            ) as client:
                manifest_resp = await client.get(f"/api/apps/{encoded_app}/manifest")
                remote_files: dict[str, dict[str, object]] = {}
                if manifest_resp.status_code == 200:
                    remote_files = dict(manifest_resp.json().get("files") or {})

                for rel_path, data in entries:
                    digest = hashlib.sha256(data).hexdigest()
                    prev = remote_files.get(rel_path)
                    if prev and prev.get("size") == len(data) and prev.get("sha256") == digest:
                        skipped.append(rel_path)
                        continue
                    resp = await client.post(
                        f"/api/apps/{encoded_app}/upload",
                        params={"path": rel_path},
                        headers={
                            "Content-Length": str(len(data)),
                            "X-File-SHA256": digest,
                        },
                        content=data,
                    )
                    if not (200 <= resp.status_code < 300):
                        raise HTTPException(status_code=resp.status_code, detail=resp.text)
                    uploaded.append(rel_path)
                    total_bytes += len(data)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Cannot reach device agent: {exc}") from exc

        return {
            "app": app_name,
            "uploaded": uploaded,
            "skipped": skipped,
            "total_bytes": total_bytes,
            "file_count": len(entries),
        }

    @api.websocket("/local/remote/ws")
    async def local_remote_ws(
        websocket: WebSocket,
        mode: str = "auto",
        display: str = "mirror",
        virtual_res: str = "1280x720",
        start_app: str = "com.droiddeck.launcher",
        max_size: int = 1280,
        max_fps: int = 30,
        bit_rate: int = 4_000_000,
        snap_fps: float = 3.0,
    ) -> None:
        await websocket.accept()
        if _current_no_adb():
            await websocket.send_json({"type": "error", "message": "ADB is disabled (--no-adb)."})
            await websocket.close(code=1008)
            return

        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            await websocket.send_json({"type": "error", "message": "ADB binary not found on PC."})
            await websocket.close(code=1011)
            return

        try:
            dev = await asyncio.to_thread(pick_device, adb_path, _current_serial())
        except AdbError as exc:
            await websocket.send_json({"type": "error", "message": str(exc)})
            await websocket.close(code=1011)
            return

        serial = dev.serial
        input_session = AdbInputSession(adb_path, serial=serial)
        uhid_ctrl: list[ScrcpyUhidController | None] = [None]
        adb_input_warned: list[bool] = [False]
        phys_size: list[int] = [0, 0]
        video_size: list[int] = [0, 0]
        try:
            pw, ph = await asyncio.to_thread(get_screen_size, adb_path, serial)
            phys_size[0], phys_size[1] = pw, ph
        except AdbError:
            pass

        def _oriented_phys() -> tuple[int, int]:
            pw, ph = phys_size[0], phys_size[1]
            vw, vh = video_size[0], video_size[1]
            if pw <= 0 or ph <= 0:
                return (vw, vh)
            if vw > 0 and vh > 0 and ((vw > vh and pw < ph) or (vw < vh and pw > ph)):
                return (ph, pw)
            return (pw, ph)

        def _norm_to_px(nx: float, ny: float) -> tuple[int, int]:
            w, h = _oriented_phys()
            if w <= 0 or h <= 0:
                return (int(round(nx)), int(round(ny)))
            px = max(0, min(w - 1, int(round(nx * w))))
            py = max(0, min(h - 1, int(round(ny * h))))
            return (px, py)

        async def _warn_adb_permission_once() -> None:
            if adb_input_warned[0]:
                return
            adb_input_warned[0] = True
            ok, reason = await asyncio.to_thread(check_input_permission, adb_path, serial)
            if not ok and reason:
                await websocket.send_json({"type": "input_warning", "message": reason})

        async def _recv_controls() -> None:
            while True:
                msg = await websocket.receive_json()
                if not isinstance(msg, dict):
                    continue
                kind = str(msg.get("type") or "").lower()
                ctrl = uhid_ctrl[0]
                use_uhid = ctrl is not None and ctrl.is_open
                try:
                    if use_uhid:
                        assert ctrl is not None
                        if kind == "pointer_down":
                            await ctrl.pointer_down(
                                float(msg["x"]),
                                float(msg["y"]),
                                button=int(msg.get("button") or 0),
                            )
                        elif kind == "pointer_move":
                            await ctrl.pointer_move(
                                float(msg["x"]),
                                float(msg["y"]),
                                pressed=bool(msg.get("pressed", True)),
                                button=int(msg.get("button") or 0),
                            )
                        elif kind == "pointer_up":
                            await ctrl.pointer_up(float(msg["x"]), float(msg["y"]))
                        elif kind == "pointer_leave":
                            await ctrl.pointer_leave()
                        elif kind == "wheel":
                            await ctrl.scroll(int(msg.get("dy") or 0))
                        elif kind == "key_down":
                            await ctrl.key_down(str(msg.get("code") or ""))
                        elif kind == "key_up":
                            await ctrl.key_up(str(msg.get("code") or ""))
                        elif kind == "release_all":
                            await ctrl.release_all_keys()
                        elif kind == "tap":
                            await ctrl.tap(float(msg["x"]), float(msg["y"]))
                        elif kind == "swipe":
                            await ctrl.swipe(
                                float(msg["x1"]),
                                float(msg["y1"]),
                                float(msg["x2"]),
                                float(msg["y2"]),
                                duration_ms=int(msg.get("duration_ms") or 180),
                            )
                        elif kind == "text":
                            await ctrl.type_text(str(msg.get("text") or ""))
                        elif kind == "start_app":
                            pkg = str(msg.get("package") or start_app or "com.droiddeck.launcher").strip()
                            if pkg:
                                await ctrl.start_app(pkg)
                        elif kind == "key":
                            raw_key = str(msg.get("keycode") or "").strip()
                            if raw_key and not await ctrl.nav_key(raw_key):
                                await _warn_adb_permission_once()
                                kc = _WS_KEY_SHORTCUTS.get(raw_key.lower(), raw_key)
                                await asyncio.to_thread(input_session.keyevent, kc)
                    else:
                        if kind == "tap":
                            await _warn_adb_permission_once()
                            px, py = _norm_to_px(float(msg["x"]), float(msg["y"]))
                            await asyncio.to_thread(input_session.tap, px, py)
                        elif kind == "swipe":
                            await _warn_adb_permission_once()
                            px1, py1 = _norm_to_px(float(msg["x1"]), float(msg["y1"]))
                            px2, py2 = _norm_to_px(float(msg["x2"]), float(msg["y2"]))
                            dur = int(msg.get("duration_ms") or 180)
                            await asyncio.to_thread(input_session.swipe, px1, py1, px2, py2, dur)
                        elif kind == "text":
                            await _warn_adb_permission_once()
                            await asyncio.to_thread(input_session.text, str(msg.get("text") or ""))
                        elif kind == "key":
                            await _warn_adb_permission_once()
                            raw_key = str(msg.get("keycode") or "").strip()
                            kc = _WS_KEY_SHORTCUTS.get(raw_key.lower(), raw_key)
                            if kc:
                                await asyncio.to_thread(input_session.keyevent, kc)
                except (ValueError, KeyError, AdbError, RuntimeError) as exc:
                    await websocket.send_json({"type": "warn", "message": str(exc)})

        resolved_display = "virtual" if display.strip().lower() == "virtual" else "mirror"

        async def _sync_uhid_rotation() -> None:
            ctrl = uhid_ctrl[0]
            if ctrl is None:
                return
            if resolved_display == "virtual":
                ctrl.set_rotation(0)
                return
            try:
                rot = await asyncio.to_thread(get_display_rotation, adb_path, serial)
                ctrl.set_rotation(rot)
            except Exception:
                pass

        async def _on_controller(ctrl: ScrcpyUhidController) -> None:
            uhid_ctrl[0] = ctrl
            await _sync_uhid_rotation()

        async def _send_video() -> None:
            req_mode = mode.lower()
            fallback_note: str | None = None
            if req_mode in ("auto", "h264"):
                try:
                    async for item in stream_scrcpy_h264(
                        adb_path,
                        serial,
                        scrcpy_path=active_cfg.scrcpy_path,
                        max_size=max_size,
                        max_fps=max_fps,
                        bit_rate=bit_rate,
                        enable_control=True,
                        on_controller=_on_controller,
                        display_mode=resolved_display,
                        virtual_display=virtual_res,
                        start_app=start_app if resolved_display == "virtual" else None,
                    ):
                        if isinstance(item, StreamMeta):
                            video_size[0], video_size[1] = item.width, item.height
                            await _sync_uhid_rotation()
                            await websocket.send_json(item.to_dict())
                        else:
                            await websocket.send_bytes(item)
                    return
                except Exception as exc:
                    uhid_ctrl[0] = None
                    if req_mode == "h264":
                        await websocket.send_json({"type": "error", "message": f"scrcpy H.264 failed: {exc}"})
                        return
                    fallback_note = f"H.264 不可用，已自动降级为快照流：{exc}"

            # Snapshot mode uses ADB shell input; proactively check INJECT_EVENTS permission
            await _warn_adb_permission_once()
            async for item in stream_screencap_snapshots(adb_path, serial, fps=snap_fps, note=fallback_note):
                if isinstance(item, StreamMeta):
                    item.input_mode = "adb"
                    video_size[0], video_size[1] = item.width, item.height
                    await websocket.send_json(item.to_dict())
                else:
                    await websocket.send_bytes(item)

        # If a previous remote WS session is still shutting down (e.g. quality switch),
        # cancel it and wait until its scrcpy-server + UHID devices are cleanly destroyed.
        for prev in list(active_remote_tasks):
            if not prev.done():
                prev.cancel()

        async with remote_stream_lock:
            send_task = asyncio.create_task(_send_video())
            recv_task = asyncio.create_task(_recv_controls())
            active_remote_tasks[:] = [send_task, recv_task]
            try:
                done, pending = await asyncio.wait(
                    {send_task, recv_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for t in done:
                    if t.cancelled():
                        continue
                    exc = t.exception()
                    if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                        try:
                            await websocket.send_json({"type": "error", "message": str(exc)})
                        except Exception:
                            pass
            finally:
                send_task.cancel()
                recv_task.cancel()
                await asyncio.gather(send_task, recv_task, return_exceptions=True)
                active_remote_tasks.clear()
                input_session.close()
                try:
                    await websocket.close()
                except Exception:
                    pass

    @api.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def proxy_agent_api(path: str, request: Request) -> Response:
        url_now = _current_url()
        upstream_path = f"/api/{path}"
        if request.url.query:
            upstream_path = f"{upstream_path}?{request.url.query}"

        await asyncio.to_thread(_try_ensure_forward)

        is_sse = request.method == "GET" and path.rstrip("/").endswith("/stream")
        if is_sse:
            fwd_headers = _auth_headers()
            last_event_id = request.headers.get("Last-Event-ID")
            if last_event_id:
                fwd_headers["Last-Event-ID"] = last_event_id

            async def _stream_proxy() -> AsyncIterator[bytes]:
                async with httpx.AsyncClient(
                    base_url=url_now,
                    headers=fwd_headers,
                    timeout=httpx.Timeout(connect=5.0, read=None, write=15.0, pool=15.0),
                    trust_env=False,
                ) as client:
                    try:
                        async with client.stream("GET", upstream_path) as resp:
                            async for chunk in resp.aiter_bytes():
                                if await request.is_disconnected():
                                    break
                                yield chunk
                    except httpx.HTTPError as exc:
                        err_payload = json.dumps({"message": f"SSE upstream disconnected: {exc}"})
                        yield f"event: system\ndata: {err_payload}\n\n".encode("utf-8")

            return StreamingResponse(
                _stream_proxy(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                },
            )

        body = await request.body()
        fwd_headers = _auth_headers()
        for hdr in ("content-type", "x-file-sha256"):
            val = request.headers.get(hdr)
            if val:
                fwd_headers[hdr] = val

        try:
            async with httpx.AsyncClient(
                base_url=url_now,
                headers=fwd_headers,
                timeout=httpx.Timeout(120.0, connect=5.0),
                trust_env=False,
            ) as client:
                resp = await client.request(request.method, upstream_path, content=body)
        except httpx.HTTPError as exc:
            return JSONResponse(
                status_code=502,
                content={"error": "agent_unreachable", "message": f"Cannot reach agent at {url_now}: {exc}"},
            )

        resp_headers = {}
        ct = resp.headers.get("content-type")
        if ct:
            resp_headers["content-type"] = ct
        return Response(content=resp.content, status_code=resp.status_code, headers=resp_headers)

    assets_dir = resolved_static / "assets"
    if assets_dir.is_dir():
        api.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @api.get("/{full_path:path}", response_model=None)
    async def serve_spa(full_path: str) -> Response:
        if resolved_static.is_dir():
            if full_path:
                candidate = (resolved_static / full_path).resolve()
                try:
                    candidate.relative_to(resolved_static)
                    if candidate.is_file():
                        return FileResponse(candidate)
                except ValueError:
                    pass
            index_file = resolved_static / "index.html"
            if index_file.is_file():
                return FileResponse(index_file)

        return HTMLResponse(
            content=(
                "<html><body style='font-family:sans-serif;padding:2rem;background:#0f172a;color:#e2e8f0'>"
                "<h2>DroidDeck-PC-Bridge Web UI</h2>"
                "<p>Frontend static bundle is not built yet. Run:</p>"
                "<pre>cd web && npm install && npm run build</pre>"
                "<p>API bridge is running at <code>/local/status</code> and <code>/api/*</code>.</p>"
                "</body></html>"
            ),
            status_code=200,
        )

    return api
