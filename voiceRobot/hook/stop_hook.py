"""Claude Code Stop hook: hand the finished reply to voiceRobot, then get out of the way.

Registered in USER settings with `"async": true`, so Claude Code never waits on it. Standard
library only, so it runs under any Python and imports nothing the service's venv may lack.

⛔ IT FAILS OPEN AND SILENT, ALWAYS. Every path exits 0 with no output: a read-back that is
down, slow, or confused must never surface in a session or block one. That is the deliberate
opposite of this repo's gates, and it is correct here because nothing downstream DECIDES
anything from read-back — a missed reply costs a listener one paragraph of silence, while a
hook error costs a working session its attention. Failures are therefore visible from the
other side only: voiceRobot status() counts `received`, so a hook that stopped arriving shows
as a counter that stopped moving.

The text is the payload's `last_assistant_message` (documented for Stop hooks). The transcript
fallback is best effort for older clients: the transcript's record shape is not documented.

Cleaning happens in the SERVICE, not here, so that tuning what is read never means editing a
file referenced from user settings.
"""

import json
import os
import sys
import urllib.request

URL = os.environ.get("VOICEROBOT_URL", "http://127.0.0.1:8017/speak")
TIMEOUT = 2.0


def _from_transcript(path):
    with open(path, "rb") as fh:
        lines = fh.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines[-400:]):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        parts = [c.get("text", "") for c in content or [] if isinstance(c, dict)
                 and c.get("type") == "text"]
        if any(parts):
            return "\n\n".join(parts)
    return None


def main():
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
    text = payload.get("last_assistant_message")
    if not isinstance(text, str) or not text.strip():
        path = payload.get("transcript_path")
        text = _from_transcript(path) if path else None
    if not text or not text.strip():
        return
    source = os.path.basename(str(payload.get("cwd") or "").rstrip("\\/")) or "hook"
    body = json.dumps({"text": text, "source": source}).encode("utf-8")
    req = urllib.request.Request(URL, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=TIMEOUT).close()


if __name__ == "__main__":
    try:
        main()
    except BaseException:  # noqa: BLE001 - fail open and silent, see the module docstring
        pass
    sys.exit(0)
