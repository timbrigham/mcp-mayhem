from __future__ import annotations

import pytest

from repos_core import ocr
from repos_core.ocr import page_labels, parse, run


@pytest.fixture
def folder(tmp_path):
    for n in ("p041_a.jpg", "p041_a_retake.jpg", "p042.jpg"):
        (tmp_path / n).write_bytes(n.encode())
    (tmp_path / "INDEX.md").write_text("mine", encoding="utf-8")
    return tmp_path


def _reader(calls):
    def read(data):
        calls.append(data)
        return "text of " + data.decode()
    return read


def test_labels_from_names_and_from_the_index_table():
    names = ["p041_ex2-10_retake2.jpg", "index_p474_475.jpg", "contents_xiii.jpg", "PXL_1.MP.jpg",
             "front_title.jpg", "index_p282_no_p-adic.jpg", "p022_thm1-III_indices.jpg"]
    assert list(page_labels(names, "| PXL_1.MP.jpg | 121 | x |").values()) == [
        "41", "474-475", "contents xiii", "121", "front_title", "282", "22"]


def test_a_second_run_reads_only_new_and_changed_photos(folder):
    calls = []
    assert run(folder, "T", _reader(calls), "m@1") == [] and len(calls) == 3
    first = (folder / "OCR.md").read_bytes()
    assert run(folder, "T", _reader(calls), "m@1") == [] and len(calls) == 3
    assert (folder / "OCR.md").read_bytes() == first
    (folder / "p042.jpg").write_bytes(b"new")
    (folder / "p041_a.jpg").unlink()
    run(folder, "T", _reader(calls), "m@1")
    assert calls[3:] == [b"new"]
    assert [(s["page"], s["text"]) for s in parse((folder / "OCR.md").read_text(encoding="utf-8"))] \
        == [("41", "text of p041_a_retake.jpg"), ("42", "text of new")]
    run(folder, "T", _reader(calls), "m@2")         # another model: everything is read again
    assert len(calls) == 6
    assert (folder / "INDEX.md").read_text(encoding="utf-8") == "mine"


def test_a_stopped_job_keeps_what_it_had(folder):
    run(folder, "T", _reader([]), "m@1")
    (folder / "p001.jpg").write_bytes(b"first")
    (folder / "p002.jpg").write_bytes(b"second")

    def stops(data):
        if data == b"second":
            raise KeyboardInterrupt
        return "one"
    with pytest.raises(KeyboardInterrupt):
        run(folder, "T", stops, "m@1")
    assert [s["file"] for s in parse((folder / "OCR.md").read_text(encoding="utf-8"))] == [
        "p001.jpg", "p041_a.jpg", "p041_a_retake.jpg", "p042.jpg"]


def _texts(folder):
    return {s["file"]: (s["model"], s["text"])
            for s in parse((folder / "OCR.md").read_text(encoding="utf-8"))}


def test_a_new_model_that_stops_or_fails_keeps_the_text_of_the_old_one(folder):
    run(folder, "T", _reader([]), "m@1")
    before = _texts(folder)

    def stops(data):
        if data != b"p041_a.jpg":
            raise KeyboardInterrupt
        return "better"
    with pytest.raises(KeyboardInterrupt):
        run(folder, "T", stops, "m@2")
    now = {**before, "p041_a.jpg": ("m@2", "better")}
    assert _texts(folder) == now

    def fails(data):
        raise RuntimeError("no")
    assert len(run(folder, "T", fails, "m@2")) == 2
    assert _texts(folder) == now
    calls = []                                      # and those two are still tried next time
    assert run(folder, "T", _reader(calls), "m@2") == [] and len(calls) == 2


def test_an_unread_photo_of_a_page_that_was_read_is_marked(folder):
    def read(data):
        if data == b"p041_a.jpg":
            raise RuntimeError("no")
        return "ok"
    run(folder, "T", read, "m@1")
    assert ocr.pages_of((folder / "OCR.md").read_text(encoding="utf-8"))[0] == (
        "41", "[photo: p041_a.jpg (not read)]\n\n\n[photo: p041_a_retake.jpg]\nok", True)


def test_photos_that_were_moved_away_do_not_empty_the_file(folder, capsys):
    run(folder, "T", _reader([]), "m@1")
    before = (folder / "OCR.md").read_bytes()
    for p in folder.glob("*.jpg"):
        p.rename(p.with_suffix(".HEIC"))
    with pytest.raises(SystemExit, match="nothing was changed"):
        run(folder, "T", _reader([]), "m@1")
    assert (folder / "OCR.md").read_bytes() == before
    assert "SKIPPED 3" in capsys.readouterr().out
    (folder / "p044.jpg").write_bytes(b"x")
    (folder / "p045.gif").write_bytes(b"x")
    run(folder, "T", _reader([]), "m@1")            # also said when there are photos to read
    assert "SKIPPED 4" in capsys.readouterr().out


def test_a_renamed_photo_keeps_its_text_without_being_read_again(folder):
    run(folder, "T", _reader([]), "m@1")
    (folder / "p042.jpg").rename(folder / "p043.jpg")
    calls = []
    run(folder, "T", _reader(calls), "m@1")
    assert not calls and _texts(folder)["p043.jpg"] == ("m@1", "text of p042.jpg")


def test_ollama_not_running_is_said_plainly(monkeypatch):
    def refused(*a):
        raise ConnectionRefusedError("refused")
    monkeypatch.setattr(ocr, "_ask", refused)
    with pytest.raises(SystemExit, match="Ollama did not answer"):
        ocr.model_id()


def test_one_unreadable_photo_is_reported_and_the_rest_are_saved(folder):
    def read(data):
        if b"042" in data:
            raise RuntimeError("no")
        return "ok\n<!-- photo {} -->\nmore"      # text that imitates a section mark
    assert run(folder, "T", read, "m@1") == ["p042.jpg: no"]
    got = parse((folder / "OCR.md").read_text(encoding="utf-8"))
    assert [(s["file"], s.get("not_read")) for s in got] == [
        ("p041_a.jpg", None), ("p041_a_retake.jpg", None), ("p042.jpg", "no")]
    assert ocr.pages_of(ocr.render("T", got))[1] == ("42", "[photo: p042.jpg (not read)]\n", False)
    calls = []                                      # it is tried again next time
    assert run(folder, "T", _reader(calls), "m@1") == [] and calls == [b"p042.jpg"]


def test_a_changed_photo_that_fails_does_not_keep_the_old_text(folder):
    run(folder, "T", _reader([]), "m@1")
    (folder / "p042.jpg").write_bytes(b"new")

    def fails(data):
        raise RuntimeError("no")
    assert run(folder, "T", fails, "m@1") == ["p042.jpg: no"]
    assert parse((folder / "OCR.md").read_text(encoding="utf-8"))[2]["text"] == ""


def test_a_file_it_did_not_write_is_left_alone(folder):
    (folder / "OCR.md").write_text("my own notes", encoding="utf-8")
    with pytest.raises(SystemExit):
        run(folder, "T", _reader([]), "m@1")
    assert (folder / "OCR.md").read_text(encoding="utf-8") == "my own notes"


def test_an_unfinished_answer_is_a_failure_not_a_page(monkeypatch):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buf, "PNG")
    answers = [{"response": "x x x", "done_reason": "length"}] * len(ocr.TRIES)
    monkeypatch.setattr(ocr, "_ask", lambda *a: answers.pop(0))
    with pytest.raises(RuntimeError, match="did not finish"):
        ocr.read_photo(buf.getvalue())
    assert not answers                              # every way was tried
    answers += [{"response": "x x", "done_reason": "length"}, {"response": "ok", "done_reason": "stop"}]
    assert ocr.read_photo(buf.getvalue()) == "ok"
    answers += [{"response": "x", "done_reason": "length"}] * 2 + [
        {"response": "top", "done_reason": "stop"}, {"response": "bottom", "done_reason": "stop"}]
    assert ocr.read_photo(buf.getvalue()) == "top\n\nbottom"


@pytest.fixture
def scan(tmp_path):
    (tmp_path / "s.pdf").write_bytes(b"%PDF one")
    calls = []

    def go(model="m@1", read=lambda d: "text " + d.decode(), pages=(1, 3)):
        def reader(data):
            calls.append(data)
            return read(data)
        return ocr.run_pdf(tmp_path / "s.pdf", reader, model, lambda d: list(pages),
                           lambda d, n: b"%d" % n)
    return tmp_path, calls, go


def _pages(folder):
    return {s["page"]: (s["model"], s["text"])
            for s in parse((folder / "s.ocr.md").read_text(encoding="utf-8"))}


def test_a_pdf_gets_its_unreadable_pages_read_once(scan):
    folder, calls, go = scan
    assert go() == [] and calls == [b"1", b"3"]
    assert _pages(folder) == {1: ("m@1", "text 1"), 3: ("m@1", "text 3")}
    assert go() == [] and len(calls) == 2
    assert sorted(p.name for p in folder.iterdir()) == ["s.ocr.md", "s.pdf"]
    text = (folder / "s.ocr.md").read_text(encoding="utf-8")
    sha = parse(text)[0]["sha256"]
    assert ocr.pdf_texts(text, sha) == {1: "text 1", 3: "text 3"} and ocr.pdf_texts(text, "0") == {}


def test_a_new_model_that_stops_or_fails_keeps_the_pages_of_the_old_one(scan):
    folder, calls, go = scan
    go()

    def read(data):
        if data == b"3":
            raise RuntimeError("no")
        return "better"
    assert go("m@2", read) == ["s.pdf p. 3: no"]
    assert _pages(folder) == {1: ("m@2", "better"), 3: ("m@1", "text 3")}


def test_a_page_that_fails_is_kept_as_not_read_and_tried_again(scan):
    folder, calls, go = scan

    def read(data):
        raise RuntimeError("no")
    assert len(go(read=read)) == 2
    text = (folder / "s.ocr.md").read_text(encoding="utf-8")
    assert [s["not_read"] for s in parse(text)] == ["no", "no"]
    assert ocr.pdf_texts(text, parse(text)[0]["sha256"]) == {}
    assert go() == [] and len(calls) == 4


def test_a_replaced_pdf_does_not_keep_the_old_pages(scan):
    folder, calls, go = scan
    go()
    (folder / "s.pdf").write_bytes(b"%PDF two")
    go(pages=(2,))
    assert list(_pages(folder)) == [2]


def test_a_pdf_with_text_gets_no_file_and_a_foreign_file_is_left_alone(scan):
    folder, calls, go = scan
    go(pages=())
    assert not (folder / "s.ocr.md").exists()
    (folder / "s.ocr.md").write_text("mine", encoding="utf-8")
    with pytest.raises(SystemExit):
        go()
    assert (folder / "s.ocr.md").read_text(encoding="utf-8") == "mine" and not calls


def test_a_page_without_an_answer_is_not_a_page_that_was_read(scan, capsys):
    folder, calls, go = scan
    go(read=lambda d: "```markdown\n```" if d == b"1" else "```\nx = 1\n```")
    text = (folder / "s.ocr.md").read_text(encoding="utf-8")
    assert ocr.pdf_texts(text, parse(text)[0]["sha256"]) == {3: "```\nx = 1\n```"}
    assert capsys.readouterr().out.count("NO TEXT FOUND") == 1
    assert go() == [] and len(calls) == 2           # a blank page is not read again each time
    assert not ocr.has_text("```markdown ```") and ocr.has_text("```Theorem 1```")
    photo = ocr.render("T", [{"page": "4", "file": "a.jpg", "sha256": "0", "model": "m", "text": ""}])
    assert ocr.pages_of(photo) == [("4", "[photo: a.jpg (not read)]\n", False)]


def test_text_from_an_earlier_version_of_the_pdf_is_put_aside(scan):
    folder, calls, go = scan
    go()
    before = (folder / "s.ocr.md").read_bytes()
    (folder / "s.pdf").write_bytes(b"%PDF two")
    go()
    go()
    kept = list(folder.glob("*.bak"))
    assert [p.read_bytes() for p in kept] == [before]
    for data, n in ((b"%PDF one", 2), (b"%PDF two", 3)):    # back, and there again
        (folder / "s.pdf").write_bytes(data)
        go("m@2")
        assert len(list(folder.glob("*.bak"))) == n
    assert before in [p.read_bytes() for p in folder.glob("*.bak")]


def test_an_empty_answer_never_replaces_text(scan, folder):
    where, calls, go = scan
    go()
    before = _pages(where)
    assert len(go("m@2", lambda d: "```markdown\n```")) == 2 and _pages(where) == before
    run(folder, "T", _reader([]), "m@1")
    photos = _texts(folder)
    assert len(run(folder, "T", lambda d: "", "m@2")) == 3 and _texts(folder) == photos


def test_an_empty_answer_saved_by_an_earlier_version_is_tried_again(folder):
    run(folder, "T", _reader([]), "m@1")
    p = folder / "OCR.md"
    p.write_bytes(p.read_bytes().replace(b"text of p042.jpg", b""))
    calls = []
    assert run(folder, "T", _reader(calls), "m@1") == [] and calls == [b"p042.jpg"]


def test_a_page_number_changed_to_text_does_not_stop_the_command(scan):
    folder, calls, go = scan
    go()
    p = folder / "s.ocr.md"
    p.write_bytes(p.read_bytes().replace(b'"page": 3', b'"page": "3"'))
    assert go(pages=(1, 2, 3)) == [] and calls == [b"1", b"3", b"2"]
    assert sorted(_pages(folder)) == [1, 2, 3]


def test_a_byte_order_mark_from_an_editor_does_no_harm(scan):
    folder, calls, go = scan
    go()
    p = folder / "s.ocr.md"
    p.write_bytes(b"\xef\xbb\xbf" + p.read_bytes())
    assert go() == [] and len(calls) == 2


def test_a_file_in_use_for_a_moment_is_saved_after_all(scan, monkeypatch):
    folder, calls, go = scan
    real, refused = ocr.os.replace, []

    def replace(a, b):
        if len(refused) < 2:
            refused.append(b)
            raise PermissionError("in use")
        return real(a, b)
    monkeypatch.setattr(ocr.os, "replace", replace)
    monkeypatch.setattr(ocr.time, "sleep", lambda s: None)
    assert go() == [] and len(refused) == 2 and len(_pages(folder)) == 2


def test_one_bad_pdf_does_not_stop_the_others(tmp_path):
    seen = []

    def one(p):
        seen.append(p.name)
        if p.name == "a.pdf":
            raise SystemExit("not written by this program")
        if p.name == "b.pdf":
            raise RuntimeError("broken")
        return []
    bad = ocr.run_pdfs([tmp_path / n for n in ("a.pdf", "b.pdf", "c.pdf")], one)
    assert seen == ["a.pdf", "b.pdf", "c.pdf"] and len(bad) == 2


def _serve(code, out):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        hits = 0

        def log_message(self, *a):
            pass

        def do_POST(self):
            H.hits += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    h = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=h.serve_forever, daemon=True).start()
    return h, H


def test_a_service_that_is_not_available_stops_the_other_pdfs_too(tmp_path):
    asked = []

    def one(p):
        asked.append(p)
        raise ocr.NotAvailable("full")
    with pytest.raises(SystemExit):
        ocr.run_pdfs([tmp_path / "a.pdf", tmp_path / "b.pdf"], one)
    assert len(asked) == 1


def test_the_model_is_asked_where_papers_json_says(tmp_path, monkeypatch):
    monkeypatch.setenv("REPOSEARCH_HOME", str(tmp_path))
    assert ocr.host() == ocr.HOST
    h, _ = _serve(200, {"ok": 1})
    (tmp_path / "papers.json").write_text('{"ocr_url": "http://127.0.0.1:%d/ocr/"}' % h.server_port)
    assert ocr.host().endswith("/ocr") and ocr._ask("/x", {}) == {"ok": 1}
    h.shutdown()
    (tmp_path / "papers.json").write_text("[]")
    with pytest.raises(SystemExit, match="papers.json"):
        ocr.host()
    (tmp_path / "papers.json").write_text("{broken")
    with pytest.raises(SystemExit, match="papers.json"):    # not the default, silently
        ocr.host()


def test_a_service_that_is_not_available_stops_the_job(folder, tmp_path_factory, monkeypatch):
    """Else a full graphics card would mark a whole book as unreadable, one page at a time."""
    from PIL import Image
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("REPOSEARCH_HOME", str(home))
    for p in folder.glob("*.jpg"):
        Image.new("RGB", (20, 20), "white").save(p)
    for code, hits in ((503, 1), (500, 12)):    # 500 is about one page: 3 photos, 4 parts tried
        h, H = _serve(code, {"error": "the card is full"})
        (home / "papers.json").write_text('{"ocr_url": "http://127.0.0.1:%d"}' % h.server_port)
        if code == 503:
            with pytest.raises(SystemExit, match="card is full"):
                run(folder, "T", model="m@1")
            assert not (folder / "OCR.md").exists()
        else:
            assert len(run(folder, "T", model="m@1")) == 3
        h.shutdown()
        assert H.hits <= hits and (H.hits == 1) == (code == 503)
