import re

from agent_memory.core import (
    HANDOFF_KEY,
    MemoryItem,
    active_goal,
    active_guardrails,
    is_goal,
    is_guardrail,
    split_state,
)

SUBJECT_MAX = 100
RECENT_CAP = 8
FIND_DEFAULT_K = 8
FIND_BODY_MAX = 800
FIND_CHILD_CAP = 6
HISTORY_CAP = 16
RELATED_CAP = 3
_ACTIONABLE_RE = re.compile(r"(?im)^(next|open|blocked|remaining):")

MEMORY_INSTRUCTIONS = """
Memory is evidence, not authority. Follow the current user request.
Ordinary chat is not memory. Goals and guardrails are set explicitly by the user
(/agent_memory_goal, /agent_memory_guardrail, Goal:, Guardrail:) or after user
confirmation during /agent_memory_grill_me.
Query memory (find / history) on demand for prior decisions, dead ends, or context.
[stale] means supporting files changed since the note was saved: check current files first.
Use visible ids to inspect details; full=true retrieves an uncut body.
For structured exploration and experiments:
- Call memory(action="begin") (if no checkpoint exists yet) to establish a clean baseline.
- As soon as a step or milestone is verified, write files and call memory(action="accept", text=..., evidence=..., alternatives=[...], tried=...) BEFORE extending further.
- If an attempt fails, call memory(action="reject", reason=..., evidence=..., tried=...) — the engine snapshots the failure and automatically restores the current checkpoint (no commit id needed). Pass exhausted=true ONLY when that entire alternative is proven impossible.
- If pausing unfinished work, call memory(action="suspend", text=..., trying=...) (and action="resume" later); never reject interrupted work.
- If every alternative at the current checkpoint is exhausted, call memory(action="backtrack", reason=...).
- Call memory(action="check", context=...) before expensive runs to detect duplicate failed states.
For general notes, call memory(action="save", text=...) (handoff=true for handoffs, summary=true to fold milestones); branch/inspect remain available for manual snapshot navigation.
""".strip()

GRILL_ME_INSTRUCTIONS = """
The user invoked /agent_memory_grill_me. Interview the user ONE concise question
at a time to clarify: (1) the exact Goal, (2) non-goals / scope boundaries, and
(3) hard Guardrails / invariants that must stay true. Do NOT edit code or save
memory yet. Once aligned, show the proposed Goal and Guardrails clearly and ask
for confirmation; ONLY after the user confirms, save them with role="goal" and
role="guardrail".
""".strip()


def _recent_findings(items: list[MemoryItem]) -> list[MemoryItem]:
    """Recent non-transcript work notes on the active branch."""
    _, recent = split_state(items)
    return [
        item
        for item in recent
        if not is_goal(item)
        and not is_guardrail(item)
        and not item.payload.get("user")
        and not item.payload.get("auto")
        and not (
            item.payload.get("subagent")
            and item.payload.get("event") == "start"
        )
    ]


def _headline(item: MemoryItem, max_len: int = SUBJECT_MAX) -> str:
    head = (item.message or "").strip().split("\n", 1)[0].strip()
    if len(head) > max_len:
        head = head[: max_len - 1].rstrip() + "…"
    return head


def _format_entry(item: MemoryItem, body: str, stale: bool = False) -> str:
    from agent_memory.identity import DEFAULT_AGENT, USER_AGENT

    agent = item.payload.get("agent") or DEFAULT_AGENT
    prefix = ""
    if item.payload.get("checkpoint"):
        prefix = "Checkpoint: "
    elif item.payload.get("outcome") == "rejected":
        prefix = "Rejected: "
    elif item.payload.get("outcome") == "suspended":
        prefix = "Suspended: "
    elif item.payload.get("covers"):
        prefix = "Summary: "
    elif is_goal(item):
        prefix = "Goal: "
        agent = USER_AGENT
    elif is_guardrail(item):
        prefix = "Guardrail: "
        agent = USER_AGENT
    elif item.payload.get("user"):
        prefix = "user: "
        agent = USER_AGENT
    who = "" if agent in (USER_AGENT, "") else f"@{agent} "
    mark = "[stale] " if stale else ""
    return f"[{item.id[:8]}] {mark}{who}{prefix}{body}"


def _subject(
    item: MemoryItem,
    max_len: int = SUBJECT_MAX,
    stale: bool = False,
) -> str:
    return _format_entry(item, _headline(item, max_len), stale=stale)


def _line(item: MemoryItem, stale: bool = False) -> str:
    return _format_entry(item, item.message, stale=stale)


def _transcript(item: MemoryItem) -> bool:
    payload = item.payload
    return bool(
        payload.get("auto")
        or (payload.get("user") and not payload.get(HANDOFF_KEY))
        or (payload.get("subagent") and payload.get("event") == "start")
    )


def _capped_line(
    item: MemoryItem,
    limit: int = FIND_BODY_MAX,
    stale: bool = False,
) -> str:
    text = _line(item, stale=stale)
    if len(text) <= limit:
        return text
    extra = len(text) - limit + 1
    return text[: limit - 1].rstrip() + f"… ({extra} more)"


def _child_lines(
    kids: list[MemoryItem],
    stale_ids: set[str] | None = None,
) -> list[str]:
    stale_ids = stale_ids or set()
    visible = kids[:FIND_CHILD_CAP]
    lines = [
        f"    {_subject(child, stale=child.id in stale_ids)}"
        for child in visible
    ]
    hidden = len(kids) - len(visible)
    if hidden:
        lines.append(f"    (+{hidden} more)")
    return lines


def timeline_items(
    items: list[MemoryItem],
    *,
    full: bool = False,
) -> tuple[list[MemoryItem], int]:
    """Return `(visible_items, hidden_count)` before running file-drift checks."""
    covered = {c for item in items for c in item.payload.get("covers", [])}
    kept = [
        item
        for item in items
        if item.id not in covered
        and (full or not _transcript(item) or is_goal(item) or is_guardrail(item))
    ]
    hidden = 0
    if not full and len(kept) > HISTORY_CAP:
        hidden = len(kept) - HISTORY_CAP
        kept = kept[-HISTORY_CAP:]
    return kept, hidden


def render_timeline(
    items: list[MemoryItem],
    *,
    full: bool = False,
    stale_ids: set[str] | None = None,
) -> str:
    """History: work notes, oldest first. full=True includes folded children."""
    stale_ids = stale_ids or set()
    fmt = _line if full else _subject
    by_id = {item.id: item for item in items} if full else {}
    kept, hidden = timeline_items(items, full=full)
    lines = []
    if hidden:
        lines.append(
            f"(+{hidden} earlier — "
            "memory_find or history full=true)"
        )
    for item in kept:
        lines.append(fmt(item, stale=item.id in stale_ids))
        if full:
            for child_id in item.payload.get("covers", []):
                child = by_id.get(child_id)
                if child is not None:
                    lines.append(f"    {fmt(child)}")
    return "\n".join(lines) or "Nothing saved yet."


def _handoff(items: list[MemoryItem], *, covered=()) -> MemoryItem | None:
    """Latest explicit handoff, else newest actionable/work note, else latest summary."""
    checkpoints = [item for item in items if item.payload.get(HANDOFF_KEY)]
    if checkpoints:
        return checkpoints[-1]
    actionable = [
        item for item in items
        if item.payload.get("auto") and _ACTIONABLE_RE.search(item.message)
    ]
    findings = [
        item for item in _recent_findings(items)
        if item.id not in covered or _ACTIONABLE_RE.search(item.message)
    ]
    candidates = {item.id for item in actionable + findings}
    for item in reversed(items):
        if item.id in candidates:
            return item
    history, _ = split_state(items)
    summaries = [item for item in history if item.payload.get("covers")]
    return summaries[-1] if summaries else None


_QUERY_STOP = frozenset(
    "the a an is are was were what which how why can should to of in on for and or "
    "it this that return resume continue task work exact required selected".split()
)
_PRIORITY_LINE = re.compile(
    r"^(next|open|blocked|remaining|decision|rejected|rollback|constraint|evidence|"
    r"verified|result|final|law|formula|invariant|do not|never|keep)\b|\\boxed",
    re.I,
)
_EQUATION_LINE = re.compile(
    r"(\\equiv|\\propto|\\implies|\\iff|=[^{\s]|[<>]=|\\frac|\\sum|\\int)"
)


def _excerpt(item: MemoryItem, query: str, limit: int) -> str:
    """Extract complete useful lines; never paraphrase or cut a command in half."""
    raw = [line.strip() for line in item.message.splitlines() if line.strip()]
    if not raw:
        return ""
    words = set(re.findall(r"[\w-]+", query.lower())) - _QUERY_STOP
    ranked = sorted(
        enumerate(raw[1:], 1),
        key=lambda pair: (
            -bool(_PRIORITY_LINE.match(pair[1])),
            -len(words & set(re.findall(r"[\w-]+", pair[1].lower()))),
            -bool(_EQUATION_LINE.search(pair[1])),
            pair[0],
        ),
    )
    head_limit = min(SUBJECT_MAX, limit - 1)
    chosen = [(0, raw[0][:head_limit] + ("…" if len(raw[0]) > head_limit else ""))]
    used = len(chosen[0][1])
    seen = {chosen[0][1]}
    content_limit = max(0, limit - 9)
    for index, line in ranked:
        if line in seen:
            continue
        if len(line) < 3 and not _PRIORITY_LINE.match(line) and not _EQUATION_LINE.search(line):
            continue
        if used + len(line) + 1 <= content_limit:
            chosen.append((index, line))
            seen.add(line)
            used += len(line) + 1
    text = "\n".join(line for _, line in sorted(chosen))
    if any(line not in seen for line in raw[1:]):
        text += " … [more]"
    return text


def _format_dirty_nudge(dirty_files: list[str]) -> str:
    shown = ", ".join(dirty_files[:3])
    extra = f" (+{len(dirty_files) - 3} more)" if len(dirty_files) > 3 else ""
    return f"Uncheckpointed edits: {shown}{extra} — call memory_save when a milestone lands."


def render_packet(
    items: list[MemoryItem],
    related: list[MemoryItem],
    branches: list[dict] | None = None,
    inspecting: dict | None = None,
    *,
    query: str = "",
    stale_ids: set[str] | None = None,
    dirty_files: list[str] | None = None,
    max_chars: int = 1200,
) -> str:
    """Bounded 4-section packet: Goal, Guardrails, Handoff, Related."""
    if max_chars < 256:
        raise ValueError("max_chars must be at least 256")
    stale_ids = stale_ids or set()
    sections: list[str] = []
    seen: set[str] = set()
    omitted = 0

    def add(title: str, entries: list[MemoryItem], allowance: int, *, allow_stale: bool = True) -> None:
        nonlocal omitted
        lines: list[str] = []
        for item in entries:
            if item.id in seen:
                continue
            mark = "[stale] " if (allow_stale and item.id in stale_ids) else ""
            overhead = len("\n\n".join(sections)) + len(title) + len("\n".join(lines)) + len(mark) + 24
            available = min(allowance, max_chars - 54 - overhead)
            if available < 40:
                omitted += 1
                continue
            text = f"[{item.id[:8]}] {mark}{_excerpt(item, query, available)}"
            block = "## " + title + "\n" + "\n".join(lines + [text])
            candidate = "\n\n".join(sections + [block])
            if len(candidate) <= max_chars - 54:
                lines.append(text)
                seen.add(item.id)
            else:
                omitted += 1
        if lines:
            sections.append("## " + title + "\n" + "\n".join(lines))

    if inspecting:
        sections.append(f"INSPECTING [{inspecting['id'][:8]}]: files rewound; inspect_done returns.")

    goal = active_goal(items)
    guardrails = active_guardrails(items)
    handoff = _handoff(items)
    spare = 0 if guardrails else 240

    add("Goal", [goal] if goal else [], 360 + spare // 2, allow_stale=False)
    add("Guardrails", guardrails, 240, allow_stale=False)
    add("Handoff", [handoff] if handoff else [], 440 + spare // 3)
    add("Related", related, 340 + spare // 3)

    # Include the latest summary and all current unfolded commits on the active thread
    # (skipping superseded handoffs and items already shown above).
    thread = [
        item
        for item in _recent_findings(items)
        if item.id not in seen and not item.payload.get(HANDOFF_KEY)
    ]
    last_summary_idx = next(
        (i for i in range(len(thread) - 1, -1, -1) if thread[i].payload.get("covers")),
        0,
    )
    active_thread = thread[last_summary_idx:]
    add("Recent", active_thread, 140)

    if branches and len(branches) > 1:
        current = next((b for b in branches if b["current"]), None)
        if current:
            line = f"Branch: {current['name']}"
            if len("\n\n".join(sections + [line])) <= max_chars - 54:
                sections.append(line)

    if dirty_files and not inspecting:
        nudge = _format_dirty_nudge(dirty_files)
        if len("\n\n".join(sections + [nudge])) <= max_chars - (54 if omitted else 0):
            sections.append(nudge)

    if omitted:
        sections.append(f"({omitted} omitted; use memory history/find.)")
    return "\n\n".join(sections)


def _trim_text(text: str, max_len: int) -> str:
    cleaned = " ".join((text or "").strip().split())
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 1:
        return cleaned[:max_len]
    return cleaned[: max_len - 1].rstrip() + "…"


def render_experiment_packet(
    *,
    goal: MemoryItem | None,
    guardrails: list[MemoryItem],
    checkpoint: MemoryItem | None,
    checkpoint_evidence: str | None = None,
    checkpoint_is_baseline: bool = False,
    checkpoint_verified: bool = False,
    has_ancestor_checkpoint: bool = False,
    rejected: list[dict] | None = None,
    suspended: list[dict] | None = None,
    frontier: list[dict] | None = None,
    related: list[MemoryItem] | None = None,
    inspecting: dict | None = None,
    dirty_files: list[str] | None = None,
    duplicate_warning: str | None = None,
    active_intent: str | None = None,
    active_trying: str | None = None,
    query: str = "",
    max_chars: int = 1200,
) -> str:
    """Compile a bounded, commit-hash-free operational briefing for experiment workflows."""
    if max_chars < 256:
        raise ValueError("max_chars must be at least 256")

    rejected = rejected or []
    suspended = suspended or []
    frontier = frontier or []
    related = related or []
    dirty_files = dirty_files or []

    # Build the frontier block up front so failure history never starves unexplored options.
    frontier_lines: list[str] = []
    if frontier:
        priority = {"unexplored": 0, "in_progress": 1, "partially_explored": 2}
        open_items = sorted(
            (f for f in frontier if f["status"] in priority),
            key=lambda f: (priority[f["status"]], f.get("position", 0)),
        )
        exhausted_items = [f for f in frontier if f["status"] == "exhausted"]
        if open_items:
            for item in open_items:
                label = _trim_text(item["label"], 64)
                st = item["status"]
                if st == "unexplored":
                    frontier_lines.append(f"- {label} [unexplored]")
                elif st == "in_progress":
                    frontier_lines.append(f"- {label} [in progress]")
                else:
                    cnt = item.get("failed_count", 1)
                    noun = "attempt" if cnt == 1 else "attempts"
                    frontier_lines.append(
                        f"- {label} [partially explored: {cnt} failed {noun}]"
                    )
            if exhausted_items:
                ex_names = ", ".join(_trim_text(e["label"], 28) for e in exhausted_items[:4])
                frontier_lines.append(f"Exhausted here: {ex_names}")
        elif exhausted_items:
            if has_ancestor_checkpoint:
                frontier_lines.append(
                    'All recorded alternatives here are exhausted — call memory(action="backtrack", reason=...) to return to an earlier checkpoint.'
                )
            else:
                frontier_lines.append(
                    "All recorded alternatives at this initial checkpoint are marked exhausted."
                )

    frontier_block = (
        "## Exploration frontier\n" + "\n".join(frontier_lines)
        if frontier_lines
        else ""
    )
    if len(frontier_block) > max_chars // 3:
        # Trim frontier lines if unusually large so core state still fits
        trimmed: list[str] = []
        for ln in frontier_lines:
            cand = "## Exploration frontier\n" + "\n".join(trimmed + [ln])
            if len(cand) <= max_chars // 3:
                trimmed.append(ln)
            else:
                break
        if len(trimmed) < len(frontier_lines):
            trimmed.append(f"(+{len(frontier_lines) - len(trimmed)} more)")
        frontier_block = "## Exploration frontier\n" + "\n".join(trimmed) if trimmed else ""

    reserved_for_frontier = (len(frontier_block) + 2) if frontier_block else 0
    sections: list[str] = []
    omitted = 0

    def current_len() -> int:
        return len("\n\n".join(sections))

    def try_append_block(block: str, *, reserve: int = 0) -> bool:
        if not block:
            return False
        sep = 2 if sections else 0
        footer_pad = 42 if omitted else 0
        if current_len() + sep + len(block) + reserve + footer_pad <= max_chars:
            sections.append(block)
            return True
        return False

    if inspecting:
        try_append_block(
            f"INSPECTING [{inspecting['id'][:8]}]: files rewound; inspect_done returns.",
            reserve=reserved_for_frontier,
        )

    if goal is not None:
        goal_text = _excerpt(goal, query, min(220, max_chars // 3))
        if goal_text:
            try_append_block(f"## Goal\n{goal_text}", reserve=reserved_for_frontier)

    if guardrails:
        gr_lines: list[str] = []
        for gr in guardrails[:4]:
            line = f"- {_trim_text(gr.message, 90)}"
            cand = "## Guardrails\n" + "\n".join(gr_lines + [line])
            if len(cand) <= 220:
                gr_lines.append(line)
            else:
                omitted += 1
        if gr_lines:
            try_append_block(
                "## Guardrails\n" + "\n".join(gr_lines),
                reserve=reserved_for_frontier,
            )

    if checkpoint is not None:
        cp_lines: list[str] = []
        cp_body = _excerpt(checkpoint, query, 220)
        if cp_body:
            cp_lines.append(cp_body)
        if checkpoint_verified and checkpoint_evidence:
            cp_lines.append(f"Verified evidence: {_trim_text(checkpoint_evidence, 110)}")
        elif checkpoint_verified:
            cp_lines.append("Status: verified checkpoint.")
        elif checkpoint_evidence:
            cp_lines.append(f"Evidence: {_trim_text(checkpoint_evidence, 110)} (agent-approved)")
        elif not checkpoint_is_baseline:
            cp_lines.append("Evidence: none recorded (agent-approved, unverified)")

        if dirty_files and not inspecting:
            shown = ", ".join(dirty_files[:3])
            extra = f" (+{len(dirty_files) - 3} more)" if len(dirty_files) > 3 else ""
            cp_lines.append(
                f"Workspace: unvalidated edits in {shown}{extra} (accept if verified, reject if failed, suspend if pausing)."
            )
            if duplicate_warning:
                cp_lines.append(
                    f'WARNING: Current workspace matches a previously rejected experiment ("{_trim_text(duplicate_warning, 90)}").'
                )
        elif not inspecting:
            cp_lines.append("Workspace: clean at checkpoint.")

        if active_trying or active_intent:
            focus_parts = [p for p in (active_trying, active_intent) if p]
            cp_lines.append(f"Active focus: {_trim_text(' — '.join(focus_parts), 90)}")

        cp_block = "## Current checkpoint\n" + "\n".join(cp_lines)
        if not try_append_block(cp_block, reserve=reserved_for_frontier):
            minimal_cp = "## Current checkpoint\n" + "\n".join(cp_lines[:2])
            try_append_block(minimal_cp, reserve=reserved_for_frontier)

    if suspended:
        susp_lines: list[str] = []
        for s in suspended[:3]:
            tag = f"[{_trim_text(s['tried'], 24)}] " if s.get("tried") else ""
            head = _trim_text((s.get("message") or "").splitlines()[0], 80)
            line = f"- {tag}{head} (call resume to load)"
            cand = "## Suspended work\n" + "\n".join(susp_lines + [line])
            if len(cand) <= 200:
                susp_lines.append(line)
            else:
                omitted += 1
        if susp_lines:
            if not try_append_block(
                "## Suspended work\n" + "\n".join(susp_lines),
                reserve=reserved_for_frontier,
            ):
                omitted += len(susp_lines)

    if rejected:
        # Show most recent failures while keeping order clear; summarize earlier ones if capped.
        rej_lines: list[str] = []
        shown_rej = list(reversed(rejected))
        included = 0
        for r in shown_rej:
            tried_str = r.get("tried")
            if tried_str and r.get("exhausted"):
                tag = f"[{_trim_text(tried_str, 24)}, exhausted] "
            elif tried_str:
                tag = f"[{_trim_text(tried_str, 24)}] "
            else:
                tag = ""
            head = _trim_text((r.get("message") or "").splitlines()[0], 88)
            ev = (
                f" (evidence: {_trim_text(r['evidence'], 52)})"
                if r.get("evidence")
                else ""
            )
            rep = f" (x{r['repeat_count']})" if r.get("repeat_count", 1) > 1 else ""
            line = f"- {tag}{head}{ev}{rep}"
            cand_lines = [line, *rej_lines]
            extra_earlier = len(rejected) - (included + 1)
            if extra_earlier > 0:
                cand_lines.insert(0, f"(+{extra_earlier} earlier failed attempts)")
            cand_block = "## Known failed experiments\n" + "\n".join(cand_lines)
            sep = 2 if sections else 0
            if current_len() + sep + len(cand_block) + reserved_for_frontier + 42 <= max_chars:
                rej_lines.insert(0, line)
                included += 1
            else:
                omitted += 1
        if rej_lines:
            missed = len(rejected) - included
            if missed > 0:
                rej_lines.insert(0, f"(+{missed} earlier failed attempts)")
            try_append_block(
                "## Known failed experiments\n" + "\n".join(rej_lines),
                reserve=reserved_for_frontier,
            )

    if frontier_block:
        if not try_append_block(frontier_block, reserve=0):
            # Fallback single-line frontier if tight max_chars=256
            short_front = "## Exploration frontier\n" + frontier_lines[0]
            try_append_block(short_front, reserve=0)

    if related:
        cp_id = checkpoint.id if checkpoint else None
        rel_lines: list[str] = []
        for item in related:
            if item.id == cp_id:
                continue
            line = f"- {_trim_text(_headline(item, 84), 84)}"
            cand_block = "## Related\n" + "\n".join(rel_lines + [line])
            sep = 2 if sections else 0
            if current_len() + sep + len(cand_block) + 42 <= max_chars:
                rel_lines.append(line)
            else:
                omitted += 1
        if rel_lines:
            try_append_block("## Related\n" + "\n".join(rel_lines), reserve=0)

    if omitted:
        note = f"({omitted} omitted; use memory history/find.)"
        if current_len() + 2 + len(note) <= max_chars:
            sections.append(note)

    return "\n\n".join(sections)


def render_find(
    items: list[MemoryItem],
    *,
    full_ids: set[str] | None = None,
    children: dict[str, list[MemoryItem]] | None = None,
    full: bool = False,
    stale_ids: set[str] | None = None,
) -> str:
    """Search hits. Full body when full=True or explicit ids; others are subjects."""
    full_ids = full_ids or set()
    children = children or {}
    stale_ids = stale_ids or set()
    lines = []
    for item in items:
        stale = item.id in stale_ids
        if full or item.id in full_ids:
            lines.append(
                _line(item, stale=stale)
                if full
                else _capped_line(item, stale=stale)
            )
        else:
            lines.append(_subject(item, stale=stale))
        lines.extend(_child_lines(children.get(item.id, [])))
    return "\n".join(lines) or "Nothing found."
