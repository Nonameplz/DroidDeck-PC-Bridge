import { useEffect, useRef, useState } from "react";
import type { LogEntry } from "../types";

const ROW_HEIGHT = 22;
const OVERSCAN = 20;

interface VirtualLogListProps {
  entries: LogEntry[];
  autoScroll: boolean;
  highlightLine?: number | null;
  emptyText?: string;
}

function classifyLineClass(entry: LogEntry): string {
  const lower = entry.text.toLowerCase();
  if (lower.includes("err:") || lower.includes("fatal") || lower.includes("traceback") || lower.includes("vk_error_")) {
    return "log-err";
  }
  if (lower.includes("warn:")) {
    return "log-warn";
  }
  if (lower.includes("fixme:")) {
    return "log-fixme";
  }
  if (entry.stream === "stderr") return "log-stderr";
  if (entry.stream === "proton_log") return "log-proton";
  if (entry.stream === "system") return "log-system";
  if (entry.stream === "logcat") return "log-logcat";
  return "log-stdout";
}

function streamBadge(entry: LogEntry): string {
  switch (entry.stream) {
    case "stdout":
      return "OUT";
    case "stderr":
      return "ERR";
    case "proton_log":
      return "PRO";
    case "system":
      return "SYS";
    case "logcat":
      return "CAT";
  }
}

export function VirtualLogList({
  entries,
  autoScroll,
  highlightLine,
  emptyText = "暂无日志输出。",
}: VirtualLogListProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(500);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const update = () => setViewportHeight(el.clientHeight || 500);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  useEffect(() => {
    if (!autoScroll) return;
    const el = containerRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
  }, [entries.length, autoScroll]);

  useEffect(() => {
    if (!highlightLine) return;
    const idx = entries.findIndex((e) => e.lineNumber === highlightLine);
    if (idx < 0) return;
    const el = containerRef.current;
    if (!el) return;
    const targetTop = Math.max(0, idx * ROW_HEIGHT - viewportHeight / 3);
    el.scrollTop = targetTop;
    setScrollTop(targetTop);
  }, [highlightLine, entries, viewportHeight]);

  const totalHeight = entries.length * ROW_HEIGHT;
  const startIndex = Math.max(0, Math.floor(scrollTop / ROW_HEIGHT) - OVERSCAN);
  const endIndex = Math.min(
    entries.length,
    Math.ceil((scrollTop + viewportHeight) / ROW_HEIGHT) + OVERSCAN
  );
  const visible = entries.slice(startIndex, endIndex);

  return (
    <div
      ref={containerRef}
      className="virtual-log-container"
      onScroll={(e) => setScrollTop(e.currentTarget.scrollTop)}
    >
      {entries.length === 0 ? (
        <div className="empty-state">{emptyText}</div>
      ) : (
        <div style={{ height: totalHeight, position: "relative" }}>
          <div
            style={{
              position: "absolute",
              top: startIndex * ROW_HEIGHT,
              left: 0,
              right: 0,
            }}
          >
            {visible.map((entry) => {
              const isHighlighted = highlightLine === entry.lineNumber;
              return (
                <div
                  key={`${entry.lineNumber}-${entry.stream}`}
                  className={`log-row ${classifyLineClass(entry)} ${isHighlighted ? "log-highlight" : ""}`}
                  style={{ height: ROW_HEIGHT, lineHeight: `${ROW_HEIGHT}px` }}
                >
                  <span className="log-ln">{entry.lineNumber}</span>
                  <span className={`log-tag tag-${entry.stream}`}>{streamBadge(entry)}</span>
                  <span className="log-text" title={entry.text}>
                    {entry.text}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
