"""End-to-end tests for Phase 3.3 Decky Loader plugin backend and package structure."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import zipfile

import httpx
import pytest

from ddbg.client import AgentClient
from ddbg.sync import sync_app

REPO_ROOT = Path(__file__).resolve().parents[1]
DECKY_DIR = REPO_ROOT / "decky-plugin"


def _load_plugin_class():
    spec = importlib.util.spec_from_file_location("ddbg_decky_main", str(DECKY_DIR / "main.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Plugin


def test_decky_plugin_lifecycle_modes_token_and_kill_all(tmp_path: Path) -> None:
    Plugin = _load_plugin_class()
    settings_dir = tmp_path / "settings"
    workspace = tmp_path / "ws"
    steam_dir = tmp_path / "steam"

    plugin = Plugin(
        workspace=workspace,
        steam_dir=steam_dir,
        settings_dir=settings_dir,
        mock=True,
    )

    async def _run_scenario() -> None:
        await plugin._main()
        s0 = await plugin.get_status()
        assert s0["running"] is False
        assert s0["mode"] == "usb"

        # 1. Start in USB mode on ephemeral port
        s1 = await plugin.start_agent(mode="usb", port=0)
        assert s1["running"] is True
        assert s1["mode"] == "usb"
        assert s1["token"] is None
        usb_url = f"http://127.0.0.1:{s1['port']}"
        with AgentClient(usb_url) as client:
            info = client.info()
            assert info["mock"] is True
            assert info["lan_mode"] is False

        # 2. Switch live to LAN mode -> enforces Bearer Token
        s2 = await plugin.set_mode("lan")
        assert s2["running"] is True
        assert s2["mode"] == "lan"
        token1 = s2["token"]
        assert isinstance(token1, str) and len(token1) >= 16
        assert s2["connect_cmd"] and token1 in s2["connect_cmd"]

        lan_url = f"http://127.0.0.1:{s2['port']}"
        unauth = httpx.get(f"{lan_url}/api/info")
        assert unauth.status_code == 401

        with AgentClient(lan_url, token=token1) as client:
            info_lan = client.info()
            assert info_lan["lan_mode"] is True

        # 3. Hot-regenerate token without restarting port
        s3 = await plugin.regenerate_token()
        token2 = s3["token"]
        assert token2 != token1
        assert httpx.get(f"{lan_url}/api/info", headers={"Authorization": f"Bearer {token1}"}).status_code == 401
        assert httpx.get(f"{lan_url}/api/info", headers={"Authorization": f"Bearer {token2}"}).status_code == 200

        # 4. Start a sleeping run, verify active_runs==1, then kill_all_runs
        demo_exe = tmp_path / "sleep.exe"
        demo_exe.write_bytes(b"MZ-decky")
        with AgentClient(lan_url, token=token2) as client:
            sync_app(client, "decky_app", demo_exe)
            client.start_run("decky_app", "sleep.exe", args=["--sleep", "10"])

        s_busy = await plugin.get_status()
        assert s_busy["active_runs"] == 1

        s_killed = await plugin.kill_all_runs()
        assert s_killed["killed_count"] == 1
        assert s_killed["cleaned_prefixes"] >= 1

        # 5. Persist auto_start and unload cleanly
        s_auto = await plugin.set_auto_start(True)
        assert s_auto["auto_start"] is True
        await plugin._unload()
        s_stopped = await plugin.get_status()
        assert s_stopped["running"] is False

    asyncio.run(_run_scenario())

    # Verify settings persisted to disk and auto_start reloads properly
    saved = json.loads((settings_dir / "settings.json").read_text(encoding="utf-8"))
    assert saved["mode"] == "lan"
    assert saved["auto_start"] is True


def test_decky_manifest_and_zip_package(tmp_path: Path) -> None:
    manifest = json.loads((DECKY_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "DroidDeck-PC-Bridge"
    assert manifest["api_version"] == 1
    assert (DECKY_DIR / "dist" / "index.js").is_file()

    spec = importlib.util.spec_from_file_location(
        "ddbg_decky_build", str(DECKY_DIR / "scripts" / "build_package.py")
    )
    assert spec and spec.loader
    build_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_mod)

    out_zip = tmp_path / "test-decky.zip"
    build_mod.sync_agent()
    build_mod.create_zip(out_zip)

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
    expected = {
        "DroidDeck-PC-Bridge/plugin.json",
        "DroidDeck-PC-Bridge/package.json",
        "DroidDeck-PC-Bridge/main.py",
        "DroidDeck-PC-Bridge/py_modules/dd_agent.py",
        "DroidDeck-PC-Bridge/dist/index.js",
    }
    assert expected <= names


def test_droiddeck_shell_scripts_lf_and_shebang() -> None:
    dd_dir = REPO_ROOT / "droiddeck"
    required = [
        "dd_bridge_control.sh",
        "dd_bridge_lan.sh",
        "dd_bridge_usb.sh",
        "dd_bridge_stop.sh",
        "install_decky_plugin.sh",
        "install_desktop_app.sh",
    ]
    for name in required:
        path = dd_dir / name
        assert path.is_file(), f"Missing script {name}"
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"{name} must use LF line endings for Linux"
        assert raw.startswith(b"#!/usr/bin/env bash\n")

    assert (dd_dir / "dd_bridge_app.py").is_file()
    assert (dd_dir / "droiddeck-bridge.svg").is_file()

    for agent_sh in (REPO_ROOT / "agent").glob("*.sh"):
        assert b"\r\n" not in agent_sh.read_bytes(), f"{agent_sh.name} must use LF line endings"


def test_desktop_app_controller_and_web_backend(tmp_path: Path) -> None:
    import threading

    app_path = REPO_ROOT / "droiddeck" / "dd_bridge_app.py"
    spec = importlib.util.spec_from_file_location("ddbg_desktop_app_mod", str(app_path))
    assert spec and spec.loader
    app_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app_mod)

    ctrl = app_mod.BridgeController(
        workspace=tmp_path / "ws",
        steam_dir=tmp_path / "steam",
        mock=True,
    )
    web_srv = app_mod.ControlWebServer(("127.0.0.1", 0), ctrl)
    ui_url = f"http://127.0.0.1:{web_srv.server_address[1]}"
    t = threading.Thread(target=web_srv.serve_forever, daemon=True)
    t.start()

    try:
        # HTML control page served cleanly
        page = httpx.get(f"{ui_url}/")
        assert page.status_code == 200
        assert "DroidDeck-PC-Bridge" in page.text

        # Start in LAN mode on ephemeral port via WebApp API
        r_start = httpx.post(f"{ui_url}/ui/start", json={"mode": "lan", "port": 0})
        assert r_start.status_code == 200
        st = r_start.json()
        assert st["running"] is True
        assert st["mode"] == "lan"
        tok1 = st["token"]
        assert isinstance(tok1, str) and len(tok1) >= 16

        # Verify embedded agent actually enforces token
        agent_url = f"http://127.0.0.1:{st['port']}"
        assert httpx.get(f"{agent_url}/api/info").status_code == 401
        assert httpx.get(f"{agent_url}/api/info", headers={"Authorization": f"Bearer {tok1}"}).status_code == 200

        # Regenerate token live
        r_tok = httpx.post(f"{ui_url}/ui/token/regenerate")
        tok2 = r_tok.json()["token"]
        assert tok2 != tok1
        assert httpx.get(f"{agent_url}/api/info", headers={"Authorization": f"Bearer {tok2}"}).status_code == 200

        # Switch to USB mode live
        r_usb = httpx.post(f"{ui_url}/ui/mode", json={"mode": "usb"})
        st_usb = r_usb.json()
        assert st_usb["running"] is True
        assert st_usb["mode"] == "usb"
        assert st_usb["token"] is None

        # Kill all and stop
        r_kill = httpx.post(f"{ui_url}/ui/kill-all")
        assert r_kill.status_code == 200
        r_stop = httpx.post(f"{ui_url}/ui/stop")
        assert r_stop.json()["running"] is False
    finally:
        ctrl.stop()
        web_srv.shutdown()
        web_srv.server_close()
