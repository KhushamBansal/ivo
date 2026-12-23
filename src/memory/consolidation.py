"""Session consolidation: raw transcript -> durable user facts -> one cognee document.

When a conversation goes idle (or the user presses "save to memory"), the
``memory_session_merge`` job:

1. reads the session's new ``raw_turns`` since the last consolidation
   (the watermark), plus a few earlier turns as context;
2. filters them deterministically: failed/offline replies and HITL pause
   notices are dropped, long assistant replies are truncated;
3. asks the secondary LLM once to distill the session's complete list of
   durable facts about the user (previous facts + the new turns);
4. writes those facts to cognee in a single call: ``remember()`` creates the
   session's document the first time, ``update()`` replaces it in place after
   that, so a session never leaves duplicate documents behind.

Only distilled facts reach cognee, so chunks, summaries (used by retrieval), and
graph entities never contain assistant suggestions or raw transcript text. The
custom graph prompt below adds a second guard and keeps entity names stable,
since cognee merges entities only on exact (normalized) names.
"""

import json
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

# Context and size limits for one consolidation pass.
CONTEXT_TURNS = 6
MAX_KNOWN_FACTS = 60
MAX_KNOWN_FACT_CHARS = 4000
MAX_TRANSCRIPT_CHARS = 12000
MAX_ASSISTANT_CHARS = 600
MAX_FACTS = 40
MAX_FACT_CHARS = 300

_HITL_PAUSE_PREFIX = "[HUMAN APPROVAL REQUIRED"
# The fallback reply src.harness.graph._offline_ai_message produces when the primary
# LLM call fails ("[Gemini/<model> Primary LLM (Offline)]: ..."). Never memory.
OFFLINE_REPLY_MARKER = "Primary LLM (Offline)]:"

SESSION_FACTS_PROMPT = """You maintain a personal assistant's long-term memory about one user.
You receive the facts already recorded from this conversation (may be empty), what is already known about
the user from their OTHER conversations (context only), and the newest part of this conversation's transcript.
Return the COMPLETE, updated list of durable facts for THIS conversation.
Reply with JSON only: {"facts": ["...", "..."]}

Keep only durable information about the user that will matter in future conversations:
- biographical details (name, studies, work, where they live), relationships (friends, family, colleagues
  and facts about them that the user stated), stable preferences and habits, persistent goals and
  long-running projects, standing instructions for the assistant, and lasting outcomes of actions the
  assistant confirmed it completed (an event booked, an email sent, a task created).

Never record:
- small talk, greetings, thanks, one-off questions, temporary context ("I'm hungry right now");
- general knowledge or facts about the world that are not about the user;
- the assistant's suggestions, recommendations, options, opinions, or assumptions. Facts come only from what
  the USER said in this transcript. The assistant's lines only tell you whether an action the user asked for
  succeeded. The assistant often repeats things it remembers about the user ("Since you study at Thapar...");
  that is never a source. If a detail appears only in an assistant line, leave it out;
- anything already known from the user's other conversations, unless the user states a change to it here
  (then record the new fact);
- anything the user asked about but did not state as true about themselves.

Writing rules:
- One short, self-contained third-person sentence per fact. Refer to the user by name when the name is known
  (from this conversation or from what is already known); otherwise write "The user".
- Use full proper names and the same spelling every time. Give organizations their full name without a
  location suffix, and state locations as separate facts ("Thapar Institute of Engineering and Technology
  is in Patiala.").
- Keep earlier facts unless the transcript corrects or supersedes them; then replace them. Merge duplicates.
- Return {"facts": []} when nothing durable is known.

Example
Recorded facts: ["The user's name is Asha."]
Transcript:
User: My friend Ravi lives in Pune. Suggest a cafe for us?
Assistant: Try Cafe Mocha on FC Road, Ravi will love it!
User: I prefer quiet places.
Output: {"facts": ["The user's name is Asha.", "Asha's friend Ravi lives in Pune.", "Asha prefers quiet places."]}"""

GRAPH_EXTRACTION_PROMPT = """You build a personal knowledge graph about one user of an assistant from a list of facts.
Extract only durable information about the user: biographical details, relationships, preferences,
persistent goals and projects, and lasting outcomes. Ignore anything that is casual conversation, temporary
context, general knowledge, or a suggestion/assumption rather than a fact about the user.

Return JSON with both a "nodes" array and an "edges" array.

Nodes:
- One node per distinct entity: people, places, organizations, fields of study, interests, events.
- "id" and "name": the entity's full proper name exactly as written in the facts, with no trailing
  punctuation and no added qualifiers. Reuse the identical string for every mention of the same entity.
- The user is a node named with the user's name when the facts give one; otherwise "User".
- "type": a basic type such as Person, Location, Organization, Field, Interest, Event, Date.
- "description": one short sentence from the facts. Add no outside knowledge.

Edges:
- "source_node_id" and "target_node_id" must exactly match node ids.
- "relationship_name": short snake_case verb phrase, e.g. friend_of, lives_in, studies_at, studies,
  located_in, works_at, likes, prefers, has_appointment.
- "description": one sentence stating the fact with both endpoint names.
- Every relationship the facts state between two entities must be an edge."""

_DOCUMENT_HEADER = "Durable facts about the user:"


@dataclass(frozen=True)
class TranscriptTurn:
    rowid: int
    sender: str
    content: str


@dataclass
class SessionConsolidationState:
    user_id: str
    session_id: str
    facts: List[str] = field(default_factory=list)
    last_turn_rowid: int = 0
    cognee_data_id: Optional[str] = None
    cognee_dataset_id: Optional[str] = None


# -- transcript --------------------------------------------------------------


def is_offline_reply(text: Optional[str]) -> bool:
    first_line = (text or "").strip().split("\n", 1)[0]
    return first_line.startswith("[") and OFFLINE_REPLY_MARKER in first_line


def is_hitl_pause(text: Optional[str]) -> bool:
    return (text or "").strip().startswith(_HITL_PAUSE_PREFIX)


def filter_transcript(turns: Sequence[TranscriptTurn]) -> List[TranscriptTurn]:
    """Drop turns that can never carry user facts; shorten long assistant replies."""
    kept: List[TranscriptTurn] = []
    for turn in turns:
        content = (turn.content or "").strip()
        if not content:
            continue
        if turn.sender == "assistant":
            if is_offline_reply(content) or is_hitl_pause(content):
                continue
            if len(content) > MAX_ASSISTANT_CHARS:
                content = content[:MAX_ASSISTANT_CHARS].rstrip() + " [...]"
        kept.append(TranscriptTurn(rowid=turn.rowid, sender=turn.sender, content=content))
    return kept


def take_within_budget(turns: Sequence[TranscriptTurn], max_chars: Optional[int] = None) -> List[TranscriptTurn]:
    """Oldest-first turns that fit the budget (always at least one), so a backlog is processed in order."""
    max_chars = MAX_TRANSCRIPT_CHARS if max_chars is None else max_chars
    taken: List[TranscriptTurn] = []
    used = 0
    for turn in turns:
        cost = len(turn.content) + 16
        if taken and used + cost > max_chars:
            break
        taken.append(turn)
        used += cost
    return taken


def render_transcript(turns: Sequence[TranscriptTurn]) -> str:
    return "\n".join(f"{'User' if turn.sender == 'user' else 'Assistant'}: {turn.content}" for turn in turns)


def build_distillation_input(
    previous_facts: Sequence[str],
    context_turns: Sequence[TranscriptTurn],
    new_turns: Sequence[TranscriptTurn],
    known_facts: Sequence[str] = (),
) -> str:
    parts = [f"Recorded facts: {json.dumps(list(previous_facts), ensure_ascii=False)}"]
    if known_facts:
        parts.append(
            "Already known from the user's other conversations (context only, never repeat): "
            + json.dumps(list(known_facts), ensure_ascii=False)
        )
    if context_turns:
        parts.append("Earlier turns (already processed, context only):\n" + render_transcript(context_turns))
    parts.append("Transcript:\n" + render_transcript(new_turns))
    return "\n\n".join(parts)


# -- distillation ------------------------------------------------------------


class FactsParseError(ValueError):
    """The distillation model did not return a valid {"facts": [...]} object."""


def parse_facts(raw: str) -> List[str]:
    from src.memory.jev import JevError, _extract_json_object

    try:
        payload = _extract_json_object(raw)
    except JevError as exc:
        raise FactsParseError(str(exc)) from exc
    facts = payload.get("facts")
    if not isinstance(facts, list) or not all(isinstance(item, str) for item in facts):
        raise FactsParseError('expected {"facts": [<string>, ...]}')
    cleaned: List[str] = []
    seen = set()
    for item in facts:
        text = " ".join(item.split())[:MAX_FACT_CHARS].strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            cleaned.append(text)
    return cleaned[:MAX_FACTS]


def distill_session_facts(llm: Any, previous_facts: Sequence[str], context_turns, new_turns, known_facts: Sequence[str] = ()) -> List[str]:
    """One LLM call: the session's complete, updated fact list. Raises on model or parse failure.

    Facts identical to ones already known from other conversations are dropped, so
    memories the assistant repeats back are never stored a second time.
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    from src.harness.message_text import message_text

    response = llm.invoke(
        [
            SystemMessage(content=SESSION_FACTS_PROMPT),
            HumanMessage(content=build_distillation_input(previous_facts, context_turns, new_turns, known_facts)),
        ]
    )
    facts = parse_facts(message_text(response) if not isinstance(response, str) else response)
    known = {_fact_key(fact) for fact in known_facts}
    return [fact for fact in facts if _fact_key(fact) not in known]


def _fact_key(fact: str) -> str:
    return " ".join(str(fact).lower().replace(".", " ").split())


def render_facts_document(facts: Sequence[str]) -> str:
    return _DOCUMENT_HEADER + "\n" + "\n".join(f"- {fact}" for fact in facts)


def session_document_id(dataset_name: str, user_id: str, session_id: str) -> str:
    """Deterministic cognee data_id for a session's facts document."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ivo-memory:{dataset_name}:{user_id}:{session_id}"))


# -- state -------------------------------------------------------------------


class SessionConsolidationRepository:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path

    def _conn(self):
        from src.db import get_connection

        return get_connection(self.db_path)

    def get(self, user_id: str, session_id: str) -> SessionConsolidationState:
        conn = self._conn()
        try:
            row = conn.execute(
                """
                SELECT facts_json, last_turn_rowid, cognee_data_id, cognee_dataset_id
                FROM memory_session_consolidations WHERE user_id = ? AND session_id = ?
                """,
                (user_id, session_id),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return SessionConsolidationState(user_id=user_id, session_id=session_id)
        try:
            facts = [str(item) for item in json.loads(row["facts_json"] or "[]")]
        except (TypeError, ValueError):
            facts = []
        return SessionConsolidationState(
            user_id=user_id,
            session_id=session_id,
            facts=facts,
            last_turn_rowid=int(row["last_turn_rowid"] or 0),
            cognee_data_id=row["cognee_data_id"],
            cognee_dataset_id=row["cognee_dataset_id"],
        )

    def save(self, state: SessionConsolidationState) -> None:
        conn = self._conn()
        try:
            conn.execute(
                """
                INSERT INTO memory_session_consolidations (
                    user_id, session_id, facts_json, last_turn_rowid, cognee_data_id, cognee_dataset_id,
                    consolidated_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'), datetime('now'))
                ON CONFLICT(user_id, session_id) DO UPDATE SET
                    facts_json = excluded.facts_json,
                    last_turn_rowid = excluded.last_turn_rowid,
                    cognee_data_id = excluded.cognee_data_id,
                    cognee_dataset_id = excluded.cognee_dataset_id,
                    consolidated_at = excluded.consolidated_at,
                    updated_at = excluded.updated_at
                """,
                (
                    state.user_id,
                    state.session_id,
                    json.dumps(state.facts, ensure_ascii=False),
                    state.last_turn_rowid,
                    state.cognee_data_id,
                    state.cognee_dataset_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def known_facts(self, user_id: str, exclude_session_id: str) -> List[str]:
        """Facts from the user's other consolidated sessions, most recent first, within a size budget."""
        conn = self._conn()
        try:
            rows = conn.execute(
                """
                SELECT facts_json FROM memory_session_consolidations
                WHERE user_id = ? AND session_id != ? ORDER BY consolidated_at DESC, updated_at DESC
                """,
                (user_id, exclude_session_id),
            ).fetchall()
        finally:
            conn.close()
        known: List[str] = []
        seen = set()
        used = 0
        for row in rows:
            try:
                facts = json.loads(row["facts_json"] or "[]")
            except (TypeError, ValueError):
                continue
            for fact in facts:
                text = str(fact).strip()
                key = text.lower()
                if not text or key in seen:
                    continue
                if len(known) >= MAX_KNOWN_FACTS or used + len(text) > MAX_KNOWN_FACT_CHARS:
                    return known
                seen.add(key)
                known.append(text)
                used += len(text)
        return known

    def new_turns(self, session_id: str, after_rowid: int) -> List[TranscriptTurn]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT rowid, sender, content FROM raw_turns WHERE session_id = ? AND rowid > ? ORDER BY rowid",
                (session_id, after_rowid),
            ).fetchall()
        finally:
            conn.close()
        return [TranscriptTurn(rowid=int(row["rowid"]), sender=str(row["sender"]), content=str(row["content"] or "")) for row in rows]

    def context_turns(self, session_id: str, up_to_rowid: int, limit: int = CONTEXT_TURNS) -> List[TranscriptTurn]:
        if up_to_rowid <= 0:
            return []
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT rowid, sender, content FROM raw_turns WHERE session_id = ? AND rowid <= ? ORDER BY rowid DESC LIMIT ?",
                (session_id, up_to_rowid, limit),
            ).fetchall()
        finally:
            conn.close()
        return [TranscriptTurn(rowid=int(row["rowid"]), sender=str(row["sender"]), content=str(row["content"] or "")) for row in reversed(rows)]
