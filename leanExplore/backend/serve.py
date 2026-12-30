"""Runs INSIDE the container: LeanExplore's own search service behind three JSON routes.

GET /health, POST /load, POST /search, POST /declaration. Standard library plus lean_explore. No model is
loaded until POST /load says which device to use; `ready` turns true when both are in memory.
No request text is ever logged.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MAX_BODY = 64 * 1024


class App:
    def __init__(self, service: Any, identity: dict):
        self.service, self.identity, self.ready = service, identity, False
        self._loading = threading.Lock()
        self.loop = asyncio.new_event_loop()
        self._one = asyncio.Lock()      # one search at a time: two would only halve each other
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    async def _search(self, b: dict):
        async with self._one:
            return await self.service.search(query=b["query"], limit=b["limit"],
                                             rerank_top=b["rerank_top"], packages=b["packages"])

    def load(self, b: dict) -> dict:
        """Load both models where the front door says. Must come before torch first touches CUDA."""
        with self._loading:
            if not self.ready:
                if b["device"] == "cpu":
                    os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
                    # The reranker keeps a score for every vocabulary word at every position: about
                    # 0.3 GB per candidate at full length in float32. Upstream's CPU batch of 32
                    # is therefore up to 10 GB at once, and killed the container (2026-12-30).
                    os.environ["LEAN_EXPLORE_RERANKER_BATCH_SIZE"] = "2"
                self.run(self._search({"query": "Nat.add", "limit": 1, "rerank_top": 2,
                                       "packages": None}))
                # What the models are ON, not what was asked for: a broken GPU driver falls back
                # to the CPU silently, and that must show in status().
                self.identity["device"] = str(self.service.engine.embedding_client.device)
                self.ready = True
        return {"device": self.identity["device"]}

    def search(self, b: dict) -> dict:
        from lean_explore.models.search_types import extract_bold_description
        r = self.run(self._search(b))
        return {"count": r.count, "processing_time_ms": r.processing_time_ms,
                "results": [{"id": x.id, "name": x.name,
                             "description": extract_bold_description(x.informalization)}
                            for x in r.results]}

    def declaration(self, b: dict) -> dict:
        d = self.run(self.service.get_by_id(b["id"]))
        return {"declaration": d.model_dump() if d else None}


def handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"ready": app.ready, **app.identity})
            else:
                self._send(404, {"error": "no such route"})

        def do_POST(self):
            route = {"/load": app.load, "/search": app.search, "/declaration": app.declaration}.get(self.path)
            size = int(self.headers.get("Content-Length") or 0)
            if route is None or size > MAX_BODY:
                self.close_connection = True
                return self._send(404 if route is None else 413, {"error": "refused"})
            try:
                self._send(200, route(json.loads(self.rfile.read(size))))
            except Exception as exc:    # the type only: a message can quote the query
                self._send(500, {"error": type(exc).__name__})

        def log_message(self, *a):
            pass

    return Handler


class UnixServer(ThreadingHTTPServer):
    """HTTP on a unix socket, so the container needs no network at all (`--network none`)."""
    address_family = socket.AF_UNIX if hasattr(socket, "AF_UNIX") else None

    def server_bind(self):
        if os.path.exists(self.server_address):
            os.unlink(self.server_address)      # left behind by a VM that lost power
        socketserver.TCPServer.server_bind(self)


def main() -> None:
    from importlib.metadata import version

    from lean_explore.config import Config
    from lean_explore.search import Service

    app = App(Service(), {"package_version": version("lean-explore"),
                          "data_version": Config.ACTIVE_VERSION})
    UnixServer(os.environ["LX_SOCKET"], handler(app)).serve_forever()


if __name__ == "__main__":
    main()
