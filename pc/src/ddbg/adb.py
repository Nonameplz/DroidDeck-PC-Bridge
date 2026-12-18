"""ADB discovery, port forwarding, phantom process management, and file deployment."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess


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
) -> str:
    remote_dir = remote_path.rsplit("/", 1)[0]
    _run_adb(adb_path, ["shell", "mkdir", "-p", remote_dir], serial=serial)
    proc = _run_adb(adb_path, ["push", str(local_path), remote_path], serial=serial, timeout=60.0)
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


def screencap(adb_path: str, serial: str | None = None, timeout: float = 15.0) -> bytes:
    """Capture a PNG screenshot from the Android device via `adb exec-out screencap -p`."""
    cmd = [adb_path]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(["exec-out", "screencap", "-p"])
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise AdbError(err or "adb screencap failed")
    data = proc.stdout
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise AdbError("adb screencap did not return valid PNG data")
    return data
