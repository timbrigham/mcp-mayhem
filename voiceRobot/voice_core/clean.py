"""Turn a Claude Code reply (markdown) into paragraphs of plain speakable text.

Built 2026-12-06 for Tim's read-along use: he READS the reply while it is spoken, so the
speech must follow the text in order and keep its paragraph structure. Nothing is summarised.
What is dropped is what a voice cannot usefully say: code, paths, hashes, URLs, and markdown
syntax. A dropped item leaves a short spoken CUE where it stood (configurable, may be empty) so
the listener can keep place in the text.

Pure functions, no I/O: the service owns config loading and passes the table in.

⚠ ORDER IS LOAD-BEARING. Fenced code goes first (its contents must never reach the inline
rules). URLs go before paths (a URL contains slashes and would be read as a path). Inline code
is resolved before emphasis stripping (an identifier like `last_assistant_message` contains
underscores that the emphasis rule would otherwise eat).
"""

from __future__ import annotations

import re
from typing import Mapping, Optional

DEFAULT_CUES = {
    "code_block": "Code block.",
    "path": "a file path",
    "url": "a link",
    "hash": "a hash",
    "uuid": "an id",
}

_FENCE = re.compile(r"^[ \t]*(```|~~~)[^\n]*\n.*?(^[ \t]*\1[ \t]*$|\Z)", re.M | re.S)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_INLINE_CODE = re.compile(r"`+([^`\n]+?)`+")
_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_URL = re.compile(r"\b(?:https?|ftp|file)://[^\s)>\]]+", re.I)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
# A hex run of 7+ that contains at least one digit AND one letter, so the words "deadbeef"-style
# and plain numbers like 2026120 both survive. Git short hashes are 7.
_HASH = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b", re.I)
# Windows drive paths, POSIX-ish absolute paths, home paths, and relative paths with a
# separator and a file extension or 2+ separators. `and/or` must survive: one slash, no
# extension, so it does not match.
_PATH = re.compile(
    r"""(?:
        \b[A-Za-z]:[\\/][^\s,;:'"()<>]*            # C:\x\y or C:/x/y
      | (?<![\w.])~?/(?:[\w.\-]+/)+[\w.\-]*         # /c/x/y  ~/x/y
      | (?<![\w/])(?:[\w.\-]+[\\/]){2,}[\w.\-]*     # a/b/c   a\b\c
      | (?<![\w/])[\w.\-]+[\\/][\w\-]+\.[A-Za-z]\w{0,5}\b  # dir/file.ext
    )(?::\d+(?::\d+)?)?""",
    re.X,
)
_FILE_REF = re.compile(r"\b[\w\-]+\.(?:py|ps1|psm1|json|jsonl|md|txt|toml|yaml|yml|lean|js|ts|"
                       r"tsx|html|css|sh|sqlite3|onnx|bin|log|cfg|ini)(?::\d+(?::\d+)?)?\b")
_HEADER = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.M)
_QUOTE = re.compile(r"^[ \t]*>[ \t]?", re.M)
_BULLET = re.compile(r"^[ \t]*[-*+•][ \t]+", re.M)
_RULE = re.compile(r"^[ \t]*([-*_])([ \t]*\1){2,}[ \t]*$", re.M)
_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*(?:\n|$)", re.M)
_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.S)
_ITAL = re.compile(r"(?<![\w*])([*_])(?=\S)(.+?)(?<=\S)\1(?![\w*])", re.S)
_STRIKE = re.compile(r"~~(.+?)~~", re.S)
_HTML_TAG = re.compile(r"</?[A-Za-z][^>\n]*>")
_SPACES = re.compile(r"[ \t]{2,}")
_SENTENCE = re.compile(r"(?<=[.!?:;])[\"')\]]*\s+(?=[\"'(\[]?[A-Z0-9])")


def _cue(cues: Mapping[str, str], key: str) -> str:
    return cues.get(key, DEFAULT_CUES[key])


def _inline_code(body: str, cues: Mapping[str, str]) -> str:
    """Inline code is mostly identifiers. Speak a short identifier as words; replace a path,
    URL, hash or long fragment by its cue."""
    s = body.strip()
    if _URL.fullmatch(s):
        return _cue(cues, "url")
    if _UUID.fullmatch(s):
        return _cue(cues, "uuid")
    if _HASH.fullmatch(s):
        return _cue(cues, "hash")
    if _PATH.fullmatch(s):
        return _cue(cues, "path")
    if len(s) > 60:
        return _cue(cues, "code_block").rstrip(".").lower() or ""
    # Let the paragraph-level rules (paths, hashes, file refs) see it; just unwrap and make
    # snake_case / dotted.names speakable.
    return re.sub(r"(?<=\w)_(?=\w)", " ", s)


def _table_row(line: str) -> str:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return ", ".join(c for c in cells if c)


def apply_substitutions(text: str, table: Mapping[str, str]) -> str:
    """Replacements, longest key first, so `ε₀` wins over `ε`. Case-sensitive.

    ⚠ A key that starts AND ends with a word character matches WHOLE WORDS ONLY. Added
    2026-12-06 with the pronounce() tool: a taught term like `ZP` would otherwise rewrite the
    inside of `ZPLEDGER`, and the default table's `MCP` the inside of `MCPs`. Symbol keys
    (`→`, `ε₀`, `e.g.`) stay literal, because they have no word edge to anchor on."""
    for key in sorted(table, key=len, reverse=True):
        if not key:
            continue
        spoken = " %s " % table[key] if table[key] else " "
        if _WORDY.match(key[0]) and _WORDY.match(key[-1]):
            text = re.sub(r"(?<!\w)%s(?!\w)" % re.escape(key), lambda _m: spoken, text)
        else:
            text = text.replace(key, spoken)
    return text


_WORDY = re.compile(r"\w")


def clean_for_speech(text: str, substitutions: Optional[Mapping[str, str]] = None,
                     cues: Optional[Mapping[str, str]] = None) -> list[str]:
    """Return speakable paragraphs, in order. Empty list when nothing is speakable."""
    cues = dict(DEFAULT_CUES, **(cues or {}))
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    t = _HTML_COMMENT.sub(" ", t)
    t = _FENCE.sub(lambda m: "\n\n%s\n\n" % _cue(cues, "code_block"), t)
    t = _INLINE_CODE.sub(lambda m: _inline_code(m.group(1), cues), t)
    t = _IMAGE.sub(lambda m: m.group(1), t)
    t = _LINK.sub(lambda m: m.group(1), t)
    t = _URL.sub(_cue(cues, "url"), t)
    t = _UUID.sub(_cue(cues, "uuid"), t)
    t = _PATH.sub(_cue(cues, "path"), t)
    t = _FILE_REF.sub(lambda m: m.group(0).split(":")[0].replace(".", " dot "), t)
    t = _HASH.sub(_cue(cues, "hash"), t)
    t = _TABLE_SEP.sub("", t)
    t = "\n".join(_table_row(ln) if ln.lstrip().startswith("|") else ln for ln in t.split("\n"))
    t = _RULE.sub("", t)
    t = _HEADER.sub("", t)
    t = _QUOTE.sub("", t)
    t = _BULLET.sub("", t)
    t = _STRIKE.sub(r"\1", t)
    t = _BOLD.sub(r"\2", t)
    t = _ITAL.sub(r"\2", t)
    t = _HTML_TAG.sub(" ", t)
    t = apply_substitutions(t, substitutions or {})
    t = t.replace("`", "").replace("|", ", ")

    paragraphs: list[str] = []
    for block in re.split(r"\n[ \t]*\n", t):
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        # A line that does not end in punctuation (a list item, a header, a table row) gets a
        # full stop, so the voice pauses where the eye does instead of running lines together.
        joined = " ".join(ln if ln[-1] in ".!?:;," else ln + "." for ln in lines)
        joined = _SPACES.sub(" ", joined).strip()
        joined = re.sub(r"\s+([.,;:!?])", r"\1", joined)
        joined = re.sub(r"([.,;:!?])\1+", r"\1", joined)
        if re.search(r"[A-Za-z0-9]", joined):
            paragraphs.append(joined)
    return paragraphs


def sentences(paragraph: str) -> list[str]:
    """Split one paragraph at sentence ends, so synthesis can start on the first sentence
    while the rest is still being made. Kokoro handles long input itself; this is for latency."""
    return [s.strip() for s in _SENTENCE.split(paragraph) if s.strip()]
