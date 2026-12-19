"""Batch automated regression runner and Markdown/HTML report generator (Phase 3.1)."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import glob
import html
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Literal, Sequence

import yaml

from ddbg.analyzer import analyze_logs
from ddbg.client import AgentAPIError, AgentClient, AgentConnectionError
from ddbg.presets import resolve_preset_env
from ddbg.sync import sanitize_app_name, sync_app

Strategy = Literal["exit_zero", "stay_alive"]
Outcome = Literal["pass", "fail", "error", "skipped"]

_ERROR_LINE_RE = re.compile(
    r"(?:err:|error:|fatal|traceback|unhandled exception|assertion failed|sigsegv|sigabrt|vk_error_|not found|failed to)",
    re.IGNORECASE,
)


@dataclass
class BatchCase:
    id: str
    name: str
    local_path: Path | None = None
    target: str | None = None
    app: str | None = None
    exe: str | None = None
    args: list[str] = field(default_factory=list)
    proton: str | None = None
    prefix: str = "default"
    mode: str = "gui"
    verb: str = "wine"
    wrap: str = "direct"
    wrap_args: list[str] = field(default_factory=list)
    presets: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = 15.0
    strategy: Strategy = "exit_zero"
    screenshot: bool = False
    clean_push: bool = False
    reset_prefix: bool = False
    expect_patterns: list[str] = field(default_factory=list)
    forbid_patterns: list[str] = field(default_factory=list)


@dataclass
class BatchSpec:
    name: str
    source: str
    cases: list[BatchCase]


@dataclass
class CaseResult:
    case_id: str
    name: str
    app: str
    exe: str
    strategy: Strategy
    mode: str
    verb: str
    proton: str | None
    prefix: str
    args: list[str]
    outcome: Outcome
    verdict_reason: str
    run_id: str | None = None
    agent_status: str = "not_started"
    exit_code: int | None = None
    duration_ms: int = 0
    uploaded_files: int = 0
    skipped_files: int = 0
    log_file: str | None = None
    screenshot_file: str | None = None
    screenshot_error: str | None = None
    diagnostics: list[dict[str, object]] = field(default_factory=list)
    log_tail: list[str] = field(default_factory=list)
    error_excerpt: list[str] = field(default_factory=list)
    total_log_lines: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "name": self.name,
            "app": self.app,
            "exe": self.exe,
            "strategy": self.strategy,
            "mode": self.mode,
            "verb": self.verb,
            "proton": self.proton,
            "prefix": self.prefix,
            "args": list(self.args),
            "outcome": self.outcome,
            "verdict_reason": self.verdict_reason,
            "run_id": self.run_id,
            "agent_status": self.agent_status,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "uploaded_files": self.uploaded_files,
            "skipped_files": self.skipped_files,
            "log_file": self.log_file,
            "screenshot_file": self.screenshot_file,
            "screenshot_error": self.screenshot_error,
            "diagnostics": list(self.diagnostics),
            "log_tail": list(self.log_tail),
            "error_excerpt": list(self.error_excerpt),
            "total_log_lines": self.total_log_lines,
        }


@dataclass
class BatchReport:
    suite_name: str
    source: str
    started_at: str
    finished_at: str
    total_duration_ms: int
    agent_url: str
    agent_info: dict[str, object]
    results: list[CaseResult]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.outcome == "pass")

    @property
    def failed(self) -> int:
        return sum(1 for r in self.results if r.outcome == "fail")

    @property
    def errors(self) -> int:
        return sum(1 for r in self.results if r.outcome == "error")

    @property
    def skipped(self) -> int:
        return sum(1 for r in self.results if r.outcome == "skipped")

    @property
    def pass_rate(self) -> float:
        executed = self.total - self.skipped
        if executed <= 0:
            return 0.0
        return (self.passed / executed) * 100.0

    def to_dict(self) -> dict[str, object]:
        return {
            "suite_name": self.suite_name,
            "source": self.source,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "total_duration_ms": self.total_duration_ms,
            "agent_url": self.agent_url,
            "agent_info": self.agent_info,
            "summary": {
                "total": self.total,
                "passed": self.passed,
                "failed": self.failed,
                "errors": self.errors,
                "skipped": self.skipped,
                "pass_rate": round(self.pass_rate, 2),
            },
            "results": [r.to_dict() for r in self.results],
        }


def _dedup_case_id(raw_id: str, seen: set[str]) -> str:
    base = sanitize_app_name(raw_id, fallback_prefix="case")
    candidate = base
    suffix = 2
    while candidate in seen:
        candidate = f"{base}_{suffix}"
        suffix += 1
    seen.add(candidate)
    return candidate


def _coerce_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    if isinstance(val, list):
        return [str(v) for v in val]
    raise ValueError(f"Expected list of strings, got {type(val).__name__}")


def _coerce_env_dict(val: Any) -> dict[str, str]:
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"Expected env mapping, got {type(val).__name__}")
    return {str(k): str(v) for k, v in val.items()}


def _validate_strategy(raw: str) -> Strategy:
    norm = raw.strip().lower()
    if norm not in ("exit_zero", "stay_alive"):
        raise ValueError(f"Invalid strategy {raw!r}; expected 'exit_zero' or 'stay_alive'")
    return norm  # type: ignore[return-value]


def _validate_mode(raw: str) -> str:
    norm = raw.strip().lower()
    if norm not in ("gui", "headless"):
        raise ValueError(f"Invalid mode {raw!r}; expected 'gui' or 'headless'")
    return norm


def _load_manifest_file(
    manifest_path: Path,
    *,
    cli_overrides: dict[str, Any] | None = None,
) -> BatchSpec:
    resolved = manifest_path.resolve()
    raw_text = resolved.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Manifest {manifest_path} must be a YAML/JSON mapping")

    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError(f"Manifest {manifest_path} must define a non-empty 'cases' list")

    defaults = data.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ValueError("Manifest 'defaults' must be a mapping")

    overrides = cli_overrides or {}
    suite_name = str(data.get("name") or resolved.stem)
    base_dir = resolved.parent

    seen_ids: set[str] = set()
    cases: list[BatchCase] = []

    for idx, entry in enumerate(raw_cases, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Case #{idx} must be a mapping")

        raw_path = entry.get("path")
        raw_target = entry.get("target")
        if not raw_path and not raw_target:
            raise ValueError(f"Case #{idx} must specify either 'path' (local file/dir) or 'target' (remote app/exe)")

        local_path: Path | None = None
        if raw_path:
            p = Path(str(raw_path)).expanduser()
            local_path = p if p.is_absolute() else (base_dir / p).resolve()

        target_str = str(raw_target).replace("\\", "/").lstrip("/") if raw_target else None
        if target_str and "/" not in target_str:
            raise ValueError(f"Case #{idx} target {target_str!r} must be '<app>/<rel_exe>'")

        fallback_name = (
            str(entry.get("name"))
            if entry.get("name")
            else (local_path.stem if local_path else Path(target_str or f"case_{idx}").stem)
        )
        raw_id = str(entry.get("id") or fallback_name or f"case_{idx}")
        case_id = _dedup_case_id(raw_id, seen_ids)

        strategy = _validate_strategy(
            str(overrides.get("strategy") or entry.get("strategy") or defaults.get("strategy") or "exit_zero")
        )
        mode = _validate_mode(
            str(overrides.get("mode") or entry.get("mode") or defaults.get("mode") or "gui")
        )
        verb = str(overrides.get("verb") or entry.get("verb") or defaults.get("verb") or "wine")
        wrap = str(overrides.get("wrap") or entry.get("wrap") or defaults.get("wrap") or "direct").strip().lower()
        if wrap not in ("direct", "gamescope", "steam-runtime"):
            raise ValueError(f"Case {case_id!r} invalid wrap {wrap!r}; expected direct, gamescope, or steam-runtime")
        wrap_args = _coerce_str_list(defaults.get("wrap_args")) + _coerce_str_list(entry.get("wrap_args"))
        proton = overrides.get("proton") or entry.get("proton") or defaults.get("proton")
        if proton is not None:
            proton = str(proton)

        raw_prefix = str(overrides.get("prefix") or entry.get("prefix") or defaults.get("prefix") or "default")
        prefix = raw_prefix.replace("{id}", case_id)

        timeout_val = overrides.get("timeout")
        if timeout_val is None:
            timeout_val = entry.get("timeout", defaults.get("timeout", 15.0))
        timeout = float(timeout_val)
        if timeout <= 0:
            raise ValueError(f"Case {case_id!r} timeout must be > 0")

        presets = _coerce_str_list(defaults.get("presets")) + _coerce_str_list(entry.get("presets"))
        if overrides.get("presets"):
            presets.extend(_coerce_str_list(overrides.get("presets")))
        # Deduplicate while preserving order
        presets = list(dict.fromkeys(presets))

        env = _coerce_env_dict(defaults.get("env"))
        env.update(_coerce_env_dict(entry.get("env")))
        if overrides.get("env"):
            env.update(_coerce_env_dict(overrides.get("env")))

        default_shot = strategy == "stay_alive"
        if overrides.get("no_screenshot"):
            screenshot = False
        elif "screenshot" in entry:
            screenshot = bool(entry["screenshot"])
        elif "screenshot" in defaults:
            screenshot = bool(defaults["screenshot"])
        elif "capture_before_kill" in entry:
            screenshot = bool(entry["capture_before_kill"])
        elif "capture_before_kill" in defaults:
            screenshot = bool(defaults["capture_before_kill"])
        else:
            screenshot = default_shot

        clean_push = bool(entry.get("clean_push", defaults.get("clean_push", False)))
        reset_prefix = bool(entry.get("reset_prefix", defaults.get("reset_prefix", False)))
        args = _coerce_str_list(defaults.get("args")) + _coerce_str_list(entry.get("args"))

        expect_patterns = _coerce_str_list(defaults.get("expect_patterns")) + _coerce_str_list(
            entry.get("expect_patterns", entry.get("expect_stdout"))
        )
        forbid_patterns = _coerce_str_list(defaults.get("forbid_patterns")) + _coerce_str_list(
            entry.get("forbid_patterns")
        )

        cases.append(
            BatchCase(
                id=case_id,
                name=str(entry.get("name") or case_id),
                local_path=local_path,
                target=target_str,
                app=str(entry["app"]) if entry.get("app") else None,
                exe=str(entry["exe"]).replace("\\", "/").lstrip("/") if entry.get("exe") else None,
                args=args,
                proton=proton,
                prefix=prefix,
                mode=mode,
                verb=verb,
                wrap=wrap,
                wrap_args=wrap_args,
                presets=presets,
                env=env,
                timeout=timeout,
                strategy=strategy,
                screenshot=screenshot,
                clean_push=clean_push,
                reset_prefix=reset_prefix,
                expect_patterns=expect_patterns,
                forbid_patterns=forbid_patterns,
            )
        )

    return BatchSpec(name=suite_name, source=str(resolved), cases=cases)


def _expand_cli_targets(targets: Sequence[str]) -> list[Path]:
    matched: list[Path] = []
    seen: set[Path] = set()

    for raw in targets:
        if glob.has_magic(raw):
            hits = sorted(Path(p) for p in glob.glob(raw, recursive=True))
            for h in hits:
                if h.is_file():
                    rp = h.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        matched.append(rp)
        else:
            p = Path(raw).expanduser()
            if p.is_dir():
                for child in sorted(p.rglob("*.exe")):
                    if child.is_file():
                        rp = child.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            matched.append(rp)
            elif p.is_file():
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    matched.append(rp)
            else:
                raise FileNotFoundError(f"Batch target not found: {raw}")

    return matched


def load_batch_spec(
    targets: Sequence[str],
    *,
    suite_name: str | None = None,
    strategy: str | None = None,
    timeout: float | None = None,
    mode: str | None = None,
    verb: str | None = None,
    wrap: str | None = None,
    proton: str | None = None,
    prefix: str | None = None,
    presets: Sequence[str] | None = None,
    env: dict[str, str] | None = None,
    no_screenshot: bool = False,
    only: Sequence[str] | None = None,
) -> BatchSpec:
    """Load a batch suite from a YAML/JSON manifest or one or more .exe paths/globs/dirs."""
    if not targets:
        raise ValueError("Provide a YAML/JSON manifest file or at least one .exe path/glob/directory")

    overrides: dict[str, Any] = {}
    if strategy is not None:
        overrides["strategy"] = strategy
    if timeout is not None:
        overrides["timeout"] = timeout
    if mode is not None:
        overrides["mode"] = mode
    if verb is not None:
        overrides["verb"] = verb
    if wrap is not None:
        overrides["wrap"] = wrap
    if proton is not None:
        overrides["proton"] = proton
    if prefix is not None:
        overrides["prefix"] = prefix
    if presets:
        overrides["presets"] = list(presets)
    if env:
        overrides["env"] = dict(env)
    if no_screenshot:
        overrides["no_screenshot"] = True

    first_path = Path(targets[0]).expanduser()
    if len(targets) == 1 and first_path.is_file() and first_path.suffix.lower() in (".yaml", ".yml", ".json"):
        spec = _load_manifest_file(first_path, cli_overrides=overrides)
        if suite_name:
            spec.name = suite_name
    else:
        exe_paths = _expand_cli_targets(targets)
        if not exe_paths:
            raise FileNotFoundError(f"No matching .exe files found for: {', '.join(targets)}")
        resolved_strategy = _validate_strategy(strategy or "exit_zero")
        resolved_mode = _validate_mode(mode or "gui")
        resolved_timeout = float(timeout if timeout is not None else 15.0)
        if resolved_timeout <= 0:
            raise ValueError("timeout must be > 0")
        resolved_verb = verb or "wine"
        resolved_wrap = (wrap or "direct").strip().lower()
        if resolved_wrap not in ("direct", "gamescope", "steam-runtime"):
            raise ValueError(f"Invalid wrap {resolved_wrap!r}; expected direct, gamescope, or steam-runtime")
        resolved_prefix = prefix or "default"
        resolved_presets = list(dict.fromkeys(presets or []))
        resolved_env = dict(env or {})

        seen_ids: set[str] = set()
        cases: list[BatchCase] = []
        for p in exe_paths:
            case_id = _dedup_case_id(p.stem, seen_ids)
            cases.append(
                BatchCase(
                    id=case_id,
                    name=p.name,
                    local_path=p,
                    app=sanitize_app_name(f"batch_{case_id}"),
                    exe=p.name,
                    proton=proton,
                    prefix=resolved_prefix.replace("{id}", case_id),
                    mode=resolved_mode,
                    verb=resolved_verb,
                    wrap=resolved_wrap,
                    presets=list(resolved_presets),
                    env=dict(resolved_env),
                    timeout=resolved_timeout,
                    strategy=resolved_strategy,
                    screenshot=(resolved_strategy == "stay_alive") and not no_screenshot,
                )
            )
        spec = BatchSpec(
            name=suite_name or f"Batch ({len(cases)} executables)",
            source=", ".join(targets),
            cases=cases,
        )

    if only:
        wanted: set[str] = set()
        for item in only:
            for part in item.split(","):
                tok = part.strip()
                if tok:
                    wanted.add(tok)
        if wanted:
            spec.cases = [c for c in spec.cases if c.id in wanted or c.name in wanted]
            if not spec.cases:
                raise ValueError(f"No batch cases matched --only filter: {sorted(wanted)}")

    return spec


def _resolve_case_target(case: BatchCase) -> tuple[str, str, Path | None]:
    """Return (app_name, exe_rel_path, local_upload_path_or_none)."""
    if case.local_path is None:
        assert case.target is not None
        app_name, exe_rel = case.target.split("/", 1)
        return app_name, exe_rel, None

    p = case.local_path
    if not p.exists():
        raise FileNotFoundError(f"Local path does not exist: {p}")

    app_name = case.app or sanitize_app_name(f"batch_{case.id}")
    if p.is_file():
        exe_rel = case.exe or p.name
        return app_name, exe_rel, p

    # Directory target
    if case.exe:
        exe_candidate = p / case.exe
        if not exe_candidate.is_file():
            raise FileNotFoundError(f"Configured exe {case.exe!r} not found inside {p}")
        return app_name, case.exe, p

    exes = sorted(child.relative_to(p).as_posix() for child in p.rglob("*.exe") if child.is_file())
    if len(exes) == 1:
        return app_name, exes[0], p
    if not exes:
        raise FileNotFoundError(f"No .exe file found inside directory {p}")
    raise ValueError(
        f"Multiple .exe files found inside {p} ({', '.join(exes[:5])}); set 'exe' explicitly in manifest"
    )


def _check_log_patterns(
    lines: Sequence[str],
    expect_patterns: Sequence[str],
    forbid_patterns: Sequence[str],
) -> tuple[bool, str | None]:
    joined = "\n".join(lines)
    for pat in expect_patterns:
        if not re.search(pat, joined, re.MULTILINE):
            return False, f"Expected log pattern not matched: {pat!r}"
    for pat in forbid_patterns:
        if re.search(pat, joined, re.MULTILINE):
            return False, f"Forbidden log pattern matched: {pat!r}"
    return True, None


def _extract_error_excerpt(lines: Sequence[str], limit: int = 25) -> list[str]:
    """Extract key error lines while deduplicating noisy repeated lines with occurrence counts."""
    entries: list[tuple[int, str, int]] = []  # (first_line_no, text, count)
    index_by_text: dict[str, int] = {}

    for idx, line in enumerate(lines, start=1):
        if not _ERROR_LINE_RE.search(line):
            continue
        key = line.strip()
        existing = index_by_text.get(key)
        if existing is not None:
            first_no, text, cnt = entries[existing]
            entries[existing] = (first_no, text, cnt + 1)
        elif len(entries) < limit:
            index_by_text[key] = len(entries)
            entries.append((idx, line, 1))

    result: list[str] = []
    for first_no, text, cnt in entries:
        suffix = f"  [repeated ×{cnt}]" if cnt > 1 else ""
        result.append(f"L{first_no}: {text}{suffix}")
    return result


def _run_single_case(
    client: AgentClient,
    case: BatchCase,
    logs_dir: Path,
    screenshots_dir: Path,
    screenshot_fn: Callable[[], bytes] | None = None,
) -> CaseResult:
    started = time.monotonic()
    app_name = case.app or (case.target.split("/", 1)[0] if case.target else sanitize_app_name(case.id))
    exe_rel = case.exe or (case.target.split("/", 1)[1] if case.target else "")

    try:
        app_name, exe_rel, upload_path = _resolve_case_target(case)
        env_map = resolve_preset_env(case.presets, case.env)

        uploaded_files = 0
        skipped_files = 0
        if upload_path is not None:
            sync_res = sync_app(client, app_name, upload_path, clean=case.clean_push)
            uploaded_files = sync_res.uploaded_files
            skipped_files = sync_res.skipped_files

        if case.reset_prefix:
            client.reset_prefix(case.prefix)

        captured_lines: list[str] = []
        raw_log_lines: list[str] = []
        run_id: str | None = None
        actual_proton: str | None = case.proton
        agent_status = "running"
        exit_code: int | None = None
        duration_ms = 0
        screenshot_rel: str | None = None
        screenshot_error: str | None = None

        if case.strategy == "exit_zero":
            meta = client.start_run(
                app=app_name,
                exe=exe_rel,
                args=case.args,
                proton=case.proton,
                prefix=case.prefix,
                mode=case.mode,
                verb=case.verb,
                wrap=case.wrap,
                wrap_args=case.wrap_args,
                env=env_map,
                timeout=case.timeout,
            )
            run_id = str(meta["run_id"])
            actual_proton = str(meta.get("proton") or case.proton or "") or None

            for ev in client.stream_run(run_id):
                if ev.event in ("stdout", "stderr", "proton_log"):
                    line = str(ev.data.get("line", ""))
                    captured_lines.append(line)
                    raw_log_lines.append(f"[{ev.event}] {line}")
                elif ev.event == "system":
                    msg = str(ev.data.get("message", ""))
                    raw_log_lines.append(f"[system] {msg}")
                elif ev.event == "exit":
                    agent_status = str(ev.data.get("status", "exited"))
                    raw_code = ev.data.get("exit_code")
                    exit_code = int(raw_code) if raw_code is not None else None
                    duration_ms = int(ev.data.get("duration_ms") or 0)
                    break

            if duration_ms <= 0:
                duration_ms = int((time.monotonic() - started) * 1000)

            if agent_status == "timed_out":
                outcome: Outcome = "fail"
                verdict_reason = f"Timed out after {case.timeout:.1f}s (expected exit code 0)"
            elif agent_status == "exited" and exit_code == 0:
                ok_pat, pat_err = _check_log_patterns(captured_lines, case.expect_patterns, case.forbid_patterns)
                if ok_pat:
                    outcome = "pass"
                    verdict_reason = f"Exited cleanly with code 0 in {duration_ms / 1000:.2f}s"
                else:
                    outcome = "fail"
                    verdict_reason = pat_err or "Log assertion failed"
            else:
                outcome = "fail"
                verdict_reason = f"Unexpected exit (status={agent_status}, exit_code={exit_code})"

            diag_status = agent_status
            diag_exit_code = exit_code

        else:
            # stay_alive strategy: keep process running for `case.timeout`, capture screenshot, then kill cleanly.
            agent_guard_timeout = max(case.timeout + 15.0, case.timeout * 1.5)
            meta = client.start_run(
                app=app_name,
                exe=exe_rel,
                args=case.args,
                proton=case.proton,
                prefix=case.prefix,
                mode=case.mode,
                verb=case.verb,
                wrap=case.wrap,
                wrap_args=case.wrap_args,
                env=env_map,
                timeout=agent_guard_timeout,
            )
            run_id = str(meta["run_id"])
            actual_proton = str(meta.get("proton") or case.proton or "") or None

            lines_lock = threading.Lock()
            exit_event = threading.Event()
            stream_state: dict[str, Any] = {
                "status": "running",
                "exit_code": None,
                "duration_ms": 0,
                "error": None,
            }

            def _consume_stream() -> None:
                try:
                    for ev in client.stream_run(run_id):  # type: ignore[arg-type]
                        if ev.event in ("stdout", "stderr", "proton_log"):
                            line = str(ev.data.get("line", ""))
                            with lines_lock:
                                captured_lines.append(line)
                                raw_log_lines.append(f"[{ev.event}] {line}")
                        elif ev.event == "system":
                            msg = str(ev.data.get("message", ""))
                            with lines_lock:
                                raw_log_lines.append(f"[system] {msg}")
                        elif ev.event == "exit":
                            stream_state["status"] = str(ev.data.get("status", "exited"))
                            raw_code = ev.data.get("exit_code")
                            stream_state["exit_code"] = int(raw_code) if raw_code is not None else None
                            stream_state["duration_ms"] = int(ev.data.get("duration_ms") or 0)
                            break
                except Exception as exc:
                    stream_state["error"] = str(exc)
                finally:
                    exit_event.set()

            reader = threading.Thread(target=_consume_stream, daemon=True)
            reader.start()

            exited_early = exit_event.wait(timeout=case.timeout)
            survived = not exited_early

            if survived:
                if case.screenshot and screenshot_fn is not None:
                    try:
                        png_bytes = screenshot_fn()
                        shot_name = f"{case.id}.png"
                        (screenshots_dir / shot_name).write_bytes(png_bytes)
                        screenshot_rel = f"screenshots/{shot_name}"
                    except Exception as exc:
                        screenshot_error = str(exc)
                elif case.screenshot and screenshot_fn is None:
                    screenshot_error = "ADB screenshot unavailable (--no-adb or no ready device)"

                try:
                    client.kill_run(run_id)
                except Exception as exc:
                    with lines_lock:
                        raw_log_lines.append(f"[system] batch kill_run warning: {exc}")
                exit_event.wait(timeout=8.0)

            reader.join(timeout=2.0)

            agent_status = str(stream_state["status"])
            exit_code = stream_state["exit_code"]
            duration_ms = int(stream_state["duration_ms"] or 0)
            if duration_ms <= 0:
                duration_ms = int((time.monotonic() - started) * 1000)

            with lines_lock:
                final_lines = list(captured_lines)

            if survived:
                ok_pat, pat_err = _check_log_patterns(final_lines, case.expect_patterns, case.forbid_patterns)
                if ok_pat:
                    outcome = "pass"
                    shot_note = " + screenshot captured" if screenshot_rel else ""
                    verdict_reason = f"Stayed alive for {case.timeout:.1f}s{shot_note}, then killed cleanly"
                else:
                    outcome = "fail"
                    verdict_reason = pat_err or "Log assertion failed"
                diag_status = "killed"
                diag_exit_code = None
            else:
                outcome = "fail"
                if stream_state["error"]:
                    verdict_reason = f"Stream ended early: {stream_state['error']}"
                else:
                    verdict_reason = (
                        f"Exited early after {duration_ms / 1000:.2f}s "
                        f"(expected >= {case.timeout:.1f}s; status={agent_status}, exit_code={exit_code})"
                    )
                diag_status = agent_status
                diag_exit_code = exit_code

        # Persist full log
        log_name = f"{case.id}.log"
        (logs_dir / log_name).write_text("\n".join(raw_log_lines) + ("\n" if raw_log_lines else ""), encoding="utf-8")

        diagnostics = [
            d.to_dict()
            for d in analyze_logs(captured_lines, exit_code=diag_exit_code, status=diag_status)
        ]

        return CaseResult(
            case_id=case.id,
            name=case.name,
            app=app_name,
            exe=exe_rel,
            strategy=case.strategy,
            mode=case.mode,
            verb=case.verb,
            proton=actual_proton,
            prefix=case.prefix,
            args=list(case.args),
            outcome=outcome,
            verdict_reason=verdict_reason,
            run_id=run_id,
            agent_status=agent_status,
            exit_code=exit_code,
            duration_ms=duration_ms,
            uploaded_files=uploaded_files,
            skipped_files=skipped_files,
            log_file=f"logs/{log_name}",
            screenshot_file=screenshot_rel,
            screenshot_error=screenshot_error,
            diagnostics=diagnostics,
            log_tail=captured_lines[-40:],
            error_excerpt=_extract_error_excerpt(captured_lines),
            total_log_lines=len(captured_lines),
        )

    except (FileNotFoundError, ValueError, AgentConnectionError, AgentAPIError, OSError) as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        return CaseResult(
            case_id=case.id,
            name=case.name,
            app=app_name,
            exe=exe_rel,
            strategy=case.strategy,
            mode=case.mode,
            verb=case.verb,
            proton=case.proton,
            prefix=case.prefix,
            args=list(case.args),
            outcome="error",
            verdict_reason=str(exc),
            agent_status="error",
            duration_ms=duration_ms,
        )


def run_batch_suite(
    client: AgentClient,
    spec: BatchSpec,
    output_dir: Path,
    *,
    screenshot_fn: Callable[[], bytes] | None = None,
    fail_fast: bool = False,
    on_case_start: Callable[[int, int, BatchCase], None] | None = None,
    on_case_done: Callable[[int, int, CaseResult], None] | None = None,
) -> BatchReport:
    """Execute all cases sequentially, persist logs/screenshots, and write MD/HTML/JSON reports."""
    output_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = output_dir / "logs"
    screenshots_dir = output_dir / "screenshots"
    logs_dir.mkdir(parents=True, exist_ok=True)
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    started_dt = datetime.now(timezone.utc)
    started_mono = time.monotonic()

    try:
        agent_info = client.info()
    except Exception as exc:
        agent_info = {"error": str(exc)}

    results: list[CaseResult] = []
    total = len(spec.cases)
    aborted = False

    for idx, case in enumerate(spec.cases, start=1):
        if aborted:
            skipped_res = CaseResult(
                case_id=case.id,
                name=case.name,
                app=case.app or "",
                exe=case.exe or "",
                strategy=case.strategy,
                mode=case.mode,
                verb=case.verb,
                proton=case.proton,
                prefix=case.prefix,
                args=list(case.args),
                outcome="skipped",
                verdict_reason="Skipped due to --fail-fast",
                agent_status="skipped",
            )
            results.append(skipped_res)
            if on_case_done:
                on_case_done(idx, total, skipped_res)
            continue

        if on_case_start:
            on_case_start(idx, total, case)

        res = _run_single_case(
            client,
            case,
            logs_dir=logs_dir,
            screenshots_dir=screenshots_dir,
            screenshot_fn=screenshot_fn,
        )
        results.append(res)
        if on_case_done:
            on_case_done(idx, total, res)

        if fail_fast and res.outcome in ("fail", "error"):
            aborted = True

    finished_dt = datetime.now(timezone.utc)
    total_duration_ms = int((time.monotonic() - started_mono) * 1000)

    report = BatchReport(
        suite_name=spec.name,
        source=spec.source,
        started_at=started_dt.isoformat(),
        finished_at=finished_dt.isoformat(),
        total_duration_ms=total_duration_ms,
        agent_url=client.base_url,
        agent_info=agent_info,
        results=results,
    )

    write_reports(report, output_dir)
    return report


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown_report(report: BatchReport) -> str:
    lines: list[str] = []
    lines.append(f"# DroidDeck Batch Regression Report: {report.suite_name}")
    lines.append("")
    lines.append(f"- **Generated (UTC)**: `{report.finished_at}`")
    lines.append(f"- **Source**: `{report.source}`")
    lines.append(f"- **Agent**: `{report.agent_url}`")

    arch = report.agent_info.get("arch")
    mode = "MOCK" if report.agent_info.get("mock") else "DEVICE"
    protons = report.agent_info.get("protons") or []
    proton_names = [str(p.get("name", "")) for p in protons if isinstance(p, dict)]
    if arch:
        lines.append(f"- **Device Environment**: `{mode}` / `{arch}` / Protons: {', '.join(proton_names) or 'none'}")
    lines.append(
        f"- **Summary**: **{report.passed}/{report.total}** passed "
        f"({report.pass_rate:.1f}%) — "
        f"PASS: `{report.passed}`, FAIL: `{report.failed}`, ERROR: `{report.errors}`, SKIPPED: `{report.skipped}` "
        f"in `{report.total_duration_ms / 1000:.2f}s`"
    )
    lines.append("")
    lines.append("## Overview")
    lines.append("")
    lines.append("| Case | Strategy | Outcome | Duration | Exit | Diagnostics | Screenshot |")
    lines.append("| :--- | :--- | :--- | ---: | ---: | :--- | :--- |")

    badge_map = {
        "pass": "PASS",
        "fail": "FAIL",
        "error": "ERROR",
        "skipped": "SKIP",
    }
    for r in report.results:
        diag_titles = [
            str(d.get("title", ""))
            for d in r.diagnostics
            if d.get("severity") in ("error", "warning")
        ]
        diag_cell = ", ".join(diag_titles[:2]) if diag_titles else "-"
        shot_cell = f"[PNG]({r.screenshot_file})" if r.screenshot_file else "-"
        exit_cell = "-" if r.exit_code is None else str(r.exit_code)
        lines.append(
            f"| `{_md_escape(r.case_id)}` ({_md_escape(r.name)}) "
            f"| `{r.strategy}` "
            f"| **{badge_map[r.outcome]}** "
            f"| {r.duration_ms / 1000:.2f}s "
            f"| {exit_cell} "
            f"| {_md_escape(diag_cell)} "
            f"| {shot_cell} |"
        )

    lines.append("")
    lines.append("## Case Details")
    lines.append("")

    for r in report.results:
        lines.append(f"### [{badge_map[r.outcome]}] {r.name} (`{r.case_id}`)")
        lines.append("")
        lines.append(f"- **Target**: `{r.app}/{r.exe}`")
        lines.append(
            f"- **Config**: strategy=`{r.strategy}`, mode=`{r.mode}`, verb=`{r.verb}`, "
            f"prefix=`{r.prefix}`, proton=`{r.proton or 'default'}`"
        )
        if r.args:
            lines.append(f"- **Args**: `{' '.join(r.args)}`")
        lines.append(f"- **Verdict**: {r.verdict_reason}")
        lines.append(
            f"- **Execution**: run_id=`{r.run_id or '-'}`, status=`{r.agent_status}`, "
            f"exit_code=`{r.exit_code}`, duration=`{r.duration_ms / 1000:.2f}s`, "
            f"log_lines=`{r.total_log_lines}`"
        )
        if r.log_file:
            lines.append(f"- **Full Log**: [{r.log_file}]({r.log_file})")
        if r.screenshot_error:
            lines.append(f"- **Screenshot Note**: {r.screenshot_error}")
        lines.append("")

        if r.screenshot_file:
            lines.append(f"![{r.case_id} screenshot]({r.screenshot_file})")
            lines.append("")

        visible_diags = [d for d in r.diagnostics if d.get("severity") != "info"]
        if visible_diags:
            lines.append("**Diagnostics:**")
            lines.append("")
            for d in visible_diags:
                sev = str(d.get("severity", "info")).upper()
                lines.append(f"- **[{sev}] {d.get('title', '')}** — {d.get('summary', '')}")
                for sug in d.get("suggestions") or []:
                    lines.append(f"  - {sug}")
            lines.append("")

        snippet = r.error_excerpt or r.log_tail[-20:]
        if snippet:
            label = "Error Excerpt" if r.error_excerpt else "Log Tail"
            lines.append(f"<details><summary>{label} ({len(snippet)} lines)</summary>")
            lines.append("")
            lines.append("```text")
            lines.extend(snippet)
            lines.append("```")
            lines.append("</details>")
            lines.append("")

    return "\n".join(lines)


def _inline_image_data_uri(output_dir: Path, rel_path: str | None) -> str | None:
    if not rel_path:
        return None
    full = output_dir / rel_path
    if not full.is_file():
        return None
    b64 = base64.b64encode(full.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def render_html_report(report: BatchReport, output_dir: Path) -> str:
    """Render a self-contained single-file HTML report with embedded screenshots and interactive filtering."""
    esc = html.escape
    protons = report.agent_info.get("protons") or []
    proton_names = ", ".join(str(p.get("name", "")) for p in protons if isinstance(p, dict)) or "N/A"
    arch = str(report.agent_info.get("arch") or "unknown")
    env_mode = "MOCK" if report.agent_info.get("mock") else "DEVICE"

    cards_html: list[str] = []
    for r in report.results:
        data_uri = _inline_image_data_uri(output_dir, r.screenshot_file)
        diag_blocks: list[str] = []
        for d in r.diagnostics:
            sev = str(d.get("severity", "info"))
            if sev == "info":
                continue
            sugs = "".join(f"<li>{esc(str(s))}</li>" for s in (d.get("suggestions") or []))
            diag_blocks.append(
                f"""
                <div class="diag diag-{esc(sev)}">
                  <div class="diag-title"><span class="pill pill-{esc(sev)}">{esc(sev.upper())}</span> {esc(str(d.get('title', '')))}</div>
                  <div class="diag-summary">{esc(str(d.get('summary', '')))}</div>
                  {f'<ul class="diag-sugs">{sugs}</ul>' if sugs else ''}
                </div>
                """
            )

        shot_html = ""
        if data_uri:
            shot_html = (
                f'<div class="shot-wrap">'
                f'<img class="shot-thumb" src="{data_uri}" alt="{esc(r.case_id)}" '
                f'data-caption="{esc(r.name)}" onclick="openLightbox(this.src, this.dataset.caption)" />'
                f'<div class="shot-caption">点击放大截图</div>'
                f"</div>"
            )
        elif r.screenshot_error:
            shot_html = f'<div class="shot-note">截图未捕获：{esc(r.screenshot_error)}</div>'

        excerpt_lines = r.error_excerpt or r.log_tail[-25:]
        excerpt_label = "错误片段" if r.error_excerpt else "尾部日志"
        log_html = ""
        if excerpt_lines:
            rendered_lines: list[str] = []
            for ln in excerpt_lines:
                cls = "log-line"
                low = ln.lower()
                if "err:" in low or "fatal" in low or "traceback" in low or "failed" in low:
                    cls += " log-err"
                elif "warn:" in low:
                    cls += " log-warn"
                rendered_lines.append(f'<div class="{cls}">{esc(ln)}</div>')
            log_html = (
                f'<details class="log-box">'
                f"<summary>{excerpt_label} ({len(excerpt_lines)} 行 / 总计 {r.total_log_lines} 行)</summary>"
                f'<div class="log-pre">{"".join(rendered_lines)}</div>'
                f"</details>"
            )

        search_blob = f"{r.case_id} {r.name} {r.app}/{r.exe} {r.verdict_reason} {r.strategy}".lower()
        args_pill = f'<span class="meta-tag">args: {esc(" ".join(r.args))}</span>' if r.args else ""
        exit_str = "-" if r.exit_code is None else str(r.exit_code)
        cards_html.append(
            f"""
            <article class="case-card outcome-{esc(r.outcome)}" data-outcome="{esc(r.outcome)}" data-search="{esc(search_blob)}">
              <div class="case-head">
                <div class="case-title-row">
                  <span class="badge badge-{esc(r.outcome)}">{esc(r.outcome.upper())}</span>
                  <h3>{esc(r.name)}</h3>
                  <code class="case-id">{esc(r.case_id)}</code>
                </div>
                <div class="case-metrics">
                  <span>{r.duration_ms / 1000:.2f}s</span>
                  <span>exit: {esc(exit_str)}</span>
                  <span>{esc(r.strategy)}</span>
                </div>
              </div>
              <div class="case-verdict">{esc(r.verdict_reason)}</div>
              <div class="meta-row">
                <span class="meta-tag">target: {esc(r.app)}/{esc(r.exe)}</span>
                <span class="meta-tag">mode: {esc(r.mode)}</span>
                <span class="meta-tag">verb: {esc(r.verb)}</span>
                <span class="meta-tag">prefix: {esc(r.prefix)}</span>
                <span class="meta-tag">proton: {esc(r.proton or 'default')}</span>
                {args_pill}
              </div>
              <div class="case-body">
                <div class="case-main">
                  {"".join(diag_blocks) if diag_blocks else '<div class="no-diag">无错误或警告级诊断归因</div>'}
                  {log_html}
                </div>
                {shot_html}
              </div>
            </article>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>DroidDeck Batch Report — {esc(report.suite_name)}</title>
<style>
  :root {{
    --bg: #0f1218;
    --panel: #171c26;
    --panel-alt: #1e2533;
    --border: #2a3345;
    --text: #e6edf7;
    --muted: #93a3bc;
    --pass: #22c55e;
    --fail: #ef4444;
    --error: #f97316;
    --skip: #64748b;
    --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }}
  .container {{ max-width: 1220px; margin: 0 auto; padding: 24px 20px 60px; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-end; gap: 12px; margin-bottom: 20px; border-bottom: 1px solid var(--border); padding-bottom: 16px; }}
  h1 {{ margin: 0; font-size: 22px; }}
  .subtitle {{ color: var(--muted); font-size: 13px; margin-top: 4px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .kpi {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }}
  .kpi-label {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }}
  .kpi-val {{ font-size: 26px; font-weight: 700; margin-top: 4px; }}
  .kpi-pass .kpi-val {{ color: var(--pass); }}
  .kpi-fail .kpi-val {{ color: var(--fail); }}
  .kpi-error .kpi-val {{ color: var(--error); }}
  .kpi-rate .kpi-val {{ color: var(--accent); }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 18px; }}
  .filter-btn {{ background: var(--panel); border: 1px solid var(--border); color: var(--text); padding: 7px 14px; border-radius: 8px; cursor: pointer; font-size: 13px; }}
  .filter-btn.active {{ background: var(--accent); color: #08101a; border-color: var(--accent); font-weight: 600; }}
  .search-input {{ flex: 1; min-width: 220px; background: var(--panel); border: 1px solid var(--border); color: var(--text); padding: 8px 12px; border-radius: 8px; font-size: 13px; }}
  .case-card {{ background: var(--panel); border: 1px solid var(--border); border-left: 4px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 14px; }}
  .case-card.outcome-pass {{ border-left-color: var(--pass); }}
  .case-card.outcome-fail {{ border-left-color: var(--fail); }}
  .case-card.outcome-error {{ border-left-color: var(--error); }}
  .case-card.outcome-skipped {{ border-left-color: var(--skip); opacity: 0.78; }}
  .case-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }}
  .case-title-row {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }}
  .case-title-row h3 {{ margin: 0; font-size: 16px; }}
  .case-id {{ background: var(--panel-alt); color: var(--muted); padding: 2px 7px; border-radius: 5px; font-size: 12px; }}
  .case-metrics {{ display: flex; gap: 12px; color: var(--muted); font-size: 12px; font-family: ui-monospace, Consolas, monospace; }}
  .badge {{ font-size: 11px; font-weight: 700; padding: 3px 8px; border-radius: 999px; letter-spacing: 0.04em; }}
  .badge-pass {{ background: rgba(34,197,94,0.18); color: var(--pass); }}
  .badge-fail {{ background: rgba(239,68,68,0.18); color: var(--fail); }}
  .badge-error {{ background: rgba(249,115,22,0.18); color: var(--error); }}
  .badge-skipped {{ background: rgba(100,116,139,0.22); color: #cbd5e1; }}
  .case-verdict {{ margin: 10px 0 8px; font-size: 14px; color: #dbe7f8; }}
  .meta-row {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }}
  .meta-tag {{ background: var(--panel-alt); border: 1px solid var(--border); color: var(--muted); font-size: 11px; padding: 2px 8px; border-radius: 6px; font-family: ui-monospace, Consolas, monospace; }}
  .case-body {{ display: flex; flex-wrap: wrap; gap: 16px; align-items: flex-start; }}
  .case-main {{ flex: 1; min-width: 280px; }}
  .shot-wrap {{ width: 260px; flex-shrink: 0; }}
  .shot-thumb {{ width: 100%; border-radius: 8px; border: 1px solid var(--border); cursor: zoom-in; display: block; background: #000; }}
  .shot-caption {{ font-size: 11px; color: var(--muted); text-align: center; margin-top: 4px; }}
  .shot-note {{ font-size: 12px; color: var(--muted); padding: 8px 10px; background: var(--panel-alt); border-radius: 8px; }}
  .no-diag {{ font-size: 12px; color: var(--muted); margin-bottom: 8px; }}
  .diag {{ background: var(--panel-alt); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; margin-bottom: 8px; }}
  .diag-error {{ border-left: 3px solid var(--fail); }}
  .diag-warning {{ border-left: 3px solid #eab308; }}
  .diag-title {{ font-weight: 600; font-size: 13px; }}
  .diag-summary {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}
  .diag-sugs {{ margin: 6px 0 0 18px; padding: 0; font-size: 12px; color: #cbd5e1; }}
  .pill {{ font-size: 10px; padding: 1px 6px; border-radius: 4px; margin-right: 4px; }}
  .pill-error {{ background: rgba(239,68,68,0.2); color: #fca5a5; }}
  .pill-warning {{ background: rgba(234,179,8,0.2); color: #fde047; }}
  .log-box {{ margin-top: 8px; background: #0c0f14; border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; }}
  .log-box summary {{ cursor: pointer; font-size: 12px; color: var(--accent); user-select: none; }}
  .log-pre {{ margin-top: 8px; max-height: 280px; overflow: auto; font-family: ui-monospace, Consolas, monospace; font-size: 11.5px; white-space: pre-wrap; word-break: break-all; }}
  .log-line {{ padding: 1px 0; color: #cbd5e1; }}
  .log-err {{ color: #fca5a5; }}
  .log-warn {{ color: #fde047; }}
  .lightbox {{ position: fixed; inset: 0; background: rgba(0,0,0,0.86); display: none; align-items: center; justify-content: center; flex-direction: column; z-index: 999; padding: 20px; }}
  .lightbox.open {{ display: flex; }}
  .lightbox img {{ max-width: 94vw; max-height: 86vh; border-radius: 8px; border: 1px solid #475569; }}
  .lightbox-cap {{ color: #e2e8f0; margin-top: 10px; font-size: 14px; }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>DroidDeck Batch Regression Report — {esc(report.suite_name)}</h1>
      <div class="subtitle">
        Agent: {esc(report.agent_url)} ({esc(env_mode)} / {esc(arch)}) · Protons: {esc(proton_names)} · Finished: {esc(report.finished_at)}
      </div>
    </div>
    <div class="subtitle">总耗时 {report.total_duration_ms / 1000:.2f}s</div>
  </header>

  <section class="kpi-grid">
    <div class="kpi"><div class="kpi-label">Total Cases</div><div class="kpi-val">{report.total}</div></div>
    <div class="kpi kpi-pass"><div class="kpi-label">Passed</div><div class="kpi-val">{report.passed}</div></div>
    <div class="kpi kpi-fail"><div class="kpi-label">Failed</div><div class="kpi-val">{report.failed}</div></div>
    <div class="kpi kpi-error"><div class="kpi-label">Errors</div><div class="kpi-val">{report.errors}</div></div>
    <div class="kpi kpi-rate"><div class="kpi-label">Pass Rate</div><div class="kpi-val">{report.pass_rate:.1f}%</div></div>
  </section>

  <div class="toolbar">
    <button class="filter-btn active" onclick="setFilter('all', this)">全部 ({report.total})</button>
    <button class="filter-btn" onclick="setFilter('pass', this)">PASS ({report.passed})</button>
    <button class="filter-btn" onclick="setFilter('fail', this)">FAIL ({report.failed})</button>
    <button class="filter-btn" onclick="setFilter('error', this)">ERROR ({report.errors})</button>
    <input class="search-input" id="searchBox" type="search" placeholder="搜索用例 ID / 名称 / 目标 / 判定原因..." oninput="applyFilters()" />
  </div>

  <main id="caseList">
    {"".join(cards_html)}
  </main>
</div>

<div class="lightbox" id="lightbox" onclick="closeLightbox()">
  <img id="lightboxImg" src="" alt="preview" />
  <div class="lightbox-cap" id="lightboxCap"></div>
</div>

<script>
  let currentOutcome = 'all';
  function setFilter(outcome, btn) {{
    currentOutcome = outcome;
    document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    applyFilters();
  }}
  function applyFilters() {{
    const q = (document.getElementById('searchBox').value || '').trim().toLowerCase();
    document.querySelectorAll('.case-card').forEach(card => {{
      const matchOutcome = currentOutcome === 'all' || card.dataset.outcome === currentOutcome;
      const matchText = !q || (card.dataset.search || '').includes(q);
      card.style.display = (matchOutcome && matchText) ? '' : 'none';
    }});
  }}
  function openLightbox(src, caption) {{
    document.getElementById('lightboxImg').src = src;
    document.getElementById('lightboxCap').textContent = caption;
    document.getElementById('lightbox').classList.add('open');
  }}
  function closeLightbox() {{
    document.getElementById('lightbox').classList.remove('open');
  }}
  document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeLightbox(); }});
</script>
</body>
</html>
"""


def write_reports(report: BatchReport, output_dir: Path) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "report.json"
    md_path = output_dir / "report.md"
    html_path = output_dir / "report.html"

    json_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")
    html_path.write_text(render_html_report(report, output_dir), encoding="utf-8")
    return md_path, html_path, json_path
