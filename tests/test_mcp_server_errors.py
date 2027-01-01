"""Failure-path tests for the Vector Inspector MCP server tools.

The happy paths live in ``test_mcp_server.py`` (real Chroma/LanceDB
through MCP dispatch). This module drives the same dispatch with a
stub connection installed at the ``ProviderFactory.create`` seam —
the same seam the registry uses for every provider — so provider
failures, registry error handling, and the ingest pipeline's edge
cases can be exercised deterministically, with no live services and
no embedding model.

Run with ``--noconftest`` in Qt-free environments, like the other
MCP test modules.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from mcp.server.mcpserver.exceptions import ToolError

from vector_inspector.core.provider_factory import ProviderFactory
from vector_inspector.mcp import server as server_module
from vector_inspector.mcp.config import ConnectionConfig, parse_connection_spec
from vector_inspector.mcp.profiles import McpConnections
from vector_inspector.mcp.server import ConnectionRegistry, create_server


def call(server, name, arguments):
    """Call a tool through MCP dispatch. Returns (text, error, is_error)."""
    try:
        result = asyncio.run(server.call_tool(name, arguments))
    except ToolError as exc:
        return None, str(exc), True
    text = result.content[0].text if result.content else ""
    return text, None, bool(getattr(result, "is_error", False))


def call_json(server, name, arguments):
    text, err, is_error = call(server, name, arguments)
    assert not is_error, f"{name} failed: {err or text}"
    assert text, f"{name} returned empty text"
    return json.loads(text)


def call_error(server, name, arguments):
    text, err, is_error = call(server, name, arguments)
    assert is_error, f"{name} unexpectedly succeeded: {text}"
    return err or text or ""


@pytest.fixture(scope="module", autouse=True)
def _restore_telemetry():
    """create_server() patches TelemetryService.send_event process-wide."""
    from vector_inspector.services.telemetry_service import TelemetryService

    original = TelemetryService.send_event
    yield
    TelemetryService.send_event = original


class StubConnection:
    """Provider-connection double with per-method failure knobs.

    ``fail`` names methods that raise RuntimeError; ``fail_exc`` maps
    a method name to a specific exception instance. Everything the
    tools rely on is recorded (``added``, ``deleted``).
    """

    def __init__(self, provider: str = "qdrant"):
        self.provider_name = provider
        self.profile_name: str | None = None
        self.is_connected = False
        self.connect_result = True
        self.connect_exc: Exception | None = None
        self.disconnect_exc: Exception | None = None
        self.fail: set[str] = set()
        self.fail_exc: dict[str, Exception] = {}
        self.add_result = True
        self.update_result = True
        self.delete_result = True
        self.create_collection_result = True
        self.delete_collection_result = True
        self.search_result: dict | None = {"ids": [], "documents": [], "distances": []}
        self.items_result: dict = {"ids": [], "documents": [], "metadatas": []}
        self.all_items_result: dict = {"ids": [], "documents": [], "metadatas": []}
        self.info: dict | None = {"name": "docs", "vector_dimension": 3}
        self.collections = ["docs"]
        self.count = 3
        self.operators = ["==", "!="]
        self.added: list[dict] = []
        self.deleted: list[dict] = []

    def _maybe_fail(self, method: str) -> None:
        if method in self.fail_exc:
            raise self.fail_exc[method]
        if method in self.fail:
            raise RuntimeError(f"{method} boom")

    def connect(self):
        if self.connect_exc is not None:
            raise self.connect_exc
        self.is_connected = self.connect_result
        return self.connect_result

    def disconnect(self):
        if self.disconnect_exc is not None:
            raise self.disconnect_exc
        self.is_connected = False

    def get_connection_info(self):
        self._maybe_fail("get_connection_info")
        return {"provider": self.provider_name, "connected": self.is_connected}

    def list_collections(self):
        self._maybe_fail("list_collections")
        return list(self.collections)

    def get_collection_info(self, collection):
        self._maybe_fail("get_collection_info")
        return self.info

    def count_collection(self, collection):
        self._maybe_fail("count_collection")
        return self.count

    def get_supported_filter_operators(self):
        self._maybe_fail("get_supported_filter_operators")
        return list(self.operators)

    def query_collection(self, collection, **kwargs):
        self._maybe_fail("query_collection")
        return self.search_result

    def get_items(self, collection, ids):
        self._maybe_fail("get_items")
        return self.items_result

    def get_all_items(self, collection, limit=100, offset=0, where=None):
        self._maybe_fail("get_all_items")
        return self.all_items_result

    def add_items(self, collection, documents, metadatas=None, ids=None, embeddings=None):
        self._maybe_fail("add_items")
        self.added.append({"documents": list(documents or []), "metadatas": list(metadatas or [])})
        return self.add_result

    def update_items(self, collection, ids, documents=None, metadatas=None, embeddings=None):
        self._maybe_fail("update_items")
        return self.update_result

    def delete_items(self, collection, ids=None, where=None):
        self._maybe_fail("delete_items")
        self.deleted.append({"collection": collection, "ids": list(ids or [])})
        return self.delete_result

    def create_collection(self, name, vector_size, distance="Cosine"):
        self._maybe_fail("create_collection")
        return self.create_collection_result

    def delete_collection(self, name):
        self._maybe_fail("delete_collection")
        return self.delete_collection_result


@pytest.fixture
def stub_server(monkeypatch):
    """Build a server whose only connection is a StubConnection.

    Returns ``(server, stub)``; the config is a qdrant spec (never
    dialed — the factory is stubbed).
    """

    def build(stub: StubConnection | None = None, provider: str = "qdrant", name: str = "stub1"):
        stub = stub or StubConnection(provider)
        monkeypatch.setattr(ProviderFactory, "create", staticmethod(lambda *args, **kwargs: stub))
        cfg = ConnectionConfig(
            name=name,
            provider=provider,
            params={"host": "example.invalid", "port": 6333},
        )
        return create_server({cfg.name: cfg}), stub

    return build


# ---------------------------------------------------------------------------
# Tool failure branches (dispatch, stub provider)
# ---------------------------------------------------------------------------


def test_list_collections_failure(stub_server):
    server, stub = stub_server()
    stub.fail = {"list_collections"}
    err = call_error(server, "vi_list_collections", {"connection": "stub1"})
    assert "Could not list collections" in err


def test_collection_info_failure(stub_server):
    server, stub = stub_server()
    stub.fail = {"get_collection_info"}
    err = call_error(server, "vi_collection_info", {"connection": "stub1", "collection": "docs"})
    assert "Could not get info" in err


def test_collection_info_missing_collection(stub_server):
    server, stub = stub_server()
    stub.info = None
    err = call_error(server, "vi_collection_info", {"connection": "stub1", "collection": "docs"})
    assert "does not exist" in err


def test_collection_info_count_and_operators_fail_soft(stub_server):
    server, stub = stub_server()
    stub.fail = {"count_collection", "get_supported_filter_operators"}
    payload = call_json(server, "vi_collection_info", {"connection": "stub1", "collection": "docs"})
    assert payload["count"] is None
    assert payload["filter_operators"] == []
    assert payload["info"]["vector_dimension"] == 3


def test_search_provider_failure(stub_server):
    server, stub = stub_server()
    stub.fail = {"query_collection"}
    err = call_error(
        server,
        "vi_search",
        {
            "connection": "stub1",
            "collection": "docs",
            "query_embeddings": [[0.1, 0.2, 0.3]],
        },
    )
    assert "Search failed" in err


def test_search_no_result(stub_server):
    server, stub = stub_server()
    stub.search_result = None
    err = call_error(
        server,
        "vi_search",
        {
            "connection": "stub1",
            "collection": "docs",
            "query_embeddings": [[0.1, 0.2, 0.3]],
        },
    )
    assert "returned no result" in err


def test_search_embedding_error_gets_friendly_message(stub_server):
    server, stub = stub_server()
    stub.fail_exc = {"query_collection": ImportError("No module named 'sentence_transformers'")}
    err = call_error(
        server,
        "vi_search",
        {"connection": "stub1", "collection": "docs", "query_texts": ["hello"]},
    )
    assert "embedding model" in err


def test_get_items_failure(stub_server):
    server, stub = stub_server()
    stub.fail = {"get_all_items"}
    err = call_error(server, "vi_get_items", {"connection": "stub1", "collection": "docs"})
    assert "Could not get items" in err


def test_add_items_provider_false(stub_server):
    server, stub = stub_server()
    stub.add_result = False
    err = call_error(
        server,
        "vi_add_items",
        {
            "connection": "stub1",
            "collection": "docs",
            "documents": ["x"],
            "embeddings": [[0.1, 0.2, 0.3]],
        },
    )
    assert "reported failure" in err


def test_add_items_exception(stub_server):
    server, stub = stub_server()
    stub.fail = {"add_items"}
    err = call_error(
        server,
        "vi_add_items",
        {
            "connection": "stub1",
            "collection": "docs",
            "documents": ["x"],
            "embeddings": [[0.1, 0.2, 0.3]],
        },
    )
    assert "Add failed" in err


def test_add_items_embedding_error_gets_friendly_message(stub_server):
    server, stub = stub_server()
    stub.fail_exc = {"add_items": ImportError("No module named 'sentence_transformers'")}
    err = call_error(
        server,
        "vi_add_items",
        {"connection": "stub1", "collection": "docs", "documents": ["x"]},
    )
    assert "embedding model" in err


@pytest.mark.parametrize(
    "tool,args,fragment",
    [
        (
            "vi_update_items",
            {"connection": "stub1", "collection": "docs", "ids": ["a"], "documents": ["x"]},
            "Update failed",
        ),
        (
            "vi_delete_items",
            {"connection": "stub1", "collection": "docs", "ids": ["a"]},
            "Delete failed",
        ),
        (
            "vi_create_collection",
            {"connection": "stub1", "collection": "new", "vector_size": 3},
            "Create collection failed",
        ),
        (
            "vi_delete_collection",
            {"connection": "stub1", "collection": "docs"},
            "Delete collection failed",
        ),
    ],
)
def test_mutation_tools_provider_false(stub_server, tool, args, fragment):
    server, stub = stub_server()
    stub.update_result = False
    stub.delete_result = False
    stub.create_collection_result = False
    stub.delete_collection_result = False
    err = call_error(server, tool, args)
    assert fragment in err


@pytest.mark.parametrize(
    "tool,args,fragment,fail_method",
    [
        (
            "vi_update_items",
            {"connection": "stub1", "collection": "docs", "ids": ["a"], "documents": ["x"]},
            "Update failed",
            "update_items",
        ),
        (
            "vi_delete_items",
            {"connection": "stub1", "collection": "docs", "ids": ["a"]},
            "Delete failed",
            "delete_items",
        ),
        (
            "vi_create_collection",
            {"connection": "stub1", "collection": "new", "vector_size": 3},
            "Create collection failed",
            "create_collection",
        ),
        (
            "vi_delete_collection",
            {"connection": "stub1", "collection": "docs"},
            "Delete collection failed",
            "delete_collection",
        ),
    ],
)
def test_mutation_tools_exception(stub_server, tool, args, fragment, fail_method):
    server, stub = stub_server()
    stub.fail = {fail_method}
    err = call_error(server, tool, args)
    assert fragment in err


def test_connection_info_failure(stub_server):
    server, stub = stub_server()
    stub.fail = {"get_connection_info"}
    err = call_error(server, "vi_connection_info", {"connection": "stub1"})
    assert "Could not get connection info" in err


def test_list_providers_with_uninstalled_provider(stub_server, monkeypatch):
    server, _stub = stub_server()
    real_get_class = server_module.get_connection_class

    def flaky(provider):
        if provider == "milvus":
            raise ImportError("No module named 'pymilvus'")
        return real_get_class(provider)

    monkeypatch.setattr(server_module, "get_connection_class", flaky)
    payload = call_json(server, "vi_list_providers", {})
    by_name = {entry["provider"]: entry for entry in payload["providers"]}
    assert by_name["milvus"]["installed"] is False
    assert by_name["milvus"]["extra"]
    assert by_name["lancedb"]["installed"] is True


# ---------------------------------------------------------------------------
# vi_create_database: server-backed and embedded branches
# ---------------------------------------------------------------------------


def test_create_database_unknown_connection(stub_server):
    server, _stub = stub_server()
    err = call_error(server, "vi_create_database", {"connection": "ghost", "name": "x", "vector_size": 3})
    assert "Unknown connection" in err


def test_create_database_server_backed_requires_name(stub_server):
    server, _stub = stub_server()
    err = call_error(server, "vi_create_database", {"connection": "stub1"})
    assert "needs a 'name'" in err


def test_create_database_server_backed_requires_vector_size(stub_server):
    server, _stub = stub_server()
    err = call_error(server, "vi_create_database", {"connection": "stub1", "name": "newdb"})
    assert "needs 'vector_size'" in err


def test_create_database_not_implemented(stub_server):
    server, stub = stub_server()
    stub.fail_exc = {"create_collection": NotImplementedError("nope")}
    err = call_error(
        server,
        "vi_create_database",
        {"connection": "stub1", "name": "newdb", "vector_size": 3},
    )
    assert "does not support database creation" in err


def test_create_database_provider_exception(stub_server):
    server, stub = stub_server()
    stub.fail = {"create_collection"}
    err = call_error(
        server,
        "vi_create_database",
        {"connection": "stub1", "name": "newdb", "vector_size": 3},
    )
    assert "Create database failed" in err


def test_create_database_provider_false(stub_server):
    server, stub = stub_server()
    stub.create_collection_result = False
    err = call_error(
        server,
        "vi_create_database",
        {"connection": "stub1", "name": "newdb", "vector_size": 3},
    )
    assert "reported failure" in err


def test_create_database_server_backed_success(stub_server):
    server, _stub = stub_server()
    payload = call_json(
        server,
        "vi_create_database",
        {"connection": "stub1", "name": "newdb", "vector_size": 3},
    )
    assert payload["created"] is True
    assert payload["name"] == "newdb"
    assert payload["provider"] == "qdrant"


def test_create_database_embedded_requires_path(stub_server):
    server, _stub = stub_server(provider="chromadb")
    err = call_error(server, "vi_create_database", {"connection": "stub1"})
    assert "needs a 'path'" in err


class SecondConnectFails(StubConnection):
    """connect() succeeds for the registry's own connection (first
    call) and fails for the throwaway probe connection the embedded
    create-database branch opens (second call)."""

    def __init__(self, mode: str):
        super().__init__("chromadb")
        self.mode = mode
        self.connect_calls = 0

    def connect(self):
        self.connect_calls += 1
        if self.connect_calls > 1:
            if self.mode == "raise":
                raise RuntimeError("cannot open")
            return False
        self.is_connected = True
        return True


def _embedded_probe_server(monkeypatch, stub, tmp_path):
    monkeypatch.setattr(ProviderFactory, "create", staticmethod(lambda *args, **kwargs: stub))
    cfg = ConnectionConfig(name="stub1", provider="chromadb", params={"path": str(tmp_path / "a")})
    return create_server({cfg.name: cfg})


def test_create_database_embedded_connect_false(monkeypatch, tmp_path):
    server = _embedded_probe_server(monkeypatch, SecondConnectFails("false"), tmp_path)
    err = call_error(
        server,
        "vi_create_database",
        {"connection": "stub1", "path": str(tmp_path / "newdb")},
    )
    assert "reported failure" in err


def test_create_database_embedded_connect_raises(monkeypatch, tmp_path):
    server = _embedded_probe_server(monkeypatch, SecondConnectFails("raise"), tmp_path)
    err = call_error(
        server,
        "vi_create_database",
        {"connection": "stub1", "path": str(tmp_path / "newdb")},
    )
    assert "failed: cannot open" in err


def test_create_database_embedded_disconnect_error_swallowed(stub_server, tmp_path):
    server, stub = stub_server(provider="chromadb")
    stub.disconnect_exc = RuntimeError("disconnect boom")
    payload = call_json(
        server,
        "vi_create_database",
        {"connection": "stub1", "path": str(tmp_path / "newdb")},
    )
    assert payload["created"] is True
    assert payload["provider"] == "chromadb"


def test_create_database_embedded_real_chroma(tmp_path):
    """The embedded happy path against the real factory (no stub)."""
    cfg = ConnectionConfig(
        name="chroma1",
        provider="chromadb",
        params={"type": "persistent", "path": str(tmp_path / "a")},
    )
    server = create_server({cfg.name: cfg})
    target = tmp_path / "created-db"
    payload = call_json(
        server,
        "vi_create_database",
        {"connection": "chroma1", "path": str(target)},
    )
    assert payload["created"] is True
    assert target.exists()


# ---------------------------------------------------------------------------
# vi_create_connection: validation and save-failure rollback
# ---------------------------------------------------------------------------


def test_create_connection_empty_name(stub_server):
    server, _stub = stub_server(provider="chromadb")
    err = call_error(
        server,
        "vi_create_connection",
        {"name": "  ", "provider": "chromadb", "config": {"path": "/tmp/x"}},
    )
    assert "non-empty connection name" in err


def test_create_connection_save_failure_rolls_back(stub_server, monkeypatch, tmp_path):
    mcp_connections = McpConnections(tmp_path / "mcp-connections.json")
    stub = StubConnection("chromadb")
    monkeypatch.setattr(ProviderFactory, "create", staticmethod(lambda *args, **kwargs: stub))
    keychain_writes: list = []
    keychain_deletes: list = []
    monkeypatch.setattr(
        server_module,
        "write_keychain_credentials",
        lambda profile_id, creds: keychain_writes.append(profile_id) or True,
    )
    monkeypatch.setattr(
        server_module,
        "delete_keychain_credentials",
        lambda profile_id: keychain_deletes.append(profile_id) or True,
    )

    def broken_append(path, entry):
        raise OSError("disk full")

    monkeypatch.setattr(server_module, "append_mcp_connection", broken_append)
    server = create_server({}, mcp_connections=mcp_connections)
    err = call_error(
        server,
        "vi_create_connection",
        {
            "name": "newdb",
            "provider": "chromadb",
            "config": {"path": str(tmp_path / "c")},
            "credentials": {"api_key": "sk-test"},
        },
    )
    assert "could not be saved" in err
    assert len(keychain_writes) == 1
    assert keychain_deletes == keychain_writes  # rollback removed the secret
    payload = call_json(server, "vi_list_connections", {})
    assert payload["connections"] == []  # and the config was unregistered


# ---------------------------------------------------------------------------
# ConnectionRegistry error handling (unit level)
# ---------------------------------------------------------------------------


def _registry_with_stub(monkeypatch, stub, provider="qdrant"):
    monkeypatch.setattr(ProviderFactory, "create", staticmethod(lambda *args, **kwargs: stub))
    cfg = ConnectionConfig(name="stub1", provider=provider, params={"host": "example.invalid", "port": 6333})
    return ConnectionRegistry({cfg.name: cfg})


def test_registry_get_missing_env_secret(monkeypatch):
    cfg = parse_connection_spec("stub1@qdrant?host=h&api_key=env:VI_MCP_TEST_UNSET")
    monkeypatch.delenv("VI_MCP_TEST_UNSET", raising=False)
    registry = ConnectionRegistry({cfg.name: cfg})
    with pytest.raises(ToolError, match="environment variable"):
        registry.get("stub1")


def test_registry_get_factory_value_error(monkeypatch):
    def bad_create(*args, **kwargs):
        raise ValueError("bad config")

    monkeypatch.setattr(ProviderFactory, "create", staticmethod(bad_create))
    cfg = ConnectionConfig(name="stub1", provider="qdrant", params={})
    registry = ConnectionRegistry({cfg.name: cfg})
    with pytest.raises(ToolError, match="Cannot create connection"):
        registry.get("stub1")


def test_registry_get_connect_false(monkeypatch):
    stub = StubConnection()
    stub.connect_result = False
    registry = _registry_with_stub(monkeypatch, stub)
    with pytest.raises(ToolError, match="failed to connect"):
        registry.get("stub1")


def test_registry_get_connect_raises(monkeypatch):
    stub = StubConnection()
    stub.connect_exc = RuntimeError("dial boom")
    registry = _registry_with_stub(monkeypatch, stub)
    with pytest.raises(ToolError, match="failed to connect: dial boom"):
        registry.get("stub1")


def test_registry_unregister_disconnect_error_swallowed(monkeypatch):
    stub = StubConnection()
    registry = _registry_with_stub(monkeypatch, stub)
    registry.get("stub1")
    stub.disconnect_exc = RuntimeError("disconnect boom")
    registry.unregister_config("stub1")  # must not raise
    assert "stub1" not in registry.names


def test_registry_close_all_disconnect_error_swallowed(monkeypatch):
    stub = StubConnection()
    registry = _registry_with_stub(monkeypatch, stub)
    registry.get("stub1")
    stub.disconnect_exc = RuntimeError("disconnect boom")
    registry.close_all()  # must not raise
    assert registry.names == ["stub1"]  # config stays; live connections cleared
    assert registry._connections == {}


# ---------------------------------------------------------------------------
# Ingest helpers (unit level)
# ---------------------------------------------------------------------------


def test_embedding_error_message_variants():
    assert server_module._embedding_error_message(RuntimeError("unrelated")) is None
    message = server_module._embedding_error_message(ImportError("No module named 'sentence_transformers'"))
    assert message is not None
    assert "sentence-transformers" in message


def test_existing_ingest_ids_paths():
    stub = StubConnection()
    stub.items_result = {"ids": ["a", "b"], "documents": ["x", "y"]}
    assert server_module._existing_ingest_ids(stub, "docs", ["a", "b", "c"]) == (
        2,
        ["a", "b"],
    )
    stub.fail = {"get_items"}
    assert server_module._existing_ingest_ids(stub, "docs", ["a"]) == (0, [])


def test_delete_ingest_ids_swallows_errors():
    stub = StubConnection()
    stub.fail = {"delete_items"}
    server_module._delete_ingest_ids(stub, "docs", ["a"])  # must not raise


def test_delete_ingest_by_file_path():
    stub = StubConnection()
    stub.all_items_result = {
        "ids": ["keep", "stale"],
        "metadatas": [{"file_path": "/other"}, {"file_path": "/target"}],
    }
    server_module._delete_ingest_by_file_path(stub, "docs", "/target")
    assert stub.deleted == [{"collection": "docs", "ids": ["stale"]}]
    stub.fail = {"get_all_items"}
    server_module._delete_ingest_by_file_path(stub, "docs", "/target")  # swallowed


def test_expand_ingest_paths_missing_broken_symlink_and_fifo(tmp_path):
    failures: list = []
    broken = tmp_path / "broken.txt"
    broken.symlink_to(tmp_path / "does-not-exist.txt")
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    candidates = server_module._expand_ingest_paths(
        [str(tmp_path / "nope.txt"), str(broken), str(fifo)], True, False, failures
    )
    assert candidates == []
    assert [f["error"] for f in failures] == [
        "not found",  # missing path
        "not found",  # broken symlink: exists() is False
        "not a file or directory",  # fifo: exists, but neither file nor dir
    ]


def test_expand_ingest_paths_git_tracked_only_not_a_repo(tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    failures: list = []
    candidates = server_module._expand_ingest_paths([str(tmp_path)], True, True, failures)
    assert candidates == []
    assert len(failures) == 1
    assert "git ls-files failed" in failures[0]["error"]


def test_expand_ingest_paths_git_oserror(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("git missing")

    monkeypatch.setattr(subprocess, "run", boom)
    failures: list = []
    candidates = server_module._expand_ingest_paths([str(tmp_path)], True, True, failures)
    assert candidates == []
    assert "git ls-files failed: git missing" in failures[0]["error"]


# ---------------------------------------------------------------------------
# vi_ingest_files through dispatch, with the stub provider
# ---------------------------------------------------------------------------


def _ingest(server, path, **extra):
    args = {"connection": "stub1", "collection": "docs", "paths": [str(path)]}
    args.update(extra)
    return call_json(server, "vi_ingest_files", args)


def test_ingest_success_with_stub(stub_server, tmp_path):
    server, stub = stub_server()
    doc = tmp_path / "hello.txt"
    doc.write_text("hello world", encoding="utf-8")
    payload = _ingest(server, doc)
    assert payload["added"] == 1
    assert payload["files"] == 1
    assert stub.added[0]["documents"] == ["hello world"]
    assert stub.added[0]["metadatas"][0]["file_path"] == str(doc)


def test_ingest_add_exception_cleans_up_and_fails(stub_server, tmp_path):
    server, stub = stub_server()
    stub.fail = {"add_items"}
    doc = tmp_path / "hello.txt"
    doc.write_text("hello world", encoding="utf-8")
    err = call_error(
        server,
        "vi_ingest_files",
        {"connection": "stub1", "collection": "docs", "paths": [str(doc)]},
    )
    assert "Ingest failed" in err
    assert stub.deleted  # pending chunks were cleaned up best-effort


def test_ingest_add_returns_false_fails(stub_server, tmp_path):
    server, stub = stub_server()
    stub.add_result = False
    doc = tmp_path / "hello.txt"
    doc.write_text("hello world", encoding="utf-8")
    err = call_error(
        server,
        "vi_ingest_files",
        {"connection": "stub1", "collection": "docs", "paths": [str(doc)]},
    )
    assert "Ingest failed" in err
    assert "provider reported failure" in err


def test_ingest_complete_duplicate_skipped(stub_server, tmp_path):
    server, stub = stub_server()
    doc = tmp_path / "hello.txt"
    doc.write_text("hello world", encoding="utf-8")
    file_hash = hashlib.md5(doc.read_bytes()).hexdigest()
    stub.items_result = {
        "ids": [f"{file_hash}-0"],
        "documents": ["hello world"],
        "metadatas": [{}],
    }
    payload = _ingest(server, doc)
    assert payload["added"] == 0
    assert payload["skipped_duplicate"] == 1
    assert stub.added == []


def test_ingest_only_empty_file_adds_nothing(stub_server, tmp_path):
    server, stub = stub_server()
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    payload = _ingest(server, tmp_path / "empty.txt")
    assert payload["added"] == 0
    assert payload["skipped_empty"] == 1
    assert stub.added == []


def test_ingest_binary_file_skipped(stub_server, tmp_path):
    server, _stub = stub_server()
    blob = tmp_path / "blob.txt"
    blob.write_bytes(b"\xff\xfe\x00\x01binary")
    payload = _ingest(server, blob)
    assert payload["added"] == 0
    assert payload["skipped_binary"] == 1


def test_ingest_truncates_long_document(stub_server, tmp_path):
    server, stub = stub_server()
    big = tmp_path / "big.txt"
    big.write_text("x" * (server_module._INGEST_SINGLE_DOC_CHARS + 10), encoding="utf-8")
    payload = _ingest(server, big, chunk_chars=0)  # chunking off: single-doc cap applies
    assert payload["truncated"] == 1
    assert len(stub.added[0]["documents"][0]) == server_module._INGEST_SINGLE_DOC_CHARS


def test_ingest_extraction_failure_recorded(stub_server, tmp_path):
    server, _stub = stub_server()
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"this is not a pdf at all")
    payload = _ingest(server, bad)
    assert payload["added"] == 0
    assert payload["failed_count"] == 1
    assert payload["failed"][0]["error"].startswith("extraction failed")


def test_ingest_extraction_page_count_metadata(stub_server, monkeypatch, tmp_path):
    server, stub = stub_server()
    monkeypatch.setattr(server_module, "_extract_text", lambda path: ("page text", 3))
    doc = tmp_path / "real.pdf"
    doc.write_bytes(b"%PDF-fake")
    payload = _ingest(server, doc)
    assert payload["added"] == 1
    assert stub.added[0]["metadatas"][0]["page_count"] == 3


def test_ingest_batch_flushes_per_batch(stub_server, tmp_path):
    server, stub = stub_server()
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text(f"content {name}", encoding="utf-8")
    payload = _ingest(server, tmp_path, batch_size=1)
    assert payload["added"] == 2
    assert len(stub.added) == 2  # one flush per file at batch_size=1


def test_ingest_read_error_recorded(stub_server, monkeypatch, tmp_path):
    server, _stub = stub_server()
    good = tmp_path / "good.txt"
    good.write_text("readable", encoding="utf-8")
    bad = tmp_path / "bad.txt"
    bad.write_text("unreadable", encoding="utf-8")
    real_read_bytes = Path.read_bytes

    def flaky(self):
        if self.name == "bad.txt":
            raise OSError("cannot read")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    payload = _ingest(server, tmp_path)
    assert payload["added"] == 1
    assert [f["path"] for f in payload["failed"]] == [str(bad)]


def test_ingest_text_only_add_uses_patched_embeddings(monkeypatch, tmp_path):
    """End-to-end embedding-on-add without the real model: LanceDB's
    compute seam is patched to fixed vectors, and a text-only
    vi_add_items must store (and search) those vectors, not zeros."""
    pytest.importorskip("lancedb")
    from vector_inspector.core.connections.lancedb_connection import LanceDBConnection

    monkeypatch.setattr(
        LanceDBConnection,
        "compute_embeddings_for_documents",
        lambda self, collection, docs: [[1.0, 0.0, 0.0] for _ in docs],
    )
    cfg = ConnectionConfig(name="lance", provider="lancedb", params={"path": str(tmp_path / "db")})
    server = create_server({cfg.name: cfg})
    call_json(
        server,
        "vi_create_collection",
        {"connection": "lance", "collection": "docs", "vector_size": 3},
    )
    payload = call_json(
        server,
        "vi_add_items",
        {"connection": "lance", "collection": "docs", "documents": ["alpha", "beta"]},
    )
    assert payload["added"] == 2
    found = call_json(
        server,
        "vi_search",
        {
            "connection": "lance",
            "collection": "docs",
            "query_embeddings": [[1.0, 0.0, 0.0]],
            "n_results": 1,
        },
    )
    assert found["results"]["documents"][0] == "alpha"
