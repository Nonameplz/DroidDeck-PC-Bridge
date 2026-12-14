# DroidDeck ⇄ PC 跨设备联调（Proton 运行 `.exe` 测试平台）可行性分析

> **文档日期**：2026-12-14  
> **目标场景**：利用已有安装 DroidDeck 的安卓设备作为真实执行节点，在 Windows PC 上通过 **Web 控制台 + CLI 命令行工具** 两种形态，远程推送、运行、调试各类 Windows `.exe` 程序在 DroidDeck（SteamOS / Proton / FEX / Turnip）环境下的兼容性与报错信息。

---

## 一、总体结论摘要

**结论：高度可行（强烈推荐落地），全程免 Root，MVP 阶段 1 天内即可跑通闭环。**

相较于在 x86 PC 上通过模拟器/容器强行模拟 ARM64 环境，**“真机跑 Proton + PC 端远控与日志分析”** 是目前准确度最高、工程成本最低的方案：

| 方案对比 | 环境保真度（Proton + FEX + Turnip） | 运行性能 | 搭建难度 | 3D/GUI `.exe` 支持 | 综合推荐度 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **本方案：DroidDeck 真机 ⇄ PC 跨设备联调** | **100%（完全真实）** | **原生真机速度** | 低（免 Root，单脚本启动） | 完整支持（配合 `scrcpy` 投屏交互） | **★★★★★（首选）** |
| PC 端 WSL2 + x86 GE-Proton | 中（缺 FEX 与 Turnip 层） | 高 | 低 | 仅验证通用 Wine/DXVK 层 | ★★★☆☆（辅助预检） |
| PC 端 WSL2 + QEMU ARM64 容器 | 较高（有 FEX，无 Turnip） | 极低（双层转译） | 中高 | 极差（仅软件渲染） | ★★☆☆☆（无真机备选） |
| PC 端商业安卓模拟器装 DroidDeck | 不可用（x86 + 无 Turnip） | 易崩溃/黑屏 | 高 | 基本不可用 | ★☆☆☆☆（不推荐） |

---

## 二、需求盘点与目标边界

结合当前条件与需求，系统需满足以下 4 个核心目标：

1. **硬件前提**：已有可运行 DroidDeck 的安卓设备（无需 Root，支持 USB 连接 PC 或处于同一局域网）。
2. **双端交互形态（同一协议支撑）**：
   * **Web 控制台**：面向可视化单次调试（拖拽上传 `.exe`/文件夹、勾选环境变量预设、实时彩色日志、一键重置 Prefix、强杀进程）。
   * **CLI 命令行工具**：面向开发迭代与自动化批量测试（集成到编译后脚本、命令行传参、批量跑多个 `.exe` 并自动生成兼容性报告）。
3. **测试对象泛化**：同时覆盖三类 `.exe`：
   * 命令行/无头工具（CLI、脚本打包程序、服务端组件）
   * 普通桌面 GUI 软件（Win32、.NET、Electron、Qt、安装器等）
   * 图形/3D 程序与游戏（DirectX 9/10/11/12、OpenGL、Vulkan）
4. **核心调试能力**：推包同步、环境还原、自定义 Proton 参数、实时日志回传、错误自动归因、Prefix 隔离与清理。

---

## 三、官方 GitHub 现状核查（避免重复造轮子）

在开工前已核查 **`Droid-Deck/DroidDeck`** 官方仓库、发布页及文档（`droid-deck.dev` / `droiddeck.app`），结论如下：

* **官方暂无现成的“PC → DroidDeck 远程跑 `.exe` / Proton 跨设备联调”工具。**
* 仓库中与“PC / 调试 / 跨设备”相关的现有功能仅包括：
  1. **`tools/` 目录下的本地开发脚本**（`build_local.sh`、`deploy_local.sh`、`test_local`、`run_windows.ps1`）：仅用于编译/部署 DroidDeck APK 本体及运行项目自身测试，并非用于远程调试 Proton `.exe`。
  2. **ADB / 无线调试助手**：主要用于关闭 Android 12+ 幽灵进程限制（`max_phantom_processes`）以及导出日志提 Issue。
  3. **Steam Remote Play**：方向相反（从 PC 串流游戏到掌机玩），无法满足“真机跑 Proton、PC 控调试”的需求。
  4. **同名项目区分**：GitHub 上另有 `Dhiva-Labs/DroidDeck`，是 Linux 桌面端通用 ADB 图形管理工具，与本项目无关。
* **额外利好（架构扩展性）**：DroidDeck 原生支持 **Linux 桌面模式终端** 以及 **Decky Loader 插件体系**。这意味着 MVP 阶段可在桌面终端零改造起脚本，进阶阶段还可将设备端 Agent 封装为 **Decky Loader 插件**，在 Game Mode 侧边栏直接一键开关 PC 联调服务，无需频繁切换桌面模式。

---

## 四、DroidDeck 底层机制与免 Root 约束分析

### 1. DroidDeck 执行链路拆解

在 DroidDeck 中，一个 Windows `.exe` 的实际执行链路为：

```text
Android 系统宿主
  └── PRoot Linux 容器（或新版本支持的无 proot 原生用户态模式）
        └── Steam 兼容工具目录（compatibilitytools.d/DroidDeck-Proton 或 DroidDeck-Bionic）
              ├── Python 3 入口脚本（proton run <target.exe>）
              ├── Wine（ARM64EC / WoW64）+ FEX-Emu（x86/x64 → ARM64 指令转译）
              ├── 图形翻译层（DXVK / VKD3D-Proton → Vulkan）
              └── Vulkan 驱动（Turnip，由 VK_ICD_FILENAMES 指定 freedreno_icd.json）
                    └── 显示合成层（Gamescope / Desktop Mode KDE Plasma）
```

### 2. 免 Root 穿透沙盒的可行性原理

* **约束**：在未 Root 的安卓设备上，PC 端通过 `adb shell` 无法直接访问 DroidDeck 的应用私有目录（`/data/data/<package>`），也不能从外部直接 `chroot`/`proot` 进容器内部执行命令。
* **可行解法**：
  1. 在 DroidDeck 内部的 **桌面模式终端**（或通过一个自定义快捷方式）启动一个轻量 **设备端 Agent（`dd-agent`）**，监听 `127.0.0.1:18080`。
  2. PC 端通过 USB 数据线执行 `adb forward tcp:18080 tcp:18080`（或同 Wi-Fi 下连接设备局域网 IP + Token）。
  3. 由于 `adb forward` 转发的是设备本机回环端口（`localhost`），它**天然穿透安卓应用沙盒且不需要 Root 权限**，同时走 USB 传输稳定、高速、免受局域网隔离影响。

---

## 五、系统架构设计（一套后端协议支撑 Web + CLI）

为避免 Web 端和 CLI 端重复开发逻辑，建议采用 **“设备端 Agent + PC 端核心服务/CLI + 嵌入式 Web UI”** 的三层结构：

```mermaid
flowchart LR
    subgraph PC["Windows PC 端"]
        CLI["CLI 工具 (ddbg)"]
        WEB["浏览器 Web 控制台 (内置前端)"]
        CORE["PC 端本地桥接层 (HTTP/WS + ADB/scrcpy 联动)"]
        CLI --> CORE
        WEB --> CORE
    end

    subgraph LINK["传输通道 (免 Root)"]
        USB["首选: USB + adb forward (127.0.0.1:18080)"]
        WIFI["备选: 局域网 Wi-Fi (IP:18080 + Token)"]
    end

    subgraph DEVICE["安卓真机 (DroidDeck 容器内)"]
        AGENT["轻量 Agent (dd-agent, Python 3 / Go)"]
        ENV["环境快照模块 (VK_ICD / DISPLAY / FEX / STEAM)"]
        RUNNER["Proton Runner (隔离 Prefix + 进程组管理)"]
        PROTON["DroidDeck-Proton + FEX + Turnip"]
        AGENT --> ENV
        AGENT --> RUNNER
        RUNNER --> PROTON
    end

    CORE <--> USB
    CORE <--> WIFI
    USB <--> AGENT
    WIFI <--> AGENT
```

### 1. 设备端 Agent（`dd-agent`）技术选型

| 选型方案 | 优势 | 劣势 | 建议阶段 |
| :--- | :--- | :--- | :--- |
| **Python 3（标准库为主 / 极简依赖）** | DroidDeck 内置 Python 3（Proton 本身即依赖 Python 3），**零编译、复制即跑、改代码极快** | 并发性能弱于 Go（但单机调试场景完全够用） | **MVP 首选** |
| **Go 交叉编译 ARM64 单文件** | 单一可执行文件、无依赖、原生支持高并发 WebSocket 与大文件流式上传 | 需交叉编译测试（注意 Android/proot 下 `CGO_ENABLED=0`） | 进阶稳定版可选 |

> **关键结论**：MVP 阶段采用 **Python 3**，可直接在真机端秒级部署，无需配置交叉编译工具链。

### 2. 核心接口协议设计（REST + WebSocket / SSE）

设备端 Agent 暴露统一 API，PC 端的 **CLI** 与 **Web 控制台** 共享同一套接口：

| 能力域 | 接口示例 | 说明 |
| :--- | :--- | :--- |
| **环境探测** | `GET /api/info` | 返回设备架构、可用 Proton 列表（扫描 `compatibilitytools.d`）、当前 `DISPLAY`/Turnip ICD/FEX 状态 |
| **环境快照** | `POST /api/env/snapshot` | 导入/读取从 DroidDeck 真实会话抓取的环境变量快照 |
| **文件同步** | `POST /api/apps/{name}/upload` | 支持单 `.exe` 或 `.zip`/`.tar` 增量同步（按路径+SHA256 跳过未变动文件） |
| **运行任务** | `POST /api/runs` | 指定应用名、相对 `.exe` 路径、启动参数、Proton 版本、Prefix 模式、附加环境变量（`WINEDEBUG`、`PROTON_LOG` 等） |
| **实时日志** | `WS /api/runs/{id}/stream` | 实时流式推送 `stdout`、`stderr`、`PROTON_LOG` 增量内容与进程退出状态 |
| **进程控制** | `POST /api/runs/{id}/kill` | 终止整个进程组（`killpg`）并调用 `wineserver -k`，彻底清理残留 Wine/FEX 进程 |
| **Prefix 管理** | `DELETE /api/prefixes/{name}` | 删除或重建独立 Wine Prefix，支持注入 `WINEDLLOVERRIDES` |

### 3. PC 端双形态交互设计

#### 形态 A：CLI 工具（`ddbg`）—— 适合脚本化与批量回归
```bash
# 1. 自动建立 USB adb forward 并检测真机 Agent 与 Proton 列表
ddbg doctor

# 2. 推送本地目录或单个 exe 到真机测试区（支持增量同步）
ddbg push ./build/my_tool.exe --app my_tool

# 3. 使用指定 Proton 远程运行并实时在当前终端打印彩色日志
ddbg run my_tool/my_tool.exe \
  --proton "DroidDeck-Proton" \
  --env PROTON_LOG=1 \
  --env WINEDEBUG=+err,+loaddll \
  --timeout 60

# 4. 批量测试一个目录下的多个 exe，自动生成 Markdown 兼容性报告
ddbg batch ./test_suite/*.exe --report ./compat_report.md

# 5. 一键拉起本地 Web 控制台
ddbg ui --port 8088
```

#### 形态 B：Web 控制台（`ddbg ui`）—— 适合日常交互式排错
* **设备状态栏**：显示 USB/Wi-Fi 连接状态、设备 CPU/内存占用、已识别的 `DroidDeck-Proton` 版本列表。
* **推包与配置区**：支持拖拽 `.exe` 或文件夹上传；提供常用调试开关一键勾选（`PROTON_LOG=1`、`WINEDEBUG=+err`、`WINEDEBUG=+loaddll`、`DXVK_HUD=full`、`PROTON_USE_WINED3D=1`、`PROTON_NO_ESYNC=1` 等）以及自定义环境变量表格。
* **三栏实时日志与诊断区**：
  * 实时输出流（支持关键字过滤、按 `err:` / `fixme:` / `warn:` 级别筛选、一键导出 `.log`）
  * **自动报错归因面板**：基于规则匹配自动提示常见失败原因（缺 `vcruntime`/`mfc`/`d3dcompiler` 等 DLL、.NET Framework 缺失、Vulkan 设备初始化失败、`SIGKILL(137)` OOM/杀后台、`SIGSEGV(139)` FEX 或内存越界崩溃）。
* **真机联动按钮**：一键调用本机 `scrcpy` 弹出真机画面窗口；一键切换显示 `adb logcat` 过滤流。

---

## 六、关键技术点可行性逐项评估

| 评估项 | 可行性 | 实现机制 | 潜在难点 | 应对方案 |
| :--- | :---: | :--- | :--- | :--- |
| **1. 免 Root 通信** | **高** | 容器内监听 `127.0.0.1` + PC 端 `adb forward` | 拔线或切换 Wi-Fi 需重连 | PC 端桥接层内置自动检测与断线重连（自动补发 `adb forward`） |
| **2. 100% 还原 DroidDeck 环境** | **高** | 在真实会话中导出环境快照，Runner 启动时加载 | 直接在普通终端跑可能漏掉 `VK_ICD_FILENAMES`、`FEX_*`、路径变量 | 提供一次性 **Env Capture Wrapper**：临时挂在某个 Steam/DroidDeck 启动项上跑一次，自动 dump 完整环境 JSON |
| **3. 各类 `.exe` 兼容性覆盖** | **高** | 统一经由 `proton run <exe>` 启动 | GUI/3D 程序需要显示会话，CLI 程序需捕获标准输出 | 区分 `gui`（复用当前 Desktop/Gamescope `DISPLAY`/`WAYLAND_DISPLAY`）与 `headless` 模式（可选虚拟显示 `Xvfb`） |
| **4. 实时日志与 Proton 排错** | **高** | 管道捕获 `stdout`/`stderr` + 异步 tail `steam-*.log` | `PROTON_LOG=1` 日志量大（可能达数十 MB） | WebSocket 端做行缓冲与关键字级别筛选，完整日志异步落盘并支持按需下载 |
| **5. 进程清理与 Prefix 隔离** | **高** | 每个测试任务使用独立 `setsid` 进程组 + 独立 `STEAM_COMPAT_DATA_PATH` | Wine/FEX 衍生子进程较多，单 kill 父进程容易留僵尸进程 | 强杀时同时执行 `os.killpg(pgid, SIGTERM/SIGKILL)` + `wineserver -k` |
| **6. 真机画面操作与联动** | **高** | PC 端复用成熟开源工具 `scrcpy` + `adb logcat` | 自研视频推流开发成本过高且占真机 GPU | **不重复造轮子**，PC 端直接封装调用本机 `scrcpy`，低延迟且几乎不干扰 Turnip/Gamescope |
| **7. 批量 `.exe` 自动化回归** | **中高** | CLI 循环执行、记录退出码/耗时/首屏报错并生成报告 | GUI 程序不会自己退出，容易阻塞队列 | 支持 `--timeout` 超时自动截屏（`adb exec-out screencap`）+ 强杀并判定“成功驻留运行”还是“秒退崩溃” |

---

## 七、主要风险与规避策略

### 风险 1：Android 12+ 幽灵进程查杀（Phantom Process Killer）
* **现象**：运行 `.exe`（尤其是叠加 Wine + FEX + DXVK 多线程时）突然被系统以退出码 `137`（`SIGKILL`）强杀，或 Agent 自身在后台被干掉。
* **规避方案**：
  * PC 端 `ddbg doctor` 自动检测并可一键下发标准 ADB 修复命令（关闭幽灵进程限制）：
    ```bash
    adb shell device_config put activity_manager max_phantom_processes 2147483647
    adb shell settings put global settings_enable_monitor_phantom_procs false
    ```
  * 同时提醒用户在手机系统设置中关闭 DroidDeck 的电池优化限制。

### 风险 2：脱离 Steam 客户端直接调用 Proton 的行为差异
* **现象**：部分依赖 Steamworks API（`steam_api64.dll`）、Steam Runtime（`pressure-vessel`）或特定 Gamescope 合成行为的 `.exe`，直接命令行调用 `proton run` 的表现可能与在 Steam Game Mode 内启动略有不同。
* **规避方案**：
  * 默认补齐 `STEAM_COMPAT_CLIENT_INSTALL_PATH`、`STEAM_COMPAT_DATA_PATH`、`SteamAppId` 等核心变量。
  * 如需测试 Steam Runtime / Gamescope 完整链路，Agent 可额外支持 **“包装运行模式”**（自动检测并复用容器内的 `gamescope` 或 Steam Runtime 启动脚本）。

### 风险 3：大型 `.exe` 目录同步耗时
* **现象**：测试带大量资源文件的软件/游戏（几百 MB ~ 数 GB）时，如果每次全量上传会极度拖慢调试节奏。
* **规避方案**：
  * 实现基于 `相对路径 + 文件大小 + SHA256` 的**文件清单比对增量上传**，仅传输修改过的 `.exe`/`.dll`；
  * 走 USB `adb forward`（USB 3.0 实测可达几十~上百 MB/s），远快于普通 Wi-Fi；对于超大测试目录也可直接复用 `adb push` 到共享存储再由容器映射读取。

### 风险 4：跨设备远程执行的安全边界
* **现象**：Agent 具备文件写入和任意程序执行能力，若直接裸奔监听局域网 `0.0.0.0`，存在同局域网越权风险。
* **规避方案**：
  * **默认仅绑定 `127.0.0.1:18080`**（仅允许通过 USB `adb forward` 访问，天然依赖手机已开启并授权的 USB 调试）；
  * 仅当用户显式开启 `--lan` 局域网模式时才监听局域网，并强制要求每次启动生成随机 **Bearer Token** 鉴权。

### 风险 5：Linux 大小写敏感与 `proot` 路径性能
* **现象**：Windows `.exe` 加载依赖 DLL 或资源文件时对大小写不敏感，直接放某些目录或经 `proot` 路径映射后偶尔出现找不到文件或 I/O 卡顿。
* **规避方案**：
  * 测试文件统一落地到 DroidDeck 容器内推荐的高性能工作区（避免直接从性能较差的 Android FUSE `/sdcard` 路径原地执行）；
  * 在日志分析器中自动检测 `file not found` / `err:module:import_dll` 并提示路径与 DLL 依赖问题。

---

## 八、分阶段实施路线图

建议按 3 个阶段渐进落地，先跑通闭环再叠加体验：

### Phase 1：最小可用原型 MVP（预计 0.5 ~ 1 天）
* 设备端：单文件 Python 3 `dd-agent.py`（仅用标准库，零额外依赖）。
* PC 端：`ddbg` CLI 基础版（`doctor`、`push`、`run`、`kill`、`prefix reset`）。
* 能力闭环：USB `adb forward` 直连 → 推送单个 `.exe` → 调 `DroidDeck-Proton` 运行 → PC 终端实时流式看日志与退出码。

### Phase 2：Web 控制台 + 智能诊断（预计 1 ~ 2 天）
* PC 端新增 `ddbg ui`，内置轻量化 Web 控制台（无需安装 Node.js 即可运行，打包为静态资源由 PC 端本地服务托管）。
* 新增 **环境变量快照抓取器（Env Capture Wrapper）** 与预设模板（标准模式 / 详细 Wine 排错模式 / DXVK 排查模式）。
* 新增 **Proton 日志自动归因引擎**（自动提取缺失 DLL、未实现 API、Vulkan 报错、退出码含义）。
* 支持文件夹增量同步与多 Prefix 管理。

### Phase 3：高级联调、Decky 插件化与批量回归（按需扩展，1 ~ 2 天）
* 将设备端 `dd-agent` 封装为 **Decky Loader 插件**，支持在 DroidDeck 的 Game Mode 侧边栏一键启停联调服务并展示连接状态/Token，无需切回桌面模式。
* 集成 `scrcpy` 一键投屏按钮 + `adb logcat` 并行监控标签页。
* 支持 `ddbg batch` 批量跑 `.exe` 列表，结合超时自动截屏输出可视化 **Markdown / HTML 兼容性测试报告**。

---

## 九、开工前 5 分钟真机环境自检清单

在正式写代码前，建议先在 DroidDeck 终端和 PC 上快速确认以下 5 项信息（确认后即可直接适配精准路径，零返工）：

1. **PC 端 ADB 连通性**：在 Windows 终端执行 `adb devices`，确认能看到设备状态为 `device`。
2. **DroidDeck 终端 Python 版本**：在 DroidDeck 桌面模式终端执行 `python3 --version`（确认 ≥ 3.8）。
3. **Proton 安装目录位置**：在 DroidDeck 终端确认 `compatibilitytools.d` 实际路径（通常位于 `~/.local/share/Steam/compatibilitytools.d` 或容器内 Steam 目录）及其中 `proton` 可执行脚本位置。
4. **核心环境变量确认**：在 DroidDeck 终端执行 `env | grep -iE "vk_|display|wayland|fex|steam|xdg|proot"`，查看显示服务与 Turnip ICD 变量的真实值。
5. **端口回环测试**：在 DroidDeck 终端启动 `python3 -m http.server 18080 --bind 127.0.0.1`，PC 端执行 `adb forward tcp:18080 tcp:18080` 后用浏览器打开 `http://127.0.0.1:18080`，只要能打开页面即证明免 Root 通道 100% 畅通。

---

## 十、总结建议

基于你**已有现成 DroidDeck 设备**且需要**同时使用 Web + CLI 测试多类 `.exe`** 的场景：

* **技术上完全没有硬阻塞**，免 Root + USB `adb forward` + 容器内 Python Agent 是非常成熟稳定的工程架构；
* **投入产出比极高**：一套统一 API 即可同时服务浏览器控制台和命令行脚本，后期还可升级为 Decky Loader 插件并扩展成自动化兼容性测试平台；
* **下一步建议**：先完成第九节的 **5 分钟自检**（尤其是确认 `adb devices` 和 `compatibilitytools.d` 路径），确认通过后即可直接进入 **Phase 1 + Phase 2** 代码开发。
