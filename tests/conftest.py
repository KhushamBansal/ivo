"""Shared pytest isolation so local .env secrets cannot leak into the suite."""

import pytest

# Direct-provider secrets must not make Telegram/WhatsApp look configured during
# default unit tests. Tests that need a token call monkeypatch.setenv themselves.
_ISOLATED_PROVIDER_ENV = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_TEST_CHAT_ID",
    "WHATSAPP_API_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID",
    # The app-wide provider and Jev endpoint come from the local .env; tests pin their own.
    "AI_PROVIDER",
    "JEV_ENDPOINT",
    "JEV_MODEL",
    "JEV_API_KEY",
)

# Real LLM keys and LangSmith tracing from .env would make chat-path tests call paid
# providers (slow, flaky, billed). Stripped unless RUN_LIVE_PROVIDER_TESTS=1.
_LIVE_LLM_ENV = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "XAI_API_KEY",
    "LANGCHAIN_API_KEY",
)


@pytest.fixture(autouse=True)
def isolate_live_llm_env(monkeypatch):
    import os

    if os.getenv("RUN_LIVE_PROVIDER_TESTS") == "1":
        yield
        return
    for key in _LIVE_LLM_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    yield


@pytest.fixture(autouse=True)
def isolate_agent_workspace(monkeypatch, tmp_path_factory):
    """Never let a test read or write the real .agent workspace.

    Backup/restore, startup, and cognee resolve SOUL.md, MEMORY.md, SKILL.md,
    .agent/backups, and the cognee store from src.config at call time; point them
    all at a throwaway directory. Tests that need specific paths patch them again.
    """
    agent_dir = tmp_path_factory.mktemp("isolated_agent")
    monkeypatch.setattr("src.config.AGENT_DIR", agent_dir)
    monkeypatch.setattr("src.config.SOUL_PATH", agent_dir / "SOUL.md")
    monkeypatch.setattr("src.config.MEMORY_PATH", agent_dir / "MEMORY.md")
    monkeypatch.setattr("src.config.SKILL_PATH", agent_dir / "SKILL.md")
    monkeypatch.delenv("MEMORY_COGNEE_DATA_DIR", raising=False)
    yield


@pytest.fixture(autouse=True)
def isolate_default_database(monkeypatch, tmp_path_factory):
    """Never let a test write to the real .agent/state.db; tests that need a specific DB patch it themselves."""
    db_file = tmp_path_factory.mktemp("isolated_db") / "state.db"
    monkeypatch.setattr("src.db.DB_PATH", db_file)
    yield


@pytest.fixture(autouse=True)
def isolate_direct_provider_env(monkeypatch, tmp_path_factory):
    for key in _ISOLATED_PROVIDER_ENV:
        monkeypatch.delenv(key, raising=False)
    missing_mcp = tmp_path_factory.mktemp("isolated_mcp") / "mcp_config.json"
    monkeypatch.setattr("src.tools.mcp_provider_config.mcp_config_path", lambda: missing_mcp)
    monkeypatch.setattr("src.mcp_gateway.mcp_bridge.MCP_CONFIG_PATH", missing_mcp)
    try:
        monkeypatch.setattr("src.tools.provider_config.mcp_config_path", lambda: missing_mcp)
    except Exception:
        pass
    try:
        from src.tools.mcp_provider_registry import clear_mcp_provider_discovery_cache

        clear_mcp_provider_discovery_cache()
    except Exception:
        pass
    yield
    try:
        from src.tools.mcp_provider_registry import clear_mcp_provider_discovery_cache

        clear_mcp_provider_discovery_cache()
    except Exception:
        pass


class FakeCogneeModule:
    """In-memory stand-in for cognee 1.x: remember (optionally under a pinned data_id), update in place, search."""

    class SearchType:
        GRAPH_COMPLETION = "GRAPH_COMPLETION"
        RAG_COMPLETION = "RAG_COMPLETION"
        CHUNKS = "CHUNKS"
        SUMMARIES = "SUMMARIES"

    class _Config:
        def __init__(self):
            self.system_root = None
            self.data_root = None

        def system_root_directory(self, path):
            self.system_root = path

        def data_root_directory(self, path):
            self.data_root = path

    class DataItem:
        def __init__(self, data, data_id=None, label=None):
            self.data = data
            self.data_id = data_id
            self.label = label

    class RememberResult:
        def __init__(self, dataset_id, status="completed", error=None):
            self.dataset_id = dataset_id
            self.status = status
            self.error = error

    __version__ = "fake"

    def __init__(self):
        self.loose = {}  # dataset -> texts remembered without a data_id
        self.documents = {}  # dataset -> {data_id: text}
        self.remember_calls = []
        self.update_calls = []
        self.search_calls = []
        self.remember_result = None  # set to a RememberResult to simulate errors
        self.config = self._Config()

    @staticmethod
    def dataset_id_for(dataset_name):
        import uuid

        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"fake-dataset:{dataset_name}"))

    @property
    def graph(self):
        """Everything searchable, per dataset (loose texts first, then documents)."""
        names = list(dict.fromkeys(list(self.loose) + list(self.documents)))
        return {name: list(self.loose.get(name, [])) + list(self.documents.get(name, {}).values()) for name in names}

    async def remember(self, data, dataset_name="main_dataset", *, self_improvement=True, custom_prompt=None, **kwargs):
        self.remember_calls.append({"dataset_name": dataset_name, "self_improvement": self_improvement, "custom_prompt": custom_prompt})
        if self.remember_result is not None:
            return self.remember_result
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, self.DataItem) and item.data_id is not None:
                self.documents.setdefault(dataset_name, {})[str(item.data_id)] = item.data
            else:
                self.loose.setdefault(dataset_name, []).append(getattr(item, "data", item))
        return self.RememberResult(dataset_id=self.dataset_id_for(dataset_name))

    async def update(self, data_id, data, dataset_id, custom_prompt=None, **kwargs):
        self.update_calls.append({"data_id": str(data_id), "dataset_id": str(dataset_id), "custom_prompt": custom_prompt})
        dataset_name = next((name for name in self.documents if self.dataset_id_for(name) == str(dataset_id)), None)
        if dataset_name is None or str(data_id) not in self.documents[dataset_name]:
            raise KeyError(f"no document {data_id} in dataset {dataset_id}")
        self.documents[dataset_name][str(data_id)] = data
        return {"status": "completed", "data_id": str(data_id)}

    async def search(self, query_text, query_type=None, datasets=None, top_k=10, only_context=False, **kwargs):
        self.search_calls.append({"query_text": query_text, "query_type": query_type, "datasets": datasets, "top_k": top_k, "only_context": only_context})
        words = {word.strip("?.!,").lower() for word in query_text.split() if len(word) > 3}
        graph = self.graph
        hits = []
        for dataset in datasets or list(graph):
            for text in graph.get(dataset, []):
                if words & {word.strip("?.!,:-").lower() for word in text.split()}:
                    hits.append({"search_result": [text], "dataset_name": dataset})
        return hits[:top_k]

    async def forget(self, everything=False, **kwargs):
        self.loose.clear()
        self.documents.clear()


class FakeJev:
    """Controllable Jev: set .memory / .tool to the JSON the model should return, or .fail to raise.

    ``.memory`` answers the retrieval gate (``{"should_retrieve": ...}``); ``calls`` records
    kind "retrieve" or "tool". Jev makes no storage decisions.
    """

    def __init__(self):
        self.memory = {"should_retrieve": False}
        self.tool = {"requires_approval": False, "reason": ""}
        self.fail = False
        self.raw = None
        self.calls = []

    def __call__(self, messages):
        import json

        prompt = messages[0]["content"]
        kind = "tool" if "tool calls" in prompt else "retrieve"
        self.calls.append({"kind": kind, "user": messages[-1]["content"]})
        if self.fail:
            raise TimeoutError("jev endpoint timed out")
        if self.raw is not None:
            return self.raw
        return json.dumps(self.tool if kind == "tool" else self.memory)


@pytest.fixture(autouse=True)
def isolate_cognee_memory(request):
    """Never touch a real cognee install or Jev endpoint; opt in to fakes with fake_cognee / fake_jev."""
    from src.memory.cognee_memory import CogneeMemory, set_cognee_memory
    from src.memory.config import CogneeMemoryConfig, JevConfig
    from src.memory.jev import JevClient, set_jev_client

    if "fake_cognee" not in request.fixturenames:
        set_cognee_memory(CogneeMemory(config=CogneeMemoryConfig(enabled=False)))
    if "fake_jev" not in request.fixturenames:
        set_jev_client(JevClient(config=JevConfig()))
    yield
    set_cognee_memory(None)
    set_jev_client(None)


@pytest.fixture
def fake_cognee(tmp_path):
    from src.memory.cognee_memory import CogneeMemory, set_cognee_memory
    from src.memory.config import CogneeMemoryConfig

    module = FakeCogneeModule()
    memory = CogneeMemory(
        config=CogneeMemoryConfig(data_dir=str(tmp_path / "cognee"), session_idle_timeout_minutes=30),
        cognee_module=module,
    )
    set_cognee_memory(memory)
    return module


@pytest.fixture
def fake_jev():
    from src.memory.config import JevConfig
    from src.memory.jev import JevClient, set_jev_client

    fake = FakeJev()
    set_jev_client(JevClient(config=JevConfig(endpoint="http://jev.test/v1", model="jev-test"), completion_fn=fake))
    return fake


@pytest.fixture
def stub_primary_llm(monkeypatch):
    """A primary LLM that always answers ``.reply`` (no tool calls).

    The suite runs without real keys, so an unstubbed graph turn gets the offline
    fallback reply, which is never stored in memory. Use this when a test needs a
    normal completed turn.
    """
    from typing import Any, List, Optional

    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class _StubLLM(BaseChatModel):
        reply: str = "Noted."

        def _generate(self, messages: List[Any], stop: Optional[List[str]] = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.reply))])

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self

        @property
        def _llm_type(self) -> str:
            return "stub_primary"

    llm = _StubLLM()
    monkeypatch.setattr("src.harness.graph.get_primary_llm", lambda **kwargs: (llm, 128000))
    return llm


class FakeDistiller:
    """Stand-in for the secondary LLM that distills a session's facts during consolidation.

    By default each new ``User:`` line in the transcript becomes a fact (appended to the
    recorded facts). Set ``.facts`` to return a fixed list, ``.raw`` for raw model output,
    or ``.fail`` to raise. ``prompts`` records the human message of every call.
    """

    def __init__(self):
        self.facts = None
        self.raw = None
        self.fail = False
        self.prompts = []

    def invoke(self, messages):
        import json

        from langchain_core.messages import AIMessage

        prompt = str(messages[-1].content)
        self.prompts.append(prompt)
        if self.fail:
            raise TimeoutError("secondary LLM timed out")
        if self.raw is not None:
            return AIMessage(content=self.raw)
        if self.facts is not None:
            return AIMessage(content=json.dumps({"facts": list(self.facts)}))
        recorded = json.loads(prompt.split("\n", 1)[0].removeprefix("Recorded facts: "))
        transcript = prompt.rsplit("Transcript:\n", 1)[-1]
        new = [line.removeprefix("User: ").strip() for line in transcript.splitlines() if line.startswith("User: ")]
        return AIMessage(content=json.dumps({"facts": recorded + [fact for fact in new if fact not in recorded]}))


@pytest.fixture
def fake_distiller(monkeypatch):
    from types import SimpleNamespace

    distiller = FakeDistiller()
    route = SimpleNamespace(available=True, llm=distiller, selector=SimpleNamespace(provider="openai", model_name="fake-secondary"))
    monkeypatch.setattr("src.memory.job_handlers._resolve_secondary_route", lambda payload: route)
    return distiller
