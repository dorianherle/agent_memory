"""Regressions for failures found in the private source review."""
import unittest
import numpy as np

from agent_memory.catalog import vector_bytes
from agent_memory.tests.helpers import MemoryTestCase


class EmbeddingValidationTests(unittest.TestCase):
    def test_nonfinite_embeddings_are_rejected(self):
        for vector in ([float('nan'), 1], [float('inf'), 1], [1, -float('inf')]):
            with self.subTest(vector=vector), self.assertRaises(ValueError):
                vector_bytes(vector)

    def test_embedding_must_be_one_dimensional(self):
        with self.assertRaises(ValueError):
            vector_bytes([[1, 2], [3, 4]])

    def test_large_valid_embedding_keeps_unit_norm(self):
        dimensions, raw = vector_bytes([1e30, -1e30])
        vector = np.frombuffer(raw, dtype=np.float32)
        self.assertEqual(dimensions, 2)
        self.assertTrue(np.isfinite(vector).all())
        self.assertAlmostEqual(float(np.linalg.norm(vector)), 1, places=6)


class EvidenceRecoveryAuditTests(MemoryTestCase):
    def test_fts_filter_does_not_lose_low_ranked_explicit_id(self):
        target = self.memory.save('needle ' + 'ordinary context ' * 100)
        for index in range(24):
            self.memory.save(f'needle needle needle {index}')
        self.assertEqual([item.id for item in self.memory.find('needle', ids=target, k=1)], [target])

    def test_other_branch_hits_do_not_hide_current_branch_evidence(self):
        target = self.memory.save('needle ' + 'ordinary context ' * 100)
        for index in range(24):
            self.memory.save(f'needle needle needle {index}')
        self.memory.branch(target, 'audit-side', summary='Leave the first branch.')
        self.assertEqual([item.id for item in self.memory.find('needle', k=1)], [target])

    def test_previously_missing_dependency_becomes_stale_when_created(self):
        target = self.memory.save('Calibration file is missing.\nNext: obtain calibration.',
                                  {'files': ['calibration.json'], 'handoff': True})
        (self.path / 'calibration.json').write_text('{"rate": 12}')
        self.assertIn(f'[{target[:8]}] [stale]', self.memory.render_packet('calibration'))


class ExactNoteStorageTests(MemoryTestCase):
    def test_save_preserves_exact_whitespace_across_reopen(self):
        text = '  Code example\n\n\n```python\nvalue = """alpha  \n\n\nbeta"""\n```\n\n'
        target = self.memory.save(text, {'kind': 'exact-code'})
        self.assertEqual(self.memory.find(ids=target)[0].message, text)
        from agent_memory import Memory
        reopened = Memory(self.path)
        self.assertEqual(reopened.find(ids=target)[0].message, text)
        reopened._catalog.close()

    def test_legacy_record_keeps_previous_normalization(self):
        from agent_memory.core import FIELD_SEPARATOR, PAYLOAD_PREFIX
        raw = FIELD_SEPARATOR.join(['legacy-id', '', '2026-10-13T12:00:00+00:00',
                                    '  legacy note  \n\n' + PAYLOAD_PREFIX + '{}'])
        self.assertEqual(self.memory._parse_record(raw)['message'], 'legacy note')

    def test_format_marker_does_not_enter_public_payload(self):
        target = self.memory.save('  exact note  ', {'kind': 'note'})
        item = self.memory.find(ids=target)[0]
        self.assertEqual(item.message, '  exact note  ')
        self.assertNotIn('_agent_memory', item.payload)
        self.assertEqual(item.payload['kind'], 'note')

    def test_record_separator_in_note_round_trips(self):
        text = 'Evidence before\x02Evidence after\n'
        target = self.memory.save(text)
        self.assertEqual(self.memory.find(ids=target)[0].message, text)

    def test_null_character_in_note_round_trips(self):
        text = 'Evidence before\x00Evidence after\n'
        target = self.memory.save(text)
        self.assertEqual(self.memory.find(ids=target)[0].message, text)

    def test_legacy_record_separator_can_be_recovered(self):
        from agent_memory.core import PAYLOAD_PREFIX
        text = 'Legacy evidence before\x02Legacy evidence after'
        body = text + '\n\n' + PAYLOAD_PREFIX + '{"agent":"legacy"}'
        self.memory._run('commit', '--allow-empty', '--cleanup=verbatim', '-m', body)
        self.assertEqual(self.memory.state()[0].message, text)

    def test_carriage_return_line_endings_round_trip(self):
        text = 'Windows line\r\nNext line\rTerminal newline\r\n'
        target = self.memory.save(text)
        self.assertEqual(self.memory.find(ids=target)[0].message, text)

    def test_older_catalog_is_rebuilt_with_exact_git_text(self):
        text = 'Exact Windows line\r\nNext line\r\n'
        target = self.memory.save(text)
        self.memory._catalog.connection.execute('UPDATE memories SET message=? WHERE id=?',
                                               (text.replace('\r\n', '\n'), target))
        self.memory._catalog.connection.execute('PRAGMA user_version=4')
        self.memory._catalog.connection.commit()
        self.memory._catalog.close()
        from agent_memory import Memory
        reopened = Memory(self.path)
        self.assertEqual(reopened.find(ids=target)[0].message, text)
        reopened._catalog.close()

    def test_unicode_noncharacters_do_not_change_other_text(self):
        text = 'Unicode: café 漢字 \ufffe \uffff \ufdd0 😀\n'
        target = self.memory.save(text)
        self.assertEqual(self.memory.find(ids=target)[0].message, text)

    def test_find_tool_promotes_covering_summary_and_marks_stale(self):
        cfg = self.path / 'config.py'
        cfg.write_text('TTL = 3600\n')
        old_id = self.memory.save('Auth token TTL is 3600s in config.py', {'files': ['config.py']})
        cfg.write_text('TTL = 86400\n')
        self.memory.save('Dead end: 3600s dropped sessions; changed TTL to 86400s in config.py', {'files': ['config.py']})
        sum_id = self.memory.summarize('Verified: Auth token TTL is 86400s in config.py')
        cfg.write_text('TTL = 172800\n')
        out = self.memory.call('memory', {'action': 'find', 'query': 'Auth token TTL config.py', 'k': 1})
        self.assertTrue(out.splitlines()[0].startswith(f'[{sum_id[:8]}] [stale]'))
        self.assertIn(old_id[:8], out)

    def test_session_start_injects_packet_and_turn_two_updates_query(self):
        import os
        from unittest.mock import patch
        from agent_memory.cursor.hook import handle

        with patch.dict(os.environ, {'AGENT_MEMORY_ROOT': str(self.path)}):
            handle('beforeSubmitPrompt', {'prompt': 'Initial setup of monorepo'})
            self.memory.save('Stripe webhook signature uses HMAC-SHA256 in billing/webhook.py')
            self.memory.save('Logger uses JSON formatter')
            handle('beforeSubmitPrompt', {'prompt': 'Fix the Stripe webhook HMAC signature bug'})
            started = handle('sessionStart', {'session_id': 's1'})
            self.assertIn('# MEMORY STATE', started['additional_context'])
            self.assertIn('Stripe webhook', started['additional_context'])

    def test_save_does_not_fail_when_provider_env_lacks_api_key(self):
        import os
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {'AGENT_MEMORY_PROVIDER': 'agent_memory.providers.gemini:GeminiProvider'},
            clear=False,
        ):
            os.environ.pop('GEMINI_API_KEY', None)
            item_id = self.memory.save('Saved offline without API key')
            self.assertTrue(item_id)

    def test_deleted_mentioned_file_and_unique_basename_mark_note_stale(self):
        pkg = self.path / 'src'
        pkg.mkdir(parents=True, exist_ok=True)
        ep = pkg / 'test_episodes.py'
        ep.write_text('assert True\n')
        self.memory.save('Added episode test suite')
        note = self.memory.save('Verified: test_episodes.py passes 14 checks')
        self.assertNotIn(note, self.memory._stale_ids([ self.memory.find(ids=note)[0] ]))
        ep.unlink()
        self.memory.save('Removed obsolete episode suite')
        self.assertIn(note, self.memory._stale_ids([ self.memory.find(ids=note)[0] ]))

    def test_branch_auto_snapshots_dirty_worktree_onto_abandoned_branch(self):
        first = self.save('first')
        self.save('second')
        self.file.write_text('uncommitted-wip')
        self.memory.branch(first, 'retry', summary='Dead end: wip failed')
        # Working file is cleanly restored to `first`
        self.assertEqual(self.file.read_text(), 'first')
        # And the uncommitted wip is safely preserved on the abandoned branch tip
        abandoned = next(b for b in self.memory.branches() if not b['current'])
        self.assertEqual(
            self.memory._run('show', f"{abandoned['name']}:work.txt"),
            'uncommitted-wip',
        )

    def test_delete_does_not_steal_uncommitted_files(self):
        noise = self.save('noise')
        self.file.write_text('important-code-change')
        self.memory.delete(noise)
        checkpoint = self.memory.save('Real checkpoint for code change')
        self.assertIn('work.txt', self.memory._committed_files(checkpoint))

    def test_capture_prompt_requires_explicit_prefix_or_slash_command(self):
        self.assertIsNone(self.memory.capture_prompt('Build the auth service'))
        self.assertIsNone(self.memory.capture_prompt('Please never touch the migration files'))
        self.assertIsNotNone(self.memory.capture_prompt('/agent_memory_goal Build the auth service'))
        self.assertIsNotNone(self.memory.capture_prompt('/agent_memory_guardrail Never touch migration files'))
        self.assertIsNotNone(self.memory.capture_prompt('Constraint: do not break v1 tokens'))

    def test_hook_respects_workspace_roots(self):
        import os
        from unittest.mock import patch
        from agent_memory import Memory
        from agent_memory.cursor.hook import handle

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AGENT_MEMORY_ROOT', None)
            out = handle(
                'beforeSubmitPrompt',
                {'workspace_roots': [str(self.path)], 'prompt': '/agent_memory_goal Ship workspace_roots fix'},
            )
        self.assertTrue(out.get('continue'))
        with Memory(self.path) as mem:
            self.assertEqual([item.message for item in mem.state()], ['Ship workspace_roots fix'])

    def test_find_full_includes_matching_goal_note(self):
        goal = self.memory.set_goal('Migrate billing database to Postgres 16 with JWT leeway 30s\nDetails: strict schema')
        self.memory.save('Auth service uses JWT with 30s leeway')
        default_out = self.memory.call('memory', {'action': 'find', 'query': 'JWT leeway'})
        full_out = self.memory.call('memory', {'action': 'find', 'query': 'JWT leeway', 'full': True})
        self.assertNotIn(goal[:8], default_out)
        self.assertIn(goal[:8], full_out)
        self.assertIn('Details: strict schema', full_out)

    def test_subagent_start_does_not_hijack_handoff_and_continue_keeps_related(self):
        self.memory.set_goal('Optimize waveguide eigenmode solver')
        prior = self.memory.save('Eigenmode SVD floor is 2.4e-4 on slab pool')
        real_handoff = self.memory.save('THINKER-4: test H5 factorised covering\nNext: run /tmp/t4_h5.py')
        spawn = self.memory.save(
            'Spawned @general-purpose·call91: Stop. Cancelled subagent.',
            {'subagent': True, 'event': 'start'},
        )
        pkt = self.memory.render_packet('continue')
        self.assertIn(real_handoff[:8], pkt)
        self.assertNotIn(spawn[:8], pkt)
        self.assertIn(prior[:8], pkt)

    def test_read_paths_minimize_git_subprocesses(self):
        import subprocess
        from unittest.mock import patch

        self.file.write_text('v1\n')
        self.memory.set_goal('Keep read paths lean')
        self.memory.save('Verified work.txt baseline', {'files': ['work.txt'], 'handoff': True})
        for i in range(15):
            self.memory.save(f'Auto update work.txt {i}', {'auto': True}, _snapshot=False)
        self.file.write_text('v2\n')

        git_calls: list[str] = []
        orig_run = subprocess.run

        def traced_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == 'git':
                git_calls.append(cmd[3] if len(cmd) > 3 else cmd[0])
            return orig_run(cmd, *args, **kwargs)

        with patch('agent_memory.core.subprocess.run', side_effect=traced_run):
            pkt = self.memory.render_packet('work.txt')
            self.assertIn('[stale]', pkt)
            self.assertIn('Uncheckpointed edits: work.txt', pkt)
            self.assertEqual(git_calls, ['status'])

            git_calls.clear()
            state_items = self.memory.state()
            branches = self.memory.branches()
            self.assertGreaterEqual(len(state_items), 2)
            self.assertEqual(len(branches), 1)
            self.assertEqual(git_calls, [])

    def test_subagent_hooks_do_not_snapshot_untracked_files_and_ordinary_hooks_stay_quiet(self):
        import os
        import subprocess
        from unittest.mock import patch
        from agent_memory.cursor.hook import handle

        scratch = self.path / 'scratch_artifact.bin'
        scratch.write_text('temporary-scratch-data')

        with patch.dict(os.environ, {'AGENT_MEMORY_ROOT': str(self.path)}):
            handle(
                'subagentStart',
                {'subagent_id': 's123456', 'subagent_type': 'explore', 'task': 'Read code'},
            )
            spawn_id = self.memory.state()[-1].id
            self.assertNotIn('scratch_artifact.bin', self.memory._committed_files(spawn_id))

            git_calls: list[str] = []
            orig_run = subprocess.run

            def traced_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == 'git':
                    git_calls.append(cmd[3] if len(cmd) > 3 else cmd[0])
                return orig_run(cmd, *args, **kwargs)

            with patch('agent_memory.core.subprocess.run', side_effect=traced_run):
                handle('beforeSubmitPrompt', {'prompt': 'Just a regular coding question'})
                handle('afterAgentResponse', {'text': 'Here is the answer'})
            self.assertEqual(git_calls, [])
            self.assertEqual(
                (self.memory._git_dir / 'LAST_QUERY').read_text(encoding='utf-8'),
                'Just a regular coding question',
            )




