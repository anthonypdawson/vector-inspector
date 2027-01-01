"""Embedding-on-add failure paths for Milvus (text-only adds).

``add_items`` with documents but no embeddings computes vectors via
``compute_embeddings_for_documents``. The real model is never loaded
here: the compute seam is monkeypatched, which is exactly where a
missing/failing model surfaces in production. A failed,
dimension-mismatched, or short computation must refuse the add
(return False) rather than store zero or missing vectors.
"""

import pytest

pytest.importorskip("pymilvus")

from vector_inspector.core.connections.milvus_connection import MilvusConnection


@pytest.fixture
def conn(tmp_path):
    connection = MilvusConnection(path=str(tmp_path / "milvus_test.db"))
    assert connection.connect()
    assert connection.create_collection("docs", vector_size=2)
    yield connection
    connection.disconnect()


def _patch_compute(monkeypatch, fn):
    monkeypatch.setattr(MilvusConnection, "compute_embeddings_for_documents", fn)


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


def test_short_embedding_list_returns_false(conn, monkeypatch):
    """Fewer computed vectors than documents: the uncovered item
    must fail the add, not be stored without a vector."""
    _patch_compute(monkeypatch, lambda self, name, docs: [[0.1, 0.2]])
    assert conn.add_items("docs", documents=["alpha", "beta"]) is False
    assert conn.count_collection("docs") == 0


def test_success_stores_computed_vectors(conn, monkeypatch):
    _patch_compute(monkeypatch, lambda self, name, docs: [[1.0, 0.0] for _ in docs])
    assert conn.add_items("docs", documents=["alpha", "beta"]) is True
    assert conn.count_collection("docs") == 2
