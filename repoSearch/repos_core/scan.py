"""Read many pinned files and test each one. Runs as its OWN PROCESS, never inside the server.

A regular expression can take unbounded time and `re` holds the interpreter lock while it runs:
on 2026-12-24 one pattern on one file froze the whole server until the supervisor restarted it.
Here the parent can kill the process, and it keeps every file reported before that.

stdin   {"mode": "lines"|"decls", "budget": seconds, "files": [[number, blob, path, [git dir]]], ...}
stdout  one JSON line per file: [number, null if unread, or matches, [the first of them]]
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time

import decls

KEEP = 200                          # matches returned per file; the count is always complete


def main() -> None:
    job = json.loads(sys.stdin.buffer.read())
    deadline = time.monotonic() + job["budget"]
    if job["mode"] == "lines":
        rx = re.compile(job["pattern"], re.I if job["ignore_case"] else 0)

        def test(text, path):
            return [{"line": n, "text": l.strip()[:400]}
                    for n, l in enumerate(text.split("\n"), 1) if rx.search(l.rstrip("\r"))]
    else:
        rx = re.compile(job["pattern"], re.I if job["ignore_case"] else 0) if job["pattern"] else None

        def test(text, path):
            return decls.find(text, path, job["name"], job["match"], rx)
    git: dict = {}

    def read(oid, dirs):
        for d in dirs:
            if d not in git:
                git[d] = subprocess.Popen(["git", "--git-dir", d, "cat-file", "--batch"],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL)
            p = git[d]
            try:
                p.stdin.write(oid.encode() + b"\n")
                p.stdin.flush()
                head = p.stdout.readline().split()
            except OSError:
                continue
            if len(head) == 3 and head[1] == b"blob":
                data = p.stdout.read(int(head[2]))
                p.stdout.read(1)
                return data.decode("utf-8", "replace")
        return None

    out = sys.stdout.buffer
    for number, oid, path, dirs in job["files"]:
        if time.monotonic() > deadline:
            break
        text = read(oid, dirs)
        found = None if text is None else test(text, path)
        out.write(json.dumps([number, None if found is None else len(found),
                              (found or [])[:KEEP]]).encode() + b"\n")
        out.flush()
    for p in git.values():
        p.stdin.close()
        p.wait()


if __name__ == "__main__":
    main()
