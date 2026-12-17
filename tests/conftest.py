"""Ensure repository root is importable when running pytest from any directory."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = str(Path(__file__).resolve().parents[1])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
