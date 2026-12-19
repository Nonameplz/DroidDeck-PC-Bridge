#!/usr/bin/env python3
"""Sync agent/dd_agent.py, build frontend dist/index.js, and package a Decky Loader .zip."""

from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

PLUGIN_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_DIR.parent
SRC_AGENT = REPO_ROOT / "agent" / "dd_agent.py"
DEST_AGENT = PLUGIN_DIR / "py_modules" / "dd_agent.py"
PLUGIN_FOLDER_NAME = "DroidDeck-PC-Bridge"


def sync_agent() -> Path:
    if not SRC_AGENT.is_file():
        raise FileNotFoundError(f"Cannot find source agent at {SRC_AGENT}")
    DEST_AGENT.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SRC_AGENT, DEST_AGENT)
    print(f"[decky-build] Synced {SRC_AGENT.relative_to(REPO_ROOT)} -> {DEST_AGENT.relative_to(REPO_ROOT)}")
    return DEST_AGENT


def build_frontend() -> Path:
    npm_exe = shutil.which("npm")
    if not npm_exe:
        raise RuntimeError("npm not found in PATH")
    subprocess.run([npm_exe, "--prefix", str(PLUGIN_DIR), "run", "typecheck"], check=True)
    subprocess.run([npm_exe, "--prefix", str(PLUGIN_DIR), "run", "build"], check=True)
    bundle = PLUGIN_DIR / "dist" / "index.js"
    if not bundle.is_file():
        raise FileNotFoundError(f"Expected frontend bundle missing: {bundle}")
    print(f"[decky-build] Built frontend bundle: {bundle.relative_to(REPO_ROOT)} ({bundle.stat().st_size} bytes)")
    return bundle


def create_zip(output_zip: Path) -> Path:
    required = [
        PLUGIN_DIR / "plugin.json",
        PLUGIN_DIR / "package.json",
        PLUGIN_DIR / "main.py",
        DEST_AGENT,
        PLUGIN_DIR / "dist" / "index.js",
    ]
    missing = [p for p in required if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing required plugin artifact(s): {', '.join(str(p) for p in missing)}")

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in required:
            rel = file_path.relative_to(PLUGIN_DIR).as_posix()
            zf.write(file_path, arcname=f"{PLUGIN_FOLDER_NAME}/{rel}")
        # Include any extra assets produced under dist/ (e.g. sourcemaps if present)
        for extra in sorted((PLUGIN_DIR / "dist").rglob("*")):
            if extra.is_file() and extra != PLUGIN_DIR / "dist" / "index.js":
                rel = extra.relative_to(PLUGIN_DIR).as_posix()
                zf.write(extra, arcname=f"{PLUGIN_FOLDER_NAME}/{rel}")

    print(f"[decky-build] Created installable Decky zip: {output_zip} ({output_zip.stat().st_size} bytes)")
    return output_zip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and package the DroidDeck-PC-Bridge Decky plugin.")
    parser.add_argument("--skip-build", action="store_true", help="Skip npm typecheck/build and reuse existing dist/index.js.")
    parser.add_argument(
        "--output",
        default=str(PLUGIN_DIR / f"{PLUGIN_FOLDER_NAME}-decky.zip"),
        help="Destination zip archive path.",
    )
    args = parser.parse_args(argv)

    sync_agent()
    if not args.skip_build:
        build_frontend()
    create_zip(Path(args.output).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
