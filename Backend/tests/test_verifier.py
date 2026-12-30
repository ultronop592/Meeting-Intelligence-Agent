import pytest
from agents.verifier import (
    check_quote_in_transcript,
    find_quote_timestamp,
    normalize_text_for_matching,
    verify_extractions,
)
from models.schemas import ActionItem, AgentState, Decision, ExtractionOutput, Priority


def test_normalize_text_for_matching():
    raw = "  Hello,   world!! Let's build   Phase-2... "
    norm = normalize_text_for_matching(raw)
    assert norm == "hello world let s build phase 2"


def test_check_quote_exact_match():
    transcript = (
        "Alice: We need to scale our database.\n"
        "Bob: I will deploy the read replica to production by Thursday morning.\n"
        "Alice: Sounds great."
    )
    quote = "I will deploy the read replica to production by Thursday morning."
    is_grounded, score, span = check_quote_in_transcript(quote, transcript)
    assert is_grounded is True
    assert score == 1.0


def test_check_quote_with_punctuation_and_case_variations():
    transcript = "Ravi: Okay guys, I'll send over the updated budget spreadsheet to Meera today."
    quote = "I'll send over the updated budget spreadsheet to Meera today!"
    is_grounded, score, span = check_quote_in_transcript(quote, transcript)
    assert is_grounded is True
    assert score >= 0.90


def test_check_quote_hallucinated_fails():
    transcript = (
        "Alice: What should we do about auth?\n"
        "Bob: Maybe we can use OAuth2 with Supabase."
    )
    # Hallucinated quote claiming a commitment was made to write Jira tickets
    hallucinated_quote = "I will write the complete Jira tickets for auth migration before Friday."
    is_grounded, score, span = check_quote_in_transcript(hallucinated_quote, transcript)
    assert is_grounded is False
    assert score < 0.60


def test_check_quote_short_words_prevent_false_positives():
    transcript = "Alice: Yes, no problem."
    is_grounded, score, _ = check_quote_in_transcript("yes", transcript)
    assert is_grounded is False  # Too short to be reliable evidence quote alone


def test_find_quote_timestamp_from_segments():
    segments = [
        {"speaker": "SPEAKER_00", "start": 0.0, "end": 5.0, "text": "Welcome to the meeting everyone."},
        {"speaker": "SPEAKER_01", "start": 75.5, "end": 85.0, "text": "I will handle the Docker container setup by Friday."},
    ]
    quote = "I will handle the Docker container setup by Friday."
    timestamp = find_quote_timestamp(quote, speaker_segments=segments)
    # 75.5 seconds = 1 minute 15 seconds -> "01:15"
    assert timestamp == "01:15"


def test_verify_extractions_programmatic_grounding():
    transcript = (
        "Alice: Who is updating the API docs?\n"
        "Bob: I will update the API docs by Friday afternoon.\n"
        "Alice: We also decided to migrate to Postgres Neon."
    )

    state = AgentState(
        transcript=transcript,
        speaker_segments=[
            {"speaker": "SPEAKER_01", "start": 12.0, "end": 18.0, "text": "I will update the API docs by Friday afternoon."},
            {"speaker": "SPEAKER_00", "start": 20.0, "end": 25.0, "text": "We also decided to migrate to Postgres Neon."},
        ],
        extraction=ExtractionOutput(
            action_items=[
                ActionItem(
                    description="Update the API docs by Friday afternoon",
                    owner="Bob",
                    due_date="2026-10-30",
                ),
                ActionItem(
                    description="Implement Kafka event bus",  # Hallucinated, not in transcript!
                    owner="Charlie",
                    due_date="2026-11-05",
                ),
            ],
            decisions=[
                Decision(
                    description="Migrate to Postgres Neon",
                    context="Modern cloud database",
                ),
            ],
            participants=["Alice", "Bob"],
        ),
    )

    result = verify_extractions(state)
    assert "extraction" in result
    new_ext = result["extraction"]

    # First item was grounded in transcript
    grounded_item = new_ext.action_items[0]
    assert grounded_item.needs_review is False
    assert grounded_item.evidence_quote is not None
    assert "API docs" in grounded_item.evidence_quote
    assert grounded_item.evidence_timestamp == "00:12"
    assert grounded_item.confidence >= 0.70

    # Second item was a hallucination!
    hallucinated_item = new_ext.action_items[1]
    assert hallucinated_item.needs_review is True
    assert hallucinated_item.evidence_quote is None
    assert hallucinated_item.confidence <= 0.40
    assert "could not find verbatim supporting quote" in hallucinated_item.verification_reasoning

    # Decision was grounded in transcript
    grounded_dec = new_ext.decisions[0]
    assert grounded_dec.needs_review is False
    assert grounded_dec.evidence_quote is not None
    assert "Neon" in grounded_dec.evidence_quote

    # Verification summary stats
    summary = result["verification_summary"]
    assert summary["total_action_items"] == 2
    assert summary["verified_action_items"] == 1
    assert summary["flagged_action_items"] == 1
    assert summary["verified_decisions"] == 1


def test_verify_extractions_long_transcript_unmatched_item_uses_section_search(monkeypatch):
    """Unmatched items near the end of a long transcript send only keyword-matched excerpts, not all full sections."""
    import json
    from unittest.mock import patch
    from agents.verifier import verify_extractions
    from models.schemas import ActionItem, AgentState, Decision, ExtractionOutput, Priority

    monkeypatch.setenv("VERIFIER_UNMATCHED_WINDOW_CHARS", "500")
    monkeypatch.setenv("VERIFIER_UNMATCHED_STRIDE_CHARS", "250")
    monkeypatch.setenv("VERIFIER_UNMATCHED_TOP_K", "2")

    filler = "We reviewed general sprint metrics and backlog status. " * 40  # > 2100 chars
    end_quote = "Alice will deploy the hotfix to production by Friday."
    long_transcript = f"{filler}\nAlice: {end_quote}"

    state = AgentState(
        transcript=long_transcript,
        extraction=ExtractionOutput(
            action_items=[
                ActionItem(
                    # Paraphrased so Python lexical match doesn't hit; keyword 'production' matches final window
                    description="Ship emergency production release package before weekend",
                    owner="Alice",
                    due_date="Friday",
                    priority=Priority.high,
                )
            ],
            decisions=[
                # Shares 'hotfix' / 'production' keyword with the end excerpt
                Decision(description="Execute urgent production hotfix rollout", context="Urgent fix")
            ],
            participants=["Alice"],
            key_topics=["Release"],
        ),
    )

    excerpt_calls = []

    def fake_verifier_llm(client, system_prompt, user_content, model):
        excerpt_calls.append(user_content)
        if end_quote in user_content:
            return json.dumps({
                "action_items_verification": [{
                    "index": 0,
                    "supported": True,
                    "owner_supported": True,
                    "due_date_supported": True,
                    "quote": end_quote,
                    "speaker": "Alice",
                    "timestamp": "55:10",
                    "reasoning": "Found in keyword-matched excerpt.",
                }],
                "decisions_verification": [{
                    "index": 0,
                    "supported": True,
                    "quote": end_quote,
                    "speaker": "Alice",
                    "timestamp": "55:10",
                    "reasoning": "Found in keyword-matched excerpt.",
                }],
            })
        return json.dumps({
            "action_items_verification": [{"index": 0, "supported": False}],
            "decisions_verification": [{"index": 0, "supported": False}],
        })

    with patch("agents.verifier._call_verifier_llm", side_effect=fake_verifier_llm):
        result = verify_extractions(state)

    # Sent only compact keyword-matched excerpt batch (not all full sections)
    assert len(excerpt_calls) == 1
    assert len(excerpt_calls[0]) < 1500
    assert end_quote in excerpt_calls[0]
    verified_item = result["extraction"].action_items[0]
    assert verified_item.needs_review is False
    assert verified_item.evidence_quote == end_quote
    assert result["verification_summary"]["verified_action_items"] == 1
    assert result["verification_summary"]["verified_decisions"] == 1


def test_verify_extractions_python_windowing_sends_only_1000_char_context(monkeypatch):
    """Python finds quotes for matched items and sends only ±1000 chars per item in 1 batched LLM call."""
    import json
    from unittest.mock import patch
    from agents.verifier import verify_extractions
    from models.schemas import ActionItem, AgentState, ExtractionOutput, Priority

    monkeypatch.setenv("VERIFIER_CONTEXT_CHARS", "1000")

    filler_early = "General intro chatter about weather and schedules. " * 200  # ~10,000 chars
    filler_late = "Unrelated closing remarks and calendar reminders. " * 200   # ~10,000 chars
    quote1 = "Bob will migrate the payment webhook handler to v2 by Wednesday."
    quote2 = "Carol will publish the API changelog documentation by Friday."
    transcript = f"{filler_early}{quote1} {filler_late[:3000]} {quote2} {filler_late}"

    state = AgentState(
        transcript=transcript,
        extraction=ExtractionOutput(
            action_items=[
                ActionItem(description="Migrate the payment webhook handler to v2", owner="Bob", due_date="Wednesday", priority=Priority.high),
                ActionItem(description="Publish the API changelog documentation", owner="WrongOwner", due_date="Friday", priority=Priority.medium),
            ],
            decisions=[],
            participants=["Bob", "Carol"],
        ),
    )

    llm_prompts = []

    def fake_verifier_llm(client, system_prompt, user_content, model):
        llm_prompts.append(user_content)
        return json.dumps({
            "action_items_verification": [
                {
                    "index": 0,
                    "supported": True,
                    "owner_supported": True,
                    "due_date_supported": True,
                    "quote": quote1,
                    "reasoning": "Task, owner Bob, and due Wednesday all match.",
                },
                {
                    "index": 1,
                    "supported": True,
                    "owner_supported": False,
                    "due_date_supported": True,
                    "quote": quote2,
                    "reasoning": "Transcript names Carol, not WrongOwner.",
                },
            ],
            "decisions_verification": [],
        })

    with patch("agents.verifier._call_verifier_llm", side_effect=fake_verifier_llm):
        result = verify_extractions(state)

    # All matched items batched into 1 single call (not full 23k transcript)
    assert len(llm_prompts) == 1
    assert len(llm_prompts[0]) < 8000
    assert "owner, and due_date" in llm_prompts[0]

    item0, item1 = result["extraction"].action_items
    assert item0.needs_review is False
    assert item0.evidence_quote == quote1
    # Item 1 has valid quote, but owner mismatch flags needs_review=True
    assert item1.needs_review is True
    assert "owner" in item1.verification_reasoning.lower()


def test_single_line_transcript_never_returns_huge_evidence_quote():
    """Single-line transcript matches return concise sentence spans, not the entire transcript."""
    long_single_line = (
        ("Intro sentence about quarterly KPIs. " * 40)
        + "Ravi will finalize the invoice template before Monday morning. "
        + ("Another unrelated sentence about office logistics. " * 40)
    )
    grounded, score, span = check_quote_in_transcript(
        "finalize the invoice template before Monday", long_single_line, threshold=0.60
    )
    assert grounded is True
    assert len(span) < 400
    assert "invoice template" in span


def test_verifier_llm_unsupported_not_overridden_by_python_quote_match():
    """White-label and Runo regressions: when the verifier LLM says supported=False,
    Python lexical quote matching MUST NOT override it or mark it verified."""
    import json
    from unittest.mock import patch
    from agents.confidence import compute_decision_confidence

    transcript = (
        "Sometimes it happens that the counsellor does the counselling and then maybe because "
        "of the financial reason or family reason they do not say anything about the platform version "
        "so now Kinjal is your lead not your client.\n"
        "Runo is for call recording.\n"
    )

    state = AgentState(
        transcript=transcript,
        extraction=ExtractionOutput(
            action_items=[
                ActionItem(
                    description="Do not integrate Runo for call recording",
                    owner="Unassigned",
                    due_date="unspecified",
                )
            ],
            decisions=[
                Decision(
                    description="Do not offer a white-label version of the platform",
                    context="The presenter clarified that white-labeling is not provided.",
                ),
                Decision(
                    description="Do not integrate Runo for call recording",
                    context="The presenter explained that Runo is not supported.",
                ),
            ],
            participants=[],
        ),
    )

    def fake_verifier_llm(client, system_prompt, user_content, model):
        return json.dumps({
            "action_items_verification": [
                {
                    "index": 0,
                    "supported": False,
                    "task_supported": False,
                    "quote": None,
                    "reasoning": "No explicit decision to not integrate Runo.",
                }
            ],
            "decisions_verification": [
                {
                    "index": 0,
                    "supported": False,
                    "task_supported": False,
                    "quote": None,
                    "reasoning": "No explicit statement about white-label version.",
                },
                {
                    "index": 1,
                    "supported": False,
                    "task_supported": False,
                    "quote": None,
                    "reasoning": "No explicit decision to not integrate Runo.",
                },
            ],
        })

    with patch("agents.verifier._call_verifier_llm", side_effect=fake_verifier_llm):
        result = verify_extractions(state)

    ext = result["extraction"]
    act = ext.action_items[0]
    assert act.needs_review is True
    assert act.evidence_quote is None
    assert act.confidence < 0.70
    assert "No explicit decision to not integrate Runo" in act.verification_reasoning

    wl_dec, runo_dec = ext.decisions
    assert wl_dec.needs_review is True
    assert wl_dec.evidence_quote is None
    assert wl_dec.confidence < 0.70
    assert "white-label" in wl_dec.verification_reasoning.lower()

    assert runo_dec.needs_review is True
    assert runo_dec.evidence_quote is None
    assert runo_dec.confidence < 0.70
    assert "runo" in runo_dec.verification_reasoning.lower()

    # Confidence scorer must NOT give 0.89 to LLM-rejected decisions
    wl_score, _ = compute_decision_confidence(wl_dec, transcript=transcript)
    runo_score, _ = compute_decision_confidence(runo_dec, transcript=transcript)
    assert wl_score < 0.70
    assert runo_score < 0.70

    summary = result["verification_summary"]
    assert summary["verified_action_items"] == 0
    assert summary["flagged_action_items"] == 1
    assert summary["verified_decisions"] == 0
    assert summary["flagged_decisions"] == 2


def test_find_relevant_excerpts_by_keyword_overlap_selects_top_windows():
    """Keyword overlap selects only matching windows and skips unrelated filler."""
    from agents.verifier import find_relevant_excerpts_by_keyword_overlap

    filler = "General intro chatter about team lunches and coffee schedules. " * 60
    target = "We discussed Runo call recording compatibility with SIM cards."
    transcript = f"{filler}\n{target}\n{filler}"

    windows = find_relevant_excerpts_by_keyword_overlap(
        "Do not integrate Runo for call recording",
        transcript,
        window_chars=600,
        stride_chars=300,
        top_k=2,
    )
    assert 1 <= len(windows) <= 2
    assert any(target in transcript[s:e] for s, e in windows)

    # Zero-overlap query returns no windows
    no_hits = find_relevant_excerpts_by_keyword_overlap(
        "Deploy Kubernetes helm charts",
        transcript,
        window_chars=600,
        stride_chars=300,
        top_k=2,
    )
    assert no_hits == []


