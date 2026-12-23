---
name: vector-inspector-mcp
description: Work with vector databases (ChromaDB, Qdrant, Pinecone, LanceDB, pgvector, Weaviate, Milvus) through the Vector Inspector MCP server — start it, connect (including registering a brand-new connection, optionally saved to the GUI profiles file), create databases and collections, ingest files from disk, add/search/get items, and filter with provider-native syntax. Use when the user asks to inspect, search, or manage a vector database via MCP, or when a task needs embeddings or similarity search over one of these providers.
---

# Vector Inspector MCP Server

One MCP tool surface (`vi_*`, stdio) over seven vector databases.
Full reference: `docs/mcp-server.md`. The server is a **spike** on
branch `feat/mcp-server-spike` — **not published to PyPI yet**, so
`uvx` install does not work until the first publish; run it from a
repo checkout (below).

## Starting the server

From a checkout (until PyPI publish):

```bash
pip install -e ".[mcp,chromadb,lancedb]"   # mcp extra + the providers you use
vector-inspector-mcp \
  --connection local@chromadb?type=persistent&path=./chroma \
  --connection lance@lancedb?path=./lancedb
# or: python -m vector_inspector.mcp --connection ...
```

Once published, the one-command form is:

```bash
uvx --from vector-inspector[mcp,chromadb,lancedb] vector-inspector-mcp \
  --connection local@chromadb?type=persistent&path=./chroma
```

Claude Code (`.mcp.json` in the project root):

```json
{
  "mcpServers": {
    "vector-inspector": {
      "command": "vector-inspector-mcp",
      "args": [
        "--connection", "local@chromadb?type=persistent&path=./chroma",
        "--connection", "lance@lancedb?path=./lancedb"
      ]
    }
  }
}
```

Connections are named specs: `name@provider?key=value&key=value`,
repeatable `--connection`, or semicolon-separated in
`VI_MCP_CONNECTIONS` (`--connection` wins on name conflicts).
Connections saved in the desktop GUI are also loaded
automatically from `~/.vector-inspector/profiles.json`, and a
profile saved in the GUI mid-session is usable without
restarting. Connections the agent creates are saved by default
to the MCP-owned `~/.vector-inspector/mcp-connections.json` and
loaded at startup. Precedence on name conflicts: launch specs,
then `mcp-connections.json`, then GUI profiles. Connections open
**lazily on first use** and stay open for the server lifetime.

**Secrets are env-first, keychain-second.** In a launch spec a
value of the form `env:VARNAME` is resolved from the process
environment at connect time. A GUI profile's credential is checked
against its well-known environment variable first
(`PINECONE_API_KEY`, `QDRANT_API_KEY`, `WEAVIATE_API_KEY`,
`PGPASSWORD`), then the OS keychain entry the GUI wrote. A literal
secret in a spec is refused outright (it would leak into `ps`
output and shell history). Credentials passed directly to
`vi_create_connection` win over both for that session. Saved
connections store credential values only in the OS keychain
(same `vector-inspector` / `profile:<id>` entry the GUI writes)
— never in `mcp-connections.json` or `profiles.json`. Tool output
and error messages never include secret values.

Other flags: `--read-only` (below), `--log-level` (default
`WARNING`, logs to stderr — stdout is the MCP protocol wire).

## Tools (16)

All tools take a `connection` name, except `vi_list_providers`,
`vi_list_connections`, and `vi_create_connection` (which defines a
new connection instead of naming an existing one). Results are
JSON text.

| Tool | Args | What it does |
|---|---|---|
| `vi_list_providers` | — | Supported providers and whether each client library is installed. |
| `vi_list_connections` | — | Every connection available (launch specs + MCP connections + GUI profiles + session-created): name, provider, source (`launch`/`mcp`/`profile`), credential fields, connected state. |
| `vi_connect` | `connection` | Open a named connection (or confirm it is already open). |
| `vi_create_connection` | `name`, `provider`, `config`, `credentials`, `save_to` (default `"mcp"`) | Register and open a new connection. Saved by default to `mcp-connections.json` (+ keychain secrets); `save_to="gui"` writes `profiles.json`; `save_to="session"` is ephemeral. See "Creating connections and databases". |
| `vi_create_database` | `connection`, `path`, `name`, `vector_size`, `distance` (default `"Cosine"`) | Create a database through an existing connection. Embedded: `path`. Server-backed: `name` + `vector_size`. |
| `vi_list_collections` | `connection` | Collection names on a connection. |
| `vi_collection_info` | `connection`, `collection` | Schema, vector size, distance, item count, supported filter operators. |
| `vi_search` | `connection`, `collection`, `query_texts` **or** `query_embeddings`, `n_results` (default 10), `where`, `where_document` | Search by text (embedded server-side) or raw vectors. Exactly one of `query_texts` / `query_embeddings`. |
| `vi_get_items` | `connection`, `collection`, `ids`, `limit` (default 50, capped at 100), `offset` | Fetch by id, or page through a collection. No `where` param. |
| `vi_add_items` | `connection`, `collection`, `documents`, `metadatas`, `ids`, `embeddings` | Add items. Documents are embedded server-side when no `embeddings` are given. |
| `vi_ingest_files` | `connection`, `collection`, `paths`, `recursive`, `include`, `exclude`, `chunk_chars`, `git_tracked_only`, `batch_size` | Ingest files/directories from disk, embedded server-side. Prefer this over reading files into context and re-emitting them via `vi_add_items`. See "Ingesting files". |
| `vi_update_items` | `connection`, `collection`, `ids`, `documents`, `metadatas`, `embeddings` | Update items by id. |
| `vi_delete_items` | `connection`, `collection`, `ids`, `where` | Delete by id or metadata filter. Requires one — never deletes blindly. |
| `vi_create_collection` | `connection`, `collection`, `vector_size`, `distance` (default `"Cosine"`) | Create a collection. |
| `vi_delete_collection` | `connection`, `collection` | Delete a whole collection. Destructive. |
| `vi_connection_info` | `connection` | Provider and connected state. Never includes credentials. |

## Creating connections and databases

Connecting and creating stay separate, as in VI itself: a
connection is a named way to reach a server or directory;
`vi_create_database` makes a new database through one.

### `vi_create_connection` — register a connection the GUI does not know

```text
vi_create_connection(
  name="work", provider="qdrant",
  config={"type": "http", "host": "localhost", "port": 6333},
  credentials={"api_key": "..."},   # optional; secrets only here
  save_to="mcp")                    # default; "gui" or "session" also valid
```

- `name` must be new — duplicates against launch specs, session
  connections, and GUI profiles are rejected. `provider` must be
  one of `SUPPORTED_PROVIDERS` (`vi_list_providers`).
- `config` takes the provider's non-secret fields — the same
  fields a GUI profile stores in `profiles.json`:
  - chromadb: `{"type": "persistent", "path": ...}` or
    `{"type": "http", "host": ..., "port": ...}`
  - lancedb: `{"path": ...}`
  - qdrant: `{"type": "http", "host": ..., "port": ...}` or
    `{"type": "persistent", "path": ...}`
  - pinecone: `{}` (the API key is the credential)
  - pgvector: `{"type": "http", "host": ..., "port": ...,
    "database": ..., "user": ...}` plus `password` credential
  - weaviate: `{"type": "cloud", "url": ...}`,
    `{"type": "http", "host": ..., "port": ...}`, or
    `{"type": "persistent", "path": ...}` plus `api_key` credential
  - milvus: `{"type": "persistent", "path": ...}` or
    `{"type": "http", "host": ..., "port": ...}`
- A credential field (`api_key`, `api_token`, `password`) inside
  `config` is refused — pass such values in `credentials`. They
  are used for this session, win over environment/keychain
  resolution, and never appear in results or errors.
- Registration connects eagerly: bad config or credentials fail
  at create time and leave nothing registered. On success the
  connection is immediately usable by every other tool in the
  same session — no restart.
- Writable-gated: blocked under `--read-only`, like the other
  mutating tools.

**Saving it is the default and is all-or-nothing.** `save_to`
chooses the target: `"mcp"` (default) appends to the MCP-owned
`~/.vector-inspector/mcp-connections.json`; `"gui"` appends an
entry in the GUI's own shape to `~/.vector-inspector/profiles.json`
so it shows up in the desktop app — use only when the user wants
that, because the GUI rewrites that file wholesale from memory
and a later GUI save can clobber the entry; `"session"` writes
nothing. For `"mcp"`:

- entry shape: `id`, `name`, `provider`, non-secret `config`,
  `credential_fields`, and `secret_env` (field -> env var name);
  the write is atomic and preserves other entries and keys;
- any `credentials` are stored in the OS keychain as
  `profile:<id>` under the `vector-inspector` service, exactly
  as the GUI's `CredentialService` stores them — values never
  enter any connections file;
- the saved connection survives a server restart. It does not
  appear in the GUI's profile list. (`"gui"` entries do, and
  carry no `secret_env` — the GUI format has nowhere to put it.)

Name precedence: launch specs, then `mcp-connections.json`, then
GUI profiles. Use `save_to="session"` only for a throwaway
connection that dies with the server process.

If the keychain write fails (no keyring backend, locked store)
or the target file cannot be updated (malformed file, name
taken in the meantime), the call fails, nothing is saved, and
the connection is not registered — retry with
`save_to="session"`, or fix the store and retry. Saving needs
the matching source enabled, which the normal CLI launch
provides for both files; a server started without one refuses
plainly (session-only still works).

### `vi_create_database` — create a database through a connection

```text
# Embedded (ChromaDB, LanceDB): a new database at a path.
vi_create_database(connection="lance", path="./new-lance-db")

# Server-backed: name + vector_size (+ optional distance).
vi_create_database(connection="work", name="docs", vector_size=384)
```

- Embedded providers create the database at `path` the way
  connecting to a fresh path does in the GUI. The new database
  is **not** registered as a connection — follow with
  `vi_create_connection` pointing at the same path to use it.
- Server-backed providers (Qdrant, Pinecone, pgvector, Weaviate,
  Milvus) run that provider's existing create operation through
  its `create_collection` semantics — a Pinecone index, a
  pgvector table, a collection — under that provider's
  privilege requirements. `name` and `vector_size` are both
  required. If a provider does not support the operation, the
  tool says so instead of faking success.
- Writable-gated like the other mutating tools. Creating a
  database is not creating a collection: for an existing
  database use `vi_create_collection`.

### Ingesting files (`vi_ingest_files`)

```text
vi_ingest_files(connection="work", collection="docs",
                paths=["./repo"], git_tracked_only=True)
# or chunked:
vi_ingest_files(connection="work", collection="docs",
                paths=["./repo/docs"], chunk_chars=2000,
                exclude=["*.lock"])
```

- The server reads files itself and embeds through the
  `vi_add_items` path — file contents never pass through your
  context. This is the right tool for "embed this repo/folder",
  not a script and not reading files into the conversation.
- `paths` mixes files and directories; directories recurse
  unless `recursive=False`; `.git` internals are always pruned.
- `include`/`exclude` are fnmatch patterns against file name and
  full path (`exclude` wins). `git_tracked_only=True` expands
  directories through `git ls-files` (explicit files always
  included).
- PDF, DOCX, HTML, and XML are text-extracted like the GUI
  service (reused directly); other files decode as UTF-8.
  Binary and empty files are skipped and counted, extraction
  failures reported per file. Chunking matches the GUI ingestion service (same
  splitter, reused): blank-line paragraphs, hard-split long
  ones, default max 1000 chars (`chunk_chars`).
  `chunk_chars=0` means one truncated document per file.
- Ids and metadata match the GUI scheme: id is
  `<md5>-<chunk_index>`, with `file_path`, `filename`,
  `file_hash`, `parent_id`, `chunk_index`, `chunk_total`, and
  counts stored. Re-ingesting the same file version reuses ids.
- Re-ingesting is idempotent by default: complete duplicates are
  skipped (`skipped_duplicate`), stale versions of an edited
  file are cleaned up, and `overwrite=True` forces a re-add.
  A failed batch cleans up its own chunks so retries start clean.
- Result carries counts and failures only, never contents.
  Anything readable in an ingested file (secrets included)
  lands in the database: exclude sensitive files explicitly.
- Writable-gated like the other mutating tools.

## Workflow

0. **Remember the working pair yourself.** The server keeps no
   current connection or collection, deliberately: shared active
   state would race if two clients ever used one server, and
   would go stale across restarts. Track the pair in this
   conversation, state it plainly when it changes, and rediscover
   it at session start (step 1, then `vi_list_collections`). If
   the pair is still ambiguous — the user speaks vaguely, or more
   than one candidate fits — present a numbered list of options
   and ask. Never guess a database.
1. `vi_list_connections` — see what is available and switch
   between connections; every other tool takes the connection
   name per call.
2. `vi_list_providers` — confirm the provider's client is
   installed (unavailable providers report the exact extra to
   install; the server never crashes on a missing client).
3. If the connection you need is not listed, register it with
   `vi_create_connection` (saved to `mcp-connections.json` by
   default; `save_to="session"` for session-only,
   `save_to="gui"` only when the user wants a GUI profile); if
   the database
   itself does not exist yet, create it with
   `vi_create_database` first. See "Creating connections and
   databases".
4. `vi_connect` — optional health check; any tool opens its
   connection lazily anyway.
5. `vi_create_collection` with the collection's `vector_size`
   (must match the embedding dimension — 384 for the default
   model, below).
6. `vi_add_items` in batches (hundreds of documents per call, not
   thousands). Pass `embeddings` only when you already have
   vectors; otherwise documents are embedded server-side. For
   files already on disk, use `vi_ingest_files` instead — never
   read a tree into context just to re-emit it as documents.
7. `vi_search` with `query_texts`, then `vi_get_items` by id for
   full records. Page large collections with `vi_get_items`
   (`limit`/`offset`), never in one call.

## Embeddings (text search)

The default model is `all-MiniLM-L6-v2` (384 dims) via
**sentence-transformers**. `vector-inspector[mcp]` also includes
fastembed (ONNX, no torch) for explicit use, but a bare MCP
install without sentence-transformers cannot embed text: install
`vector-inspector[embeddings]` or pass raw vectors.

Resolution order, per collection: (1) an explicitly recorded model
(desktop app: embedding settings for the collection); (2)
dimension lookup — 384 dims resolves to `all-MiniLM-L6-v2` via
sentence-transformers; (3) the sentence-transformers default
(`DEFAULT_MODEL`). Fastembed is never picked automatically; opt
into it per collection via embedding settings.

- **sentence-transformers required for text**: install
  `vector-inspector[embeddings]` (sentence-transformers +
  fastembed) for any `query_texts` / text-add usage.
- **No model at all**: `vi_search` with `query_texts` fails with a
  clear error — it never silently falls back to a different model.
  Passing `query_embeddings` (raw vectors) always works with no
  model installed.
- **Text-only add embeds**: `add_items` with documents and no
  embeddings computes them with the configured model for the
  collection (LanceDB and Milvus included — they used to store zero
  vectors). If embedding fails, or the computed dimension does not
  match the collection, the add fails loudly instead of storing
  unsearchable data.

## Filter syntax: provider-native, passed raw

`vi_search` and `vi_delete_items` take `where` / `where_document`
as a dict and pass it straight to the provider — the server does
not normalize, validate, or translate filters. Never invent
syntax: read it from the connection code (or `docs/mcp-server.md`,
which did), and check `vi_collection_info`'s operator list first.
A bad filter surfaces the provider's error verbatim.

- **ChromaDB** — Mongo-style, passed to the client as-is:
  `{"group": {"$eq": "a"}}`, `{"$and": [...]}`, `$or`, `$gt`,
  `$gte`, `$lt`, `$lte`, `$in`, `$nin`. `where_document`:
  `{"$contains": "text"}`.
- **Qdrant** — Mongo-style dict, translated by the repo's
  `build_filter` helper into a Qdrant `Filter`:
  `{"group": {"$eq": "a"}}`.
- **Pinecone** — Mongo-style metadata filter:
  `{"group": {"$eq": "a"}}`.
- **LanceDB** — `where` is accepted but **currently ignored by
  `query_collection`** (the query body never applies it). Do not
  rely on server-side filtering for LanceDB.
- **pgvector** — dict of column:value pairs, translated to SQL
  equality (`WHERE "group" = 'a'`). `where_document` is not
  implemented.
- **Weaviate** — `{"field": value}` for equality, or
  `{"field": {"$eq"/"$ne"/"$gt"/"$gte"/"$lt"/"$lte"/"$in": value}}`;
  multiple fields are combined with AND.
- **Milvus** — dict translated to a Milvus filter expression on the
  `metadata` field: `{"group": "a"}` becomes
  `metadata["group"] == "a"`; multiple entries are joined with `&&`.
  Equality only.

## Read-only mode

`--read-only` blocks all eight mutating tools with a clear error:
`vi_add_items`, `vi_update_items`, `vi_delete_items`,
`vi_create_collection`, `vi_delete_collection`,
`vi_create_connection`, `vi_create_database`, `vi_ingest_files`. Reads
(`vi_search`, `vi_get_items`, `vi_list_*`, `vi_*_info`,
`vi_connect`) still work. Restart without `--read-only` to allow
writes. `vi_delete_items` always requires `ids` or `where`;
`vi_delete_collection` is destructive in either mode.

## Telemetry (privacy)

- **App telemetry is forced off** in the server process: the CLI
  sets `VI_NO_TELEMETRY=1` and startup neutralises
  `TelemetryService.send_event` in-process.
- **ONNX Runtime telemetry is off by default**: the CLI sets
  `ORT_DISABLE_TELEMETRY=1` before any ONNX Runtime import, and
  the FastEmbed provider does the same before importing fastembed.
  ONNX Runtime 1.29+ ships telemetry ON by default on Linux and
  POSTs trace events (including a persistent device ID, launch
  path, and model names) to Microsoft's 1DS backend
  (`mobile.events.data.microsoft.com`). The library's own
  `disable_telemetry_events()` does not stop it, and it ignores
  `DO_NOT_TRACK`. The variable must be set **before launch** — it
  is read when ONNX Runtime initializes. To opt back in, set
  `ORT_DISABLE_TELEMETRY=0` before launching; the CLI and the
  provider respect an explicit setting and never override it.
