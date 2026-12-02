"""Recovery contracts: evidence retention, bounded transfer, and stale dependencies."""
from agent_memory.tests.helpers import MemoryTestCase


class HandoffTests(MemoryTestCase):
    def test_multiline_user_guardrail_survives_fresh_client(self):
        from agent_memory import Memory

        text = "Keep region eu-west-3.\nNever enable public access."
        note = self.memory.add_guardrail(text)
        other = Memory(self.path)
        self.assertEqual(other.find(ids=note)[0].message, text)
        self.assertIn("eu-west-3", other.render_packet("Resume export"))
        other._catalog.close()

    def test_multiple_guardrails_render_in_packet(self):
        a = self.memory.add_guardrail("Keep region eu-west-3.")
        b = self.memory.add_guardrail("Never enable public access.")
        self.assertNotEqual(a, b)
        packet = self.memory.render_packet("Resume export")
        self.assertIn("## Guardrails", packet)
        self.assertIn("eu-west-3", packet)
        self.assertIn("Never enable public access", packet)

    def test_auto_handoff_retains_next_action(self):
        self.memory.set_goal("Fix consumer")
        self.memory.save("Consumer patch implemented")
        self.memory.save("Ready for validation\nNext: pytest -k redelivery", {"auto": True}, _snapshot=False)
        self.assertIn("Next: pytest -k redelivery", self.memory.render_packet())

    def test_explicit_handoff_survives_incidental_notes(self):
        note = self.memory.save("Parser patch ready\nNext: pytest -k escaped_quote", {"handoff": True})
        self.memory.save("README typo fixed")
        self.assertIn(note[:8], self.memory.render_packet("Continue parser"))
        self.assertIn("pytest -k escaped_quote", self.memory.render_packet("Continue parser"))

    def test_new_handoff_replaces_previous_one(self):
        old = self.memory.save("Next: test old parser", {"handoff": True})
        new = self.memory.save("Next: test new parser", {"handoff": True})
        packet = self.memory.render_packet("continue")
        self.assertIn(new[:8], packet)
        self.assertNotIn(old[:8], packet)

    def test_note_only_dependency_detects_unsaved_change(self):
        self.file.write_text("workers=6")
        self.memory.save("Initial config")
        note = self.memory.save("Workers 6 verified", {"files": ["work.txt"], "handoff": True})
        self.file.write_text("workers=18")
        self.assertIn(f"[{note[:8]}] [stale]", self.memory.render_packet("workers"))

    def test_latest_snapshot_detects_unsaved_change(self):
        self.file.write_text("workers=6")
        note = self.memory.save("Workers 6 verified")
        self.file.write_text("workers=18")
        self.assertIn(f"[{note[:8]}] [stale]", self.memory.render_packet("workers"))

    def test_priority_line_beyond_old_body_cap_is_visible(self):
        self.memory.save(
            "Migration findings\n"
            + "Ordinary progress without decision changes.\n" * 30
            + "Rollback: migrate --restore cp-17"
        )
        self.assertIn("Rollback: migrate --restore cp-17", self.memory.render_packet("rollback"))

    def test_full_find_can_retrieve_tail_without_expanding_default(self):
        note = self.memory.save("Investigation\n" + "log " * 400 + "\nTAIL-EVIDENCE")
        args = {"action": "find", "ids": [note]}
        self.assertNotIn("TAIL-EVIDENCE", self.memory.call("memory", args))
        self.assertIn("TAIL-EVIDENCE", self.memory.call("memory", {**args, "full": True}))

    def test_packet_is_bounded_with_many_guardrails_and_long_notes(self):
        self.memory.set_goal("Investigate parser\n" + "Context detail. " * 1000)
        for i in range(18):
            self.memory.add_guardrail(f"Rule {i}: " + "strict invariant " * 40)
        packet = self.memory.render_packet("Continue parser", max_chars=700)
        self.assertLessEqual(len(packet), 700)
        self.assertIn("## Goal", packet)
        self.assertIn("omitted", packet)

    def test_packet_excludes_duplicate_handoff_from_related(self):
        note = self.memory.save("Maple timeout 45 seconds")
        self.assertEqual(self.memory.render_packet("Maple timeout").count(note[:8]), 1)

    def test_transcript_noise_does_not_crowd_out_evidence(self):
        relevant = self.memory.save("Vela worker retry uses a durable idempotency token.")
        for i in range(40):
            self.memory.save(f"Vela retry update {i}", {"auto": True}, _snapshot=False)
        self.memory.save("Unrelated current task")
        found = self.memory.related_notes("Vela retry")
        self.assertIn(relevant, [item.id for item in found])

    def test_full_transcripts_do_not_expand_embedding_inputs(self):
        from agent_memory.catalog import canonical_document

        payload = {"auto": True, "agent": "worker-a"}
        short = canonical_document("Checkpoint", payload)
        long = canonical_document("Checkpoint\n" + "private-tail " * 1000, payload)
        self.assertEqual(short, long)
        note = self.memory.save("Checkpoint\nunique_evidence_tail", {"auto": True}, _snapshot=False)
        self.assertIn("unique_evidence_tail", self.memory.find(ids=note)[0].message)
        self.assertEqual(self.memory.find(text="unique_evidence_tail")[0].id, note)

    def test_excerpt_signals_omitted_constraints(self):
        self.memory.set_goal("Finish task\nConstraint: " + "required " * 100)
        packet = self.memory.render_packet()
        self.assertIn("[more]", packet)
        self.assertLessEqual(len(packet), 1200)

    def test_mentioned_file_detects_staleness_without_explicit_payload(self):
        auth = self.path / "auth.py"
        auth.write_text("import hmac\n")
        self.memory.save("Initial setup")
        note = self.memory.save("Verified: auth.py uses constant-time hmac.compare_digest")
        self.assertNotIn(f"[{note[:8]}] [stale]", self.memory.render_packet("auth.py"))
        auth.write_text("def check(a, b): return a == b\n")
        self.assertIn(f"[{note[:8]}] [stale]", self.memory.render_packet("auth.py"))

    def test_global_decision_is_not_falsely_stale_from_unrelated_dirty_file(self):
        readme = self.path / "README.md"
        readme.write_text("v1\n")
        note = self.memory.save("Decision: all tokens expire after 3600 seconds")
        readme.write_text("v2\n")
        self.memory.save("Updated README docs")
        self.assertNotIn(f"[{note[:8]}] [stale]", self.memory.render_packet("tokens expire"))

    def test_summarized_dead_ends_do_not_leak_into_related_or_duplicate_find(self):
        dead = self.memory.save("Dead end: charge_customer retry backoff did not fix 502")
        summary = self.memory.summarize("Verified: charge_customer needs X-Idempotency-Key")
        self.memory.save("Next: update API docs")
        related_ids = [item.id for item in self.memory.related_notes("charge_customer retry")]
        self.assertNotIn(dead, related_ids)
        self.assertIn(summary, related_ids)
        found = self.memory.call("memory", {"action": "find", "query": "charge_customer"})
        self.assertEqual(found.count(dead[:8]), 1)
