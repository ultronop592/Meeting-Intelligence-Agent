"""Evidence-Checking Verifier Agent.

Implements the verification loop for Phase 2:
1. For every candidate action item and decision, queries the LLM for a direct supporting
   verbatim quote, speaker, and timestamp from the meeting transcript.
2. Performs strict PROGRAMMATIC verification of the quote against the actual transcript.
   Does not trust the LLM blindly: fabricated or hallucinated quotes fail programmatic
   substring/fuzzy matching and are flagged for human review with a reduced confidence.
3. Attaches evidence quotes and approximate timestamps to each verified item.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import time
from typing import Any, Optional

from groq import APIConnectionError, APIError, APITimeoutError, Groq, RateLimitError
from langsmith import traceable
from pydantic import BaseModel, Field
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from core.config import settings
from core.llm_router import (
    build_groq_chat_kwargs,
    execute_with_llm_fallback,
    llm_router,
    log_and_handle_groq_error,
    log_groq_completion_usage,
)
from models.schemas import ActionItem, AgentState, Decision, ExtractionOutput

logger = logging.getLogger(__name__)

PROMPT_VERSION = "v1-verifier"


# =============================================================================
# 1. VERIFIER PROMPT & SCHEMAS
# =============================================================================

class VerifiedItemCandidate(BaseModel):
    index: int = Field(..., description="0-based index of the item in the candidate list.")
    supported: bool = Field(..., description="True if a direct verbatim quote exists supporting task, owner, and due date.")
    task_supported: Optional[bool] = Field(default=None, description="True if the task/decision itself is stated in the transcript.")
    owner_supported: Optional[bool] = Field(default=None, description="True if the proposed owner matches the transcript (or is unspecified/TBD).")
    due_date_supported: Optional[bool] = Field(default=None, description="True if the proposed due_date matches the transcript (or is unspecified/TBD).")
    quote: Optional[str] = Field(default=None, description="Exact concise sentence/quote from transcript supporting this item.")
    speaker: Optional[str] = Field(default=None, description="Name or speaker label of who said it.")
    timestamp: Optional[str] = Field(default=None, description="Approximate time (e.g. '00:14:32' or 'MM:SS') if available.")
    reasoning: Optional[str] = Field(default=None, description="Brief explanation checking task, owner, and due date.")


class VerificationResponse(BaseModel):
    action_items_verification: list[VerifiedItemCandidate] = Field(default_factory=list)
    decisions_verification: list[VerifiedItemCandidate] = Field(default_factory=list)


_VERIFIER_SYSTEM_PROMPT = """\
You are an expert, meticulous fact-checker and evidence verifier for corporate meetings.
Your job is to examine proposed action items and decisions against the provided meeting transcript excerpts.

CRITICAL INSTRUCTIONS:
1. Every item MUST have a real, concise verbatim quote (1-2 sentences max) directly from the transcript.
2. For each action item, verify ALL THREE fields: task description, owner, and due_date.
   Set owner_supported and due_date_supported accordingly (true if explicitly stated or both are unspecified/TBD; false if the transcript contradicts or names someone else).
3. Do NOT invent, paraphrase, or hallucinate quotes. If the speaker never explicitly agreed
   or made a decision, mark "supported": false and leave "quote": null.
4. Distinguish between hypothetical musings ("maybe we could look at caching") and actual
   commitments or decisions ("I will implement caching by Friday").
5. Return ONLY valid JSON matching this schema:
{schema}
"""


# =============================================================================
# 2. PROGRAMMATIC QUOTE GROUNDING (DO NOT BLINDLY TRUST LLM QUOTES)
# =============================================================================

def normalize_text_for_matching(text: str) -> str:
    """Lowercases, strips punctuation, and collapses whitespace."""
    if not text:
        return ""
    # Remove punctuation except letters, digits, and basic whitespace
    cleaned = re.sub(r"[^\w\s]", " ", text.lower(), flags=re.UNICODE)
    return " ".join(cleaned.split())


def _iter_candidate_segments(transcript: str) -> list[str]:
    """Split transcript by lines, further splitting long single lines into sentences
    so a newline-free transcript never produces a 20k-char matched line."""
    segments: list[str] = []
    for line in transcript.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if len(stripped) <= 400:
            segments.append(stripped)
        else:
            for sent in re.split(r"(?<=[.!?])\s+", stripped):
                sent_s = sent.strip()
                if sent_s:
                    segments.append(sent_s)
    return segments


def _clip_quote_text(text: str, max_chars: int = 400) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rsplit(" ", 1)[0].strip()


def check_quote_in_transcript(
    quote: str | None,
    transcript: str,
    threshold: float = 0.65,
) -> tuple[bool, float, str]:
    """
    Programmatically verifies if a quote exists in the transcript.

    Returns:
      (is_grounded, match_score, matched_context)
    """
    if not quote or not quote.strip() or not transcript or not transcript.strip():
        return False, 0.0, ""

    norm_quote = normalize_text_for_matching(quote)
    norm_transcript = normalize_text_for_matching(transcript)

    if not norm_quote:
        return False, 0.0, ""

    quote_tokens = norm_quote.split()
    # A standalone quote with fewer than 4 words or 15 chars is too trivial to be meaningful evidence
    if len(quote_tokens) < 4 or len(norm_quote) < 15:
        return False, 0.0, ""

    # Fast path: exact normalized substring
    if norm_quote in norm_transcript:
        return True, 1.0, _clip_quote_text(quote)

    # Token overlap / containment check
    transcript_tokens = norm_transcript.split()
    quote_token_set = set(quote_tokens)
    window_size = min(len(quote_tokens) + 4, len(transcript_tokens))

    best_ratio = 0.0
    best_window = ""

    # Check sentence/line segments first (avoids giant whole-transcript windows)
    for seg in _iter_candidate_segments(transcript):
        norm_line = normalize_text_for_matching(seg)
        if not norm_line:
            continue
        line_tokens = norm_line.split()
        if not line_tokens:
            continue

        # Jaccard overlap on token sets
        overlap = len(quote_token_set.intersection(line_tokens)) / len(quote_token_set)
        if overlap > best_ratio:
            best_ratio = overlap
            best_window = _clip_quote_text(seg)

        # Difflib sequence similarity on lines containing shared tokens
        if overlap >= 0.4:
            seq_ratio = difflib.SequenceMatcher(None, norm_quote, norm_line).ratio()
            if seq_ratio > best_ratio:
                best_ratio = seq_ratio
                best_window = _clip_quote_text(seg)

    # Sliding window if line/sentence level didn't cross threshold
    if best_ratio < threshold and len(transcript_tokens) >= len(quote_tokens):
        step = max(1, len(quote_tokens) // 2)
        for i in range(0, len(transcript_tokens) - len(quote_tokens) + 1, step):
            window_slice = transcript_tokens[i : i + window_size]
            slice_set = set(window_slice)
            overlap = len(quote_token_set.intersection(slice_set)) / len(quote_token_set)
            if overlap > best_ratio:
                best_ratio = overlap
                best_window = _clip_quote_text(" ".join(window_slice))
                if best_ratio >= 0.90:
                    break

    is_grounded = best_ratio >= threshold
    return is_grounded, round(best_ratio, 3), best_window


_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
    "not", "but", "are", "was", "were", "will", "would", "could", "should",
    "can", "may", "might", "shall", "been", "being", "their", "there", "they",
    "them", "then", "than", "into", "onto", "over", "under", "about", "after",
    "before", "between", "through", "during", "above", "below", "what", "which",
    "when", "where", "who", "whom", "whose", "why", "how", "all", "any", "both",
    "each", "few", "more", "most", "other", "some", "such", "only", "own", "same",
    "also", "very", "just", "here", "like", "you", "your", "our", "out", "use",
    "using", "used", "via", "does", "did", "done", "doing", "get", "got", "one",
    "two", "new", "now", "way", "even", "well", "back", "still", "because",
    "make", "take", "give", "let", "its", "his", "her", "him", "she", "hai",
    "hain", "kar", "karna", "kiya", "nahi", "aur", "bhi", "woh", "yeh", "mein",
    "par", "liye", "raha", "rahi", "rahe", "hoga", "hogi", "toh", "kya",
})


def extract_keywords(text: str) -> set[str]:
    """Return meaningful lowercase content keywords with stopwords removed."""
    norm = normalize_text_for_matching(text)
    if not norm:
        return set()
    return {tok for tok in norm.split() if len(tok) >= 3 and tok not in _STOPWORDS}


def find_relevant_excerpts_by_keyword_overlap(
    query_text: str,
    transcript: str,
    window_chars: int = 1200,
    stride_chars: int = 600,
    top_k: int = 3,
    min_hits: int = 1,
) -> list[tuple[int, int]]:
    """Return up to *top_k* character intervals in *transcript* ranked by keyword overlap
    with *query_text*. Used for unmatched items instead of sending full transcript sections.
    """
    keywords = extract_keywords(query_text)
    if not keywords or not transcript or not transcript.strip():
        return []

    text_len = len(transcript)
    if text_len <= window_chars:
        win_kw = extract_keywords(transcript)
        hits = len(keywords & win_kw)
        return [(0, text_len)] if hits >= min_hits else []

    scored_windows: list[tuple[float, int, int]] = []
    step = max(1, stride_chars)
    start = 0
    while start < text_len:
        end = min(text_len, start + window_chars)
        window_text = transcript[start:end]
        win_kw = extract_keywords(window_text)
        hits = len(keywords & win_kw)
        if hits >= min_hits:
            score = hits / len(keywords)
            scored_windows.append((score, start, end))
        if end >= text_len:
            break
        start += step

    # Ensure the very end of the transcript is always scored as a full window
    if text_len > window_chars and (not scored_windows or scored_windows[-1][2] < text_len):
        tail_start = max(0, text_len - window_chars)
        tail_kw = extract_keywords(transcript[tail_start:text_len])
        tail_hits = len(keywords & tail_kw)
        if tail_hits >= min_hits:
            scored_windows.append((tail_hits / len(keywords), tail_start, text_len))

    if not scored_windows:
        return []

    scored_windows.sort(key=lambda t: (-t[0], t[1]))
    chosen: list[tuple[int, int]] = []
    for _, ws, we in scored_windows:
        # Skip windows that heavily overlap an already-selected higher-scoring window
        if any(max(0, min(we, ce) - max(ws, cs)) > (we - ws) * 0.5 for cs, ce in chosen):
            continue
        # Snap outward to avoid cutting off a sentence straddling a window boundary
        if we < text_len:
            tail_end = transcript.find("\n", we, min(text_len, we + 120))
            if tail_end != -1:
                we = tail_end
            elif text_len - we <= 120:
                we = text_len
        if ws > 0:
            head_start = transcript.rfind("\n", max(0, ws - 120), ws)
            if head_start != -1:
                ws = head_start + 1
        chosen.append((ws, we))
        if len(chosen) >= top_k:
            break
    return sorted(chosen)


def locate_quote_window_in_transcript(
    query_text: str,
    transcript: str,
    context_chars: int = 1000,
    threshold: float = 0.50,
) -> tuple[bool, int, int, str]:
    """Locate the best matching quote for *query_text* in *transcript* using Python,
    then return a character window covering roughly *context_chars* on either side.

    Returns:
      (found, window_start, window_end, matched_quote_snippet)
    """
    if not query_text or not transcript:
        return False, -1, -1, ""

    is_grounded, _, matched_span = check_quote_in_transcript(
        query_text, transcript, threshold=threshold
    )
    if not is_grounded or not matched_span:
        return False, -1, -1, ""

    # Locate exact character position of matched_span inside raw transcript
    match_idx = transcript.find(matched_span)
    if match_idx == -1:
        # Case-insensitive or token-anchor fallback search in raw transcript
        lower_t = transcript.lower()
        match_idx = lower_t.find(matched_span.lower())
    if match_idx == -1:
        norm_tokens = normalize_text_for_matching(matched_span).split()
        if len(norm_tokens) >= 2:
            # Build flexible punctuation-tolerant regex for first 3-4 words
            anchor = r"\W+".join(re.escape(tok) for tok in norm_tokens[: min(4, len(norm_tokens))])
            m = re.search(anchor, transcript, flags=re.IGNORECASE)
            if m:
                match_idx = m.start()

    if match_idx == -1:
        return False, -1, -1, ""

    win_start = max(0, match_idx - context_chars)
    win_end = min(len(transcript), match_idx + len(matched_span) + context_chars)
    return True, win_start, win_end, matched_span


def find_quote_timestamp(
    quote: str,
    speaker_segments: list[dict] | None = None,
    transcript_words: list[dict] | None = None,
) -> Optional[str]:
    """Finds the timestamp of a quote from speaker segments or word-level timings."""
    if not quote or not quote.strip():
        return None

    norm_quote = normalize_text_for_matching(quote)
    quote_tokens = norm_quote.split()
    if not quote_tokens:
        return None

    # Check speaker segments (e.g. from diarization)
    if speaker_segments:
        best_seg = None
        best_overlap = 0.0
        quote_token_set = set(quote_tokens)

        for seg in speaker_segments:
            seg_text = seg.get("text", "")
            if not seg_text:
                continue
            norm_seg = normalize_text_for_matching(seg_text)
            seg_tokens = norm_seg.split()
            overlap = len(quote_token_set.intersection(seg_tokens)) / len(quote_token_set)
            if overlap > best_overlap:
                best_overlap = overlap
                best_seg = seg

        if best_seg and best_overlap >= 0.4:
            start_sec = best_seg.get("start", 0.0)
            mins = int(start_sec // 60)
            secs = int(start_sec % 60)
            return f"{mins:02d}:{secs:02d}"

    # Fallback: search word-level Whisper timestamps when diarization is unavailable
    if transcript_words and len(quote_tokens) >= 2:
        anchor_len = min(5, len(quote_tokens))
        anchor = quote_tokens[:anchor_len]
        norm_words = [normalize_text_for_matching(w.get("word", "")) for w in transcript_words]
        for idx in range(0, len(norm_words) - anchor_len + 1):
            if norm_words[idx : idx + anchor_len] == anchor:
                start_sec = float(transcript_words[idx].get("start", 0.0))
                mins = int(start_sec // 60)
                secs = int(start_sec % 60)
                return f"{mins:02d}:{secs:02d}"

    return None


# =============================================================================
# 3. VERIFIER LLM INVOCATION
# =============================================================================

@retry(
    retry=retry_if_exception_type((APIConnectionError, APITimeoutError, RateLimitError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=6),
    reraise=True,
)
def _call_verifier_llm(client: Groq, system_prompt: str, user_content: str, model: str) -> str:
    try:
        kwargs = build_groq_chat_kwargs(
            model,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            response_format={"type": "json_object"},
            temperature=0.0,
            max_tokens=3072,
        )
        response = client.chat.completions.create(**kwargs)
        log_groq_completion_usage("verifier", model, response)
        return response.choices[0].message.content or ""
    except Exception as exc:
        log_and_handle_groq_error("verifier", model, exc)
        raise


# =============================================================================
# 4. MAIN VERIFICATION FUNCTION (LANGGRAPH NODE)
# =============================================================================

def split_text_overlapping_sections(
    text: str,
    section_size: int = 18000,
    overlap: int = 1500,
) -> list[str]:
    """Split *text* into overlapping character sections so long transcripts are
    verified end-to-end without dropping items near the end of the meeting.
    """
    if not text or len(text) <= section_size:
        return [text] if text else []

    step = max(1, section_size - max(0, min(overlap, section_size // 2)))
    sections: list[str] = []
    start = 0
    text_len = len(text)

    while start < text_len:
        end = min(text_len, start + section_size)
        sections.append(text[start:end])
        if end >= text_len:
            break
        start += step

    # Ensure the very end of the transcript is always scored as a full window
    if text_len > window_chars and (not scored_windows or scored_windows[-1][2] < text_len):
        tail_start = max(0, text_len - window_chars)
        tail_kw = extract_keywords(transcript[tail_start:text_len])
        tail_hits = len(keywords & tail_kw)
        if tail_hits >= min_hits:
            scored_windows.append((tail_hits / len(keywords), tail_start, text_len))

    return sections


def _merge_verification_candidates(
    target_map: dict[int, VerifiedItemCandidate],
    candidates: list[VerifiedItemCandidate],
    full_transcript: str,
) -> None:
    """Merge verification results across sections: supported in ANY section means supported."""
    for cand in candidates:
        existing = target_map.get(cand.index)
        if existing is None:
            target_map[cand.index] = cand
            continue

        if cand.supported and not existing.supported:
            target_map[cand.index] = cand
        elif cand.supported and existing.supported:
            cand_ok, cand_score, _ = check_quote_in_transcript(cand.quote, full_transcript, threshold=0.60)
            ext_ok, ext_score, _ = check_quote_in_transcript(existing.quote, full_transcript, threshold=0.60)
            if (cand_ok and not ext_ok) or (cand_score > ext_score):
                target_map[cand.index] = cand


def _merge_intervals(intervals: list[tuple[int, int]], gap: int = 300) -> list[tuple[int, int]]:
    """Merge overlapping or nearby character intervals."""
    if not intervals:
        return []
    sorted_iv = sorted(intervals)
    merged: list[tuple[int, int]] = [sorted_iv[0]]
    for start, end in sorted_iv[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e + gap:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def _build_excerpt_batches(
    transcript_text: str,
    matched_actions: list[tuple[dict, tuple[int, int]]],
    matched_decisions: list[tuple[dict, tuple[int, int]]],
    max_batch_chars: int = 10000,
) -> list[tuple[str, list[dict], list[dict]]]:
    """Pack Python-located ±1,000-char context excerpts and their associated items into
    as few LLM calls as possible while staying under *max_batch_chars*.
    """
    if not matched_actions and not matched_decisions:
        return []

    all_intervals = [iv for _, iv in matched_actions] + [iv for _, iv in matched_decisions]
    merged_ivs = _merge_intervals(all_intervals, gap=300)

    # Assign each item to the merged interval containing its center
    iv_actions: dict[int, list[dict]] = {i: [] for i in range(len(merged_ivs))}
    iv_decisions: dict[int, list[dict]] = {i: [] for i in range(len(merged_ivs))}

    for payload, (s, e) in matched_actions:
        mid = (s + e) // 2
        for iv_idx, (ms, me) in enumerate(merged_ivs):
            if ms <= mid <= me:
                iv_actions[iv_idx].append(payload)
                break

    for payload, (s, e) in matched_decisions:
        mid = (s + e) // 2
        for iv_idx, (ms, me) in enumerate(merged_ivs):
            if ms <= mid <= me:
                iv_decisions[iv_idx].append(payload)
                break

    batches: list[tuple[str, list[dict], list[dict]]] = []
    cur_excerpts: list[str] = []
    cur_actions: list[dict] = []
    cur_decisions: list[dict] = []
    cur_chars = 0

    for iv_idx, (ms, me) in enumerate(merged_ivs):
        snippet = transcript_text[ms:me]
        excerpt_block = f"[Excerpt {iv_idx + 1} (chars {ms}-{me})]\n{snippet}"
        block_actions = iv_actions[iv_idx]
        block_decisions = iv_decisions[iv_idx]
        if not block_actions and not block_decisions:
            continue

        est_len = len(excerpt_block) + len(json.dumps(block_actions)) + len(json.dumps(block_decisions))
        if cur_excerpts and cur_chars + est_len > max_batch_chars:
            batches.append(("\n\n".join(cur_excerpts), cur_actions, cur_decisions))
            cur_excerpts = []
            cur_actions = []
            cur_decisions = []
            cur_chars = 0

        cur_excerpts.append(excerpt_block)
        cur_actions.extend(block_actions)
        cur_decisions.extend(block_decisions)
        cur_chars += est_len

    if cur_excerpts:
        batches.append(("\n\n".join(cur_excerpts), cur_actions, cur_decisions))

    return batches


@traceable(
    name="verify_extractions",
    tags=["verifier", "phase-2", PROMPT_VERSION],
    metadata={"prompt_version": PROMPT_VERSION},
)
def verify_extractions(state: AgentState) -> dict:
    """
    Verification Agent Node.
    1. Searches Python-side for candidate quotes & extracts ±1,000-char context windows.
    2. Batches all matched items into minimal LLM calls to verify task, owner, and due date.
    3. Only searches all overlapping transcript sections for unmatched items.
    4. Runs strict programmatic grounding & timestamp lookup on returned quotes.
    """
    logger.info("Verifier Agent: starting evidence verification")

    if not state.extraction:
        logger.warning("Verifier Agent: state.extraction missing, skipping verification")
        return {"verification_summary": {"status": "skipped", "reason": "no_extraction"}}

    transcript_text = state.diarized_transcript or state.transcript or ""
    if not transcript_text.strip():
        logger.warning("Verifier Agent: transcript empty, skipping verification")
        return {"verification_summary": {"status": "skipped", "reason": "empty_transcript"}}

    candidate_items = state.extraction.action_items or []
    candidate_decisions = state.extraction.decisions or []

    if not candidate_items and not candidate_decisions:
        return {
            "verification_summary": {
                "total_action_items": 0,
                "verified_action_items": 0,
                "total_decisions": 0,
                "verified_decisions": 0,
            }
        }

    # Prepare candidate payload for verification LLM
    items_payload = [
        {"index": idx, "description": item.description, "owner": item.owner, "due_date": item.due_date}
        for idx, item in enumerate(candidate_items)
    ]
    decisions_payload = [
        {"index": idx, "description": dec.description, "context": dec.context}
        for idx, dec in enumerate(candidate_decisions)
    ]

    context_chars = int(os.environ.get("VERIFIER_CONTEXT_CHARS", 1000))
    matched_actions: list[tuple[dict, tuple[int, int]]] = []
    unmatched_actions: list[dict] = []
    python_action_quotes: dict[int, str] = {}

    for idx, item in enumerate(candidate_items):
        found, win_s, win_e, quote_snip = locate_quote_window_in_transcript(
            item.description, transcript_text, context_chars=context_chars, threshold=0.50
        )
        if found:
            matched_actions.append((items_payload[idx], (win_s, win_e)))
            python_action_quotes[idx] = quote_snip
        else:
            unmatched_actions.append(items_payload[idx])

    matched_decisions: list[tuple[dict, tuple[int, int]]] = []
    unmatched_decisions: list[dict] = []
    python_decision_quotes: dict[int, str] = {}

    for idx, dec in enumerate(candidate_decisions):
        found, win_s, win_e, quote_snip = locate_quote_window_in_transcript(
            dec.description, transcript_text, context_chars=context_chars, threshold=0.50
        )
        if found:
            matched_decisions.append((decisions_payload[idx], (win_s, win_e)))
            python_decision_quotes[idx] = quote_snip
        else:
            unmatched_decisions.append(decisions_payload[idx])

    logger.info(
        "Verifier Python pre-match: actions %d matched / %d unmatched | decisions %d matched / %d unmatched",
        len(matched_actions), len(unmatched_actions), len(matched_decisions), len(unmatched_decisions),
    )

    schema_str = json.dumps(VerificationResponse.model_json_schema(), indent=2)
    system_prompt = _VERIFIER_SYSTEM_PROMPT.format(schema=schema_str)

    verified_actions_map: dict[int, VerifiedItemCandidate] = {}
    verified_decisions_map: dict[int, VerifiedItemCandidate] = {}

    if settings.groq_api_key:
        try:
            groq_client = Groq(api_key=settings.groq_api_key)
            selected_model = settings.llm_fast_model or "openai/gpt-oss-20b"
            batch_max_chars = int(os.environ.get("VERIFIER_SECTION_CHARS", 12000))

            # Phase A: Verify Python-matched items using ONLY ±1,000-char context excerpts in minimal calls
            excerpt_batches = _build_excerpt_batches(
                transcript_text,
                matched_actions,
                matched_decisions,
                max_batch_chars=batch_max_chars,
            )
            for b_idx, (excerpts_text, b_actions, b_decisions) in enumerate(excerpt_batches):
                b_t0 = time.perf_counter()
                user_content = (
                    f"TRANSCRIPT EXCERPTS (±{context_chars} chars around candidate evidence):\n\n{excerpts_text}\n\n"
                    f"PROPOSED ACTION ITEMS (verify task, owner, and due_date):\n{json.dumps(b_actions, indent=2)}\n\n"
                    f"PROPOSED DECISIONS:\n{json.dumps(b_decisions, indent=2)}\n"
                )
                try:
                    raw_json, _ = execute_with_llm_fallback(
                        lambda model, uc=user_content: _call_verifier_llm(
                            groq_client,
                            system_prompt,
                            uc,
                            model,
                        ),
                        primary_model=selected_model,
                        fallback_model=settings.llm_fallback_model,
                    )
                    b_elapsed = round(time.perf_counter() - b_t0, 3)
                    logger.info(
                        "Verifier LLM excerpt batch %d/%d (%d actions, %d decisions) completed in %.2fs",
                        b_idx + 1, len(excerpt_batches), len(b_actions), len(b_decisions), b_elapsed,
                    )
                    if raw_json:
                        data = json.loads(raw_json)
                        resp = VerificationResponse.model_validate(data)
                        _merge_verification_candidates(
                            verified_actions_map,
                            resp.action_items_verification,
                            transcript_text,
                        )
                        _merge_verification_candidates(
                            verified_decisions_map,
                            resp.decisions_verification,
                            transcript_text,
                        )
                except Exception as b_exc:
                    logger.warning(
                        "Verifier LLM excerpt batch %d/%d failed: %s",
                        b_idx + 1, len(excerpt_batches), b_exc,
                    )

            # Phase B: For unmatched items, send ONLY the most relevant excerpts found by keyword overlap
            if unmatched_actions or unmatched_decisions:
                window_chars = int(os.environ.get("VERIFIER_UNMATCHED_WINDOW_CHARS", 1200))
                stride_chars = int(os.environ.get("VERIFIER_UNMATCHED_STRIDE_CHARS", max(1, window_chars // 2)))
                top_k = int(os.environ.get("VERIFIER_UNMATCHED_TOP_K", 3))

                # Collect relevant character intervals per unmatched item
                all_unmatched_intervals: list[tuple[int, int]] = []
                item_interval_pairs: list[tuple[str, dict, list[tuple[int, int]]]] = []

                for a in unmatched_actions:
                    ivs = find_relevant_excerpts_by_keyword_overlap(
                        a["description"],
                        transcript_text,
                        window_chars=window_chars,
                        stride_chars=stride_chars,
                        top_k=top_k,
                    )
                    if ivs:
                        all_unmatched_intervals.extend(ivs)
                        item_interval_pairs.append(("action", a, ivs))
                    else:
                        verified_actions_map[a["index"]] = VerifiedItemCandidate(
                            index=a["index"],
                            supported=False,
                            quote=None,
                            reasoning="Unverified: could not find verbatim supporting quote in transcript (no matching keyword excerpts).",
                        )

                for d in unmatched_decisions:
                    ivs = find_relevant_excerpts_by_keyword_overlap(
                        d["description"],
                        transcript_text,
                        window_chars=window_chars,
                        stride_chars=stride_chars,
                        top_k=top_k,
                    )
                    if ivs:
                        all_unmatched_intervals.extend(ivs)
                        item_interval_pairs.append(("decision", d, ivs))
                    else:
                        verified_decisions_map[d["index"]] = VerifiedItemCandidate(
                            index=d["index"],
                            supported=False,
                            quote=None,
                            reasoning="Unverified: could not find verbatim supporting quote in transcript (no matching keyword excerpts).",
                        )

                if all_unmatched_intervals:
                    merged_ivs = _merge_intervals(all_unmatched_intervals, gap=200)
                    # Build excerpt-grouped batches keeping prompt compact
                    iv_actions_map: dict[int, list[dict]] = {i: [] for i in range(len(merged_ivs))}
                    iv_decisions_map: dict[int, list[dict]] = {i: [] for i in range(len(merged_ivs))}

                    for kind, payload, ivs in item_interval_pairs:
                        assigned_merged: set[int] = set()
                        for s, e in ivs:
                            mid = (s + e) // 2
                            for m_idx, (ms, me) in enumerate(merged_ivs):
                                if ms <= mid <= me:
                                    assigned_merged.add(m_idx)
                                    break
                        for m_idx in assigned_merged:
                            if kind == "action":
                                iv_actions_map[m_idx].append(payload)
                            else:
                                iv_decisions_map[m_idx].append(payload)

                    unmatched_batches: list[tuple[str, list[dict], list[dict]]] = []
                    cur_excerpts: list[str] = []
                    cur_action_ids: dict[int, dict] = {}
                    cur_decision_ids: dict[int, dict] = {}
                    cur_chars = 0

                    for m_idx, (ms, me) in enumerate(merged_ivs):
                        snippet = transcript_text[ms:me]
                        block = f"[Excerpt {m_idx + 1} (chars {ms}-{me})]\n{snippet}"
                        b_acts = iv_actions_map[m_idx]
                        b_decs = iv_decisions_map[m_idx]
                        if not b_acts and not b_decs:
                            continue
                        est_len = len(block) + len(json.dumps(b_acts)) + len(json.dumps(b_decs))
                        if cur_excerpts and cur_chars + est_len > batch_max_chars:
                            unmatched_batches.append((
                                "\n\n".join(cur_excerpts),
                                list(cur_action_ids.values()),
                                list(cur_decision_ids.values()),
                            ))
                            cur_excerpts = []
                            cur_action_ids = {}
                            cur_decision_ids = {}
                            cur_chars = 0
                        cur_excerpts.append(block)
                        for a in b_acts:
                            cur_action_ids[a["index"]] = a
                        for d in b_decs:
                            cur_decision_ids[d["index"]] = d
                        cur_chars += est_len

                    if cur_excerpts:
                        unmatched_batches.append((
                            "\n\n".join(cur_excerpts),
                            list(cur_action_ids.values()),
                            list(cur_decision_ids.values()),
                        ))

                    for b_idx, (excerpts_text, b_actions, b_decisions) in enumerate(unmatched_batches):
                        b_t0 = time.perf_counter()
                        user_content = (
                            f"RELEVANT TRANSCRIPT EXCERPTS (selected by keyword overlap):\n\n{excerpts_text}\n\n"
                            f"PROPOSED ACTION ITEMS (verify task, owner, and due_date):\n{json.dumps(b_actions, indent=2)}\n\n"
                            f"PROPOSED DECISIONS:\n{json.dumps(b_decisions, indent=2)}\n"
                        )
                        try:
                            raw_json, _ = execute_with_llm_fallback(
                                lambda model, uc=user_content: _call_verifier_llm(
                                    groq_client,
                                    system_prompt,
                                    uc,
                                    model,
                                ),
                                primary_model=selected_model,
                                fallback_model=settings.llm_fallback_model,
                            )
                            b_elapsed = round(time.perf_counter() - b_t0, 3)
                            logger.info(
                                "Verifier LLM unmatched excerpt batch %d/%d (%d actions, %d decisions, %d chars) completed in %.2fs",
                                b_idx + 1, len(unmatched_batches), len(b_actions), len(b_decisions), len(excerpts_text), b_elapsed,
                            )
                            if raw_json:
                                data = json.loads(raw_json)
                                resp = VerificationResponse.model_validate(data)
                                _merge_verification_candidates(
                                    verified_actions_map,
                                    resp.action_items_verification,
                                    transcript_text,
                                )
                                _merge_verification_candidates(
                                    verified_decisions_map,
                                    resp.decisions_verification,
                                    transcript_text,
                                )
                        except Exception as sec_exc:
                            logger.warning(
                                "Verifier LLM unmatched excerpt batch %d/%d failed: %s",
                                b_idx + 1, len(unmatched_batches), sec_exc,
                            )
        except Exception as exc:
            logger.warning("Verifier LLM call failed, falling back to programmatic matching: %s", exc)

    # Process Action Items with PROGRAMMATIC verification
    verified_action_items: list[ActionItem] = []
    actions_flagged = 0
    actions_verified = 0

    for idx, item in enumerate(candidate_items):
        v_info = verified_actions_map.get(idx)
        llm_rejected = v_info is not None and (not v_info.supported or v_info.task_supported is False)
        raw_quote = v_info.quote if (v_info and v_info.supported and v_info.task_supported is not False) else None
        if raw_quote and len(raw_quote) > 800:
            raw_quote = raw_quote[:800].rsplit(" ", 1)[0]

        if llm_rejected:
            # Verifier LLM explicitly marked this item unsupported — never override with Python matching.
            is_grounded, match_score, matched_span = False, 0.0, ""
            raw_quote = None
        elif not raw_quote:
            # Fallback to programmatic matching ONLY when the verifier LLM returned no verdict.
            py_quote = python_action_quotes.get(idx)
            if py_quote:
                is_grounded, match_score, matched_span = check_quote_in_transcript(
                    py_quote, transcript_text, threshold=0.60
                )
            else:
                is_grounded, match_score, matched_span = check_quote_in_transcript(
                    item.description, transcript_text, threshold=0.60
                )
            raw_quote = _clip_quote_text(matched_span) if is_grounded else None
        else:
            is_grounded, match_score, matched_span = check_quote_in_transcript(
                raw_quote, transcript_text, threshold=0.60
            )
            raw_quote = _clip_quote_text(raw_quote)

        owner_ok = True if (v_info is None or v_info.owner_supported is None) else bool(v_info.owner_supported)
        due_ok = True if (v_info is None or v_info.due_date_supported is None) else bool(v_info.due_date_supported)

        timestamp = None
        if v_info and v_info.timestamp and not llm_rejected:
            timestamp = v_info.timestamp
        if not timestamp and raw_quote:
            timestamp = find_quote_timestamp(
                raw_quote,
                speaker_segments=getattr(state, "speaker_segments", None),
                transcript_words=getattr(state, "transcript_words", None),
            )

        # Construct updated item
        updated_item = item.model_copy()
        if is_grounded and raw_quote:
            updated_item.evidence_quote = raw_quote
            updated_item.evidence_timestamp = timestamp or "00:00"
            base_conf = max(0.70, round(match_score, 2))
            if not owner_ok or not due_ok:
                updated_item.confidence = min(base_conf, 0.65)
                updated_item.needs_review = True
                mismatches = []
                if not owner_ok:
                    mismatches.append("owner")
                if not due_ok:
                    mismatches.append("due_date")
                base_reason = (v_info.reasoning if v_info and v_info.reasoning else "")
                updated_item.verification_reasoning = (
                    f"{base_reason} (Needs review: {' & '.join(mismatches)} unconfirmed in excerpt.)".strip()
                )
            else:
                updated_item.confidence = base_conf
                updated_item.needs_review = False
                updated_item.verification_reasoning = (
                    v_info.reasoning if v_info and v_info.reasoning
                    else f"Grounded in transcript with {int(match_score * 100)}% match."
                )
            actions_verified += 1
        else:
            # Hallucinated or LLM-rejected item!
            updated_item.evidence_quote = None
            updated_item.evidence_timestamp = None
            updated_item.confidence = 0.35
            updated_item.needs_review = True
            if llm_rejected and v_info and v_info.reasoning:
                reason = v_info.reasoning.strip()
                updated_item.verification_reasoning = (
                    reason if reason.lower().startswith("unverified") else f"Unverified: {reason}"
                )
            else:
                updated_item.verification_reasoning = (
                    "Unverified: could not find verbatim supporting quote in transcript."
                )
            actions_flagged += 1

        verified_action_items.append(updated_item)

    # Process Decisions with PROGRAMMATIC verification
    verified_decisions: list[Decision] = []
    decisions_flagged = 0
    decisions_verified = 0

    for idx, dec in enumerate(candidate_decisions):
        v_info = verified_decisions_map.get(idx)
        llm_rejected = v_info is not None and (not v_info.supported or v_info.task_supported is False)
        raw_quote = v_info.quote if (v_info and v_info.supported and v_info.task_supported is not False) else None
        if raw_quote and len(raw_quote) > 800:
            raw_quote = raw_quote[:800].rsplit(" ", 1)[0]

        if llm_rejected:
            # Verifier LLM explicitly marked this decision unsupported — never override with Python matching.
            is_grounded, match_score, matched_span = False, 0.0, ""
            raw_quote = None
        elif not raw_quote:
            # Fallback to programmatic matching ONLY when the verifier LLM returned no verdict.
            py_quote = python_decision_quotes.get(idx)
            if py_quote:
                is_grounded, match_score, matched_span = check_quote_in_transcript(
                    py_quote, transcript_text, threshold=0.55
                )
            else:
                is_grounded, match_score, matched_span = check_quote_in_transcript(
                    dec.description, transcript_text, threshold=0.55
                )
            raw_quote = _clip_quote_text(matched_span) if is_grounded else None
        else:
            is_grounded, match_score, matched_span = check_quote_in_transcript(
                raw_quote, transcript_text, threshold=0.60
            )
            raw_quote = _clip_quote_text(raw_quote)

        timestamp = None
        if v_info and v_info.timestamp and not llm_rejected:
            timestamp = v_info.timestamp
        if not timestamp and raw_quote:
            timestamp = find_quote_timestamp(
                raw_quote,
                speaker_segments=getattr(state, "speaker_segments", None),
                transcript_words=getattr(state, "transcript_words", None),
            )

        updated_dec = dec.model_copy()
        if is_grounded and raw_quote:
            updated_dec.evidence_quote = raw_quote
            updated_dec.evidence_timestamp = timestamp or "00:00"
            updated_dec.confidence = max(0.75, round(match_score, 2))
            updated_dec.needs_review = False
            updated_dec.verification_reasoning = (
                v_info.reasoning if v_info and v_info.reasoning
                else f"Grounded in transcript with {int(match_score * 100)}% match."
            )
            decisions_verified += 1
        else:
            updated_dec.evidence_quote = None
            updated_dec.evidence_timestamp = None
            updated_dec.confidence = 0.40
            updated_dec.needs_review = True
            if llm_rejected and v_info and v_info.reasoning:
                reason = v_info.reasoning.strip()
                updated_dec.verification_reasoning = (
                    reason if reason.lower().startswith("unverified") else f"Unverified: {reason}"
                )
            else:
                updated_dec.verification_reasoning = (
                    "Unverified: could not find verbatim supporting quote in transcript."
                )
            decisions_flagged += 1

        verified_decisions.append(updated_dec)

    updated_extraction = ExtractionOutput(
        action_items=verified_action_items,
        decisions=verified_decisions,
        participants=state.extraction.participants,
        key_topics=state.extraction.key_topics,
    )

    summary = {
        "total_action_items": len(verified_action_items),
        "verified_action_items": actions_verified,
        "flagged_action_items": actions_flagged,
        "total_decisions": len(verified_decisions),
        "verified_decisions": decisions_verified,
        "flagged_decisions": decisions_flagged,
    }

    logger.info("Verifier Agent summary: %s", summary)

    return {
        "extraction": updated_extraction,
        "verification_summary": summary,
        "completed_nodes": state.completed_nodes + ["verify_extractions"],
    }
