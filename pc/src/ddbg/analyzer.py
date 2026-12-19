"""Rule-based diagnostic analyzer for Proton / Wine / Vulkan / DroidDeck logs."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Literal, Sequence

Severity = Literal["error", "warning", "info"]
_SEVERITY_ORDER: dict[Severity, int] = {"error": 0, "warning": 1, "info": 2}
_MAX_EVIDENCE_PER_RULE = 8


@dataclass
class EvidenceLine:
    line_number: int
    line: str

    def to_dict(self) -> dict[str, object]:
        return {"line_number": self.line_number, "line": self.line}


@dataclass
class Diagnostic:
    rule_id: str
    severity: Severity
    category: str
    title: str
    summary: str
    suggestions: list[str]
    evidence: list[EvidenceLine] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "category": self.category,
            "title": self.title,
            "summary": self.summary,
            "suggestions": list(self.suggestions),
            "evidence": [ev.to_dict() for ev in self.evidence],
            "tags": list(self.tags),
        }


# --- Compiled patterns ---
_RE_PREFIX_ARCH_MISMATCH = re.compile(
    r"(?:could not load\s+kernel32\.dll,\s*status\s+c000007b|run_wineboot\s+failed to start wineboot\s+c000007b)",
    re.IGNORECASE,
)
_RE_IMPORT_DLL = re.compile(
    r"(?:err:module:import_dll\s+Library|err:module:LdrInitializeThunk\s+\"|failed to load(?:\s+module)?|could not load)\s*['\"]?([A-Za-z0-9_.\-+]+\.dll)['\"]?",
    re.IGNORECASE,
)
_RE_DLL_NOT_FOUND = re.compile(
    r"([A-Za-z0-9_.\-+]+\.dll)\s+not found",
    re.IGNORECASE,
)
_RE_DOTNET = re.compile(
    r"(?:Wine Mono is not installed|err:mscoree:|You must install \.NET|libcoreclr|hostfxr\.dll|coreclr\.dll|mscoree\.dll.*(?:not found|failed)|Unhandled Exception:\s+System\.)",
    re.IGNORECASE,
)
_RE_VULKAN = re.compile(
    r"(?:VK_ERROR_[A-Z0-9_]+|vkCreateInstance\s+failed|vkCreateDevice\s+failed|Failed to (?:initialize|create) Vulkan|No Vulkan device|DXVK:\s*No adapters found|VK_ICD_FILENAMES|icd\.json.*not found|ERROR_INCOMPATIBLE_DRIVER)",
    re.IGNORECASE,
)
_RE_VKD3D = re.compile(
    r"(?:vkd3d:[^:\n]*:err:|sm6_parser_read_bits|vkd3d_create_device\s+failed|Failed to create D3D12 device)",
    re.IGNORECASE,
)
_RE_DISPLAY = re.compile(
    r"(?:cannot open display|could not open display|nodrv_CreateWindow|Make sure that your X server is running|failed to connect to wayland|x11drv:.*failed|waylanddrv:.*failed|Application tried to create a window, but no driver could be loaded)",
    re.IGNORECASE,
)
_RE_FILE_NOT_FOUND = re.compile(
    r"(?:file not found|FileNotFoundError|cannot find the file specified|path not found|No such file or directory|ERROR_FILE_NOT_FOUND|0x80070002)",
    re.IGNORECASE,
)
_RE_BINDER_NOISE = re.compile(
    r"getAndExecuteCommand\(fd=\d+\)\s+returned unexpected error\s+-13",
    re.IGNORECASE,
)
_RE_ESYNC_FSYNC = re.compile(
    r"(?:esync:\s*(?:up and running|failed|error)|fsync:\s*(?:failed|error)|ntsync:\s*(?:failed|error)|Too many open files)",
    re.IGNORECASE,
)


def _classify_dll_suggestions(dll_names: list[str]) -> list[str]:
    suggestions: list[str] = []
    lowered = [d.lower() for d in dll_names]

    if any(d.startswith(("vcruntime", "msvcp", "msvcr", "concrt", "vcomp")) for d in lowered):
        suggestions.append("检测到 MSVC 运行库 DLL 缺失：请将对应架构（x64/x86）的 Visual C++ Redistributable DLL 放入 .exe 同目录，或在 Prefix 内安装 VC++ 运行库。")
    if any(d.startswith(("d3dcompiler_", "d3dx9_", "d3dx10_", "d3dx11_", "xinput", "xaudio")) for d in lowered):
        suggestions.append("检测到 DirectX 辅助 DLL 缺失：补齐对应 DLL 到应用目录，或开启 `dxvk-debug` / `wined3d-fallback` 预设对比排查。")
    if any(d.startswith("mfc") for d in lowered):
        suggestions.append("检测到 MFC 运行库缺失：请随程序目录打包对应版本的 `mfc*.dll`（或安装对应 VC++ Redistributable）。")
    if any(d.startswith(("api-ms-win-", "ucrtbase")) for d in lowered):
        suggestions.append("检测到 UCRT / ApiSet DLL 缺失：请确认 Windows 目标版本设置及 UCRT 运行时是否完整。")
    if any(d in ("mscoree.dll", "hostfxr.dll", "coreclr.dll") for d in lowered):
        suggestions.append("检测到 .NET / Mono 核心 DLL 缺失：请在 Prefix 安装 Wine Mono / .NET Desktop Runtime，或改用 self-contained 发布。")

    sample_override = ";".join(f"{PathName.removesuffix('.dll')}=n,b" for PathName in lowered[:3])
    suggestions.append(f"若已补齐原生 DLL 到应用目录但仍加载内置版，可追加环境变量：`WINEDLLOVERRIDES=\"{sample_override}\"`。")
    return suggestions


def analyze_logs(
    lines: Sequence[str],
    *,
    exit_code: int | None = None,
    status: str | None = None,
) -> list[Diagnostic]:
    """Analyze log lines plus optional exit code/status and return ranked diagnostics."""
    diagnostics: list[Diagnostic] = []

    dll_seen: dict[str, str] = {}
    dll_evidence: list[EvidenceLine] = []
    dll_line_numbers: set[int] = set()
    arch_mismatch_evidence: list[EvidenceLine] = []

    dotnet_evidence: list[EvidenceLine] = []
    vulkan_evidence: list[EvidenceLine] = []
    vkd3d_evidence: list[EvidenceLine] = []
    display_evidence: list[EvidenceLine] = []
    fs_evidence: list[EvidenceLine] = []
    binder_evidence: list[EvidenceLine] = []
    sync_evidence: list[EvidenceLine] = []

    for idx, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip("\r\n")
        if not line:
            continue

        if _RE_PREFIX_ARCH_MISMATCH.search(line):
            if len(arch_mismatch_evidence) < _MAX_EVIDENCE_PER_RULE:
                arch_mismatch_evidence.append(EvidenceLine(idx, line))
            dll_line_numbers.add(idx)
            continue

        matched_dll = False
        for pattern in (_RE_IMPORT_DLL, _RE_DLL_NOT_FOUND):
            for m in pattern.finditer(line):
                dll = m.group(1)
                key = dll.lower()
                if key not in dll_seen:
                    dll_seen[key] = dll
                matched_dll = True
        if matched_dll:
            dll_line_numbers.add(idx)
            if len(dll_evidence) < _MAX_EVIDENCE_PER_RULE:
                dll_evidence.append(EvidenceLine(idx, line))

        if _RE_DOTNET.search(line) and len(dotnet_evidence) < _MAX_EVIDENCE_PER_RULE:
            dotnet_evidence.append(EvidenceLine(idx, line))

        if _RE_VULKAN.search(line) and len(vulkan_evidence) < _MAX_EVIDENCE_PER_RULE:
            vulkan_evidence.append(EvidenceLine(idx, line))

        if _RE_VKD3D.search(line) and len(vkd3d_evidence) < _MAX_EVIDENCE_PER_RULE:
            vkd3d_evidence.append(EvidenceLine(idx, line))

        if _RE_DISPLAY.search(line) and len(display_evidence) < _MAX_EVIDENCE_PER_RULE:
            display_evidence.append(EvidenceLine(idx, line))

        if (
            idx not in dll_line_numbers
            and _RE_FILE_NOT_FOUND.search(line)
            and "unable to check /proc/modules" not in line.lower()
            and len(fs_evidence) < _MAX_EVIDENCE_PER_RULE
        ):
            fs_evidence.append(EvidenceLine(idx, line))

        if _RE_BINDER_NOISE.search(line) and len(binder_evidence) < 3:
            binder_evidence.append(EvidenceLine(idx, line))

        if (
            ("failed" in line.lower() or "error" in line.lower() or "too many open files" in line.lower())
            and _RE_ESYNC_FSYNC.search(line)
            and len(sync_evidence) < _MAX_EVIDENCE_PER_RULE
        ):
            sync_evidence.append(EvidenceLine(idx, line))

    # 0. Prefix / Proton architecture mismatch (ARM64EC vs x86-64 FEX)
    if arch_mismatch_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="prefix_arch_mismatch",
                severity="error",
                category="runtime",
                title="Wine Prefix 与 Proton 架构不匹配（0xc000007b）",
                summary="检测到 `wineboot` / `kernel32.dll` 返回 `c000007b (STATUS_INVALID_IMAGE_FORMAT)`，通常是因为用 x86-64 (FEX) 版 Proton 复用了 ARM64EC 版 Proton 创建的 Prefix（或反之）。",
                suggestions=[
                    "若原本使用原生 ARM64EC 版 Proton，请在 Proton 下拉框切换回不带 `x86-64` 的版本（如 `DroidDeck-Proton 11-19.2`）。",
                    "若确实需要使用 `x86-64` (FEX) 版 Proton，请为其新建独立 Prefix（如 `x64`）或重置当前 Prefix，切勿与 ARM64EC 共用同一 Prefix。",
                ],
                evidence=arch_mismatch_evidence,
                tags=["c000007b", "prefix", "arm64ec", "fex"],
            )
        )

    # 1. Missing DLLs
    if dll_seen:
        dll_list = list(dll_seen.values())
        preview = ", ".join(dll_list[:6]) + (f" 等 {len(dll_list)} 个" if len(dll_list) > 6 else "")
        diagnostics.append(
            Diagnostic(
                rule_id="missing_dll",
                severity="error",
                category="dll",
                title=f"缺失或无法加载 DLL（{len(dll_list)} 个）",
                summary=f"日志中检测到以下 DLL 加载失败或缺失：{preview}。",
                suggestions=_classify_dll_suggestions(dll_list),
                evidence=dll_evidence,
                tags=dll_list[:8],
            )
        )

    # 2. .NET / Mono runtime
    if dotnet_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="dotnet_mono_missing",
                severity="error",
                category="runtime",
                title=".NET / Wine Mono 运行时异常",
                summary="检测到 .NET 或 Wine Mono 缺失、初始化失败或托管异常。",
                suggestions=[
                    "若目标为 .NET Framework 程序，请在当前 Prefix 安装 Wine Mono（或切换内置 Wine Mono 的 Proton）。",
                    "若目标为 .NET 6/8+ 程序，建议安装对应 .NET Desktop Runtime，或使用 `dotnet publish --self-contained` 打包发布。",
                ],
                evidence=dotnet_evidence,
                tags=["dotnet", "mono"],
            )
        )

    # 3. Vulkan / Turnip
    if vulkan_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="vulkan_error",
                severity="error",
                category="vulkan",
                title="Vulkan / Turnip 驱动或设备异常",
                summary="检测到 Vulkan API 错误、ICD 缺失或 DXVK 无法枚举显卡适配器。",
                suggestions=[
                    "运行 `ddbg doctor` 检查 `VK_ICD_FILENAMES` / `DD-Turnip` 是否已正确注入；必要时用 `env_capture.sh` 抓取真实 DroidDeck 环境快照。",
                    "尝试勾选 `wined3d-fallback` 预设（`PROTON_USE_WINED3D=1`）对比测试，确认是否为 Turnip/DXVK 兼容问题。",
                    "可附加 `dxvk-debug` 预设查看更详细的 DXVK 初始化日志。",
                ],
                evidence=vulkan_evidence,
                tags=["vulkan", "turnip", "dxvk"],
            )
        )

    # 3.5. Wine built-in vkd3d / D3D12 shader failure
    if vkd3d_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="vkd3d_d3d12_error",
                severity="error",
                category="vulkan",
                title="Direct3D 12 / vkd3d 渲染初始化或着色器解析失败",
                summary="检测到 Wine 内置 vkd3d 报错（常见于 `verb=wine` 直调未注入 vkd3d-proton，或 Godot 4.x / UE5 默认走 D3D12）。",
                suggestions=[
                    "若为 Godot 4.x 程序，优先追加启动参数 `--rendering-driver vulkan` 直接走原生 Turnip Vulkan。",
                    "也可切换 `--verb run` / `waitforexitandrun` 由 Proton 自动部署 `vkd3d-proton`，或在应用支持时强制切换 DX11/Vulkan 渲染后端。",
                ],
                evidence=vkd3d_evidence,
                tags=["d3d12", "vkd3d", "vulkan"],
            )
        )

    # 4. Display / X11 / Wayland
    if display_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="display_error",
                severity="error",
                category="display",
                title="显示服务器（X11 / Wayland）连接失败",
                summary="Wine 无法打开显示设备或加载图形窗口驱动。",
                suggestions=[
                    "确认 `dd_agent.py` 是在 DroidDeck 桌面模式终端中启动的，以便继承 `DISPLAY=:0` / `WAYLAND_DISPLAY` / `XDG_RUNTIME_DIR`。",
                    "GUI 程序请确保使用 `--mode gui`（不要加 `--mode headless`）。",
                    "若在无头模式下运行纯控制台程序，可忽略窗口驱动提示或改用 `wine` 模式直接运行。",
                ],
                evidence=display_evidence,
                tags=["x11", "wayland", "display"],
            )
        )

    # 5. File / path not found (case sensitivity)
    if fs_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="file_not_found",
                severity="warning",
                category="filesystem",
                title="文件或路径未找到（注意 Linux 大小写敏感）",
                summary="日志中出现文件/路径缺失报错，常见于 Linux 文件系统大小写不一致或资源未完整同步。",
                suggestions=[
                    "Linux/DroidDeck 文件系统区分大小写，请检查代码中引用的资源文件名大小写与磁盘实际文件名是否完全一致。",
                    "确认已通过 `ddbg push <dir> --app <name>` 将 `.exe` 依赖的同级配置、资源与子目录一并推送。",
                ],
                evidence=fs_evidence,
                tags=["path", "case-sensitivity"],
            )
        )

    # 6. Sync / FD exhaustion
    if sync_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="sync_or_fd_error",
                severity="warning",
                category="runtime",
                title="同步原语（esync/fsync/ntsync）或文件描述符异常",
                summary="检测到 Wine 同步后端报错或打开文件数超限。",
                suggestions=[
                    "尝试勾选 `no-esync-fsync` 预设（`PROTON_NO_ESYNC=1`, `PROTON_NO_FSYNC=1`）对比排查。",
                    "如提示 `Too many open files`，请检查容器 `ulimit -n` 限制。",
                ],
                evidence=sync_evidence,
                tags=["esync", "fsync"],
            )
        )

    # 7. Exit code semantics
    if status == "timed_out":
        diagnostics.append(
            Diagnostic(
                rule_id="run_timed_out",
                severity="warning",
                category="exit_code",
                title="任务因超时被自动强杀",
                summary="进程运行时间达到设定的 `--timeout` 阈值，Agent 已触发进程组终止与 `wineserver -k` 清理。",
                suggestions=[
                    "若是常驻 GUI/3D 程序且用于首屏存活测试，这属于预期行为。",
                    "若是首次初始化 Prefix 或编译着色器耗时较长，请调大 `--timeout` 参数重试。",
                ],
                tags=["timeout"],
            )
        )
    elif exit_code in (137, -9):
        diagnostics.append(
            Diagnostic(
                rule_id="exit_code_137",
                severity="error",
                category="exit_code",
                title="进程被 SIGKILL 强制终止（退出码 137）",
                summary="通常由 Android 12+ 幽灵进程限制（Phantom Process Killer）或系统内存不足（OOM）导致。",
                suggestions=[
                    "运行 `ddbg doctor --fix-phantom` 解除幽灵进程上限，并在手机开发者选项中开启「停用子进程限制」。",
                    "如仍被杀，请切到 `adb logcat` 面板筛选 `ActivityManager` / `lowmemorykiller` 确认是否为 OOM。",
                ],
                tags=["sigkill", "oom", "phantom"],
            )
        )
    elif exit_code in (139, -11):
        diagnostics.append(
            Diagnostic(
                rule_id="exit_code_139",
                severity="error",
                category="exit_code",
                title="进程发生段错误崩溃（SIGSEGV / 退出码 139）",
                summary="程序触发了非法内存访问、空指针解引用，或 FEX/ARM64EC 指令转译兼容问题。",
                suggestions=[
                    "开启 `wine-debug` 预设复现并结合日志尾部 `err:seh` 堆栈定位崩溃模块。",
                    "若涉及图形渲染，尝试切换 `wined3d-fallback` 或 `no-esync-fsync` 预设缩小范围。",
                ],
                tags=["sigsegv", "crash"],
            )
        )
    elif exit_code in (134, -6):
        diagnostics.append(
            Diagnostic(
                rule_id="exit_code_134",
                severity="error",
                category="exit_code",
                title="进程异常中止（SIGABRT / 退出码 134）",
                summary="进程主动调用 `abort()`，常见于断言失败、未捕获 C++ 异常或底层原生库致命错误。",
                suggestions=[
                    "检查日志中中止前的 `err:` / `assertion failed` / `fatal` 输出。",
                    "在 `adb logcat` 面板中查看是否有宿主层崩溃或 `tombstone` 提示。",
                ],
                tags=["sigabrt"],
            )
        )
    elif exit_code == 127:
        diagnostics.append(
            Diagnostic(
                rule_id="exit_code_127",
                severity="error",
                category="exit_code",
                title="找不到命令或依赖动态库（退出码 127）",
                summary="Linux 层未能定位要执行的二进制文件或所需的共享库（`.so`）。",
                suggestions=[
                    "检查所选 Proton 版本的 `files/bin-arm64/wine`（或 `files/bin/wine`）是否存在且可执行。",
                    "若是 x86-64 版 Proton，请确认 DroidDeck 的 FEX 运行时已下载完整。",
                ],
                tags=["not-found"],
            )
        )
    elif exit_code is not None and exit_code != 0 and status != "killed" and not any(
        d.severity == "error" for d in diagnostics
    ):
        diagnostics.append(
            Diagnostic(
                rule_id="exit_code_nonzero",
                severity="warning",
                category="exit_code",
                title=f"程序以非零状态退出（退出码 {exit_code}）",
                summary="未命中特定错误特征，但目标程序返回了非零退出码。",
                suggestions=[
                    "尝试勾选 `wine-debug` 预设重新运行，获取更完整的 `err:` 与 `loaddll` 诊断信息。",
                    "如为业务逻辑主动返回（如 CLI 参数错误/断言失败），请查看 stdout/stderr 输出。",
                ],
                tags=[f"exit-{exit_code}"],
            )
        )

    # 8. Harmless DroidDeck Android Binder noise
    if binder_evidence:
        diagnostics.append(
            Diagnostic(
                rule_id="android_binder_noise",
                severity="info",
                category="runtime",
                title="检测到 DroidDeck 常见的 Android Binder 噪声日志",
                summary="`getAndExecuteCommand(fd=4) returned unexpected error -13` 在 DroidDeck/HyperOS 容器环境下通常会伴随出现，一般不影响独立 `.exe` 正常运行。",
                suggestions=[
                    "若程序本身正常运行且无其他报错，可直接忽略该日志。",
                ],
                evidence=binder_evidence,
                tags=["binder", "noise"],
            )
        )

    diagnostics.sort(
        key=lambda d: (
            _SEVERITY_ORDER[d.severity],
            d.evidence[0].line_number if d.evidence else 10**9,
        )
    )
    return diagnostics


def analyze_text(
    text: str,
    *,
    exit_code: int | None = None,
    status: str | None = None,
) -> list[Diagnostic]:
    return analyze_logs(text.splitlines(), exit_code=exit_code, status=status)
