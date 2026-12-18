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

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel

from ddbg import __version__
from ddbg.adb import (
    LOGCAT_PRESETS,
    AdbError,
    ensure_forward,
    find_adb,
    list_devices,
    pick_device,
    screencap,
)
from ddbg.analyzer import analyze_text
from ddbg.config import DdbgConfig
from ddbg.presets import list_presets
from ddbg.scrcpy import ScrcpyManager

DEFAULT_STATIC_DIR = Path(__file__).resolve().parent / "static"
_APP_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class AnalyzeRequest(BaseModel):
    text: str = ""
    exit_code: int | None = None
    status: str | None = None


class ScrcpyStartRequest(BaseModel):
    serial: str | None = None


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
    target_url = (agent_url or active_cfg.agent_url).rstrip("/")
    target_token = token if token is not None else active_cfg.token
    resolved_static = (static_dir or DEFAULT_STATIC_DIR).resolve()
    scrcpy_mgr = ScrcpyManager(active_cfg.scrcpy_path)

    base_headers: dict[str, str] = {}
    if target_token:
        base_headers["Authorization"] = f"Bearer {target_token}"

    def _try_ensure_forward() -> str | None:
        if no_adb or not _is_loopback_url(target_url):
            return None
        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            return None
        try:
            dev = pick_device(adb_path, active_cfg.serial)
            ensure_forward(
                adb_path,
                local_port=_extract_port(target_url, active_cfg.local_port),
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
        adb_path = None if no_adb else find_adb(active_cfg.adb_path)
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
                    picked = next((d for d in ready if d.serial == active_cfg.serial), ready[0])
                    active_device = {
                        "serial": picked.serial,
                        "state": picked.state,
                        "model": picked.model,
                        "device": picked.device,
                    }
                    if _is_loopback_url(target_url):
                        await asyncio.to_thread(
                            ensure_forward,
                            adb_path,
                            _extract_port(target_url, active_cfg.local_port),
                            active_cfg.remote_port,
                            picked.serial,
                        )
                        forward_active = True
            except AdbError as exc:
                adb_error = str(exc)

        return {
            "version": __version__,
            "agent_url": target_url,
            "connection_mode": "usb" if (not no_adb and _is_loopback_url(target_url)) else "lan",
            "adb_found": adb_path is not None,
            "adb_error": adb_error,
            "forward_active": forward_active,
            "device": active_device,
            "devices": devices_info,
            "scrcpy": scrcpy_mgr.status(),
            "presets": [p.to_dict() for p in list_presets()],
            "logcat_presets": {
                k: {"label": v["label"], "description": v["description"]}
                for k, v in LOGCAT_PRESETS.items()
            },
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
        serial = body.serial if body and body.serial else active_cfg.serial
        if not serial and not no_adb:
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
        if no_adb:
            raise HTTPException(status_code=400, detail="ADB is disabled (--no-adb)")
        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            raise HTTPException(status_code=404, detail="ADB executable not found")
        try:
            dev = await asyncio.to_thread(pick_device, adb_path, active_cfg.serial)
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
        if no_adb:
            raise HTTPException(status_code=400, detail="ADB is disabled (--no-adb)")
        adb_path = find_adb(active_cfg.adb_path)
        if not adb_path:
            raise HTTPException(status_code=404, detail="ADB executable not found")
        try:
            dev = await asyncio.to_thread(pick_device, adb_path, active_cfg.serial)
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
                base_url=target_url,
                headers=base_headers,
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

    @api.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def proxy_agent_api(path: str, request: Request) -> Response:
        upstream_path = f"/api/{path}"
        if request.url.query:
            upstream_path = f"{upstream_path}?{request.url.query}"

        await asyncio.to_thread(_try_ensure_forward)

        is_sse = request.method == "GET" and path.rstrip("/").endswith("/stream")
        if is_sse:
            fwd_headers = dict(base_headers)
            last_event_id = request.headers.get("Last-Event-ID")
            if last_event_id:
                fwd_headers["Last-Event-ID"] = last_event_id

            async def _stream_proxy() -> AsyncIterator[bytes]:
                async with httpx.AsyncClient(
                    base_url=target_url,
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
        fwd_headers = dict(base_headers)
        for hdr in ("content-type", "x-file-sha256"):
            val = request.headers.get(hdr)
            if val:
                fwd_headers[hdr] = val

        try:
            async with httpx.AsyncClient(
                base_url=target_url,
                headers=fwd_headers,
                timeout=httpx.Timeout(120.0, connect=5.0),
                trust_env=False,
            ) as client:
                resp = await client.request(request.method, upstream_path, content=body)
        except httpx.HTTPError as exc:
            return JSONResponse(
                status_code=502,
                content={"error": "agent_unreachable", "message": f"Cannot reach agent at {target_url}: {exc}"},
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
