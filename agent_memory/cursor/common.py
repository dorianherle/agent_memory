from __future__ import annotations

import os
import sys
import threading
from collections import OrderedDict
from pathlib import Path

from agent_memory.core import HIDDEN_DIR, MARKER, Memory

ENV_ROOT = "AGENT_MEMORY_ROOT"
_CACHE_CAP = 4

_resolved_root: Path | None = None
_cred_mtimes: dict[Path, tuple[int, int]] = {}
_shared_lock = threading.RLock()
_shared_memories: OrderedDict[Path, tuple[int, Memory]] = OrderedDict()


def _usable_root(raw: str | None) -> Path | None:
    if not raw:
        return None
    text = raw.strip()
    if "${" in text or text.startswith("$"):
        return None
    path = Path(text).expanduser()
    try:
        return path.resolve()
    except OSError:
        return None


def resolve_root(
    argv: list[str] | None = None,
    *,
    fallback_root: str | Path | None = None,
) -> Path:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--root" in args:
        index = args.index("--root")
        if index + 1 < len(args):
            root = _usable_root(args[index + 1])
            if root is not None:
                return root
    for arg in args:
        if arg.startswith("--root="):
            root = _usable_root(arg.split("=", 1)[1])
            if root is not None:
                return root
    root = _usable_root(os.environ.get(ENV_ROOT))
    if root is not None:
        return root
    if fallback_root is not None:
        root = _usable_root(str(fallback_root))
        if root is not None:
            return root
    return Path.cwd().resolve()


def remember_root(argv: list[str] | None = None, *, fallback_root: str | None = None) -> Path:
    global _resolved_root
    _resolved_root = resolve_root(argv, fallback_root=fallback_root)
    return _resolved_root


def _strip_root_argv() -> None:
    args = sys.argv[1:]
    cleaned = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == "--root":
            skip = True
            continue
        if arg.startswith("--root="):
            continue
        cleaned.append(arg)
    sys.argv = [sys.argv[0], *cleaned]


def memory_root(
    argv: list[str] | None = None,
    *,
    fallback_root: str | Path | None = None,
) -> Path:
    if argv is None and _resolved_root is not None:
        return _resolved_root
    return resolve_root(argv, fallback_root=fallback_root)


def _stat_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def ensure_credentials_loaded(root: Path) -> None:
    cred = root / HIDDEN_DIR / "credentials.env"
    dotenv = root / ".env"
    stamp = (_stat_mtime_ns(cred), _stat_mtime_ns(dotenv))
    if _cred_mtimes.get(root) == stamp and (
        os.environ.get("GEMINI_API_KEY") or stamp == (-1, -1)
    ):
        return
    from agent_memory.cursor.install import apply_credentials_env

    apply_credentials_env(root)
    _cred_mtimes[root] = stamp


def get_memory(*, fallback_root: str | Path | None = None) -> Memory:
    root = memory_root(fallback_root=fallback_root)
    ensure_credentials_loaded(root)
    return Memory(root)


def get_shared_memory(*, fallback_root: str | Path | None = None) -> Memory:
    """Return a warm process-cached `Memory` instance for long-lived servers."""
    root = memory_root(fallback_root=fallback_root)
    ensure_credentials_loaded(root)
    marker = root / HIDDEN_DIR / MARKER
    with _shared_lock:
        cached = _shared_memories.get(root)
        if cached is not None:
            cached_ino, mem = cached
            try:
                cur_ino = marker.stat().st_ino
                db_ok = mem._catalog is not None and mem._catalog.path.is_file()
            except OSError:
                cur_ino = -1
                db_ok = False
            if cur_ino == cached_ino and db_ok:
                _shared_memories.move_to_end(root)
                return mem
            _shared_memories.pop(root, None)
            mem.close()

        mem = Memory(root)
        try:
            ino = marker.stat().st_ino
        except OSError:
            ino = 0
        _shared_memories[root] = (ino, mem)
        while len(_shared_memories) > _CACHE_CAP:
            _, (_, evicted) = _shared_memories.popitem(last=False)
            evicted.close()
        return mem
