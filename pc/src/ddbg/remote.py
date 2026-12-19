"""Low-latency remote screen streaming (scrcpy-server H.264 + screencap fallback)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import random
import re
import socket
import struct
import subprocess
from typing import AsyncIterator, Awaitable, Callable

from ddbg.adb import AdbError, get_screen_size, push_file, remove_forward, screencap
from ddbg.scrcpy import find_scrcpy_server
from ddbg.uhid import ScrcpyUhidController

# Binary WebSocket frame type prefixes (1 byte header)
FRAME_H264_DELTA = 0x00
FRAME_H264_CONFIG = 0x01
FRAME_H264_KEY = 0x02
FRAME_PNG_SNAPSHOT = 0x10

_REMOTE_SERVER_JAR = "/data/local/tmp/ddbg-scrcpy-server.jar"
# scrcpy <= 4.x per-packet flags (64-bit pts_and_flags)
_LEGACY_FLAG_CONFIG = 1 << 63
_LEGACY_FLAG_KEYFRAME = 1 << 62
# scrcpy >= 5.0 per-packet flags (MSB=1 is a 12-byte session packet with width/height)
_V5_FLAG_SESSION_BYTE = 0x80
_V5_FLAG_CONFIG = 1 << 62
_V5_FLAG_KEYFRAME = 1 << 61
_MAX_PACKET_SIZE = 16 * 1024 * 1024
_PUSHED_CACHE: dict[str, int] = {}
_RE_VIRTUAL_DISPLAY = re.compile(r"^\s*(\d{3,4})x(\d{3,4})(?:/(\d{2,3}))?\s*$")


def normalize_virtual_display_spec(spec: str) -> str:
    """Validate and normalize a scrcpy `new_display` spec (`WxH/DPI`)."""
    m = _RE_VIRTUAL_DISPLAY.match(spec or "")
    if not m:
        return "1280x720/160"
    w = max(640, min(int(m.group(1)), 2560))
    h = max(360, min(int(m.group(2)), 2560))
    # Align to 2px for hardware AVC encoders (e.g. c2.qti.avc.encoder)
    w -= w % 2
    h -= h % 2
    if m.group(3):
        dpi = max(120, min(int(m.group(3)), 480))
    elif w >= 1920:
        dpi = 240
    elif w >= 1600:
        dpi = 200
    else:
        dpi = 160
    return f"{w}x{h}/{dpi}"


def build_scrcpy_server_args(
    version: str,
    scid: int,
    *,
    max_size: int = 1280,
    max_fps: int = 60,
    bit_rate: int = 6_000_000,
    enable_control: bool = True,
    display_mode: str = "mirror",
    virtual_display: str = "1280x720/160",
) -> str:
    """Build the remote `app_process ... com.genymobile.scrcpy.Server` command line."""
    is_v5 = _scrcpy_major_version(version) >= 5
    meta_opt = "send_stream_meta=true" if is_v5 else "send_codec_meta=true"
    ctrl_opt = "control=true" if enable_control else "control=false"
    parts = [
        f"CLASSPATH={_REMOTE_SERVER_JAR}",
        "app_process",
        "/",
        "com.genymobile.scrcpy.Server",
        version,
        f"scid={scid:x}",
        "log_level=warn",
        "tunnel_forward=true",
        "cleanup=false",
        "video=true",
        "audio=false",
        ctrl_opt,
        "video_codec=h264",
        "video_codec_options=low-latency=1,i-frame-interval=2",
    ]
    if display_mode == "virtual":
        vd_spec = normalize_virtual_display_spec(virtual_display)
        parts.append(f"new_display={vd_spec}")
        parts.append("vd_destroy_content=false")
    else:
        parts.append(f"max_size={max(320, min(max_size, 2560))}")
    parts.extend(
        [
            f"max_fps={max(5, min(max_fps, 60))}",
            f"video_bit_rate={max(500_000, min(bit_rate, 16_000_000))}",
            "send_device_meta=false",
            meta_opt,
            "send_frame_meta=true",
            "send_dummy_byte=true",
        ]
    )
    return " ".join(parts)


def _scrcpy_major_version(version: str) -> int:
    head = version.strip().split(".", 1)[0]
    try:
        return int(head)
    except ValueError:
        return 0


@dataclass
class StreamMeta:
    mode: str  # "h264" | "snapshot"
    codec: str  # "h264" | "png"
    width: int
    height: int
    scrcpy_version: str | None = None
    note: str | None = None
    input_mode: str | None = None  # "uhid" | "adb"
    display_mode: str = "mirror"  # "mirror" | "virtual"

    def to_dict(self) -> dict[str, object]:
        return {
            "type": "meta",
            "mode": self.mode,
            "codec": self.codec,
            "width": self.width,
            "height": self.height,
            "scrcpy_version": self.scrcpy_version,
            "note": self.note,
            "input_mode": self.input_mode,
            "display_mode": self.display_mode,
        }


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _enable_tcp_nodelay(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


def _parse_png_size(data: bytes) -> tuple[int, int]:
    if len(data) >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n"):
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    return 0, 0


def _ensure_server_pushed(adb_path: str, serial: str, server_jar: str) -> None:
    size = Path(server_jar).stat().st_size
    if _PUSHED_CACHE.get(serial) == size:
        # Verify file still exists on device (guards against device reboot or /data/local/tmp cleanup)
        chk = subprocess.run(
            [adb_path, "-s", serial, "shell", f"stat -c %s {_REMOTE_SERVER_JAR} 2>/dev/null"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if chk.returncode == 0 and chk.stdout.strip() == str(size):
            return
    push_file(adb_path, Path(server_jar), _REMOTE_SERVER_JAR, serial=serial)
    _PUSHED_CACHE[serial] = size


async def _read_exact_with_timeout(
    reader: asyncio.StreamReader,
    n: int,
    timeout: float,
) -> bytes:
    return await asyncio.wait_for(reader.readexactly(n), timeout=timeout)


async def parse_scrcpy_stream(
    reader: asyncio.StreamReader,
    version: str,
    *,
    header_timeout: float = 5.0,
) -> AsyncIterator[StreamMeta | bytes]:
    """Parse a scrcpy video stream (supports both scrcpy <= 4.x and scrcpy >= 5.0 protocols)."""
    is_v5 = _scrcpy_major_version(version) >= 5
    if is_v5:
        # scrcpy >= 5.0: 4B codec_id, followed by 12B session packets (MSB=1) and 12B media headers (MSB=0)
        codec_bytes = await _read_exact_with_timeout(reader, 4, timeout=header_timeout)
        codec_tag = codec_bytes.decode("ascii", errors="replace")
        if codec_tag.lower() != "h264":
            raise RuntimeError(f"Unexpected scrcpy codec: {codec_tag!r} (expected h264)")
        flag_config = _V5_FLAG_CONFIG
        flag_keyframe = _V5_FLAG_KEYFRAME
    else:
        # scrcpy <= 4.x: 12B header (4B codec_id, 4B width, 4B height)
        codec_meta = await _read_exact_with_timeout(reader, 12, timeout=header_timeout)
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
        flag_config = _LEGACY_FLAG_CONFIG
        flag_keyframe = _LEGACY_FLAG_KEYFRAME

    got_first_meta = not is_v5
    while True:
        if not got_first_meta:
            header = await _read_exact_with_timeout(reader, 12, timeout=header_timeout)
        else:
            header = await reader.readexactly(12)

        if is_v5 and (header[0] & _V5_FLAG_SESSION_BYTE):
            _, width, height = struct.unpack(">III", header)
            got_first_meta = True
            yield StreamMeta(
                mode="h264",
                codec="h264",
                width=width,
                height=height,
                scrcpy_version=version,
            )
            continue

        pts_and_flags, packet_size = struct.unpack(">QI", header)
        if packet_size == 0:
            continue
        if packet_size > _MAX_PACKET_SIZE:
            raise RuntimeError(f"scrcpy stream protocol desync (invalid packet size: {packet_size})")
        payload = await reader.readexactly(packet_size)
        if pts_and_flags & flag_config:
            flag = FRAME_H264_CONFIG
        elif pts_and_flags & flag_keyframe:
            flag = FRAME_H264_KEY
        else:
            flag = FRAME_H264_DELTA
        yield bytes((flag,)) + payload


async def stream_scrcpy_h264(
    adb_path: str,
    serial: str,
    *,
    scrcpy_path: str | None = None,
    max_size: int = 1280,
    max_fps: int = 30,
    bit_rate: int = 4_000_000,
    enable_control: bool = False,
    on_controller: Callable[[ScrcpyUhidController], Awaitable[None]] | None = None,
    display_mode: str = "mirror",
    virtual_display: str = "1280x720/160",
    start_app: str | None = None,
) -> AsyncIterator[StreamMeta | bytes]:
    """Start scrcpy-server on the Android device and yield StreamMeta + framed H.264 packets."""
    server_jar, version = await asyncio.to_thread(find_scrcpy_server, scrcpy_path)
    if not server_jar or not version:
        raise RuntimeError("scrcpy-server not found alongside scrcpy executable.")

    resolved_display_mode = "virtual" if display_mode.strip().lower() == "virtual" else "mirror"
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

    server_args = build_scrcpy_server_args(
        version,
        scid,
        max_size=max_size,
        max_fps=max_fps,
        bit_rate=bit_rate,
        enable_control=enable_control,
        display_mode=resolved_display_mode,
        virtual_display=virtual_display,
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
    controller: ScrcpyUhidController | None = None
    yielded_any = False
    try:
        # Wait for scrcpy-server to accept video socket and write dummy byte
        last_err: Exception | None = None
        for _ in range(40):
            if proc.returncode is not None:
                _PUSHED_CACHE.pop(serial, None)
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

        assert writer is not None
        _enable_tcp_nodelay(writer)

        # Open secondary control socket (no dummy byte) and register UHID virtual input devices
        if enable_control:
            ctrl_r, ctrl_w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", local_port), timeout=3.0)
            _enable_tcp_nodelay(ctrl_w)
            controller = ScrcpyUhidController(ctrl_r, ctrl_w)
            await controller.setup()
            if resolved_display_mode == "virtual":
                controller.set_rotation(0)
            if on_controller is not None:
                await on_controller(controller)
            if resolved_display_mode == "virtual" and start_app and start_app.strip():
                await controller.start_app(start_app.strip())

        async for item in parse_scrcpy_stream(reader, version):
            yielded_any = True
            if isinstance(item, StreamMeta):
                item.display_mode = resolved_display_mode
                if controller is not None:
                    item.input_mode = "uhid"
            yield item
    except (asyncio.IncompleteReadError, ConnectionResetError) as exc:
        if not yielded_any:
            raise RuntimeError(f"scrcpy-server stream closed before first frame: {exc}") from exc
        return
    finally:
        if controller is not None:
            await controller.close()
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
