"""Clean read/inspect view API over ``Memory`` for live UIs, TUIs, and extensions.

Separates graph/epoch/prompt projection (`MemoryView`) from transport (`live.py`):
- ``MemoryView(memory).snapshot()``  — precomputed goals, multi-lane commit graph, drift, & prompt packets
- ``MemoryView(memory).prompt_at(id)`` — exact ``# MEMORY STATE`` packet as of any commit
- ``MemoryView.watch(root)``         — generator yielding snapshots whenever ``.agent_memory/`` changes
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from agent_memory.core import (
    HIDDEN_DIR,
    INSPECT_FILE,
    Memory,
    MemoryItem,
    active_goal,
    active_guardrails,
)
from agent_memory.identity import resolve_agent
from agent_memory.prompt import render_experiment_packet, render_packet
from agent_memory.tools import call_tool


def _fmt_time(dt: datetime, *, short: bool = False) -> str:
    local_dt = dt.astimezone()
    if short:
        return local_dt.strftime("%H:%M")
    return f"{local_dt.strftime('%b')} {local_dt.day} · {local_dt.strftime('%H:%M')}"


def _first_line(text: str, limit: int | None = None) -> str:
    line = (text or "").strip().split("\n", 1)[0].strip()
    if limit is not None and len(line) > limit:
        return line[: limit - 1].rstrip() + "…"
    return line or "(empty note)"


def _goal_lines(text: str) -> list[str]:
    lines = [ln.strip() for ln in (text or "").strip().splitlines() if ln.strip()]
    return lines or ["Working notebook"]


def _is_hidden_transcript(payload: dict) -> bool:
    if payload.get("goal") is True or payload.get("role") == "goal":
        return False
    if payload.get("guardrail") is True or payload.get("role") == "guardrail":
        return False
    if payload.get("handoff") is True or payload.get("role") == "handoff":
        return False
    return bool(payload.get("auto") or payload.get("user"))


class MemoryView:
    """Clean, transport-agnostic view API over a ``Memory`` store."""

    def __init__(self, memory: Memory) -> None:
        self.memory = memory

    def _dag(self) -> tuple[dict[str, dict], dict[str, list[str]], set[str]]:
        conn = self.memory._catalog.connection
        raw_rows = conn.execute(
            "SELECT id, message, payload, committed_us, sequence, kind, target_id, "
            "is_transcript, is_goal, is_guardrail FROM memories ORDER BY sequence ASC"
        ).fetchall()
        rows: dict[str, dict] = {}
        deleted_ids: set[str] = set()
        for r in raw_rows:
            d = dict(r)
            d["payload_dict"] = json.loads(d["payload"] or "{}")
            d["dt"] = datetime.fromtimestamp(d["committed_us"] / 1_000_000, tz=timezone.utc)
            rows[d["id"]] = d
            if d["kind"] in ("delete", "supersede") and d["target_id"]:
                deleted_ids.add(d["target_id"])

        parents: dict[str, list[str]] = {}
        for pr in conn.execute(
            "SELECT child_id, parent_id FROM parents ORDER BY child_id, position ASC"
        ).fetchall():
            parents.setdefault(pr["child_id"], []).append(pr["parent_id"])

        return rows, parents, deleted_ids

    @staticmethod
    def _first_parent_chain(tip: str | None, parents: dict[str, list[str]]) -> list[str]:
        chain: list[str] = []
        seen: set[str] = set()
        cur = tip
        while cur and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            ps = parents.get(cur) or []
            cur = ps[0] if ps else None
        chain.reverse()
        return chain

    def _render_packet_for_chain(
        self,
        chain: list[str],
        rows: dict[str, dict],
        deleted_ids: set[str],
        branches: list[dict],
    ) -> str:
        covered: set[str] = set()
        for cid in chain:
            r = rows.get(cid)
            if r and cid not in deleted_ids and r["kind"] == "put":
                covered.update(r["payload_dict"].get("covers") or [])

        state_items = [
            MemoryItem(
                id=rows[cid]["id"],
                message=rows[cid]["message"],
                payload=rows[cid]["payload_dict"],
                datetime=rows[cid]["dt"],
            )
            for cid in chain
            if cid in rows
            and cid not in deleted_ids
            and rows[cid]["kind"] == "put"
            and (cid not in covered or rows[cid]["is_goal"] or rows[cid]["is_guardrail"])
        ]
        checkpoints = [it for it in state_items if it.payload.get("checkpoint")]
        if checkpoints:
            cp = checkpoints[-1]
            max_seq = max((rows[cid]["sequence"] for cid in chain if cid in rows), default=0)
            home = self.memory._home_branch()
            rej = [
                r
                for r in self.memory._catalog.rejected_for_checkpoint(cp.id)
                if r["sequence"] <= max_seq
            ]
            susp = [
                s
                for s in self.memory._catalog.suspended_for_checkpoint(cp.id)
                if s["sequence"] <= max_seq
            ]
            front = self.memory._catalog.frontier_for_checkpoint(cp.id, home)
            body = render_experiment_packet(
                goal=active_goal(state_items),
                guardrails=active_guardrails(state_items),
                checkpoint=cp,
                checkpoint_evidence=cp.payload.get("evidence"),
                checkpoint_is_baseline=bool(cp.payload.get("baseline")),
                has_ancestor_checkpoint=len(checkpoints) >= 2,
                rejected=rej,
                suspended=susp,
                frontier=front,
                max_chars=1200,
            )
        else:
            body = render_packet(state_items, [], branches, None, max_chars=1200)
        return f"# MEMORY STATE\n{body}" if body.strip() else "# MEMORY STATE\n(empty at this commit)"

    def prompt_at(self, commit_id: str) -> dict:
        """Reconstruct ``# MEMORY STATE`` packet as of ``commit_id``."""
        with self.memory._read_operation():
            target = self.memory._resolve(commit_id)
            rows, parents, deleted_ids = self._dag()
            if target not in rows:
                raise ValueError(f"Unknown commit {commit_id}")
            chain = self._first_parent_chain(target, parents)
            packet = self._render_packet_for_chain(
                chain, rows, deleted_ids, self.memory.branches()
            )
            return {
                "id": target,
                "shortId": target[:8],
                "time": _fmt_time(rows[target]["dt"]),
                "chars": len(packet),
                "packet": packet,
            }

    def snapshot(self) -> dict:
        """Return a complete, precomputed UI state snapshot."""
        with self.memory._read_operation():
            home_branch = self.memory._home_branch()
            refs = self.memory._refs()
            inspecting = self.memory.inspecting()
            branches_meta = self.memory.branches()
            rows, parents, deleted_ids = self._dag()

            main_chain = self._first_parent_chain(refs.get(home_branch), parents)
            main_set = set(main_chain)

            try:
                stale_map = self.memory._stale_files(self.memory.state())
            except Exception:
                stale_map = {}

            visible_ids = [
                cid for cid, r in rows.items()
                if cid not in deleted_ids and r["kind"] == "put"
            ]
            try:
                files_map = self.memory._committed_files_many(visible_ids)
            except Exception:
                files_map = {}

            def fmt_files(cid: str, payload: dict) -> str:
                merged = list(
                    dict.fromkeys([*(payload.get("files") or []), *sorted(files_map.get(cid) or [])])
                )
                if not merged:
                    return "—"
                return ", ".join(merged[:4]) + (f" (+{len(merged) - 4} more)" if len(merged) > 4 else "")

            def make_child(ch_row: dict) -> dict:
                cid = ch_row["id"]
                chain = self._first_parent_chain(cid, parents)
                return {
                    "id": cid,
                    "title": _first_line(ch_row["message"]),
                    "body": ch_row["message"],
                    "agent": resolve_agent(None, ch_row["payload_dict"]),
                    "time": _fmt_time(ch_row["dt"], short=True),
                    "fullTime": _fmt_time(ch_row["dt"]),
                    "files": fmt_files(cid, ch_row["payload_dict"]),
                    "prompt": self._render_packet_for_chain(chain, rows, deleted_ids, branches_meta),
                }

            covered_on_main: set[str] = {
                ch_id
                for cid in main_chain
                if cid in rows and cid not in deleted_ids and rows[cid]["kind"] == "put"
                for ch_id in (rows[cid]["payload_dict"].get("covers") or [])
                if ch_id in rows
            }

            # Abandoned / dead-end branches keyed by their fork commit on main
            dead_ends_by_fork: dict[str, list[dict]] = {}
            for ref_name, ref_tip in sorted(refs.items()):
                if ref_name == home_branch or ref_tip in main_set:
                    continue
                b_chain = self._first_parent_chain(ref_tip, parents)
                fork_id = None
                abandoned_ids: list[str] = []
                for bid in b_chain:
                    if bid in main_set:
                        fork_id = bid
                    else:
                        abandoned_ids.append(bid)
                ab_visible = [
                    rows[bid]
                    for bid in abandoned_ids
                    if bid in rows
                    and bid not in deleted_ids
                    and rows[bid]["kind"] == "put"
                    and not _is_hidden_transcript(rows[bid]["payload_dict"])
                ]
                if not ab_visible:
                    continue

                tip_row = ab_visible[-1]
                resolved_fork = fork_id
                if resolved_fork in covered_on_main:
                    for m_id in main_chain:
                        mr = rows.get(m_id)
                        if mr and resolved_fork in (mr["payload_dict"].get("covers") or []):
                            resolved_fork = m_id
                            break

                tip_payload = tip_row["payload_dict"]
                is_susp = tip_payload.get("outcome") == "suspended" or ref_name.startswith("suspended/")
                raw_title = _first_line(tip_row["message"])
                tip_title = f"[Suspended] {raw_title}" if is_susp else raw_title
                dead_ends_by_fork.setdefault(resolved_fork or "", []).append(
                    {
                        "id": tip_row["id"],
                        "type": "deadend",
                        "branch": ref_name,
                        "branchFrom": resolved_fork,
                        "title": tip_title,
                        "body": tip_row["message"],
                        "agent": resolve_agent(None, tip_row["payload_dict"]),
                        "time": _fmt_time(tip_row["dt"]),
                        "files": fmt_files(tip_row["id"], tip_row["payload_dict"]),
                        "prompt": self._render_packet_for_chain(b_chain, rows, deleted_ids, branches_meta),
                        "children": [
                            make_child(ch)
                            for ch in ab_visible[:-1]
                            if not ch["is_goal"] and not ch["is_guardrail"]
                        ],
                    }
                )

            # Partition main chain into Goal epochs
            epochs: list[dict] = []
            guardrails: list[str] = []
            seen_gr: set[str] = set()

            def ensure_epoch(dt: datetime | None = None) -> dict:
                if not epochs:
                    repo = Path(self.memory._path).resolve().name or "Notebook"
                    epochs.append(
                        {
                            "id": "goal-default",
                            "title": f"{repo} notebook",
                            "goalLines": [f"Active memory notebook for {repo}"],
                            "time": _fmt_time(dt or datetime.now(timezone.utc)),
                            "guardrails": list(guardrails),
                            "commits": [],
                        }
                    )
                return epochs[-1]

            prefix_chain: list[str] = []
            for cid in main_chain:
                prefix_chain.append(cid)
                r = rows.get(cid)
                if not r or cid in deleted_ids or r["kind"] != "put":
                    continue
                payload = r["payload_dict"]

                if r["is_goal"]:
                    lines = _goal_lines(r["message"])
                    epochs.append(
                        {
                            "id": cid,
                            "title": _first_line(lines[0], 84),
                            "goalLines": lines,
                            "time": _fmt_time(r["dt"]),
                            "guardrails": list(guardrails),
                            "commits": list(dead_ends_by_fork.pop(cid, [])),
                        }
                    )
                    continue

                if r["is_guardrail"]:
                    norm = " ".join(r["message"].split()).casefold()
                    if norm and norm not in seen_gr:
                        seen_gr.add(norm)
                        guardrails.append(r["message"].strip())
                    ep = ensure_epoch(r["dt"])
                    ep["guardrails"] = list(guardrails)
                    ep["commits"].extend(dead_ends_by_fork.pop(cid, []))
                    continue

                if cid in covered_on_main or _is_hidden_transcript(payload):
                    continue

                ep = ensure_epoch(r["dt"])
                covers = [
                    rows[ch_id]
                    for ch_id in (payload.get("covers") or [])
                    if ch_id in rows
                    and ch_id not in deleted_ids
                    and rows[ch_id]["kind"] == "put"
                    and not rows[ch_id]["is_goal"]
                    and not rows[ch_id]["is_guardrail"]
                    and not _is_hidden_transcript(rows[ch_id]["payload_dict"])
                ]
                drifted = [
                    Path(p).name
                    for p in (stale_map.get(cid) or [])
                    if Path(p).name != ".DS_Store"
                ]
                ep["commits"].append(
                    {
                        "id": cid,
                        "type": "summary" if covers else "commit",
                        "title": _first_line(r["message"]),
                        "body": r["message"],
                        "agent": resolve_agent(None, payload),
                        "time": _fmt_time(r["dt"]),
                        "files": fmt_files(cid, payload),
                        "drift": drifted[0] if drifted else None,
                        "prompt": self._render_packet_for_chain(list(prefix_chain), rows, deleted_ids, branches_meta),
                        "children": [make_child(ch) for ch in covers],
                    }
                )
                ep["commits"].extend(dead_ends_by_fork.pop(cid, []))

            if dead_ends_by_fork:
                ep = ensure_epoch()
                for rem in dead_ends_by_fork.values():
                    ep["commits"].extend(rem)

            total_goals = len(epochs)
            for idx, ep in enumerate(epochs):
                ep["status"] = "working" if idx == total_goals - 1 else "done"
            epochs.reverse()

            return {
                "project": Path(self.memory._path).resolve().name,
                "root": str(Path(self.memory._path).resolve()),
                "branch": home_branch,
                "totalCommits": len(visible_ids),
                "totalGoals": total_goals,
                "inspecting": inspecting,
                "goals": epochs,
            }

    def inspect(self, commit_id: str) -> tuple[bool, str, dict | None]:
        """Checkout snapshot ``commit_id``; returns ``(ok, message, updated_snapshot)``."""
        msg = call_tool(self.memory, "memory", {"action": "inspect", "id": commit_id})
        if msg.startswith("Error:"):
            return False, msg[6:].strip(), None
        return True, msg, self.snapshot()

    def inspect_done(self) -> tuple[bool, str, dict | None]:
        """Exit inspect mode; returns ``(ok, message, updated_snapshot)``."""
        msg = call_tool(self.memory, "memory", {"action": "inspect_done"})
        if msg.startswith("Error:"):
            return False, msg[6:].strip(), None
        return True, msg, self.snapshot()

    @staticmethod
    def fingerprint(root: str | Path) -> tuple:
        """Fast <0.2ms stat fingerprint of ``.agent_memory/`` for reactive watchers."""
        git_dir = Path(root) / HIDDEN_DIR
        parts: list = []
        for name in ("catalog.sqlite3", "catalog.sqlite3-wal", "HEAD", INSPECT_FILE):
            try:
                st = (git_dir / name).stat()
                parts.append((name, st.st_mtime_ns, st.st_size))
            except OSError:
                parts.append((name, 0, 0))
        refs_dir = git_dir / "refs" / "heads"
        if refs_dir.is_dir():
            for ref in sorted(refs_dir.rglob("*")):
                if ref.is_file():
                    try:
                        parts.append((str(ref.relative_to(refs_dir)), ref.stat().st_mtime_ns))
                    except OSError:
                        pass
        return tuple(parts)

    @classmethod
    def watch(cls, root: str | Path, *, interval: float = 0.35) -> Iterator[dict | None]:
        """Yield a fresh ``snapshot()`` dict whenever ``.agent_memory/`` changes, else ``None``."""
        resolved = Path(root).resolve()
        last_fp = None
        while True:
            fp = cls.fingerprint(resolved)
            if fp != last_fp:
                last_fp = fp
                with Memory(resolved) as mem:
                    yield cls(mem).snapshot()
            else:
                yield None
            time.sleep(interval)
