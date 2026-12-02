import json
import urllib.request

from agent_memory.live import build_live_state, build_prompt_at, ensure_live_server
from agent_memory.tests.helpers import MemoryTestCase


class LiveUiTests(MemoryTestCase):
    def test_goals_guardrails_summaries_and_dead_end_branch(self) -> None:
        # Goal 1 (eventually becomes 'done' when Goal 2 is created)
        self.memory.save("Normalize webhook headers\nPreserve raw bytes", {"role": "goal"})
        self.memory.save("Reject unsigned payloads", {"role": "guardrail"})
        self.memory.save("Added RawBodyMiddleware")
        self.memory.summarize("Webhook HMAC verified")

        # Goal 2 (active 'working' goal with a branch reset / dead end)
        self.memory.save(
            "Fix duplicate checkout writes\nVerify 502 retry safety",
            {"role": "goal"},
        )
        self.memory.save("Keep public API unchanged", {"role": "guardrail"})

        # Branch point commit
        (self.path / "checkout.py").write_text("v1 = True\n")
        branch_point = self.memory.save("Added request_id column")

        # Dead-end attempt on initial branch ('main')
        (self.path / "checkout.py").write_text("row_lock = True\n")
        failed_step = self.memory.save("Tried SELECT FOR UPDATE")

        # Agent realizes dead end -> resets back to branch_point on 'upsert-fix'
        self.memory.branch(branch_point, "upsert-fix", "Dead end: DB row lock deadlocks")

        # Continue from branch_point on 'upsert-fix'
        (self.path / "checkout.py").write_text("upsert = True\n")
        active_tip = self.memory.save("Upsert on idempotency_key passes")

        # Edit checkout.py after save to trigger drift
        (self.path / "checkout.py").write_text("upsert = True  # edited\n")

        state = build_live_state(self.memory)
        self.assertEqual(state["branch"], "upsert-fix")
        self.assertEqual(state["totalGoals"], 2)

        working = state["goals"][0]
        done = state["goals"][1]
        self.assertEqual(working["status"], "working")
        self.assertEqual(done["status"], "done")
        self.assertEqual(len(working["goalLines"]), 2)
        self.assertIn("Keep public API unchanged", working["guardrails"])

        by_type = {c["type"]: c for c in working["commits"]}
        self.assertIn("deadend", by_type)
        dead = by_type["deadend"]
        self.assertEqual(dead["branchFrom"], branch_point)
        self.assertEqual(dead["title"], "Dead end: DB row lock deadlocks")
        self.assertEqual([ch["id"] for ch in dead["children"]], [failed_step])

        tip_node = next(c for c in working["commits"] if c["id"] == active_tip)
        self.assertEqual(tip_node["drift"], "checkout.py")
        self.assertIn("# MEMORY STATE", tip_node["prompt"])
        self.assertEqual(self.memory.view().snapshot()["branch"], "upsert-fix")

    def test_build_prompt_at_reconstructs_historical_packet(self) -> None:
        self.memory.save("Fix race condition", {"role": "goal"})
        self.memory.save("Keep schema backward-compatible", {"role": "guardrail"})
        early = self.memory.save("Reproduced double write in test_race.py")
        self.memory.save("Later unrelated note")

        pkt = build_prompt_at(self.memory, early[:8])
        self.assertEqual(pkt["id"], early)
        self.assertIn("# MEMORY STATE", pkt["packet"])
        self.assertIn("Fix race condition", pkt["packet"])
        self.assertIn("Keep schema backward-compatible", pkt["packet"])
        self.assertIn("Reproduced double write", pkt["packet"])
        self.assertNotIn("Later unrelated note", pkt["packet"])

    def test_live_http_endpoints_and_inspect_roundtrip(self) -> None:
        target_file = self.path / "app.py"
        target_file.write_text("version = 1\n")
        c1 = self.memory.save("Version 1 snapshot")
        target_file.write_text("version = 2\n")
        self.memory.save("Version 2 snapshot")

        url = ensure_live_server(self.path, port=0)

        # GET / serves live HTML
        with urllib.request.urlopen(f"{url}/", timeout=2) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn("agent-memory", html)

        # GET /api/state
        with urllib.request.urlopen(f"{url}/api/state", timeout=2) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        self.assertIsNone(st["inspecting"])
        self.assertGreaterEqual(st["totalCommits"], 2)

        # POST /api/inspect restores Version 1 snapshot
        req = urllib.request.Request(
            f"{url}/api/inspect",
            data=json.dumps({"id": c1[:8]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(out["ok"])
        self.assertEqual(target_file.read_text(), "version = 1\n")
        self.assertEqual(out["state"]["inspecting"]["id"], c1)

        # POST /api/inspect_done restores Version 2 on home branch
        req_done = urllib.request.Request(
            f"{url}/api/inspect_done",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_done, timeout=2) as resp:
            out_done = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(out_done["ok"])
        self.assertEqual(target_file.read_text(), "version = 2\n")
        self.assertIsNone(out_done["state"]["inspecting"])
