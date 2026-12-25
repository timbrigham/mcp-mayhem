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
