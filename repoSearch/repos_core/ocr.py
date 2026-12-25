"""Read photos of book pages with a local model and save the text as one Markdown file.

    python -m repos_core.ocr <folder with .jpg/.png photos> --title "Author, Title (year)"

Writes OCR.md in that folder and changes nothing else. Needs Pillow, and Ollama running on this host
with the glm-ocr model. The paper index picks the file up like any other and gives results by page.
Run it again after adding photos: only new or changed ones are read, because each section carries
the SHA-256 of its photo.

⚠ THE TEXT IS FOR FINDING A PAGE, NEVER FOR QUOTING IT. Measured 2026-12-25 on 12 phone photos: on
sharp ones the prose is close to word-perfect, but on blurred ones the model writes a plausible
wrong word ("manipulate" for "duplicate") instead of a visibly broken one, gets formulas wrong in
ways that look right, and leaves sentences out without a mark.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MARK = "<!-- page-photos v1 -->"
NAME = "OCR.md"
MODEL = "glm-ocr"
HOST = "http://127.0.0.1:11434"
PHOTO_EXT = (".jpg", ".jpeg", ".png")
SIDE = 2000
# What is sent, in the order tried: (longest side, [(top, bottom) of each part]). On 10 of 213
# photos (2026-12-25) the model fell into repeating one line at the first; another size, or the page
# as two overlapping halves, got 8 of them read. The other 2 are contents pages with dotted lines.
# A repetition penalty also ends the loop, but it scrambles the wording.
TRIES = ((SIDE, [(0, 1)]), (1600, [(0, 1)]), (SIDE, [(0, .56), (.46, 1)]))
MAX_TOKENS = 6000
_SECTION = re.compile(r"^<!-- photo (\{.*\}) -->$", re.M)


def page_labels(names: list[str], index_md: str = "") -> dict[str, str]:
    """The printed page each photo shows: from `p041_...`, `index_p474_475`, `contents_xiii`; else
    from a table row `| <file> | <page> |` in the folder's INDEX.md; else the file's own name."""
    rows = dict(re.findall(r"^\|\s*([^|\s]+)\s*\|\s*([^|]+?)\s*\|", index_md, re.M))
    out = {}
    for n in names:
        stem = Path(n).stem
        m = re.search(r"(?:^|_)p(\d+)(?:_(\d{2,}))?(?=_|$)", stem)
        c = re.match(r"contents_([ivxlc]+|\d+)(?=_|$)", stem)
        out[n] = ("%d-%d" % (int(m[1]), int(m[2])) if m[2] else str(int(m[1]))) if m else \
            "contents %s" % c[1] if c else rows.get(n) or re.sub(r"_retake\d*$", "", stem)
    return out


def parse(text: str) -> list[dict]:
    """The sections of an OCR.md: [{file, sha256, page, model, text}]."""
    ms = list(_SECTION.finditer(text))
    return [{**json.loads(m[1]), "text": text[m.end():ms[k + 1].start() if k + 1 < len(ms)
                                              else len(text)].strip("\n")} for k, m in enumerate(ms)]


def pages_of(text: str) -> list[tuple[str, str, bool]]:
    """[(printed page, text, whether any photo of it was read)] in page order. Retakes of one page become ONE page holding the text
    of each: where a blurred photo reads wrongly, another often reads right."""
    by: dict[str, list[str]] = {}
    read = set()
    for s in parse(text):
        by.setdefault(s["page"], []).append("[photo: %s]\n%s" % (s["file"], s["text"]))
        if "not_read" not in s:
            read.add(s["page"])

    def order(label: str):
        m = re.match(r"\d+", label)
        return (1, int(m[0]), label) if m else (0, 0, label)
    return [(k, "\n\n".join(by[k]), k in read) for k in sorted(by, key=order)]


def render(title: str, sections: list[dict]) -> str:
    out = [MARK, "# %s: text read from photos by a program" % title, "",
           "For finding a page, not for quoting: words, formulas and page numbers can be wrong or",
           "missing even where the text reads well, and lines of the facing page can be mixed in.",
           "Check the photo named above each section.", ""]
    for s in sections:
        head = {k: s[k] for k in ("page", "file", "sha256", "model", "not_read") if k in s}
        out += ["<!-- photo %s -->" % json.dumps(head, ensure_ascii=False),
                s["text"].replace("<!--", "<! --"), ""]
    return "\n".join(out)


def _ask(path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(HOST + path, None if body is None else json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)


def model_id() -> str:
    for m in _ask("/api/tags")["models"]:
        if m["name"].split(":")[0] == MODEL:
            return "%s@%s" % (m["name"], m["digest"][:12])
    raise SystemExit("Ollama does not have %s: run `ollama pull %s`" % (MODEL, MODEL))


def read_photo(data: bytes) -> str:
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    last = None
    for side, parts in TRIES:
        try:
            return "\n\n".join(_read_part(im, side, *p) for p in parts)
        except (RuntimeError, OSError) as exc:      # OSError: Ollama itself stopped the loop
            last = exc
    raise last


def _read_part(im, side: int, top: float, bottom: float) -> str:
    im = im.crop((0, int(im.height * top), im.width, int(im.height * bottom)))
    im.thumbnail((side, side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    r = _ask("/api/generate", {
        "model": MODEL, "prompt": "Text Recognition:", "stream": False,
        "images": [base64.b64encode(buf.getvalue()).decode()],
        "options": {"num_ctx": 16384, "num_predict": MAX_TOKENS, "temperature": 0}})
    if r.get("done_reason") != "stop":
        raise RuntimeError("the model did not finish the page (%s)" % r.get("done_reason"))
    return r["response"]


def run(folder: Path, title: str, reader=read_photo, model: str | None = None) -> list[str]:
    """Read what is new; returns the photos that failed. Saved after every photo, so a stopped job
    resumes where it was."""
    target = folder / NAME
    old = target.read_text(encoding="utf-8") if target.exists() else ""
    if old and not old.startswith(MARK):
        raise SystemExit("%s was not written by this program: left alone" % target)
    names = sorted(p.name for p in folder.iterdir() if p.suffix.lower() in PHOTO_EXT)
    index = folder / "INDEX.md"
    labels = page_labels(names, index.read_text(encoding="utf-8") if index.exists() else "")
    model = model or model_id()
    held = {s["sha256"]: s for s in parse(old)
            if s["model"] == model and "not_read" not in s}
    done, failed = {}, []

    def save():
        # Sections not reached yet are carried along, so stopping the job never loses one.
        rest = {s["file"]: s for s in held.values() if s["file"] in labels}
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(render(title, [v for _, v in sorted({**rest, **done}.items())]).encode())
        os.replace(tmp, target)
    for k, n in enumerate(names, 1):
        data = (folder / n).read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        text = held[sha]["text"] if sha in held else None
        if text is None:
            try:
                text = reader(data)
            except Exception as exc:                # noqa: BLE001 - one bad photo, not the job
                failed.append("%s: %s" % (n, exc))
                print("FAILED", failed[-1], flush=True)
                # Kept as a page without text, so the index can say that it was not read.
                done[n] = {"page": labels[n], "file": n, "sha256": sha, "model": model,
                           "not_read": str(exc)[:200], "text": ""}
                save()
                continue
            print("%s %d/%d %s" % (datetime.now(timezone.utc).strftime("%H:%M:%SZ"), k,
                                   len(names), n), flush=True)
        done[n] = {"page": labels[n], "file": n, "sha256": sha, "model": model, "text": text}
        if sha not in held:
            save()
    held = {}                                       # photos that are gone or changed drop out
    save()
    return failed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder", type=Path)
    ap.add_argument("--title", required=True)
    a = ap.parse_args()
    bad = run(a.folder, a.title)
    print("%d photo(s) could not be read" % len(bad) if bad else "all photos read")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
