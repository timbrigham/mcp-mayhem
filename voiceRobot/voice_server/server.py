"""voiceRobot: local text-to-speech read-back of Claude Code replies, served to THIS HOST only.

Run (with the voice venv's python, which carries kokoro-onnx, sounddevice and mcp):
    python -m voice_server.server
    # VOICEROBOT_MODEL   kokoro .onnx model   (default %LOCALAPPDATA%\\voiceRobot\\models\\kokoro-v1.0.onnx)
    # VOICEROBOT_VOICES  kokoro voices .bin   (default beside the model, voices-v1.0.bin)
    # VOICEROBOT_HOME    settings + local substitution overlay (default %LOCALAPPDATA%\\voiceRobot)
    # VOICEROBOT_HOST    must be loopback (default 127.0.0.1); VOICEROBOT_PORT (default 8017)

Built 2026-12-06 at Tim's request (relayed by zeroparadox-05, confirmed by Tim in the mcpdev
session the same day). Spec: the queue note `mcpdev-local-voice-tts-2026-12-06.md`.

TWO DOORS, ONE PROCESS, so the model is loaded once:
    POST /speak   the Stop hook's door. Plain JSON, no MCP session, because the hook must be
                  a stdlib one-shot that returns in milliseconds. Body {"text", "source"?}.
    /mcp          the control surface: status, stop, pause, resume, skip, repeat_last, say,
                  configure. It is deliberately NOT the trigger: a tool as trigger would make
                  the model re-send every reply as an argument, doubling the context, and it
                  would fail silently whenever the model forgot to call it.

⚠ THE MODULE PATH ``voice_server.server`` IS LOAD-BEARING. The supervisor identifies a server by
process name plus a command-line substring and force-kills every match; it neither contains nor
is contained in any other entry's match.

⛔ THE HTTP CALL LOG IS FORCED OFF HERE, NOT LEFT TO ENV. Every /speak body is a full assistant
reply — private project content — and `.mcp-local` is pushed to GitHub by the supervisor's
backup. Same reasoning, same line, as notesSearch.
"""

from __future__ import annotations

import ipaddress
import json
import os
import sys
import threading
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcpcommon.calllog import serve as _serve_with_call_log  # noqa: E402
from mcpcommon.iserror import install as _install_is_error, install_resource_classification  # noqa: E402

from voice_core import settings as cfg  # noqa: E402
from voice_core.clean import clean_for_speech  # noqa: E402
from voice_core.player import Player, SoundDeviceSink, kokoro_backend  # noqa: E402
from voice_server.results import (ConfigureResult, ControlResult, PronounceResult,  # noqa: E402
                                  PronunciationsResult, SayResult, StatusResult)

HERE = Path(__file__).resolve().parents[1]
_MODELS = cfg.LOCAL / "models"
MODEL_PATH = Path(os.environ.get("VOICEROBOT_MODEL") or _MODELS / "kokoro-v1.0.onnx")
VOICES_PATH = Path(os.environ.get("VOICEROBOT_VOICES") or MODEL_PATH.parent / "voices-v1.0.bin")
HOST = os.environ.get("VOICEROBOT_HOST", "127.0.0.1")
MAX_TEXT = 400_000          # characters; a reply larger than this is refused, not truncated


def _require_loopback(host: str) -> None:
    try:
        ok = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        ok = False
    if not ok:
        raise SystemExit("voiceRobot refuses VOICEROBOT_HOST=%r: it receives private reply text "
                         "and binds loopback only (127.0.0.1, ::1 or localhost)" % host)


_require_loopback(HOST)

mcp = FastMCP(
    "voiceRobot",
    instructions="""Local text-to-speech read-back of Claude Code replies (Kokoro, on this host).

Replies are spoken AUTOMATICALLY by a Stop hook; nothing here needs calling for that, and you
must not call say() to read your own reply aloud (it would be read twice).

These tools are the remote control, for when the user asks: status(), stop(), pause(),
resume(), skip() (next paragraph), repeat_last(), say(text) (read given text), and
configure(voice=, speed=, enabled=). A new reply always cuts off the one playing.

PRONUNCIATION: when the user says a word is read wrongly, call pronounce(term, say_as) with
a phonetic respelling ('koh-KOH-roh'). Matching is case-sensitive and whole-word.
Check `heard_as` in the result: if it is not the respelling, an earlier rule ate the term.
pronunciations() lists them; unpronounce(term) removes one.""",
    host=HOST,
    port=int(os.environ.get("VOICEROBOT_PORT", "8017")),
)

_install_is_error(mcp)
install_resource_classification(mcp)

# Every control changes playback state, so none is read-only; none touches a network or
# destroys anything. status() is the one pure read.
_READ = dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_CTRL = dict(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_ACT = dict(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


class VoiceError(Exception):
    def __init__(self, error_type: str, what: str, satisfied_when: str):
        super().__init__(what)
        self.error_type = error_type
        self.satisfied_when = satisfied_when


class _State:
    player: Optional[Player] = None
    voices: list[str] = []
    load_error: Optional[str] = None
    loading = False
    received = 0
    settings: cfg.Settings = cfg.Settings()
    settings_error: Optional[str] = None
    subs: dict = {}
    sub_problems: list[str] = []


S = _State()


def load_model() -> None:
    """Load Kokoro once, in the background, so the HTTP doors answer while it loads."""
    S.loading = True
    try:
        if not MODEL_PATH.exists() or not VOICES_PATH.exists():
            raise FileNotFoundError("model files missing: %s / %s" % (MODEL_PATH, VOICES_PATH))
        synth, voices = kokoro_backend(str(MODEL_PATH), str(VOICES_PATH))
        S.voices = voices
        S.player = Player(synth, SoundDeviceSink(), S.settings.voice, S.settings.speed)
        S.load_error = None
    except Exception as exc:  # noqa: BLE001 - served as a refusal, never a dead server
        S.load_error = repr(exc)
    finally:
        S.loading = False


def reload_config() -> None:
    S.settings, S.settings_error = cfg.load_settings()
    S.subs, S.sub_problems = cfg.load_substitutions()


def _player() -> Player:
    if S.player is None:
        if S.loading:
            raise VoiceError("unavailable", "the voice model is still loading",
                             "status() reports ready: true (loading takes a few seconds after a start)")
        raise VoiceError("config", "the voice model did not load: %s" % S.load_error,
                         "the model files exist at %s and %s and the service is restarted"
                         % (MODEL_PATH, VOICES_PATH))
    return S.player


def _refusal(exc: VoiceError) -> dict:
    return {"ok": False, "error_type": exc.error_type, "error": str(exc),
            "satisfied_when": exc.satisfied_when}


def ingest(text: str, source: str) -> dict:
    """Shared by /speak and say(): clean, then preempt. A disabled service accepts and drops."""
    S.received += 1
    if len(text) > MAX_TEXT:
        raise VoiceError("validation", "text is %d characters, over the %d limit"
                         % (len(text), MAX_TEXT), "text is at most %d characters" % MAX_TEXT)
    paragraphs = clean_for_speech(text, S.subs, S.settings.cues)
    if not S.settings.enabled:
        return {"ok": True, "spoken": False, "reason": "disabled", "paragraphs": len(paragraphs)}
    if not paragraphs:
        return {"ok": True, "spoken": False, "reason": "nothing speakable", "paragraphs": 0}
    _player().speak(paragraphs, source)
    return {"ok": True, "spoken": True, "paragraphs": len(paragraphs), "cleaned": paragraphs}


@mcp.custom_route("/speak", methods=["POST"])
async def speak_route(request: Request) -> JSONResponse:
    try:
        body = json.loads(await request.body() or b"{}")
        text = body.get("text")
        if not isinstance(text, str):
            raise VoiceError("validation", "body.text must be a string",
                             'POST a JSON object {"text": "...", "source": "..."}')
        out = ingest(text, str(body.get("source") or "hook"))
        out.pop("cleaned", None)                 # the hook does not read it; keep replies small
        return JSONResponse(out)
    except VoiceError as exc:
        code = {"validation": 400, "unavailable": 503}.get(exc.error_type, 500)
        return JSONResponse(_refusal(exc), status_code=code)
    except ValueError as exc:
        return JSONResponse(_refusal(VoiceError("validation", "body is not JSON: %s" % exc,
                                                "the body is a JSON object")), status_code=400)


def _guard(fn) -> dict:
    try:
        return {"ok": True, **fn()}
    except VoiceError as exc:
        return _refusal(exc)


def _state() -> str:
    return _player().status()["state"]


@mcp.tool(title="Voice status", annotations=ToolAnnotations(title="Voice status", **_READ))
def status() -> StatusResult:
    """Whether the model is loaded (`ready`), whether read-back is `enabled`, what is playing
    (`state` idle/speaking/paused, `paragraph` of `paragraphs`, `source`, `received_at` UTC),
    the current voice and speed, available `voices`, counters, and the last audio or synthesis
    error. Answers even while the model is loading or failed to load."""
    base = {"ready": S.player is not None, "enabled": S.settings.enabled,
            "voice": S.settings.voice, "speed": S.settings.speed, "received": S.received,
            "load_error": S.load_error or S.settings_error, "voices": S.voices,
            "substitutions": len(S.subs), "substitution_problems": S.sub_problems,
            "settings_path": str(cfg.LOCAL / "settings.json"), "model_path": str(MODEL_PATH)}
    if S.player is not None:
        base.update(S.player.status())
    else:
        base.setdefault("state", "loading" if S.loading else "unloaded")
    return {"ok": True, **base}


@mcp.tool(title="Stop speaking", annotations=ToolAnnotations(title="Stop speaking", **_CTRL))
def stop() -> ControlResult:
    """Stop and discard what is playing. The reply stays available to repeat_last()."""
    return _guard(lambda: {"action": "stop", "changed": _player().stop(), "state": _state()})


@mcp.tool(title="Pause", annotations=ToolAnnotations(title="Pause", **_CTRL))
def pause() -> ControlResult:
    """Pause mid-paragraph. A NEW reply arriving while paused replaces the paused one and plays;
    use configure(enabled=false) to silence new replies."""
    return _guard(lambda: {"action": "pause", "changed": _player().pause(), "state": _state()})


@mcp.tool(title="Resume", annotations=ToolAnnotations(title="Resume", **_CTRL))
def resume() -> ControlResult:
    """Resume from where pause() stopped."""
    return _guard(lambda: {"action": "resume", "changed": _player().resume(), "state": _state()})


@mcp.tool(title="Skip paragraph", annotations=ToolAnnotations(title="Skip paragraph", **_ACT))
def skip() -> ControlResult:
    """Jump to the next paragraph. On the last paragraph it stops. `paragraph` is the new
    0-based index, null when stopped."""
    def run():
        p = _player()
        nxt = p.skip()
        return {"action": "skip", "changed": nxt is not None or p.status()["state"] == "idle",
                "paragraph": nxt, "state": p.status()["state"]}
    return _guard(run)


@mcp.tool(title="Repeat last reply", annotations=ToolAnnotations(title="Repeat last reply", **_ACT))
def repeat_last() -> ControlResult:
    """Read the last reply again from the start (cuts off anything playing)."""
    def run():
        changed = _player().repeat_last()
        if not changed:
            raise VoiceError("usage", "no reply has been received since the service started",
                             "a reply has been spoken since the last restart")
        return {"action": "repeat_last", "changed": True, "state": _state()}
    return _guard(run)


@mcp.tool(title="Read text aloud", annotations=ToolAnnotations(title="Read text aloud", **_ACT))
def say(text: str) -> SayResult:
    """Read `text` aloud now, cleaned the same way replies are (code, paths, hashes and markdown
    dropped; symbols spelled out). Cuts off anything playing. Returns the cleaned paragraphs.
    Do NOT use this to read your own reply: the Stop hook already does that."""
    def run():
        out = ingest(text, "say")
        out.pop("ok", None)
        return {"paragraphs": out.get("paragraphs", 0), "cleaned": out.get("cleaned", [])}
    return _guard(run)


@mcp.tool(title="Configure voice", annotations=ToolAnnotations(title="Configure voice", **_CTRL))
def configure(voice: Optional[str] = None, speed: Optional[float] = None,
              enabled: Optional[bool] = None) -> ConfigureResult:
    """Change and PERSIST any of: `voice` (one of status().voices, e.g. af_heart, am_michael,
    bf_emma), `speed` (0.5 to 2.0), `enabled` (false silences new replies and stops the current
    one). Omitted fields are unchanged. Takes effect from the next sentence."""
    def run():
        s = S.settings
        if voice is not None:
            if S.voices and voice not in S.voices:
                raise VoiceError("validation", "unknown voice %r" % voice,
                                 "voice is one of status().voices")
            s.voice = voice
        if speed is not None:
            if not 0.5 <= speed <= 2.0:
                raise VoiceError("validation", "speed %r is out of range" % speed,
                                 "0.5 <= speed <= 2.0")
            s.speed = float(speed)
        if enabled is not None:
            s.enabled = bool(enabled)
        if S.player is not None:
            S.player.voice, S.player.speed = s.voice, s.speed
            if not s.enabled:
                S.player.stop()
        cfg.save_settings(s)
        return {"voice": s.voice, "speed": s.speed, "enabled": s.enabled,
                "saved_to": str(cfg.LOCAL / "settings.json")}
    return _guard(run)


MAX_TERM = 100
MAX_SAY_AS = 200


def _check_term(term: str) -> str:
    t = term.strip()
    if not t or len(t) > MAX_TERM or "\n" in t or t.startswith("_"):
        raise VoiceError("validation", "term %r is not usable" % term,
                         "term is 1-%d characters on one line and does not start with '_'"
                         % MAX_TERM)
    return t


def _heard_as(term: str) -> str:
    """What the cleaner now makes of the bare term: the honest preview. It exposes the case
    where an earlier rule (path, hash, URL) eats the term before the table is consulted."""
    return " ".join(clean_for_speech(term, S.subs, S.settings.cues))


@mcp.tool(title="Teach a pronunciation",
          annotations=ToolAnnotations(title="Teach a pronunciation", **_CTRL))
def pronounce(term: str, say_as: str, preview: bool = True) -> PronounceResult:
    """Teach how `term` is spoken: every later reply says `say_as` wherever `term` appears.
    Saved to the LOCAL overlay (%LOCALAPPDATA%\\voiceRobot\\substitutions.local.json, never the
    repo), so private names are fine. Overrides the default table for the same term.

    Matching is CASE-SENSITIVE. A term that starts and ends with a letter or digit matches
    whole words only ('ZP' does not touch 'ZPLEDGER'); a symbol matches anywhere. Teach each
    casing you need ('Kokoro' and 'kokoro' are two terms).

    Write `say_as` as you would spell it for a person: 'zee pee', 'koh-KOH-roh', 'Lean four'.
    An empty `say_as` makes the term silent.

    `preview` (default true) speaks the result now, cutting off anything playing. `heard_as` is
    what the cleaner makes of the bare term after the change: if it is NOT your `say_as`, an
    earlier rule (path, hash, link) consumes the term before pronunciations apply."""
    def run():
        t = _check_term(term)
        if len(say_as) > MAX_SAY_AS or "\n" in say_as:
            raise VoiceError("validation", "say_as is not usable",
                             "say_as is at most %d characters on one line" % MAX_SAY_AS)
        default_table, _ = cfg.load_default_substitutions()
        try:
            previous, path = cfg.set_local_substitution(t, say_as.strip())
        except (OSError, ValueError) as exc:
            raise VoiceError("config", "the local pronunciation file could not be updated: %s"
                             % exc, "%s is valid JSON (an object) and writable; fix or delete it"
                             % cfg.local_substitutions_path())
        reload_config()
        heard = _heard_as(t)
        previewed = False
        if preview and S.player is not None and S.settings.enabled and heard:
            S.player.speak([heard], "pronounce", remember=False)
            previewed = True
        return {"term": t, "say_as": say_as.strip(), "previous": previous,
                "default": default_table.get(t), "heard_as": heard, "previewed": previewed,
                "saved_to": str(path)}
    return _guard(run)


@mcp.tool(title="Forget a pronunciation",
          annotations=ToolAnnotations(title="Forget a pronunciation", **_CTRL))
def unpronounce(term: str) -> PronounceResult:
    """Remove a taught pronunciation from the local overlay. If the default table also has the
    term, its default (`default`) applies again. A term that only the default table holds cannot
    be removed; override it with pronounce() instead."""
    def run():
        t = _check_term(term)
        try:
            local = cfg.read_local_substitutions()
        except (OSError, ValueError) as exc:
            raise VoiceError("config", "the local pronunciation file is unreadable: %s" % exc,
                             "%s is valid JSON (an object); fix or delete it"
                             % cfg.local_substitutions_path())
        if t not in local:
            raise VoiceError("usage", "%r is not a taught pronunciation" % t,
                             "term is one of pronunciations().local (case-sensitive)")
        previous, path = cfg.set_local_substitution(t, None)
        reload_config()
        default_table, _ = cfg.load_default_substitutions()
        return {"term": t, "say_as": None, "previous": previous, "default": default_table.get(t),
                "heard_as": _heard_as(t), "previewed": False, "saved_to": str(path)}
    return _guard(run)


@mcp.tool(title="List pronunciations",
          annotations=ToolAnnotations(title="List pronunciations", **_READ))
def pronunciations() -> PronunciationsResult:
    """Every pronunciation in force: `local` (taught with pronounce(), wins on conflict) and
    `default` (the public table shipped with the service). Problems reading either file are
    listed in `problems`, and the service keeps running on what it could read."""
    def run():
        default_table, problems = cfg.load_default_substitutions()
        try:
            local = {k: v for k, v in cfg.read_local_substitutions().items()
                     if not k.startswith("_")}
        except (OSError, ValueError) as exc:
            local, problems = {}, problems + [str(exc)]
        return {"local": local, "default": default_table, "problems": problems,
                "local_path": str(cfg.local_substitutions_path())}
    return _guard(run)


@mcp.resource(
    "docs://voicerobot/readme",
    name="voiceRobot README",
    title="voiceRobot - local voice read-back",
    description="How replies reach the speaker, what is cleaned, and the controls.",
    mime_type="text/markdown",
)
def _readme() -> str:
    path = HERE / "README.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        return "README could not be read at %s: %s" % (path, exc)


def main() -> None:
    os.environ["ZPLOG_ENABLED"] = "0"          # see the module docstring: bodies are private
    reload_config()
    threading.Thread(target=load_model, daemon=True, name="voice-load").start()
    _serve_with_call_log(mcp, "voiceRobot")


if __name__ == "__main__":
    main()
