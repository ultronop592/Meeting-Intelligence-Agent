# Meeting Intelligence Agent — Comprehensive Benchmark Report

**Date:** `2026-12-29`  
**Environment:** Windows 11 AMD64 · Python `3.12.3` · FastAPI Async · Groq Cloud (`whisper-large-v3`, `openai/gpt-oss-120b`, `openai/gpt-oss-20b`) · `ffmpeg`

---

## 1. Real Video End-to-End Benchmark (`36m 12s` Meeting Recording)

Tested against a real `66.74 MB` MP4 screen-shared product/sales call (`2171.80s` = `36m 12s`, H.264 640×360 + AAC 44.1 kHz stereo).

### 1.1 Media Compression & Upload Comparison

| Metric | Before (Original `.mp4`) | After (`speech.mp3` Extraction) | Delta |
|---|---:|---:|---|
| Payload Size | `66.74 MB` (`69,983,812 B`) | **`8.28 MB`** (`8,680,688 B`) | **8.06× smaller** |
| FFmpeg Conversion Time | — | `3.28s`–`3.47s` | Single-pass `-vn -ac 1 -ar 16000 -b:a 32k` |
| Localhost `/meeting/upload` | `0.42s`–`1.67s` | `0.14s`–`1.47s` | **~3× faster HTTP ingest** |
| Simulated `20 Mbps` Remote Uplink | `~26.8s` | **`~3.3s`** | **~8× faster client upload** |
| Supabase Single-PUT Compatibility (`<= 50 MB`) | Exceeds `50 MB` limit | **Fits easily (`8.28 MB`)** | Avoids multi-part fallback |
| Groq Direct Upload (`<= 25 MB`) | Exceeds `25 MB` limit | **Fits (`8.28 MB`)** | Zero audio chunking required for size |

### 1.2 Pipeline Stage Latency Breakdown (Full Real Run — `0` Errors)

| Pipeline Node / Stage | Wall Time (s) | Share of Total | Notes & Output |
|---|---:|---:|---|
| Audio extraction (`_extract_speech_mp3`) | `3.47s` | `1.2%` | `66.74 MB` → `8.28 MB` |
| **Node 1:** `transcribe_audio` (total) | `151.85s` | `52.5%` | Single-file Whisper call (`2170s` hit `1800` ASPH warning on `timestamp_granularities`, succeeded on `verbose_json`); `5,539` words / `29,872` chars |
| **Node 2:** `extract_information` | `56.81s` | `19.6%` | 2 overlapping sections (`4.20s` + `52.37s`) on `openai/gpt-oss-120b` → `30` action items, `5` decisions, `7` participants, `28` topics |
| **Node 2b:** `verify_extractions` + ambiguity + confidence | `54.61s` | `18.9%` | 3 overlapping sections + quote grounding → `27/30` action items verified, `5/5` decisions verified |
| **Node 3:** `generate_summary` | `26.02s` | `9.0%` | `openai/gpt-oss-20b` (`25.82s` LLM call) with compacted `10,000`-char transcript excerpt |
| **Node 4:** `save_to_database` + RAG chunk indexing | `0.14s` | `< 0.1%` | Persisted meeting + indexed `60` chunks (`0.0–2170.1s`) |
| **Total End-to-End Runtime** | **`289.48s`** (`4m 49s`) | **`100%`** | `completed_nodes`: all 5, `errors`: `[]` |

### 1.3 Production Bugs Uncovered & Resolved During Real-Video Runs

1. **HTTP `413` Token-Limit Failure in `extract_information`:**
   - **Observed:** A `5,699`-word transcript + schema totaled `8,568` tokens, exceeding Groq `on_demand`'s `8,000` TPM cap on `openai/gpt-oss-120b`, AND `execute_with_llm_fallback` didn't cascade on HTTP `413`.
   - **Fixed:** Lowered default `_EXTRACTION_MAX_WORDS` to `3,500` in `Backend/agents/extraction.py`, `VERIFIER_SECTION_CHARS` to `12,000` in `Backend/agents/verifier.py`, and added `413` to fallback status codes in `Backend/core/llm_router.py`.
2. **HTTP `413` Token-Limit Failure in `generate_summary`:**
   - **Observed:** `_build_user_message` previously sent the entire `29,496`-char `FULL TRANSCRIPT` alongside extracted JSON (`10,683` tokens > `8,000` TPM cap).
   - **Fixed:** Added `_compact_transcript_excerpt(..., max_chars=10000)` in `Backend/agents/summary.py` sampling start, middle, and end alongside full extracted items/decisions.
3. **Missing Timestamps Without Diarization:**
   - **Fixed:** Added `transcript_words` sliding-window lookup inside `find_quote_timestamp` and capped LLM `quote` length at `800` characters in `Backend/agents/verifier.py`.

---

## 2. Concurrent Load Benchmark (`eval/load_test.py`)

Measured `2 MB` audio payloads across 10, 25, and 50 simultaneous uploads to `POST /meeting/upload`:

| Concurrency | Success Rate | Requests/sec | Throughput | p50 Latency | p95 Latency | p99 Latency | Saturation State |
|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **10** | `100.0%` | `114.29` | `228.58 MB/s` | `0.0807s` | `0.0868s` | `0.0868s` | ✅ Optimal (`1.0x`) |
| **25** | `100.0%` | `145.79` | `291.58 MB/s` | `0.1637s` | `0.1704s` | `0.1707s` | ✅ Normal (`1.96x`) |
| **50** | `100.0%` | `161.59` | `323.18 MB/s` | `0.3031s` | `0.3062s` | `0.3074s` | ⚠️ Saturated (`3.53x`) |

- **Errors across all 85 requests:** `0` timeouts, `0` OOMs, `0` 429s, `0` 5xx errors.
- Full details: [`eval/results/load_test_report.md`](../eval/results/load_test_report.md)

---

## 3. Multi-Network Upload Throughput (`eval/upload_benchmark.py`)

Measured `1 MB` – `100 MB` uploads across 4 network profiles (100% `200 OK`):

| Network Profile | `1 MB` | `10 MB` | `25 MB` | `50 MB` | `100 MB` |
|---|---:|---:|---:|---:|---:|
| **Localhost Unthrottled** | `92.12 MB/s` (`0.011s`) | `478.46 MB/s` (`0.021s`) | `485.00 MB/s` (`0.052s`) | `515.63 MB/s` (`0.097s`) | `488.44 MB/s` (`0.205s`) |
| **100 Mbps Fast Office** | `11.11 MB/s` (`0.090s`) | `12.11 MB/s` (`0.825s`) | `12.17 MB/s` (`2.054s`) | `12.19 MB/s` (`4.103s`) | `12.07 MB/s` (`8.287s`) |
| **20 Mbps Remote Worker** | `2.42 MB/s` (`0.414s`) | `2.48 MB/s` (`4.026s`) | `2.48 MB/s` (`10.066s`) | `2.49 MB/s` (`20.112s`) | `2.49 MB/s` (`40.227s`) |
| **10 Mbps Cellular** | `1.23 MB/s` (`0.815s`) | `1.24 MB/s` (`8.034s`) | `1.25 MB/s` (`20.062s`) | `1.25 MB/s` (`40.118s`) | `1.25 MB/s` (`80.272s`) |

- Full matrix: [`docs/UPLOAD_THROUGHPUT_BENCHMARK.md`](UPLOAD_THROUGHPUT_BENCHMARK.md)

---

## 4. Test Suite Health

| Suite | Result | Command |
|---|---|---|
| **Backend (`pytest`)** | **257 passed, 0 failed** (`119.22s`) | `cd Backend && pytest tests/ -q` |
| **Frontend Typecheck** | **0 errors** | `cd frontend && npx tsc --noEmit` |
| **Frontend (`vitest`)** | **2 passed, 0 failed** | `cd frontend && npm test` |
| **Frontend Production Build** | **11/11 routes built** | `cd frontend && npm run build` |

---

## 5. Bottleneck Analysis & Latency Reduction Plan (`289s` → `< 45s`)

The real-video breakdown shows **why** a 36-minute video took `289.48s` (~4.8 min):

1. **Sequential single-file Whisper (`151.85s` — 52.5%):**
   - `8.28 MB` skipped chunking because only file size (`> 24 MB`) triggered splitting, leaving Groq's `whisper-large-v3` to decode `36m` sequentially (`~142–151s`, plus `413 ASPH 1800s` fallback delay).
   - **Fix:** Split on **duration (`> 180s` or `> 300s` chunks)** as well as size, and run `4–8` chunks in parallel (`ThreadPoolExecutor` already exists!) → drops Whisper time from **`~150s` → `~20–30s`**. Also consider `whisper-large-v3-turbo` (`~2–3×` faster on Groq).
2. **Sequential LLM sections & Groq TPM sleeps (`111.4s` combined in `extraction` + `verifier`):**
   - Notice Section 1 took `~4s`, while Section 2 took `44–52s` due to Groq `on_demand` `8,000` TPM rate-limit wait/backoff.
   - **Fix:** Use `llama-3.3-70b-versatile` or `llama-3.1-8b-instant` (higher TPM / faster TTFT than `gpt-oss-120b`), run `extraction` sections in parallel (or overlap `summary` prep), and use programmatic fast-path first in `verifier.py` so only low-confidence items hit the LLM.
3. **Progressive UI UX (User doesn't wait `0% -> 100%`):**
   - Stream/show transcript chunks as soon as Chunk 1 finishes (`~5–8s`), or show `generate_summary` first before background verification/RAG completes.
