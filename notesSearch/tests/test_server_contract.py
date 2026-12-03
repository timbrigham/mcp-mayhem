"""The MCP surface: titled, annotated read-only and closed-world, typed, loopback-only, unlogged."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import anyio

from notes_server import server as srv

HERE = Path(__file__).resolve().parents[1]


def _tools():
    return {t.name: t for t in anyio.run(srv.mcp.list_tools)}


def test_the_tool_set():
    assert set(_tools()) == {"search", "status", "reindex"}


def test_every_tool_is_titled_annotated_read_only_and_typed():
    for name, t in _tools().items():
        assert t.title, name
        a = t.annotations
        assert a is not None and None not in (a.readOnlyHint, a.destructiveHint,
                                              a.idempotentHint, a.openWorldHint), name
        assert a.readOnlyHint is True and a.destructiveHint is False, name
        assert a.openWorldHint is False, name     # nothing here touches a network
        assert t.outputSchema and "ok" in t.outputSchema.get("required", []), name


def test_a_bad_config_is_served_as_a_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_STORE", None)
    monkeypatch.setattr(srv, "CONFIG_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(srv, "DB_PATH", tmp_path / "db" / "i.sqlite3")
    out = anyio.run(lambda: srv._guard("status"))
    assert out["ok"] is False and out["error_type"] == "config" and out["satisfied_when"]


def test_search_end_to_end_through_the_guard(tmp_path, monkeypatch):
    notes = tmp_path / "n"
    notes.mkdir()
    (notes / "a.md").write_bytes(b"four poles\n")
    cfg = tmp_path / "roots.json"
    cfg.write_text(json.dumps({"roots": [{"name": "n", "path": str(notes),
                                          "include": ["*.md"]}]}), encoding="utf-8")
    monkeypatch.setattr(srv, "_STORE", None)
    monkeypatch.setattr(srv, "CONFIG_PATH", cfg)
    monkeypatch.setattr(srv, "DB_PATH", tmp_path / "db" / "i.sqlite3")
    out = anyio.run(lambda: srv._guard("search", '"four poles"'))
    assert out["ok"] is True and out["total"] == 1 and out["complete"] is True


def test_distinct_module_path_and_port():
    assert srv.mcp.settings.port == 8016
    assert srv.__name__ == "notes_server.server"


def test_non_loopback_host_refuses_to_start():
    env = dict(os.environ, NOTESSEARCH_HOST="0.0.0.0")
    r = subprocess.run([sys.executable, "-c", "import notes_server.server"], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "loopback only" in r.stderr


def test_call_log_is_forced_off_in_main():
    src = (HERE / "notes_server" / "server.py").read_text(encoding="utf-8")
    body = src.split("def main()", 1)[1]
    assert 'os.environ["ZPLOG_ENABLED"] = "0"' in body
    assert body.index("ZPLOG_ENABLED") < body.index("_serve_with_call_log")
