"""Edge-case tests for the MCP config/profile stores.

Covers the keychain read/write/delete matrix in ``mcp/config.py``
(with a fake ``keyring`` module — no real keychain is touched) and
the malformed-file handling in ``mcp/profiles.py``. The happy paths
live in ``test_mcp_config.py`` / ``test_mcp_profiles.py``.

Run with ``--noconftest`` in Qt-free environments, like the other
MCP test modules.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from vector_inspector.mcp import profiles as profiles_module
from vector_inspector.mcp.config import (
    ConnectionConfig,
    delete_keychain_credentials,
    parse_connection_spec,
    parse_connection_specs,
    read_keychain_credentials,
    write_keychain_credentials,
)
from vector_inspector.mcp.profiles import GuiProfiles, McpConnections, append_mcp_connection


class FakeKeyring:
    """In-memory keyring module double."""

    def __init__(self, stored=None, exc: Exception | None = None):
        self.stored = stored
        self.exc = exc
        self.writes: dict[tuple[str, str], str] = {}
        self.deleted: list[tuple[str, str]] = []

    def get_password(self, service, username):
        if self.exc is not None:
            raise self.exc
        return self.stored

    def set_password(self, service, username, password):
        if self.exc is not None:
            raise self.exc
        self.writes[(service, username)] = password

    def delete_password(self, service, username):
        if self.exc is not None:
            raise self.exc
        self.deleted.append((service, username))


@pytest.fixture
def keyring(monkeypatch):
    fake = FakeKeyring()
    monkeypatch.setitem(sys.modules, "keyring", fake)
    return fake


# ---------------------------------------------------------------------------
# Keychain reads
# ---------------------------------------------------------------------------


def test_read_keychain_round_trip(keyring):
    keyring.stored = json.dumps({"api_key": "k", "other": "v"})
    assert read_keychain_credentials("p1") == {"api_key": "k", "other": "v"}


def test_read_keychain_missing_entry(keyring):
    keyring.stored = None
    assert read_keychain_credentials("p1") is None


def test_read_keychain_non_json(keyring):
    keyring.stored = "not json {"
    assert read_keychain_credentials("p1") is None


def test_read_keychain_non_object_json(keyring):
    keyring.stored = '["api_key"]'
    assert read_keychain_credentials("p1") is None


def test_read_keychain_backend_error(keyring):
    keyring.exc = RuntimeError("keychain locked")
    assert read_keychain_credentials("p1") is None


def test_read_keychain_module_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)
    assert read_keychain_credentials("p1") is None


# ---------------------------------------------------------------------------
# Keychain writes and deletes
# ---------------------------------------------------------------------------


def test_write_keychain_success(keyring):
    assert write_keychain_credentials("p1", {"api_key": "k"}) is True
    (service, username), payload = next(iter(keyring.writes.items()))
    assert service == "vector-inspector"
    assert username == "profile:p1"
    assert json.loads(payload) == {"api_key": "k"}


def test_write_keychain_backend_error(keyring):
    keyring.exc = RuntimeError("keychain locked")
    assert write_keychain_credentials("p1", {"api_key": "k"}) is False


def test_write_keychain_module_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)
    assert write_keychain_credentials("p1", {"api_key": "k"}) is False


def test_delete_keychain_success(keyring):
    assert delete_keychain_credentials("p1") is True
    assert keyring.deleted == [("vector-inspector", "profile:p1")]


def test_delete_keychain_backend_error(keyring):
    keyring.exc = RuntimeError("keychain locked")
    assert delete_keychain_credentials("p1") is False


def test_delete_keychain_module_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)
    assert delete_keychain_credentials("p1") is False


# ---------------------------------------------------------------------------
# Credential resolution and spec parsing edges
# ---------------------------------------------------------------------------


def test_resolve_credentials_unavailable_field():
    cfg = ConnectionConfig(name="x", provider="chromadb", params={}, credential_fields=("api_key",))
    with pytest.raises(ValueError, match="is not available"):
        cfg.resolve_credentials()


def test_parse_spec_empty_key_rejected():
    with pytest.raises(ValueError, match="empty key"):
        parse_connection_spec("x@chromadb?=v")


def test_parse_specs_skips_blank_entries():
    configs = parse_connection_specs(["", "   ", "a@chromadb?path=/tmp/db"])
    assert list(configs) == ["a"]


# ---------------------------------------------------------------------------
# Profile store edges
# ---------------------------------------------------------------------------


def test_gui_profiles_skips_non_dict_entries(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(
        json.dumps(
            {
                "profiles": [
                    42,
                    "junk",
                    {
                        "name": "ok",
                        "provider": "chromadb",
                        "config": {"path": "/tmp/db"},
                        "id": "p1",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    configs = GuiProfiles(path).load()
    assert list(configs) == ["ok"]


def test_mcp_connections_skips_non_dict_and_duplicate_entries(tmp_path):
    path = tmp_path / "mcp.json"
    entry = {"name": "a", "provider": "chromadb", "config": {"path": "/tmp/db"}}
    path.write_text(json.dumps({"connections": [42, entry, dict(entry)]}), encoding="utf-8")
    configs = McpConnections(path).load()
    assert list(configs) == ["a"]  # first wins; the duplicate is skipped


def test_mcp_connections_unreadable_file_loads_empty(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    entry = {"name": "a", "provider": "chromadb", "config": {"path": "/tmp/db"}}
    path.write_text(json.dumps({"connections": [entry]}), encoding="utf-8")
    store = McpConnections(path)
    real_read_text = Path.read_text

    def flaky(self, *args, **kwargs):
        if self == store.path:
            raise OSError("gone")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky)
    assert store.load() == {}


def test_append_refuses_malformed_existing_file(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"connections": {"not": "a list"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="malformed"):
        append_mcp_connection(path, {"name": "a", "provider": "chromadb", "config": {}})


def test_append_write_failure_keeps_original_and_cleans_temp(tmp_path, monkeypatch):
    path = tmp_path / "mcp.json"
    original = json.dumps({"connections": []})
    path.write_text(original, encoding="utf-8")

    def broken_replace(*args, **kwargs):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError, match="replace failed"):
        append_mcp_connection(path, {"name": "a", "provider": "chromadb", "config": {}})
    assert path.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob(".connections-*")) == []  # temp file removed


def test_append_cleanup_failure_still_propagates_original_error(tmp_path, monkeypatch):
    """If the temp-file cleanup also fails, the original write error
    is the one that propagates (the cleanup failure is swallowed)."""
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"connections": []}), encoding="utf-8")

    def broken_replace(*args, **kwargs):
        raise OSError("replace failed")

    def broken_unlink(*args, **kwargs):
        raise OSError("unlink failed")

    monkeypatch.setattr(os, "replace", broken_replace)
    monkeypatch.setattr(os, "unlink", broken_unlink)
    with pytest.raises(OSError, match="replace failed"):
        append_mcp_connection(path, {"name": "a", "provider": "chromadb", "config": {}})


def test_profiles_module_uses_atomic_append(tmp_path):
    """Sanity: a normal append round-trips through McpConnections."""
    path = tmp_path / "mcp.json"
    append_mcp_connection(path, {"name": "a", "provider": "chromadb", "config": {}})
    assert list(McpConnections(path).load()) == ["a"]
    assert profiles_module.SUPPORTED_PROVIDERS  # module surface intact
