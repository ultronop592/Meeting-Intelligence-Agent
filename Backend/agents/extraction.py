import difflib
import json
import logging
import os
import re
import time

from groq import APIConnectionError, APIError, APITimeoutError, Groq, RateLimitError
from langsmith import traceable
from pydantic import ValidationError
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

PROMPT_VERSION = "v1"


_SYSTEM_PROMPT_TEMPLATE = """\
You are an expert meeting analyst. Extract structured information from the transcript.

RULES FOR ACTION ITEMS:
- An action item MUST be a concrete task that a participant explicitly asked someone to do or agreed/committed to do.
- A product feature, software capability, UI walkthrough, hypothetical example ("you can...", "we have...", "suppose a client..."), or demo explanation is NOT an action item.
- If no participant explicitly requested or committed to follow-up work, return an empty list [] for action_items.

RULES FOR DECISIONS:
- A decision MUST be an explicit choice, policy, or agreement confirmed by the participants, not a passing description of how a product works.

Return ONLY valid JSON that matches this schema:
{schema}
"""


def _get_system_prompt() -> str:
    schema = ExtractionOutput.model_json_schema()
    return _SYSTEM_PROMPT_TEMPLATE.format(schema=json.dumps(schema, indent=2))


# Maximum words sent to the extraction LLM per section — keeps each section
# (~3500 words ≈ 4.5-5.5k tokens with schema) within Groq on-demand TPM limits.
_EXTRACTION_MAX_WORDS = int(os.environ.get("EXTRACTION_MAX_WORDS", 3_500))
_EXTRACTION_OVERLAP_WORDS = int(os.environ.get("EXTRACTION_OVERLAP_WORDS", 200))


def _truncate_transcript(transcript: str, max_words: int = _EXTRACTION_MAX_WORDS) -> str:
    """Legacy helper kept for backward compatibility; prefer split_transcript_into_sections."""
    words = transcript.split()
    if len(words) <= max_words:
        return transcript
    keep_start = int(max_words * 0.8)
    keep_end = max_words - keep_start
    trimmed = words[:keep_start] + ["\n...[transcript trimmed for length]...\n"] + words[-keep_end:]
    return " ".join(trimmed)


def split_transcript_into_sections(
    transcript: str,
    max_words: int = _EXTRACTION_MAX_WORDS,
    overlap_words: int = _EXTRACTION_OVERLAP_WORDS,
) -> list[str]:
    """Split a long transcript into overlapping word sections so no part of the
    meeting is trimmed or skipped.
    """
    words = transcript.split()
    if len(words) <= max_words:
        return [transcript]

    step = max(1, max_words - max(0, min(overlap_words, max_words // 2)))
    sections: list[str] = []
    start = 0
    total = len(words)

    while start < total:
        end = min(total, start + max_words)
        sections.append(" ".join(words[start:end]))
        if end >= total:
            break
        start += step

    return sections


def _norm_dedup_text(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


def _is_duplicate_text(a: str, b: str, threshold: float = 0.85) -> bool:
    na = _norm_dedup_text(a)
    nb = _norm_dedup_text(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= threshold


def _deduplicate_extraction(extractions: list[ExtractionOutput]) -> ExtractionOutput:
    """Merge and deduplicate action items, decisions, participants, and key topics across sections."""
    merged_actions: list[ActionItem] = []
    merged_decisions: list[Decision] = []
    merged_participants: list[str] = []
    seen_participants: set[str] = set()
    merged_topics: list[str] = []
    seen_topics: set[str] = set()

    for ext in extractions:
        for item in ext.action_items or []:
            matched_idx = None
            for idx, existing in enumerate(merged_actions):
                if _is_duplicate_text(existing.description, item.description):
                    matched_idx = idx
                    break
            if matched_idx is None:
                merged_actions.append(item)
            else:
                existing = merged_actions[matched_idx]
                # Prefer concrete owner/due_date over TBD
                existing_score = (existing.owner != "TBD") + (existing.due_date != "TBD")
                new_score = (item.owner != "TBD") + (item.due_date != "TBD")
                if new_score > existing_score or (
                    new_score == existing_score and len(item.description) > len(existing.description)
                ):
                    merged_actions[matched_idx] = item

        for dec in ext.decisions or []:
            matched_idx = None
            for idx, existing in enumerate(merged_decisions):
                if _is_duplicate_text(existing.description, dec.description):
                    matched_idx = idx
                    break
            if matched_idx is None:
                merged_decisions.append(dec)
            else:
                existing = merged_decisions[matched_idx]
                if len(dec.context or "") > len(existing.context or ""):
                    merged_decisions[matched_idx] = dec

        for p in ext.participants or []:
            clean = p.strip()
            key = clean.lower()
            if clean and key not in seen_participants:
                seen_participants.add(key)
                merged_participants.append(clean)

        for t in ext.key_topics or []:
            clean = t.strip()
            key = clean.lower()
            if clean and key not in seen_topics:
                seen_topics.add(key)
                merged_topics.append(clean)

    return ExtractionOutput(
        action_items=merged_actions,
        decisions=merged_decisions,
        participants=merged_participants,
        key_topics=merged_topics,
    )


@retry(
    retry=retry_if_exception_type((APIConnectionError, APITimeoutError, RateLimitError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=8),
    reraise=True,
)
def _call_extraction_llm(client: Groq, system_prompt: str, transcript: str, model: str) -> str:
    try:
        kwargs = build_groq_chat_kwargs(
            model,
            reasoning_effort="medium",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"MEETING TRANSCRIPT:\n\n{transcript}"},
            ],
            response_format={"type": "json_object"},
            temperature=0.1,
            max_tokens=4096,
        )
        response = client.chat.completions.create(**kwargs)
        log_groq_completion_usage("extraction", model, response)
        return response.choices[0].message.content or ""
    except Exception as exc:
        log_and_handle_groq_error("extraction", model, exc)
        raise



@traceable(
    name="extract_information",
    tags=["node-2", "llm", f"prompt-{PROMPT_VERSION}"],
    metadata={"prompt_version": PROMPT_VERSION},
)
def extract_information(state: AgentState) -> dict:
    logger.info("Node 2 - extract_information")

    if not state.transcript:
        return {"errors": state.errors + ["extract_information: transcript missing"]}
    if not settings.groq_api_key:
        return {"errors": state.errors + ["GROQ_API_KEY is not set"]}

    # --- Multi-LLM Routing ---------------------------------------------------
    # Choose between fast 8b model and powerful 70b model based on transcript
    # word count. Threshold is configurable via LLM_ROUTING_WORD_THRESHOLD.
    transcript_text = state.diarized_transcript or state.transcript
    word_count = len(transcript_text.split())
    logger.info("Extraction: raw word count=%d, model routing threshold=%d", word_count, llm_router._word_threshold)
    routing = llm_router.select_model("extraction", word_count=word_count)
    selected_model = routing.model
    logger.info("Extraction: selected model=%s | reason=%s", selected_model, routing.reason)
    # -------------------------------------------------------------------------

    # Split long transcripts into overlapping sections instead of trimming the middle
    max_words = int(os.environ.get("EXTRACTION_MAX_WORDS", _EXTRACTION_MAX_WORDS))
    sections = split_transcript_into_sections(transcript_text, max_words=max_words)
    if len(sections) > 1:
        logger.info(
            "Extraction: splitting %d words into %d overlapping section(s) (limit=%d words/section)",
            word_count, len(sections), max_words,
        )

    try:
        groq_client = Groq(api_key=settings.groq_api_key)
        base_system_prompt = _get_system_prompt()
        if getattr(state, "verification_retry_count", 0) > 0:
            base_system_prompt += (
                "\n\nFEEDBACK FROM VERIFICATION PASS:\n"
                "The previous extraction pass extracted items that were unsupported by verbatim transcript quotes.\n"
                "CRITICAL: Do NOT invent tasks, guess owners, or fabricate deadlines. Extract ONLY action items "
                "where a participant explicitly stated or agreed to a specific task, with real supporting text in the transcript."
            )

        section_extractions: list[ExtractionOutput] = []
        model_used = selected_model

        for sec_idx, section_text in enumerate(sections):
            sec_t0 = time.perf_counter()
            section_prompt = base_system_prompt
            # Phase 7: Hinglish & Code-Switching Detection per section
            try:
                from core.hinglish_normalizer import detect_code_switching, build_hinglish_system_instruction
                cs_result = detect_code_switching(section_text)
                if cs_result["is_code_switched"]:
                    logger.info("Extraction: Hinglish code-switching detected in section %d/%d (score=%.2f)", sec_idx + 1, len(sections), cs_result["score"])
                    section_prompt += build_hinglish_system_instruction()
            except Exception as cs_err:
                logger.debug("Hinglish detection error: %s", cs_err)

            raw_json, model_used = execute_with_llm_fallback(
                lambda model, sp=section_prompt, st=section_text: _call_extraction_llm(
                    groq_client,
                    sp,
                    st,
                    model,
                ),
                primary_model=selected_model,
                fallback_model=(
                    settings.llm_fallback_model
                    if selected_model == settings.llm_fast_model
                    else settings.llm_fast_model
                ),
            )
            sec_elapsed = round(time.perf_counter() - sec_t0, 3)
            logger.info(
                "Extraction LLM section %d/%d completed in %.2fs (model=%s)",
                sec_idx + 1, len(sections), sec_elapsed, model_used,
            )
            if not raw_json:
                return {"errors": state.errors + ["Groq returned an empty extraction response"]}

            section_extractions.append(ExtractionOutput.model_validate_json(raw_json))

        extraction = (
            section_extractions[0]
            if len(section_extractions) == 1
            else _deduplicate_extraction(section_extractions)
        )
        return {
            "extraction": extraction,
            "llm_model_used": model_used,
            "verification_retry_count": getattr(state, "verification_retry_count", 0),
            "completed_nodes": state.completed_nodes + ["extract_information"],
        }
    except ValidationError as e:
        return {"errors": state.errors + [f"Extraction validation failed: {e}"]}
    except json.JSONDecodeError as e:
        return {"errors": state.errors + [f"Invalid JSON from extraction model: {e}"]}
    except RateLimitError:
        return {"errors": state.errors + ["Groq rate limit reached during extraction"]}
    except APITimeoutError:
        return {"errors": state.errors + ["Groq timed out during extraction"]}
    except APIConnectionError:
        return {"errors": state.errors + ["Could not connect to Groq during extraction"]}
    except APIError as e:
        return {"errors": state.errors + [f"Groq API error during extraction: {e}"]}

