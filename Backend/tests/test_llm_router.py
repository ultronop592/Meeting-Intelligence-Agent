from unittest.mock import MagicMock
import pytest
from groq import APIConnectionError, APIError, APITimeoutError, RateLimitError

from core.llm_router import execute_with_llm_fallback, llm_router


def test_execute_with_llm_fallback_primary_success():
    caller = MagicMock(return_value="primary_result")
    result, model_used = execute_with_llm_fallback(
        caller,
        primary_model="openai/gpt-oss-120b",
        fallback_model="openai/gpt-oss-20b",
    )
    assert result == "primary_result"
    assert model_used == "openai/gpt-oss-120b"
    caller.assert_called_once_with("openai/gpt-oss-120b")


def test_execute_with_llm_fallback_rate_limit_cascades():
    def caller(model):
        if model == "openai/gpt-oss-120b":
            raise RateLimitError("Rate limit exceeded", response=MagicMock(status_code=429), body=None)
        return "fallback_result"

    result, model_used = execute_with_llm_fallback(
        caller,
        primary_model="openai/gpt-oss-120b",
        fallback_model="openai/gpt-oss-20b",
    )
    assert result == "fallback_result"
    assert model_used == "openai/gpt-oss-20b"


def test_execute_with_llm_fallback_timeout_cascades():
    def caller(model):
        if model == "openai/gpt-oss-20b":
            raise APITimeoutError(request=MagicMock())
        return "fallback_timeout_result"

    result, model_used = execute_with_llm_fallback(
        caller,
        primary_model="openai/gpt-oss-20b",
        fallback_model="qwen/qwen3.8-27b",
    )
    assert result == "fallback_timeout_result"
    assert model_used == "qwen/qwen3.8-27b"


def test_execute_with_llm_fallback_api_error_503_cascades():
    err = APIError("Service Unavailable", request=MagicMock(), body=None)
    err.status_code = 503

    def caller(model):
        if model == "openai/gpt-oss-120b":
            raise err
        return "fallback_503_result"

    result, model_used = execute_with_llm_fallback(
        caller,
        primary_model="openai/gpt-oss-120b",
        fallback_model="qwen/qwen3.8-27b",
    )
    assert result == "fallback_503_result"
    assert model_used == "qwen/qwen3.8-27b"


def test_execute_with_llm_fallback_both_fail():
    def caller(model):
        raise RateLimitError("Rate limit exceeded", response=MagicMock(status_code=429), body=None)

    with pytest.raises(RateLimitError):
        execute_with_llm_fallback(
            caller,
            primary_model="openai/gpt-oss-120b",
            fallback_model="qwen/qwen3.8-27b",
        )


def test_llm_router_select_model():
    # Short transcript -> fast model (openai/gpt-oss-20b)
    short_dec = llm_router.select_model("extraction", word_count=500)
    assert short_dec.model == llm_router._fast
    assert short_dec.model == "openai/gpt-oss-20b"

    # Long transcript -> powerful model (openai/gpt-oss-120b)
    long_dec = llm_router.select_model("extraction", word_count=5000)
    assert long_dec.model == llm_router._powerful
    assert long_dec.model == "openai/gpt-oss-120b"

    # Summary always -> fast model (openai/gpt-oss-20b)
    summary_dec = llm_router.select_model("summary")
    assert summary_dec.model == llm_router._fast

    # Omitted fallback on fast model cascades to distinct fallback model
    def fast_fail(model):
        if model == "openai/gpt-oss-20b":
            raise RateLimitError("Rate limit", response=MagicMock(status_code=429), body=None)
        return "ok"

    out, used = execute_with_llm_fallback(fast_fail, primary_model="openai/gpt-oss-20b")
    assert out == "ok"
    assert used == "qwen/qwen3.8-27b"


def test_gpt_oss_reasoning_effort_low_and_usage_logging(caplog):
    import logging
    from core.llm_router import build_groq_chat_kwargs, log_groq_completion_usage

    kw_oss = build_groq_chat_kwargs("openai/gpt-oss-120b", model="openai/gpt-oss-120b", temperature=0.1)
    assert kw_oss["extra_body"]["reasoning_effort"] == "low"

    kw_med = build_groq_chat_kwargs("openai/gpt-oss-120b", reasoning_effort="medium", temperature=0.1)
    assert kw_med["extra_body"]["reasoning_effort"] == "medium"

    kw_qwen = build_groq_chat_kwargs("qwen/qwen3.8-27b", model="qwen/qwen3.8-27b", temperature=0.1)
    assert "extra_body" not in kw_qwen

    fake_resp = MagicMock()
    fake_resp.usage = {"prompt_tokens": 1200, "completion_tokens": 350, "completion_tokens_details": {"reasoning_tokens": 45}}
    with caplog.at_level(logging.INFO):
        pt, ct = log_groq_completion_usage("extraction", "openai/gpt-oss-120b", fake_resp)

    assert (pt, ct) == (1200, 350)
    assert "prompt_tokens=1200" in caplog.text
    assert "completion_tokens=350" in caplog.text


def test_json_validate_failed_logs_reason_and_cascades(caplog):
    import logging
    from core.llm_router import log_and_handle_groq_error

    err = APIError("Failed to validate JSON", request=MagicMock(), body={
        "error": {
            "code": "json_validate_failed",
            "message": "Failed to validate JSON. Schema mismatch.",
            "failed_generation": "{broken",
        }
    })
    err.status_code = 400

    with caplog.at_level(logging.WARNING):
        log_and_handle_groq_error("verifier", "openai/gpt-oss-20b", err)

    assert "JSONValidateFailed" in caplog.text
    assert "Schema mismatch" in caplog.text
    assert "{broken" in caplog.text

    def caller(model):
        if model == "openai/gpt-oss-20b":
            raise err
        return "recovered_json"

    res, used = execute_with_llm_fallback(
        caller,
        primary_model="openai/gpt-oss-20b",
        fallback_model="qwen/qwen3.8-27b",
    )
    assert res == "recovered_json"
    assert used == "qwen/qwen3.8-27b"

