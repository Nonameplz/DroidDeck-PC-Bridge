import io
import json
from pathlib import Path
import threading
import zipfile

from fastapi.testclient import TestClient

from agent import dd_agent
from ddbg.server import create_app


def _start_mock_agent(tmp_path: Path, token: str | None = None):
    state = dd_agent.AgentState(
        workspace=tmp_path / "ws",
        steam_dir=tmp_path / "steam",
        token=token,
        mock=True,
    )
    server = dd_agent.AgentHTTPServer(("127.0.0.1", 0), state)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_local_bridge_endpoints_and_proxy(tmp_path: Path) -> None:
    agent_server, agent_url = _start_mock_agent(tmp_path, token="tok-ui")
    try:
        app = create_app(agent_url=agent_url, token="tok-ui", no_adb=True, static_dir=tmp_path / "empty_static")
        with TestClient(app) as client:
            status_resp = client.get("/local/status")
            assert status_resp.status_code == 200
            status = status_resp.json()
            assert status["connection_mode"] == "lan"
            assert status["adb_found"] is False
            assert len(status["presets"]) >= 5
            assert "droiddeck" in status["logcat_presets"]

            info_resp = client.get("/api/info")
            assert info_resp.status_code == 200
            assert info_resp.json()["mock"] is True

            analyze_resp = client.post(
                "/local/analyze",
                json={
                    "text": '0024:err:module:import_dll Library VCRUNTIME140.dll not found\n',
                    "exit_code": 53,
                    "status": "exited",
                },
            )
            assert analyze_resp.status_code == 200
            diags = analyze_resp.json()["diagnostics"]
            assert any(d["rule_id"] == "missing_dll" for d in diags)

            # Batch upload via ZIP (with nested root folder stripped)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("mygame/game.exe", b"MZ-game")
                zf.writestr("mygame/data/cfg.ini", b"k=v")
            buf.seek(0)
            up_resp = client.post(
                "/local/apps/demo/upload-batch",
                files={"files": ("mygame.zip", buf.getvalue(), "application/zip")},
            )
            assert up_resp.status_code == 200
            up_data = up_resp.json()
            assert set(up_data["uploaded"]) == {"game.exe", "data/cfg.ini"}
            assert up_data["skipped"] == []

            # Second identical ZIP skips all files
            up_resp2 = client.post(
                "/local/apps/demo/upload-batch",
                files={"files": ("mygame.zip", buf.getvalue(), "application/zip")},
            )
            assert up_resp2.status_code == 200
            assert up_resp2.json()["uploaded"] == []
            assert len(up_resp2.json()["skipped"]) == 2

            # Zip-slip traversal rejected
            bad_buf = io.BytesIO()
            with zipfile.ZipFile(bad_buf, "w") as zf:
                zf.writestr("../evil.exe", b"nope")
            bad_resp = client.post(
                "/local/apps/demo/upload-batch",
                files={"files": ("bad.zip", bad_buf.getvalue(), "application/zip")},
            )
            assert bad_resp.status_code == 400

            # Start run + SSE stream proxy
            run_resp = client.post("/api/runs", json={"app": "demo", "exe": "game.exe"})
            assert run_resp.status_code == 201
            run_id = run_resp.json()["run_id"]
            with client.stream("GET", f"/api/runs/{run_id}/stream") as stream:
                assert stream.status_code == 200
                body = b"".join(stream.iter_bytes()).decode("utf-8")
            assert "event: exit" in body
            assert json.dumps("exited") in body or '"status": "exited"' in body

            # /local/connect runtime switch (without overwriting ~/.ddbg/config.json)
            conn_resp = client.post(
                "/local/connect",
                json={"agent_url": agent_url, "token": "tok-ui", "no_adb": True, "save": False},
            )
            assert conn_resp.status_code == 200
            assert conn_resp.json()["ok"] is True

            # Remote WebSocket rejects cleanly when --no-adb
            with client.websocket_connect("/local/remote/ws") as ws:
                msg = ws.receive_json()
                assert msg["type"] == "error"
                assert "ADB is disabled" in msg["message"]
    finally:
        agent_server.shutdown()
        agent_server.server_close()
