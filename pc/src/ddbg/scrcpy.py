"""scrcpy and scrcpy-server discovery helpers."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess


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
