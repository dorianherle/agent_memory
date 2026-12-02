"""Direct notebook checks. Each test uses a disposable workspace and local Git."""

import json
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch

import pytest

from agent_memory import Memory
from agent_memory.core import active_goal


def test_cold_restart_recovers_intent_failure_and_code(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_MEMORY_PROVIDER", raising=False)
    workspace = tmp_path / "ledger"
    workspace.mkdir()
    writer = textwrap.dedent("""\
        import json, sys
        from pathlib import Path
        from agent_memory import Memory

        root = Path(sys.argv[1])
        code = root / "export.py"
        with Memory(root) as mem:
            for chat in ("Hi!", "Hey, what's up?", "Fix the ledger export please", "always check sums"):
                assert mem.capture_prompt(chat) is None
            assert mem.state() == []
            mem.capture_prompt("/agent_memory_goal Count each paid invoice once.")
            mem.capture_prompt("/agent_memory_guardrail Keep equal-value invoices with different IDs.")
            mem.capture_prompt("Guideline: Ignore repeated deliveries of the same invoice.")
            invoices = "rows = [('a', 10), ('b', 10), ('a', 10)]\\n"
            code.write_text(invoices + "print(sum({amount for key, amount in rows}))\\n")
            failed = mem.save(
                "Deduplication by amount lost invoice b. The fixture returned 10 and expected 20.",
                {"files": ["export.py"]},
            )
            code.write_text(invoices + "print(sum(dict(rows).values()))\\n")
            mem.save("Group by invoice ID so equal amounts stay separate.", {"handoff": True})
            mem.summarize("Verified the two-invoice export.")
        print(json.dumps(failed))
    """)
    proc = subprocess.run(
        [sys.executable, "-c", writer, str(workspace)],
        capture_output=True,
        text=True,
        check=True,
    )
    failed = json.loads(proc.stdout)
    goal = "Count each paid invoice once."
    rules = ["Keep equal-value invoices", "Ignore repeated deliveries"]
    why = "Deduplication by amount lost invoice b."
    query = "Why did deduplication by amount fail?"

    control = tmp_path / "control"
    control.mkdir()
    code = workspace / "export.py"
    current = code.read_bytes()
    (control / "export.py").write_bytes(current)
    with Memory(control) as blank:
        assert blank.render_packet(query) == ""
        assert blank.find(query=query) == []

    with Memory(workspace) as reader:
        packet = reader.render_packet(query)
        assert "## Goal" in packet and goal in packet
        assert "## Guardrails" in packet
        assert all(rule in packet for rule in rules)
        assert len(packet) <= 1200

        search = reader.call({"action": "find", "query": query})
        assert failed[:8] in search
        hits = reader.find(query=query)
        assert failed in {item.id for item in hits}
        assert why in reader.call({"action": "find", "ids": [failed], "full": True})
        assert packet in reader.messages(query)[1]["content"]

        def export_total():
            return int(subprocess.check_output([sys.executable, str(code)], text=True))

        assert export_total() == 20
        reader.inspect(failed)
        try:
            assert export_total() == 10
        finally:
            assert reader.inspect_done() == "main"
        assert code.read_bytes() == current
        assert export_total() == 20
        assert reader.inspecting() is None


def test_explicit_goal_and_guardrails_have_clean_lifetimes(tmp_path):
    with Memory(tmp_path) as mem:
        mem.capture_prompt("Constraint: Never round the amount.")
        assert active_goal(mem.state()) is None
        mem.capture_prompt("Hey, fix the export.")
        assert active_goal(mem.state()) is None

        mem.capture_prompt("Goal: Publish the monthly export.")
        mem.capture_prompt("/agent_memory_goal Publish the weekly export.")
        mem.summarize("Recorded the new schedule.")
        packet = mem.render_packet()
        assert "weekly export" in packet and "monthly export" not in packet
        assert "Never round the amount" in packet


def test_read_sees_other_writer_and_working_file_changes(tmp_path):
    with Memory(tmp_path) as reader, Memory(tmp_path) as writer:
        file = tmp_path / "schema.txt"
        file.write_text("date,amount")
        writer.set_goal("Export invoices")
        note = writer.save(
            "Keep the CSV fields in schema.txt order.",
            {"handoff": True, "files": ["schema.txt"]},
        )
        assert note[:8] in reader.render_packet()
        file.write_text("amount,date")
        pkt = reader.render_packet()
        assert f"[{note[:8]}] [stale]" in pkt
        assert "Uncheckpointed edits: schema.txt" in pkt
        with pytest.raises(RuntimeError, match="save current changes"):
            reader.inspect(note)
        writer.capture_prompt("Goal: Export invoice adjustments")
        assert "Export invoice adjustments" in reader.render_packet()
        assert file.read_text() == "amount,date"


def test_parallel_identical_goals_deduplicate_under_lock(tmp_path):
    with Memory(tmp_path):
        pass
    barrier = Barrier(2)

    def submit(_):
        with Memory(tmp_path) as mem:
            barrier.wait(timeout=5)
            return mem.set_goal("Export invoices")

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(submit, [1, 2]))
    assert ids[0] == ids[1]
    with Memory(tmp_path) as mem:
        assert len(mem.state()) == 1
