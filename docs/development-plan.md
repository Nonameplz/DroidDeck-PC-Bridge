# DroidDeck-PC-Bridge 开发计划

> **依据文档**：[DroidDeck-PC跨设备联调可行性分析.md](../DroidDeck-PC跨设备联调可行性分析.md)  
> **制定日期**：2026-12-14  
> **目标**：构建一套“免 Root、真机执行、PC 端 Web + CLI 双形态联调”的 Proton `.exe` 测试平台。

---

## 一、本机环境核查与技术栈拍板

在制定计划前已核查当前 Windows 开发机环境：

| 工具 / 运行时 | 本机现状 | 开发计划中的定位 |
| :--- | :--- | :--- |
| **Python 3.12.6 + `uv`** | 已安装 | **PC 端 CLI / 本地服务** 与 **设备端 Agent** 统一使用 Python，开发与调试效率最高 |
| **Node.js 22 + `npm`** | 已安装 | 用于构建 **Phase 2 Web 控制台**（编译后输出静态文件嵌入 Python 包，运行期零 Node 依赖）及 **Phase 3 Decky 插件前端** |
| **Git** | 已安装 | 仓库版本管理 |
| **Go** | 未安装 | 不作为 MVP/主力语言，后续仅在需要极致单文件性能时考虑重写 Agent |
| **`adb` / `scrcpy`** | 未在 `PATH` 中 | **Phase 0 首要准备项**：安装 Android Platform-Tools 与 `scrcpy`，同时在 PC 端工具内支持配置文件指定自定义路径 |

### 关键架构决策（相对可行性分析的工程细化）

1. **设备端 Agent (`dd_agent.py`)：纯 Python 3.8+ 标准库、零第三方依赖**
   - DroidDeck 容器内自带 Python 3，零依赖单文件可直接拷贝运行，不折腾 `pip` 或 ARM64 C 扩展编译。
2. **实时日志协议选用 `REST + SSE (text/event-stream)` 而非手写 WebSocket**
   - 纯 Python 标准库实现 SSE 极轻量、支持 `Last-Event-ID` 断线续传、原生兼容浏览器 `EventSource` 与 Python `httpx`，可彻底规避手写 RFC 6455 WebSocket 帧解析的维护成本。
3. **内置离线 `--mock` 模式，解耦真机依赖**
   - 设备端 Agent 支持 `--mock` 启动模式（在 PC 本机直接运行，模拟 Proton 列表与实时日志流），确保即使未连接手机，也能完成 90% 的 CLI、同步算法、日志归因与 Web UI 开发自测。

---

## 二、项目目录结构规划

```text
DroidDeck-PC-Bridge/
├── agent/                          # 设备端 (部署于 DroidDeck 容器内)
│   ├── dd_agent.py                 # 单文件零依赖 HTTP + SSE 服务（核心执行器）
│   ├── env_capture.sh              # 一次性 Steam/DroidDeck 真实环境快照抓取脚本
│   └── start_agent.sh              # 设备端便捷启动脚本（USB 本地 / --lan 局域网）
├── pc/                             # PC 端核心工程 (Python 3.12 + uv)
│   ├── pyproject.toml              # 暴露全局命令行入口 ddbg
│   └── src/ddbg/
│       ├── cli.py                  # CLI 命令定义 (doctor/push/run/kill/prefix/batch/ui)
│       ├── config.py               # 本地配置 (adb/scrcpy 路径、默认设备、Token)
│       ├── adb.py                  # ADB 探测、adb forward 守护、幽灵进程修复、logcat、screencap
│       ├── scrcpy.py               # scrcpy 一键投屏进程管理
│       ├── client.py               # 设备端 REST + SSE 客户端（含断线重连）
│       ├── sync.py                 # 文件树扫描、SHA256 清单比对与增量上传
│       ├── presets.py              # Proton/Wine/DXVK 调试环境变量预设
│       ├── analyzer.py             # 日志自动归因引擎（规则驱动）
│       ├── batch.py                # 批量回归执行器 + Markdown/HTML 报告生成
│       ├── server.py               # ddbg ui 本地 FastAPI 服务（托管静态前端 + 桥接本地 ADB/scrcpy）
│       └── static/                 # 构建产出的 Web 前端静态资源
├── web/                            # Web 控制台前端源码 (Vite + React + TypeScript)
├── decky-plugin/                   # Phase 3: Decky Loader 插件封装
├── tests/                          # 自动化测试
│   ├── test_agent_api.py           # Agent 协议、路径安全、进程清理测试
│   ├── test_sync.py                # 增量同步清单比对测试
│   ├── test_analyzer.py            # 归因规则测试（配真实 Proton/Wine 错误日志样例）
│   └── fixtures/                   # 典型日志样本与最小测试配置
└── docs/
    ├── development-plan.md         # 本文档：分阶段开发计划
    ├── protocol.md                 # 设备端 ⇄ PC 端完整 API 契约文档
    └── device-setup.md             # DroidDeck 真机部署与环境基线记录
```

---

## 三、核心通信协议契约（Phase 1 启动前冻结）

所有接口均由 `dd_agent.py` 暴露，默认仅绑定 `127.0.0.1:18080`；开启 `--lan` 时绑定 `0.0.0.0:18080` 并强制校验 `Authorization: Bearer <token>`。

| 模块 | 方法与路径 | 用途与关键行为 |
| :--- | :--- | :--- |
| **探活与环境** | `GET /api/info` | 返回架构、Python 版本、扫描到的 Proton 列表（含路径）、环境快照状态、`DISPLAY`/`VK_ICD_FILENAMES`、磁盘剩余空间、当前活跃任务数 |
| **环境快照** | `GET / POST /api/env/snapshot` | 读取或写入从真实 DroidDeck 会话抓取的环境变量 JSON |
| **应用与同步** | `GET /api/apps` | 列出设备工作区中已推送的应用及占用空间 |
| **增量清单** | `GET /api/apps/{app}/manifest` | 返回应用目录下所有文件的 `{rel_path: {size, sha256}}` |
| **文件上传** | `POST /api/apps/{app}/upload` | 流式接收单个文件（带目标相对路径与 SHA256 校验）或压缩包，严格拦截 `..` 路径穿越 |
| **应用删除** | `DELETE /api/apps/{app}` | 清理应用文件 |
| **启动运行** | `POST /api/runs` | 参数：`app`, `exe`, `args[]`, `proton`, `prefix`, `mode(gui\|headless)`, `wrap(direct\|gamescope)`, `env{}`, `timeout`；返回 `run_id` |
| **实时日志流** | `GET /api/runs/{id}/stream` | **SSE 流**：实时推送 `meta` / `stdout` / `stderr` / `proton_log` / `exit` 事件，支持断线续传 |
| **任务查询/下载** | `GET /api/runs/{id}` & `/log` | 查询任务状态、退出码、耗时；按需下载完整归档日志 |
| **强杀清理** | `POST /api/runs/{id}/kill` | 执行 `killpg(SIGTERM)` → 2s 后 `SIGKILL` → `wineserver -k`，彻底消灭残留 Wine/FEX 进程 |
| **Prefix 管理** | `GET /api/prefixes` / `DELETE /api/prefixes/{name}` | 查看与重置/删除独立 `STEAM_COMPAT_DATA_PATH` |

---

## 四、分阶段开发计划与里程碑

```mermaid
flowchart LR
    P0["Phase 0: 环境基线与自检 (0.5天)"] --> P1["Phase 1: MVP 闭环 Agent + CLI (1-1.5天)"]
    P1 --> P2["Phase 2: Web 控制台 + 智能诊断 (2-2.5天)"]
    P2 --> P25["Phase 2.5: 局域网远控 + MCP 联调 (1-1.5天)"]
    P25 --> P3["Phase 3: 批量回归 + Decky 插件 (2-3天)"]
```

### Phase 0：环境准备与真机基线确认（预计 0.5 天）

> [!IMPORTANT]
> 本阶段是零返工的关键前置步骤，先确认真实设备路径与通道，再编码适配。

- [x] **0.1 PC 端依赖安装**
  - 安装 Android Platform-Tools（`adb`）与 `scrcpy`，加入系统 `PATH` 或记录安装路径。
  - 手机连 USB 开启调试，在 Windows 终端验证 `adb devices` 显示 `device`。
- [x] **0.2 真机 5 项环境基线探测**
  - 在 DroidDeck 桌面模式终端核实：
    1. `python3 --version`（确认 ≥ 3.8，实测 `Python 3.14.4`）。
    2. `compatibilitytools.d` 真实目录及 `proton` 脚本位置（`/root/.local/share/Steam/compatibilitytools.d/DroidDeck-Proton 11-19.1`）。
    3. `env | grep -iE "vk_|display|wayland|fex|steam|xdg|proot"` 实际输出（含 `DISPLAY=:0`、`WAYLAND_DISPLAY=wayland-1`、`DD-Turnip_v1.7.0`）。
    4. 确认容器内高性能工作目录（`/root/.local/share/dd-bridge`），避开 `/sdcard` FUSE；确认 `/storage/emulated/0` ↔ `/root/Storage` 挂载可用于一键下发。
    5. 配合 `ddbg deploy` + `ddbg doctor` 验证 `adb forward tcp:18080 tcp:18080` 通道。
- [x] **0.3 冻结基础文档与骨架**
  - 落盘 `docs/device-setup.md` 与 `docs/protocol.md`。
  - 初始化 `pc/`（`uv`）与 `agent/` 目录结构。

**阶段交付标准**：PC 可通过 `adb forward` 稳定访问 DroidDeck 内部监听端口，且真实 Proton 路径与关键环境变量已记录归档。

---

### Phase 1：MVP 核心闭环 — `dd_agent.py` + `ddbg` CLI（预计 1 ~ 1.5 天）

目标：跑通“PC 命令行推包 → 真机 Proton 执行 → PC 终端实时彩色流式日志 → 干净杀进程与 Prefix 隔离”全链路。

- [x] **1.1 设备端 `agent/dd_agent.py`（纯标准库多线程实现）**
  - 基于 `ThreadingHTTPServer` 实现 REST + SSE 服务，支持 `--bind`、`--port`、`--lan`（自动生成随机 Token）、`--workspace`、`--mock`。
  - **环境探测模块**：自动扫描常见 Steam/DroidDeck `compatibilitytools.d` 路径，解析可用 Proton 列表，读取并合并环境快照。
  - **文件同步模块**：实现目录 `manifest` 计算（路径 + 大小 + SHA256）、流式单文件写入、路径穿越安全校验。
  - **ProtonRunner 模块**：
    - 自动装配 `STEAM_COMPAT_DATA_PATH`（按 Prefix 隔离）、`STEAM_COMPAT_CLIENT_INSTALL_PATH`、`SteamAppId`（默认 `0`）、`PROTON_LOG_DIR`。
    - 使用 `subprocess.Popen(..., start_new_session=True)` 建立独立进程组（PGID）。
    - 独立线程实时读取 `stdout`/`stderr`，并当 `PROTON_LOG=1` 时异步 tail 最新 `steam-*.log` 推送到 SSE 队列，同时全量落盘。
    - 实现可靠清理：`os.killpg(pgid, SIGTERM)` → 超时 `SIGKILL` → 针对对应 Prefix 调用 `wineserver -k`。
    - 支持 `gui`（复用当前 `DISPLAY`/`WAYLAND_DISPLAY`）与 `headless`（优先 `Xvfb` 或无头运行）模式切换。
- [x] **1.2 PC 端 ADB 桥接与设备健康检查 (`adb.py` + `ddbg doctor`)**
  - 自动探测 `adb` 路径（PATH + 常见目录 + 配置文件）。
  - 自动检测与恢复 `adb forward tcp:18080 tcp:18080`（断线重连自动补发）。
  - `ddbg doctor`：一站式体检（ADB 连通 → 端口转发 → Agent 状态 → Proton 列表 → 环境快照 → 检测 Android 12+ 幽灵进程限制）。
  - `ddbg doctor --fix-phantom`：一键下发关闭幽灵进程限制的 ADB 命令（兼容 HyperOS 部分权限提示）。
- [x] **1.3 PC 端增量同步与远程执行 (`sync.py` + `client.py` + `cli.py`)**
  - `ddbg deploy`：一键通过 `adb push` 下发 `dd_agent.py` 到 `/sdcard/Download/DroidDeck-Bridge/`。
  - `ddbg push <file_or_dir> --app <name>`：比对远端 `manifest`，仅上传新增/修改文件（带 `rich` 进度条与跳过文件统计），可选 `--clean` 删除远端多余文件。
  - `ddbg run <app/rel.exe>`：支持 `--proton`、`--prefix`、`--env KEY=VAL`（可多次指定）、`--arg`、`--mode`、`--timeout`。实时按级别着色输出日志，监听 `Ctrl+C` 触发远端 `POST /api/runs/{id}/kill` 防止孤儿进程。
  - `ddbg kill <run_id>`、`ddbg runs`、`ddbg apps list|rm`、`ddbg prefix list|reset|rm`。
- [x] **1.4 单元测试与真机闭环验证**
  - [x] 编写 `tests/test_agent_api.py`、`tests/test_adb.py`、`tests/test_cli_e2e.py`，在本地使用 `--mock` 模式跑通完整 CLI 回归（7/7 通过；顺手修复了 Windows 下提前返回 `400/401` 未排空请求体导致的 TCP RST 问题）。
  - [x] **真机部署**：已实测通过 `ddbg deploy` 将 `agent/dd_agent.py`（及 `start_agent.sh`）推送至 REDMI K80 `/sdcard/Download/DroidDeck-Bridge/`。
  - [x] **真机运行实测**：已在 REDMI K80 DroidDeck 桌面终端跑通完整闭环：
    - `ddbg doctor` 全链路体检通过（ADB、`adb forward tcp:18080`、幽灵进程、Agent 健康、2 个 Proton、Turnip Vulkan 环境、工作区）。
    - `ddbg push` 首次上传与二次增量跳过验证通过。
    - 真机暴露并修复了 DroidDeck ARM64 适配要点：新增默认 `wine` 执行模式（首次自动用 Proton 初始化 Prefix，直调 `files/bin-arm64/wine` 实现前台同步等待、完整 stdout/stderr 流与精确退出码透传，同时保留 `--verb runinprefix|run|waitforexitandrun`）以及 `files/bin-arm64/wineserver` 清理路径。
    - 无头 CLI `.exe` 实测通过：`hello_cli.exe`（0.40s，stdout 实时流，退出码 `0`）与 `cs_cli.exe`（1.84s，stdout+stderr 实时流，精确透传非零退出码 `42`）。
    - Win32/WinForms GUI `.exe` 实测通过：`cs_gui.exe` 在 DroidDeck X11（KWin）成功渲染窗口，支持 `ddbg kill`（`wineserver -k` 即时关闭窗口）与 `--timeout 7` 自动强杀（`status=timed_out`, `exit_code=-15`, `7.09s`），并验证了 `apps rm` / `prefix rm` 清理。

**阶段交付标准**：开发者在 Windows 终端敲 `ddbg push` + `ddbg run` 即可像本地调试一样在 DroidDeck 真机运行 `.exe` 并实时看日志。

---

### Phase 2：Web 控制台 + 环境还原 + 智能诊断（预计 2 ~ 2.5 天）

目标：补齐可视化交互调试体验、100% 还原 DroidDeck 运行环境，并让常见 Proton/Wine/Vulkan 报错“自动说人话”。

- [x] **2.1 环境快照抓取器 (`agent/env_capture.sh`) 与调试预设 (`presets.py`)**
  - 编写 `env_capture.sh`：挂在 DroidDeck/Steam 任意真实启动项前（`env_capture.sh %command%`），自动过滤无关易变变量并原子写入 `env_snapshot.json`（同时尽力热同步到运行中的 Agent；`dd_agent.py` 亦支持按 mtime 自动重载，且 `ddbg deploy` 一并下发）。
  - 内置开箱即用调试预设（支持 `ddbg presets` 查看、`ddbg run --preset` 叠加及 Web 端勾选）：
    - `standard`：默认纯净环境
    - `wine-debug`：`PROTON_LOG=1`, `WINEDEBUG=+err,+loaddll`
    - `dxvk-debug`：`DXVK_HUD=full`, `DXVK_LOG_LEVEL=info`
    - `wined3d-fallback`：`PROTON_USE_WINED3D=1`
    - `no-esync-fsync`：`PROTON_NO_ESYNC=1`, `PROTON_NO_FSYNC=1`
- [x] **2.2 Proton/Wine/Vulkan 日志自动归因引擎 (`analyzer.py`)**
  - 已实现可扩展规则匹配引擎，覆盖 DLL 缺失（`vcruntime*`/`msvcp*`/`mfc*`/`d3dcompiler_*`/`api-ms-win-*`）、.NET/Mono、Vulkan/Turnip、X11/Wayland 显示驱动、大小写与路径、esync/fsync/FD 异常、异常退出码语义化（`137`/`139`/`134`/`127`/超时）以及 DroidDeck 常见 Android Binder 噪声提示。
  - CLI 运行结束后自动打印“诊断摘要”（支持 `--no-analyze` 关闭及 `ddbg analyze <run_id_or_file>` 离线/远端复盘），Web 端实时增量更新并支持点击跳转定位原始日志行；补充 `tests/fixtures/` 样例及 `tests/test_analyzer.py`、`tests/test_presets.py`、`tests/test_sync.py`。
- [x] **2.3 PC 端本地桥接服务 (`ddbg ui` / `server.py` + `scrcpy.py`)**
  - 基于 FastAPI + Uvicorn 启动本地 Web 服务（默认 `127.0.0.1:8088`，支持 `--host`/`--port`/`--open` 自动打开浏览器）。
  - 代理转发 `/api/*` REST 与 `/api/runs/{id}/stream` SSE 日志流，并新增 `/local/apps/{app}/upload-batch`（支持多文件/文件夹/`.zip` 解压与 zip-slip 防护 + SHA256 增量跳过）。
  - 暴露 PC 本机独占能力接口：`/local/status`、`/local/presets`、`/local/analyze`、`/local/scrcpy/start|stop`、`/local/logcat/stream`（SSE 实时过滤）、`/local/screencap`（PNG 截屏回传）；补充 `tests/test_server.py` 集成测试。
- [x] **2.4 Web 控制台前端 (`web/`)**
  - 使用 Vite + React + TypeScript 构建，产物编译到 `pc/src/ddbg/static/`（运行期零 Node 依赖）。
  - 已实现顶部状态栏（USB/LAN 指示、Proton 列表、环境快照状态、磁盘余量、一键 `scrcpy` 投屏与真机截屏预览弹窗）、左侧推包与运行配置区（拖拽/选择 `.exe`/文件夹/`.zip`、应用与 `.exe` 选择、Proton/verb/mode、Prefix 新建/重置/删除、预设勾选、自定义环境变量 KV、运行/强杀与最近任务列表）、右侧三功能工作台（虚拟滚动实时日志 + 筛选/正则/导出、智能归因卡片 + 点击跳转高亮、`adb logcat` 预设过滤联动面板）。

**阶段交付标准**：执行 `ddbg ui` 打开浏览器即可完成推包、调参、实时看日志、看自动归因、一键开 `scrcpy` 交互与 `logcat` 联合排错。

---

### Phase 2.5：局域网 Web 远程操控 + MCP AI Agent 联调（预计 1 ~ 1.5 天）

目标：聚焦局域网 / USB 联调场景，在浏览器内嵌低延迟真机画面与鼠键操控（Parsec/ToDesk 风格，无需公网中继），并通过标准 **MCP (Model Context Protocol)** 让 AI Agent 直接接入协同调试。

- [x] **2.5.1 局域网一键连接与持久化 ADB 输入 (`adb.py` + `cli.py` + `server.py`)**
  - `ddbg connect <host_or_url> [--token] [--adb-port] [--save]`：支持一键执行 `adb connect`、校验 Agent 连通与 Bearer Token 并持久化到 `~/.ddbg/config.json`，供 CLI / Web UI / MCP 共享。
  - 封装 `adb_connect` / `adb_disconnect` / `get_screen_size` 与低延迟持久化 `adb shell` 输入通道（`AdbInputSession`：支持 `tap` / `swipe` / `text` / `keyevent`，支持归一化坐标 `0~1` 与像素坐标，兼容 USB 与局域网无线 ADB）。
  - Web UI 顶部新增连接切换弹窗（`POST /local/connect`），无需重启服务即可在 USB（`127.0.0.1:18080`）与局域网 Agent（`http://<ip>:18080` + Token + 可选无线 ADB）间切换。
- [x] **2.5.2 MCP Server — AI Agent 联调接入 (`mcp_server.py` + `ddbg mcp`)**
  - 基于官方 `mcp` Python SDK（`MCPServer` 2.x，兼容 v1 `FastMCP`，`stdio` 传输），提供 `ddbg mcp [--read-only] [--no-input] [--no-adb] [--url] [--token]`。
  - 暴露完整“手、眼、耳”工具集：`ddbg_status`、`ddbg_presets`、`ddbg_list_apps`、`ddbg_push`、`ddbg_run`（支持 `wait=True` 自动汇总退出码/日志尾部/归因结果，或 `wait=False` 异步返回 `run_id` 供 GUI 截屏交互）、`ddbg_kill`、`ddbg_list_runs`、`ddbg_get_logs`、`ddbg_analyze`、`ddbg_logcat`、`ddbg_screenshot`（返回原生 MCP PNG 图像）、`ddbg_input`（点击/滑动/输入/按键）、`ddbg_prefix_manage`。
  - 补充 `docs/mcp-setup.md`（含 Antigravity / Claude Code / Cursor 接入配置示例与安全开关说明）与 `tests/test_mcp.py`。
- [x] **2.5.3 局域网 Web 内嵌远程操控 (`remote.py` + `RemoteScreenPanel.tsx`)**
  - 后端 `pc/src/ddbg/remote.py`：复用本机 `scrcpy-server`（自动探测路径与版本），通过 `adb push` + `adb forward` 启动 Android `MediaCodec` H.264 硬件编码视频流（同时兼容 `scrcpy >= 5.0` 的 `send_stream_meta` + Session 包协议与 `<= 4.x` 协议，启用 `cleanup=false`、`TCP_NODELAY` 与 `low-latency=1,i-frame-interval=2`），经 `WS /local/remote/ws` 将配置帧与关键/普通帧推送给浏览器，并配合 `ws_per_message_deflate=False` 与串行会话锁消除切清晰度竞态与掉帧。
  - 免权限低延迟 UHID 操控 (`uhid.py`)：通过 `scrcpy-server` 控制通道注册内核级虚拟键盘/绝对触控笔/滚轮鼠标/导航键（绕过 HyperOS `INJECT_EVENTS` 限制），支持横竖屏旋转逆变换、实时 hover 光标同步、滚轮滚动与 6 键无冲长按；同时为快照流与 MCP `ddbg_input` 补充 `check_input_permission()` 显式报错。
  - 兼容兜底与体验优化：支持 `screencap` 快照帧流降级；前端 `RemoteScreenPanel.tsx` 基于 WebCodecs `VideoDecoder` + `requestAnimationFrame` 最新帧合并渲染，并修复纯中文应用名上传校验（`Sidebar.tsx` 生成稳定 ASCII 应用名）。

**阶段交付标准**：局域网内打开 `ddbg ui` 即可在浏览器同屏远程操控真机并查看日志；外部 AI Agent 接入 `ddbg mcp` 后可自主完成状态巡检、推包、运行、截屏、输入交互与日志归因，与人类共享同一套运行状态。

---

### Phase 2.6：DroidDeck 独立虚拟屏远控模式（路线 A 实施计划，预计 0.5 ~ 1 天）

目标：支持浏览器「只连 DroidDeck 桌面」，彻底摆脱手机主屏挖孔/状态栏/手势条/旋转偏移干扰，并让手机物理屏幕可独立使用或息屏。

> **架构选型依据（REDMI K80 Android 16 / HyperOS 实机探测结论）**：
> - **选用路线 A（`scrcpy 5.0` 独立虚拟屏 `new_display` + UHID 独占绑定）**：实测 `new_display=1280x720/160` 可零配置创建纯净 16:9 虚拟屏（`rotation=0`、无挖孔），继续走高通 `c2.qti.avc.encoder` 硬件 H.264 编码不抢占 Wine/FEX CPU，且 `scrcpy 5.0.1` 自动将 UHID 虚拟键鼠独占绑定到该虚拟屏（`AssociatedDisplayUniqueIdByPort` 精确映射 `0..W × 0..H`），无需开启 HyperOS「USB 调试（安全设置）」。
> - **暂不采用路线 B（容器内 KDE Plasma 6 / PipeWire / VNC / RDP）**：Linux 容器内无高通硬编（Turnip 尚无 Vulkan Video 编码），ARM64 CPU 软编会与游戏抢占算力并加剧发热，且额外受 `xdg-desktop-portal-kde` 授权与安卓后台保活制约。

- [x] **2.6.1 后端虚拟屏流与 App 拉起 (`remote.py` + `uhid.py` + `server.py`)**
  - `stream_scrcpy_h264()` 新增 `display_mode: Literal["mirror", "virtual"] = "mirror"`、`virtual_size: str = "1280x720/160"` 与 `start_app: str | None = None` 参数；虚拟屏模式传 `new_display=<W>x<H>/<DPI>` 与 `vd_destroy_content=false`（断连不强杀 DroidDeck 会话）。
  - 在 `ScrcpyUhidController` 中支持发送 scrcpy `TYPE_START_APP (16)` 控制消息，在虚拟屏就绪后一键拉起/迁入 `com.droiddeck.launcher`，并强制 `rotation=0` 跳过主屏旋转查询。
  - `WS /local/remote/ws` 新增查询参数 `display=mirror|virtual` 与 `virtual_res=1280x720|1600x900|1920x1080`，并在 `StreamMeta` 中回传 `display_mode` 与虚拟屏 `display_id`。
- [x] **2.6.2 Web 端画面模式切换与快捷操作 (`RemoteScreenPanel.tsx`)**
  - 远控工具栏新增画面模式切换开关：**「DroidDeck 虚拟屏 (16:9)」** 与 **「手机主屏镜像」**（切换时自动复用串行锁平滑重建会话）。
  - 虚拟屏模式下画质档位自动切换为 16:9 分辨率选项（`1280×720 / 60fps`、`1600×900 / 60fps`、`1920×1080 / 60fps`），并提供「重新拉起 DroidDeck」快捷按钮。
  - 若手机主屏此前已启动旧比例的 `kwin_wayland` 会话，在状态提示中给出“如需充满 16:9，可在虚拟屏内重启一次桌面会话”的友好提示。
- [x] **2.6.3 单元测试与真机验收 (`tests/test_remote.py`)**
  - 补充 `new_display` 启动参数构造、`TYPE_START_APP` 编码与 `display=virtual` 强制 `rotation=0` 单测。
  - REDMI K80 真机端到端验证：虚拟屏拉起 DroidDeck（`SessionActivity` 独立迁移至 `1280×720` 虚拟屏，手机主屏自动保持桌面互不干扰）、UHID 中心点 `(0.5, 0.5)` 精确命中 `(640, 360)` 零误差、`1280×720` 虚拟屏 ↔ `1920×1080` 虚拟屏 ↔ `1280×576` 主屏镜像连续切换无崩溃且 `vd_destroy_content=false` 保活会话。

**阶段交付标准**：用户在 Web 端切到「DroidDeck 虚拟屏」即可获得纯净 16:9、高通硬编 60fps、光标 1:1 精准对齐的独立 DroidDeck 桌面，且手机主屏互不干扰。

---

### Phase 3：批量自动化回归 + 无线模式 + Decky 插件化（预计 2 ~ 3 天，按需迭代）

目标：从“单次交互调试工具”升级为“自动化兼容性测试与 Game Mode 原生联调平台”。

- [x] **3.1 `ddbg batch` 批量测试与可视化报告 (`batch.py`)**
  - 支持目录/多文件/通配符（`ddbg batch ./suite/*.exe`）及 YAML/JSON 测试清单（参考 `tests/fixtures/sample_batch.yaml`），支持按用例配置参数、预设、环境变量、Prefix 模板（`batch_{id}`）、超时、日志正则断言（`expect_patterns`/`forbid_patterns`）及判定策略（`exit_zero` 适用于 CLI、`stay_alive` 适用于 GUI/3D 程序），并支持 `--only`、`--fail-fast`、`--open`。
  - 对 `stay_alive` 类程序：在 PC 端监控稳定运行满阈值后，先调用 `adb exec-out screencap -p [-d <display_id>]` 保存运行期画面截图，再调用 `kill_run` 安全强杀并归档全量日志与自动归因结果（同时向 Agent 注入兜底超时防孤儿进程）。
  - 自动输出 **Markdown 报告**（`report.md`）、**自包含单文件 HTML 报告**（`report.html`，内嵌 Base64 截图缩略图与点击放大 Lightbox、状态筛选、关键字搜索、耗时统计、归因建议与错误片段折叠）及机器可读 `report.json`；补充 `tests/test_batch.py` 端到端测试。
- [x] **3.2 局域网安全模式与高级执行模式**
  - 完善 `--lan` 模式：Agent (`v0.2.0`) 绑定非回环地址时自动强制生成一次性 Bearer Token，探测并输出本机局域网 IP 与 PC 端一键 `ddbg connect http://<ip>:18080 --token <token>` 指引，并在 `/api/info` 回传 `lan_mode`/`lan_ips`/`wrappers`/`supports_tar_upload` 能力标志；同步新增 `POST /api/runs/kill-all` 与 `ddbg kill --all`。
  - 大型目录同步加速：Agent 新增流式安全解压接口 `POST /api/apps/{app}/upload-tar`（拒绝路径穿越、绝对路径与软硬链接）及 `POST /api/apps/{app}/import-tar`；PC 端实现零临时文件精确 `Content-Length` PAX tar 流式打包，支持 `ddbg push --transport auto|files|tar|adb`（`auto` 针对 `≥20` 文件或 `≥64MB` 自动切 `.tar` 流，`adb` 走 `adb push` 到 `/sdcard/Download/DroidDeck-Bridge/.staging` 再本地高速解包）。
  - 新增包装运行模式：Agent 自动探测容器内 `gamescope` 与 Steam Linux Runtime（`sniper`/`soldier`/`run.sh`），`POST /api/runs`、`ddbg run`、`ddbg batch` 与 MCP `ddbg_run` 统一支持 `--wrap direct|gamescope|steam-runtime` 与 `--wrap-arg`；补充 `tests/test_phase32.py` 端到端测试。
- [x] **3.3 Decky Loader 插件封装 (`decky-plugin/`)**
  - 已将 `dd_agent.py` 封装为标准 Decky Loader (`api_version: 1`) 插件（`decky-plugin/main.py` + `src/index.tsx` + `rollup.config.js` + `scripts/build_package.py` + `docs/decky-plugin.md`），在 DroidDeck Game Mode 侧边栏直接提供：
    - 一键启动 / 停止联调服务与随 Decky 自动启动开关
    - USB 本地模式 / Wi-Fi 局域网模式无缝切换（实时展示本机 IP、Bearer Token 与 PC 端 `ddbg connect` 命令，支持热刷新 Token）
    - 实时状态、活跃/累计任务数与可用 Proton / Wrapper 展示
    - 一键强杀全部测试残留 Wine/FEX 进程（清理活跃任务 + 全部 Prefix `wineserver -k`）
  - 已完成 TypeScript 校验、Rollup 打包（`dist/index.js`）与可安装 ZIP 构建脚本，并补充 `tests/test_decky_plugin.py` 端到端测试。

**阶段交付标准**：一键批量跑完多类 `.exe` 并产出图文兼容性报告；在 Game Mode 下无需切换桌面模式即可通过 Decky 侧边栏开启 PC 联调。

---

## 五、测试策略与风险防控

| 维度 | 具体措施 |
| :--- | :--- |
| **无真机自动化测试** | 使用 `pytest` + `dd_agent.py --mock` 覆盖同步算法、协议接口、路径安全校验、进程组清理、归因规则库（使用真实 Proton 日志样本 `tests/fixtures/`）。 |
| **真机黄金验证集** | 准备 3 类最小样本每次发版验证：① 控制台 CLI `.exe`（验证 stdout/退出码）；② 普通 Win32/Qt GUI `.exe`（验证 DISPLAY/投屏/强杀）；③ 轻量 DX11/Vulkan 图形测试 `.exe`（验证 Turnip/DXVK 环境还原）。 |
| **大日志防内存爆炸** | Agent 端内存仅保留最近 N 行环形缓冲供断线重连，全量日志直接流式写盘；Web 端使用虚拟滚动列表，单次下载完整文件不撑爆浏览器内存。 |
| **防误删与安全边界** | Agent 严格限定所有读写删除操作仅允许落在配置的 `workspace` 根目录内（`Path.resolve()` 前缀校验），默认仅监听 `127.0.0.1`。 |
| **残留进程兜底** | 任务超时、客户端 `Ctrl+C`、Agent 退出（`atexit`/信号处理）三处均触发进程组清理 + `wineserver -k`。 |

---

## 六、待确认决策项

在正式进入 **Phase 0 / Phase 1** 前，需确认以下 2 项：

1. **Web 前端技术栈偏好**：Web 控制台（Phase 2）采用 **Vite + React + TypeScript**（打包静态资源内嵌进 Python 包，用户运行无需 Node），还是 **纯零构建单页 HTML/JS**？
2. **启动顺序**：先连接 DroidDeck 设备完成 **Phase 0（安装 `adb` + 5 分钟真机自检）**，还是先基于 `--mock` 模式直接开始 **Phase 1 代码开发**？
