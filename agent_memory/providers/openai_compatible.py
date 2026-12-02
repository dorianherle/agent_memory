import http.client
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

BATCH_SIZE = 100
MAX_WORKERS = 8


class OpenAICompatibleProvider:
    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ["AGENT_MEMORY_EMBEDDING_BASE_URL"]
        ).rstrip("/")
        parsed = urlparse(f"{self.base_url}/embeddings")
        self._scheme = parsed.scheme
        self._netloc = parsed.netloc
        self._path = parsed.path or "/embeddings"
        if parsed.query:
            self._path = f"{self._path}?{parsed.query}"
        self.model = model or os.environ["AGENT_MEMORY_EMBEDDING_MODEL"]
        self.api_key = api_key or os.getenv("AGENT_MEMORY_EMBEDDING_API_KEY", "EMPTY")
        self.query_instruction = os.getenv(
            "AGENT_MEMORY_QUERY_INSTRUCTION",
            "Given a question about past agent trajectories, retrieve relevant "
            "memory entries that help answer it.",
        )
        self._local = threading.local()

    @property
    def fingerprint(self) -> str:
        return f"openai-compatible:{self.base_url}:{self.model}"

    def _connection(self) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            cls = (
                http.client.HTTPSConnection
                if self._scheme == "https"
                else http.client.HTTPConnection
            )
            conn = cls(self._netloc, timeout=60)
            self._local.conn = conn
        return conn

    def _embed(self, texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model, "input": texts}).encode()
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        for attempt in range(2):
            conn = self._connection()
            try:
                conn.request("POST", self._path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status >= 400:
                    raise RuntimeError(
                        f"embedding HTTP {resp.status}: {raw.decode('utf-8', 'replace')[:200]}"
                    )
                data = json.loads(raw)["data"]
                return [
                    item["embedding"]
                    for item in sorted(data, key=lambda item: item["index"])
                ]
            except (http.client.HTTPException, ConnectionError, OSError):
                conn.close()
                self._local.conn = None
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        batches = [
            texts[start : start + BATCH_SIZE]
            for start in range(0, len(texts), BATCH_SIZE)
        ]
        if len(batches) == 1:
            return self._embed(batches[0])
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(batches))) as pool:
            return [
                vector
                for batch in pool.map(self._embed, batches)
                for vector in batch
            ]

    def embed_query(self, text: str) -> list[float]:
        return self._embed([f"{self.query_instruction}\n{text}"])[0]
