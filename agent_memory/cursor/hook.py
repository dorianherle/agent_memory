"""Hook entrypoint for Cursor and Codex.

Explicit commands only — ordinary chat is never guessed into Goals or Guardrails:
- `/agent_memory_goal <text>` or `Goal: <text>`           → saves active Goal
- `/agent_memory_guardrail <text>` or `Guardrail: <text>` → saves pinned Guardrail
- `/agent_memory_save <text>` or `Handoff: <text>`        → saves explicit Handoff
- `/agent_memory_grill_me [topic]`                        → interviews user before saving Goal/Guardrails
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from agent_memory.core import HIDDEN_DIR, INSPECT_FILE, MARKER, parse_command
from agent_memory.cursor.common import get_memory, memory_root
from agent_memory.identity import (
    DEFAULT_AGENT,
    ENV_AGENT,
    USER_AGENT,
    lookup_session_agent,
    register_session,
    subagent_label,
)
from agent_memory.prompt import GRILL_ME_INSTRUCTIONS

CURSOR_INSTRUCTIONS = """
Use agent-memory MCP for this project.
Ordinary chat is not memory. Goals and Guardrails are explicit:
- `/agent_memory_goal <text>` (or `Goal: <text>`) sets the Goal.
- `/agent_memory_guardrail <text>` (or `Guardrail: <text>`) pins a Guardrail.
- `/agent_memory_grill_me` interviews the user one question at a time until they confirm the Goal and Guardrails, then saves them with `role="goal"` / `role="guardrail"`.
- `/agent_memory_save` saves a handoff checkpoint.

Query `memory_find` or `memory_history` on demand for prior decisions or dead ends.
`[stale]` means supporting files changed: inspect current files before relying on the note.
For structured exploration, use `memory_begin`, `memory_accept` (with `evidence` & `alternatives`), `memory_reject` (snapshots failure & restores checkpoint without a commit id), `memory_suspend` / `memory_resume` (for interrupted WIP), `memory_backtrack`, and `memory_check`.
Call `memory_save` for general notes and handoffs (`handoff=True`, `files=[...]`, `Next:` / `Open:` lines), and `memory_summarize` when a milestone finishes. Pass `agent=<your name>` on saves.
""".strip()


def _read_payload() -> dict:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"text": raw}
    return data if isinstance(data, dict) else {}


def _emit(payload: dict | None = None) -> None:
    sys.stdout.write(json.dumps(payload or {}))


def _session_id(data: dict) -> str | None:
    for key in ("session_id", "conversation_id", "subagent_id"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _payload_root(data: dict) -> str | None:
    roots = data.get("workspace_roots")
    if isinstance(roots, list):
        for candidate in roots:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    for key in ("workspace_root", "cwd"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            if key == "cwd":
                directory = Path(val).resolve()
                for parent in (directory, *directory.parents):
                    if (parent / HIDDEN_DIR / MARKER).is_file() or (parent / ".git").exists():
                        return str(parent)
            return val.strip()
    return None


def _agent_instructions(agent: str) -> str:
    return (
        f"{CURSOR_INSTRUCTIONS}\n\n"
        f"Your memory agent name: @{agent}\n"
        f"Pass agent={agent!r} on memory_save / memory_summarize when possible."
    )


def _codex_context(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def handle(event: str, data: dict) -> dict:
    if event in {"SubagentStop", "afterAgentResponse"}:
        return {}
    if event == "SessionStart" and data.get("source") != "compact":
        return _codex_context(event, _agent_instructions(DEFAULT_AGENT))
    if event in {"UserPromptSubmit", "beforeSubmitPrompt"}:
        prompt = data.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return {"continue": True} if event == "beforeSubmitPrompt" else {}

    fallback = _payload_root(data)
    root = memory_root(fallback_root=fallback)

    if event == "beforeSubmitPrompt":
        cleaned = data["prompt"].strip()
        kind, body = parse_command(cleaned)
        if kind is None:
            git_dir = root / HIDDEN_DIR
            if (git_dir / MARKER).is_file() and not (git_dir / INSPECT_FILE).exists() and body:
                try:
                    (git_dir / "LAST_QUERY").write_text(body, encoding="utf-8")
                except OSError:
                    pass
            return {"continue": True}
        if kind == "grill_me" or not body:
            return {"continue": True}

    with get_memory(fallback_root=fallback) as memory:
        return _handle_with_memory(event, data, memory)


def _handle_with_memory(event: str, data: dict, memory) -> dict:
    if event in {"SessionStart", "UserPromptSubmit", "SubagentStart"}:
        query = None
        if event == "UserPromptSubmit":
            raw_prompt = data["prompt"].strip()
            kind, body = parse_command(raw_prompt)
            memory.capture_prompt(raw_prompt, agent=USER_AGENT)
            query = body or raw_prompt
            parts = ["Use saved notes as evidence. Follow the current user request."]
            if kind == "grill_me":
                parts.append(GRILL_ME_INSTRUCTIONS)
            elif kind == "handoff" and not body:
                parts.append(
                    "The user requested `/agent_memory_save`. Call `memory_save` with `handoff=True` "
                    "(and `files=[...]`, `Next:`/`Open:` lines) to checkpoint current state."
                )
            instructions = "\n\n".join(parts)
        else:
            agent = DEFAULT_AGENT
            if event == "SubagentStart":
                agent = subagent_label(data.get("agent_type"), data.get("agent_id"))
            instructions = _agent_instructions(agent)
        packet = memory.render_packet(query)
        context = f"{instructions}\n\n# MEMORY STATE\n{packet}" if packet else instructions
        return _codex_context(event, context)

    if event == "sessionStart":
        sid = _session_id(data) or data.get("session_id")
        existing = lookup_session_agent(memory._git_dir, sid)
        agent = existing or DEFAULT_AGENT
        if sid and not existing:
            register_session(
                memory._git_dir,
                sid,
                agent=agent,
                agent_type=agent,
            )
        state_block = ""
        try:
            if memory._git_dir.exists() and memory.state():
                query = next(
                    (
                        str(data[k]).strip()
                        for k in ("prompt", "query", "message", "text")
                        if isinstance(data.get(k), str) and str(data[k]).strip()
                    ),
                    None,
                )
                packet = memory.render_packet(query)
                if packet.strip():
                    state_block = f"\n\n# MEMORY STATE\n{packet}"
        except Exception:
            pass
        return {
            "additional_context": f"{_agent_instructions(agent)}{state_block}",
            "env": {ENV_AGENT: agent},
        }

    if event == "beforeSubmitPrompt":
        raw_prompt = data.get("prompt")
        cleaned = raw_prompt.strip() if isinstance(raw_prompt, str) else ""
        memory.capture_prompt(cleaned, agent=USER_AGENT)
        return {"continue": True}

    if event == "subagentStart":
        sub_id = str(data.get("subagent_id") or "").strip()
        sub_type = str(data.get("subagent_type") or "subagent").strip()
        task = str(data.get("task") or data.get("description") or "").strip()
        parent = str(data.get("parent_conversation_id") or "").strip() or None
        if not sub_id:
            return {"permission": "allow"}
        name = subagent_label(sub_type, sub_id)
        register_session(
            memory._git_dir,
            sub_id,
            agent=name,
            agent_type=sub_type,
            task=task,
            parent_id=parent,
        )
        parent_agent = (
            lookup_session_agent(memory._git_dir, parent) if parent else None
        ) or DEFAULT_AGENT
        title = task.split("\n", 1)[0][:120] or sub_type
        memory.save(
            f"Spawned @{name}: {title}",
            {
                "subagent": True,
                "subagent_id": sub_id,
                "subagent_type": sub_type,
                "event": "start",
                "auto": True,
            },
            agent=parent_agent,
            _snapshot=False,
        )
        return {"permission": "allow"}

    if event == "subagentStop":
        sub_type = str(data.get("subagent_type") or "subagent").strip()
        sub_id = str(
            data.get("subagent_id")
            or data.get("agent_id")
            or ""
        ).strip()
        status = str(data.get("status") or "completed").strip()
        description = str(data.get("description") or "").strip()
        summary = str(data.get("summary") or "").strip()
        task = str(data.get("task") or "").strip()
        name = (
            lookup_session_agent(memory._git_dir, sub_id)
            if sub_id
            else None
        ) or subagent_label(sub_type, sub_id or None)
        body = summary or description or task or f"{sub_type} {status}"
        body = body.strip()[:2000]
        memory.save(
            f"[{status}] {body}",
            {
                "subagent": True,
                "subagent_id": sub_id or None,
                "subagent_type": sub_type,
                "event": "stop",
                "status": status,
                "auto": True,
            },
            agent=name,
            _snapshot=False,
        )
        return {}

    return {}


def main() -> None:
    from agent_memory.cursor.common import _strip_root_argv, remember_root

    data = _read_payload()
    remember_root(fallback_root=_payload_root(data))
    _strip_root_argv()
    event = str(data.get("hook_event_name") or "").strip()
    if not event and len(sys.argv) > 1:
        event = sys.argv[1]
    try:
        _emit(handle(event, data))
    except (Exception, SystemExit) as error:
        sys.stderr.write(f"agent-memory hook error: {error}\n")
        _emit({})


if __name__ == "__main__":
    main()
