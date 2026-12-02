Set the active project Goal in Agent Memory.

If the user provided goal text after `/agent_memory_goal`, confirm that the hook saved it (or call `memory_save(text=..., role="goal")` if not yet saved) and proceed.
If no text was provided, ask the user for the one-sentence Goal before saving.
