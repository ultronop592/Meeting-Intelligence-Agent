import { z } from "zod";
import type {
  ActionItemRow,
  ActionItemStatus,
  DispatchMeetingRequest,
  DispatchMeetingResponse,
  HealthResponse,
  MeetingDetailResponse,
  MeetingListItem,
  MeetingProcessingStatusResponse,
  ParticipantRow,
  ProcessMeetingRequest,
  ProcessMeetingStartResponse,
  SendResult,
  UpdateActionItemRequest,
  UploadResponse,
  UploadAudioResult,
  PresignedUploadResponse,
  AgentQueryRequest,
  AgentQueryResponse,
  ChatSessionListItem,
  ChatSessionDetail,
  CreateChatSessionRequest,
  ToolName,
  ToolStatusResponse,
  TestConnectionResponse,
  ShareLinkResponse,
  PublicMeetingResponse,
  LiveChunkTranscriptionResponse,
} from "@/types/api";
import { apiRequest } from "@/lib/api/client";
import { prepareUploadFile, type PrepareUploadOptions } from "@/lib/audio-extractor";

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000";

function getAuthToken(): string | null {
  if (typeof window === "undefined") {
    return null;
  }
  return localStorage.getItem("mia_token");
}

async function uploadAudioWithProgress(
  file: File,
  onProgress?: (percent: number) => void,
  signal?: AbortSignal
): Promise<UploadResponse> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const form = new FormData();
    form.append("file", file);

    xhr.open("POST", `${API_BASE_URL}/meeting/upload`);
    xhr.withCredentials = true;

    const token = getAuthToken();
    if (token) {
      xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    }

    xhr.upload.onprogress = (event) => {
      if (!onProgress || !event.lengthComputable) return;
      const percent = Math.min(100, Math.round((event.loaded / event.total) * 100));
      onProgress(percent);
    };

    if (signal) {
      if (signal.aborted) {
        reject(new DOMException("Upload aborted", "AbortError"));
        return;
      }

      signal.addEventListener(
        "abort",
        () => {
          xhr.abort();
          reject(new DOMException("Upload aborted", "AbortError"));
        },
        { once: true }
      );
    }

    xhr.onerror = () => reject(new Error("Upload failed due to network error."));
    xhr.onabort = () => reject(new DOMException("Upload aborted", "AbortError"));

    xhr.onload = () => {
      const raw = xhr.responseText || "";
      let payload: unknown;

      try {
        payload = raw ? (JSON.parse(raw) as unknown) : undefined;
      } catch {
        payload = undefined;
      }

      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(payload as UploadResponse);
        return;
      }

      const detail =
        typeof payload === "object" && payload !== null && "detail" in payload
          ? String((payload as { detail?: string }).detail || "")
          : "";
      reject(new Error(detail || `Upload failed (${xhr.status})`));
    };

    xhr.send(form);
  });
}

function uploadToS3WithProgress(
  presignedUrl: string,
  file: File,
  contentType: string,
  onProgress?: (percent: number) => void,
  signal?: AbortSignal
): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", presignedUrl);
    xhr.setRequestHeader("Content-Type", contentType);

    xhr.upload.onprogress = (event) => {
      if (!onProgress || !event.lengthComputable) return;
      const percent = Math.min(100, Math.round((event.loaded / event.total) * 100));
      onProgress(percent);
    };

    if (signal) {
      if (signal.aborted) {
        reject(new DOMException("Upload aborted", "AbortError"));
        return;
      }

      signal.addEventListener(
        "abort",
        () => {
          xhr.abort();
          reject(new DOMException("Upload aborted", "AbortError"));
        },
        { once: true }
      );
    }

    xhr.onerror = () => reject(new Error("Upload to cloud storage failed due to network error."));
    xhr.onabort = () => reject(new DOMException("Upload aborted", "AbortError"));

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve();
      } else {
        reject(new Error(`Direct storage upload failed with status ${xhr.status}`));
      }
    };

    xhr.send(file);
  });
}

async function uploadAudioDirectOrFallback(
  rawFile: File,
  onProgress?: (percent: number) => void,
  signal?: AbortSignal,
  options?: Omit<PrepareUploadOptions, "signal">
): Promise<UploadAudioResult> {
  const prepared = await prepareUploadFile(rawFile, {
    ...options,
    signal,
  });
  const file = prepared.file;

  options?.onStageChange?.("uploading");
  const uploadStartMs = performance.now();

  // ─── Stage 1: TUS resumable upload (browser → Supabase, no backend proxy) ───
  // Supports large file sizes (tested up to 1 GB configured maximum).
  // Automatically resumes on reconnect; uses 6 MB chunks.
  try {
    const { tusUploadToSupabase } = await import("@/lib/api/tus-upload");
    const result = await tusUploadToSupabase(file, onProgress, signal);
    const uploadSeconds = Number(((performance.now() - uploadStartMs) / 1000).toFixed(2));
    console.info(`[Upload] TUS completed ${result.filename} (${result.size_mb} MB) in ${uploadSeconds}s`);
    return {
      filename: result.filename,
      storage_key: result.storage_key,
      size_bytes: result.size_bytes,
      size_mb: result.size_mb,
    };
  } catch (err) {
    if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) {
      throw err;
    }
    console.warn(
      "TUS resumable upload unavailable or failed, falling back to presigned PUT:",
      err
    );
  }

  // ─── Stage 2: Presigned S3 PUT URL (direct, single PUT, ≤ ~50 MB on Supabase) ───
  try {
    const contentType = file.type || "application/octet-stream";
    const presignedInfo = await apiRequest<PresignedUploadResponse>(
      "/meeting/presigned-upload-url",
      {
        method: "POST",
        body: JSON.stringify({
          filename: file.name,
          content_type: contentType,
        }),
      }
    );

    if (presignedInfo.direct_upload_available && presignedInfo.presigned_url && presignedInfo.storage_key) {
      await uploadToS3WithProgress(
        presignedInfo.presigned_url,
        file,
        presignedInfo.content_type || contentType,
        onProgress,
        signal
      );
      const uploadSeconds = Number(((performance.now() - uploadStartMs) / 1000).toFixed(2));
      const sizeMb = Number((file.size / (1024 * 1024)).toFixed(2));
      console.info(`[Upload] Presigned PUT completed ${file.name} (${sizeMb} MB) in ${uploadSeconds}s`);

      return {
        filename: file.name,
        storage_key: presignedInfo.storage_key,
        size_bytes: file.size,
        size_mb: sizeMb,
      };
    }
  } catch (err) {
    if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) {
      throw err;
    }
    console.warn(
      "Presigned PUT upload unavailable or failed, falling back to server upload:",
      err
    );
  }

  // ─── Stage 3: Legacy server-proxy upload (multipart via FastAPI) ───
  // Only used when cloud storage is not configured (local dev / self-hosted).
  const upload = await uploadAudioWithProgress(file, onProgress, signal);
  const uploadSeconds = Number(((performance.now() - uploadStartMs) / 1000).toFixed(2));
  console.info(`[Upload] Server upload completed ${upload.filename} (${upload.size_mb} MB) in ${uploadSeconds}s`);
  return {
    filename: upload.filename,
    stored_filename: upload.stored_filename,
    storage_key: upload.storage_key || undefined,
    audio_file_path: upload.storage_key
      ? undefined
      : (upload.audio_file_path || `${process.env.NEXT_PUBLIC_UPLOAD_DIR_HINT || "/tmp/meeting-agent-uploads"}/${upload.stored_filename}`),
    size_bytes: upload.size_bytes,
    size_mb: upload.size_mb,
  };
}

const processMeetingSchema = z
  .object({
    audio_file_path: z.string().optional(),
    storage_key: z.string().optional(),
    audio_filename: z.string().min(1),
  })
  .refine((data) => Boolean(data.audio_file_path || data.storage_key), {
    message: "Either audio_file_path or storage_key must be provided",
  });

const updateActionItemSchema = z.object({
  status: z.enum(["open", "in_progress", "done"]),
});

export const meetingApi = {
  health: () => apiRequest<HealthResponse>("/health"),

  uploadAudio: (
    file: File,
    onProgress?: (percent: number) => void,
    signal?: AbortSignal,
    options?: Omit<PrepareUploadOptions, "signal">
  ) => uploadAudioDirectOrFallback(file, onProgress, signal, options),

  processMeeting: (payload: ProcessMeetingRequest) => {
    processMeetingSchema.parse(payload);

    return apiRequest<ProcessMeetingStartResponse>("/meetings/process", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  getProcessingStatus: (jobId: string) =>
    apiRequest<MeetingProcessingStatusResponse>(`/meetings/status/${jobId}`),

  listMeetings: (params?: { limit?: number; offset?: number }) => {
    const limit = params?.limit ?? 20;
    const offset = params?.offset ?? 0;

    return apiRequest<MeetingListItem[]>(`/meetings?limit=${limit}&offset=${offset}`);
  },

  getMeetingDetail: (meetingId: string) =>
    apiRequest<MeetingDetailResponse>(`/meetings/${meetingId}`),

  updateActionItem: (meetingId: string, itemId: string, status: ActionItemStatus) => {
    const payload: UpdateActionItemRequest = { status };
    updateActionItemSchema.parse(payload);

    return apiRequest<ActionItemRow>(`/meetings/${meetingId}/action-items/${itemId}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
  },

  deleteMeeting: (meetingId: string) =>
    apiRequest<{ deleted: boolean; meeting_id: string }>(`/meetings/${meetingId}`, {
      method: "DELETE",
    }),

  sendEmail: (meetingId: string) =>
    apiRequest<SendResult>(`/meetings/${meetingId}/send/email`, { method: "POST" }),

  sendSlack: (meetingId: string) =>
    apiRequest<SendResult>(`/meetings/${meetingId}/send/slack`, { method: "POST" }),

  sendJira: (meetingId: string) =>
    apiRequest<SendResult>(`/meetings/${meetingId}/send/jira`, { method: "POST" }),

  sendCalendar: (meetingId: string, daysFromNow = 7) =>
    apiRequest<SendResult>(`/meetings/${meetingId}/send/calendar?days_from_now=${daysFromNow}`, {
      method: "POST",
    }),

  dispatchMeeting: (
    meetingId: string,
    payload: DispatchMeetingRequest = { channels: ["slack", "jira", "calendar"], days_from_now: 7 }
  ) =>
    apiRequest<DispatchMeetingResponse>(`/meetings/${meetingId}/dispatch`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  updateParticipantEmail: (meetingId: string, participantId: string, email: string) =>
    apiRequest<ParticipantRow>(
      `/meetings/${meetingId}/participants/${participantId}?email=${encodeURIComponent(email)}`,
      {
        method: "PATCH",
      }
    ),

  getShareLink: (meetingId: string) =>
    apiRequest<ShareLinkResponse>(`/meetings/${meetingId}/share`),

  createShareLink: (meetingId: string, expiresInDays?: number | null) =>
    apiRequest<ShareLinkResponse>(`/meetings/${meetingId}/share`, {
      method: "POST",
      body: JSON.stringify({ expires_in_days: expiresInDays }),
    }),

  revokeShareLink: (meetingId: string) =>
    apiRequest<{ meeting_id: string; is_publicly_shared: boolean; message: string }>(
      `/meetings/${meetingId}/share`,
      { method: "DELETE" }
    ),

  getPublicMeeting: (token: string) =>
    apiRequest<PublicMeetingResponse>(`/public/share/${token}`),

  queryAgent: (payload: AgentQueryRequest) =>
    apiRequest<AgentQueryResponse>("/query", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  queryAgentStream: async (
    payload: AgentQueryRequest,
    onChunk: (chunk: string) => void,
    onDone?: (sources: string[], sessionId?: string) => void,
    signal?: AbortSignal
  ): Promise<void> => {
    const token = getAuthToken();
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
    };
    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }

    const response = await fetch(`${API_BASE_URL}/query/stream`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal,
    });

    if (!response.ok) {
      const errorText = await response.text();
      let message = "";
      try {
        const parsed = JSON.parse(errorText);
        message = parsed.detail || parsed.message;
      } catch {
        message = errorText;
      }
      throw new Error(message || `Streaming query failed (${response.status})`);
    }

    if (!response.body) {
      throw new Error("Response body is null");
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\n\n");
      buffer = lines.pop() || "";

      for (const line of lines) {
        const trimmed = line.trim();
        if (trimmed.startsWith("data: ")) {
          const jsonStr = trimmed.replace(/^data:\s*/, "");
          try {
            const data = JSON.parse(jsonStr);
            if (data.chunk) {
              onChunk(data.chunk);
            }
            if (data.done && onDone) {
              onDone(data.sources || [], data.session_id);
            }
          } catch {
            // ignore partial JSON parse errors
          }
        }
      }
    }

    if (buffer.trim().startsWith("data: ")) {
      const jsonStr = buffer.trim().replace(/^data:\s*/, "");
      try {
        const data = JSON.parse(jsonStr);
        if (data.chunk) {
          onChunk(data.chunk);
        }
        if (data.done && onDone) {
          onDone(data.sources || [], data.session_id);
        }
      } catch {
        // ignore
      }
    }
  },

  listChatSessions: (limit = 30, offset = 0) =>
    apiRequest<ChatSessionListItem[]>(`/chat/sessions?limit=${limit}&offset=${offset}`),

  createChatSession: (payload: CreateChatSessionRequest = {}) =>
    apiRequest<ChatSessionDetail>("/chat/sessions", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  getChatSession: (sessionId: string) =>
    apiRequest<ChatSessionDetail>(`/chat/sessions/${sessionId}`),

  deleteChatSession: (sessionId: string) =>
    apiRequest<{ ok: boolean; message: string }>(`/chat/sessions/${sessionId}`, {
      method: "DELETE",
    }),

  searchGlobal: (query: string, mode: "fulltext" | "semantic" = "fulltext") =>
    apiRequest<GlobalSearchResult>(`/search?q=${encodeURIComponent(query)}&mode=${mode}`),

  updateSpeakerMapping: (meetingId: string, mappings: Record<string, string>) =>
    apiRequest<SpeakerUpdateResponse>(`/meetings/${meetingId}/speakers`, {
      method: "POST",
      body: JSON.stringify(mappings),
    }),

  downloadMeetingPdf: async (meetingId: string, title?: string): Promise<void> => {
    const token = getAuthToken();
    const headers: Record<string, string> = {};
    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }

    const response = await fetch(`${API_BASE_URL}/meetings/${meetingId}/export/pdf`, {
      method: "GET",
      headers,
    });

    if (!response.ok) {
      let detail = `Failed to download PDF (${response.status})`;
      try {
        const err = await response.json();
        detail = err.detail || detail;
      } catch {
        // ignore
      }
      throw new Error(detail);
    }

    const blob = await response.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    const safeTitle = (title || "meeting")
      .toLowerCase()
      .replace(/[^a-z0-9-_]+/g, "_")
      .slice(0, 40);
    a.download = `${safeTitle}_summary.pdf`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.URL.revokeObjectURL(url);
  },

  triggerMeetingReminders: (meetingId: string, windowDays = 1) =>
    apiRequest<ReminderTriggerResponse>(`/meetings/${meetingId}/reminders/trigger?window_days=${windowDays}`, {
      method: "POST",
    }),

  getMeetingReminderStatus: (meetingId: string, windowDays = 1) =>
    apiRequest<{ meeting_id: string; items: ReminderItemStatus[] }>(
      `/meetings/${meetingId}/reminders/status?window_days=${windowDays}`
    ),

  triggerGlobalReminders: (windowDays = 1) =>
    apiRequest<ReminderTriggerResponse>(`/reminders/trigger?window_days=${windowDays}`, {
      method: "POST",
    }),

  getDetailedHealth: () =>
    apiRequest<DetailedHealthResponse>("/health/detailed"),

  transcribeLiveChunk: (chunkBlob: Blob, filename?: string, prompt?: string) =>
    transcribeLiveChunk(chunkBlob, filename, prompt),
};

export async function transcribeLiveChunk(
  chunkBlob: Blob,
  filename = "chunk.webm",
  prompt?: string
): Promise<LiveChunkTranscriptionResponse> {
  const form = new FormData();
  form.append("file", chunkBlob, filename);

  const token = getAuthToken();
  const headers: Record<string, string> = {};
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  const query = prompt ? `?prompt=${encodeURIComponent(prompt.slice(-200))}` : "";
  const res = await fetch(`${API_BASE_URL}/transcribe/live-chunk${query}`, {
    method: "POST",
    headers,
    body: form,
  });

  if (!res.ok) {
    let msg = `Live transcription failed with status ${res.status}`;
    try {
      const err = await res.json();
      if (err?.detail) msg = err.detail;
    } catch {}
    throw new Error(msg);
  }

  return res.json() as Promise<LiveChunkTranscriptionResponse>;
}

export type GlobalSearchMeetingResult = {
  id: string;
  title: string;
  short_summary: string;
  created_at: string | null;
  snippet: string;
};

export type GlobalSearchActionResult = {
  id: string;
  meeting_id: string;
  description: string;
  owner: string;
  status: string;
  priority: string;
  due_date: string;
};

export type GlobalSearchDecisionResult = {
  id: string;
  meeting_id: string;
  description: string;
  context: string;
  created_at: string | null;
};

export type GlobalSearchResult = {
  query: string;
  mode: string;
  meetings: GlobalSearchMeetingResult[];
  action_items: GlobalSearchActionResult[];
  decisions: GlobalSearchDecisionResult[];
  total_results: number;
};

export type SpeakerUpdateResponse = {
  meeting_id: string;
  diarized_transcript: string | null;
  participants: ParticipantRow[];
};

export type ReminderItemStatus = {
  id: string;
  description: string;
  owner: string;
  due_date: string;
  priority: string;
  status: string;
  is_due: boolean;
  urgency: "overdue" | "due_today" | "due_soon" | "upcoming";
  reminded_today: boolean;
  last_reminded_at: string | null;
};

export type ReminderTriggerResponse = {
  success: boolean;
  meeting_id?: string;
  summary: {
    total_checked: number;
    due_items_found: number;
    reminders_sent: number;
    already_reminded: number;
    skipped_no_contact: number;
    items: Array<{
      item_id: string;
      description: string;
      owner: string;
      status: string;
      urgency: string;
      channels?: string[];
    }>;
  };
};

export type DetailedHealthResponse = {
  status: string;
  version: string;
  database: {
    connected: boolean;
    error: string | null;
  };
  groq_api: {
    configured: boolean;
  };
  timestamp: string;
};

export const integrationsApi = {
  getIntegrations: () =>
    apiRequest<Record<ToolName, ToolStatusResponse>>("/integrations"),

  updateIntegration: (toolName: ToolName, payload: Record<string, unknown>) =>
    apiRequest<{ message: string; tool_name: string; is_active: boolean }>(`/integrations/${toolName}`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  disconnectIntegration: (toolName: ToolName) =>
    apiRequest<{ message: string }>(`/integrations/${toolName}`, {
      method: "DELETE",
    }),

  testConnection: (toolName: ToolName, payload?: Record<string, unknown>) =>
    apiRequest<TestConnectionResponse>(`/integrations/${toolName}/test`, {
      method: "POST",
      body: JSON.stringify(payload || {}),
    }),
};


