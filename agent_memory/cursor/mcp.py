"""MCP server: slim 8-tool project memory notebook + snapshot rewind."""

from __future__ import annotations

from agent_memory.cursor.common import _strip_root_argv, get_shared_memory, remember_root
from agent_memory.identity import resolve_agent
from agent_memory.tools import call_tool


def _save_entry(
    memory,
    text: str,
    *,
    verb: str,
    agent: str | None = None,
    payload: dict | None = None,
    summary: bool = False,
) -> str:
    item_id = memory.save(text, payload, summary=summary, agent=agent)
    label = resolve_agent(agent, payload)
    return f"{verb} [{item_id[:8]}] @{label}."


def _mcp_server(name: str):
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            from mcp.server.fastmcp import FastMCP

            return FastMCP(name)
        except ImportError:
            pass
        try:
            from mcp.server import MCPServer

            return MCPServer(name)
        except ImportError as error:
            raise SystemExit(
                "Cursor MCP needs the `mcp` package. Install with:\n"
                '  pip install "agent-memory[cursor]"\n'
                f"Import error: {error}"
            ) from error


def _build_server():
    mcp = _mcp_server("agent-memory")

    @mcp.tool()
    def memory_save(
        text: str,
        role: str = "note",
        files: list[str] | None = None,
        handoff: bool = False,
        agent: str | None = None,
        payload: dict | None = None,
    ) -> str:
        """Save a note, dead end, decision, handoff, or user-confirmed goal/guardrail."""
        merged = dict(payload or {})
        if role and role != "note":
            merged["role"] = role
        if files:
            merged["files"] = [str(f) for f in files if str(f).strip()]
        if handoff:
            merged["handoff"] = True
        return _save_entry(
            get_shared_memory(),
            text,
            verb="Saved",
            agent=agent,
            payload=merged or None,
        )

    @mcp.tool()
    def memory_summarize(text: str, agent: str | None = None) -> str:
        """Fold recent work notes behind one summary commit while keeping Goals & Guardrails pinned."""
        return _save_entry(
            get_shared_memory(),
            text,
            verb="Summarized",
            agent=agent,
            summary=True,
        )

    @mcp.tool()
    def memory_find(
        query: str | None = None,
        text: str | None = None,
        ids: list[str] | None = None,
        all_branches: bool = False,
        full: bool = False,
        limit: int | None = None,
    ) -> str:
        """Search notes. Headlines by default; pass full=True or ids=[...] for uncut bodies."""
        return call_tool(
            get_shared_memory(),
            "memory",
            {
                "action": "find",
                "query": query,
                "text": text,
                "ids": ids,
                "all_branches": all_branches,
                "full": full,
                "limit": limit,
            },
        )

    @mcp.tool()
    def memory_history(full: bool = False) -> str:
        """Chronological work-note headlines on this branch. Pass full=True for folded steps & bodies."""
        return call_tool(
            get_shared_memory(),
            "memory",
            {"action": "history", "full": full},
        )

    @mcp.tool()
    def memory_delete(ids: list[str]) -> str:
        """Tombstone mistaken or noisy notes (Git snapshots stay preserved)."""
        return call_tool(
            get_shared_memory(),
            "memory",
            {"action": "delete", "ids": ids},
        )

    @mcp.tool()
    def memory_inspect(id: str) -> str:
        """Temporarily restore working files to snapshot id. Call memory_inspect_done() to return."""
        return call_tool(
            get_shared_memory(),
            "memory",
            {"action": "inspect", "id": id},
        )

    @mcp.tool()
    def memory_inspect_done() -> str:
        """Leave inspect mode and restore the current branch's files."""
        return call_tool(
            get_shared_memory(),
            "memory",
            {"action": "inspect_done"},
        )

    @mcp.tool()
    def memory_branch(id: str, name: str, label: str) -> str:
        """Summarize the current branch as `label`, then restore files to `id` on branch `name`."""
        return call_tool(
            get_shared_memory(),
            "memory",
            {"action": "branch", "id": id, "name": name, "label": label},
        )

    return mcp


def main() -> None:
    remember_root()
    _strip_root_argv()
    _build_server().run()


if __name__ == "__main__":
    main()
