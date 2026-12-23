"""Read the desktop GUI's saved connection profiles.

The GUI stores profiles in ``~/.vector-inspector/profiles.json`` —
one entry per saved connection with its name, provider, non-secret
config (host, port, path, ...), and the names of its credential
fields. The credential *values* live in the OS keychain, never in
this file (see :func:`vector_inspector.mcp.config.read_keychain_credentials`).

The MCP server reads this file so a connection configured once in
the GUI is usable here without duplicating it in a launch spec.
``GuiProfiles.load`` re-reads only when the file's mtime changes, so
a profile saved in the GUI mid-session is picked up by the next tool
call — no server restart.

The one write path is :func:`append_profile`, used only when a
caller explicitly asks ``vi_create_connection`` to persist
(``persist=True``). It appends one entry in the GUI's own shape
(``id`` / ``name`` / ``provider`` / non-secret ``config`` /
``credential_fields``) and touches nothing else in the file. The
GUI's ``ProfileService`` cannot be reused here: it is a Qt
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


def append_profile(path: str | Path, profile: dict) -> None:
    """Append one profile entry to the profiles file, atomically.

    ``profile`` must already be in the GUI's entry shape and must
    contain non-secret values only — credential *values* belong in
    the OS keychain (see ``config.write_keychain_credentials``),
    never in this entry.

    Existing entries and other top-level keys (e.g.
    ``last_active_connections``) are preserved. The write goes to a
    sibling temp file and is ``os.replace``d into place, so a crash
    mid-write cannot leave a truncated profiles file.

    Raises:
        ValueError: If the existing file is unreadable/malformed
            (refusing to overwrite it) or a profile with the same
            name already exists.
        OSError: If the file cannot be written.
    """
    target = Path(path)
    data: dict = {"profiles": []}
    if target.exists():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Refusing to update unreadable profiles file {target}: {exc}") from exc
        if not isinstance(loaded, dict) or not isinstance(loaded.get("profiles", []), list):
            raise ValueError(f"Refusing to update malformed profiles file {target}")
        data = loaded
    profiles = data.setdefault("profiles", [])
    name = profile.get("name")
    if any(isinstance(entry, dict) and entry.get("name") == name for entry in profiles):
        raise ValueError(f"A profile named '{name}' already exists in {target}")
    profiles.append(profile)

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".profiles-", suffix=".tmp")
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
