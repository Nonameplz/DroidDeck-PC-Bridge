"""ADB discovery, port forwarding, phantom process management, and file deployment."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import threading


class AdbError(RuntimeError):
    """Raised when an ADB command fails or no ready device is available."""


@dataclass
class AdbDevice:
    serial: str
    state: str
    model: str | None = None
    device: str | None = None
    product: str | None = None


@dataclass
class PhantomStatus:
    max_phantom_processes: str | None
    monitor_enabled: str | None

    @property
    def limit_relaxed(self) -> bool:
        try:
            return self.max_phantom_processes is not None and int(self.max_phantom_processes) >= 100000
        except ValueError:
            return False

    @property
    def monitor_disabled(self) -> bool:
        return (self.monitor_enabled or "").lower() == "false"


@dataclass
class PhantomFixResult:
    max_limit_ok: bool
    monitor_ok: bool
    monitor_error: str | None
    status: PhantomStatus


def find_adb(configured_path: str | None = None) -> str | None:
    if configured_path:
        p = Path(configured_path).expanduser()
        if p.is_file():
            return str(p)

    in_path = shutil.which("adb")
    if in_path:
        return in_path

    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates: list[Path] = [
            local_app / "Microsoft" / "WinGet" / "Links" / "adb.exe",
            local_app / "Android" / "Sdk" / "platform-tools" / "adb.exe",
            Path(r"C:\platform-tools\adb.exe"),
        ]
        winget_pkgs = local_app / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.is_dir():
            for pkg in winget_pkgs.glob("Google.PlatformTools*"):
                candidates.append(pkg / "platform-tools" / "adb.exe")
        for cand in candidates:
            if cand.is_file():
                return str(cand)

    return None


def _run_adb(adb_path: str, args: list[str], serial: str | None = None, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    cmd = [adb_path]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def parse_devices_output(output: str) -> list[AdbDevice]:
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("*") or line.startswith("List of devices"):
            continue
        tokens = line.split()
        if len(tokens) < 2:
            continue
        serial, state = tokens[0], tokens[1]
        meta: dict[str, str] = {}
        for tok in tokens[2:]:
            if ":" in tok:
                k, v = tok.split(":", 1)
                meta[k] = v
        devices.append(
            AdbDevice(
                serial=serial,
                state=state,
                model=meta.get("model"),
                device=meta.get("device"),
                product=meta.get("product"),
            )
        )
    return devices


def list_devices(adb_path: str) -> list[AdbDevice]:
    proc = _run_adb(adb_path, ["devices", "-l"])
    if proc.returncode != 0:
        raise AdbError(proc.stderr.strip() or proc.stdout.strip() or "adb devices failed")
    return parse_devices_output(proc.stdout)


def pick_device(adb_path: str, preferred_serial: str | None = None) -> AdbDevice:
    devices = list_devices(adb_path)
    if preferred_serial:
        for dev in devices:
            if dev.serial == preferred_serial:
                if dev.state != "device":
                    raise AdbError(f"Device {preferred_serial} is in state '{dev.state}' (expected 'device')")
                return dev
        raise AdbError(f"Preferred device {preferred_serial!r} not found")

    ready = [d for d in devices if d.state == "device"]
    if ready:
        return ready[0]
    if devices:
        states = ", ".join(f"{d.serial}({d.state})" for d in devices)
        raise AdbError(f"No authorized ADB device ready. Connected: {states}")
    raise AdbError("No ADB devices connected")


def ensure_forward(
    adb_path: str,
    local_port: int = 18080,
    remote_port: int = 18080,
    serial: str | None = None,
) -> bool:
    """Ensure `adb forward tcp:<local_port> tcp:<remote_port>` is active.

    Returns True if a new forward rule was added, False if already present.
    """
    local_spec = f"tcp:{local_port}"
    remote_spec = f"tcp:{remote_port}"
    existing = _run_adb(adb_path, ["forward", "--list"], serial=serial)
    if existing.returncode == 0:
        for line in existing.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] == local_spec and parts[2] == remote_spec:
                if serial is None or parts[0] == serial:
                    return False

    proc = _run_adb(adb_path, ["forward", local_spec, remote_spec], serial=serial)
    if proc.returncode != 0:
        raise AdbError(proc.stderr.strip() or proc.stdout.strip() or "adb forward failed")
    return True


def _clean_adb_val(raw: str) -> str | None:
    val = raw.strip()
    if not val or val.lower() == "null":
        return None
    return val


def check_phantom_status(adb_path: str, serial: str | None = None) -> PhantomStatus:
    p1 = _run_adb(
        adb_path,
        ["shell", "device_config", "get", "activity_manager", "max_phantom_processes"],
        serial=serial,
    )
    p2 = _run_adb(
        adb_path,
        ["shell", "settings", "get", "global", "settings_enable_monitor_phantom_procs"],
        serial=serial,
    )
    return PhantomStatus(
        max_phantom_processes=_clean_adb_val(p1.stdout) if p1.returncode == 0 else None,
        monitor_enabled=_clean_adb_val(p2.stdout) if p2.returncode == 0 else None,
    )


def fix_phantom_processes(adb_path: str, serial: str | None = None) -> PhantomFixResult:
    _run_adb(
        adb_path,
        ["shell", "device_config", "set_sync_disabled_for_tests", "persistent"],
        serial=serial,
    )
    p_limit = _run_adb(
        adb_path,
        ["shell", "device_config", "put", "activity_manager", "max_phantom_processes", "2147483647"],
        serial=serial,
    )
    p_mon = _run_adb(
        adb_path,
        ["shell", "settings", "put", "global", "settings_enable_monitor_phantom_procs", "false"],
        serial=serial,
    )
    status = check_phantom_status(adb_path, serial=serial)
    mon_err: str | None = None
    if p_mon.returncode != 0 or "SecurityException" in (p_mon.stdout + p_mon.stderr):
        combined = (p_mon.stderr or p_mon.stdout).strip()
        if "WRITE_SECURE_SETTINGS" in combined:
            mon_err = (
                "Blocked by WRITE_SECURE_SETTINGS (common on HyperOS/MIUI). "
                "Enable 'USB debugging (Security settings)' or toggle 'Disable child process restrictions' in Developer Options."
            )
        else:
            mon_err = combined.splitlines()[0] if combined else "Failed to set monitor flag"
    return PhantomFixResult(
        max_limit_ok=(p_limit.returncode == 0 and status.limit_relaxed),
        monitor_ok=(mon_err is None and status.monitor_disabled),
        monitor_error=mon_err,
        status=status,
    )


def push_file(
    adb_path: str,
    local_path: Path,
    remote_path: str,
    serial: str | None = None,
    timeout: float = 60.0,
) -> str:
    remote_dir = remote_path.rsplit("/", 1)[0]
    _run_adb(adb_path, ["shell", "mkdir", "-p", remote_dir], serial=serial)
    proc = _run_adb(adb_path, ["push", str(local_path), remote_path], serial=serial, timeout=timeout)
    if proc.returncode != 0:
        raise AdbError(proc.stderr.strip() or proc.stdout.strip() or f"adb push {local_path} failed")
    return proc.stdout.strip()


LOGCAT_PRESETS: dict[str, dict[str, str]] = {
    "all": {
        "label": "All",
        "pattern": "",
        "description": "全部 logcat 事件（不按关键字过滤）。",
    },
    "droiddeck": {
        "label": "DroidDeck",
        "pattern": r"droiddeck|com\.droiddeck|proton|wine|fex|turnip|ntsync",
        "description": "DroidDeck 容器、Proton、Wine、FEX 与 Turnip 相关日志。",
    },
    "vulkan": {
        "label": "Vulkan / Turnip",
        "pattern": r"vulkan|vk_|turnip|freedreno|adreno|dxvk|vkd3d|mesa|kgsl",
        "description": "Vulkan、Turnip、Adreno GPU 驱动与 DXVK/VKD3D 事件。",
    },
    "fex": {
        "label": "FEX / Wine",
        "pattern": r"fex|wine|proton|ntsync|esync|fsync|sigsegv|sigabrt|tombstone",
        "description": "FEX 转译、Wine 线程同步与原生崩溃信号。",
    },
    "activity": {
        "label": "ActivityManager / OOM",
        "pattern": r"ActivityManager|lowmemorykiller|lmkd|PhantomProcess|ProcessRecord|OutOfMemory|am_kill|am_proc_died",
        "description": "Android 进程管理、幽灵进程查杀与 OOM 回收事件。",
    },
}


def screencap(
    adb_path: str,
    serial: str | None = None,
    timeout: float = 15.0,
    display_id: str | None = None,
) -> bytes:
    """Capture a PNG screenshot from the Android device via `adb exec-out screencap -p [-d <id>]`."""
    cmd = [adb_path]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(["exec-out", "screencap", "-p"])
    if display_id:
        cmd.extend(["-d", str(display_id)])
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise AdbError(err or "adb screencap failed")
    data = proc.stdout
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AdbError("adb screencap did not return valid PNG data")
    return data


def remove_forward(adb_path: str, local_port: int, serial: str | None = None) -> None:
    _run_adb(adb_path, ["forward", "--remove", f"tcp:{local_port}"], serial=serial)


def adb_connect(adb_path: str, address: str, timeout: float = 10.0) -> str:
    """Connect ADB over TCP/IP (LAN wireless ADB)."""
    target = address.strip()
    if not target:
        raise AdbError("Empty ADB connect address")
    if ":" not in target:
        target = f"{target}:5555"
    proc = _run_adb(adb_path, ["connect", target], timeout=timeout)
    out = (proc.stdout + "\n" + proc.stderr).strip()
    lowered = out.lower()
    if proc.returncode != 0 or ("unable to connect" in lowered) or ("cannot connect" in lowered) or ("failed to connect" in lowered):
        raise AdbError(out or f"adb connect {target} failed")
    return out


def adb_disconnect(adb_path: str, address: str | None = None) -> str:
    args = ["disconnect", address.strip()] if address and address.strip() else ["disconnect"]
    proc = _run_adb(adb_path, args)
    return (proc.stdout + "\n" + proc.stderr).strip()


_RE_WM_SIZE = re.compile(r"(Override|Physical)\s+size:\s*(\d+)\s*x\s*(\d+)", re.IGNORECASE)
_RE_VIEWPORT_ORIENT = re.compile(r"Viewport\s+INTERNAL:[^\n]*\borientation=([0-3])\b")
_RE_ROTATION_NUM = re.compile(r"\b(?:mCurrentOrientation|rotation)\s*=\s*\{?([0-3])\}?")
_RE_KEYCODE = re.compile(r"^[A-Za-z0-9_]+$")


def get_screen_size(adb_path: str, serial: str | None = None) -> tuple[int, int]:
    """Return Android display (width, height) in pixels from `wm size`."""
    proc = _run_adb(adb_path, ["shell", "wm", "size"], serial=serial, timeout=5.0)
    if proc.returncode != 0:
        raise AdbError(proc.stderr.strip() or "Failed to query screen size via wm size")
    physical: tuple[int, int] | None = None
    override: tuple[int, int] | None = None
    for m in _RE_WM_SIZE.finditer(proc.stdout):
        kind = m.group(1).lower()
        pair = (int(m.group(2)), int(m.group(3)))
        if kind == "override":
            override = pair
        else:
            physical = pair
    if override:
        return override
    if physical:
        return physical
    raise AdbError(f"Could not parse wm size output: {proc.stdout.strip()!r}")


def parse_display_rotation(text: str) -> int:
    """Parse Android Surface rotation (0=0°, 1=90° CCW, 2=180°, 3=270° CCW) from dumpsys output."""
    m = _RE_VIEWPORT_ORIENT.search(text)
    if m:
        return int(m.group(1))
    m2 = _RE_ROTATION_NUM.search(text)
    if m2:
        return int(m2.group(1))
    return 0


def get_display_rotation(adb_path: str, serial: str | None = None, timeout: float = 4.0) -> int:
    """Query the active internal display rotation (0, 1, 2, or 3) via ADB."""
    proc = _run_adb(
        adb_path,
        ["shell", "dumpsys input | grep -m1 'Viewport INTERNAL:'"],
        serial=serial,
        timeout=timeout,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return parse_display_rotation(proc.stdout)
    proc2 = _run_adb(
        adb_path,
        ["shell", "dumpsys display | grep -m1 'mCurrentOrientation='"],
        serial=serial,
        timeout=timeout,
    )
    if proc2.returncode == 0 and proc2.stdout.strip():
        return parse_display_rotation(proc2.stdout)
    return 0


def check_input_permission(adb_path: str, serial: str | None = None, timeout: float = 5.0) -> tuple[bool, str | None]:
    """Check whether `adb shell input` is allowed (detects HyperOS/MIUI INJECT_EVENTS block)."""
    proc = _run_adb(adb_path, ["shell", "input", "keyevent", "0"], serial=serial, timeout=timeout)
    combined = (proc.stderr + "\n" + proc.stdout).strip()
    if proc.returncode == 0 and "SecurityException" not in combined and "INJECT_EVENTS" not in combined:
        return True, None
    if "INJECT_EVENTS" in combined or "SecurityException" in combined:
        return (
            False,
            "系统拒绝了 ADB 输入注入（INJECT_EVENTS）。小米/红米 HyperOS 请在手机「设置 → 开发者选项」中开启「USB 调试（安全设置）」。",
        )
    return False, combined or f"input keyevent failed (exit {proc.returncode})"


def format_adb_input_text(content: str) -> str:
    """Format ASCII text safely for `adb shell input text`."""
    cleaned = "".join(ch for ch in content if 32 <= ord(ch) < 127)
    if not cleaned:
        return ""
    encoded = cleaned.replace(" ", "%s")
    return shlex.quote(encoded)


class AdbInputSession:
    """Persistent `adb shell` stdin session for low-latency touch/key injection."""

    def __init__(self, adb_path: str, serial: str | None = None) -> None:
        self.adb_path = adb_path
        self.serial = serial
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None

    def _ensure_shell(self) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None and self._proc.stdin is not None:
            return self._proc
        cmd = [self.adb_path]
        if self.serial:
            cmd.extend(["-s", self.serial])
        cmd.append("shell")
        kwargs: dict[str, object] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(cmd, **kwargs)
        return self._proc

    def send_command(self, shell_cmd: str) -> None:
        payload = (shell_cmd.strip() + "\n").encode("utf-8")
        with self._lock:
            for attempt in range(2):
                proc = self._ensure_shell()
                assert proc.stdin is not None
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                    return
                except OSError:
                    self._close_unlocked()
                    if attempt == 1:
                        raise AdbError("Failed to write input command to persistent adb shell")

    def tap(self, x: int, y: int) -> None:
        self.send_command(f"input tap {int(x)} {int(y)}")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 180) -> None:
        dur = max(10, min(int(duration_ms), 5000))
        self.send_command(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {dur}")

    def keyevent(self, keycode: str | int) -> None:
        token = str(keycode).strip()
        if not token or not _RE_KEYCODE.match(token):
            raise ValueError(f"Invalid Android keycode: {keycode!r}")
        self.send_command(f"input keyevent {token}")

    def text(self, content: str) -> None:
        quoted = format_adb_input_text(content)
        if not quoted:
            return
        self.send_command(f"input text {quoted}")

    def _close_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()
