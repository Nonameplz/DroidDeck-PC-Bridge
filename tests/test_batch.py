"""Tests for Phase 3.1 batch regression runner, manifest loader, and MD/HTML reports."""

from __future__ import annotations

import json
from pathlib import Path
import threading

from typer.testing import CliRunner
import yaml

from agent import dd_agent
from ddbg.batch import _extract_error_excerpt, load_batch_spec, run_batch_suite
from ddbg.cli import app
from ddbg.client import AgentClient
from ddbg.sync import sanitize_app_name

# Minimal valid 1x1 PNG bytes for screenshot capture testing
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

runner = CliRunner()


def _start_mock_agent(tmp_path: Path) -> tuple[dd_agent.AgentHTTPServer, str]:
    state = dd_agent.AgentState(
        workspace=tmp_path / "ws",
        steam_dir=tmp_path / "steam",
        token=None,
        mock=True,
    )
    server = dd_agent.AgentHTTPServer(("127.0.0.1", 0), state)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, url


def test_sanitize_app_name_cjk_and_ascii() -> None:
    assert sanitize_app_name("my_demo-1.0") == "my_demo-1.0"
    cjk = sanitize_app_name("クリッカー・コンクエスト")
    assert cjk.startswith("app_")
    assert len(cjk) == 12
    assert sanitize_app_name("测试应用") != sanitize_app_name("另一个应用")


def test_extract_error_excerpt_deduplicates_repeats() -> None:
    lines = [
        "ok line",
        "vkd3d:0024:err:sm6_parser_read_bits Failed assertion: length < 32",
        "vkd3d:0024:err:sm6_parser_read_bits Failed assertion: length < 32",
        "vkd3d:0024:err:sm6_parser_read_bits Failed assertion: length < 32",
        "ERROR: Create(Compute)PipelineState failed with error 0x80004005.",
    ]
    excerpt = _extract_error_excerpt(lines)
    assert len(excerpt) == 2
    assert "[repeated ×3]" in excerpt[0]
    assert "Create(Compute)PipelineState failed" in excerpt[1]


def test_load_batch_spec_glob_and_yaml(tmp_path: Path) -> None:
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "a_cli.exe").write_bytes(b"MZ-a")
    (suite_dir / "测试游戏.exe").write_bytes(b"MZ-b")

    spec_glob = load_batch_spec(
        [str(suite_dir / "*.exe")],
        strategy="stay_alive",
        timeout=5.0,
        prefix="pfx_{id}",
    )
    assert len(spec_glob.cases) == 2
    assert all(c.strategy == "stay_alive" for c in spec_glob.cases)
    assert all(c.screenshot is True for c in spec_glob.cases)
    assert spec_glob.cases[0].prefix == f"pfx_{spec_glob.cases[0].id}"

    manifest_path = tmp_path / "batch.yaml"
    manifest_data = {
        "name": "YAML Suite",
        "defaults": {"mode": "headless", "timeout": 8, "env": {"FOO": "1"}},
        "cases": [
            {"id": "c1", "path": "./suite/a_cli.exe", "args": ["--exit-code", "0"]},
            {"id": "c2", "path": "./suite/测试游戏.exe", "strategy": "stay_alive", "timeout": 1.0},
        ],
    }
    manifest_path.write_text(yaml.safe_dump(manifest_data, allow_unicode=True), encoding="utf-8")

    spec_yaml = load_batch_spec([str(manifest_path)], only=["c2"])
    assert spec_yaml.name == "YAML Suite"
    assert len(spec_yaml.cases) == 1
    assert spec_yaml.cases[0].id == "c2"
    assert spec_yaml.cases[0].env == {"FOO": "1"}
    assert spec_yaml.cases[0].screenshot is True


def test_batch_suite_exit_zero_stay_alive_and_reports(tmp_path: Path) -> None:
    server, url = _start_mock_agent(tmp_path)
    try:
        app_dir = tmp_path / "bins"
        app_dir.mkdir()
        (app_dir / "ok.exe").write_bytes(b"MZ-ok")
        (app_dir / "fail.exe").write_bytes(b"MZ-fail")
        (app_dir / "gui_live.exe").write_bytes(b"MZ-live")
        (app_dir / "gui_crash.exe").write_bytes(b"MZ-crash")

        manifest = {
            "name": "Mock 'Quote' Regression Suite",
            "defaults": {"mode": "headless", "verb": "wine", "timeout": 5.0},
            "cases": [
                {
                    "id": "cli_ok",
                    "name": "CLI Exit 0",
                    "path": "./bins/ok.exe",
                    "strategy": "exit_zero",
                    "expect_patterns": [r"exiting with code 0"],
                },
                {
                    "id": "cli_fail",
                    "name": "CLI Non-Zero",
                    "path": "./bins/fail.exe",
                    "args": ["--exit-code", "42"],
                    "strategy": "exit_zero",
                },
                {
                    "id": "gui_pass",
                    "name": "GUI 'Alive' Test",
                    "path": "./bins/gui_live.exe",
                    "args": ["--sleep", "6.0"],
                    "mode": "gui",
                    "strategy": "stay_alive",
                    "timeout": 0.4,
                    "screenshot": True,
                },
                {
                    "id": "gui_early_exit",
                    "name": "GUI Early Crash",
                    "path": "./bins/gui_crash.exe",
                    "args": ["--exit-code", "1"],
                    "mode": "gui",
                    "strategy": "stay_alive",
                    "timeout": 2.0,
                    "screenshot": True,
                },
            ],
        }
        manifest_file = tmp_path / "suite.yaml"
        manifest_file.write_text(yaml.safe_dump(manifest), encoding="utf-8")

        spec = load_batch_spec([str(manifest_file)])
        out_dir = tmp_path / "report_out"

        shot_calls = 0

        def fake_shot() -> bytes:
            nonlocal shot_calls
            shot_calls += 1
            return _TINY_PNG

        with AgentClient(url) as client:
            report = run_batch_suite(client, spec, out_dir, screenshot_fn=fake_shot)

        assert report.total == 4
        assert report.passed == 2
        assert report.failed == 2
        assert report.errors == 0
        assert shot_calls == 1

        by_id = {r.case_id: r for r in report.results}
        assert by_id["cli_ok"].outcome == "pass"
        assert by_id["cli_fail"].outcome == "fail"
        assert by_id["cli_fail"].exit_code == 42
        assert by_id["gui_pass"].outcome == "pass"
        assert by_id["gui_pass"].screenshot_file == "screenshots/gui_pass.png"
        assert (out_dir / "screenshots" / "gui_pass.png").read_bytes() == _TINY_PNG
        assert by_id["gui_early_exit"].outcome == "fail"
        assert by_id["gui_early_exit"].screenshot_file is None

        # Verify report artifacts
        md_text = (out_dir / "report.md").read_text(encoding="utf-8")
        html_text = (out_dir / "report.html").read_text(encoding="utf-8")
        json_data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))

        assert "# DroidDeck Batch Regression Report" in md_text
        assert "screenshots/gui_pass.png" in md_text
        assert "data:image/png;base64," in html_text
        assert "data-caption=\"GUI &#x27;Alive&#x27; Test\"" in html_text
        assert json_data["summary"]["passed"] == 2
        assert (out_dir / "logs" / "cli_ok.log").is_file()
    finally:
        server.shutdown()
        server.server_close()


def test_batch_cli_exit_codes_and_fail_fast(tmp_path: Path) -> None:
    server, url = _start_mock_agent(tmp_path)
    try:
        exe1 = tmp_path / "one.exe"
        exe2 = tmp_path / "two.exe"
        exe1.write_bytes(b"MZ-1")
        exe2.write_bytes(b"MZ-2")

        out_ok = tmp_path / "out_ok"
        res_ok = runner.invoke(
            app,
            [
                "batch",
                str(exe1),
                str(exe2),
                "--mode",
                "headless",
                "--output",
                str(out_ok),
                "--no-adb",
                "--url",
                url,
            ],
        )
        assert res_ok.exit_code == 0, res_ok.output
        assert (out_ok / "report.md").is_file()
        assert (out_ok / "report.html").is_file()

        manifest = {
            "name": "FailFast Suite",
            "cases": [
                {"id": "first_fail", "path": str(exe1), "args": ["--exit-code", "9"]},
                {"id": "second_skip", "path": str(exe2)},
            ],
        }
        mf = tmp_path / "ff.yaml"
        mf.write_text(yaml.safe_dump(manifest), encoding="utf-8")
        out_ff = tmp_path / "out_ff"
        res_ff = runner.invoke(
            app,
            [
                "batch",
                str(mf),
                "--fail-fast",
                "--output",
                str(out_ff),
                "--no-adb",
                "--url",
                url,
            ],
        )
        assert res_ff.exit_code == 1
        data = json.loads((out_ff / "report.json").read_text(encoding="utf-8"))
        assert data["summary"]["failed"] == 1
        assert data["summary"]["skipped"] == 1
    finally:
        server.shutdown()
        server.server_close()
