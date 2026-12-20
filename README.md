# DroidDeck-PC-Bridge (DDPB)

> 面向 **DroidDeck（Android / Linux ARM64 Proton & Wine 容器）** 的跨设备 Windows `.exe` 联调桥接工具与设备端独立启动器。
>
> 在 Windows PC 上完成推包、调参、实时日志/logcat 排障、低延迟远程操控与 AI Agent (MCP) 协同定位，调通后一键保存到手机，**脱离 PC 即可在 DroidDeck 桌面直接启动运行**。

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Local_Bridge-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/Web_UI-React_%2B_Vite-61DAFB?logo=react&logoColor=black)
![MCP](https://img.shields.io/badge/AI_Agent-MCP_Server-7C3AED)
![Platform](https://img.shields.io/badge/Target-DroidDeck_%2F_Proton_ARM64EC_%26_FEX-FF6F00)

---

## 核心特性

- **USB 与纯 Wi-Fi 局域网双模连接**：支持 USB `adb forward` 免鉴权本地直连，也支持纯局域网（`--lan`）无线联调（自动生成一次性 Bearer Token 并打印现成 `ddbg connect` 命令）。
- **高速增量推包与流式 Tar 传输**：按 SHA-256 增量同步；大文件夹自动切换零临时文件 PAX 流式 Tar 推送（局域网实测可达 ~18 MB/s），无文件数量上限，也可通过 ADB 中转导入。
- **Web 调试控制台 + 低延迟远程操控（`ddbg ui`）**：
  - 浏览器内一站式管理应用、Proton 版本（自动优先原生 ARM64EC）、隔离 Wine Prefix、调试预设（`DXVK` / `WineD3D` / `WINEDEBUG`）与环境变量。
  - 内置基于 `scrcpy` + WebCodecs H.264 与 UHID 虚拟键鼠的远程画面操控，支持直连 DroidDeck 会话窗口、同步查看实时运行日志与 Android `logcat`。
- **手机端「联调助手 & 独立 Exe 启动器」**：
  - 专为 DroidDeck KDE 桌面打造的常驻应用（自动适配 Qt / Tkinter / 内置本地 WebApp），一键切换 LAN/USB 服务模式。
  - PC 端调通后点击 **「📌 存到手机」**（或 `ddbg profile save`），即可将 Proton 版本、Prefix、启动参数、环境变量与 Wrapper 固化到手机；后续**无需连接 PC** 即可在手机端直接启动，或生成独立桌面 `.desktop` 快捷方式。
- **内置规则归因分析引擎（`ddbg analyze`）**：自动识别缺失 DLL、`0xc000007b`（ARM64EC 与 x86-64/FEX Prefix 架构混用）、Vulkan / VKD3D / DXVK 驱动报错、.NET 运行时异常等常见问题并给出修复建议。
- **MCP AI Agent 协同排障（`ddbg mcp`）**：内置标准 stdio MCP 服务端（16 个工具），支持 Antigravity、Claude Code、Cursor 等 AI 客户端直接读写设备状态、推包运行、抓日志与 `logcat`、截屏看画面、操控输入并保存启动项。
- **批量自动化回归测试（`ddbg batch`）**：支持 YAML/JSON 清单批量验证多个 `.exe`（支持 CLI `exit_zero` 与 GUI `stay_alive` 截屏验收），自动生成 Markdown 与单文件自包含 HTML 报告。
- **Decky Loader 插件与快捷脚本**：提供 `decky-plugin/` 与 `droiddeck/*.sh` 便捷控制脚本。

---

## 系统架构

```mermaid
flowchart LR
    subgraph PC["Windows PC 端"]
        CLI["ddbg CLI / Batch"]
        WEB["Web 控制台 (React + Vite)"]
        SRV["本地桥接服务 (FastAPI + scrcpy/UHID)"]
        MCP["MCP Server (AI Agent 接入)"]
        WEB <--> SRV
        CLI --> SRV
    end

    subgraph LINK["USB (adb forward) / Wi-Fi LAN (HTTP + Bearer Token + 无线 ADB)"]
        NET(("127.0.0.1:18080<br/>或 LAN:18080"))
    end

    subgraph PHONE["Android 手机 · DroidDeck Linux 容器"]
        APP["DroidDeck 联调助手 & Exe 启动器<br/>(dd_bridge_app.py)"]
        AGENT["Device Agent (dd_agent.py v0.3.0)"]
        STORE["工作区 (~/.local/share/dd-bridge)<br/>apps / prefixes / runs / profiles.json"]
        PROTON["DroidDeck-Proton (ARM64EC / FEX)<br/>+ Turnip Vulkan / gamescope"]
        APP --- AGENT
        AGENT --> STORE
        AGENT --> PROTON
    end

    SRV <--> NET
    CLI <--> NET
    MCP <--> NET
    NET <--> AGENT
```

---

## 快速开始

### 1. 环境准备

- **PC 端（Windows）**：
  - Python `3.10+`（推荐使用 [`uv`](https://docs.astral.sh/uv/)）
  - Android Platform Tools（`adb`）
  - 可选：`scrcpy`（用于 Web 端 H.264 低延迟远程操控画面）
- **手机端**：
  - 已安装并可正常进入 **DroidDeck** 桌面模式（`com.droiddeck.launcher`，内含 `python3` 与 `DroidDeck-Proton`）

### 2. 安装 PC 端 `ddbg`

```powershell
git clone https://github.com/Nonameplz/DroidDeck-PC-Bridge.git
cd DroidDeck-PC-Bridge

# 方式一（推荐）：使用 uv 全局安装可编辑 CLI（任意目录可直接运行 ddbg）
uv tool install --editable .\pc
uv tool update-shell

# 方式二：仅在项目虚拟环境中安装
uv venv .\pc\.venv
uv pip install --python .\pc\.venv\Scripts\python.exe -e .\pc[dev]
```

### 3. 一键下发并安装手机端应用

保持手机通过 USB 或无线 ADB 连接到 PC，在仓库根目录执行：

```powershell
# 将 agent/dd_agent.py 及 droiddeck/* 推送到手机 /sdcard/Download/DroidDeck-Bridge/
ddbg deploy
```

随后在手机 **DroidDeck 桌面模式终端** 中二选一启动：

- **推荐：安装为桌面常驻应用「DroidDeck 联调助手 & Exe 启动器」**（会在桌面生成图标，后续直接双击打开即可开关 LAN/USB 服务与离线启动 `.exe`）：
  ```bash
  bash ~/Storage/Download/DroidDeck-Bridge/install_desktop_app.sh
  ```
- **或者直接在终端运行 Agent**：
  ```bash
  # USB 本地模式（仅监听 127.0.0.1:18080，免鉴权）
  python3 ~/Storage/Download/DroidDeck-Bridge/dd_agent.py

  # Wi-Fi 局域网模式（自动生成 Token 并打印 PC 连接命令）
  python3 ~/Storage/Download/DroidDeck-Bridge/dd_agent.py --lan
  ```

### 4. 连接设备并打开 Web 调试控制台

```powershell
# 局域网无线连接（将 IP、Token 和手机无线调试端口替换为实际值）
ddbg connect http://192.168.x.x:18080 --token <TOKEN> --adb-port <无线ADB端口>

# 若使用 USB 线连接，直接体检（自动建立 adb forward tcp:18080 tcp:18080）
ddbg doctor

# 启动本地 Web 调试控制台并自动打开浏览器
ddbg ui --open
```

---

## 常见使用场景

### 场景 A：Web UI 调通后保存为手机独立启动项

1. 推送应用到手机：
   - 单个 `.exe`、小型目录或 `.zip` 可直接在 Web UI 拖拽上传；
   - **超过 1000 个文件或体积较大的游戏目录**，建议用 CLI 走流式 Tar 高速推送：
     ```powershell
     ddbg push "C:\path\to\YourGame" --app YourGame
     ```
2. 在 Web UI 中选择应用与 `.exe`，按需调整 Proton 版本、启动参数、环境变量或调试预设，启动并通过远程画面与实时日志确认正常运行。
3. 点击 **「📌 存到手机」**（或执行 `ddbg profile save`）保存当前配置。
4. 之后断开 PC，在手机桌面打开 **「DroidDeck 联调助手 & Exe 启动器」** 切到「Exe 启动器」标签即可直接启动，还可点击 **「创建桌面快捷方式」** 为该游戏生成独立桌面图标。

### 场景 B：命令行快速调试与日志归因

```powershell
# 推送并运行（支持附加调试预设与自定义环境变量）
ddbg push .\demo --app demo
ddbg run demo/game.exe --preset dxvk-debug --env WINEDEBUG=+err --wrap gamescope

# 对最近一次运行日志执行规则归因分析
ddbg analyze <run_id>

# 管理隔离 Wine Prefix（x86-64 FEX 与 ARM64EC 务必分 Prefix 使用）
ddbg prefix list
ddbg prefix reset x64
```

### 场景 C：接入 AI Agent（MCP）协同排障

在支持 MCP 的客户端配置文件中加入：

```json
{
  "mcpServers": {
    "droiddeck-bridge": {
      "command": "ddbg",
      "args": ["mcp"]
    }
  }
}
```

可用安全开关：`--no-input`（禁用屏幕点击/键盘输入）、`--read-only`（只读排障模式）。完整说明见 [docs/mcp-setup.md](docs/mcp-setup.md)。

### 场景 D：自动化批量回归测试

```powershell
# 按 YAML 清单批量运行并输出 Markdown + 自包含 HTML 报告（含截屏）
ddbg batch tests/fixtures/sample_batch.yaml --out reports/
```

---

## CLI 命令速查

| 命令 | 说明 |
| :--- | :--- |
| `ddbg doctor` | 全链路体检（PC ADB、端口转发、Android 幽灵进程限制、Agent 连通性与 Proton 环境） |
| `ddbg deploy` | 一键下发 `dd_agent.py` 与桌面启动器脚本至手机存储目录 |
| `ddbg connect` | 切换并保存局域网 Agent 地址 / Token / 无线 ADB（或重置回 USB 模式） |
| `ddbg ui` | 启动本地 FastAPI 桥接服务与 Web 调试控制台（支持 `--open` 自动打开浏览器） |
| `ddbg push` | 增量推送 `.exe` 或目录到手机工作区（支持 `--transport auto\|files\|tar\|adb`） |
| `ddbg run` | 调用手机端 Proton 运行 `.exe` 并实时彩色流式输出日志（支持 `--preset` / `--wrap`） |
| `ddbg kill` | 强杀指定活跃任务（`--all` 清理全部任务与残留 Wine/FEX 进程） |
| `ddbg analyze` | 对本地日志文件或远端 `run_id` 执行规则归因诊断 |
| `ddbg presets` | 查看内置调试环境变量预设（`standard` / `wine-debug` / `dxvk-debug` / `wined3d-fallback` / `no-esync-fsync`） |
| `ddbg profile` | 管理手机端保存的 Exe 启动器配置（`list` / `save` / `launch` / `rm`） |
| `ddbg batch` | 执行批量回归测试清单并生成 Markdown / HTML / JSON 报告 |
| `ddbg mcp` | 启动标准 MCP stdio 服务端供 AI Agent 联调 |
| `ddbg apps` | 查看或删除手机工作区已上传的应用 |
| `ddbg prefix` | 列出、重置或删除隔离 Wine/Proton Prefix |
| `ddbg runs` | 查看历史运行记录 |
| `ddbg config` | 查看或更新本机配置（`~/.ddbg/config.json`） |
| `ddbg version` | 输出当前版本号 |

---

## 项目目录结构

```text
DDPB/
├── agent/                  # 手机端零依赖 HTTP/SSE Agent（仅用 Python 标准库）
│   └── dd_agent.py
├── droiddeck/              # DroidDeck 桌面常驻应用（联调助手 & Exe 启动器）及控制脚本
│   ├── dd_bridge_app.py
│   ├── install_desktop_app.sh
│   ├── install_decky_plugin.sh
│   └── dd_bridge_*.sh
├── pc/                     # PC 端 Python 包（ddbg CLI、FastAPI 桥接、MCP、Batch、scrcpy/UHID）
│   ├── pyproject.toml
│   └── src/ddbg/
│       ├── cli.py          # Typer CLI 入口
│       ├── server.py       # 本地 Web 控制台与远控 WebSocket 服务
│       ├── client.py       # Device Agent HTTP/SSE 客户端
│       ├── sync.py         # 增量同步与零临时文件流式 Tar 打包
│       ├── remote.py       # scrcpy 视频流与会话管理
│       ├── uhid.py         # UHID 虚拟键鼠输入控制
│       ├── analyzer.py     # 规则日志归因分析引擎
│       ├── batch.py        # 批量回归执行器与 HTML/MD 报告生成
│       ├── mcp_server.py   # MCP AI Agent 服务端
│       └── static/         # 内嵌编译好的前端静态资源
├── web/                    # Web 控制台前端源码（React + TypeScript + Vite）
├── decky-plugin/           # Decky Loader 插件源码与打包脚本
├── tests/                  # pytest 自动化测试套件
└── docs/                   # 架构、协议与部署文档
```

---

## 开发与测试

```powershell
# 运行全部后端/Agent/MCP/Batch/启动器单元测试
.\pc\.venv\Scripts\pytest.exe -c pc\pyproject.toml -v

# 本地开发或重新构建 Web 控制台（产物自动输出至 pc/src/ddbg/static/）
npm --prefix web install
npm --prefix web run build

# 打包 Decky Loader 插件
python decky-plugin/scripts/build_package.py
```

---

## 延伸文档

- [真机环境基线与部署指南](docs/device-setup.md)
- [通信协议与接口文档](docs/protocol.md)
- [MCP AI Agent 联调接入指南](docs/mcp-setup.md)
- [Decky Loader 插件与脚本说明](docs/decky-plugin.md)
- [分阶段开发计划](docs/development-plan.md)
- [DroidDeck-PC 跨设备联调可行性分析](DroidDeck-PC跨设备联调可行性分析.md)

---

## Contributors & 协同开发声明

本项目由人类开发者与 AI 助手协同完成：

| Contributor | 角色与贡献 |
| :--- | :--- |
| **[@Nonameplz](https://github.com/Nonameplz)** | 项目发起人、产品设计、真机环境搭建与实机验证 |
| **Gemini Neon** *(via Google Antigravity)* | AI Co-Author —— 架构设计、Agent / CLI / Web 控制台 / MCP / Exe 启动器开发、实机排障与文档编写 |

> **AI 协同开发声明**：本仓库中的大部分代码、测试套件与技术文档均在 **Gemini Neon**（Google Antigravity）的深度协作下完成，并经由真机实测与人工验收。
