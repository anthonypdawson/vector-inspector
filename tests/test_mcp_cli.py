"""Tests for the MCP server command-line entry point (mcp/cli.py).

The CLI parses ``--connection`` specs, loads saved profiles, and
serves over stdio. These tests stub ``create_server`` (imported by
``main()`` from the server module) and point the profile stores at
empty temp files, so nothing touches the real keychain, profiles,
or network. Run with ``--noconftest`` in Qt-free environments, like
the other MCP test modules.
"""

from __future__ import annotations

import runpy
import sys

import pytest

from vector_inspector.mcp import cli
from vector_inspector.mcp import server as server_module


class FakeServer:
    """Stand-in for the MCP server object: records run() calls."""

    def __init__(self):
        self.run_calls: list[dict] = []

    def run(self, **kwargs):
        self.run_calls.append(kwargs)


@pytest.fixture
def fake_server(monkeypatch, tmp_path):
    """Replace server.create_server with a recorder; isolate stores."""
    monkeypatch.setenv("VI_MCP_PROFILES_PATH", str(tmp_path / "mcp.json"))
    monkeypatch.setenv("VI_GUI_PROFILES_PATH", str(tmp_path / "gui.json"))
    server = FakeServer()
    calls: list[dict] = []

    def fake_create_server(configs, read_only=False, profiles=None, mcp_connections=None):
        calls.append(
            {
                "configs": configs,
                "read_only": read_only,
                "profiles": profiles,
                "mcp_connections": mcp_connections,
            }
        )
        return server

    monkeypatch.setattr(server_module, "create_server", fake_create_server)
    return server, calls


def test_version_flag_exits_zero(capsys):
    from vector_inspector import __version__

    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_invalid_log_level_rejected_by_argparse():
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--log-level", "bogus"])
    assert excinfo.value.code == 2


def test_unparseable_spec_exits_2_with_message(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--connection", "x@bogus?path=/tmp"])
    assert excinfo.value.code == 2
    assert "bogus" in capsys.readouterr().err


def test_no_connections_still_serves_with_warning(fake_server, caplog):
    server, calls = fake_server
    with caplog.at_level("WARNING"):
        cli.main([])
    assert server.run_calls == [{"transport": "stdio"}]
    assert calls[0]["configs"] == {}
    assert "No connections configured" in caplog.text


def test_connection_spec_is_forwarded(fake_server):
    server, calls = fake_server
    cli.main(["--connection", "local@lancedb?path=/tmp/db"])
    assert server.run_calls == [{"transport": "stdio"}]
    assert calls[0]["read_only"] is False
    assert list(calls[0]["configs"]) == ["local"]
    assert calls[0]["configs"]["local"].provider == "lancedb"
    assert calls[0]["profiles"] is not None
    assert calls[0]["mcp_connections"] is not None


def test_read_only_flag_is_forwarded(fake_server):
    _server, calls = fake_server
    cli.main(["--read-only", "--connection", "local@lancedb?path=/tmp/db"])
    assert calls[0]["read_only"] is True


def test_keyboard_interrupt_during_run_is_clean(fake_server):
    server, _calls = fake_server

    def interrupting_run(**kwargs):
        raise KeyboardInterrupt

    server.run = interrupting_run
    cli.main(["--connection", "local@lancedb?path=/tmp/db"])  # must not raise


def test_main_module_entrypoint_version(monkeypatch):
    """``python -m vector_inspector.mcp --version`` reaches cli.main."""
    monkeypatch.setattr(sys, "argv", ["vector-inspector-mcp", "--version"])
    with pytest.raises(SystemExit) as excinfo:
        runpy.run_module("vector_inspector.mcp", run_name="__main__")
    assert excinfo.value.code == 0


def test_package_level_create_server_proxy():
    """vector_inspector.mcp.create_server lazily builds a real server."""
    from vector_inspector.mcp import create_server

    server = create_server([])
    assert hasattr(server, "run")
