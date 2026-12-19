import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  analyzeLog,
  connectEndpoint,
  deleteApp,
  deletePrefix,
  deleteProfile,
  fetchAgentInfo,
  fetchAppManifest,
  fetchApps,
  fetchLocalStatus,
  fetchPrefixes,
  fetchProfiles,
  fetchRunLog,
  fetchRuns,
  formatBytes,
  killRun,
  resetPrefix,
  saveProfile,
  startRun,
  uploadBatch,
} from "./api";
import { DiagnosticsPanel } from "./components/DiagnosticsPanel";
import { LogcatPanel } from "./components/LogcatPanel";
import { RemoteScreenPanel, type RemoteScreenHandle } from "./components/RemoteScreenPanel";
import { Sidebar } from "./components/Sidebar";
import { TopBar } from "./components/TopBar";
import { VirtualLogList } from "./components/VirtualLogList";
import type {
  AgentInfo,
  AppItem,
  AppManifest,
  Diagnostic,
  EnvRow,
  LauncherProfile,
  LocalStatus,
  LogEntry,
  LogStream,
  PrefixItem,
  RunRecord,
} from "./types";

type TabId = "logs" | "diagnostics" | "logcat" | "remote";
type StreamFilter = "all" | "stdout" | "stderr" | "proton_log" | "err" | "warn" | "fixme";

const MAX_LOG_ENTRIES = 100000;

function parseArgs(raw: string): string[] {
  const matches = raw.match(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g);
  if (!matches) return [];
  return matches.map((tok) => tok.replace(/^["']|["']$/g, ""));
}

function parseArchivedLog(text: string): LogEntry[] {
  const lines = text.split(/\r?\n/);
  const out: LogEntry[] = [];
  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    if (i === lines.length - 1 && raw === "") continue;
    let stream: LogStream = "stdout";
    let body = raw;
    if (raw.startsWith("[stdout] ")) {
      stream = "stdout";
      body = raw.slice(9);
    } else if (raw.startsWith("[stderr] ")) {
      stream = "stderr";
      body = raw.slice(9);
    } else if (raw.startsWith("[proton_log] ")) {
      stream = "proton_log";
      body = raw.slice(13);
    } else if (raw.startsWith("[dd-agent] ")) {
      stream = "system";
      body = raw;
    }
    out.push({ lineNumber: out.length + 1, stream, text: body });
  }
  return out;
}

export default function App() {
  const [localStatus, setLocalStatus] = useState<LocalStatus | null>(null);
  const [agentInfo, setAgentInfo] = useState<AgentInfo | null>(null);
  const [agentError, setAgentError] = useState<string | null>(null);

  const [apps, setApps] = useState<AppItem[]>([]);
  const [selectedApp, setSelectedApp] = useState("");
  const [manifest, setManifest] = useState<AppManifest | null>(null);
  const [selectedExe, setSelectedExe] = useState("");

  const [prefixes, setPrefixes] = useState<PrefixItem[]>([]);
  const [selectedPrefix, setSelectedPrefix] = useState("default");
  const [selectedProton, setSelectedProton] = useState("");
  const [verb, setVerb] = useState("wine");
  const [mode, setMode] = useState("gui");
  const [argsText, setArgsText] = useState("");
  const [timeoutText, setTimeoutText] = useState("");
  const [selectedPresets, setSelectedPresets] = useState<string[]>(["standard"]);
  const [envRows, setEnvRows] = useState<EnvRow[]>([]);

  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [profiles, setProfiles] = useState<LauncherProfile[]>([]);
  const [activeRun, setActiveRun] = useState<RunRecord | null>(null);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [diagnostics, setDiagnostics] = useState<Diagnostic[]>([]);

  const [tab, setTab] = useState<TabId>("logs");
  const [streamFilter, setStreamFilter] = useState<StreamFilter>("all");
  const [searchText, setSearchText] = useState("");
  const [useRegex, setUseRegex] = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const [highlightLine, setHighlightLine] = useState<number | null>(null);

  const [uploading, setUploading] = useState(false);
  const [uploadMessage, setUploadMessage] = useState<string | null>(null);
  const [toast, setToast] = useState<{ kind: "err" | "ok"; text: string } | null>(null);
  const [splitRemote, setSplitRemote] = useState(false);
  const [remoteConnected, setRemoteConnected] = useState(false);
  const [startingRun, setStartingRun] = useState(false);
  const [connectOpen, setConnectOpen] = useState(false);
  const [connUrl, setConnUrl] = useState("http://127.0.0.1:18080");
  const [connToken, setConnToken] = useState("");
  const [connAdb, setConnAdb] = useState("");
  const [connSave, setConnSave] = useState(true);
  const [connBusy, setConnBusy] = useState(false);

  const esRef = useRef<EventSource | null>(null);
  const remoteRef = useRef<RemoteScreenHandle | null>(null);
  const lineCounterRef = useRef(0);
  const analyzeTimerRef = useRef<number | null>(null);
  const logsRef = useRef<LogEntry[]>([]);
  logsRef.current = logs;

  const showToast = useCallback((kind: "err" | "ok", text: string) => {
    setToast({ kind, text });
    window.setTimeout(() => {
      setToast((prev) => (prev?.text === text ? null : prev));
    }, 4500);
  }, []);

  const refreshManifest = useCallback(async (appName: string) => {
    if (!appName) {
      setManifest(null);
      setSelectedExe("");
      return;
    }
    try {
      const m = await fetchAppManifest(appName);
      setManifest(m);
      const keys = Object.keys(m.files).sort();
      const exes = keys.filter((k) => k.toLowerCase().endsWith(".exe"));
      setSelectedExe((prev) => (prev && m.files[prev] ? prev : exes[0] || keys[0] || ""));
    } catch {
      setManifest(null);
    }
  }, []);

  const refreshAll = useCallback(async () => {
    try {
      const ls = await fetchLocalStatus();
      setLocalStatus(ls);
    } catch (err) {
      setAgentError(String(err));
    }

    try {
      const info = await fetchAgentInfo();
      setAgentInfo(info);
      setAgentError(null);
      if (info.protons.length > 0) {
        setSelectedProton((prev) =>
          prev && info.protons.some((p) => p.name === prev) ? prev : info.protons[0].name
        );
      }

      const [appList, prefixList, runList, profileList] = await Promise.all([
        fetchApps(),
        fetchPrefixes(),
        fetchRuns(),
        fetchProfiles(),
      ]);
      setApps(appList);
      setPrefixes(prefixList);
      setRuns(runList);
      setProfiles(profileList);

      setSelectedApp((prev) => {
        const next = prev && appList.some((a) => a.name === prev) ? prev : appList[0]?.name || "";
        if (next) void refreshManifest(next);
        else {
          setManifest(null);
          setSelectedExe("");
        }
        return next;
      });
    } catch (err) {
      setAgentInfo(null);
      setAgentError(err instanceof Error ? err.message : String(err));
    }
  }, [refreshManifest]);

  useEffect(() => {
    void refreshAll();
    const timer = window.setInterval(() => {
      void fetchLocalStatus().then(setLocalStatus).catch(() => {});
      void fetchAgentInfo()
        .then((info) => {
          setAgentInfo(info);
          setAgentError(null);
        })
        .catch((err) => {
          setAgentInfo(null);
          setAgentError(err instanceof Error ? err.message : String(err));
        });
    }, 8000);
    return () => window.clearInterval(timer);
  }, [refreshAll]);

  useEffect(() => {
    return () => {
      esRef.current?.close();
      if (analyzeTimerRef.current) window.clearTimeout(analyzeTimerRef.current);
    };
  }, []);

  const runAnalysis = useCallback(
    async (entries: LogEntry[], exitCode: number | null, status: string | null) => {
      const text = entries.map((e) => e.text).join("\n");
      try {
        const diags = await analyzeLog(text, exitCode, status);
        setDiagnostics(diags);
      } catch {
        // ignore transient analyze failure
      }
    },
    []
  );

  const scheduleIncrementalAnalysis = useCallback(
    (exitCode: number | null, status: string | null) => {
      if (analyzeTimerRef.current) window.clearTimeout(analyzeTimerRef.current);
      analyzeTimerRef.current = window.setTimeout(() => {
        void runAnalysis(logsRef.current, exitCode, status);
      }, 900);
    },
    [runAnalysis]
  );

  const attachStream = useCallback(
    (runId: string) => {
      esRef.current?.close();
      const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/stream`);
      esRef.current = es;

      const pushLine = (stream: LogStream, text: string) => {
        lineCounterRef.current += 1;
        const entry: LogEntry = { lineNumber: lineCounterRef.current, stream, text };
        setLogs((prev) => {
          const next = [...prev, entry];
          return next.length > MAX_LOG_ENTRIES ? next.slice(next.length - MAX_LOG_ENTRIES) : next;
        });
        scheduleIncrementalAnalysis(null, "running");
      };

      for (const evName of ["stdout", "stderr", "proton_log"] as const) {
        es.addEventListener(evName, (e) => {
          try {
            const data = JSON.parse((e as MessageEvent).data);
            pushLine(evName, String(data.line ?? ""));
          } catch {
            // ignore
          }
        });
      }

      es.addEventListener("system", (e) => {
        try {
          const data = JSON.parse((e as MessageEvent).data);
          pushLine("system", String(data.message ?? ""));
        } catch {
          // ignore
        }
      });

      es.addEventListener("exit", (e) => {
        es.close();
        esRef.current = null;
        try {
          const data = JSON.parse((e as MessageEvent).data);
          const status = String(data.status ?? "exited");
          const exitCode = data.exit_code !== undefined && data.exit_code !== null ? Number(data.exit_code) : null;
          const durationMs = Number(data.duration_ms ?? 0);
          setActiveRun((prev) =>
            prev && prev.run_id === runId
              ? { ...prev, status, exit_code: exitCode, duration_ms: durationMs }
              : prev
          );
          if (analyzeTimerRef.current) window.clearTimeout(analyzeTimerRef.current);
          void runAnalysis(logsRef.current, exitCode, status);
          void fetchRuns().then(setRuns).catch(() => {});
          void fetchPrefixes().then(setPrefixes).catch(() => {});
        } catch {
          // ignore
        }
      });

      es.onerror = () => {
        // Keep connection error quiet after exit; refresh run list
        void fetchRuns().then(setRuns).catch(() => {});
      };
    },
    [runAnalysis, scheduleIncrementalAnalysis]
  );

  const handleUploadFiles = async (
    appName: string,
    items: { file: File; relativePath: string }[]
  ) => {
    setUploading(true);
    setUploadMessage(null);
    try {
      const res = await uploadBatch(appName, items);
      setUploadMessage(
        `已同步 ${res.app}：上传 ${res.uploaded.length}（${formatBytes(res.total_bytes)}），跳过 ${res.skipped.length}`
      );
      showToast("ok", `同步 ${res.app} 完成`);
      const appList = await fetchApps();
      setApps(appList);
      setSelectedApp(appName);
      await refreshManifest(appName);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setUploadMessage(`上传失败：${msg}`);
      showToast("err", `上传失败：${msg}`);
    } finally {
      setUploading(false);
    }
  };

  const handleDeleteApp = async (appName: string) => {
    try {
      await deleteApp(appName);
      showToast("ok", `已删除应用 ${appName}`);
      await refreshAll();
    } catch (err) {
      showToast("err", err instanceof Error ? err.message : String(err));
    }
  };

  const handleResetPrefix = async (name: string) => {
    try {
      await resetPrefix(name);
      showToast("ok", `已重置 Prefix: ${name}`);
      setPrefixes(await fetchPrefixes());
    } catch (err) {
      showToast("err", err instanceof Error ? err.message : String(err));
    }
  };

  const handleDeletePrefix = async (name: string) => {
    try {
      await deletePrefix(name);
      showToast("ok", `已删除 Prefix: ${name}`);
      setPrefixes(await fetchPrefixes());
    } catch (err) {
      showToast("err", err instanceof Error ? err.message : String(err));
    }
  };

  const handleTogglePreset = (name: string) => {
    setSelectedPresets((prev) => {
      if (name === "standard") return ["standard"];
      const withoutStd = prev.filter((p) => p !== "standard");
      if (withoutStd.includes(name)) {
        const next = withoutStd.filter((p) => p !== name);
        return next.length ? next : ["standard"];
      }
      return [...withoutStd, name];
    });
  };

  const handleStartRun = async () => {
    if (!selectedApp || !selectedExe || startingRun) return;
    setStartingRun(true);
    try {
      const mergedEnv: Record<string, string> = {};
      for (const pName of selectedPresets) {
        const found = localStatus?.presets.find((p) => p.name === pName);
        if (found) Object.assign(mergedEnv, found.env);
      }
      for (const row of envRows) {
        const k = row.key.trim();
        if (k) mergedEnv[k] = row.value;
      }

      const timeoutVal = timeoutText.trim() ? Number(timeoutText.trim()) : null;
      lineCounterRef.current = 0;
      setLogs([]);
      setDiagnostics([]);
      setHighlightLine(null);
      if (tab !== "remote") setTab("logs");

      // In GUI mode, auto-connect the DroidDeck virtual display first so Wine/KWin
      // initializes directly at the target 16:9 resolution without mid-run resize flicker.
      const hasReadyAdb = Boolean(localStatus?.adb_found && localStatus?.device);
      if (mode === "gui" && hasReadyAdb && remoteRef.current && !remoteRef.current.isConnected()) {
        if (tab !== "remote") setSplitRemote(true);
        showToast("ok", "正在先连接 DroidDeck 虚拟屏以同步分辨率，随后自动启动...");
        const ok = await remoteRef.current.ensureConnected(8000);
        if (!ok) {
          showToast("err", "虚拟屏未能在限定时间内就绪，仍将继续启动应用。");
        }
      }

      const rec = await startRun({
        app: selectedApp,
        exe: selectedExe,
        args: parseArgs(argsText),
        proton: selectedProton || undefined,
        prefix: selectedPrefix || "default",
        mode,
        verb,
        env: mergedEnv,
        timeout: timeoutVal && timeoutVal > 0 ? timeoutVal : null,
      });
      setActiveRun(rec);
      setRuns((prev) => [rec, ...prev.filter((r) => r.run_id !== rec.run_id)]);
      attachStream(rec.run_id);
    } catch (err) {
      showToast("err", `启动失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setStartingRun(false);
    }
  };

  const handleKillRun = async () => {
    if (!activeRun) return;
    try {
      const updated = await killRun(activeRun.run_id);
      setActiveRun(updated);
      showToast("ok", `已发送强杀信号：${activeRun.run_id}`);
      void fetchRuns().then(setRuns).catch(() => {});
    } catch (err) {
      showToast("err", `强杀失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleInspectRun = async (run: RunRecord) => {
    esRef.current?.close();
    esRef.current = null;
    setActiveRun(run);
    setHighlightLine(null);
    if (run.status === "running") {
      lineCounterRef.current = 0;
      setLogs([]);
      attachStream(run.run_id);
      return;
    }
    try {
      const text = await fetchRunLog(run.run_id);
      const parsed = parseArchivedLog(text);
      lineCounterRef.current = parsed.length;
      setLogs(parsed);
      await runAnalysis(parsed, run.exit_code, run.status);
    } catch (err) {
      showToast("err", `加载日志失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleOpenConnect = () => {
    setConnUrl(localStatus?.agent_url || "http://127.0.0.1:18080");
    setConnToken("");
    setConnAdb(
      localStatus?.serial && localStatus.serial.includes(":") ? localStatus.serial : ""
    );
    setConnectOpen(true);
  };

  const handleApplyConnect = async (override?: {
    agent_url: string;
    token?: string | null;
    adb_address?: string | null;
  }) => {
    setConnBusy(true);
    try {
      const payload = override
        ? { ...override, save: connSave }
        : {
            agent_url: connUrl.trim(),
            token: connToken.trim() || null,
            adb_address: connAdb.trim() || null,
            save: connSave,
          };
      const res = await connectEndpoint(payload);
      showToast("ok", `已切换至 ${res.agent_url}${res.adb_message ? ` (${res.adb_message})` : ""}`);
      setConnectOpen(false);
      await refreshAll();
    } catch (err) {
      showToast("err", `连接失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setConnBusy(false);
    }
  };

  const handleSaveProfile = async (name: string, notes: string) => {
    if (!selectedApp || !selectedExe) return;
    try {
      const mergedEnv: Record<string, string> = {};
      const presetMap = new Map((localStatus?.presets ?? []).map((p) => [p.name, p.env]));
      for (const pn of selectedPresets) {
        Object.assign(mergedEnv, presetMap.get(pn) ?? {});
      }
      for (const row of envRows) {
        const k = row.key.trim();
        if (k) mergedEnv[k] = row.value;
      }
      const saved = await saveProfile({
        name,
        app: selectedApp,
        exe: selectedExe,
        args: parseArgs(argsText),
        proton: selectedProton || null,
        prefix: selectedPrefix || "default",
        mode,
        verb,
        presets: selectedPresets,
        env: mergedEnv,
        notes,
      });
      setProfiles(await fetchProfiles());
      showToast("ok", `已保存「${saved.name}」到手机启动器，可在 DroidDeck 桌面直接启动！`);
    } catch (err) {
      showToast("err", `保存启动项失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleLoadProfile = (profile: LauncherProfile) => {
    if (profile.app) {
      setSelectedApp(profile.app);
      void refreshManifest(profile.app).then(() => {
        if (profile.exe) setSelectedExe(profile.exe);
      });
    }
    if (profile.proton) setSelectedProton(profile.proton);
    if (profile.prefix) setSelectedPrefix(profile.prefix);
    if (profile.verb) setVerb(profile.verb);
    if (profile.mode) setMode(profile.mode);
    setArgsText((profile.args ?? []).join(" "));
    if (profile.presets && profile.presets.length > 0) {
      setSelectedPresets(profile.presets);
    }
    const rows: EnvRow[] = Object.entries(profile.env ?? {}).map(([key, value], idx) => ({
      id: `prof-${idx}-${Date.now()}`,
      key,
      value,
    }));
    setEnvRows(rows);
    showToast("ok", `已载入启动项「${profile.name}」配置`);
  };

  const handleDeleteProfile = async (profileId: string) => {
    try {
      await deleteProfile(profileId);
      setProfiles(await fetchProfiles());
      showToast("ok", `已从手机启动器删除 ${profileId}`);
    } catch (err) {
      showToast("err", `删除启动项失败：${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleExportLog = () => {
    const content = logs.map((l) => `[${l.stream}] ${l.text}`).join("\n");
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${activeRun ? activeRun.run_id : "ddbg"}.log`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const filteredLogs = useMemo(() => {
    let matcher: RegExp | null = null;
    if (searchText.trim()) {
      try {
        matcher = useRegex ? new RegExp(searchText.trim(), "i") : null;
      } catch {
        matcher = null;
      }
    }
    const qLower = searchText.trim().toLowerCase();

    return logs.filter((entry) => {
      const lower = entry.text.toLowerCase();
      if (streamFilter === "stdout" && entry.stream !== "stdout") return false;
      if (streamFilter === "stderr" && entry.stream !== "stderr") return false;
      if (streamFilter === "proton_log" && entry.stream !== "proton_log") return false;
      if (streamFilter === "err" && !lower.includes("err:") && !lower.includes("fatal") && !lower.includes("traceback") && !lower.includes("vk_error_")) {
        return false;
      }
      if (streamFilter === "warn" && !lower.includes("warn:")) return false;
      if (streamFilter === "fixme" && !lower.includes("fixme:")) return false;
      if (qLower) {
        if (matcher) return matcher.test(entry.text);
        return lower.includes(qLower);
      }
      return true;
    });
  }, [logs, streamFilter, searchText, useRegex]);

  const handleJumpToLine = (lineNumber: number) => {
    setStreamFilter("all");
    setSearchText("");
    setAutoScroll(false);
    setTab("logs");
    setHighlightLine(lineNumber);
  };

  const diagErrorCount = diagnostics.filter((d) => d.severity === "error").length;
  const diagWarnCount = diagnostics.filter((d) => d.severity === "warning").length;
  const showRemoteFull = tab === "remote";
  const showRemoteSplit = splitRemote && !showRemoteFull;
  const remotePaneClass = showRemoteFull
    ? "remote-pane-full"
    : showRemoteSplit
    ? "split-left"
    : "hidden";

  return (
    <div className="app-shell">
      <TopBar
        localStatus={localStatus}
        agentInfo={agentInfo}
        agentError={agentError}
        onRefresh={() => void refreshAll()}
        onOpenConnect={handleOpenConnect}
      />

      {toast && <div className={`toast toast-${toast.kind}`}>{toast.text}</div>}

      <div className="workspace">
        <Sidebar
          agentInfo={agentInfo}
          apps={apps}
          selectedApp={selectedApp}
          manifest={manifest}
          selectedExe={selectedExe}
          prefixes={prefixes}
          selectedPrefix={selectedPrefix}
          selectedProton={selectedProton}
          verb={verb}
          mode={mode}
          argsText={argsText}
          timeoutText={timeoutText}
          presets={localStatus?.presets ?? []}
          selectedPresets={selectedPresets}
          envRows={envRows}
          runs={runs}
          profiles={profiles}
          activeRunId={activeRun?.run_id ?? null}
          isRunning={activeRun?.status === "running"}
          starting={startingRun}
          uploading={uploading}
          uploadMessage={uploadMessage}
          onSelectApp={(a) => {
            setSelectedApp(a);
            void refreshManifest(a);
          }}
          onDeleteApp={(a) => void handleDeleteApp(a)}
          onSelectExe={setSelectedExe}
          onUploadFiles={(a, items) => void handleUploadFiles(a, items)}
          onSelectPrefix={setSelectedPrefix}
          onResetPrefix={(p) => void handleResetPrefix(p)}
          onDeletePrefix={(p) => void handleDeletePrefix(p)}
          onSelectProton={setSelectedProton}
          onChangeVerb={setVerb}
          onChangeMode={setMode}
          onChangeArgs={setArgsText}
          onChangeTimeout={setTimeoutText}
          onTogglePreset={handleTogglePreset}
          onChangeEnvRows={setEnvRows}
          onStartRun={() => void handleStartRun()}
          onKillRun={() => void handleKillRun()}
          onInspectRun={(r) => void handleInspectRun(r)}
          onSaveProfile={(name, notes) => void handleSaveProfile(name, notes)}
          onLoadProfile={handleLoadProfile}
          onDeleteProfile={(pid) => void handleDeleteProfile(pid)}
        />

        <main className="main-pane">
          <div className="tabs-bar">
            <div className="tabs">
              <button
                className={`tab ${tab === "logs" ? "tab-active" : ""}`}
                onClick={() => setTab("logs")}
              >
                实时日志 ({filteredLogs.length}/{logs.length})
              </button>
              <button
                className={`tab ${tab === "diagnostics" ? "tab-active" : ""}`}
                onClick={() => setTab("diagnostics")}
              >
                智能归因 ({diagnostics.length})
                {diagErrorCount > 0 && <span className="tab-dot tab-dot-err">{diagErrorCount}</span>}
                {diagErrorCount === 0 && diagWarnCount > 0 && (
                  <span className="tab-dot tab-dot-warn">{diagWarnCount}</span>
                )}
              </button>
              <button
                className={`tab ${tab === "logcat" ? "tab-active" : ""}`}
                onClick={() => setTab("logcat")}
              >
                adb logcat
              </button>
              <button
                className={`tab ${tab === "remote" ? "tab-active" : ""}`}
                onClick={() => {
                  setSplitRemote(false);
                  setTab("remote");
                }}
              >
                远程操控
                {remoteConnected && <span className="dot dot-ok" />}
              </button>
            </div>

            <div className="row gap-sm">
              <button
                className={`btn btn-xs ${splitRemote ? "btn-primary" : "btn-secondary"}`}
                onClick={() => {
                  if (tab === "remote") {
                    setTab("logs");
                    setSplitRemote(true);
                  } else {
                    setSplitRemote((v) => !v);
                  }
                }}
                title="开启/关闭左侧远程画面 + 右侧调试日志分屏模式（不断开当前视频流）"
              >
                {showRemoteSplit ? "关闭分屏" : "分屏操控"}
              </button>

              {activeRun && (
                <div className="run-meta-bar">
                  <span className="mono">{activeRun.run_id}</span>
                  <span>
                    {activeRun.app}/{activeRun.exe}
                  </span>
                  <span
                    className={`run-badge ${
                      activeRun.status === "running"
                        ? "st-run"
                        : activeRun.exit_code === 0
                        ? "st-ok"
                        : "st-err"
                    }`}
                  >
                    {activeRun.status}
                    {activeRun.exit_code !== null ? ` (${activeRun.exit_code})` : ""}
                  </span>
                  {activeRun.status !== "running" && (
                    <span className="muted-inline">{(activeRun.duration_ms / 1000).toFixed(2)}s</span>
                  )}
                </div>
              )}
            </div>
          </div>

          <div className={`main-body ${showRemoteSplit ? "main-body-split" : ""}`}>
            <div className={remotePaneClass}>
              <RemoteScreenPanel
                ref={remoteRef}
                adbFound={Boolean(localStatus?.adb_found)}
                hasDevice={Boolean(localStatus?.device)}
                compact={showRemoteSplit}
                onConnectionChange={setRemoteConnected}
              />
            </div>

            <div className={showRemoteFull ? "hidden" : "split-right"}>
              {tab === "logs" && (
                <div className="logs-panel">
                  <div className="toolbar">
                    <div className="row gap-xs flex-wrap">
                      {(
                        [
                          ["all", "全部"],
                          ["stdout", "stdout"],
                          ["stderr", "stderr"],
                          ["proton_log", "proton"],
                          ["err", "err:"],
                          ["warn", "warn:"],
                          ["fixme", "fixme:"],
                        ] as [StreamFilter, string][]
                      ).map(([key, label]) => (
                        <button
                          key={key}
                          className={`btn btn-xs ${streamFilter === key ? "btn-primary" : "btn-secondary"}`}
                          onClick={() => setStreamFilter(key)}
                        >
                          {label}
                        </button>
                      ))}
                    </div>

                    <div className="row gap-xs">
                      <input
                        className="input input-sm"
                        placeholder="搜索日志..."
                        value={searchText}
                        onChange={(e) => setSearchText(e.target.value)}
                      />
                      <label className="checkbox-inline" title="启用正则表达式搜索">
                        <input
                          type="checkbox"
                          checked={useRegex}
                          onChange={(e) => setUseRegex(e.target.checked)}
                        />
                        正则
                      </label>
                      <label className="checkbox-inline">
                        <input
                          type="checkbox"
                          checked={autoScroll}
                          onChange={(e) => setAutoScroll(e.target.checked)}
                        />
                        跟随滚动
                      </label>
                      <button
                        className="btn btn-xs btn-secondary"
                        disabled={logs.length === 0}
                        onClick={handleExportLog}
                      >
                        导出 .log
                      </button>
                    </div>
                  </div>

                  <VirtualLogList
                    entries={filteredLogs}
                    autoScroll={autoScroll}
                    highlightLine={highlightLine}
                    emptyText={
                      activeRun
                        ? "当前筛选条件下无匹配日志。"
                        : "在左侧上传并选择 .exe，点击「启动运行」即可实时查看真机日志流。"
                    }
                  />
                </div>
              )}

              {tab === "diagnostics" && (
                <DiagnosticsPanel diagnostics={diagnostics} onJumpToLine={handleJumpToLine} />
              )}

              {tab === "logcat" && (
                <LogcatPanel
                  adbFound={Boolean(localStatus?.adb_found)}
                  presets={localStatus?.logcat_presets ?? {}}
                />
              )}
            </div>
          </div>
        </main>
      </div>

      {connectOpen && (
        <div className="modal-backdrop" onClick={() => setConnectOpen(false)}>
          <div className="modal modal-sm" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <span>切换连接（USB / 局域网）</span>
              <button className="btn btn-xs btn-secondary" onClick={() => setConnectOpen(false)}>
                关闭
              </button>
            </div>
            <div className="modal-body">
              <div className="field">
                <label className="label">设备端 Agent 地址</label>
                <input
                  className="input"
                  placeholder="http://192.168.1.50:18080"
                  value={connUrl}
                  onChange={(e) => setConnUrl(e.target.value)}
                />
              </div>
              <div className="field">
                <label className="label">Bearer Token（`dd_agent.py --lan` 启动时打印）</label>
                <input
                  className="input"
                  type="password"
                  placeholder="USB 模式留空"
                  value={connToken}
                  onChange={(e) => setConnToken(e.target.value)}
                />
              </div>
              <div className="field">
                <label className="label">无线 ADB 地址（可选，用于局域网远控/截屏/logcat）</label>
                <input
                  className="input"
                  placeholder="192.168.1.50:5555"
                  value={connAdb}
                  onChange={(e) => setConnAdb(e.target.value)}
                />
              </div>
              <label className="checkbox-inline mt-md">
                <input
                  type="checkbox"
                  checked={connSave}
                  onChange={(e) => setConnSave(e.target.checked)}
                />
                保存到 ~/.ddbg/config.json（CLI 与 `ddbg mcp` 同步生效）
              </label>
              <div className="row justify-between gap-sm mt-md">
                <button
                  className="btn btn-secondary"
                  disabled={connBusy}
                  onClick={() =>
                    void handleApplyConnect({
                      agent_url: "http://127.0.0.1:18080",
                      token: null,
                      adb_address: null,
                    })
                  }
                >
                  切回 USB 模式
                </button>
                <button
                  className="btn btn-primary"
                  disabled={connBusy || !connUrl.trim()}
                  onClick={() => void handleApplyConnect()}
                >
                  {connBusy ? "连接中..." : "应用并连接"}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
