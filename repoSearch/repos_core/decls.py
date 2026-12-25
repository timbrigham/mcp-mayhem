"""Find declarations by name in Lean, Rocq, Agda and Metamath source, with the whole statement.

Pattern-based, not a parser: it recognizes the common ways to start a declaration and looks for the
end of its statement, which it can misjudge. Commented-out declarations are skipped. Assumptions declared outside the statement (Lean `variable`,
Rocq `Context`, Agda module parameters) are listed as written, never resolved.
Imported by scan.py, which runs as a bare script: keep this free of package imports.
"""

from __future__ import annotations

import re
from bisect import bisect_right

EXTENSIONS = (".lean", ".v", ".agda", ".lagda", ".lagda.md", ".lagda.tex", ".mm")
MATCHES = ("exact", "prefix", "suffix", "contains")
MAX_LINES, MAX_CHARS = 200, 20_000  # a statement that runs longer is cut, and says so


def language(path: str) -> str:
    p = path.lower()
    for ext, lang in ((".lean", "lean"), (".v", "rocq"), (".agda", "agda"), (".lagda", "agda"),
                      (".lagda.md", "agda"), (".lagda.tex", "agda"), (".mm", "metamath")):
        if p.endswith(ext):
            return lang
    return ""


def name_matches(declared: str, name: str, how: str) -> bool:
    """`Foo.bar` also answers to `bar`: files declare `theorem Foo.bar` and `bar` alike."""
    parts = declared.split(".")
    tails = [".".join(parts[i:]) for i in range(len(parts))]
    if how == "exact":
        # `Foo.bar` may be `bar` inside `namespace Foo`: find() then checks the namespace
        # (Metamath has none, so there the label must be equal).
        return name in tails or name.endswith("." + declared)
    if how == "prefix":
        return any(t.startswith(name) for t in tails)
    return declared.endswith(name) if how == "suffix" else name in declared


_LEAN_TOKEN = re.compile(r"/-|-/|--[^\n]*|'\\?\"'|\"(?:\\.|[^\"\\])*\"", re.S)
_ROCQ_TOKEN = re.compile(r"\(\*|\*\)|\"[^\"]*\"")
_AGDA_TOKEN = re.compile(r"\{-|-\}|(?<!\S)--[^\n]*|\"(?:\\.|[^\"\\\n])*\"")


def _blank(s: str) -> str:
    return re.sub(r"[^\n]", " ", s)


def mask(text: str, lang: str) -> str:
    """The text with comments and strings blanked, every offset and line unchanged."""
    token, opener, closer = {"lean": (_LEAN_TOKEN, "/-", "-/"), "rocq": (_ROCQ_TOKEN, "(*", "*)"),
                             "agda": (_AGDA_TOKEN, "{-", "-}")}[lang]
    # Inside a comment only its marks count: a quotation mark there opens no string.
    marks = re.compile(re.escape(opener) + "|" + re.escape(closer))
    out, at, i, depth, start = [], 0, 0, 0, 0
    while True:
        m = (marks if depth else token).search(text, i)
        if not m:
            break
        t = m.group()
        i = m.end()
        if t == opener:
            if not depth:
                start = m.start()
            depth += 1
        elif t == closer:
            depth = max(0, depth - 1)
            if not depth and start >= at:
                out += [text[at:start], _blank(text[start:i])]
                at = i
        else:
            out += [text[at:m.start()], _blank(t)]
            at = i
    if depth:
        out += [text[at:start], _blank(text[start:])]
        at = len(text)
    return "".join(out) + text[at:]


_LEAN = re.compile(
    r"^[ \t]*(?:(?:open|set_option|omit|include|variable)\b[^\n]*?\bin[ \t]+)*(?:@\[[^\]\n]*(?:\][^\]\n]*)?\]\s*)*(?:(?:private|protected|public|noncomputable|unsafe|"
    r"partial|nonrec|scoped|local|meta)\s+)*(theorem|lemma|def|abbrev|instance|structure|class|"
    r"inductive|axiom|opaque)\s+(?:inductive\s+)?(«[^»\n]+»|[^\s:(){}\[\]⦃⦄,|]+)", re.M)
_ROCQ = re.compile(
    r"^[ \t]*(?:#\[[^\]\n]*\]\s*)*(?:(?:Local|Global|Polymorphic|Monomorphic|Program|Private|"
    r"Cumulative|NonCumulative|Time)\s+)*(Theorem|Lemma|Corollary|Proposition|Fact|Remark|Property|"
    r"Definition|Axiom|Axioms|Parameter|Conjecture|Hypothesis|Variable|Fixpoint|CoFixpoint|"
    r"Inductive|CoInductive|Variant|Record|Structure|Class|Instance|Example|Let)\s+"
    r"([^\s:(){}\[\],.;@]+)", re.M)
_AGDA_DATA = re.compile(r"^[ \t]*(data|record)\s+([^\s(){};]+)", re.M)
_AGDA_SIG = re.compile(r"^([ \t]*)([^\s(){};]+(?:[ \t]+[^\s(){};]+)*)[ \t]*(?:\n[ \t]+)?(?<=\s):(?=\s)",
                       re.M)
_AGDA_KEYWORDS = {"module", "open", "import", "data", "record", "infix", "infixl", "infixr", "syntax",
                  "pattern", "where", "let", "in", "with", "rewrite", "=", "→", "λ", "∀", "|", "->"}


def _bracket_end(masked: str, i: int, stop: "re.Pattern") -> tuple[int, str]:
    """The first `stop` outside brackets. (offset where the statement ends, what ended it)."""
    depth = local = 0
    for m in stop.finditer(masked, i):
        t = m.group()
        if t and t in _OPEN:
            depth += 1
        elif t and t in _CLOSE:
            depth = max(0, depth - 1)
        elif depth:
            continue
        elif t in ("let", "have"):
            local += 1                  # its own `:=` is part of the statement
        elif t == ":=" and local:
            local -= 1
        else:
            return m.start(), t.strip() or "next command"
    return len(masked), "end of file"


_OPEN, _CLOSE = "([{⦃⟨", ")]}⦄⟩"
_BRACKETS = r"[(\[{⦃⟨]|[)\]}⦄⟩]|\b(?:let|have)\b|:=|"
_NEXT = r"^[ \t]*(?:@\[|end|theorem|lemma|def|namespace|section|instance|structure|example)\b"
_LEAN_STOP = re.compile(_BRACKETS + r"^[ \t]*\|(?=\s[^\n]*=>|[^|\n]*=>)|\bwhere\b|" + _NEXT, re.M)
# These need no `:=`: the next line that is not indented ends them, or an inductive's constructor.
_LEAN_OPEN_ENDED = {"axiom", "opaque", "structure", "class", "inductive"}
_LEAN_STOP_BLANK = re.compile(_LEAN_STOP.pattern + r"|^(?=[^\s)\]}⦄⟩:])", re.M)
_LEAN_STOP_INDUCTIVE = re.compile(_LEAN_STOP_BLANK.pattern + r"|^[ \t]*\|(?!\|)", re.M)
# A statement cannot end on one of these, so ending there means the end was misjudged.
_DANGLING = re.compile(r"(?:\s(?:→|->|↔|<->|[=∀∃∧∨¬≤≥<+*]|\\/|/\\)|[:,(\[{])$")
_ROCQ_STOP = re.compile(_BRACKETS + r"\.(?=\s|\Z)")


def _above(lines: list[str], first: int, lang: str) -> tuple[int, str]:
    """(first line of attributes or prefixes joined to the declaration, the comment above it)."""
    k = first
    while k > 0:
        s = lines[k - 1].strip()
        if lang == "lean" and (s.startswith("@[") or re.match(
                r"(open|set_option|omit|include|variable)\b.*\bin$", s)) or \
                lang == "rocq" and s.startswith("#["):
            k -= 1
        else:
            break
    opener, closer = {"lean": ("/-", "-/"), "rocq": ("(*", "*)"), "agda": ("{-", "-}")}[lang]
    j = k
    if j and lines[j - 1].rstrip().endswith(closer):
        while j > 0 and k - j < MAX_LINES:
            j -= 1
            if opener in lines[j]:
                return k, "\n".join(lines[j:k]).strip()
    elif lang in ("lean", "agda"):
        while j and lines[j - 1].strip().startswith("--"):
            j -= 1
        return k, "\n".join(lines[j:k]).strip()
    return k, ""


def _agda_code(text: str, path: str) -> str:
    """Literate Agda with the prose blanked, so a sentence such as `Note : ...` is no signature."""
    p = path.lower()
    fence = (r"\\begin\{code\}.*?\\end\{code\}" if p.endswith((".lagda", ".lagda.tex")) else
             r"^```[^\n]*\n.*?^```" if p.endswith(".lagda.md") else None)
    if not fence:
        return text
    out, at = [], 0
    for m in re.finditer(fence, text, re.S | re.M):
        out += [_blank(text[at:m.start()]), m.group()]
        at = m.end()
    return "".join(out) + _blank(text[at:])


def _heads(masked: str, lang: str):
    """(kind, name, offset of the name)"""
    if lang in ("lean", "rocq"):
        for m in (_LEAN if lang == "lean" else _ROCQ).finditer(masked):
            name = m.group(2)
            if name != ":=":
                yield m.group(1), name.rstrip(".").strip("«»"), m.start(2)
        return
    for m in _AGDA_DATA.finditer(masked):
        yield m.group(1), m.group(2), m.start(2)
    for m in _AGDA_SIG.finditer(masked):
        names = m.group(2).split()
        if not _AGDA_KEYWORDS & set(names):
            at = m.start(2)
            for n in names:
                at = masked.index(n, at)
                yield "signature", n, at
                at += len(n)


_ROCQ_SENTENCE = re.compile(r"\.(?=\s|\Z)")
_ROCQ_START = re.compile(r"(Section|Module(?:\s+Type)?)\s+(?!Import\b|Export\b)([\w']+)(?!.*:=)", re.S)
_ROCQ_ASSUME = re.compile(r"(?:#\[[^\]]*\]\s*)?(?:Context|Variables?|Hypothes[ie]s)\b")
_LEAN_START = re.compile(r"\s*(?:@\[expose\]\s*|(?:public|noncomputable)\s+)*(namespace|section|mutual)\b[ \t]*(\S*)")
_LEAN_ASSUME = re.compile(r"\s*(?:variable|universe)\b")
_AGDA_MODULE = re.compile(r"([ \t]*)module\s+(\S+)")


def _context(lines: list[str], masked: list[str], line: int, lang: str) -> tuple[str, list[str]]:
    """(enclosing namespaces or modules, the assumption lines in scope AS WRITTEN).
    Nothing is resolved: which of them the statement uses is for the reader to decide."""
    if lang == "agda":
        heads = [(k, m) for k in range(line) if (m := _AGDA_MODULE.match(masked[k]))]
        indent = len(lines[line]) - len(lines[line].lstrip())
        keep = []
        for k, m in reversed(heads):
            if len(m.group(1)) < indent:
                keep.append((k, m))
                indent = len(m.group(1))
        # The file's own module need not indent what follows it.
        if heads and (not keep or keep[-1][0] != heads[0][0]) and not heads[0][1].group(1):
            keep.append(heads[0])
        found = []
        for k, m in reversed(keep):
            last = k
            while last < line - 1 and not re.search(r"\bwhere\b", masked[last]):
                last += 1
            found.append("\n".join(lines[k:last + 1]))
        return ".".join(m.group(2) for _, m in reversed(keep) if m.group(2) != "_"), found
    stack: list[tuple[str, list[str]]] = [("", [])]
    if lang == "rocq":
        text, at = "\n".join(masked[:line]), 0
        for stop in _ROCQ_SENTENCE.finditer(text):
            sentence = text[at:stop.start()].strip()
            at = stop.end()
            if m := _ROCQ_START.match(sentence):
                stack.append(("" if m.group(1) == "Section" else m.group(2), []))
            elif re.match(r"End\s+[\w']+$", sentence):
                if len(stack) > 1:
                    stack.pop()
            elif _ROCQ_ASSUME.match(sentence):
                stack[-1][1].append(sentence + ".")
        return ".".join(n for n, _ in stack if n), [a for _, found in stack for a in found]
    k = 0
    while k < line:
        j = k + 1
        if m := _LEAN_START.match(masked[k]):
            stack.append((m.group(2) if m.group(1) == "namespace" else "", []))
        elif re.match(r"\s*end\b", masked[k]):
            if len(stack) > 1:
                stack.pop()
        elif _LEAN_ASSUME.match(masked[k]):
            while j < line and masked[j].strip() and masked[j][0] in " \t" and \
                    not _LEAN_ASSUME.match(masked[j]):
                j += 1
            stack[-1][1].append("\n".join(lines[k:j]))
        k = j
    return ".".join(n for n, _ in stack if n), [a for _, found in stack for a in found]


def find(text: str, path: str, name: str = "", how: str = "contains", pattern=None) -> list[dict]:
    """Every declaration whose name matches and whose statement matches `pattern` (a compiled
    expression, tried on the statement with each run of white space as one space)."""
    lang = language(path)
    if not lang or (name.rsplit(".", 1)[-1] if how == "exact" else name) not in text:
        return []
    text = text.replace("\r\n", "\n")
    if lang == "metamath":
        return _metamath(text, name, how, pattern)
    masked = mask(_agda_code(text, path) if lang == "agda" else text, lang)
    lines, mlines, out = text.split("\n"), masked.split("\n"), []
    starts = [0]
    for l in lines:
        starts.append(starts[-1] + len(l) + 1)

    def row(at):
        return bisect_right(starts, at) - 1

    for kind, declared, at in _heads(masked, lang):
        if not name_matches(declared, name, how):
            continue
        line, complete = row(at), True
        if lang == "agda":
            head = line
            indent = len(lines[line]) - len(lines[line].lstrip())
            last, ended = line + 1, "end of indented block"
            for k in range(last, len(mlines)):          # a blank line or comment does not end it
                if mlines[k].strip():
                    if len(mlines[k]) - len(mlines[k].lstrip()) <= indent:
                        break
                    last = k + 1
            if kind != "signature":
                w = re.compile(r"\bwhere\b").search(masked, at, starts[last])
                if w:
                    last, ended = row(w.start()) + 1, "where"
            end = starts[last] - 1
        else:
            stop = (_ROCQ_STOP if lang == "rocq" else
                    _LEAN_STOP_INDUCTIVE if "inductive" in masked[starts[line]:at].split() else
                    _LEAN_STOP_BLANK if kind in _LEAN_OPEN_ENDED else _LEAN_STOP)
            end, ended = _bracket_end(masked, at + len(declared), stop)
            end += ended == "."
            head = row(masked.rfind(kind, 0, at))
            if kind in _LEAN_OPEN_ENDED:            # not the next declaration's comment
                end = starts[head] + len(masked[starts[head]:end].rstrip())
            complete = ended in (":=", "where", "|", ".") or kind in _LEAN_OPEN_ENDED
        said = masked[starts[head]:end - (ended == ".")].rstrip()
        complete = complete and not _DANGLING.search(said)
        if pattern and not pattern.search(" ".join(text[starts[head]:end].split())):
            continue
        space, outer = _context(lines, mlines, head, lang)
        if how == "exact" and not ("." + space + "." + declared).endswith("." + name) and \
                not declared.endswith(name):
            continue
        first, comment = _above(lines, head, lang)
        out.append(_entry(declared, kind, line + 1, first + 1, text[starts[first]:end].rstrip(),
                          comment, ended, complete, namespace=space, outer_context=outer))
    return out


def _entry(name, kind, line, first, body, comment, ended, complete, **extra) -> dict:
    rows = body.split("\n")
    kept = "\n".join(rows[:MAX_LINES])[:MAX_CHARS]
    if len(kept) < len(body):
        ended, complete = "cut at %d lines or %d characters" % (MAX_LINES, MAX_CHARS), False
    return {"name": name, "kind": kind, "line": line, "start_line": first,
            "end_line": first + kept.count("\n"), "statement": kept, "statement_complete": complete,
            "ended_by": ended, **({"comment": comment[:4000]} if comment else {}),
            **{k: v for k, v in extra.items() if v}}


_MM_SCOPE = re.compile(r"\$\{|\$\}|(\S+)\s+\$e\s(.*?)\$\.|\$d\s(.*?)\$\.", re.S)


def _metamath(text: str, name: str, how: str, pattern) -> list[dict]:
    out, line, counted = [], 1, 0
    for m in re.finditer(r"\$[ap]\s", text):
        before = text[max(0, m.start() - 400):m.start()]
        label = (before.split() or [""])[-1]
        if not name_matches(label, name, how) or (how == "exact" and label != name):
            continue
        if text.rfind("$(", 0, m.start()) > text.rfind("$)", 0, m.start()):
            continue                                            # inside a comment
        at = text.rindex(label, 0, m.start())
        stop = _MM_END.search(text, m.end())
        end = stop.start() if stop else len(text)
        if pattern and not pattern.search(" ".join(text[at:end].split())):
            continue
        comment, c_end = "", at
        while c_end and text[c_end - 1].isspace():
            c_end -= 1
        if text.endswith("$)", 0, c_end):
            comment = text[text.rfind("$(", 0, c_end):c_end]
        line += text.count("\n", counted, at)
        counted = at
        hypotheses, distinct = _mm_scope(text, at)
        out.append(_entry(label, "axiom or definition" if m.group()[1] == "a" else "theorem", line,
                          line, text[at:end].rstrip(), comment, stop.group() if stop else
                          "end of file", bool(stop), hypotheses=hypotheses, distinct=distinct))
    return out


_MM_END = re.compile(r"\$[=.]")


def _mm_scope(text: str, at: int) -> tuple[list[str], list[str]]:
    """The `$e` hypotheses and `$d` conditions in force: a statement is not complete without them.
    Looks back at most 200,000 characters."""
    start = max(0, at - 200_000)
    plain = re.sub(r"\$\(.*?\$\)", " ", text[start:at], flags=re.S)
    stack: list[tuple[list[str], list[str]]] = [([], [])]
    for m in _MM_SCOPE.finditer(plain):
        if m.group() == "${":
            stack.append(([], []))
        elif m.group() == "$}":
            if len(stack) > 1:
                stack.pop()
        elif m.group(1):
            stack[-1][0].append("%s %s" % (m.group(1), " ".join(m.group(2).split())))
        else:
            stack[-1][1].append(" ".join(m.group(3).split()))
    return [h for s in stack for h in s[0]], [d for s in stack for d in s[1]]
