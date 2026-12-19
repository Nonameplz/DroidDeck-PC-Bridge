"""Incremental file scanning, manifest diffing, and upload synchronization."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import tarfile
import tempfile
from typing import Callable, Iterator, Literal
import uuid

from ddbg.adb import push_file as adb_push_file
from ddbg.client import AgentClient

DEFAULT_IGNORE_DIRS = {".git", "__pycache__", ".venv", "node_modules"}
_SAFE_APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TAR_AUTO_FILE_THRESHOLD = 20
TAR_AUTO_BYTES_THRESHOLD = 64 * 1024 * 1024  # 64 MB
TransportMode = Literal["auto", "files", "tar", "adb"]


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
    transport_used: str = "files"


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


def build_streaming_tar(
    files: list[LocalFile],
    *,
    on_bytes_sent: Callable[[int, str], None] | None = None,
    on_file_done: Callable[[LocalFile], None] | None = None,
) -> tuple[int, Callable[[], Iterator[bytes]]]:
    """Prepare a zero-temp-file streaming PAX tar payload and return (exact_byte_length, stream_factory)."""
    entries: list[tuple[LocalFile, bytes, int]] = []
    total_size = 1024  # Two 512-byte zero EOF blocks

    for lf in files:
        st = lf.abs_path.stat()
        info = tarfile.TarInfo(name=lf.rel_path)
        info.size = lf.size
        info.mtime = int(st.st_mtime)
        info.mode = 0o644
        hdr = info.tobuf(format=tarfile.PAX_FORMAT, encoding="utf-8", errors="surrogateescape")
        pad = (-lf.size) % 512
        entries.append((lf, hdr, pad))
        total_size += len(hdr) + lf.size + pad

    def _iter_chunks() -> Iterator[bytes]:
        for lf, hdr, pad in entries:
            yield hdr
            if on_bytes_sent is not None:
                on_bytes_sent(len(hdr), lf.rel_path)
            with lf.abs_path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    yield chunk
                    if on_bytes_sent is not None:
                        on_bytes_sent(len(chunk), lf.rel_path)
            if pad:
                yield b"\x00" * pad
                if on_bytes_sent is not None:
                    on_bytes_sent(pad, lf.rel_path)
            if on_file_done is not None:
                on_file_done(lf)
        yield b"\x00" * 1024

    return total_size, _iter_chunks


def write_tar_file(
    files: list[LocalFile],
    dest_path: Path,
    *,
    on_file_packed: Callable[[LocalFile], None] | None = None,
) -> int:
    """Write `files` into a local uncompressed PAX tar archive for ADB direct staging push."""
    total_bytes, chunk_factory = build_streaming_tar(files, on_file_done=on_file_packed)
    with dest_path.open("wb") as out:
        for chunk in chunk_factory():
            out.write(chunk)
    return total_bytes


def choose_transport(
    plan: SyncPlan,
    requested: TransportMode = "auto",
    *,
    supports_tar: bool = True,
) -> Literal["files", "tar", "adb"]:
    if requested == "files":
        return "files"
    if requested == "tar":
        return "tar"
    if requested == "adb":
        return "adb"
    # Auto mode: switch to tar stream for large or many-file deltas when agent supports it.
    if supports_tar and len(plan.to_upload) > 1:
        total_bytes = sum(f.size for f in plan.to_upload)
        if len(plan.to_upload) >= TAR_AUTO_FILE_THRESHOLD or total_bytes >= TAR_AUTO_BYTES_THRESHOLD:
            return "tar"
    return "files"


def sync_app(
    client: AgentClient,
    app_name: str,
    local_path: Path,
    clean: bool = False,
    transport: TransportMode = "auto",
    adb_path: str | None = None,
    adb_serial: str | None = None,
    adb_staging_remote_dir: str = "/sdcard/Download/DroidDeck-Bridge/.staging",
    on_file_uploaded: Callable[[LocalFile], None] | None = None,
    on_bytes_sent: Callable[[int, str], None] | None = None,
) -> SyncResult:
    local_files = scan_local_path(local_path)
    remote_manifest = client.get_manifest(app_name)
    plan = compute_sync_plan(local_files, remote_manifest, clean=clean)

    supports_tar = True
    if transport == "auto" and len(plan.to_upload) > 1:
        try:
            supports_tar = bool(client.info().get("supports_tar_upload", False))
        except Exception:
            supports_tar = False

    selected = choose_transport(plan, transport, supports_tar=supports_tar)
    uploaded_bytes = sum(f.size for f in plan.to_upload)

    if plan.to_upload:
        if selected == "tar":
            tar_len, stream_factory = build_streaming_tar(
                plan.to_upload,
                on_bytes_sent=on_bytes_sent,
                on_file_done=on_file_uploaded,
            )
            client.upload_tar_stream(app_name, stream_factory(), content_length=tar_len)
        elif selected == "adb":
            if not adb_path:
                raise RuntimeError("ADB binary is required for --transport adb")
            staging_name = f"{sanitize_app_name(app_name)}_{uuid.uuid4().hex[:8]}.tar"
            remote_tar = f"{adb_staging_remote_dir.rstrip('/')}/{staging_name}"
            with tempfile.TemporaryDirectory(prefix="ddbg_adb_tar_") as td:
                local_tar = Path(td) / staging_name
                write_tar_file(plan.to_upload, local_tar, on_file_packed=on_file_uploaded)
                adb_push_file(adb_path, local_tar, remote_tar, serial=adb_serial, timeout=600.0)
            client.import_staging_tar(app_name, staging_name, cleanup=True)
        else:
            for lf in plan.to_upload:
                client.upload_file(app_name, lf.rel_path, lf.abs_path, sha256=lf.sha256)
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
        transport_used=selected,
    )
