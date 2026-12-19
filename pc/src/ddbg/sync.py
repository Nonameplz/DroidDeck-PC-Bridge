"""Incremental file scanning, manifest diffing, and upload synchronization."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
from typing import Callable

from ddbg.client import AgentClient

DEFAULT_IGNORE_DIRS = {".git", "__pycache__", ".venv", "node_modules"}
_SAFE_APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def sanitize_app_name(raw: str, fallback_prefix: str = "app") -> str:
    """Convert an arbitrary file/folder stem (including CJK/spaces) into a valid Agent app name."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")
    if cleaned and _SAFE_APP_RE.match(cleaned):
        return cleaned[:128]
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:8]
    prefix = re.sub(r"[^A-Za-z0-9]", "", fallback_prefix) or "app"
    if cleaned:
        candidate = f"{prefix}_{cleaned}_{digest}"[:128]
        if _SAFE_APP_RE.match(candidate):
            return candidate
    return f"{prefix}_{digest}"


@dataclass
class LocalFile:
    rel_path: str
    abs_path: Path
    size: int
    sha256: str


@dataclass
class SyncPlan:
    to_upload: list[LocalFile]
    skipped: list[LocalFile]
    to_delete: list[str]


@dataclass
class SyncResult:
    uploaded_files: int
    uploaded_bytes: int
    skipped_files: int
    skipped_bytes: int
    deleted_files: int


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def scan_local_path(path: Path) -> dict[str, LocalFile]:
    resolved = path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Local path does not exist: {path}")

    files: dict[str, LocalFile] = {}
    if resolved.is_file():
        st = resolved.stat()
        files[resolved.name] = LocalFile(
            rel_path=resolved.name,
            abs_path=resolved,
            size=st.st_size,
            sha256=sha256_file(resolved),
        )
        return files

    for root, dirs, filenames in os.walk(resolved):
        dirs[:] = sorted(d for d in dirs if d not in DEFAULT_IGNORE_DIRS)
        for fname in sorted(filenames):
            fpath = Path(root) / fname
            rel = fpath.relative_to(resolved).as_posix()
            st = fpath.stat()
            files[rel] = LocalFile(
                rel_path=rel,
                abs_path=fpath,
                size=st.st_size,
                sha256=sha256_file(fpath),
            )
    return files


def compute_sync_plan(
    local_files: dict[str, LocalFile],
    remote_manifest: dict[str, dict[str, object]],
    clean: bool = False,
) -> SyncPlan:
    to_upload: list[LocalFile] = []
    skipped: list[LocalFile] = []

    for rel in sorted(local_files.keys()):
        lf = local_files[rel]
        remote = remote_manifest.get(rel)
        if (
            remote is not None
            and int(remote.get("size", -1)) == lf.size
            and str(remote.get("sha256", "")).lower() == lf.sha256.lower()
        ):
            skipped.append(lf)
        else:
            to_upload.append(lf)

    to_delete: list[str] = []
    if clean:
        for remote_rel in sorted(remote_manifest.keys()):
            if remote_rel not in local_files:
                to_delete.append(remote_rel)

    return SyncPlan(to_upload=to_upload, skipped=skipped, to_delete=to_delete)


def sync_app(
    client: AgentClient,
    app_name: str,
    local_path: Path,
    clean: bool = False,
    on_file_uploaded: Callable[[LocalFile], None] | None = None,
) -> SyncResult:
    local_files = scan_local_path(local_path)
    remote_manifest = client.get_manifest(app_name)
    plan = compute_sync_plan(local_files, remote_manifest, clean=clean)

    uploaded_bytes = 0
    for lf in plan.to_upload:
        client.upload_file(app_name, lf.rel_path, lf.abs_path, sha256=lf.sha256)
        uploaded_bytes += lf.size
        if on_file_uploaded is not None:
            on_file_uploaded(lf)

    deleted_count = 0
    if plan.to_delete:
        deleted = client.delete_files(app_name, plan.to_delete)
        deleted_count = len(deleted)

    return SyncResult(
        uploaded_files=len(plan.to_upload),
        uploaded_bytes=uploaded_bytes,
        skipped_files=len(plan.skipped),
        skipped_bytes=sum(f.size for f in plan.skipped),
        deleted_files=deleted_count,
    )
