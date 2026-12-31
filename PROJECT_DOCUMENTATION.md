# Meeting Intelligence Agent — Complete Technical Documentation

Version: 2.0.0 (`Backend/core/config.py`)  
Repository: `Meeting-Intelligence-Agent`  
Stack: FastAPI, LangGraph, Arq/Redis, PostgreSQL + pgvector, Supabase/S3/R2 Storage, Groq Whisper & GPT-OSS, Next.js 14+, Prometheus, Grafana, OpenTelemetry

---

## Table of Contents

1. [Project Overview](#1-project-overview)
2. [Problem Statement and Engineering Goals](#2-problem-statement-and-engineering-goals)
3. [System Architecture](#3-system-architecture)
4. [LangGraph Multi-Agent Pipeline](#4-langgraph-multi-agent-pipeline)
5. [Core Subsystems and Theory](#5-core-subsystems-and-theory)
6. [Database Schema and Data Model](#6-database-schema-and-data-model)
7. [API Surface and Modules](#7-api-surface-and-modules)
8. [Frontend Architecture](#8-frontend-architecture)
9. [Security, Privacy, and Governance](#9-security-privacy-and-governance)
10. [Observability, Durability, and Failure Recovery](#10-observability-durability-and-failure-recovery)
11. [Evaluation, Benchmarks, and Empirical Results](#11-evaluation-benchmarks-and-empirical-results)
12. [Configuration Reference](#12-configuration-reference)
13. [Local Development and Deployment](#13-local-development-and-deployment)
14. [Testing Strategy](#14-testing-strategy)
15. [Known Limitations and Engineering Challenges Solved](#15-known-limitations-and-engineering-challenges-solved)
16. [Repository Markdown File Audit](#16-repository-markdown-file-audit)

---

## 1. Project Overview

**Meeting Intelligence Agent** is an end-to-end, multi-agent AI platform that converts raw meeting audio or video into verified, structured organizational knowledge:

- Verbatim transcripts with optional speaker diarization and word-level timestamps.
- Evidence-grounded action items, owners, due dates, priorities, and decisions.
- Multi-factor calibrated confidence scores with human-in-the-loop review flags (`needs_review`).
- Executive and detailed meeting summaries.
- Hybrid semantic + lexical retrieval over 30–60 second transcript chunks for cited Q&A chat.
- Cross-meeting commitment tracking (detecting repeated, aging, or unresolved promises) and decision contradiction detection.
- Automated outbound integrations (Jira, Slack, Google Calendar, SendGrid email, PDF export) protected by a security policy gate, append-only audit log, and transactional outbox.

The repository is structured into four primary layers:

| Layer | Directory | Primary Responsibilities |
|---|---|---|
| Backend API & Agents | `Backend/` | FastAPI server, LangGraph pipeline, agents, SQLAlchemy ORM, Alembic migrations, Arq worker, pytest suite (267 passing tests) |
| Frontend Web App | `frontend/` | Next.js App Router UI, browser-side audio extraction (`ffmpeg.wasm` + WORKERFS), TUS/presigned/server uploads, live pipeline tracking, RAG chat, analytics |
| Evaluation & Load Tests | `eval/`, `scripts/` | Retrieval/differentiator benchmarks, upload throughput benchmarks, concurrent load tests, simulation scripts |
| Observability & Infra | `observability/`, `docker-compose.yml` | Prometheus scrape config, Grafana auto-provisioned dashboards, OpenTelemetry tracing, container orchestration |

---

## 2. Problem Statement and Engineering Goals

Standard meeting-summary tools fail in production for six recurring reasons:

1. **Large media files and slow transcription:** Raw MP4 meeting videos routinely exceed Whisper API size limits (25 MB on Groq) and waste bandwidth uploading discarded video frames.
2. **LLM hallucinations and false commitments:** Single-pass extractors fabricate owners, guess deadlines, or turn product demo descriptions into fake action items.
3. **Silent failure of verification guardrails:** Naive lexical fallbacks can accidentally override explicit LLM rejections and inflate confidence scores on unsupported claims.
4. **Rate limits and latency spikes on long meetings:** Rescanning full transcript sections during verification causes HTTP 429 back-off loops under token-per-minute (TPM) caps.
5. **Non-durable background processing:** In-process `BackgroundTasks` lose job state on worker restarts and risk duplicate side effects (double Jira tickets or emails).
6. **Poor cross-meeting recall and enterprise safety:** Full-transcript stuffing fails on long histories, ignores Hindi-English (Hinglish) code-switching, and lacks prompt-injection defenses or auditability.

The architecture solves each problem with explicit engineering contracts, deterministic programmatic verification, database-backed durability, and reproducible benchmarks.

---

## 3. System Architecture

### 3.1 High-Level Component Diagram

```mermaid
flowchart TD
    subgraph Client["Next.js Frontend (Port 3000)"]
        UI["App Router UI & Analytics"]
        REC["Live Audio Recorder"]
        EXT["Browser Audio Extractor (ffmpeg.wasm + WORKERFS)"]
        UPLOAD_CLIENT["Upload Client (TUS / Presigned PUT / Server Upload)"]
        CHAT_UI["Meeting Chat Interface"]
    end

    subgraph API["FastAPI Backend (Port 8000)"]
        MW["CORS, GZip, Request Logger, SlowAPI Rate Limiter"]
        AUTH["JWT Auth Routes (api/auth_routes.py)"]
        MEET["Meeting & Upload Routes (api/meetings.py)"]
        SEARCH["Search & Chat Routes (api/search.py, api/chat.py)"]
        COMMIT["Commitments API (api/commitments.py)"]
        INT["Integrations API (api/integrations_routes.py)"]
        METRICS["Prometheus Metrics (GET /metrics)"]
        WS["WebSocket Manager (core/ws_manager.py)"]
    end

    subgraph Async["Durable Runtime (Redis + Arq)"]
        REDIS["Redis / Upstash Redis"]
        WORKER["Arq Worker Process"]
        OUTBOX["Transactional Outbox (outbox_dispatches)"]
    end

    subgraph Pipeline["LangGraph StateGraph (Backend/graph/agent_graph.py)"]
        N1["Node 1: transcribe_audio"]
        N2["Node 2: extract_information"]
        N2B["Node 2b: verify_and_score_extractions"]
        N3["Node 3: generate_summary"]
        N4["Node 4: save_to_database"]
        N1 --> N2 --> N2B --> N3 --> N4
    end

    subgraph External["External AI & SaaS Services"]
        GROQ["Groq API (Whisper + gpt-oss-120b + gpt-oss-20b)"]
        OR["OpenRouter Fallback (Chat)"]
        SAAS["Jira / Slack / Google Calendar / SendGrid"]
    end

    subgraph Data["Persistence Layer"]
        PG["PostgreSQL + pgvector (Neon)"]
        OBJ["Object Storage (Local / S3 / R2 / Supabase)"]
    end

    subgraph Obs["Observability Stack"]
        PROM["Prometheus (Port 9090)"]
        GRAF["Grafana (Port 3001)"]
        OTEL["OpenTelemetry / LangSmith / Sentry"]
    end

    REC --> EXT --> UPLOAD_CLIENT --> MEET
    UI --> AUTH
    UI --> SEARCH
    CHAT_UI --> SEARCH
    UI --> COMMIT
    UI --> INT
    MEET --> OBJ
    MEET --> REDIS
    REDIS --> WORKER --> Pipeline
    Pipeline --> GROQ
    Pipeline --> PG
    Pipeline --> WS
    WS --> UI
    N4 --> OUTBOX --> SAAS
    SEARCH --> PG
    SEARCH --> GROQ
    SEARCH --> OR
    METRICS --> PROM --> GRAF
    API --> OTEL
```

### 3.2 End-to-End Upload and Processing Sequence

```mermaid
sequenceDiagram
    participant U as User Browser
    participant FE as Frontend (Next.js)
    participant API as FastAPI Server
    participant S as Storage (S3/R2/Local)
    participant Q as Redis / Arq Queue
    participant G as LangGraph Pipeline
    participant DB as PostgreSQL (pgvector)

    U->>FE: Drop video/audio file (e.g., 66.74 MB MP4)
    FE->>FE: Optional browser ffmpeg.wasm extract (mono 16kHz 32kbps MP3)
    FE->>API: Upload audio (TUS / Presigned PUT / Multipart POST)
    API->>S: Persist audio object
    API->>DB: Insert ProcessingJob (status=processing)
    API->>Q: Enqueue job_id
    API-->>FE: HTTP 200 (job_id)
    FE->>API: Subscribe WebSocket progress updates

    Q->>G: Execute arun_meeting_agent(job_id)
    G->>G: Node 1: extract speech MP3, silence-aware 5-min chunks (x3), Whisper
    G->>DB: Save checkpoint (transcribe_audio)
    G->>G: Node 2: Sectioned extraction (gpt-oss-120b, medium effort)
    G->>DB: Save checkpoint (extract_information)
    G->>G: Node 2b: Verify quotes + Resolve ambiguity + Score confidence
    alt >= 75% items flagged on pass 1
        G->>G: Retry extraction once with strict verification feedback
    end
    G->>DB: Save checkpoint (verify_extractions)
    G->>G: Node 3: Generate summary (gpt-oss-20b, low effort)
    G->>DB: Save checkpoint (generate_summary)
    G->>DB: Node 4: Persist meeting, items, decisions, chunks, commitments
    G-->>FE: WebSocket node_completed events
    FE->>U: Render verified summary, quotes, timestamps, review flags
```

---

## 4. LangGraph Multi-Agent Pipeline

The core execution engine is defined in `Backend/graph/agent_graph.py` using `langgraph.graph.StateGraph` parameterized by `AgentState` (`Backend/models/schemas.py`).

### 4.1 Pipeline Graph and Conditional Routing

```mermaid
flowchart LR
    START(["Start"]) --> N1["transcribe_audio"]
    N1 -->|"transcript non-empty"| N2["extract_information"]
    N1 -->|"empty/error"| END1(["END"])
    N2 -->|"extraction present"| N2B["verify_and_score_extractions"]
    N2 -->|"missing/error"| END2(["END"])
    N2B -->|"flagged >= 75% and retry < 1"| N2
    N2B -->|"otherwise"| N3["generate_summary"]
    N2B -->|"missing extraction"| END3(["END"])
    N3 -->|"summary present"| N4["save_to_database"]
    N3 -->|"missing/error"| END4(["END"])
    N4 --> END5(["END"])
```

### 4.2 Node-by-Node Breakdown

#### Node 1 — `transcribe_audio` (`Backend/agents/transcription.py`)
1. Converts video/audio to speech-optimized MP3 (`ffmpeg -vn -ac 1 -ar 16000 -c:a libmp3lame -b:a 32k speech.mp3`). Falls back to the original file if extraction fails, and cleans up temporary files afterward.
2. Uses silence-aware duration chunking even for files under 24 MB when duration exceeds `audio_chunk_duration_seconds` (default `300` seconds = 5 minutes; `audio_chunk_silence_window_seconds = 30`).
3. Splits the already-encoded speech MP3 with `-c:a copy` so audio is not encoded twice.
4. Processes chunks in parallel via `ThreadPoolExecutor` with configurable `transcription_concurrency` (default `3`).
5. Applies `WhisperRateLimiter` respecting `groq_whisper_rpm` (`20`) and `groq_whisper_asph` (`1800` audio seconds per hour), plus HTTP 429/413 `retry-after` parsing with capped retries (`whisper_max_retries = 5`).
6. Supports configurable `GROQ_WHISPER_MODEL` (default `whisper-large-v3`, optionally `whisper-large-v3-turbo`).
7. Saves completed chunk transcripts into checkpoints so retried jobs skip finished chunks.
8. Optionally performs speaker diarization using `pyannote.audio` (`Backend/tools/diarization_tool.py`) when `HF_TOKEN` is configured; otherwise falls back cleanly to plain/word-timed transcripts.

#### Node 2 — `extract_information` (`Backend/agents/extraction.py`)
1. Selects model via `LLMRouter` (`Backend/core/llm_router.py`):
   - Short transcripts (`< 3000` words): `openai/gpt-oss-20b`.
   - Long transcripts (`>= 3000` words): `openai/gpt-oss-120b`.
   - Cross-family fallback: `qwen/qwen3.8-27b` (or configured `llm_fallback_model`).
2. Splits long transcripts into overlapping word sections (`EXTRACTION_MAX_WORDS = 3500`, `EXTRACTION_OVERLAP_WORDS = 200`) instead of trimming the middle.
3. Detects Hindi-English code-switching per section (`Backend/core/hinglish_normalizer.py`) and appends Hinglish extraction guidance when detected.
4. Calls Groq with `reasoning_effort="medium"` (specifically tuned for extraction recall while keeping summary/verifier/chat on `"low"`).
5. Enforces strict action-item and decision criteria in `_SYSTEM_PROMPT_TEMPLATE`:
   - An action item must be a concrete task that a participant explicitly asked someone to do or agreed/committed to do.
   - Product features, software capabilities, UI walkthroughs, hypothetical examples, and demo explanations are not action items.
   - A decision must be an explicit choice, policy, or agreement confirmed by participants.
6. Deduplicates merged action items, decisions, participants, and key topics across sections, preferring concrete owner/due_date values over `"TBD"`.

#### Node 2b — `verify_and_score_extractions` (`Backend/graph/agent_graph.py`)
Runs three sequential sub-agents:

1. **Evidence Verifier (`Backend/agents/verifier.py`)**
   - **Phase A (Matched items):** Python locates candidate quote windows (`±1,000` characters, configurable via `VERIFIER_CONTEXT_CHARS`), merges nearby intervals, and batches matched items into minimal LLM calls (`openai/gpt-oss-20b`, `reasoning_effort="low"`). The LLM verifies task, owner, and due date.
   - **Phase B (Unmatched items):** Runs `find_relevant_excerpts_by_keyword_overlap`, stripping English and Hinglish stopwords, scoring compact sliding windows (`VERIFIER_UNMATCHED_WINDOW_CHARS = 1200`), taking up to `top_k = 3` windows, and snapping window boundaries outward to avoid cutting sentences. Zero-hit items are marked unsupported without spending an LLM call.
   - **Strict Non-Override Rule:** If the verifier LLM returns `supported=False` or `task_supported=False`, Python lexical quote matching **never overrides** it. The item gets `evidence_quote=None`, `evidence_timestamp=None`, `needs_review=True`, confidence `0.35` (actions) or `0.40` (decisions), and preserves the LLM's reasoning.
   - **Programmatic fallback:** Runs only when the LLM returned no verdict (`v_info is None`).
   - **Retry feedback loop:** If `>= 75%` of action items are flagged on the first pass (`verification_retry_count < 1`), the graph loops back to `extract_information` once with explicit anti-hallucination feedback.

2. **Ambiguity Resolver (`Backend/agents/ambiguity.py`)**
   - Detects vague ownership (`"someone should"`, `"can someone"`, `"let's look into"`) and sets `owner="Unassigned"`, `owner_status="unassigned"`, `needs_review=True`.
   - Detects tentative commitments (`"no promises"`, `"might be able to"`, `"I'll try to"`) and sets `owner_status="inferred"`, `needs_review=True`.
   - Validates stated owners against extracted meeting participants.
   - Replaces vague dates (`"soon"`, `"eventually"`, `"asap"`, `"whenever"`) with `due_date="unspecified"`, `needs_review=True`.

3. **Multi-Factor Confidence Scorer (`Backend/agents/confidence.py`)**
   - Action item confidence formula (clamped to `[0.10, 0.99]`):
     $$C_{\text{action}} = 0.35 \cdot S_{\text{grounding}} + 0.25 \cdot S_{\text{commitment}} + 0.20 \cdot S_{\text{owner}} + 0.10 \cdot S_{\text{due}} + 0.10 \cdot S_{\text{agreement}}$$
   - Decision confidence formula (clamped to `[0.15, 0.99]`):
     $$C_{\text{decision}} = 0.50 \cdot S_{\text{grounding}} + 0.30 \cdot S_{\text{context}} + 0.20 \cdot S_{\text{agreement}}$$
   - Policy threshold: `CONFIDENCE_THRESHOLD = 0.70`. Any item scoring below `0.70` is forced to `needs_review = True`.

#### Node 3 — `generate_summary` (`Backend/agents/summary.py`)
Generates a concise `title`, `short_summary`, and `detailed_summary` from structured pre-extracted data using `openai/gpt-oss-20b` with `reasoning_effort="low"`.

#### Node 4 — `save_to_database` (`Backend/db/database.py`)
1. Persists `Meeting`, `ActionItem`, `Decision`, and `Participant` rows inside a database transaction.
2. Indexes semantic memory (`Backend/core/memory_service.py`) and 30–60 second transcript chunks (`Backend/core/chunk_indexer.py`) for hybrid RAG.
3. Links repeated commitments and detects decision contradictions (`Backend/core/commitment_tracker.py`).
4. Writes outbox dispatch entries when integrations are triggered.

---

## 5. Core Subsystems and Theory

### 5.1 Multi-LLM Routing and Reasoning Effort (`Backend/core/llm_router.py`)
Not every node in an agentic workflow needs the same compute budget. Using a single large model with high reasoning everywhere increases latency, cost, and TPM rate-limit pressure.

The router assigns models and reasoning effort per task:

| Task | Model Rule | `reasoning_effort` | Fallback |
|---|---|---|---|
| Extraction (`< 3000` words) | `openai/gpt-oss-20b` | `medium` | `qwen/qwen3.8-27b` |
| Extraction (`>= 3000` words) | `openai/gpt-oss-120b` | `medium` | `openai/gpt-oss-20b` |
| Verifier | `openai/gpt-oss-20b` | `low` | `qwen/qwen3.8-27b` |
| Summary | `openai/gpt-oss-20b` | `low` | `qwen/qwen3.8-27b` |
| Chat | `openai/gpt-oss-20b` / OpenRouter | `low` | Cross-family fallback |

Every Groq completion logs prompt tokens, completion tokens, and reasoning tokens (`[LLMUsage]`), plus detailed diagnostics for `json_validate_failed` errors.

### 5.2 Hybrid Retrieval with Reciprocal Rank Fusion (`Backend/core/chunk_retriever.py`)
Single-mode retrieval suffers from complementary weaknesses:
- **Dense vector search** (cosine similarity on 768-dim `TranscriptChunk.embedding`) captures paraphrases and semantics but misses rare identifiers, acronyms, and exact names.
- **Full-text search (FTS)** (`tsvector` / `to_tsquery`) excels at exact keyword matches but fails when users paraphrase.

Reciprocal Rank Fusion (RRF) merges the top `DENSE_TOP_K = 20` vector results and `FTS_TOP_K = 20` lexical results without requiring score normalization:

$$\text{RRF}(d) = \sum_{r \in \{\text{dense}, \text{fts}\}} \frac{1}{k + \text{rank}_r(d)}, \quad k = 60$$

The top `FINAL_TOP_K = 8` fused chunks are returned with `start_ts`, `end_ts`, `speaker`, and verbatim text so chat answers cite exact timestamps instead of stuffing 60k characters into the prompt. A cross-encoder reranking hook (`_rerank_stub`) is included for future upgrade.

```mermaid
flowchart LR
    Q["User Question"] --> VEC["Dense Vector Search (pgvector / cosine, top 20)"]
    Q --> FTS["Full-Text Search (Postgres to_tsquery, top 20)"]
    VEC --> RRF["Reciprocal Rank Fusion (k = 60)"]
    FTS --> RRF
    RRF --> TOP["Top 8 Timestamp-Cited Chunks"]
    TOP --> LLM["Chat LLM Answer with Citations"]
```

### 5.3 Cross-Meeting Commitment Tracking and Contradiction Detection (`Backend/core/commitment_tracker.py`)
- **`CommitmentLink`:** Links an action item in meeting B back to an unresolved item from meeting A using semantic similarity, recording `link_type`, `confidence`, `similarity_score`, `days_unresolved`, and `status`.
- **`DecisionContradiction`:** Compares new decisions against prior decisions for conflicts, persisting `contradiction_score`, `summary`, and `resolution_status` (`detected`, `acknowledged`, `overruled`, `dismissed`).

### 5.4 Hinglish Code-Switching Support (`Backend/core/hinglish_normalizer.py`)
Enterprise meetings in South Asia routinely switch between Hindi (transliterated in Latin script) and English within the same sentence (e.g., *"Main automatic retry logic implement kar doonga by Friday"*). The normalizer detects code-switching density per transcript section and injects bilingual extraction instructions so commitments and owners in Hinglish are preserved accurately.

### 5.5 Transactional Outbox Pattern (`Backend/core/outbox.py`)
External side effects (Jira tickets, Slack messages, emails, calendar events) cannot participate in a PostgreSQL ACID transaction. Writing to `outbox_dispatches` with a unique `idempotency_key` inside the same database transaction as the meeting record guarantees:
- No lost side effects if a worker crashes immediately after committing the meeting.
- No duplicate Jira tickets or emails on retry.
- Full retry state (`retry_count`, `last_error`, `external_id`).

---

## 6. Database Schema and Data Model

Defined in `Backend/db/models.py` (SQLAlchemy 2.0 async ORM + Alembic migrations + pgvector `Vector(768)`):

| Table | Purpose | Key Columns & Indexes |
|---|---|---|
| `users` | Account authentication | `id`, `email` (unique indexed), `hashed_password`, `full_name` |
| `meetings` | Core meeting record | `id`, `user_id`, `title`, `audio_storage_key`, `duration_minutes`, `short_summary`, `detailed_summary`, `transcript`, `diarized_transcript`, `transcript_words`, `share_token`, `is_publicly_shared`, `embedding_status`, `transcript_embedding` (`Vector(768)`), index `(user_id, created_at)` |
| `action_items` | Extracted tasks with verification metadata | `id`, `meeting_id`, `description`, `owner`, `due_date`, `priority`, `status`, `jira_ticket_id`, `evidence_quote`, `evidence_timestamp`, `confidence`, `needs_review`, `owner_status`, `verification_reasoning`, `is_repeated_commitment`, `days_unresolved` |
| `decisions` | Extracted decisions with contradiction tracking | `id`, `meeting_id`, `description`, `context`, `evidence_quote`, `evidence_timestamp`, `confidence`, `needs_review`, `verification_reasoning`, `has_contradiction`, `contradiction_count` |
| `participants` | Meeting attendees and speaker labels | `id`, `meeting_id`, `name`, `email`, `speaker_label` |
| `notifications_log` | Legacy notification history | `id`, `meeting_id`, `type`, `status`, `detail` |
| `processing_jobs` | Durable pipeline runtime and checkpoints | `id`, `status`, `user_id`, `meeting_id`, `completed_nodes`, `errors`, `node_timings`, `checkpoint_state`, `last_heartbeat`, `worker_id`, `retry_count`, `duration_ms` |
| `chat_sessions` | Multi-turn meeting Q&A history | `id`, `user_id`, `meeting_id`, `title`, `messages` |
| `user_tool_credentials` | Encrypted per-user SaaS credentials | `id`, `user_id`, `tool_name`, `credentials`, `is_active`, unique `(user_id, tool_name)` |
| `outbox_dispatches` | Idempotent external dispatch queue | `id`, `idempotency_key` (unique), `meeting_id`, `channel`, `status`, `payload`, `external_id`, `retry_count`, `last_error` |
| `audit_logs` | Append-only security & policy audit trail | `id`, `user_id`, `job_id`, `channel`, `outcome`, `entity_summary`, `policy_rule`, `extra`, indexes on `(user_id, created_at)`, `(job_id, channel)`, `(outcome, created_at)` |
| `transcript_chunks` | 30–60s windows for hybrid RAG | `id`, `meeting_id`, `chunk_index`, `start_sec`, `end_sec`, `speaker`, `text`, `embedding` (`Vector(768)`) |
| `commitment_links` | Cross-meeting repeated commitment graph | `id`, `source_action_item_id`, `target_action_item_id`, `source_meeting_id`, `target_meeting_id`, `link_type`, `confidence`, `similarity_score`, `days_unresolved`, `status`, `explanation` |
| `decision_contradictions` | Cross-meeting decision conflicts | `id`, `new_decision_id`, `prior_decision_id`, `new_meeting_id`, `prior_meeting_id`, `contradiction_score`, `summary`, `resolution_status` |

---

## 7. API Surface and Modules

FastAPI application is initialized in `Backend/api/main.py` with lifespan management (DB init, stale job recovery, stale upload cleanup, optional Sentry init, optional in-process scheduler) and middleware (CORS, GZip, request timing logger, SlowAPI rate limiter).

| Module | Responsibility |
|---|---|
| `Backend/api/auth_routes.py` | Registration, login, JWT token handling |
| `Backend/api/meetings.py` | Audio/video upload (multipart, presigned, TUS coordination), meeting CRUD, job status, audio streaming, public share links |
| `Backend/api/chat.py` | Multi-turn meeting chat backed by hybrid chunk retrieval and `LLMRouter` / OpenRouter |
| `Backend/api/search.py` | Hybrid semantic + keyword search across meetings and transcript chunks |
| `Backend/api/commitments.py` | Cross-meeting commitment links, aging commitments, decision contradictions |
| `Backend/api/integrations_routes.py` | Jira, Slack, Google Calendar, SendGrid dispatch and credential management |
| `Backend/api/reminders.py` | Scheduled reminder endpoints for overdue action items |
| `Backend/api/analytics.py` | Meeting, participant, owner breakdown, and recurring topic analytics |
| `Backend/api/deps.py` | Shared authentication and database session dependencies |
| `Backend/api/routes.py` | Core route aggregation |
| `GET /health` | Container and load-balancer health check |
| `GET /metrics` | Prometheus scrape endpoint |

Interactive API documentation (`/docs`, `/redoc`) is enabled automatically outside production (`APP_ENV != production`).

---

## 8. Frontend Architecture

Built with Next.js App Router (`frontend/`), TypeScript, Tailwind CSS, TanStack Query, and Vitest:

- **Client-side audio extraction (`frontend/lib/audio-extractor.ts`):** For video uploads, converts media in the browser using `ffmpeg.wasm` with `WORKERFS` mounting so the browser does not load the entire video into RAM. Supports progress reporting, cancellation, fallback to the original file, and an opt-in "Keep original video" toggle.
- **Upload paths (`frontend/lib/api/tus-upload.ts`, `frontend/lib/api/meetings.ts`):** Supports Supabase TUS resumable uploads, presigned PUT uploads, and direct server multipart uploads.
- **Real-time processing UI (`components/processing/pipeline-tracker.tsx`, `components/meeting/processing-timeline.tsx`):** Displays pipeline stages, chunk progress (e.g., `3/8`), and per-node completion updates.
- **Meeting & Audio UI (`components/meeting/`):** Live browser audio recorder, audio player, meeting cards, upload dropzone, share link modal.
- **Analytics UI (`components/analytics/`):** Header KPI cards, action item distribution, completion trend chart, owner breakdown table, participant activity chart, recurring topics.
- **Chat UI (`components/chat/`):** Cited message bubbles and prompt suggestions.
- **Hooks (`frontend/lib/hooks/`):** `use-upload-meeting`, `use-job-status`, `use-meetings`, `use-meeting-detail`, `use-agent-chat`, `use-analytics`, `use-live-transcription`.

---

## 9. Security, Privacy, and Governance

```mermaid
flowchart TD
    IN["Transcript / User Prompt / Outbound Action"] --> L1["Layer 1: Lexical Injection Detection (prompt_injection.py)"]
    L1 --> L2["Layer 2: Semantic Similarity Check"]
    L2 --> L3["Layer 3: LLM-as-Judge Check (borderline cases)"]
    L3 --> PII["Optional PII Redaction (pii_redactor.py)"]
    PII --> PG["PolicyGate (policy_gate.py)"]
    PG -->|"Allowed"| EXEC["Execute Outbound Dispatch (Jira/Slack/Email/Calendar)"]
    PG -->|"Blocked"| AUD["Append-Only audit_logs (outcome=policy_blocked)"]
    EXEC --> AUD2["Append-Only audit_logs (outcome=success/error)"]
```

- **Three-layer prompt injection defense (`Backend/core/prompt_injection.py`):** Lexical signatures, semantic check, and judge classification.
- **Policy Gate (`Backend/core/policy_gate.py`):** Enforces per-meeting caps (`policy_max_jira_tickets = 10`, `policy_max_calendar_events = 5`, `policy_max_slack_msg_chars = 4000`) and email domain allowlists (`policy_allowed_email_domains`).
- **Append-only audit log (`Backend/core/audit_log.py`, `audit_logs` table):** Records every outbound dispatch and policy block.
- **At-rest encryption (`Backend/core/encryption.py`):** AES-256-GCM encryption for third-party credentials with key rotation support (`credential_encryption_key_previous`).
- **PII redaction (`Backend/core/pii_redactor.py`):** Optional stripping of emails, phone numbers, and Aadhaar/PAN identifiers prior to external LLM calls (`PII_REDACTION_ENABLED`).
- **Authentication & rate limiting:** JWT tokens + bcrypt password hashing + SlowAPI backed by Upstash Redis (with in-memory fallback when Redis is unreachable).
- **Tenant isolation:** Queries filter by `user_id` across meetings, chunks, chat sessions, and commitments.

---

## 10. Observability, Durability, and Failure Recovery

- **Checkpointing:** Every completed LangGraph node serializes state into `processing_jobs.checkpoint_state` and updates `completed_nodes`. Resumed jobs skip completed nodes via `_hydrate_state_from_checkpoint` (`Backend/graph/agent_graph.py`).
- **Orphan recovery:** On API startup, `recover_stale_jobs()` marks abandoned processing jobs cleanly.
- **Scheduler isolation:** `run_scheduler_in_web_process = False` ensures multi-worker web deployments do not execute duplicate reminder crons; a dedicated Arq worker owns scheduled tasks.
- **Prometheus & Grafana (`observability/`):** `docker-compose.yml` provisions Prometheus (port `9090`) scraping `backend:8000/metrics` and Grafana (port `3001`) with pre-built dashboards.
- **Structured logging & tracing:** `Backend/core/logging.py`, OpenTelemetry instrumentation (`Backend/core/observability.py`), optional LangSmith tracing (`LANGCHAIN_TRACING_V2`), and optional Sentry (`SENTRY_DSN`).

---

## 11. Evaluation, Benchmarks, and Empirical Results

### 11.1 Real 36-Minute Video End-to-End Benchmark
File: `WhatsApp Video 2026-03-20 at 6.18.00 PM.mp4` (`66.74 MB`, `2,170.1s` duration, KONZE CRM SaaS product demo).

| Metric | Previous Baseline | Current Pipeline | Change |
|---|---:|---:|---|
| Audio payload size | `66.74 MB` (MP4) | `8.28 MB` (mono 32 kbps MP3) | -87.6% |
| Audio extraction time | — | `14.15s` in pipeline (`3.73s` standalone) | — |
| `transcribe_audio` (8 silence-aware chunks, concurrency 3) | — | `71.57s` (`5,735` words) | — |
| `extract_information` (`openai/gpt-oss-120b`, `medium`) | — | `28.50s` (Sec 1: `2.00s`, Sec 2: `25.82s`) | — |
| `verify + ambiguity + confidence` | `140.22s` (on 28 demo items) | `0.00s` (0 false-positive demo items) | Eliminated wasted calls |
| `generate_summary` (`openai/gpt-oss-20b`, `low`) | — | `1.80s` (LLM: `1.20s`) | — |
| Total pipeline duration | `289.48s` | **`102.13s`** | **-64.7% (~2.83x faster)** |
| False-positive action items / decisions | `28 / 5` | **`0 / 0`** | Clean filtering (36 key topics kept) |

### 11.2 Real Meeting Quality Verification (`eval/datasets/`)

| Dataset | Language | Ground Truth | Extracted & Verified | Confidence |
|---|---|---|---|---|
| `meeting_02_eng_architecture.json` | English | 3 actions, 2 decisions | 3/3 actions, 3/3 decisions (`needs_review=False`) | Actions `0.96`, Decisions `0.89–0.97` |
| `meeting_03_hinglish_product_sync.json` | Hinglish | 2 actions, 2 decisions | 2/2 actions, 2/2 decisions (`needs_review=False`) | Actions `0.81–0.85`, Decisions `0.89–0.97` |

In `meeting_02`, the extractor split the ground-truth combined decision (*"Require supporting transcript quotes for all extracted action items or flag for review"*) into two grounded, verbatim-cited decisions at `00:48` (`0.97` confidence each).

### 11.3 Historical Phase Evaluation Metrics (from `CHANGELOG.md` / `README.md`)

| Metric | Baseline | After | Eval Reference |
|---|---|---|---|
| Action Item F1 | 68.2% | 94.6% | Phase 3 verifier eval |
| Citation Groundedness | 41.5% | 98.2% | Phase 3 verifier eval |
| Prompt Injection Block Rate | 0% | 100% | Phase 4 security eval |
| Hybrid Retrieval R@5 (RRF vs Cosine) | 72.1% | 84.3% | `eval/phase6_retrieval_eval.py` |
| Hybrid Retrieval R@5 (RRF vs FTS) | 65.4% | 84.3% | `eval/phase6_retrieval_eval.py` |
| Cross-Meeting Commitment Recall | N/A | 91.4% | `eval/phase7_differentiator_eval.py` |
| Decision Contradiction F1 | N/A | 88.7% | `eval/phase7_differentiator_eval.py` |
| Worker Crash Recovery Rate | 0% | 100% | `scripts/demo_simulation.py` |

---

## 12. Configuration Reference

Loaded via Pydantic `BaseSettings` (`Backend/core/config.py`) from `.env` or `Backend/.env` (case-insensitive):

| Category | Variable | Default | Purpose |
|---|---|---|---|
| App | `APP_ENV` | `development` | `development` or `production` |
| App | `SECRET_KEY` | `change-me` | JWT signing key |
| App | `CORS_ORIGINS` | localhost 3000/3001 | Allowed CORS origins |
| Groq STT | `GROQ_API_KEY` | required | Groq API authentication |
| Groq STT | `GROQ_WHISPER_MODEL` | `whisper-large-v3` | Whisper model (`whisper-large-v3` or `whisper-large-v3-turbo`) |
| Groq STT | `GROQ_TRANSCRIPTION_MAX_MB` | `24` | Direct upload cutoff before chunking |
| Chunking | `AUDIO_CHUNK_DURATION_SECONDS` | `300` | Chunk length in seconds (5 min) |
| Chunking | `AUDIO_CHUNK_SILENCE_WINDOW_SECONDS` | `30` | Silence search window around cut points |
| Chunking | `TRANSCRIPTION_CONCURRENCY` | `3` | Parallel chunk worker threads |
| Chunking | `WHISPER_MAX_RETRIES` | `5` | Max retries for transient/429/413 errors |
| Chunking | `GROQ_WHISPER_RPM` | `20` | Client-side RPM rate limit |
| Chunking | `GROQ_WHISPER_ASPH` | `1800` | Audio seconds per hour cap |
| LLM Routing | `LLM_FAST_MODEL` | `openai/gpt-oss-20b` | Fast model for short extraction, verifier, summary |
| LLM Routing | `LLM_POWERFUL_MODEL` | `openai/gpt-oss-120b` | Powerful model for long extraction |
| LLM Routing | `LLM_FALLBACK_MODEL` | `qwen/qwen3.8-27b` | Cross-family fallback model |
| LLM Routing | `LLM_ROUTING_WORD_THRESHOLD` | `3000` | Cutoff between fast and powerful extraction |
| Verifier | `VERIFIER_CONTEXT_CHARS` | `1000` | Context window either side of Python-matched quote |
| Verifier | `VERIFIER_UNMATCHED_WINDOW_CHARS` | `1200` | Window size for unmatched keyword-overlap search |
| Verifier | `VERIFIER_UNMATCHED_TOP_K` | `3` | Max keyword-matched windows sent per unmatched item |
| Extraction | `EXTRACTION_MAX_WORDS` | `3500` | Words per extraction section |
| Extraction | `EXTRACTION_OVERLAP_WORDS` | `200` | Overlap between extraction sections |
| Database | `DATABASE_URL` | required | Async PostgreSQL connection URL |
| Database | `DATABASE_URL_SYNC` | required | Sync PostgreSQL URL for Alembic |
| Storage | `STORAGE_BACKEND` | `local` | `local` or `s3` (S3/R2/Supabase) |
| Storage | `MAX_UPLOAD_SIZE_MB` | `1024` | Max upload size |
| Storage | `UPLOAD_DIR` | `/tmp/meeting-agent-uploads` | Local upload directory |
| Storage | `S3_MULTIPART_ENABLED` | `true` | Auto-disabled for Supabase endpoints |
| Queue | `REDIS_URL` | `redis://localhost:6379/0` | Arq worker Redis connection |
| Queue | `ENABLE_ARQ_QUEUE` | `true` | Enable durable Arq worker execution |
| Security | `CREDENTIAL_ENCRYPTION_KEY` | empty | AES-256-GCM key for tool credentials |
| Security | `PII_REDACTION_ENABLED` | `false` | Redact PII before external LLM calls |
| Policy | `POLICY_ALLOWED_EMAIL_DOMAINS` | empty | Comma-separated allowed email domains |
| Policy | `POLICY_MAX_JIRA_TICKETS` | `10` | Max Jira tickets per meeting |
| Policy | `POLICY_MAX_CALENDAR_EVENTS` | `5` | Max calendar events per meeting |
| Policy | `POLICY_MAX_SLACK_MSG_CHARS` | `4000` | Max Slack message length |

---

## 13. Local Development and Deployment

### Docker Compose Stack
`docker-compose.yml` defines four services:
- `backend` (`8000`): FastAPI container with `/health` check and upload volume.
- `frontend` (`3000`): Next.js production container depending on healthy backend.
- `prometheus` (`9090`): Scrapes backend metrics using `observability/prometheus.yml`.
- `grafana` (`3001`): Auto-provisioned dashboards; requires `GRAFANA_ADMIN_PASSWORD` in `.env`.

### Commands
```bash
# Start full stack
docker compose up -d --build

# Run database migrations
docker compose exec backend alembic upgrade head

# Run backend tests locally (Windows PowerShell)
$env:UPLOAD_DIR = "$env:TEMP\meeting-agent-uploads"
cd Backend
.\venv\Scripts\python.exe -m pytest tests\ -q --tb=short

# Run frontend typecheck, tests, and build
cd frontend
npx tsc --noEmit
npm test
npm run build
```

---

## 14. Testing Strategy

- **Backend suite (`Backend/tests/`):** 29 test files covering API routes, auth, storage, caching, audio extraction, parallel transcription, configurable Whisper models, rate-limit retries, sectioned extraction, prompt rules, verifier grounding, white-label/Runo non-override regressions, keyword-overlap excerpt selection, ambiguity resolution, confidence calibration, durable pipeline checkpoints, outbox idempotency, hybrid chunk retrieval, commitment tracking, integrations, PDF export, reminders, share links, and observability. Latest verified result: **`267 passed, 1 warning`** (local) and CI uses `Backend/ci_test.py` via `.github/workflows/test.yml`.
- **Cross-platform CI stability:** Timing tests use `pytest.approx(..., abs=0.05)` so Ubuntu nanosecond `time.monotonic()` precision matches Windows timer granularity.
- **Frontend tests (`frontend/tests/`):** Vitest unit tests (`api-client.test.ts`).

---

## 15. Known Limitations and Engineering Challenges Solved

1. **Large video uploads exceeding Groq's 25 MB limit:** Solved with mono 32 kbps MP3 extraction (`66.74 MB -> 8.28 MB`) and 5-minute silence-aware `-c:a copy` chunking at concurrency 3 (`289.48s -> 102.13s`).
2. **Verifier override bug inflating unsupported quotes to `0.89` confidence:** Solved by checking `llm_rejected` before any programmatic fallback and preserving LLM reasoning with `needs_review=True`.
3. **Full-section verifier rescans causing Groq 429 stalls:** Solved with ±1,000-char matched windows in Phase A and stopword-filtered keyword-overlap windows (`top_k=3`) in Phase B.
4. **Reasoning-effort drop-off on `gpt-oss` models:** Solved by adding per-call `reasoning_effort` in `build_groq_chat_kwargs` (`medium` for extraction, `low` for verifier/summary/chat).
5. **Product demo features misclassified as action items:** Solved with explicit prompt boundaries validated on both a negative case (36-min SaaS demo -> `0/0`) and positive cases (`meeting_02` EN and `meeting_03` Hinglish -> 100% recall).
6. **Cross-platform test path and clock precision issues:** Solved via writable `UPLOAD_DIR` and `pytest.approx` on `time.monotonic()` sleep assertions.
7. **Remaining future work:** Replace `_rerank_stub` in `chunk_retriever.py` with a real cross-encoder model when compute permits; migrate dense chunk search from in-Python cosine scoring to native pgvector ANN index (`ORDER BY embedding <=> query_vec::vector LIMIT N`) at high scale.

---

## 16. Repository Markdown File Audit

Below is the audit of all `.md` files found in the repository (excluding `venv/`, `node_modules/`, `.next/`, and `.git/`). No files were deleted automatically; use this table to decide what to archive or remove.

### Recommended to Keep
| File | Reason |
|---|---|
| `README.md` | GitHub repository landing page |
| `PROJECT_DOCUMENTATION.md` | This single comprehensive technical reference |
| `CONTRIBUTING.md` | Contributor workflow guide |
| `CHANGELOG.md` | Release version history |
| `CHALLENGES.md` | Focused interview-prep STAR stories |

### Redundant / Outdated / Unwanted Candidates (safe to consolidate or delete)
| File | Size | Category / Reason |
|---|---:|---|
| `.pytest_cache/README.md` | 0.3 KB | Auto-generated pytest cache file (should be gitignored) |
| `Backend/.pytest_cache/README.md` | 0.3 KB | Auto-generated pytest cache file (should be gitignored) |
| `frontend/AGENTS.md` | 0.3 KB | Small scaffolding note |
| `IMPLEMENTATION_NOTES.md` | 2.3 KB | Point-in-time dev notes superseded by this doc |
| `API_INTEGRATION_MAP.md` | 4.4 KB | Partial API note overlapping this doc and Swagger `/docs` |
| `DEPLOYMENT.md` | 3.4 KB | Overlapping deployment guide |
| `Backend/PRODUCTION.md` | 2.7 KB | Overlapping backend production checklist |
| `IMPROVEMENT_ROADMAP.md` | 13.7 KB | Planning doc superseded by completed phases |
| `meeting-intelligence-agent-improvement-plan.md` | 8.9 KB | Duplicate planning doc |
| `PROJECT_UPDATES_AND_ARCHITECTURE_GUIDE.md` | 17.8 KB | Previous combined guide superseded by `PROJECT_DOCUMENTATION.md` |
| `docs/ARCHITECTURE.md` | 10.5 KB | Overlaps Section 3–6 of this doc |
| `docs/BENCHMARK_REPORT.md` | 7.2 KB | Historical benchmark snapshot (update or archive) |
| `docs/DEMO_WALKTHROUGH.md` | 5.9 KB | Optional demo script guide |
| `docs/EVALUATION_BASELINE.md` | 6.3 KB | Historical baseline definitions |
| `docs/UPLOAD_THROUGHPUT_BENCHMARK.md` | 5.0 KB | Historical upload benchmark snapshot |
| `docs/ARTICLE_WHAT_I_LEARNED.md` | 11.1 KB | Blog/article draft, not core technical docs |
| `eval/README.md` | 5.3 KB | Eval runner instructions (can keep if running evals standalone) |
| `eval/results/*.md` | ~8.4 KB total | Generated eval outputs (`baseline_report.md`, `live_pipeline_report.md`, `load_test_report.md`, `phase6.md`, `phase7.md`) |

If you want to clean up the repo, keep `README.md`, `PROJECT_DOCUMENTATION.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, and `CHALLENGES.md`, and delete or archive the redundant root-level planning/notes `.md` files above.
