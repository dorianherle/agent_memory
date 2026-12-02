"""Level 1 reliability, frontier state machine, suspension, fingerprinting, and crash-recovery tests."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from agent_memory import Memory, call_tool
from agent_memory.git_ops import HIDDEN_DIR, RECOVERY_TX_FILE
from agent_memory.tests.helpers import MemoryTestCase

_HEX_BRACKET_RE = re.compile(r"\[[0-9a-f]{8}\]")


class TransactionalExperimentTests(MemoryTestCase):
    def test_reject_recovers_without_commit_id_and_cleans_new_files(self) -> None:
        env_file = self.path / ".env"
        env_file.write_text("SECRET_KEY=keep-me\n")
        venv_marker = self.path / ".venv" / "marker.txt"
        venv_marker.parent.mkdir(parents=True, exist_ok=True)
        venv_marker.write_text("keep-venv\n")

        self.file.write_text("E E S S\n")
        cp = self.memory.begin("Baseline at junction (3,3)")
        self.assertEqual(cp.id, self.memory.active_checkpoint().id)

        # Simulate failed experiment that edits tracked files, creates untracked files, and deletes a file
        extra_keep = self.path / "notes.txt"
        extra_keep.write_text("keep-note\n")
        cp2_id = self.memory.accept(
            "Junction (3,3) verified",
            evidence="probe -> VALID at (3,3), exits: West, East",
            alternatives=["West", "East"],
        )

        self.file.write_text("E E S S W W S S E\n")
        extra_keep.unlink()
        junk = self.path / "subdir" / "bad_attempt.txt"
        junk.parent.mkdir(parents=True, exist_ok=True)
        junk.write_text("dead-end artifact\n")

        out = call_tool(
            self.memory,
            "memory",
            {
                "action": "reject",
                "reason": "E E S S W W S S E -> dead end at (2,5)",
                "evidence": "probe -> BLOCKED at (2,5)",
                "tried": "West",
            },
        )
        self.assertIn("Rejected experiment and restored workspace", out)
        self.assertEqual(self.file.read_text(), "E E S S\n")
        self.assertEqual(extra_keep.read_text(), "keep-note\n")
        self.assertFalse(junk.exists())
        # Excluded files must never be touched
        self.assertEqual(env_file.read_text(), "SECRET_KEY=keep-me\n")
        self.assertEqual(venv_marker.read_text(), "keep-venv\n")
        self.assertEqual(self.memory.active_checkpoint().id, cp2_id)

        # Rejected snapshot is preserved on refs/heads/rejected/*
        rej_refs = [r for r in self.memory._refs() if r.startswith("rejected/")]
        self.assertEqual(len(rej_refs), 1)
        self.assertEqual(
            self.memory._run("show", f"{rej_refs[0]}:subdir/bad_attempt.txt", strip=False),
            "dead-end artifact\n",
        )

    def test_failed_experiment_is_partially_explored_not_exhausted(self) -> None:
        self.memory.set_goal("Reach the maze EXIT.")
        self.file.write_text("E E S S")
        self.memory.accept(
            "Junction (3,3)",
            evidence="probe -> VALID at (3,3)",
            alternatives=["West", "East"],
        )

        # Rejecting one West sub-route WITHOUT exhausted=True keeps West on the frontier!
        self.file.write_text("E E S S W N")
        self.memory.reject(
            "E E S S W N hit wall at (2,2)",
            evidence="probe -> WALL at (2,2)",
            tried="West",
        )

        pkt = self.memory.render_packet()
        self.assertIsNone(_HEX_BRACKET_RE.search(pkt))
        self.assertIn("## Known failed experiments", pkt)
        self.assertIn("[West] E E S S W N hit wall at (2,2)", pkt)
        self.assertIn("## Exploration frontier", pkt)
        # Unexplored East is prioritized ahead of partially explored West, and West is NOT dropped
        east_pos = pkt.index("- East [unexplored]")
        west_pos = pkt.index("- West [partially explored: 1 failed attempt]")
        self.assertLess(east_pos, west_pos)

        # Now explicitly exhaust West once all sub-branches of West are ruled out
        self.file.write_text("E E S S W S")
        self.memory.reject(
            "E E S S W S also dead-ends; no other West splits exist",
            tried="West",
            exhausted=True,
        )
        pkt2 = self.memory.render_packet()
        self.assertIn("- East [unexplored]", pkt2)
        self.assertNotIn("West [partially explored", pkt2)
        self.assertIn("Exhausted here: West", pkt2)

    def test_intra_session_accept_then_reject_preserves_intermediate_progress(self) -> None:
        self.file.write_text("")
        c0 = self.memory.begin("Start at (1,1)")

        # Same session: discover valid junction (3,3), accept it, then continue to dead end (2,5) and reject
        self.file.write_text("E E S S")
        c1_id = self.memory.accept(
            "Junction (3,3) via E E S S",
            evidence="probe -> VALID at (3,3)",
            alternatives=["West", "East"],
        )
        self.assertNotEqual(c0.id, c1_id)

        self.file.write_text("E E S S W W S S E")
        restored = self.memory.reject(
            "Extension W W S S E hit dead end (2,5)",
            evidence="probe -> DEAD_END (2,5)",
            tried="West",
        )
        # Restores to C1 ("E E S S"), NOT C0 ("")!
        self.assertEqual(restored.id, c1_id)
        self.assertEqual(self.file.read_text(), "E E S S")

        # Cold-start successor sees both C1 and the dead end from C1
        with Memory(self.path) as successor:
            pkt = successor.render_packet()
            self.assertIn("Junction (3,3) via E E S S", pkt)
            self.assertIn("Evidence: probe -> VALID at (3,3)", pkt)
            self.assertIn("Extension W W S S E hit dead end (2,5)", pkt)
            self.assertIn("- East [unexplored]", pkt)

    def test_evidence_vs_unverified_assertion_and_empty_diff_guard(self) -> None:
        self.file.write_text("start")
        self.memory.begin("Baseline")

        # Forgotten write -> empty diff blocked by default
        with self.assertRaisesRegex(ValueError, "no workspace files changed"):
            self.memory.accept("Claimed progress without writing file")

        # Explicit override works when intended
        cp_override = self.memory.accept(
            "Pure analysis milestone", allow_empty=True
        )
        self.assertTrue(cp_override)
        pkt_unverified = self.memory.render_packet()
        self.assertIn("Evidence: none recorded (agent-approved, unverified)", pkt_unverified)

        # With explicit evidence (still agent-approved when no verifier is attached)
        self.file.write_text("verified-step")
        self.memory.accept(
            "Validated step",
            evidence="pytest -q -> 12 passed",
        )
        pkt_verified = self.memory.render_packet()
        self.assertIn("Evidence: pytest -q -> 12 passed (agent-approved)", pkt_verified)
        self.assertNotIn("none recorded", pkt_verified)

    def test_verifier_blocks_invalid_accept_and_preserves_verified_checkpoint(self) -> None:
        def verifier(root: Path) -> tuple[bool, str]:
            txt = (root / "work.txt").read_text().strip()
            if txt.startswith("VALID"):
                return True, f"VERIFIED: {txt}"
            return False, f"INVALID STATE: {txt}"

        self.memory.close()
        self.memory = Memory(self.path, verifier=verifier)
        self.file.write_text("VALID: start")
        self.memory.begin("Baseline")

        # Valid progress promotes to verified checkpoint
        self.file.write_text("VALID: junction (3,3)")
        cp_id = self.memory.accept("Junction (3,3)")
        pkt = self.memory.render_packet()
        self.assertIn("Verified evidence: VERIFIED: VALID: junction (3,3)", pkt)

        # Broken state CANNOT overwrite the verified recovery point
        self.file.write_text("LOOP: broken route")
        with self.assertRaisesRegex(ValueError, "workspace failed verification"):
            self.memory.accept("Claiming broken loop is progress", evidence="LOOP")

        # Active checkpoint is still the verified junction, and reject restores it cleanly
        self.assertEqual(self.memory.active_checkpoint().id, cp_id)
        self.memory.reject("Loop detected", evidence="LOOP")
        self.assertEqual(self.file.read_text(), "VALID: junction (3,3)")

    def test_suspended_work_never_becomes_failed_experiment_and_resumes(self) -> None:
        self.file.write_text("")
        self.memory.begin("Start")
        self.file.write_text("E E S")
        self.memory.accept(
            "Corridor entry",
            evidence="probe -> VALID",
            alternatives=["East", "South"],
        )

        # Session times out mid-corridor along East; runner suspends & restores checkpoint
        self.file.write_text("E E S E E")
        with Memory(self.path) as boundary_runner:
            boundary_runner.begin(
                trying="East", on_unfinished="suspend_and_restore"
            )

        self.assertEqual(self.file.read_text(), "E E S")
        with Memory(self.path) as s2:
            pkt = s2.render_packet()
            self.assertIn("## Suspended work", pkt)
            self.assertNotIn("## Known failed experiments", pkt)
            self.assertIn("- East [in progress]", pkt)

            # Resume loads the WIP back onto disk while keeping checkpoint anchored at "E E S"
            s2.resume()
            self.assertEqual(self.file.read_text(), "E E S E E")
            self.file.write_text("E E S E E E")
            s2.accept(
                "Completed East corridor to (6,2)",
                evidence="probe -> VALID at (6,2)",
                tried="East",
            )
            pkt_after = s2.render_packet()
            self.assertNotIn("## Suspended work", pkt_after)
            self.assertEqual(self.file.read_text(), "E E S E E E")

    def test_chained_suspends_supersede_earlier_suspended_snapshots(self) -> None:
        self.file.write_text("")
        self.memory.begin("Start")
        self.file.write_text("E E S S")
        self.memory.accept("Junction (3,3)", evidence="VALID", alternatives=["W", "E"])

        # Session A suspends at W
        self.file.write_text("E E S S W")
        self.memory.suspend("Step 1 along W", trying="W", restore_checkpoint=True)

        # Session B resumes Step 1, advances to W W S, and suspends again
        self.memory.resume()
        self.assertEqual(self.file.read_text(), "E E S S W")
        self.file.write_text("E E S S W W S")
        self.memory.suspend("Step 2 along W", trying="W", restore_checkpoint=True)

        # Session C resumes Step 2, hits dead end, and rejects W as exhausted
        self.memory.resume()
        self.assertEqual(self.file.read_text(), "E E S S W W S")
        self.file.write_text("E E S S W W S S E")
        self.memory.reject("Hit dead end (2,5)", tried="W", exhausted=True)

        # Neither Step 1 nor Step 2 may linger in Suspended work!
        pkt = self.memory.render_packet()
        self.assertNotIn("## Suspended work", pkt)
        self.assertIn("- E [unexplored]", pkt)

    def test_context_aware_pre_execution_duplicate_detection(self) -> None:
        self.file.write_text("mesh=coarse\n")
        self.memory.begin("Converged baseline")

        # Fail with solver=jacobi
        self.file.write_text("mesh=ultra_fine\n")
        self.memory.reject(
            "Diverged after 200 iterations",
            evidence="residual=NaN",
            context="solver=jacobi",
        )
        self.assertEqual(self.file.read_text(), "mesh=coarse\n")

        # Re-apply identical file edit
        self.file.write_text("mesh=ultra_fine\n")
        # Same context -> flagged BEFORE execution via check_experiment & render_packet!
        same_ctx = self.memory.check_experiment(context="solver=jacobi")
        self.assertTrue(same_ctx["duplicate"])
        self.memory.begin(context="solver=jacobi")
        self.assertIn("WARNING: Current workspace matches a previously rejected experiment", self.memory.render_packet())
        with self.assertRaisesRegex(ValueError, "previously rejected experiment"):
            self.memory.accept("Try accepting duplicate", context="solver=jacobi")

        # Different evaluation context -> NOT a duplicate!
        diff_ctx = self.memory.check_experiment(context="solver=multigrid")
        self.assertFalse(diff_ctx["duplicate"])
        cid = self.memory.accept(
            "Converged with multigrid preconditioner",
            evidence="residual=1e-9",
            context="solver=multigrid",
        )
        self.assertTrue(cid)

    def test_backtrack_distinguishes_exhausted_subtree_from_partial_backtrack(self) -> None:
        self.file.write_text("start")
        self.memory.begin("Root")
        self.file.write_text("J1")
        j1 = self.memory.accept(
            "Junction J1",
            evidence="VALID",
            alternatives=["North", "East"],
        )

        # Advance along North to J2 with two sub-alternatives
        self.file.write_text("J1 N")
        self.memory.accept(
            "Sub-junction J2",
            evidence="VALID",
            tried="North",
            alternatives=["Left", "Right"],
        )

        # Exhaust BOTH Left and Right at J2
        self.file.write_text("J1 N L")
        self.memory.reject("Left blocked", tried="Left", exhausted=True)
        self.file.write_text("J1 N R")
        self.memory.reject("Right blocked", tried="Right", exhausted=True)

        pkt_at_j2 = self.memory.render_packet()
        self.assertIn('call memory(action="backtrack"', pkt_at_j2)

        # Backtrack with default exhausted=None sees all J2 sub-alternatives are exhausted -> marks North exhausted at J1!
        landed = self.memory.backtrack("Sub-junction J2 completely trapped")
        self.assertEqual(landed.id, j1)
        self.assertEqual(self.file.read_text(), "J1")
        pkt_at_j1 = self.memory.render_packet()
        self.assertIn("- East [unexplored]", pkt_at_j1)
        self.assertIn("Exhausted here: North", pkt_at_j1)

    def test_crash_recovery_fault_injection_across_all_stages(self) -> None:
        stages = (
            "after_tx_stage",
            "after_commit_tree",
            "after_archive_ref",
            "after_index_swap",
            "after_read_tree",
        )
        env_path = self.path / ".env"
        env_path.write_text("TOKEN=immutable\n")

        self.file.write_text("clean-checkpoint\n")
        cp = self.memory.begin("Clean checkpoint")

        for idx, stage in enumerate(stages):
            self.file.write_text(f"broken-attempt-{idx}\n")
            extra = self.path / f"temp_{idx}.txt"
            extra.write_text(f"artifact-{idx}\n")

            def inject_crash(current_stage: str, target: str = stage) -> None:
                if current_stage == target:
                    raise RuntimeError(f"simulated crash at {target}")

            with self.assertRaisesRegex(RuntimeError, f"simulated crash at {stage}"):
                self.memory.reject(
                    f"Failure during {stage}",
                    _fault_hook=inject_crash,
                )

            # Close old handle and open a fresh Memory instance to trigger startup crash recovery
            self.memory.close()
            self.memory = Memory(self.path)

            # Excluded file is untouched and no TX files linger
            self.assertEqual(env_path.read_text(), "TOKEN=immutable\n")
            self.assertFalse((self.path / HIDDEN_DIR / RECOVERY_TX_FILE).exists())
            self.assertEqual(list((self.path / HIDDEN_DIR).glob("TX_INDEX.*")), [])

            if stage == "after_tx_stage":
                # Crash occurred before commit-tree / RECOVERY_TX: worktree stays untouched so no user data was lost!
                self.assertEqual(self.file.read_text(), f"broken-attempt-{idx}\n")
                self.assertTrue(extra.exists())
                # Cleanly reject now without fault
                self.memory.reject(f"Recovered reject after {stage}")

            # For every post-journal crash stage (and after clean retry of stage 0), workspace is cleanly at cp!
            self.assertEqual(self.file.read_text(), "clean-checkpoint\n")
            self.assertFalse(extra.exists())
            self.assertEqual(self.memory.active_checkpoint().id, cp.id)
            self.assertIn(f"Failure during {stage}" if stage != "after_tx_stage" else "Recovered reject", self.memory.render_packet())

    def test_zero_sidecar_sqlite_rebuild_and_live_view(self) -> None:
        self.memory.set_goal("Solve maze without sidecars")
        self.memory.add_guardrail("Keep maze.txt read-only")
        self.file.write_text("E E")
        self.memory.accept(
            "Junction A",
            evidence="VALID at (3,1)",
            alternatives=["South", "East"],
        )
        self.file.write_text("E E S")
        self.memory.reject("South hit pit", evidence="PIT at (3,2)", tried="South")
        self.file.write_text("E E E")
        self.memory.suspend("Mid-corridor East", trying="East", restore_checkpoint=True)

        before_packet = self.memory.render_packet()
        self.memory.close()

        # Delete SQLite catalog & WAL files completely
        for db_file in (self.path / HIDDEN_DIR).glob("catalog.sqlite3*"):
            db_file.unlink()

        with Memory(self.path) as rebuilt:
            after_packet = rebuilt.render_packet()
            self.assertEqual(before_packet, after_packet)
            snap = rebuilt.view().snapshot()
            self.assertGreaterEqual(snap["totalGoals"], 1)
            commits = snap["goals"][0]["commits"]
            titles = [c["title"] for c in commits]
            self.assertTrue(any("South hit pit" in t for t in titles))
            self.assertTrue(any("[Suspended] Mid-corridor East" in t for t in titles))


if __name__ == "__main__":
    unittest.main()
