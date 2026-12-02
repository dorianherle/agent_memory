---
name: agent-memory
description: Use agent-memory to manage explicit Goals and Guardrails, recall saved decisions and dead ends, summarize finished milestones, and inspect or restore Git snapshots.
---

# Agent Memory

Each note is a Git commit with a snapshot of the project files. The notebook
lives in `.agent_memory/`; the project's `.git/` is never touched.

## Explicit Goals & Guardrails (no chat guessing)

Ordinary conversation is never saved to memory. Reply naturally to small talk or
questions without searching memory or recapping old tasks.

Goals and Guardrails are created **explicitly**:
- `/agent_memory_goal <text>` or `Goal: <text>` sets or replaces the active **Goal**.
- `/agent_memory_guardrail <text>` or `Guardrail: <text>` pins a **Guardrail** that survives summaries.
- `/agent_memory_grill_me` interviews the user **one question at a time** on scope, non-goals, and invariants until they confirm, then saves them with `memory_save(..., role="goal")` and `memory_save(..., role="guardrail")`.
- `/agent_memory_save` (or `Handoff: <text>`) records a transfer checkpoint.

Never invent or overwrite a Goal or Guardrail without explicit user instruction or confirmation.

## Query on demand

Read the codebase directly (`rg`, file reads, tests) for current state. Query
`memory_find` or `memory_history` when you need to recall:
- **Dead ends & reverted experiments** that left no trace in the working tree
- **Non-obvious decisions & rationale**
- **Earlier checkpoints**

`memory_find(query=..., full=True)` or `memory_find(ids=[...], full=True)` retrieves uncut bodies.
`[stale]` means supporting files changed since the note was saved — check current files before trusting the note.

## Tools

| Tool | Use |
|---|---|
| `memory_save(text, role="note", files=None, handoff=False, agent=None, payload=None)` | Save a dead end, decision, pre-edit checkpoint, handoff (`handoff=True`), or user-confirmed `role="goal"`/`"guardrail"`. |
| `memory_summarize(text, agent=None)` | Fold recent work notes behind one summary commit (`covers`) while keeping Goal & Guardrails pinned. |
| `memory_find(query=None, text=None, ids=None, all_branches=False, full=False, limit=None)` | Search notes (SQLite FTS5 + optional HNSW embeddings). |
| `memory_history(full=False)` | Chronological work-note headlines; `full=True` includes folded steps and bodies. |
| `memory_delete(ids)` | Hide mistaken or noisy notes with a tombstone; Git retains the snapshots. |
| `memory_inspect(id)` | Temporarily restore files to snapshot `id` (blocks writes until closed). |
| `memory_inspect_done()` | Leave inspect mode and restore the current branch's files. |
| `memory_branch(id, name, label)` | Summarize the current line as `label`, then restore files to `id` on branch `name`. |

## Writing clean notes & handoffs

Put a crisp headline under 100 characters on line 1. Below it, use structured lines so
the deterministic state compiler prioritizes them automatically:
- `Decision: <choice and why>`
- `Rejected: <failed approach and observed error>`
- `Evidence: <test command / file path>`
- `Next: <immediate next action>`
- `Open: <unresolved question or blocker>`

If the state packet shows `Uncheckpointed edits: ...`, call `memory_save` once a coherent decision or milestone lands.

## References

- [Worked examples](playbooks.md)
- [Storage and API details](internals.md)
