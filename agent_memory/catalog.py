import hashlib
import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path

from agent_memory.git_ops import FileHistory, build_unique_basenames
from agent_memory.vector_store import VectorStoreMixin, _chunks, locked, vector_bytes

__all__ = [
    "CATALOG_FILE",
    "Catalog",
    "canonical_context_hash",
    "canonical_document",
    "content_hash",
    "locked",
    "normalize_label",
    "vector_bytes",
]

CATALOG_FILE = "catalog.sqlite3"
SCHEMA_VERSION = 8
_HEX_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_FTS_STOP = frozenset(
    "a an and are as at be by can do for from has have how in into is it its "
    "may of on or our should so such than that the their them then there these "
    "they this to was we were what when where which who will with would".split()
)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def normalize_label(text: str | None) -> str:
    return " ".join((text or "").strip().split()).casefold()


def canonical_context_hash(context) -> tuple[str, str]:
    """Return ``(sha256_hex_or_empty, short_display_label)`` for an evaluation context."""
    if context is None:
        return "", ""
    if isinstance(context, str):
        cleaned = " ".join(context.strip().split())
        if not cleaned:
            return "", ""
        return content_hash(cleaned), cleaned[:160]
    serialized = json.dumps(context, sort_keys=True, separators=(",", ":"))
    if not serialized or serialized in ("{}", "null", '""'):
        return "", ""
    return content_hash(serialized), serialized[:160]


def canonical_document(message: str, payload: dict) -> str:
    if payload.get("user") or payload.get("auto"):
        message = message.strip().split("\n", 1)[0].strip()
        if len(message) > 100:
            message = message[:99].rstrip() + "…"
    metadata = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return f"{message}\nMetadata: {metadata}"


def _payload_flags(payload: dict) -> tuple[int, int, int]:
    is_goal = int(payload.get("goal") is True or payload.get("role") == "goal")
    is_guardrail = int(
        payload.get("guardrail") is True or payload.get("role") == "guardrail"
    )
    is_transcript = int(
        bool(
            payload.get("auto")
            or (payload.get("user") and not payload.get("handoff"))
            or (payload.get("subagent") and payload.get("event") == "start")
        )
    )
    return is_transcript, is_goal, is_guardrail


class Catalog(VectorStoreMixin):
    def __init__(self, git_dir: Path) -> None:
        self.path = git_dir / CATALOG_FILE
        self.lock = threading.RLock()
        self.owner = uuid.uuid4().hex
        self.connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=30000")
        self._create_schema()

    def _create_schema(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            existing = self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memories'"
            ).fetchone()
            if existing is not None:
                return
        if version != SCHEMA_VERSION:
            self.connection.execute("PRAGMA foreign_keys=OFF")
            self.connection.execute("DROP TABLE IF EXISTS memory_fts")
            names = [
                row["name"]
                for row in self.connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            for name in names:
                if name != "embeddings":
                    self.connection.execute(f'DROP TABLE IF EXISTS "{name}"')
            self.connection.execute("PRAGMA foreign_keys=ON")
            for stale in self.path.parent.glob("vectors-*"):
                stale.unlink()
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS contents (
                id INTEGER PRIMARY KEY,
                hash TEXT NOT NULL UNIQUE,
                text TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                tree_id TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL,
                payload TEXT NOT NULL,
                committed_us INTEGER NOT NULL,
                sequence INTEGER NOT NULL UNIQUE,
                content_id INTEGER NOT NULL REFERENCES contents(id),
                kind TEXT NOT NULL DEFAULT 'put',
                target_id TEXT,
                is_transcript INTEGER NOT NULL DEFAULT 0,
                is_goal INTEGER NOT NULL DEFAULT 0,
                is_guardrail INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS memories_content_idx
                ON memories(content_id);
            CREATE INDEX IF NOT EXISTS memories_target_idx
                ON memories(target_id) WHERE target_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS experiments (
                memory_id TEXT PRIMARY KEY REFERENCES memories(id),
                base_id TEXT,
                tree_id TEXT NOT NULL DEFAULT '',
                context_hash TEXT NOT NULL DEFAULT '',
                context_label TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                is_checkpoint INTEGER NOT NULL DEFAULT 0,
                is_baseline INTEGER NOT NULL DEFAULT 0,
                verified INTEGER NOT NULL DEFAULT 0,
                evidence TEXT,
                tried TEXT,
                norm_tried TEXT,
                exhausted INTEGER NOT NULL DEFAULT 0,
                resumed_from TEXT,
                backtracked_from TEXT,
                committed_us INTEGER NOT NULL,
                sequence INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS experiments_base_idx
                ON experiments(base_id, outcome, sequence);
            CREATE INDEX IF NOT EXISTS experiments_fingerprint_idx
                ON experiments(base_id, tree_id, context_hash, outcome);
            CREATE TABLE IF NOT EXISTS checkpoint_alternatives (
                checkpoint_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                label TEXT NOT NULL,
                norm_label TEXT NOT NULL,
                source_memory_id TEXT NOT NULL,
                PRIMARY KEY (checkpoint_id, norm_label)
            );
            CREATE INDEX IF NOT EXISTS checkpoint_alternatives_order_idx
                ON checkpoint_alternatives(checkpoint_id, position);
            CREATE TABLE IF NOT EXISTS checkpoint_exhaustions (
                checkpoint_id TEXT NOT NULL,
                norm_label TEXT NOT NULL,
                label TEXT NOT NULL,
                source_memory_id TEXT NOT NULL,
                PRIMARY KEY (checkpoint_id, norm_label, source_memory_id)
            );
            CREATE TABLE IF NOT EXISTS parents (
                child_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                parent_id TEXT NOT NULL,
                PRIMARY KEY (child_id, position)
            );
            CREATE TABLE IF NOT EXISTS refs (
                name TEXT PRIMARY KEY,
                tip_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ref_memories (
                ref_name TEXT NOT NULL,
                memory_id TEXT NOT NULL,
                PRIMARY KEY (ref_name, memory_id)
            );
            CREATE INDEX IF NOT EXISTS ref_memories_memory_idx
                ON ref_memories(memory_id);
            CREATE TABLE IF NOT EXISTS memory_covers (
                summary_id TEXT NOT NULL,
                covered_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (summary_id, position)
            );
            CREATE INDEX IF NOT EXISTS memory_covers_covered_idx
                ON memory_covers(covered_id);
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY,
                path TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS commit_files (
                sequence INTEGER NOT NULL,
                file_id INTEGER NOT NULL REFERENCES files(id),
                PRIMARY KEY (sequence, file_id)
            );
            CREATE TABLE IF NOT EXISTS payload_fields (
                memory_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (memory_id, key)
            );
            CREATE INDEX IF NOT EXISTS payload_lookup
                ON payload_fields(key, value);
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                memory_id UNINDEXED,
                message
            );
            CREATE TABLE IF NOT EXISTS embeddings (
                provider TEXT NOT NULL,
                purpose TEXT NOT NULL,
                input_hash TEXT NOT NULL,
                text TEXT NOT NULL DEFAULT '',
                dimensions INTEGER NOT NULL,
                vector BLOB NOT NULL,
                PRIMARY KEY (provider, purpose, input_hash)
            );
            CREATE TABLE IF NOT EXISTS embedding_jobs (
                provider TEXT NOT NULL,
                purpose TEXT NOT NULL,
                input_hash TEXT NOT NULL,
                text TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending',
                claimed_us INTEGER,
                owner TEXT,
                error TEXT,
                PRIMARY KEY (provider, purpose, input_hash)
            );
            """
        )
        self.connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.connection.commit()

    @locked
    def close(self) -> None:
        self.connection.close()

    def __del__(self) -> None:
        try:
            self.connection.close()
        except Exception:
            pass

    @locked
    def known_refs(self) -> dict[str, str]:
        rows = self.connection.execute("SELECT name, tip_id FROM refs").fetchall()
        return {row["name"]: row["tip_id"] for row in rows}

    @locked
    def resolve_prefix(self, prefix: str) -> str | None:
        """Resolve an exact SHA or unique hex prefix via the `memories(id)` PK."""
        if not prefix or not _HEX_PREFIX_RE.match(prefix):
            return None
        lo = prefix.lower()
        if len(lo) == 40:
            row = self.connection.execute(
                "SELECT id FROM memories WHERE id = ?", (lo,)
            ).fetchone()
            return row["id"] if row else None
        rows = self.connection.execute(
            "SELECT id FROM memories WHERE id >= ? AND id < ? LIMIT 2",
            (lo, lo + "g"),
        ).fetchall()
        return rows[0]["id"] if len(rows) == 1 else None

    @locked
    def add_memories(
        self,
        records: list[dict],
        touched_files: dict[str, list[str]] | None = None,
    ) -> None:
        if not records:
            return
        touched_files = touched_files or {}
        file_id_cache: dict[str, int] = {}
        with self.connection:
            sequence = self.connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM memories"
            ).fetchone()[0]
            for record in records:
                payload = record["payload"]
                document = canonical_document(record["message"], payload)
                digest = content_hash(document)
                self.connection.execute(
                    "INSERT OR IGNORE INTO contents(hash, text) VALUES (?, ?)",
                    (digest, document),
                )
                content_id = self.connection.execute(
                    "SELECT id FROM contents WHERE hash = ?", (digest,)
                ).fetchone()["id"]
                is_transcript, is_goal, is_guardrail = _payload_flags(payload)
                next_seq = sequence + 1
                tree_id = str(record.get("tree_id") or "")
                committed_us = int(record["datetime"].timestamp() * 1_000_000)
                cur = self.connection.execute(
                    """
                    INSERT OR IGNORE INTO memories(
                        id, tree_id, message, payload, committed_us, sequence,
                        content_id, kind, target_id,
                        is_transcript, is_goal, is_guardrail
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["id"],
                        tree_id,
                        record["message"],
                        json.dumps(payload, sort_keys=True),
                        committed_us,
                        next_seq,
                        content_id,
                        record["kind"],
                        record["target_id"],
                        is_transcript,
                        is_goal,
                        is_guardrail,
                    ),
                )
                if not cur.rowcount:
                    continue
                sequence = next_seq
                mem_rowid = cur.lastrowid
                mem_id = record["id"]

                raw_outcome = payload.get("outcome")
                is_checkpoint = int(bool(payload.get("checkpoint")))
                if raw_outcome in ("accepted", "rejected", "suspended") or is_checkpoint:
                    eff_outcome = (
                        raw_outcome
                        if raw_outcome in ("accepted", "rejected", "suspended")
                        else "accepted"
                    )
                    base_id = str(payload["base_id"]).strip() if payload.get("base_id") else None
                    ctx_hash, ctx_label = canonical_context_hash(payload.get("context"))
                    ev_raw = payload.get("evidence")
                    evidence = (
                        str(ev_raw).strip()
                        if isinstance(ev_raw, str) and str(ev_raw).strip()
                        else None
                    )
                    tried_raw = payload.get("tried")
                    tried = (
                        str(tried_raw).strip()
                        if isinstance(tried_raw, str) and str(tried_raw).strip()
                        else None
                    )
                    norm_tried = normalize_label(tried) if tried else None
                    exhausted = int(bool(payload.get("exhausted")))
                    is_baseline = int(bool(payload.get("baseline")))
                    verified = int(bool(payload.get("verified")))
                    resumed_from = (
                        str(payload["resumed_from"]).strip()
                        if payload.get("resumed_from")
                        else None
                    )
                    backtracked_from = (
                        str(payload["backtracked_from"]).strip()
                        if payload.get("backtracked_from")
                        else None
                    )
                    self.connection.execute(
                        """
                        INSERT OR REPLACE INTO experiments(
                            memory_id, base_id, tree_id, context_hash, context_label,
                            outcome, is_checkpoint, is_baseline, verified, evidence,
                            tried, norm_tried, exhausted, resumed_from, backtracked_from,
                            committed_us, sequence
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mem_id,
                            base_id,
                            tree_id,
                            ctx_hash,
                            ctx_label,
                            eff_outcome,
                            is_checkpoint,
                            is_baseline,
                            verified,
                            evidence,
                            tried,
                            norm_tried,
                            exhausted,
                            resumed_from,
                            backtracked_from,
                            committed_us,
                            sequence,
                        ),
                    )
                    if exhausted and base_id and norm_tried and tried:
                        self.connection.execute(
                            """
                            INSERT OR IGNORE INTO checkpoint_exhaustions(
                                checkpoint_id, norm_label, label, source_memory_id
                            ) VALUES (?, ?, ?, ?)
                            """,
                            (base_id, norm_tried, tried, mem_id),
                        )
                else:
                    eff_outcome = ""
                    base_id = str(payload["base_id"]).strip() if payload.get("base_id") else None

                raw_alts = payload.get("alternatives")
                if isinstance(raw_alts, list) and raw_alts:
                    alt_cp = (
                        mem_id
                        if (is_checkpoint or eff_outcome == "accepted")
                        else (payload.get("checkpoint_id") or base_id)
                    )
                    if alt_cp:
                        base_pos = self.connection.execute(
                            "SELECT COALESCE(MAX(position), -1) + 1 FROM checkpoint_alternatives WHERE checkpoint_id = ?",
                            (str(alt_cp),),
                        ).fetchone()[0]
                        offset = 0
                        for entry in raw_alts:
                            label = str(entry or "").strip()
                            norm = normalize_label(label)
                            if not norm:
                                continue
                            ins = self.connection.execute(
                                """
                                INSERT OR IGNORE INTO checkpoint_alternatives(
                                    checkpoint_id, position, label, norm_label, source_memory_id
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (str(alt_cp), base_pos + offset, label, norm, mem_id),
                            )
                            if ins.rowcount:
                                offset += 1

                raw_exhaust = payload.get("exhaust")
                if isinstance(raw_exhaust, list) and raw_exhaust:
                    ex_cp = (
                        payload.get("exhaust_at")
                        or base_id
                        or (mem_id if is_checkpoint else None)
                    )
                    if ex_cp:
                        for entry in raw_exhaust:
                            label = str(entry or "").strip()
                            norm = normalize_label(label)
                            if not norm:
                                continue
                            self.connection.execute(
                                """
                                INSERT OR IGNORE INTO checkpoint_exhaustions(
                                    checkpoint_id, norm_label, label, source_memory_id
                                ) VALUES (?, ?, ?, ?)
                                """,
                                (str(ex_cp), norm, label, mem_id),
                            )
                if record["parents"]:
                    self.connection.executemany(
                        "INSERT INTO parents VALUES (?, ?, ?)",
                        [
                            (mem_id, pos, parent)
                            for pos, parent in enumerate(record["parents"])
                        ],
                    )
                covers = payload.get("covers")
                if isinstance(covers, list) and covers:
                    self.connection.executemany(
                        "INSERT OR IGNORE INTO memory_covers VALUES (?, ?, ?)",
                        [
                            (mem_id, str(cid), pos)
                            for pos, cid in enumerate(covers)
                        ],
                    )
                fields = [
                    (mem_id, key, json.dumps(value, sort_keys=True))
                    for key, value in payload.items()
                    if key != "covers"
                ]
                if fields:
                    self.connection.executemany(
                        "INSERT INTO payload_fields VALUES (?, ?, ?)",
                        fields,
                    )
                self.connection.execute(
                    "INSERT INTO memory_fts(rowid, memory_id, message) VALUES (?, ?, ?)",
                    (mem_rowid, mem_id, record["message"]),
                )
                paths = touched_files.get(mem_id)
                if paths:
                    file_ids: list[int] = []
                    for path in dict.fromkeys(paths):
                        fid = file_id_cache.get(path)
                        if fid is None:
                            self.connection.execute(
                                "INSERT OR IGNORE INTO files(path) VALUES (?)",
                                (path,),
                            )
                            fid = self.connection.execute(
                                "SELECT id FROM files WHERE path = ?", (path,)
                            ).fetchone()["id"]
                            file_id_cache[path] = fid
                        file_ids.append(fid)
                    self.connection.executemany(
                        "INSERT OR IGNORE INTO commit_files(sequence, file_id) VALUES (?, ?)",
                        [(sequence, fid) for fid in file_ids],
                    )

    @locked
    def update_refs(self, refs: dict[str, str]) -> None:
        old = self.known_refs()
        changed = [name for name, tip in refs.items() if old.get(name) != tip]
        removed = set(old) - set(refs)
        if not changed and not removed:
            return
        with self.connection:
            for name in changed:
                new_tip = refs[name]
                old_tip = old.get(name)
                self.connection.execute(
                    "INSERT OR REPLACE INTO refs(name, tip_id) VALUES (?, ?)",
                    (name, new_tip),
                )
                if old_tip:
                    parents = [
                        row["parent_id"]
                        for row in self.connection.execute(
                            "SELECT parent_id FROM parents WHERE child_id = ?",
                            (new_tip,),
                        ).fetchall()
                    ]
                    if parents == [old_tip]:
                        self.connection.execute(
                            "INSERT OR IGNORE INTO ref_memories(ref_name, memory_id) VALUES (?, ?)",
                            (name, new_tip),
                        )
                        continue
                self.connection.execute(
                    "DELETE FROM ref_memories WHERE ref_name = ?", (name,)
                )
                self.connection.execute(
                    """
                    WITH RECURSIVE reachable(id) AS (
                        VALUES (?)
                        UNION
                        SELECT parents.parent_id
                        FROM parents JOIN reachable ON parents.child_id = reachable.id
                    )
                    INSERT OR IGNORE INTO ref_memories(ref_name, memory_id)
                    SELECT ?, reachable.id
                    FROM reachable JOIN memories ON memories.id = reachable.id
                    """,
                    (new_tip, name),
                )
            for name in removed:
                self.connection.execute("DELETE FROM refs WHERE name = ?", (name,))
                self.connection.execute(
                    "DELETE FROM ref_memories WHERE ref_name = ?", (name,)
                )

    @locked
    def memory_count(self) -> int:
        return self.connection.execute("SELECT COUNT(*) FROM memories").fetchone()[0]

    def _scope(self, branch: str | None) -> tuple[str, list]:
        if branch is None:
            return "", []
        return (
            "JOIN ref_memories scope ON scope.memory_id = memories.id "
            "AND scope.ref_name = ? ",
            [branch],
        )

    @locked
    def select(
        self,
        *,
        branch: str | None,
        ids: list[str] | None = None,
        text: str | None = None,
        payload: dict | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_historical: bool = False,
        exclude_transcript: bool = False,
        keep_directives: bool = False,
        exclude_covered: bool = False,
        exclude_ids: list[str] | set[str] | None = None,
        limit: int | None = None,
        fts_query: str | None = None,
        sequence_order: bool = False,
    ) -> list[sqlite3.Row]:
        if ids == []:
            return []
        scope_sql, values = self._scope(branch)
        where = ["memories.kind != 'delete'"]
        if branch is None:
            where.append(
                "EXISTS (SELECT 1 FROM ref_memories reachable "
                "WHERE reachable.memory_id = memories.id)"
            )
        if not include_historical:
            if branch is None:
                where.append(
                    """
                    EXISTS (
                        SELECT 1 FROM ref_memories target_scope
                        WHERE target_scope.memory_id = memories.id
                          AND NOT EXISTS (
                              SELECT 1 FROM memories effects
                              JOIN ref_memories effects_scope
                                ON effects_scope.memory_id = effects.id
                               AND effects_scope.ref_name = target_scope.ref_name
                              WHERE effects.target_id = memories.id
                                AND effects.kind IN ('delete', 'supersede')
                          )
                    )
                    """
                )
            else:
                values.append(branch)
                where.append(
                    """
                    NOT EXISTS (
                        SELECT 1 FROM memories effects
                        JOIN ref_memories effects_scope
                          ON effects_scope.memory_id = effects.id
                         AND effects_scope.ref_name = ?
                        WHERE effects.target_id = memories.id
                          AND effects.kind IN ('delete', 'supersede')
                    )
                    """
                )
        if exclude_transcript:
            if keep_directives:
                where.append(
                    "(memories.is_transcript = 0 OR memories.is_goal = 1 OR memories.is_guardrail = 1)"
                )
            else:
                where.append("memories.is_transcript = 0")
        if exclude_covered and branch is not None:
            values.append(branch)
            where.append(
                """
                NOT EXISTS (
                    SELECT 1 FROM memory_covers mc
                    JOIN ref_memories cover_scope
                      ON cover_scope.memory_id = mc.summary_id
                     AND cover_scope.ref_name = ?
                    WHERE mc.covered_id = memories.id
                )
                """
            )
        if ids is not None:
            where.append(f"memories.id IN ({','.join('?' for _ in ids)})")
            values.extend(ids)
        if exclude_ids:
            excluded_list = sorted(exclude_ids)
            where.append(f"memories.id NOT IN ({','.join('?' for _ in excluded_list)})")
            values.extend(excluded_list)
        if text is not None:
            where.append("instr(lower(memories.message), lower(?)) > 0")
            values.append(text)
        if since is not None:
            where.append("memories.committed_us >= ?")
            values.append(int(since.timestamp() * 1_000_000))
        if until is not None:
            where.append("memories.committed_us <= ?")
            values.append(int(until.timestamp() * 1_000_000))
        for key, value in (payload or {}).items():
            if key == "covers":
                where.append(
                    "instr(memories.payload, '\"covers\":') > 0"
                )
                continue
            where.append(
                "EXISTS (SELECT 1 FROM payload_fields fields "
                "WHERE fields.memory_id = memories.id "
                "AND fields.key = ? AND fields.value = ?)"
            )
            values.extend([key, json.dumps(value, sort_keys=True)])
        search_join = ""
        search_rank = ""
        ordering = "memories.committed_us DESC, memories.sequence DESC"
        if sequence_order:
            ordering = "memories.sequence DESC"
        if fts_query is not None:
            raw_words = re.findall(r"\w+", fts_query)
            expanded: list[str] = []
            for token in raw_words:
                expanded.append(token)
                if "_" in token:
                    expanded.extend(part for part in token.split("_") if part)
            words = [w for w in expanded if w.lower() not in _FTS_STOP] or expanded
            if not words:
                token = fts_query.strip()
                if not token:
                    return []
                where.append("instr(lower(memories.message), lower(?)) > 0")
                values.append(token)
                search_rank = ", 0.0 AS fts_rank "
            else:
                where.append("memory_fts MATCH ?")
                values.append(" OR ".join(f'"{word}"' for word in dict.fromkeys(words)))
                search_join = "JOIN memory_fts ON memory_fts.rowid = memories.rowid "
                search_rank = ", bm25(memory_fts) AS fts_rank "
                ordering = "fts_rank ASC, " + ordering
        sql = (
            "SELECT memories.*, contents.hash AS content_hash, contents.text AS document "
            f"{search_rank}"
            "FROM memories JOIN contents ON contents.id = memories.content_id "
            f"{search_join}{scope_sql}WHERE {' AND '.join(where)} "
            f"ORDER BY {ordering}"
        )
        if limit is not None:
            sql += " LIMIT ?"
            values.append(limit)
        return self.connection.execute(sql, values).fetchall()

    @locked
    def state(self, branch: str) -> list[sqlite3.Row]:
        return self.connection.execute(
            """
            SELECT memories.*
            FROM memories
            JOIN ref_memories scope ON scope.memory_id = memories.id
                AND scope.ref_name = ?
            WHERE memories.kind != 'delete'
              AND NOT EXISTS (
                  SELECT 1 FROM memory_covers mc
                  JOIN ref_memories cover_scope
                    ON cover_scope.memory_id = mc.summary_id
                   AND cover_scope.ref_name = ?
                  WHERE mc.covered_id = memories.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM memories effects
                  JOIN ref_memories effects_scope
                    ON effects_scope.memory_id = effects.id
                   AND effects_scope.ref_name = ?
                  WHERE effects.target_id = memories.id
                    AND effects.kind IN ('delete', 'supersede')
              )
            ORDER BY memories.committed_us ASC, memories.sequence ASC
            """,
            (branch, branch, branch),
        ).fetchall()

    @locked
    def get(self, item_id: str) -> sqlite3.Row | None:
        return self.connection.execute(
            """
            SELECT memories.*, contents.hash AS content_hash, contents.text AS document
            FROM memories JOIN contents ON contents.id = memories.content_id
            WHERE memories.id = ?
            """,
            (item_id,),
        ).fetchone()

    @locked
    def get_many(self, item_ids: list[str]) -> dict[str, sqlite3.Row]:
        if not item_ids:
            return {}
        unique = list(dict.fromkeys(item_ids))
        result: dict[str, sqlite3.Row] = {}
        for chunk in _chunks(unique):
            rows = self.connection.execute(
                f"SELECT memories.* FROM memories WHERE memories.id IN ({','.join('?' for _ in chunk)})",
                chunk,
            ).fetchall()
            for row in rows:
                result[row["id"]] = row
        return result

    @locked
    def committed_files_many(self, item_ids: list[str]) -> dict[str, set[str]]:
        if not item_ids:
            return {}
        unique = list(dict.fromkeys(item_ids))
        result: dict[str, set[str]] = {cid: set() for cid in unique}
        for chunk in _chunks(unique):
            rows = self.connection.execute(
                f"""
                SELECT memories.id, files.path
                FROM memories
                JOIN commit_files ON commit_files.sequence = memories.sequence
                JOIN files ON files.id = commit_files.file_id
                WHERE memories.id IN ({','.join('?' for _ in chunk)})
                """,
                chunk,
            ).fetchall()
            for row in rows:
                result[row["id"]].add(row["path"])
        return result

    @locked
    def file_history(self, head: str) -> FileHistory | None:
        """Build `FileHistory` for `head` purely in SQLite (`O(C + F)`)."""
        exists = self.connection.execute(
            "SELECT 1 FROM memories WHERE id = ?", (head,)
        ).fetchone()
        if exists is None:
            return None
        rank_rows = self.connection.execute(
            """
            WITH RECURSIVE chain(id, depth) AS (
                VALUES (?, 0)
                UNION ALL
                SELECT parents.parent_id, chain.depth + 1
                FROM chain JOIN parents ON parents.child_id = chain.id
            )
            SELECT chain.id, MIN(chain.depth) AS rank
            FROM chain
            GROUP BY chain.id
            """,
            (head,),
        ).fetchall()
        commit_rank = {row["id"]: int(row["rank"]) for row in rank_rows}
        file_rows = self.connection.execute(
            """
            WITH RECURSIVE chain(id, depth) AS (
                VALUES (?, 0)
                UNION ALL
                SELECT parents.parent_id, chain.depth + 1
                FROM chain JOIN parents ON parents.child_id = chain.id
            ),
            ranked AS (
                SELECT chain.id, MIN(chain.depth) AS rank
                FROM chain
                GROUP BY chain.id
            )
            SELECT files.path, MIN(ranked.rank) AS newest_rank
            FROM ranked
            JOIN memories ON memories.id = ranked.id
            JOIN commit_files ON commit_files.sequence = memories.sequence
            JOIN files ON files.id = commit_files.file_id
            GROUP BY files.id
            """,
            (head,),
        ).fetchall()
        latest_touch_rank = {
            row["path"]: int(row["newest_rank"]) for row in file_rows
        }
        known_files = set(latest_touch_rank)
        return FileHistory(
            head=head,
            commit_rank=commit_rank,
            latest_touch_rank=latest_touch_rank,
            known_files=known_files,
            unique_basenames=build_unique_basenames(known_files),
        )

    @locked
    def fts(
        self,
        query: str,
        limit: int,
        *,
        branch: str | None = None,
        **filters,
    ) -> list[tuple[str, float]]:
        rows = self.select(branch=branch, fts_query=query, limit=limit, **filters)
        return [(row["id"], -float(row["fts_rank"])) for row in rows]

    def _not_deleted_sql(self, alias: str = "memories") -> str:
        return (
            f"NOT EXISTS ("
            f"SELECT 1 FROM memories del "
            f"WHERE del.target_id = {alias}.id "
            f"AND del.kind IN ('delete', 'supersede')"
            f")"
        )

    @locked
    def has_experiments(self) -> bool:
        row = self.connection.execute(
            f"""
            SELECT 1
            FROM experiments
            JOIN memories ON memories.id = experiments.memory_id
            WHERE memories.kind != 'delete'
              AND {self._not_deleted_sql('memories')}
            LIMIT 1
            """
        ).fetchone()
        return row is not None

    @locked
    def global_directives(self) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
        """Return ``(latest_goal, active_guardrails)`` across reachable refs so rollbacks keep directives."""
        goal = self.connection.execute(
            f"""
            SELECT memories.*
            FROM memories
            WHERE memories.is_goal = 1
              AND memories.kind != 'delete'
              AND EXISTS (SELECT 1 FROM ref_memories rm WHERE rm.memory_id = memories.id)
              AND {self._not_deleted_sql('memories')}
            ORDER BY memories.committed_us DESC, memories.sequence DESC
            LIMIT 1
            """
        ).fetchone()
        guardrails = self.connection.execute(
            f"""
            SELECT memories.*
            FROM memories
            WHERE memories.is_guardrail = 1
              AND memories.kind != 'delete'
              AND EXISTS (SELECT 1 FROM ref_memories rm WHERE rm.memory_id = memories.id)
              AND {self._not_deleted_sql('memories')}
            ORDER BY memories.committed_us DESC, memories.sequence DESC
            """
        ).fetchall()
        return goal, guardrails

    @locked
    def checkpoint_chain(self, branch: str) -> list[sqlite3.Row]:
        """Return ordered accepted checkpoints reachable on ``branch`` (oldest first)."""
        return self.connection.execute(
            f"""
            SELECT memories.*, experiments.base_id, experiments.evidence,
                   experiments.tried, experiments.norm_tried, experiments.is_baseline,
                   experiments.verified, experiments.context_hash, experiments.context_label
            FROM experiments
            JOIN memories ON memories.id = experiments.memory_id
            JOIN ref_memories scope ON scope.memory_id = memories.id
                AND scope.ref_name = ?
            WHERE experiments.is_checkpoint = 1
              AND experiments.outcome = 'accepted'
              AND memories.kind != 'delete'
              AND {self._not_deleted_sql('memories')}
            ORDER BY memories.committed_us ASC, memories.sequence ASC
            """,
            (branch,),
        ).fetchall()

    @locked
    def rejected_for_checkpoint(self, base_id: str) -> list[dict]:
        """Return deduplicated cross-branch ``rejected`` experiments anchored to ``base_id``."""
        rows = self.connection.execute(
            f"""
            SELECT memories.id, memories.message, memories.payload, memories.committed_us,
                   experiments.tree_id, experiments.context_hash, experiments.context_label,
                   experiments.evidence, experiments.tried, experiments.norm_tried,
                   experiments.exhausted, experiments.backtracked_from, experiments.sequence
            FROM experiments
            JOIN memories ON memories.id = experiments.memory_id
            WHERE experiments.base_id = ?
              AND experiments.outcome = 'rejected'
              AND memories.kind != 'delete'
              AND EXISTS (SELECT 1 FROM ref_memories rm WHERE rm.memory_id = memories.id)
              AND {self._not_deleted_sql('memories')}
            ORDER BY experiments.sequence ASC
            """,
            (base_id,),
        ).fetchall()
        by_key: dict[tuple[str, str, str, str], dict] = {}
        ordered_keys: list[tuple[str, str, str, str]] = []
        for r in rows:
            headline = normalize_label((r["message"] or "").split("\n", 1)[0])
            dedupe_key = (
                r["tree_id"] or "",
                r["context_hash"] or "",
                r["norm_tried"] or "",
                headline if not r["tree_id"] else "",
            )
            entry = {
                "id": r["id"],
                "message": r["message"],
                "tree_id": r["tree_id"],
                "context_hash": r["context_hash"],
                "context_label": r["context_label"],
                "evidence": r["evidence"],
                "tried": r["tried"],
                "norm_tried": r["norm_tried"],
                "exhausted": bool(r["exhausted"]),
                "backtracked_from": r["backtracked_from"],
                "sequence": r["sequence"],
                "repeat_count": 1,
            }
            if dedupe_key in by_key:
                prev = by_key[dedupe_key]
                entry["repeat_count"] = prev["repeat_count"] + 1
                if not entry["evidence"] and prev["evidence"]:
                    entry["evidence"] = prev["evidence"]
                if not entry["exhausted"] and prev["exhausted"]:
                    entry["exhausted"] = True
                by_key[dedupe_key] = entry
            else:
                by_key[dedupe_key] = entry
                ordered_keys.append(dedupe_key)
        return [by_key[k] for k in ordered_keys]

    @locked
    def suspended_for_checkpoint(self, base_id: str) -> list[dict]:
        """Return unresolved cross-branch ``suspended`` experiments anchored to ``base_id`` (newest first)."""
        rows = self.connection.execute(
            f"""
            SELECT memories.id, memories.message, memories.committed_us,
                   experiments.tree_id, experiments.context_hash, experiments.context_label,
                   experiments.tried, experiments.norm_tried, experiments.sequence
            FROM experiments
            JOIN memories ON memories.id = experiments.memory_id
            WHERE experiments.base_id = ?
              AND experiments.outcome = 'suspended'
              AND memories.kind != 'delete'
              AND EXISTS (SELECT 1 FROM ref_memories rm WHERE rm.memory_id = memories.id)
              AND {self._not_deleted_sql('memories')}
              AND NOT EXISTS (
                  SELECT 1 FROM experiments later
                  JOIN memories lm ON lm.id = later.memory_id
                  WHERE later.resumed_from = memories.id
                    AND later.outcome IN ('accepted', 'rejected', 'suspended')
                    AND lm.kind != 'delete'
                    AND {self._not_deleted_sql('lm')}
              )
              AND (
                  experiments.norm_tried IS NULL
                  OR NOT EXISTS (
                      SELECT 1 FROM checkpoint_exhaustions ce
                      JOIN memories src ON src.id = ce.source_memory_id
                      WHERE ce.checkpoint_id = experiments.base_id
                        AND ce.norm_label = experiments.norm_tried
                        AND src.kind != 'delete'
                        AND {self._not_deleted_sql('src')}
                  )
              )
            ORDER BY experiments.sequence DESC
            """,
            (base_id,),
        ).fetchall()
        seen_trees: set[tuple[str, str]] = set()
        result: list[dict] = []
        for r in rows:
            tkey = (r["tree_id"] or r["id"], r["context_hash"] or "")
            if tkey in seen_trees:
                continue
            seen_trees.add(tkey)
            result.append(
                {
                    "id": r["id"],
                    "message": r["message"],
                    "tree_id": r["tree_id"],
                    "context_hash": r["context_hash"],
                    "context_label": r["context_label"],
                    "tried": r["tried"],
                    "norm_tried": r["norm_tried"],
                    "sequence": r["sequence"],
                }
            )
        return result

    @locked
    def frontier_for_checkpoint(
        self,
        checkpoint_id: str,
        active_branch: str,
        *,
        active_trying: str | None = None,
    ) -> list[dict]:
        """Derive the 5-state status for every alternative registered at ``checkpoint_id``.

        Statuses: ``unexplored``, ``in_progress``, ``partially_explored``, ``exhausted``, ``resolved``.
        """
        alts = self.connection.execute(
            f"""
            SELECT checkpoint_alternatives.label, checkpoint_alternatives.norm_label,
                   checkpoint_alternatives.position
            FROM checkpoint_alternatives
            JOIN memories src ON src.id = checkpoint_alternatives.source_memory_id
            WHERE checkpoint_alternatives.checkpoint_id = ?
              AND src.kind != 'delete'
              AND {self._not_deleted_sql('src')}
            ORDER BY checkpoint_alternatives.position ASC
            """,
            (checkpoint_id,),
        ).fetchall()
        if not alts:
            return []

        exhausted_norms = {
            r["norm_label"]
            for r in self.connection.execute(
                f"""
                SELECT ce.norm_label
                FROM checkpoint_exhaustions ce
                JOIN memories src ON src.id = ce.source_memory_id
                WHERE ce.checkpoint_id = ?
                  AND src.kind != 'delete'
                  AND {self._not_deleted_sql('src')}
                """,
                (checkpoint_id,),
            ).fetchall()
        }

        resolved_norms = {
            r["norm_tried"]
            for r in self.connection.execute(
                f"""
                SELECT experiments.norm_tried
                FROM experiments
                JOIN memories ON memories.id = experiments.memory_id
                JOIN ref_memories scope ON scope.memory_id = memories.id
                    AND scope.ref_name = ?
                WHERE experiments.base_id = ?
                  AND experiments.outcome = 'accepted'
                  AND experiments.norm_tried IS NOT NULL
                  AND memories.kind != 'delete'
                  AND {self._not_deleted_sql('memories')}
                """,
                (active_branch, checkpoint_id),
            ).fetchall()
        }

        rejected_counts: dict[str, int] = {}
        for r in self.connection.execute(
            f"""
            SELECT experiments.norm_tried, COUNT(*) AS cnt
            FROM experiments
            JOIN memories ON memories.id = experiments.memory_id
            WHERE experiments.base_id = ?
              AND experiments.outcome = 'rejected'
              AND experiments.norm_tried IS NOT NULL
              AND memories.kind != 'delete'
              AND EXISTS (SELECT 1 FROM ref_memories rm WHERE rm.memory_id = memories.id)
              AND {self._not_deleted_sql('memories')}
            GROUP BY experiments.norm_tried
            """,
            (checkpoint_id,),
        ).fetchall():
            rejected_counts[r["norm_tried"]] = int(r["cnt"])

        suspended_norms = {
            s["norm_tried"]
            for s in self.suspended_for_checkpoint(checkpoint_id)
            if s["norm_tried"]
        }
        trying_norm = normalize_label(active_trying) if active_trying else None

        entries: list[dict] = []
        for alt in alts:
            norm = alt["norm_label"]
            failed_count = rejected_counts.get(norm, 0)
            if norm in exhausted_norms:
                status = "exhausted"
            elif norm in resolved_norms:
                status = "resolved"
            elif norm == trying_norm or norm in suspended_norms:
                status = "in_progress"
            elif failed_count > 0:
                status = "partially_explored"
            else:
                status = "unexplored"
            entries.append(
                {
                    "label": alt["label"],
                    "norm_label": norm,
                    "status": status,
                    "failed_count": failed_count,
                    "position": int(alt["position"]),
                }
            )
        return entries

    @locked
    def matching_experiments(
        self,
        base_id: str,
        tree_id: str,
        context_hash: str = "",
    ) -> list[dict]:
        """Return prior experiments matching ``(base_id, tree_id, context_hash)`` newest-first."""
        if not base_id or not tree_id:
            return []
        rows = self.connection.execute(
            f"""
            SELECT memories.id, memories.message, experiments.outcome,
                   experiments.evidence, experiments.tried, experiments.exhausted,
                   experiments.context_label, experiments.sequence
            FROM experiments
            JOIN memories ON memories.id = experiments.memory_id
            WHERE experiments.base_id = ?
              AND experiments.tree_id = ?
              AND experiments.context_hash = ?
              AND memories.kind != 'delete'
              AND EXISTS (SELECT 1 FROM ref_memories rm WHERE rm.memory_id = memories.id)
              AND {self._not_deleted_sql('memories')}
            ORDER BY experiments.sequence DESC
            """,
            (base_id, tree_id, context_hash),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "message": r["message"],
                "outcome": r["outcome"],
                "evidence": r["evidence"],
                "tried": r["tried"],
                "exhausted": bool(r["exhausted"]),
                "context_label": r["context_label"],
                "sequence": r["sequence"],
            }
            for r in rows
        ]
