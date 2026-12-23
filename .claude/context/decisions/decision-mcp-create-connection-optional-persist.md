---
name: mcp-create-connection-optional-persist
description: >-
  Vector Inspector MCP connection creation is session-only by default with
  opt-in profiles.json plus keychain persistence
metadata:
  type: decision
  tags:
    - mcp
    - profiles
    - keychain
    - vector-inspector
---

# MCP create-connection: session-only by default, opt-in persist

vi_create_connection (src/vector_inspector/mcp/server.py) registers a new connection eagerly through ConnectionRegistry/ProviderFactory, reusing ConnectionConfig. Default persist=False: session-only, nothing written to disk.

persist=True is the one deliberate exception to the MCP module's profiles-read-only invariant: appends the GUI-shaped entry {id,name,provider,config(non-secret),credential_fields} to ~/.vector-inspector/profiles.json via Qt-free append_profile in mcp/profiles.py (atomic replace, preserves other keys, refuses malformed file), and stores credential values only in the OS keychain (vector-inspector / profile:<id>, via write_keychain_credentials in mcp/config.py). All-or-nothing: keychain or file failure rolls back registration, disconnects, and deletes any keychain entry written.

Why not ProfileService.create_profile: it is a QObject (Qt) and the MCP import path must stay Qt-free (tests/test_mcp_import_no_qt.py).

Credentials passed per call live in ConnectionConfig.credentials, win over env/keychain resolution, and are never echoed or written to profiles.json; secret keys inside config are rejected.

vi_create_database is separate: embedded providers (chromadb/lancedb) create at a path via a throwaway factory connection; server-backed providers delegate to create_collection semantics with name+vector_size. Both new tools are in MUTATING_TOOLS (read-only gated).
