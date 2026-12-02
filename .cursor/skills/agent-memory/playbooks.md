# Playbooks

Short worked sequences for common situations.

## 1. Starting a task cleanly (`/agent_memory_grill_me` or `/agent_memory_goal`)

When requirements or boundaries have any ambiguity, run `/agent_memory_grill_me`.
Ask one short question at a time until the Goal and Guardrails are crisp, show
them for confirmation, then save:

```python
memory_save(text="Fix duplicate checkout writes under webhook retry", role="goal")
memory_save(text="Keep public CheckoutResponse schema and routes unchanged", role="guardrail")
```

## 2. Structured experiment with automatic rollback (`begin` / `accept` / `reject`)

Establish the baseline once, checkpoint verified milestones with `evidence` and `alternatives`, and let `reject` recover automatically without commit hashes:

```python
memory_begin(intent="Refactor checkout retry handler")
# after validating an intermediate milestone:
memory_accept(
    text="Extracted idempotent token validator",
    evidence="pytest tests/test_tokens.py -> 14 passed",
    alternatives=["Advisory lock", "UNIQUE constraint"],
)
# if an attempt fails:
memory_reject(
    reason="pg_advisory_lock dropped under PgBouncer transaction pooling",
    evidence="pytest tests/test_checkout.py::test_pool_recycle -> FAILED",
    tried="Advisory lock",
    exhausted=True,
)
```

For manual historical branching to an arbitrary commit SHA, `memory_branch(id=..., name=..., label=...)` remains available.

## 3. Recording a dead end so future sessions don't repeat it

```python
memory_save(
    text="Dead end: pg_advisory_lock dropped by PgBouncer transaction pooling\n"
         "Rejected: session-level advisory lock across multi-statement checkout.\n"
         "Evidence: tests/test_checkout.py::test_pool_recycle failed.\n"
         "Next: enforce UNIQUE(merchant_id, idempotency_key) in Postgres.",
    files=["src/checkout.py"],
    handoff=True,
)
```

## 4. Comparing against how code used to work

```python
memory_save(text="Checkpoint before inspecting last known-good snapshot")
memory_inspect(id="39d43eec")
# read files only — writes are blocked while inspecting
memory_inspect_done()
```

## 5. Closing a milestone

Fold raw investigation steps into one clean summary so the next session starts crisp:

```python
memory_summarize(
    text="Idempotency fix landed; duplicate webhook retries now return cached receipt\n"
         "Decision: UNIQUE(merchant_id, idempotency_key) in src/checkout.py.\n"
         "Rejected: pg_advisory_lock under transaction pooling.\n"
         "Evidence: pytest -q -> 129 passed.\n"
         "Open: confirm 24h key-expiry TTL with billing team.",
)
```
