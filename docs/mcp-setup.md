# MCP AI Agent 联调接入指南（`ddbg mcp`）

`DroidDeck-PC-Bridge` 内置标准 **Model Context Protocol (MCP)** 服务端（`stdio` 传输），任何支持 MCP 的 AI Agent（如 Antigravity、Claude Code、Cursor、VS Code Copilot）接入后，都可以直接协助你进行：
- 查看真机状态、Proton 列表、环境快照与磁盘余量
- 增量推包、切换预设与环境变量运行 `.exe`
- 拉取运行日志与宿主 Android `logcat`、执行自动归因
- 截取真机 PNG 画面（供多模态模型直接查看是否弹出/黑屏/报错）
- 注入点击、滑动、输入与导航按键（可按需关闭）

---

## 一、前提条件

1. 在手机 DroidDeck 桌面模式终端启动 Agent：
   - **USB 模式**：`python3 ~/Storage/Download/DroidDeck-Bridge/dd_agent.py`
   - **局域网模式**：`python3 ~/Storage/Download/DroidDeck-Bridge/dd_agent.py --lan`（记录终端输出的 IP 与 Bearer Token）
2. （局域网模式）在 PC 端先执行一次一键连接并保存配置，之后 CLI / Web UI / MCP 会自动共享：
   ```powershell
   .\pc\.venv\Scripts\ddbg.exe connect http://192.168.x.x:18080 --token <TOKEN> --adb-port 5555
   ```

---

## 二、MCP 客户端配置示例

将 `C:/Users/<你的用户名>/Desktop/nothingHere/DDPB/pc/.venv/Scripts/ddbg.exe` 替换为你本机实际路径：

```json
{
  "mcpServers": {
    "droiddeck-bridge": {
      "command": "C:/Users/Nonameplz_/Desktop/nothingHere/DDPB/pc/.venv/Scripts/ddbg.exe",
      "args": ["mcp"]
    }
  }
}
```

### 常用安全开关
- **禁止屏幕操控（仅允许跑任务、看日志、截屏）**：
  ```json
  "args": ["mcp", "--no-input"]
  ```
- **只读模式（仅允许查询状态、读日志、截屏、分析，禁止推包/运行/强杀/重置 Prefix/输入）**：
  ```json
  "args": ["mcp", "--read-only"]
  ```
- **显式覆盖局域网地址与 Token**：
  ```json
  "args": ["mcp", "--url", "http://192.168.1.50:18080", "--token", "YOUR_TOKEN"]
  ```

---

## 三、暴露的工具清单

| 工具 | 类别 | 说明 |
| :--- | :--- | :--- |
| `ddbg_status` | 只读 | 检查 ADB 设备、端口转发、Agent 健康、Proton 列表、快照与磁盘余量 |
| `ddbg_presets` | 只读 | 列出内置调试预设（`standard` / `wine-debug` / `dxvk-debug` / `wined3d-fallback` / `no-esync-fsync`） |
| `ddbg_list_apps` | 只读 | 列出已上传应用，或传 `app` 查看文件清单 |
| `ddbg_list_runs` | 只读 | 列出最近运行记录 |
| `ddbg_get_logs` | 只读 | 拉取指定任务的最后 N 行归档日志（默认 200 行，节省上下文） |
| `ddbg_analyze` | 只读 | 对远端 `run_id` 或原始日志文本运行规则归因引擎 |
| `ddbg_logcat` | 只读 | 抓取按预设（`droiddeck`/`vulkan`/`fex`/`activity`/`all`）过滤的 `adb logcat` |
| `ddbg_screenshot` | 只读 | 截取真机 PNG 画面并返回原生 MCP 图像 |
| `ddbg_push` | 写入 | 增量推送本地文件或目录到指定应用 |
| `ddbg_run` | 写入 | 启动 `.exe`（`wait=True` 自动汇总日志尾部与归因；`wait=False` 异步返回 `run_id` 供 GUI 交互） |
| `ddbg_kill` | 写入 | 强杀活跃任务及 Wine/FEX 进程组 |
| `ddbg_prefix_manage` | 读/写 | 列出（只读）、重置或删除隔离 Wine Prefix |
| `ddbg_input` | 操控 | 注入 `tap` / `swipe` / `text` / `keyevent` / `back` / `home` / `enter` 等（支持归一化坐标 `0~1`） |

---

## 四、人机协同用法

同时打开 `ddbg ui --open` 与 MCP 客户端即可共享同一个 `dd_agent.py`：
- 你在浏览器里查看低延迟远程画面、手动点选菜单；
- Agent 触发的任务会同步出现在 Web 控制台的「最近任务」与实时日志中；
- 你随时可以点击 Web 端的「强杀任务」或切换配置接管。
