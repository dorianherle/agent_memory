import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

import numpy

from agent_memory.ann import HnswIndex
from agent_memory.catalog import Catalog, content_hash
from agent_memory.providers.base import EmbeddingProvider, load_provider

WAIT_SECONDS = 600
_QUERY_MEM_CAP = 256


class Search:
    def __init__(
        self,
        catalog: Catalog,
        git_dir: Path,
        provider: EmbeddingProvider | None = None,
    ) -> None:
        self.catalog = catalog
        self.provider = provider or load_provider()
        base = self.provider.fingerprint
        self.document_fingerprint = f"{base}:document:v1"
        query_config = getattr(self.provider, "query_instruction", "")
        self.query_fingerprint = f"{base}:query:v1:{query_config}"
        self.ann = HnswIndex(git_dir, self.document_fingerprint)
        self._vector_count = -1
        self._embedded_memories = -1
        self._query_cache: OrderedDict[str, numpy.ndarray] = OrderedDict()
        self._cache_lock = threading.Lock()

    def queue_document(self, digest: str, text: str) -> None:
        if self.catalog.embedding(
            self.document_fingerprint,
            "document",
            digest,
        ) is None:
            self.catalog.queue_embeddings(
                self.document_fingerprint,
                "document",
                [(digest, text)],
            )

    def _embed_claimed(self, claimed: list[tuple[str, str]]) -> None:
        stop = threading.Event()
        keeper: threading.Thread | None = None
        if len(claimed) > 16:
            def renew() -> None:
                while not stop.wait(30):
                    self.catalog.renew_embeddings(
                        self.document_fingerprint,
                        "document",
                        claimed,
                    )

            keeper = threading.Thread(target=renew, daemon=True)
            keeper.start()
        try:
            vectors = self.provider.embed_documents(
                [text for _, text in claimed]
            )
            if len(vectors) != len(claimed):
                raise ValueError(
                    "embedding provider returned the wrong number of vectors"
                )
            self.catalog.save_embeddings(
                self.document_fingerprint,
                "document",
                [
                    (digest, text, vector)
                    for (digest, text), vector in zip(claimed, vectors)
                ],
            )
        except Exception as error:
            self.catalog.fail_embeddings(
                self.document_fingerprint,
                "document",
                claimed,
                str(error),
            )
            raise
        finally:
            if keeper is not None:
                stop.set()
                keeper.join()

    def update(self) -> int:
        computed = 0
        known = self.catalog.memory_count()
        if known != self._embedded_memories:
            deadline = time.monotonic() + WAIT_SECONDS
            while True:
                missing = self.catalog.missing_documents(
                    self.document_fingerprint
                )
                if not missing:
                    self._embedded_memories = known
                    break
                inputs = [
                    (row["input_hash"], row["text"]) for row in missing
                ]
                claimed = self.catalog.claim_embeddings(
                    self.document_fingerprint,
                    "document",
                    inputs,
                )
                if claimed:
                    self._embed_claimed(claimed)
                    computed += len(claimed)
                elif time.monotonic() > deadline:
                    raise TimeoutError(
                        "timed out waiting for document embeddings"
                    )
                else:
                    time.sleep(0.05)
        self._update_ann()
        return computed

    def _update_ann(self) -> None:
        count = self.catalog.vector_count(self.document_fingerprint)
        if count != self._vector_count:
            labels = self.catalog.vector_metadata(self.document_fingerprint)
            dimensions = self.catalog.vector_dimensions(self.document_fingerprint)
            self.ann.update(
                labels,
                dimensions,
                lambda missing: self.catalog.vectors_for_ids(
                    self.document_fingerprint,
                    missing,
                ),
            )
            self._vector_count = count

    def _remember_query_vec(self, digest: str, vector: numpy.ndarray) -> None:
        with self._cache_lock:
            self._query_cache[digest] = vector
            self._query_cache.move_to_end(digest)
            while len(self._query_cache) > _QUERY_MEM_CAP:
                self._query_cache.popitem(last=False)

    def _query_vector(self, query: str) -> numpy.ndarray:
        digest = content_hash(query)
        with self._cache_lock:
            hit = self._query_cache.get(digest)
            if hit is not None:
                self._query_cache.move_to_end(digest)
                return hit

        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            cached = self.catalog.embedding(
                self.query_fingerprint,
                "query",
                digest,
            )
            if cached is not None:
                self._remember_query_vec(digest, cached)
                return cached
            claimed = self.catalog.claim_embeddings(
                self.query_fingerprint,
                "query",
                [(digest, query)],
            )
            if claimed:
                try:
                    vector = self.provider.embed_query(query)
                    self.catalog.save_embeddings(
                        self.query_fingerprint,
                        "query",
                        [(digest, query, vector)],
                    )
                except Exception as error:
                    self.catalog.fail_embeddings(
                        self.query_fingerprint,
                        "query",
                        claimed,
                        str(error),
                    )
                    raise
            elif time.monotonic() > deadline:
                raise TimeoutError("timed out waiting for query embedding")
            else:
                time.sleep(0.05)

    def _select_candidates(self, candidate_ids: list[str], **filters):
        rows = []
        for start in range(0, len(candidate_ids), 400):
            rows.extend(
                self.catalog.select(
                    ids=candidate_ids[start : start + 400],
                    **filters,
                )
            )
        return rows

    def find(
        self,
        *,
        query: str,
        branch: str | None,
        ids: list[str] | None,
        text: str | None,
        payload: dict | None,
        since: datetime | None,
        until: datetime | None,
        k: int,
        hybrid: bool,
        dedupe: bool,
        recency_weight: float,
        include_historical: bool,
        exclude_transcript: bool = False,
        keep_directives: bool = False,
        exclude_covered: bool = False,
        exclude_ids: list[str] | set[str] | None = None,
    ) -> list[tuple[object, float]]:
        self.update()
        query_vector = self._query_vector(query)
        total = max(1, self._vector_count)
        pool = min(total, max(50, k * 10))
        fts_hits = (
            self.catalog.fts(
                query,
                max(50, k * 10),
                branch=branch,
                include_historical=include_historical,
                exclude_transcript=exclude_transcript,
                keep_directives=keep_directives,
                exclude_covered=exclude_covered,
                exclude_ids=exclude_ids,
            )
            if hybrid
            else []
        )
        lexical_rank = {
            doc_id: rank for rank, (doc_id, _) in enumerate(fts_hits, 1)
        }
        lexical = dict(fts_hits)
        ann_scores: dict[str, float] = {}

        filtered = any([
            ids is not None,
            text is not None,
            payload,
            since is not None,
            until is not None,
        ])
        if filtered:
            rows = self.catalog.select(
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
            )
        else:
            rows = []
            checked_hashes: set[str] = set()
            candidate_ids: dict[str, None] = {}
            while True:
                ann_batch = self.ann.search(query_vector, pool)
                ann_scores.update(ann_batch)
                new_hashes = [h for h in ann_batch if h not in checked_hashes]
                if new_hashes:
                    checked_hashes.update(new_hashes)
                    content_ids = self.catalog.memory_ids_for_content(new_hashes)
                    for digest in new_hashes:
                        for item_id in content_ids.get(digest, []):
                            candidate_ids[item_id] = None
                for lex_id in lexical:
                    candidate_ids[lex_id] = None
                if not candidate_ids:
                    return []
                rows = self._select_candidates(
                    list(candidate_ids),
                    branch=branch,
                    text=None,
                    payload=None,
                    since=None,
                    until=None,
                    include_historical=include_historical,
                    exclude_transcript=exclude_transcript,
                    keep_directives=keep_directives,
                    exclude_covered=exclude_covered,
                    exclude_ids=exclude_ids,
                )
                usable = (
                    len({row["content_hash"] for row in rows})
                    if dedupe
                    else len(rows)
                )
                if usable >= k or pool >= total:
                    break
                pool = min(total, pool * 2)

        if dedupe:
            seen = set()
            eligible = []
            for row in rows:
                if row["content_hash"] not in seen:
                    seen.add(row["content_hash"])
                    eligible.append(row)
        else:
            eligible = rows

        if not eligible:
            return []
        missing_hashes = list(
            dict.fromkeys(
                row["content_hash"]
                for row in eligible
                if row["content_hash"] not in ann_scores
            )
        )
        fallback_vectors = (
            self.catalog.document_vectors(
                self.document_fingerprint,
                missing_hashes,
            )
            if missing_hashes
            else {}
        )
        times = [row["committed_us"] for row in eligible]
        oldest, newest = min(times), max(times)
        span = max(1, newest - oldest)
        scored = []
        for row in eligible:
            chash = row["content_hash"]
            semantic = ann_scores.get(chash)
            if semantic is None:
                vec = fallback_vectors.get(chash)
                semantic = float(vec @ query_vector) if vec is not None else 0.0
            rank = lexical_rank.get(row["id"])
            lexical_score = (61.0 / (60.0 + rank)) if rank is not None else 0.0
            recency = (row["committed_us"] - oldest) / span
            score = semantic + (0.1 * lexical_score if hybrid else 0.0)
            score += recency_weight * recency
            scored.append((row, score))
        scored.sort(key=lambda pair: (pair[1], pair[0]["id"]), reverse=True)
        return scored[:k]
