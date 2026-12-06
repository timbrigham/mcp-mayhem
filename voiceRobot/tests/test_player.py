"""The player, with a fake synthesiser and a recording sink: order, preemption, pause, skip."""

import threading
import time

import numpy as np
import pytest

from voice_core import player as P

RATE = 1000  # 0.1 s blocks of 100 samples


class FakeSink:
    def __init__(self):
        self.blocks = []
        self.opens = 0
        self.lock = threading.Lock()

    def open(self, rate):
        self.opens += 1

    def write(self, block):
        time.sleep(len(block) / RATE / 4)     # play 4x faster than real time
        with self.lock:
            self.blocks.append(int(block[0]))

    def close(self):
        pass

    def heard(self):
        with self.lock:
            return list(self.blocks)


def make(seconds=0.5):
    """Each sentence's audio is filled with an id, so the sink records WHICH sentence played."""
    ids = {}

    def synth(text, voice, speed):
        n = ids.setdefault(text, len(ids) + 1)
        return np.full(int(RATE * seconds), n, dtype=np.float32), RATE

    sink = FakeSink()
    return P.Player(synth, sink), sink, ids


def wait_for(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def ids_heard(sink, ids):
    rev = {v: k for k, v in ids.items()}
    out = []
    for b in sink.heard():
        if not out or out[-1] != rev[b]:
            out.append(rev[b])
    return out


def test_plays_every_sentence_in_order_then_goes_idle():
    p, sink, ids = make(0.2)
    p.speak(["Alpha one. Alpha two.", "Beta one."], "t")
    assert wait_for(lambda: p.status()["state"] == "idle" and p.spoken_jobs == 1)
    assert ids_heard(sink, ids) == ["Alpha one.", "Alpha two.", "Beta one."]
    p.close()


def test_a_new_reply_preempts_the_old_one():
    p, sink, ids = make(1.0)
    p.speak(["Old one. Old two. Old three."], "a")
    assert wait_for(lambda: len(sink.heard()) >= 2)
    p.speak(["New one."], "b")
    assert wait_for(lambda: p.status()["state"] == "idle")
    heard = ids_heard(sink, ids)
    assert heard[-1] == "New one."
    assert "Old three." not in heard and "Old two." not in heard
    # The cut lands within a block or two, not at the end of the old sentence.
    assert sink.heard().count(ids["Old one."]) < 10
    p.close()


def test_stop_discards_and_repeat_replays_from_the_start():
    p, sink, ids = make(1.0)
    p.speak(["First. Second."], "a")
    assert wait_for(lambda: len(sink.heard()) >= 1)
    assert p.stop() is True
    assert wait_for(lambda: p.status()["state"] == "idle")
    # Allow the one 0.1 s block already handed to the device when stop() landed, then nothing.
    time.sleep(0.15)
    n = len(sink.heard())
    time.sleep(0.3)
    assert len(sink.heard()) == n             # nothing plays after stop
    assert p.repeat_last() is True
    assert wait_for(lambda: p.status()["state"] == "idle" and p.spoken_jobs >= 1, 10)
    assert ids_heard(sink, ids)[-2:] == ["First.", "Second."]
    p.close()


def test_pause_holds_and_resume_continues():
    p, sink, ids = make(1.0)
    p.speak(["Only sentence."], "a")
    assert wait_for(lambda: len(sink.heard()) >= 1)
    assert p.pause() is True
    time.sleep(0.15)
    n = len(sink.heard())
    time.sleep(0.4)
    assert len(sink.heard()) <= n + 1 and p.status()["state"] == "paused"
    assert p.resume() is True
    assert wait_for(lambda: p.status()["state"] == "idle")
    assert len(sink.heard()) == 10            # the whole sentence, none lost, none repeated
    p.close()


def test_skip_moves_to_the_next_paragraph_and_stops_after_the_last():
    p, sink, ids = make(1.0)
    p.speak(["Para zero.", "Para one.", "Para two."], "a")
    assert wait_for(lambda: len(sink.heard()) >= 1)
    assert p.skip() == 1
    assert wait_for(lambda: "Para one." in ids_heard(sink, ids))
    assert p.skip() == 2
    assert wait_for(lambda: "Para two." in ids_heard(sink, ids))
    assert p.skip() is None
    assert wait_for(lambda: p.status()["state"] == "idle")
    assert ids_heard(sink, ids) == ["Para zero.", "Para one.", "Para two."]
    p.close()


def test_controls_on_idle_report_no_change():
    p, _sink, _ids = make()
    assert p.stop() is False and p.pause() is False and p.resume() is False
    assert p.skip() is None and p.repeat_last() is False
    assert p.status()["state"] == "idle"
    p.close()


def test_a_synth_error_is_reported_and_the_rest_still_plays():
    sink = FakeSink()

    def synth(text, voice, speed):
        if "bad" in text:
            raise RuntimeError("boom")
        return np.full(100, 7, dtype=np.float32), RATE

    p = P.Player(synth, sink)
    p.speak(["A bad one. A good one."], "a")
    assert wait_for(lambda: p.status()["state"] == "idle")
    assert p.status()["last_error"]["where"] == "synth" and 7 in sink.heard()
    p.close()


def test_a_device_error_is_reported_not_fatal():
    class Broken(FakeSink):
        def open(self, rate):
            raise OSError("no device")

    p = P.Player(lambda t, v, s: (np.zeros(100, np.float32), RATE), Broken())
    p.speak(["One."], "a")
    assert wait_for(lambda: p.status()["last_error"] is not None)
    assert p.status()["last_error"]["where"] == "audio"
    p.close()
