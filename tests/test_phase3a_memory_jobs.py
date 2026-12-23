import json
from datetime import datetime

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from src.db import init_db
from src.memory.job_repository import MemoryJobRepository
from src.memory.jobs import (
    MEMORY_JOB_STATUS_QUEUED,
    MemoryJobSpec,
    build_post_turn_memory_job_specs,
    canonical_json,
    make_memory_job_id,
    sha256_hex,
)


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / "phase3a_jobs.db"
    monkeypatch.setattr("src.db.DB_PATH", db_file)
    init_db(db_file)
    return db_file



@pytest.fixture(autouse=True)
def _cognee_enabled(fake_cognee):
    return fake_cognee


FIXED_NOW = datetime(2026, 10, 7, 12, 0, 0)


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch):
    import src.memory.jobs as jobs

    real = jobs._utc_naive
    monkeypatch.setattr(jobs, "_utc_naive", lambda value=None: real(value) if value is not None else FIXED_NOW)


def _state(user_text="Remember that I prefer concise plans.", assistant_text="Got it.", approval_status="NONE"):
    return {
        "messages": [HumanMessage(content=user_text), AIMessage(content=assistant_text)],
        "session_id": "phase3a-session",
        "provider": "openai",
        "model_name": "gpt-4o-mini",
        "secondary_provider": "anthropic",
        "secondary_model_name": "claude-3-5-haiku",
        "approval_status": approval_status,
    }


def test_canonical_json_is_deterministic_and_decodable():
    left = {"b": 2, "a": {"d": 4, "c": 3}}
    right = {"a": {"c": 3, "d": 4}, "b": 2}

    encoded = canonical_json(left)

    assert encoded == canonical_json(right)
    assert json.loads(encoded) == right


def test_job_id_and_idempotency_key_follow_the_due_time():
    spec_one = build_post_turn_memory_job_specs(_state())[0]
    spec_two = build_post_turn_memory_job_specs(_state(user_text="Something else"))[0]

    # Turns in the same quiet period collapse into one consolidation job.
    assert spec_one.idempotency_key == spec_two.idempotency_key
    assert spec_one.job_id == spec_two.job_id
    assert spec_one.idempotency_key.startswith("memq:v1:memory_session_merge:")
    assert spec_one.job_id.startswith("memjob_memory_session_merge_")
    assert spec_one.available_at == "2026-10-07 12:30:00"


def test_post_turn_schedules_consolidation_with_the_chats_models():
    [spec] = build_post_turn_memory_job_specs(_state(user_text="I prefer tea."))

    assert spec.job_type == "memory_session_merge"
    payload = spec.payload
    assert payload["schema_version"] == 1
    assert payload["session_id"] == "phase3a-session"
    assert payload["user_id"] == "default_user"
    assert payload["force"] is False
    assert payload["models"] == {"secondary_provider": "anthropic", "secondary_model_name": "claude-3-5-haiku"}
    # No transcript or memory text travels in the job; consolidation reads raw_turns.
    assert "text" not in payload and "I prefer tea" not in json.dumps(payload)


def test_failed_replies_and_rejected_turns_still_schedule_consolidation():
    offline = _state(
        user_text="My name is Khusham.",
        assistant_text="[Gemini/gemini-3.8-flash Primary LLM (Offline)]: Processed request -> 'x'\n\nModel call failed: 429",
    )

    # The user's own statement may hold facts; the consolidation job filters the failed reply.
    assert len(build_post_turn_memory_job_specs(offline)) == 1
    assert len(build_post_turn_memory_job_specs(_state(approval_status="REJECTED"))) == 1


def test_paused_turns_and_turns_without_user_text_schedule_nothing():
    assert build_post_turn_memory_job_specs(_state(approval_status="PENDING")) == []
    assert build_post_turn_memory_job_specs({**_state(), "messages": [AIMessage(content="Hi")]}) == []


def test_repository_enqueue_inserts_queued_job(temp_db):
    spec = build_post_turn_memory_job_specs(_state())[0]
    repo = MemoryJobRepository(db_path=temp_db)

    result = repo.enqueue(spec, max_attempts=5)
    row = repo.get_by_idempotency_key(spec.idempotency_key)

    assert result.inserted is True
    assert result.job_id == spec.job_id
    assert row is not None
    assert row["status"] == MEMORY_JOB_STATUS_QUEUED
    assert row["attempt_count"] == 0
    assert row["max_attempts"] == 5
    assert row["job_type"] == "memory_session_merge"
    assert json.loads(row["payload_json"]) == spec.payload


def test_duplicate_idempotency_key_does_not_duplicate_rows(temp_db):
    spec = build_post_turn_memory_job_specs(_state())[0]
    repo = MemoryJobRepository(db_path=temp_db)

    first = repo.enqueue(spec)
    second = repo.enqueue(spec)

    assert first.inserted is True
    assert second.inserted is False
    assert second.job_id == first.job_id
    assert repo.count_by_session("phase3a-session") == 1


def test_repository_rejects_non_json_payload_before_insert(temp_db):
    repo = MemoryJobRepository(db_path=temp_db)
    bad_payload = {"session_id": "phase3a-session", "bad": object()}
    idempotency_key = "memq:v1:cognee_ingest:test:bad"
    spec = MemoryJobSpec(
        job_type="cognee_ingest",
        payload=bad_payload,
        idempotency_key=idempotency_key,
        job_id=make_memory_job_id("cognee_ingest", idempotency_key),
        session_id="phase3a-session",
    )

    with pytest.raises(TypeError):
        repo.enqueue(spec)

    assert repo.count_by_session("phase3a-session") == 0


def test_sha256_helper_returns_hex_digest():
    digest = sha256_hex("phase3a")

    assert len(digest) == 64
    int(digest, 16)


