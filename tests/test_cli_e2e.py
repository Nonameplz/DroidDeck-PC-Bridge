"""CLI smoke tests running Typer commands against an in-process mock agent."""

from __future__ import annotations

from pathlib import Path
import threading

from typer.testing import CliRunner

from agent import dd_agent
from ddbg.cli import app

runner = CliRunner()


def test_cli_full_mock_workflow(tmp_path: Path) -> None:
    state = dd_agent.AgentState(
        workspace=tmp_path / "ws",
        steam_dir=tmp_path / "steam",
        token=None,
        mock=True,
    )
    server = dd_agent.AgentHTTPServer(("127.0.0.1", 0), state)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    demo_exe = tmp_path / "hello.exe"
    demo_exe.write_bytes(b"MZ-cli-test")
    saved_log = tmp_path / "out.log"

    try:
        res_doc = runner.invoke(app, ["doctor", "--no-adb", "--url", url])
        assert res_doc.exit_code == 0, res_doc.output
        assert "DroidDeck-Proton 11-19.1 (Mock)" in res_doc.output

        res_push = runner.invoke(app, ["push", str(demo_exe), "--app", "hello", "--no-adb", "--url", url])
        assert res_push.exit_code == 0, res_push.output
        assert "uploaded 1" in res_push.output

        res_push2 = runner.invoke(app, ["push", str(demo_exe), "--app", "hello", "--no-adb", "--url", url])
        assert res_push2.exit_code == 0, res_push2.output
        assert "Up to date" in res_push2.output

        res_run = runner.invoke(
            app,
            [
                "run",
                "hello/hello.exe",
                "--env",
                "PROTON_LOG=1",
                "--save-log",
                str(saved_log),
                "--no-adb",
                "--url",
                url,
            ],
        )
        assert res_run.exit_code == 0, res_run.output
        assert "[mock-proton] exiting with code 0" in res_run.output
        assert saved_log.is_file()

        res_apps = runner.invoke(app, ["apps", "list", "--no-adb", "--url", url])
        assert res_apps.exit_code == 0, res_apps.output
        assert "hello" in res_apps.output

        res_pfx = runner.invoke(app, ["prefix", "reset", "default", "--no-adb", "--url", url])
        assert res_pfx.exit_code == 0, res_pfx.output
    finally:
        server.shutdown()
        server.server_close()
