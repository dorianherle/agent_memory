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

__all__ = ["CATALOG_FILE", "Catalog", "canonical_document", "content_hash", "locked", "vector_bytes"]

CATALOG_FILE = "catalog.sqlite3"
SCHEMA_VERSION = 6
_HEX_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_FTS_STOP = frozenset(
    "a an and are as at be by can do for from has have how in into is it its "
    "may of on or our should so such than that the their them then there these "
    "they this to was we were what when where which who will with would".split()
)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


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
                cur = self.connection.execute(
                    """
                    INSERT OR IGNORE INTO memories(
                        id, message, payload, committed_us, sequence,
                        content_id, kind, target_id,
                        is_transcript, is_goal, is_guardrail
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["id"],
                        record["message"],
                        json.dumps(payload, sort_keys=True),
                        int(record["datetime"].timestamp() * 1_000_000),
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
