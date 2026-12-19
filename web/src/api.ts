import type {
  AgentInfo,
  AppItem,
  AppManifest,
  Diagnostic,
  LauncherProfile,
  LocalStatus,
  PrefixItem,
  RunRecord,
  UploadBatchResult,
} from "./types";

async function jsonFetch<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      msg = data.detail || data.message || msg;
    } catch {
      const text = await resp.text();
      if (text) msg = text;
    }
    throw new Error(msg);
  }
  return resp.json() as Promise<T>;
}

export function fetchLocalStatus(): Promise<LocalStatus> {
  return jsonFetch<LocalStatus>("/local/status");
}

export function connectEndpoint(payload: {
  agent_url: string;
  token?: string | null;
  adb_address?: string | null;
  no_adb?: boolean;
  save?: boolean;
}): Promise<{
  ok: boolean;
  agent_url: string;
  has_token: boolean;
  serial: string | null;
  adb_message: string | null;
}> {
  return jsonFetch("/local/connect", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function fetchAgentInfo(): Promise<AgentInfo> {
  return jsonFetch<AgentInfo>("/api/info");
}

export async function fetchApps(): Promise<AppItem[]> {
  const data = await jsonFetch<{ apps: AppItem[] }>("/api/apps");
  return data.apps ?? [];
}

export function fetchAppManifest(app: string): Promise<AppManifest> {
  return jsonFetch<AppManifest>(`/api/apps/${encodeURIComponent(app)}/manifest`);
}

export function deleteApp(app: string): Promise<{ deleted: string }> {
  return jsonFetch(`/api/apps/${encodeURIComponent(app)}`, { method: "DELETE" });
}

export async function uploadBatch(
  app: string,
  items: { file: File; relativePath: string }[]
): Promise<UploadBatchResult> {
  const form = new FormData();
  for (const item of items) {
    form.append("files", item.file, item.file.name);
    form.append("relative_paths", item.relativePath);
  }
  return jsonFetch<UploadBatchResult>(
    `/local/apps/${encodeURIComponent(app)}/upload-batch`,
    { method: "POST", body: form }
  );
}

export async function fetchPrefixes(): Promise<PrefixItem[]> {
  const data = await jsonFetch<{ prefixes: PrefixItem[] }>("/api/prefixes");
  return data.prefixes ?? [];
}

export function resetPrefix(name: string): Promise<{ reset: string; path: string }> {
  return jsonFetch(`/api/prefixes/${encodeURIComponent(name)}/reset`, { method: "POST" });
}

export function deletePrefix(name: string): Promise<{ deleted: string }> {
  return jsonFetch(`/api/prefixes/${encodeURIComponent(name)}`, { method: "DELETE" });
}

export async function fetchRuns(): Promise<RunRecord[]> {
  const data = await jsonFetch<{ runs: RunRecord[] }>("/api/runs");
  return data.runs ?? [];
}

export async function fetchRunLog(runId: string): Promise<string> {
  const resp = await fetch(`/api/runs/${encodeURIComponent(runId)}/log`);
  if (!resp.ok) throw new Error(`Failed to fetch log: HTTP ${resp.status}`);
  return resp.text();
}

export function startRun(payload: {
  app: string;
  exe: string;
  args: string[];
  proton?: string;
  prefix: string;
  mode: string;
  verb: string;
  env: Record<string, string>;
  timeout?: number | null;
}): Promise<RunRecord> {
  return jsonFetch<RunRecord>("/api/runs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function killRun(runId: string): Promise<RunRecord> {
  return jsonFetch<RunRecord>(`/api/runs/${encodeURIComponent(runId)}/kill`, {
    method: "POST",
  });
}

export async function fetchProfiles(): Promise<LauncherProfile[]> {
  try {
    const data = await jsonFetch<{ profiles: LauncherProfile[] }>("/api/profiles");
    return data.profiles ?? [];
  } catch {
    return [];
  }
}

export function saveProfile(payload: {
  id?: string;
  name: string;
  app?: string | null;
  exe?: string | null;
  exe_path?: string | null;
  args: string[];
  proton?: string | null;
  prefix: string;
  mode: string;
  verb: string;
  wrap?: string;
  presets: string[];
  env: Record<string, string>;
  notes?: string;
}): Promise<LauncherProfile> {
  return jsonFetch<LauncherProfile>("/api/profiles", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function deleteProfile(profileId: string): Promise<{ deleted: string }> {
  return jsonFetch(`/api/profiles/${encodeURIComponent(profileId)}`, {
    method: "DELETE",
  });
}

export async function analyzeLog(
  text: string,
  exitCode: number | null,
  status: string | null
): Promise<Diagnostic[]> {
  const data = await jsonFetch<{ diagnostics: Diagnostic[] }>("/local/analyze", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, exit_code: exitCode, status }),
  });
  return data.diagnostics ?? [];
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "-";
  const units = ["B", "KB", "MB", "GB"];
  let val = bytes;
  for (const unit of units) {
    if (val < 1024 || unit === "GB") {
      return unit === "B" ? `${Math.round(val)} B` : `${val.toFixed(1)} ${unit}`;
    }
    val /= 1024;
  }
  return `${bytes} B`;
}
