---
name: mcp-ingest-files-server-side
description: >-
  Vector Inspector MCP vi_ingest_files: server-side ingest with GUI reuse,
  paragraph chunking, extraction, and hash dedup with overwrite
metadata:
  type: decision
  tags:
    - mcp
    - ingest
    - vector-inspector
---

# MCP ingest: server-side file ingest (vi_ingest_files), GUI-aligned chunking, dedup, extraction

vi_ingest_files (src/vector_inspector/mcp/server.py, stacked branch feat/mcp-ingest-files off feat/mcp-create-connection / PR #45) reads files from disk inside the server and embeds through the existing add_items path. Rationale: passing file contents through an LLM's tool arguments doubles context cost and does not scale to a repo tree; the agent passes only paths and receives counts.

Chunking aligned with GUI FileIngestionService: MCP imports and reuses its _chunk_text splitter and _extract_text directly (verified Qt-free by tests/test_mcp_import_no_qt.py gate; no copies). Blank-line paragraphs, hard-split long paragraphs, default max 1000 chars (GUI dialog default); chunk_chars=0 disables chunking to one doc truncated at 6000. Ids use GUI scheme <md5>-<chunk_index> with parent_id/file_hash metadata; metadata mirrors GUI fields (file_path, filename, format, file_type=document, char_count, word_count, chunk_total, ingested_at; page_count for PDFs). Stored document is the full chunk (GUI stores a 512-char snippet).

Extraction: PDF/DOCX via lazy pypdf/python-docx, HTML/XML tag stripping, reused _extract_text. The mcp extra in pyproject now includes pypdf and python-docx (both PDM group and optional-dependencies kept in sync). Extraction failures are per-file failures, never fatal to the run. Other files: strict UTF-8 decode, NUL sniff; binary/empty skipped and counted.

Dedup/overwrite (GUI semantics, improved): overwrite=False default skips files whose chunks exist complete (skipped_duplicate); partial same-hash chunks are deleted and redone; stale chunks for the same file_path from an edited earlier version are deleted before re-adding (GUI hash cleanup alone misses edited files). overwrite=True re-adds complete files. Batch write failure deletes the current batch's chunk ids so retries start clean. IMPORTANT provider quirks found by tests: LanceDB get_all_items ignores its where filter, and LanceDB get_items omits the ids key from results. GUI dedup helpers relying on those are therefore unreliable on LanceDB. MCP dedup instead uses direct id lookups (conn.get_items by candidate ids, matched count from returned ids or documents) and Python-side metadata scans for file_path cleanup.

Paths: files and directories mixed; directories recurse by default and prune .git; include/exclude fnmatch on name or full path (exclude wins); git_tracked_only expands directories via git ls-files. Missing paths are per-path failures. Result reports counts/failures only (added, files, skipped_binary/empty/excluded/duplicate, truncated, failed capped), never contents. Writable-gated via MUTATING_TOOLS.

Safety note documented in tool/skill/docs: anything readable in ingested files (secrets included) lands in the database; exclude sensitive files explicitly. Local stdio trust model, same as embedded DB paths.
