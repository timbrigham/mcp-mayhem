"""Declaration lookup and line patterns: the languages, honest counts, and the time limit."""

from __future__ import annotations

import re
import time

import pytest

from repos_core import decls
from repos_core import index as index_module
from repos_core.gitstore import RepoError
from tests.test_index import add, git, rmtree, world  # noqa: F401

LEAN = '''namespace Foo
variable {S : Type u}
  (h : LEM)
section Inner
variable (gone : Nat)
end Inner
/- theorem hidden_iff_lem : False := x -/
-- theorem hidden_iff_lem : False := x
/-- Says it. -/
@[simp]
theorem bar_iff_lem (n : Nat := 3) :
    (let k := n; k = k) ↔
      LEM := by
  exact "theorem hidden_iff_lem : no"

axiom ax_one : P

/-- other -/
theorem Baz.two_iff_mp : A ↔ MP := foo
theorem cut_off : A
theorem fooBarBaz | 0 => 1
end Foo
'''
ROCQ = '''Section S.
Context `{Univalence}.
Section T. Variable X : Type. End T.
(** Equivalent to "weak LEM". *)
Definition iff_wlem (* no. *)
  : WLEM <-> forall A, P A.
Proof. exact x. Qed.
(* Lemma iff_hidden : False. *)
Lemma after : forall x, x.(proj) = 1. Proof.
End S.
'''
AGDA = '''Prose : is not a signature
\\begin{code}
module Top
        (ua : Univalence)
       where

-- About it.
WEM-gives-𝟚 : typal-WEM
            → ainjective 𝟚
WEM-gives-𝟚 wem = x
{- hidden-𝟚 : no -}
module _ (pt : Trunc) where
 inner-𝟚 : pt ＝ pt
\\end{code}
'''
MM = '''$( Not here: hid $p |- x $= y $. $)
${ outer.e $e |- ch $.
${ gone.e $e |- no $. gone $p |- no $= x $. $}
${
  $d x y $.
  one.1 $e |- ph $.
  $( The comment. $)
  wexone $p |- ( WEXMID
     <-> ph ) $= a b $.
  ax-two
    $a |- ps $.
$} $}
'''


def one(text, path, name, how="exact", pattern=None):
    (d,) = decls.find(text, path, name, how, re.compile(pattern) if pattern else None)
    return d


def test_lean_statement_attributes_comment_and_scope():
    d = one(LEAN, "a.lean", "bar_iff_lem")
    assert d["statement"].startswith("@[simp]\ntheorem bar_iff_lem") and d["statement"].endswith("LEM")
    assert (d["start_line"], d["line"], d["end_line"]) == (10, 11, 13) and d["ended_by"] == ":="
    assert d["comment"] == "/-- Says it. -/" and d["namespace"] == "Foo" and d["statement_complete"]
    assert d["outer_context"] == ["variable {S : Type u}\n  (h : LEM)"]       # not Inner's
    assert decls.find(LEAN, "a.lean", "hidden_iff_lem", "exact") == []
    assert one(LEAN, "a.lean", "ax_one")["statement"] == "axiom ax_one : P"
    cut = one(LEAN, "a.lean", "cut_off")
    assert cut["statement_complete"] is False and cut["ended_by"] == "theorem"


def test_lean_names_and_statement_patterns():
    names = lambda *a, **k: [d["name"] for d in decls.find(LEAN, "a.lean", *a, **k)]   # noqa: E731
    assert names("two_iff_mp", "exact") == names("Baz.two", "prefix") == ["Baz.two_iff_mp"]
    assert names("_iff_mp", "suffix") == ["Baz.two_iff_mp"] and names("BarB", "contains") == ["fooBarBaz"]
    assert names(pattern=re.compile(r"^theorem .*↔ LEM$")) == ["bar_iff_lem"]     # spans lines


def test_lean_statements_that_are_easy_to_cut_short():
    t = """theorem absx (x : R) :
    |x| ≤ 1 := foo
def f : Nat → Nat
  | 0 => 1
axiom long : A ∧

    B
axiom next : C
open Classical in theorem inl : D := x
structure Pt where
  x : Nat
theorem broken : A →
theorem last : B := y
"""
    say = {d["name"]: d for d in decls.find(t, "a.lean")}
    assert say["absx"]["statement"].endswith("|x| ≤ 1") and say["f"]["statement"].endswith("Nat → Nat")
    t2 = "theorem g : A ∧\n  |g x| = (fun y => y) x := foo\ndef h : N → N\n  |0 => 1\n  | x => x\n"
    assert decls.find(t2, "a.lean")[0]["statement"].endswith("(fun y => y) x")
    t3 = "axiom g : A ∧\n  |g x| = (fun y => y) x\ninductive T : Type\n  | mk : T\nclass inductive N (a : Type) : Prop\n  | intro : a → N a\n"
    assert [d["statement"].split("\n")[-1].strip() for d in decls.find(t3, "a.lean")] == [
        "|g x| = (fun y => y) x", "inductive T : Type",
        "class inductive N (a : Type) : Prop"]
    assert decls.find(t2, "a.lean")[1]["statement"] == "def h : N → N"
    assert say["long"]["statement"].split() == "axiom long : A ∧ B".split()
    assert say["next"]["statement"] == "axiom next : C" and "inl" in say
    assert [n for n, d in say.items() if not d["statement_complete"]] == ["broken"]
    end = [decls.find(k + " a : P", "a.lean")[0] for k in ("axiom", "theorem")]
    assert [d["statement_complete"] for d in end] == [True, False]


def test_a_full_name_finds_a_declaration_inside_its_namespace():
    assert one(LEAN, "a.lean", "Foo.bar_iff_lem")["line"] == 11
    assert decls.find(LEAN, "a.lean", "Other.bar_iff_lem", "exact") == []
    p = "namespace N\n@[expose] public section\ntheorem a : P := x\nend\ntheorem b : P := x\n"
    assert one(p, "a.lean", "N.b") and one(p, "a.lean", "a")["namespace"] == "N"
    t = "namespace N\nsection S\ntheorem a : P := x\nend S\nend N\n"
    assert one(t, "a.lean", "a")["namespace"] == "N"              # a section qualifies nothing
    assert one(t, "a.lean", "N.a") and not decls.find(t, "a.lean", "S.a", "exact")


def test_agda_blank_lines_and_unfinished_signatures():
    t = "foo : A\n\n  -- why\n    → B\nfoo = x\nbad : A →\n"
    assert one(t, "a.agda", "foo")["statement"].endswith("→ B")
    assert one(t, "a.agda", "bad")["statement_complete"] is False
    assert one(AGDA, "a.lagda.tex", "WEM-gives-𝟚")["line"] == 8
    assert decls.find(AGDA, "a.lagda.tex", "Prose", "exact") == []


def test_rocq():
    d = one(ROCQ, "a.v", "iff_wlem")
    assert d["statement"].endswith("forall A, P A.") and d["comment"].startswith("(** Equivalent")
    assert d["outer_context"] == ["Context `{Univalence}."] and "namespace" not in d
    assert decls.find(ROCQ, "a.v", "iff_hidden", "exact") == []
    assert one(ROCQ, "a.v", "after")["statement"].endswith("x.(proj) = 1.")


def test_agda_literate():
    d = one(AGDA, "a.lagda", "WEM-gives-𝟚")
    assert d["statement"].split("\n")[1].strip() == "→ ainjective 𝟚" and d["line"] == 8
    assert d["comment"] == "-- About it." and "(ua : Univalence)" in d["outer_context"][0]
    inner = one(AGDA, "a.lagda", "inner-𝟚")
    assert len(inner["outer_context"]) == 2 and "pt : Trunc" in inner["outer_context"][1]
    for gone in ("Prose", "hidden-𝟚"):
        assert decls.find(AGDA, "a.lagda", gone, "exact") == []


def test_metamath():
    d = one(MM, "a.mm", "wexone")
    assert d["statement"].endswith("<-> ph )") and d["line"] == 8 and d["comment"] == "$( The comment. $)"
    assert d["hypotheses"] == ["outer.e |- ch", "one.1 |- ph"] and d["distinct"] == ["x y"]
    two = one(MM, "a.mm", "ax-two")
    assert two["kind"].startswith("axiom") and two["line"] == 10 and two["end_line"] == 11
    assert decls.find(MM, "a.mm", "hid", "exact") == decls.find(MM, "a.mm", "Nat.wexone", "exact") == []


@pytest.fixture()
def lib(world):                                                                 # noqa: F811
    ix, up, _, _ = world
    for name, text in (("L.lean", LEAN), ("R.v", ROCQ), ("A.lagda", AGDA), ("M.mm", MM)):
        (up / name).write_bytes(text.encode())
    git(up, "add", "-A")
    git(up, "commit", "-qm", "langs")
    add(ix, "main")
    return ix


def test_lookup_through_the_index(lib):
    for name, path in (("bar_iff_lem", "L.lean"), ("iff_wlem", "R.v"), ("WEM-gives-𝟚", "A.lagda"),
                       ("wexone", "M.mm")):
        r = lib.find_declaration(name)
        assert (r["total"], r["complete"], r["results"][0]["path"]) == (1, True, path), name
    assert lib.find_declaration("_iff_mp", "suffix")["total"] == 1
    assert lib.find_declaration("BarBaz", "suffix")["results"][0]["name"] == "fooBarBaz"
    assert lib.find_declaration("wex", "prefix")["total"] == 1
    assert lib.find_declaration(words="LEM", pattern="↔ LEM$")["total"] == 1
    none = lib.find_declaration("bar_iff_lem", words="nowhere")
    assert none["total"] == 0 and none["searched"]["version_list"]
    assert lib.find_declaration("Foo.bar_iff_lem")["total"] == 1
    # Only the four languages count as searched here: L, R, A, M, Exp.lean and sub/Finite.lean.
    assert none["searched"]["files_searched"] == 6 and none["searched"]["files_not_searched"]["other_type"]


def test_a_common_full_name_is_answered_in_part_and_says_so(lib, monkeypatch):
    monkeypatch.setattr(index_module, "MAX_SCAN_FILES", 0)
    with pytest.raises(RepoError, match="would have to be read"):
        lib.find_declaration("two_iff_mp")
    r = lib.find_declaration("Nowhere.two_iff_mp")
    assert r["complete"] is False and "'Nowhere.two_iff_mp' in full" in r["note"]


def test_line_counts_add_up_and_paging_is_exact(lib):
    r = lib.search_lines("theorem", r"^theorem \w", limit=2)
    assert r["files_with_words"] == r["files_with_match"] + r["files_without_match"] == 3
    rest = lib.search_lines("theorem", r"^theorem \w", limit=100, offset=2)["results"]
    assert r["total"] == 2 + len(rest) and r["truncated"] == len(rest)
    seen = [(x["path"], x["line"]) for x in r["results"] + rest]
    assert len(set(seen)) == r["total"] == 6
    none = lib.search_lines("theorem", "nothing like this")
    assert none["total"] == 0 and none["files_without_match"] == 3 and none["complete"]


def test_an_upper_case_extension_is_read_and_counted(lib, world):                # noqa: F811
    up = world[1]
    (up / "BIG.MD").write_bytes(b"zebra line\n")
    git(up, "add", "-A")
    git(up, "commit", "-qm", "upper")
    add(lib, "main")
    for _ in range(2):                              # counted by the query, then ahead of it
        assert lib.search_lines("zebra", "zebra")["total"] == lib.search("zebra")["total"] == 1
        plain = lib.search("zebra", path_glob="*.md")["searched"]["files_searched"]
        lib._counts.clear()
        lib._tally.clear()
        lib.count_ahead()
        assert lib.search("zebra", path_glob="*.md")["searched"]["files_searched"] == plain


def test_unread_files_are_counted_never_passed_over(lib):
    rmtree(lib.git.dir("acme/lib"))
    r = lib.find_declaration("bar_iff_lem")
    assert (r["total"], r["files_without_copy"], r["complete"]) == (0, 1, False)


def test_a_runaway_pattern_is_stopped_and_the_server_keeps_answering(lib, monkeypatch):
    monkeypatch.setattr(index_module, "SCAN_SECONDS", 1)
    t = time.monotonic()
    evil = lib.search_lines("theorem", r"^(.|\w|\s)+\$$")
    assert 5 < time.monotonic() - t < 25                        # it did have to be killed
    assert evil["files_not_reached"] >= 1 and evil["complete"] is False and evil["total"] == 0
    assert lib.search("theorem")["total"] == 3


def test_too_many_files_and_bad_requests_are_refused(lib, monkeypatch):
    for call in (lambda: lib.search_lines("theorem", "("), lambda: lib.find_declaration(),
                 lambda: lib.find_declaration("two words"), lambda: lib.find_declaration("x", "fuzzy")):
        with pytest.raises(RepoError):
            call()
    monkeypatch.setattr(index_module, "MAX_SCAN_FILES", 1)
    with pytest.raises(RepoError, match="3 files match"):
        lib.search_lines("theorem", "x")


def test_counting_ahead_gives_the_same_counts(lib):
    def ask():
        return [t(path_glob=g)["searched"] for g in (None, "*.lean", "*.md") for t in
                (lambda **k: lib.search("theorem", **k), lambda **k: lib.find_declaration("ax_one", **k))]
    before = ask()
    lib._counts.clear()
    lib.count_ahead()
    assert ask() == before and lib._tally and not lib._counts
