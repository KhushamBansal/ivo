import json
import logging
import time

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Protocol


ALL_MEMORY_JOB_TYPES = (
    "summary_generation",
    "cognee_ingest",
    "memory_session_merge",
)


@dataclass(frozen=True)
class JobHandlerResult:
    success: bool
    result: Dict[str, Any]
    retryable: bool = True


class MemoryJobHandler(Protocol):
    job_type: str

    def handle(self, job: Mapping[str, Any], payload: Mapping[str, Any]) -> JobHandlerResult:
        ...


@dataclass(frozen=True)
class NoOpMemoryJobHandler:
    job_type: str

    def handle(self, job: Mapping[str, Any], payload: Mapping[str, Any]) -> JobHandlerResult:
        if not isinstance(payload, Mapping):
            return JobHandlerResult(
                success=False,
                result={
                    "handler": "noop",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "3B",
                    "message": "Payload must be a JSON object",
                },
            )
        if "schema_version" not in payload:
            return JobHandlerResult(
                success=False,
                result={
                    "handler": "noop",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "3B",
                    "message": "Payload is missing schema_version",
                },
            )

        return JobHandlerResult(
            success=True,
            result={
                "handler": "noop",
                "job_type": self.job_type,
                "processed": False,
                "phase": "3B",
                "message": "Infrastructure-only handler; real behavior is implemented in later phases",
            },
        )



def _resolve_secondary_route(payload: Mapping[str, Any]):
    from src.harness.llm_router import resolve_secondary_from_job_payload

    return resolve_secondary_from_job_payload(payload)



@dataclass(frozen=True)
class SummaryGenerationJobHandler:
    job_type: str = "summary_generation"

    def handle(self, job: Mapping[str, Any], payload: Mapping[str, Any]) -> JobHandlerResult:
        if not isinstance(payload, Mapping):
            return JobHandlerResult(
                success=False,
                retryable=False,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Payload must be a JSON object",
                },
            )
        if "schema_version" not in payload:
            return JobHandlerResult(
                success=False,
                retryable=False,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Payload is missing schema_version",
                },
            )

        summary_payload = payload.get("summary_generation")
        if not isinstance(summary_payload, Mapping):
            return JobHandlerResult(
                success=False,
                retryable=False,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Payload is missing summary_generation object",
                },
            )

        selected_turn_ids = summary_payload.get("selected_turn_ids")
        if not isinstance(selected_turn_ids, list) or not selected_turn_ids:
            return JobHandlerResult(
                success=False,
                retryable=False,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "summary_generation.selected_turn_ids must be a non-empty list",
                },
            )
        selected_turn_ids = [str(turn_id) for turn_id in selected_turn_ids]

        from src.memory.summary_blocks import SummaryBlockRepository

        repository = SummaryBlockRepository()
        existing = repository.get_by_source_job_id(str(job.get("id") or ""))
        if existing is not None:
            return JobHandlerResult(
                success=True,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Summary block already exists for job",
                    "summary_block_id": existing.id,
                    "covered_turn_count": len(existing.covered_message_ids),
                },
            )

        route = _resolve_secondary_route(payload)
        if not getattr(route, "available", False) or getattr(route, "llm", None) is None:
            return JobHandlerResult(
                success=False,
                retryable=True,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Secondary LLM unavailable",
                },
            )

        session_id = str(payload.get("session_id") or job.get("session_id") or "default_session")
        turns = repository.list_raw_turns_by_ids(session_id=session_id, turn_ids=selected_turn_ids)
        if [turn.id for turn in turns] != selected_turn_ids:
            return JobHandlerResult(
                success=False,
                retryable=False,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Selected raw turns were not found",
                },
            )

        turn_text = "\n".join(f"{turn.sender}: {turn.content}" for turn in turns)
        prompt = (
            "Summarize these conversation turns concisely. Preserve user preferences, "
            "decisions, open tasks, constraints, and important context. Return only the summary.\n\n"
            f"{turn_text}"
        )
        try:
            response = route.llm.invoke(prompt)
            summary_text = str(getattr(response, "content", response)).strip()
        except Exception as exc:
            return JobHandlerResult(
                success=False,
                retryable=True,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Summary LLM invocation failed",
                    "error_type": type(exc).__name__,
                },
            )

        if not summary_text:
            return JobHandlerResult(
                success=False,
                retryable=True,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Summary LLM returned empty output",
                },
            )

        from src.memory.token_budget import count_message_tokens
        from langchain_core.messages import AIMessage

        selector = route.selector
        summary_tokens = count_message_tokens(
            [AIMessage(content=summary_text)],
            provider=selector.provider,
            model_name=selector.model_name,
        )
        original_tokens = sum(int(turn.token_count or 0) for turn in turns)
        try:
            block = repository.append_summary_block(
                session_id=session_id,
                summary=summary_text,
                covered_message_ids=selected_turn_ids,
                start_message_id=summary_payload.get("start_message_id"),
                end_message_id=summary_payload.get("end_message_id"),
                source_job_id=str(job.get("id") or ""),
                token_count=summary_tokens,
                original_token_count=original_tokens,
                model_provider=selector.provider,
                model_name=selector.model_name,
            )
        except Exception as exc:
            return JobHandlerResult(
                success=False,
                retryable=True,
                result={
                    "handler": "summary_generation",
                    "job_type": self.job_type,
                    "processed": False,
                    "phase": "5B",
                    "message": "Failed to append summary block",
                    "error_type": type(exc).__name__,
                },
            )

        return JobHandlerResult(
            success=True,
            result={
                "handler": "summary_generation",
                "job_type": self.job_type,
                "processed": True,
                "phase": "5B",
                "message": "Summary block appended",
                "summary_block_id": block.id,
                "covered_turn_count": len(block.covered_message_ids),
                "summary_token_count": block.token_count,
                "original_token_count": block.original_token_count,
            },
        )


def _cognee_failure(job_type: str, message: str, *, retryable: bool) -> JobHandlerResult:
    return JobHandlerResult(
        success=False,
        retryable=retryable,
        result={"handler": job_type, "job_type": job_type, "processed": False, "message": message},
    )


def _utcnow() -> datetime:
    """Current UTC time (naive, matching SQLite timestamps). Patched in tests."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("T", " ").replace("Z", "").split(".")[0])
    except ValueError:
        return None


def _session_ids(payload: Mapping[str, Any]) -> Optional[tuple[str, str]]:
    from src.memory.config import load_memory_config

    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        return None
    user_id = str(payload.get("user_id") or load_memory_config().cognee.user_id)
    return user_id, session_id


@dataclass(frozen=True)
class CogneeIngestJobHandler:
    """Writes explicit knowledge (API facts/procedures, legacy backfill) straight into the main graph."""

    job_type: str = "cognee_ingest"

    def handle(self, job: Mapping[str, Any], payload: Mapping[str, Any]) -> JobHandlerResult:
        from src.memory.cognee_memory import CogneeUnavailableError, get_cognee_memory

        documents = payload.get("documents")
        if not isinstance(documents, list) or not all(isinstance(item, str) for item in documents) or not documents:
            return _cognee_failure(self.job_type, "Payload must include a non-empty list of document strings", retryable=False)
        try:
            get_cognee_memory().remember_permanent(documents, user_id=payload.get("user_id"))
        except CogneeUnavailableError as exc:
            # Retrying cannot install or enable cognee; fail fast so the job is visible in dead letters.
            return _cognee_failure(self.job_type, str(exc), retryable=False)
        except Exception as exc:
            return _cognee_failure(self.job_type, f"cognee remember failed: {type(exc).__name__}", retryable=True)
        return JobHandlerResult(
            success=True,
            result={"handler": self.job_type, "job_type": self.job_type, "processed": True, "documents_added": len(documents)},
        )


def _session_last_turn(session_id: str) -> Optional[datetime]:
    from src.db import get_connection

    conn = get_connection()
    try:
        value = conn.execute("SELECT MAX(created_at) FROM raw_turns WHERE session_id = ?", (session_id,)).fetchone()[0]
    finally:
        conn.close()
    return _parse_ts(value)


@dataclass(frozen=True)
class MemorySessionMergeJobHandler:
    """Consolidates an idle (or explicitly saved) chat session into long-term memory.

    New raw_turns since the session's watermark are filtered, distilled into the
    session's complete fact list by the secondary LLM, and written to cognee in a
    single call (create, then update in place). See src/memory/consolidation.py.
    """

    job_type: str = "memory_session_merge"

    def handle(self, job: Mapping[str, Any], payload: Mapping[str, Any]) -> JobHandlerResult:
        from src.memory.cognee_memory import CogneeUnavailableError, CogneeWriteError, get_cognee_memory
        from src.memory.consolidation import (
            GRAPH_EXTRACTION_PROMPT,
            FactsParseError,
            SessionConsolidationRepository,
            distill_session_facts,
            filter_transcript,
            render_facts_document,
            session_document_id,
            take_within_budget,
        )
        from src.memory.events import log_memory_event
        from src.memory.jobs import SQLiteMemoryJobQueue, build_memory_session_merge_job_spec

        ids = _session_ids(payload)
        if ids is None:
            return _cognee_failure(self.job_type, "Payload must include session_id", retryable=False)
        user_id, session_id = ids
        memory = get_cognee_memory()
        base = {"handler": self.job_type, "job_type": self.job_type, "processed": True}
        models = payload.get("models") if isinstance(payload.get("models"), Mapping) else None

        if not payload.get("force"):
            timeout = timedelta(minutes=memory.config.session_idle_timeout_minutes)
            last_turn = _session_last_turn(session_id)
            if last_turn is not None and _utcnow() - last_turn < timeout:
                # The conversation resumed; push consolidation to the end of the new quiet period.
                rescheduled = SQLiteMemoryJobQueue().enqueue_spec(
                    build_memory_session_merge_job_spec(
                        user_id=user_id, session_id=session_id, run_at=last_turn + timeout, models=models
                    )
                )
                return JobHandlerResult(success=True, result={**base, "deferred": True, "next_merge_job_id": rescheduled.job_id})

        repository = SessionConsolidationRepository()
        state = repository.get(user_id, session_id)
        pending = repository.new_turns(session_id, state.last_turn_rowid)
        if not pending:
            # Duplicate idle event, or nothing new was said since the last consolidation.
            return JobHandlerResult(success=True, result={**base, "skipped": "nothing_to_merge"})

        batch = take_within_budget(pending)
        more_pending = len(batch) < len(pending)
        watermark = batch[-1].rowid
        new_turns = filter_transcript(batch)
        result = {**base, "turns_processed": len(batch), "more_pending": more_pending}

        def advance(**extra: Any) -> JobHandlerResult:
            state.last_turn_rowid = watermark
            repository.save(state)
            if more_pending:
                SQLiteMemoryJobQueue().enqueue_spec(
                    build_memory_session_merge_job_spec(
                        user_id=user_id,
                        session_id=session_id,
                        run_at=_utcnow(),
                        force=True,
                        models=models,
                        after_turn_rowid=watermark,
                    )
                )
            return JobHandlerResult(success=True, result={**result, **extra})

        if not any(turn.sender == "user" for turn in new_turns):
            return advance(skipped="no_user_turns")

        # The secondary LLM distills facts: the chat's selection when the payload carries one, else the default.
        route = _resolve_secondary_route(payload)
        if not getattr(route, "available", False) or getattr(route, "llm", None) is None:
            return _cognee_failure(self.job_type, "Secondary LLM unavailable for consolidation", retryable=True)

        started = time.monotonic()
        context = filter_transcript(repository.context_turns(session_id, state.last_turn_rowid))
        known = repository.known_facts(user_id, session_id)
        try:
            facts = distill_session_facts(route.llm, state.facts, context, new_turns, known)
        except FactsParseError as exc:
            log_memory_event("memory.consolidate", level=logging.WARNING, user_id=user_id, session_id=session_id, success=False, error_category="FactsParseError")
            return _cognee_failure(self.job_type, f"distillation returned invalid output: {exc}", retryable=True)
        except Exception as exc:
            log_memory_event("memory.consolidate", level=logging.WARNING, user_id=user_id, session_id=session_id, success=False, error_category=type(exc).__name__)
            return _cognee_failure(self.job_type, f"distillation failed: {type(exc).__name__}", retryable=True)

        if not facts:
            # Nothing durable here. An existing document is left as is: an empty list is far
            # more likely a weak distillation than the user retracting every earlier fact.
            log_memory_event("memory.consolidate", user_id=user_id, session_id=session_id, success=True, outcome="no_facts")
            return advance(outcome="no_facts", facts=len(state.facts))
        if facts == state.facts:
            log_memory_event("memory.consolidate", user_id=user_id, session_id=session_id, success=True, outcome="unchanged", facts=len(facts))
            return advance(outcome="unchanged", facts=len(facts))

        data_id = state.cognee_data_id or session_document_id(memory.dataset_for(user_id), user_id, session_id)
        try:
            dataset_id = memory.write_session_document(
                render_facts_document(facts),
                user_id=user_id,
                data_id=data_id,
                dataset_id=state.cognee_dataset_id,
                custom_prompt=GRAPH_EXTRACTION_PROMPT,
            )
        except CogneeUnavailableError as exc:
            log_memory_event("memory.consolidate", user_id=user_id, session_id=session_id, success=False, error_category="CogneeUnavailableError")
            return _cognee_failure(self.job_type, str(exc), retryable=False)
        except Exception as exc:
            log_memory_event(
                "memory.consolidate",
                level=logging.WARNING,
                user_id=user_id,
                session_id=session_id,
                success=False,
                error_category=type(exc).__name__,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            reason = "cognee write did not complete" if isinstance(exc, CogneeWriteError) else f"cognee write failed: {type(exc).__name__}"
            return _cognee_failure(self.job_type, reason, retryable=True)

        outcome = "updated" if state.cognee_dataset_id else "created"
        state.facts = facts
        state.cognee_data_id = data_id
        state.cognee_dataset_id = dataset_id or state.cognee_dataset_id
        log_memory_event(
            "memory.consolidate",
            user_id=user_id,
            session_id=session_id,
            success=True,
            outcome=outcome,
            facts=len(facts),
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return advance(merged=True, outcome=outcome, facts=len(facts))


def build_default_handler_registry() -> Dict[str, MemoryJobHandler]:
    return {
        "summary_generation": SummaryGenerationJobHandler(),
        "cognee_ingest": CogneeIngestJobHandler(),
        "memory_session_merge": MemorySessionMergeJobHandler(),
    }
