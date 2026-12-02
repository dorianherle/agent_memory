from agent_memory.core import HANDOFF_KEY, Memory, active_goal, is_goal, is_guardrail
from agent_memory.prompt import (
    FIND_DEFAULT_K,
    _headline,
    _transcript,
    render_find,
    render_timeline,
    timeline_items,
)

ACTIONS = (
    "save",
    "find",
    "history",
    "delete",
    "branch",
    "inspect",
    "inspect_done",
    "graph",
    "begin",
    "accept",
    "reject",
    "suspend",
    "resume",
    "backtrack",
    "check",
)

MEMORY_TOOL = {
    "type": "function",
    "function": {
        "name": "memory",
        "strict": False,
        "description": (
            "Project memory & transactional experimentation engine. "
            "Experiment actions: begin (establish baseline), accept (promote verified progress to checkpoint with evidence & alternatives), "
            "reject (snapshot failed attempt & automatically restore checkpoint; no commit id needed), "
            "suspend / resume (pause or continue unfinished work without marking failed), "
            "backtrack (return to earlier checkpoint when current frontier is exhausted), "
            "check (detect duplicate prior experiments before execution). "
            "Notebook actions: save, find, history, delete, branch, inspect, inspect_done, graph."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(ACTIONS),
                    "description": "Which memory operation to run.",
                },
                "text": {
                    "type": ["string", "null"],
                    "description": "accept / save / suspend / begin: checkpoint summary, note body, WIP state, or experiment intent. find: substring match.",
                },
                "reason": {
                    "type": ["string", "null"],
                    "description": "reject / backtrack: explanation of why the experiment failed or why backtracking.",
                },
                "evidence": {
                    "type": ["string", "null"],
                    "description": "accept / reject: concrete tool/test output supporting validity or failure (kept distinct from agent assertions).",
                },
                "alternatives": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "accept / reject / save: unexplored alternatives observed at the checkpoint (e.g. ['West', 'East']).",
                },
                "tried": {
                    "type": ["string", "null"],
                    "description": "accept / reject / begin / suspend: which frontier alternative was attempted or is under investigation.",
                },
                "trying": {
                    "type": ["string", "null"],
                    "description": "Alias for 'tried' on begin / suspend.",
                },
                "exhausted": {
                    "type": ["boolean", "null"],
                    "description": "reject / backtrack: true ONLY when the entire tried alternative has been proven impossible (defaults to false -> partially_explored).",
                },
                "exhaust": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "accept / reject: list of frontier alternatives proven completely exhausted.",
                },
                "context": {
                    "type": ["string", "object", "null"],
                    "description": "begin / accept / reject / suspend / check: optional evaluation context or solver/test config for duplicate detection.",
                },
                "restore_checkpoint": {
                    "type": ["boolean", "null"],
                    "description": "suspend only: true to rewind working files to the checkpoint after saving suspended WIP (default false keeps WIP in workspace).",
                },
                "allow_empty": {
                    "type": ["boolean", "null"],
                    "description": "accept only: true to allow creating a checkpoint when no workspace files changed.",
                },
                "force": {
                    "type": ["boolean", "null"],
                    "description": "accept only: true to override the duplicate-rejected-workspace guard (e.g. nondeterministic runs).",
                },
                "role": {
                    "type": ["string", "null"],
                    "enum": ["note", "handoff", "goal", "guardrail", None],
                    "description": (
                        "save only: 'note' (default), 'handoff' (transfer checkpoint), "
                        "or 'goal'/'guardrail' (only when explicitly requested/confirmed by the user)."
                    ),
                },
                "files": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "save / accept: relative file paths this entry depends on (for [stale] tracking).",
                },
                "handoff": {
                    "type": ["boolean", "null"],
                    "description": "save only: true to mark this note as the active handoff checkpoint.",
                },
                "payload": {
                    "type": ["object", "null"],
                    "description": "save/find: optional metadata dictionary.",
                    "additionalProperties": True,
                },
                "summary": {
                    "type": ["boolean", "null"],
                    "description": "save only: true to fold recent work notes behind this summary.",
                },
                "ids": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "find / delete: commit ids (8-char prefix or full SHA).",
                },
                "query": {
                    "type": ["string", "null"],
                    "description": "find only: search by FTS5 keywords or semantic meaning.",
                },
                "all_branches": {
                    "type": ["boolean", "null"],
                    "description": "find only: true to search every branch, including abandoned ones.",
                },
                "id": {
                    "type": ["string", "null"],
                    "description": "branch / inspect / resume / backtrack: target snapshot commit id (optional on resume and backtrack).",
                },
                "name": {
                    "type": ["string", "null"],
                    "description": "branch only: new branch name.",
                },
                "label": {
                    "type": ["string", "null"],
                    "description": "branch only (required): summary of the work left behind.",
                },
                "full": {
                    "type": ["boolean", "null"],
                    "description": "find / history: true for uncut bodies.",
                },
                "limit": {
                    "type": ["integer", "null"],
                    "description": "find only: maximum number of results.",
                },
                "agent": {
                    "type": ["string", "null"],
                    "description": "save / accept / reject / suspend: writer label (defaults to AGENT_MEMORY_AGENT or 'agent').",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

MEMORY_TOOLS = [MEMORY_TOOL]
MEMORY_TOOL_NAME = "memory"


def call_tool(memory: Memory, name: str, arguments: dict) -> str:
    if name != MEMORY_TOOL_NAME:
        result = f"Unknown tool {name}."
        memory._last_tool_result = result
        return result
    arguments = dict(arguments or {})
    try:
        if arguments.get("action") == "find":
            with memory._read_operation():
                result = _run_action(memory, arguments)
        else:
            result = _run_action(memory, arguments)
    except (ValueError, RuntimeError, KeyError, TypeError, OSError) as error:
        result = f"Error: {error}"
    memory._last_tool_result = result
    return result


def _require(arguments: dict, *keys: str) -> None:
    missing = [key for key in keys if not arguments.get(key)]
    if missing:
        raise ValueError(
            "missing required argument(s) for this action: "
            + ", ".join(missing)
        )


def _frontier_summary(memory: Memory, checkpoint_id: str) -> str:
    frontier = memory._catalog.frontier_for_checkpoint(
        checkpoint_id, memory._home_branch()
    )
    if not frontier:
        return ""
    open_labels = [
        f"{f['label']} ({f['status'].replace('_', ' ')})"
        for f in frontier
        if f["status"] in ("unexplored", "in_progress", "partially_explored")
    ]
    if open_labels:
        return " Open frontier: " + ", ".join(open_labels[:5]) + "."
    return " All recorded alternatives at this checkpoint are exhausted (call backtrack if an earlier checkpoint exists)."


def _run_action(memory: Memory, arguments: dict) -> str:
    action = arguments.get("action")
    if action not in ACTIONS:
        raise ValueError(
            f"unknown action {action!r}; "
            f"expected one of: {', '.join(ACTIONS)}"
        )
    if action == "begin":
        intent = arguments.get("text") or arguments.get("reason")
        trying = arguments.get("trying") or arguments.get("tried")
        cp = memory.begin(
            intent=intent,
            trying=trying,
            context=arguments.get("context"),
            agent=arguments.get("agent"),
        )
        return (
            f"Active checkpoint ready: {_headline(cp, 80)}."
            f"{_frontier_summary(memory, cp.id)}"
        )
    if action == "accept":
        text = arguments.get("text") or arguments.get("reason")
        if not (text or "").strip():
            raise ValueError("missing required argument(s) for this action: text")
        cid = memory.accept(
            text,
            evidence=arguments.get("evidence"),
            alternatives=arguments.get("alternatives"),
            tried=arguments.get("tried") or arguments.get("trying"),
            exhaust=arguments.get("exhaust"),
            context=arguments.get("context"),
            files=arguments.get("files"),
            allow_empty=arguments.get("allow_empty"),
            force=bool(arguments.get("force") or False),
            agent=arguments.get("agent"),
        )
        cp = memory._item(cid)
        ev_note = "" if arguments.get("evidence") else " (note: no tool evidence supplied)"
        return (
            f"Accepted checkpoint: {_headline(cp, 80)}{ev_note}."
            f"{_frontier_summary(memory, cid)}"
        )
    if action == "reject":
        reason = arguments.get("reason") or arguments.get("text")
        if not (reason or "").strip():
            raise ValueError("missing required argument(s) for this action: reason")
        restored = memory.reject(
            reason,
            evidence=arguments.get("evidence"),
            tried=arguments.get("tried") or arguments.get("trying"),
            exhausted=bool(arguments.get("exhausted") or False),
            exhaust=arguments.get("exhaust"),
            alternatives=arguments.get("alternatives"),
            context=arguments.get("context"),
            agent=arguments.get("agent"),
        )
        return (
            f"Rejected experiment and restored workspace to checkpoint: {_headline(restored, 80)}."
            f"{_frontier_summary(memory, restored.id)}"
        )
    if action == "suspend":
        text = arguments.get("text") or arguments.get("reason")
        if not (text or "").strip():
            raise ValueError("missing required argument(s) for this action: text")
        restore_cp = bool(arguments.get("restore_checkpoint") or False)
        memory.suspend(
            text,
            trying=arguments.get("trying") or arguments.get("tried"),
            context=arguments.get("context"),
            restore_checkpoint=restore_cp,
            agent=arguments.get("agent"),
        )
        if restore_cp:
            cp = memory.active_checkpoint()
            cp_label = _headline(cp, 80) if cp else "checkpoint"
            return f"Suspended in-progress work and restored workspace to: {cp_label} (call resume to load later)."
        return "Suspended in-progress snapshot (workspace edits kept in place; recovery checkpoint preserved)."
    if action == "resume":
        resumed = memory.resume(arguments.get("id"))
        return f"Resumed suspended work into workspace: {_headline(resumed, 80)}."
    if action == "backtrack":
        reason = arguments.get("reason") or arguments.get("text")
        target = memory.backtrack(
            reason=reason,
            exhausted=arguments.get("exhausted"),
            to=arguments.get("id"),
            agent=arguments.get("agent"),
        )
        return (
            f"Backtracked and restored workspace to earlier checkpoint: {_headline(target, 80)}."
            f"{_frontier_summary(memory, target.id)}"
        )
    if action == "check":
        info = memory.check_experiment(context=arguments.get("context"))
        if info["checkpoint_id"] is None:
            return "No active checkpoint yet."
        if info["unmodified"] and not info["matches"]:
            return "Workspace is clean/unmodified relative to the current checkpoint."
        if not info["matches"]:
            return "No matching prior experiment at the current checkpoint."
        top = info["matches"][0]
        head = (top["message"] or "").splitlines()[0][:100]
        outcome = top["outcome"]
        ev = f" (evidence: {top['evidence'][:60]})" if top.get("evidence") else ""
        prefix = "DUPLICATE REJECTED STATE" if info["duplicate"] else f"Matches prior {outcome} state"
        return f"{prefix}: {head}{ev}"
    if action == "save":
        _require(arguments, "text")
        payload = dict(arguments.get("payload") or {})
        role = arguments.get("role")
        if role:
            payload["role"] = role
        files = arguments.get("files")
        if files:
            payload["files"] = [str(f) for f in files if str(f).strip()]
        if arguments.get("alternatives"):
            payload["alternatives"] = [
                str(a).strip() for a in arguments["alternatives"] if str(a).strip()
            ]
        if arguments.get("handoff"):
            payload[HANDOFF_KEY] = True
        agent = arguments.get("agent")
        item_id = memory.save(
            arguments["text"],
            payload or None,
            summary=bool(arguments.get("summary") or False),
            agent=agent,
        )
        return f"Saved [{item_id[:8]}]."
    if action == "find":
        branch = None if arguments.get("all_branches") else "current"
        explicit = bool(arguments.get("ids"))
        full = bool(arguments.get("full"))
        raw_k = arguments.get("limit") or arguments.get("k")
        k = int(raw_k) if raw_k is not None else (50 if explicit else FIND_DEFAULT_K)
        pool_k = k if explicit else max(k * 4, FIND_DEFAULT_K)
        items = memory.find(
            arguments.get("query"),
            ids=arguments.get("ids"),
            text=arguments.get("text"),
            payload=arguments.get("payload"),
            k=pool_k,
            branch=branch,
            _exclude_transcript=not explicit,
            _keep_directives=full,
        )
        if not explicit:
            items = [
                item
                for item in items
                if not _transcript(item) or (full and (is_goal(item) or is_guardrail(item)))
            ]
            covered_by = {}
            state_items = memory.state() if branch == "current" else []
            for state_item in state_items:
                for cid in state_item.payload.get("covers", []):
                    covered_by[cid] = state_item
            for item in items:
                for cid in item.payload.get("covers", []):
                    covered_by.setdefault(cid, item)
            if covered_by:
                folded = []
                seen_ids = set()
                for item in items:
                    target = covered_by.get(item.id, item)
                    if target.id not in seen_ids:
                        seen_ids.add(target.id)
                        folded.append(target)
                items = folded
            items = items[:k]
            if full and items and raw_k is None:
                goal_item = active_goal(state_items)
                if goal_item and all(it.id != goal_item.id for it in items):
                    items.append(goal_item)
        cover_ids = [
            child_id
            for item in items
            for child_id in item.payload.get("covers", [])
        ]
        kids = (
            memory.find(ids=cover_ids, k=len(cover_ids), branch=branch)
            if cover_ids
            else []
        )
        by_id = {item.id: item for item in kids}
        children = {
            item.id: [
                by_id[child_id]
                for child_id in item.payload.get("covers", [])
                if child_id in by_id
            ]
            for item in items
            if item.payload.get("covers")
        }
        stale_ids = memory._stale_ids(items) if branch == "current" else set()
        return render_find(
            items,
            full_ids={item.id for item in items} if explicit else set(),
            children=children,
            full=full,
            stale_ids=stale_ids,
        )
    if action == "delete":
        raw = arguments.get("ids") or arguments.get("id")
        if not raw:
            raise ValueError(
                "missing required argument(s) for this action: ids"
            )
        targets = [raw] if isinstance(raw, str) else list(raw)
        hidden = []
        with memory._lock():
            resolved = [memory._resolve(item_id) for item_id in targets]
            for target in resolved:
                memory.delete(target)
                hidden.append(target[:8])
        return "Deleted [" + "], [".join(hidden) + "]."
    if action == "history":
        with memory._read_operation():
            hist = memory.history()
            full = bool(arguments.get("full"))
            visible, _ = timeline_items(hist, full=full)
            return render_timeline(
                hist,
                full=full,
                stale_ids=memory._stale_ids(visible),
            )
    if action == "graph":
        return memory.graph()
    if action == "branch":
        _require(arguments, "id", "name", "label")
        before = memory._branch_name()
        memory.branch(arguments["id"], arguments["name"], arguments["label"])
        after = memory._branch_name()
        landed = memory.state()[-1]
        result = (
            f"You are now at [{landed.id[:8]}] on branch '{after}'. "
            "Working files were restored to this snapshot. Save why you moved."
        )
        if before and before != after:
            summary_id = memory._refs()[before]
            result = f"Summarized '{before}' as [{summary_id[:8]}]. " + result
        return result
    if action == "inspect":
        _require(arguments, "id")
        item = memory.inspect(arguments["id"])
        home = memory.inspecting()["branch"]
        first_line = item.message.split("\n")[0][:80]
        return (
            f"Files are now exactly as at [{item.id[:8]}] {first_line}. "
            f"Call memory with action=inspect_done to return to '{home}'."
        )
    if action == "inspect_done":
        branch = memory.inspect_done()
        return f"Back on '{branch}', files restored to its latest state."
    raise ValueError(f"unhandled action {action!r}")
