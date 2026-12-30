"""
core/llm_router.py — Smart Multi-LLM Router for Meeting Intelligence Agent

WHAT IT DOES
------------
Selects the optimal Groq model for each task in the pipeline based on:
  - Task type    : "extraction" | "summary" | "query"
  - Context size : transcript word count, Q&A context character length
  - Question     : keyword complexity analysis for Q&A routing

ROUTING RULES
-------------
  Task        | Condition                                      | Model Selected
  ------------|------------------------------------------------|----------------
  extraction  | transcript < WORD_THRESHOLD words              | fast  (8b-instant)
  extraction  | transcript >= WORD_THRESHOLD words             | powerful (70b)
  summary     | Always — input is compact pre-extracted JSON   | fast  (8b-instant)
  query       | Simple keyword question (who/what/list)        | fast  (8b-instant)
  query       | Complex / analytical / long-context question   | powerful (70b)

USAGE
-----
    from core.llm_router import LLMRouter

    router = LLMRouter()

    # In extraction node:
    decision = router.select_model("extraction", word_count=len(transcript.split()))
    model_name = decision.model     # e.g. "openai/gpt-oss-20b"

    # In Q&A route:
    decision = router.select_model("query", question=question, context_length=len(context))
    model_name = decision.model
"""

import logging
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional, TypeVar

from groq import APIConnectionError, APIError, APITimeoutError, RateLimitError

from core.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

TaskType = Literal["extraction", "summary", "query"]

# ---------------------------------------------------------------------------
# Simple question keywords — if the Q&A question is dominated by these,
# we can safely use the fast model without losing quality.
# ---------------------------------------------------------------------------
_SIMPLE_QUERY_KEYWORDS = frozenset({
    "who",
    "how many",
    "when",
    "where",
    "list",
    "what are",
    "participants",
    "attendees",
    "action items",
    "tasks",
    "decisions",
    "summary",
    "summarize",
    "overview",
    "title",
    "duration",
    "topics",
})

# Max context length (chars) for which we still consider a query "simple"
_SIMPLE_CONTEXT_LENGTH_CHARS = 2000


@dataclass
class LLMRoutingDecision:
    """Holds the result of a routing decision with full auditability."""

    model: str
    task_type: TaskType
    reason: str

    def __str__(self) -> str:
        return f"[LLMRouter] task={self.task_type} | model={self.model} | reason={self.reason}"


class LLMRouter:
    """
    Selects the optimal Groq model for a given task.

    Uses settings from ``core/config.py`` so thresholds can be tuned
    via environment variables without any code changes:
      LLM_FAST_MODEL                — default: openai/gpt-oss-20b
      LLM_POWERFUL_MODEL            — default: openai/gpt-oss-120b
      LLM_FALLBACK_MODEL            — default: qwen/qwen3.8-27b
      LLM_ROUTING_WORD_THRESHOLD    — default: 3000 words
    """

    def __init__(self) -> None:
        self._fast    = settings.llm_fast_model
        self._powerful = settings.llm_powerful_model
        self._word_threshold = settings.llm_routing_word_threshold

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def select_model(
        self,
        task_type: TaskType,
        *,
        word_count: int = 0,
        question: Optional[str] = None,
        context_length: int = 0,
    ) -> LLMRoutingDecision:
        """
        Select the best Groq model for a task.

        Args:
            task_type       : One of "extraction", "summary", "query".
            word_count      : Number of words in the transcript (for "extraction").
            question        : The user's Q&A question text (for "query").
            context_length  : Total character length of the prompt context (for "query").

        Returns:
            LLMRoutingDecision with .model, .task_type, .reason populated.
        """
        if task_type == "extraction":
            decision = self._route_extraction(word_count)
        elif task_type == "summary":
            decision = self._route_summary()
        elif task_type == "query":
            decision = self._route_query(question or "", context_length)
        else:
            # Unknown task — default to powerful model for safety
            decision = LLMRoutingDecision(
                model=self._powerful,
                task_type=task_type,
                reason=f"unknown_task_type_defaulting_to_powerful",
            )

        logger.info(str(decision))
        return decision

    # ------------------------------------------------------------------
    # Private routing helpers
    # ------------------------------------------------------------------

    def _route_extraction(self, word_count: int) -> LLMRoutingDecision:
        """
        Route extraction based on transcript word count.
        Short transcripts are well within the 8b model's capability.
        Long transcripts with complex entity relationships need 70b.
        """
        if word_count < self._word_threshold:
            return LLMRoutingDecision(
                model=self._fast,
                task_type="extraction",
                reason=f"short_transcript ({word_count} words < {self._word_threshold} threshold)",
            )
        return LLMRoutingDecision(
            model=self._powerful,
            task_type="extraction",
            reason=f"long_transcript ({word_count} words >= {self._word_threshold} threshold)",
        )

    def _route_summary(self) -> LLMRoutingDecision:
        """
        Summary always uses the fast model.
        The summary node receives compact pre-extracted JSON (action items,
        decisions, participants, topics) — not the raw transcript — so the
        8b model has more than enough capability for high-quality output.
        """
        return LLMRoutingDecision(
            model=self._fast,
            task_type="summary",
            reason="summary_input_is_compact_preextracted_data",
        )

    def _route_query(self, question: str, context_length: int) -> LLMRoutingDecision:
        """
        Route Q&A queries by question complexity and context size.

        Simple rule: if the question is short AND contains only simple
        lookup keywords AND the context is small, use the fast model.
        Everything else gets the powerful model.
        """
        question_lower = question.lower().strip()

        # Check if question is dominated by simple keyword patterns
        is_simple_keyword = any(kw in question_lower for kw in _SIMPLE_QUERY_KEYWORDS)
        is_short_question = len(question.split()) <= 12
        is_small_context  = context_length <= _SIMPLE_CONTEXT_LENGTH_CHARS

        if is_simple_keyword and is_short_question and is_small_context:
            return LLMRoutingDecision(
                model=self._fast,
                task_type="query",
                reason="simple_keyword_query_short_context",
            )

        reason_parts = []
        if not is_simple_keyword:
            reason_parts.append("complex_question_no_simple_keywords")
        if not is_short_question:
            reason_parts.append(f"long_question ({len(question.split())} words)")
        if not is_small_context:
            reason_parts.append(f"large_context ({context_length} chars)")

        return LLMRoutingDecision(
            model=self._powerful,
            task_type="query",
            reason="|".join(reason_parts) or "analytical_query",
        )


# ---------------------------------------------------------------------------
# Module-level singleton — import and reuse this across the app
# ---------------------------------------------------------------------------
llm_router = LLMRouter()


def is_gpt_oss_model(model: str) -> bool:
    """Return True if *model* is an OpenAI gpt-oss reasoning model hosted on Groq."""
    return "gpt-oss" in (model or "").lower()


def build_groq_chat_kwargs(
    model: str,
    /,
    *,
    reasoning_effort: Optional[str] = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Build kwargs for Groq ``chat.completions.create``, setting
    ``reasoning_effort`` via ``extra_body`` for gpt-oss models (default ``'low'``).
    """
    call_kwargs = dict(kwargs)
    call_kwargs["model"] = model
    if is_gpt_oss_model(model):
        extra = dict(call_kwargs.get("extra_body") or {})
        extra.setdefault("reasoning_effort", reasoning_effort or "low")
        call_kwargs["extra_body"] = extra
    return call_kwargs


def extract_json_validate_failed_reason(exc: Exception) -> Optional[str]:
    """Extract the detailed reason & failed_generation when Groq returns json_validate_failed."""
    body = getattr(exc, "body", None)
    err_obj = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else (body if isinstance(body, dict) else None)
    if err_obj:
        code = str(err_obj.get("code") or "")
        if code == "json_validate_failed" or "json_validate_failed" in str(exc):
            msg = str(err_obj.get("message") or "")
            failed_gen = err_obj.get("failed_generation")
            return f"message={msg!r} | failed_generation={failed_gen!r}"
    err_str = str(exc)
    if "json_validate_failed" in err_str:
        return err_str[:600]
    return None


def log_groq_completion_usage(step: str, model: str, response: Any) -> tuple[int, int]:
    """Log prompt and completion tokens (plus reasoning tokens if present) per Groq call."""
    usage = getattr(response, "usage", None)
    if usage is None:
        logger.info("[LLMUsage] step=%s | model=%s | prompt_tokens=0 | completion_tokens=0 (usage missing)", step, model)
        return 0, 0

    if isinstance(usage, dict):
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        details = usage.get("completion_tokens_details") or {}
    else:
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        details = getattr(usage, "completion_tokens_details", None) or {}

    reasoning_tokens = details.get("reasoning_tokens", 0) if isinstance(details, dict) else getattr(details, "reasoning_tokens", 0)
    logger.info(
        "[LLMUsage] step=%s | model=%s | prompt_tokens=%d | completion_tokens=%d | reasoning_tokens=%d",
        step,
        model,
        prompt_tokens,
        completion_tokens,
        int(reasoning_tokens or 0),
    )
    try:
        from core.observability import record_tokens_and_cost
        record_tokens_and_cost(
            node=step,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    except Exception:
        pass
    return prompt_tokens, completion_tokens


def log_and_handle_groq_error(step: str, model: str, exc: Exception) -> None:
    """Log the detailed reason for any json_validate_failed error before raising/falling back."""
    reason = extract_json_validate_failed_reason(exc)
    if reason:
        logger.warning(
            "[JSONValidateFailed] step=%s | model=%s | %s",
            step,
            model,
            reason,
        )


def execute_with_llm_fallback(
    caller: Callable[[str], T],
    primary_model: str,
    fallback_model: Optional[str] = None,
) -> tuple[T, str]:
    """Execute an LLM call with automatic cascade fallback on transient or rate-limit errors.

    If primary_model fails with RateLimitError, APITimeoutError, APIConnectionError,
    or a 413/429/500/502/503/504 APIError (or 400 json_validate_failed), it cascades to fallback_model.

    Returns:
        tuple of (result, model_actually_used)
    """
    if fallback_model and fallback_model != primary_model:
        fallback = fallback_model
    elif primary_model != settings.llm_fast_model:
        fallback = settings.llm_fast_model
    elif primary_model != settings.llm_fallback_model:
        fallback = settings.llm_fallback_model
    else:
        fallback = None
    try:
        return caller(primary_model), primary_model
    except (RateLimitError, APITimeoutError, APIConnectionError) as exc:
        if fallback and fallback != primary_model:
            logger.warning(
                "Primary LLM (%s) failed with %s. Cascading fallback to %s.",
                primary_model,
                type(exc).__name__,
                fallback,
            )
            return caller(fallback), fallback
        raise
    except APIError as exc:
        status_code = getattr(exc, "status_code", None)
        jvf_reason = extract_json_validate_failed_reason(exc)
        if jvf_reason:
            logger.warning(
                "[JSONValidateFailed] primary_model=%s | %s",
                primary_model,
                jvf_reason,
            )
        should_fallback = (
            status_code in (413, 429, 500, 502, 503, 504)
            or (status_code == 400 and jvf_reason is not None)
        )
        if should_fallback and fallback and fallback != primary_model:
            logger.warning(
                "Primary LLM (%s) failed with APIError HTTP %s. Cascading fallback to %s.",
                primary_model,
                status_code,
                fallback,
            )
            return caller(fallback), fallback
        raise
