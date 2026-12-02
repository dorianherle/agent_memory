"""Agent identity on memory entries (who said what)."""

from __future__ import annotations

import fcntl
import json
import os
import re
from pathlib import Path

ENV_AGENT = "AGENT_MEMORY_AGENT"
SESSIONS_FILE = "agent_sessions.json"
SESSIONS_CAP = 200

DEFAULT_AGENT = "agent"
USER_AGENT = "user"


def normalize_agent(name: str | None) -> str:
    """Short, filesystem-safe agent label."""
    text = (name or "").strip()
    if not text:
        return DEFAULT_AGENT
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"[^A-Za-z0-9._\-·]+", "", text)
    return text[:48] or DEFAULT_AGENT


def resolve_agent(
    explicit: str | None = None,
    payload: dict | None = None,
    *,
    default: str = DEFAULT_AGENT,
) -> str:
    """Pick agent name: explicit → payload → env → default."""
    if explicit and str(explicit).strip():
        return normalize_agent(str(explicit))
    if payload:
        nested = payload.get("agent")
        if nested and str(nested).strip():
            return normalize_agent(str(nested))
    env = os.environ.get(ENV_AGENT)
    if env and env.strip():
        return normalize_agent(env)
    return normalize_agent(default)


def load_sessions(git_dir: Path) -> dict:
    path = Path(git_dir) / SESSIONS_FILE
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_sessions(git_dir: Path, data: dict) -> None:
    git_dir = Path(git_dir)
    git_dir.mkdir(parents=True, exist_ok=True)
    if len(data) > SESSIONS_CAP:
        keys = list(data.keys())[-SESSIONS_CAP:]
        data = {k: data[k] for k in keys}
    path = git_dir / SESSIONS_FILE
    staged = path.with_suffix(".json.tmp")
    staged.write_text(json.dumps(data) + "\n", encoding="utf-8")
    staged.replace(path)


def register_session(
    git_dir: Path,
    session_id: str,
    *,
    agent: str,
    agent_type: str | None = None,
    task: str | None = None,
    parent_id: str | None = None,
) -> str:
    """Remember which agent owns a conversation/subagent session."""
    git_dir = Path(git_dir)
    git_dir.mkdir(parents=True, exist_ok=True)
    name = normalize_agent(agent)
    with (git_dir / "sessions.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sessions = load_sessions(git_dir)
        sessions[session_id] = {
            "agent": name,
            "type": agent_type or name,
            "task": (task or "")[:200],
            "parent_id": parent_id,
        }
        save_sessions(git_dir, sessions)
    return name


def lookup_session_agent(git_dir: Path, session_id: str | None) -> str | None:
    if not session_id:
        return None
    row = load_sessions(git_dir).get(session_id)
    if not isinstance(row, dict):
        return None
    return normalize_agent(row.get("agent") or DEFAULT_AGENT)


def subagent_label(subagent_type: str, subagent_id: str | None = None) -> str:
    """Stable short name for a Task subagent."""
    base = normalize_agent(subagent_type or "subagent")
    if not subagent_id:
        return base
    short = re.sub(r"[^A-Za-z0-9]", "", subagent_id)[:6]
    return normalize_agent(f"{base}·{short}" if short else base)


def ensure_agent_payload(
    payload: dict | None,
    *,
    agent: str | None = None,
    default: str = DEFAULT_AGENT,
) -> dict:
    """Return a copy of payload with ``agent`` set."""
    return {
        **(payload or {}),
        "agent": resolve_agent(agent, payload, default=default),
    }
