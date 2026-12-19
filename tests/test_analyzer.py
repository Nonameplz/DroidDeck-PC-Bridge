from pathlib import Path

from ddbg.analyzer import analyze_text

FIXTURES = Path(__file__).parent / "fixtures"


def test_missing_dll_fixture() -> None:
    text = (FIXTURES / "missing_dlls.log").read_text(encoding="utf-8")
    diags = analyze_text(text, exit_code=53, status="exited")
    by_id = {d.rule_id: d for d in diags}
    assert "missing_dll" in by_id
    dll_diag = by_id["missing_dll"]
    assert dll_diag.severity == "error"
    assert set(t.lower() for t in dll_diag.tags) == {
        "vcruntime140_1.dll",
        "msvcp140.dll",
        "d3dcompiler_47.dll",
    }
    assert len(dll_diag.evidence) == 3
    assert dll_diag.evidence[0].line_number == 1
    assert any("MSVC" in s for s in dll_diag.suggestions)
    assert any("DirectX" in s for s in dll_diag.suggestions)
    # Generic nonzero warning should be suppressed when a concrete error was found
    assert "exit_code_nonzero" not in by_id


def test_vulkan_display_and_binder_noise() -> None:
    text = (FIXTURES / "vulkan_and_display.log").read_text(encoding="utf-8")
    diags = analyze_text(text, exit_code=139, status="exited")
    by_id = {d.rule_id: d for d in diags}
    assert "vulkan_error" in by_id
    assert "display_error" in by_id
    assert "exit_code_139" in by_id
    assert "android_binder_noise" in by_id
    assert by_id["android_binder_noise"].severity == "info"
    # Errors come before info
    severities = [d.severity for d in diags]
    assert severities[-1] == "info"


def test_dotnet_file_not_found_and_exit_codes() -> None:
    log = "\n".join(
        [
            "0024:err:mscoree:LoadLibraryShim error reading registry key for installroot",
            "0024:err:mscoree:CLRRuntimeInfo_GetRuntimeHost Wine Mono is not installed",
            "System.IO.FileNotFoundException: File not found: Data/Config.json",
        ]
    )
    diags = analyze_text(log, exit_code=137, status="exited")
    ids = {d.rule_id for d in diags}
    assert {"dotnet_mono_missing", "file_not_found", "exit_code_137"} <= ids

    timed_out = analyze_text("", exit_code=-15, status="timed_out")
    assert timed_out[0].rule_id == "run_timed_out"

    not_found_bin = analyze_text("", exit_code=127, status="exited")
    assert not_found_bin[0].rule_id == "exit_code_127"

    clean = analyze_text("Hello world\n", exit_code=0, status="exited")
    assert clean == []


def test_vkd3d_d3d12_rule() -> None:
    log = "\n".join(
        [
            "Godot Engine v4.6.3.stable.official",
            "vkd3d:0024:err:sm6_parser_read_bits Failed assertion: length < 32",
        ]
    )
    diags = analyze_text(log, exit_code=1, status="exited")
    ids = {d.rule_id for d in diags}
    assert "vkd3d_d3d12_error" in ids
    diag = next(d for d in diags if d.rule_id == "vkd3d_d3d12_error")
    assert any("--rendering-driver vulkan" in s for s in diag.suggestions)


def test_prefix_arch_mismatch_c000007b() -> None:
    log = "\n".join(
        [
            "0024:err:environ:run_wineboot failed to start wineboot c000007b",
            "wine: could not load kernel32.dll, status c000007b",
        ]
    )
    diags = analyze_text(log, exit_code=1, status="exited")
    ids = {d.rule_id for d in diags}
    assert "prefix_arch_mismatch" in ids
    assert "missing_dll" not in ids
