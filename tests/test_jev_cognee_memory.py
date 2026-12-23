"""Jev retrieval gate + cognee recall, Jev tool review, and their failure handling.

Session consolidation (storage) is covered in test_session_consolidation.py.
"""

import sqlite3

import pytest
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage

from src.db import init_db
from src.harness.graph import build_agent_graph, node_memory_router, node_tools
from src.memory.cognee_memory import RETRIEVED_MEMORY_HEADER, get_cognee_memory


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    db_file = tmp_path / "jev_cognee.db"
    monkeypatch.setattr("src.db.DB_PATH", db_file)
    init_db(db_file)
    return db_file


def _rows(db_path, sql, params=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _route(text, session_id="s1", messages=None):
    return node_memory_router({"messages": messages or [HumanMessage(content=text)], "session_id": session_id})


def _conversation(messages):
    """Messages as the graph will hold them, minus LangGraph's replace-all marker."""
    return [m for m in messages if not isinstance(m, RemoveMessage)]


def _memory_blocks(messages):
    return [m for m in messages if isinstance(m, SystemMessage) and str(m.content).startswith(RETRIEVED_MEMORY_HEADER)]


# --- Retrieval ---------------------------------------------------------------


def test_should_retrieve_false_never_queries_cognee(temp_db, fake_cognee, fake_jev):
    fake_jev.memory = {"should_retrieve": False}

    result = _route("What is the capital of France?")

    assert fake_cognee.search_calls == []
    assert result["retrieval_triggered"] is False
    assert result["memory_retrieval_decision"]["should_retrieve"] is False


def test_should_retrieve_true_queries_main_graph_and_injects_memory(temp_db, fake_cognee, fake_jev):
    get_cognee_memory().remember_permanent(["The user's usual email provider is Fastmail."])
    fake_jev.memory = {"should_retrieve": True}

    result = _route("What email provider do I normally use?")

    call = fake_cognee.search_calls[-1]
    assert call["datasets"] == ["ivo_memory"] and call["query_type"] == "SUMMARIES"
    [block] = _memory_blocks(result["messages"])
    assert "Fastmail" in block.content
    assert "not the current conversation" in block.content
    assert result["retrieved_memories"] == [{"kind": "long_term", "content": "The user's usual email provider is Fastmail.", "source": "cognee"}]


def test_no_relevant_memory_leaves_the_query_untouched(temp_db, fake_cognee, fake_jev):
    fake_jev.memory = {"should_retrieve": True}

    result = _route("What email provider do I normally use?")

    assert result["retrieval_triggered"] is False
    assert [m.content for m in _conversation(result["messages"])] == ["What email provider do I normally use?"]


def test_recalled_memory_already_in_context_is_not_injected_again(temp_db, fake_cognee, fake_jev):
    get_cognee_memory().remember_permanent(["The user's usual email provider is Fastmail."])
    fake_jev.memory = {"should_retrieve": True}
    messages = [
        AIMessage(content="Earlier: The user's usual email provider is Fastmail."),
        HumanMessage(content="Which email provider do I use?"),
    ]

    result = _route("", messages=messages)

    assert result["retrieval_triggered"] is False


def test_unconsolidated_conversations_are_never_searched(temp_db, fake_cognee, fake_jev):
    # A fact said in chat lives only in raw_turns until the session is consolidated.
    conn = sqlite3.connect(temp_db)
    conn.execute("INSERT INTO raw_turns (id, session_id, sender, content, tokens) VALUES ('t1', 's1', 'user', 'My manager is Priya.', 1)")
    conn.commit()
    conn.close()
    fake_jev.memory = {"should_retrieve": True}

    result = _route("Who is my manager Priya?")

    assert result["retrieval_triggered"] is False


def test_trivial_messages_skip_jev_entirely(temp_db, fake_cognee, fake_jev):
    for text in ["hello", "thanks", "17 * 23"]:
        assert _route(text)["memory_retrieval_decision"]["source"] == "rule"
    assert fake_jev.calls == []


def test_jev_only_gates_retrieval():
    import src.memory.jev as jev
    from src.memory.jev import RETRIEVAL_DECISION_PROMPT

    assert "When unsure, answer true" in RETRIEVAL_DECISION_PROMPT
    assert '"What is the capital of France?" -> {"should_retrieve": false}' in RETRIEVAL_DECISION_PROMPT
    assert '"Any ideas for the weekend?" -> {"should_retrieve": true}' in RETRIEVAL_DECISION_PROMPT
    assert "should_store" not in RETRIEVAL_DECISION_PROMPT
    assert not hasattr(jev.JevClient, "decide_storage") and not hasattr(jev, "STORAGE_DECISION_PROMPT")


def test_approval_resume_does_not_call_jev_again(temp_db, fake_cognee, fake_jev):
    result = node_memory_router({"messages": [HumanMessage(content="Book it")], "session_id": "s1", "approval_status": "APPROVED"})

    assert fake_jev.calls == []
    assert result["memory_retrieval_decision"] is None


def test_disabled_flags_skip_jev_and_cognee(temp_db, fake_cognee, fake_jev, monkeypatch):
    from dataclasses import replace

    memory = get_cognee_memory()
    monkeypatch.setattr(memory, "config", replace(memory.config, storage_enabled=False, retrieval_enabled=False))

    result = _route("What email provider do I normally use?")

    assert fake_jev.calls == [] and fake_cognee.search_calls == []
    assert result["retrieval_triggered"] is False


def test_retrieval_flag_off_skips_the_retrieval_call(temp_db, fake_cognee, fake_jev, monkeypatch):
    from dataclasses import replace

    memory = get_cognee_memory()
    monkeypatch.setattr(memory, "config", replace(memory.config, retrieval_enabled=False))

    result = _route("What email provider do I normally use?")

    assert result["memory_retrieval_decision"] is None
    assert fake_jev.calls == [] and fake_cognee.search_calls == []


# --- Context management stays in charge ---------------------------------------


def test_short_term_context_runs_before_the_memory_router():
    graph = build_agent_graph().get_graph()
    edges = {(edge.source, edge.target) for edge in graph.edges}

    assert ("ingest", "manage_memory") in edges
    assert ("manage_memory", "memory_router") in edges
    assert ("memory_router", "agent") in edges


def test_memory_router_never_drops_conversation_messages(temp_db, fake_cognee, fake_jev):
    get_cognee_memory().remember_permanent(["The user's usual email provider is Fastmail."])
    fake_jev.memory = {"should_retrieve": True}
    history = [
        SystemMessage(content="[Conversation Summary] Earlier we planned a trip."),
        HumanMessage(content="Plan the trip."),
        AIMessage(content="Here is a plan."),
        HumanMessage(content="Email it with my usual email provider."),
    ]

    result = _route("", messages=list(history))

    conversation = _conversation(result["messages"])
    assert conversation[: len(history)] == history
    assert len(conversation) == len(history) + 1


# --- Tool calling --------------------------------------------------------------


def _tool_state(name, args, user_text):
    return {
        "messages": [HumanMessage(content=user_text), AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "call-1"}])],
        "session_id": "tools-session",
        "approval_status": None,
        "loop_count": 1,
    }


def _task_count(db_path):
    return _rows(db_path, "SELECT COUNT(*) AS n FROM tasks")[0]["n"]


def test_jev_escalates_unexpected_medium_risk_call_to_hitl(temp_db, fake_jev):
    fake_jev.tool = {"requires_approval": True, "reason": "user did not ask for a task"}

    result = node_tools(_tool_state("create_task", {"title": "Wire money"}, "What's the weather?"))

    assert result["approval_status"] == "PENDING"
    assert result["pending_approval_id"]
    assert _task_count(temp_db) == 0
    assert "waiting for human approval" in result["messages"][0].content
    [request] = _rows(temp_db, "SELECT * FROM approval_requests")
    assert request["tool_name"] == "create_task" and "Jev review" in request["reason"]


def test_jev_approval_lets_medium_risk_call_run_normally(temp_db, fake_jev):
    fake_jev.tool = {"requires_approval": False, "reason": ""}

    result = node_tools(_tool_state("create_task", {"title": "Buy milk"}, "Add a task to buy milk"))

    assert result.get("approval_status") is None
    assert _task_count(temp_db) == 1
    assert [call["kind"] for call in fake_jev.calls] == ["tool"]


def test_jev_cannot_bypass_hitl_for_high_risk_tools(temp_db, fake_jev):
    fake_jev.tool = {"requires_approval": False, "reason": "looks fine"}

    result = node_tools(_tool_state("schedule_job", {"cron_or_timestamp": "2026-10-05 09:00", "task_payload": "ping"}, "Schedule a ping"))

    assert result["approval_status"] == "PENDING"
    # High-risk calls are decided by policy alone; Jev is not even consulted.
    assert fake_jev.calls == []


def test_low_risk_reads_are_not_sent_to_jev(temp_db, fake_jev):
    node_tools(_tool_state("list_tasks", {}, "What are my tasks?"))

    assert fake_jev.calls == []


def test_jev_failure_keeps_existing_policy_outcome(temp_db, fake_jev):
    fake_jev.fail = True

    result = node_tools(_tool_state("create_task", {"title": "Buy milk"}, "Add a task to buy milk"))

    assert result.get("approval_status") is None
    assert _task_count(temp_db) == 1


def test_escalated_call_runs_after_human_approval(temp_db, fake_jev, monkeypatch):
    from src.harness.graph import resume_graph_after_approval

    fake_jev.tool = {"requires_approval": True, "reason": "double-check"}
    paused = node_tools(_tool_state("create_task", {"title": "Renew passport"}, "Remind me about my passport"))

    resumed = resume_graph_after_approval(paused["pending_approval_id"], "APPROVED")

    assert resumed["status"] == "APPROVED"
    assert _task_count(temp_db) == 1


# --- Failure handling ------------------------------------------------------------


def test_jev_failure_falls_back_to_retrieval(temp_db, fake_cognee, fake_jev):
    fake_jev.fail = True

    retrieval = _route("What email provider do I normally use?")["memory_retrieval_decision"]

    assert retrieval["source"] == "fallback" and retrieval["error_category"] == "TimeoutError"
    assert retrieval["should_retrieve"] is True


@pytest.mark.parametrize("raw", ["not json", '{"should_retrieve": "yes"}', "[true, false]"])
def test_malformed_jev_output_is_rejected_safely(temp_db, fake_cognee, fake_jev, raw):
    fake_jev.raw = raw

    retrieval = _route("What email provider do I normally use?")["memory_retrieval_decision"]

    assert retrieval["source"] == "fallback" and retrieval["should_retrieve"] is True


def test_cognee_retrieval_failure_does_not_break_the_turn(temp_db, fake_cognee, fake_jev, monkeypatch):
    async def explode(**kwargs):
        raise RuntimeError("vector store offline")

    monkeypatch.setattr(fake_cognee, "search", explode)
    fake_jev.memory = {"should_retrieve": True}

    result = _route("What email provider do I normally use?")

    assert result["retrieval_triggered"] is False
    assert [m.content for m in _conversation(result["messages"])] == ["What email provider do I normally use?"]
