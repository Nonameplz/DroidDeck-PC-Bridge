# DroidDeck 真机环境基线与部署指南

> **最后验证日期**：2026-12-17  
> **验证设备**：REDMI K80 (`zorn` / `24117RK2CC`) · Android 16 (`arm64-v8a`)

---

## 一、已验证的真机环境基线（Phase 0.2）

在 DroidDeck 桌面模式终端中采集的真实运行环境：

| 项目 | 实测值 | 工程适配要点 |
| :--- | :--- | :--- |
| **DroidDeck 包名** | `com.droiddeck.launcher` | 已通过 `adb shell pm list packages` 验证 |
| **容器运行模式** | Native 用户态 (`DDNATV_BINDS`)，用户 `root@DroidDeck` | 无需 `proot` 慢速转译，性能接近原生 |
| **Python 版本** | `Python 3.14.4` | 避免使用 3.12+ 已移除的标准库（如 `cgi`/`distutils`） |
| **Steam 根目录** | `/root/.local/share/Steam` | 作为 `STEAM_COMPAT_CLIENT_INSTALL_PATH` 默认值 |
| **Proton 兼容工具目录** | `/root/.local/share/Steam/compatibilitytools.d/` | 内含 `DroidDeck-Proton 11-19.1`（**注意目录名含空格**，必须以 `argv` 列表传参，禁止裸字符串拼接） |
| **其他工具目录** | `droiddeck-fex`、`droiddeck-proton-arm64`、`.droiddeck-download` | 扫描器需跳过 `.` 开头隐藏目录，且校验存在 `proton` 入口脚本 |
| **FEX 版本** | `DD_FEX_TAG=fex-2612-r27` | 自动继承 |
| **图形与 Vulkan 驱动** | `DROIDDECK_DISPLAY_DRIVER=DD-Turnip_v1.7.0`<br>`VK_ICD_FILENAMES=/data/user/0/com.droiddeck.launcher/files/linux_vulkan_drivers/DD-Turnip_v1.7.0/icd.json` | 桌面终端默认已注入 `VK_ICD_FILENAMES` 与 `VK_DRIVER_FILES` |
| **显示会话变量** | `DISPLAY=:0`、`WAYLAND_DISPLAY=wayland-1`、`XDG_RUNTIME_DIR=/run/droiddeck` | Agent 在桌面终端启动即可直接继承，GUI/3D `.exe` 可直出画面 |
| **共享存储映射** | `/storage/emulated/0` ↔ `/root/Storage` | PC 端可通过 `adb push` 直接下发 `dd_agent.py` 到 `/sdcard/Download/DroidDeck-Bridge/`，终端一键启动 |
| **高性能工作区** | `/root/.local/share/dd-bridge` | 测试 `.exe` 与 Wine Prefix 统一落地到此容器内路径，避开 `/sdcard` FUSE 性能瓶颈与权限问题 |
| **幽灵进程限制** | `max_phantom_processes=2147483647`（`sync_disabled=persistent`） | HyperOS 下 `settings_enable_monitor_phantom_procs` 需先开启「USB 调试（安全设置）」或手动打开开发者选项中的「停用子进程限制」 |

---

## 二、真机快速启动步骤

### 1. PC 端一键下发 Agent 到手机
在 Windows 终端（仓库根目录）执行：

```powershell
ddbg deploy
```

该命令会自动将 `agent/dd_agent.py` 推送至手机 `/sdcard/Download/DroidDeck-Bridge/dd_agent.py`。

### 2. 在 DroidDeck 桌面模式终端启动 Agent

```bash
# USB 本地模式（默认仅监听 127.0.0.1:18080，免鉴权、最安全）
python3 ~/Storage/Download/DroidDeck-Bridge/dd_agent.py
```

如需 Wi-Fi 局域网联调（自动生成随机 Bearer Token）：

```bash
python3 ~/Storage/Download/DroidDeck-Bridge/dd_agent.py --lan
```

### 3. PC 端验证连通并运行测试

```powershell
# 全链路体检（自动建立 adb forward tcp:18080 tcp:18080）
ddbg doctor

# 推送测试程序（支持单文件或目录增量同步）
ddbg push .\path\to\demo.exe --app demo

# 远程调用 DroidDeck-Proton 执行并实时流式看日志
ddbg run demo/demo.exe --env PROTON_LOG=1 --env WINEDEBUG=+err
```
