# DroidDeck-PC-Bridge 通信协议规范 (v1)

> 本协议由设备端 `agent/dd_agent.py` 提供，PC 端 `ddbg` CLI 与 Web 控制台共享同一套接口。

---

## 一、传输与鉴权约定

- **协议栈**：HTTP/1.1 REST (JSON) + Server-Sent Events (`text/event-stream`)。
- **默认监听地址**：`127.0.0.1:18080`（配合 PC 端 `adb forward tcp:18080 tcp:18080`，免 Root 穿透且不暴露局域网）。
- **局域网模式 (`--lan`)**：监听 `0.0.0.0:18080`，启动时自动生成随机高强度 Token（也可通过 `--token` 指定）。
- **鉴权方式**（仅当启用 Token 时要求）：
  - HTTP 请求头：`Authorization: Bearer <token>`
  - SSE 兼容查询参数：`?token=<token>`（便于浏览器 `EventSource` 使用）
- **通用错误响应**：
  ```json
  {
    "error": "invalid_path",
    "message": "Path escapes workspace directory"
  }
  ```

---

## 二、端点定义

### 1. 健康检查与设备信息

#### `GET /api/health`
免鉴权探活接口。
```json
{
  "ok": true,
  "version": "0.1.0",
  "mock": false,
  "uptime_sec": 12.4
}
```

#### `GET /api/info`
返回真机环境、可用 Proton 列表与当前工作区状态。
```json
{
  "version": "0.1.0",
  "mock": false,
  "hostname": "DroidDeck",
  "arch": "aarch64",
  "platform": "Linux-...",
  "python_version": "3.14.4",
  "workspace": "/root/.local/share/dd-bridge",
  "workspace_free_mb": 42100,
  "steam_dir": "/root/.local/share/Steam",
  "protons": [
    {
      "name": "DroidDeck-Proton 11-19.1",
      "dir": "/root/.local/share/Steam/compatibilitytools.d/DroidDeck-Proton 11-19.1",
      "proton_script": "/root/.local/share/Steam/compatibilitytools.d/DroidDeck-Proton 11-19.1/proton"
    }
  ],
  "env": {
    "DISPLAY": ":0",
    "WAYLAND_DISPLAY": "wayland-1",
    "XDG_RUNTIME_DIR": "/run/droiddeck",
    "VK_ICD_FILENAMES": "/data/user/0/com.droiddeck.launcher/files/linux_vulkan_drivers/DD-Turnip_v1.7.0/icd.json",
    "DROIDDECK_DISPLAY_DRIVER": "DD-Turnip_v1.7.0",
    "DD_FEX_TAG": "fex-2612-r27"
  },
  "env_snapshot_loaded": false,
  "env_snapshot_keys": 0,
  "active_runs": 0
}
```

---

### 2. 环境快照管理

#### `GET /api/env/snapshot`
返回当前已加载的环境变量快照字典 `{ "loaded": bool, "env": { ... } }`。

#### `POST /api/env/snapshot`
上传并持久化环境变量快照。请求体：`{ "env": { "KEY": "VALUE" } }`。

---

### 3. 应用文件同步（增量推包）

> `app` 名称仅允许 `[A-Za-z0-9._-]` 且不得为 `.` 或 `..`。

#### `GET /api/apps`
列出工作区中所有已上传的应用。
```json
{
  "apps": [
    {
      "name": "demo",
      "file_count": 3,
      "total_bytes": 1048576
    }
  ]
}
```

#### `GET /api/apps/{app}/manifest`
返回指定应用的完整文件清单（相对 POSIX 路径 → 大小与 SHA256）。应用不存在时返回空 `files: {}`。
```json
{
  "app": "demo",
  "exists": true,
  "files": {
    "demo.exe": {
      "size": 524288,
      "sha256": "e3b0c442...",
      "mtime": 1734400000.0
    }
  }
}
```

#### `POST /api/apps/{app}/upload?path=<rel_posix_path>`
以原始二进制流上传单个文件（支持大文件分块流式落盘）。
- 可选请求头：`X-File-SHA256: <hex>`（若提供，服务端写盘时校验哈希，不匹配返回 `400` 并删除临时文件）。
- 响应 `200 OK`：
  ```json
  {
    "app": "demo",
    "path": "bin/demo.exe",
    "size": 524288,
    "sha256": "..."
  }
  ```

#### `POST /api/apps/{app}/delete-files`
配合 `--clean` 模式批量删除远端多余文件。
- 请求体：`{ "paths": ["old.dll"] }`
- 响应：`{ "deleted": ["old.dll"] }`

#### `DELETE /api/apps/{app}`
删除整个应用目录。

---

### 4. 任务执行、实时日志流与强杀

#### `POST /api/runs`
启动一个 Proton `.exe` 运行任务。

请求体：
```json
{
  "app": "demo",
  "exe": "demo.exe",
  "args": ["--version"],
  "proton": "DroidDeck-Proton 11-19.1",
  "prefix": "default",
  "mode": "gui",
  "verb": "wine",
  "env": {
    "PROTON_LOG": "1",
    "WINEDEBUG": "+err"
  },
  "timeout": 60
}
```
- `proton` 可省略，默认选取扫描到的第一个可用 Proton。
- `prefix` 可省略，默认 `"default"`（对应 `<workspace>/prefixes/default`）。
- `mode` 可选 `"gui"`（默认，继承当前 `DISPLAY`/`WAYLAND_DISPLAY`）或 `"headless"`（无头运行）。
- `timeout` 可选，单位秒；超时后自动触发强杀清理。

响应 `201 Created`：返回任务元数据对象（含 `run_id`、`status`、`pid`、`command`、`prefix_dir`）。

#### `GET /api/runs` & `GET /api/runs/{id}`
查询历史/活跃任务列表或单个任务状态（`running` | `exited` | `killed` | `timed_out` | `error`）。

#### `GET /api/runs/{id}/stream` (SSE)
实时流式推送运行日志，支持 `Last-Event-ID` 或 `?after=<seq>` 断线续传。

事件类型：
- `meta`：任务启动元信息
- `stdout` / `stderr`：进程标准输出/标准错误逐行内容
- `proton_log`：当 `PROTON_LOG=1` 时实时 tail 的 `steam-*.log` 增量行
- `system`：Agent 状态提示（如超时触发、收到强杀请求）
- `exit`：进程结束事件（包含 `status`、`exit_code`、`duration_ms`），发送后服务端关闭流

单条 SSE 帧格式：
```text
id: 12
event: stdout
data: {"seq": 12, "ts": 1734400123.45, "stream": "stdout", "line": "Hello from Windows!"}
```

#### `GET /api/runs/{id}/log`
以 `text/plain; charset=utf-8` 下载该任务完整归档日志。

#### `POST /api/runs/{id}/kill`
强制终止任务所在整个进程组（`killpg SIGTERM` → 2s → `SIGKILL`），并针对该 Prefix 调用 `wineserver -k` 彻底清理残留 Wine/FEX 进程。

---

### 5. Wine Prefix 管理

#### `GET /api/prefixes`
列出所有已创建的独立 Prefix 及其目录大小。

#### `POST /api/prefixes/{name}/reset`
清空并重建指定 Prefix 目录（先尝试对该 Prefix 执行 `wineserver -k`）。

#### `DELETE /api/prefixes/{name}`
彻底删除指定 Prefix 目录。
