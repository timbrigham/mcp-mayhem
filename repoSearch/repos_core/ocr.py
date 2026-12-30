"""Read photos of book pages, or scanned PDF pages, with a local model and save the text as Markdown.

    python -m repos_core.ocr <folder with .jpg/.png photos> --title "Author, Title (year)"
    python -m repos_core.ocr <scan.pdf> [more.pdf ...]

Writes OCR.md in that folder, or scan.ocr.md beside scan.pdf, and changes none of your other files.
Of a PDF only the pages without usable text are read; pdftotext and pdftoppm (Poppler) find and draw
them. Needs Pillow, and the glm-ocr model in Ollama: on this host, or where `ocr_url` in papers.json
says, such as the leanExplore front door, which runs it in a VM. The paper index gives the
text of photos by page, and that of a PDF as the pages of the PDF.
Run it again after adding photos: it reads the new and changed ones (each section carries the SHA-256
of its photo) and those it could not read before. After an update of the model it reads every photo.

⚠ THE TEXT IS FOR FINDING A PAGE, NEVER FOR QUOTING IT. Measured 2026-12-25 on 12 phone photos: on
sharp ones the prose is close to word-perfect, and on blurred ones the model writes a plausible wrong
word ("manipulate" for "duplicate") instead of a visibly broken one. On both it gets formulas wrong in
ways that look right, and can leave sentences out without a mark.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

MARK = "<!-- page-photos v1 -->"
NAME = "OCR.md"
PDF_MARK = "<!-- pdf-pages v1 -->"
PDF_SUFFIX = ".ocr.md"
MODEL = "glm-ocr"
HOST = "http://127.0.0.1:11434"         # unless papers.json has `ocr_url`
PHOTO_EXT = (".jpg", ".jpeg", ".png")
# Not read, but counted out loud. Any other file type is passed over without a word.
OTHER_IMAGE_EXT = (".heic", ".heif", ".tif", ".tiff", ".webp", ".gif", ".bmp", ".avif", ".dng", ".jp2")
SIDE = 2000
# What is sent, in the order tried: (longest side, [(top, bottom) of each part]). On 10 of 213
# photos (2026-12-25) the model fell into repeating one line at the first; another size, or the page
# as two overlapping halves, got 8 of them read. The other 2 are contents pages with dotted lines.
# A repetition penalty also ends the loop, but it scrambles the wording.
TRIES = ((SIDE, [(0, 1)]), (1600, [(0, 1)]), (SIDE, [(0, .56), (.46, 1)]))
MAX_TOKENS = 6000
_SECTION = re.compile(r"^<!-- (?:photo|page) (\{.*\}) -->$", re.M)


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


def has_text(answer: str) -> bool:
    """False for an answer without a word or number in it. For a blank page the model gives an empty
    code fence, "```markdown" and "```"; for a printed one that it missed it could give the same."""
    return any(ch.isalnum() for ch in re.sub(r"^\s*```\w*\s*(```\s*)?$", "", answer,
                                                 flags=re.M))


def _save(target: Path, text: str) -> None:
    """All of it or nothing. Windows refuses to replace a file that a program has open, and the
    index opens this one now and then, so it is tried for a few seconds."""
    tmp = target.with_name(target.name + ".partial")
    tmp.write_bytes(text.encode())
    for wait in (.1, .3, 1, 3, None):
        try:
            return os.replace(tmp, target)
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def pages_of(text: str) -> list[tuple[str, str, bool]]:
    """[(printed page, text, whether any photo of it was read)] in page order. Retakes of one page
    become ONE page holding the text of each: where a blurred photo reads wrongly, another can read
    right. A photo that was not read is marked beside its name."""
    by: dict[str, list[str]] = {}
    read = set()
    for s in parse(text):
        ok = "not_read" not in s and has_text(s["text"])
        by.setdefault(s["page"], []).append("[photo: %s%s]\n%s" % (
            s["file"], "" if ok else " (not read)", s["text"]))
        if ok:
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


class NotAvailable(SystemExit):
    """The OCR service cannot be used now, which is about no page and no file: the job stops."""


def _settings() -> dict:
    home = Path(os.environ.get("REPOSEARCH_HOME") or Path.home() / "repoSearch")
    try:
        cfg = json.loads((home / "papers.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:    # never guess: the default would run the model HERE
        raise SystemExit("papers.json could not be read, so where to run OCR is unknown: %s" % exc)
    if not isinstance(cfg, dict):
        raise SystemExit("papers.json is not a JSON object, so where to run OCR is unknown")
    return cfg


def host() -> str:
    return (_settings().get("ocr_url") or HOST).rstrip("/")


def _ask(path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(host() + path, None if body is None else json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        if exc.code != 503:
            raise
        # Not about this page: going on would mark every page left as unreadable.
        raise NotAvailable("OCR is not available, so this stopped; run it again to go on: %s"
                         % exc.read(600).decode("utf-8", "replace"))


def model_id() -> str:
    try:
        models = _ask("/api/tags")["models"]
    except OSError as exc:
        raise SystemExit("Ollama did not answer at %s: start it and run this again (%s)" % (host(), exc))
    for m in models:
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
    old = target.read_text(encoding="utf-8-sig") if target.exists() else ""
    if old and not old.startswith(MARK):
        raise SystemExit("%s was not written by this program: left alone" % target)
    names = sorted(p.name for p in folder.iterdir() if p.suffix.lower() in PHOTO_EXT)
    skipped = [p.name for p in folder.iterdir() if p.suffix.lower() in OTHER_IMAGE_EXT]
    if skipped:
        print("SKIPPED %d image(s) of other types, such as %s: save them as .jpg"
              % (len(skipped), sorted(skipped)[0]), flush=True)
    if not names:           # moved photos must not empty the text already read from them
        raise SystemExit("no .jpg or .png photos in %s: nothing was changed" % folder)
    index = folder / "INDEX.md"
    labels = page_labels(names, index.read_text(encoding="utf-8") if index.exists() else "")
    model = model or model_id()
    held = {s["sha256"]: s for s in parse(old) if "not_read" not in s and has_text(s["text"])}
    sha = {n: hashlib.sha256((folder / n).read_bytes()).hexdigest() for n in names}
    # Text already read from these exact bytes stays until something replaces it, also when the
    # model has changed since: a stopped job, or a new model that fails, must not lose it.
    done = {n: {**held[sha[n]], "page": labels[n], "file": n} for n in names if sha[n] in held}
    failed = []

    def save():
        _save(target, render(title, [done[n] for n in sorted(done)]))
    for k, n in enumerate(names, 1):
        if n in done and done[n]["model"] == model:
            continue
        data = (folder / n).read_bytes()
        new = {"page": labels[n], "file": n, "sha256": hashlib.sha256(data).hexdigest(),
               "model": model}
        try:
            text = reader(data)
            if not has_text(text):
                raise RuntimeError("the model gave no text")
            done[n] = {**new, "text": text}
            print("%s %d/%d %s" % (datetime.now(timezone.utc).strftime("%H:%M:%SZ"), k,
                                   len(names), n), flush=True)
        except Exception as exc:                    # noqa: BLE001 - one bad photo, not the job
            failed.append("%s: %s" % (n, exc))
            print("FAILED", failed[-1], flush=True)
            # Kept as a page without text, so the index can say that it was not read.
            done.setdefault(n, {**new, "not_read": str(exc)[:200], "text": ""})
        save()
    save()
    return failed


def pdf_texts(text: str, sha: str) -> dict[int, str]:
    """{page: text} from a .ocr.md, for the PDF with these exact bytes; {} when it is of another.
    A page for which the model gave no text is left out, so it still counts as unreadable."""
    if not text.startswith(PDF_MARK):
        return {}
    return {int(s["page"]): s["text"] for s in parse(text)
            if s["sha256"] == sha and "not_read" not in s and has_text(s["text"])}


def render_pdf(name: str, sections: list[dict]) -> str:
    out = [PDF_MARK, "# %s: text read from page images by a program" % name, "",
           "For finding a page, not for quoting: words and formulas can be wrong or missing even where",
           "the text reads well. Check the page itself. `page` is the position in the PDF.", ""]
    for s in sections:
        head = {k: s[k] for k in ("page", "sha256", "model", "not_read") if k in s}
        out += ["<!-- page %s -->" % json.dumps(head, ensure_ascii=False),
                s["text"].replace("<!--", "<! --"), ""]
    return "\n".join(out)


def _poppler(tool: str) -> str:
    """The one beside the pdftotext that papers.json names, else the first on the path."""
    named = _settings().get("pdftotext")
    exe = (named and shutil.which(tool, path=str(Path(named).parent))) or shutil.which(tool)
    if not exe:
        raise SystemExit("%s was not found: install Poppler" % tool)
    return exe


def _pipe(args: list[str], data: bytes) -> bytes:
    r = subprocess.run(args, input=data, capture_output=True, timeout=300)
    if r.returncode or not r.stdout:
        raise RuntimeError("%s failed (exit %d): %s" % (
            Path(args[0]).stem, r.returncode, r.stderr.decode("utf-8", "replace").strip()[:200]))
    return r.stdout


def pages_without_text(data: bytes) -> list[int]:
    from repos_core.papers import page_flag         # papers imports this module
    text = _pipe([_poppler("pdftotext"), "-enc", "UTF-8", "-eol", "unix", "-", "-"], data)
    return [n for n, p in enumerate(text.decode("utf-8", "replace").split("\f")[:-1], 1)
            if page_flag(p)]


def draw_page(data: bytes, n: int) -> bytes:
    return _pipe([_poppler("pdftoppm"), "-f", str(n), "-l", str(n), "-scale-to", "2400", "-"], data)


def run_pdf(pdf: Path, reader=read_photo, model: str | None = None, pages=pages_without_text,
            draw=draw_page) -> list[str]:
    """As run(), for the pages of one PDF that have no usable text of their own. Text read from
    an earlier version of the PDF is put aside in a .bak file, as it may hold corrections."""
    target = pdf.with_name(pdf.stem + PDF_SUFFIX)
    old = target.read_text(encoding="utf-8-sig") if target.exists() else ""
    if old and not old.startswith(PDF_MARK):
        raise SystemExit("%s was not written by this program: left alone" % target)
    data = pdf.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    todo = pages(data)
    if not todo:
        print("%s: every page has text already" % pdf.name, flush=True)
        return []
    model = model or model_id()
    done = {int(s["page"]): {**s, "page": int(s["page"])} for s in parse(old) if s["sha256"] == sha and "not_read" not in s}
    of_other = {s["sha256"] for s in parse(old) if s["sha256"] != sha and s["text"]}
    if of_other:
        for k in range(1, 1000):                    # never over an older one with other contents
            aside = pdf.with_name("%s.%s%s%s.bak" % (
                pdf.stem, min(of_other)[:12], "" if k == 1 else ".%d" % k, PDF_SUFFIX))
            if not aside.exists() or aside.read_text(encoding="utf-8") == old:
                break
        _save(aside, old)
        print("%s was read from another version of the PDF: kept as %s" % (target.name, aside.name),
              flush=True)
    failed = []
    for k, n in enumerate(todo, 1):
        if n in done and done[n]["model"] == model:
            continue
        new = {"page": n, "sha256": sha, "model": model}
        try:
            text = reader(draw(data, n))
            if not has_text(text) and n in done and has_text(done[n]["text"]):
                raise RuntimeError("the model gave no text, so the earlier text stays")
            done[n] = {**new, "text": text}
            print("%s %d/%d %s p. %d%s" % (
                datetime.now(timezone.utc).strftime("%H:%M:%SZ"), k, len(todo), pdf.name, n,
                "" if has_text(done[n]["text"]) else ": NO TEXT FOUND, look whether it is blank"),
                flush=True)
        except Exception as exc:                    # noqa: BLE001 - one bad page, not the job
            failed.append("%s p. %d: %s" % (pdf.name, n, exc))
            print("FAILED", failed[-1], flush=True)
            done.setdefault(n, {**new, "not_read": str(exc)[:200], "text": ""})
        _save(target, render_pdf(pdf.name, [done[i] for i in sorted(done)]))
    return failed


def run_pdfs(pdfs: list[Path], one=run_pdf) -> list[str]:
    """One PDF that cannot be done must not keep the rest from being read."""
    bad = []
    for p in pdfs:
        try:
            bad += one(p)
        except NotAvailable:
            raise
        except (Exception, SystemExit) as exc:      # noqa: BLE001
            bad.append("%s: %s" % (p.name, exc))
            print("STOPPED", bad[-1], flush=True)
    return bad


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("source", type=Path, nargs="+", help="one folder of photos, or PDF files")
    ap.add_argument("--title", help="needed for a folder of photos")
    a = ap.parse_args()
    if all(p.suffix.lower() == ".pdf" for p in a.source):
        bad = run_pdfs(a.source)
    elif len(a.source) == 1 and a.source[0].is_dir() and a.title:
        bad = run(a.source[0], a.title)
    else:
        ap.error("give PDF files, or one folder of photos with --title")
    print("%d page(s) or file(s) could not be read: see above" % len(bad) if bad else "nothing is left to read")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
