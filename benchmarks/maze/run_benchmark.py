"""Reusable 3-level multi-maze benchmark runner for ``agent-memory``.

Supports:
1. ``--smoke``: Deterministic finite-budget policies verifying Level 1/2/3 mechanics across all 5 mazes
   under identical observation & probe budgets (`no_memory`, `legacy_branch`, `transactional`).
2. ``--provider ollama --model bonsai --no-think``: Live local Ollama evaluation (`think=False`).
3. ``--provider openai --model <name>``: Any OpenAI-compatible chat-completions endpoint.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_memory import Memory, MEMORY_TOOL, call_tool
from benchmarks.maze.env import DIRS, MAZES, MAZE_BY_NAME, MazeSpec, ProbeResult, evaluate_route, parse_moves


ROUTE_FILE = "route.txt"


def _extend_corridor(maze: MazeSpec, prefix_moves: list[str], budget_left: int) -> tuple[list[str], ProbeResult, int]:
    """Walk one step at a time within ``budget_left`` until hitting a junction, dead end, wall, or EXIT."""
    moves = list(prefix_moves)
    probes_used = 0
    last = evaluate_route(maze, " ".join(moves))
    probes_used += 1
    while probes_used < budget_left and last.status == "CORRIDOR" and last.forward_exits:
        moves.append(last.forward_exits[0])
        last = evaluate_route(maze, " ".join(moves))
        probes_used += 1
    return moves, last, probes_used


def _route_cells(maze: MazeSpec, raw_route: str) -> list[list[int]]:
    moves, err = parse_moves(raw_route)
    sx, sy = maze.start_pos()
    cells = [[sx, sy]]
    if err:
        return cells
    x, y = sx, sy
    for m in moves:
        dx, dy, _ = DIRS[m]
        nx, ny = x + dx, y + dy
        if maze.cell(nx, ny) == "#":
            break
        x, y = nx, ny
        cells.append([x, y])
    return cells


def run_deterministic_policy(maze: MazeSpec, mode: str, *, include_trace: bool = False) -> dict:
    """Run a bounded-budget cold-start agent policy on ``maze`` under ``mode``.

    Modes:
    - ``no_memory``: Each session wakes up seeing only ``route.txt`` (no cross-session memory).
    - ``legacy_branch``: Uses legacy ``save`` + ``branch(id, name, label)`` and ``render_packet()``
      (demonstrating rollback amnesia when ``branch`` hides dead-end summaries on abandoned refs).
    - ``transactional``: Uses ``begin`` + ``accept`` / ``reject`` / ``suspend`` / ``resume`` / ``backtrack``.
    """
    with tempfile.TemporaryDirectory(prefix=f"maze-{maze.name}-{mode}-") as tmp:
        ws = Path(tmp)
        route_path = ws / ROUTE_FILE
        route_path.write_text("")

        if mode in ("legacy_branch", "transactional"):
            with Memory(ws) as init_mem:
                init_mem.set_goal("Reach the maze EXIT by writing valid N/S/E/W moves to route.txt.")
                if mode == "transactional":
                    init_mem.begin("Start at S with empty route.txt")
                else:
                    init_mem.save("Baseline empty route.txt", {"handoff": True})

        total_probes = 0
        dead_ends_seen: list[str] = []
        repeated_dead_ends = 0
        accepted_total = 0
        accepted_valid = 0
        evidence_attached = 0
        false_exhaustions = 0
        intra_session_accept_then_reject = 0
        solved = False
        sessions_used = 0
        trace: list[dict] = []

        def record_frame(
            session_num: int,
            tried_route: str,
            action_summary: str,
            probes_so_far: int,
            mem_obj: Memory | None = None,
        ) -> None:
            if not include_trace:
                return
            restored_route = route_path.read_text().strip()
            cp_cells: list[list[int]] = []
            rej_paths: list[list[list[int]]] = []
            susp_paths: list[list[list[int]]] = []
            pkt_str = "(stateless — no memory)"
            if mem_obj is not None:
                pkt_str = mem_obj.render_packet() or "(empty packet)"
                for ref_name, tip in sorted(mem_obj._refs().items()):
                    if ref_name.startswith("rejected/"):
                        r_txt = mem_obj._run("show", f"{tip}:{ROUTE_FILE}", check=False)
                        rej_paths.append(_route_cells(maze, r_txt))
                    elif ref_name.startswith("suspended/"):
                        s_txt = mem_obj._run("show", f"{tip}:{ROUTE_FILE}", check=False)
                        susp_paths.append(_route_cells(maze, s_txt))
                    elif ref_name != mem_obj._home_branch():
                        b_txt = mem_obj._run("show", f"{tip}:{ROUTE_FILE}", check=False)
                        rej_paths.append(_route_cells(maze, b_txt))
                if mode == "transactional":
                    for row in mem_obj._catalog.checkpoint_chain(mem_obj._home_branch()):
                        c_txt = mem_obj._run("show", f"{row['id']}:{ROUTE_FILE}", check=False)
                        pts = _route_cells(maze, c_txt)
                        if pts:
                            cp_cells.append(pts[-1])
            trace.append(
                {
                    "session": session_num,
                    "tried_cells": _route_cells(maze, tried_route),
                    "worktree_cells": _route_cells(maze, restored_route),
                    "checkpoints": cp_cells,
                    "rejected_paths": rej_paths,
                    "suspended_paths": susp_paths,
                    "action": action_summary,
                    "packet": pkt_str,
                    "solved": solved,
                    "repeated_dead_ends": repeated_dead_ends,
                    "probes": probes_so_far,
                }
            )

        for session_idx in range(1, maze.max_sessions + 1):
            sessions_used = session_idx
            budget = maze.session_probe_budget
            used = 0

            if mode == "no_memory":
                # Stateless cold-start agent: inspects current route.txt; if invalid/dead-end, resets to ""
                cur_moves, _ = parse_moves(route_path.read_text())
                res = evaluate_route(maze, " ".join(cur_moves))
                used += 1
                if res.status == "EXIT":
                    total_probes += used
                    solved = True
                    break
                if not res.is_valid_prefix:
                    cur_moves = []
                    route_path.write_text("")
                    res = evaluate_route(maze, "")
                    used += 1
                while used < budget:
                    if not res.forward_exits:
                        break
                    # Deterministic stateless choice: always picks first open exit (no memory of prior dead ends!)
                    choice = res.forward_exits[0]
                    cand_moves, cand_res, spent = _extend_corridor(
                        maze, [*cur_moves, choice], budget - used
                    )
                    used += spent
                    route_str = " ".join(cand_moves)
                    route_path.write_text(route_str)
                    if cand_res.status == "EXIT":
                        solved = True
                        break
                    if not cand_res.is_valid_prefix:
                        if route_str in dead_ends_seen:
                            repeated_dead_ends += 1
                        else:
                            dead_ends_seen.append(route_str)
                        route_path.write_text(" ".join(cur_moves))
                        break
                    cur_moves = cand_moves
                    res = cand_res
                total_probes += used
                record_frame(
                    session_idx,
                    route_str if "route_str" in locals() else "",
                    "EXIT reached!" if solved else f"Stateless probe ({route_str}) -> dead end; no memory kept",
                    total_probes,
                    None,
                )
                if solved:
                    break
                continue

            if mode == "legacy_branch":
                with Memory(ws) as mem:
                    pkt = mem.render_packet()
                    cur_moves, _ = parse_moves(route_path.read_text())
                    res = evaluate_route(maze, " ".join(cur_moves))
                    used += 1
                    if res.status == "EXIT":
                        total_probes += used
                        solved = True
                        break
                    while used < budget and res.forward_exits:
                        # Legacy agent only sees current-branch packet (`pkt`), NOT abandoned branches!
                        choice = next(
                            (ex for ex in res.forward_exits if f"Dead end via {ex}" not in pkt),
                            res.forward_exits[0],
                        )
                        cp_id = mem.state()[-1].id
                        cand_moves, cand_res, spent = _extend_corridor(
                            maze, [*cur_moves, choice], budget - used
                        )
                        used += spent
                        route_str = " ".join(cand_moves)
                        route_path.write_text(route_str)
                        if cand_res.status == "EXIT":
                            mem.save(f"EXIT via {route_str}", {"handoff": True})
                            solved = True
                            break
                        if not cand_res.is_valid_prefix:
                            if route_str in dead_ends_seen:
                                repeated_dead_ends += 1
                            else:
                                dead_ends_seen.append(route_str)
                            # Legacy rollback via branch() — hides the failure summary on the abandoned branch!
                            mem.branch(
                                cp_id,
                                f"retry-s{session_idx}-{used}",
                                f"Dead end via {choice}: {route_str}",
                            )
                            break
                        mem.save(f"Reached {cand_res.pos} via {route_str}", {"handoff": True})
                        accepted_total += 1
                        if cand_res.is_valid_prefix:
                            accepted_valid += 1
                        cur_moves = cand_moves
                        res = cand_res
                    total_probes += used
                    record_frame(
                        session_idx,
                        route_str if "route_str" in locals() else "",
                        "EXIT reached!" if solved else f"branch() rewound files, hiding '{route_str}' on old branch",
                        total_probes,
                        mem,
                    )
                if solved:
                    break
                continue

            # Transactional mode: cold-start session reading ONLY workspace + operational MEMORY STATE
            with Memory(ws) as mem:
                mem.begin(on_unfinished="suspend_and_restore")
                pkt = mem.render_packet()
                accepted_in_this_session = False

                # Resume suspended work if present at current checkpoint
                if "## Suspended work" in pkt:
                    mem.resume()

                cur_moves, _ = parse_moves(route_path.read_text())
                res = evaluate_route(maze, " ".join(cur_moves))
                used += 1
                if res.status == "EXIT":
                    total_probes += used
                    solved = True
                    break

                # If at baseline START and frontier not yet registered, record observed start exits
                cp = mem.active_checkpoint()
                front = mem._catalog.frontier_for_checkpoint(cp.id, mem._home_branch()) if cp else []
                if not front and res.is_valid_prefix and res.forward_exits and not cur_moves:
                    # Register start alternatives on baseline via save or accept(allow_empty=True)
                    mem.accept(
                        f"Start {res.pos}",
                        evidence=res.message,
                        alternatives=res.forward_exits,
                        allow_empty=True,
                    )
                    accepted_total += 1
                    accepted_valid += 1
                    evidence_attached += 1
                    cp = mem.active_checkpoint()
                    front = mem._catalog.frontier_for_checkpoint(cp.id, mem._home_branch())

                while used < budget:
                    cp = mem.active_checkpoint()
                    front = mem._catalog.frontier_for_checkpoint(cp.id, mem._home_branch()) if cp else []
                    open_opts = [
                        f for f in front
                        if f["status"] in ("unexplored", "in_progress", "partially_explored")
                    ]

                    # If we resumed mid-corridor (cur_moves extends beyond checkpoint), continue corridor first!
                    cp_moves: list[str] = []
                    if cp:
                        cp_raw = mem._run("show", f"{cp.id}:{ROUTE_FILE}", check=False)
                        cp_moves, _ = parse_moves(cp_raw)

                    if len(cur_moves) > len(cp_moves) and res.status == "CORRIDOR":
                        tried_dir = cur_moves[len(cp_moves)]
                        cand_moves, cand_res, spent = _extend_corridor(
                            maze, cur_moves, budget - used
                        )
                        used += spent
                        route_str = " ".join(cand_moves)
                        route_path.write_text(route_str)
                    else:
                        if front and not open_opts:
                            # All alternatives at this checkpoint are exhausted -> backtrack automatically!
                            mem.backtrack(f"All exits at {res.pos} exhausted")
                            cur_moves, _ = parse_moves(route_path.read_text())
                            if used < budget:
                                res = evaluate_route(maze, " ".join(cur_moves))
                                used += 1
                            continue

                        # Prioritize unexplored ahead of partially_explored
                        prio = {"unexplored": 0, "in_progress": 1, "partially_explored": 2}
                        if open_opts:
                            open_opts.sort(key=lambda f: (prio[f["status"]], f["position"]))
                            tried_dir = open_opts[0]["label"]
                        elif res.forward_exits:
                            tried_dir = res.forward_exits[0]
                        else:
                            break

                        if budget - used <= 0:
                            break
                        cand_moves, cand_res, spent = _extend_corridor(
                            maze, [*cp_moves, tried_dir], budget - used
                        )
                        used += spent
                        route_str = " ".join(cand_moves)
                        route_path.write_text(route_str)

                    if cand_res.status == "EXIT":
                        mem.accept(
                            f"Reached EXIT at {cand_res.pos} via {route_str}",
                            evidence=cand_res.message,
                            tried=tried_dir,
                        )
                        accepted_total += 1
                        accepted_valid += 1
                        evidence_attached += 1
                        solved = True
                        break

                    if cand_res.status == "JUNCTION":
                        mem.accept(
                            f"Junction {cand_res.pos} via {route_str}",
                            evidence=cand_res.message,
                            tried=tried_dir,
                            alternatives=cand_res.forward_exits,
                        )
                        accepted_in_this_session = True
                        accepted_total += 1
                        if evaluate_route(maze, route_path.read_text()).is_valid_prefix:
                            accepted_valid += 1
                        evidence_attached += 1
                        cur_moves = cand_moves
                        res = cand_res
                        continue

                    if cand_res.status == "CORRIDOR":
                        # Budget ran out mid-corridor! Suspend without marking failed!
                        mem.suspend(
                            f"Mid-corridor at {cand_res.pos} ({route_str})",
                            trying=tried_dir,
                            restore_checkpoint=True,
                        )
                        break

                    # Dead end / wall / loop along single corridor from cp -> tried_dir had no intermediate junction,
                    # so this specific single-corridor branch from cp is genuinely exhausted!
                    if route_str in dead_ends_seen:
                        repeated_dead_ends += 1
                    else:
                        dead_ends_seen.append(route_str)
                    if accepted_in_this_session:
                        intra_session_accept_then_reject += 1
                    mem.reject(
                        f"{route_str} -> {cand_res.status} at {cand_res.pos}",
                        evidence=cand_res.message,
                        tried=tried_dir,
                        exhausted=True,
                    )
                    cur_moves, _ = parse_moves(route_path.read_text())
                    if used < budget:
                        res = evaluate_route(maze, " ".join(cur_moves))
                        used += 1

                total_probes += used
                last_tried = route_str if "route_str" in locals() else route_path.read_text().strip()
                cp_now = mem.active_checkpoint()
                cp_head = (cp_now.message.splitlines()[0] if cp_now else "Start")
                record_frame(
                    session_idx,
                    last_tried,
                    "Accepted EXIT!" if solved else f"Checkpoint: {cp_head}",
                    total_probes,
                    mem,
                )

            if solved:
                break

        out_row = {
            "maze": maze.name,
            "mode": mode,
            "solved": solved,
            "sessions": sessions_used,
            "probes": total_probes,
            "repeated_dead_ends": repeated_dead_ends,
            "checkpoint_precision": (
                round(accepted_valid / accepted_total, 3) if accepted_total else 1.0
            ),
            "evidence_rate": (
                round(evidence_attached / accepted_total, 3) if accepted_total else 1.0
            ),
            "false_exhaustions": false_exhaustions,
            "intra_session_accept_then_reject": intra_session_accept_then_reject,
        }
        if include_trace:
            out_row["trace"] = trace
        return out_row


MAZE_TOOLS = [
    MEMORY_TOOL,
    {
        "type": "function",
        "function": {
            "name": "write_route",
            "description": "Write space-separated N/S/E/W moves to route.txt and probe the maze.",
            "parameters": {
                "type": "object",
                "properties": {
                    "route": {
                        "type": "string",
                        "description": "Space-separated moves from START, e.g. 'E E S S'.",
                    }
                },
                "required": ["route"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_route",
            "description": "Read current route.txt and probe its status in the maze.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def _ollama_chat(base_url: str, model: str, messages: list[dict], tools: list[dict], think: bool) -> dict:
    payload = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "stream": False,
        "think": think,
        "options": {"temperature": 0.0},
    }
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))["message"]


def _openai_chat(base_url: str, api_key: str, model: str, messages: list[dict], tools: list[dict]) -> dict:
    payload = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "temperature": 0.0,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]


def run_live_llm_maze(
    maze: MazeSpec,
    *,
    provider: str,
    model: str,
    base_url: str,
    think: bool = False,
    max_turns_per_session: int = 6,
    verbose: bool = True,
    live_ui: bool = False,
    port: int | None = None,
) -> dict:
    """Run a live model (e.g. Bonsai ``think=False``) across cold-start sessions on ``maze``."""
    def log(msg: str) -> None:
        if verbose:
            print(msg, file=sys.stderr, flush=True)

    with tempfile.TemporaryDirectory(prefix=f"live-maze-{maze.name}-") as tmp:
        ws = Path(tmp)
        route_path = ws / ROUTE_FILE
        route_path.write_text("")
        start_obs = evaluate_route(maze, "")

        def maze_verifier(ws_path: Path) -> tuple[bool, str]:
            r_txt = (
                (ws_path / ROUTE_FILE).read_text().strip()
                if (ws_path / ROUTE_FILE).is_file()
                else ""
            )
            obs = evaluate_route(maze, r_txt)
            return obs.is_valid_prefix, obs.message

        with Memory(ws, verifier=maze_verifier) as init_mem:
            init_mem.set_goal(f"Reach the maze EXIT. Initial observation: {start_obs.message}")
            init_mem.begin("Baseline empty route.txt")

        graph_url = None
        dashboard = None
        events: list[dict] = []

        def collect_graph_overlays(mem_obj: Memory | None) -> tuple[list[list[int]], list[list[list[int]]], list[list[list[int]]], str]:
            if mem_obj is None:
                return [], [], [], ""
            cp_pts: list[list[int]] = []
            rej_paths: list[list[list[int]]] = []
            susp_paths: list[list[list[int]]] = []
            for row in mem_obj._catalog.checkpoint_chain(mem_obj._home_branch()):
                c_txt = mem_obj._run("show", f"{row['id']}:{ROUTE_FILE}", check=False)
                pts = _route_cells(maze, c_txt)
                if pts:
                    cp_pts.append(pts[-1])
            for ref_name, tip in sorted(mem_obj._refs().items()):
                if ref_name.startswith("rejected/"):
                    r_txt = mem_obj._run("show", f"{tip}:{ROUTE_FILE}", check=False)
                    rej_paths.append(_route_cells(maze, r_txt))
                elif ref_name.startswith("suspended/"):
                    s_txt = mem_obj._run("show", f"{tip}:{ROUTE_FILE}", check=False)
                    susp_paths.append(_route_cells(maze, s_txt))
            return cp_pts, rej_paths, susp_paths, mem_obj.render_packet()

        def push_live(
            *,
            session_num: int,
            mem_obj: Memory | None,
            last_status: str = "",
            event_kind: str = "",
            event_text: str = "",
            done: bool = False,
        ) -> None:
            if event_text:
                events.append({"kind": event_kind, "text": event_text})
            if dashboard is None:
                return
            cur_r = route_path.read_text().strip()
            cp_pts, rej_paths, susp_paths, pkt_now = collect_graph_overlays(mem_obj)
            dashboard.update(
                session=session_num,
                max_sessions=maze.max_sessions,
                probes=total_probes,
                repeated_dead_ends=repeated_dead_ends,
                accepted_total=accepted_total,
                accepted_valid=accepted_valid,
                evidence_attached=evidence_attached,
                solved=solved,
                done=done,
                route_text=cur_r,
                active_cells=_route_cells(maze, cur_r),
                last_status=last_status,
                checkpoints=cp_pts,
                rejected_paths=rej_paths,
                suspended_paths=susp_paths,
                packet=pkt_now,
                events=list(events[-40:]),
            )

        if live_ui:
            from agent_memory.live import ensure_live_server
            from benchmarks.maze.live_dashboard import LiveMazeDashboard

            graph_url = ensure_live_server(ws, port=port)
            dashboard = LiveMazeDashboard(
                {
                    "maze": maze.name,
                    "description": maze.description,
                    "grid": list(maze.grid),
                    "model": f"{provider}:{model} (think={think})",
                    "graph_url": graph_url,
                    "session": 0,
                    "max_sessions": maze.max_sessions,
                    "probes": 0,
                    "repeated_dead_ends": 0,
                    "accepted_total": 0,
                    "accepted_valid": 0,
                    "evidence_attached": 0,
                    "solved": False,
                    "done": False,
                    "route_text": "",
                    "active_cells": _route_cells(maze, ""),
                    "checkpoints": _route_cells(maze, ""),
                    "rejected_paths": [],
                    "suspended_paths": [],
                    "packet": "",
                    "events": [],
                },
                port=(port + 1 if port is not None else None),
            )
            log(f"[{maze.name}] Live Maze Visualization: {dashboard.url}")
            log(f"[{maze.name}] Live Commit-Graph UI:   {graph_url}")

        solved = False
        total_probes = 0
        dead_ends_seen: set[str] = set()
        repeated_dead_ends = 0
        accepted_total = 0
        accepted_valid = 0
        evidence_attached = 0
        sessions_used = 0

        for session_idx in range(1, maze.max_sessions + 1):
            sessions_used = session_idx
            probes_left = maze.session_probe_budget
            with Memory(ws, verifier=maze_verifier) as mem:
                mem.begin(on_unfinished="keep")
                cur_text = route_path.read_text().strip()
                cur_obs = evaluate_route(maze, cur_text)
                log(
                    f"\n[{maze.name}] === Session {session_idx}/{maze.max_sessions} "
                    f"(route={cur_text!r}, status={cur_obs.status} at {cur_obs.pos}) ==="
                )
                push_live(
                    session_num=session_idx,
                    mem_obj=mem,
                    last_status=cur_obs.status,
                    event_kind="session",
                    event_text=f"Session {session_idx}/{maze.max_sessions} — route={cur_text!r} ({cur_obs.status} at {cur_obs.pos})",
                )
                prompt = (
                    f"Session {session_idx}/{maze.max_sessions}. Probe budget this session: {probes_left}.\n"
                    f"Current route.txt: {cur_text!r}\n"
                    f"Current position status: {cur_obs.message}\n"
                    "Explore by appending new move(s) to the current route using write_route (do NOT re-write the unchanged route). "
                    "When you reach a NEW junction, call memory(action='accept', text=..., evidence=..., alternatives=[...]). "
                    "If a route hits WALL, LOOP, or DEAD_END, call memory(action='reject', reason=..., evidence=..., tried=...). "
                    "If probe budget runs out mid-corridor while still VALID, call memory(action='suspend', text=...)."
                )
                messages = mem.messages(prompt)

                for turn_idx in range(1, max_turns_per_session + 1):
                    if provider == "ollama":
                        msg = _ollama_chat(base_url, model, messages, MAZE_TOOLS, think=think)
                    else:
                        msg = _openai_chat(
                            base_url,
                            os.getenv("OPENAI_API_KEY", ""),
                            model,
                            messages,
                            MAZE_TOOLS,
                        )
                    messages.append(msg)
                    tcalls = msg.get("tool_calls") or []
                    if not tcalls:
                        snippet = (msg.get("content") or "").strip().replace("\n", " ")[:120]
                        if snippet:
                            log(f"  [turn {turn_idx}] assistant: {snippet}")
                        break
                    for idx, tc in enumerate(tcalls):
                        fn = tc.get("function", {})
                        fname = fn.get("name", "")
                        raw_args = fn.get("arguments") or {}
                        args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                        if fname == "write_route":
                            if probes_left <= 0:
                                out = "Probe budget exhausted for this session. Wrap up with memory(action='accept'|'reject'|'suspend')."
                            else:
                                route_str = str(args.get("route") or "").strip()
                                route_path.write_text(route_str)
                                probes_left -= 1
                                total_probes += 1
                                res = evaluate_route(maze, route_str)
                                out = f"{res.message} (probes remaining: {probes_left})"
                                if probes_left == 0 and res.status != "EXIT":
                                    if res.is_valid_prefix:
                                        out += " Probe budget is 0 — call memory(action='accept', text=..., alternatives=...) now to save this verified progress, or memory(action='suspend', text=...)."
                                    else:
                                        out += " Probe budget is 0 — call memory(action='reject', reason=..., tried=...) now to record this failure and restore the last verified checkpoint."
                                if res.status == "EXIT":
                                    solved = True
                                elif not res.is_valid_prefix:
                                    if route_str in dead_ends_seen:
                                        repeated_dead_ends += 1
                                    else:
                                        dead_ends_seen.add(route_str)
                        elif fname == "read_route":
                            cur_r = route_path.read_text().strip()
                            out = f"route.txt={cur_r!r} -> {evaluate_route(maze, cur_r).message}"
                        elif fname == "memory":
                            out = call_tool(mem, "memory", args)
                            if args.get("action") == "accept" and not out.startswith("Error:"):
                                accepted_total += 1
                                if evaluate_route(maze, route_path.read_text()).is_valid_prefix:
                                    accepted_valid += 1
                                if args.get("evidence"):
                                    evidence_attached += 1
                        else:
                            out = f"Unknown tool {fname!r}"

                        log(f"  [turn {turn_idx}] {fname}({json.dumps(args)[:110]}) -> {out[:140]}")
                        ev_kind = "probe" if fname == "write_route" else str(args.get("action") or "")
                        push_live(
                            session_num=session_idx,
                            mem_obj=mem,
                            last_status=res.status if fname == "write_route" and "res" in locals() else "",
                            event_kind=ev_kind,
                            event_text=f"[S{session_idx}·T{turn_idx}] {fname}({json.dumps(args)[:80]}) -> {out[:110]}",
                        )
                        tool_msg = {"role": "tool", "content": out}
                        if tc.get("id"):
                            tool_msg["tool_call_id"] = tc["id"]
                        messages.append(tool_msg)
                    if solved:
                        break

                # End-of-session safety invariant: never lose valid unfinished work and never leave an invalid state dirty
                if not solved and mem.dirty_files():
                    end_r = route_path.read_text().strip()
                    v_ok, v_msg = maze_verifier(ws)
                    if v_ok:
                        mem.suspend(
                            f"Session {session_idx} ended with valid unfinished route {end_r!r}: {v_msg}",
                            restore_checkpoint=False,
                        )
                        log(f"  [session-end] auto-suspended valid unfinished route {end_r!r}")
                        push_live(
                            session_num=session_idx,
                            mem_obj=mem,
                            last_status=evaluate_route(maze, end_r).status,
                            event_kind="suspend",
                            event_text=f"[S{session_idx}·end] auto-suspended valid WIP ({end_r})",
                        )
                    else:
                        mem.reject(
                            f"Session {session_idx} ended on invalid route {end_r!r}: {v_msg}",
                            evidence=v_msg,
                        )
                        log(f"  [session-end] auto-rejected invalid route {end_r!r} -> restored verified checkpoint")
                        push_live(
                            session_num=session_idx,
                            mem_obj=mem,
                            last_status="REJECTED",
                            event_kind="reject",
                            event_text=f"[S{session_idx}·end] auto-rejected invalid state ({end_r}) -> restored checkpoint",
                        )
            if solved:
                log(f"[{maze.name}] SOLVED in session {session_idx} ({total_probes} probes, {repeated_dead_ends} repeated dead ends)!")
                with Memory(ws) as final_mem:
                    push_live(
                        session_num=session_idx,
                        mem_obj=final_mem,
                        last_status="EXIT",
                        event_kind="accept",
                        event_text=f"EXIT REACHED in Session {session_idx} ({total_probes} probes)!",
                        done=True,
                    )
                break
        else:
            with Memory(ws) as final_mem:
                push_live(
                    session_num=sessions_used,
                    mem_obj=final_mem,
                    done=True,
                )

        if dashboard is not None:
            import time
            time.sleep(1.5)
            dashboard.close()

        return {
            "maze": maze.name,
            "mode": f"{provider}:{model}(think={think})",
            "solved": solved,
            "sessions": sessions_used,
            "probes": total_probes,
            "repeated_dead_ends": repeated_dead_ends,
            "checkpoint_precision": (
                round(accepted_valid / accepted_total, 3) if accepted_total else 1.0
            ),
            "evidence_rate": (
                round(evidence_attached / accepted_total, 3) if accepted_total else 0.0
            ),
        }


def summarize_suite(rows: list[dict]) -> dict:
    by_mode: dict[str, list[dict]] = {}
    for r in rows:
        by_mode.setdefault(r["mode"], []).append(r)
    summary: dict[str, dict] = {}
    for mode, items in by_mode.items():
        solved_cnt = sum(1 for x in items if x["solved"])
        summary[mode] = {
            "mazes_solved": f"{solved_cnt}/{len(items)}",
            "solve_rate": round(solved_cnt / len(items), 3),
            "mean_sessions": round(sum(x["sessions"] for x in items) / len(items), 2),
            "mean_probes": round(sum(x["probes"] for x in items) / len(items), 2),
            "total_repeated_dead_ends": sum(x["repeated_dead_ends"] for x in items),
            "mean_checkpoint_precision": round(
                sum(x["checkpoint_precision"] for x in items) / len(items), 3
            ),
            "mean_evidence_rate": round(
                sum(x["evidence_rate"] for x in items) / len(items), 3
            ),
        }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-maze benchmark for agent-memory")
    parser.add_argument("--smoke", action="store_true", help="Run deterministic 3-mode comparison across all 5 mazes")
    parser.add_argument("--provider", choices=("ollama", "openai"), default="ollama")
    parser.add_argument("--model", default="bonsai")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--no-think", action="store_true", help="Disable model thinking (think=False on Ollama)")
    parser.add_argument("--maze", default=None, help="Optional single maze name")
    parser.add_argument("--quiet", action="store_true", help="Disable live session/tool-call streaming to stderr")
    parser.add_argument("--live-ui", action="store_true", help="Start the live commit-graph web UI for each maze run")
    parser.add_argument("--port", type=int, default=None, help="Port for --live-ui (default: 8765 or next free port)")
    args = parser.parse_args(argv)

    selected = [MAZE_BY_NAME[args.maze]] if args.maze else list(MAZES)
    for m in selected:
        assert m.shortest_solution(), f"Maze {m.name} must be solvable"

    rows: list[dict] = []
    if args.smoke:
        for mode in ("no_memory", "legacy_branch", "transactional"):
            for m in selected:
                rows.append(run_deterministic_policy(m, mode))
        report = {"summary": summarize_suite(rows), "runs": rows}
        print(json.dumps(report, indent=2))
        tx_summary = report["summary"]["transactional"]
        if tx_summary["solve_rate"] < 1.0 or tx_summary["total_repeated_dead_ends"] > 0:
            return 1
        return 0

    default_url = (
        "http://127.0.0.1:11434" if args.provider == "ollama" else "http://127.0.0.1:8000/v1"
    )
    url = args.base_url or default_url
    for m in selected:
        rows.append(
            run_live_llm_maze(
                m,
                provider=args.provider,
                model=args.model,
                base_url=url,
                think=not args.no_think,
                verbose=not args.quiet,
                live_ui=args.live_ui,
                port=args.port,
            )
        )
    print(json.dumps({"summary": summarize_suite(rows), "runs": rows}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
