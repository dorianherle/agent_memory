"""Real-time SSE web dashboard for watching live LLM maze exploration + MEMORY STATE."""

from __future__ import annotations

import json
import queue
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>agent-memory · Live Maze Benchmark</title>
  <style>
    :root {
      --bg: #0f1115; --card: #161922; --border: #272c3a; --fg: #e6e9f0;
      --muted: #939bb0; --primary: #5b9bff; --ok: #34d399; --warn: #fbbf24; --err: #f87171;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Inter", system-ui, sans-serif;
      background: var(--bg); color: var(--fg); padding: 16px; line-height: 1.45;
    }
    .wrap { max-width: 1180px; margin: 0 auto; display: grid; gap: 14px; }
    .top {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 12px; padding-bottom: 12px; border-bottom: 1px solid var(--border);
    }
    .title { font-size: 16px; font-weight: 700; display: flex; align-items: center; gap: 10px; }
    .pill {
      font-size: 12px; font-family: ui-monospace, SFMono-Regular, monospace;
      padding: 3px 9px; border-radius: 999px; border: 1px solid var(--border); background: var(--card);
    }
    .pill.ok { color: var(--ok); border-color: var(--ok); }
    .pill.live { color: var(--primary); border-color: var(--primary); }
    .pill.err { color: var(--err); border-color: var(--err); }
    a.pill { color: var(--primary); text-decoration: none; }
    .grid2 { display: grid; grid-template-columns: minmax(320px, 1.05fr) minmax(320px, 1fr); gap: 14px; }
    @media (max-width: 820px) { .grid2 { grid-template-columns: 1fr; } }
    .card {
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      padding: 14px; display: flex; flex-direction: column; gap: 10px; min-width: 0;
    }
    .card h2 { margin: 0; font-size: 13px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }
    .maze-box {
      background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
      padding: 12px; display: flex; align-items: center; justify-content: center;
    }
    .stats { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); font-family: ui-monospace, monospace; }
    .stats strong { color: var(--fg); }
    .legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); }
    .dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 5px; vertical-align: -1px; }
    .line-s { display: inline-block; width: 14px; height: 3px; margin-right: 5px; vertical-align: 3px; border-radius: 2px; }
    pre.packet {
      margin: 0; background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
      padding: 12px; font-size: 12px; font-family: ui-monospace, SFMono-Regular, monospace;
      white-space: pre-wrap; word-break: break-word; color: #cfd6e6; max-height: 310px; overflow-y: auto;
    }
    .log {
      background: var(--bg); border: 1px solid var(--border); border-radius: 8px;
      padding: 10px; font-size: 12px; font-family: ui-monospace, SFMono-Regular, monospace;
      max-height: 240px; overflow-y: auto; display: flex; flex-direction: column; gap: 5px;
    }
    .ev { padding: 4px 6px; border-radius: 4px; border-left: 3px solid var(--border); }
    .ev.accept { border-left-color: var(--ok); }
    .ev.reject { border-left-color: var(--err); }
    .ev.suspend { border-left-color: var(--warn); }
    .ev.probe { border-left-color: var(--primary); }
    .ev.session { border-left-color: #a78bfa; background: rgba(167,139,250,0.08); font-weight: 600; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div class="title">
        <span id="mazeTitle">Live Maze Benchmark</span>
        <span id="statusPill" class="pill live">CONNECTING…</span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <span id="modelPill" class="pill">—</span>
        <a id="graphLink" class="pill" href="#" target="_blank" style="display:none;">Open Commit Graph UI ↗</a>
      </div>
    </div>

    <div class="grid2">
      <div class="card">
        <h2>Live Maze Exploration</h2>
        <div id="mazeBox" class="maze-box"></div>
        <div class="legend">
          <span><span class="dot" style="background:var(--primary)"></span>Agent / Active Route</span>
          <span><span class="dot" style="background:var(--card);border:2px solid var(--ok)"></span>Accepted Checkpoint</span>
          <span><span class="line-s" style="background:var(--err)"></span>Rejected Dead End</span>
          <span><span class="line-s" style="background:var(--warn)"></span>Suspended WIP</span>
        </div>
        <div id="statsBar" class="stats"></div>
      </div>

      <div class="card">
        <h2>Live # MEMORY STATE (Injected into Agent)</h2>
        <pre id="packetPre" class="packet">(waiting for session 1…)</pre>
        <h2>Live Tool &amp; Session Feed</h2>
        <div id="eventLog" class="log"></div>
      </div>
    </div>
  </div>

  <script>
    const mazeTitle = document.getElementById("mazeTitle");
    const statusPill = document.getElementById("statusPill");
    const modelPill = document.getElementById("modelPill");
    const graphLink = document.getElementById("graphLink");
    const mazeBox = document.getElementById("mazeBox");
    const statsBar = document.getElementById("statsBar");
    const packetPre = document.getElementById("packetPre");
    const eventLog = document.getElementById("eventLog");

    function poly(pts, cell) {
      return pts.map(([x, y]) => `${x * cell + cell / 2},${y * cell + cell / 2}`).join(" ");
    }

    function esc(s) {
      return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }

    function renderMaze(st) {
      const grid = st.grid || [];
      if (!grid.length) return;
      const rows = grid.length, cols = grid[0].length, cell = 38;
      const w = cols * cell, h = rows * cell;
      let svg = [`<svg viewBox="0 0 ${w} ${h}" style="width:100%;max-width:${w}px;height:auto;display:block;">`];
      for (let y = 0; y < rows; y++) {
        for (let x = 0; x < cols; x++) {
          const ch = grid[y][x], rx = x * cell, ry = y * cell;
          if (ch === "#") {
            svg.push(`<rect x="${rx+1}" y="${ry+1}" width="${cell-2}" height="${cell-2}" rx="4" fill="#252b3b" />`);
          } else {
            svg.push(`<rect x="${rx+1}" y="${ry+1}" width="${cell-2}" height="${cell-2}" rx="4" fill="#12151e" stroke="#222838" stroke-width="1" />`);
          }
          if (ch === "S") {
            svg.push(`<text x="${rx+cell/2}" y="${ry+cell/2+5}" text-anchor="middle" font-size="14" font-weight="700" fill="#939bb0">S</text>`);
          } else if (ch === "X") {
            svg.push(`<rect x="${rx+4}" y="${ry+4}" width="${cell-8}" height="${cell-8}" rx="5" fill="rgba(52,211,153,0.18)" />`);
            svg.push(`<text x="${rx+cell/2}" y="${ry+cell/2+5}" text-anchor="middle" font-size="14" font-weight="700" fill="#34d399">X</text>`);
          }
        }
      }
      for (const rp of st.rejected_paths || []) {
        if (rp.length > 1) svg.push(`<polyline points="${poly(rp, cell)}" fill="none" stroke="#f87171" stroke-width="3.2" stroke-dasharray="6 4" stroke-linecap="round" stroke-linejoin="round" opacity="0.85" />`);
      }
      for (const sp of st.suspended_paths || []) {
        if (sp.length > 1) svg.push(`<polyline points="${poly(sp, cell)}" fill="none" stroke="#fbbf24" stroke-width="3.2" stroke-dasharray="3 4" stroke-linecap="round" stroke-linejoin="round" />`);
      }
      if ((st.active_cells || []).length > 1) {
        const col = st.solved ? "#34d399" : "#5b9bff";
        svg.push(`<polyline points="${poly(st.active_cells, cell)}" fill="none" stroke="${col}" stroke-width="4.2" stroke-linecap="round" stroke-linejoin="round" />`);
      }
      for (const [cx, cy] of st.checkpoints || []) {
        svg.push(`<circle cx="${cx*cell+cell/2}" cy="${cy*cell+cell/2}" r="7.5" fill="#161922" stroke="#34d399" stroke-width="3" />`);
      }
      const pts = st.active_cells || [];
      if (pts.length) {
        const [tx, ty] = pts[pts.length - 1];
        const col = st.solved ? "#34d399" : (st.last_status === "DEAD_END" || st.last_status === "WALL" ? "#f87171" : "#5b9bff");
        svg.push(`<circle cx="${tx*cell+cell/2}" cy="${ty*cell+cell/2}" r="8" fill="${col}" />`);
      }
      svg.push("</svg>");
      mazeBox.innerHTML = svg.join("");
    }

    function applyState(st) {
      mazeTitle.textContent = `${st.maze || "Maze"} — ${st.description || ""}`;
      modelPill.textContent = st.model || "—";
      if (st.graph_url) {
        graphLink.href = st.graph_url;
        graphLink.style.display = "inline-block";
      }
      if (st.solved) {
        statusPill.textContent = `SOLVED · Session ${st.session}/${st.max_sessions}`;
        statusPill.className = "pill ok";
      } else if (st.done) {
        statusPill.textContent = `STOPPED · Session ${st.session}/${st.max_sessions}`;
        statusPill.className = "pill err";
      } else {
        statusPill.textContent = `LIVE · Session ${st.session}/${st.max_sessions}`;
        statusPill.className = "pill live";
      }
      renderMaze(st);
      statsBar.innerHTML = [
        `<span>Probes: <strong>${st.probes}</strong></span>`,
        `<span>Repeats: <strong>${st.repeated_dead_ends}</strong></span>`,
        `<span>Accepted: <strong>${st.accepted_valid}/${st.accepted_total}</strong></span>`,
        `<span>Evidence: <strong>${st.evidence_attached}/${st.accepted_total}</strong></span>`,
        `<span>route.txt: <strong>${esc(st.route_text || "(empty)")}</strong></span>`,
      ].join("");
      packetPre.textContent = st.packet || "(empty MEMORY STATE)";
      eventLog.innerHTML = (st.events || []).slice(-35).map((e) =>
        `<div class="ev ${esc(e.kind || "")}">${esc(e.text)}</div>`
      ).join("");
      eventLog.scrollTop = eventLog.scrollHeight;
    }

    const es = new EventSource("/api/events");
    es.onmessage = (ev) => applyState(JSON.parse(ev.data));
    fetch("/api/state").then((r) => r.json()).then(applyState).catch(() => {});
  </script>
</body>
</html>
"""


class LiveMazeDashboard:
    """Thread-safe SSE server streaming live maze coordinates, checkpoints, and MEMORY STATE."""

    def __init__(self, initial_state: dict[str, Any], *, port: int | None = None) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = dict(initial_state)
        self._subscribers: list[queue.Queue[str]] = []
        self._httpd = self._bind(port)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="maze-live-dashboard",
            daemon=True,
        )
        self._thread.start()

    def _bind(self, port: int | None) -> ThreadingHTTPServer:
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                if self.path in ("/", "/index.html"):
                    body = DASHBOARD_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/api/state":
                    body = dashboard.snapshot_json().encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/api/events":
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    q = dashboard.subscribe()
                    try:
                        self.wfile.write(f"data: {dashboard.snapshot_json()}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        while True:
                            try:
                                payload = q.get(timeout=5.0)
                                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                            except queue.Empty:
                                self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    finally:
                        dashboard.unsubscribe(q)
                    return

                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()

        candidates = [port] if port is not None else [8780, 0]
        last_err: Exception | None = None
        for cand in candidates:
            try:
                srv = ThreadingHTTPServer(("127.0.0.1", cand), Handler)
                srv.daemon_threads = True
                return srv
            except OSError as err:
                last_err = err
        raise last_err or RuntimeError("could not bind live maze dashboard")

    def snapshot_json(self) -> str:
        with self._lock:
            return json.dumps(self._state)

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def update(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)
            payload = json.dumps(self._state)
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass

    def close(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:
            pass
