# DroidDeck-PC-Bridge Decky Loader 插件使用指南

`decky-plugin/` 将设备端联调服务 `dd_agent.py` 封装为标准 **Decky Loader (`api_version: 1`)** 插件，无需切回桌面模式终端，即可在 DroidDeck Game Mode 侧边栏（Quick Access Menu）中完成所有联调控制。

## 功能一览

- **一键启动 / 停止联调服务**：直接内嵌托管 `dd_agent.py`（零额外依赖），卸载插件时自动清理活跃任务并释放端口。
- **USB 本地模式 ⇄ Wi-Fi 局域网模式切换**：
  - **USB 模式**：仅监听 `127.0.0.1:18080`（配合 `adb forward`），免鉴权更安全。
  - **Wi-Fi 局域网模式 (`LAN`)**：自动监听 `0.0.0.0:18080` 并强制生成一次性 Bearer Token，侧边栏直接展示本机局域网 IP、Token 与 PC 端 `ddbg connect ...` 命令，支持一键热刷新 Token。
- **实时状态监控**：每 3 秒自动刷新运行状态、活跃任务数、可用 Proton 与 Wrapper 列表。
- **开机自启**：可开关随 Decky 自动拉起联调服务。
- **一键强杀残留进程**：终止全部活跃测试任务，并对工作区内所有 Wine Prefix 执行 `wineserver -k`，彻底清理残留 Wine / FEX 进程。

## 打包构建

```powershell
# 1. 首次安装前端构建依赖
npm --prefix decky-plugin install

# 2. 同步最新 agent/dd_agent.py、编译 dist/index.js 并生成可安装 zip
python decky-plugin/scripts/build_package.py
```

构建完成后产出 `decky-plugin/DroidDeck-PC-Bridge-decky.zip`。

## 安装到 DroidDeck

### 方式一：安装为 DroidDeck 桌面常驻 App（最推荐！）
适合习惯在 DroidDeck 桌面点开一个独立常驻窗口查看局域网 IP / Token、一键启停服务与清理残留进程的用户：

1. PC 端执行一次 `ddbg deploy`（自动将 `dd_bridge_app.py`、`droiddeck-bridge.svg`、`install_desktop_app.sh` 与 `dd_agent.py` 推送至手机 `/sdcard/Download/DroidDeck-Bridge/`）。
2. 在 DroidDeck 桌面终端运行一次（或在 DroidDeck「脚本」模式选中 `install_desktop_app.sh`）：
   ```bash
   bash ~/Storage/Download/DroidDeck-Bridge/install_desktop_app.sh
   ```
3. 桌面立刻生成 **「DroidDeck 联调助手」** 图标（`~/Desktop/DroidDeck-PC-Bridge.desktop`），双击即可打开常驻控制中心：
   - 自动自适应最优 GUI 引擎：原生 **Qt (PyQt6/PySide6/PyQt5)** → **Tkinter** → 零依赖内置 **Local WebApp 独立窗口**。
   - 打开即自动启动局域网联调服务，直接展示本机 IP、Bearer Token、一键复制连接命令、最近运行任务与一键强杀残留 Wine/FEX 进程。

### 方式二：DroidDeck「脚本 (`.sh`)」模式直接使用
运行一次 `ddbg deploy`，PC 会自动把全部脚本推送到手机 `/sdcard/Download/DroidDeck-Bridge/`（对应容器 `~/Storage/Download/DroidDeck-Bridge/`）：

| 脚本文件 | 用途 |
| :--- | :--- |
| `dd_bridge_control.sh` | **全能控制脚本**：图形界面下自动弹 `kdialog`/`zenity` 菜单，终端下提供交互菜单；也支持子命令 `lan` / `usb` / `stop` / `status` / `new-token` / `kill-all` |
| `dd_bridge_lan.sh` | **一键启动 Wi-Fi 局域网模式**（后台运行 `0.0.0.0:18080` + 自动生成 Bearer Token 并展示本机 IP 和 `ddbg connect` 命令） |
| `dd_bridge_usb.sh` | **一键启动 USB 本地模式**（`127.0.0.1:18080`） |
| `dd_bridge_stop.sh` | **一键停止联调服务并强杀残留 Wine / FEX 进程** |
| `install_decky_plugin.sh` | **一键安装 Decky 插件**（把同目录 `DroidDeck-PC-Bridge-decky.zip` 自动部署到 `~/homebrew/plugins/DroidDeck-PC-Bridge/`） |

在 DroidDeck 插件/扩展的 **脚本 (`.sh`)** 入口直接选择 `dd_bridge_control.sh`（或单独添加 `dd_bridge_lan.sh` / `dd_bridge_stop.sh`）即可一键控制。

### 方式二：通过 Decky 开发者模式从 ZIP 安装
1. 执行 `ddbg deploy`（会自动推送 `DroidDeck-PC-Bridge-decky.zip` 到 `/sdcard/Download/DroidDeck-Bridge/`）。
2. 在 DroidDeck Game Mode 中打开 **Decky 设置 → 开发者（Developer） → 从 ZIP 文件安装插件（Install Plugin from ZIP）**，选择该 ZIP 文件；或直接运行 `install_decky_plugin.sh`。

### 方式三：直接拷贝目录
将解压后的 `DroidDeck-PC-Bridge/` 目录复制到 DroidDeck 容器内 Decky 插件目录（通常为 `~/homebrew/plugins/DroidDeck-PC-Bridge/`），重启 Decky Loader 即可在侧边栏看到 **DroidDeck-PC-Bridge**。
