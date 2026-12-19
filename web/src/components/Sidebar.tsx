import { useRef, useState } from "react";
import type {
  AgentInfo,
  AppItem,
  AppManifest,
  DebugPreset,
  EnvRow,
  LauncherProfile,
  PrefixItem,
  RunRecord,
} from "../types";
import { formatBytes } from "../api";

interface SidebarProps {
  agentInfo: AgentInfo | null;
  apps: AppItem[];
  selectedApp: string;
  manifest: AppManifest | null;
  selectedExe: string;
  prefixes: PrefixItem[];
  selectedPrefix: string;
  selectedProton: string;
  verb: string;
  mode: string;
  argsText: string;
  timeoutText: string;
  presets: DebugPreset[];
  selectedPresets: string[];
  envRows: EnvRow[];
  runs: RunRecord[];
  profiles: LauncherProfile[];
  activeRunId: string | null;
  isRunning: boolean;
  starting?: boolean;
  uploading: boolean;
  uploadMessage: string | null;
  onSelectApp: (app: string) => void;
  onDeleteApp: (app: string) => void;
  onSelectExe: (exe: string) => void;
  onUploadFiles: (appName: string, items: { file: File; relativePath: string }[]) => void;
  onSelectPrefix: (prefix: string) => void;
  onResetPrefix: (prefix: string) => void;
  onDeletePrefix: (prefix: string) => void;
  onSelectProton: (proton: string) => void;
  onChangeVerb: (verb: string) => void;
  onChangeMode: (mode: string) => void;
  onChangeArgs: (val: string) => void;
  onChangeTimeout: (val: string) => void;
  onTogglePreset: (name: string) => void;
  onChangeEnvRows: (rows: EnvRow[]) => void;
  onStartRun: () => void;
  onKillRun: () => void;
  onInspectRun: (run: RunRecord) => void;
  onSaveProfile: (name: string, notes: string) => void;
  onLoadProfile: (profile: LauncherProfile) => void;
  onDeleteProfile: (profileId: string) => void;
}

interface FileSystemEntryLike {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  file?: (cb: (f: File) => void, err?: (e: unknown) => void) => void;
  createReader?: () => { readEntries: (cb: (entries: FileSystemEntryLike[]) => void) => void };
}

async function readEntryRecursive(
  entry: FileSystemEntryLike,
  prefix = ""
): Promise<{ file: File; relativePath: string }[]> {
  const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
  if (entry.isFile && entry.file) {
    const f = await new Promise<File>((resolve, reject) => entry.file!(resolve, reject));
    return [{ file: f, relativePath: rel }];
  }
  if (entry.isDirectory && entry.createReader) {
    const reader = entry.createReader();
    const out: { file: File; relativePath: string }[] = [];
    while (true) {
      const batch = await new Promise<FileSystemEntryLike[]>((resolve) =>
        reader.readEntries(resolve)
      );
      if (!batch.length) break;
      for (const child of batch) {
        out.push(...(await readEntryRecursive(child, rel)));
      }
    }
    return out;
  }
  return [];
}

function shortStableHash(str: string): string {
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0).toString(16).padStart(8, "0").slice(0, 6);
}

function sanitizeAppName(raw: string): string {
  const stripped = raw.trim().replace(/\.(zip|exe)$/i, "");
  const ascii = stripped
    .replace(/[^A-Za-z0-9._-]+/g, "_")
    .replace(/^[^A-Za-z0-9]+/, "")
    .replace(/_+$/, "")
    .slice(0, 120);
  if (ascii && /^[A-Za-z0-9]/.test(ascii)) {
    return ascii;
  }
  return stripped ? `app_${shortStableHash(stripped)}` : "demo";
}

export function Sidebar(props: SidebarProps) {
  const [uploadAppName, setUploadAppName] = useState("");
  const [newPrefixName, setNewPrefixName] = useState("");
  const [dragOver, setDragOver] = useState(false);
  const [saveBoxOpen, setSaveBoxOpen] = useState(false);
  const [profileName, setProfileName] = useState("");
  const [profileNotes, setProfileNotes] = useState("");
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const folderInputRef = useRef<HTMLInputElement | null>(null);

  const fileList = Object.keys(props.manifest?.files ?? {}).sort((a, b) => {
    const aExe = a.toLowerCase().endsWith(".exe") ? 0 : 1;
    const bExe = b.toLowerCase().endsWith(".exe") ? 0 : 1;
    if (aExe !== bExe) return aExe - bExe;
    return a.localeCompare(b);
  });
  const exeFiles = fileList.filter((f) => f.toLowerCase().endsWith(".exe"));

  const prefixNames = Array.from(
    new Set(["default", props.selectedPrefix, ...props.prefixes.map((p) => p.name)].filter(Boolean))
  );

  const triggerUpload = (items: { file: File; relativePath: string }[]) => {
    if (!items.length) return;
    const guessed = sanitizeAppName(items[0].relativePath.split("/")[0] || items[0].file.name);
    const targetApp = sanitizeAppName(uploadAppName.trim() || props.selectedApp || guessed);
    setUploadAppName(targetApp);
    props.onUploadFiles(targetApp, items);
  };

  const handleDrop = async (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragOver(false);
    const dtItems = Array.from(e.dataTransfer.items || []);
    const collected: { file: File; relativePath: string }[] = [];

    for (const item of dtItems) {
      const webkitEntry = (item as unknown as { webkitGetAsEntry?: () => FileSystemEntryLike | null })
        .webkitGetAsEntry?.();
      if (webkitEntry) {
        collected.push(...(await readEntryRecursive(webkitEntry)));
      } else {
        const f = item.getAsFile();
        if (f) collected.push({ file: f, relativePath: f.name });
      }
    }
    triggerUpload(collected);
  };

  const handleFilePick = (files: FileList | null) => {
    if (!files || !files.length) return;
    const items = Array.from(files).map((f) => ({
      file: f,
      relativePath: (f as unknown as { webkitRelativePath?: string }).webkitRelativePath || f.name,
    }));
    triggerUpload(items);
  };

  const addEnvRow = () => {
    props.onChangeEnvRows([
      ...props.envRows,
      { id: `${Date.now()}-${Math.random()}`, key: "", value: "" },
    ]);
  };

  const updateEnvRow = (id: string, field: "key" | "value", value: string) => {
    props.onChangeEnvRows(
      props.envRows.map((r) => (r.id === id ? { ...r, [field]: value } : r))
    );
  };

  const removeEnvRow = (id: string) => {
    props.onChangeEnvRows(props.envRows.filter((r) => r.id !== id));
  };

  const canRun = Boolean(
    props.agentInfo && props.selectedApp && props.selectedExe && !props.isRunning && !props.starting
  );

  return (
    <aside className="sidebar">
      {/* 1. Upload */}
      <section className="card">
        <div className="card-title">1. 推送应用包（增量同步）</div>
        <div className="row gap-sm">
          <input
            className="input flex-1"
            placeholder="目标应用名（留空自动取文件名）"
            value={uploadAppName}
            onChange={(e) => setUploadAppName(e.target.value)}
          />
        </div>
        <div
          className={`dropzone ${dragOver ? "dropzone-active" : ""}`}
          onDragOver={(e) => {
            e.preventDefault();
            setDragOver(true);
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={handleDrop}
        >
          <div className="dropzone-text">
            {props.uploading ? "正在校验 SHA256 并上传..." : "拖拽 .exe / 文件夹 / .zip 到此处"}
          </div>
          <div className="row gap-sm justify-center">
            <button
              className="btn btn-xs btn-secondary"
              disabled={props.uploading}
              onClick={() => fileInputRef.current?.click()}
            >
              选文件 / .zip
            </button>
            <button
              className="btn btn-xs btn-secondary"
              disabled={props.uploading}
              onClick={() => folderInputRef.current?.click()}
            >
              选文件夹
            </button>
          </div>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            hidden
            onChange={(e) => {
              handleFilePick(e.target.files);
              e.target.value = "";
            }}
          />
          <input
            ref={folderInputRef}
            type="file"
            multiple
            hidden
            {...({ webkitdirectory: "" } as Record<string, string>)}
            onChange={(e) => {
              handleFilePick(e.target.files);
              e.target.value = "";
            }}
          />
        </div>
        {props.uploadMessage && <div className="hint-text">{props.uploadMessage}</div>}
      </section>

      {/* 2. App & Exe selection */}
      <section className="card">
        <div className="card-title">2. 已上传应用与目标可执行文件</div>
        {props.apps.length === 0 ? (
          <div className="muted-text">设备工作区暂无应用，请先在上方上传。</div>
        ) : (
          <div className="row gap-sm">
            <select
              className="select flex-1"
              value={props.selectedApp}
              onChange={(e) => props.onSelectApp(e.target.value)}
            >
              {props.apps.map((a) => (
                <option key={a.name} value={a.name}>
                  {a.name} ({a.file_count} 文件 · {formatBytes(a.total_bytes)})
                </option>
              ))}
            </select>
            <button
              className="btn btn-xs btn-danger-ghost"
              disabled={!props.selectedApp}
              onClick={() => props.onDeleteApp(props.selectedApp)}
              title="删除此应用"
            >
              删除
            </button>
          </div>
        )}

        {props.selectedApp && (
          <div className="field">
            <label className="label">可执行文件（.exe 优先）</label>
            {fileList.length === 0 ? (
              <div className="muted-text">应用目录为空</div>
            ) : (
              <select
                className="select"
                value={props.selectedExe}
                onChange={(e) => props.onSelectExe(e.target.value)}
              >
                {(exeFiles.length > 0 ? exeFiles : fileList).map((f) => (
                  <option key={f} value={f}>
                    {f}
                  </option>
                ))}
              </select>
            )}
          </div>
        )}
      </section>

      {/* 3. Runtime config */}
      <section className="card">
        <div className="card-title">3. 运行参数与 Prefix</div>

        <div className="field">
          <label className="label">Proton 版本</label>
          <select
            className="select"
            value={props.selectedProton}
            onChange={(e) => props.onSelectProton(e.target.value)}
          >
            {(props.agentInfo?.protons ?? []).length === 0 ? (
              <option value="">(未检测到 Proton)</option>
            ) : (
              props.agentInfo!.protons.map((p) => (
                <option key={p.name} value={p.name}>
                  {p.name}
                </option>
              ))
            )}
          </select>
        </div>

        <div className="grid-2">
          <div className="field">
            <label className="label">执行模式 (verb)</label>
            <select
              className="select"
              value={props.verb}
              onChange={(e) => props.onChangeVerb(e.target.value)}
            >
              <option value="wine">wine (推荐)</option>
              <option value="runinprefix">runinprefix</option>
              <option value="run">run</option>
              <option value="waitforexitandrun">waitforexitandrun</option>
            </select>
          </div>
          <div className="field">
            <label className="label">显示模式</label>
            <select
              className="select"
              value={props.mode}
              onChange={(e) => props.onChangeMode(e.target.value)}
            >
              <option value="gui">gui (图形)</option>
              <option value="headless">headless (无头)</option>
            </select>
          </div>
        </div>

        <div className="field">
          <label className="label">Wine Prefix（隔离容器）</label>
          <div className="row gap-sm">
            <select
              className="select flex-1"
              value={props.selectedPrefix}
              onChange={(e) => props.onSelectPrefix(e.target.value)}
            >
              {prefixNames.map((name) => {
                const info = props.prefixes.find((p) => p.name === name);
                return (
                  <option key={name} value={name}>
                    {name}
                    {info ? ` (${formatBytes(info.total_bytes)})` : " (新建)"}
                  </option>
                );
              })}
            </select>
            <button
              className="btn btn-xs btn-secondary"
              onClick={() => props.onResetPrefix(props.selectedPrefix)}
              title="清空并重建此 Prefix"
            >
              重置
            </button>
            <button
              className="btn btn-xs btn-danger-ghost"
              disabled={!props.prefixes.some((p) => p.name === props.selectedPrefix)}
              onClick={() => props.onDeletePrefix(props.selectedPrefix)}
              title="删除此 Prefix"
            >
              删
            </button>
          </div>
          <div className="row gap-sm mt-xs">
            <input
              className="input flex-1"
              placeholder="输入新 Prefix 名后点切换..."
              value={newPrefixName}
              onChange={(e) => setNewPrefixName(e.target.value)}
            />
            <button
              className="btn btn-xs btn-secondary"
              onClick={() => {
                const clean = sanitizeAppName(newPrefixName.trim());
                if (clean) {
                  props.onSelectPrefix(clean);
                  setNewPrefixName("");
                }
              }}
            >
              新建/切换
            </button>
          </div>
        </div>

        <div className="grid-2">
          <div className="field">
            <label className="label">命令行参数</label>
            <input
              className="input"
              placeholder="--help --foo=1"
              value={props.argsText}
              onChange={(e) => props.onChangeArgs(e.target.value)}
            />
          </div>
          <div className="field">
            <label className="label">超时强杀 (秒)</label>
            <input
              className="input"
              type="number"
              min="1"
              placeholder="留空不限时"
              value={props.timeoutText}
              onChange={(e) => props.onChangeTimeout(e.target.value)}
            />
          </div>
        </div>

        {/* Presets */}
        <div className="field">
          <label className="label">调试预设</label>
          <div className="preset-list">
            {props.presets.map((preset) => {
              const checked = props.selectedPresets.includes(preset.name);
              return (
                <label
                  key={preset.name}
                  className={`preset-chip ${checked ? "preset-chip-on" : ""}`}
                  title={preset.description}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => props.onTogglePreset(preset.name)}
                  />
                  <span>{preset.label}</span>
                </label>
              );
            })}
          </div>
        </div>

        {/* Custom env */}
        <div className="field">
          <div className="row justify-between">
            <label className="label">自定义环境变量</label>
            <button className="btn btn-xs btn-ghost" onClick={addEnvRow}>
              + 添加
            </button>
          </div>
          {props.envRows.map((row) => (
            <div key={row.id} className="row gap-xs mt-xs">
              <input
                className="input flex-1"
                placeholder="KEY"
                value={row.key}
                onChange={(e) => updateEnvRow(row.id, "key", e.target.value)}
              />
              <input
                className="input flex-1"
                placeholder="VALUE"
                value={row.value}
                onChange={(e) => updateEnvRow(row.id, "value", e.target.value)}
              />
              <button
                className="btn btn-xs btn-danger-ghost"
                onClick={() => removeEnvRow(row.id)}
              >
                ×
              </button>
            </div>
          ))}
        </div>

        <div className="row gap-sm mt-md">
          {props.isRunning ? (
            <button className="btn btn-danger flex-1" onClick={props.onKillRun}>
              ■ 强杀任务 (Kill)
            </button>
          ) : (
            <button className="btn btn-primary flex-1" disabled={!canRun} onClick={props.onStartRun}>
              {props.starting ? "正在准备虚拟屏并启动..." : "▶ 启动运行"}
            </button>
          )}
          <button
            className="btn btn-secondary"
            disabled={!props.agentInfo || !props.selectedApp || !props.selectedExe}
            title="将当前调通的 Proton / Prefix / 参数 / 环境变量保存到手机桌面启动器"
            onClick={() => {
              if (!saveBoxOpen) {
                const defaultName = props.selectedExe.split("/").pop()?.replace(/\.exe$/i, "") || props.selectedApp;
                setProfileName(defaultName);
                setProfileNotes("");
              }
              setSaveBoxOpen((v) => !v);
            }}
          >
            📌 存到手机
          </button>
        </div>

        {saveBoxOpen && (
          <div className="field mt-sm" style={{ padding: "8px", border: "1px solid var(--border)", borderRadius: "8px" }}>
            <div className="label">保存到手机「DroidDeck 联调助手」启动器</div>
            <input
              className="input mt-xs"
              placeholder="应用显示名称（如 ClickerConquest）"
              value={profileName}
              onChange={(e) => setProfileName(e.target.value)}
            />
            <input
              className="input mt-xs"
              placeholder="备注（可选，如 Godot Vulkan 无闪烁）"
              value={profileNotes}
              onChange={(e) => setProfileNotes(e.target.value)}
            />
            <div className="row gap-xs mt-xs">
              <button
                className="btn btn-xs btn-primary flex-1"
                onClick={() => {
                  props.onSaveProfile(profileName.trim() || props.selectedApp, profileNotes.trim());
                  setSaveBoxOpen(false);
                }}
              >
                确认保存
              </button>
              <button className="btn btn-xs btn-ghost" onClick={() => setSaveBoxOpen(false)}>
                取消
              </button>
            </div>
          </div>
        )}
      </section>

      {/* 3.5 Saved Launcher Profiles */}
      <section className="card">
        <div className="card-title">手机启动器配置 ({props.profiles.length})</div>
        {props.profiles.length === 0 ? (
          <div className="muted-text">调试通过后点上方「📌 存到手机」，即可在 DroidDeck 桌面一键启动。</div>
        ) : (
          <div className="runs-list">
            {props.profiles.map((p) => (
              <div key={p.id} className="run-item" style={{ cursor: "default" }}>
                <div className="run-item-top">
                  <span className="run-target">{p.name}</span>
                  <div className="row gap-xs">
                    <button
                      className="btn btn-xs btn-secondary"
                      title="载入此配置到上方运行表单"
                      onClick={() => props.onLoadProfile(p)}
                    >
                      载入
                    </button>
                    <button
                      className="btn btn-xs btn-danger-ghost"
                      title="从手机启动器删除"
                      onClick={() => props.onDeleteProfile(p.id)}
                    >
                      ×
                    </button>
                  </div>
                </div>
                <div className="run-item-sub">
                  {p.exe_path || `${p.app}/${p.exe}`} · {p.proton || "默认 Proton"}
                  {p.args.length > 0 ? ` · ${p.args.join(" ")}` : ""}
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* 4. Recent runs */}
      <section className="card">
        <div className="card-title">最近任务 ({props.runs.length})</div>
        {props.runs.length === 0 ? (
          <div className="muted-text">尚无运行记录。</div>
        ) : (
          <div className="runs-list">
            {props.runs.slice(0, 10).map((r) => {
              const active = r.run_id === props.activeRunId;
              const statusClass =
                r.status === "running"
                  ? "st-run"
                  : r.exit_code === 0
                  ? "st-ok"
                  : "st-err";
              return (
                <button
                  key={r.run_id}
                  className={`run-item ${active ? "run-item-active" : ""}`}
                  onClick={() => props.onInspectRun(r)}
                >
                  <div className="run-item-top">
                    <span className="run-target">
                      {r.app}/{r.exe}
                    </span>
                    <span className={`run-badge ${statusClass}`}>
                      {r.status === "running" ? "running" : `${r.status}:${r.exit_code ?? "-"}`}
                    </span>
                  </div>
                  <div className="run-item-sub">
                    {r.run_id} · {(r.duration_ms / 1000).toFixed(2)}s · {r.prefix}
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </section>
    </aside>
  );
}
