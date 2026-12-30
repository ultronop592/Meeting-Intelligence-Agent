import json
import logging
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
from models.schemas import AgentState, MeetingSummary

logger = logging.getLogger(__name__)

PROMPT_VERSION = "v1"


_SYSTEM_PROMPT_TEMPLATE = """\
You are a professional meeting analyst. Create a structured summary from the transcript and extracted signals.

Return ONLY valid JSON that matches this schema:
{schema}
"""


def _get_system_prompt() -> str:
    schema = MeetingSummary.model_json_schema()
    return _SYSTEM_PROMPT_TEMPLATE.format(schema=json.dumps(schema, indent=2))


def _compact_transcript_excerpt(transcript: str | None, max_chars: int = 10000) -> str:
    """Keep summary input within LLM TPM limits (~3.5k-5k tokens total) by
    sampling start, middle, and end of very long transcripts alongside the
    full pre-extracted action items, decisions, participants, and topics.
    """
    text = (transcript or "").strip()
    if len(text) <= max_chars:
        return text
    part = max_chars // 3
    mid_start = max(0, (len(text) - part) // 2)
    return (
        f"{text[:part]}\n...[middle excerpt]...\n"
        f"{text[mid_start:mid_start + part]}\n...[ending excerpt]...\n"
        f"{text[-part:]}"
    )


def _build_user_message(state: AgentState) -> str:
    ext = state.extraction
    action_items = [f"- {i.description} (owner: {i.owner}, due: {i.due_date}, priority: {i.priority.value})" for i in (ext.action_items if ext else [])]
    decisions = [f"- {d.description}" for d in (ext.decisions if ext else [])]
    participants = ", ".join(ext.participants) if ext and ext.participants else "Not identified"
    topics = ", ".join(ext.key_topics) if ext and ext.key_topics else "Not identified"
    transcript_excerpt = _compact_transcript_excerpt(state.transcript)

    return (
        f"TRANSCRIPT EXCERPT:\n{transcript_excerpt}\n\n"
        "PRE-EXTRACTED DATA:\n"
        f"ACTION ITEMS:\n{chr(10).join(action_items) if action_items else '- None'}\n\n"
        f"DECISIONS:\n{chr(10).join(decisions) if decisions else '- None'}\n\n"
        f"PARTICIPANTS: {participants}\n"
        f"KEY TOPICS: {topics}"
    )


@retry(
    retry=retry_if_exception_type((APIConnectionError, APITimeoutError, RateLimitError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=8),
    reraise=True,
)
def _call_summary_llm(client: Groq, system_prompt: str, user_message: str, model: str) -> str:
    try:
        kwargs = build_groq_chat_kwargs(
            model,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            response_format={"type": "json_object"},
            temperature=0.25,
            max_tokens=4096,
        )
        response = client.chat.completions.create(**kwargs)
        log_groq_completion_usage("summary", model, response)
        return response.choices[0].message.content or ""
    except Exception as exc:
        log_and_handle_groq_error("summary", model, exc)
        raise



@traceable(
    name="generate_summary",
    tags=["node-3", "llm", f"prompt-{PROMPT_VERSION}"],
    metadata={"prompt_version": PROMPT_VERSION},
)
def generate_summary(state: AgentState) -> dict:
    logger.info("Node 3 - generate_summary")

    if not state.transcript:
        return {"errors": state.errors + ["generate_summary: transcript missing"]}
    if not settings.groq_api_key:
        return {"errors": state.errors + ["GROQ_API_KEY is not set"]}

    # --- Multi-LLM Routing ---------------------------------------------------
    # Summary always uses the fast model — input is compact pre-extracted JSON
    # (action items, decisions, topics) rather than the raw transcript, so the
    # 8b model has more than enough capacity for high-quality structured output.
    routing = llm_router.select_model("summary")
    selected_model = routing.model
    # -------------------------------------------------------------------------

    try:
        groq_client = Groq(api_key=settings.groq_api_key)
        system_prompt = _get_system_prompt()
        user_msg = _build_user_message(state)
        sum_t0 = time.perf_counter()
        raw_json, model_used = execute_with_llm_fallback(
            lambda model: _call_summary_llm(
                groq_client,
                system_prompt,
                user_msg,
                model,
            ),
            primary_model=selected_model,
            fallback_model=settings.llm_fallback_model,
        )
        sum_elapsed = round(time.perf_counter() - sum_t0, 3)
        logger.info("Summary LLM completed in %.2fs (model=%s)", sum_elapsed, model_used)
        if not raw_json:
            return {"errors": state.errors + ["Groq returned an empty summary response"]}

        summary = MeetingSummary.model_validate_json(raw_json)
        return {
            "summary": summary,
            "llm_model_used": model_used,
            "completed_nodes": state.completed_nodes + ["generate_summary"],
        }
    except ValidationError as e:
        return {"errors": state.errors + [f"Summary validation failed: {e}"]}
    except json.JSONDecodeError as e:
        return {"errors": state.errors + [f"Invalid JSON from summary model: {e}"]}
    except RateLimitError:
        return {"errors": state.errors + ["Groq rate limit reached during summary generation"]}
    except APITimeoutError:
        return {"errors": state.errors + ["Groq timed out during summary generation"]}
    except APIConnectionError:
        return {"errors": state.errors + ["Could not connect to Groq during summary generation"]}
    except APIError as e:
        return {"errors": state.errors + [f"Groq API error during summary generation: {e}"]}

