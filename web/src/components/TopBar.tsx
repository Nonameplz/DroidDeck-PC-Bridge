import type { AgentInfo, LocalStatus } from "../types";

interface TopBarProps {
  localStatus: LocalStatus | null;
  agentInfo: AgentInfo | null;
  agentError: string | null;
  scrcpyBusy: boolean;
  screencapBusy: boolean;
  onRefresh: () => void;
  onOpenConnect: () => void;
  onToggleScrcpy: () => void;
  onScreencap: () => void;
}

export function TopBar({
  localStatus,
  agentInfo,
  agentError,
  scrcpyBusy,
  screencapBusy,
  onRefresh,
  onOpenConnect,
  onToggleScrcpy,
  onScreencap,
}: TopBarProps) {
  const mode = localStatus?.connection_mode === "usb" ? "USB" : "Wi-Fi / LAN";
  const deviceLabel = localStatus?.device
    ? `${localStatus.device.model || localStatus.device.device || "Android"} (${localStatus.device.serial})`
    : localStatus?.adb_found
    ? "未检测到 ADB 设备"
    : "ADB 未启用";
  const freeGb =
    agentInfo && agentInfo.workspace_free_mb >= 0
      ? `${(agentInfo.workspace_free_mb / 1024).toFixed(1)} GB`
      : "-";
  const scrcpyRunning = Boolean(localStatus?.scrcpy.running);

  return (
    <header className="topbar">
      <div className="topbar-left">
        <div className="brand">
          <span className="brand-dot" />
          <span className="brand-name">DroidDeck-PC-Bridge</span>
          <span className="brand-ver">v{localStatus?.version ?? "0.1.0"}</span>
        </div>

        <div className="status-pills">
          <span
            className={`pill ${agentInfo ? "pill-ok" : "pill-err"}`}
            title={agentError || agentInfo?.platform || ""}
          >
            <span className={`dot ${agentInfo ? "dot-ok" : "dot-err"}`} />
            {agentInfo
              ? `Agent ${agentInfo.mock ? "MOCK" : "DEVICE"}`
              : "Agent 离线"}
          </span>

          <button
            className="pill pill-neutral pill-btn"
            onClick={onOpenConnect}
            title="点击切换 USB / 局域网连接与无线 ADB"
          >
            {mode} · {deviceLabel} ▾
          </button>

          <span
            className={`pill ${agentInfo?.env_snapshot_loaded ? "pill-info" : "pill-neutral"}`}
            title="在 Steam/DroidDeck 启动项中运行 env_capture.sh %command% 可抓取真实环境快照"
          >
            快照: {agentInfo?.env_snapshot_loaded ? `${agentInfo.env_snapshot_keys} 项` : "未抓取"}
          </span>

          <span className="pill pill-neutral" title={agentInfo?.workspace || ""}>
            Proton: {agentInfo?.protons.length ?? 0} · 余量 {freeGb}
          </span>
        </div>
      </div>

      <div className="topbar-actions">
        <button
          className={`btn ${scrcpyRunning ? "btn-danger" : "btn-secondary"}`}
          onClick={onToggleScrcpy}
          disabled={scrcpyBusy || !localStatus?.scrcpy.available}
          title={localStatus?.scrcpy.available ? localStatus.scrcpy.binary || "scrcpy" : "未找到 scrcpy"}
        >
          {scrcpyRunning ? "停止 scrcpy" : "一键 scrcpy 投屏"}
        </button>

        <button
          className="btn btn-secondary"
          onClick={onScreencap}
          disabled={screencapBusy || !localStatus?.adb_found}
          title="调用 adb exec-out screencap -p 抓取当前真机画面"
        >
          {screencapBusy ? "截屏中..." : "真机截屏"}
        </button>

        <button className="btn btn-ghost" onClick={onRefresh} title="刷新设备与应用状态">
          刷新
        </button>
      </div>
    </header>
  );
}
