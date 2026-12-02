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

## 2. Risky refactor with a rollback checkpoint

Save **before** the edit so the snapshot captures the clean pre-refactor files:

```python
memory_save(text="Pre-refactor checkpoint: 42 call sites of get_cwd, 127 tests green\nNext: rename across src/", handoff=True)
```

If the refactor goes sideways and the user agrees to roll back:

```python
memory_branch(
    id="<checkpoint_id>",
    name="rename-v2",
    label="Flat rename broke dynamic plugin lookup; keeping get_cwd alias next",
)
```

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
