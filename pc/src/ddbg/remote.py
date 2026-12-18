"""Low-latency remote screen streaming (scrcpy-server H.264 + screencap fallback)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import random
import socket
import struct
import subprocess
from typing import AsyncIterator

from ddbg.adb import AdbError, get_screen_size, push_file, remove_forward, screencap
from ddbg.scrcpy import find_scrcpy_server

# Binary WebSocket frame type prefixes (1 byte header)
FRAME_H264_DELTA = 0x00
FRAME_H264_CONFIG = 0x01
FRAME_H264_KEY = 0x02
FRAME_PNG_SNAPSHOT = 0x10

_REMOTE_SERVER_JAR = "/data/local/tmp/ddbg-scrcpy-server.jar"
_FLAG_CONFIG = 1 << 63
_FLAG_KEYFRAME = 1 << 62
_PUSHED_CACHE: dict[str, int] = {}


@dataclass
class StreamMeta:
    mode: str  # "h264" | "snapshot"
    codec: str  # "h264" | "png"
    width: int
    height: int
    scrcpy_version: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "type": "meta",
            "mode": self.mode,
            "codec": self.codec,
            "width": self.width,
            "height": self.height,
            "scrcpy_version": self.scrcpy_version,
            "note": self.note,
        }


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_png_size(data: bytes) -> tuple[int, int]:
    if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n"):
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    return 0, 0


def _ensure_server_pushed(adb_path: str, serial: str, server_jar: str) -> None:
    size = Path(server_jar).stat().st_size
    if _PUSHED_CACHE.get(serial) == size:
        return
    push_file(adb_path, Path(server_jar), _REMOTE_SERVER_JAR, serial=serial)
    _PUSHED_CACHE[serial] = size


async def _read_exact_with_timeout(
    reader: asyncio.StreamReader,
    n: int,
    timeout: float,
) -> bytes:
    return await asyncio.wait_for(reader.readexactly(n), timeout=timeout)


async def stream_scrcpy_h264(
    adb_path: str,
    serial: str,
    *,
    scrcpy_path: str | None = None,
    max_size: int = 1280,
    max_fps: int = 30,
    bit_rate: int = 4_000_000,
) -> AsyncIterator[StreamMeta | bytes]:
    """Start scrcpy-server on the Android device and yield StreamMeta + framed H.264 packets."""
    server_jar, version = await asyncio.to_thread(find_scrcpy_server, scrcpy_path)
    if not server_jar or not version:
        raise RuntimeError("scrcpy-server not found alongside scrcpy executable.")

    await asyncio.to_thread(_ensure_server_pushed, adb_path, serial, server_jar)

    scid = random.randint(1, 0x7FFF_FFFF)
    socket_name = f"scrcpy_{scid:08x}"
    local_port = _pick_free_port()

    fwd_proc = await asyncio.create_subprocess_exec(
        adb_path,
        "-s",
        serial,
        "forward",
        f"tcp:{local_port}",
        f"localabstract:{socket_name}",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, fwd_err = await fwd_proc.communicate()
    if fwd_proc.returncode != 0:
        raise RuntimeError(f"adb forward for scrcpy failed: {fwd_err.decode('utf-8', 'replace').strip()}")

    server_args = (
        f"CLASSPATH={_REMOTE_SERVER_JAR} app_process / com.genymobile.scrcpy.Server {version} "
        f"scid={scid:x} log_level=warn tunnel_forward=true "
        f"video=true audio=false control=false video_codec=h264 "
        f"max_size={max(320, min(max_size, 2560))} "
        f"max_fps={max(5, min(max_fps, 60))} "
        f"video_bit_rate={max(500_000, min(bit_rate, 16_000_000))} "
        f"send_device_meta=false send_codec_meta=true send_frame_meta=true send_dummy_byte=true"
    )
    proc_kwargs: dict[str, object] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "nt":
        proc_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    proc = await asyncio.create_subprocess_exec(
        adb_path,
        "-s",
        serial,
        "shell",
        server_args,
        **proc_kwargs,
    )

    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    try:
        # Wait for scrcpy-server to accept and write dummy byte
        last_err: Exception | None = None
        for _ in range(40):
            if proc.returncode is not None:
                out_b, err_b = await proc.communicate()
                msg = (err_b or out_b).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"scrcpy-server exited early ({proc.returncode}): {msg}")
            try:
                r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", local_port), timeout=0.5)
                try:
                    dummy = await _read_exact_with_timeout(r, 1, timeout=0.4)
                    if dummy:
                        reader, writer = r, w
                        break
                except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError) as exc:
                    last_err = exc
                    w.close()
                    try:
                        await w.wait_closed()
                    except Exception:
                        pass
            except (OSError, asyncio.TimeoutError) as exc:
                last_err = exc
            await asyncio.sleep(0.1)

        if reader is None:
            raise RuntimeError(f"Timed out waiting for scrcpy-server stream: {last_err}")

        # Codec metadata: 4B codec_id, 4B width, 4B height
        codec_meta = await _read_exact_with_timeout(reader, 12, timeout=5.0)
        codec_id, width, height = struct.unpack(">III", codec_meta)
        codec_tag = codec_id.to_bytes(4, "big", signed=False).decode("ascii", errors="replace")
        if codec_tag.lower() != "h264":
            raise RuntimeError(f"Unexpected scrcpy codec: {codec_tag!r} (expected h264)")

        yield StreamMeta(
            mode="h264",
            codec="h264",
            width=width,
            height=height,
            scrcpy_version=version,
        )

        # Frame loop: 8B pts_and_flags + 4B packet_size + payload
        while True:
            header = await reader.readexactly(12)
            pts_and_flags, packet_size = struct.unpack(">QI", header)
            if packet_size <= 0 or packet_size > 16 * 1024 * 1024:
                continue
            payload = await reader.readexactly(packet_size)
            if pts_and_flags & _FLAG_CONFIG:
                flag = FRAME_H264_CONFIG
            elif pts_and_flags & _FLAG_KEYFRAME:
                flag = FRAME_H264_KEY
            else:
                flag = FRAME_H264_DELTA
            yield bytes((flag,)) + payload
    except (asyncio.IncompleteReadError, ConnectionResetError):
        return
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                proc.kill()
        await asyncio.to_thread(remove_forward, adb_path, local_port, serial)


async def stream_screencap_snapshots(
    adb_path: str,
    serial: str,
    *,
    fps: float = 3.0,
    note: str | None = None,
) -> AsyncIterator[StreamMeta | bytes]:
    """Fallback snapshot streamer using `adb exec-out screencap -p`."""
    interval = 1.0 / max(0.5, min(fps, 10.0))
    sent_meta = False
    last_size = (0, 0)

    while True:
        started = asyncio.get_running_loop().time()
        try:
            png = await asyncio.to_thread(screencap, adb_path, serial, 10.0)
        except AdbError:
            await asyncio.sleep(0.5)
            continue

        w, h = _parse_png_size(png)
        if w == 0 or h == 0:
            try:
                w, h = await asyncio.to_thread(get_screen_size, adb_path, serial)
            except AdbError:
                pass

        if not sent_meta or (w > 0 and h > 0 and (w, h) != last_size):
            last_size = (w, h)
            sent_meta = True
            yield StreamMeta(mode="snapshot", codec="png", width=w, height=h, note=note)

        yield bytes((FRAME_PNG_SNAPSHOT,)) + png
        elapsed = asyncio.get_running_loop().time() - started
        if elapsed < interval:
            await asyncio.sleep(interval - elapsed)
