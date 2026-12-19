#!/usr/bin/env python3
"""DroidDeck-PC-Bridge Device Agent (dd_agent.py).

Zero-dependency, pure Python 3.8+ standard library HTTP + SSE agent
designed to run inside DroidDeck's Linux environment (tested target: Python 3.14).
Also supports --mock mode on any desktop OS for offline PC-side testing.
"""

from __future__ import annotations

import argparse
import atexit
from collections import deque
import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import uuid

AGENT_VERSION = "0.3.0"
DEFAULT_GAMESCOPE_ARGS = ("-W", "1280", "-H", "720", "--force-grab-cursor")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RING_BUFFER_LIMIT = 5000
UPLOAD_CHUNK_SIZE = 65536
SSE_KEEPALIVE_SEC = 15.0

ENV_INFO_KEYS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "VK_ICD_FILENAMES",
    "VK_DRIVER_FILES",
    "DD_VK_DRIVER",
    "DROIDDECK_DISPLAY_DRIVER",
    "DD_FEX_TAG",
    "DD_STEAM_CLIENT_ARCH",
)

MOCK_RUNNER_CODE = r"""
import os, sys, time
exe = sys.argv[1] if len(sys.argv) > 1 else "mock.exe"
args = sys.argv[2:]
exit_code = 0
sleep_sec = 0.0
i = 0
while i < len(args):
    if args[i] == "--exit-code" and i + 1 < len(args):
        exit_code = int(args[i + 1]); i += 2
    elif args[i] == "--sleep" and i + 1 < len(args):
        sleep_sec = float(args[i + 1]); i += 2
    else:
        i += 1

print(f"[mock-proton] launching {exe} args={args}", flush=True)
if os.environ.get("DDBG_MOCK_WRAP") and os.environ.get("DDBG_MOCK_WRAP") != "direct":
    print(f"[mock-proton] wrap={os.environ['DDBG_MOCK_WRAP']} wrap_args={os.environ.get('DDBG_MOCK_WRAP_ARGS', '')}", flush=True)
if os.environ.get("WINEDEBUG"):
    print(f"0024:warn:module:load_dll mock WINEDEBUG={os.environ['WINEDEBUG']}", file=sys.stderr, flush=True)
if os.environ.get("PROTON_LOG") == "1" and os.environ.get("PROTON_LOG_DIR"):
    log_file = os.path.join(os.environ["PROTON_LOG_DIR"], f"steam-{os.environ.get('SteamAppId', '0')}.log")
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(f"Proton: mock log started for {exe}\n")
        fh.flush()
if sleep_sec > 0:
    steps = max(1, int(sleep_sec / 0.1))
    for step in range(steps):
        print(f"[mock-proton] tick {step + 1}/{steps}", flush=True)
        time.sleep(min(0.1, sleep_sec / steps))
print(f"[mock-proton] exiting with code {exit_code}", flush=True)
sys.exit(exit_code)
"""


def _is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def validate_segment_name(name: str, label: str = "name") -> str:
    if not name or name in (".", "..") or not SAFE_NAME_RE.match(name):
        raise ValueError(f"Invalid {label}: {name!r}")
    return name


def resolve_safe_path(base_dir: Path, rel_path: str) -> Path:
    if not rel_path:
        raise ValueError("Relative path must not be empty")
    normalized = rel_path.replace("\\", "/").lstrip("/")
    if not normalized or normalized.endswith("/"):
        raise ValueError(f"Invalid relative file path: {rel_path!r}")
    parts = [p for p in normalized.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError(f"Path traversal rejected: {rel_path!r}")
    base_resolved = base_dir.resolve()
    target = (base_resolved.joinpath(*parts)).resolve()
    if not _is_relative_to(target, base_resolved) or target == base_resolved:
        raise ValueError(f"Path escapes workspace: {rel_path!r}")
    return target


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def dir_stats(path: Path) -> tuple[int, int]:
    count = 0
    total = 0
    if not path.exists():
        return 0, 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                total += fpath.stat().st_size
                count += 1
            except OSError:
                continue
    return count, total


def detect_steam_dir(explicit: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_steam = os.environ.get("STEAM_COMPAT_CLIENT_INSTALL_PATH")
    if env_steam:
        candidates.append(Path(env_steam).expanduser())
    home = Path.home()
    candidates.extend(
        [
            home / ".local" / "share" / "Steam",
            home / ".steam" / "root",
            home / ".steam" / "steam",
            Path("/root/.local/share/Steam"),
        ]
    )
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


def discover_protons(steam_dir: Path, mock: bool = False) -> list[dict[str, str]]:
    if mock:
        return [
            {
                "name": "DroidDeck-Proton 11-19.1 (Mock)",
                "dir": str(steam_dir / "compatibilitytools.d" / "DroidDeck-Proton 11-19.1"),
                "proton_script": "<mock>",
            }
        ]

    search_dirs: list[Path] = [
        steam_dir / "compatibilitytools.d",
        Path.home() / ".local" / "share" / "Steam" / "compatibilitytools.d",
        Path.home() / ".steam" / "root" / "compatibilitytools.d",
        Path("/usr/share/steam/compatibilitytools.d"),
    ]
    seen_dirs: set[Path] = set()
    results: list[dict[str, str]] = []

    for compat_dir in search_dirs:
        try:
            resolved = compat_dir.resolve()
        except OSError:
            continue
        if resolved in seen_dirs or not resolved.is_dir():
            continue
        seen_dirs.add(resolved)
        try:
            entries = sorted(resolved.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            proton_script = entry / "proton"
            if proton_script.is_file():
                results.append(
                    {
                        "name": entry.name,
                        "dir": str(entry),
                        "proton_script": str(proton_script),
                    }
                )

    def _proton_sort_key(item: dict[str, str]) -> tuple[int, int, tuple[int, ...], str]:
        name = item["name"]
        lower = name.lower()
        is_dd = 0 if "droiddeck-proton" in lower else 1
        # Prefer native ARM64EC DroidDeck-Proton over x86-64 (FEX) builds by default
        is_x64 = 1 if ("x86-64" in lower or "x86_64" in lower) else 0
        # Sort higher version numbers first (e.g., 11-19.2 before 11-19.1)
        nums = tuple(-int(n) for n in re.findall(r"\d+", name))
        return (is_dd, is_x64, nums, lower)

    results.sort(key=_proton_sort_key)
    return results


def _is_loopback_bind(bind: str) -> bool:
    return bind.strip().lower() in ("127.0.0.1", "localhost", "::1")


def detect_lan_ips() -> list[str]:
    """Best-effort detection of non-loopback IPv4 LAN addresses using stdlib only."""
    found: list[str] = []

    def _add(ip: str) -> None:
        if not ip or ip.startswith("127.") or ip.startswith("169.254.") or ip == "0.0.0.0":
            return
        if ip not in found:
            found.append(ip)

    for probe in (("192.168.1.1", 80), ("10.0.0.1", 80), ("8.8.8.8", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.2)
            sock.connect(probe)
            _add(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            sock.close()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass
    return found


def detect_wrappers(steam_dir: Path, mock: bool = False) -> dict[str, str | None]:
    """Locate optional wrapper runtimes (gamescope, Steam Linux Runtime)."""
    if mock:
        return {
            "gamescope": "<mock-gamescope>",
            "steam-runtime": "<mock-steam-runtime>",
        }

    gamescope_bin = shutil.which("gamescope")
    if not gamescope_bin:
        for cand in (
            Path("/usr/bin/gamescope"),
            Path("/usr/local/bin/gamescope"),
            Path.home() / ".local" / "bin" / "gamescope",
        ):
            if cand.is_file() and os.access(cand, os.X_OK):
                gamescope_bin = str(cand)
                break

    runtime_bin: str | None = None
    runtime_candidates = [
        steam_dir / "steamapps" / "common" / "SteamLinuxRuntime_sniper" / "run",
        steam_dir / "steamapps" / "common" / "SteamLinuxRuntime_soldier" / "run",
        steam_dir / "steamapps" / "common" / "SteamLinuxRuntime" / "run",
        steam_dir / "ubuntu12_32" / "steam-runtime" / "run.sh",
        Path("/usr/bin/steam-runtime"),
    ]
    for cand in runtime_candidates:
        if cand.is_file():
            runtime_bin = str(cand)
            break

    return {
        "gamescope": gamescope_bin,
        "steam-runtime": runtime_bin,
    }


def detect_staging_dir(workspace: Path) -> Path:
    """Locate the shared staging directory reachable via ADB push on Android/DroidDeck."""
    override = os.environ.get("DDBG_STAGING_DIR")
    if override:
        return Path(override).expanduser().resolve()
    for base in (Path.home() / "Storage", Path("/sdcard"), Path("/storage/emulated/0")):
        if base.is_dir():
            return (base / "Download" / "DroidDeck-Bridge" / ".staging").resolve()
    return (workspace / ".staging").resolve()


class _LimitedReader(io.RawIOBase):
    """Stream wrapper reading at most `limit` bytes from an HTTP rfile."""

    def __init__(self, rfile, limit: int, on_read=None) -> None:
        self._rfile = rfile
        self._remaining = limit
        self._on_read = on_read

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        to_read = self._remaining if size is None or size < 0 else min(size, self._remaining)
        data = self._rfile.read(to_read)
        if not data:
            self._remaining = 0
            return b""
        self._remaining -= len(data)
        if self._on_read is not None:
            self._on_read(len(data))
        return data

    def readinto(self, b) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n


def extract_tar_stream_safe(fileobj, app_dir: Path) -> tuple[int, int]:
    """Stream-extract a tar/tar.gz archive into `app_dir` with strict path & type safety."""
    app_dir.mkdir(parents=True, exist_ok=True)
    file_count = 0
    total_bytes = 0
    try:
        with tarfile.open(fileobj=fileobj, mode="r|*") as tf:
            for member in tf:
                raw_name = member.name.replace("\\", "/")
                if raw_name.startswith("/"):
                    raise ValueError(f"Absolute path rejected in tar: {member.name!r}")
                while raw_name.startswith("./"):
                    raw_name = raw_name[2:]
                if not raw_name or raw_name == ".":
                    continue
                if member.isdir():
                    # Validate directory path safety as well
                    resolve_safe_path(app_dir, raw_name.rstrip("/") + "/.dircheck")
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise ValueError(f"Unsupported tar entry type rejected: {member.name!r}")

                target = resolve_safe_path(app_dir, raw_name)
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    with tmp_path.open("wb") as out:
                        while True:
                            chunk = src.read(UPLOAD_CHUNK_SIZE)
                            if not chunk:
                                break
                            out.write(chunk)
                            total_bytes += len(chunk)
                    os.replace(tmp_path, target)
                    file_count += 1
                except Exception:
                    if tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)
                    raise
    except tarfile.TarError as exc:
        raise ValueError(f"Invalid tar archive: {exc}") from exc
    return file_count, total_bytes


class RunRecord:
    """Tracks a single execution task, its process group, log file, and SSE subscribers."""

    def __init__(
        self,
        run_id: str,
        app: str,
        exe: str,
        args: list[str],
        proton: dict[str, str],
        prefix: str,
        prefix_dir: Path,
        mode: str,
        command: list[str],
        run_dir: Path,
        timeout: float | None,
        wrap: str = "direct",
        wrap_args: list[str] | None = None,
    ) -> None:
        self.run_id = run_id
        self.app = app
        self.exe = exe
        self.args = args
        self.proton = proton
        self.prefix = prefix
        self.prefix_dir = prefix_dir
        self.mode = mode
        self.wrap = wrap
        self.wrap_args = list(wrap_args or [])
        self.command = command
        self.run_dir = run_dir
        self.log_path = run_dir / "run.log"
        self.meta_path = run_dir / "meta.json"
        self.timeout = timeout

        self.status = "running"
        self.exit_code: int | None = None
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.pid: int | None = None
        self.proc: subprocess.Popen[str] | None = None
        self.kill_requested = False
        self.timed_out = False

        self._cond = threading.Condition()
        self._seq = 0
        self._events: deque[dict[str, object]] = deque(maxlen=RING_BUFFER_LIMIT)
        self._done = False
        self._log_lock = threading.Lock()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self._log_fp = self.log_path.open("a", encoding="utf-8", errors="replace")

    def to_dict(self) -> dict[str, object]:
        now = self.ended_at if self.ended_at is not None else time.time()
        return {
            "run_id": self.run_id,
            "app": self.app,
            "exe": self.exe,
            "args": self.args,
            "proton": self.proton["name"],
            "prefix": self.prefix,
            "prefix_dir": str(self.prefix_dir),
            "mode": self.mode,
            "wrap": self.wrap,
            "wrap_args": self.wrap_args,
            "command": self.command,
            "status": self.status,
            "exit_code": self.exit_code,
            "pid": self.pid,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": int((now - self.started_at) * 1000),
            "timeout": self.timeout,
            "log_path": str(self.log_path),
        }

    def save_meta(self) -> None:
        try:
            self.meta_path.write_text(
                json.dumps(self.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    def emit(self, event_type: str, payload: dict[str, object], log_line: str | None = None) -> None:
        with self._cond:
            self._seq += 1
            seq = self._seq
            event = {
                "seq": seq,
                "event": event_type,
                "ts": round(time.time(), 3),
                **payload,
            }
            self._events.append(event)
            if event_type == "exit":
                self._done = True
            self._cond.notify_all()

        if log_line is not None:
            with self._log_lock:
                if not self._log_fp.closed:
                    self._log_fp.write(log_line)
                    if not log_line.endswith("\n"):
                        self._log_fp.write("\n")
                    self._log_fp.flush()

    def close_log(self) -> None:
        with self._log_lock:
            if not self._log_fp.closed:
                self._log_fp.close()

    def iter_events(self, after_seq: int = 0):
        cursor = after_seq
        while True:
            with self._cond:
                pending = [e for e in self._events if int(e["seq"]) > cursor]
                if not pending and not self._done:
                    self._cond.wait(timeout=SSE_KEEPALIVE_SEC)
                    pending = [e for e in self._events if int(e["seq"]) > cursor]
                done_now = self._done
            if pending:
                for ev in pending:
                    cursor = int(ev["seq"])
                    yield ev
                if done_now and any(ev["event"] == "exit" for ev in pending):
                    return
            elif done_now:
                return
            else:
                yield None  # keepalive signal


class AgentState:
    def __init__(
        self,
        workspace: Path,
        steam_dir: Path,
        token: str | None,
        mock: bool,
        lan_mode: bool = False,
    ) -> None:
        self.workspace = workspace.resolve()
        self.apps_dir = self.workspace / "apps"
        self.prefixes_dir = self.workspace / "prefixes"
        self.runs_dir = self.workspace / "runs"
        self.snapshot_path = self.workspace / "env_snapshot.json"
        self.profiles_path = self.workspace / "profiles.json"
        for d in (self.workspace, self.apps_dir, self.prefixes_dir, self.runs_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.steam_dir = steam_dir
        self.token = token
        self.mock = mock
        self.lan_mode = lan_mode
        self.started_at = time.time()

        self._runs_lock = threading.Lock()
        self.runs: dict[str, RunRecord] = {}
        self._snapshot_lock = threading.Lock()
        self._snapshot_mtime: float | None = None
        self.env_snapshot: dict[str, str] = self._load_snapshot()
        self._profiles_lock = threading.Lock()

    def _load_snapshot(self) -> dict[str, str]:
        if not self.snapshot_path.is_file():
            self._snapshot_mtime = None
            return {}
        try:
            st = self.snapshot_path.stat()
            data = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._snapshot_mtime = st.st_mtime
                return {str(k): str(v) for k, v in data.items()}
        except (OSError, ValueError):
            pass
        return {}

    def save_snapshot(self, env_map: dict[str, str]) -> dict[str, str]:
        cleaned = {str(k): str(v) for k, v in env_map.items()}
        with self._snapshot_lock:
            self.env_snapshot = cleaned
            self.snapshot_path.write_text(
                json.dumps(cleaned, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            try:
                self._snapshot_mtime = self.snapshot_path.stat().st_mtime
            except OSError:
                self._snapshot_mtime = None
        return cleaned

    def get_snapshot(self) -> dict[str, str]:
        with self._snapshot_lock:
            try:
                if self.snapshot_path.is_file():
                    mtime = self.snapshot_path.stat().st_mtime
                    if self._snapshot_mtime is None or mtime != self._snapshot_mtime:
                        self.env_snapshot = self._load_snapshot()
                elif self._snapshot_mtime is not None:
                    self._snapshot_mtime = None
                    self.env_snapshot = {}
            except OSError:
                pass
            return dict(self.env_snapshot)

    def info(self) -> dict[str, object]:
        protons = discover_protons(self.steam_dir, mock=self.mock)
        try:
            usage = shutil.disk_usage(self.workspace)
            free_mb = usage.free // (1024 * 1024)
        except OSError:
            free_mb = -1

        env_summary = {k: os.environ[k] for k in ENV_INFO_KEYS if k in os.environ}
        snapshot = self.get_snapshot()
        with self._runs_lock:
            active = sum(1 for r in self.runs.values() if r.status == "running")

        return {
            "version": AGENT_VERSION,
            "mock": self.mock,
            "lan_mode": self.lan_mode,
            "lan_ips": detect_lan_ips() if self.lan_mode else [],
            "hostname": platform.node(),
            "arch": platform.machine(),
            "platform": platform.platform(),
            "python_version": platform.python_version(),
            "workspace": str(self.workspace),
            "workspace_free_mb": free_mb,
            "staging_dir": str(detect_staging_dir(self.workspace)),
            "steam_dir": str(self.steam_dir),
            "protons": protons,
            "wrappers": detect_wrappers(self.steam_dir, mock=self.mock),
            "supports_tar_upload": True,
            "env": env_summary,
            "env_snapshot_loaded": bool(snapshot),
            "env_snapshot_keys": len(snapshot),
            "profiles_count": len(self.list_profiles()),
            "active_runs": active,
        }

    def _read_profiles_unlocked(self) -> dict[str, dict[str, object]]:
        if not self.profiles_path.is_file():
            return {}
        try:
            raw = json.loads(self.profiles_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
        return {}

    def _write_profiles_unlocked(self, data: dict[str, dict[str, object]]) -> None:
        tmp = self.profiles_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.profiles_path)

    def list_profiles(self) -> list[dict[str, object]]:
        with self._profiles_lock:
            items = list(self._read_profiles_unlocked().values())
        items.sort(key=lambda p: float(p.get("updated_at") or 0), reverse=True)
        return items

    def get_profile(self, profile_id: str) -> dict[str, object]:
        pid = validate_segment_name(profile_id, "profile_id")
        with self._profiles_lock:
            data = self._read_profiles_unlocked()
            if pid not in data:
                raise KeyError(f"Profile not found: {pid}")
            return dict(data[pid])

    def save_profile(self, body: dict[str, object]) -> dict[str, object]:
        raw_name = str(body.get("name") or "").strip()
        raw_id = str(body.get("id") or "").strip()
        raw_exe_path = str(body.get("exe_path") or "").strip() or None
        raw_app = str(body.get("app") or "").strip() or None
        raw_exe = str(body.get("exe") or "").strip() or None

        if raw_exe_path:
            p = Path(raw_exe_path).expanduser()
            if not raw_name:
                raw_name = p.stem
            if not raw_exe:
                raw_exe = p.name
            if not raw_app:
                raw_app = "local"
        else:
            if not raw_app or not raw_exe:
                raise ValueError("Profile requires either ('app' and 'exe') or 'exe_path'")
            validate_segment_name(raw_app, "app")
            if not raw_name:
                raw_name = Path(raw_exe).stem

        if not raw_id:
            cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._-")
            if cleaned and SAFE_NAME_RE.match(cleaned):
                raw_id = cleaned[:64]
            else:
                digest = hashlib.sha256(f"{raw_name}:{raw_app}:{raw_exe}:{raw_exe_path}".encode("utf-8", errors="ignore")).hexdigest()[:8]
                raw_id = f"prof_{digest}"
        pid = validate_segment_name(raw_id, "profile_id")

        raw_args = body.get("args") or []
        if not isinstance(raw_args, list):
            raise ValueError("'args' must be a list of strings")
        args = [str(a) for a in raw_args]

        raw_wrap_args = body.get("wrap_args") or []
        if not isinstance(raw_wrap_args, list):
            raise ValueError("'wrap_args' must be a list of strings")
        wrap_args = [str(a) for a in raw_wrap_args]

        raw_env = body.get("env") or {}
        if not isinstance(raw_env, dict):
            raise ValueError("'env' must be an object")
        env = {str(k): str(v) for k, v in raw_env.items()}

        raw_presets = body.get("presets") or []
        if not isinstance(raw_presets, list):
            raise ValueError("'presets' must be a list of strings")
        presets = [str(x) for x in raw_presets]

        prefix = validate_segment_name(str(body.get("prefix") or "default"), "prefix")
        mode = str(body.get("mode") or "gui").lower()
        if mode not in ("gui", "headless"):
            raise ValueError("mode must be 'gui' or 'headless'")
        verb = str(body.get("verb") or "wine").lower()
        if verb not in ("wine", "runinprefix", "run", "waitforexitandrun"):
            raise ValueError("verb must be 'wine', 'runinprefix', 'run', or 'waitforexitandrun'")
        wrap = str(body.get("wrap") or "direct").lower()
        if wrap not in ("direct", "gamescope", "steam-runtime"):
            raise ValueError("wrap must be 'direct', 'gamescope', or 'steam-runtime'")

        proton_val = body.get("proton")
        proton = str(proton_val).strip() if proton_val else None
        notes = str(body.get("notes") or "").strip()
        now = time.time()

        with self._profiles_lock:
            data = self._read_profiles_unlocked()
            prev = data.get(pid) or {}
            record: dict[str, object] = {
                "id": pid,
                "name": raw_name or pid,
                "app": raw_app,
                "exe": raw_exe,
                "exe_path": raw_exe_path,
                "args": args,
                "proton": proton,
                "prefix": prefix,
                "mode": mode,
                "verb": verb,
                "wrap": wrap,
                "wrap_args": wrap_args,
                "presets": presets,
                "env": env,
                "notes": notes,
                "created_at": float(prev.get("created_at") or now),
                "updated_at": now,
                "last_run_at": prev.get("last_run_at"),
            }
            data[pid] = record
            self._write_profiles_unlocked(data)
        return record

    def delete_profile(self, profile_id: str) -> dict[str, object]:
        pid = validate_segment_name(profile_id, "profile_id")
        with self._profiles_lock:
            data = self._read_profiles_unlocked()
            if pid not in data:
                raise KeyError(f"Profile not found: {pid}")
            data.pop(pid, None)
            self._write_profiles_unlocked(data)
        return {"deleted": pid}

    def launch_profile(self, profile_id: str, overrides: dict[str, object] | None = None) -> RunRecord:
        prof = self.get_profile(profile_id)
        payload: dict[str, object] = {
            "app": prof.get("app") or "local",
            "exe": prof.get("exe") or "",
            "exe_path": prof.get("exe_path"),
            "args": list(prof.get("args") or []),
            "proton": prof.get("proton"),
            "prefix": prof.get("prefix") or "default",
            "mode": prof.get("mode") or "gui",
            "verb": prof.get("verb") or "wine",
            "wrap": prof.get("wrap") or "direct",
            "wrap_args": list(prof.get("wrap_args") or []),
            "env": dict(prof.get("env") or {}),
        }
        if overrides:
            for k, v in overrides.items():
                if v is not None:
                    payload[k] = v
        record = self.start_run(payload)
        with self._profiles_lock:
            data = self._read_profiles_unlocked()
            if prof["id"] in data:
                data[str(prof["id"])]["last_run_at"] = time.time()
                self._write_profiles_unlocked(data)
        return record

    def select_proton(self, requested: str | None) -> dict[str, str]:
        protons = discover_protons(self.steam_dir, mock=self.mock)
        if not protons:
            raise FileNotFoundError(
                f"No Proton installations found under {self.steam_dir / 'compatibilitytools.d'}"
            )
        if not requested:
            return protons[0]
        # Exact match first
        for p in protons:
            if p["name"] == requested:
                return p
        # Case-insensitive substring match
        lowered = requested.lower()
        for p in protons:
            if lowered in p["name"].lower():
                return p
        available = ", ".join(p["name"] for p in protons)
        raise FileNotFoundError(f"Proton {requested!r} not found. Available: {available}")

    def _find_wine(self, proton: dict[str, str]) -> str | None:
        if self.mock:
            return None
        pdir = Path(proton["dir"])
        for rel in (
            "files/bin-arm64/wine",
            "files/bin/wine",
            "files/bin/wine64",
            "dist/bin/wine",
            "bin/wine",
        ):
            cand = pdir / rel
            if cand.is_file():
                return str(cand)
        return shutil.which("wine")

    def _find_wineserver(self, proton: dict[str, str]) -> str | None:
        if self.mock:
            return None
        pdir = Path(proton["dir"])
        for rel in (
            "files/bin-arm64/wineserver",
            "files/bin/wineserver",
            "dist/bin/wineserver",
            "bin/wineserver",
        ):
            cand = pdir / rel
            if cand.is_file():
                return str(cand)
        return shutil.which("wineserver")

    def kill_wineserver_for_prefix(self, prefix_dir: Path, proton: dict[str, str] | None = None) -> None:
        if self.mock or os.name != "posix":
            return
        wineserver = self._find_wineserver(proton) if proton else shutil.which("wineserver")
        if not wineserver:
            return
        pfx = prefix_dir / "pfx"
        if not pfx.exists():
            return
        env = os.environ.copy()
        env["WINEPREFIX"] = str(pfx)
        try:
            subprocess.run(
                [wineserver, "-k"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass

    def _ensure_proton_prefix(
        self,
        proton: dict[str, str],
        prefix_dir: Path,
        env: dict[str, str],
    ) -> None:
        pfx = prefix_dir / "pfx"
        if (pfx / "system.reg").is_file():
            return
        proton_script = proton["proton_script"]
        init_cmd = (
            [proton_script, "runinprefix", "cmd", "/c", "exit"]
            if os.access(proton_script, os.X_OK)
            else [sys.executable, proton_script, "runinprefix", "cmd", "/c", "exit"]
        )
        try:
            subprocess.run(
                init_cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=90,
                check=False,
            )
        except Exception:
            pass

    def start_run(self, body: dict[str, object]) -> RunRecord:
        raw_exe_path = str(body.get("exe_path") or "").strip()
        if raw_exe_path:
            exe_path = Path(raw_exe_path).expanduser().resolve()
            if not exe_path.is_file():
                raise FileNotFoundError(f"Local executable not found: {exe_path}")
            app = validate_segment_name(str(body.get("app") or "local"), "app")
            exe_rel = str(body.get("exe") or exe_path.name)
        else:
            app = validate_segment_name(str(body.get("app", "")), "app")
            exe_rel = str(body.get("exe", ""))
            app_dir = self.apps_dir / app
            if not app_dir.is_dir():
                raise FileNotFoundError(f"App not found: {app}")
            exe_path = resolve_safe_path(app_dir, exe_rel)
            if not exe_path.is_file():
                raise FileNotFoundError(f"Executable not found: {app}/{exe_rel}")

        raw_args = body.get("args") or []
        if not isinstance(raw_args, list):
            raise ValueError("'args' must be a list of strings")
        args = [str(a) for a in raw_args]

        prefix = validate_segment_name(str(body.get("prefix") or "default"), "prefix")
        prefix_dir = self.prefixes_dir / prefix
        prefix_dir.mkdir(parents=True, exist_ok=True)

        mode = str(body.get("mode") or "gui").lower()
        if mode not in ("gui", "headless"):
            raise ValueError("mode must be 'gui' or 'headless'")

        verb = str(body.get("verb") or "wine").lower()
        if verb not in ("wine", "runinprefix", "run", "waitforexitandrun"):
            raise ValueError("verb must be 'wine', 'runinprefix', 'run', or 'waitforexitandrun'")

        wrap = str(body.get("wrap") or "direct").lower()
        if wrap not in ("direct", "gamescope", "steam-runtime"):
            raise ValueError("wrap must be 'direct', 'gamescope', or 'steam-runtime'")

        raw_wrap_args = body.get("wrap_args") or []
        if not isinstance(raw_wrap_args, list):
            raise ValueError("'wrap_args' must be a list of strings")
        wrap_args = [str(a) for a in raw_wrap_args]
        if wrap == "gamescope" and mode == "headless":
            raise ValueError("wrap='gamescope' requires mode='gui' (not compatible with headless)")

        timeout_raw = body.get("timeout")
        timeout: float | None = None
        if timeout_raw is not None:
            timeout = float(timeout_raw)
            if timeout <= 0:
                raise ValueError("timeout must be > 0")

        req_env = body.get("env") or {}
        if not isinstance(req_env, dict):
            raise ValueError("'env' must be an object of KEY: VALUE pairs")

        proton_req = body.get("proton")
        proton = self.select_proton(str(proton_req) if proton_req else None)

        run_id = uuid.uuid4().hex[:12]
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env.update(self.get_snapshot())
        env.setdefault("STEAM_COMPAT_CLIENT_INSTALL_PATH", str(self.steam_dir))
        env["STEAM_COMPAT_DATA_PATH"] = str(prefix_dir)
        env.setdefault("SteamAppId", "0")
        env.setdefault("SteamGameId", env["SteamAppId"])
        env["PROTON_LOG_DIR"] = str(run_dir)
        for k, v in req_env.items():
            env[str(k)] = str(v)

        if self.mock:
            env["DDBG_MOCK_WRAP"] = wrap
            if wrap_args:
                env["DDBG_MOCK_WRAP_ARGS"] = " ".join(wrap_args)
            elif wrap == "gamescope":
                env["DDBG_MOCK_WRAP_ARGS"] = " ".join(DEFAULT_GAMESCOPE_ARGS)
            cmd = [sys.executable, "-c", MOCK_RUNNER_CODE, str(exe_path), *args]
        else:
            proton_script = proton["proton_script"]
            wine_bin = self._find_wine(proton) if verb == "wine" else None
            if verb == "wine" and wine_bin:
                self._ensure_proton_prefix(proton, prefix_dir, env)
                env["WINEPREFIX"] = str(prefix_dir / "pfx")
                wine_dir = str(Path(wine_bin).parent)
                env["PATH"] = f"{wine_dir}:{env.get('PATH', '')}" if env.get("PATH") else wine_dir
                if env.get("PROTON_LOG") == "1" and "WINEDEBUG" not in env:
                    env["WINEDEBUG"] = (
                        "+timestamp,+pid,+tid,+seh,+unwind,+threadname,+debugstr,+loaddll,+mscoree"
                    )
                base_cmd = [wine_bin, str(exe_path), *args]
            else:
                proton_verb = "runinprefix" if verb == "wine" else verb
                if os.access(proton_script, os.X_OK):
                    base_cmd = [proton_script, proton_verb, str(exe_path), *args]
                else:
                    base_cmd = [sys.executable, proton_script, proton_verb, str(exe_path), *args]

            if wrap != "direct":
                wrappers = detect_wrappers(self.steam_dir, mock=False)
                wrapper_bin = wrappers.get(wrap)
                if not wrapper_bin:
                    raise FileNotFoundError(
                        f"Wrapper {wrap!r} not found in container. "
                        f"Install {wrap} or run with wrap='direct'."
                    )
                if wrap == "gamescope":
                    gs_args = wrap_args if wrap_args else list(DEFAULT_GAMESCOPE_ARGS)
                    base_cmd = [wrapper_bin, *gs_args, "--", *base_cmd]
                elif wrap == "steam-runtime":
                    if wrapper_bin.endswith("run.sh"):
                        base_cmd = [wrapper_bin, *wrap_args, *base_cmd]
                    else:
                        base_cmd = [wrapper_bin, *wrap_args, "--", *base_cmd]

            if mode == "headless":
                xvfb = shutil.which("xvfb-run")
                if xvfb:
                    cmd = [xvfb, "-a", *base_cmd]
                else:
                    env.pop("DISPLAY", None)
                    env.pop("WAYLAND_DISPLAY", None)
                    cmd = base_cmd
            else:
                cmd = base_cmd

        record = RunRecord(
            run_id=run_id,
            app=app,
            exe=exe_rel,
            args=args,
            proton=proton,
            prefix=prefix,
            prefix_dir=prefix_dir,
            mode=mode,
            wrap=wrap,
            wrap_args=wrap_args,
            command=cmd,
            run_dir=run_dir,
            timeout=timeout,
        )

        popen_kwargs: dict[str, object] = {
            "cwd": str(exe_path.parent),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        record.proc = proc
        record.pid = proc.pid
        record.save_meta()
        record.emit(
            "meta",
            {
                "run_id": run_id,
                "pid": proc.pid,
                "proton": proton["name"],
                "prefix": prefix,
                "mode": mode,
                "wrap": wrap,
                "wrap_args": wrap_args,
                "command": cmd,
            },
            log_line=f"[dd-agent] run={run_id} pid={proc.pid} proton={proton['name']!r} wrap={wrap} exe={app}/{exe_rel}",
        )

        with self._runs_lock:
            self.runs[run_id] = record

        stop_tail = threading.Event()
        threads: list[threading.Thread] = [
            threading.Thread(
                target=self._pump_stream,
                args=(record, proc.stdout, "stdout"),
                daemon=True,
            ),
            threading.Thread(
                target=self._pump_stream,
                args=(record, proc.stderr, "stderr"),
                daemon=True,
            ),
        ]
        if env.get("PROTON_LOG") == "1":
            threads.append(
                threading.Thread(
                    target=self._tail_proton_logs,
                    args=(record, run_dir, stop_tail),
                    daemon=True,
                )
            )
        for t in threads:
            t.start()

        threading.Thread(
            target=self._wait_run,
            args=(record, threads, stop_tail),
            daemon=True,
        ).start()
        return record

    def _pump_stream(self, record: RunRecord, pipe, stream_name: str) -> None:
        if pipe is None:
            return
        try:
            for raw_line in pipe:
                line = raw_line.rstrip("\r\n")
                record.emit(
                    stream_name,
                    {"stream": stream_name, "line": line},
                    log_line=f"[{stream_name}] {line}",
                )
        except Exception as exc:
            record.emit("system", {"message": f"{stream_name} reader error: {exc}"})
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _tail_proton_logs(self, record: RunRecord, run_dir: Path, stop_event: threading.Event) -> None:
        positions: dict[Path, int] = {}
        while True:
            found_data = False
            try:
                candidates = sorted(run_dir.glob("steam-*.log"))
            except OSError:
                candidates = []
            for log_file in candidates:
                pos = positions.get(log_file, 0)
                try:
                    with log_file.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(pos)
                        while True:
                            line = fh.readline()
                            if not line:
                                break
                            found_data = True
                            text = line.rstrip("\r\n")
                            record.emit(
                                "proton_log",
                                {"stream": "proton_log", "file": log_file.name, "line": text},
                                log_line=f"[proton_log] {text}",
                            )
                        positions[log_file] = fh.tell()
                except OSError:
                    continue
            if stop_event.is_set() and not found_data:
                return
            if not found_data:
                stop_event.wait(0.2)

    def _wait_run(
        self,
        record: RunRecord,
        io_threads: list[threading.Thread],
        stop_tail: threading.Event,
    ) -> None:
        proc = record.proc
        assert proc is not None
        timer: threading.Timer | None = None
        if record.timeout is not None:
            def _on_timeout() -> None:
                if proc.poll() is None:
                    record.timed_out = True
                    record.emit(
                        "system",
                        {"message": f"Timeout ({record.timeout}s) reached; terminating process group"},
                        log_line=f"[dd-agent] timeout after {record.timeout}s, killing run",
                    )
                    self.kill_run(record.run_id)

            timer = threading.Timer(record.timeout, _on_timeout)
            timer.daemon = True
            timer.start()

        try:
            exit_code = proc.wait()
        finally:
            if timer is not None:
                timer.cancel()

        stop_tail.set()
        for t in io_threads:
            t.join(timeout=3.0)

        record.exit_code = exit_code
        record.ended_at = time.time()
        if record.timed_out:
            record.status = "timed_out"
        elif record.kill_requested:
            record.status = "killed"
        else:
            record.status = "exited"

        duration_ms = int((record.ended_at - record.started_at) * 1000)
        record.save_meta()
        record.emit(
            "exit",
            {
                "status": record.status,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
            },
            log_line=f"[dd-agent] status={record.status} exit_code={exit_code} duration_ms={duration_ms}",
        )
        record.close_log()

    def kill_run(self, run_id: str) -> dict[str, object]:
        with self._runs_lock:
            record = self.runs.get(run_id)
        if record is None:
            raise KeyError(f"Run not found: {run_id}")

        record.kill_requested = True
        proc = record.proc
        if proc is not None and proc.poll() is None:
            record.emit(
                "system",
                {"message": "Kill requested; stopping process group"},
                log_line="[dd-agent] kill requested",
            )
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    if proc.poll() is None:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            else:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                except Exception:
                    pass

        self.kill_wineserver_for_prefix(record.prefix_dir, record.proton)
        return record.to_dict()

    def kill_all_active(self) -> list[str]:
        with self._runs_lock:
            active_ids = [rid for rid, r in self.runs.items() if r.status == "running"]
        killed: list[str] = []
        for rid in active_ids:
            try:
                self.kill_run(rid)
                killed.append(rid)
            except Exception:
                pass
        return killed


class AgentHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], state: AgentState) -> None:
        self.state = state
        super().__init__(server_address, AgentRequestHandler)


class AgentRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: AgentHTTPServer  # type: ignore[assignment]

    def address_string(self) -> str:
        return str(self.client_address[0])

    def log_message(self, fmt: str, *args) -> None:
        ts = time.strftime("%H:%M:%S")
        sys.stderr.write(f"[{ts}] {self.address_string()} {fmt % args}\n")

    def _drain_unread_body(self, max_bytes: int = 1024 * 1024) -> None:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return
        try:
            content_length = int(raw_len)
        except ValueError:
            return
        remaining = content_length - getattr(self, "_body_bytes_read", 0)
        if remaining <= 0 or remaining > max_bytes:
            return
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(UPLOAD_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                self._body_bytes_read = getattr(self, "_body_bytes_read", 0) + len(chunk)
                remaining -= len(chunk)
        except OSError:
            pass

    def _send_json(self, status: int, payload: object) -> None:
        self._drain_unread_body()
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"error": code, "message": message})

    def _read_json_body(self) -> dict[str, object]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        self._body_bytes_read = getattr(self, "_body_bytes_read", 0) + len(raw)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _check_auth(self, query: dict[str, list[str]]) -> bool:
        expected = self.server.state.token
        if not expected:
            return True
        auth = self.headers.get("Authorization", "")
        candidate = ""
        if auth.startswith("Bearer "):
            candidate = auth[7:].strip()
        elif "token" in query and query["token"]:
            candidate = query["token"][0]
        if candidate and hmac.compare_digest(candidate, expected):
            return True
        self._send_error_json(HTTPStatus.UNAUTHORIZED, "unauthorized", "Missing or invalid Bearer token")
        return False

    def _route(self, method: str) -> None:
        self._body_bytes_read = 0
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path).rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        state = self.server.state

        if method == "GET" and path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": AGENT_VERSION,
                    "mock": state.mock,
                    "uptime_sec": round(time.time() - state.started_at, 2),
                },
            )
            return

        if not self._check_auth(query):
            return

        parts = [p for p in path.split("/") if p]
        try:
            # GET /api/info
            if method == "GET" and parts == ["api", "info"]:
                self._send_json(HTTPStatus.OK, state.info())
                return

            # GET/POST /api/env/snapshot
            if parts == ["api", "env", "snapshot"]:
                if method == "GET":
                    snap = state.get_snapshot()
                    self._send_json(HTTPStatus.OK, {"loaded": bool(snap), "env": snap})
                    return
                if method == "POST":
                    body = self._read_json_body()
                    env_obj = body.get("env")
                    if not isinstance(env_obj, dict):
                        raise ValueError("'env' object is required")
                    saved = state.save_snapshot({str(k): str(v) for k, v in env_obj.items()})
                    self._send_json(HTTPStatus.OK, {"loaded": bool(saved), "keys": len(saved)})
                    return

            # Apps endpoints
            if len(parts) >= 2 and parts[:2] == ["api", "apps"]:
                if method == "GET" and len(parts) == 2:
                    apps = []
                    for entry in sorted(state.apps_dir.iterdir(), key=lambda p: p.name.lower()):
                        if entry.is_dir():
                            fc, tb = dir_stats(entry)
                            apps.append({"name": entry.name, "file_count": fc, "total_bytes": tb})
                    self._send_json(HTTPStatus.OK, {"apps": apps})
                    return

                app_name = validate_segment_name(parts[2], "app")
                app_dir = state.apps_dir / app_name

                if method == "GET" and len(parts) == 4 and parts[3] == "manifest":
                    files: dict[str, dict[str, object]] = {}
                    if app_dir.is_dir():
                        for root, _dirs, filenames in os.walk(app_dir):
                            for fname in sorted(filenames):
                                fpath = Path(root) / fname
                                rel = fpath.relative_to(app_dir).as_posix()
                                st = fpath.stat()
                                files[rel] = {
                                    "size": st.st_size,
                                    "sha256": sha256_file(fpath),
                                    "mtime": round(st.st_mtime, 3),
                                }
                    self._send_json(
                        HTTPStatus.OK,
                        {"app": app_name, "exists": app_dir.is_dir(), "files": files},
                    )
                    return

                if method == "POST" and len(parts) == 4 and parts[3] == "upload":
                    rel_list = query.get("path")
                    if not rel_list or not rel_list[0]:
                        raise ValueError("Query parameter 'path' is required")
                    rel_path = rel_list[0]
                    app_dir.mkdir(parents=True, exist_ok=True)
                    target = resolve_safe_path(app_dir, rel_path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    expected_sha = (self.headers.get("X-File-SHA256") or "").strip().lower()
                    content_length = int(self.headers.get("Content-Length", "-1"))
                    if content_length < 0:
                        raise ValueError("Content-Length header is required")

                    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
                    digest = hashlib.sha256()
                    remaining = content_length
                    written = 0
                    try:
                        with tmp_path.open("wb") as out:
                            while remaining > 0:
                                chunk = self.rfile.read(min(UPLOAD_CHUNK_SIZE, remaining))
                                if not chunk:
                                    raise ValueError("Unexpected EOF while reading upload body")
                                self._body_bytes_read += len(chunk)
                                out.write(chunk)
                                digest.update(chunk)
                                remaining -= len(chunk)
                                written += len(chunk)
                        actual_sha = digest.hexdigest()
                        if expected_sha and actual_sha != expected_sha:
                            raise ValueError(
                                f"SHA256 mismatch: expected {expected_sha}, got {actual_sha}"
                            )
                        os.replace(tmp_path, target)
                    except Exception:
                        if tmp_path.exists():
                            tmp_path.unlink(missing_ok=True)
                        raise

                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "app": app_name,
                            "path": target.relative_to(app_dir).as_posix(),
                            "size": written,
                            "sha256": actual_sha,
                        },
                    )
                    return

                if method == "POST" and len(parts) == 4 and parts[3] == "upload-tar":
                    raw_len = self.headers.get("Content-Length")
                    if raw_len is None:
                        raise ValueError("Content-Length header is required for upload-tar")
                    content_length = int(raw_len)
                    if content_length < 0:
                        raise ValueError("Invalid Content-Length header")

                    def _bump(n: int) -> None:
                        self._body_bytes_read += n

                    limited = _LimitedReader(self.rfile, content_length, on_read=_bump)
                    file_count, total_bytes = extract_tar_stream_safe(limited, app_dir)
                    # Drain any trailing tar zero-padding blocks cleanly so client sees no RST
                    while limited.read(UPLOAD_CHUNK_SIZE):
                        pass

                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "app": app_name,
                            "files": file_count,
                            "total_bytes": total_bytes,
                        },
                    )
                    return

                if method == "POST" and len(parts) == 4 and parts[3] == "import-tar":
                    body = self._read_json_body()
                    rel_staging = str(body.get("staging_file") or "")
                    cleanup = bool(body.get("cleanup", True))
                    if not rel_staging:
                        raise ValueError("'staging_file' is required")
                    staging_root = detect_staging_dir(state.workspace)
                    tar_path = resolve_safe_path(staging_root, rel_staging)
                    if not tar_path.is_file():
                        raise FileNotFoundError(f"Staging tar not found: {tar_path}")
                    try:
                        with tar_path.open("rb") as fh:
                            file_count, total_bytes = extract_tar_stream_safe(fh, app_dir)
                    finally:
                        if cleanup:
                            try:
                                tar_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "app": app_name,
                            "files": file_count,
                            "total_bytes": total_bytes,
                            "cleaned": cleanup,
                        },
                    )
                    return

                if method == "POST" and len(parts) == 4 and parts[3] == "delete-files":
                    body = self._read_json_body()
                    rel_paths = body.get("paths") or []
                    if not isinstance(rel_paths, list):
                        raise ValueError("'paths' must be a list")
                    deleted: list[str] = []
                    if app_dir.is_dir():
                        for rel in rel_paths:
                            target = resolve_safe_path(app_dir, str(rel))
                            if target.is_file():
                                target.unlink()
                                deleted.append(str(rel))
                    self._send_json(HTTPStatus.OK, {"app": app_name, "deleted": deleted})
                    return

                if method == "DELETE" and len(parts) == 3:
                    if app_dir.exists():
                        shutil.rmtree(app_dir)
                    self._send_json(HTTPStatus.OK, {"deleted": app_name})
                    return

            # Runs endpoints
            if len(parts) >= 2 and parts[:2] == ["api", "runs"]:
                if method == "POST" and len(parts) == 2:
                    body = self._read_json_body()
                    record = state.start_run(body)
                    self._send_json(HTTPStatus.CREATED, record.to_dict())
                    return

                if method == "GET" and len(parts) == 2:
                    with state._runs_lock:
                        runs = [r.to_dict() for r in state.runs.values()]
                    runs.sort(key=lambda x: float(x["started_at"]), reverse=True)
                    self._send_json(HTTPStatus.OK, {"runs": runs})
                    return

                if method == "POST" and len(parts) == 3 and parts[2] == "kill-all":
                    killed = state.kill_all_active()
                    self._send_json(HTTPStatus.OK, {"killed": killed, "count": len(killed)})
                    return

                run_id = parts[2]
                with state._runs_lock:
                    record = state.runs.get(run_id)
                if record is None:
                    self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Run not found: {run_id}")
                    return

                if method == "GET" and len(parts) == 3:
                    self._send_json(HTTPStatus.OK, record.to_dict())
                    return

                if method == "GET" and len(parts) == 4 and parts[3] == "log":
                    if not record.log_path.is_file():
                        self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Log file not found")
                        return
                    data = record.log_path.read_bytes()
                    self.close_connection = True
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if method == "POST" and len(parts) == 4 and parts[3] == "kill":
                    info = state.kill_run(run_id)
                    self._send_json(HTTPStatus.OK, info)
                    return

                if method == "GET" and len(parts) == 4 and parts[3] == "stream":
                    after_str = self.headers.get("Last-Event-ID") or (
                        query["after"][0] if "after" in query and query["after"] else "0"
                    )
                    try:
                        after_seq = int(after_str)
                    except ValueError:
                        after_seq = 0

                    self.close_connection = True
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        for ev in record.iter_events(after_seq=after_seq):
                            if ev is None:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                continue
                            frame = (
                                f"id: {ev['seq']}\n"
                                f"event: {ev['event']}\n"
                                f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                            ).encode("utf-8")
                            self.wfile.write(frame)
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

            # Prefixes endpoints
            if len(parts) >= 2 and parts[:2] == ["api", "prefixes"]:
                if method == "GET" and len(parts) == 2:
                    prefixes = []
                    for entry in sorted(state.prefixes_dir.iterdir(), key=lambda p: p.name.lower()):
                        if entry.is_dir():
                            fc, tb = dir_stats(entry)
                            prefixes.append(
                                {
                                    "name": entry.name,
                                    "path": str(entry),
                                    "file_count": fc,
                                    "total_bytes": tb,
                                }
                            )
                    self._send_json(HTTPStatus.OK, {"prefixes": prefixes})
                    return

                prefix_name = validate_segment_name(parts[2], "prefix")
                prefix_dir = state.prefixes_dir / prefix_name

                if method == "DELETE" and len(parts) == 3:
                    state.kill_wineserver_for_prefix(prefix_dir)
                    if prefix_dir.exists():
                        shutil.rmtree(prefix_dir)
                    self._send_json(HTTPStatus.OK, {"deleted": prefix_name})
                    return

                if method == "POST" and len(parts) == 4 and parts[3] == "reset":
                    state.kill_wineserver_for_prefix(prefix_dir)
                    if prefix_dir.exists():
                        shutil.rmtree(prefix_dir)
                    prefix_dir.mkdir(parents=True, exist_ok=True)
                    self._send_json(HTTPStatus.OK, {"reset": prefix_name, "path": str(prefix_dir)})
                    return

            # Launcher Profiles endpoints
            if len(parts) >= 2 and parts[:2] == ["api", "profiles"]:
                if method == "GET" and len(parts) == 2:
                    self._send_json(HTTPStatus.OK, {"profiles": state.list_profiles()})
                    return
                if method == "POST" and len(parts) == 2:
                    body = self._read_json_body()
                    saved = state.save_profile(body)
                    self._send_json(HTTPStatus.OK, saved)
                    return

                profile_id = parts[2]
                if method == "GET" and len(parts) == 3:
                    self._send_json(HTTPStatus.OK, state.get_profile(profile_id))
                    return
                if method == "DELETE" and len(parts) == 3:
                    self._send_json(HTTPStatus.OK, state.delete_profile(profile_id))
                    return
                if method == "POST" and len(parts) == 4 and parts[3] == "launch":
                    body = self._read_json_body() if int(self.headers.get("Content-Length") or "0") > 0 else {}
                    record = state.launch_profile(profile_id, overrides=body)
                    self._send_json(HTTPStatus.CREATED, record.to_dict())
                    return

            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Unknown endpoint: {method} {path}")

        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", str(exc))
        except KeyError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", str(exc))
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "bad_request", str(exc))
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", str(exc))

    def do_GET(self) -> None:
        self._route("GET")

    def do_POST(self) -> None:
        self._route("POST")

    def do_DELETE(self) -> None:
        self._route("DELETE")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dd_agent.py",
        description="DroidDeck-PC-Bridge Device Agent (zero-dependency HTTP + SSE server)",
    )
    parser.add_argument("--bind", default=None, help="Bind address (default: 127.0.0.1, or 0.0.0.0 with --lan)")
    parser.add_argument("--port", type=int, default=18080, help="Listen port (default: 18080)")
    parser.add_argument("--lan", action="store_true", help="Listen on 0.0.0.0 and enforce Bearer Token auth")
    parser.add_argument("--token", default=None, help="Explicit Bearer Token (auto-generated when --lan is set)")
    parser.add_argument(
        "--allow-insecure-lan",
        action="store_true",
        help="Allow non-loopback bind without Bearer Token (not recommended)",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Workspace directory for apps/prefixes/runs (default: ~/.local/share/dd-bridge)",
    )
    parser.add_argument("--steam-dir", default=None, help="Override Steam installation directory")
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Enable mock Proton runner for offline PC-side development & testing",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    bind = args.bind or ("0.0.0.0" if args.lan else "127.0.0.1")
    is_lan = bool(args.lan or not _is_loopback_bind(bind))
    token = args.token
    if is_lan and not token and not args.allow_insecure_lan:
        token = secrets.token_urlsafe(24)

    if args.workspace:
        workspace = Path(args.workspace).expanduser()
    elif args.mock:
        workspace = Path.home() / ".dd-bridge-mock"
    else:
        workspace = Path.home() / ".local" / "share" / "dd-bridge"

    steam_dir = detect_steam_dir(args.steam_dir)
    state = AgentState(workspace=workspace, steam_dir=steam_dir, token=token, mock=args.mock, lan_mode=is_lan)
    server = AgentHTTPServer((bind, args.port), state)

    atexit.register(state.kill_all_active)

    def _handle_signal(signum, _frame) -> None:
        print(f"\n[dd-agent] received signal {signum}, shutting down...", flush=True)
        state.kill_all_active()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    protons = discover_protons(steam_dir, mock=args.mock)
    wrappers = detect_wrappers(steam_dir, mock=args.mock)
    print(f"DroidDeck-PC-Bridge Agent v{AGENT_VERSION}", flush=True)
    print(f"  Mode      : {'MOCK' if args.mock else 'DEVICE'} ({'LAN' if is_lan else 'USB/Loopback'})", flush=True)
    print(f"  Listen    : http://{bind}:{args.port}", flush=True)
    print(f"  Workspace : {state.workspace}", flush=True)
    print(f"  Steam Dir : {steam_dir}", flush=True)
    print(f"  Protons   : {len(protons)} found", flush=True)
    for p in protons:
        print(f"    - {p['name']} ({p['proton_script']})", flush=True)
    avail_wrappers = [f"{k}={v}" for k, v in wrappers.items() if v]
    print(f"  Wrappers  : {', '.join(avail_wrappers) if avail_wrappers else 'none detected'}", flush=True)
    if token:
        print(f"  Auth Token: {token}", flush=True)
        if is_lan:
            lan_ips = detect_lan_ips()
            if lan_ips:
                urls = ", ".join(f"http://{ip}:{args.port}" for ip in lan_ips)
                print(f"  LAN URLs  : {urls}", flush=True)
                print(
                    f"  PC Connect: ddbg connect http://{lan_ips[0]}:{args.port} --token {token}",
                    flush=True,
                )
            else:
                print(
                    f"  PC Connect: ddbg connect http://<device-ip>:{args.port} --token {token}",
                    flush=True,
                )
    else:
        print("  Auth      : disabled (loopback only)", flush=True)
    print("Ready. Press Ctrl+C to stop.", flush=True)

    try:
        server.serve_forever()
    finally:
        state.kill_all_active()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
