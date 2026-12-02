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
from typing import Callable, Iterator

from agent_memory.catalog import (
    Catalog,
    canonical_context_hash,
    normalize_label,
)
from agent_memory.git_ops import (
    ARCHIVE_PREFIX,
    FIELD_SEPARATOR,
    HIDDEN_DIR,
    OPERATION_KEY,
    PAYLOAD_PREFIX,
    FileHistory,
    atomic_archive_and_restore,
    compute_worktree_tree,
    ensure_exclude,
    head_file_history,
    head_tree,
    overlay_commit_onto_worktree,
    parse_record,
    read_branch_name,
    read_commit_files,
    read_head_refs,
    read_records,
    recover_pending_tx,
    stale_files,
    worktree_status,
)
from agent_memory.providers.base import EmbeddingProvider

MARKER = "AGENT_MEMORY"
LOCK_FILE = "AGENT_LOCK"
INSPECT_FILE = "INSPECTING"
EXP_SESSION_FILE = "EXP_SESSION"
GOAL_KEY = "goal"
GUARDRAIL_KEY = "guardrail"
HANDOFF_KEY = "handoff"
CHECKPOINT_KEY = "checkpoint"
EXPERIMENT_KEY = "experiment"
OUTCOME_KEY = "outcome"
BASE_ID_KEY = "base_id"
ALTERNATIVES_KEY = "alternatives"
TRIED_KEY = "tried"
EVIDENCE_KEY = "evidence"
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
        *,
        allow_empty_accept: bool = False,
        verifier: Callable[[Path], tuple[bool, str]] | None = None,
    ) -> None:
        self._path = Path(path).resolve()
        self._git_dir = self._path / HIDDEN_DIR
        self._provider = provider
        self._allow_empty_accept = bool(allow_empty_accept)
        self._verifier = verifier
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
        with self._lock():
            recover_pending_tx(self._git_dir, self._run)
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
        """Render the bounded state packet (operational briefing in experiment mode, 4-section packet otherwise)."""
        from agent_memory.prompt import render_experiment_packet, render_packet

        with self._read_operation():
            items = self.state()
            inspecting = self.inspecting()
            query, related, candidates = self._packet_context(items, question)
            if self._catalog.has_experiments():
                home_branch = self._home_branch()
                head = self._current_head() if not inspecting else ""
                status = (
                    worktree_status(self._run, head)
                    if head
                    else ([], set(), set())
                )
                goal_item = active_goal(items)
                guardrail_items = active_guardrails(items)
                g_row, gr_rows = self._catalog.global_directives()
                if goal_item is None and g_row is not None:
                    goal_item = self._row_item(g_row)
                if gr_rows:
                    seen_gr = {_norm_key(it.message) for it in guardrail_items}
                    for gr in gr_rows:
                        gr_item = self._row_item(gr)
                        gk = _norm_key(gr_item.message)
                        if gk not in seen_gr:
                            seen_gr.add(gk)
                            guardrail_items.append(gr_item)

                cp_rows = self._catalog.checkpoint_chain(home_branch)
                checkpoint = self._row_item(cp_rows[-1]) if cp_rows else None
                has_ancestor_cp = len(cp_rows) >= 2
                cp_evidence = cp_rows[-1]["evidence"] if cp_rows else None
                cp_is_baseline = bool(cp_rows[-1]["is_baseline"]) if cp_rows else False
                cp_verified = bool(cp_rows[-1]["verified"]) if cp_rows else False

                session = self._read_exp_session()
                rejected = (
                    self._catalog.rejected_for_checkpoint(checkpoint.id)
                    if checkpoint
                    else []
                )
                suspended = (
                    self._catalog.suspended_for_checkpoint(checkpoint.id)
                    if checkpoint
                    else []
                )
                frontier = (
                    self._catalog.frontier_for_checkpoint(
                        checkpoint.id,
                        home_branch,
                        active_trying=session.get("trying"),
                    )
                    if checkpoint
                    else []
                )

                duplicate_warning: str | None = None
                dirty_files = status[0]
                if (
                    checkpoint
                    and dirty_files
                    and rejected
                    and not inspecting
                ):
                    tx_index = None
                    try:
                        live_tree, tx_index = compute_worktree_tree(
                            self._git_dir, self._path, scan_nested=False
                        )
                        ctx_hash, _ = canonical_context_hash(session.get("context"))
                        matches = self._catalog.matching_experiments(
                            checkpoint.id, live_tree, ctx_hash
                        )
                        hit = next(
                            (m for m in matches if m["outcome"] == "rejected"),
                            None,
                        )
                        if hit is not None:
                            duplicate_warning = (hit["message"] or "").splitlines()[0][:120]
                    except Exception:
                        duplicate_warning = None
                    finally:
                        if tx_index is not None:
                            tx_index.unlink(missing_ok=True)

                return render_experiment_packet(
                    goal=goal_item,
                    guardrails=guardrail_items,
                    checkpoint=checkpoint,
                    checkpoint_evidence=cp_evidence,
                    checkpoint_is_baseline=cp_is_baseline,
                    checkpoint_verified=cp_verified,
                    has_ancestor_checkpoint=has_ancestor_cp,
                    rejected=rejected,
                    suspended=suspended,
                    frontier=frontier,
                    related=related,
                    inspecting=inspecting,
                    dirty_files=dirty_files,
                    duplicate_warning=duplicate_warning,
                    active_intent=session.get("intent"),
                    active_trying=session.get("trying"),
                    query=query,
                    max_chars=max_chars,
                )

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

    def _read_exp_session(self) -> dict:
        path = self._git_dir / EXP_SESSION_FILE
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_exp_session(self, data: dict) -> None:
        cleaned = {k: v for k, v in data.items() if v is not None and v != ""}
        path = self._git_dir / EXP_SESSION_FILE
        if not cleaned:
            path.unlink(missing_ok=True)
            return
        try:
            path.write_text(json.dumps(cleaned, sort_keys=True), encoding="utf-8")
        except OSError:
            pass

    def _clear_exp_session(self) -> None:
        (self._git_dir / EXP_SESSION_FILE).unlink(missing_ok=True)

    def _format_commit_body(
        self,
        message: str,
        payload: dict | None = None,
        *,
        agent: str | None = None,
        operation: dict | None = None,
    ) -> tuple[str, dict]:
        from agent_memory.identity import DEFAULT_AGENT, ensure_agent_payload

        stored = ensure_agent_payload(
            dict(payload or {}), agent=agent, default=DEFAULT_AGENT
        )
        op = dict(operation or {})
        op["message_format"] = "json-v1"
        stored[OPERATION_KEY] = op
        stored_message = json.dumps(message, ensure_ascii=True)
        return f"{stored_message}\n\n{PAYLOAD_PREFIX}{json.dumps(stored)}", stored

    def _next_archive_ref_prefix(self, kind: str) -> str:
        prefix = f"{kind}/"
        max_seq = 0
        for ref_name in self._refs():
            if ref_name.startswith(prefix):
                rest = ref_name[len(prefix) :]
                num_part = rest.split("-", 1)[0]
                if num_part.isdigit():
                    max_seq = max(max_seq, int(num_part))
        return f"refs/heads/{kind}/{max_seq + 1:04d}"

    def _resolve_tried_label(self, checkpoint_id: str, raw_tried: str | None) -> str | None:
        cleaned = (raw_tried or "").strip()
        if not cleaned:
            return None
        norm = normalize_label(cleaned)
        frontier = self._catalog.frontier_for_checkpoint(
            checkpoint_id, self._home_branch()
        )
        for entry in frontier:
            if entry["norm_label"] == norm:
                return entry["label"]
        matches = [
            entry["label"]
            for entry in frontier
            if norm in entry["norm_label"].split() or entry["norm_label"] in norm.split()
        ]
        if len(matches) == 1:
            return matches[0]
        return cleaned

    def active_checkpoint(self) -> MemoryItem | None:
        """Return the latest accepted checkpoint on the active home branch, if any."""
        with self._read_operation():
            rows = self._catalog.checkpoint_chain(self._home_branch())
            return self._row_item(rows[-1]) if rows else None

    def _require_recovery_base(self) -> MemoryItem:
        self._sync_catalog()
        home = self._home_branch()
        cp_rows = self._catalog.checkpoint_chain(home)
        if cp_rows:
            return self._row_item(cp_rows[-1])
        branch_rows = self._catalog.select(branch=home, limit=1)
        if branch_rows:
            return self._row_item(branch_rows[0])
        raise ValueError(
            "no checkpoint exists to restore; call begin or accept on a valid state first"
        )

    def begin(
        self,
        intent: str | None = None,
        *,
        trying: str | None = None,
        context=None,
        on_unfinished: str = "keep",
        agent: str | None = None,
    ) -> MemoryItem:
        """Establish or confirm the active recovery checkpoint before an experiment.

        ``on_unfinished`` controls how unvalidated edits from an interrupted session are handled:
        - ``'keep'`` (default): leave edits in the workspace so they can be continued, accepted, or rejected.
        - ``'suspend_and_restore'``: snapshot unfinished work onto ``refs/heads/suspended/*`` and restore the checkpoint.
        """
        if on_unfinished not in ("keep", "suspend_and_restore"):
            raise ValueError(
                f"unknown on_unfinished={on_unfinished!r}; expected 'keep' or 'suspend_and_restore'"
            )
        with self._lock():
            if self.inspecting() is not None:
                raise RuntimeError("cannot begin while inspecting; call inspect_done first")
            self._sync_catalog()
            home = self._home_branch()
            cp_rows = self._catalog.checkpoint_chain(home)
            if not cp_rows:
                msg = (intent or "").strip() or "Initial baseline checkpoint"
                payload: dict = {
                    CHECKPOINT_KEY: True,
                    EXPERIMENT_KEY: True,
                    OUTCOME_KEY: "accepted",
                    "baseline": True,
                }
                cid = self.save(msg, payload, allow_empty=True, agent=agent, _snapshot=True)
                cp_item = self._item(cid)
            else:
                cp_item = self._row_item(cp_rows[-1])
                head = self._current_head()
                dirty = bool(worktree_status(self._run, head)[0]) if head else False
                drifted_head = bool(head and head != cp_item.id)
                if (dirty or drifted_head) and on_unfinished == "suspend_and_restore":
                    self.suspend(
                        "Suspended unfinished workspace changes at session boundary",
                        trying=trying,
                        context=context,
                        restore_checkpoint=True,
                        agent=agent,
                    )

            resolved_trying = (
                self._resolve_tried_label(cp_item.id, trying) if trying else None
            )
            existing = self._read_exp_session()
            self._write_exp_session(
                {
                    "intent": (intent or "").strip() or existing.get("intent"),
                    "trying": resolved_trying or existing.get("trying"),
                    "context": context if context is not None else existing.get("context"),
                    "resumed_from": existing.get("resumed_from"),
                }
            )
            return cp_item

    def accept(
        self,
        text: str,
        *,
        evidence: str | None = None,
        alternatives: list[str] | None = None,
        tried: str | None = None,
        exhaust: list[str] | None = None,
        context=None,
        files: list[str] | None = None,
        allow_empty: bool | None = None,
        force: bool = False,
        agent: str | None = None,
    ) -> str:
        """Promote the current workspace state to a new recovery checkpoint."""
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("accept requires a checkpoint summary text")
        eff_allow_empty = (
            self._allow_empty_accept if allow_empty is None else bool(allow_empty)
        )
        with self._lock():
            if self.inspecting() is not None:
                raise RuntimeError("cannot accept while inspecting; call inspect_done first")
            self._sync_catalog()
            home = self._home_branch()
            cp_rows = self._catalog.checkpoint_chain(home)
            base = self._row_item(cp_rows[-1]) if cp_rows else None
            session = self._read_exp_session()

            eff_context = context if context is not None else session.get("context")
            ctx_hash, _ = canonical_context_hash(eff_context)

            tree_sha, tx_index = compute_worktree_tree(
                self._git_dir, self._path, scan_nested=True
            )
            try:
                if base is not None and not eff_allow_empty:
                    base_tree = head_tree(self._run, base.id)
                    if base_tree and tree_sha == base_tree:
                        raise ValueError(
                            f"cannot accept checkpoint: no workspace files changed since current checkpoint [{base.id[:8]}]. "
                            "Write your changes to disk first, or pass allow_empty=True."
                        )

                if base is not None and not force:
                    matches = self._catalog.matching_experiments(
                        base.id, tree_sha, ctx_hash
                    )
                    prior_rej = next(
                        (m for m in matches if m["outcome"] == "rejected"), None
                    )
                    if prior_rej is not None:
                        headline = (prior_rej["message"] or "").splitlines()[0][:100]
                        raise ValueError(
                            f"workspace state matches a previously rejected experiment from this checkpoint: "
                            f"{headline} (pass force=True to override)"
                        )

                verified = False
                eff_evidence = str(evidence).strip() if evidence and str(evidence).strip() else None
                if self._verifier is not None:
                    v_ok, v_msg = self._verifier(self._path)
                    v_msg_clean = str(v_msg or "").strip()
                    if not v_ok:
                        detail = v_msg_clean or "verifier returned False"
                        raise ValueError(
                            f"cannot accept checkpoint: workspace failed verification ({detail}). "
                            "Do NOT accept invalid states; fix the workspace or call reject() to restore the last verified checkpoint."
                        )
                    verified = True
                    if v_msg_clean:
                        eff_evidence = v_msg_clean

                eff_tried = tried if tried is not None else session.get("trying")
                if base is not None and eff_tried:
                    eff_tried = self._resolve_tried_label(base.id, eff_tried)

                payload: dict = {
                    CHECKPOINT_KEY: True,
                    EXPERIMENT_KEY: True,
                    OUTCOME_KEY: "accepted",
                    HANDOFF_KEY: True,
                    "verified": verified,
                }
                if base is not None:
                    payload[BASE_ID_KEY] = base.id
                if eff_evidence:
                    payload[EVIDENCE_KEY] = eff_evidence
                if alternatives:
                    cleaned_alts = [str(a).strip() for a in alternatives if str(a).strip()]
                    if cleaned_alts:
                        payload[ALTERNATIVES_KEY] = cleaned_alts
                if eff_tried:
                    payload[TRIED_KEY] = eff_tried
                if exhaust:
                    cleaned_ex = [str(e).strip() for e in exhaust if str(e).strip()]
                    if cleaned_ex:
                        payload["exhaust"] = cleaned_ex
                        if base is not None:
                            payload["exhaust_at"] = base.id
                if eff_context is not None and eff_context != "":
                    payload["context"] = eff_context
                if files:
                    cleaned_files = [str(f).strip() for f in files if str(f).strip()]
                    if cleaned_files:
                        payload["files"] = cleaned_files
                if session.get("resumed_from"):
                    payload["resumed_from"] = session["resumed_from"]

                # Fold intermediate non-checkpoint work notes since base so main spine stays concise
                state_items = self.state()
                goal = active_goal(state_items)
                pinned_goal_id = goal.id if goal else None
                base_seen = base is None
                foldable: list[str] = []
                for it in state_items:
                    if base is not None and it.id == base.id:
                        base_seen = True
                        continue
                    if not base_seen:
                        continue
                    if (
                        it.id != pinned_goal_id
                        and not is_guardrail(it)
                        and not it.payload.get(CHECKPOINT_KEY)
                        and "covers" not in it.payload
                    ):
                        foldable.append(it.id)
                if foldable:
                    payload["covers"] = foldable

                body, _ = self._format_commit_body(cleaned, payload, agent=agent)
                os.replace(tx_index, self._git_dir / "index")
                self._run("commit", "--cleanup=verbatim", "--allow-empty", "-m", body)
                current, refs = self._read_refs()
                item_id = (
                    refs.get(current, "") if current else self._current_head()
                ) or self._run("rev-parse", "HEAD")
                self._clear_exp_session()
                self._head_history_cache = None
                self._sync_catalog(refs)
            finally:
                tx_index.unlink(missing_ok=True)
        self._queue_embedding(item_id)
        return item_id

    def reject(
        self,
        reason: str,
        *,
        evidence: str | None = None,
        tried: str | None = None,
        exhausted: bool = False,
        exhaust: list[str] | None = None,
        alternatives: list[str] | None = None,
        context=None,
        agent: str | None = None,
        _fault_hook=None,
    ) -> MemoryItem:
        """Snapshot the failed attempt onto ``refs/heads/rejected/*`` and restore the active checkpoint."""
        cleaned = (reason or "").strip()
        if not cleaned:
            raise ValueError("reject requires a failure reason")
        with self._lock():
            if self.inspecting() is not None:
                raise RuntimeError("cannot reject while inspecting; call inspect_done first")
            base = self._require_recovery_base()
            home = self._home_branch()
            parent_head = self._current_head() or base.id
            session = self._read_exp_session()

            eff_tried = tried if tried is not None else session.get("trying")
            if eff_tried:
                eff_tried = self._resolve_tried_label(base.id, eff_tried)
            eff_context = context if context is not None else session.get("context")

            payload: dict = {
                EXPERIMENT_KEY: True,
                OUTCOME_KEY: "rejected",
                BASE_ID_KEY: base.id,
                "exhausted": bool(exhausted),
            }
            if eff_tried:
                payload[TRIED_KEY] = eff_tried
            if evidence and str(evidence).strip():
                payload[EVIDENCE_KEY] = str(evidence).strip()
            if alternatives:
                cleaned_alts = [str(a).strip() for a in alternatives if str(a).strip()]
                if cleaned_alts:
                    payload[ALTERNATIVES_KEY] = cleaned_alts
            if exhaust:
                cleaned_ex = [str(e).strip() for e in exhaust if str(e).strip()]
                if cleaned_ex:
                    payload["exhaust"] = cleaned_ex
                    payload["exhaust_at"] = base.id
            if eff_context is not None and eff_context != "":
                payload["context"] = eff_context
            if session.get("resumed_from"):
                payload["resumed_from"] = session["resumed_from"]

            body, _ = self._format_commit_body(cleaned, payload, agent=agent)
            archive_prefix = self._next_archive_ref_prefix("rejected")
            commit_id, _ = atomic_archive_and_restore(
                self._git_dir,
                self._path,
                self._run,
                home_branch=home,
                parent_commit=parent_head,
                base_id=base.id,
                archive_ref_prefix=archive_prefix,
                commit_body=body,
                restore_worktree=True,
                _fault_hook=_fault_hook,
            )
            self._clear_exp_session()
            self._search = None
            self._head_history_cache = None
            self._sync_catalog()
        self._queue_embedding(commit_id)
        return self._item(base.id)

    def suspend(
        self,
        text: str,
        *,
        trying: str | None = None,
        context=None,
        restore_checkpoint: bool = False,
        agent: str | None = None,
        _fault_hook=None,
    ) -> str:
        """Preserve interrupted in-progress work on ``refs/heads/suspended/*`` without marking it failed."""
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("suspend requires a description of in-progress state")
        with self._lock():
            if self.inspecting() is not None:
                raise RuntimeError("cannot suspend while inspecting; call inspect_done first")
            base = self._require_recovery_base()
            home = self._home_branch()
            parent_head = self._current_head() or base.id
            session = self._read_exp_session()

            eff_trying = trying if trying is not None else session.get("trying")
            if eff_trying:
                eff_trying = self._resolve_tried_label(base.id, eff_trying)
            eff_context = context if context is not None else session.get("context")

            payload: dict = {
                EXPERIMENT_KEY: True,
                OUTCOME_KEY: "suspended",
                BASE_ID_KEY: base.id,
            }
            if eff_trying:
                payload[TRIED_KEY] = eff_trying
            if eff_context is not None and eff_context != "":
                payload["context"] = eff_context
            if session.get("resumed_from"):
                payload["resumed_from"] = session["resumed_from"]

            body, _ = self._format_commit_body(cleaned, payload, agent=agent)
            archive_prefix = self._next_archive_ref_prefix("suspended")
            commit_id, _ = atomic_archive_and_restore(
                self._git_dir,
                self._path,
                self._run,
                home_branch=home,
                parent_commit=parent_head,
                base_id=base.id,
                archive_ref_prefix=archive_prefix,
                commit_body=body,
                restore_worktree=bool(restore_checkpoint),
                _fault_hook=_fault_hook,
            )
            if restore_checkpoint:
                self._clear_exp_session()
                self._head_history_cache = None
            else:
                self._write_exp_session(
                    {
                        "intent": session.get("intent"),
                        "trying": eff_trying,
                        "context": eff_context,
                        "resumed_from": commit_id,
                    }
                )
            self._search = None
            self._sync_catalog()
        self._queue_embedding(commit_id)
        return commit_id

    def resume(self, item_id: str | None = None) -> MemoryItem:
        """Load a suspended workspace snapshot onto the working tree while keeping the active checkpoint."""
        with self._lock():
            if self.inspecting() is not None:
                raise RuntimeError("cannot resume while inspecting; call inspect_done first")
            base = self._require_recovery_base()
            head = self._current_head() or base.id
            if worktree_status(self._run, head)[0]:
                raise RuntimeError(
                    "workspace has unsaved changes; suspend, accept, or reject before resuming"
                )
            if item_id:
                target = self._item(item_id)
            else:
                suspended = self._catalog.suspended_for_checkpoint(base.id)
                if not suspended:
                    raise ValueError("no suspended experiment available at the current checkpoint")
                target = self._item(suspended[0]["id"])

            overlay_commit_onto_worktree(self._run, head, target.id)
            self._write_exp_session(
                {
                    "trying": target.payload.get(TRIED_KEY),
                    "context": target.payload.get("context"),
                    "resumed_from": target.id,
                }
            )
            return target

    def backtrack(
        self,
        reason: str | None = None,
        *,
        exhausted: bool | None = None,
        to: str | None = None,
        agent: str | None = None,
        _fault_hook=None,
    ) -> MemoryItem:
        """Archive the current checkpoint onto ``refs/heads/rejected/*`` and return to an earlier checkpoint."""
        with self._lock():
            if self.inspecting() is not None:
                raise RuntimeError("cannot backtrack while inspecting; call inspect_done first")
            self._sync_catalog()
            home = self._home_branch()
            chain = self._catalog.checkpoint_chain(home)
            if len(chain) < 2:
                raise ValueError(
                    "cannot backtrack: already at the earliest checkpoint "
                    "(use reject to discard unaccepted edits relative to the current checkpoint)"
                )
            current_cp = chain[-1]
            if to:
                resolved_to = self._resolve(to)
                target_idx = next(
                    (idx for idx, r in enumerate(chain[:-1]) if r["id"] == resolved_to),
                    None,
                )
                if target_idx is None:
                    raise ValueError(
                        f"checkpoint {to!r} is not an ancestor checkpoint on branch {home!r}"
                    )
            else:
                target_idx = len(chain) - 2
                for idx in range(len(chain) - 2, -1, -1):
                    cand_frontier = self._catalog.frontier_for_checkpoint(
                        chain[idx]["id"], home
                    )
                    if any(
                        f["status"] in ("unexplored", "in_progress", "partially_explored")
                        for f in cand_frontier
                    ):
                        target_idx = idx
                        break

            target_cp = chain[target_idx]
            step_cp = chain[target_idx + 1]
            step_tried = step_cp["tried"]

            if exhausted is True:
                mark_exhausted = True
            elif exhausted is False:
                mark_exhausted = False
            else:
                cur_frontier = self._catalog.frontier_for_checkpoint(
                    current_cp["id"], home
                )
                mark_exhausted = (
                    bool(cur_frontier)
                    and all(f["status"] == "exhausted" for f in cur_frontier)
                    and step_cp["id"] == current_cp["id"]
                )

            cur_headline = (current_cp["message"] or "").splitlines()[0][:80]
            msg = (reason or "").strip() or f"Backtracked from {cur_headline}"
            payload: dict = {
                EXPERIMENT_KEY: True,
                OUTCOME_KEY: "rejected",
                BASE_ID_KEY: target_cp["id"],
                "backtracked_from": current_cp["id"],
                "exhausted": bool(mark_exhausted),
            }
            if step_tried:
                payload[TRIED_KEY] = step_tried

            body, _ = self._format_commit_body(msg, payload, agent=agent)
            parent_head = self._current_head() or current_cp["id"]
            archive_prefix = self._next_archive_ref_prefix("rejected")
            commit_id, _ = atomic_archive_and_restore(
                self._git_dir,
                self._path,
                self._run,
                home_branch=home,
                parent_commit=parent_head,
                base_id=target_cp["id"],
                archive_ref_prefix=archive_prefix,
                commit_body=body,
                restore_worktree=True,
                _fault_hook=_fault_hook,
            )
            self._clear_exp_session()
            self._search = None
            self._head_history_cache = None
            self._sync_catalog()
        self._queue_embedding(commit_id)
        return self._item(target_cp["id"])

    def check_experiment(self, *, context=None) -> dict:
        """Check non-destructively whether ``(active_checkpoint, current_worktree, context)`` matches prior attempts."""
        with self._read_operation():
            cp = self.active_checkpoint()
            if cp is None:
                return {
                    "checkpoint_id": None,
                    "tree_id": "",
                    "unmodified": False,
                    "context_label": "",
                    "duplicate": False,
                    "matches": [],
                }
            session = self._read_exp_session()
            eff_context = context if context is not None else session.get("context")
            ctx_hash, ctx_label = canonical_context_hash(eff_context)
            tree_sha, tx_index = compute_worktree_tree(
                self._git_dir, self._path, scan_nested=False
            )
            try:
                base_tree = head_tree(self._run, cp.id)
                matches = self._catalog.matching_experiments(
                    cp.id, tree_sha, ctx_hash
                )
                return {
                    "checkpoint_id": cp.id,
                    "tree_id": tree_sha,
                    "unmodified": bool(base_tree and tree_sha == base_tree),
                    "context_label": ctx_label,
                    "duplicate": any(m["outcome"] == "rejected" for m in matches),
                    "matches": matches,
                }
            finally:
                tx_index.unlink(missing_ok=True)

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
        safe_name = re.sub(r"[^a-zA-Z0-9._/-]+", "-", (name or "").strip()).strip("-/.")
        if not safe_name:
            raise ValueError("branch requires a valid name")
        current = self._branch_name()
        refs = self._refs()
        resume_existing = next(
            (
                existing
                for existing, tip in sorted(refs.items())
                if tip == commit_id and existing != current
            ),
            None,
        )
        if resume_existing is None and safe_name in refs:
            raise RuntimeError(f"branch {safe_name!r} already exists")
        dirty = bool(self._run("status", "--porcelain", check=False))
        self.save(text, summary=True, _snapshot=dirty)
        with self._lock():
            if resume_existing is not None:
                self._run("checkout", resume_existing)
            else:
                self._run("checkout", "-b", safe_name, commit_id)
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

    def view(self):
        """Return a clean read/inspect ``MemoryView`` over this notebook."""
        from agent_memory.view import MemoryView

        return MemoryView(self)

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
