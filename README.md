<img src="docs/assets/headline.png" alt="agent-memory" width="100%">

Local Git-backed memory for agents that work across sessions.

Ordinary chat stays in chat. The notebook tracks four explicit things inside `.agent_memory/` (separate from your project's `.git/`):

- **Goal.** Set explicitly with `/agent_memory_goal …` or `Goal: …` (or interactively via `/agent_memory_grill_me`).
- **Guardrails.** Pinned constraints (`/agent_memory_guardrail …` or `Guardrail: …`) that survive summaries.
- **Decisions, dead ends, and handoffs.** Saved with `memory_save` (or `/agent_memory_save`), folded with `memory_summarize`, and searched on demand with `memory_find`.
- **Code snapshots & drift.** Every note commits a Git snapshot of your files. Edited files stamp affected notes `[stale]` and show a 1-line uncheckpointed-edits nudge; `memory_inspect(id)` rewinds files safely.

The state packet is deterministically compiled (≤1,200 characters, zero LLM calls). The Python API works without an IDE or model service. [How Agent Memory works](docs/how-agent-memory-works.html)

[Overview (PDF)](paper/agent_memory_overview.pdf) · [Technical paper (PDF)](paper/agent_memory_paper.pdf) · [Paper (Markdown)](paper/PAPER.md)

## Independent evaluation — AML Cycle 2 (2026)

The `agent-memory` submission was accepted on all three tracks of the **Agent Memory League (AML) Cycle 2 Open-source Methods leaderboard**. The organizing committee verified the final scores on 19 November 2026.

| Track | Score | Rank |
| --- | ---: | ---: |
| [Textual](https://agentmemories.ai/leaderboard/academic/textual) | 56.56 | 52 / 89 |
| [Multimodal](https://agentmemories.ai/leaderboard/academic/multimodal) | 34.34 | 13 / 18 |
| [Coding](https://agentmemories.ai/leaderboard/academic/coding) | 56.67 | 16 / 20 |

These are **official competition results**, not author-run benchmark numbers. Track scores are not directly comparable. See [AML results and provenance](benchmarks/aml/README.md) for limitations and submission-reproduction status.

## Author-run experiments — MemoryArena

[MemoryArena](https://huggingface.co/datasets/ZexueHe/memoryarena) `formal_reasoning_phys` (ICML 2026): 20 physics papers, 86 subtasks, chains up to 12 steps. The following results were obtained in author-run experiments; they are **not independently certified AML scores**. Figures below are from [`benchmarks/memoryarena/results_2026_10_14.json`](benchmarks/memoryarena/results_2026_10_14.json) (14 Oct 2026).

Success rate is the share of papers whose last subtask is correct. Progress is the share of subtasks solved.

### Papers solved

| System | Model | Success | Progress | Memory tokens |
| --- | --- | ---: | ---: | ---: |
| agent-memory, one full lookup | gpt-5.6-sol | 100% (20/20) | 100% | 968 |
| agent-memory, state packet only | gpt-5.6-sol | 75% (15/20) | 85.8% | 197 |
| no memory | gpt-5.6-sol | 35% (7/20) | 59.3% | 0 |
| agent-memory, one full lookup | gpt-5-mini | 50% (10/20) | 60.2% | 1,435 |
| agent-memory, state packet only | gpt-5-mini | 50% (10/20) | 56.9% | 198 |
| BM25 chunks, same harness | gpt-5-mini | 25% (5/20) | 50.5% | 244 |
| Mem0-style facts, same harness | gpt-5-mini | 15% (3/20) | 38.9% | 109 |
| no memory | gpt-5-mini | 5% (1/20) | 32.2% | 0 |

On `gpt-5.6-sol`, step 1 is already 20/20, and one full lookup then passes all 86 subtasks. The state packet alone finishes 15 of 20 papers, at 197 memory tokens and no tool call. On `gpt-5-mini`, step 1 is 12/20. One full lookup finishes 10 of 20 papers, against 1 of 20 with no memory.

Published MemoryArena physics rows, for context (not rerun in this repo): Letta / MemGPT 45% success and 65% progress; GPT-5.1-mini long context 45% and 60%.

### Depth on gpt-5.6-sol

Subtasks passed. The count of papers still in the chain drops as the step number rises.

| Step | Papers | No memory | State packet | Full lookup |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 20 | 20 | 20 | 20 |
| 2 | 20 | 9 | 18 | 20 |
| 4 | 10 | 4 | 6 | 10 |
| 8 | 3 | 2 | 2 | 3 |
| 12 | 1 | 0 | 0 | 1 |

Full lookup passes every step, including steps 11 and 12 of the 12-step paper. The state packet misses those two steps.

### Equations kept

Exact ground-truth equation recall on the 66 subtasks that depend on an earlier step. Prompt size is the memory text for that subtask, in estimated tokens.

| System | Recall | Prompt tokens |
| --- | ---: | ---: |
| no memory | 10.4% | 66 |
| Mem0-style facts | 37.0% | 187 |
| BM25 chunks | 53.9% | 374 |
| agent-memory, state packet | 52.5% | 338 |
| agent-memory, one full lookup | 100% | 1,565 |

```bash
python3 examples/memoryarena_online_benchmark.py --official-gpt5mini
```

## Install

```bash
pip install "agent-memory[cursor] @ git+https://github.com/dorianherle/agent_memory.git@main"
cd your-project
agent-memory cursor install
```

Reload MCP in Cursor Settings, then Tools & MCP, and open a new Agent chat.

Or paste this into a Cursor agent:

```text
Install agent-memory in this project (.venv/bin/python -m pip install "agent-memory[cursor] @ git+https://github.com/dorianherle/agent_memory.git@main") and run `.venv/bin/python -m agent_memory.cli cursor install --python .venv/bin/python --skip-gemini --no-interactive`. Verify `.cursor/mcp.json`, `.cursor/hooks.json`, and `.agent_memory/` exist, and ensure `.agent_memory/` is in `.gitignore`.
```

For semantic search on top of local SQLite FTS5, pass `--gemini-api-key "$GEMINI_API_KEY"` instead of `--skip-gemini`.

## Use

### Cursor

`agent-memory cursor install` wires MCP tools, hooks, and four slash commands (`/agent_memory_goal`, `/agent_memory_guardrail`, `/agent_memory_save`, `/agent_memory_grill_me`). Each turn packet fits within 1,200 characters:

```text
## Goal
[a1b2c3d4] Fix duplicate checkout writes

## Guardrails
[e5f6a7b8] Keep the public API unchanged

## Handoff
[11111111] Idempotency patch ready
Rejected: blind retry duplicates writes.
Next: pytest tests/test_checkout.py -k retry
Open: does the timeout fixture reproduce production?

## Related
[88de104c] [stale] Dead end: advisory lock dropped by pooler … [more]
```

| Tool | What it does |
| --- | --- |
| `memory_save` | Save a finding, decision, handoff (`handoff=True`), or confirmed `role="goal"`/`"guardrail"` |
| `memory_summarize` | Fold finished notes into one summary (`covers`) while keeping Goal & Guardrails pinned |
| `memory_find` | Search notes (`full=True` or `ids=[...]` returns uncut bodies) |
| `memory_history` / `memory_delete` | View timeline headlines or tombstone noisy notes |
| `memory_inspect` / `memory_inspect_done` / `memory_branch` | Inspect an older file snapshot, or pivot onto a new branch |

### Python

```python
from openai import OpenAI
from agent_memory import Memory, wrap

mem = Memory(".")
mem.save("Fix duplicate checkout writes", {"goal": True})

client = wrap(OpenAI(), mem)
resp = client.chat.completions.create(
    model="gpt-5",
    messages=[{"role": "user", "content": "Why does checkout double-charge?"}],
)
```

### Cursor SDK

```python
from cursor_sdk import Agent, LocalAgentOptions

with Agent.create(
    model="composer-2.5",
    local=LocalAgentOptions(cwd=".", setting_sources=["project"]),
) as agent:
    print(agent.send("What do we already know?").wait().result)
```

## Citation

Dorian Herle (`herle.dorian@gmail.com`)

```bibtex
@article{herle2026agentmemory,
  title  = {Agent Memory: Deterministic Bounded State Packets, Git-Snapshot Lineage, and Consecutive Compression for Long-Horizon AI Agents},
  author = {Herle, Dorian},
  year   = {2026},
  month  = {October},
  url    = {https://github.com/dorianherle/agent_memory}
}
```
