# voiceRobot

Local text-to-speech read-back of Claude Code replies. Everything runs on this host, with no
cloud service involved: the model is [Kokoro](https://github.com/thewh1teagle/kokoro-onnx) via
`kokoro-onnx`, and audio plays through `sounddevice`.

Built for reading along. It speaks the **full** reply, paragraph by paragraph, while you read
it. It does not summarise, and it injects nothing into the conversation.

## How a reply reaches the speaker

    Claude Code finishes a reply
      -> Stop hook (async, user settings)       hook/stop_hook.py, stdlib only
           POST 127.0.0.1:8017/speak {"text", "source"}
      -> voiceRobot (resident, supervised)      voice_server/server.py
           clean -> paragraphs -> sentences -> Kokoro -> audio device

- **The model loads once.** Synthesis runs at about 0.2x real time on CPU once warm. Each
  paragraph is split into sentences, and each sentence plays while the next one is being
  synthesised, so speech starts about 0.3 s after the reply arrives.
- **Replies over 400,000 characters are refused, not truncated.**
- **A new reply preempts the old one.** The cut lands within 0.1 s. It also clears a pause,
  because the pause belonged to the reply being replaced.
- **The hook fails open and silent.** If the service is down or slow, the hook still exits 0
  with no output, so Claude Code never sees an error from read-back. To check that replies are
  arriving, watch `received` in `status()`.

## Cleaning (voice_core/clean.py)

Code blocks are dropped and a short cue is spoken where they stood ("Code block.", which you
can configure or set to empty), so you can keep your place. Paths, URLs, hashes and UUIDs
become short cues ("a file path", "a link", "a hash", "an id"). Markdown syntax is stripped,
links are read as their text, and tables are read row by row. Symbols are spelled out from
`config/substitutions.json`. A local overlay at
`%LOCALAPPDATA%\voiceRobot\substitutions.local.json` is merged over it, key by key; use it
for private terms. Edit the overlay with the pronunciation tools rather than by hand.

Matching is case-sensitive. A term that starts and ends with a letter or digit matches whole
words only, so `DB` leaves `DBNAME` alone. A symbol matches anywhere.

## Controls (MCP at http://127.0.0.1:8017/mcp)

`status`, `stop`, `pause`, `resume`, `skip` (next paragraph), `repeat_last`, `say(text)`,
`configure(voice, speed, enabled)`, and the pronunciation tools:

- `pronounce(term, say_as)` teaches a term and speaks the result. It also returns `heard_as`,
  which is what the cleaner actually makes of the term. If `heard_as` differs from your
  `say_as`, an earlier rule (path, hash, link) is consuming the term first.
- `unpronounce(term)` forgets a taught term and restores any default.
- `pronunciations()` lists the local and default tables.

`configure` persists its changes to
`%LOCALAPPDATA%\voiceRobot\settings.json`. The MCP server is the remote control, not the
trigger. Using a tool as the trigger would make the model re-send every reply as an argument,
and the reply would be lost whenever the model forgot to make the call.

## Configuration

| env var | default |
|---|---|
| `VOICEROBOT_MODEL` | `%LOCALAPPDATA%\voiceRobot\models\kokoro-v1.0.onnx` |
| `VOICEROBOT_VOICES` | `voices-v1.0.bin` beside the model |
| `VOICEROBOT_HOME` | `%LOCALAPPDATA%\voiceRobot` (settings and the local substitution overlay) |
| `VOICEROBOT_HOST` / `VOICEROBOT_PORT` | `127.0.0.1` / `8017`; a non-loopback host is refused |
| `VOICEROBOT_URL` (hook) | `http://127.0.0.1:8017/speak` |

## Install

1. Create a venv and run `python -m pip install -r requirements.lock`. Every version is pinned,
   and nothing updates itself.
2. Download `kokoro-v1.0.onnx` and `voices-v1.0.bin` from the kokoro-onnx release
   `model-files-v1.0`. Keep them out of any git work tree.
3. Add the supervisor entry. The `voiceRobot` block in `mcpSupervisor/mcp-servers.sample.json`
   shows the shape; set `exe` to the venv's python and `VOICEROBOT_MODEL` to the model's path.
4. Register the controls: `claude mcp add --scope user --transport http voiceRobot http://127.0.0.1:8017/mcp`.
5. Add the hook to `~/.claude/settings.json`:

       "hooks": {"Stop": [{"hooks": [{"type": "command", "async": true,
         "command": "\"<venv>/Scripts/python.exe\" \"<repo>/voiceRobot/hook/stop_hook.py\""}]}]}

## Tests

    <venv python> -m pytest -q      # ~8 s; no model or sound card needed
