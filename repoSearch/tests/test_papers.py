from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from repos_core import papers as mod
from repos_core.gitstore import RepoError
from repos_core.papers import Papers, excerpt, join_lines, page_flag, printed_numbers

FILL = " Filler words stand here so that the page is long enough to count as a readable one." * 3


@pytest.fixture
def lib(tmp_path, monkeypatch):
    """A library whose "PDFs" are text with form feeds: extraction itself is tested apart."""
    root = tmp_path / "library"
    root.mkdir()
    (tmp_path / "papers.json").write_text(json.dumps(
        {"roots": [{"name": "lib", "path": str(root)}]}), encoding="utf-8")

    def pages(self, data, sha):
        if data.startswith(b"BROKEN"):
            raise RepoError("pdftotext gave no pages", "a readable PDF")
        return data.decode("utf-8").split("\f")
    monkeypatch.setattr(Papers, "_pdf_pages", pages)

    class Lib:
        folder = root

        @staticmethod
        def put(name, *pages):
            p = root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes("\f".join(pages).encode())
            return p

        @staticmethod
        def open():
            return Papers(tmp_path / "p.sqlite3", tmp_path / "papers.json")
    return Lib


def _hits(r):
    return [(x["paper"], x.get("page", x.get("part"))) for x in r["results"]]


def test_a_phrase_gives_paper_page_and_excerpt(lib):
    lib.put("sub/a_2023.pdf", "first" + FILL, "We say that ω is the closure\nordinal." + FILL)
    r = lib.open().search('"ω is the closure ordinal"')
    assert _hits(r) == [("sub/a_2023.pdf", 2)] and r["complete"]
    assert "ω is the closure ordinal" in r["results"][0]["excerpt"]
    assert os.path.samefile(r["results"][0]["file"], lib.folder / "sub" / "a_2023.pdf")


def test_words_split_at_a_line_end_match_joined_and_as_printed(lib):
    lib.put("a.pdf", "a compu-\ntation with non-\natomic measures of Zermelo-\nFraenkel" + FILL)
    p = lib.open()
    for q in ("computation", '"non-atomic measures"', "nonatomic", '"Zermelo-Fraenkel"', "Fraenkel"):
        assert p.search(q)["total"] == 1, q
    assert join_lines("Zermelo-\nFraenkel") == "Zermelo-\nFraenkel"


def test_ligatures_and_math_letters_match_plain_ones_and_powers_stay_apart(lib):
    lib.put("a.pdf", "de\ufb01nition of \U0001d453 and x\u00b2 here" + FILL)
    p = lib.open()
    assert p.search("definition")["total"] == 1 and p.search("f")["total"] == 1
    assert p.search("x2")["total"] == 0


def test_within_paper_crosses_pages_and_reads_the_file_name(lib):
    lib.put("cantor_beitraege_1897.pdf", "alpha" + FILL, "beta" + FILL)
    p = lib.open()
    assert p.search("alpha beta")["total"] == 0
    r = p.search("alpha beta", within="paper")
    assert r["total"] == 1 and {x["page"] for x in r["results"][0]["best_pages"]} == {1, 2}
    r = p.search("cantor beitraege", within="paper")
    assert r["total"] == 1 and r["results"][0]["best_pages"] == []


def test_not_found_lists_the_pages_no_search_can_see(lib):
    lib.put("scan.pdf", "", " \n ", "x")
    lib.put("mixed.pdf", "good" + FILL, "\ue001a\ue002\ue003" * 60, "", "good" + FILL)
    lib.put("fine.pdf", "good" + FILL)
    (lib.folder / "photo.jpg").write_bytes(b"x")
    p = lib.open()
    s = p.search("absentword")["searched"]
    assert s["mostly_unreadable"] == [{"paper": "scan.pdf", "pages": 3, "little_text": "1-3"}]
    assert s["papers_with_some_unreadable_pages"] == 1          # mixed.pdf: exactly half
    full = {x["paper"]: x["unreadable_pages"] for x in p.papers(unreadable_only=True)["papers"]}
    assert full == {"scan.pdf": {"little_text": "1-3"},
                    "mixed.pdf": {"garbled": "2", "little_text": "3"}}
    assert s["papers"] == 3 and s["pdf_pages"] == 8
    assert s["pdf_pages_unreadable"] == {"little_text": 4, "garbled": 1}
    assert s["file_types_not_searched"] == {".jpg": 1}
    assert "mostly_unreadable" not in p.search("good")["searched"]


def test_a_paper_that_cannot_be_read_is_named_and_the_answer_is_not_complete(lib):
    lib.put("ok.pdf", "good" + FILL)
    lib.put("bad.pdf", "BROKEN")
    p = lib.open()
    r = p.search("absentword")
    assert r["complete"] is False
    assert [f["paper"] for f in r["searched"]["papers_not_read"]] == ["bad.pdf"]
    assert r["searched"]["papers"] == 1
    with pytest.raises(RepoError, match="could not be read"):
        p.read("bad.pdf", 1)
    lib.put("bad.pdf", "mended" + FILL)
    r = p.search("mended")
    assert r["total"] == 1 and r["complete"]


def test_new_changed_moved_and_deleted_files_are_seen_by_the_next_search(lib):
    a = lib.put("a.pdf", "alpha" + FILL)
    p = lib.open()
    assert p.search("alpha")["total"] == 1
    lib.put("b.pdf", "beta" + FILL)
    assert p.search("beta")["total"] == 1
    lib.put("a.pdf", "gamma gamma" + FILL)
    assert p.search("gamma")["total"] == 1 and p.search("alpha")["total"] == 0
    os.rename(a, lib.folder / "moved.pdf")
    assert _hits(p.search("gamma")) == [("moved.pdf", 1)]
    (lib.folder / "moved.pdf").unlink()
    r = p.search("gamma")
    assert r["total"] == 0 and r["searched"]["papers"] == 1
    assert p.search("gamma", within="paper")["total"] == 0
    assert p.status()["papers"] == 1                # its text is gone from the database too


def test_a_folder_that_cannot_be_listed_keeps_its_papers_and_says_so(lib):
    lib.put("a.pdf", "alpha" + FILL)
    p = lib.open()
    p.search("alpha")
    away = lib.folder.with_name("away")
    os.rename(lib.folder, away)
    r = p.search("alpha")
    assert r["total"] == 1 and r["complete"] is False and "lib" in r["incomplete"]["folders_not_listed"]
    os.rename(away, lib.folder)
    assert p.search("alpha")["complete"] is True


def test_the_same_bytes_twice_are_one_paper(lib):
    lib.put("a.pdf", "alpha" + FILL)
    lib.put("copy/b.pdf", "alpha" + FILL)
    p = lib.open()
    r = p.search("alpha")
    assert r["total"] == 1 and r["results"][0]["same_bytes_at"] == ["copy/b.pdf"]
    assert r["searched"]["papers"] == 1 and r["searched"]["files"] == 2
    (lib.folder / "a.pdf").unlink()
    assert _hits(p.search("alpha")) == [("copy/b.pdf", 1)]


def test_while_another_pass_runs_the_answer_is_not_called_complete(lib):
    lib.put("a.pdf", "alpha" + FILL)
    p = lib.open()
    p.search("alpha")
    with p._lock:                                   # a long first pass, seen from a search
        p._pending = 7
        r = p.search("alpha")
    assert r["complete"] is False and r["incomplete"]["files_not_yet_read"] == 7


def test_a_restart_keeps_the_index_and_an_older_extraction_is_redone(lib, monkeypatch):
    lib.put("a.pdf", "alpha" + FILL)
    lib.open().search("alpha")
    calls = []
    real = Papers._pdf_pages
    monkeypatch.setattr(Papers, "_pdf_pages", lambda *a: calls.append(1) or real(*a))
    assert lib.open().search("alpha")["total"] == 1 and not calls
    monkeypatch.setattr(mod, "EXTRACT_VERSION", mod.EXTRACT_VERSION + 1)
    r = lib.open().search("alpha")
    assert r["total"] == 1 and r["searched"]["papers"] == 1 and len(calls) == 1


def test_text_and_web_pages_are_searched_in_parts(lib):
    (lib.folder / "long.txt").write_text("\n".join("line %d" % i for i in range(1, 402)) +
                                         "\nneedle", encoding="utf-8")
    (lib.folder / "w.html").write_text("<style>needle{}</style><p>a &amp; <b>nee</b>dle</p>"
                                       "<script>needle()</script>", encoding="utf-8")
    r = lib.open().search("needle")
    got = {x["paper"]: x for x in r["results"]}
    assert got["long.txt"]["part"] == 3 and got["long.txt"]["lines"] == "401-600"
    assert got["w.html"]["excerpt"] == "a & needle"
    assert r["searched"]["pdf_pages"] == 0


def test_printed_numbers_need_neighbours_that_fit():
    pages = ["1 of 9\n2019\nx", "Header 140\ny", "z\n141", "Header 142\n2019", "w\n143", "2019"]
    assert printed_numbers(pages) == [None, "140", "141", "142", "143", None]
    assert printed_numbers(["2019\na", "2020\nb"]) == [None, None]
    # Page 6 shows no number at its edge, and the 1 in a formula there fits a 0 and a 2 beside it.
    pages = [str(n) for n in range(1, 13)]
    pages[4:7] = ["5\n0", "1", "7\n2"]
    assert printed_numbers(pages) == ["1", "2", "3", "4", None, None, None, "8", "9", "10", "11", "12"]


def test_flags():
    assert page_flag("x" * 50) == "little_text" and page_flag("plain english text " * 20) is None
    assert page_flag("prose around big \x12 \uf8eb brackets \x13 \uf8f6 stays readable " * 5) is None
    assert page_flag("1 2 ) & 6 71 * $ # " * 30) == "garbled"
    assert page_flag("Алгорифмические операторы в конструктивных пространствах " * 5) is None


def test_the_excerpt_shows_the_phrase_not_the_first_stray_word():
    text = "closure " + "x " * 400 + "the closure\nordinal of it"
    assert "closure ordinal of it" in excerpt(text, '"closure ordinal"', ["closure", "ordinal"])


def test_read_by_path_or_hash_and_refusals(lib):
    lib.put("a.pdf", "one" + FILL, "two" + FILL)
    p = lib.open()
    r = p.read("a.pdf", 2)
    assert r["content"][0]["page"] == 2 and r["content"][0]["text"].startswith("two")
    assert len(p.read(r["sha256"][:12], 1, pages=10)["content"]) == 2
    for args in (("a.pdf", 3), ("nope.pdf", 1), ("*", 1), ("a.pdf", 0)):
        with pytest.raises(RepoError):
            p.read(*args)
    for kw in ({"path_glob": "zzz*"}, {"limit": -1}):
        with pytest.raises(RepoError):
            p.search("one", **kw)
    with pytest.raises(RepoError, match="not valid"):
        p.search("one AND")


def test_the_listing_says_which_pages_cannot_be_searched(lib):
    lib.put("a.pdf", "one" + FILL, "")
    lib.put("b.pdf", "one" + FILL)
    r = lib.open().papers()
    assert [x["paper"] for x in r["papers"]] == ["a.pdf", "b.pdf"] and r["total"] == 2
    assert r["papers"][0]["unreadable_pages"] == {"little_text": "2"}


def test_no_configuration_is_a_refusal_and_a_bad_one_too(tmp_path):
    with pytest.raises(RepoError) as e:
        Papers(tmp_path / "p.sqlite3", tmp_path / "none.json").search("x")
    assert e.value.error_type == "config"
    (tmp_path / "c.json").write_text('{"roots": [{"name": "a", "path": "relative"}]}')
    with pytest.raises(RepoError):
        Papers(tmp_path / "p.sqlite3", tmp_path / "c.json")


def _pdf(*pages: str) -> bytes:
    """A small valid PDF, one line of text a page."""
    n = len(pages)
    objs = ["<</Type/Catalog/Pages 2 0 R>>",
            "<</Type/Pages/Count %d/Kids[%s]>>" % (n, " ".join("%d 0 R" % (4 + 2 * i) for i in range(n))),
            "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    for i, t in enumerate(pages):
        body = "BT /F1 12 Tf 72 700 Td (%s) Tj ET" % t
        objs += ["<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>"
                 "/Contents %d 0 R>>" % (5 + 2 * i),
                 "<</Length %d>>stream\n%s\nendstream" % (len(body), body)]
    out, at = "%PDF-1.4\n", []
    for k, o in enumerate(objs, 1):
        at.append(len(out))
        out += "%d 0 obj%s\nendobj\n" % (k, o)
    xref = len(out)
    out += "xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += "".join("%010d 00000 n \n" % a for a in at)
    return (out + "trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)).encode()


def test_the_same_pdf_read_twice_at_once_uses_two_temporary_files(tmp_path, monkeypatch):
    """Measured 2026-12-25: with one name for both, the first real pass over a library that held a
    paper twice stopped on a Windows sharing error."""
    p = Papers(tmp_path / "p.sqlite3", tmp_path / "none.json")
    p.pdftotext = "x"
    both, used = threading.Barrier(2, timeout=20), []

    def run(cmd, **kw):
        used.append(cmd[-2])
        both.wait()
        return subprocess.CompletedProcess(cmd, 0, b"text\f", b"")
    monkeypatch.setattr(mod.subprocess, "run", run)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: p._pdf_pages(b"%PDF", "ab" * 32), range(2))) == [["text"]] * 2
    assert len(set(used)) == 2


def test_a_real_pdf_with_the_real_program(tmp_path):
    if not shutil.which("pdftotext"):
        if os.environ.get("CI"):
            pytest.fail("CI must have pdftotext, or nothing tests real extraction")
        pytest.skip("pdftotext is not installed")
    root = tmp_path / "library"
    root.mkdir()
    data = _pdf("alpha on one", "beta on two")
    # The same bytes twice, read at the same moment, and a name outside the Windows code page.
    for name in ("ω – paper.pdf", "same.pdf", "third.pdf", "fourth.pdf"):
        (root / name).write_bytes(data)
    (root / "broken.pdf").write_bytes(b"not a pdf")
    cfg = tmp_path / "papers.json"
    cfg.write_text(json.dumps({"roots": [{"name": "lib", "path": str(root)}]}), encoding="utf-8")
    p = Papers(tmp_path / "p.sqlite3", cfg)
    r = p.search("beta")
    assert [x["page"] for x in r["results"]] == [2] and len(r["results"][0]["same_bytes_at"]) == 3
    assert [f["paper"] for f in r["searched"]["papers_not_read"]] == ["broken.pdf"]
    assert not list((tmp_path / "papers-work").glob("*"))


def _photos(lib, **texts):
    from repos_core import ocr
    names = {"p041_a": "41", "p041_a_retake": "41", "p009": "9", "contents_ix": "contents ix"}
    p = lib.folder / "book_scans" / "OCR.md"
    p.parent.mkdir(exist_ok=True)
    p.write_bytes(ocr.render("Book", [
        {"page": names[k], "file": k + ".jpg", "sha256": "0" * 64, "model": "m@1", "text": t}
        for k, t in texts.items()]).encode())


def test_photographed_pages_are_one_result_per_page_with_all_its_photos(lib):
    _photos(lib, contents_ix="list", p009="nine", p041_a="used to manipulate the result" + "\nx" * 300,
            p041_a_retake="used to duplicate the result")
    lib.put("a.pdf", "other" + FILL)
    ix = lib.open()
    for q in ('"duplicate the result"', '"manipulate the result"', '"the result"'):
        r = ix.search(q)
        assert _hits(r) == [("book_scans/OCR.md", 3)] and r["results"][0]["printed_page"] == "41"
        assert r["results"][0]["photos"] == ["p041_a.jpg", "p041_a_retake.jpg"]
        assert "check the photo" in r["results"][0]["caution"]
    assert r["searched"]["photographed_pages"] == 3 and r["searched"]["pdf_pages"] == 1
    got = ix.read("book_scans/OCR.md", 1, pages=3)
    assert [x["printed_page"] for x in got["content"]] == ["contents ix", "9", "41"]
    assert got["pages_total"] == 3
    best = ix.search("nine list", within="paper")["results"][0]["best_pages"]
    assert {b["printed_page"] for b in best} == {"9", "contents ix"}
    assert "caution" not in ix.search("other")["results"][0]


def test_a_photographed_page_that_was_not_read_is_listed(lib):
    from repos_core import ocr
    s = {"sha256": "0" * 64, "model": "m@1"}
    (lib.folder / "OCR.md").write_bytes(ocr.render("B", [
        {**s, "page": "1", "file": "p1.jpg", "text": "one"},
        {**s, "page": "2", "file": "p2.jpg", "text": "", "not_read": "stuck"}]).encode())
    ix = lib.open()
    assert ix.search("absent")["searched"]["photographed_pages_not_read"] == 1
    assert ix.papers(unreadable_only=True)["papers"][0]["unreadable_pages"] == {"not_read": "2"}


def test_an_ordinary_markdown_file_is_still_read_in_parts(lib):
    (lib.folder / "OCR.md").write_text("notes\nneedle", encoding="utf-8")
    assert lib.open().search("needle")["results"][0]["lines"] == "1-200"


def _scan_text(lib, pdf, **pages):
    """Write the .ocr.md of `pdf` for {p1: text}; None is a page the model could not read."""
    from repos_core import ocr
    sha = hashlib.sha256((lib.folder / pdf).read_bytes()).hexdigest()
    p = lib.folder / (pdf[:-4] + ocr.PDF_SUFFIX)
    p.write_bytes(ocr.render_pdf(pdf, [
        {"page": int(k[1:]), "sha256": sha, "model": "m@1", "text": t or "",
         **({} if t else {"not_read": "stuck"})} for k, t in pages.items()]).encode())
    return p


def test_a_scanned_page_read_by_a_model_is_a_page_of_its_pdf(lib):
    lib.put("s.pdf", "own text wins" + FILL, "", "", "")
    ix = lib.open()
    before = ix.search("wohlgeordnet")["searched"]
    assert before["pdf_pages_unreadable"] == {"little_text": 3}
    md = _scan_text(lib, "s.pdf", p1="impostor", p2="eine wohlgeordnete Menge", p3=None)
    r = ix.search("wohlgeordnete")                  # noticed without a restart
    assert _hits(r) == [("s.pdf", 2)] and "check the page" in r["results"][0]["caution"]
    s = r["searched"]
    assert (s["papers"], s["pdf_pages"], s["pdf_pages_read_by_model"]) == (1, 4, 1)
    assert s["pdf_pages_unreadable"] == {"little_text": 2}
    assert s["papers_digest"] != before["papers_digest"]
    assert ix.papers()["papers"][0]["unreadable_pages"] == {"little_text": "3-4"}
    own = ix.search("wins")["results"][0]
    assert "caution" not in own and ix.search("impostor")["total"] == 0
    page = ix.read("s.pdf", 2)["content"][0]
    assert page["text"] == "eine wohlgeordnete Menge" and "caution" in page
    assert "caution" in ix.search("wohlgeordnete Menge", within="paper")["results"][0]["best_pages"][0]
    _scan_text(lib, "s.pdf", p2="corrected later")
    assert ix.search("corrected")["total"] == 1 and ix.search("wohlgeordnete")["total"] == 0
    md.unlink()
    assert ix.search("corrected")["searched"]["pdf_pages_unreadable"] == {"little_text": 3}


def test_a_page_read_by_a_model_gets_no_printed_number(lib):
    lib.put("s.pdf", *["%d\nown%s" % (n, FILL) for n in (11, 12, 13)], "", "", "")
    _scan_text(lib, "s.pdf", p4="14\nneedle", p5="15\nneedle", p6="16\nneedle")
    ix = lib.open()
    assert ix.search("needle")["total"] == 3
    assert not [x for x in ix.search("needle")["results"] if "printed_page" in x]
    assert {x["printed_page"] for x in ix.search("own")["results"]} == {"11", "12", "13"}


def test_scan_text_of_other_bytes_is_not_used(lib):
    lib.put("s.pdf", "", "")
    _scan_text(lib, "s.pdf", p1="needle")
    ix = lib.open()
    assert ix.search("needle")["total"] == 1
    lib.put("s.pdf", "", "", "")
    assert ix.search("needle")["total"] == 0


def test_a_second_copy_without_scan_text_does_not_undo_it(lib):
    lib.put("b.pdf", "", "")
    md = _scan_text(lib, "b.pdf", p1="needle")
    ix = lib.open()
    assert ix.search("needle")["total"] == 1
    lib.put("a.pdf", "", "")
    r = ix.search("needle")
    assert r["total"] == 1 and r["results"][0]["same_bytes_at"] == ["b.pdf"]
    md.unlink()
    assert ix.search("needle")["total"] == 0


def test_scan_text_whose_pdf_is_gone_is_an_ordinary_file(lib):
    lib.put("s.pdf", "")
    _scan_text(lib, "s.pdf", p1="needle")
    ix = lib.open()
    ix.scan()
    (lib.folder / "s.pdf").unlink()
    assert _hits(ix.search("needle")) == [("s.ocr.md", 1)]


def test_an_index_made_before_scans_were_read_is_upgraded_in_place(lib):
    lib.put("s.pdf", "alpha" + FILL)
    ix = lib.open()
    ix.scan()
    with sqlite3.connect(ix.db_path) as c:
        c.execute("ALTER TABLE units DROP COLUMN by_model")
    c.close()
    assert lib.open().search("alpha")["total"] == 1


def test_the_command_reads_a_real_pdf_and_the_index_uses_it(tmp_path):
    if not (shutil.which("pdftotext") and shutil.which("pdftoppm")):
        pytest.skip("pdftotext and pdftoppm are not both installed")
    pytest.importorskip("PIL")
    import io
    from PIL import Image
    from repos_core import ocr
    pdf = tmp_path / "s.pdf"
    pdf.write_bytes(_pdf("x", "y"))                 # too little text to count as readable
    sizes = []

    def reader(data):
        sizes.append(max(Image.open(io.BytesIO(data)).size))
        return "read %d" % len(sizes)
    assert ocr.run_pdf(pdf, reader, "m@1") == [] and sizes == [2400, 2400]
    cfg = tmp_path / "papers.json"
    cfg.write_text(json.dumps({"roots": [{"name": "l", "path": str(tmp_path)}]}), encoding="utf-8")
    r = Papers(tmp_path / "p.sqlite3", cfg).search('"read 2"')
    assert _hits(r) == [("s.pdf", 2)]


def test_copies_of_a_scan_added_together_keep_the_scan_text(lib):
    for n in range(4):      # neighbours in the listing, so both are read before either is stored
        lib.put("%da.pdf" % n, "", "one" + str(n))
        lib.put("%db.pdf" % n, "", "one" + str(n))
        _scan_text(lib, "%d%s.pdf" % (n, "ab"[n % 2]), p1="needle")
    ix = lib.open()
    assert ix.search("needle")["total"] == 4
    ix.scan()
    assert lib.open().search("needle")["total"] == 4


def test_scan_text_goes_when_its_file_does_and_that_of_a_copy_is_used(lib):
    for n in "az":
        lib.put(n + ".pdf", "", "same")
    md = _scan_text(lib, "z.pdf", p1="needle")
    ix = lib.open()
    assert ix.search("needle")["total"] == 1
    (lib.folder / "z.pdf").unlink()
    md.unlink()
    assert ix.search("needle")["total"] == 0
    lib.put("z.pdf", "", "same")
    first, second = _scan_text(lib, "a.pdf", p1="thread"), _scan_text(lib, "z.pdf", p1="button")
    got = [ix.search(w)["total"] for w in ("thread", "button")]
    assert sorted(got) == [0, 1]
    (first if got[0] else second).unlink()
    assert [ix.search(w)["total"] for w in ("thread", "button")] == got[::-1]


def test_a_page_the_model_gave_nothing_for_keeps_its_own_text_and_flag(lib):
    lib.put("s.pdf", "Tiny heading", "")
    _scan_text(lib, "s.pdf", p1="```markdown\n```", p2="needle")
    s = lib.open().search("tiny")
    assert _hits(s) == [("s.pdf", 1)] and "caution" not in s["results"][0]
    assert s["searched"]["pdf_pages_unreadable"] == {"little_text": 1}
    assert s["searched"]["pdf_pages_read_by_model"] == 1


def test_scan_text_without_its_pdf_still_carries_the_caution(lib):
    lib.put("s.pdf", "")
    _scan_text(lib, "s.pdf", p1="needle")
    (lib.folder / "s.pdf").unlink()
    ix = lib.open()
    r = ix.search("needle")
    assert r["results"][0]["caution"] == mod.SCAN_CAUTION
    assert r["searched"]["pdf_pages_read_by_model"] == 0
    assert ix.read("s.ocr.md", 1)["content"][0]["caution"] == mod.SCAN_CAUTION


def test_ones_own_file_with_that_name_is_searched_like_any_other(lib):
    lib.put("s.pdf", "body" + FILL)
    lib.put("s.ocr.md", "my own needle")
    r = lib.open().search("needle")
    assert _hits(r) == [("s.ocr.md", 1)] and "caution" not in r["results"][0]


def test_scan_text_saved_by_an_editor_or_damaged(lib):
    lib.put("s.pdf", "", "")
    md = _scan_text(lib, "s.pdf", p1="needle", p2="other")
    md.write_bytes(b"\xef\xbb\xbf" + md.read_bytes())
    ix = lib.open()
    assert _hits(ix.search("needle")) == [("s.pdf", 1)]
    md.write_bytes(md.read_bytes().replace(b'"page": 2', b'"page": "2"'))
    assert _hits(ix.search("other")) == [("s.pdf", 2)]
    md.write_bytes(md.read_bytes().replace(b'"page": "2"', b'"page": "two"'))
    assert ix.search("needle")["total"] == 0        # not used, and no other search fails


@pytest.mark.parametrize("known", [False, True])
def test_scan_text_that_is_in_use_is_read_later(lib, monkeypatch, known):
    lib.put("s.pdf", "", "")
    ix = lib.open()
    if known:
        _scan_text(lib, "s.pdf", p1="needle")
        assert ix.search("needle")["total"] == 1
    _scan_text(lib, "s.pdf", p1="needle", p2="corrected")
    real = mod.ocr.pdf_texts

    def in_use(*a):
        raise PermissionError("in use")
    monkeypatch.setattr(mod.ocr, "pdf_texts", in_use)
    assert ix.search("needle")["total"] == known    # what is indexed stays until then
    monkeypatch.setattr(mod.ocr, "pdf_texts", real)
    assert ix.search("corrected")["total"] == 1


def test_scan_text_from_a_folder_no_longer_configured_goes(lib, tmp_path):
    lib.put("one/a.pdf", "", "same")
    lib.put("two/a.pdf", "", "same")
    _scan_text(lib, "two/a.pdf", p1="needle")

    def roots(*names):
        (tmp_path / "papers.json").write_text(json.dumps({"roots": [
            {"name": n, "path": str(lib.folder / n)} for n in names]}), encoding="utf-8")
    roots("one", "two")
    assert lib.open().search("needle")["total"] == 1
    roots("one")
    assert lib.open().search("needle")["total"] == 0


@pytest.mark.parametrize("why", ["in use", "folder away"])
def test_a_copy_that_cannot_be_looked_at_does_not_cost_the_scan_text(lib, tmp_path, monkeypatch, why):
    lib.put("two/z.pdf", "", "same")
    md = _scan_text(lib, "two/z.pdf", p1="needle")
    (lib.folder / "one").mkdir()
    (tmp_path / "papers.json").write_text(json.dumps({"roots": [
        {"name": n, "path": str(lib.folder / n)} for n in ("one", "two")]}), encoding="utf-8")
    ix = lib.open()
    assert ix.search("needle")["total"] == 1
    lib.put("one/a.pdf", "", "same")
    if why == "in use":
        real = mod.ocr.pdf_texts

        def in_use(*a):
            raise PermissionError("in use")
        monkeypatch.setattr(mod.ocr, "pdf_texts", in_use)
    else:
        (lib.folder / "two").rename(lib.folder / "away")
    assert ix.search("needle")["total"] == 1
    if why == "in use":
        monkeypatch.setattr(mod.ocr, "pdf_texts", real)
    else:
        (lib.folder / "away").rename(lib.folder / "two")
    r = ix.search("needle")
    assert r["total"] == 1 and r["results"][0]["same_bytes_at"]
    md.unlink()                                     # and it still goes when the text does
    assert ix.search("needle")["total"] == 0
    ix.scan()
    assert not [1 for c in [sqlite3.connect(ix.db_path)] for _ in c.execute(
        "SELECT 1 FROM files WHERE size IS NULL")]  # nothing is left to be read again and again
