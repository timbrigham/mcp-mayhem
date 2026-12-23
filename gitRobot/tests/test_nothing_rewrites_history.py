"""gitRobot rewrites no history, and this fails if a way to do it comes back.

It served `squash` from 2026-08-29 and `rebase` until 2026-12-23, while its own startup text
said history-rewriting was "not exposed". Nothing compared the two. Tim, 2026-12-23: squash
"was never meant to be exposed", and of rebase, "I don't think we should be allowing it".
"""
import asyncio

import pytest

from core import cli
from core.errors import RefusalError
from gitrobot_server import server

REWRITERS = ("squash", "rebase", "amend", "reset", "filter", "force")


def test_no_served_tool_or_parameter_rewrites_history():
    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) > 15, "the roster did not load, so an absence here would mean nothing"
    names = [t.name for t in tools]
    names += [p for t in tools for p in t.inputSchema.get("properties", {})]
    assert not [n for n in names if any(w in n.lower() for w in REWRITERS)]


@pytest.mark.parametrize("name", ["squash", "rebase"])
def test_the_engine_has_no_method_for_it(robot, name):
    """A tool is a thin wrapper, so a surviving engine method is one line from returning."""
    assert hasattr(robot, "merge"), "wrong object: this is not the engine"
    assert not hasattr(robot, name)


@pytest.mark.parametrize("name", ["squash", "rebase"])
def test_the_command_line_has_no_verb_for_it(name, capsys):
    with pytest.raises(SystemExit):
        cli.main([name, "main", "--reason", "r"])
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("op", ["rebase", "commit-tree", "update-ref"])
def test_the_refusal_does_not_point_at_a_tool_that_is_gone(robot, op):
    with pytest.raises(RefusalError) as e:
        robot.read(op, ["HEAD"])
    text = str(e.value) + str(e.value.alternative)
    assert "does not rewrite history" in text and "stop and ask" in text
    assert "squash(" not in text and "rebase(" not in text
    assert "mediated, not forbidden" not in text


def test_the_startup_text_says_so():
    text = " ".join(server.mcp.instructions.split())
    assert "no squash, no rebase and no force-push" in text
