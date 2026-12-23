# Memory Architecture

The assistant has two kinds of memory, and they never substitute for each other:

| | Short-term context | Long-term memory |
|---|---|---|
| What | The current conversation | Durable knowledge about the user |
| Where | Raw turns + immutable summary blocks in SQLite | One cognee knowledge graph |
| Managed by | Existing trimming and summarization (`manage_memory`) | Jev retrieval gate + session consolidation + cognee |
| Seen by the primary LLM | Always, within the context budget | Only when Jev says retrieval is needed |

Long-term memory used to be three separate stores (semantic facts, structured episodes, procedural skills) with their own extractors, dedup, consolidation, retrievers, and rankers. All of that is gone. Facts, episodes, and procedures are now just kinds of knowledge inside one cognee graph.

## Components

- **Primary agent LLM**: unchanged. Reasons, plans, selects tools, and writes every user-facing answer.
- **Jev** (`src/memory/jev.py`): a small decision/routing model behind an OpenAI-compatible endpoint. For memory it is only the **retrieval gate**; it also reviews medium-risk tool calls. It is not an agent: it never selects tools, never writes memory, and can never approve anything.
- **Session consolidation** (`src/memory/consolidation.py`, `memory_session_merge` job): turns an idle chat's raw transcript into durable facts about the user and stores them in cognee.
- **cognee** (`src/memory/cognee_memory.py`): the single long-term memory backend. No other module imports cognee.
- **Secondary LLM**: runs the background jobs: short-term summaries (`summary_generation`) and fact distillation during consolidation.

## Model Provider (`AI_PROVIDER`)

One setting picks the provider for the whole app: `AI_PROVIDER=openai` (default) or `AI_PROVIDER=gemini`. Each provider has a profile in `PROVIDER_PROFILES` (`src/harness/models.py`):

| | `openai` | `gemini` |
|---|---|---|
| Primary (chat) | `GPT-5.5` | `gemini-3.8-flash` |
| Secondary (summaries) | `gpt-4o-mini` | `gemini-3.5-flash-lite` |
| cognee graph extraction | `openai/gpt-4o-mini` | `gemini/gemini-3.5-flash-lite` |
| cognee embeddings | `openai/text-embedding-3-small` (1536) | `gemini/gemini-embedding-001` (3072) |
| Key | `OPENAI_API_KEY` | `GOOGLE_API_KEY` |

- The chat page starts on the active provider's models; per-chat choices in the model selector still win.
- `PRIMARY_PROVIDER`/`PRIMARY_MODEL` and `SECONDARY_PROVIDER`/`SECONDARY_MODEL` override the profile. A `*_MODEL` that belongs to a different provider (for example a leftover `PRIMARY_MODEL=GPT-5.5` with `AI_PROVIDER=gemini`) is ignored unless the matching `*_PROVIDER` is also set, so a model is never sent to the wrong API.
- cognee's models are applied with `cognee.config.set_llm_config` / `set_embedding_config` after import, because cognee 1.x reads the project `.env` itself and would otherwise let a stale `EMBEDDING_MODEL` win.
- Switching embedding providers makes previously stored vectors incompatible. Change `AI_PROVIDER` before storing memory, or reset long-term memory and re-import after switching.
- Gemini 3 returns chat replies as content blocks that carry encrypted thought signatures. The message object is kept intact in graph state (Gemini needs the signatures on follow-up tool calls), and `src/harness/message_text.py` extracts plain text for everything shown to the user, stored as a chat turn, or written to memory.

## Turn Flow

```text
User query
   │
ingest ─────────── log raw turn (SQLite raw_turns)
   │
manage_memory ──── existing trimming + summary blocks (short-term context)
   │
memory_router ──── Jev: {should_retrieve}   (high recall)
   │                 └─ true → cognee recall over the MAIN graph → "[Retrieved Long-Term Memory]" block
agent ──────────── primary LLM
   │
hitl_check / tools ── policy + HITL (Jev may escalate medium-risk calls, never de-escalate)
   │
consolidate ────── schedule memory_session_merge for when the chat goes idle (no model call)
```

Nothing is stored on the chat path. The full conversation is already in `raw_turns`; long-term memory is written later, from that transcript, by session consolidation.

### Jev retrieval gate

`node_memory_router` calls `JevClient.decide_retrieval(query, previous_assistant_reply)` once per user message:

```json
{"should_retrieve": true}
```

The prompt is tuned for high recall: answer true whenever long-term memory about the user could help answer, personalize, or disambiguate the reply, and true when unsure. Only messages that clearly cannot depend on the user (general knowledge, definitions, arithmetic, unrelated world facts) are false. An unneeded search costs little; a missed memory gives a wrong or generic answer.

- Greetings, acknowledgements, and bare arithmetic are answered by rule (`src/memory/retrieval_gate.py`) with no model call.
- `MEMORY_RETRIEVAL_ENABLED=false` or `COGNEE_ENABLED=false` skip the call.
- Output is validated with a strict schema (`StrictBool`); fenced JSON is accepted, anything else is rejected.
- **Fallback** when Jev is not configured, times out, errors, or returns invalid output: `should_retrieve = true` (retrieval is read-only, so failing open is safe).

The decision is kept in graph state (`memory_retrieval_decision`), separate from tool execution state.

When a turn pauses for HITL approval, its retrieval routing (`user_id`, `memory_retrieval_decision`, `retrieval_triggered`, `retrieved_memories`) is saved under `memory_state` in the approval's `checkpoints` row, with the turn's provider/model selection under `model_selection`. Approving or rejecting restores it into the resumed run: Jev and the cognee recall are not repeated, and recalled memories are re-injected into the resumed prompt. The paused run schedules no consolidation; the resumed run does.

## Storage: Session Consolidation

```text
finished turn ── node_consolidate: queue memory_session_merge due at now + SESSION_IDLE_TIMEOUT
   │               (also "Save to memory now": a forced merge, due immediately)
   … conversation continues: each turn pushes the due time out …
   │
worker ───────── memory_session_merge runs when due:
                   conversation still active?        → reschedule for last activity + timeout
                   no raw_turns after the watermark? → no-op (duplicate idle event)
                   otherwise:
                     1. read new raw_turns since the session's watermark (+ up to 6 earlier turns as context)
                     2. filter: drop failed/offline replies and HITL pause notices; truncate long assistant replies
                     3. secondary LLM, one call: previous facts + facts known from other chats (context)
                        + transcript → complete updated fact list
                     4. cognee, one call: remember() the session's facts document (first time)
                                          or update() it in place (later)
                     5. save facts, watermark, and the cognee document/dataset ids
```

**Distillation** (`SESSION_FACTS_PROMPT`). The secondary LLM returns `{"facts": [...]}`: short third-person sentences about the user only, covering biographical details, relationships, stable preferences and habits, persistent goals and projects, standing instructions, and lasting outcomes of actions the assistant confirmed it completed. It never records small talk, temporary context, general knowledge, or the assistant's suggestions, recommendations, or assumptions: facts come from what the user said, and assistant lines only show whether a requested action succeeded. Earlier facts are kept unless the transcript corrects them, duplicates are merged, and names are written the same way every time (full organization names, locations as separate facts) because cognee merges entities only on exact names. Output is validated, deduplicated, and capped at 40 facts.

**Cross-chat context.** The distiller also receives the facts already recorded from the user's other chats (most recent first, up to 60 facts / 4,000 characters), as context only. It must not repeat them, and it uses the user's name from them. This matters because the assistant often repeats recalled memories in its replies ("Since you study at Thapar..."); without the context those echoes were stored again in every chat, and chats that never mention the user's name produced a separate "User" entity. Any distilled fact identical to a known one is also dropped deterministically.

**Only distilled facts reach cognee.** cognee stores a document's raw text as chunks and summarizes each chunk with its own fixed prompt, and retrieval reads those summaries (`SUMMARIES`). Ingesting the transcript itself would put assistant suggestions into what recall returns, so the transcript never leaves SQLite: cognee's chunks, summaries, and graph all derive from the fact list. cognee's graph extraction additionally uses a custom prompt (`GRAPH_EXTRACTION_PROMPT`) that keeps only durable user information, keeps entity names stable, and requires edges.

**One document per chat, updated in place.** Each session's facts live in one cognee document with a deterministic id (`session_document_id(dataset, user, session)`). The first consolidation creates it with `cognee.remember(DataItem(data_id=...))`; later ones call `cognee.update(data_id, ...)`, which replaces the document's chunks, summary, and graph instead of adding a second copy. cognee deduplicates entities and edges by exact name across documents, so a person mentioned in several chats is one node.

**State** is kept per session in `memory_session_consolidations`: the facts so far, the `raw_turns` rowid consolidated up to (watermark), and the cognee document and dataset ids. Renaming a chat carries the row over, so its turns are not consolidated twice.

- **Idle detection** uses the session's latest `raw_turns` row, so any message keeps the session active.
- **Exactly once**: merge jobs are keyed by their due time, so duplicate idle events collapse, and a run with no new turns is a no-op. The watermark only advances after a successful write.
- **Large backlogs** are processed oldest first in ~12,000-character batches; each batch queues a follow-up until the session is caught up.
- **Nothing durable** (`{"facts": []}`) writes nothing; unchanged facts skip the cognee call.
- **Failures**: a distillation error, invalid output, unavailable secondary LLM, or a cognee write reported as `errored` is retried with the queue's backoff, then dead-lettered, without advancing the watermark. cognee disabled or missing fails fast (non-retryable).
- cognee's own session cache and automatic improve are disabled (`CACHING=false`, `IMPROVE_AUTO_ENABLED=false`): the transcript lives in SQLite.

Explicit writes skip consolidation: `POST /api/memory/fact`, `POST /api/memory/procedure`, and the legacy backfill queue `cognee_ingest` jobs that call `cognee.remember(...)` directly.

## Retrieval

When `should_retrieve` is true, `node_memory_router`:

1. Calls `CogneeMemory.recall(query)`: `cognee.search` over the user's main-graph dataset with the configured search type. The default, `SUMMARIES`, returns cognee's distilled facts (for example "Mira is the user's sister. Mira lives in Lisbon."). `CHUNKS` returns the raw stored text. `GRAPH_COMPLETION` and `RAG_COMPLETION` are called with `only_context=True`, so cognee returns context instead of its own answer, but in cognee 1.6 that context is a whole rendered prompt template, which is why it is not the default. Bounded by `MEMORY_COGNEE_RECALL_TIMEOUT_SECONDS` and `MEMORY_COGNEE_TOP_K`.
2. Drops snippets already present verbatim in the current conversation.
3. Truncates to `MEMORY_COGNEE_RETRIEVAL_TOKEN_BUDGET` (header included) and appends one clearly labelled system message:

```text
[Retrieved Long-Term Memory]
Stored knowledge about the user from past conversations (not the current conversation):
- ...
```

An empty graph, a recall error, or a timeout means no block is injected and the turn continues normally. The whole graph is never sent to the model.

## Jev In Tool Calling

Tool selection stays with the primary LLM, and the existing policy and HITL stay authoritative. Jev is consulted at exactly one point: in `node_tools`, before executing a call that policy would run **directly** and that is either medium-risk (`create_task`, `update_task`, `checkpoint`, `lock_resource`, `publish_event`) or marked confirmation-recommended (for example a sensitive web search).

```json
{"requires_approval": true, "reason": "user did not ask for a task"}
```

- `requires_approval = true` routes the call into the existing HITL pause (`_pause_for_high_risk_tool`); it runs only after a human approves.
- High-risk and approval-required calls go to HITL by policy alone; Jev is not consulted.
- Low-risk reads are not reviewed.
- Jev failure, timeout, or malformed output means no escalation, so the existing policy outcome stands.
- `TOOL_JEV_ENABLED=false` disables tool review.

## User And Session Isolation

The app is single-user and identifies conversations by `session_id`. `MEMORY_USER_ID` (default `default_user`) scopes memory:

- Each session's facts document id is derived from the dataset, user, and session, so documents can never collide.
- The default user's main graph is `MEMORY_COGNEE_DATASET`; any other user id gets `<dataset>_<user>`.
- A consolidation only reads its own session's `raw_turns` and only updates its own document.

## Durable Memory Jobs

| Job type | Handler | Purpose |
|---|---|---|
| `summary_generation` | `SummaryGenerationJobHandler` | Short-term summary blocks (secondary LLM) |
| `memory_session_merge` | `MemorySessionMergeJobHandler` | Consolidate an idle (or saved) session's raw transcript into the main graph |
| `cognee_ingest` | `CogneeIngestJobHandler` | Explicit writes (API, backfill) straight into the main graph |

The queue (`memory_jobs`, `src/memory/job_repository.py`) provides idempotency keys, delayed `available_at`, retries with backoff, dead letters, and stale-job recovery. The API starts the worker in-process (`src/memory/worker_runtime.py`); chat never runs jobs inline. When cognee is disabled or not installed, cognee jobs fail as non-retryable so the problem is visible in dead letters.

## Short-Term Summaries

Unchanged. `src/memory/token_budget.py`, `src/memory/summary_blocks.py`, and `src/memory/short_term.py` keep raw turns and immutable summary blocks inside the context budget, with summaries generated by background `summary_generation` jobs.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `AI_PROVIDER` | `openai` | `openai` or `gemini`; see Model Provider above |
| `JEV_ENDPOINT` | (empty) | OpenAI-compatible base URL, e.g. `https://generativelanguage.googleapis.com/v1beta/openai` for Gemini |
| `JEV_MODEL` | (empty) | Model name at that endpoint |
| `JEV_API_KEY` | (empty) | Bearer key, read at call time and never exposed by the API. When empty, Google's endpoint uses `GOOGLE_API_KEY` and OpenAI's uses `OPENAI_API_KEY` |
| `JEV_TIMEOUT_SECONDS` | `5` | Per-decision timeout |
| `TOOL_JEV_ENABLED` | `true` | Jev review of medium-risk tool calls |
| `COGNEE_ENABLED` | `true` | Long-term memory on/off |
| `MEMORY_STORAGE_ENABLED` | `true` | Allow session consolidation |
| `MEMORY_RETRIEVAL_ENABLED` | `true` | Allow main-graph recall |
| `SESSION_IDLE_TIMEOUT` | `30` | Minutes of inactivity before a session is consolidated |
| `MEMORY_USER_ID` | `default_user` | Memory scope (letters, digits, `_`, `-`) |
| `MEMORY_COGNEE_DATASET` | `ivo_memory` | Main graph dataset |
| `MEMORY_COGNEE_DATA_DIR` | `.agent/cognee` | cognee storage |
| `MEMORY_COGNEE_SEARCH_TYPE` | `SUMMARIES` | `SUMMARIES`, `CHUNKS`, `GRAPH_COMPLETION`, or `RAG_COMPLETION` |
| `MEMORY_COGNEE_TOP_K` | `8` | Maximum recalled snippets |
| `MEMORY_COGNEE_RECALL_TIMEOUT_SECONDS` | `8` | Recall timeout |
| `MEMORY_COGNEE_RETRIEVAL_TOKEN_BUDGET` | `1500` | Token cap for the injected block |

cognee's LLM and embedding models and keys come from the `AI_PROVIDER` profile and are applied through `cognee.config`, so `LLM_*` / `EMBEDDING_*` values in `.env` do not override them. cognee 1.x still reads the project `.env` for its other settings.

## Saving A Chat Early

The **Save to memory now** button in the Chat header consolidates the current chat immediately instead of waiting for `SESSION_IDLE_TIMEOUT`. It queues a forced `memory_session_merge` (`POST /api/memory/sessions/{session_id}/merge`), then polls `GET /api/memory/observability/jobs/{job_id}` and reports one of: saved, nothing new to save (no new turns since the last consolidation), failed with the redacted error, or still running. Pressing it twice is safe.

## Viewing The Graph

The **Memory Graph** tab draws the main graph from `GET /api/memory/graph` (read-only). `CogneeMemory.graph_snapshot()` calls cognee's `visualize_graph_json` with `include_session_events=False` and a node cap (`max_nodes`, 10–1000, default 300), then compacts it to `id`, `name`, `type`, a 400-character `detail`, and `degree` per node and `source`, `target`, `relation` per link. An empty or not-yet-created dataset returns an empty graph.

The view shows everything by default, with cognee's bookkeeping nodes (`TextDocument`, `DocumentChunk`, `TextSummary`, `NodeSet`, …) muted and a toggle to hide them. Entities are connected by extracted relationships (`friend_of`, `lives_in`, `studies_at`, …). cognee's `KnowledgeGraph` schema declares edges optional, and smaller models (gemini-3.5-flash-lite) then omit them, so `CogneeMemory` marks `nodes` and `edges` required in the schema it sends to the LLM.

## Observability

Structured, content-free log events (logger `ivo.memory`, `src/memory/events.py`):

| Event | Fields |
|---|---|
| `memory.retrieve.decision` | user_id, session_id, decision, source (`jev`/`rule`/`fallback`), latency_ms, error_category |
| `memory.consolidate` | user_id, session_id, success, outcome (`created`/`updated`/`unchanged`/`no_facts`), facts, latency_ms, error_category |
| `memory.retrieve` | user_id, session_id, success, hits, latency_ms, error_category |
| `tool.route.decision` | session_id, tool_name, risk_class, requires_approval, source, latency_ms, error_category |

No user text, tool arguments, or recalled content is logged.

Read-only endpoints live under `/api/memory/observability/*`; `GET /api/memory/observability/long-term` reports cognee availability, Jev status (configured, model, tool review), per-job-type pipeline counts, and how many sessions have been consolidated. See [Memory Observability API](api-memory-observability.md).

## Table Ownership

| Table | Owner |
|---|---|
| `raw_turns` | Chat history: short-term context, the idle-activity signal, and the source for consolidation |
| `summary_blocks` | Immutable summaries |
| `memory_jobs` | Durable queue; consolidation history |
| `memory_session_consolidations` | Per-session facts, watermark, and cognee document id |
| `dead_letter_jobs` | Exhausted worker failures |
| `worker_heartbeats` | Worker status |
| `approval_requests` | HITL approvals, including Jev escalations |

Long-term knowledge lives in cognee's stores under `.agent/cognee`. SQLite keeps each session's distilled fact list only to update its cognee document.

## Legacy Compatibility

The pre-cognee tables (`facts`, `episodes`, `pending_facts`, `structured_episodes`, `pending_fact_candidates`, `semantic_embeddings`, `semantic_dedup_events`, `consolidation_runs`, `memory_entities`, `skills`, `skill_candidates`, `skill_versions`, `skill_usage_stats`, `procedural_skill_approvals`) are no longer created by schema setup or migrations and are not exposed in the Data Inspector. Databases from before cognee keep them untouched, and nothing writes to them. `python -m src.memory.cognee_backfill` imports them once into the main graph; see [Legacy Memory Backfill](legacy-memory-backfill.md).

## Known Limitations

- **Facts are only as good as the distillation model.** The secondary LLM decides what is durable; a small model can still slip (for example keep a detail the assistant assumed). Consolidating whole sessions with prior facts as context makes this less likely than per-turn decisions, and corrections in later turns replace earlier facts.
- **Consolidation needs the secondary LLM and cognee's LLM and embeddings.** Without them, merges retry and then dead-letter; use "Save to memory now" after fixing the provider.
- **Reworded repeats can slip through.** Exact repeats of facts known from other chats are dropped, and the distiller is told not to restate them, but a reworded copy (for example "Khusham's name is Khusham.") can still be stored. Entities and edges deduplicate by name, but each chat's document has its own summary, so recall can return such a fact twice.
- **Corrections apply per chat.** A correction updates the chat it was made in; an older chat's document keeps its version, so the graph can hold both (for example two `lives_in` edges) until that older chat is consolidated again.
- **An empty distillation never removes facts.** If a later pass returns no facts, the session's existing document is kept.
- **Single-user identity.** Memory is scoped by `MEMORY_USER_ID`; the chat API has no per-request user, so all sessions in one deployment share that user's main graph.
- **The retrieval trace bypasses Jev.** It shows what recall would return, not whether Jev would have asked for it.
