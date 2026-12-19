export interface DebugPreset {
  name: string;
  label: string;
  description: string;
  env: Record<string, string>;
}

export interface LogcatPresetMeta {
  label: string;
  description: string;
}

export interface ScrcpyStatus {
  available: boolean;
  version?: string | null;
}

export interface AdbDevice {
  serial: string;
  state: string;
  model: string | null;
  device: string | null;
  product?: string | null;
}

export interface LocalStatus {
  version: string;
  agent_url: string;
  has_token?: boolean;
  no_adb?: boolean;
  serial?: string | null;
  connection_mode: "usb" | "lan";
  adb_found: boolean;
  adb_error: string | null;
  forward_active: boolean;
  device: AdbDevice | null;
  devices: AdbDevice[];
  scrcpy: ScrcpyStatus;
  presets: DebugPreset[];
  logcat_presets: Record<string, LogcatPresetMeta>;
}

export interface ProtonInfo {
  name: string;
  dir: string;
  proton_script: string;
}

export interface AgentInfo {
  version: string;
  mock: boolean;
  hostname: string;
  arch: string;
  platform: string;
  python_version: string;
  workspace: string;
  workspace_free_mb: number;
  steam_dir: string;
  protons: ProtonInfo[];
  env: Record<string, string>;
  env_snapshot_loaded: boolean;
  env_snapshot_keys: number;
  active_runs: number;
}

export interface AppItem {
  name: string;
  file_count: number;
  total_bytes: number;
}

export interface ManifestFile {
  size: number;
  sha256: string;
  mtime: number;
}

export interface AppManifest {
  app: string;
  exists: boolean;
  files: Record<string, ManifestFile>;
}

export interface PrefixItem {
  name: string;
  path: string;
  file_count: number;
  total_bytes: number;
}

export interface RunRecord {
  run_id: string;
  app: string;
  exe: string;
  args: string[];
  proton: string;
  prefix: string;
  mode: string;
  status: string;
  pid: number | null;
  exit_code: number | null;
  started_at: number;
  ended_at: number | null;
  duration_ms: number;
}

export type LogStream = "stdout" | "stderr" | "proton_log" | "system" | "logcat";

export interface LogEntry {
  lineNumber: number;
  stream: LogStream;
  text: string;
}

export interface EvidenceLine {
  line_number: number;
  line: string;
}

export interface Diagnostic {
  rule_id: string;
  severity: "error" | "warning" | "info";
  category: string;
  title: string;
  summary: string;
  suggestions: string[];
  evidence: EvidenceLine[];
  tags: string[];
}

export interface EnvRow {
  id: string;
  key: string;
  value: string;
}

export interface UploadBatchResult {
  app: string;
  uploaded: string[];
  skipped: string[];
  total_bytes: number;
  file_count: number;
}

export interface LauncherProfile {
  id: string;
  name: string;
  app: string | null;
  exe: string | null;
  exe_path: string | null;
  args: string[];
  proton: string | null;
  prefix: string;
  mode: string;
  verb: string;
  wrap: string;
  wrap_args: string[];
  presets: string[];
  env: Record<string, string>;
  notes: string;
  created_at?: number;
  updated_at?: number;
  last_run_at?: number | null;
}
