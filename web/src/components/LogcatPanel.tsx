import { useEffect, useRef, useState } from "react";
import type { LogEntry, LogcatPresetMeta } from "../types";
import { VirtualLogList } from "./VirtualLogList";

interface LogcatPanelProps {
  adbFound: boolean;
  presets: Record<string, LogcatPresetMeta>;
}

const MAX_LINES = 20000;

export function LogcatPanel({ adbFound, presets }: LogcatPanelProps) {
  const [preset, setPreset] = useState("droiddeck");
  const [query, setQuery] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const [entries, setEntries] = useState<LogEntry[]>([]);
  const [statusMsg, setStatusMsg] = useState<string>("");
  const esRef = useRef<EventSource | null>(null);
  const counterRef = useRef(0);

  const stop = () => {
    if (esRef.current) {
      esRef.current.close();
      esRef.current = null;
    }
    setStreaming(false);
  };

  const start = (nextPreset = preset, nextQuery = query) => {
    stop();
    if (!adbFound) {
      setStatusMsg("ADB 未就绪或已禁用（--no-adb），无法采集 logcat。");
      return;
    }
    const params = new URLSearchParams({ preset: nextPreset, query: nextQuery, tail: "120" });
    const es = new EventSource(`/local/logcat/stream?${params.toString()}`);
    esRef.current = es;
    setStreaming(true);
    setStatusMsg("正在连接 adb logcat...");

    es.addEventListener("meta", (e) => {
      try {
        const data = JSON.parse((e as MessageEvent).data);
        setStatusMsg(`已连接 ${data.serial}（预设: ${data.preset}）`);
      } catch {
        setStatusMsg("已连接 logcat");
      }
    });

    es.addEventListener("logcat", (e) => {
      try {
        const data = JSON.parse((e as MessageEvent).data);
        counterRef.current += 1;
        const item: LogEntry = {
          lineNumber: counterRef.current,
          stream: "logcat",
          text: String(data.line ?? ""),
        };
        setEntries((prev) => {
          const next = [...prev, item];
          return next.length > MAX_LINES ? next.slice(next.length - MAX_LINES) : next;
        });
      } catch {
        // ignore malformed frame
      }
    });

    es.onerror = () => {
      setStatusMsg("logcat 连接已断开或无可用设备。");
      stop();
    };
  };

  useEffect(() => () => stop(), []);

  const presetKeys = Object.keys(presets);

  return (
    <div className="logcat-panel">
      <div className="toolbar">
        <div className="row gap-xs flex-wrap">
          {presetKeys.map((key) => (
            <button
              key={key}
              className={`btn btn-xs ${preset === key ? "btn-primary" : "btn-secondary"}`}
              title={presets[key].description}
              onClick={() => {
                setPreset(key);
                if (streaming) start(key, query);
              }}
            >
              {presets[key].label}
            </button>
          ))}
        </div>

        <div className="row gap-xs">
          <input
            className="input input-sm"
            placeholder="关键字 / 正则过滤..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && streaming) start(preset, query);
            }}
          />
          {streaming ? (
            <button className="btn btn-xs btn-danger" onClick={stop}>
              停止
            </button>
          ) : (
            <button className="btn btn-xs btn-primary" disabled={!adbFound} onClick={() => start()}>
              开始采集
            </button>
          )}
          <button
            className="btn btn-xs btn-secondary"
            onClick={() => {
              counterRef.current = 0;
              setEntries([]);
            }}
          >
            清空
          </button>
          <label className="checkbox-inline">
            <input
              type="checkbox"
              checked={autoScroll}
              onChange={(e) => setAutoScroll(e.target.checked)}
            />
            跟随滚动
          </label>
        </div>
      </div>

      {statusMsg && <div className="subbar">{statusMsg}</div>}
      <VirtualLogList
        entries={entries}
        autoScroll={autoScroll}
        emptyText="点击「开始采集」实时查看宿主 Android 层 logcat（支持按 DroidDeck / Vulkan / FEX / ActivityManager 预设过滤）。"
      />
    </div>
  );
}
