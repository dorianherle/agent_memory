from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import local
from typing import Iterator

from agent_memory.catalog import Catalog
from agent_memory.git_ops import (
    ARCHIVE_PREFIX,
    FIELD_SEPARATOR,
    HIDDEN_DIR,
    OPERATION_KEY,
    PAYLOAD_PREFIX,
    FileHistory,
    ensure_exclude,
    head_file_history,
    parse_record,
    read_branch_name,
    read_commit_files,
    read_head_refs,
    read_records,
    stale_files,
    worktree_status,
)
from agent_memory.providers.base import EmbeddingProvider

MARKER = "AGENT_MEMORY"
LOCK_FILE = "AGENT_LOCK"
INSPECT_FILE = "INSPECTING"
GOAL_KEY = "goal"
GUARDRAIL_KEY = "guardrail"
HANDOFF_KEY = "handoff"
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")

_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("grill_me", re.compile(r"^/agent_memory_grill_me(?:\s+(.*))?$", re.I | re.S)),
    ("goal", re.compile(r"^(?:/agent_memory_goal\s+|goal\s*:\s*)(.+)$", re.I | re.S)),
    (
        "guardrail",
        re.compile(
            r"^(?:/agent_memory_guardrail\s+|(?:guardrail|guideline|constraint)\s*:\s*)(.+)$",
            re.I | re.S,
        ),
    ),
    ("handoff", re.compile(r"^(?:/agent_memory_save(?:\s+(.*))?|handoff\s*:\s*(.+))$", re.I | re.S)),
)


def parse_command(text: str) -> tuple[str | None, str]:
    """Parse an explicit memory command or prefix. Ordinary prompts return (None, text)."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None, ""
    for kind, pattern in _COMMAND_PATTERNS:
        match = pattern.match(cleaned)
        if match:
            groups = [g for g in match.groups() if g is not None]
            body = groups[0].strip() if groups else ""
            return kind, body
    return None, cleaned


def is_goal(item: MemoryItem) -> bool:
    return item.payload.get(GOAL_KEY) is True or item.payload.get("role") == "goal"


def is_guardrail(item: MemoryItem) -> bool:
    return item.payload.get(GUARDRAIL_KEY) is True or item.payload.get("role") == "guardrail"


def _norm_key(text: str) -> str:
    return " ".join((text or "").split()).casefold()


@dataclass
class MemoryItem:
    id: str
    message: str
    payload: dict
    datetime: datetime
    score: float | None = None


def split_state(items: list[MemoryItem]) -> tuple[list[MemoryItem], list[MemoryItem]]:
    """Split a state into history (up to the last summary) and recent steps."""
    last_summary = -1
    for index, item in enumerate(items):
        if "covers" in item.payload:
            last_summary = index
    return items[: last_summary + 1], items[last_summary + 1 :]


def active_goal(items: list[MemoryItem]) -> MemoryItem | None:
    """Latest explicit goal on this branch."""
    for item in reversed(items):
        if is_goal(item):
            return item
    return None


def active_guardrails(items: list[MemoryItem]) -> list[MemoryItem]:
    """Active guardrails on this branch, newest first, deduplicated by text."""
    seen: set[str] = set()
    result: list[MemoryItem] = []
    for item in reversed(items):
        if not is_guardrail(item):
            continue
        key = _norm_key(item.message)
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


class Memory:
    def __init__(
        self,
        path: str | Path,
        provider: EmbeddingProvider | None = None,
    ) -> None:
        self._path = Path(path).resolve()
        self._git_dir = self._path / HIDDEN_DIR
        self._provider = provider
        self._search = None
        self._catalog = None
        self._read_view: ContextVar = ContextVar("notebook_refs", default=None)
        self._lock_state = local()
        self._last_tool_result = "Nothing yet."
        self._commit_files_cache: dict[str, set[str]] = {}
        self._head_history_cache: FileHistory | None = None
        self._init()

    def close(self) -> None:
        if self._catalog is not None:
            self._catalog.close()

    def __enter__(self) -> Memory:
        return self
    
    def __exit__(self, *args) -> None:
        self.close()

    def _run(
        self,
        *args: str,
        check: bool = True,
        input_data: bytes | None = None,
        strip: bool = True,
    ) -> str:
        command = [
            "git",
            f"--git-dir={self._git_dir}",
            f"--work-tree={self._path}",
            *args,
        ]
        result = subprocess.run(
            command,
            cwd=self._path,
            capture_output=True,
            input=input_data,
        )
        stdout = result.stdout.decode("utf-8")
        stderr = result.stderr.decode("utf-8")
        if check and result.returncode:
            detail = (stderr or stdout).strip()
            raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
        return stdout.strip() if strip else stdout

    def _init(self) -> None:
        self._path.mkdir(parents=True, exist_ok=True)
        if not (self._git_dir / MARKER).exists():
            self._run("init", "-b", "main")
            (self._git_dir / MARKER).write_text("")
            self._run("config", "user.email", "agent@localhost")
            self._run("config", "user.name", "Agent Memory")
            self._run("config", "gc.auto", "256")

        exclude = self._git_dir / "info" / "exclude"
        first_exclude = not exclude.exists()
        exclude.parent.mkdir(parents=True, exist_ok=True)
        ensure_exclude(exclude, self._path, scan_nested=first_exclude)
        self._catalog = Catalog(self._git_dir)
        self._sync_catalog()

    @contextmanager
    def _lock(self) -> Iterator[None]:
        if getattr(self._lock_state, "held", False):
            yield
            return
        with open(self._git_dir / LOCK_FILE, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self._lock_state.held = True
            try:
                yield
            finally:
                self._lock_state.held = False

    def _branch_name(self) -> str:
        return read_branch_name(self._git_dir, self._run)

    def _home_branch(self) -> str:
        view = self._read_view.get()
        if view is not None:
            return view[0]
        marker = self.inspecting()
        if marker is not None:
            return marker["branch"]
        return self._branch_name()

    def _refs(self) -> dict[str, str]:
        view = self._read_view.get()
        if view is not None:
            return view[1]
        return self._read_refs()[1]

    def _read_refs(self) -> tuple[str, dict[str, str]]:
        return read_head_refs(self._git_dir, self._run)

    def _current_head(self) -> str:
        view = self._read_view.get()
        if view is not None:
            branch, refs = view
            if branch:
                return refs.get(branch, "")
        current, refs = self._read_refs()
        if current:
            return refs.get(current, "")
        try:
            raw = (self._git_dir / "HEAD").read_text(encoding="utf-8").strip()
            if _HEX40_RE.match(raw):
                return raw
        except OSError:
            pass
        return self._run("rev-parse", "--verify", "HEAD", check=False)

    @contextmanager
    def _read_operation(self):
        """Reuse branch metadata inside one synchronous read; file checks stay live."""
        if self._read_view.get() is not None:
            yield
            return
        current, refs = self._read_refs()
        marker = self.inspecting()
        branch = marker["branch"] if marker else current or self._branch_name()
        self._sync_catalog(refs)
        token = self._read_view.set((branch, refs))
        try:
            yield
        finally:
            self._read_view.reset(token)

    def _resolve_maybe(self, item_id: str) -> str | None:
        if not item_id:
            return None
        fast = self._catalog.resolve_prefix(item_id)
        if fast is not None:
            return fast
        resolved = self._run(
            "rev-parse",
            "--verify",
            f"{item_id}^{{commit}}",
            check=False,
        )
        return resolved or None

    def _resolve(self, item_id: str) -> str:
        resolved = self._resolve_maybe(item_id)
        if not resolved:
            raise ValueError(f"unknown memory id {item_id!r}")
        return resolved

    def _parse_record(self, raw: str) -> dict:
        return parse_record(raw)

    def _sync_catalog(self, refs: dict[str, str] | None = None) -> None:
        if self._read_view.get() is not None:
            return
        if refs is None:
            refs = self._refs()
        known = self._catalog.known_refs()
        if refs == known:
            return
        changed_tips = [
            tip for name, tip in refs.items()
            if known.get(name) != tip
        ]
        old_tips = list(known.values())
        records = read_records(self._run, changed_tips, old_tips)
        touched = (
            read_commit_files(self._run, changed_tips, old_tips)
            if records
            else None
        )
        self._catalog.add_memories(records, touched)
        self._catalog.update_refs(refs)
        if touched:
            for cid, paths in touched.items():
                self._commit_files_cache[cid] = set(paths)

    def _row_item(self, row, score: float | None = None) -> MemoryItem:
        return MemoryItem(
            id=row["id"],
            message=row["message"],
            payload=json.loads(row["payload"]),
            datetime=datetime.fromtimestamp(row["committed_us"] / 1_000_000).astimezone(),
            score=score,
        )

    def _item(self, item_id: str) -> MemoryItem:
        self._sync_catalog()
        full_id = self._resolve(item_id)
        row = self._catalog.get(full_id)
        if row is None:
            raise ValueError(f"unknown memory id {item_id!r}")
        return self._row_item(row)

    def _searcher(self):
        if self._search is None:
            from agent_memory.search import Search

            self._search = Search(self._catalog, self._git_dir, self._provider)
        return self._search

    def _queue_embedding(self, item_id: str) -> None:
        if self._provider is None and not os.getenv("AGENT_MEMORY_PROVIDER"):
            return
        row = self._catalog.get(item_id)
        if row and row["kind"] != "delete":
            try:
                self._searcher().queue_document(
                    row["content_hash"],
                    row["document"],
                )
            except Exception:
                pass

    def save(
        self,
        message: str,
        payload: dict | None = None,
        allow_empty: bool = True,
        summary: bool = False,
        _operation: dict | None = None,
        agent: str | None = None,
        _snapshot: bool = True,
    ) -> str:
        from agent_memory.identity import DEFAULT_AGENT, ensure_agent_payload

        payload = dict(payload or {})
        if OPERATION_KEY in payload:
            raise ValueError(f"{OPERATION_KEY!r} is reserved")
        role = payload.pop("role", None)
        if role == "goal":
            payload[GOAL_KEY] = True
        elif role == "guardrail":
            payload[GUARDRAIL_KEY] = True
        elif role == "handoff":
            payload[HANDOFF_KEY] = True
        elif role not in (None, "note"):
            raise ValueError(f"unknown role {role!r}; expected note, handoff, goal, or guardrail")

        if (is_goal_payload := payload.get(GOAL_KEY) is True) or payload.get(GUARDRAIL_KEY) is True:
            if not (message or "").strip():
                kind_label = "goal" if is_goal_payload else "guardrail"
                raise ValueError(f"{kind_label} text is required")

        stored_payload = ensure_agent_payload(
            payload, agent=agent, default=DEFAULT_AGENT
        )
        if summary:
            allow_empty = True
            state = self.state()
            goal = active_goal(state)
            pinned_goal_id = goal.id if goal else None
            recent = [
                item
                for item in state
                if "covers" not in item.payload
                and item.id != pinned_goal_id
                and not is_guardrail(item)
            ]
            if recent:
                stored_payload["covers"] = [item.id for item in recent]
        operation = dict(_operation or {})
        operation["message_format"] = "json-v1"
        stored_payload[OPERATION_KEY] = operation
        stored_message = json.dumps(message, ensure_ascii=True)
        body = f"{stored_message}\n\n{PAYLOAD_PREFIX}{json.dumps(stored_payload)}"
        with self._lock():
            if self.inspecting() is not None:
                raise RuntimeError("cannot save while inspecting; call inspect_done first")
            if _snapshot:
                ensure_exclude(self._git_dir / "info" / "exclude", self._path, scan_nested=True)
                self._run("add", "-A")
            arguments = ["commit", "--cleanup=verbatim"]
            if allow_empty:
                arguments.append("--allow-empty")
            self._run(*arguments, "-m", body)
            current, refs = self._read_refs()
            item_id = (
                refs.get(current, "")
                if current
                else self._current_head()
            ) or self._run("rev-parse", "HEAD")
            self._sync_catalog(refs)
        self._queue_embedding(item_id)
        return item_id

    def set_goal(self, text: str, *, agent: str | None = None) -> str:
        """Save or replace the active goal on this branch."""
        from agent_memory.identity import USER_AGENT

        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("goal text is required")
        with self._lock():
            current = active_goal(self.state())
            if current and _norm_key(current.message) == _norm_key(cleaned):
                return current.id
            return self.save(cleaned, {GOAL_KEY: True, "user": True}, agent=agent or USER_AGENT)

    def add_guardrail(self, text: str, *, agent: str | None = None) -> str:
        """Save a pinned guardrail on this branch (deduplicated by text)."""
        from agent_memory.identity import USER_AGENT

        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("guardrail text is required")
        with self._lock():
            for existing in active_guardrails(self.state()):
                if _norm_key(existing.message) == _norm_key(cleaned):
                    return existing.id
            return self.save(cleaned, {GUARDRAIL_KEY: True, "user": True}, agent=agent or USER_AGENT)

    def capture_prompt(self, text: str, *, agent: str | None = None) -> str | None:
        """Handle explicit /agent_memory_* or Goal:/Guardrail:/Handoff: prompts; ignore ordinary chat."""
        from agent_memory.identity import USER_AGENT

        kind, body = parse_command(text)
        if not kind and not body:
            return None
        with self._lock():
            if self.inspecting() is not None:
                return None
            if kind != "grill_me" and body:
                self._remember_query(body)
            if kind == "goal" and body:
                return self.set_goal(body, agent=agent or USER_AGENT)
            if kind == "guardrail" and body:
                return self.add_guardrail(body, agent=agent or USER_AGENT)
            if kind == "handoff" and body:
                return self.save(body, {HANDOFF_KEY: True, "user": True}, agent=agent or USER_AGENT)
            return None

    ensure_goal = capture_prompt

    def _remember_query(self, text: str) -> None:
        cleaned = (text or "").strip()
        if cleaned:
            try:
                (self._git_dir / "LAST_QUERY").write_text(cleaned, encoding="utf-8")
            except OSError:
                pass

    def _active_query(self, items: list[MemoryItem] | None = None) -> str:
        path = self._git_dir / "LAST_QUERY"
        if path.exists():
            try:
                stored = path.read_text(encoding="utf-8").strip()
                if stored:
                    return stored
            except OSError:
                pass
        if items:
            goal = active_goal(items)
            if goal and goal.message:
                return goal.message
        return ""

    def dirty_files(self) -> list[str]:
        """Working-tree files changed or added since the latest memory commit."""
        if self.inspecting() is not None:
            return []
        head = self._current_head()
        if not head:
            return []
        return worktree_status(self._run, head)[0]

    def find(
        self,
        query: str | None = None,
        *,
        ids: str | list[str] | None = None,
        text: str | None = None,
        payload: dict | None = None,
        k: int = 10,
        since: datetime | None = None,
        until: datetime | None = None,
        branch: str | None = "current",
        max_tokens: int | None = None,
        hybrid: bool = True,
        dedupe: bool = True,
        recency_weight: float = 0.05,
        include_historical: bool = False,
        _exclude_transcript: bool = False,
        _keep_directives: bool = False,
        _exclude_covered: bool = False,
        _exclude_ids: set[str] | list[str] | None = None,
    ) -> list[MemoryItem]:
        if k < 1:
            raise ValueError("k must be at least 1")
        with self._read_operation():
            branch_name = self._home_branch() if branch == "current" else branch
            wanted = None
            if ids is not None:
                wanted = [ids] if isinstance(ids, str) else ids
                wanted = [
                    self._resolve_maybe(item) or item
                    for item in wanted
                ]
                if branch == "current" and branch_name and wanted:
                    reachable = self._catalog.select(
                        branch=branch_name,
                        ids=wanted,
                        include_historical=True,
                    )
                    if len(reachable) < len(set(wanted)):
                        branch_name = None

            use_semantic = query is not None and (
                self._provider is not None
                or bool(os.getenv("AGENT_MEMORY_PROVIDER"))
            )
            if use_semantic:
                try:
                    ranked = self._searcher().find(
                        query=query,
                        branch=branch_name,
                        ids=wanted,
                        text=text,
                        payload=payload,
                        since=since,
                        until=until,
                        k=k,
                        hybrid=hybrid,
                        dedupe=dedupe,
                        recency_weight=recency_weight,
                        include_historical=include_historical,
                        exclude_transcript=_exclude_transcript,
                        keep_directives=_keep_directives,
                        exclude_covered=_exclude_covered,
                        exclude_ids=_exclude_ids,
                    )
                    items = [self._row_item(row, score) for row, score in ranked]
                except Exception:
                    use_semantic = False
            if not use_semantic:
                if query is not None:
                    items = self._fts_items(
                        query,
                        branch=branch_name,
                        ids=wanted,
                        text=text,
                        payload=payload,
                        since=since,
                        until=until,
                        include_historical=include_historical,
                        exclude_transcript=_exclude_transcript,
                        keep_directives=_keep_directives,
                        exclude_covered=_exclude_covered,
                        exclude_ids=_exclude_ids,
                        k=k,
                    )
                else:
                    rows = self._catalog.select(
                        branch=branch_name,
                        ids=wanted,
                        text=text,
                        payload=payload,
                        since=since,
                        until=until,
                        include_historical=include_historical,
                        exclude_transcript=_exclude_transcript,
                        keep_directives=_keep_directives,
                        exclude_covered=_exclude_covered,
                        exclude_ids=_exclude_ids,
                        limit=k,
                    )
                    items = [self._row_item(row) for row in rows]
                if dedupe:
                    seen = set()
                    items = [
                        item for item in items
                        if not (item.message in seen or seen.add(item.message))
                    ]

            if max_tokens is not None:
                selected = []
                used = 0
                for item in items:
                    tokens = max(1, (len(item.message) + 3) // 4)
                    if used + tokens > max_tokens:
                        continue
                    selected.append(item)
                    used += tokens
                items = selected
            return items

    def _fts_items(
        self,
        query: str,
        *,
        branch: str | None,
        ids: list[str] | None,
        text: str | None,
        payload: dict | None,
        since: datetime | None,
        until: datetime | None,
        include_historical: bool,
        exclude_transcript: bool = False,
        keep_directives: bool = False,
        exclude_covered: bool = False,
        exclude_ids: set[str] | list[str] | None = None,
        k: int,
    ) -> list[MemoryItem]:
        rows = self._catalog.select(
            branch=branch,
            ids=ids,
            text=text,
            payload=payload,
            since=since,
            until=until,
            include_historical=include_historical,
            exclude_transcript=exclude_transcript,
            keep_directives=keep_directives,
            exclude_covered=exclude_covered,
            exclude_ids=exclude_ids,
            fts_query=query,
            limit=max(k * 4, 16),
        )
        return [
            self._row_item(row, -float(row["fts_rank"]))
            for row in rows[:k]
        ]

    def state(self) -> list[MemoryItem]:
        with self._read_operation():
            rows = self._catalog.state(self._home_branch())
            return [self._row_item(row) for row in rows]

    def history(self) -> list[MemoryItem]:
        """Every entry on the current branch, oldest first, folded or not."""
        with self._read_operation():
            rows = self._catalog.select(branch=self._home_branch())
            return [self._row_item(row) for row in reversed(rows)]

    def graph(self) -> str:
        from agent_memory.prompt import _subject

        with self._read_operation():
            raw = self._run(
                "log", "--graph", "--branches",
                "--format=%H%x00%D", check=False
            )
            raw_lines = raw.splitlines()
            shas = [
                line.split(FIELD_SEPARATOR, 1)[0][-40:]
                for line in raw_lines
                if FIELD_SEPARATOR in line
            ]
            rows_by_id = self._catalog.get_many(shas)
            lines = []
            for line in raw_lines:
                if FIELD_SEPARATOR not in line:
                    lines.append(line)
                    continue
                left, refs = line.split(FIELD_SEPARATOR, 1)
                prefix, sha = left[:-40], left[-40:]
                row = rows_by_id.get(sha) or self._catalog.get(sha)
                text = f"{prefix}{_subject(self._row_item(row))}"
                if refs.strip():
                    text += f" ({refs.strip()})"
                lines.append(text)
            return "\n".join(lines) or "Nothing saved yet."

    def branches(self) -> list[dict]:
        with self._read_operation():
            current = self._home_branch()
            refs = sorted(self._refs().items())
            rows_by_id = self._catalog.get_many([tip for _, tip in refs])
            return [
                {
                    "name": name,
                    "item": self._row_item(rows_by_id[tip]),
                    "current": name == current,
                }
                for name, tip in refs
                if tip in rows_by_id
            ]

    def summarize(self, text: str, *, agent: str | None = None) -> str:
        """Fold recent work notes behind one summary commit."""
        return self.save(text, summary=True, agent=agent)

    def _committed_files_many(self, item_ids: list[str]) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        missing: list[str] = []
        for cid in item_ids:
            cached = self._commit_files_cache.get(cid)
            if cached is not None:
                result[cid] = cached
            else:
                missing.append(cid)
        if missing:
            from_db = self._catalog.committed_files_many(missing)
            known_rows = self._catalog.get_many(missing)
            for cid in missing:
                if cid in known_rows:
                    files = from_db.get(cid, set())
                else:
                    names = self._run(
                        "show", "--pretty=format:", "--name-only", cid, check=False
                    )
                    files = {
                        name.strip() for name in names.splitlines() if name.strip()
                    }
                self._commit_files_cache[cid] = files
                result[cid] = files
        return result

    def _committed_files(self, item_id: str) -> set[str]:
        return self._committed_files_many([item_id])[item_id]

    def _head_file_history(self, head: str) -> FileHistory:
        cached = self._head_history_cache
        if cached is not None and cached.head == head:
            return cached
        history = self._catalog.file_history(head)
        if history is None:
            history = head_file_history(
                self._run, head, self._commit_files_cache
            )
        self._head_history_cache = history
        return history

    def _stale_files(
        self,
        items: list[MemoryItem],
        *,
        status: tuple[list[str], set[str], set[str]] | None = None,
    ) -> dict[str, list[str]]:
        return stale_files(self, items, status=status)

    def _stale_ids(
        self,
        items: list[MemoryItem],
        *,
        status: tuple[list[str], set[str], set[str]] | None = None,
    ) -> set[str]:
        return set(self._stale_files(items, status=status))

    def _packet_context(
        self,
        items: list[MemoryItem],
        question: str | None = None,
    ) -> tuple[str, list[MemoryItem], list[MemoryItem]]:
        from agent_memory.prompt import _handoff

        active_q = self._active_query(items)
        query = (question or "").strip() or active_q
        related = self.related_notes(query, _state=items) if query else []
        if not related and active_q and active_q != query:
            related = self.related_notes(active_q, _state=items)
        goal = active_goal(items)
        handoff = _handoff(items)
        candidates = [entry for entry in (goal, handoff) if entry]
        candidates += active_guardrails(items) + related
        return query, related, candidates

    def related_notes(
        self,
        question: str,
        *,
        k: int | None = None,
        _state: list[MemoryItem] | None = None,
    ) -> list[MemoryItem]:
        """Work notes matching the question via FTS/hybrid search."""
        from agent_memory.prompt import RELATED_CAP, _handoff

        question = (question or "").strip()
        if not question:
            return []
        cap = RELATED_CAP if k is None else k
        with self._read_operation():
            state = self.state() if _state is None else _state
            if not state:
                return []
            goal = active_goal(state)
            handoff = _handoff(state)
            skip = {item.id for item in (goal, handoff) if item} | {
                item.id
                for item in state
                if item.payload.get(HANDOFF_KEY) or is_goal(item) or is_guardrail(item)
            }
            items = self.find(
                query=question,
                k=cap,
                branch="current",
                _exclude_transcript=True,
                _exclude_covered=True,
                _exclude_ids=skip,
            )
            return items[:cap]

    def render_packet(self, question: str | None = None, *, max_chars: int = 1200) -> str:
        """Render the bounded 4-section state packet (Goal, Guardrails, Handoff, Related)."""
        from agent_memory.prompt import render_packet

        with self._read_operation():
            items = self.state()
            inspecting = self.inspecting()
            query, related, candidates = self._packet_context(items, question)
            head = self._current_head() if (items and not inspecting) else ""
            status = (
                worktree_status(self._run, head)
                if head
                else ([], set(), set())
            )
            return render_packet(
                items,
                related,
                self.branches(),
                inspecting,
                query=query,
                stale_ids=self._stale_ids(candidates, status=status),
                dirty_files=status[0],
                max_chars=max_chars,
            )

    @property
    def tools(self) -> list[dict]:
        from agent_memory.tools import MEMORY_TOOLS

        return MEMORY_TOOLS

    def call(self, name_or_args, arguments: dict | None = None) -> str:
        from agent_memory.tools import call_tool

        if arguments is None:
            return call_tool(self, "memory", name_or_args)
        return call_tool(self, name_or_args, arguments)

    def messages(self, prompt: str) -> list[dict[str, str]]:
        """Build the system + user messages for one agent turn."""
        from agent_memory.prompt import GRILL_ME_INSTRUCTIONS, MEMORY_INSTRUCTIONS

        kind, _ = parse_command(prompt)
        self.capture_prompt(prompt)
        state_text = self.render_packet(prompt)
        parts = [prompt.strip()]
        if kind == "grill_me":
            parts.append(GRILL_ME_INSTRUCTIONS)
        if state_text:
            parts.append(f"MEMORY STATE\n{state_text}")
        if self._last_tool_result != "Nothing yet.":
            parts.append(f"LAST TOOL RESULT\n{self._last_tool_result}")
        return [
            {"role": "system", "content": MEMORY_INSTRUCTIONS},
            {"role": "user", "content": "\n\n".join(parts)},
        ]

    def delete(self, item_id: str) -> str:
        target = self._resolve(item_id)
        return self.save(
            f"Deleted memory {target}",
            {},
            allow_empty=True,
            _operation={"operation": "delete", "target": target},
            _snapshot=False,
        )

    def branch(self, base_id: str, name: str, summary: str) -> Memory:
        """Save the current line's summary, then restore the requested snapshot."""
        if self.inspecting() is not None:
            raise RuntimeError(
                "cannot branch while inspecting; call inspect_done first"
            )
        text = (summary or "").strip()
        if not text:
            raise ValueError("branch requires a summary")
        commit_id = self._item(base_id).id
        if self._run("status", "--porcelain", check=False):
            raise RuntimeError("save current changes before branching")
        self.save(text, summary=True, _snapshot=False)
        with self._lock():
            if self._run("status", "--porcelain", check=False):
                raise RuntimeError("save current changes before branching")
            current = self._branch_name()
            for existing, tip in sorted(self._refs().items()):
                if tip == commit_id and existing != current:
                    self._run("checkout", existing)
                    break
            else:
                self._run("checkout", "-b", name, commit_id)
            self._search = None
            self._sync_catalog()
        return self

    def inspecting(self) -> dict | None:
        path = self._git_dir / INSPECT_FILE
        if path.exists():
            return json.loads(path.read_text())
        return None

    def inspect(self, item_id: str) -> MemoryItem:
        """Set every working file to exactly how it was at an entry."""
        with self._lock():
            item = self._item(item_id)
            marker = self.inspecting()
            if marker is None:
                if self._run("status", "--porcelain", check=False):
                    raise RuntimeError("save current changes before inspecting")
                marker = {"branch": self._branch_name(), "id": item.id}
            else:
                marker = {"branch": marker["branch"], "id": item.id}
            self._run("checkout", "--force", "--detach", item.id)
            (self._git_dir / INSPECT_FILE).write_text(json.dumps(marker))
        return item

    def inspect_done(self) -> str:
        """Return from inspect: check the branch and its files back out."""
        with self._lock():
            marker = self.inspecting()
            if marker is None:
                raise RuntimeError("not inspecting; nothing to return from")
            self._run("checkout", "--force", marker["branch"])
            (self._git_dir / INSPECT_FILE).unlink()
        return marker["branch"]

    def clear(self, archive: bool = True) -> None:
        self._search = None
        self._commit_files_cache.clear()
        self._head_history_cache = None
        self._catalog.close()
        self._catalog = None
        with self._lock():
            if archive:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                destination = self._path / f"{ARCHIVE_PREFIX}{timestamp}"
                self._git_dir.rename(destination)
            else:
                shutil.rmtree(self._git_dir)
        self._init()
