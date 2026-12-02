Add a pinned Guardrail in Agent Memory that survives summaries.

If the user provided guardrail text after `/agent_memory_guardrail`, confirm that the hook saved it (or call `memory_save(text=..., role="guardrail")` if not yet saved).
If no text was provided, ask what constraint must stay true.
