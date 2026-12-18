import type { Diagnostic } from "../types";

interface DiagnosticsPanelProps {
  diagnostics: Diagnostic[];
  onJumpToLine: (lineNumber: number) => void;
}

export function DiagnosticsPanel({ diagnostics, onJumpToLine }: DiagnosticsPanelProps) {
  const errCount = diagnostics.filter((d) => d.severity === "error").length;
  const warnCount = diagnostics.filter((d) => d.severity === "warning").length;
  const infoCount = diagnostics.filter((d) => d.severity === "info").length;

  return (
    <div className="diag-panel">
      <div className="diag-summary">
        <span className="pill pill-err">错误: {errCount}</span>
        <span className="pill pill-warn">警告: {warnCount}</span>
        <span className="pill pill-info">提示: {infoCount}</span>
      </div>

      {diagnostics.length === 0 ? (
        <div className="empty-state">
          未命中已知故障特征。若程序仍异常，建议勾选 <code>wine-debug</code> 预设重新运行以捕获完整 DLL 与错误日志。
        </div>
      ) : (
        <div className="diag-list">
          {diagnostics.map((d) => (
            <div key={d.rule_id} className={`diag-card diag-${d.severity}`}>
              <div className="diag-header">
                <span className={`diag-sev sev-${d.severity}`}>{d.severity.toUpperCase()}</span>
                <span className="diag-cat">{d.category}</span>
                <span className="diag-title">{d.title}</span>
              </div>
              <p className="diag-text">{d.summary}</p>
              {d.tags.length > 0 && (
                <div className="diag-tags">
                  {d.tags.map((t) => (
                    <span key={t} className="diag-tag">
                      {t}
                    </span>
                  ))}
                </div>
              )}
              {d.suggestions.length > 0 && (
                <ul className="diag-suggestions">
                  {d.suggestions.map((s, i) => (
                    <li key={i}>{s}</li>
                  ))}
                </ul>
              )}
              {d.evidence.length > 0 && (
                <div className="diag-evidence">
                  <div className="diag-ev-label">命中日志（点击跳转定位）：</div>
                  {d.evidence.map((ev) => (
                    <button
                      key={ev.line_number}
                      className="ev-line"
                      onClick={() => onJumpToLine(ev.line_number)}
                    >
                      <span className="ev-ln">L{ev.line_number}</span>
                      <span className="ev-text">{ev.line}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
