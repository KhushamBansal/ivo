"""Session consolidation: raw_turns -> filtered transcript -> distilled facts -> one cognee document."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from src.db import init_db
from src.harness.graph import node_consolidate
from src.memory.consolidation import (
    GRAPH_EXTRACTION_PROMPT,
    SESSION_FACTS_PROMPT,
    FactsParseError,
    TranscriptTurn,
    filter_transcript,
    parse_facts,
    session_document_id,
    take_within_budget,
)
from src.memory.worker import process_one_memory_job

# Jobs are enqueued with SQLite's real datetime('now') and the worker only claims jobs
# whose available_at <= its clock, so the test clock runs a day ahead of real time.
NOW = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
IDLE = timedelta(minutes=31)


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / "consolidation.db"
    monkeypatch.setattr("src.db.DB_PATH", db_file)
    init_db(db_file)
    return db_file


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Drives both the worker handlers' and the post-turn scheduler's notion of now."""
    import src.memory.jobs as jobs

    state = {"now": NOW}
    real_utc_naive = jobs._utc_naive
    monkeypatch.setattr("src.memory.job_handlers._utcnow", lambda: state["now"])
    monkeypatch.setattr(jobs, "_utc_naive", lambda value=None: real_utc_naive(value) if value is not None else state["now"])
    return state


def _rows(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _turn(db_path, session_id, sender, content, at=None):
    at = at or NOW
    conn = sqlite3.connect(db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM raw_turns").fetchone()[0]
        conn.execute(
            "INSERT INTO raw_turns (id, session_id, sender, content, tokens, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (f"t{count}", session_id, sender, content, at.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    finally:
        conn.close()


def _chat(db_path, session_id, user, assistant, at=None):
    """A finished turn: logged to raw_turns, then node_consolidate schedules consolidation."""
    _turn(db_path, session_id, "user", user, at)
    _turn(db_path, session_id, "assistant", assistant, at)
    return node_consolidate(
        {
            "messages": [HumanMessage(content=user), AIMessage(content=assistant)],
            "session_id": session_id,
            "approval_status": "NONE",
            "provider": "openai",
            "secondary_provider": "openai",
            "secondary_model_name": "gpt-4o-mini",
        }
    )


def _work(db_path, clock, steps=10):
    results = []
    for _ in range(steps):
        result = process_one_memory_job("test-worker", db_path=db_path, now=clock["now"])
        if result.job_id is None:
            break
        results.append(result)
    return results


def _merge_results(db_path):
    return [json.loads(row["result_json"] or "{}") for row in _rows(db_path, "SELECT result_json FROM memory_jobs WHERE job_type = 'memory_session_merge' AND status = 'SUCCEEDED' ORDER BY completed_at, rowid")]


def _state(db_path, session_id="s1"):
    [row] = _rows(db_path, "SELECT * FROM memory_session_consolidations WHERE session_id = ?", (session_id,))
    return {**row, "facts": json.loads(row["facts_json"])}


# --- Scheduling -----------------------------------------------------------------


def test_finished_turn_only_schedules_consolidation_for_idle_time(temp_db, fake_cognee, fake_jev, fake_distiller):
    result = _chat(temp_db, "s1", "My manager is Priya.", "Noted.")

    [job] = _rows(temp_db, "SELECT * FROM memory_jobs")
    payload = json.loads(job["payload_json"])
    assert job["job_type"] == "memory_session_merge" and job["status"] == "QUEUED"
    assert result["memory_job_ids"] == [job["id"]]
    assert payload["models"] == {"secondary_provider": "openai", "secondary_model_name": "gpt-4o-mini"}
    assert "force" in payload and payload["force"] is False
    # No model runs on the chat path: no Jev storage call, no distillation, no cognee write.
    assert fake_jev.calls == [] and fake_distiller.prompts == [] and fake_cognee.remember_calls == []


def test_paused_turns_and_disabled_storage_schedule_nothing(temp_db, fake_cognee, monkeypatch):
    from dataclasses import replace

    from src.memory.cognee_memory import get_cognee_memory

    paused = node_consolidate({"messages": [HumanMessage(content="Send it")], "session_id": "s1", "approval_status": "PENDING"})
    assert paused["memory_job_ids"] == []

    memory = get_cognee_memory()
    monkeypatch.setattr(memory, "config", replace(memory.config, storage_enabled=False))
    assert _chat(temp_db, "s1", "My manager is Priya.", "Noted.")["memory_job_ids"] == []
    assert _rows(temp_db, "SELECT * FROM memory_jobs") == []


# --- Consolidation ----------------------------------------------------------------


def test_idle_session_is_consolidated_into_one_cognee_document(temp_db, fake_cognee, fake_distiller, clock):
    _chat(temp_db, "s1", "My name is Khusham.", "Nice to meet you!")
    _chat(temp_db, "s1", "Suggest a pizza place.", "Try Jamie's Pizzeria at Elante Mall or PizzaExpress!")
    fake_distiller.facts = ["The user's name is Khusham."]

    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    assert len(fake_distiller.prompts) == 1
    [call] = fake_cognee.remember_calls
    assert call == {"dataset_name": "ivo_memory", "self_improvement": False, "custom_prompt": GRAPH_EXTRACTION_PROMPT}
    data_id = session_document_id("ivo_memory", "default_user", "s1")
    assert fake_cognee.documents["ivo_memory"] == {data_id: "Durable facts about the user:\n- The user's name is Khusham."}
    # Only distilled facts reach cognee: no transcript, no assistant suggestions.
    stored = json.dumps(fake_cognee.graph)
    assert "Jamie" not in stored and "Assistant" not in stored and "User:" not in stored
    state = _state(temp_db)
    assert state["facts"] == ["The user's name is Khusham."] and state["cognee_data_id"] == data_id
    assert state["cognee_dataset_id"] == fake_cognee.dataset_id_for("ivo_memory")
    assert state["last_turn_rowid"] == 4
    assert _merge_results(temp_db)[-1]["outcome"] == "created"


def test_distiller_sees_the_filtered_transcript_and_the_extraction_rules(temp_db, fake_cognee, fake_distiller, clock):
    _turn(temp_db, "s1", "user", "My friend a colleague lives in Chandigarh.")
    _turn(temp_db, "s1", "assistant", "[Gemini/gemini-3.5-flash Primary LLM (Offline)]: Processed request -> 'x'\n\nModel call failed: 429")
    _turn(temp_db, "s1", "assistant", "[HUMAN APPROVAL REQUIRED - HIGH RISK TASK]\nTool Requested: email_send")
    _turn(temp_db, "s1", "assistant", "Sure! " + "x" * 2000)
    _chat(temp_db, "s1", "We study at Thapar.", "Great!")

    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    [prompt] = fake_distiller.prompts
    assert "User: My friend a colleague lives in Chandigarh." in prompt
    assert "Primary LLM (Offline)" not in prompt and "HUMAN APPROVAL REQUIRED" not in prompt
    assert "Assistant: Sure! " + "x" * 100 in prompt and "x" * 1000 not in prompt
    assert "assistant's suggestions" in SESSION_FACTS_PROMPT and "Never record" in SESSION_FACTS_PROMPT


def test_active_conversation_defers_consolidation(temp_db, fake_cognee, fake_distiller, clock):
    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    _turn(temp_db, "s1", "user", "Also, I like tea.", at=NOW + timedelta(minutes=20))

    clock["now"] = NOW + IDLE
    _work(temp_db, clock)
    assert fake_distiller.prompts == [] and fake_cognee.remember_calls == []
    deferred = [r for r in _merge_results(temp_db) if r.get("deferred")]
    assert deferred

    clock["now"] = NOW + timedelta(minutes=51)
    _work(temp_db, clock)
    assert len(fake_distiller.prompts) == 1
    assert _state(temp_db)["facts"] == ["My manager is Priya.", "Also, I like tea."]


def test_duplicate_idle_events_consolidate_once(temp_db, fake_cognee, fake_distiller, clock):
    from src.memory.jobs import SQLiteMemoryJobQueue, build_memory_session_merge_job_spec

    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    _chat(temp_db, "s1", "I like tea.", "Noted.")  # same quiet period: collapses into one job
    assert len(_rows(temp_db, "SELECT * FROM memory_jobs")) == 1
    SQLiteMemoryJobQueue().enqueue_spec(  # a later, separate idle event for the same session
        build_memory_session_merge_job_spec(user_id="default_user", session_id="s1", run_at=NOW + timedelta(minutes=30, seconds=5))
    )

    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    assert len(fake_distiller.prompts) == 1 and len(fake_cognee.remember_calls) == 1
    assert _merge_results(temp_db)[-1]["skipped"] == "nothing_to_merge"


def test_later_turns_update_the_same_document_in_place(temp_db, fake_cognee, fake_distiller, clock):
    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    later = NOW + timedelta(hours=2)
    _chat(temp_db, "s1", "I moved to Pune.", "Noted.", at=later)
    clock["now"] = later + IDLE
    _work(temp_db, clock)

    data_id = session_document_id("ivo_memory", "default_user", "s1")
    assert len(fake_cognee.remember_calls) == 1
    assert fake_cognee.update_calls == [
        {"data_id": data_id, "dataset_id": fake_cognee.dataset_id_for("ivo_memory"), "custom_prompt": GRAPH_EXTRACTION_PROMPT}
    ]
    assert list(fake_cognee.documents["ivo_memory"]) == [data_id]
    assert fake_cognee.documents["ivo_memory"][data_id].endswith("- My manager is Priya.\n- I moved to Pune.")
    # The second pass sees the recorded facts, earlier turns as context, and only the new turns as transcript.
    second = fake_distiller.prompts[1]
    assert second.startswith('Recorded facts: ["My manager is Priya."]')
    assert "Earlier turns (already processed, context only):\nUser: My manager is Priya." in second
    assert second.rsplit("Transcript:\n", 1)[1] == "User: I moved to Pune.\nAssistant: Noted."
    assert _merge_results(temp_db)[-1]["outcome"] == "updated"


def test_unchanged_or_empty_facts_skip_the_cognee_call(temp_db, fake_cognee, fake_distiller, clock):
    fake_distiller.facts = []
    _chat(temp_db, "s1", "What is the capital of France?", "Paris.")
    clock["now"] = NOW + IDLE
    _work(temp_db, clock)
    assert fake_cognee.remember_calls == [] and _merge_results(temp_db)[-1]["outcome"] == "no_facts"
    assert _state(temp_db)["last_turn_rowid"] == 2

    fake_distiller.facts = ["The user likes tea."]
    later = NOW + timedelta(hours=1)
    _chat(temp_db, "s1", "I like tea.", "Noted.", at=later)
    clock["now"] = later + IDLE
    _work(temp_db, clock)
    later2 = NOW + timedelta(hours=2)
    _chat(temp_db, "s1", "Thanks!", "You're welcome.", at=later2)
    clock["now"] = later2 + IDLE
    _work(temp_db, clock)

    assert len(fake_cognee.remember_calls) == 1 and fake_cognee.update_calls == []
    assert _merge_results(temp_db)[-1]["outcome"] == "unchanged"


def test_assistant_only_turns_skip_the_model(temp_db, fake_cognee, fake_distiller, clock):
    _turn(temp_db, "s1", "assistant", "Reminder: your meeting starts soon.")
    from src.memory.jobs import SQLiteMemoryJobQueue, build_memory_session_merge_job_spec

    SQLiteMemoryJobQueue().enqueue_spec(build_memory_session_merge_job_spec(user_id="default_user", session_id="s1", run_at=NOW, force=True))
    _work(temp_db, clock)

    assert fake_distiller.prompts == [] and _merge_results(temp_db)[-1]["skipped"] == "no_user_turns"
    assert _state(temp_db)["last_turn_rowid"] == 1


def test_large_backlog_is_consolidated_in_ordered_batches(temp_db, fake_cognee, fake_distiller, clock, monkeypatch):
    monkeypatch.setattr("src.memory.consolidation.MAX_TRANSCRIPT_CHARS", 60)
    for index in range(4):
        _chat(temp_db, "s1", f"Fact number {index} about me.", "Noted.")

    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    assert len(fake_distiller.prompts) > 1
    assert _state(temp_db)["facts"] == [f"Fact number {index} about me." for index in range(4)]
    assert _state(temp_db)["last_turn_rowid"] == 8
    assert len(fake_cognee.remember_calls) == 1  # first batch creates; later batches update in place
    assert len(fake_cognee.documents["ivo_memory"]) == 1


def test_sessions_are_consolidated_independently(temp_db, fake_cognee, fake_distiller, clock):
    _chat(temp_db, "alpha", "Alpha project uses Rust.", "Noted.")
    _chat(temp_db, "beta", "Beta project uses Go.", "Noted.")
    _turn(temp_db, "beta", "user", "Still talking.", at=NOW + timedelta(minutes=25))

    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    assert list(fake_cognee.documents["ivo_memory"]) == [session_document_id("ivo_memory", "default_user", "alpha")]
    assert _rows(temp_db, "SELECT session_id FROM memory_session_consolidations") == [{"session_id": "alpha"}]


def test_document_ids_are_scoped_by_dataset_user_and_session():
    ids = {
        session_document_id("ivo_memory", "default_user", "s1"),
        session_document_id("ivo_memory", "default_user", "s2"),
        session_document_id("ivo_memory", "other", "s1"),
        session_document_id("other_dataset", "default_user", "s1"),
    }
    assert len(ids) == 4
    assert session_document_id("ivo_memory", "default_user", "s1") == session_document_id("ivo_memory", "default_user", "s1")


# --- Failures ------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["fail", "raw"])
def test_distillation_failure_retries_without_advancing(temp_db, fake_cognee, fake_distiller, clock, failure):
    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    if failure == "fail":
        fake_distiller.fail = True
    else:
        fake_distiller.raw = "Sure! Here are the facts: Priya."

    clock["now"] = NOW + IDLE
    [step] = _work(temp_db, clock, steps=1)
    assert step.status == "RETRYING"
    assert _rows(temp_db, "SELECT * FROM memory_session_consolidations") == []

    fake_distiller.fail, fake_distiller.raw = False, None
    clock["now"] = NOW + timedelta(hours=1)
    _work(temp_db, clock)
    assert _state(temp_db)["facts"] == ["My manager is Priya."]


def test_cognee_write_failure_retries_without_advancing(temp_db, fake_cognee, fake_distiller, clock):
    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    fake_cognee.remember_result = fake_cognee.RememberResult(dataset_id=None, status="errored", error="graph write failed")

    clock["now"] = NOW + IDLE
    [step] = _work(temp_db, clock, steps=1)
    assert step.status == "RETRYING"
    assert _rows(temp_db, "SELECT * FROM memory_session_consolidations") == []

    fake_cognee.remember_result = None
    clock["now"] = NOW + timedelta(hours=1)
    _work(temp_db, clock)
    assert any("Priya" in text for text in fake_cognee.graph["ivo_memory"])


def test_secondary_llm_unavailable_retries(temp_db, fake_cognee, clock, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr("src.memory.job_handlers._resolve_secondary_route", lambda payload: SimpleNamespace(available=False, llm=None))
    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")

    clock["now"] = NOW + IDLE
    [step] = _work(temp_db, clock, steps=1)

    assert step.status == "RETRYING" and fake_cognee.remember_calls == []


# --- API ------------------------------------------------------------------------------


def test_save_to_memory_consolidates_now_and_reports_without_payload(temp_db, fake_cognee, fake_distiller, clock):
    from fastapi.testclient import TestClient

    from src.api.server import app

    client = TestClient(app)
    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    queued = client.post("/api/memory/sessions/s1/merge").json()
    clock["now"] = NOW + timedelta(minutes=1)
    _work(temp_db, clock)

    job = client.get(f"/api/memory/observability/jobs/{queued['job_id']}").json()
    assert queued["status"] == "queued"
    assert job["status"] == "SUCCEEDED" and job["result"]["merged"] is True and job["result"]["facts"] == 1
    assert "payload" not in job and "Priya" not in json.dumps(job)

    nothing = client.post("/api/memory/sessions/empty-session/merge").json()
    clock["now"] = NOW + timedelta(minutes=2)
    _work(temp_db, clock)
    empty = client.get(f"/api/memory/observability/jobs/{nothing['job_id']}").json()
    assert empty["status"] == "SUCCEEDED" and empty["result"]["skipped"] == "nothing_to_merge"


def test_renaming_a_chat_keeps_its_consolidation_state(temp_db, fake_cognee, fake_distiller, clock):
    from fastapi.testclient import TestClient

    from src.api.server import app

    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    TestClient(app).put("/api/history/s1", json={"new_session_id": "Work chat"})
    state = _state(temp_db, "Work chat")

    assert state["last_turn_rowid"] == 2 and state["cognee_data_id"] == session_document_id("ivo_memory", "default_user", "s1")


def test_observability_reports_consolidated_sessions(temp_db, fake_cognee, fake_distiller, clock):
    from src.memory.observability import get_long_term_memory_observability

    _chat(temp_db, "s1", "My manager is Priya.", "Noted.")
    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    pipeline = get_long_term_memory_observability()["pipeline"]
    assert pipeline["consolidated_sessions"]["count"] == 1
    assert "memory_session_write" not in pipeline


# --- Units ------------------------------------------------------------------------------


def test_parse_facts_validates_and_deduplicates():
    assert parse_facts('```json\n{"facts": ["The user likes tea.", "the user likes tea.", "  "]}\n```') == ["The user likes tea."]
    for raw in ["no json", '{"facts": "tea"}', '{"facts": [1, 2]}', '{"other": []}']:
        with pytest.raises(FactsParseError):
            parse_facts(raw)


def test_filter_and_budget_helpers():
    turns = [
        TranscriptTurn(1, "user", "  "),
        TranscriptTurn(2, "assistant", "[OpenAI/gpt Primary LLM (Offline)]: Processed request"),
        TranscriptTurn(3, "user", "I like tea."),
    ]
    assert [turn.rowid for turn in filter_transcript(turns)] == [3]
    big = [TranscriptTurn(index, "user", "x" * 50) for index in range(5)]
    assert len(take_within_budget(big, max_chars=100)) == 1
    assert len(take_within_budget(big[:1], max_chars=1)) == 1  # always makes progress


def test_graph_extraction_prompt_targets_durable_user_facts_with_stable_names():
    for phrase in ["durable information about the user", "suggestion/assumption", "exactly as written", "edges"]:
        assert phrase in GRAPH_EXTRACTION_PROMPT


def test_known_facts_from_other_chats_are_context_and_never_stored_again(temp_db, fake_cognee, fake_distiller, clock):
    _chat(temp_db, "s1", "My name is Khusham.", "Nice to meet you!")
    clock["now"] = NOW + IDLE
    _work(temp_db, clock)

    # A later chat where the assistant repeats a remembered fact; the distiller echoes it back.
    later = NOW + timedelta(hours=1)
    _chat(temp_db, "s2", "I work at a bookstore.", "Nice! And since you told me before: your name is Khusham.", at=later)
    fake_distiller.facts = ["My name is Khusham.", "Khusham works at a bookstore."]
    clock["now"] = later + IDLE
    _work(temp_db, clock)

    prompt = fake_distiller.prompts[-1]
    assert 'Already known from the user\'s other conversations (context only, never repeat): ["My name is Khusham."]' in prompt
    assert _state(temp_db, "s2")["facts"] == ["Khusham works at a bookstore."]
    assert "never a source" in SESSION_FACTS_PROMPT and "Refer to the user by name" in SESSION_FACTS_PROMPT


def test_known_facts_exclude_the_session_itself_and_respect_the_budget(temp_db, fake_cognee, fake_distiller, clock, monkeypatch):
    from src.memory.consolidation import SessionConsolidationRepository, SessionConsolidationState

    repo = SessionConsolidationRepository()
    repo.save(SessionConsolidationState("default_user", "a", facts=["Fact A1.", "Shared fact."]))
    repo.save(SessionConsolidationState("default_user", "b", facts=["shared fact.", "Fact B1."]))
    repo.save(SessionConsolidationState("other_user", "c", facts=["Other user's fact."]))

    known = repo.known_facts("default_user", exclude_session_id="b")
    assert known == ["Fact A1.", "Shared fact."]
    monkeypatch.setattr("src.memory.consolidation.MAX_KNOWN_FACTS", 1)
    assert len(repo.known_facts("default_user", exclude_session_id="none")) == 1
