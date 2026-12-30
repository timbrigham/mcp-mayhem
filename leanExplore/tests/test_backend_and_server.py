"""The container's service over real HTTP with a stand-in for lean_explore, and the MCP surface."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import anyio
import pytest

from leanexplore_core.door import Door
from leanexplore_core.hyperv import HyperVBackend
from leanexplore_server import server as srv

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lx_serve", ROOT / "backend" / "serve.py")
serve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serve)


class Decl:
    def __init__(self, i):
        self.id, self.name, self.informalization = i, "Nat.add", "**Addition.** Adds."

    def model_dump(self):
        return {"id": self.id, "name": self.name, "informalization": self.informalization,
                "source_text": "def add", "dependencies": '["Nat"]', "docstring": None}


class Service:
    engine = types.SimpleNamespace(embedding_client=types.SimpleNamespace(device="cuda"))

    async def search(self, query, limit, rerank_top, packages):
        if query == "boom":
            raise RuntimeError("secret query text")
        return types.SimpleNamespace(count=1, processing_time_ms=3, results=[Decl(7)])

    async def get_by_id(self, i):
        return Decl(i) if i == 7 else None


@pytest.fixture
def url(monkeypatch):
    st = types.ModuleType("lean_explore.models.search_types")
    st.extract_bold_description = lambda s: s.split("**")[1]
    for n in ("lean_explore", "lean_explore.models"):
        monkeypatch.setitem(sys.modules, n, types.ModuleType(n))
    monkeypatch.setitem(sys.modules, "lean_explore.models.search_types", st)
    app = serve.App(Service(), {"package_version": "1.3.0", "data_version": "20260714_172516"})
    h = ThreadingHTTPServer(("127.0.0.1", 0), serve.handler(app))
    threading.Thread(target=h.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % h.server_port
    h.shutdown()


@pytest.fixture
def live(url, monkeypatch):
    """The real door and real HTTP client; only the Hyper-V calls are replaced."""
    b = HyperVBackend("v", url)
    monkeypatch.setattr(b, "state", lambda: "Running")
    monkeypatch.setattr(b, "gpu_free_mb", lambda: 9000)
    monkeypatch.setattr(srv, "_door", Door(b))
    return b


def call(name, **args):
    return anyio.run(lambda: srv.mcp.call_tool(name, args))


def body(result):
    return result.structuredContent if hasattr(result, "structuredContent") else result[1]


def test_search_then_read_a_field_end_to_end(live):
    out = body(call("search_summary", query="addition"))
    assert out["ok"] and out["results"] == [
        {"id": 7, "name": "Nat.add", "description": "Addition."}]
    assert out["source"]["data_date"] == "2026-07-14" and out["source"]["package_version"] == "1.3.0"
    assert body(call("get_source_code", declaration_id=7))["source_text"] == "def add"
    assert body(call("get_dependencies", declaration_id=7))["dependencies"] == ["Nat"]
    miss = body(call("get_module", declaration_id=8))
    assert miss["found"] is False and miss["source"]["data_date"] == "2026-07-14"
    assert body(call("status"))["device"] == "cuda"


def test_a_backend_error_never_carries_the_query(url):
    req = urllib.request.Request(url + "/search", data=json.dumps(
        {"query": "boom", "limit": 1, "rerank_top": 0, "packages": None}).encode())
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    text = e.value.read().decode()
    assert e.value.code == 500 and "RuntimeError" in text and "secret" not in text


@pytest.mark.parametrize("device, batch, visible", [("cpu", "2", "-1"), ("cuda", None, None)])
def test_the_cpu_fallback_limits_the_batch_that_killed_the_container(device, batch, visible,
                                                                     monkeypatch):
    """Upstream's CPU batch of 32 needed ~10 GB and was OOM-killed at a 9 GB cap, 2026-12-30."""
    for k in ("LEAN_EXPLORE_RERANKER_BATCH_SIZE", "CUDA_VISIBLE_DEVICES"):
        monkeypatch.setenv(k, "x")          # so monkeypatch restores it afterwards
        monkeypatch.delenv(k)
    app = serve.App(Service(), {})
    app.load({"device": device})
    assert serve.os.environ.get("LEAN_EXPLORE_RERANKER_BATCH_SIZE") == batch
    assert serve.os.environ.get("CUDA_VISIBLE_DEVICES") == visible


def test_an_unconfigured_server_refuses_with_the_fix(monkeypatch):
    monkeypatch.setattr(srv, "_door", None)
    monkeypatch.delenv("LEANEXPLORE_VM", raising=False)
    out = anyio.run(lambda: srv._guard(srv._search, "x", 1, 0, None))
    assert out["ok"] is False and out["error_type"] == "config" and out["satisfied_when"]


def test_the_surface():
    tools = {t.name: t for t in anyio.run(srv.mcp.list_tools)}
    assert set(tools) == {"search_summary", "get_source_code", "get_source_link", "get_docstring",
                          "get_description", "get_module", "get_dependencies", "status"}
    for name, t in tools.items():
        a = t.annotations
        assert t.title and t.description, name
        assert a.readOnlyHint is True and a.openWorldHint is False, name
        assert "ok" in t.outputSchema["required"], name
        for p in t.inputSchema["properties"].values():
            assert p.get("additionalProperties") is not True, name
    assert srv.mcp.settings.port == 8019


def test_the_call_log_is_off_even_when_asked_for(monkeypatch):
    seen = []
    monkeypatch.setenv("ZPLOG_ENABLED", "1")
    monkeypatch.setattr(srv, "_serve_with_call_log",
                        lambda *a: seen.append(srv.os.environ["ZPLOG_ENABLED"]))
    monkeypatch.setattr(srv, "_door", None)
    monkeypatch.delenv("LEANEXPLORE_VM", raising=False)
    srv.main()
    assert seen == ["0"]


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "example.com"])
def test_only_loopback(host):
    with pytest.raises(SystemExit):
        srv._require_loopback(host)
