"""Git plumbing, commit-record framing, exclude maintenance, and file-drift analysis."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

HIDDEN_DIR = ".agent_memory"
ARCHIVE_PREFIX = ".agent_memory_archive_"
PAYLOAD_PREFIX = "Agent-Memory-Payload: "
OPERATION_KEY = "_agent_memory"
RECOVERY_TX_FILE = "RECOVERY_TX"
FIELD_SEPARATOR = "\x00"
RECORD_SEPARATOR = "\x02"

EXCLUDE_ENTRIES = (
    f"{HIDDEN_DIR}/",
    f"{ARCHIVE_PREFIX}*/",
    ".git/",
    ".svn/",
    ".hg/",
    ".DS_Store",
    ".env",
    "__pycache__/",
    ".pytest_cache/",
    "node_modules/",
    ".venv/",
    "venv/",
    ".tox/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".next/",
)

_SKIP_SCAN_DIRS = frozenset(
    {
        *(
            entry.rstrip("/")
            for entry in EXCLUDE_ENTRIES
            if entry.endswith("/") and "*" not in entry
        ),
        "build",
        "dist",
        "target",
        "out",
        "coverage",
        ".cache",
        ".cargo",
        ".gradle",
        ".turbo",
        ".parcel-cache",
        ".svelte-kit",
        ".nuxt",
        ".output",
        ".terraform",
    }
)

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_FILE_TOKEN_RE = re.compile(
    r"(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]+|\b[\w.-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|c|h|hpp|json|yaml|yml|toml|sql|sh|md|txt|cfg|ini)\b"
)
_GLOBAL_DECISION_RE = re.compile(
    r"^(decision|constraint|policy|convention|architecture)\s*:",
    re.IGNORECASE,
)


@dataclass(slots=True)
class FileHistory:
    head: str
    commit_rank: dict[str, int]
    latest_touch_rank: dict[str, int]
    known_files: set[str]
    unique_basenames: dict[str, str]


def build_unique_basenames(known_files: set[str]) -> dict[str, str]:
    by_base: dict[str, str | None] = {}
    for rel in known_files:
        base = rel.rsplit("/", 1)[-1]
        if base in by_base:
            by_base[base] = None
        else:
            by_base[base] = rel
    return {base: path for base, path in by_base.items() if path is not None}


def _git_for_each_ref(run_git: Callable[..., str]) -> tuple[str, dict[str, str]]:
    raw = run_git(
        "for-each-ref",
        "--format=%(HEAD)%00%(refname:strip=2)%00%(objectname)%02",
        "refs/heads",
    )
    refs: dict[str, str] = {}
    current = ""
    for record in raw.split(RECORD_SEPARATOR):
        if record.strip():
            head, name, tip = record.split(FIELD_SEPARATOR)
            refs[name] = tip.strip()
            if head.strip() == "*":
                current = name
    return current, refs


def read_branch_name(
    git_dir: Path, run_git: Callable[..., str] | None = None
) -> str:
    """Read symbolic branch from `.agent_memory/HEAD` without spawning git."""
    head_path = git_dir / "HEAD"
    try:
        head = head_path.read_text(encoding="utf-8").strip()
    except OSError:
        return run_git("branch", "--show-current", check=False) if run_git else ""
    if head == "ref: refs/.invalid":
        return run_git("branch", "--show-current", check=False) if run_git else ""
    if head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/") :]
    return ""


def read_head_refs(
    git_dir: Path, run_git: Callable[..., str]
) -> tuple[str, dict[str, str]]:
    """Read current branch and `refs/heads/*` tips directly from `.agent_memory`."""
    head_path = git_dir / "HEAD"
    if (git_dir / "reftable").exists() or not head_path.is_file():
        return _git_for_each_ref(run_git)
    try:
        head_raw = head_path.read_text(encoding="utf-8").strip()
    except OSError:
        return _git_for_each_ref(run_git)
    if head_raw == "ref: refs/.invalid":
        return _git_for_each_ref(run_git)

    refs: dict[str, str] = {}
    packed = git_dir / "packed-refs"
    if packed.is_file():
        try:
            for line in packed.read_text(encoding="utf-8").splitlines():
                if not line or line[0] in ("#", "^"):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                    sha = parts[0].strip()
                    name = parts[1][len("refs/heads/") :].strip()
                    if _HEX40_RE.match(sha) and name:
                        refs[name] = sha
        except OSError:
            return _git_for_each_ref(run_git)

    heads_dir = git_dir / "refs" / "heads"
    if heads_dir.is_dir():
        def _walk_heads(dirpath: str, prefix: str) -> bool:
            try:
                with os.scandir(dirpath) as it:
                    entries = list(it)
            except OSError:
                return False
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                if entry.is_dir(follow_symlinks=False):
                    if not _walk_heads(entry.path, rel):
                        return False
                elif entry.is_file(follow_symlinks=False):
                    try:
                        tip = Path(entry.path).read_text(encoding="utf-8").strip()
                    except OSError:
                        return False
                    if not _HEX40_RE.match(tip):
                        return False
                    refs[rel] = tip
            return True

        if not _walk_heads(str(heads_dir), ""):
            return _git_for_each_ref(run_git)

    current = (
        head_raw[len("ref: refs/heads/") :]
        if head_raw.startswith("ref: refs/heads/")
        else ""
    )
    return current, refs


def nested_repo_excludes(root: Path) -> list[str]:
    """Paths of nested git checkouts to keep out of ``git add -A``."""
    found: list[str] = []

    def _scan(dirpath: str, rel_prefix: str) -> None:
        try:
            with os.scandir(dirpath) as it:
                entries = list(it)
        except OSError:
            return
        if rel_prefix and any(e.name == ".git" for e in entries):
            found.append(f"{rel_prefix}/")
            return
        for entry in entries:
            name = entry.name
            if (
                name in _SKIP_SCAN_DIRS
                or name.startswith(ARCHIVE_PREFIX)
                or not entry.is_dir(follow_symlinks=False)
            ):
                continue
            child_rel = f"{rel_prefix}/{name}" if rel_prefix else name
            _scan(entry.path, child_rel)

    _scan(str(root), "")
    return sorted(set(found))


def ensure_exclude(
    path: Path, root: Path, *, scan_nested: bool = True
) -> list[str]:
    """Keep ``info/exclude`` up to date (merge, never wipe user lines)."""
    raw = path.read_text() if path.exists() else ""
    existing = [line.rstrip("\n") for line in raw.splitlines()]
    known = {line.strip() for line in existing if line.strip()}
    lines = list(existing)
    for entry in EXCLUDE_ENTRIES:
        if entry not in known:
            lines.append(entry)
    nested = nested_repo_excludes(root) if scan_nested else []
    for entry in nested:
        if entry not in known:
            lines.append(entry)
            known.add(entry)
    updated = "\n".join(lines).rstrip() + "\n"
    if updated != raw:
        path.write_text(updated)
    return nested


def parse_record(raw: str, *, has_tree: bool = False) -> dict:
    if has_tree:
        item_id, tree_id, parents, timestamp, body = raw.split(FIELD_SEPARATOR, 4)
    else:
        item_id, parents, timestamp, body = raw.split(FIELD_SEPARATOR, 3)
        tree_id = ""
    marker = f"\n\n{PAYLOAD_PREFIX}"
    if marker in body:
        message, payload_text = body.rsplit(marker, 1)
        payload = json.loads(payload_text.strip())
    else:
        message, payload = body, {}
    payload = dict(payload)
    operation = payload.pop(OPERATION_KEY, {})
    message_format = operation.get("message_format")
    if message_format == "json-v1":
        message = json.loads(message)
    return {
        "id": item_id.strip(),
        "tree_id": tree_id.strip(),
        "parents": parents.split(),
        "datetime": datetime.fromisoformat(timestamp),
        "message": (
            message
            if message_format in ("verbatim-v1", "json-v1")
            else message.strip()
        ),
        "payload": payload,
        "kind": operation.get("operation", "put"),
        "target_id": operation.get("target"),
    }


def read_records(
    run_git: Callable[..., str],
    new_tips: list[str],
    old_tips: list[str],
) -> list[dict]:
    if not new_tips:
        return []
    arguments = [
        "log",
        "--reverse",
        "--format=%H%x00%T%x00%P%x00%cI%x00%B%x02",
        *new_tips,
    ]
    if old_tips:
        arguments.extend(["--not", *old_tips])
    raw = run_git(*arguments)
    try:
        return [
            parse_record(record, has_tree=True)
            for record in raw.split(RECORD_SEPARATOR)
            if record.strip()
        ]
    except ValueError:
        id_arguments = list(arguments)
        id_arguments[2] = "--format=%H"
        ids = run_git(*id_arguments).splitlines()
        return [
            parse_record(
                run_git(
                    "show",
                    "--no-patch",
                    "--format=%H%x00%T%x00%P%x00%cI%x00%B",
                    item_id,
                ),
                has_tree=True,
            )
            for item_id in ids
        ]


def head_tree(run_git: Callable[..., str], rev: str = "HEAD") -> str:
    """Return the 40-hex Git tree SHA for ``rev`` (or ``''`` if unresolvable)."""
    if not rev:
        return ""
    return run_git("rev-parse", "--verify", f"{rev}^{{tree}}", check=False)


def _run_git_with_env(
    git_dir: Path,
    work_tree: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    input_data: bytes | None = None,
    check: bool = True,
) -> str:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    command = [
        "git",
        f"--git-dir={git_dir}",
        f"--work-tree={work_tree}",
        *args,
    ]
    result = subprocess.run(
        command,
        cwd=work_tree,
        capture_output=True,
        input=input_data,
        env=env,
    )
    stdout = result.stdout.decode("utf-8")
    stderr = result.stderr.decode("utf-8")
    if check and result.returncode:
        detail = (stderr or stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return stdout.strip()


def compute_worktree_tree(
    git_dir: Path,
    work_tree: Path,
    *,
    scan_nested: bool = True,
) -> tuple[str, Path]:
    """Stage working files into an isolated temporary index and return ``(tree_sha, tx_index_path)``.

    Never mutates ``.agent_memory/index``, ``HEAD``, ``refs/heads/*``, or any working-tree file.
    """
    ensure_exclude(git_dir / "info" / "exclude", work_tree, scan_nested=scan_nested)
    tx_index = git_dir / f"TX_INDEX.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    base_index = git_dir / "index"
    try:
        if base_index.is_file():
            shutil.copy2(base_index, tx_index)
        env_extra = {"GIT_INDEX_FILE": str(tx_index)}
        _run_git_with_env(git_dir, work_tree, "add", "-A", env_extra=env_extra)
        tree_sha = _run_git_with_env(git_dir, work_tree, "write-tree", env_extra=env_extra)
        return tree_sha, tx_index
    except Exception:
        tx_index.unlink(missing_ok=True)
        raise


def _write_recovery_tx(git_dir: Path, data: dict) -> Path:
    tx_path = git_dir / RECOVERY_TX_FILE
    tmp_path = git_dir / f"{RECOVERY_TX_FILE}.tmp.{os.getpid()}"
    payload = json.dumps(data, sort_keys=True).encode("utf-8")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, tx_path)
    return tx_path


def atomic_archive_and_restore(
    git_dir: Path,
    work_tree: Path,
    run_git: Callable[..., str],
    *,
    home_branch: str,
    parent_commit: str,
    base_id: str,
    archive_ref_prefix: str,
    commit_body: str,
    tree_sha: str | None = None,
    tx_index: Path | None = None,
    restore_worktree: bool = True,
    _fault_hook: Callable[[str], None] | None = None,
) -> tuple[str, str]:
    """Durably archive the current workspace onto ``archive_ref`` before restoring ``base_id``.

    Uses an isolated ``TX_INDEX``, ``git commit-tree``, atomic ``git update-ref``, and a
    write-ahead ``RECOVERY_TX`` journal so ``home_branch`` never transiently points at
    an unaccepted commit and excluded files are never touched.
    """
    owns_tx = tx_index is None or tree_sha is None
    if owns_tx:
        tree_sha, tx_index = compute_worktree_tree(git_dir, work_tree, scan_nested=True)
    assert tx_index is not None and tree_sha is not None
    tx_path: Path | None = None
    try:
        if _fault_hook:
            _fault_hook("after_tx_stage")

        ct_args = ["commit-tree", tree_sha]
        if parent_commit:
            ct_args.extend(["-p", parent_commit])
        commit_id = _run_git_with_env(
            git_dir,
            work_tree,
            *ct_args,
            input_data=commit_body.encode("utf-8"),
        )
        archive_ref = f"{archive_ref_prefix}-{commit_id[:8]}"

        if restore_worktree:
            tx_path = _write_recovery_tx(
                git_dir,
                {
                    "home_branch": home_branch,
                    "base_id": base_id,
                    "archive_ref": archive_ref,
                    "archive_commit": commit_id,
                    "tx_index": tx_index.name,
                },
            )

        if _fault_hook:
            _fault_hook("after_commit_tree")

        run_git("update-ref", archive_ref, commit_id)
        run_git("cat-file", "-e", f"{commit_id}^{{commit}}")

        if not restore_worktree:
            tx_index.unlink(missing_ok=True)
            return commit_id, archive_ref

        if _fault_hook:
            _fault_hook("after_archive_ref")

        os.replace(tx_index, git_dir / "index")

        if _fault_hook:
            _fault_hook("after_index_swap")

        run_git("read-tree", "--reset", "-u", base_id)
        run_git("checkout-index", "-f", "-a")
        run_git("update-ref", f"refs/heads/{home_branch}", base_id)
        run_git("symbolic-ref", "HEAD", f"refs/heads/{home_branch}")

        if _fault_hook:
            _fault_hook("after_read_tree")

        if tx_path is not None:
            tx_path.unlink(missing_ok=True)
        return commit_id, archive_ref
    except Exception:
        if not restore_worktree and tx_index.exists():
            tx_index.unlink(missing_ok=True)
        elif tx_path is None and tx_index.exists():
            tx_index.unlink(missing_ok=True)
        raise


def recover_pending_tx(
    git_dir: Path,
    run_git: Callable[..., str],
) -> bool:
    """Finish an interrupted ``atomic_archive_and_restore`` transaction if ``RECOVERY_TX`` is present."""
    tx_path = git_dir / RECOVERY_TX_FILE
    recovered = False
    if tx_path.is_file():
        data = json.loads(tx_path.read_text(encoding="utf-8"))
        archive_commit = data["archive_commit"]
        archive_ref = data["archive_ref"]
        base_id = data["base_id"]
        home_branch = data["home_branch"]
        tx_index_name = data.get("tx_index")

        run_git("cat-file", "-e", f"{archive_commit}^{{commit}}")
        run_git("update-ref", archive_ref, archive_commit)

        if tx_index_name:
            tx_candidate = git_dir / tx_index_name
            if tx_candidate.is_file():
                os.replace(tx_candidate, git_dir / "index")
            else:
                run_git("read-tree", "--reset", archive_commit)
        else:
            run_git("read-tree", "--reset", archive_commit)

        run_git("read-tree", "--reset", "-u", base_id)
        run_git("checkout-index", "-f", "-a")
        run_git("update-ref", f"refs/heads/{home_branch}", base_id)
        run_git("symbolic-ref", "HEAD", f"refs/heads/{home_branch}")
        tx_path.unlink(missing_ok=True)
        recovered = True

    for stale_idx in git_dir.glob("TX_INDEX.*"):
        stale_idx.unlink(missing_ok=True)
    for stale_tmp in git_dir.glob(f"{RECOVERY_TX_FILE}.tmp.*"):
        stale_tmp.unlink(missing_ok=True)
    return recovered


def overlay_commit_onto_worktree(
    run_git: Callable[..., str],
    base_id: str,
    overlay_commit_id: str,
) -> None:
    """Populate the working tree from ``overlay_commit_id`` while keeping index anchored at ``base_id``."""
    run_git("read-tree", "--reset", "-u", overlay_commit_id)
    run_git("checkout-index", "-f", "-a")
    run_git("read-tree", "--reset", base_id)


def read_commit_files(
    run_git: Callable[..., str],
    new_tips: list[str],
    old_tips: list[str],
) -> dict[str, list[str]]:
    """Return touched file paths per newly synced commit using `-z` framing."""
    if not new_tips:
        return {}
    args = [
        "log",
        "--root",
        "-z",
        "--pretty=format:%x02%H%x00",
        "--name-only",
        *new_tips,
    ]
    if old_tips:
        args.extend(["--not", *old_tips])
    raw = run_git(*args, check=False)
    result: dict[str, list[str]] = {}
    for block in raw.split(RECORD_SEPARATOR):
        if not block:
            continue
        parts = block.split(FIELD_SEPARATOR)
        cid = parts[0].strip()
        if not cid:
            continue
        paths = [p.lstrip("\n") for p in parts[1:] if p.lstrip("\n")]
        if paths:
            result[cid] = paths
    return result


def head_file_history(
    run_git: Callable[..., str],
    head: str,
    commit_files_cache: dict[str, set[str]],
) -> FileHistory:
    """Fallback Git walk when `head` is not yet indexed in SQLite."""
    raw = run_git(
        "log",
        "--root",
        "-z",
        "--pretty=format:%x02%H%x00",
        "--name-only",
        head,
        check=False,
    )
    commit_rank: dict[str, int] = {}
    latest_touch_rank: dict[str, int] = {}
    known_files: set[str] = set()
    for rank, block in enumerate(b for b in raw.split(RECORD_SEPARATOR) if b):
        parts = block.split(FIELD_SEPARATOR)
        cid = parts[0].strip()
        if not cid:
            continue
        files = {p.lstrip("\n") for p in parts[1:] if p.lstrip("\n")}
        commit_rank[cid] = rank
        commit_files_cache[cid] = files
        for path in files:
            known_files.add(path)
            latest_touch_rank.setdefault(path, rank)
    return FileHistory(
        head=head,
        commit_rank=commit_rank,
        latest_touch_rank=latest_touch_rank,
        known_files=known_files,
        unique_basenames=build_unique_basenames(known_files),
    )


def worktree_status(
    run_git: Callable[..., str], head: str
) -> tuple[list[str], set[str], set[str]]:
    """Single `git status --porcelain=v1 -z -uall` covering dirty + stale checks."""
    if not head:
        return [], set(), set()
    raw = run_git(
        "status", "--porcelain=v1", "-z", "-uall", check=False, strip=False
    )
    if not raw:
        return [], set(), set()
    tokens = raw.split("\0")
    wt_diff_list: list[str] = []
    untracked_list: list[str] = []
    wt_diff: set[str] = set()
    untracked: set[str] = set()
    index = 0
    total = len(tokens)
    while index < total:
        entry = tokens[index]
        index += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        if xy == "??":
            if path:
                untracked.add(path)
                untracked_list.append(path)
        elif xy != "!!":
            if path:
                wt_diff.add(path)
                wt_diff_list.append(path)
            if ("R" in xy or "C" in xy) and index < total:
                orig = tokens[index]
                index += 1
                if orig:
                    wt_diff.add(orig)
                    wt_diff_list.append(orig)
    dirty_ordered: list[str] = []
    seen: set[str] = set()
    for item in (*wt_diff_list, *untracked_list):
        if item not in seen:
            seen.add(item)
            dirty_ordered.append(item)
    return dirty_ordered, wt_diff, untracked


def mentioned_files(
    root: Path,
    message: str,
    known_files: set[str] | None = None,
    unique_basenames: dict[str, str] | None = None,
) -> set[str]:
    if not message:
        return set()
    found: set[str] = set()
    known = known_files or set()
    basenames = unique_basenames or {}
    for raw in _FILE_TOKEN_RE.findall(message):
        candidate = raw.strip().lstrip("./")
        if not candidate:
            continue
        if ".." in candidate:
            target = (root / candidate).resolve()
            try:
                rel = target.relative_to(root).as_posix()
            except ValueError:
                continue
            if target.is_file() or rel in known:
                found.add(rel)
            elif "/" not in rel and rel in basenames:
                found.add(basenames[rel])
            continue
        rel = posixpath.normpath(candidate)
        if rel in (".", ""):
            continue
        if rel in known or (root / rel).is_file():
            found.add(rel)
        elif "/" not in rel and rel in basenames:
            found.add(basenames[rel])
    return found


def stale_files(
    memory,
    items: list,
    *,
    status: tuple[list[str], set[str], set[str]] | None = None,
) -> dict[str, list[str]]:
    """Map item id -> snapshot or declared/mentioned files that changed since item."""
    drifted: dict[str, list[str]] = {}
    if not items or memory.inspecting() is not None:
        return drifted
    unique_items = [
        item
        for item in {entry.id: entry for entry in items}.values()
        if not item.payload.get("goal")
        and not item.payload.get("guardrail")
        and not (item.payload.get("user") and not item.payload.get("handoff"))
    ]
    if not unique_items:
        return drifted
    head = memory._current_head()
    if not head:
        return drifted
    history = memory._head_file_history(head)
    need_snapshot_ids: list[str] = []
    explicit_by_id: dict[str, set[str]] = {}
    all_explicit: set[str] = set()
    for item in unique_items:
        declared = {
            str(name).strip()
            for name in (item.payload.get("files") or [])
            if str(name).strip()
        }
        mentioned = mentioned_files(
            memory._path,
            item.message,
            history.known_files,
            history.unique_basenames,
        )
        explicit = declared | mentioned
        explicit_by_id[item.id] = explicit
        all_explicit.update(explicit)
        if not (declared or _GLOBAL_DECISION_RE.match((item.message or "").strip())):
            need_snapshot_ids.append(item.id)

    snapshot_by_id = (
        memory._committed_files_many(need_snapshot_ids)
        if need_snapshot_ids
        else {}
    )
    item_files: dict[str, set[str]] = {}
    need_snapshot_set = set(need_snapshot_ids)
    for item in unique_items:
        explicit = explicit_by_id[item.id]
        files = (
            (snapshot_by_id.get(item.id, set()) | explicit)
            if item.id in need_snapshot_set
            else explicit
        )
        if files:
            item_files[item.id] = files
    if not item_files:
        return drifted

    _, wt_diff, untracked = (
        status if status is not None else worktree_status(memory._run, head)
    )
    if all_explicit:
        for rel in all_explicit:
            if (
                rel not in history.known_files
                and rel not in wt_diff
                and rel not in untracked
                and (memory._path / rel).is_file()
            ):
                untracked = set(untracked)
                untracked.add(rel)

    dirty_now = wt_diff | untracked
    commit_rank = history.commit_rank
    latest_touch = history.latest_touch_rank
    for item_id, files in item_files.items():
        rank = commit_rank.get(item_id)
        if rank is not None:
            changed = sorted(
                f
                for f in files
                if f in dirty_now or latest_touch.get(f, rank) < rank
            )
        else:
            later = {
                name.strip()
                for name in memory._run(
                    "diff", "--name-only", item_id, "--", *sorted(files), check=False
                ).splitlines()
                if name.strip()
            }
            changed = sorted(files & (later | untracked))
        if changed:
            drifted[item_id] = changed
    return drifted
