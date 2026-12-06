"""The resident player: one reply at a time, paragraph by paragraph, preemptible.

Two threads, one bounded queue between them:

    synth thread   takes the current job's sentences in order and synthesises each one,
                   putting (generation, paragraph, audio) on `_ready`. Runs at most
                   READY_DEPTH sentences ahead of what is playing.
    play thread    takes from `_ready` and writes the audio to the output in BLOCK_SECONDS
                   slices, checking between slices whether it was stopped, paused,
                   skipped or preempted.

⭐ PREEMPTION IS A GENERATION NUMBER, NOT A FLAG. Every speak/stop/skip bumps `_gen` (skip bumps
only the paragraph floor). Each queued item carries the generation it was made for, and both
threads drop any item whose generation is no longer current. So a new reply needs no
coordination with work in flight: whatever the old reply had queued is discarded wherever it
happens to be, and the cut lands within one BLOCK_SECONDS slice.

The synthesiser and the audio sink are injected, so the tests run without a model or a sound
card. `kokoro_backend()` and `SoundDeviceSink` are the real ones.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional, Protocol

import numpy as np

from voice_core.clean import sentences

BLOCK_SECONDS = 0.1
READY_DEPTH = 3

Synth = Callable[[str, str, float], tuple[np.ndarray, int]]   # (text, voice, speed) -> audio, rate


class Sink(Protocol):
    def open(self, rate: int) -> None: ...
    def write(self, block: np.ndarray) -> None: ...
    def close(self) -> None: ...


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Job:
    paragraphs: list[str]
    source: str
    received_at: str = field(default_factory=_now)


class Player:
    def __init__(self, synth: Synth, sink: Sink, voice: str = "af_heart", speed: float = 1.0):
        self._synth = synth
        self._sink = sink
        self.voice = voice
        self.speed = speed
        self._lock = threading.Condition()
        self._gen = 0
        self._job: Optional[Job] = None       # what is (or was last) being spoken
        self._last: Optional[Job] = None      # the last job that came from a reply, for repeat
        self._para_floor = 0                  # paragraphs below this are skipped
        self._paused = False
        self._playing_para: Optional[int] = None
        self._synth_cursor: Optional[tuple[int, int]] = None
        self._ready: "queue.Queue[tuple[int, int, np.ndarray, int]]" = queue.Queue(READY_DEPTH)
        self.last_error: Optional[dict] = None
        self.spoken_jobs = 0
        self._stop_threads = threading.Event()
        self._threads = [threading.Thread(target=self._synth_loop, daemon=True, name="voice-synth"),
                         threading.Thread(target=self._play_loop, daemon=True, name="voice-play")]
        for t in self._threads:
            t.start()

    # ---- control ------------------------------------------------------------------------

    def speak(self, paragraphs: list[str], source: str, remember: bool = True) -> int:
        """Preempt whatever is playing and speak `paragraphs`. Clears a pause: the pause
        belonged to the reply being replaced. Returns the new generation."""
        job = Job(list(paragraphs), source)
        with self._lock:
            self._gen += 1
            self._job = job
            if remember:
                self._last = job
            self._para_floor = 0
            self._paused = False
            self._synth_cursor = (0, 0)
            self._drain()
            self._lock.notify_all()
            return self._gen

    def stop(self) -> bool:
        with self._lock:
            was = self._active()
            self._gen += 1
            self._job = None
            self._paused = False
            self._synth_cursor = None
            self._drain()
            self._lock.notify_all()
            return was

    def pause(self) -> bool:
        with self._lock:
            changed = not self._paused and self._active()
            self._paused = self._paused or self._active()
            return changed

    def resume(self) -> bool:
        with self._lock:
            changed = self._paused
            self._paused = False
            self._lock.notify_all()
            return changed

    def skip(self) -> Optional[int]:
        """Move to the paragraph after the one playing. Returns the new paragraph index, or
        None when nothing is playing or it was the last paragraph (then it stops)."""
        with self._lock:
            if not self._active():
                return None
            current = self._playing_para if self._playing_para is not None else self._para_floor
            nxt = current + 1
            if self._job is None or nxt >= len(self._job.paragraphs):
                self._gen += 1
                self._job = None
                self._synth_cursor = None
                self._drain()
                self._lock.notify_all()
                return None
            self._para_floor = nxt
            self._synth_cursor = (nxt, 0)
            self._drain()
            self._lock.notify_all()
            return nxt

    def repeat_last(self) -> bool:
        with self._lock:
            last = self._last
        if last is None:
            return False
        self.speak(last.paragraphs, "repeat", remember=False)
        return True

    def status(self) -> dict:
        with self._lock:
            job = self._job
            return {
                "state": ("paused" if self._paused else "speaking") if self._active() else "idle",
                "voice": self.voice,
                "speed": self.speed,
                "paragraph": self._playing_para,
                "paragraphs": len(job.paragraphs) if job else 0,
                "source": job.source if job else None,
                "received_at": job.received_at if job else None,
                "has_last": self._last is not None,
                "spoken_jobs": self.spoken_jobs,
                "last_error": self.last_error,
            }

    def close(self) -> None:
        self._stop_threads.set()
        self.stop()

    # ---- internals ----------------------------------------------------------------------

    def _active(self) -> bool:
        return self._job is not None

    def _drain(self) -> None:
        while True:
            try:
                self._ready.get_nowait()
            except queue.Empty:
                return

    def _next_sentence(self) -> Optional[tuple[int, int, int, str]]:
        """Under the lock: the next (gen, para, idx, text) to synthesise, advancing the cursor."""
        job, cur = self._job, self._synth_cursor
        if job is None or cur is None:
            return None
        para, idx = cur
        para = max(para, self._para_floor)
        while para < len(job.paragraphs):
            parts = sentences(job.paragraphs[para])
            if idx < len(parts):
                self._synth_cursor = (para, idx + 1)
                return self._gen, para, idx, parts[idx]
            para, idx = para + 1, 0
        self._synth_cursor = None              # everything is synthesised
        return None

    def _synth_loop(self) -> None:
        while not self._stop_threads.is_set():
            with self._lock:
                item = self._next_sentence()
                while item is None and not self._stop_threads.is_set():
                    self._lock.wait(0.5)
                    item = self._next_sentence()
                voice, speed = self.voice, self.speed
            if item is None:
                return
            gen, para, _idx, text = item
            try:
                audio, rate = self._synth(text, voice, speed)
            except Exception as exc:  # noqa: BLE001 - a bad sentence must not kill the thread
                self.last_error = {"at": _now(), "where": "synth", "error": repr(exc)}
                continue
            while not self._stop_threads.is_set():
                with self._lock:
                    if gen != self._gen or para < self._para_floor:
                        break                   # preempted or skipped while synthesising
                try:
                    self._ready.put((gen, para, audio, rate), timeout=0.2)
                    break
                except queue.Full:
                    continue

    def _current(self, gen: int, para: int) -> bool:
        return gen == self._gen and para >= self._para_floor and self._job is not None

    def _play_loop(self) -> None:
        open_rate: Optional[int] = None
        while not self._stop_threads.is_set():
            try:
                gen, para, audio, rate = self._ready.get(timeout=0.3)
            except queue.Empty:
                with self._lock:
                    finished = (self._job is not None and self._synth_cursor is None
                                and self._ready.empty())
                    if finished:
                        self._job = None
                        self._playing_para = None
                        self.spoken_jobs += 1
                if open_rate is not None and self._job is None:
                    self._safe(self._sink.close)
                    open_rate = None
                continue
            with self._lock:
                if not self._current(gen, para):
                    continue
                self._playing_para = para
            try:
                if open_rate != rate:
                    if open_rate is not None:
                        self._sink.close()
                    self._sink.open(rate)
                    open_rate = rate
                block = max(1, int(rate * BLOCK_SECONDS))
                for start in range(0, len(audio), block):
                    with self._lock:
                        while self._paused and self._current(gen, para):
                            self._lock.wait(0.2)
                        if not self._current(gen, para):
                            break
                    self._sink.write(audio[start:start + block])
            except Exception as exc:  # noqa: BLE001 - a device error is reported, not fatal
                self.last_error = {"at": _now(), "where": "audio", "error": repr(exc)}
                self._safe(self._sink.close)
                open_rate = None
                time.sleep(0.5)

    def _safe(self, fn) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            self.last_error = {"at": _now(), "where": "audio-close", "error": repr(exc)}


class SoundDeviceSink:
    """Blocking writes to the default output device. Opened per reply, so a device change
    (headphones plugged in) is picked up by the next reply instead of never."""

    def __init__(self, device=None):
        self.device = device
        self._stream = None

    def open(self, rate: int) -> None:
        import sounddevice as sd
        self._stream = sd.OutputStream(samplerate=rate, channels=1, dtype="float32",
                                       device=self.device)
        self._stream.start()

    def write(self, block: np.ndarray) -> None:
        self._stream.write(np.ascontiguousarray(block, dtype=np.float32))

    def close(self) -> None:
        if self._stream is not None:
            stream, self._stream = self._stream, None
            stream.stop()
            stream.close()


def kokoro_backend(model_path: str, voices_path: str, lang: str = "en-us"):
    """Load Kokoro ONCE. Returns (synth, voices)."""
    from kokoro_onnx import Kokoro
    k = Kokoro(model_path, voices_path)
    k.create("Ready.", voice="af_heart")      # warm-up: the first call is ~15x slower

    def synth(text: str, voice: str, speed: float):
        return k.create(text, voice=voice, speed=speed, lang=lang)

    return synth, sorted(k.get_voices())
