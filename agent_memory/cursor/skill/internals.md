# Internals

Exact mechanics of `agent-memory`.

## Storage model

The store is a private Git repository whose `--git-dir` is `.agent_memory/` and
whose `--work-tree` is the project root. Every ordinary `save()` runs `git add -A`
under `.agent_memory/AGENT_LOCK` and commits, so **each note is a message plus a
snapshot of the project files at that moment**.

The project's own `.git/` is never read or written. Excluded from snapshots
(`EXCLUDE_ENTRIES` in `git_ops.py`):

```text
.agent_memory/   .git/   .svn/   .hg/   .env   node_modules/
.venv/   venv/   __pycache__/   .pytest_cache/   <nested git repos>
```

Derived state inside `.agent_memory/` (rebuildable from Git history at any time):
- `catalog.sqlite3` — WAL-mode SQLite mirror with branch reachability (`ref_memories`), commit-file index (`commit_files`), and `FTS5` full-text index.
- `vectors-<hash>.hnsw` — optional `hnswlib` cosine ANN index when an embedding provider is configured.

## Explicit command parsing (`parse_command`)

Ordinary chat prompts never create Goals, Guardrails, or transcript commits.
`capture_prompt()` only writes to Git on explicit commands/prefixes:

| Input | Effect |
|---|---|
| `/agent_memory_goal <text>` or `Goal: <text>` | Saves active Goal (`payload={"goal": True, "user": True}`). Latest Goal wins. |
| `/agent_memory_guardrail <text>` or `Guardrail: <text>` (`Guideline:` / `Constraint:`) | Saves pinned Guardrail (`payload={"guardrail": True, "user": True}`). |
| `/agent_memory_save <text>` or `Handoff: <text>` | Saves explicit Handoff (`payload={"handoff": True, "user": True}`). |
| `/agent_memory_grill_me [topic]` | Triggers one-question-at-a-time alignment interview before saving Goal & Guardrails. |

Every non-empty prompt updates `.agent_memory/LAST_QUERY` so `render_packet()` can select query-matched `Related` notes.

## Deterministic 4-section state packet (`render_packet`)

`render_packet()` compiles active branch state into at most **1,200 characters**
with zero LLM calls:

1. `## Goal` — Latest explicit Goal (budget `360 + spare // 2`).
2. `## Guardrails` — Active Guardrails, newest first (budget `240`; if empty, `spare = 240` flows into Goal, Handoff, and Related).
3. `## Handoff` — Latest `handoff=True` note, else newest recent work note, else latest summary (budget `440 + spare // 3`).
4. `## Related` — Up to 3 active work notes matching the current query (budget `340 + spare // 3`).

Plus two automatic status lines when applicable:
- `INSPECTING [id8]: files rewound; inspect_done returns.` when detached in inspect mode.
- `Uncheckpointed edits: <files> — call memory_save when a milestone lands.` when working files differ from the latest memory commit (`dirty_files()`).

### `[stale]` drift detection (`stale_files`)

For each work note, Agent Memory tracks its declared `payload.files`, filenames
mentioned in its text, and files modified in its commit (global `Decision:` /
`Constraint:` / `Policy:` notes track only explicit/mentioned files). Before
rendering a packet or `find`/`history` output, those paths are compared against
later branch commits and live `git diff` — stamping `[stale]` if any file drifted.

## Folding (`memory_summarize`) & Tombstones (`memory_delete`)

- `memory_summarize(text)` writes a commit whose `payload.covers` lists all visible
  work notes on the branch (excluding the active Goal, Guardrails, and prior summaries).
  `catalog.state()` hides covered IDs from the active view while preserving every
  commit in Git and `memory_find`.
- `memory_delete(ids)` writes an append-only commit with `kind="delete"` and `target_id`
  (`_snapshot=False`). Default queries hide both tombstone and target; `include_historical=True`
  can still retrieve them.

## Snapshot movement & transactional experiments

- **Transactional lifecycle (`begin`, `accept`, `reject`, `suspend`, `resume`, `backtrack`, `check`):**
  - `accept` advances the checkpoint spine on the home branch (requiring modified workspace files unless `allow_empty=True`, and distinguishing explicit `evidence` from assertions).
  - `reject` uses an isolated `TX_INDEX`, `git commit-tree`, atomic `git update-ref` (`refs/heads/rejected/*`), and a write-ahead `RECOVERY_TX` journal to snapshot the failed workspace *before* restoring the active checkpoint via `git read-tree --reset -u` (never touching excluded files). `tried` options become `partially_explored` unless `exhausted=True` is explicitly set.
  - `suspend` archives interrupted work onto `refs/heads/suspended/*` without marking it failed; `resume` reloads it onto the working tree.
  - `backtrack` steps back to the nearest ancestor checkpoint with open frontier options.
  - `check` hashes `(base_id, tree_id, context_hash)` via a temporary index to catch duplicate experiments before execution.
- **Manual snapshot navigation (`inspect` & `branch`):**
  - `memory_inspect(id)` performs a forced detached checkout and writes `.agent_memory/INSPECTING`, blocking all writes until `memory_inspect_done()` restores the home branch.
  - `memory_branch(id, name, label)` saves `label` as a summary on the old branch, then checks out `id` onto branch `name` (or resumes an existing branch at that tip).
