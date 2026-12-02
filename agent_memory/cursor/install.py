"""Install Cursor MCP + hooks + slash commands into a project."""

from __future__ import annotations

import getpass
import json
import os
import sys
from pathlib import Path

SERVER_NAME = "agent-memory"
RULE_NAME = "agent-memory.mdc"
SDK_GUIDE_NAME = "agent-memory-sdk.md"
SKILL_NAME = "agent-memory"
SKILL_SOURCE = Path(__file__).resolve().parent / "skill"
CREDENTIALS_NAME = "credentials.env"
GITIGNORE_LINES = (".agent_memory/",)

PROVIDER_GEMINI = "agent_memory.providers.gemini:GeminiProvider"

HOOK_EVENTS = (
    "sessionStart",
    "beforeSubmitPrompt",
    "subagentStart",
    "subagentStop",
)

CURSOR_COMMANDS: dict[str, str] = {
    "agent_memory_goal.md": (
        "Set the active project Goal in Agent Memory.\n\n"
        "If the user provided goal text after `/agent_memory_goal`, confirm that the hook saved it "
        "(or call `memory_save(text=..., role=\"goal\")` if not yet saved) and proceed.\n"
        "If no text was provided, ask the user for the one-sentence Goal before saving.\n"
    ),
    "agent_memory_guardrail.md": (
        "Add a pinned Guardrail in Agent Memory that survives summaries.\n\n"
        "If the user provided guardrail text after `/agent_memory_guardrail`, confirm that the hook saved it "
        "(or call `memory_save(text=..., role=\"guardrail\")` if not yet saved).\n"
        "If no text was provided, ask what constraint must stay true.\n"
    ),
    "agent_memory_save.md": (
        "Save an explicit handoff checkpoint to Agent Memory.\n\n"
        "Call `memory_save(..., handoff=True, files=[...])` with a concise <=100-char headline on line 1, "
        "followed by `Decision:`, `Rejected:`, `Next:`, and any `Open:` blockers.\n"
    ),
    "agent_memory_grill_me.md": (
        "Align on the Goal and Guardrails before writing code.\n\n"
        "Interview the user ONE concise question at a time covering:\n"
        "1. Exact Goal & acceptance check\n"
        "2. Non-goals / out-of-scope boundaries\n"
        "3. Hard Guardrails / invariants that must stay true\n\n"
        "Do NOT edit files or save memory during the interview. Once aligned, present the "
        "proposed `Goal` and `Guardrails` clearly and ask for confirmation. ONLY after the user "
        "confirms, call `memory_save(..., role=\"goal\")` and `memory_save(..., role=\"guardrail\")`.\n"
    ),
}

RULE_BODY = """---
description: Git-backed agent memory (explicit goals/guardrails + shadow-git snapshots)
alwaysApply: true
---

# Agent Memory

Ordinary chat is not memory. Reply normally to casual messages without searching memory or recapping old tasks.

Goals and Guardrails are explicit:
- `/agent_memory_goal <text>` (or `Goal: <text>`) sets the active Goal.
- `/agent_memory_guardrail <text>` (or `Guardrail: <text>`) pins a Guardrail across summaries.
- `/agent_memory_grill_me` interviews the user one question at a time until they confirm the Goal and Guardrails, then saves them (`role="goal"`, `role="guardrail"`).
- `/agent_memory_save` saves a handoff checkpoint.

Tools:
- `memory_find` — headlines; `full=True` or `ids=[...]` for uncut bodies
- `memory_save` — save dead ends, decisions, checkpoints (`handoff=True`, `files=[...]`, `Next:`/`Open:`)
- `memory_summarize` — fold finished steps behind one summary while keeping Goal & Guardrails pinned
- `memory_history` / `memory_delete`
- `memory_inspect` / `memory_inspect_done` / `memory_branch` — restore a code snapshot
"""

SDK_GUIDE_BODY = """# Agent Memory + Cursor SDK

`agent-memory cursor install` wrote:

- `.cursor/mcp.json` — `agent-memory` MCP server
- `.cursor/hooks.json` — explicit command capture and subagent handoffs
- `.cursor/commands/agent_memory_*.md` — `/agent_memory_goal`, `/agent_memory_guardrail`, `/agent_memory_save`, `/agent_memory_grill_me`

## Local SDK (opt-in for MCP)

```python
from dotenv import load_dotenv
from cursor_sdk import Agent, LocalAgentOptions

load_dotenv()

with Agent.create(
    model="composer-2.5",
    local=LocalAgentOptions(
        cwd=".",
        setting_sources=["project"],
    ),
) as agent:
    result = agent.send("Goal: Fix duplicate checkout writes").wait()
    print(result.result)
```
"""


class GeminiSetupError(ValueError):
    """Raised when Gemini was neither configured nor explicitly skipped."""


def sdk_next_steps_lines() -> list[str]:
    return [
        "Next (Cursor IDE):",
        "  Reload MCP in Cursor Settings → Tools & MCP",
        "  Commands ready: /agent_memory_goal, /agent_memory_guardrail, /agent_memory_save, /agent_memory_grill_me",
        f"  Skill installed: .cursor/skills/{SKILL_NAME}/SKILL.md",
        "",
        "Next (Cursor SDK — local, no wrap):",
        '  Python: LocalAgentOptions(cwd=".", setting_sources=["project"])',
        f"  Full recipe: .cursor/{SDK_GUIDE_NAME}",
    ]


def write_skill(root: str | Path) -> Path:
    target = Path(root).resolve() / ".cursor" / "skills" / SKILL_NAME
    target.mkdir(parents=True, exist_ok=True)
    for source in sorted(SKILL_SOURCE.glob("*.md")):
        (target / source.name).write_text(
            source.read_text(encoding="utf-8"), encoding="utf-8"
        )
    return target / "SKILL.md"


def write_commands(root: str | Path) -> Path:
    target = Path(root).resolve() / ".cursor" / "commands"
    target.mkdir(parents=True, exist_ok=True)
    for filename, body in CURSOR_COMMANDS.items():
        (target / filename).write_text(body, encoding="utf-8")
    return target


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _resolved_python(python: str | None) -> str:
    return str(Path(python or sys.executable).expanduser().resolve())


def _hook_command(python: str, root: Path | None = None) -> str:
    import shlex

    if root is not None:
        return (
            f"{shlex.quote(python)} -m agent_memory.cursor.hook "
            f"--root {shlex.quote(str(root))}"
        )
    return f"{python} -m agent_memory.cursor.hook"


def user_mcp_collision(user_mcp: Path | None = None) -> str | None:
    path = user_mcp if user_mcp is not None else Path.home() / ".cursor" / "mcp.json"
    if not path.is_file():
        return None
    server = (_read_json(path, {}).get("mcpServers") or {}).get(SERVER_NAME)
    if not isinstance(server, dict):
        return None
    command = str(server.get("command") or "")
    args = " ".join(str(part) for part in (server.get("args") or []))
    if "agent_memory.cursor.mcp" in f"{command} {args}":
        return None
    return (
        f"Warning: {path} defines MCP server {SERVER_NAME!r} as {command!r}. "
        "Cursor attaches that user server and skips this repo's .cursor/mcp.json. "
        "Remove the user entry so MCP stays repo-bound."
    )


def credentials_path(root: Path) -> Path:
    from agent_memory.core import HIDDEN_DIR

    return Path(root).resolve() / HIDDEN_DIR / CREDENTIALS_NAME


def write_credentials(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key}={value}" for key, value in values.items() if value]
    path.write_text("\n".join(lines) + ("\n" if lines else ""))
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def load_credentials(root: Path) -> dict[str, str]:
    return _parse_env_file(credentials_path(root))


def apply_credentials_env(root: Path) -> dict[str, str]:
    loaded = dict(load_credentials(root))
    for key, value in loaded.items():
        if value and not os.environ.get(key):
            os.environ[key] = value
    if not (os.environ.get("GEMINI_API_KEY") or "").strip():
        dotenv_key = load_dotenv_key(root)
        if dotenv_key:
            os.environ["GEMINI_API_KEY"] = dotenv_key
            loaded["GEMINI_API_KEY"] = dotenv_key
    return loaded


def load_dotenv_key(root: Path, name: str = "GEMINI_API_KEY") -> str | None:
    raw = _parse_env_file(Path(root).resolve() / ".env").get(name, "")
    return raw.strip("'").strip('"') or None


def gemini_env(api_key: str) -> dict[str, str]:
    return {
        "AGENT_MEMORY_PROVIDER": PROVIDER_GEMINI,
        "GEMINI_API_KEY": api_key.strip(),
    }


def _find_gemini_key(
    root: Path,
    *,
    api_key: str | None = None,
) -> tuple[str | None, str | None]:
    if api_key and api_key.strip():
        return api_key.strip(), "flag"
    env = (os.getenv("GEMINI_API_KEY") or "").strip()
    if env:
        return env, "environment"
    cred = (load_credentials(root).get("GEMINI_API_KEY") or "").strip()
    if cred:
        return cred, "credentials.env"
    dotenv = load_dotenv_key(root)
    if dotenv:
        return dotenv, ".env"
    return None, None


def _prompt_gemini_choice(root: Path, existing: str | None, source: str | None) -> dict[str, str]:
    print()
    print("=== Gemini embeddings (required choice) ===")
    print("Semantic memory_find(query=...) needs a Gemini API key.")
    print("  1) Configure Gemini")
    print("  2) Skip embeddings (local FTS5 search only) — type 2 to confirm")
    print()
    if existing and source:
        print(f"Found GEMINI_API_KEY via {source}.")
    choice = ""
    while choice not in {"1", "2"}:
        choice = input("Choose 1 or 2: ").strip()
        if choice not in {"1", "2"}:
            print("Please enter 1 (configure) or 2 (skip).")

    if choice == "2":
        print("Skipping Gemini — memory_find will use local FTS5 search only.")
        return {}

    if existing:
        use = input(f"Use the key from {source}? [Y/n]: ").strip().lower()
        if use in {"", "y", "yes"}:
            return gemini_env(existing)
    key = getpass.getpass("Paste Gemini API key (input hidden): ").strip()
    if not key:
        raise GeminiSetupError(
            "No Gemini API key entered. Re-run and choose 1 with a key, "
            "or choose 2 to skip embeddings."
        )
    return gemini_env(key)


def resolve_gemini(
    root: Path,
    *,
    api_key: str | None = None,
    skip_gemini: bool = False,
    interactive: bool = False,
) -> dict[str, str]:
    if skip_gemini:
        return {}
    existing, source = _find_gemini_key(root, api_key=api_key)
    if interactive and sys.stdin.isatty():
        return _prompt_gemini_choice(root, existing, source)
    if existing:
        if source and source != "flag":
            print(f"Using GEMINI_API_KEY from {source}.")
        return gemini_env(existing)
    raise GeminiSetupError(
        "Gemini setup is required (no silent skip).\n"
        "  agent-memory cursor install --gemini-api-key \"$GEMINI_API_KEY\"\n"
        "  # or put GEMINI_API_KEY in the project .env\n"
        "  # or explicitly opt out:\n"
        "  agent-memory cursor install --skip-gemini"
    )


def ensure_gitignore(root: Path) -> Path | None:
    gitignore = Path(root) / ".gitignore"
    text = gitignore.read_text() if gitignore.exists() else ""
    existing = {entry.strip() for entry in text.splitlines() if entry.strip()}
    if ".agent_memory" in existing or "**/.agent_memory/" in existing:
        existing.add(".agent_memory/")
    missing = [line for line in GITIGNORE_LINES if line not in existing]
    if not missing:
        return None
    parts = []
    if text and not text.endswith("\n"):
        parts.append(text + "\n")
    elif text:
        parts.append(text)
    parts.append("# agent-memory store (auto-generated)\n")
    parts.append("\n".join(missing) + "\n")
    gitignore.write_text("".join(parts))
    return gitignore


def install_cursor(
    project: str | Path = ".",
    *,
    python: str | None = None,
    gemini_api_key: str | None = None,
    skip_gemini: bool = False,
    interactive: bool | None = None,
) -> dict[str, Path]:
    root = Path(project).resolve()
    cursor = root / ".cursor"
    cursor.mkdir(parents=True, exist_ok=True)
    py = _resolved_python(python)
    command = _hook_command(py, root)
    written: dict[str, Path] = {}

    if interactive is None:
        interactive = not skip_gemini and sys.stdin.isatty()

    provider_env = resolve_gemini(
        root,
        api_key=gemini_api_key,
        skip_gemini=skip_gemini,
        interactive=interactive,
    )

    mcp_path = cursor / "mcp.json"
    mcp = _read_json(mcp_path, {"mcpServers": {}})
    servers = mcp.setdefault("mcpServers", {})
    server: dict = {
        "command": py,
        "args": [
            "-m",
            "agent_memory.cursor.mcp",
            "--root",
            str(root),
        ],
    }
    if provider_env.get("AGENT_MEMORY_PROVIDER"):
        server["env"] = {
            "AGENT_MEMORY_PROVIDER": provider_env["AGENT_MEMORY_PROVIDER"],
        }
    else:
        server.pop("env", None)
    servers[SERVER_NAME] = server
    _write_json(mcp_path, mcp)
    written["mcp"] = mcp_path
    warning = user_mcp_collision()
    if warning:
        print(warning)

    hooks_path = cursor / "hooks.json"
    hooks_doc = _read_json(hooks_path, {"version": 1, "hooks": {}})
    hooks_doc["version"] = 1
    hooks = hooks_doc.setdefault("hooks", {})
    for stale_event in ("afterAgentResponse",):
        if stale_event in hooks:
            cleaned_stale = [
                entry
                for entry in (hooks.get(stale_event) or [])
                if "agent_memory.cursor.hook" not in str(entry.get("command", ""))
            ]
            if cleaned_stale:
                hooks[stale_event] = cleaned_stale
            else:
                hooks.pop(stale_event, None)
    for event in HOOK_EVENTS:
        entries = list(hooks.get(event) or [])
        entries = [
            entry
            for entry in entries
            if "agent_memory.cursor.hook" not in str(entry.get("command", ""))
        ]
        entries.append({"command": command})
        hooks[event] = entries
    _write_json(hooks_path, hooks_doc)
    written["hooks"] = hooks_path

    rules_dir = cursor / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    rule_path = rules_dir / RULE_NAME
    rule_path.write_text(RULE_BODY)
    written["rule"] = rule_path

    written["skill"] = write_skill(root)
    written["commands"] = write_commands(root)

    sdk_guide_path = cursor / SDK_GUIDE_NAME
    sdk_guide_path.write_text(SDK_GUIDE_BODY)
    written["sdk_guide"] = sdk_guide_path

    from agent_memory.core import Memory

    with Memory(root):
        pass

    cred_path = credentials_path(root)
    if provider_env:
        write_credentials(cred_path, provider_env)
        written["credentials"] = cred_path
    elif skip_gemini:
        write_credentials(cred_path, {})
        written["credentials"] = cred_path

    ignore = ensure_gitignore(root)
    if ignore is not None:
        written["gitignore"] = ignore

    return written
