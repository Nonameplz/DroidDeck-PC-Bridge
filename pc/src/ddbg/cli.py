"""Command-line interface for DroidDeck-PC-Bridge (ddbg)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional
import urllib.parse
import webbrowser

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TransferSpeedColumn
from rich.table import Table
from rich.text import Text
import typer

from ddbg import __version__
from ddbg.adb import (
    AdbError,
    adb_connect,
    check_phantom_status,
    ensure_forward,
    find_adb,
    fix_phantom_processes,
    list_devices,
    pick_device,
    push_file,
    screencap,
)
from ddbg.analyzer import Diagnostic, analyze_logs
from ddbg.batch import BatchCase, CaseResult, load_batch_spec, run_batch_suite
from ddbg.client import AgentAPIError, AgentClient, AgentConnectionError
from ddbg.config import DEFAULT_CONFIG_PATH, DdbgConfig
from ddbg.presets import list_presets, resolve_preset_env
from ddbg.sync import (
    TransportMode,
    build_streaming_tar,
    choose_transport,
    compute_sync_plan,
    sanitize_app_name,
    scan_local_path,
    write_tar_file,
)

app = typer.Typer(
    name="ddbg",
    help="DroidDeck-PC-Bridge: cross-device Proton .exe debugging CLI.",
    no_args_is_help=True,
)
prefix_app = typer.Typer(help="Manage isolated Wine/Proton prefixes on the device.", no_args_is_help=True)
apps_app = typer.Typer(help="Inspect or remove uploaded apps on the device.", no_args_is_help=True)
profile_app = typer.Typer(help="Manage saved Exe Launcher profiles on the DroidDeck device.", no_args_is_help=True)
config_app = typer.Typer(help="View or update local ddbg configuration.", no_args_is_help=True)

app.add_typer(prefix_app, name="prefix")
app.add_typer(apps_app, name="apps")
app.add_typer(profile_app, name="profile")
app.add_typer(config_app, name="config")

console = Console()
err_console = Console(stderr=True)


def _format_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num} B"


def _is_loopback_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")


def _extract_port(url: str, default: int = 18080) -> int:
    parsed = urllib.parse.urlsplit(url)
    return parsed.port or default


def _maybe_ensure_adb_forward(cfg: DdbgConfig, url: str, no_adb: bool) -> None:
    if no_adb or not _is_loopback_url(url):
        return
    adb_path = find_adb(cfg.adb_path)
    if not adb_path:
        return
    try:
        dev = pick_device(adb_path, cfg.serial)
        local_port = _extract_port(url, cfg.local_port)
        ensure_forward(adb_path, local_port=local_port, remote_port=cfg.remote_port, serial=dev.serial)
    except AdbError:
        # Best-effort: allow falling through to a local --mock agent if no phone is connected.
        return


def _build_client(url: str | None, token: str | None, no_adb: bool) -> tuple[AgentClient, DdbgConfig, str]:
    cfg = DdbgConfig.load()
    target_url = (url or cfg.agent_url).rstrip("/")
    target_token = token if token is not None else cfg.token
    _maybe_ensure_adb_forward(cfg, target_url, no_adb=no_adb)
    return AgentClient(target_url, token=target_token), cfg, target_url


def _parse_env_items(items: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise typer.BadParameter(f"Invalid --env entry {item!r}; expected KEY=VALUE")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise typer.BadParameter(f"Empty key in --env entry {item!r}")
        result[key] = value
    return result


def _render_log_line(stream: str, line: str) -> Text:
    lowered = line.lower()
    if stream == "proton_log":
        prefix = Text("[proton] ", style="cyan")
    elif stream == "stderr":
        prefix = Text("[stderr] ", style="yellow")
    elif stream == "system":
        prefix = Text("[agent] ", style="bold blue")
    else:
        prefix = Text("[stdout] ", style="green")

    if "err:" in lowered or "fatal" in lowered or "traceback" in lowered:
        body = Text(line, style="bold red")
    elif "warn:" in lowered:
        body = Text(line, style="yellow")
    elif "fixme:" in lowered:
        body = Text(line, style="dim magenta")
    elif stream == "stderr":
        body = Text(line, style="bright_yellow")
    else:
        body = Text(line)
    return prefix + body


def _print_diagnostics(diagnostics: list[Diagnostic], *, include_info: bool = False) -> None:
    visible = [d for d in diagnostics if include_info or d.severity != "info"]
    if not visible:
        return
    lines: list[str] = []
    for diag in visible:
        badge = {
            "error": "[bold red][ERROR][/bold red]",
            "warning": "[bold yellow][WARN][/bold yellow]",
            "info": "[bold cyan][INFO][/bold cyan]",
        }[diag.severity]
        lines.append(f"{badge} [bold]{diag.title}[/bold] — {diag.summary}")
        for sug in diag.suggestions[:2]:
            lines.append(f"  • {sug}")
        if diag.evidence:
            first = diag.evidence[0]
            snippet = first.line if len(first.line) <= 110 else first.line[:107] + "..."
            lines.append(f"  [dim]L{first.line_number}: {snippet}[/dim]")
    info_hidden = len(diagnostics) - len(visible)
    if info_hidden > 0:
        lines.append(f"[dim](另有 {info_hidden} 条 INFO 级别提示，可通过 `ddbg analyze` 或 Web 控制台查看)[/dim]")
    border = "red" if any(d.severity == "error" for d in visible) else "yellow"
    console.print(Panel("\n".join(lines), title="Diagnostic Summary", border_style=border))


def _find_default_agent_script() -> Path | None:
    candidates = [
        Path.cwd() / "agent" / "dd_agent.py",
        Path(__file__).resolve().parents[3] / "agent" / "dd_agent.py",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


@app.command()
def version() -> None:
    """Print ddbg version."""
    console.print(f"ddbg {__version__}")


@app.command()
def doctor(
    fix_phantom: Annotated[bool, typer.Option("--fix-phantom", help="Attempt to disable Android 12+ phantom process restrictions via ADB.")] = False,
    no_adb: Annotated[bool, typer.Option("--no-adb", help="Skip ADB checks (useful for Wi-Fi LAN or local --mock mode).")] = False,
    url: Annotated[Optional[str], typer.Option("--url", help="Override agent URL.")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Override Bearer token.")] = None,
) -> None:
    """Run end-to-end diagnostics for PC ADB, port forwarding, phantom process limits, and device agent."""
    cfg = DdbgConfig.load()
    target_url = (url or cfg.agent_url).rstrip("/")
    target_token = token if token is not None else cfg.token

    table = Table(title="DroidDeck-PC-Bridge Diagnostics", show_header=True, header_style="bold cyan")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    selected_serial: str | None = None
    adb_path = find_adb(cfg.adb_path)

    if not no_adb:
        if adb_path:
            table.add_row("ADB binary", "[green]OK[/green]", adb_path)
            try:
                devices = list_devices(adb_path)
                ready = [d for d in devices if d.state == "device"]
                if ready:
                    dev = pick_device(adb_path, cfg.serial)
                    selected_serial = dev.serial
                    desc = f"{dev.serial} ({dev.model or dev.device or 'device'})"
                    table.add_row("USB device", "[green]OK[/green]", desc)
                elif devices:
                    summary = ", ".join(f"{d.serial}:{d.state}" for d in devices)
                    table.add_row("USB device", "[yellow]WARN[/yellow]", f"Connected but not ready: {summary}")
                else:
                    table.add_row("USB device", "[yellow]NONE[/yellow]", "No USB Android device detected")
            except AdbError as exc:
                table.add_row("USB device", "[red]FAIL[/red]", str(exc))

            if selected_serial and _is_loopback_url(target_url):
                local_port = _extract_port(target_url, cfg.local_port)
                try:
                    added = ensure_forward(adb_path, local_port=local_port, remote_port=cfg.remote_port, serial=selected_serial)
                    note = "created" if added else "already active"
                    table.add_row("ADB forward", "[green]OK[/green]", f"tcp:{local_port} -> tcp:{cfg.remote_port} ({note})")
                except AdbError as exc:
                    table.add_row("ADB forward", "[red]FAIL[/red]", str(exc))

            if selected_serial:
                if fix_phantom:
                    res = fix_phantom_processes(adb_path, serial=selected_serial)
                    if res.max_limit_ok and res.monitor_ok:
                        table.add_row("Phantom procs", "[green]FIXED[/green]", f"max={res.status.max_phantom_processes}, monitor=false")
                    elif res.max_limit_ok:
                        table.add_row(
                            "Phantom procs",
                            "[yellow]PARTIAL[/yellow]",
                            f"max={res.status.max_phantom_processes} (OK); {res.monitor_error or 'monitor unchanged'}",
                        )
                    else:
                        table.add_row("Phantom procs", "[red]FAIL[/red]", res.monitor_error or "Could not update phantom process settings")
                else:
                    ps = check_phantom_status(adb_path, serial=selected_serial)
                    if ps.limit_relaxed:
                        detail = f"max={ps.max_phantom_processes}, monitor={ps.monitor_enabled or 'default'}"
                        table.add_row("Phantom procs", "[green]OK[/green]", detail)
                    else:
                        table.add_row(
                            "Phantom procs",
                            "[yellow]WARN[/yellow]",
                            f"max={ps.max_phantom_processes or 'default (32)'} — run `ddbg doctor --fix-phantom`",
                        )
        else:
            table.add_row("ADB binary", "[yellow]MISSING[/yellow]", "Install Android Platform-Tools or set `ddbg config set --adb <path>`")
    else:
        table.add_row("ADB checks", "[dim]SKIPPED[/dim]", "--no-adb specified")

    # Agent checks
    agent_ok = False
    with AgentClient(target_url, token=target_token) as client:
        try:
            health = client.health()
            mode_label = "MOCK" if health.get("mock") else "DEVICE"
            table.add_row("Agent health", "[green]OK[/green]", f"{target_url} (v{health.get('version')}, {mode_label})")
            info = client.info()
            agent_ok = True

            protons = info.get("protons") or []
            if isinstance(protons, list) and protons:
                names = ", ".join(str(p.get("name")) for p in protons)
                table.add_row("Protons", "[green]OK[/green]", names)
            else:
                table.add_row("Protons", "[yellow]NONE[/yellow]", f"None found under {info.get('steam_dir')}/compatibilitytools.d")

            wrappers = info.get("wrappers")
            if isinstance(wrappers, dict):
                found_w = [f"{k} ({v})" for k, v in wrappers.items() if v]
                if found_w:
                    table.add_row("Wrappers", "[green]OK[/green]", ", ".join(found_w))
                else:
                    table.add_row("Wrappers", "[dim]NONE[/dim]", "gamescope / steam-runtime not detected (direct mode available)")

            if info.get("lan_mode"):
                lan_ips = info.get("lan_ips") or []
                ip_text = ", ".join(str(ip) for ip in lan_ips) if isinstance(lan_ips, list) and lan_ips else "0.0.0.0"
                table.add_row("LAN mode", "[cyan]ACTIVE[/cyan]", f"Auth enabled · IPs: {ip_text}")

            env_map = info.get("env") or {}
            if isinstance(env_map, dict):
                disp = env_map.get("DISPLAY") or "-"
                wl = env_map.get("WAYLAND_DISPLAY") or "-"
                vk = env_map.get("DROIDDECK_DISPLAY_DRIVER") or env_map.get("VK_ICD_FILENAMES") or "-"
                table.add_row("Display / Vulkan", "[green]INFO[/green]", f"DISPLAY={disp}  WAYLAND={wl}  GPU={vk}")

            snap_loaded = bool(info.get("env_snapshot_loaded"))
            snap_keys = int(info.get("env_snapshot_keys") or 0)
            if snap_loaded:
                table.add_row("Env snapshot", "[green]OK[/green]", f"loaded ({snap_keys} keys)")
            else:
                table.add_row("Env snapshot", "[dim]NONE[/dim]", "not captured (optional: run env_capture.sh %command% in Steam)")

            free_mb = info.get("workspace_free_mb")
            table.add_row(
                "Workspace",
                "[green]OK[/green]",
                f"{info.get('workspace')} ({free_mb} MB free, Python {info.get('python_version')}, {info.get('arch')})",
            )
        except AgentConnectionError:
            table.add_row(
                "Agent health",
                "[red]OFFLINE[/red]",
                f"Cannot reach {target_url}. Start `dd_agent.py` in DroidDeck terminal (or run `ddbg deploy`).",
            )
        except AgentAPIError as exc:
            table.add_row("Agent auth/API", "[red]ERROR[/red]", str(exc))

    console.print(table)
    if not agent_ok:
        raise typer.Exit(code=1)


@app.command()
def deploy(
    agent_file: Annotated[Optional[Path], typer.Option("--agent-file", help="Path to dd_agent.py.")] = None,
    remote_dir: Annotated[str, typer.Option("--remote-dir", help="Target Android storage directory.")] = "/sdcard/Download/DroidDeck-Bridge",
    serial: Annotated[Optional[str], typer.Option("--serial", help="Target ADB device serial.")] = None,
) -> None:
    """Push agent/dd_agent.py to the Android device storage for easy launch inside DroidDeck."""
    cfg = DdbgConfig.load()
    adb_path = find_adb(cfg.adb_path)
    if not adb_path:
        err_console.print("[red]ADB not found.[/red] Install Platform-Tools or configure `ddbg config set --adb <path>`.")
        raise typer.Exit(code=1)

    src = agent_file or _find_default_agent_script()
    if src is None or not src.is_file():
        err_console.print("[red]Could not locate agent/dd_agent.py.[/red] Pass --agent-file explicitly.")
        raise typer.Exit(code=1)

    try:
        dev = pick_device(adb_path, serial or cfg.serial)
        remote_dir_clean = remote_dir.rstrip("/")
        remote_agent = f"{remote_dir_clean}/dd_agent.py"
        out = push_file(adb_path, src, remote_agent, serial=dev.serial)
        console.print(f"[green]Pushed[/green] {src} -> {remote_agent}")
        if out:
            console.print(f"[dim]{out}[/dim]")

        for helper_name in ("start_agent.sh", "env_capture.sh"):
            helper_sh = src.parent / helper_name
            if helper_sh.is_file():
                push_file(adb_path, helper_sh, f"{remote_dir_clean}/{helper_name}", serial=dev.serial)
                console.print(f"[green]Pushed[/green] {helper_sh} -> {remote_dir_clean}/{helper_name}")

        repo_root = src.parent.parent
        dd_scripts_dir = repo_root / "droiddeck"
        if dd_scripts_dir.is_dir():
            for asset in sorted(dd_scripts_dir.iterdir()):
                if asset.is_file() and asset.suffix in (".sh", ".py", ".svg"):
                    push_file(adb_path, asset, f"{remote_dir_clean}/{asset.name}", serial=dev.serial)
                    console.print(f"[green]Pushed[/green] {asset} -> {remote_dir_clean}/{asset.name}")

        decky_zip = repo_root / "decky-plugin" / "DroidDeck-PC-Bridge-decky.zip"
        if decky_zip.is_file():
            push_file(adb_path, decky_zip, f"{remote_dir_clean}/{decky_zip.name}", serial=dev.serial)
            console.print(f"[green]Pushed[/green] {decky_zip} -> {remote_dir_clean}/{decky_zip.name}")

        # Map /sdcard/... -> ~/Storage/... for DroidDeck's /storage/emulated/0:/root/Storage bind
        dd_dir = remote_dir_clean
        if dd_dir.startswith("/sdcard/"):
            dd_dir = "~/Storage/" + dd_dir[len("/sdcard/"):]
        elif dd_dir.startswith("/storage/emulated/0/"):
            dd_dir = "~/Storage/" + dd_dir[len("/storage/emulated/0/"):]

        console.print(
            Panel(
                f"安装桌面 App（一次即可，桌面出现「DroidDeck 联调助手」图标）:\n"
                f"  bash {dd_dir}/install_desktop_app.sh\n\n"
                f"直接运行桌面 App:\n"
                f"  python3 {dd_dir}/dd_bridge_app.py\n\n"
                f"纯终端 LAN 模式:\n"
                f"  python3 {dd_dir}/dd_agent.py --lan",
                title="Run in DroidDeck",
                border_style="cyan",
            )
        )
    except AdbError as exc:
        err_console.print(f"[red]ADB error:[/red] {exc}")
        raise typer.Exit(code=1)


@app.command()
def push(
    path: Annotated[Path, typer.Argument(help="Local .exe file or directory to push.")],
    app_name: Annotated[Optional[str], typer.Option("--app", "-a", help="Target app name on device.")] = None,
    clean: Annotated[bool, typer.Option("--clean", help="Delete remote files that no longer exist locally.")] = False,
    transport: Annotated[
        str,
        typer.Option(
            "--transport",
            help="Upload transport: auto (tar stream for >=20 files or >=64MB), files (per-file HTTP), tar (streaming .tar), or adb (direct adb push staging tar).",
        ),
    ] = "auto",
    no_adb: Annotated[bool, typer.Option("--no-adb", help="Skip automatic adb forward.")] = False,
    url: Annotated[Optional[str], typer.Option("--url", help="Override agent URL.")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Override Bearer token.")] = None,
) -> None:
    """Incrementally push a local .exe or folder to the DroidDeck workspace."""
    if not path.exists():
        err_console.print(f"[red]Path not found:[/red] {path}")
        raise typer.Exit(code=1)

    req_transport = transport.strip().lower()
    if req_transport not in ("auto", "files", "tar", "adb"):
        err_console.print(f"[red]Invalid --transport {transport!r}; expected auto, files, tar, or adb.[/red]")
        raise typer.Exit(code=2)

    resolved_name = app_name or sanitize_app_name(path.stem)
    client, cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            local_files = scan_local_path(path)
            remote_manifest = client.get_manifest(resolved_name)
            plan = compute_sync_plan(local_files, remote_manifest, clean=clean)

            if not plan.to_upload and not plan.to_delete:
                console.print(
                    f"[green]Up to date[/green] for app [bold]{resolved_name}[/bold] "
                    f"({len(plan.skipped)} files unchanged, {_format_bytes(sum(f.size for f in plan.skipped))} skipped)."
                )
                return

            supports_tar = True
            if req_transport == "auto" and len(plan.to_upload) > 1:
                try:
                    supports_tar = bool(client.info().get("supports_tar_upload", False))
                except Exception:
                    supports_tar = False

            selected_transport = choose_transport(
                plan,
                req_transport,  # type: ignore[arg-type]
                supports_tar=supports_tar,
            )
            total_bytes = sum(f.size for f in plan.to_upload)

            if plan.to_upload:
                if selected_transport == "tar":
                    with Progress(
                        SpinnerColumn(),
                        TextColumn("[progress.description]{task.description}"),
                        BarColumn(),
                        TextColumn("{task.percentage:>3.0f}%"),
                        TransferSpeedColumn(),
                        console=console,
                    ) as progress:
                        tar_len, stream_factory = build_streaming_tar(plan.to_upload)
                        task_id = progress.add_task(
                            f"Streaming tar ({len(plan.to_upload)} files) -> {resolved_name}",
                            total=tar_len,
                        )

                        def _tracked_stream():
                            for chunk in stream_factory():
                                progress.advance(task_id, len(chunk))
                                yield chunk

                        client.upload_tar_stream(resolved_name, _tracked_stream(), content_length=tar_len)
                elif selected_transport == "adb":
                    import tempfile
                    import uuid

                    adb_path = find_adb(cfg.adb_path)
                    if not adb_path:
                        err_console.print("[red]ADB not found.[/red] --transport adb requires a working adb binary.")
                        raise typer.Exit(code=1)
                    dev = pick_device(adb_path, cfg.serial)
                    staging_name = f"{sanitize_app_name(resolved_name)}_{uuid.uuid4().hex[:8]}.tar"
                    remote_tar = f"/sdcard/Download/DroidDeck-Bridge/.staging/{staging_name}"
                    with tempfile.TemporaryDirectory(prefix="ddbg_adb_tar_") as td:
                        local_tar = Path(td) / staging_name
                        console.print(
                            f"[cyan]Packing[/cyan] {len(plan.to_upload)} files ({_format_bytes(total_bytes)}) "
                            f"into staging tar for direct ADB push..."
                        )
                        write_tar_file(plan.to_upload, local_tar)
                        console.print(f"[cyan]ADB pushing[/cyan] -> {remote_tar} ({dev.serial})...")
                        push_file(adb_path, local_tar, remote_tar, serial=dev.serial, timeout=600.0)
                    console.print(f"[cyan]Extracting[/cyan] staging tar into {resolved_name} on device...")
                    client.import_staging_tar(resolved_name, staging_name, cleanup=True)
                else:
                    with Progress(
                        SpinnerColumn(),
                        TextColumn("[progress.description]{task.description}"),
                        BarColumn(),
                        TextColumn("{task.completed}/{task.total} files"),
                        TransferSpeedColumn(),
                        console=console,
                    ) as progress:
                        task_id = progress.add_task(f"Syncing {resolved_name}", total=len(plan.to_upload))
                        for lf in plan.to_upload:
                            progress.update(task_id, description=f"Uploading {lf.rel_path}")
                            client.upload_file(resolved_name, lf.rel_path, lf.abs_path, sha256=lf.sha256)
                            progress.advance(task_id)

            deleted_count = 0
            if plan.to_delete:
                deleted = client.delete_files(resolved_name, plan.to_delete)
                deleted_count = len(deleted)

            console.print(
                f"[green]Synced[/green] [bold]{resolved_name}[/bold] via [cyan]{selected_transport}[/cyan]: "
                f"uploaded {len(plan.to_upload)} ({_format_bytes(total_bytes)}), "
                f"skipped {len(plan.skipped)}, deleted {deleted_count}."
            )
    except (AgentConnectionError, AgentAPIError, AdbError, ValueError) as exc:
        err_console.print(f"[red]Push failed:[/red] {exc}")
        raise typer.Exit(code=1)


@app.command()
def run(
    target: Annotated[str, typer.Argument(help="Target executable in '<app>/<rel_exe>' format, e.g. demo/demo.exe.")],
    proton: Annotated[Optional[str], typer.Option("--proton", "-p", help="Proton tool name (default: first detected).")] = None,
    prefix: Annotated[str, typer.Option("--prefix", help="Isolated Wine prefix name.")] = "default",
    preset: Annotated[Optional[list[str]], typer.Option("--preset", help="Debug env preset name (repeatable; see `ddbg presets`).")] = None,
    env: Annotated[Optional[list[str]], typer.Option("--env", "-e", help="Environment override KEY=VALUE (repeatable).")] = None,
    arg: Annotated[Optional[list[str]], typer.Option("--arg", help="Argument forwarded to the .exe (repeatable).")] = None,
    mode: Annotated[str, typer.Option("--mode", help="Display mode: gui or headless.")] = "gui",
    verb: Annotated[str, typer.Option("--verb", help="Runner mode: wine (default, direct Proton Wine with exact exit code & foreground wait), runinprefix, run, or waitforexitandrun.")] = "wine",
    wrap: Annotated[str, typer.Option("--wrap", help="Execution wrapper: direct (default), gamescope, or steam-runtime.")] = "direct",
    wrap_arg: Annotated[Optional[list[str]], typer.Option("--wrap-arg", help="Extra argument forwarded to the wrapper (repeatable, e.g. --wrap-arg -W --wrap-arg 1280).")] = None,
    timeout: Annotated[Optional[float], typer.Option("--timeout", "-t", help="Auto-kill timeout in seconds.")] = None,
    save_log: Annotated[Optional[Path], typer.Option("--save-log", help="Save full remote run log to local file after exit.")] = None,
    no_analyze: Annotated[bool, typer.Option("--no-analyze", help="Skip automatic diagnostic summary after run exits.")] = False,
    no_adb: Annotated[bool, typer.Option("--no-adb", help="Skip automatic adb forward.")] = False,
    url: Annotated[Optional[str], typer.Option("--url", help="Override agent URL.")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Override Bearer token.")] = None,
) -> None:
    """Run a pushed Windows .exe via DroidDeck Proton and stream live colored logs."""
    normalized = target.replace("\\", "/").lstrip("/")
    if "/" not in normalized:
        err_console.print("[red]Target must be '<app>/<exe_rel_path>', e.g. demo/demo.exe[/red]")
        raise typer.Exit(code=2)
    app_name, exe_rel = normalized.split("/", 1)
    try:
        env_map = resolve_preset_env(preset or [], _parse_env_items(env or []))
    except ValueError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)

    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    run_id: str | None = None
    exit_code: int = 0
    status: str = "unknown"
    duration_ms: int = 0
    captured_lines: list[str] = []

    try:
        with client:
            meta = client.start_run(
                app=app_name,
                exe=exe_rel,
                args=arg or [],
                proton=proton,
                prefix=prefix,
                mode=mode,
                verb=verb,
                wrap=wrap,
                wrap_args=wrap_arg or [],
                env=env_map,
                timeout=timeout,
            )
            run_id = str(meta["run_id"])
            wrap_suffix = f" wrap={wrap}" if wrap != "direct" else ""
            console.print(
                f"[bold cyan]Started run {run_id}[/bold cyan] "
                f"proton=[bold]{meta.get('proton')}[/bold] prefix={prefix} mode={mode}{wrap_suffix} pid={meta.get('pid')}"
            )

            try:
                for ev in client.stream_run(run_id):
                    if ev.event in ("stdout", "stderr", "proton_log"):
                        line = str(ev.data.get("line", ""))
                        captured_lines.append(line)
                        console.print(_render_log_line(ev.event, line), soft_wrap=True)
                    elif ev.event == "system":
                        msg = str(ev.data.get("message", ""))
                        console.print(_render_log_line("system", msg), soft_wrap=True)
                    elif ev.event == "exit":
                        status = str(ev.data.get("status", "exited"))
                        raw_code = ev.data.get("exit_code")
                        exit_code = int(raw_code) if raw_code is not None else 1
                        duration_ms = int(ev.data.get("duration_ms") or 0)
                        break
            except KeyboardInterrupt:
                console.print("\n[yellow]Ctrl+C detected — killing remote process group...[/yellow]")
                if run_id:
                    try:
                        client.kill_run(run_id)
                        console.print(f"[yellow]Kill signal delivered to run {run_id}.[/yellow]")
                    except Exception as exc:
                        err_console.print(f"[red]Failed to kill remote run:[/red] {exc}")
                raise typer.Exit(code=130)

            if save_log and run_id:
                log_text = client.get_run_log(run_id)
                save_log.parent.mkdir(parents=True, exist_ok=True)
                save_log.write_text(log_text, encoding="utf-8")
                console.print(f"[dim]Saved full log to {save_log}[/dim]")

        style = "green" if (status == "exited" and exit_code == 0) else "red"
        console.print(
            f"[{style}]Run {run_id} finished: status={status} exit_code={exit_code} duration={duration_ms / 1000:.2f}s[/{style}]"
        )
        if not no_analyze:
            diags = analyze_logs(captured_lines, exit_code=exit_code, status=status)
            _print_diagnostics(diags, include_info=False)
        if exit_code != 0:
            raise typer.Exit(code=exit_code if 0 < exit_code <= 255 else 1)
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Run failed:[/red] {exc}")
        raise typer.Exit(code=1)


@app.command()
def presets() -> None:
    """List built-in Proton/Wine/DXVK debugging environment presets."""
    table = Table(title="Debug Environment Presets")
    table.add_column("Name", style="bold cyan")
    table.add_column("Variables", style="green")
    table.add_column("Description")
    for p in list_presets():
        env_str = ", ".join(f"{k}={v}" for k, v in p.env.items()) or "(none)"
        table.add_row(p.name, env_str, p.description)
    console.print(table)


@app.command()
def analyze(
    target: Annotated[str, typer.Argument(help="Local log file path or remote run ID.")],
    exit_code: Annotated[Optional[int], typer.Option("--exit-code", help="Optional exit code for local log analysis.")] = None,
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Run the rule-based diagnostic analyzer on a local log file or remote run ID."""
    path = Path(target)
    run_status: str | None = None
    resolved_exit = exit_code
    if path.is_file():
        text = path.read_text(encoding="utf-8", errors="replace")
    else:
        client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
        try:
            with client:
                meta = client.get_run(target)
                text = client.get_run_log(target)
            run_status = str(meta.get("status") or "")
            if resolved_exit is None and meta.get("exit_code") is not None:
                resolved_exit = int(meta["exit_code"])  # type: ignore[arg-type]
        except (AgentConnectionError, AgentAPIError) as exc:
            err_console.print(f"[red]Analyze failed:[/red] {exc}")
            raise typer.Exit(code=1)

    diags = analyze_logs(text.splitlines(), exit_code=resolved_exit, status=run_status)
    if not diags:
        console.print("[green]No known issues detected in log.[/green]")
        return
    _print_diagnostics(diags, include_info=True)


@app.command()
def ui(
    host: Annotated[str, typer.Option("--host", help="Local bind host.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Local bind port.")] = 8088,
    open_browser: Annotated[bool, typer.Option("--open", help="Open Web console in default browser.")] = False,
    no_adb: Annotated[bool, typer.Option("--no-adb", help="Disable local ADB checks/forwarding.")] = False,
    url: Annotated[Optional[str], typer.Option("--url", help="Override upstream device agent URL.")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Override upstream Bearer token.")] = None,
) -> None:
    """Start the local Web debugging console (FastAPI bridge + embedded UI)."""
    import threading
    import uvicorn

    from ddbg.server import create_app

    fastapi_app = create_app(agent_url=url, token=token, no_adb=no_adb)
    ui_url = f"http://{host}:{port}"
    console.print(
        Panel(
            f"[bold cyan]{ui_url}[/bold cyan]\n[dim]Press Ctrl+C to stop.[/dim]",
            title="DroidDeck-PC-Bridge Web Console",
            border_style="cyan",
        )
    )
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(ui_url)).start()
    uvicorn.run(
        fastapi_app,
        host=host,
        port=port,
        log_level="warning",
        ws_per_message_deflate=False,
    )


@app.command()
def connect(
    target: Annotated[str, typer.Argument(help="Agent host or URL (e.g. 192.168.1.50 or http://192.168.1.50:18080, or 'usb' to reset to 127.0.0.1:18080).")],
    token: Annotated[Optional[str], typer.Option("--token", "-t", help="Bearer token printed by `dd_agent.py --lan`.")] = None,
    adb_port: Annotated[Optional[int], typer.Option("--adb-port", help="Optional wireless ADB port (e.g. 5555) to run `adb connect`.")] = None,
    save: Annotated[bool, typer.Option("--save/--no-save", help="Save connection target to ~/.ddbg/config.json.")] = True,
) -> None:
    """Connect to a DroidDeck agent over LAN (or reset back to USB) and verify reachability."""
    raw = target.strip()
    if raw.lower() == "usb":
        agent_url = "http://127.0.0.1:18080"
        resolved_token: str | None = None
        serial: str | None = None
    else:
        agent_url = raw.rstrip("/")
        if "://" not in agent_url:
            agent_url = f"http://{agent_url}"
        parsed = urllib.parse.urlsplit(agent_url)
        if parsed.port is None:
            agent_url = f"{parsed.scheme}://{parsed.hostname}:18080{parsed.path}"
        resolved_token = token.strip() if token and token.strip() else None
        serial = None

        if adb_port is not None:
            adb_path = find_adb(DdbgConfig.load().adb_path)
            if not adb_path:
                err_console.print("[red]ADB not found.[/red] Cannot run wireless `adb connect`.")
                raise typer.Exit(code=1)
            host = parsed.hostname or raw
            adb_addr = f"{host}:{adb_port}"
            try:
                msg = adb_connect(adb_path, adb_addr)
                console.print(f"[green]ADB connected:[/green] {msg}")
                serial = adb_addr
            except AdbError as exc:
                err_console.print(f"[red]ADB connect failed:[/red] {exc}")
                raise typer.Exit(code=1)

    with AgentClient(agent_url, token=resolved_token) as client:
        try:
            info = client.info()
        except (AgentConnectionError, AgentAPIError) as exc:
            err_console.print(f"[red]Agent verification failed at {agent_url}:[/red] {exc}")
            raise typer.Exit(code=1)

    console.print(
        f"[green]Connected[/green] to [bold]{info.get('hostname')}[/bold] ({agent_url}, "
        f"v{info.get('version')}, {'MOCK' if info.get('mock') else 'DEVICE'})"
    )
    if save:
        cfg = DdbgConfig.load()
        cfg.agent_url = agent_url
        cfg.token = resolved_token
        cfg.serial = serial
        cfg.save()
        console.print(f"[dim]Saved configuration to {DEFAULT_CONFIG_PATH}[/dim]")


@app.command()
def batch(
    targets: Annotated[list[str], typer.Argument(help="YAML/JSON manifest path, or one/more .exe paths, directories, or globs (e.g. ./suite/*.exe).")],
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Report output directory (default: ./ddbg-reports/batch-<timestamp>).")] = None,
    name: Annotated[Optional[str], typer.Option("--name", help="Override suite display name in reports.")] = None,
    strategy: Annotated[Optional[str], typer.Option("--strategy", help="Override verdict strategy: exit_zero or stay_alive.")] = None,
    timeout: Annotated[Optional[float], typer.Option("--timeout", "-t", help="Override timeout/stay-alive threshold in seconds.")] = None,
    mode: Annotated[Optional[str], typer.Option("--mode", help="Override display mode: gui or headless.")] = None,
    verb: Annotated[Optional[str], typer.Option("--verb", help="Override runner verb: wine, runinprefix, run, waitforexitandrun.")] = None,
    wrap: Annotated[Optional[str], typer.Option("--wrap", help="Override execution wrapper: direct, gamescope, or steam-runtime.")] = None,
    proton: Annotated[Optional[str], typer.Option("--proton", "-p", help="Override Proton tool name.")] = None,
    prefix: Annotated[Optional[str], typer.Option("--prefix", help="Override Wine prefix name (supports {id} template).")] = None,
    preset: Annotated[Optional[list[str]], typer.Option("--preset", help="Append debug env preset (repeatable).")] = None,
    env: Annotated[Optional[list[str]], typer.Option("--env", "-e", help="Append KEY=VALUE env override (repeatable).")] = None,
    only: Annotated[Optional[list[str]], typer.Option("--only", help="Run only matching case IDs/names (repeatable or comma-separated).")] = None,
    fail_fast: Annotated[bool, typer.Option("--fail-fast", help="Stop remaining cases after the first failure/error.")] = False,
    no_screenshot: Annotated[bool, typer.Option("--no-screenshot", help="Disable ADB screencap capture for stay_alive cases.")] = False,
    screenshot_display: Annotated[Optional[str], typer.Option("--screenshot-display", help="Optional Android display ID for `screencap -d <id>`.")] = None,
    open_report: Annotated[bool, typer.Option("--open", help="Open report.html in default browser when finished.")] = False,
    no_adb: Annotated[bool, typer.Option("--no-adb", help="Skip ADB forward and disable ADB screenshots.")] = False,
    url: Annotated[Optional[str], typer.Option("--url", help="Override agent URL.")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Override Bearer token.")] = None,
) -> None:
    """Run an automated batch regression suite and generate Markdown + self-contained HTML reports."""
    try:
        env_overrides = _parse_env_items(env or []) if env else None
        spec = load_batch_spec(
            targets,
            suite_name=name,
            strategy=strategy,
            timeout=timeout,
            mode=mode,
            verb=verb,
            wrap=wrap,
            proton=proton,
            prefix=prefix,
            presets=preset,
            env=env_overrides,
            no_screenshot=no_screenshot,
            only=only,
        )
    except (FileNotFoundError, ValueError, typer.BadParameter) as exc:
        err_console.print(f"[red]Invalid batch specification:[/red] {exc}")
        raise typer.Exit(code=2)

    out_dir = output or (Path.cwd() / "ddbg-reports" / f"batch-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
    client, cfg, _target_url = _build_client(url, token, no_adb=no_adb)

    screenshot_fn = None
    if not no_adb and not no_screenshot:
        adb_path = find_adb(cfg.adb_path)
        if adb_path:
            try:
                dev = pick_device(adb_path, cfg.serial)
                serial_id = dev.serial

                def _capture_png() -> bytes:
                    return screencap(adb_path, serial=serial_id, display_id=screenshot_display)

                screenshot_fn = _capture_png
            except AdbError:
                screenshot_fn = None

    console.print(
        Panel(
            f"Suite: [bold]{spec.name}[/bold]\n"
            f"Cases: [cyan]{len(spec.cases)}[/cyan]\n"
            f"Output: [dim]{out_dir.resolve()}[/dim]",
            title="DroidDeck Batch Regression",
            border_style="cyan",
        )
    )

    def _on_start(idx: int, total: int, case: BatchCase) -> None:
        console.print(
            f"[bold cyan][{idx}/{total}][/bold cyan] Running [bold]{case.name}[/bold] "
            f"([dim]{case.id}[/dim], strategy={case.strategy}, mode={case.mode}, timeout={case.timeout:.1f}s)..."
        )

    def _on_done(idx: int, total: int, res: CaseResult) -> None:
        style = {
            "pass": "bold green",
            "fail": "bold red",
            "error": "bold yellow",
            "skipped": "dim",
        }[res.outcome]
        shot_tag = " [cyan][screenshot][/cyan]" if res.screenshot_file else ""
        console.print(
            f"  [{style}]{res.outcome.upper()}[/{style}] {res.name} "
            f"({res.duration_ms / 1000:.2f}s){shot_tag} — {res.verdict_reason}"
        )

    try:
        with client:
            report = run_batch_suite(
                client,
                spec,
                out_dir,
                screenshot_fn=screenshot_fn,
                fail_fast=fail_fast,
                on_case_start=_on_start,
                on_case_done=_on_done,
            )
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Batch run aborted:[/red] {exc}")
        raise typer.Exit(code=1)

    table = Table(title=f"Batch Summary — {report.suite_name}")
    table.add_column("Case", style="bold")
    table.add_column("Strategy")
    table.add_column("Outcome")
    table.add_column("Duration", justify="right")
    table.add_column("Exit", justify="right")
    table.add_column("Verdict")
    for r in report.results:
        badge = {
            "pass": "[green]PASS[/green]",
            "fail": "[red]FAIL[/red]",
            "error": "[yellow]ERROR[/yellow]",
            "skipped": "[dim]SKIP[/dim]",
        }[r.outcome]
        table.add_row(
            r.case_id,
            r.strategy,
            badge,
            f"{r.duration_ms / 1000:.2f}s",
            "-" if r.exit_code is None else str(r.exit_code),
            r.verdict_reason,
        )
    console.print(table)

    md_path = (out_dir / "report.md").resolve()
    html_path = (out_dir / "report.html").resolve()
    json_path = (out_dir / "report.json").resolve()
    console.print(
        f"[bold]Pass rate:[/bold] {report.passed}/{report.total} ({report.pass_rate:.1f}%) "
        f"| FAIL={report.failed} ERROR={report.errors} SKIP={report.skipped}\n"
        f"[dim]Markdown:[/dim] {md_path}\n"
        f"[dim]HTML    :[/dim] {html_path}\n"
        f"[dim]JSON    :[/dim] {json_path}"
    )

    if open_report and html_path.is_file():
        webbrowser.open(html_path.as_uri())

    if report.failed > 0 or report.errors > 0:
        raise typer.Exit(code=1)


@app.command()
def mcp(
    read_only: Annotated[bool, typer.Option("--read-only", help="Disable all mutating tools (push/run/kill/prefix reset/input).")] = False,
    allow_input: Annotated[bool, typer.Option("--allow-input/--no-input", help="Allow or disable screen touch/key injection via ddbg_input.")] = True,
    no_adb: Annotated[bool, typer.Option("--no-adb", help="Disable local ADB checks/forwarding/screenshot/logcat/input.")] = False,
    url: Annotated[Optional[str], typer.Option("--url", help="Override upstream device agent URL.")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Override upstream Bearer token.")] = None,
) -> None:
    """Start the MCP (Model Context Protocol) stdio server for AI Agent collaborative debugging."""
    from ddbg.mcp_server import run_mcp_stdio

    run_mcp_stdio(
        agent_url=url,
        token=token,
        no_adb=no_adb,
        read_only=read_only,
        allow_input=allow_input,
    )


@app.command()
def kill(
    run_id: Annotated[Optional[str], typer.Argument(help="Run ID to terminate (omit when using --all).")] = None,
    all_runs: Annotated[bool, typer.Option("--all", help="Terminate all currently active runs on the device.")] = False,
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Terminate an active remote run (or all active runs with --all) and clean up Wine/FEX."""
    if not all_runs and not run_id:
        err_console.print("[red]Provide a RUN_ID or pass --all.[/red]")
        raise typer.Exit(code=2)
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            if all_runs:
                res = client.kill_all_runs()
                killed = res.get("killed") or []
                console.print(f"[yellow]Killed {len(killed)} active run(s)[/yellow]: {', '.join(str(x) for x in killed) or 'none'}")
            else:
                assert run_id is not None
                res = client.kill_run(run_id)
                console.print(f"[yellow]Killed[/yellow] run {run_id} (status={res.get('status')}).")
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Kill failed:[/red] {exc}")
        raise typer.Exit(code=1)


@app.command()
def runs(
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """List recent runs recorded by the device agent."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            items = client.list_runs()
        table = Table(title="Device Runs")
        table.add_column("Run ID", style="cyan")
        table.add_column("Target")
        table.add_column("Status")
        table.add_column("Exit")
        table.add_column("Duration")
        for r in items:
            dur = f"{int(r.get('duration_ms') or 0) / 1000:.2f}s"
            table.add_row(
                str(r.get("run_id")),
                f"{r.get('app')}/{r.get('exe')}",
                str(r.get("status")),
                str(r.get("exit_code")),
                dur,
            )
        console.print(table)
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to list runs:[/red] {exc}")
        raise typer.Exit(code=1)


@apps_app.command("list")
def apps_list(
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """List uploaded apps on the device."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            items = client.list_apps()
        table = Table(title="Uploaded Apps")
        table.add_column("App", style="bold")
        table.add_column("Files", justify="right")
        table.add_column("Size", justify="right")
        for item in items:
            table.add_row(
                str(item["name"]),
                str(item["file_count"]),
                _format_bytes(int(item["total_bytes"])),
            )
        console.print(table)
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to list apps:[/red] {exc}")
        raise typer.Exit(code=1)


@apps_app.command("rm")
def apps_rm(
    name: Annotated[str, typer.Argument(help="App name to delete.")],
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Delete an uploaded app from the device workspace."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            client.delete_app(name)
        console.print(f"[green]Deleted app[/green] {name}")
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to delete app:[/red] {exc}")
        raise typer.Exit(code=1)


@prefix_app.command("list")
def prefix_list(
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """List Wine/Proton prefixes on the device."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            items = client.list_prefixes()
        table = Table(title="Wine Prefixes")
        table.add_column("Name", style="bold")
        table.add_column("Files", justify="right")
        table.add_column("Size", justify="right")
        table.add_column("Path")
        for item in items:
            table.add_row(
                str(item["name"]),
                str(item["file_count"]),
                _format_bytes(int(item["total_bytes"])),
                str(item["path"]),
            )
        console.print(table)
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to list prefixes:[/red] {exc}")
        raise typer.Exit(code=1)


@prefix_app.command("reset")
def prefix_reset(
    name: Annotated[str, typer.Argument(help="Prefix name to reset.")],
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Wipe and recreate an isolated Wine/Proton prefix."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            res = client.reset_prefix(name)
        console.print(f"[green]Reset prefix[/green] {name} ({res.get('path')})")
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to reset prefix:[/red] {exc}")
        raise typer.Exit(code=1)


@prefix_app.command("rm")
def prefix_rm(
    name: Annotated[str, typer.Argument(help="Prefix name to delete.")],
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Delete an isolated Wine/Proton prefix."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            client.delete_prefix(name)
        console.print(f"[green]Deleted prefix[/green] {name}")
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to delete prefix:[/red] {exc}")
        raise typer.Exit(code=1)


@profile_app.command("list")
def profile_list(
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """List saved Exe Launcher profiles on the DroidDeck device."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            items = client.list_profiles()
        table = Table(title="DroidDeck Launcher Profiles")
        table.add_column("ID", style="cyan")
        table.add_column("Name", style="bold")
        table.add_column("Target")
        table.add_column("Proton")
        table.add_column("Args")
        for item in items:
            tgt = str(item.get("exe_path") or f"{item.get('app')}/{item.get('exe')}")
            args_str = " ".join(str(a) for a in (item.get("args") or []))
            table.add_row(
                str(item.get("id")),
                str(item.get("name")),
                tgt,
                str(item.get("proton") or "default"),
                args_str or "-",
            )
        console.print(table)
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to list profiles:[/red] {exc}")
        raise typer.Exit(code=1)


@profile_app.command("save")
def profile_save(
    target: Annotated[str, typer.Argument(help="Target '<app>/<exe>' or device local absolute path '/path/to/app.exe'.")],
    name: Annotated[Optional[str], typer.Option("--name", "-n", help="Display name in DroidDeck Launcher.")] = None,
    profile_id: Annotated[Optional[str], typer.Option("--id", help="Explicit profile ID (optional).")] = None,
    proton: Annotated[Optional[str], typer.Option("--proton", "-p")] = None,
    prefix: Annotated[str, typer.Option("--prefix")] = "default",
    preset: Annotated[Optional[list[str]], typer.Option("--preset")] = None,
    env: Annotated[Optional[list[str]], typer.Option("--env", "-e")] = None,
    arg: Annotated[Optional[list[str]], typer.Option("--arg")] = None,
    mode: Annotated[str, typer.Option("--mode")] = "gui",
    verb: Annotated[str, typer.Option("--verb")] = "wine",
    wrap: Annotated[str, typer.Option("--wrap")] = "direct",
    wrap_arg: Annotated[Optional[list[str]], typer.Option("--wrap-arg")] = None,
    notes: Annotated[str, typer.Option("--notes")] = "",
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Save a verified launch configuration to the on-device DroidDeck Exe Launcher."""
    try:
        env_map = resolve_preset_env(preset or [], _parse_env_items(env or []))
    except ValueError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)

    payload: dict[str, object] = {
        "name": name or "",
        "args": arg or [],
        "proton": proton,
        "prefix": prefix,
        "mode": mode,
        "verb": verb,
        "wrap": wrap,
        "wrap_args": wrap_arg or [],
        "presets": preset or [],
        "env": env_map,
        "notes": notes,
    }
    if profile_id:
        payload["id"] = profile_id
    if target.startswith("/") or target.startswith("~"):
        payload["exe_path"] = target
    elif "/" in target.replace("\\", "/"):
        a, e = target.replace("\\", "/").lstrip("/").split("/", 1)
        payload["app"] = a
        payload["exe"] = e
    else:
        err_console.print("[red]Target must be '<app>/<exe>' or an absolute device path.[/red]")
        raise typer.Exit(code=2)

    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            saved = client.save_profile(payload)
        console.print(f"[green]Saved launcher profile[/green] [bold]{saved.get('name')}[/bold] (id={saved.get('id')})")
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to save profile:[/red] {exc}")
        raise typer.Exit(code=1)


@profile_app.command("launch")
def profile_launch(
    profile_id: Annotated[str, typer.Argument(help="Saved profile ID to launch.")],
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Launch a saved profile on the DroidDeck device."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            res = client.launch_profile(profile_id)
        console.print(f"[green]Launched profile[/green] {profile_id} (run_id={res.get('run_id')}, pid={res.get('pid')})")
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to launch profile:[/red] {exc}")
        raise typer.Exit(code=1)


@profile_app.command("rm")
def profile_rm(
    profile_id: Annotated[str, typer.Argument(help="Saved profile ID to delete.")],
    no_adb: Annotated[bool, typer.Option("--no-adb")] = False,
    url: Annotated[Optional[str], typer.Option("--url")] = None,
    token: Annotated[Optional[str], typer.Option("--token")] = None,
) -> None:
    """Delete a saved launcher profile from the DroidDeck device."""
    client, _cfg, _target_url = _build_client(url, token, no_adb=no_adb)
    try:
        with client:
            client.delete_profile(profile_id)
        console.print(f"[green]Deleted profile[/green] {profile_id}")
    except (AgentConnectionError, AgentAPIError) as exc:
        err_console.print(f"[red]Failed to delete profile:[/red] {exc}")
        raise typer.Exit(code=1)


@config_app.command("show")
def config_show() -> None:
    """Display active ddbg configuration."""
    cfg = DdbgConfig.load()
    table = Table(title=f"Config ({DEFAULT_CONFIG_PATH})")
    table.add_column("Key", style="bold")
    table.add_column("Value")
    table.add_row("agent_url", cfg.agent_url)
    table.add_row("token", "***set***" if cfg.token else "(none)")
    table.add_row("adb_path", cfg.adb_path or "(auto-detect)")
    table.add_row("scrcpy_path", cfg.scrcpy_path or "(auto-detect)")
    table.add_row("serial", cfg.serial or "(auto)")
    table.add_row("local_port", str(cfg.local_port))
    table.add_row("remote_port", str(cfg.remote_port))
    console.print(table)


@config_app.command("set")
def config_set(
    url: Annotated[Optional[str], typer.Option("--url", help="Default agent URL.")] = None,
    token: Annotated[Optional[str], typer.Option("--token", help="Bearer token (use empty string to clear).")] = None,
    adb: Annotated[Optional[str], typer.Option("--adb", help="Explicit adb executable path.")] = None,
    scrcpy: Annotated[Optional[str], typer.Option("--scrcpy", help="Explicit scrcpy executable path.")] = None,
    serial: Annotated[Optional[str], typer.Option("--serial", help="Default ADB device serial.")] = None,
) -> None:
    """Update saved ddbg configuration."""
    cfg = DdbgConfig.load()
    if url is not None:
        cfg.agent_url = url
    if token is not None:
        cfg.token = token or None
    if adb is not None:
        cfg.adb_path = adb or None
    if scrcpy is not None:
        cfg.scrcpy_path = scrcpy or None
    if serial is not None:
        cfg.serial = serial or None
    saved = cfg.save()
    console.print(f"[green]Saved configuration[/green] to {saved}")
