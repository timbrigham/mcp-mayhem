"""The Stop hook: posts the reply, and is silent with exit 0 whatever goes wrong."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "hook" / "stop_hook.py"


def run(stdin: bytes, url: str):
    import os
    env = dict(os.environ, VOICEROBOT_URL=url)
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True,
                          env=env, timeout=30)


def serve():
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.handle_request, daemon=True).start()
    return httpd, got


def test_posts_last_assistant_message_with_source():
    httpd, got = serve()
    url = "http://127.0.0.1:%d/speak" % httpd.server_port
    r = run(json.dumps({"last_assistant_message": "Done. ε₀ ≤ ∞.", "cwd": "C:\\W\\proj"}).encode(), url)
    assert r.returncode == 0 and r.stdout == b"" and r.stderr == b""
    assert got == [{"text": "Done. ε₀ ≤ ∞.", "source": "proj"}]


def test_falls_back_to_the_transcript(tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_bytes(b"\n".join(json.dumps(x).encode() for x in [
        {"type": "user", "message": {"role": "user", "content": "q"}},
        {"type": "assistant", "message": {"role": "assistant",
                                          "content": [{"type": "text", "text": "From transcript."}]}},
    ]))
    httpd, got = serve()
    url = "http://127.0.0.1:%d/speak" % httpd.server_port
    r = run(json.dumps({"transcript_path": str(t)}).encode(), url)
    assert r.returncode == 0 and got and got[0]["text"] == "From transcript."


def test_silent_exit_zero_when_the_service_is_down_or_input_is_junk():
    for stdin in (b"not json", b"", json.dumps({"last_assistant_message": "x"}).encode()):
        r = run(stdin, "http://127.0.0.1:9/speak")
        assert r.returncode == 0 and r.stdout == b"" and r.stderr == b""


def test_hook_is_stdlib_only():
    src = HOOK.read_text(encoding="utf-8")
    imports = {ln.split()[1].split(".")[0] for ln in src.splitlines()
               if ln.startswith(("import ", "from "))}
    assert imports <= {"json", "os", "sys", "urllib"}
