"""Unit tests for Task 4: sectioned extraction & deduplication on long transcripts."""
import json
import os
from unittest.mock import patch

os.environ.setdefault("GROQ_API_KEY", "test-groq-key")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite:///:memory:")

from agents.extraction import (
    _deduplicate_extraction,
    extract_information,
    split_transcript_into_sections,
)
from models.schemas import ActionItem, AgentState, Decision, ExtractionOutput, Priority


def test_split_transcript_into_sections_preserves_middle_and_end():
    words = [f"word{i}" for i in range(250)]
    transcript = " ".join(words)
    sections = split_transcript_into_sections(transcript, max_words=100, overlap_words=20)
    assert len(sections) == 3
    assert "word120" in sections[1]  # middle is NOT trimmed
    assert "word249" in sections[-1]  # end is preserved


def test_deduplicate_extraction_merges_overlapping_items_and_decisions():
    ext1 = ExtractionOutput(
        action_items=[
            ActionItem(description="Update API documentation", owner="TBD", due_date="TBD", priority=Priority.medium),
            ActionItem(description="Fix login redirect bug", owner="Bob", due_date="Monday", priority=Priority.high),
        ],
        decisions=[
            Decision(description="Adopt Postgres pgvector", context="Short context"),
        ],
        participants=["Bob", "Alice"],
        key_topics=["Auth", "Database"],
    )
    ext2 = ExtractionOutput(
        action_items=[
            ActionItem(description="Update API documentation", owner="Alice", due_date="Friday", priority=Priority.medium),
            ActionItem(description="Deploy monitoring dashboard", owner="Carol", due_date="Wednesday", priority=Priority.low),
        ],
        decisions=[
            Decision(description="Adopt Postgres pgvector", context="Detailed context from full discussion"),
        ],
        participants=["alice", "Carol"],
        key_topics=["database", "Observability"],
    )

    merged = _deduplicate_extraction([ext1, ext2])
    assert len(merged.action_items) == 3
    # Richer owner/due_date wins for duplicate item
    doc_item = [i for i in merged.action_items if "API documentation" in i.description][0]
    assert doc_item.owner == "Alice"
    assert doc_item.due_date == "Friday"

    assert len(merged.decisions) == 1
    assert "Detailed context" in merged.decisions[0].context
    assert merged.participants == ["Bob", "Alice", "Carol"]
    assert merged.key_topics == ["Auth", "Database", "Observability"]


def test_extract_information_long_transcript_extracts_end_items_and_dedups(monkeypatch):
    monkeypatch.setenv("EXTRACTION_MAX_WORDS", "50")
    monkeypatch.setenv("EXTRACTION_OVERLAP_WORDS", "10")

    part1 = "Alice: Let us review the roadmap. " * 12
    part2 = "Bob: I will finalize the Q4 budget by Friday. " * 12
    long_transcript = f"{part1} {part2}"

    state = AgentState(transcript=long_transcript)

    def fake_llm(client, system_prompt, transcript_chunk, model):
        if "roadmap" in transcript_chunk and "budget" not in transcript_chunk:
            return json.dumps({
                "action_items": [
                    {"description": "Share roadmap slides", "owner": "Alice", "due_date": "Tuesday", "priority": "medium"}
                ],
                "decisions": [
                    {"description": "Freeze scope for v2", "context": "Roadmap alignment"}
                ],
                "participants": ["Alice"],
                "key_topics": ["Roadmap"],
            })
        return json.dumps({
            "action_items": [
                {"description": "Share roadmap slides", "owner": "Alice", "due_date": "Tuesday", "priority": "medium"},
                {"description": "Finalize Q4 budget", "owner": "Bob", "due_date": "Friday", "priority": "high"},
            ],
            "decisions": [
                {"description": "Approve Q4 budget cap", "context": "End of meeting agreement"}
            ],
            "participants": ["Alice", "Bob"],
            "key_topics": ["Roadmap", "Budget"],
        })

    with patch("agents.extraction._call_extraction_llm", side_effect=fake_llm):
        result = extract_information(state)

    ext = result["extraction"]
    descriptions = [i.description for i in ext.action_items]
    assert "Finalize Q4 budget" in descriptions
    assert descriptions.count("Share roadmap slides") == 1
    assert len(ext.decisions) == 2


def test_extraction_system_prompt_excludes_product_features_and_demos():
    from agents.extraction import _get_system_prompt

    prompt = _get_system_prompt()
    assert "explicitly asked someone to do or agreed/committed to do" in prompt
    assert "product feature" in prompt.lower()
    assert "demo explanation is not an action item" in prompt.lower()
