Align on the Goal and Guardrails before writing code.

Interview the user ONE concise question at a time covering:
1. Exact Goal & acceptance check
2. Non-goals / out-of-scope boundaries
3. Hard Guardrails / invariants that must stay true

Do NOT edit files or save memory during the interview. Once aligned, present the proposed `Goal` and `Guardrails` clearly and ask for confirmation. ONLY after the user confirms, call `memory_save(..., role="goal")` and `memory_save(..., role="guardrail")`.
