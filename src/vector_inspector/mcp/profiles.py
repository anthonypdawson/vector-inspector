"""Connection stores: the GUI profiles file and the MCP connections file.

The GUI stores profiles in ``~/.vector-inspector/profiles.json`` —
one entry per saved connection with its name, provider, non-secret
config (host, port, path, ...), and the names of its credential
fields. The credential *values* live in the OS keychain, never in
this file (see :func:`vector_inspector.mcp.config.read_keychain_credentials`).

The MCP server reads that file so a connection configured once in
the GUI is usable here without duplicating it in a launch spec.
``GuiProfiles.load`` re-reads only when the file's mtime changes, so
a profile saved in the GUI mid-session is picked up by the next tool
call — no server restart. The MCP server writes the GUI file only
on an explicit ``save_to="gui"`` request: the GUI rewrites it
wholesale from memory, so an MCP append could be silently
clobbered by a later GUI save while the GUI is open.

Connections the agent creates itself go to the MCP-owned store,
``~/.vector-inspector/mcp-connections.json`` (see
:class:`McpConnections`), which uses the same entry discipline
plus the stored ``secret_env`` mapping. ``vi_create_connection``
saves there by default; ``save_to="session"`` keeps a connection
session-only. Both stores load with mtime caching, so a connection
saved mid-session is usable without restarting.

The GUI's ``ProfileService`` cannot be reused here: it is a Qt
``QObject`` and this module must stay importable without Qt.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

from vector_inspector.mcp.config import DEFAULT_ENV_VARS, SUPPORTED_PROVIDERS, ConnectionConfig

logger = logging.getLogger(__name__)

DEFAULT_PROFILES_PATH = Path.home() / ".vector-inspector" / "profiles.json"
DEFAULT_MCP_CONNECTIONS_PATH = Path.home() / ".vector-inspector" / "mcp-connections.json"


class GuiProfiles:
    """GUI profiles file, with mtime caching."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else DEFAULT_PROFILES_PATH
        self._mtime: float | None = None
        self._configs: dict[str, ConnectionConfig] = {}

    def load(self) -> dict[str, ConnectionConfig]:
        """Return profile configs keyed by name.

        Returns the cached configs when the file has not changed,
        and an empty dict when the file does not exist (yet) or is
        unreadable. A profile is skipped (with a warning) when it
        has no name, an unknown provider, or no config.
        """
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return {}
        if mtime == self._mtime:
            return self._configs
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Could not read GUI profiles from %s: %s", self.path, exc)
            return {}
        configs: dict[str, ConnectionConfig] = {}
        for profile in data.get("profiles", []) if isinstance(data, dict) else []:
            if not isinstance(profile, dict):
                continue
            name = profile.get("name")
            provider = profile.get("provider")
            config = profile.get("config")
            if not name or not provider or not isinstance(config, dict):
                logger.warning("Skipping malformed GUI profile: %r", profile.get("id") or profile.get("name"))
                continue
            if provider not in SUPPORTED_PROVIDERS:
                logger.warning("Skipping GUI profile %r: unknown provider %r", name, provider)
                continue
            if name in configs:
                logger.warning("Skipping GUI profile %r: duplicate name, keeping the first", name)
                continue
            credential_fields = tuple(profile.get("credential_fields") or [])
            secret_env = {
                field: DEFAULT_ENV_VARS[(provider, field)]
                for field in credential_fields
                if (provider, field) in DEFAULT_ENV_VARS
            }
            configs[name] = ConnectionConfig(
                name=name,
                provider=provider,
                params=dict(config),
                secret_env=secret_env,
                credential_fields=credential_fields,
                profile_id=profile.get("id"),
            )
        self._mtime = mtime
        self._configs = configs
        return configs


def load_profiles(path: str | Path | None = None) -> dict[str, ConnectionConfig]:
    """One-shot read of the GUI profiles file (no caching)."""
    return GuiProfiles(path).load()


def _append_entry(path: str | Path, entry: dict, list_key: str) -> None:
    """Append one entry under ``list_key`` in a JSON store file, atomically.

    ``entry`` must contain non-secret values only — credential
    *values* belong in the OS keychain (see
    ``config.write_keychain_credentials``), never in this entry.

    Existing entries and other top-level keys are preserved. The
    write goes to a sibling temp file and is ``os.replace``d into
    place, so a crash mid-write cannot leave a truncated file.

    Raises:
        ValueError: If the existing file is unreadable/malformed
            (refusing to overwrite it) or an entry with the same
            name already exists under ``list_key``.
        OSError: If the file cannot be written.
    """
    target = Path(path)
    data: dict = {list_key: []}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Refusing to update unreadable connections file {target}: {exc}") from exc
        if not isinstance(loaded, dict) or not isinstance(loaded.get(list_key, []), list):
            raise ValueError(f"Refusing to update malformed connections file {target}")
        data = loaded
    entries = data.setdefault(list_key, [])
    name = entry.get("name")
    if any(isinstance(item, dict) and item.get("name") == name for item in entries):
        raise ValueError(f"A connection named '{name}' already exists in {target}")
    entries.append(entry)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".connections-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def append_profile(path: str | Path, profile: dict) -> None:
    """Append one entry in the GUI profile shape to a profiles file."""
    _append_entry(path, profile, "profiles")


def append_mcp_connection(path: str | Path, connection: dict) -> None:
    """Append one entry to the MCP connections file (``connections`` list)."""
    _append_entry(path, connection, "connections")


class McpConnections:
    """MCP-owned connections file (``mcp-connections.json``), with mtime caching.

    Entries carry ``id`` (keychain lookup id), ``name``, ``provider``,
    non-secret ``config``, ``credential_fields``, and ``secret_env``
    (field name -> environment variable). Unlike GUI profiles, the
    env mapping is stored rather than guessed, because an agent may
    register a credential under a variable name the GUI never used.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else DEFAULT_MCP_CONNECTIONS_PATH
        self._mtime: float | None = None
        self._configs: dict[str, ConnectionConfig] = {}

    def load(self) -> dict[str, ConnectionConfig]:
        """Return MCP connection configs keyed by name.

        Same contract as :meth:`GuiProfiles.load`: cached unless the
        file's mtime changed; empty when missing/unreadable; malformed
        entries skipped with a warning.
        """
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return {}
        if mtime == self._mtime:
            return self._configs
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Could not read MCP connections from %s: %s", self.path, exc)
            return {}
        configs: dict[str, ConnectionConfig] = {}
        for entry in data.get("connections", []) if isinstance(data, dict) else []:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            provider = entry.get("provider")
            config = entry.get("config")
            if not name or not provider or not isinstance(config, dict):
                logger.warning("Skipping malformed MCP connection: %r", entry.get("id") or entry.get("name"))
                continue
            if provider not in SUPPORTED_PROVIDERS:
                logger.warning("Skipping MCP connection %r: unknown provider %r", name, provider)
                continue
            if name in configs:
                logger.warning("Skipping MCP connection %r: duplicate name, keeping the first", name)
                continue
            credential_fields = tuple(entry.get("credential_fields") or [])
            secret_env = {
                field: DEFAULT_ENV_VARS[(provider, field)]
                for field in credential_fields
                if (provider, field) in DEFAULT_ENV_VARS
            }
            stored_env = entry.get("secret_env")
            if isinstance(stored_env, dict):
                secret_env.update({str(k): str(v) for k, v in stored_env.items()})
            configs[name] = ConnectionConfig(
                name=name,
                provider=provider,
                params=dict(config),
                secret_env=secret_env,
                credential_fields=credential_fields,
                profile_id=entry.get("id"),
            )
        self._mtime = mtime
        self._configs = configs
        return configs


def load_mcp_connections(path: str | Path | None = None) -> dict[str, ConnectionConfig]:
    """One-shot read of the MCP connections file (no caching)."""
    return McpConnections(path).load()
