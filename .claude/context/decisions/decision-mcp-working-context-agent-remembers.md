---
name: mcp-working-context-agent-remembers
description: >-
  Vector Inspector MCP has no active connection or collection state; the agent
  tracks the working pair and asks with a list when ambiguous
metadata:
  type: decision
  tags:
    - mcp
    - vector-inspector
    - workflow
---

# MCP working context: agent remembers, server stays stateless

Decision: the Vector Inspector MCP server keeps NO current/active connection or collection pointer. Every tool call names connection (and usually collection) explicitly, and the registry only holds named configs plus live connections. Shared server-side active state was rejected because two clients on one server would race and overwrite each other's context, and persisted active state would go stale across restarts.

Instead the agent/LLM tracks the working (connection, collection) pair in its conversation context, states it plainly when it changes, and rediscovers it at session start via vi_list_connections then vi_list_collections (skill workflow steps 0-1). If the pair is ambiguous, the agent presents a numbered list of candidates and asks the user. Never guess a database.

Recorded in .claude/skills/vector-inspector-mcp/SKILL.md workflow step 0.
