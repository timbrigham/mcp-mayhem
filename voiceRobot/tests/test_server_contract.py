"""The MCP surface and the /speak door, with a fake player (no model, no sound card)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import anyio
import numpy as np
import pytest
from starlette.testclient import TestClient

from voice_core import settings as cfg
from voice_core.player import Player
from voice_server import server as srv

HERE = Path(__file__).resolve().parents[1]


class NullSink:
    def __init__(self):
        self.writes = 0

    def open(self, rate): pass
    def write(self, block): self.writes += 1
    def close(self): pass


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "LOCAL", tmp_path)
    srv.reload_config()
    sink = NullSink()
    p = Player(lambda t, v, s: (np.zeros(10, np.float32), 1000), sink)
    monkeypatch.setattr(srv.S, "player", p)
    monkeypatch.setattr(srv.S, "voices", ["af_heart", "am_michael"])
    yield p
    p.close()


def _tools():
    return {t.name: t for t in anyio.run(srv.mcp.list_tools)}


def test_the_tool_set():
    assert set(_tools()) == {"status", "stop", "pause", "resume", "skip", "repeat_last", "say",
                             "configure", "pronounce", "unpronounce", "pronunciations"}


def test_every_tool_is_titled_annotated_closed_world_and_typed():
    for name, t in _tools().items():
        assert t.title, name
        a = t.annotations
        assert a is not None and None not in (a.readOnlyHint, a.destructiveHint,
                                              a.idempotentHint, a.openWorldHint), name
        assert a.destructiveHint is False and a.openWorldHint is False, name
        assert a.readOnlyHint is (name in ("status", "pronunciations")), name
        assert t.outputSchema and "ok" in t.outputSchema.get("required", []), name


def test_speak_route_cleans_and_plays(live):
    client = TestClient(srv.mcp.streamable_http_app())
    r = client.post("/speak", json={"text": "Hello there.\n\n```\ncode\n```", "source": "x"})
    assert r.status_code == 200 and r.json() == {"ok": True, "spoken": True, "paragraphs": 2}
    assert live.status()["source"] == "x" or live.spoken_jobs == 1


def test_speak_route_refuses_bad_bodies(live):
    client = TestClient(srv.mcp.streamable_http_app())
    assert client.post("/speak", content=b"not json").status_code == 400
    r = client.post("/speak", json={"nope": 1})
    assert r.status_code == 400 and r.json()["error_type"] == "validation"
    assert r.json()["satisfied_when"]


def test_disabled_accepts_and_drops(live, tmp_path):
    out = srv.configure(enabled=False)
    assert out["ok"] and out["enabled"] is False
    assert (tmp_path / "settings.json").exists()
    client = TestClient(srv.mcp.streamable_http_app())
    r = client.post("/speak", json={"text": "Hi."})
    assert r.json()["spoken"] is False and r.json()["reason"] == "disabled"
    srv.configure(enabled=True)


def test_configure_validates(live):
    assert srv.configure(voice="nobody")["error_type"] == "validation"
    assert srv.configure(speed=9)["error_type"] == "validation"
    out = srv.configure(voice="am_michael", speed=1.2)
    assert out["ok"] and live.voice == "am_michael" and live.speed == 1.2


def test_unloaded_model_is_a_refusal_naming_the_fix(monkeypatch):
    monkeypatch.setattr(srv.S, "player", None)
    monkeypatch.setattr(srv.S, "loading", False)
    monkeypatch.setattr(srv.S, "load_error", "FileNotFoundError('x')")
    out = srv.stop()
    assert out["ok"] is False and out["error_type"] == "config" and out["satisfied_when"]
    st = srv.status()
    assert st["ok"] and st["ready"] is False and st["state"] == "unloaded"
    monkeypatch.setattr(srv.S, "loading", True)
    assert srv.stop()["error_type"] == "unavailable"


def test_repeat_with_nothing_heard_is_a_usage_refusal(live):
    assert srv.repeat_last()["error_type"] == "usage"


def test_say_returns_the_cleaned_text(live):
    out = srv.say("Read **this** at C:\\x\\y.txt.")
    assert out["ok"] and out["cleaned"] == ["Read this at a file path."]


def test_distinct_module_path_and_port():
    assert srv.mcp.settings.port == 8017
    assert srv.__name__ == "voice_server.server"


def test_non_loopback_host_refuses_to_start():
    env = dict(os.environ, VOICEROBOT_HOST="0.0.0.0")
    r = subprocess.run([sys.executable, "-c", "import voice_server.server"], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "loopback only" in r.stderr


def test_call_log_is_forced_off_in_main():
    src = (HERE / "voice_server" / "server.py").read_text(encoding="utf-8")
    body = src.split("def main()", 1)[1]
    assert 'os.environ["ZPLOG_ENABLED"] = "0"' in body
    assert body.index("ZPLOG_ENABLED") < body.index("_serve_with_call_log")


def test_pronounce_teaches_persists_previews_and_unpronounce_forgets(live, tmp_path):
    out = srv.pronounce("Kokoro", "koh-KOH-roh", preview=True)
    assert out["ok"] and out["previous"] is None and out["previewed"] is True
    assert out["heard_as"] == "koh-KOH-roh." and out["saved_to"].startswith(str(tmp_path))
    assert srv.say("Kokoro loads once.")["cleaned"] == ["koh-KOH-roh loads once."]
    assert srv.pronunciations()["local"] == {"Kokoro": "koh-KOH-roh"}
    again = srv.pronounce("Kokoro", "kokoro", preview=False)
    assert again["previous"] == "koh-KOH-roh" and again["previewed"] is False
    gone = srv.unpronounce("Kokoro")
    assert gone["ok"] and gone["previous"] == "kokoro"
    assert srv.say("Kokoro.")["cleaned"] == ["Kokoro."]
    assert srv.unpronounce("Kokoro")["error_type"] == "usage"


def test_pronounce_overrides_a_default_and_forgetting_restores_it(live):
    out = srv.pronounce("UTC", "universal time", preview=False)
    assert out["default"] == "U T C" and out["heard_as"] == "universal time."
    assert srv.unpronounce("UTC")["heard_as"] == "U T C."


def test_heard_as_exposes_a_term_an_earlier_rule_consumes(live):
    out = srv.pronounce("dae5768", "the old commit", preview=False)
    assert out["ok"] and out["heard_as"] == "a hash."


def test_pronounce_validates(live):
    assert srv.pronounce("", "x")["error_type"] == "validation"
    assert srv.pronounce("_comment", "x")["error_type"] == "validation"
    assert srv.pronounce("a\nb", "x")["error_type"] == "validation"
    assert srv.pronounce("ok", "x" * 300)["error_type"] == "validation"


def test_a_malformed_overlay_is_refused_not_overwritten(live, tmp_path):
    bad = tmp_path / "substitutions.local.json"
    bad.write_bytes(b"{ not json")
    out = srv.pronounce("X1", "ex one", preview=False)
    assert out["error_type"] == "config" and out["satisfied_when"]
    assert bad.read_bytes() == b"{ not json"
    assert srv.pronunciations()["problems"]
