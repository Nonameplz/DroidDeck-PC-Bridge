"""End-to-end tests for agent/dd_agent.py, AgentClient, and incremental sync."""

from __future__ import annotations

from pathlib import Path
import threading
import time

import pytest

from agent import dd_agent
from ddbg.client import AgentAPIError, AgentClient
from ddbg.sync import sync_app


def _start_test_server(tmp_path: Path, token: str | None = None):
    workspace = tmp_path / "workspace"
    steam_dir = tmp_path / "steam"
    steam_dir.mkdir(parents=True, exist_ok=True)
    state = dd_agent.AgentState(workspace=workspace, steam_dir=steam_dir, token=token, mock=True)
    server = dd_agent.AgentHTTPServer(("127.0.0.1", 0), state)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state, f"http://127.0.0.1:{port}"


def test_discover_protons_handles_spaces_and_ignores_non_proton_dirs(tmp_path: Path) -> None:
    compat = tmp_path / "compatibilitytools.d"
    compat.mkdir(parents=True)

    # Hidden dir should be skipped
    (compat / ".droiddeck-download").mkdir()
    # Non-proton tool dir (no proton script) should be skipped
    (compat / "droiddeck-fex").mkdir()
    # Real DroidDeck Proton with space in name
    dd_proton = compat / "DroidDeck-Proton 11-19.1"
    dd_proton.mkdir()
    (dd_proton / "proton").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    # Newer ARM64EC DroidDeck-Proton + older x86-64 FEX build
    dd_x64 = compat / "DroidDeck-Proton 11-19.1 x86-64"
    dd_x64.mkdir()
    (dd_x64 / "proton").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    dd_new = compat / "DroidDeck-Proton 11-19.2"
    dd_new.mkdir()
    (dd_new / "proton").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    # Secondary GE-Proton
    ge_proton = compat / "GE-Proton9-20"
    ge_proton.mkdir()
    (ge_proton / "proton").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    found = dd_agent.discover_protons(tmp_path, mock=False)
    names = [p["name"] for p in found]
    assert names == [
        "DroidDeck-Proton 11-19.2",
        "DroidDeck-Proton 11-19.1",
        "DroidDeck-Proton 11-19.1 x86-64",
        "GE-Proton9-20",
    ]
    assert Path(found[0]["proton_script"]).name == "proton"


def test_path_traversal_and_auth_enforcement(tmp_path: Path) -> None:
    server, _state, base_url = _start_test_server(tmp_path, token="secret-token-123")
    try:
        # Unauthenticated health is allowed
        with AgentClient(base_url, token=None) as anon:
            assert anon.health()["ok"] is True
            with pytest.raises(AgentAPIError) as exc_info:
                anon.info()
            assert exc_info.value.status_code == 401

        with AgentClient(base_url, token="secret-token-123") as client:
            info = client.info()
            assert info["mock"] is True
            assert len(info["protons"]) == 1

            # Path traversal rejected
            dummy = tmp_path / "dummy.exe"
            dummy.write_bytes(b"MZ-test")
            with pytest.raises(AgentAPIError) as exc_info:
                client.upload_file("demo", "../escape.exe", dummy)
            assert exc_info.value.status_code == 400

            # Bad SHA256 rejected
            with pytest.raises(AgentAPIError) as exc_info:
                client.upload_file("demo", "dummy.exe", dummy, sha256="0" * 64)
            assert exc_info.value.status_code == 400
            assert not (tmp_path / "workspace" / "apps" / "demo" / "dummy.exe").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_incremental_sync_and_clean(tmp_path: Path) -> None:
    server, _state, base_url = _start_test_server(tmp_path)
    src_dir = tmp_path / "app_src"
    (src_dir / "sub").mkdir(parents=True)
    (src_dir / "game.exe").write_bytes(b"MZ-v1")
    (src_dir / "sub" / "data.bin").write_bytes(b"hello-world")

    try:
        with AgentClient(base_url) as client:
            r1 = sync_app(client, "mygame", src_dir)
            assert r1.uploaded_files == 2
            assert r1.skipped_files == 0

            # Second sync skips all unchanged files
            r2 = sync_app(client, "mygame", src_dir)
            assert r2.uploaded_files == 0
            assert r2.skipped_files == 2

            # Modify 1 file and remove another with clean=True
            (src_dir / "game.exe").write_bytes(b"MZ-v2-updated")
            (src_dir / "sub" / "data.bin").unlink()
            r3 = sync_app(client, "mygame", src_dir, clean=True)
            assert r3.uploaded_files == 1
            assert r3.skipped_files == 0
            assert r3.deleted_files == 1

            manifest = client.get_manifest("mygame")
            assert list(manifest.keys()) == ["game.exe"]
    finally:
        server.shutdown()
        server.server_close()


def test_run_stream_proton_log_timeout_and_kill(tmp_path: Path) -> None:
    server, _state, base_url = _start_test_server(tmp_path)
    exe = tmp_path / "tool.exe"
    exe.write_bytes(b"MZ-mock")

    try:
        with AgentClient(base_url) as client:
            sync_app(client, "tool", exe)

            # 1. Normal run with WINEDEBUG + PROTON_LOG=1
            meta = client.start_run(
                app="tool",
                exe="tool.exe",
                args=["--hello"],
                env={"WINEDEBUG": "+loaddll", "PROTON_LOG": "1"},
            )
            events = list(client.stream_run(str(meta["run_id"])))
            event_types = [e.event for e in events]
            assert "stdout" in event_types
            assert "stderr" in event_types
            assert "proton_log" in event_types
            assert event_types[-1] == "exit"
            assert events[-1].data["status"] == "exited"
            assert events[-1].data["exit_code"] == 0

            archived = client.get_run_log(str(meta["run_id"]))
            assert "[mock-proton] launching" in archived
            assert "[proton_log]" in archived

            # 2. Non-zero exit code
            meta2 = client.start_run(app="tool", exe="tool.exe", args=["--exit-code", "7"])
            events2 = list(client.stream_run(str(meta2["run_id"])))
            assert events2[-1].data["exit_code"] == 7

            # 3. Timeout termination
            meta3 = client.start_run(app="tool", exe="tool.exe", args=["--sleep", "5"], timeout=0.35)
            events3 = list(client.stream_run(str(meta3["run_id"])))
            assert events3[-1].data["status"] == "timed_out"

            # 4. Manual kill
            meta4 = client.start_run(app="tool", exe="tool.exe", args=["--sleep", "5"])
            time.sleep(0.2)
            client.kill_run(str(meta4["run_id"]))
            events4 = list(client.stream_run(str(meta4["run_id"])))
            assert events4[-1].data["status"] == "killed"

            # 5. Prefix management & env snapshot
            prefixes = client.list_prefixes()
            assert any(p["name"] == "default" for p in prefixes)
            client.reset_prefix("default")
            client.delete_prefix("default")
            assert client.list_prefixes() == []

            client.set_env_snapshot({"VK_ICD_FILENAMES": "/tmp/icd.json"})
            snap = client.get_env_snapshot()
            assert snap["loaded"] is True
            assert snap["env"]["VK_ICD_FILENAMES"] == "/tmp/icd.json"
    finally:
        server.shutdown()
        server.server_close()
