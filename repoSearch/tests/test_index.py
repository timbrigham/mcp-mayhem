"""Behaviour against a real local git 'upstream', so blob ids and partial fetches are git's own."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import threading
import time

import pytest

from repos_core.gitstore import GitStore, RepoError
from repos_core.index import Index, fts_query, names_of

SHIFT = b"import Mathlib\n\ntheorem not_bijective_oneSidedShift : True := trivial\n"
EXP = b"theorem isPositivelyExpansive_shift_piNat : True := trivial\n-- after H\xc3\xa9non\n"


def git(d, *a, **k):
    return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *a],
                          check=True, capture_output=True, **k).stdout.decode().strip()


def rmtree(p):
    def force(fn, path, _):
        os.chmod(path, stat.S_IWRITE)
        fn(path)
    shutil.rmtree(p, onerror=force)


@pytest.fixture()
def world(tmp_path):
    up = tmp_path / "up" / "acme" / "lib"
    up.mkdir(parents=True)
    git(up, "init", "-q", "-b", "main")
    for k in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
        git(up, "config", k, "true")
    (up / "sub").mkdir()
    (up / "sub" / "Finite.lean").write_bytes(SHIFT)
    (up / "Exp.lean").write_bytes(EXP)
    (up / "pic.png").write_bytes(b"\x89PNG\0\0")
    (up / "hidden.md").write_bytes(b"secretword $Format:%H$\n")
    (up / ".gitattributes").write_bytes(b"hidden.md export-subst\nExp.lean export-ignore\n")
    git(up, "add", "-A")
    git(up, "commit", "-qm", "one")
    v1 = git(up, "rev-parse", "HEAD")
    (up / "Exp.lean").write_bytes(EXP + b"-- edited\n")
    (up / "New.md").write_bytes(b"brand new page\n")
    git(up, "add", "-A")
    git(up, "commit", "-qm", "two")
    v2 = git(up, "rev-parse", "HEAD")
    store = GitStore(tmp_path / "copies", (tmp_path / "up").as_uri() + "/{repo}", "file")
    return Index(tmp_path / "db" / "i.sqlite3", store, min_free=0), up, v1, v2


def add(ix, *refs, repo="acme/lib"):
    ix.add_versions([{"repo": repo, "ref": r} for r in refs])
    while ix.run_one():
        pass
    return ix.status()


def test_versions_sit_side_by_side_and_shared_contents_are_one_result(world):
    ix, up, v1, v2 = world
    st = add(ix, v1, v2)
    assert st["versions"] == 2 and not st["failed"], st
    r = ix.search("bijective one sided shift")
    assert r["total"] == 1 and r["complete"] is True
    hit = r["results"][0]
    assert {p["commit"] for p in hit["places"]} == {v1, v2} and hit["not_in_versions"] == []
    assert hit["lines"][0]["line"] == 3
    assert hit["blob"] == git(up, "rev-parse", v1 + ":sub/Finite.lean")


def test_an_edited_file_is_two_results_that_name_the_versions_without_them(world):
    ix, up, v1, v2 = world
    add(ix, v1, v2)
    r = ix.search("positively expansive shift")
    assert r["total"] == 2
    for h in r["results"]:
        (have,) = {p["commit"] for p in h["places"]}
        assert h["not_in_versions"] == ["acme/lib@" + (v2 if have == v1 else v1)]


def test_narrowing_to_one_version_and_refusing_an_unknown_one(world):
    ix, _, v1, v2 = world
    add(ix, v1, v2)
    assert ix.search("brand new", versions=[v1[:8]])["total"] == 0
    assert ix.search("brand new", versions=[v2[:8]])["total"] == 1
    for kw in ({"versions": ["0" * 40]}, {"repos": ["acme/other"]}):
        with pytest.raises(RepoError):
            ix.search("brand", **kw)


def test_not_found_lists_every_version_searched(world):
    ix, _, v1, v2 = world
    add(ix, v1, v2)
    s = ix.search("nowhereatall")["searched"]
    assert set(s["version_list"]) == {"acme/lib@" + v1, "acme/lib@" + v2}
    assert s["files_searched"] == 7 and s["files_not_searched"] == {"not_text_type": 4}


def test_search_over_nothing_refuses(world):
    with pytest.raises(RepoError):
        world[0].search("x")


def test_ids_are_gits_even_where_an_archive_would_differ(world):
    """export-ignore would drop Exp.lean and export-subst would rewrite hidden.md in a zip."""
    ix, up, v1, _ = world
    add(ix, v1)
    for p in ("Exp.lean", "hidden.md", "pic.png"):
        assert ix.locate("acme/lib", v1, p)["blob"] == git(up, "rev-parse", v1 + ":" + p)
    assert ix.locate("acme/lib", v1, "pic.png")["index_state"] == "not_text_type"


def test_only_searchable_types_are_downloaded(world):
    ix, up, v1, _ = world
    add(ix, v1)
    png, lean = (git(up, "rev-parse", v1 + ":" + p) for p in ("pic.png", "Exp.lean"))
    assert ix.git.missing("acme/lib", [png, lean]) == [png]


def test_an_entry_outlives_its_copy_and_one_file_can_be_fetched_again(world):
    ix, up, v1, v2 = world
    add(ix, v1, v2)
    rmtree(ix.git.dir("acme/lib"))
    hit = ix.search("bijective one sided shift")["results"][0]
    assert hit["copy_held"] is False and "lines" not in hit and len(hit["places"]) == 2
    loc = ix.locate("acme/lib", v1, "Exp.lean")
    assert loc["copy_held"] is False and loc["places"][0]["commit"] == v1
    with pytest.raises(RepoError) as e:
        ix.read_file("acme/lib", v1, "Exp.lean")
    assert "allow_fetch" in e.value.satisfied_when
    got = ix.read_file("acme/lib", v1, "Exp.lean", allow_fetch=True)
    assert got["text"].encode() == EXP and got["source"] == "fetched from GitHub"
    other = git(up, "rev-parse", v1 + ":sub/Finite.lean")
    assert ix.git.missing("acme/lib", [other]) == [other]       # only the one file came


def test_accents_and_names(world):
    ix, _, v1, _ = world
    add(ix, v1)
    for q in ("henon", "Hénon", "expansive", "isPositivelyExpansive", '"positively expansive"',
              "isPositivelyExpansive_shift_piNat", "NEAR(positively shift, 9)", "expansi*"):
        assert ix.search(q)["total"] == 1, q
    assert ix.search("NEAR(theorem expansive, 9)")["total"] == 0   # word and name part: documented
    assert ix.search("theorem NOT expansive")["total"] == 1
    assert names_of("aB aB cD") == "a B zqzq c D"
    with pytest.raises(RepoError):
        fts_query('"open')
    with pytest.raises(RepoError):
        ix.search("AND")
    with pytest.raises(RepoError):
        ix.search("a OR OR b")


def test_one_enormous_word_does_not_freeze_the_server():
    for word in ("a1" * 100_000, "A" * 200_000, "a" * 200_000, "1RB" * 60_000):
        t = time.perf_counter()
        names_of(word)
        assert time.perf_counter() - t < 2, word[:6]          # the one-pattern version: minutes


def test_short_ids_branches_and_wrong_pairings(world):
    ix, _, v1, v2 = world
    st = add(ix, v1[:8], "main", "f" * 8, "nope", "e" * 40)
    assert {x["ref"] for x in st["failed"]} == {"f" * 8, "nope", "e" * 40}, "\n".join(x["ref"] + ": " + x["error"] for x in st["failed"])
    got = {v["commit"]: v["labels"] for v in ix.versions("ACME/lib")["versions"]}
    assert got[v1] == [v1[:8]] and got[v2][0].startswith("main on 20")


def test_a_short_id_older_than_a_version_already_held(world):
    # Measured 2026-12-24: holding a branch's newest commit (fetched without history) hid every
    # older one from the lookup, so six real commits were reported as matching nothing.
    ix, _, v1, v2 = world
    add(ix, v2)
    st = add(ix, v1[:8])
    assert not st["failed"], st["failed"]
    assert {v["commit"] for v in ix.versions("acme/lib")["versions"]} == {v1, v2}
    add(ix, v1[:9])                                      # and again, once nothing is shallow
    assert not ix.status()["failed"] and ix.search("brand new")["total"] == 1


def test_a_version_upstream_no_longer_has_still_answers(world):
    ix, _, v1, _ = world
    gone = "e" * 40
    add(ix, v1, gone)
    add(ix, "d" * 40, repo="acme/deleted")
    assert [u["ref"] for u in ix.versions("acme/lib")["unavailable"]] == [gone]
    only = ix.versions("acme/deleted")
    assert only["total"] == 0 and only["unavailable"][0]["as_of"].endswith("+00:00")
    for repo, ref in (("acme/lib", gone), ("acme/lib", gone[:8]), ("acme/deleted", "d" * 40)):
        with pytest.raises(RepoError, match="not available as of 20"):
            ix.locate(repo, ref, "Exp.lean")
    with pytest.raises(RepoError) as e:                 # never asked for: a different answer
        ix.locate("acme/lib", "a" * 40, "Exp.lean")
    assert "not available as of" not in str(e.value)


def test_adding_twice_changes_nothing(world):
    ix, _, v1, _ = world
    a, b = add(ix, v1), add(ix, v1)
    assert (a["versions"], a["distinct_files"]) == (b["versions"], b["distinct_files"])


def test_compare(world):
    ix, _, v1, v2 = world
    add(ix, v1, v2)
    r = ix.compare("acme/lib", v1, v2)
    assert {(f["path"], f["change"]) for f in r["files"]} == {("Exp.lean", "changed"),
                                                             ("New.md", "added")}
    assert ix.compare("acme/lib", v1, v2, "sub/*")["different"] == 0


def test_a_huge_file_matches_by_part_with_true_line_numbers(world):
    ix, up, _, _ = world
    rows = ["filler line number %d padding padding padding" % i for i in range(1, 8001)]
    rows[0], rows[4999], rows[5001] = "alphaword", "betaword", "alphaword gammaword"
    (up / "set.mm").write_bytes("\n".join(rows).encode())
    git(up, "add", "-A")
    git(up, "commit", "-qm", "big")
    add(ix, git(up, "rev-parse", "HEAD"))
    hit = ix.search("betaword gammaword")
    assert hit["total"] == 0                                    # lines 5000 and 5002: two parts
    r = ix.search("alphaword gammaword")["results"][0]
    assert r["matched_part"] == [5001, 5200] and r["lines"][0]["line"] == 5002
    assert ix.read_file("acme/lib", git(up, "rev-parse", "HEAD"), "set.mm", 5002, 5002)["text"] \
        == "alphaword gammaword"


def test_a_half_indexed_version_never_answers_and_is_resumed(world, monkeypatch):
    ix, _, v1, _ = world
    monkeypatch.setattr("repos_core.index.COMMIT_BLOBS", 1)
    real = ix.git.read_blobs

    def dies(repo, oids):
        for i, x in enumerate(real(repo, oids)):
            if i == 2:
                raise RepoError("cut", "retry", "unavailable")
            yield x
    monkeypatch.setattr(ix.git, "read_blobs", dies)
    st = add(ix, v1)
    assert st["versions"] == 0 and st["failed"] and st["distinct_files"]["indexed"] >= 1
    monkeypatch.setattr(ix.git, "read_blobs", real)
    st = add(ix, v1)
    assert st["versions"] == 1 and not st["failed"]
    assert ix.search("theorem")["total"] == 2                   # no duplicates from the first try


def test_low_disk_waits_and_says_so(world):
    ix, _, v1, _ = world
    ix.min_free = 1 << 62
    ix.add_versions([{"repo": "acme/lib", "ref": v1}])
    assert ix.run_one() is False
    assert ix.status()["requests"] == {"queued": 1}


def second_repo(up, extra):
    """acme/big: a copy of acme/lib's history plus one large file that does not compress."""
    big = up.parent / "big"
    shutil.copytree(up, big)
    (big / "Big.txt").write_text("bigword " + os.urandom(extra).hex())
    git(big, "add", "-A")
    git(big, "commit", "-qm", "big")
    return big, git(big, "rev-parse", "HEAD")


def held(ix):
    return {r: ix.git.has_copy(r) for r in ("acme/lib", "acme/big")}


def test_over_the_limit_the_largest_copy_goes_and_the_index_stays(world):
    ix, up, v1, _ = world
    _, big = second_repo(up, 200_000)
    add(ix, v1)
    add(ix, big, repo="acme/big")
    st = ix.status()
    assert st["copies_bytes"] > 100_000 and st["copies_max_bytes"] == 20_000_000_000
    assert ix.run_one() is False and held(ix) == {"acme/lib": True, "acme/big": True}
    ix.max_copies = st["copies_bytes"] - 1
    ix.run_one()
    assert held(ix) == {"acme/lib": True, "acme/big": False}
    assert ix.status()["copies_bytes"] <= ix.max_copies
    hit = ix.search("bigword")["results"][0]
    assert hit["copy_held"] is False and hit["places"][0]["commit"] == big
    assert ix.read_file("acme/big", big, "Exp.lean", allow_fetch=True)["blob"]
    assert not list(ix.git.copies.glob("*.dropped"))


def test_a_copy_upstream_no_longer_supplies_is_kept_and_a_smaller_one_goes(world):
    ix, up, v1, _ = world
    big_dir, big = second_repo(up, 200_000)
    add(ix, v1)
    add(ix, big, repo="acme/big")
    rmtree(big_dir)
    ix.max_copies = ix.status()["copies_bytes"] - 1
    ix.run_one()
    assert held(ix) == {"acme/lib": False, "acme/big": True}


def test_when_no_copy_can_go_new_versions_wait_and_say_why(world, monkeypatch):
    ix, up, v1, v2 = world
    add(ix, v1)
    asked = []
    monkeypatch.setattr(ix.git, "upstream_has", lambda *a: asked.append(a) or False)
    ix.max_copies = 1
    ix.add_versions([{"repo": "acme/lib", "ref": v2}])
    assert ix.run_one() is False and ix.run_one() is False
    assert held(ix)["acme/lib"] and len(asked) == 1             # not asked again every 30 s
    st = ix.status()
    assert st["requests"]["queued"] == 1 and "limit" in str(st["pending"])
    ix.max_copies = 20_000_000_000
    assert ix.run_one() is True and ix.status()["versions"] == 2


def test_unfinished_leftovers_go_before_any_indexed_copy(world):
    ix, up, v1, _ = world
    add(ix, v1)
    ix.git._init("acme/unfinished")
    ix.max_copies = ix.status()["copies_bytes"] - 1
    ix.run_one()
    assert held(ix)["acme/lib"] and not ix.git.has_copy("acme/unfinished")


def test_readers_work_while_a_version_is_added(world):
    ix, _, v1, v2 = world
    add(ix, v1)
    ix.add_versions([{"repo": "acme/lib", "ref": v2}])
    errors, seen = [], []

    def reader():
        try:
            for _ in range(8):
                seen.append(ix.search("theorem")["total"])
        except Exception as exc:                                # noqa: BLE001
            errors.append(exc)
    ts = [threading.Thread(target=reader) for _ in range(4)]
    [t.start() for t in ts]
    ix.run_one()
    [t.join() for t in ts]
    assert not errors and set(seen) <= {2, 3} and len(seen) == 32


@pytest.mark.parametrize("repo", ["../x", "a/..", "a/b/c", "-a/b", "a b/c", "https://x/y"])
def test_hostile_names_are_refused_before_anything_is_queued(world, repo):
    with pytest.raises(RepoError):
        world[0].add_versions([{"repo": repo, "ref": "main"}])
    with pytest.raises(RepoError):
        world[0].git.dir(repo)


@pytest.mark.parametrize("ref", ["--upload-pack=x", "a..b", "a b", "", "x:y"])
def test_hostile_refs_are_refused(world, ref):
    with pytest.raises(RepoError):
        world[0].add_versions([{"repo": "acme/lib", "ref": ref}])
