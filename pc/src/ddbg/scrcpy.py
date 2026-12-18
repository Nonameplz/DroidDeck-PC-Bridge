"""scrcpy discovery and child process lifecycle manager."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import threading


def find_scrcpy(configured_path: str | None = None) -> str | None:
    if configured_path:
        p = Path(configured_path).expanduser()
        if p.is_file():
            return str(p)

    in_path = shutil.which("scrcpy")
    if in_path:
        return in_path

    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates: list[Path] = [
            local_app / "Microsoft" / "WinGet" / "Links" / "scrcpy.exe",
            Path(r"C:\scrcpy\scrcpy.exe"),
        ]
        winget_pkgs = local_app / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.is_dir():
            for pkg in winget_pkgs.glob("Genymobile.scrcpy*"):
                for found in pkg.glob("**/scrcpy.exe"):
                    candidates.append(found)
        for cand in candidates:
            if cand.is_file():
                return str(cand)

    return None


_RE_SCRCPY_VER = re.compile(r"scrcpy\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)


def find_scrcpy_server(configured_path: str | None = None) -> tuple[str | None, str | None]:
    """Return (scrcpy_server_path, version_string) for the local scrcpy installation."""
    binary = find_scrcpy(configured_path)
    if not binary:
        return None, None
    bin_path = Path(binary).resolve()
    server_cand = bin_path.parent / "scrcpy-server"
    if not server_cand.is_file():
        # Follow common sibling/share paths (e.g. Linux /usr/share/scrcpy)
        alt = bin_path.parent.parent / "share" / "scrcpy" / "scrcpy-server"
        if alt.is_file():
            server_cand = alt
        else:
            return None, None

    version: str | None = None
    try:
        proc = subprocess.run(
            [str(bin_path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        m = _RE_SCRCPY_VER.search(proc.stdout + "\n" + proc.stderr)
        if m:
            version = m.group(1)
    except Exception:
        pass
    return str(server_cand), version


class ScrcpyManager:
    """Manages a single local scrcpy mirror process for the Web UI."""

    def __init__(self, configured_path: str | None = None) -> None:
        self._configured_path = configured_path
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._serial: str | None = None

    def _is_running_unlocked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def status(self) -> dict[str, object]:
        binary = find_scrcpy(self._configured_path)
        with self._lock:
            running = self._is_running_unlocked()
            pid = self._proc.pid if running and self._proc is not None else None
            serial = self._serial if running else None
            if not running:
                self._proc = None
                self._serial = None
        return {
            "available": binary is not None,
            "binary": binary,
            "running": running,
            "pid": pid,
            "serial": serial,
        }

    def start(self, serial: str | None = None, window_title: str = "DroidDeck-PC-Bridge") -> dict[str, object]:
        binary = find_scrcpy(self._configured_path)
        if not binary:
            raise FileNotFoundError(
                "scrcpy executable not found. Install scrcpy or run `ddbg config set --scrcpy <path>`."
            )

        with self._lock:
            if self._is_running_unlocked():
                return {
                    "started": False,
                    "already_running": True,
                    "pid": self._proc.pid if self._proc else None,
                    "serial": self._serial,
                    "binary": binary,
                }

            cmd = [binary, "--window-title", window_title, "--no-audio"]
            if serial:
                cmd.extend(["-s", serial])

            popen_kwargs: dict[str, object] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            self._proc = subprocess.Popen(cmd, **popen_kwargs)
            self._serial = serial
            return {
                "started": True,
                "already_running": False,
                "pid": self._proc.pid,
                "serial": serial,
                "binary": binary,
            }

    def stop(self) -> dict[str, object]:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._serial = None
        if proc is None or proc.poll() is not None:
            return {"stopped": False, "was_running": False}
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return {"stopped": True, "was_running": True}
