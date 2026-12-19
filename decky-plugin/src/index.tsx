import React, { useCallback, useEffect, useState } from "react";
import { callable, definePlugin, toaster } from "@decky/api";
import {
  ButtonItem,
  Field,
  PanelSection,
  PanelSectionRow,
  ToggleField,
  staticClasses,
} from "@decky/ui";

interface BridgeStatus {
  running: boolean;
  mode: "usb" | "lan";
  bind: string;
  port: number;
  lan_ips: string[];
  token: string | null;
  connect_cmd: string | null;
  active_runs: number;
  total_runs: number;
  protons: string[];
  wrappers: string[];
  auto_start: boolean;
  version: string;
  workspace: string;
  mock: boolean;
  last_error: string | null;
  killed_count?: number;
  cleaned_prefixes?: number;
}

const rpcGetStatus = callable<[], BridgeStatus>("get_status");
const rpcStartAgent = callable<
  [mode?: string | null, port?: number | null, customToken?: string | null],
  BridgeStatus
>("start_agent");
const rpcStopAgent = callable<[], BridgeStatus>("stop_agent");
const rpcSetMode = callable<[mode: string], BridgeStatus>("set_mode");
const rpcRegenerateToken = callable<[], BridgeStatus>("regenerate_token");
const rpcSetAutoStart = callable<[enabled: boolean], BridgeStatus>("set_auto_start");
const rpcKillAllRuns = callable<[], BridgeStatus>("kill_all_runs");

function BridgeIcon() {
  return (
    <svg
      width="20"
      height="20"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <rect x="2" y="4" width="20" height="14" rx="2" />
      <path d="M8 21h8" />
      <path d="M12 18v3" />
      <path d="m7 9 3 2-3 2" />
      <path d="M13 13h4" />
    </svg>
  );
}

function Content() {
  const [status, setStatus] = useState<BridgeStatus | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const next = await rpcGetStatus();
      setStatus(next);
    } catch {
      // Decky backend temporarily unavailable during reload
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      void refresh();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const runAction = async (
    fn: () => Promise<BridgeStatus>,
    toastTitle?: string,
    toastBody?: (res: BridgeStatus) => string
  ) => {
    if (busy) return;
    setBusy(true);
    try {
      const res = await fn();
      setStatus(res);
      if (toastTitle) {
        toaster.toast({
          title: toastTitle,
          body: toastBody ? toastBody(res) : "",
        });
      }
    } catch (err) {
      toaster.toast({
        title: "DroidDeck-PC-Bridge 操作失败",
        body: String(err),
      });
    } finally {
      setBusy(false);
    }
  };

  const running = Boolean(status?.running);
  const isLan = status?.mode === "lan";
  const primaryUrl =
    isLan && status?.lan_ips?.length
      ? `http://${status.lan_ips[0]}:${status.port}`
      : `http://${status?.bind ?? "127.0.0.1"}:${status?.port ?? 18080}`;

  return (
    <div>
      <PanelSection title="服务状态">
        <PanelSectionRow>
          <Field
            label="联调服务"
            description={running ? primaryUrl : "未启动"}
          >
            <span
              style={{
                color: running ? "#4ade80" : "#94a3b8",
                fontWeight: 700,
              }}
            >
              {running ? "● 运行中" : "○ 已停止"}
            </span>
          </Field>
        </PanelSectionRow>

        <PanelSectionRow>
          <Field
            label="活跃任务"
            description={
              status
                ? `Proton: ${status.protons.length} · Wrappers: ${status.wrappers.join(", ") || "none"}`
                : "加载中..."
            }
          >
            <span style={{ fontFamily: "monospace", fontWeight: 700 }}>
              {status ? `${status.active_runs} / ${status.total_runs}` : "-"}
            </span>
          </Field>
        </PanelSectionRow>

        {status?.last_error && (
          <PanelSectionRow>
            <div
              style={{
                fontSize: "12px",
                color: "#fca5a5",
                background: "rgba(239, 68, 68, 0.14)",
                padding: "8px 10px",
                borderRadius: "6px",
                wordBreak: "break-word",
              }}
            >
              错误：{status.last_error}
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>

      <PanelSection title="服务控制">
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busy || !status}
            onClick={() =>
              void runAction(
                () => (running ? rpcStopAgent() : rpcStartAgent()),
                running ? "已停止联调服务" : "联调服务已启动",
                (res) =>
                  res.running
                    ? `${res.mode.toUpperCase()} · :${res.port}`
                    : "所有活跃任务已清理"
              )
            }
          >
            {busy ? "处理中..." : running ? "停止联调服务" : "启动联调服务"}
          </ButtonItem>
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Wi-Fi 局域网模式 (LAN)"
            description={
              isLan
                ? "监听 0.0.0.0 并启用 Bearer Token 鉴权"
                : "仅本机 127.0.0.1（配合 USB adb forward）"
            }
            checked={isLan}
            disabled={busy || !status}
            onChange={(checked) =>
              void runAction(
                () => rpcSetMode(checked ? "lan" : "usb"),
                checked ? "已切换至 Wi-Fi 局域网模式" : "已切换至 USB 本地模式",
                (res) =>
                  res.running
                    ? `监听 ${res.bind}:${res.port}`
                    : "下次启动将使用该模式"
              )
            }
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="开机随 Decky 自动启动"
            description="进入 Game Mode 时自动拉起联调 Agent"
            checked={Boolean(status?.auto_start)}
            disabled={busy || !status}
            onChange={(checked) =>
              void runAction(() => rpcSetAutoStart(checked))
            }
          />
        </PanelSectionRow>
      </PanelSection>

      {isLan && status && (
        <PanelSection title="局域网连接信息">
          <PanelSectionRow>
            <div
              style={{
                fontSize: "12px",
                lineHeight: 1.5,
                background: "rgba(15, 23, 42, 0.65)",
                border: "1px solid rgba(148, 163, 184, 0.25)",
                borderRadius: "6px",
                padding: "8px 10px",
                width: "100%",
                boxSizing: "border-box",
              }}
            >
              <div style={{ color: "#94a3b8", marginBottom: "2px" }}>本机 IP</div>
              <div style={{ fontFamily: "monospace", color: "#38bdf8", wordBreak: "break-all" }}>
                {status.lan_ips.length > 0
                  ? status.lan_ips.map((ip) => `${ip}:${status.port}`).join(" / ")
                  : `未检测到局域网 IP (:${status.port})`}
              </div>

              <div style={{ color: "#94a3b8", marginTop: "8px", marginBottom: "2px" }}>
                Bearer Token
              </div>
              <div
                style={{
                  fontFamily: "monospace",
                  fontSize: "12px",
                  color: "#fde047",
                  wordBreak: "break-all",
                }}
              >
                {status.token || "(启动 LAN 后自动生成)"}
              </div>

              {status.connect_cmd && (
                <>
                  <div style={{ color: "#94a3b8", marginTop: "8px", marginBottom: "2px" }}>
                    PC 连接命令
                  </div>
                  <div
                    style={{
                      fontFamily: "monospace",
                      fontSize: "11px",
                      color: "#e2e8f0",
                      wordBreak: "break-all",
                    }}
                  >
                    {status.connect_cmd}
                  </div>
                </>
              )}
            </div>
          </PanelSectionRow>

          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={busy}
              onClick={() =>
                void runAction(
                  () => rpcRegenerateToken(),
                  "已刷新 Bearer Token",
                  () => "请使用新 Token 重新连接 PC 端"
                )
              }
            >
              刷新 Bearer Token
            </ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      )}

      <PanelSection title="紧急清理">
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busy || !status}
            onClick={() =>
              void runAction(
                () => rpcKillAllRuns(),
                "已清理残留进程",
                (res) =>
                  `终止活跃任务 ${res.killed_count ?? 0} 个 · 清理 Prefix ${res.cleaned_prefixes ?? 0} 个`
              )
            }
          >
            一键强杀全部残留 Wine / FEX 进程
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </div>
  );
}

export default definePlugin(() => ({
  name: "DroidDeck-PC-Bridge",
  titleView: <div className={staticClasses.Title}>DroidDeck-PC-Bridge</div>,
  content: <Content />,
  icon: <BridgeIcon />,
  onDismount() {
    // Cleanup handled by React effect unmount
  },
}));
