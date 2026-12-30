"""OCR through the front door: one VM for both services, Ollama's own API shape, and no way round it."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from starlette.testclient import TestClient

from leanexplore_core.door import Door, DoorError
from leanexplore_core.hyperv import OcrService
from leanexplore_server import server as srv
from tests.test_door import Clock, FakeVM


class Ollama(BaseHTTPRequestHandler):
    loaded, seen, answer = False, [], (200, {"response": "text", "done_reason": "stop"})

    def log_message(self, *a):
        pass

    def _send(self, code, out):
        data = json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers["Host"] != "localhost":         # as the real one does
            return self._send(403, {})
        self._send(200, {"models": [{"name": "glm-ocr:latest", "digest": "abc"}]
                         if self.path == "/api/tags" or Ollama.loaded else []})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Ollama.seen.append((self.path, body))
        self._send(*Ollama.answer)


@pytest.fixture
def web(monkeypatch):
    Ollama.loaded, Ollama.seen = False, []
    Ollama.answer = (200, {"response": "text", "done_reason": "stop"})
    h = ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
    threading.Thread(target=h.serve_forever, daemon=True).start()
    vm, clock = FakeVM(), Clock()
    svc = OcrService("http://127.0.0.1:%d" % h.server_port)
    monkeypatch.setattr(srv, "_ocr", svc)
    monkeypatch.setattr(srv, "_door", Door(vm, idle_seconds=600, clock=clock, sleep=clock.sleep))
    c = TestClient(srv.mcp.streamable_http_app(), base_url="http://127.0.0.1:8019")
    c.vm, c.clock, c.svc = vm, clock, svc
    yield c
    h.shutdown()


def test_a_page_is_read_and_only_the_known_fields_pass(web):
    assert web.get("/ocr/api/tags").json()["models"][0]["digest"] == "abc"
    r = web.post("/ocr/api/generate", json={"model": "glm-ocr", "prompt": "p", "images": ["x"],
                                            "options": {"t": 0}, "keep_alive": -1, "stream": True})
    assert r.status_code == 200 and r.json()["response"] == "text"
    assert Ollama.seen == [("/api/generate", {"model": "glm-ocr", "prompt": "p", "images": ["x"],
                                              "options": {"t": 0}, "stream": False})]


def test_nothing_else_of_ollama_is_reachable(web):
    for path in ("pull", "delete", "create", "chat"):
        assert web.post("/ocr/api/" + path, json={}).status_code == 404
    assert Ollama.seen == []


def test_ocr_starts_the_vm_when_it_is_off_and_does_not_load_search(web, monkeypatch):
    real = web.svc.health
    monkeypatch.setattr(web.svc, "health", lambda: real() if web.vm.vm == "Running" else None)
    assert web.get("/ocr/api/tags").status_code == 200
    assert web.vm.starts == 1 and web.vm.loaded is None


def test_a_page_being_read_keeps_the_vm_up_and_restarts_the_idle_period(web, monkeypatch):
    door, real, stopped = srv._door, web.svc.post, []
    web.vm.start()

    def slow(path, body):
        web.clock.now += 10_000
        stopped.append(door.stop_if_idle())
        return real(path, body)
    monkeypatch.setattr(web.svc, "post", slow)
    web.post("/ocr/api/generate", json={"model": "m"})
    web.clock.now += 599
    assert stopped == [False] and door.stop_if_idle() is False
    web.clock.now += 1
    assert door.stop_if_idle() is True


def test_search_in_flight_does_not_hide_that_ocr_is_not_up(web):
    """In-flight calls are counted per service: a busy one says nothing about the other."""
    class Down:
        name = "OCR"
        health = staticmethod(lambda: None)
    out = []

    def during():
        with pytest.raises(DoorError) as e:
            srv._door.call("/x", {}, Down())
        out.append(str(e.value))
    web.vm.during = during
    srv._door.call("/search", {})
    assert "OCR service was not ready" in out[0]


@pytest.mark.parametrize("free, loaded, code", [(3599, False, 503), (3600, False, 200),
                                                (100, True, 200), (None, False, 503)])
def test_a_full_card_is_a_refusal_unless_the_model_is_already_on_it(web, free, loaded, code):
    web.vm.free, Ollama.loaded = free, loaded
    r = web.post("/ocr/api/generate", json={"model": "m"})
    assert r.status_code == code and bool(Ollama.seen) == (code == 200)
    if code == 503:
        assert ("3599 MB free" if free else "could not be read") in r.json()["error"] and r.json()["satisfied_when"]


def test_a_page_that_ollama_refuses_is_not_an_outage(web):
    Ollama.answer = (500, {"error": "looping"})
    r = web.post("/ocr/api/generate", json={"model": "m"})
    assert r.status_code == 500 and "looping" in r.json()["error"]


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Host": "evil.example"},
                                     {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"}])
def test_a_web_page_in_a_browser_cannot_use_it(web, headers):
    assert web.get("/ocr/api/tags", headers=headers).status_code == 403
    assert web.vm.starts == 0


def test_without_a_configured_service_it_says_so(web, monkeypatch):
    monkeypatch.setattr(srv, "_ocr", None)
    monkeypatch.delenv("LEANEXPLORE_OCR_URL", raising=False)
    r = web.get("/ocr/api/tags")
    assert r.status_code == 503 and "LEANEXPLORE_OCR_URL" in r.json()["satisfied_when"]
    assert srv._door.status(None)["ocr_ready"] is None
