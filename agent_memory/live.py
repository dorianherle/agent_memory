"""Thin HTTP + SSE transport adapter over ``MemoryView`` (`agent_memory/view.py`)."""

from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent_memory.core import HIDDEN_DIR, MARKER, Memory
from agent_memory.view import MemoryView

UI_HTML_PATH = Path(__file__).with_name("live_ui.html")
LIVE_URL_FILE = "live_url.txt"
DEFAULT_PORT = 8765


def build_live_state(memory: Memory) -> dict:
    return MemoryView(memory).snapshot()


def build_prompt_at(memory: Memory, commit_id: str) -> dict:
    return MemoryView(memory).prompt_at(commit_id)


class _LiveHandler(BaseHTTPRequestHandler):
    server_version = "agent-memory-live/2.0"

    @property
    def root_path(self) -> Path:
        return self.server.project_root  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route in ("/", "/index.html"):
            html = UI_HTML_PATH.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if route == "/api/health":
            self._send_json({"ok": True, "root": str(self.root_path)})
            return

        if route == "/api/state":
            try:
                with Memory(self.root_path) as mem:
                    self._send_json(mem.view().snapshot())
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)
            return

        if route == "/api/prompt":
            cid = (urllib.parse.parse_qs(parsed.query).get("id") or [""])[0].strip()
            if not cid:
                self._send_json({"error": "missing id parameter"}, status=400)
                return
            try:
                with Memory(self.root_path) as mem:
                    self._send_json(mem.view().prompt_at(cid))
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
            return

        if route == "/api/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                for snap in MemoryView.watch(self.root_path):
                    if snap is not None:
                        self.wfile.write(f"data: {json.dumps(snap)}\n\n".encode("utf-8"))
                    else:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:
        route = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {}

        if route == "/api/inspect":
            cid = str(body.get("id") or "").strip()
            if not cid:
                self._send_json({"ok": False, "error": "missing commit id"}, status=400)
                return
            with Memory(self.root_path) as mem:
                ok, msg, snap = mem.view().inspect(cid)
            if not ok:
                self._send_json({"ok": False, "error": msg}, status=400)
                return
            self._send_json({"ok": True, "message": msg, "state": snap})
            return

        if route == "/api/inspect_done":
            with Memory(self.root_path) as mem:
                ok, msg, snap = mem.view().inspect_done()
            if not ok:
                self._send_json({"ok": False, "error": msg}, status=400)
                return
            self._send_json({"ok": True, "message": msg, "state": snap})
            return

        self._send_json({"error": "not found"}, status=404)


def _existing_live_url(root: Path) -> str | None:
    url_file = root / HIDDEN_DIR / LIVE_URL_FILE
    if not url_file.is_file():
        return None
    try:
        url = url_file.read_text(encoding="utf-8").strip()
        if not url.startswith("http"):
            return None
        with urllib.request.urlopen(f"{url}/api/health", timeout=0.35) as resp:
            info = json.loads(resp.read().decode("utf-8"))
            if Path(info.get("root", "")).resolve() == root.resolve():
                return url
    except Exception:
        return None
    return None


def _bind_server(root: Path, port: int | None = None) -> ThreadingHTTPServer:
    candidates = [port] if port is not None else [DEFAULT_PORT, 0]
    last_err: Exception | None = None
    for candidate in candidates:
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", candidate), _LiveHandler)
            httpd.daemon_threads = True
            httpd.project_root = root.resolve()  # type: ignore[attr-defined]
            return httpd
        except OSError as err:
            last_err = err
    if last_err:
        raise last_err
    raise RuntimeError("Could not bind live server")


def _write_url_files(root: Path, url: str) -> None:
    git_dir = root / HIDDEN_DIR
    if not git_dir.is_dir():
        return
    try:
        (git_dir / LIVE_URL_FILE).write_text(url + "\n", encoding="utf-8")
        live_dir = git_dir / "live"
        live_dir.mkdir(parents=True, exist_ok=True)
        (live_dir / "index.html").write_text(
            f'<!DOCTYPE html><meta http-equiv="refresh" content="0;url={url}">'
            f'<title>agent-memory live</title><p>Opening <a href="{url}">{url}</a>…</p>\n',
            encoding="utf-8",
        )
    except OSError:
        pass


def ensure_live_server(root: str | Path, *, port: int | None = None) -> str:
    resolved = Path(root).resolve()
    if not (resolved / HIDDEN_DIR / MARKER).is_file():
        Memory(resolved)
    existing = _existing_live_url(resolved)
    if existing and port is None:
        return existing
    httpd = _bind_server(resolved, port=port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    _write_url_files(resolved, url)
    threading.Thread(target=httpd.serve_forever, name="agent-memory-live-ui", daemon=True).start()
    return url


def serve_forever(root: str | Path = ".", *, port: int | None = None, open_browser: bool = True) -> None:
    import webbrowser

    resolved = Path(root).resolve()
    if not (resolved / HIDDEN_DIR / MARKER).is_file():
        Memory(resolved)
    existing = _existing_live_url(resolved)
    if existing and port is None:
        print(f"agent-memory live UI already running at {existing}")
        if open_browser:
            webbrowser.open(existing)
        return
    httpd = _bind_server(resolved, port=port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    _write_url_files(resolved, url)
    print(f"agent-memory live UI: {url}  (root: {resolved})")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped live UI.")
    finally:
        httpd.server_close()
