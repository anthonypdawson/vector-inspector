# Vector Inspector MCP Server

A Model Context Protocol server that exposes the Vector Inspector
provider layer as MCP tools over stdio. One server, one tool surface,
any supported vector database: ChromaDB, Qdrant, Pinecone, LanceDB,
pgvector, Weaviate, and Milvus (experimental).

Status: **spike** on the `feat/mcp-server-spike` branch. No PyPI
publish. The design, tool table, and decisions are in the PRD
(`~/workspace/your_files/vector-mcp-server-prd.md` in the author's
workspace; not in this repo).

## Install

```bash
pip install vector-inspector[mcp,chromadb,lancedb]
```

The `mcp` extra is the official MCP Python SDK v2 (`mcp>=2.0`) **plus
fastembed** (`fastembed>=0.7.4`) for explicit opt-in embedding use
(ONNX, no torch). Text search still defaults to the
sentence-transformers runtime, so a bare MCP install needs
`vector-inspector[embeddings]` for `query_texts`.
Provider clients are opt-in extras, mirroring the app:
`chromadb`, `qdrant`, `pinecone`, `lancedb`, `pgvector`,
`weaviate`, `milvus`. The `embeddings` extra
(sentence-transformers + fastembed) is the desktop app's text-search
extra: install it to opt into the sentence-transformers runtime
(see "Text search and embeddings"). A provider whose client is not
installed reports as unavailable from `vi_list_providers` with the
exact extra to install — it never crashes the server.

```bash
# one-command launch, the way MCP servers are installed:
uvx --from vector-inspector[mcp,chromadb,lancedb] vector-inspector-mcp \
  --connection local@chromadb?type=persistent&path=./chroma \
  --connection lance@lancedb?path=./lancedb
```

## Configure

Connections are named with repeatable `--connection` specs, or in
the `VI_MCP_CONNECTIONS` environment variable (semicolon-separated
specs; `--connection` wins on name conflicts):

```
name@provider?key=value&key=value
```

Examples:

```
local@chromadb?type=persistent&path=./chroma
lance@lancedb?path=./lancedb-data
qdrant@qdrant?type=http&host=localhost&port=6333&api_key=env:QDRANT_API_KEY
pine@pinecone?api_key=env:PINECONE_API_KEY
pg@pgvector?type=http&host=localhost&port=5432&database=vdb&user=postgres&password=env:PG_PASS
```

Secrets are never written in a spec. A value of the form
`env:VARNAME` is resolved from the process environment at connect
time; a literal secret in a spec is refused outright (it would leak
into `ps` output and shell history). Saved connections store
credential values only in the OS keychain — never in
`mcp-connections.json` or `profiles.json`.

### GUI profiles

Connections saved in the desktop GUI are loaded automatically
from `~/.vector-inspector/profiles.json` — no `--connection`
needed. Connections the agent creates itself are saved by default
to the MCP-owned `~/.vector-inspector/mcp-connections.json`.
Name precedence: launch specs win, then the MCP connections file,
then GUI profiles.

A profile saved in the GUI mid-session is usable without
restarting the server: the profile file is re-read whenever a tool
names a connection the server has not seen yet. `vi_list_connections`
lists everything available (launch specs + MCP connections +
profiles, each with its source) so an agent can discover
connections and switch between them per call. The MCP server
writes the GUI file only on an explicit `save_to="gui"` request:
the GUI rewrites it wholesale from memory, so an MCP append there
could be silently clobbered by a later GUI save.

Profile credentials resolve **environment first, OS keychain
second**: for a credential field with a well-known variable the
server checks the environment, then the keychain entry the GUI
wrote (`vector-inspector` service, `profile:<id>`).

### Creating connections (`vi_create_connection`)

An agent can also register a connection the GUI does not know
about, without a launch spec:

```
vi_create_connection(
  name="work", provider="qdrant",
  config={"type": "http", "host": "localhost", "port": 6333},
  credentials={"api_key": "..."},   # optional; secrets go here only
  save_to="mcp",                    # default; "gui" or "session" also valid
)
```

`config` holds the same non-secret fields a GUI profile stores
(`type`, `path`, `host`, `port`, ...); a credential field inside
`config` is refused. `credentials` values are used for this
session, win over environment/keychain resolution, and are never
echoed back. The connection is opened eagerly, so bad config or
credentials fail at registration time (and nothing stays
registered). Duplicate names — against launch specs, session
connections, and profiles — are rejected.

By default (`save_to="mcp"`) the connection is saved to the
MCP-owned `mcp-connections.json` (non-secret fields,
`credential_fields`, and `secret_env` env var names), and any
credentials are stored in the OS keychain under `profile:<id>`
exactly as the GUI stores them, so the connection survives a
server restart. It does not appear in the GUI's profile list.
With `save_to="gui"` the entry is instead appended to the GUI's
`profiles.json` in the GUI's own shape, so it shows up in the
desktop app; beware the clobber race above while the GUI is open.
With `save_to="session"` nothing is written and the connection
dies with the server process. This is all-or-nothing: if the
keychain write or the file save fails, nothing is saved and the
connection is not registered. Saving needs the server to have
been started with the matching source (the CLI provides both by
default); session-only registration always works.

### Creating databases (`vi_create_database`)

Distinct from connecting, as in VI itself:

- **Embedded providers (ChromaDB, LanceDB)** — pass `path`: a new
  database is created at that path (connecting to a fresh path
  creates one, like in the GUI). The new database is not
  registered; follow with `vi_create_connection` to use it.
- **Server-backed providers (Qdrant, Pinecone, pgvector, Weaviate,
  Milvus)** — pass `name` and `vector_size`: creates whatever the
  provider's create operation creates through its existing
  `create_collection` semantics (a Pinecone index, a pgvector
  table, a collection, ...), with that provider's privileges. If
  a provider cannot do it, the tool says so plainly.

| Provider | Field | Environment variable |
|---|---|---|
| pinecone | `api_key` | `PINECONE_API_KEY` |
| qdrant | `api_key` | `QDRANT_API_KEY` |
| weaviate | `api_key` | `WEAVIATE_API_KEY` |
| pgvector | `password` | `PGPASSWORD` |

A field with no entry in that table (or a profile with no keychain
entry and no variable set) fails at connect time with a clear
error naming what was checked. Reading the keychain can prompt
for permission on first access on macOS; that is the OS asking,
not the server.

Connections open **lazily on first use** and stay open for the
server's lifetime. Nothing connects at startup, so one bad
credential cannot kill the server at launch. `vi_connect` opens a
connection explicitly to surface errors early, but tools do not
require it. A failed connect is not cached — the next call retries.

## Host configuration

Claude Code (`.mcp.json` in your project, or `~/.claude.json`):

```json
{
  "mcpServers": {
    "vector-inspector": {
      "command": "uvx",
      "args": [
        "--from", "vector-inspector[mcp,chromadb,lancedb]",
        "vector-inspector-mcp",
        "--connection", "local@chromadb?type=persistent&path=./chroma",
        "--connection", "lance@lancedb?path=./lancedb"
      ]
    }
  }
}
```

Claude Desktop (`claude_desktop_config.json`) uses the same
`mcpServers` block. For Cursor, the same block goes in
`.cursor/mcp.json`.

> Snippet status: the shape above follows the standard MCP host
> config format. It has **not** yet been verified by pasting it into
> Claude Code and listing the tools — that is success criterion 4 in
> the PRD and is still open for the spike.

## Tools

All tools take a `connection` name. Tool results are JSON text.

| Tool | What it does |
|---|---|
| `vi_list_providers` | Supported providers and whether each client library is installed. |
| `vi_list_connections` | Every connection available (launch specs + MCP connections + GUI profiles + session-created): name, provider, source (`launch`/`mcp`/`profile`), credential fields, connected state. Never includes secrets or config values. |
| `vi_connect` | Open a named connection (or confirm it is open). Never returns credentials. |
| `vi_create_connection` | Register (and open) a new connection: `name`, `provider`, `config` (non-secret), `credentials` (optional), `save_to` (default `"mcp"`; `"gui"` writes `profiles.json`, `"session"` is ephemeral). |
| `vi_create_database` | Create a database: embedded providers take `path`; server-backed providers take `name` + `vector_size` (+ `distance`). |
| `vi_list_collections` | Collection names on a connection. |
| `vi_collection_info` | Schema, vector size, distance, item count, supported filter operators. |
| `vi_search` | Search by text (embedded server-side) or raw vectors, with metadata filters. |
| `vi_get_items` | Fetch by id, or page through a collection (limit default 50, capped at 100). |
| `vi_add_items` | Add documents / metadata / ids / embeddings. |
| `vi_ingest_files` | Ingest files/directories from disk, embedded server-side (patterns, chunking, git-tracked-only). Counts only, never contents. |
| `vi_update_items` | Update items by id. |
| `vi_delete_items` | Delete by id or metadata filter (requires one — never deletes blindly). |
| `vi_create_collection` | Create a collection (vector size + distance). |
| `vi_delete_collection` | Delete a whole collection. |
| `vi_connection_info` | Provider and connected state. Never includes credentials. |

Mutating tools (`vi_add_items`, `vi_update_items`,
`vi_delete_items`, `vi_create_collection`, `vi_delete_collection`,
`vi_create_connection`, `vi_create_database`, `vi_ingest_files`)
are blocked with a clear error when the server runs with
`--read-only`.

### Ingesting files (`vi_ingest_files`)

For content already on disk, `vi_ingest_files` reads and embeds
it server-side — file contents never pass through the model:

```
vi_ingest_files(connection="work", collection="docs",
                paths=["./repo"], git_tracked_only=True)
```

Files and directories may be mixed; directories expand
recursively unless `recursive=False`, and `.git` internals are
always pruned. `include`/`exclude` are fnmatch patterns against
file name and full path. With `git_tracked_only`, directories
expand through `git ls-files`. PDF, DOCX, HTML, and XML files are
text-extracted like the GUI ingestion service (reused directly);
the `mcp` extra includes pypdf and python-docx for this. Other
files decode as UTF-8; binary and empty files are skipped and
counted, and extraction failures are reported per file. Files
are chunked exactly
like the GUI ingestion service (the same `_chunk_text` splitter
is reused): split on blank lines, hard-split long paragraphs, at
most `chunk_chars` characters per chunk (default 1000, the GUI
dialog default). `chunk_chars=0` disables chunking: one document
per file, truncated to 6000 characters. Ids use the GUI scheme
`<md5>-<chunk_index>`, and metadata mirrors the GUI fields
(`file_path`, `filename`, `format`, `file_hash`, `parent_id`,
`chunk_index`, `chunk_total`, counts, `ingested_at`; PDFs also carry `page_count`).
Re-ingesting is idempotent by default: a file whose chunks
already exist complete is skipped and counted as
`skipped_duplicate`, partial leftovers and stale versions of
the same path are cleaned up before re-adding, and
`overwrite=True` re-adds even complete files. If a batch write
fails, the current batch's chunks are cleaned up so a retry
starts clean. Dedup checks use direct id lookups, because some
providers ignore metadata filters.
The result carries counts and failures only. Anything readable
in an ingested file — secrets included — lands in the database,
so exclude sensitive files explicitly.

## Filter syntax: provider-native, passed raw

`vi_search` (and `vi_delete_items`) take `where` / `where_document`
as a dict and pass it straight to the provider — the server does
not normalize, validate, or translate filters. Each provider has
its own syntax (read from the connection code, Nov 2026):

- **ChromaDB** — Mongo-style, passed to the client as-is:
  `{"group": {"$eq": "a"}}`, `{"$and": [...]}`, `$or`, `$gt`,
  `$gte`, `$lt`, `$lte`, `$in`, `$nin`. `where_document`:
  `{"$contains": "text"}`. (Verified by the spike's tool tests.)
- **Qdrant** — Mongo-style dict, translated by the repo's
  `build_filter` helper into a Qdrant `Filter`:
  `{"group": {"$eq": "a"}}`.
- **Pinecone** — Mongo-style metadata filter:
  `{"group": {"$eq": "a"}}`.
- **LanceDB** — `where` is accepted but **currently ignored by
  `query_collection`** (the query body never applies it). Do not
  rely on server-side filtering for LanceDB in this spike.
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

A bad filter surfaces the provider's error verbatim as the tool
error. `vi_collection_info` returns each provider's supported
operator list (`get_supported_filter_operators`) so an agent can
check before filtering.

## Text search and embeddings

`vi_search` takes `query_texts` (embedded server-side) or
`query_embeddings` (raw vectors) — exactly one of the two. The
embedding path reuses the app's existing layer. The default model
is `all-MiniLM-L6-v2` (384 dims) via **fastembed**
(`vector-inspector[mcp]` includes it), the ONNX runtime — no torch
install, so a bare `uvx vector-inspector-mcp` embeds text out of
the box. Same model and dimension as the old sentence-transformers
default, so existing collections keep working.

Resolution order for both add and search, per collection:

1. An explicitly recorded model (desktop app: embedding settings
   for the collection, saved in SettingsService).
2. Dimension lookup: the registry maps the collection's vector
   dimension to a model — 384 dims resolves to
   `all-MiniLM-L6-v2` via sentence-transformers. If that library
   is not installed, resolution fails with a clear error (a 512-dim
   CLIP collection never silently gets 384-dim vectors either).
3. The sentence-transformers default (`DEFAULT_MODEL`).

So 384-dim collections use the sentence-transformers runtime —
same model, same dimensions, same results as the desktop app.
Fastembed is available for explicit per-collection opt-in but is
never picked automatically.

- **Text search needs sentence-transformers**: install
  `vector-inspector[embeddings]` (which also includes fastembed).
  With it installed, the dimension lookup uses it for 384-dim
  collections, as before. To force a specific runtime for one
  collection, record it in the desktop app's embedding settings
  for that collection.
- **No model at all**: `vi_search` with `query_texts` fails with a
  clear error telling the agent to install fastembed
  (`pip install vector-inspector[mcp]`) or pass `query_embeddings`
  instead — it never silently falls back to a different model.
- **Text-only add embeds**: `vi_add_items` with documents and no
  embeddings computes them with the configured model for the
  collection (LanceDB and Milvus included — they used to store zero
  vectors). If embedding fails, or the computed dimension does not
  match the collection, the add fails loudly instead of storing
  unsearchable data.

## Safety

- **Telemetry is forced off** in the server process: the CLI sets
  `VI_NO_TELEMETRY=1`, and server startup additionally neutralises
  `TelemetryService.send_event` in-process. This is necessary
  because the telemetry service defaults to enabled when its
  setting is unset, and the env var alone does not cover the
  `log_tracked_error` path the provider layer uses. The patch is
  process-local and touches no user settings.
- **ONNX Runtime telemetry is off by default**: the CLI sets
  `ORT_DISABLE_TELEMETRY=1` before any ONNX Runtime import, and
  the FastEmbed provider does the same before importing fastembed.
  ONNX Runtime 1.29+ ships telemetry ON by default on Linux and
  POSTs trace events (including a persistent device ID, launch
  path, and model names) to Microsoft's 1DS backend
  (`mobile.events.data.microsoft.com`). The library's own
  `disable_telemetry_events()` does not stop it, and it ignores
  `DO_NOT_TRACK`. The env var must be set **before launch** — it
  is read when ONNX Runtime initializes. To opt back in, set
  `ORT_DISABLE_TELEMETRY=0` before launching the server; the CLI
  and provider both respect an explicit setting and never override
  it.
- **`--read-only`** blocks all eight mutating tools.
- **`vi_get_items` pages with a capped limit** (default 50, max
  100) — no unbounded collection dumps into an agent's context.
- **No secrets in tool output**: connection info and errors are
  stripped of `api_key` / `password` / `token` / `secret` keys.
- **stdout is the protocol wire**: the server never `print()`s
  while serving; logging goes to stderr. (Note: one provider
  module, `lancedb_connection`, still has a `print()` on a failure
  path; the MCP SDK diverts flushed stdout to stderr while serving,
  so the wire is protected — see the spike's Inspector
  verification notes.)

## Tests

```bash
# Qt-free venv (no PySide6): the MCP tests only.
pytest tests/test_mcp_config.py tests/test_mcp_import_no_qt.py tests/test_mcp_server.py \
  --noconftest -o addopts=""

# Full dev env (with PySide6 + provider extras): runs under the
# repo's conftest like everything else.
pytest tests/test_mcp_config.py tests/test_mcp_import_no_qt.py tests/test_mcp_server.py
```

- `test_mcp_import_no_qt.py` — the gate test, kept permanently: the
  provider layer and the MCP server import in a subprocess with
  PySide6 blocked, and the server lists exactly the 16 `vi_*` tools.
- `test_mcp_server.py` — every tool's result shape plus one
  realistic failure each, against local Chroma (persistent) and
  LanceDB fixtures, through real MCP dispatch (`server.call_tool`).
  No test needs cloud credentials.
- `test_mcp_config.py` — connection-spec parsing, including the
  refusal of literal secrets.

## What changed to get Qt-free imports (spike)

Two files, lazy/deferred imports only — no provider code changed,
no abstraction rewritten:

- `src/vector_inspector/services/__init__.py` — names now resolve
  lazily (PEP 562 `__getattr__`). Importing the package no longer
  pulls in `task_runner`, which subclasses `QThread` at module
  level. `from vector_inspector.services import TaskRunner` behaves
  exactly as before when PySide6 is installed.
- `src/vector_inspector/services/settings_service.py` — the
  module-level `PySide6.QtCore` import (used only for a
  settings-changed signal emitter the UI consumes) is deferred into
  `SettingsService.__init__`, with a no-op `_NullSignals` fallback
  when Qt is unavailable.
