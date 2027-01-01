"""Integration test: MCP text search with the real default model.

Text search via the default model (sentence-transformers
`all-MiniLM-L6-v2`). A fresh 384-dim collection per connection,
documents added with NO embeddings — the add path and the search
path both have to resolve and load the real model, which downloads
on first use. That is why this lives in tests/integration: unit
tests must not require a model (or the network to fetch one).

Moved out of tests/test_mcp_server.py at 0.9.0, where it sat in the
unit tier and failed anywhere the model could not be downloaded.

Run note: the repo's ``tests/conftest.py`` needs PySide6, so in a
Qt-free venv run these with ``pytest --noconftest``.
"""

import asyncio
import importlib.util
import json

import pytest

pytest.importorskip("chromadb")
pytest.importorskip("lancedb")
pytest.importorskip("mcp")

from mcp.server.mcpserver.exceptions import ToolError

from vector_inspector.mcp.config import parse_connection_specs
from vector_inspector.mcp.server import create_server

TEXT_DOCS = [
    "The quick brown fox jumps over the lazy dog.",
    "Vector databases store embeddings for similarity search.",
    "Bananas grow in warm climates.",
]
TEXT_IDS = ["text-fox", "text-vectors", "text-bananas"]
TEXT_DIM = 384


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


def _first_id(result):
    """Search ids are nested per query for Chroma, flat for LanceDB."""
    ids = result["results"]["ids"]
    first = ids[0]
    return first[0] if isinstance(first, list) else first


@pytest.fixture(scope="module", autouse=True)
def _restore_telemetry():
    """create_server() patches TelemetryService.send_event process-wide."""
    from vector_inspector.services.telemetry_service import TelemetryService

    original = TelemetryService.send_event
    yield
    TelemetryService.send_event = original


@pytest.fixture(scope="module")
def mcp_server(_restore_telemetry, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("vi_mcp_integration")
    configs = parse_connection_specs(
        [
            f"chroma@chromadb?type=persistent&path={tmp / 'chroma'}",
            f"lance@lancedb?path={tmp / 'lancedb'}",
        ]
    )
    return create_server(configs)


def _seed_text_collection(mcp_server, connection, collection="textdocs"):
    call_json(
        mcp_server,
        "vi_create_collection",
        {"connection": connection, "collection": collection, "vector_size": TEXT_DIM},
    )
    call_json(
        mcp_server,
        "vi_add_items",
        {
            "connection": connection,
            "collection": collection,
            "documents": TEXT_DOCS,
            "ids": TEXT_IDS,
        },
    )


@pytest.mark.parametrize("connection", ["chroma", "lance"])
def test_search_text_uses_default_model(mcp_server, connection):
    if importlib.util.find_spec("sentence_transformers") is None:
        pytest.skip("sentence-transformers not installed; default text search not exercised")
    _seed_text_collection(mcp_server, connection)
    payload = call_json(
        mcp_server,
        "vi_search",
        {
            "connection": connection,
            "collection": "textdocs",
            "query_texts": ["fox"],
            "n_results": 2,
        },
    )
    assert payload["results"]["ids"], "text search returned no ids"
    if connection == "chroma":
        # Real embeddings: the fox document must rank first.
        assert _first_id(payload) == "text-fox"
    # LanceDB computes embeddings on text-only adds (since the
    # embedding-on-add fix), but only completion is asserted here;
    # the ranking assertion stays Chroma-only, as in the original
    # unit-tier version of this test.
