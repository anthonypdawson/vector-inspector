"""Embedding-on-add failure paths for LanceDB (text-only adds).

``add_items`` with documents but no embeddings computes vectors via
``compute_embeddings_for_documents``. The real model is never loaded
here: the compute seam is monkeypatched, which is exactly where a
missing/failing model surfaces in production. A failed or
dimension-mismatched computation must refuse the add (return False)
rather than store zero or wrong-shaped vectors.
"""

import pytest

pytest.importorskip("lancedb")

from vector_inspector.core.connections.lancedb_connection import LanceDBConnection


@pytest.fixture
def conn(tmp_path):
    connection = LanceDBConnection(uri=str(tmp_path / "lance_db"))
    assert connection.connect()
    assert connection.create_collection("docs", vector_size=2)
    yield connection
    connection.disconnect()


def _patch_compute(monkeypatch, fn):
    monkeypatch.setattr(LanceDBConnection, "compute_embeddings_for_documents", fn)


def test_compute_failure_returns_false(conn, monkeypatch):
    def boom(self, collection_name, documents):
        raise RuntimeError("model unavailable")

    _patch_compute(monkeypatch, boom)
    assert conn.add_items("docs", documents=["alpha"]) is False
    assert conn.count_collection("docs") == 0


def test_wrong_dimension_returns_false(conn, monkeypatch):
    _patch_compute(
        monkeypatch,
        lambda self, name, docs: [[0.1, 0.2, 0.3] for _ in docs],  # 3-dim, collection is 2
    )
    assert conn.add_items("docs", documents=["alpha"]) is False
    assert conn.count_collection("docs") == 0


def test_success_stores_computed_vectors(conn, monkeypatch):
    _patch_compute(monkeypatch, lambda self, name, docs: [[1.0, 0.0] for _ in docs])
    assert conn.add_items("docs", documents=["alpha", "beta"]) is True
    assert conn.count_collection("docs") == 2
    # The stored vectors are the computed ones: an exact-match query
    # vector ranks a document first with ~zero distance (zero vectors
    # would not produce a clean exact match).
    result = conn.query_collection("docs", query_embeddings=[[1.0, 0.0]], n_results=1)
    assert result["documents"][0] == "alpha"
    assert result["distances"][0] == pytest.approx(0.0, abs=1e-5)


def test_dimension_lookup_via_string_info(conn, monkeypatch):
    """When the cached dimension is absent, add_items asks
    get_collection_info; a digit-string dimension still guards."""
    conn._collection_meta.clear()
    monkeypatch.setattr(conn, "get_collection_info", lambda name: {"vector_dimension": "2"})
    _patch_compute(monkeypatch, lambda self, name, docs: [[0.1, 0.2, 0.3] for _ in docs])
    assert conn.add_items("docs", documents=["alpha"]) is False


def test_dimension_lookup_failure_falls_back_to_data(conn, monkeypatch):
    """If get_collection_info raises, the dimension check is skipped
    and the computed vectors themselves define the add."""
    conn._collection_meta.clear()

    def boom(name):
        raise RuntimeError("info unavailable")

    monkeypatch.setattr(conn, "get_collection_info", boom)
    _patch_compute(monkeypatch, lambda self, name, docs: [[0.5, 0.5] for _ in docs])
    assert conn.add_items("docs", documents=["alpha"]) is True
    assert conn.count_collection("docs") == 1
