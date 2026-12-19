"""Tests for Phase 3.2: LAN hardening, streaming tar / ADB staging sync, wrap modes, and kill-all."""

from __future__ import annotations

import io
from pathlib import Path
import tarfile
import threading

import httpx
import pytest
from typer.testing import CliRunner

from agent import dd_agent
from ddbg.cli import app
from ddbg.client import AgentAPIError, AgentClient
from ddbg.sync import scan_local_path, sync_app, write_tar_file

runner = CliRunner()


def _start_mock_agent(
    tmp_path: Path,
    *,
    token: str | None = None,
    lan_mode: bool = False,
) -> tuple[dd_agent.AgentHTTPServer, str, dd_agent.AgentState]:
    state = dd_agent.AgentState(
        workspace=tmp_path / "ws",
        steam_dir=tmp_path / "steam",
        token=token,
        mock=True,
        lan_mode=lan_mode,
    )
    server = dd_agent.AgentHTTPServer(("127.0.0.1", 0), state)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, url, state


def test_streaming_tar_sync_auto_threshold_and_unicode(tmp_path: Path) -> None:
    server, url, state = _start_mock_agent(tmp_path)
    try:
        src = tmp_path / "big_game"
        (src / "assets" / "sub").mkdir(parents=True)
        for idx in range(21):
            (src / "assets" / f"chunk_{idx:02d}.bin").write_bytes(f"payload-{idx}".encode("utf-8"))
        (src / "assets" / "sub" / "配置说明.txt").write_text("你好 DroidDeck", encoding="utf-8")
        (src / "game.exe").write_bytes(b"MZ-game")

        with AgentClient(url) as client:
            info = client.info()
            assert info["supports_tar_upload"] is True
            assert "wrappers" in info

            res1 = sync_app(client, "biggame", src, transport="auto")
            assert res1.transport_used == "tar"
            assert res1.uploaded_files == 23
            assert res1.skipped_files == 0

            extracted = state.apps_dir / "biggame" / "assets" / "sub" / "配置说明.txt"
            assert extracted.read_text(encoding="utf-8") == "你好 DroidDeck"

            res2 = sync_app(client, "biggame", src, transport="auto")
            assert res2.uploaded_files == 0
            assert res2.skipped_files == 23
    finally:
        server.shutdown()
        server.server_close()


def test_upload_tar_rejects_traversal_symlinks_and_abs_paths(tmp_path: Path) -> None:
    server, url, state = _start_mock_agent(tmp_path)
    try:
        # 1. Path traversal tar
        buf1 = io.BytesIO()
        with tarfile.open(fileobj=buf1, mode="w") as tf:
            data = b"evil"
            ti = tarfile.TarInfo(name="../pwned.txt")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        raw1 = buf1.getvalue()
        r1 = httpx.post(
            f"{url}/api/apps/demo/upload-tar",
            content=raw1,
            headers={"Content-Type": "application/x-tar", "Content-Length": str(len(raw1))},
        )
        assert r1.status_code == 400
        assert not (state.apps_dir / "pwned.txt").exists()

        # 2. Symlink tar
        buf2 = io.BytesIO()
        with tarfile.open(fileobj=buf2, mode="w") as tf:
            ti = tarfile.TarInfo(name="link.txt")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tf.addfile(ti)
        raw2 = buf2.getvalue()
        r2 = httpx.post(
            f"{url}/api/apps/demo/upload-tar",
            content=raw2,
            headers={"Content-Type": "application/x-tar", "Content-Length": str(len(raw2))},
        )
        assert r2.status_code == 400

        # 3. Absolute path tar
        buf3 = io.BytesIO()
        with tarfile.open(fileobj=buf3, mode="w") as tf:
            data = b"evil"
            ti = tarfile.TarInfo(name="/etc/evil.txt")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        raw3 = buf3.getvalue()
        r3 = httpx.post(
            f"{url}/api/apps/demo/upload-tar",
            content=raw3,
            headers={"Content-Type": "application/x-tar", "Content-Length": str(len(raw3))},
        )
        assert r3.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_import_staging_tar_extracts_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    monkeypatch.setenv("DDBG_STAGING_DIR", str(staging_root))

    server, url, state = _start_mock_agent(tmp_path)
    try:
        src = tmp_path / "game_src"
        src.mkdir()
        (src / "demo.exe").write_bytes(b"MZ-adb-fast")
        (src / "data.pak").write_bytes(b"0123456789" * 100)

        local_files = list(scan_local_path(src).values())
        tar_path = staging_root / "fast_pack.tar"
        write_tar_file(local_files, tar_path)
        assert tar_path.is_file()

        with AgentClient(url) as client:
            res = client.import_staging_tar("fastapp", "fast_pack.tar", cleanup=True)
            assert res["files"] == 2
            assert res["cleaned"] is True
            assert not tar_path.exists()
            assert (state.apps_dir / "fastapp" / "demo.exe").read_bytes() == b"MZ-adb-fast"

            with pytest.raises(AgentAPIError) as exc_info:
                client.import_staging_tar("fastapp", "../outside.tar")
            assert exc_info.value.status_code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_wrap_modes_validation_and_wrapper_detection(tmp_path: Path) -> None:
    steam_dir = tmp_path / "steam_real"
    sniper = steam_dir / "steamapps" / "common" / "SteamLinuxRuntime_sniper" / "run"
    sniper.parent.mkdir(parents=True)
    sniper.write_text("#!/bin/sh\n", encoding="utf-8")
    detected = dd_agent.detect_wrappers(steam_dir, mock=False)
    assert detected["steam-runtime"] == str(sniper)

    server, url, _state = _start_mock_agent(tmp_path, token="lan-secret", lan_mode=True)
    try:
        exe = tmp_path / "app.exe"
        exe.write_bytes(b"MZ-wrap")
        with AgentClient(url, token="lan-secret") as client:
            info = client.info()
            assert info["lan_mode"] is True

            sync_app(client, "wrapdemo", exe, transport="tar")

            with pytest.raises(AgentAPIError) as bad_mode:
                client.start_run("wrapdemo", "app.exe", mode="headless", wrap="gamescope")
            assert bad_mode.value.status_code == 400

            meta = client.start_run(
                "wrapdemo",
                "app.exe",
                mode="gui",
                wrap="gamescope",
                wrap_args=["-W", "1600", "-H", "900"],
            )
            assert meta["wrap"] == "gamescope"
            assert meta["wrap_args"] == ["-W", "1600", "-H", "900"]
            lines = [
                str(ev.data.get("line", ""))
                for ev in client.stream_run(str(meta["run_id"]))
                if ev.event == "stdout"
            ]
            assert any("wrap=gamescope" in ln and "-W 1600 -H 900" in ln for ln in lines)
    finally:
        server.shutdown()
        server.server_close()


def test_cli_tar_push_wrap_run_and_kill_all(tmp_path: Path) -> None:
    server, url, _state = _start_mock_agent(tmp_path)
    try:
        src = tmp_path / "pkg"
        src.mkdir()
        (src / "tool.exe").write_bytes(b"MZ-cli-tar")
        (src / "readme.txt").write_text("hello", encoding="utf-8")

        r_push = runner.invoke(
            app,
            ["push", str(src), "--app", "tarpkg", "--transport", "tar", "--no-adb", "--url", url],
        )
        assert r_push.exit_code == 0, r_push.output
        assert "via tar" in r_push.output

        r_run = runner.invoke(
            app,
            [
                "run",
                "tarpkg/tool.exe",
                "--wrap",
                "steam-runtime",
                "--no-adb",
                "--url",
                url,
            ],
        )
        assert r_run.exit_code == 0, r_run.output
        assert "wrap=steam-runtime" in r_run.output

        with AgentClient(url) as client:
            client.start_run("tarpkg", "tool.exe", args=["--sleep", "10"])
            client.start_run("tarpkg", "tool.exe", args=["--sleep", "10"])

        r_kill = runner.invoke(app, ["kill", "--all", "--no-adb", "--url", url])
        assert r_kill.exit_code == 0, r_kill.output
        assert "Killed 2 active run(s)" in r_kill.output
    finally:
        server.shutdown()
        server.server_close()
