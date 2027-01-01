# Release Notes (0.9.0) — January 1, 2027

Vector Inspector gains a universal MCP server: the provider layer, exposed as MCP tools.

## New Features

- **Universal vector DB MCP server**: MCP clients (Claude Code, Cursor, Codex) can work with your vector databases through the same connections the GUI uses
- **Write tools**: `vi_create_connection`, `vi_create_database`, and `vi_ingest` — an agent can stand up a connection, create a database, and load data into it without touching the GUI
- **No pairing step**: the MCP server reads the GUI's saved profiles, so connections you already have are just available
- **Bundled everywhere**: the MCP server is included in the `all` bundles

## Improvements

- Default embedding model is the sentence-transformer (FastEmbed was tried as the default during the spike and reverted)
- The MCP server and CLI report the package `__version__` instead of hardcoded version strings, so future bumps can't drift

## Bug Fixes

- **Embedding on text-only add**: embeddings are now computed on text-only add for LanceDB and Milvus (previously a silent gap)

## Testing

- 100 new tests covering MCP tool failure paths, connection rollback, profile/keychain edges, and embedding-on-add failures; the MCP package is at 99.9% coverage

## Known Issues

- **#46:** LanceDB `where` filters are ignored in queries. Tracked, not fixed in this release.

---
