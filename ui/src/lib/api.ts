/**
 * HTTP client for the FastAPI bridge server REST endpoints.
 */

import type {
  ArtifactPreview,
  BrowseResponse,
  CreateRunRequest,
  CreateRunResponse,
  ReuseMode,
  RunArtifact,
  RunMemoryPreview,
  RunSummary,
  SignedUploadDescriptor,
  UploadProgress,
  UploadUrlsRequest,
  UploadUrlsResponse,
} from "./types";

export interface RunStateResponse {
  run_id: string;
  name?: string | null;
  created_by?: string | null;
  summary?: string | null;
  timestamp?: string | null;
  is_template?: boolean;
  reference_run_id?: string | null;
  reference_run_ids?: string[];
  reference_run_name?: string | null;
  reference_run_names?: Record<string, string>;
  reuse_mode?: ReuseMode;
  plan_kind?: "plan_ready" | "needs_clarification";
  privacy_notice?: string | null;
  study_tag?: string | null;
  phase: string;
  state?: {
    user_directive?: string;
    data_path?: string;
    raw_metadata?: string;
    analysis_plan?: string;
    plan_kind?: "plan_ready" | "needs_clarification";
    privacy_notice?: string | null;
    plan_approved?: boolean;
    executed_code_blocks?: Array<{
      code: string;
      logs: string;
      error: boolean;
    }>;
    generated_plots?: string[];
    critic_feedback?: string;
    is_approved?: boolean;
    error_count?: number;
  };
  memory?: unknown;
  /** True when the run was interrupted by a backend crash (e.g. OOM). */
  interrupted?: boolean;
  plan_rejected?: boolean;
  cancelled?: boolean;
  failure_reason?: string | null;
  error?: string | null;
}

/**
 * Resolve the backend API base URL.
 * Uses NEXT_PUBLIC_API_URL when explicitly set ("/" or "same-origin" selects
 * same-origin relative paths for reverse proxies / Cloud IAP); otherwise derives
 * the current browser hostname on port 8000 for LAN/remote deployments.
 */
export function getApiUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL?.trim();
  if (configured) {
    if (configured === "/" || configured.toLowerCase() === "same-origin") {
      return "";
    }
    return configured.replace(/\/+$/, "");
  }
  if (typeof window !== "undefined") {
    const { protocol, hostname } = window.location;
    return `${protocol}//${hostname}:8000`;
  }
  return "http://localhost:8000";
}

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${getApiUrl()}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...init?.headers,
    },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(body.detail || `HTTP ${res.status}`);
  }
  return res.json();
}

/** Browse the data/ directory on the server. */
export async function browseData(): Promise<BrowseResponse> {
  return fetchJson<BrowseResponse>("/api/data/browse");
}

export interface ListRunsParams {
  q?: string;
  status?: string;
  approved_only?: boolean;
  templates_only?: boolean;
  created_by?: string;
  study_tag?: string;
}

/** List or search past completed and active runs. */
export async function listRuns(params?: ListRunsParams): Promise<RunSummary[]> {
  const qs = new URLSearchParams();
  if (params?.q?.trim()) qs.set("q", params.q.trim());
  if (params?.status) qs.set("status", params.status);
  if (params?.approved_only) qs.set("approved_only", "true");
  if (params?.templates_only) qs.set("templates_only", "true");
  if (params?.created_by?.trim()) qs.set("created_by", params.created_by.trim());
  if (params?.study_tag?.trim()) qs.set("study_tag", params.study_tag.trim());
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const data = await fetchJson<{ runs: RunSummary[] }>(`/api/runs${suffix}`);
  return data.runs;
}

/** Create a new analysis run. */
export async function createRun(
  req: CreateRunRequest
): Promise<CreateRunResponse> {
  return fetchJson<CreateRunResponse>("/api/runs", {
    method: "POST",
    body: JSON.stringify(req),
  });
}

export interface RunReportResponse {
  report: string;
  primary_report: string;
  audit_details: string;
}

/** Get a completed run's structured report markdown. */
export async function getRunReport(
  runId: string
): Promise<RunReportResponse> {
  const data = await fetchJson<{
    report: string;
    primary_report?: string;
    audit_details?: string;
  }>(`/api/runs/${encodeURIComponent(runId)}/report`);
  return {
    report: data.report,
    primary_report: data.primary_report ?? data.report,
    audit_details: data.audit_details ?? "",
  };
}

/** Submit an HITL plan decision over REST (reliable fallback when WebSocket is reconnecting). */
export async function submitHitlDecision(
  runId: string,
  decision: "approve" | "reject",
  feedback?: string
): Promise<{ status: string; run_id: string; decision: string }> {
  return fetchJson(`/api/runs/${encodeURIComponent(runId)}/hitl`, {
    method: "POST",
    body: JSON.stringify({
      decision,
      feedback: feedback?.trim() || undefined,
    }),
  });
}

/** Cancel the active run. */
export async function cancelRun(runId: string): Promise<void> {
  await fetchJson(`/api/runs/${encodeURIComponent(runId)}/cancel`, {
    method: "POST",
  });
}

/** Permanently delete a past run. */
export async function deleteRun(
  runId: string,
  adminKey?: string
): Promise<{ status: string; run_id: string }> {
  return fetchJson(`/api/runs/${encodeURIComponent(runId)}`, {
    method: "DELETE",
    headers: adminKey ? { "X-Admin-Key": adminKey } : undefined,
  });
}

/** Rename an existing run (pass null or empty string to clear). */
export async function renameRun(
  runId: string,
  name: string | null
): Promise<{ run_id: string; name: string | null; is_template?: boolean }> {
  return fetchJson(`/api/runs/${encodeURIComponent(runId)}`, {
    method: "PATCH",
    body: JSON.stringify({ name }),
  });
}

/** Update a run's name and/or template pin status. */
export async function updateRunMetadata(
  runId: string,
  payload: { name?: string | null; is_template?: boolean }
): Promise<{ run_id: string; name: string | null; is_template: boolean }> {
  return fetchJson(`/api/runs/${encodeURIComponent(runId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

/** Fetch sanitized structured methodology & artifact preview for a reference run. */
export async function getRunMemory(runId: string): Promise<RunMemoryPreview> {
  return fetchJson<RunMemoryPreview>(
    `/api/runs/${encodeURIComponent(runId)}/memory`
  );
}

/** Generate or regenerate a short summary for a completed run. */
export async function regenerateRunSummary(
  runId: string
): Promise<{ run_id: string; summary: string }> {
  return fetchJson(`/api/runs/${encodeURIComponent(runId)}/summary`, {
    method: "POST",
  });
}

/** Fetch lightweight auth config (admin gate + Cloud IAP identity metadata). */
export async function getAuthConfig(): Promise<{
  delete_requires_admin_key: boolean;
  admin_key_enabled?: boolean;
  iap_admin_enabled?: boolean;
  current_user_email?: string | null;
  is_admin?: boolean;
}> {
  return fetchJson("/api/config/auth");
}

/** Resolve a backend plot URL or raw data URL for rendering in <img> tags. */
export function resolvePlotSrc(urlOrPath: string): string {
  const trimmed = urlOrPath.trim();
  if (
    !trimmed ||
    trimmed.startsWith("http://") ||
    trimmed.startsWith("https://") ||
    trimmed.startsWith("data:")
  ) {
    return trimmed;
  }
  const apiUrl = getApiUrl();
  return `${apiUrl}${trimmed.startsWith("/") ? trimmed : `/${trimmed}`}`;
}

export class UploadConflictError extends Error {
  conflictingPaths: string[];
  constructor(message: string, conflictingPaths: string[]) {
    super(message);
    this.name = "UploadConflictError";
    this.conflictingPaths = conflictingPaths;
  }
}

/** Request GCS V4 Signed Upload URLs from the backend. */
export async function requestUploadUrls(
  req: UploadUrlsRequest
): Promise<UploadUrlsResponse> {
  const res = await fetch(`${getApiUrl()}/api/data/upload-urls`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(req),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = body?.detail;
    if (res.status === 409 && detail && typeof detail === "object") {
      const conflicts = Array.isArray(detail.conflicting_paths)
        ? detail.conflicting_paths.map(String)
        : [];
      const msg =
        typeof detail.message === "string"
          ? detail.message
          : "One or more files already exist in GCS.";
      throw new UploadConflictError(msg, conflicts);
    }
    throw new Error(
      typeof detail === "string" ? detail : `HTTP ${res.status}`
    );
  }
  return res.json();
}

function isHiddenOrIgnoredUploadPath(relPath: string): boolean {
  const clean = relPath.replace(/\\/g, "/").replace(/^\/+/, "");
  if (!clean) return true;
  const parts = clean.split("/");
  return parts.some(
    (part) =>
      !part ||
      part === "." ||
      part === ".." ||
      part.startsWith(".") ||
      part.toLowerCase() === "thumbs.db"
  );
}

function uploadBlobWithPut(
  url: string,
  file: File,
  headers: Record<string, string>,
  onBytesDelta: (delta: number) => void
): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    let reported = 0;
    xhr.open("PUT", url, true);
    for (const [key, value] of Object.entries(headers)) {
      xhr.setRequestHeader(key, value);
    }
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable) {
        const delta = Math.max(0, ev.loaded - reported);
        reported = ev.loaded;
        if (delta > 0) onBytesDelta(delta);
      }
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        if (file.size > reported) {
          onBytesDelta(file.size - reported);
        }
        resolve();
      } else {
        reject(new Error(`GCS upload failed (${xhr.status}) for ${file.name}`));
      }
    };
    xhr.onerror = () => {
      reject(new Error(`Network error uploading ${file.name} to GCS`));
    };
    xhr.send(file);
  });
}

const RESUMABLE_CHUNK_BYTES = 8 * 1024 * 1024; // 8 MiB (multiple of 256 KiB)
const RESUMABLE_MAX_RETRIES = 2;

function sleepMs(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function parseGcsRangeEnd(rangeHeader: string | null): number | null {
  if (!rangeHeader) return null;
  const match = /bytes=\d+-(\d+)/i.exec(rangeHeader);
  if (!match) return null;
  const end = Number(match[1]);
  return Number.isFinite(end) ? end : null;
}

async function queryResumableUploadedOffset(
  sessionUrl: string,
  total: number
): Promise<number | null> {
  try {
    const statusRes = await fetch(sessionUrl, {
      method: "PUT",
      headers: {
        "Content-Range": `bytes */${total}`,
      },
    });
    if (statusRes.ok) {
      return total;
    }
    if (statusRes.status === 308) {
      const rangeEnd = parseGcsRangeEnd(statusRes.headers.get("Range"));
      return rangeEnd !== null ? rangeEnd + 1 : 0;
    }
  } catch {
    // Ignore status probe failure; caller handles retry decision.
  }
  return null;
}

async function uploadBlobResumable(
  descriptor: SignedUploadDescriptor,
  file: File,
  onBytesDelta: (delta: number) => void
): Promise<void> {
  const contentType =
    descriptor.required_headers["Content-Type"] || "application/octet-stream";

  const initRes = await fetch(descriptor.upload_url, {
    method: "POST",
    headers: descriptor.required_headers,
  });
  if (!initRes.ok) {
    throw new Error(
      `Failed to initiate resumable upload (${initRes.status}) for ${file.name}`
    );
  }
  const sessionUrl = initRes.headers.get("Location");
  if (!sessionUrl) {
    throw new Error(
      `Missing Location header from GCS resumable upload initiation for ${file.name}`
    );
  }

  const total = file.size;
  if (total === 0) {
    const emptyRes = await fetch(sessionUrl, {
      method: "PUT",
      headers: {
        "Content-Type": contentType,
        "Content-Range": "bytes */0",
      },
      body: file,
    });
    if (!emptyRes.ok) {
      throw new Error(
        `Failed uploading empty file ${file.name} (${emptyRes.status})`
      );
    }
    return;
  }

  let offset = 0;
  while (offset < total) {
    const end = Math.min(offset + RESUMABLE_CHUNK_BYTES, total);
    const chunk = file.slice(offset, end);
    const isFinalChunk = end === total;

    let attempt = 0;
    let nextOffset = offset;
    let done = false;

    while (!done) {
      let chunkRes: Response | null = null;
      let fetchErr: unknown = null;
      try {
        chunkRes = await fetch(sessionUrl, {
          method: "PUT",
          headers: {
            "Content-Type": contentType,
            "Content-Range": `bytes ${offset}-${end - 1}/${total}`,
          },
          body: chunk,
        });
      } catch (err) {
        fetchErr = err;
      }

      if (chunkRes) {
        if (chunkRes.ok) {
          nextOffset = total;
          done = true;
          break;
        }
        if (chunkRes.status === 308) {
          const rangeEnd = parseGcsRangeEnd(chunkRes.headers.get("Range"));
          const candidateNext =
            rangeEnd !== null
              ? Math.min(end, rangeEnd + 1)
              : !isFinalChunk
                ? end
                : offset;
          if (candidateNext > offset) {
            nextOffset = candidateNext;
            done = true;
            break;
          }
          if (attempt >= RESUMABLE_MAX_RETRIES) {
            throw new Error(
              `Resumable upload stalled at byte ${offset} for ${file.name}`
            );
          }
        } else {
          const isTransient =
            chunkRes.status === 429 || chunkRes.status >= 500;
          if (!isTransient || attempt >= RESUMABLE_MAX_RETRIES) {
            throw new Error(
              `Resumable upload chunk failed (${chunkRes.status}) for ${file.name}`
            );
          }
        }
      } else if (attempt >= RESUMABLE_MAX_RETRIES) {
        throw fetchErr instanceof Error
          ? fetchErr
          : new Error(`Network error uploading chunk for ${file.name}`);
      }

      const backoffMs = 500 * Math.pow(3, attempt);
      attempt += 1;
      await sleepMs(backoffMs);

      const confirmed = await queryResumableUploadedOffset(sessionUrl, total);
      if (confirmed !== null && confirmed > offset) {
        nextOffset = Math.min(total, confirmed);
        done = true;
      }
    }

    const delta = Math.max(0, nextOffset - offset);
    if (delta > 0) {
      onBytesDelta(delta);
    }
    offset = nextOffset;
  }
}

export interface LocalUploadItem {
  file: File;
  relativePath: string;
}

/**
 * Upload one or more local files (or a BIDS directory tree) directly to GCS
 * using backend-signed V4 URLs (lazily signed per batch so multi-GB uploads
 * do not suffer from 15-minute URL expiration), returning uploaded paths.
 */
export async function uploadFilesToGcs(
  items: LocalUploadItem[],
  options?: {
    datasetPrefix?: string;
    allowOverwrite?: boolean;
    onProgress?: (progress: UploadProgress) => void;
    concurrency?: number;
  }
): Promise<string[]> {
  const cleanItems = items
    .map((item) => ({
      file: item.file,
      relativePath: item.relativePath.replace(/\\/g, "/").replace(/^\/+/, ""),
    }))
    .filter((item) => !isHiddenOrIgnoredUploadPath(item.relativePath));

  if (cleanItems.length === 0) {
    throw new Error("No valid non-hidden files selected for upload.");
  }

  const totalFiles = cleanItems.length;
  const totalBytes = cleanItems.reduce((sum, item) => sum + item.file.size, 0);
  let completedFiles = 0;
  let uploadedBytes = 0;

  const emitProgress = (currentFile?: string) => {
    options?.onProgress?.({
      completedFiles,
      totalFiles,
      uploadedBytes: Math.min(uploadedBytes, totalBytes),
      totalBytes,
      currentFile,
    });
  };
  emitProgress(cleanItems[0]?.relativePath);

  const SIGN_BATCH_SIZE = 200;
  const concurrency = Math.max(1, Math.min(options?.concurrency ?? 4, 8));
  const uploadedRelPaths: string[] = [];

  for (let i = 0; i < cleanItems.length; i += SIGN_BATCH_SIZE) {
    const slice = cleanItems.slice(i, i + SIGN_BATCH_SIZE);
    const resp = await requestUploadUrls({
      dataset_prefix: options?.datasetPrefix?.trim() || undefined,
      allow_overwrite: Boolean(options?.allowOverwrite),
      files: slice.map(({ file, relativePath }) => ({
        relative_path: relativePath,
        content_type: file.type || "application/octet-stream",
        size_bytes: file.size,
      })),
    });

    const batchTasks = resp.uploads.map((descriptor, idx) => ({
      item: slice[idx],
      descriptor,
    }));
    let cursor = 0;

    const worker = async () => {
      while (cursor < batchTasks.length) {
        const taskIdx = cursor++;
        const { item, descriptor } = batchTasks[taskIdx];
        emitProgress(descriptor.relative_path);
        const onBytesDelta = (delta: number) => {
          uploadedBytes += delta;
          emitProgress(descriptor.relative_path);
        };
        if (descriptor.resumable || descriptor.method === "POST") {
          await uploadBlobResumable(descriptor, item.file, onBytesDelta);
        } else {
          await uploadBlobWithPut(
            descriptor.upload_url,
            item.file,
            descriptor.required_headers,
            onBytesDelta
          );
        }
        completedFiles += 1;
        emitProgress(descriptor.relative_path);
      }
    };

    await Promise.all(
      Array.from({ length: Math.min(concurrency, batchTasks.length) }, () =>
        worker()
      )
    );
    uploadedRelPaths.push(...batchTasks.map((t) => t.descriptor.relative_path));
  }

  return uploadedRelPaths;
}

/** Get the WebSocket URL for streaming a run (optionally resuming after `lastSeq`). */
export function getStreamUrl(runId: string, lastSeq?: number): string {
  const apiUrl = getApiUrl();
  let wsBase: string;
  if (!apiUrl) {
    if (typeof window !== "undefined") {
      const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
      wsBase = `${wsProto}//${window.location.host}`;
    } else {
      wsBase = "ws://localhost:8000";
    }
  } else {
    wsBase = apiUrl.replace(/^http/, "ws");
  }
  const base = `${wsBase}/api/runs/${encodeURIComponent(runId)}/stream`;
  if (typeof lastSeq === "number" && lastSeq > 0) {
    return `${base}?last_seq=${encodeURIComponent(String(lastSeq))}`;
  }
  return base;
}

/** Get the URL for a plot image. */
export function getPlotUrl(runId: string, filename: string): string {
  return `${getApiUrl()}/api/runs/${encodeURIComponent(runId)}/plots/${encodeURIComponent(filename)}`;
}

/** List downloadable artifacts for a run. */
export async function listRunArtifacts(runId: string): Promise<RunArtifact[]> {
  const res = await fetchJson<{ run_id: string; artifacts: RunArtifact[] }>(
    `/api/runs/${encodeURIComponent(runId)}/artifacts`
  );
  return res.artifacts || [];
}

/** Build a direct download URL for a run artifact (handles nested relative paths). */
export function getArtifactDownloadUrl(runId: string, artifactPath: string): string {
  const encodedPath = artifactPath
    .split("/")
    .filter(Boolean)
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  return `${getApiUrl()}/api/runs/${encodeURIComponent(runId)}/artifacts/${encodedPath}`;
}

/** Fetch an inline text/table preview for a run artifact. */
export async function getArtifactPreview(
  runId: string,
  artifactPath: string
): Promise<ArtifactPreview> {
  return fetchJson<ArtifactPreview>(
    `${getArtifactDownloadUrl(runId, artifactPath)}?preview=true`
  );
}

/** Get the active or completed state of a run. */
export async function getRunState(runId: string): Promise<RunStateResponse> {
  return fetchJson<RunStateResponse>(
    `/api/runs/${encodeURIComponent(runId)}/state`
  );
}
