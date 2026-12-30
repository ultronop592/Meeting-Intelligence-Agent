# Engineering Challenges & Solutions (Interview Prep)

A concise, interview-ready breakdown of the real production problems encountered in **Meeting Intelligence Agent**, how each root cause was diagnosed, the engineering fix applied, and the measured impact.

---

## Quick Metrics Cheat Sheet

| Area | Before | After | Impact |
|---|---:|---:|---|
| 36-min video pipeline (end-to-end) | `289.48s` | **`102.13s`** | **−64.7% (~2.83× faster)** |
| Audio file size (66.74 MB MP4) | `66.74 MB` | **`8.28 MB MP3`** | **−87.6% smaller** |
| False-positive actions/decisions on a SaaS product demo | `28 actions / 5 decisions` | **`0 actions / 0 decisions`** | Clean signal (36 key topics kept) |
| Verifier LLM-rejection override bug | `0.89` conf, `needs_review=False` | **`0.40` conf, `needs_review=True`** | Zero silent false verifications |
| Action items & decisions on real EN meeting (`meeting_02`) | — | **`3/3` actions (`0.96`), `3/3` decisions (`0.89–0.97`)** | Exact owners, due dates, quotes |
| Action items & decisions on real Hinglish meeting (`meeting_03`) | — | **`2/2` actions (`0.81–0.85`), `2/2` decisions (`0.89–0.97`)** | Handles Hindi–English code-switching |
| Backend test suite | `244` tests | **`267 passed`** | Regression-tested end to end |

---

## Challenge 1: Large Videos Timed Out and Exceeded Groq's 25 MB Limit

### Problem
Uploading and processing long meeting videos was slow and failed for files over Groq Whisper's 25 MB direct-upload cap. A 36-minute MP4 weighed **66.74 MB** and took **`289.48s`** end to end.

### Root Cause
1. Full video bytes (audio + video tracks) were uploaded and passed directly into transcription.
2. Chunking wasn't leveraging lossless stream copy after transcoding, and concurrency wasn't tuned to balance throughput vs. Groq rate limits.

### Solution
- **Speech-only MP3 extraction** (`Backend/agents/transcription.py`): Converts input to 16 kHz mono 32 kbps MP3 (`ffmpeg -vn -ac 1 -ar 16000 -c:a libmp3lame -b:a 32k speech.mp3`), shrinking **66.74 MB → 8.28 MB** (−87.6%).
- **5-minute silence-aware chunking with `-c:a copy` and concurrency 3**: Cuts near pauses without re-encoding, preserves accurate timestamps via chunk offsets, and respects Groq rate limits.
- **Configurable Whisper model**: Supports switching between `whisper-large-v3` and `whisper-large-v3-turbo` via config.
- **Result**: `transcribe_audio` finished 8 chunks (5,735 words) in **`71.57s`**, bringing total end-to-end pipeline time down to **`102.13s`**.

### Interview Takeaway
> *"Instead of paying network and API overhead for video frames that Whisper throws away, stripping to mono 32 kbps speech MP3 cut payload size by 88% and enabled parallel silence-aware chunking with `-c:a copy`—making a 36-minute video nearly 3× faster."*

---

## Challenge 2: Verifier Bug — Unrelated/Contradicting Quotes Got `0.89` Confidence

### Problem
Two decisions from the 36-minute demo transcript (`"Do not offer a white-label version of the platform"` and `"Do not integrate Runo for call recording"`) were marked **`needs_review=False` with `0.89` confidence**, *even though the verifier LLM's own reasoning said*:
- `'No explicit statement about white-label version.'`
- `'No explicit decision to not integrate Runo.'`

### Root Cause (3-step chain)
1. **Fallback override in `Backend/agents/verifier.py`**: When the verifier LLM returned `supported=False`, `raw_quote` became `None`. The code then hit `if not raw_quote:` and **silently fell back to Python lexical quote matching**—ignoring the LLM's rejection.
2. **Stopword false positives**: Lexical matching without stopword filtering matched common words (`do`, `not`, `of`, `the`, `for`, `is`), pulling an unrelated sentence from the transcript and confirming it as an exact substring (`1.0` match score).
3. **Calibrated confidence formula in `Backend/agents/confidence.py`**:
   ```text
   confidence = 0.50 * grounding(1.00) + 0.30 * context(0.90) + 0.20 * agreement(0.60)
              = 0.50 + 0.27 + 0.12 = 0.89
   ```
   (And `0.87` when `agreement` defaulted to `0.50`.)

### Solution
- Added an explicit `llm_rejected` check (`v_info is not None and (not v_info.supported or v_info.task_supported is False)`) for both action items and decisions.
- When `llm_rejected` is `True`, Python quote matching **never overrides it**: sets `evidence_quote=None`, `evidence_timestamp=None`, `needs_review=True`, confidence `0.35` (actions) / `0.40` (decisions), and preserves the LLM's reasoning.
- Programmatic fallback runs **only** when the LLM returned no verdict (`v_info is None`).
- Added regression tests using the exact white-label and Runo examples in `Backend/tests/test_verifier.py`.

### Interview Takeaway
> *"Deterministic guardrails and LLM judges have to agree on failure semantics. My fallback meant to protect against LLM outages was accidentally overriding explicit LLM rejections, and a weighted confidence formula amplified that bug straight to 0.89."*

---

## Challenge 3: Verifier Slowdown & Groq 429s on Long Transcripts

### Problem
On a 5,784-word transcript, `verify + ambiguity + confidence` took **`140.22s`** and consumed **`24,778` tokens**.

### Root Cause
1. For any item that failed initial Python pre-matching (12/28 paraphrased items), the verifier looped over **all 3 full transcript sections** (12,000 chars each).
2. Sending huge sections repeatedly tripped Groq's 8,000 TPM limit, causing `12–20s` HTTP `429` retry waits per section.

### Solution
- **Phase A (Matched items)**: Python locates candidate quotes first and sends only **±1,000-character context windows**, batched into minimal LLM calls (`openai/gpt-oss-20b`, `reasoning_effort="low"`).
- **Phase B (Unmatched items)**: Replaced the full-section loop with **`find_relevant_excerpts_by_keyword_overlap`** (`Backend/agents/verifier.py`):
  - Filters English/Hinglish stopwords.
  - Scores compact sliding windows (`1,200` chars) and takes only the top `k=3` windows.
  - Snaps window boundaries outward to avoid cutting sentences mid-line.
  - Marks zero-hit items `needs_review=True` immediately without spending an LLM call.

### Interview Takeaway
> *"Token budget is latency under rate-limited inference. Doing cheap lexical retrieval in Python before calling the verifier LLM eliminated full-document rescans and avoided unnecessary 429 back-off loops."*

---

## Challenge 4: Reasoning Effort Trade-off (`low` vs. `medium`) & Model Migration

### Problem
When migrating off deprecated Llama defaults to `openai/gpt-oss-20b` (fast) and `openai/gpt-oss-120b` (powerful), setting `reasoning_effort="low"` globally caused Section 2 extraction recall to collapse (`28 → 8` action items, `1,861 → 126` completion tokens).

### Root Cause
Extraction on dense, multi-topic, code-switched transcripts needs more reasoning budget than binary verification or summarization.

### Solution
- Updated `build_groq_chat_kwargs` in `Backend/core/llm_router.py` to accept a per-call `reasoning_effort` override, defaulting to `"low"` for `gpt-oss` models.
- Set **`reasoning_effort="medium"` for extraction only** (`Backend/agents/extraction.py`), keeping **`"low"`** for verifier, summary, and chat.
- Added per-call `[LLMUsage]` logging for prompt, completion, and reasoning tokens, plus detailed `json_validate_failed` error logging.
- Result: Recall recovered immediately (`8 → 28` items on the demo transcript before prompt tightening) with zero `json_validate_failed` errors.

### Interview Takeaway
> *"Not every node in an agent graph needs the same reasoning budget. Tuning `reasoning_effort` per step—`medium` for structured extraction, `low` for verification and summary—kept accuracy high without paying reasoning latency everywhere."*

---

## Challenge 5: Product Demo Features Extracted as "Action Items"

### Problem
On a 36-minute SaaS CRM demo recording (`WhatsApp Video 2026-03-20 at 6.18.00 PM.mp4`), extraction produced **28 action items** and **5 decisions**—all describing product features (e.g., `"Create country-specific document checklists"`, `"Bulk upload scanned documents"`) rather than commitments.

### Root Cause
The extraction system prompt (`_SYSTEM_PROMPT_TEMPLATE` in `Backend/agents/extraction.py`) only said `"Extract structured information from the transcript"` without defining what qualifies as an action item or decision.

### Solution
- Tightened `_SYSTEM_PROMPT_TEMPLATE`:
  - An **action item** must be a concrete task a participant explicitly **asked someone to do** or **agreed/committed to do**.
  - Product features, capabilities, UI walkthroughs, hypothetical examples (`"you can..."`, `"we have..."`, `"suppose a client..."`), and demo explanations are **not** action items (`[]` if none exist).
  - A **decision** must be an explicit choice, policy, or agreement confirmed by participants.
- Verified **both** sides:
  - **Negative test (36-min product demo)**: `0` false-positive action items, `0` false-positive decisions, while still extracting `36` accurate key topics and a full summary.
  - **Positive tests (real meetings)**:
    - `meeting_02_eng_architecture.json` (EN): `3/3` actions verified (`0.96` conf), `3/3` decisions verified (`0.89–0.97` conf) — ground truth combines the evidence rule and human-review fallback into one decision, while extraction split them cleanly into two grounded statements.
    - `meeting_03_hinglish_product_sync.json` (Hinglish): `2/2` actions verified (`0.81–0.85` conf), `2/2` decisions verified (`0.89–0.97` conf) with exact Hinglish quotes and timestamps.

### Interview Takeaway
> *"Always validate prompt tightening with both a negative case (does it stop hallucinating on a demo?) and positive cases (does it still extract 100% of real English and Hinglish commitments?)."*

---

## Challenge 6: Cross-Platform File Handling & Test Isolation

### Problem
Running the backend test suite on Windows hit `PermissionError` in `test_routes.py` and `test_storage.py` when tests attempted to write to the default `/tmp/meeting-agent-uploads` path.

### Solution
- Parameterized storage tests with a writable `UPLOAD_DIR` pointing to a temp directory, confirming all **`267 passed, 1 warning`** cleanly.

---

## How to Present These in an Interview (STAR Template)

Pick 2–3 challenges based on the role:

- **Backend / Systems role:** Lead with **Challenge 1** (media pipeline, 66.74 MB → 8.28 MB, 289s → 102s) and **Challenge 3** (rate-limit-aware batching and keyword-overlap retrieval).
- **AI / LLM Engineering role:** Lead with **Challenge 2** (verifier override bug causing `0.89` confidence on unsupported decisions), **Challenge 4** (per-node `reasoning_effort` tuning), and **Challenge 5** (negative + positive evals across demo, EN, and Hinglish meetings).
- **Format for each story:**
  1. **Situation:** Real 36-minute Hinglish video / production pipeline.
  2. **Task:** Cut latency, eliminate false high-confidence verifications, keep recall on real meetings.
  3. **Action:** Root-cause trace → targeted fix → regression tests + real-dataset eval.
  4. **Result:** Quote the exact metric from the cheat sheet above.
