import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from langchain_core.messages import HumanMessage

from src.harness.state import AgentState
from src.memory.config import QueueConfig, load_memory_config
from src.memory.types import MemoryJobType


PHASE_5B_SUMMARY_PAYLOAD_SCHEMA_VERSION = 1
COGNEE_PAYLOAD_SCHEMA_VERSION = 1
MEMORY_JOB_STATUS_QUEUED = "QUEUED"
MEMORY_JOB_STATUS_RUNNING = "RUNNING"
MEMORY_JOB_STATUS_RETRYING = "RETRYING"
MEMORY_JOB_STATUS_SUCCEEDED = "SUCCEEDED"
MEMORY_JOB_STATUS_FAILED = "FAILED"
MEMORY_JOB_STATUS_DEAD_LETTERED = "DEAD_LETTERED"
MEMORY_JOB_STATUS_CANCELLED = "CANCELLED"
SUMMARY_GENERATION_SOURCE = "graph.short_term_budget"
SESSION_MERGE_SOURCE = "memory.session_idle"
PHASE_5B_CREATED_BY = "phase_5b_summary_enqueue"
COGNEE_CREATED_BY = "cognee_memory_enqueue"

_SUMMARY_JOB_TYPE: MemoryJobType = "summary_generation"
_COGNEE_INGEST_JOB_TYPE: MemoryJobType = "cognee_ingest"
_SESSION_MERGE_JOB_TYPE: MemoryJobType = "memory_session_merge"


@dataclass(frozen=True)
class MemoryJobSpec:
    job_type: MemoryJobType
    payload: Dict[str, Any]
    idempotency_key: str
    job_id: str
    session_id: Optional[str] = None
    priority: int = 100
    available_at: Optional[str] = None


@dataclass(frozen=True)
class EnqueueResult:
    job_id: str
    idempotency_key: str
    inserted: bool
    status: str


def canonical_json(value: Mapping[str, Any]) -> str:
    """Return deterministic compact JSON for hashing and persistence."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _short_hash(value: str, length: int = 16) -> str:
    return sha256_hex(value)[:length]


def make_memory_job_id(job_type: str, idempotency_key: str) -> str:
    return f"memjob_{job_type}_{_short_hash(idempotency_key, 16)}"


def make_summary_generation_idempotency_key(
    session_id: str,
    selected_turn_ids: Sequence[str],
    secondary_provider: str,
    secondary_model_name: str,
    payload_schema_version: int = PHASE_5B_SUMMARY_PAYLOAD_SCHEMA_VERSION,
) -> str:
    canonical_input = {
        "schema_version": payload_schema_version,
        "job_type": _SUMMARY_JOB_TYPE,
        "session_id": session_id,
        "selected_turn_ids": [str(turn_id) for turn_id in selected_turn_ids],
        "secondary_provider": str(secondary_provider or "openai"),
        "secondary_model_name": str(secondary_model_name or "gpt-4o-mini"),
    }
    coverage_hash = _short_hash(canonical_json(canonical_input), 16)
    session_hash = _short_hash(session_id, 12)
    return f"memq:v1:{_SUMMARY_JOB_TYPE}:{session_hash}:{coverage_hash}"

def build_summary_generation_payload(
    *,
    session_id: str,
    selected_turn_ids: Sequence[str],
    start_message_id: Optional[str],
    end_message_id: Optional[str],
    selected_token_count: int,
    eligible_token_count: int,
    chunk_ratio: float,
    context_window: int,
    conversation_budget_tokens: int,
    summarization_trigger_tokens: int,
    historical_conversation_tokens: int,
    primary_provider: str,
    primary_model_name: str,
    secondary_provider: str,
    secondary_model_name: str,
) -> Dict[str, Any]:
    from src.harness.llm_router import normalize_provider

    selected_ids = [str(turn_id) for turn_id in selected_turn_ids]
    provider = normalize_provider(primary_provider)
    sec_provider = normalize_provider(secondary_provider)
    return {
        "schema_version": PHASE_5B_SUMMARY_PAYLOAD_SCHEMA_VERSION,
        "source": SUMMARY_GENERATION_SOURCE,
        "session_id": session_id,
        "models": {
            "primary_provider": provider,
            "primary_model_name": primary_model_name or "gpt-4o-mini",
            "secondary_provider": sec_provider,
            "secondary_model_name": secondary_model_name or "gpt-4o-mini",
        },
        "summary_generation": {
            "reason": "token_budget_exceeded",
            "chunk_ratio": float(chunk_ratio),
            "context_window": int(context_window),
            "conversation_budget_tokens": int(conversation_budget_tokens),
            "summarization_trigger_tokens": int(summarization_trigger_tokens),
            "historical_conversation_tokens": int(historical_conversation_tokens),
            "selected_turn_ids": selected_ids,
            "start_message_id": start_message_id,
            "end_message_id": end_message_id,
            "selected_token_count": int(selected_token_count),
            "eligible_token_count": int(eligible_token_count),
            "already_summarized_turn_ids_hash": sha256_hex(canonical_json(selected_ids)),
        },
        "created_by": PHASE_5B_CREATED_BY,
    }


def build_summary_generation_job_spec(
    *,
    selection: Any,
    budget: Any,
    primary_provider: str,
    primary_model_name: str,
    secondary_provider: str,
    secondary_model_name: str,
) -> MemoryJobSpec:
    payload = build_summary_generation_payload(
        session_id=selection.session_id,
        selected_turn_ids=selection.selected_turn_ids,
        start_message_id=selection.start_message_id,
        end_message_id=selection.end_message_id,
        selected_token_count=selection.selected_token_count,
        eligible_token_count=selection.eligible_token_count,
        chunk_ratio=selection.chunk_ratio,
        context_window=selection.context_window,
        conversation_budget_tokens=budget.conversation_budget_tokens,
        summarization_trigger_tokens=budget.summarization_trigger_tokens,
        historical_conversation_tokens=budget.historical_conversation_tokens,
        primary_provider=primary_provider,
        primary_model_name=primary_model_name,
        secondary_provider=secondary_provider,
        secondary_model_name=secondary_model_name,
    )
    idempotency_key = make_summary_generation_idempotency_key(
        session_id=selection.session_id,
        selected_turn_ids=selection.selected_turn_ids,
        secondary_provider=payload["models"]["secondary_provider"],
        secondary_model_name=payload["models"]["secondary_model_name"],
    )
    return MemoryJobSpec(
        job_type=_SUMMARY_JOB_TYPE,
        payload=payload,
        idempotency_key=idempotency_key,
        job_id=make_memory_job_id(_SUMMARY_JOB_TYPE, idempotency_key),
        session_id=selection.session_id,
        priority=50,
    )


def enqueue_summary_generation_job(
    *,
    selection: Any,
    budget: Any,
    primary_provider: str,
    primary_model_name: str,
    secondary_provider: str,
    secondary_model_name: str,
    queue: Optional["SQLiteMemoryJobQueue"] = None,
) -> EnqueueResult:
    spec = build_summary_generation_job_spec(
        selection=selection,
        budget=budget,
        primary_provider=primary_provider,
        primary_model_name=primary_model_name,
        secondary_provider=secondary_provider,
        secondary_model_name=secondary_model_name,
    )
    target_queue = queue if queue is not None else SQLiteMemoryJobQueue()
    return target_queue.enqueue_spec(spec)

def is_turn_eligible_for_memory_enqueue(state: AgentState) -> bool:
    """A finished turn schedules its session's consolidation.

    HITL-paused turns wait for the resumed run. Turns whose reply failed still
    count: the user's own statements in raw_turns may hold facts, and the
    consolidation job filters the failed reply itself.
    """
    if (state.get("approval_status") or "").upper() == "PENDING":
        return False
    messages = list(state.get("messages") or [])
    return any(isinstance(message, HumanMessage) and str(message.content).strip() for message in messages)


def _utc_naive(value: Optional[datetime] = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    return current


def build_memory_session_merge_job_spec(
    *,
    user_id: str,
    session_id: str,
    run_at: datetime,
    force: bool = False,
    models: Optional[Mapping[str, Any]] = None,
    after_turn_rowid: Optional[int] = None,
) -> MemoryJobSpec:
    """Queue a session consolidation (raw transcript -> facts -> main graph) due at ``run_at``.

    The idempotency key includes the due time, so repeated idle events for the
    same quiet period collapse into one job. ``models`` carries the chat's
    secondary provider/model for the distillation call. ``after_turn_rowid``
    marks a follow-up batch of a large backlog, keeping its key unique.
    """
    due = _utc_naive(run_at).replace(microsecond=0)
    payload: Dict[str, Any] = {
        "schema_version": COGNEE_PAYLOAD_SCHEMA_VERSION,
        "source": SESSION_MERGE_SOURCE,
        "user_id": user_id,
        "session_id": session_id,
        "force": bool(force),
        "created_by": COGNEE_CREATED_BY,
    }
    if models:
        payload["models"] = {key: models[key] for key in ("secondary_provider", "secondary_model_name") if models.get(key)}
    stamp = due.strftime("%Y%m%d%H%M%S") + (":force" if force else "")
    if after_turn_rowid is not None:
        stamp += f":after{int(after_turn_rowid)}"
    idempotency_key = f"memq:v1:{_SESSION_MERGE_JOB_TYPE}:{_short_hash(f'{user_id}:{session_id}', 12)}:{stamp}"
    return MemoryJobSpec(
        job_type=_SESSION_MERGE_JOB_TYPE,
        payload=payload,
        idempotency_key=idempotency_key,
        job_id=make_memory_job_id(_SESSION_MERGE_JOB_TYPE, idempotency_key),
        session_id=session_id,
        priority=200,
        available_at=due.strftime("%Y-%m-%d %H:%M:%S"),
    )


def build_cognee_ingest_job_spec(
    *,
    documents: Sequence[str],
    source: str,
    user_id: Optional[str] = None,
    priority: int = 100,
) -> MemoryJobSpec:
    """Queue explicit knowledge (API facts/procedures, legacy backfill) for the main graph."""
    normalized = [str(document or "").strip() for document in documents if str(document or "").strip()]
    if not normalized:
        raise ValueError("cognee ingest requires at least one non-empty document")
    payload: Dict[str, Any] = {
        "schema_version": COGNEE_PAYLOAD_SCHEMA_VERSION,
        "source": source,
        "user_id": user_id,
        "documents": normalized,
        "created_by": COGNEE_CREATED_BY,
    }
    digest = _short_hash(canonical_json({"job_type": _COGNEE_INGEST_JOB_TYPE, "user_id": user_id, "documents": normalized}), 16)
    idempotency_key = f"memq:v1:{_COGNEE_INGEST_JOB_TYPE}:{_short_hash(str(user_id or 'default'), 12)}:{digest}"
    return MemoryJobSpec(
        job_type=_COGNEE_INGEST_JOB_TYPE,
        payload=payload,
        idempotency_key=idempotency_key,
        job_id=make_memory_job_id(_COGNEE_INGEST_JOB_TYPE, idempotency_key),
        session_id=None,
        priority=priority,
    )


def enqueue_cognee_ingest(
    *,
    documents: Sequence[str],
    source: str,
    user_id: Optional[str] = None,
    queue: Optional["SQLiteMemoryJobQueue"] = None,
) -> EnqueueResult:
    spec = build_cognee_ingest_job_spec(documents=documents, source=source, user_id=user_id)
    target_queue = queue if queue is not None else SQLiteMemoryJobQueue()
    return target_queue.enqueue_spec(spec)


def build_post_turn_memory_job_specs(state: AgentState) -> List[MemoryJobSpec]:
    """After a finished turn, (re)schedule the session's consolidation for when it goes idle.

    No LLM runs here. Each turn pushes the due time out; the consolidation job
    itself defers again if the conversation is still active when it fires.
    """
    if not is_turn_eligible_for_memory_enqueue(state):
        return []
    from src.harness.llm_router import normalize_provider
    from src.memory.cognee_memory import get_cognee_memory

    config = get_cognee_memory().config
    if not (config.enabled and config.storage_enabled):
        return []
    secondary_provider = state.get("secondary_provider") or state.get("provider")
    models = {
        "secondary_provider": normalize_provider(secondary_provider) if secondary_provider else None,
        "secondary_model_name": state.get("secondary_model_name"),
    }
    due = _utc_naive() + timedelta(minutes=config.session_idle_timeout_minutes)
    return [
        build_memory_session_merge_job_spec(
            user_id=str(state.get("user_id") or config.user_id),
            session_id=str(state.get("session_id") or "default_session"),
            run_at=due,
            models=models,
        )
    ]

class SQLiteMemoryJobQueue:
    def __init__(self, repository: Any = None, config: Optional[QueueConfig] = None):
        if repository is None:
            from src.memory.job_repository import MemoryJobRepository

            repository = MemoryJobRepository()
        self.repository = repository
        self.config = config if config is not None else load_memory_config().queue

    def enqueue(self, job_type: MemoryJobType, payload: Dict[str, Any], idempotency_key: str) -> str:
        spec = MemoryJobSpec(
            job_type=job_type,
            payload=payload,
            idempotency_key=idempotency_key,
            job_id=make_memory_job_id(job_type, idempotency_key),
            session_id=str(payload.get("session_id")) if payload.get("session_id") else None,
        )
        return self.enqueue_spec(spec).job_id

    def enqueue_spec(self, spec: MemoryJobSpec) -> EnqueueResult:
        if not self.config.queue_persistence_enabled:
            return EnqueueResult(
                job_id=spec.job_id,
                idempotency_key=spec.idempotency_key,
                inserted=False,
                status=MEMORY_JOB_STATUS_QUEUED,
            )
        return self.repository.enqueue(spec, max_attempts=self.config.retry_limit)

    def enqueue_many(self, specs: Sequence[MemoryJobSpec]) -> List[EnqueueResult]:
        return [self.enqueue_spec(spec) for spec in specs]


def enqueue_post_turn_memory_jobs(
    state: AgentState,
    queue: Optional[SQLiteMemoryJobQueue] = None,
) -> List[EnqueueResult]:
    specs = build_post_turn_memory_job_specs(state)
    if not specs:
        return []
    target_queue = queue if queue is not None else SQLiteMemoryJobQueue()
    return target_queue.enqueue_many(specs)











