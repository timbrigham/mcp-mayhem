from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import anyio
import pytest

from repos_server import server as srv      # puts the repository root on sys.path
from mcpcommon.vocabulary import ERROR_TYPES

HERE = Path(__file__).resolve().parents[1]
READERS = {"search", "locate", "read_file", "versions", "compare", "status",
           "find_declaration", "search_lines"}


def _tools():
    return {t.name: t for t in anyio.run(srv.mcp.list_tools)}


def test_every_tool_is_titled_annotated_and_typed_and_only_add_writes():
    tools = _tools()
    assert set(tools) == READERS | {"add_versions"}
    for name, t in tools.items():
        a = t.annotations
        assert t.title and None not in (a.readOnlyHint, a.destructiveHint, a.idempotentHint,
                                        a.openWorldHint), name
        assert a.readOnlyHint is (name in READERS) and a.destructiveHint is False, name
        assert a.openWorldHint is (name in {"read_file", "add_versions"}), name
        assert "ok" in t.outputSchema["required"], name


def test_a_refusal_is_typed(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_INDEX", None)
    monkeypatch.setattr(srv, "HOME", tmp_path)
    out = anyio.run(lambda: srv._guard("search", "x"))
    assert out["ok"] is False and out["error_type"] in ERROR_TYPES and out["satisfied_when"]


@pytest.mark.parametrize("tool, args", [("status", {}), ("versions", {})])
def test_success_matches_its_declared_schema(tmp_path, monkeypatch, tool, args):
    monkeypatch.setattr(srv, "_INDEX", None)
    monkeypatch.setattr(srv, "HOME", tmp_path)
    _, structured = anyio.run(lambda: srv.mcp.call_tool(tool, args))
    assert structured["ok"] is True


def test_identity_port_and_call_log():
    assert srv.mcp.settings.port == 8018 and srv.__name__ == "repos_server.server"
    body = (HERE / "repos_server" / "server.py").read_text(encoding="utf-8").split("def main()")[1]
    assert body.index('"ZPLOG_ENABLED"] = "0"') < body.index("_serve_with_call_log")


def test_the_default_home_is_not_under_appdata():
    env = {k: v for k, v in os.environ.items() if k != "REPOSEARCH_HOME"}
    r = subprocess.run([sys.executable, "-c", "import repos_server.server as s; print(s.HOME)"],
                       cwd=HERE, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "appdata" not in r.stdout.lower() and r.stdout.strip().endswith("repoSearch")


def test_non_loopback_host_refuses_to_start():
    r = subprocess.run([sys.executable, "-c", "import repos_server.server"], cwd=HERE,
                       env=dict(os.environ, REPOSEARCH_HOST="0.0.0.0"), capture_output=True,
                       text=True, timeout=60)
    assert r.returncode != 0 and "loopback only" in r.stderr
