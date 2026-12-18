import asyncio
import json
from pathlib import Path
import threading

import pytest

from agent import dd_agent
from ddbg.adb import format_adb_input_text
from ddbg.mcp_server import create_mcp_server


def _start_mock_agent(tmp_path: Path):
    state = dd_agent.AgentState(
        workspace=tmp_path / "ws",
        steam_dir=tmp_path / "steam",
        token="mcp-tok",
        mock=True,
    )
    server = dd_agent.AgentHTTPServer(("127.0.0.1", 0), state)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def _extract_result(res):
    if getattr(res, "structuredContent", None) is not None:
        return res.structuredContent
    content = getattr(res, "content", [])
    if content and hasattr(content[0], "text"):
        try:
            return json.loads(content[0].text)
        except ValueError:
            return content[0].text
    return res


def test_format_adb_input_text() -> None:
    assert format_adb_input_text("hello world") == "hello%sworld"
    assert format_adb_input_text("a;b&c") == "'a;b&c'"
    assert format_adb_input_text("中文") == ""


def test_mcp_server_tools_against_mock_agent(tmp_path: Path) -> None:
    agent_server, agent_url = _start_mock_agent(tmp_path)
    try:
        mcp_srv = create_mcp_server(agent_url=agent_url, token="mcp-tok", no_adb=True)

        async def _run() -> None:
            tools = await mcp_srv.list_tools()
            names = {t.name for t in tools}
            assert {
                "ddbg_status",
                "ddbg_presets",
                "ddbg_list_apps",
                "ddbg_push",
                "ddbg_run",
                "ddbg_kill",
                "ddbg_get_logs",
                "ddbg_analyze",
                "ddbg_screenshot",
                "ddbg_input",
                "ddbg_prefix_manage",
            } <= names

            status_res = _extract_result(await mcp_srv.call_tool("ddbg_status", {}))
            assert status_res["agent"]["online"] is True
            assert status_res["agent"]["info"]["mock"] is True

            # Push a dummy exe and run it
            exe = tmp_path / "demo.exe"
            exe.write_bytes(b"MZ-mcp")
            push_res = _extract_result(
                await mcp_srv.call_tool("ddbg_push", {"local_path": str(exe), "app": "demo"})
            )
            assert push_res["uploaded_files"] == 1

            run_res = _extract_result(
                await mcp_srv.call_tool(
                    "ddbg_run",
                    {"app": "demo", "exe": "demo.exe", "presets": ["wine-debug"], "wait": True},
                )
            )
            assert run_res["status"] == "exited"
            assert run_res["exit_code"] == 0
            assert run_res["total_log_lines"] >= 1

            analyze_res = _extract_result(
                await mcp_srv.call_tool(
                    "ddbg_analyze",
                    {"text": "0024:err:module:import_dll Library MSVCP140.dll not found", "exit_code": 53},
                )
            )
            assert analyze_res["count"] >= 1
            assert any(d["rule_id"] == "missing_dll" for d in analyze_res["diagnostics"])

        asyncio.run(_run())
    finally:
        agent_server.shutdown()
        agent_server.server_close()


def test_mcp_read_only_blocks_mutations(tmp_path: Path) -> None:
    agent_server, agent_url = _start_mock_agent(tmp_path)
    try:
        ro_srv = create_mcp_server(agent_url=agent_url, token="mcp-tok", no_adb=True, read_only=True)

        async def _run() -> None:
            try:
                res = await ro_srv.call_tool("ddbg_run", {"app": "demo", "exe": "demo.exe"})
            except Exception as exc:
                assert "read-only" in str(exc).lower()
                return
            if hasattr(res, "isError") and res.isError:
                assert "read-only" in str(res.content[0].text).lower()
            else:
                pytest.fail(f"Expected read-only error, got {res!r}")

        asyncio.run(_run())
    finally:
        agent_server.shutdown()
        agent_server.server_close()
