import unittest

from agent_memory.core import parse_command
from agent_memory.tests.helpers import MemoryTestCase


class StateTests(MemoryTestCase):
    def test_parse_command_recognizes_explicit_triggers_only(self) -> None:
        self.assertEqual(parse_command("/agent_memory_goal Ship v2"), ("goal", "Ship v2"))
        self.assertEqual(parse_command("Goal: Ship v2"), ("goal", "Ship v2"))
        self.assertEqual(parse_command("/agent_memory_guardrail Keep REST schema"), ("guardrail", "Keep REST schema"))
        self.assertEqual(parse_command("Guardrail: Keep REST schema"), ("guardrail", "Keep REST schema"))
        self.assertEqual(parse_command("Constraint: No breaking routes"), ("guardrail", "No breaking routes"))
        self.assertEqual(parse_command("/agent_memory_save Ready for review"), ("handoff", "Ready for review"))
        self.assertEqual(parse_command("/agent_memory_save"), ("handoff", ""))
        self.assertEqual(parse_command("Handoff: Ready for review"), ("handoff", "Ready for review"))
        self.assertEqual(parse_command("/agent_memory_grill_me checkout"), ("grill_me", "checkout"))
        self.assertEqual(parse_command("hey what's up?"), (None, "hey what's up?"))
        self.assertEqual(parse_command("Please make sure tests pass"), (None, "Please make sure tests pass"))

    def test_ordinary_prompts_never_create_commits(self) -> None:
        for text in ("hey!", "fix the login bug", "always check line 12", "don't worry about it"):
            self.assertIsNone(self.memory.capture_prompt(text))
        self.assertEqual(self.memory.state(), [])

    def test_summary_hides_recent_steps(self) -> None:
        a = self.save("step a")
        self.save("step b")
        summary = self.memory.save("did a and b", summary=True)

        ids = [item.id for item in self.memory.state()]
        self.assertEqual(ids, [summary])
        self.assertEqual(self.memory.find(ids=a)[0].message, "step a")

    def test_state_orders_oldest_to_newest(self) -> None:
        self.save("step a")
        summary = self.memory.save("did a", summary=True)
        b = self.save("step b")
        self.assertEqual([item.id for item in self.memory.state()], [summary, b])

    def test_summary_keeps_earlier_summaries_visible(self) -> None:
        self.save("step a")
        first = self.memory.save("summary one", summary=True)
        self.save("step b")
        second = self.memory.save("summary two", summary=True)
        self.assertEqual([item.id for item in self.memory.state()], [first, second])

    def test_summary_without_recent_steps_is_a_plain_entry(self) -> None:
        self.save("step a")
        first = self.memory.save("did a", summary=True)
        second = self.memory.save("nothing left to fold", summary=True)
        item = self.memory.find(ids=second)[0]
        self.assertNotIn("covers", item.payload)
        self.assertEqual([entry.id for entry in self.memory.state()], [first, second])

    def test_state_keeps_duplicate_messages(self) -> None:
        self.memory.save("same message", allow_empty=True)
        self.memory.save("same message", allow_empty=True)
        messages = [item.message for item in self.memory.state()]
        self.assertEqual(messages, ["same message", "same message"])

    def test_branch_isolates_summary(self) -> None:
        a = self.save("step a")
        self.save("step b")
        self.save("step c")
        self.memory.save("summary of a, b and c", summary=True)

        branched = self.memory.branch(a, "retry", summary="b and c went nowhere")
        note = branched.save("went wrong after a", {"tag": "hint"}, allow_empty=True)
        self.assertEqual([item.id for item in branched.state()], [a, note])

    def test_goal_and_guardrails_survive_summarize(self) -> None:
        goal = self.memory.set_goal("Fix duplicate checkout writes")
        guard = self.memory.add_guardrail("Keep public API unchanged")
        step = self.save("investigated retry path")
        summary = self.memory.summarize("Retry fix verified")

        state_ids = [item.id for item in self.memory.state()]
        self.assertIn(goal, state_ids)
        self.assertIn(guard, state_ids)
        self.assertIn(summary, state_ids)
        self.assertNotIn(step, state_ids)

        packet = self.memory.render_packet()
        self.assertIn("## Goal", packet)
        self.assertIn("Fix duplicate checkout writes", packet)
        self.assertIn("## Guardrails", packet)
        self.assertIn("Keep public API unchanged", packet)
        self.assertIn("## Handoff", packet)
        self.assertIn("Retry fix verified", packet)

    def test_new_goal_replaces_old_goal_and_old_goal_folds_on_summarize(self) -> None:
        old_goal = self.memory.capture_prompt("/agent_memory_goal Monthly export")
        new_goal = self.memory.capture_prompt("/agent_memory_goal Weekly export")
        packet = self.memory.render_packet()
        self.assertIn("Weekly export", packet)
        self.assertNotIn("Monthly export", packet)

        summary = self.memory.summarize("Schedule updated")
        covered = self.memory.find(ids=summary)[0].payload["covers"]
        self.assertIn(old_goal, covered)
        self.assertNotIn(new_goal, covered)

    def test_duplicate_goal_and_guardrail_are_deduplicated(self) -> None:
        g1 = self.memory.set_goal("Ship checkout fix")
        g2 = self.memory.set_goal("  ship   checkout FIX ")
        self.assertEqual(g1, g2)

        r1 = self.memory.add_guardrail("Never drop audit columns")
        r2 = self.memory.add_guardrail("never drop audit columns")
        self.assertEqual(r1, r2)

    def test_goal_and_guardrails_are_never_marked_stale(self) -> None:
        self.file.write_text("v1")
        goal = self.memory.set_goal("Update work.txt parser")
        guard = self.memory.add_guardrail("Keep work.txt backwards compatible")
        note = self.save("Verified work.txt v1")
        self.file.write_text("v2")
        packet = self.memory.render_packet("work.txt")
        goal_section = packet.split("## Handoff", 1)[0]
        self.assertNotIn("[stale]", goal_section)
        self.assertIn(goal[:8], goal_section)
        self.assertIn(guard[:8], goal_section)
        self.assertIn(f"[{note[:8]}] [stale]", packet)

    def test_uncheckpointed_edits_nudge_appears_when_files_dirty(self) -> None:
        self.file.write_text("clean")
        self.memory.set_goal("Track work.txt")
        self.assertNotIn("Uncheckpointed edits:", self.memory.render_packet())

        self.file.write_text("modified-without-save")
        packet = self.memory.render_packet()
        self.assertIn("Uncheckpointed edits: work.txt", packet)

        self.memory.save("Checkpointed work.txt edit")
        self.assertNotIn("Uncheckpointed edits:", self.memory.render_packet())

    def test_packet_related_follows_the_question(self) -> None:
        self.memory.set_goal("Maintain backend services")
        auth = self.save("Authentication now uses a timeout of 30 seconds.")
        invoice = self.save("Invoice export writes a CSV of paid bills.")
        self.save("Unrelated latest note", {"handoff": True})

        auth_text = self.memory.render_packet("authentication timeout")
        invoice_text = self.memory.render_packet("invoice export csv")
        auth_related = auth_text.split("## Related\n", 1)[1].split("\n\n## ", 1)[0]
        invoice_related = invoice_text.split("## Related\n", 1)[1].split("\n\n## ", 1)[0]
        self.assertIn(auth[:8], auth_related)
        self.assertNotIn(invoice[:8], auth_related)
        self.assertIn(invoice[:8], invoice_related)

    def test_packet_shows_inspect_banner(self) -> None:
        a = self.save("step a")
        self.save("step b")
        self.memory.inspect(a)
        try:
            packet = self.memory.render_packet()
            self.assertIn(f"INSPECTING [{a[:8]}]", packet)
            self.assertNotIn("Uncheckpointed edits:", packet)
        finally:
            self.memory.inspect_done()


if __name__ == "__main__":
    unittest.main()
