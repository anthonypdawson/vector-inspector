"""Vector Inspector MCP server: the provider layer as MCP tools.

One server, one tool surface, any supported vector database. Tools
are named once (``vi_*``) and take a ``connection`` name; connections
come from launch specs (see ``config.py``) and from the desktop
GUI's saved profiles (see ``profiles.py``), and open lazily on
first use, staying open for the server's lifetime. A profile saved
in the GUI mid-session is usable without restarting the server.
``vi_create_connection`` can also register a brand-new connection:
saved by default to the MCP-owned ``mcp-connections.json``
(secrets to the OS keychain only), session-only with
``save_to="session"``, or — only on explicit request — saved to
the GUI's ``profiles.json`` with ``save_to="gui"``.

Safety rules (PRD):
- stdio only; never ``print()`` to stdout — logging goes to stderr.
- Telemetry is forced off in this process (see
  :func:`disable_telemetry`): the telemetry service defaults to
  enabled when its setting is unset, and ``VI_NO_TELEMETRY=1`` alone
  does not cover the ``log_tracked_error`` path the provider layer
  uses, so the send path is neutralised in-process.
- ``--read-only`` blocks all mutating tools.
- ``vi_get_items`` pages with a capped limit; no unbounded dumps.
- No secrets ever appear in tool output.
- Filters (``where``) are provider-native and passed raw.
"""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import uuid
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from vector_inspector import __version__
from vector_inspector.core.connections import get_connection_class
from vector_inspector.core.connections.base_connection import VectorDBConnection
from vector_inspector.core.provider_factory import ProviderFactory
from vector_inspector.mcp.config import (
    DEFAULT_ENV_VARS,
    PROVIDER_EXTRAS,
    SECRET_PARAMS,
    SUPPORTED_PROVIDERS,
    ConnectionConfig,
    delete_keychain_credentials,
    write_keychain_credentials,
)
from vector_inspector.mcp.profiles import (
    GuiProfiles,
    McpConnections,
    append_mcp_connection,
    append_profile,
)
from vector_inspector.services.file_ingestion_service import (
    _chunk_text as _chunk_ingest_text,
)
from vector_inspector.services.file_ingestion_service import _extract_text

logger = logging.getLogger(__name__)

# vi_get_items paging guard: never return more than this many items
# in one call, however large the limit the agent asks for.
MAX_ITEMS_PER_CALL = 100
DEFAULT_ITEMS_PER_CALL = 50

# Mutating tools, blocked by --read-only.
MUTATING_TOOLS = frozenset(
    {
        "vi_add_items",
        "vi_update_items",
        "vi_delete_items",
        "vi_create_collection",
        "vi_delete_collection",
        "vi_create_connection",
        "vi_create_database",
        "vi_ingest_files",
    }
)

# vi_ingest_files: chunk_chars=0 falls back to one truncated
# document per file of this many characters (the embedding model
# truncates further); the default chunks paragraph-aware, like the
# GUI ingestion service.
_INGEST_SINGLE_DOC_CHARS = 6000
_INGEST_MAX_FAILED_REPORTED = 20

# Providers whose databases are local files/directories: creating a
# database means creating it at a path (connecting creates it there).
_EMBEDDED_PROVIDERS = frozenset({"chromadb", "lancedb"})

_SECRET_KEY_PARTS = ("api_key", "apikey", "password", "passwd", "token", "secret")


def disable_telemetry() -> None:
    """Neutralise telemetry for this process.

    ``TelemetryService.is_enabled()`` defaults to True when the
    ``telemetry.enabled`` setting is unset, and ``VI_NO_TELEMETRY=1``
    is only honoured by the desktop CLI's launch path — it does not
    cover the ``log_tracked_error`` -> ``TelemetryService.send_event``
    path used throughout the provider layer. Replacing ``send_event``
    with a no-op is process-local, touches no user settings, and
    guarantees an agent tool can never phone home.
    """
    try:
        from vector_inspector.services.telemetry_service import TelemetryService

        def _no_op_send_event(event_name: str, payload: dict) -> None:
            return None

        TelemetryService.send_event = staticmethod(_no_op_send_event)  # type: ignore[method-assign]
        logger.info("Telemetry disabled for MCP server process")
    except Exception as exc:  # pragma: no cover - defensive; telemetry import is local-only
        logger.warning("Could not disable telemetry: %s", exc)


def _strip_secrets(value: Any) -> Any:
    """Recursively remove secret-like keys from tool output."""
    if isinstance(value, dict):
        return {
            k: _strip_secrets(v) for k, v in value.items() if not any(part in k.lower() for part in _SECRET_KEY_PARTS)
        }
    if isinstance(value, list):
        return [_strip_secrets(v) for v in value]
    return value


def _to_json(payload: Any) -> str:
    """Serialize a tool result; never leaks secrets, never fails on odd types."""
    return json.dumps(_strip_secrets(payload), default=str, indent=2)


def _embedding_error_message(exc: BaseException) -> str | None:
    """Return the PRD's clear message if this is a missing-embedding-model failure."""
    text = f"{type(exc).__name__}: {exc}".lower()
    if "embedding" in text or isinstance(exc, ImportError | ModuleNotFoundError):
        return (
            "Text search needs an embedding model, and none is available: "
            "install sentence-transformers (pip install "
            "vector-inspector[embeddings]) or pass query_embeddings "
            "(raw vectors) instead of query_texts. "
            f"Underlying error: {exc}"
        )
    return None


def _existing_ingest_ids(conn: Any, collection: str, candidate_ids: list[str]) -> tuple[int, list[str]]:
    """(matched_count, ids_to_delete) for *candidate_ids* already present.

    Direct id lookup, not a metadata query: some providers ignore
    ``where`` filters in ``get_all_items`` (LanceDB does), which
    would make hash-keyed dedup counts meaningless. LanceDB's
    ``get_items`` also omits the ``ids`` key from its result, so
    the matched count falls back to the documents returned, and
    deletion falls back to the candidate ids (deleting an absent
    id is a no-op for every provider).
    """
    try:
        results = conn.get_items(collection, candidate_ids)
    except Exception as exc:
        logger.warning("Ingest dedup lookup failed: %s", exc)
        return 0, []
    results = results or {}
    returned_ids = [str(item_id) for item_id in (results.get("ids") or [])]
    if returned_ids:
        return len(returned_ids), returned_ids
    matched = len(results.get("documents") or [])
    return matched, list(candidate_ids) if matched else []


def _delete_ingest_ids(conn: Any, collection: str, ids: list[str]) -> None:
    """Best-effort deletion of chunk ids. Failures logged and swallowed."""
    if not ids:
        return
    try:
        conn.delete_items(collection, ids=ids)
    except Exception as exc:
        logger.warning("Best-effort ingest chunk cleanup failed: %s", exc)


def _delete_ingest_by_file_path(conn: Any, collection: str, file_path: str) -> None:
    """Best-effort deletion of every chunk stored for one file path.

    Removes stale versions of a file whose content changed (new
    hash, same path), which hash-keyed cleanup cannot see. Scans
    item metadata in Python because provider-side ``where``
    filtering is not reliable across providers.
    """
    try:
        results = conn.get_all_items(collection, limit=10000) or {}
        ids = results.get("ids", [])
        metadatas = results.get("metadatas", [])
        stale = [
            item_id
            for item_id, meta in zip(ids, metadatas, strict=False)
            if isinstance(meta, dict) and meta.get("file_path") == file_path
        ]
        _delete_ingest_ids(conn, collection, stale)
    except Exception as exc:
        logger.warning("Best-effort stale-chunk cleanup failed for %s: %s", file_path, exc)


def _ingest_pattern_matches(path: Path, patterns: list[str]) -> bool:
    """True when any pattern matches the file name or its full posix path."""
    return any(fnmatch(path.name, pattern) or fnmatch(path.as_posix(), pattern) for pattern in patterns)


def _expand_ingest_paths(
    paths: list[str],
    recursive: bool,
    git_tracked_only: bool,
    failures: list[dict[str, str]],
) -> list[Path]:
    """Expand ingest paths (files/directories) into a sorted, de-duplicated file list.

    Missing paths and git failures are recorded in ``failures`` and
    skipped, never raised — one bad path should not sink the ingest.
    ``.git`` internals are always pruned from directory walks. With
    ``git_tracked_only``, directories expand through ``git ls-files``
    instead of the filesystem walk (explicitly listed files are
    always included regardless).
    """
    candidates: list[Path] = []
    for raw in paths:
        given = Path(raw).expanduser()
        if not given.exists():
            failures.append({"path": raw, "error": "not found"})
            continue
        resolved = given.resolve()
        if resolved.is_file():
            candidates.append(resolved)
            continue
        if not resolved.is_dir():
            failures.append({"path": raw, "error": "not a file or directory"})
            continue
        if git_tracked_only:
            try:
                proc = subprocess.run(
                    ["git", "-C", str(resolved), "ls-files"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                failures.append({"path": raw, "error": f"git ls-files failed: {exc}"})
                continue
            if proc.returncode != 0:
                failures.append({"path": raw, "error": f"git ls-files failed: {proc.stderr.strip()[:200]}"})
                continue
            candidates.extend((resolved / line).resolve() for line in proc.stdout.splitlines() if line)
            continue
        found = resolved.rglob("*") if recursive else resolved.glob("*")
        for entry in found:
            if not entry.is_file():
                continue
            if ".git" in entry.relative_to(resolved).parts:
                continue
            candidates.append(entry.resolve())
    return sorted(set(candidates), key=str)


class ConnectionRegistry:
    """Named connections, opened lazily and kept for the server lifetime.

    Name precedence: launch specs and session registrations
    (``configs``) win, then the MCP-owned connections file
    (``mcp_connections``), then GUI profiles (``profiles``). Both
    file stores are re-read whenever a name is looked up, so a
    connection saved mid-session — in the GUI or by
    ``vi_create_connection`` — is usable without restarting.
    """

    def __init__(
        self,
        configs: dict[str, ConnectionConfig],
        read_only: bool = False,
        profiles: GuiProfiles | None = None,
        mcp_connections: McpConnections | None = None,
    ):
        self._configs = dict(configs)
        self._connections: dict[str, VectorDBConnection] = {}
        self.read_only = read_only
        self._profiles = profiles
        self._profile_configs: dict[str, ConnectionConfig] = {}
        self._mcp_connections = mcp_connections
        self._mcp_configs: dict[str, ConnectionConfig] = {}

    def _refresh_mcp_connections(self) -> None:
        """Re-read the MCP connections file, keeping launch/session specs on conflicts."""
        if self._mcp_connections is None:
            return
        fresh = self._mcp_connections.load()
        self._mcp_configs = {name: cfg for name, cfg in fresh.items() if name not in self._configs}

    def _refresh_profiles(self) -> None:
        """Re-read GUI profiles, keeping launch/session and MCP connections on conflicts."""
        if self._profiles is None:
            return
        fresh = self._profiles.load()
        taken = set(self._configs) | set(self._mcp_configs)
        self._profile_configs = {name: cfg for name, cfg in fresh.items() if name not in taken}

    def _refresh_stores(self) -> None:
        self._refresh_mcp_connections()
        self._refresh_profiles()

    @property
    def names(self) -> list[str]:
        self._refresh_stores()
        return sorted(set(self._configs) | set(self._mcp_configs) | set(self._profile_configs))

    def _config_for(self, name: str) -> ConnectionConfig | None:
        if name in self._configs:
            return self._configs[name]
        self._refresh_stores()
        return self._mcp_configs.get(name) or self._profile_configs.get(name)

    def list_connections(self) -> list[dict[str, Any]]:
        """Metadata for every available connection. Never includes secrets or config values."""
        entries = []
        for name in self.names:
            cfg = self._configs.get(name) or self._mcp_configs.get(name) or self._profile_configs.get(name)
            if cfg is None:  # pragma: no cover - names and configs are built together
                continue
            if name in self._configs:
                source = "launch"
            elif name in self._mcp_configs:
                source = "mcp"
            else:
                source = "profile"
            entries.append(
                {
                    "name": name,
                    "provider": cfg.provider,
                    "source": source,
                    "credential_fields": list(cfg.credential_fields or cfg.secret_env),
                    "connected": name in self._connections,
                }
            )
        return entries

    def require_writable(self, tool: str) -> None:
        if self.read_only:
            raise ToolError(
                f"Server is running in read-only mode; {tool} is blocked. Restart without --read-only to allow writes."
            )

    def register_config(self, cfg: ConnectionConfig) -> None:
        """Register a session connection config; rejects duplicate names."""
        if cfg.name in self.names:
            raise ToolError(
                f"A connection named '{cfg.name}' already exists. "
                "Choose a different name, or use the existing connection."
            )
        self._configs[cfg.name] = cfg

    def unregister_config(self, name: str) -> None:
        """Drop a session config (and its live connection, if open). Used to roll back a failed registration."""
        self.detach_config(name)
        conn = self._connections.pop(name, None)
        if conn is not None:
            try:
                conn.disconnect()
            except Exception as exc:
                logger.warning("Error disconnecting rolled-back connection '%s': %s", name, exc)

    def detach_config(self, name: str) -> None:
        """Drop only the in-memory config, keeping any live connection.

        Used after a persisted registration: the config moves to the
        MCP connections file (found via ``_config_for`` on the next
        lookup) while the already-open connection stays cached.
        """
        self._configs.pop(name, None)

    def get(self, name: str) -> VectorDBConnection:
        """Return the live connection, opening it on first use.

        A failed connect is not cached: the next call retries.
        """
        cfg = self._config_for(name)
        if cfg is None:
            known = ", ".join(self.names) or "(none configured)"
            raise ToolError(f"Unknown connection '{name}'. Configured connections: {known}.")
        if name not in self._connections:
            try:
                credentials = cfg.resolve_credentials()
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            try:
                conn = ProviderFactory.create(cfg.provider, cfg.factory_config(), credentials)
            except (ImportError, ValueError) as exc:
                raise ToolError(f"Cannot create connection '{name}' ({cfg.provider}): {exc}") from exc
            try:
                if not conn.connect():
                    raise ToolError(
                        f"Connection '{name}' ({cfg.provider}) failed to connect; check its path/host and credentials."
                    )
            except ToolError:
                raise
            except Exception as exc:
                raise ToolError(f"Connection '{name}' ({cfg.provider}) failed to connect: {exc}") from exc
            # Mirror the GUI's ConnectionInstance: the connection
            # carries its profile name so per-collection embedding
            # model settings (SettingsService) resolve over MCP too.
            conn.profile_name = name  # type: ignore[attr-defined]
            self._connections[name] = conn
        return self._connections[name]

    def close_all(self) -> None:
        for name, conn in list(self._connections.items()):
            try:
                conn.disconnect()
            except Exception as exc:
                logger.warning("Error disconnecting '%s': %s", name, exc)
        self._connections.clear()


def create_server(
    configs: dict[str, ConnectionConfig] | None = None,
    read_only: bool = False,
    profiles: GuiProfiles | None = None,
    mcp_connections: McpConnections | None = None,
) -> MCPServer:
    """Build the MCP server for the given named connections.

    ``configs`` are the launch specs and win on name conflicts,
    then ``mcp_connections`` (the MCP-owned connections file),
    then ``profiles`` (the GUI profiles). Both file stores are
    re-read on demand, so connections saved mid-session are
    usable without restarting.
    """
    disable_telemetry()
    registry = ConnectionRegistry(
        configs or {}, read_only=read_only, profiles=profiles, mcp_connections=mcp_connections
    )
    mcp = MCPServer(
        name="vector-inspector",
        title="Vector Inspector",
        description=(
            "Inspect, search, and manage vector databases "
            "(ChromaDB, Qdrant, Pinecone, LanceDB, pgvector, Weaviate, "
            "Milvus) through one tool surface."
        ),
        version=__version__,
    )

    @mcp.tool()
    def vi_list_providers() -> str:
        """List supported providers and whether each client's library is installed."""
        providers = []
        for provider in SUPPORTED_PROVIDERS:
            try:
                get_connection_class(provider)
                providers.append({"provider": provider, "installed": True, "extra": PROVIDER_EXTRAS[provider]})
            except ImportError:
                providers.append(
                    {
                        "provider": provider,
                        "installed": False,
                        "extra": PROVIDER_EXTRAS[provider],
                        "install_hint": f"pip install vector-inspector[{PROVIDER_EXTRAS[provider]}]",
                    }
                )
        return _to_json({"providers": providers})

    @mcp.tool()
    def vi_list_connections() -> str:
        """List every connection the server can use: launch specs plus GUI profiles.

        Use this to discover what to connect to, and to switch
        between connections — every other tool takes the connection
        name per call. Never includes secrets or config values.
        """
        return _to_json({"connections": registry.list_connections()})

    @mcp.tool()
    def vi_connect(connection: str) -> str:
        """Open a named connection (or confirm it is already open).

        Connections also open lazily on first use by any other tool;
        this tool exists to surface connection errors early. Never
        returns credentials.
        """
        conn = registry.get(connection)
        return _to_json(
            {
                "connection": connection,
                "connected": conn.is_connected,
                "info": conn.get_connection_info(),
            }
        )

    @mcp.tool()
    def vi_create_connection(
        name: str,
        provider: str,
        config: dict | None = None,
        credentials: dict | None = None,
        save_to: str = "mcp",
    ) -> str:
        """Register a new connection and connect it, so the other tools can use it in this session.

        ``config`` holds the provider's non-secret fields (``type``,
        ``path``, ``host``, ``port``, ... — the same fields a GUI
        profile stores). Secret values go in ``credentials``, never
        in ``config``, and are never echoed back.

        ``save_to`` chooses where the saved connection lives:
        ``"mcp"`` (default) writes the MCP-owned connections file
        (``mcp-connections.json``: non-secret fields, credential
        field names, and env var names only); ``"gui"`` writes an
        entry in the GUI's own shape to ``profiles.json`` so it
        shows up in the desktop app — note the GUI rewrites that
        file wholesale from memory on save, so an entry appended
        while the GUI holds unsaved state can be clobbered;
        ``"session"`` writes nothing and the connection exists
        only for this server process's lifetime. Saved credentials
        go to the OS keychain the way the GUI stores them, never
        into either file. If saving fails, nothing is saved and
        the connection is not registered. Blocked in read-only mode.
        """
        registry.require_writable("vi_create_connection")
        name = (name or "").strip()
        if not name:
            raise ToolError("vi_create_connection needs a non-empty connection name.")
        if provider not in SUPPORTED_PROVIDERS:
            raise ToolError(f"Unknown provider '{provider}'. Supported providers: {', '.join(SUPPORTED_PROVIDERS)}.")
        if save_to not in ("mcp", "gui", "session"):
            raise ToolError(f"Unknown save_to target '{save_to}'. Use 'mcp', 'gui', or 'session'.")
        config = dict(config or {})
        secret_in_config = sorted(SECRET_PARAMS & set(config))
        if secret_in_config:
            raise ToolError(
                f"Config for '{name}' contains credential field(s) {secret_in_config}: "
                "pass secret values in the 'credentials' argument, never in 'config'."
            )
        credentials = {str(key): str(value) for key, value in dict(credentials or {}).items()}
        cfg = ConnectionConfig(
            name=name,
            provider=provider,
            params=config,
            secret_env={
                field_name: DEFAULT_ENV_VARS[(provider, field_name)]
                for field_name in credentials
                if (provider, field_name) in DEFAULT_ENV_VARS
            },
            credential_fields=tuple(credentials),
            credentials=credentials,
        )
        registry.register_config(cfg)
        try:
            # Connect eagerly so bad config/credentials fail here, at
            # registration time, rather than on some later tool call.
            registry.get(name)
        except ToolError:
            registry.unregister_config(name)
            raise

        profile_id: str | None = None
        store = "session"
        if save_to != "session":
            source = registry._mcp_connections if save_to == "mcp" else registry._profiles
            if source is None:
                registry.unregister_config(name)
                label = "MCP connections" if save_to == "mcp" else "GUI profiles"
                raise ToolError(
                    f"This server was started without a {label} source, so the connection "
                    "cannot be saved there. Restart with that source enabled, save to another "
                    "target, or register it session-only with save_to='session'."
                )
            profile_id = str(uuid.uuid4())
            if credentials and not write_keychain_credentials(profile_id, credentials):
                registry.unregister_config(name)
                raise ToolError(
                    f"Connection '{name}' validated but its credentials could not be stored in "
                    "the OS keychain (keyring unavailable or failed), so it was not saved or "
                    "registered. Install/fix a keyring backend, or register session-only "
                    "without credentials."
                )
            entry = {
                "id": profile_id,
                "name": name,
                "provider": provider,
                "config": config,
                "credential_fields": list(credentials),
            }
            if save_to == "mcp":
                entry["secret_env"] = dict(cfg.secret_env)
            try:
                if save_to == "mcp":
                    append_mcp_connection(source.path, entry)
                else:
                    append_profile(source.path, entry)
            except (OSError, ValueError) as exc:
                if credentials:
                    delete_keychain_credentials(profile_id)
                registry.unregister_config(name)
                target_label = "MCP connections file" if save_to == "mcp" else "GUI profiles file"
                raise ToolError(
                    f"Connection '{name}' validated but could not be saved to the {target_label}: "
                    f"{exc} It was not registered."
                ) from exc
            # The config now lives in the chosen file (found via
            # _config_for on the next lookup); the live connection
            # stays cached. Drop the temporary in-memory registration.
            registry.detach_config(name)
            store = "mcp-connections" if save_to == "mcp" else "profiles"

        return _to_json(
            {
                "connection": name,
                "provider": provider,
                "connected": True,
                "persisted": profile_id is not None,
                "store": store,
                "profile_id": profile_id,
                "credential_fields": list(credentials),
            }
        )

    @mcp.tool()
    def vi_create_database(
        connection: str,
        path: str | None = None,
        name: str | None = None,
        vector_size: int | None = None,
        distance: str = "Cosine",
    ) -> str:
        """Create a new database through an existing connection. Blocked in read-only mode.

        Embedded providers (ChromaDB, LanceDB): pass ``path`` — a new
        database is created at that path, the same way connecting to
        a fresh path creates one in the GUI. The new database is not
        registered as a connection; create one with
        ``vi_create_connection`` to use it.

        Server-backed providers (Qdrant, Pinecone, pgvector,
        Weaviate, Milvus): pass ``name`` and ``vector_size``. This
        creates whatever that provider's create operation creates
        through its existing ``create_collection`` semantics (a
        Pinecone index, a pgvector table, a collection, ...), with
        that provider's privilege requirements. If the provider does
        not support the operation, this tool says so plainly.
        """
        registry.require_writable("vi_create_database")
        cfg = registry._config_for(connection)
        if cfg is None:
            # registry.get raises the canonical unknown-connection error.
            registry.get(connection)
        assert cfg is not None  # for type checkers; get() above never returns normally here
        provider = cfg.provider
        conn = registry.get(connection)

        if provider in _EMBEDDED_PROVIDERS:
            if not path:
                raise ToolError(
                    f"{provider} database creation needs a 'path' for the new database "
                    "(creation through an existing connection creates the database at that path)."
                )
            new_config: dict[str, Any] = {"path": path}
            if provider == "chromadb":
                new_config["type"] = "persistent"
            new_conn = ProviderFactory.create(provider, new_config, {})
            try:
                created = new_conn.connect()
            except Exception as exc:
                raise ToolError(f"Creating a {provider} database at '{path}' failed: {exc}") from exc
            finally:
                try:
                    new_conn.disconnect()
                except Exception:
                    pass
            if not created:
                raise ToolError(
                    f"Creating a {provider} database at '{path}' failed: the provider "
                    "reported failure (see server log for detail)."
                )
            return _to_json({"connection": connection, "provider": provider, "created": True, "path": path})

        if not name:
            raise ToolError(
                f"{provider} database creation needs a 'name' (for Pinecone, the index name; "
                "for other server-backed providers, the database/collection name to create)."
            )
        if vector_size is None:
            raise ToolError(
                f"{provider} database creation needs 'vector_size' (the vector dimension "
                "for the new database/index/collection)."
            )
        try:
            ok = conn.create_collection(name, vector_size, distance)
        except NotImplementedError as exc:
            raise ToolError(f"Provider '{provider}' does not support database creation through a connection.") from exc
        except Exception as exc:
            raise ToolError(f"Create database failed on '{connection}' ({name}): {exc}") from exc
        if not ok:
            raise ToolError(
                f"Create database failed on '{connection}' ({name}): the provider reported "
                "failure or does not support this operation (see server log for detail)."
            )
        return _to_json(
            {
                "connection": connection,
                "provider": provider,
                "created": True,
                "name": name,
                "vector_size": vector_size,
                "distance": distance,
            }
        )

    @mcp.tool()
    def vi_list_collections(connection: str) -> str:
        """List collection names on a connection."""
        conn = registry.get(connection)
        try:
            names = conn.list_collections()
        except Exception as exc:
            raise ToolError(f"Could not list collections on '{connection}': {exc}") from exc
        return _to_json({"connection": connection, "collections": names})

    @mcp.tool()
    def vi_collection_info(connection: str, collection: str) -> str:
        """Schema, vector size, distance, item count, and supported filter operators for a collection."""
        conn = registry.get(connection)
        try:
            info = conn.get_collection_info(collection)
        except Exception as exc:
            raise ToolError(f"Could not get info for collection '{collection}' on '{connection}': {exc}") from exc
        if info is None:
            raise ToolError(f"Collection '{collection}' does not exist on connection '{connection}'.")
        try:
            count = conn.count_collection(collection)
        except Exception:
            count = None
        try:
            operators = conn.get_supported_filter_operators()
        except Exception:
            operators = []
        return _to_json(
            {
                "connection": connection,
                "collection": collection,
                "count": count,
                "filter_operators": operators,
                "info": info,
            }
        )

    @mcp.tool()
    def vi_search(
        connection: str,
        collection: str,
        query_texts: list[str] | None = None,
        query_embeddings: list[list[float]] | None = None,
        n_results: int = 10,
        where: dict | None = None,
        where_document: dict | None = None,
    ) -> str:
        """Search a collection by text (embedded server-side) or raw vectors.

        Pass exactly one of query_texts or query_embeddings. Filters
        (where / where_document) are provider-native and passed raw —
        see the server docs for each provider's filter syntax.
        """
        if bool(query_texts) == bool(query_embeddings):
            raise ToolError(
                "vi_search needs exactly one of query_texts or "
                "query_embeddings (got "
                f"{'both' if query_texts and query_embeddings else 'neither'})."
            )
        conn = registry.get(connection)
        try:
            result = conn.query_collection(
                collection,
                query_texts=query_texts,
                query_embeddings=query_embeddings,
                n_results=n_results,
                where=where,
                where_document=where_document,
            )
        except Exception as exc:
            message = _embedding_error_message(exc)
            if message is not None and query_texts:
                raise ToolError(message) from exc
            raise ToolError(f"Search failed on '{connection}/{collection}': {exc}") from exc
        if result is None:
            raise ToolError(
                f"Search returned no result for collection '{collection}' "
                f"on connection '{connection}' (does it exist?)."
            )
        return _to_json({"connection": connection, "collection": collection, "results": result})

    @mcp.tool()
    def vi_get_items(
        connection: str,
        collection: str,
        ids: list[str] | None = None,
        limit: int = DEFAULT_ITEMS_PER_CALL,
        offset: int = 0,
    ) -> str:
        """Fetch items by id, or page through a collection.

        With ids, returns those items. Without ids, pages with limit
        (default 50, capped at 100) and offset — never dumps a whole
        collection in one call.
        """
        conn = registry.get(connection)
        try:
            if ids:
                result = conn.get_items(collection, ids)
                return _to_json({"connection": connection, "collection": collection, "items": result})
            limit = max(1, min(int(limit), MAX_ITEMS_PER_CALL))
            offset = max(0, int(offset))
            result = conn.get_all_items(collection, limit=limit, offset=offset)
        except Exception as exc:
            raise ToolError(f"Could not get items from '{connection}/{collection}': {exc}") from exc
        if result is None:
            raise ToolError(f"Collection '{collection}' does not exist on connection '{connection}'.")
        return _to_json(
            {
                "connection": connection,
                "collection": collection,
                "limit": limit,
                "offset": offset,
                "items": result,
            }
        )

    @mcp.tool()
    def vi_add_items(
        connection: str,
        collection: str,
        documents: list[str],
        metadatas: list[dict] | None = None,
        ids: list[str] | None = None,
        embeddings: list[list[float]] | None = None,
    ) -> str:
        """Add items to a collection. Documents are embedded server-side when no embeddings are given."""
        registry.require_writable("vi_add_items")
        if not documents:
            raise ToolError("vi_add_items needs at least one document.")
        conn = registry.get(connection)
        try:
            ok = conn.add_items(collection, documents, metadatas, ids, embeddings)
        except Exception as exc:
            message = _embedding_error_message(exc)
            if message is not None and not embeddings:
                raise ToolError(message) from exc
            raise ToolError(f"Add failed on '{connection}/{collection}': {exc}") from exc
        if not ok:
            raise ToolError(
                f"Add failed on '{connection}/{collection}': the provider reported failure (see server log for detail)."
            )
        return _to_json({"connection": connection, "collection": collection, "added": len(documents)})

    @mcp.tool()
    def vi_ingest_files(
        connection: str,
        collection: str,
        paths: list[str],
        recursive: bool = True,
        include: list[str] | None = None,
        exclude: list[str] | None = None,
        chunk_chars: int = 1000,
        overwrite: bool = False,
        git_tracked_only: bool = False,
        batch_size: int = 50,
    ) -> str:
        """Ingest files from disk into a collection, embedded server-side. Blocked in read-only mode.

        The server reads the files itself — contents never pass
        through the model — and adds them through the same embed
        path as ``vi_add_items``. ``paths`` may mix files and
        directories; directories expand recursively unless
        ``recursive`` is false. ``include``/``exclude`` are fnmatch
        patterns matched against file name and full path;
        ``exclude`` wins. With ``git_tracked_only``, directories
        expand via ``git ls-files`` instead of the filesystem walk
        (explicitly listed files are always included).

        PDF, DOCX, HTML, and XML files are text-extracted like
        the GUI ingestion service (pypdf / python-docx / tag
        stripping, reused directly); extraction failures are
        reported per file. Other files decode as UTF-8; binary
        and empty files are skipped and counted. Files are
        chunked like the GUI
        ingestion service: split on blank lines, hard-split long
        paragraphs, at most ``chunk_chars`` characters per chunk
        (default 1000). ``chunk_chars=0`` disables chunking: one
        document per file, truncated to 6000 characters. Ids use
        the GUI scheme ``<md5>-<chunk_index>``, so re-ingesting
        the same file version reuses the same ids; metadata
        mirrors the GUI fields (``file_path``, ``filename``,
        ``format``, ``file_hash``, ``parent_id``, ``chunk_index``,
        ``chunk_total``, counts, ``ingested_at``).

        Re-ingesting is idempotent by default: a file whose chunks
        already exist complete (same hash) is skipped and counted
        as ``skipped_duplicate``. Partial leftovers and stale
        versions of the same path are cleaned up before re-adding.
        ``overwrite=True`` re-adds even complete files. If a batch
        write fails, the current batch's chunks are cleaned up so
        a retry starts clean.

        The result reports counts only — never file contents.
        Anything readable in an ingested file, secrets included,
        lands in the database; keep sensitive files out with
        ``exclude``. Blocked in read-only mode.
        """
        registry.require_writable("vi_ingest_files")
        if not paths:
            raise ToolError("vi_ingest_files needs at least one path.")
        conn = registry.get(connection)
        include = list(include or [])
        exclude = list(exclude or [])
        batch = max(1, min(int(batch_size), 200))

        failures: list[dict[str, str]] = []
        candidates = _expand_ingest_paths(paths, recursive, git_tracked_only, failures)

        added = 0
        files_ingested = 0
        skipped_binary = 0
        skipped_empty = 0
        skipped_excluded = 0
        skipped_duplicate = 0
        truncated = 0
        docs: list[str] = []
        metas: list[dict] = []
        ids: list[str] = []
        pending_ids: list[str] = []

        def _flush() -> None:
            nonlocal added, docs, metas, ids, pending_ids
            if not docs:
                return

            def _cleanup_pending() -> None:
                _delete_ingest_ids(conn, collection, pending_ids)
                pending_ids.clear()

            try:
                ok = conn.add_items(collection, docs, metas, ids, None)
            except Exception as exc:
                _cleanup_pending()
                message = _embedding_error_message(exc)
                detail = message if message is not None else f"Add failed: {exc}"
                raise ToolError(
                    f"Ingest failed on '{connection}/{collection}' after {added} document(s): {detail}"
                ) from exc
            if not ok:
                _cleanup_pending()
                raise ToolError(
                    f"Ingest failed on '{connection}/{collection}' after {added} document(s): "
                    "the provider reported failure (see server log for detail)."
                )
            added += len(docs)
            docs, metas, ids = [], [], []
            pending_ids.clear()

        for path in candidates:
            if include and not _ingest_pattern_matches(path, include):
                skipped_excluded += 1
                continue
            if exclude and _ingest_pattern_matches(path, exclude):
                skipped_excluded += 1
                continue
            try:
                raw = path.read_bytes()
            except OSError as exc:
                failures.append({"path": str(path), "error": str(exc)[:200]})
                continue
            page_count: int | None = None
            if path.suffix.lower() in {".pdf", ".docx", ".html", ".xml"}:
                try:
                    text, page_count = _extract_text(str(path))
                except Exception as exc:
                    failures.append({"path": str(path), "error": f"extraction failed: {exc}"[:200]})
                    continue
            else:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    skipped_binary += 1
                    continue
                if "\0" in text[:8192]:
                    skipped_binary += 1
                    continue
            if not text.strip():
                skipped_empty += 1
                continue
            file_hash = hashlib.md5(raw).hexdigest()
            stripped = text.strip()
            if chunk_chars and chunk_chars > 0:
                parts = _chunk_ingest_text(text, chunk_chars)
            else:
                parts = [text[:_INGEST_SINGLE_DOC_CHARS]]
                if len(text) > _INGEST_SINGLE_DOC_CHARS:
                    truncated += 1
            # Dedup (GUI semantics, plus stale-path cleanup): skip
            # complete duplicates by direct id lookup; otherwise clear
            # this hash's partial chunks and any older version stored
            # for the same path, then re-add.
            candidate_ids = [f"{file_hash}-{index}" for index in range(len(parts))]
            matched_count, present_ids = _existing_ingest_ids(conn, collection, candidate_ids)
            if matched_count >= len(parts) and not overwrite:
                skipped_duplicate += 1
                continue
            _delete_ingest_ids(conn, collection, present_ids)
            _delete_ingest_by_file_path(conn, collection, str(path))
            common_meta: dict[str, Any] = {
                "file_path": str(path),
                "filename": path.name,
                "file_hash": file_hash,
                "format": path.suffix.lstrip(".").lower(),
                "file_type": "document",
                "ingested_at": datetime.now(UTC).isoformat(),
                "char_count": len(stripped),
                "word_count": len(stripped.split()),
                "chunk_total": len(parts),
                "parent_id": file_hash,
            }
            if page_count is not None:
                common_meta["page_count"] = page_count
            for index, part in enumerate(parts):
                docs.append(part)
                ids.append(f"{file_hash}-{index}")
                metas.append({**common_meta, "chunk_index": index})
                pending_ids.append(f"{file_hash}-{index}")
            files_ingested += 1
            if len(docs) >= batch:
                _flush()
        _flush()

        return _to_json(
            {
                "connection": connection,
                "collection": collection,
                "added": added,
                "files": files_ingested,
                "skipped_binary": skipped_binary,
                "skipped_empty": skipped_empty,
                "skipped_excluded": skipped_excluded,
                "skipped_duplicate": skipped_duplicate,
                "truncated": truncated,
                "failed": failures[:_INGEST_MAX_FAILED_REPORTED],
                "failed_count": len(failures),
            }
        )

    @mcp.tool()
    def vi_update_items(
        connection: str,
        collection: str,
        ids: list[str],
        documents: list[str] | None = None,
        metadatas: list[dict] | None = None,
        embeddings: list[list[float]] | None = None,
    ) -> str:
        """Update items by id (documents, metadatas, and/or embeddings)."""
        registry.require_writable("vi_update_items")
        if not ids:
            raise ToolError("vi_update_items needs at least one id.")
        conn = registry.get(connection)
        try:
            ok = conn.update_items(collection, ids, documents, metadatas, embeddings)
        except Exception as exc:
            raise ToolError(f"Update failed on '{connection}/{collection}': {exc}") from exc
        if not ok:
            raise ToolError(
                f"Update failed on '{connection}/{collection}': the provider "
                "reported failure (see server log for detail)."
            )
        return _to_json({"connection": connection, "collection": collection, "updated": len(ids)})

    @mcp.tool()
    def vi_delete_items(
        connection: str,
        collection: str,
        ids: list[str] | None = None,
        where: dict | None = None,
    ) -> str:
        """Delete items by id or by metadata filter. Requires ids or where — never deletes blindly."""
        registry.require_writable("vi_delete_items")
        if not ids and not where:
            raise ToolError("vi_delete_items needs ids or a where filter; refusing to delete without a selector.")
        conn = registry.get(connection)
        try:
            ok = conn.delete_items(collection, ids, where)
        except Exception as exc:
            raise ToolError(f"Delete failed on '{connection}/{collection}': {exc}") from exc
        if not ok:
            raise ToolError(
                f"Delete failed on '{connection}/{collection}': the provider "
                "reported failure (see server log for detail)."
            )
        return _to_json({"connection": connection, "collection": collection, "deleted": True})

    @mcp.tool()
    def vi_create_collection(
        connection: str,
        collection: str,
        vector_size: int,
        distance: str = "Cosine",
    ) -> str:
        """Create a collection with the given vector size and distance metric."""
        registry.require_writable("vi_create_collection")
        conn = registry.get(connection)
        try:
            ok = conn.create_collection(collection, vector_size, distance)
        except Exception as exc:
            raise ToolError(f"Create collection failed on '{connection}/{collection}': {exc}") from exc
        if not ok:
            raise ToolError(
                f"Create collection failed on '{connection}/{collection}': "
                "the provider reported failure (see server log for detail)."
            )
        return _to_json(
            {
                "connection": connection,
                "collection": collection,
                "created": True,
                "vector_size": vector_size,
                "distance": distance,
            }
        )

    @mcp.tool()
    def vi_delete_collection(connection: str, collection: str) -> str:
        """Delete a whole collection. Destructive; blocked in read-only mode."""
        registry.require_writable("vi_delete_collection")
        conn = registry.get(connection)
        try:
            ok = conn.delete_collection(collection)
        except Exception as exc:
            raise ToolError(f"Delete collection failed on '{connection}/{collection}': {exc}") from exc
        if not ok:
            raise ToolError(
                f"Delete collection failed on '{connection}/{collection}': "
                "the provider reported failure (see server log for detail)."
            )
        return _to_json({"connection": connection, "collection": collection, "deleted": True})

    @mcp.tool()
    def vi_connection_info(connection: str) -> str:
        """What the server is connected to (provider, connected state). Never includes credentials."""
        conn = registry.get(connection)
        try:
            info = conn.get_connection_info()
        except Exception as exc:
            raise ToolError(f"Could not get connection info for '{connection}': {exc}") from exc
        return _to_json({"connection": connection, "info": info})

    return mcp
