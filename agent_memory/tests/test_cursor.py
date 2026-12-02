import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from agent_memory import Memory
from agent_memory.core import split_state
from agent_memory.cursor.hook import handle
from agent_memory.cursor.install import install_cursor
from agent_memory.tests.helpers import MemoryTestCase


class McpServerTests(MemoryTestCase):
    def test_build_server_registers_tools(self) -> None:
        try:
            from agent_memory.cursor.mcp import _build_server
        except SystemExit as error:
            self.skipTest(str(error))

        try:
            server = _build_server()
        except SystemExit as error:
            self.skipTest(str(error))
        names = set(server._tool_manager._tools)
        self.assertEqual(
            names,
            {
                "memory_save",
                "memory_summarize",
                "memory_find",
                "memory_history",
                "memory_delete",
                "memory_inspect",
                "memory_inspect_done",
                "memory_branch",
                "memory_begin",
                "memory_accept",
                "memory_reject",
                "memory_suspend",
                "memory_resume",
                "memory_backtrack",
                "memory_check",
            },
        )

    def test_memory_save_tool_checkpoints(self) -> None:
        try:
            from agent_memory.cursor.mcp import _build_server
        except SystemExit as error:
            self.skipTest(str(error))

        with patch.dict(os.environ, {"AGENT_MEMORY_ROOT": str(self.path)}):
            try:
                server = _build_server()
            except SystemExit as error:
                self.skipTest(str(error))
            tool = server._tool_manager._tools["memory_save"]
            result = tool.fn(text="mid-turn finding: auth in src/auth.ts", agent="agent")
        self.assertIn("Saved [", result)
        self.assertIn("@agent", result)
        last = Memory(self.path).state()[-1]
        self.assertIn("auth in src/auth.ts", last.message)
        self.assertFalse(last.payload.get("auto"))
        self.assertEqual(last.payload.get("agent"), "agent")

    def test_memory_save_tool_accepts_payload_files_and_handoff(self) -> None:
        try:
            from agent_memory.cursor.mcp import _build_server
        except SystemExit as error:
            self.skipTest(str(error))

        with patch.dict(os.environ, {"AGENT_MEMORY_ROOT": str(self.path)}):
            server = _build_server()
            tool = server._tool_manager._tools["memory_save"]
            result = tool.fn(
                text="Handoff checkpoint\nNext: pytest -k auth",
                agent="agent",
                files=["work.txt"],
                handoff=True,
                payload={"tag": "cp"},
            )
        self.assertIn("Saved [", result)
        last = Memory(self.path).state()[-1]
        self.assertTrue(last.payload.get("handoff"))
        self.assertEqual(last.payload.get("files"), ["work.txt"])
        self.assertEqual(last.payload.get("tag"), "cp")

    def test_memory_delete_tool_hides_from_state(self) -> None:
        try:
            from agent_memory.cursor.mcp import _build_server
        except SystemExit as error:
            self.skipTest(str(error))

        noise = self.save("opened file X")
        with patch.dict(os.environ, {"AGENT_MEMORY_ROOT": str(self.path)}):
            try:
                server = _build_server()
            except SystemExit as error:
                self.skipTest(str(error))
            tool = server._tool_manager._tools["memory_delete"]
            result = tool.fn(ids=[noise[:8]])
        self.assertIn("Deleted [", result)
        self.assertIn(noise[:8], result)
        mem = Memory(self.path)
        self.assertNotIn(noise, [item.id for item in mem.state()])
        self.assertEqual(mem.find(ids=noise), [])


class MemoryRootTests(MemoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        import agent_memory.cursor.common as common

        common._resolved_root = None

    def tearDown(self) -> None:
        import agent_memory.cursor.common as common

        common._resolved_root = None
        super().tearDown()

    def test_ignores_unexpanded_workspace_folder(self) -> None:
        from agent_memory.cursor.common import resolve_root

        with patch.dict(
            os.environ,
            {"AGENT_MEMORY_ROOT": "${workspaceFolder}"},
            clear=False,
        ):
            with patch("agent_memory.cursor.common.Path.cwd") as cwd:
                cwd.return_value = self.path
                self.assertEqual(resolve_root([]), self.path.resolve())

    def test_root_cli_arg_wins(self) -> None:
        from agent_memory.cursor.common import resolve_root

        other = self.path / "other"
        other.mkdir()
        self.assertEqual(
            resolve_root(["--root", str(other)]),
            other.resolve(),
        )

    def test_remember_root_survives_argv_strip(self) -> None:
        import agent_memory.cursor.common as common
        from agent_memory.cursor.mcp import _strip_root_argv

        other = self.path / "cached"
        other.mkdir()
        with patch.object(sys, "argv", ["prog", "--root", str(other)]):
            self.assertEqual(common.remember_root(), other.resolve())
            _strip_root_argv()
            self.assertEqual(sys.argv, ["prog"])
            self.assertEqual(common.memory_root(), other.resolve())


class SummarizeTests(MemoryTestCase):
    def test_summarize_folds_recent(self) -> None:
        self.memory.save("step one")
        self.memory.save("step two")
        summary_id = self.memory.summarize("finished pairing steps")
        history, recent = split_state(self.memory.state())
        self.assertEqual(recent, [])
        self.assertEqual(history[-1].id, summary_id)
        self.assertEqual(len(history[-1].payload["covers"]), 2)


class HookTests(MemoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._env = patch.dict(
            os.environ, {"AGENT_MEMORY_ROOT": str(self.path)}
        )
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        super().tearDown()

    def test_before_submit_ignores_ordinary_chat_and_saves_explicit_commands(self) -> None:
        handle("beforeSubmitPrompt", {"prompt": "why double charge?"})
        self.assertEqual(Memory(self.path).state(), [])

        handle("beforeSubmitPrompt", {"prompt": "/agent_memory_goal Fix double charge"})
        handle("beforeSubmitPrompt", {"prompt": "/agent_memory_guardrail Keep REST API unchanged"})
        mem = Memory(self.path)
        pkt = mem.render_packet("double charge")
        self.assertIn("## Goal", pkt)
        self.assertIn("Fix double charge", pkt)
        self.assertIn("## Guardrails", pkt)
        self.assertIn("Keep REST API unchanged", pkt)

    def test_before_submit_does_not_write_state_rule(self) -> None:
        out = handle("beforeSubmitPrompt", {"prompt": "/agent_memory_goal fix checkout"})
        rule = self.path / ".cursor" / "rules" / "agent-memory-state.mdc"
        self.assertFalse(rule.exists())
        self.assertNotIn("additional_context", out)
        self.assertTrue(out.get("continue"))

    def test_after_response_does_not_save_conversation(self) -> None:
        handle("afterAgentResponse", {"text": "fixed the webhook retry"})
        self.assertEqual(Memory(self.path).state(), [])

    def test_codex_grill_me_injects_interview_protocol(self) -> None:
        out = handle("UserPromptSubmit", {"prompt": "/agent_memory_grill_me checkout retries"})
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("interview", ctx.lower())
        self.assertIn('role="goal"', ctx)
        self.assertEqual(Memory(self.path).state(), [])

    def test_session_start_injects_context(self) -> None:
        self.memory.save("prior work")
        out = handle("sessionStart", {"session_id": "conv-1"})
        self.assertIn("additional_context", out)
        self.assertIn("@agent", out["additional_context"])
        self.assertIn("memory_save", out["additional_context"])
        self.assertEqual(out.get("env", {}).get("AGENT_MEMORY_AGENT"), "agent")
        self.assertFalse((self.path / ".cursor" / "MEMORY_STATE.md").exists())
        self.assertFalse((self.path / ".cursor" / "rules" / "agent-memory-state.mdc").exists())

    def test_subagent_start_and_stop_tag_agents(self) -> None:
        handle(
            "subagentStart",
            {
                "subagent_id": "abc-123456",
                "subagent_type": "explore",
                "task": "Find auth flow",
                "parent_conversation_id": "conv-parent",
            },
        )
        mem = Memory(self.path)
        spawn = mem.state()[-1]
        self.assertEqual(spawn.payload.get("agent"), "agent")
        self.assertIn("@explore·abc123", spawn.message)

        handle(
            "subagentStop",
            {
                "subagent_id": "abc-123456",
                "subagent_type": "explore",
                "status": "completed",
                "summary": "Auth lives in src/auth.ts",
                "description": "Exploring auth",
                "task": "Find auth flow",
            },
        )
        mem = Memory(self.path)
        done = mem.state()[-1]
        self.assertEqual(done.payload.get("agent"), "explore·abc123")
        self.assertIn("Auth lives in src/auth.ts", done.message)
        self.assertIn("@explore·abc123", mem.graph())


class InstallTests(MemoryTestCase):
    def test_install_merges_configs(self) -> None:
        cursor = self.path / ".cursor"
        cursor.mkdir()
        (cursor / "mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "other": {"command": "echo", "args": ["hi"]}
                    }
                }
            )
        )
        (cursor / "hooks.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "hooks": {
                        "stop": [{"command": "echo stop"}],
                    },
                }
            )
        )

        written = install_cursor(
            self.path, python=sys.executable, skip_gemini=True, interactive=False
        )
        mcp = json.loads(written["mcp"].read_text())
        self.assertIn("other", mcp["mcpServers"])
        self.assertIn("agent-memory", mcp["mcpServers"])
        self.assertEqual(
            mcp["mcpServers"]["agent-memory"]["args"],
            [
                "-m",
                "agent_memory.cursor.mcp",
                "--root",
                str(self.path.resolve()),
            ],
        )
        self.assertNotIn("env", mcp["mcpServers"]["agent-memory"])

        hooks = json.loads(written["hooks"].read_text())
        self.assertEqual(hooks["hooks"]["stop"], [{"command": "echo stop"}])
        for event in (
            "sessionStart",
            "beforeSubmitPrompt",
            "subagentStart",
            "subagentStop",
        ):
            commands = [e["command"] for e in hooks["hooks"][event]]
            self.assertTrue(
                any("agent_memory.cursor.hook" in c for c in commands)
            )

        self.assertTrue(written["rule"].exists())
        self.assertIn("memory_save", written["rule"].read_text())
        self.assertTrue(written["skill"].exists())
        self.assertTrue((written["commands"] / "agent_memory_goal.md").is_file())
        self.assertTrue((written["commands"] / "agent_memory_guardrail.md").is_file())
        self.assertTrue((written["commands"] / "agent_memory_save.md").is_file())
        self.assertTrue((written["commands"] / "agent_memory_grill_me.md").is_file())
        self.assertTrue(written["sdk_guide"].exists())
        guide = written["sdk_guide"].read_text()
        self.assertIn('setting_sources=["project"]', guide)
        self.assertNotIn("state", written)
        self.assertTrue((self.path / ".gitignore").exists())
        self.assertIn(".agent_memory/", (self.path / ".gitignore").read_text())
        self.assertEqual(
            Path(mcp["mcpServers"]["agent-memory"]["command"]).resolve(),
            Path(sys.executable).resolve(),
        )

    def test_user_mcp_collision_warns_on_other_product(self) -> None:
        from agent_memory.cursor.install import user_mcp_collision

        user = self.path / "user-mcp.json"
        user.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "agent-memory": {"command": "/opt/old-agent-memory", "args": ["mcp"]}
                    }
                }
            )
        )
        msg = user_mcp_collision(user_mcp=user)
        self.assertIsNotNone(msg)
        self.assertIn("repo-bound", msg)
        self.assertIn("/opt/old-agent-memory", msg)

    def test_user_mcp_collision_ignores_same_product(self) -> None:
        from agent_memory.cursor.install import user_mcp_collision

        user = self.path / "user-mcp.json"
        user.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "agent-memory": {
                            "command": sys.executable,
                            "args": ["-m", "agent_memory.cursor.mcp", "--root", str(self.path)],
                        }
                    }
                }
            )
        )
        self.assertIsNone(user_mcp_collision(user_mcp=user))

    def test_install_wires_gemini_env(self) -> None:
        written = install_cursor(
            self.path,
            python=sys.executable,
            gemini_api_key="test-gemini-key",
            interactive=False,
        )
        mcp = json.loads(written["mcp"].read_text())
        env = mcp["mcpServers"]["agent-memory"]["env"]
        self.assertEqual(
            env["AGENT_MEMORY_PROVIDER"],
            "agent_memory.providers.gemini:GeminiProvider",
        )
        self.assertNotIn("GEMINI_API_KEY", env)
        cred = written["credentials"].read_text()
        self.assertIn("GEMINI_API_KEY=test-gemini-key", cred)
        from agent_memory.cursor.install import apply_credentials_env

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            os.environ.pop("AGENT_MEMORY_PROVIDER", None)
            apply_credentials_env(self.path)
            self.assertEqual(os.environ.get("GEMINI_API_KEY"), "test-gemini-key")
            self.assertIn("gemini:GeminiProvider", os.environ.get("AGENT_MEMORY_PROVIDER", ""))

    def test_install_refuses_silent_gemini_skip(self) -> None:
        from agent_memory.cursor.install import GeminiSetupError

        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            with self.assertRaises(GeminiSetupError):
                install_cursor(
                    self.path,
                    python=sys.executable,
                    interactive=False,
                    skip_gemini=False,
                )

    def test_install_uses_project_dotenv(self) -> None:
        (self.path / ".env").write_text("GEMINI_API_KEY=from-dotenv-key\n")
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            written = install_cursor(
                self.path,
                python=sys.executable,
                interactive=False,
            )
        cred = written["credentials"].read_text()
        self.assertIn("GEMINI_API_KEY=from-dotenv-key", cred)

    def test_apply_credentials_falls_back_to_dotenv(self) -> None:
        from agent_memory.cursor.install import apply_credentials_env

        (self.path / ".env").write_text("GEMINI_API_KEY=dotenv-runtime-key\n")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            loaded = apply_credentials_env(self.path)
            self.assertEqual(os.environ.get("GEMINI_API_KEY"), "dotenv-runtime-key")
            self.assertEqual(loaded.get("GEMINI_API_KEY"), "dotenv-runtime-key")

    def test_install_is_idempotent(self) -> None:
        install_cursor(
            self.path, python=sys.executable, skip_gemini=True, interactive=False
        )
        install_cursor(
            self.path, python=sys.executable, skip_gemini=True, interactive=False
        )
        hooks = json.loads((self.path / ".cursor" / "hooks.json").read_text())
        for event in (
            "sessionStart",
            "beforeSubmitPrompt",
            "subagentStart",
            "subagentStop",
        ):
            matches = [
                e
                for e in hooks["hooks"][event]
                if "agent_memory.cursor.hook" in e["command"]
            ]
            self.assertEqual(len(matches), 1)


class SkillTests(MemoryTestCase):
    """The shipped skill is the agent's manual; keep it discoverable."""

    TOOLS = (
        "memory_save",
        "memory_summarize",
        "memory_delete",
        "memory_find",
        "memory_history",
        "memory_branch",
        "memory_inspect",
        "memory_inspect_done",
        "memory_begin",
        "memory_accept",
        "memory_reject",
        "memory_suspend",
        "memory_resume",
        "memory_backtrack",
        "memory_check",
    )

    def test_install_writes_skill_with_references(self) -> None:
        written = install_cursor(
            self.path, python=sys.executable, skip_gemini=True, interactive=False
        )
        skill = written["skill"]
        self.assertEqual(
            skill,
            (self.path / ".cursor" / "skills" / "agent-memory" / "SKILL.md").resolve(),
        )
        body = skill.read_text()
        for name in self.TOOLS:
            self.assertIn(name, body)
        for reference in ("playbooks.md", "internals.md"):
            self.assertIn(reference, body)
            self.assertTrue((skill.parent / reference).exists())

    def test_skill_frontmatter_is_auto_invocable(self) -> None:
        from agent_memory.cursor.install import SKILL_SOURCE

        body = (SKILL_SOURCE / "SKILL.md").read_text()
        header = body.split("---")[1]
        self.assertIn("name: agent-memory", header)
        self.assertIn("description:", header)
        # Auto-invocation is the point: the agent should not have to be told.
        self.assertNotIn("disable-model-invocation", body)
        # Cursor reads the whole file every time it fires.
        self.assertLess(len(body.splitlines()), 500)
