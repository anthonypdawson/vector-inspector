---
name: mcp-create-connection-optional-persist
description: >-
  Vector Inspector MCP connections save by default to mcp-connections.json, with
  opt-in gui target for profiles.json and session-only ephemeral mode
metadata:
  type: decision
  tags:
    - mcp
    - profiles
    - keychain
    - vector-inspector
---

# MCP connections: save_to target (mcp default, gui opt-in, session ephemeral)

vi_create_connection (src/vector_inspector/mcp/server.py) registers eagerly through ConnectionRegistry/ProviderFactory reusing ConnectionConfig. The persist flag was replaced pre-merge by save_to with three targets:
- save_to="mcp" (DEFAULT): append to MCP-owned ~/.vector-inspector/mcp-connections.json (name, provider, non-secret config, credential_fields, secret_env, id); credential values only to OS keychain (vector-inspector / profile:<id>).
- save_to="gui" (explicit opt-in): append GUI-shaped entry {id,name,provider,config,credential_fields} (no secret_env) to ~/.vector-inspector/profiles.json via append_profile, same keychain handling, so the connection appears in the desktop app. Known race: GUI ProfileService rewrites profiles.json wholesale from memory, so a later GUI save can clobber an MCP-appended entry while the GUI is open. Documented in tool docstring, docs, and skill.
- save_to="session": nothing written; dies with server process.

All saving paths are all-or-nothing: keychain or file failure rolls back registration, deletes any keychain entry written, and disconnects. Saving requires the matching source enabled on the server (CLI wires both McpConnections() and GuiProfiles() by default); missing source refuses plainly; session-only always works. Unknown save_to values are rejected before registration.

Loading: both files always load (mtime-cached re-read). Name precedence: launch specs/session > mcp-connections.json > GUI profiles (vi_list_connections source labels launch/mcp/profile). Stores live in mcp/profiles.py: GuiProfiles (read, plus append_profile writer for the gui target), McpConnections (read/write, stored secret_env wins over DEFAULT_ENV_VARS guesses), shared atomic _append_entry writer. GUI ProfileService cannot be reused: QObject/Qt, and MCP import path must stay Qt-free (tests/test_mcp_import_no_qt.py). Registry connections carry profile_name (mirroring GUI ConnectionInstance) so per-collection embedding model settings in SettingsService resolve over MCP.

Credentials passed per call live in ConnectionConfig.credentials, win over env/keychain resolution, never echoed or written to any connections file; secret keys inside config are rejected.
