"""Singing: move a spoken recording onto a tune, in the voice that spoke it.

Stateless DSP with no engine slug, like `glitches`. The caller sends the words of the
recording with their times and the notes each is sung on. Every word's longest voiced
part is held on its notes and its consonants squeezed around it; the voice is cut
into its pitch periods and laid back down at the spacing each note needs (PSOLA), so
its tone stays its own while its pitch and timing follow the tune.

Request checking and the sung word timings are plain Python. numpy and soundfile are
imported inside the functions that use them, so the dev image (no ML stack) can
import this module for unit tests.
"""

from __future__ import annotations

import logging
import math
import os
import tempfile
import time
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .audio import AudioConversionError, _run_ffmpeg, encode_audio, write_temp_input

if TYPE_CHECKING:
    import numpy as np

_log = logging.getLogger("audiolla.sing")

# The longest output one request may ask for, tail included.
MAX_SUNG_SEC = 600.0

# Pitch tracking. A frame is voiced when its best repeat is this strong against
# itself; a frame quieter than QUIET of the loudest sample is left unvoiced.
_FRAME_SEC = 0.01
_WINDOW_SEC = 0.04
_VOICED = 0.45
_QUIET = 0.02
# A wave also repeats at every multiple of its period: the first lag this close to
# the best one is taken, so the track does not drop an octave.
_AS_GOOD = 0.9
# A frame more than this far from the recording's median pitch has jumped an octave.
_OCTAVE_FOLD = 1.7

# Between voiced parts, grains are this far apart in the source and in the output.
_HOP_UNVOICED_SEC = 0.005
# The consonants of a sung word take at most this share of its time.
_EDGE_SHARE = 0.45
# Vibrato fades in over this long once it starts.
_VIBRATO_FADE_SEC = 0.3
# Fade at both ends of the output, so it starts and stops without a click.
_FADE_SEC = 0.012

_A4_HZ = 440.0
_A4 = 69


class SingError(AudioConversionError):
    """A sing request the caller can fix: bad word times, too long a song, no voice."""


@dataclass(frozen=True)
class Note:
    pitch: float
    beats: float


@dataclass(frozen=True)
class Word:
    text: str
    start_sec: float
    end_sec: float
    notes: tuple[Note, ...]

    @property
    def beats(self) -> float:
        return sum(note.beats for note in self.notes)


@dataclass(frozen=True)
class Tune:
    """Everything needed to sing one recording, checked by `make_tune`."""

    bpm: float
    words: tuple[Word, ...]
    tail_beats: float = 0.0
    glide_sec: float = 0.07
    vibrato_hz: float = 5.4
    vibrato_cents: float = 32.0
    vibrato_after_sec: float = 0.28
    pitch_floor_hz: float = 70.0
    pitch_ceiling_hz: float = 330.0

    @property
    def beat_sec(self) -> float:
        return 60.0 / self.bpm

    @property
    def sung_sec(self) -> float:
        """Length of the sung words, without the tail."""
        return sum(word.beats for word in self.words) * self.beat_sec

    @property
    def duration_sec(self) -> float:
        return self.sung_sec + self.tail_beats * self.beat_sec


def make_tune(
    *,
    bpm: float,
    words: Sequence[Mapping[str, Any]],
    tail_beats: float = 0.0,
    glide_sec: float = 0.07,
    vibrato_hz: float = 5.4,
    vibrato_cents: float = 32.0,
    vibrato_after_sec: float = 0.28,
    hard_tune: bool = False,
    pitch_floor_hz: float = 70.0,
    pitch_ceiling_hz: float = 330.0,
) -> Tune:
    """Check a request and build its Tune. Ranges of single fields are the schema's job;
    this checks what needs more than one field. Raises SingError."""
    if not words:
        raise SingError("words is empty; send at least one word with its notes")
    if pitch_floor_hz >= pitch_ceiling_hz:
        raise SingError(
            f"pitch_floor_hz ({pitch_floor_hz}) must be below "
            f"pitch_ceiling_hz ({pitch_ceiling_hz})"
        )
    checked: list[Word] = []
    for index, word in enumerate(words):
        start, end = float(word["start_sec"]), float(word["end_sec"])
        if end <= start:
            raise SingError(
                f"word {index} ends at {end} s, not after its start at {start} s"
            )
        if checked and start < checked[-1].start_sec:
            raise SingError(
                f"word {index} starts at {start} s, before word {index - 1} at "
                f"{checked[-1].start_sec} s; send the words in the order they are spoken"
            )
        notes = tuple(
            Note(float(note["pitch"]), float(note["beats"])) for note in word["notes"]
        )
        if not notes:
            raise SingError(f"word {index} has no notes")
        checked.append(Word(str(word.get("text") or ""), start, end, notes))
    tune = Tune(
        bpm=float(bpm),
        words=tuple(checked),
        tail_beats=float(tail_beats),
        glide_sec=0.0 if hard_tune else float(glide_sec),
        vibrato_hz=float(vibrato_hz),
        vibrato_cents=0.0 if hard_tune else float(vibrato_cents),
        vibrato_after_sec=float(vibrato_after_sec),
        pitch_floor_hz=float(pitch_floor_hz),
        pitch_ceiling_hz=float(pitch_ceiling_hz),
    )
    if tune.duration_sec > MAX_SUNG_SEC:
        raise SingError(
            f"the song lasts {tune.duration_sec:.1f} s at {tune.bpm} bpm; "
            f"the most one request sings is {MAX_SUNG_SEC:.0f} s"
        )
    return tune


def sung_words(tune: Tune) -> list[dict[str, Any]]:
    """Each word with where it starts and ends in the sung output."""
    timed, at = [], 0.0
    for word in tune.words:
        end = at + word.beats * tune.beat_sec
        timed.append({"text": word.text, "start_sec": round(at, 3), "end_sec": round(end, 3)})
        at = end
    return timed


class _Melody:
    """The pitch in Hz sung at any moment: glided into each note, then vibrato."""

    def __init__(self, tune: Tune) -> None:
        self._tune = tune
        self._starts: list[float] = []
        self._pitches: list[float] = []
        at = 0.0
        for word in tune.words:
            for note in word.notes:
                self._starts.append(at)
                self._pitches.append(note.pitch)
                at += note.beats * tune.beat_sec

    def hertz_at(self, time_sec: float) -> float:
        tune = self._tune
        index = max(0, bisect_right(self._starts, time_sec) - 1)
        since = time_sec - self._starts[index]
        sung = self._pitches[index]
        if index > 0 and since < tune.glide_sec:
            before = self._pitches[index - 1]
            ease = 0.5 - 0.5 * math.cos(math.pi * since / tune.glide_sec)
            sung = before + (sung - before) * ease
        if tune.vibrato_cents > 0:
            depth = min(1.0, max(0.0, since - tune.vibrato_after_sec) / _VIBRATO_FADE_SEC)
            shake = math.sin(2 * math.pi * tune.vibrato_hz * since) * depth
            sung += shake * tune.vibrato_cents / 100
        return _A4_HZ * 2 ** ((sung - _A4) / 12)


def sing_audio(
    raw: bytes, filename: str, tune: Tune, output_format: str = "wav"
) -> tuple[bytes, dict[str, Any]]:
    """Sing a recording on its tune. Returns the encoded audio and the result fields
    (duration_sec and words). Word times are clipped to the recording: a start before
    0 becomes 0 (transcribers often start the first word of a cut line before the cut),
    an end past the recording becomes its length. Raises SingError for word times past
    the end of the recording or a recording with no voice in it."""
    import numpy as np
    import soundfile as sf

    started = time.perf_counter()
    samples, rate = _decode_mono(raw, filename)
    recording_sec = len(samples) / rate
    for index, word in enumerate(tune.words):
        if word.start_sec >= recording_sec:
            raise SingError(
                f"word {index} starts at {word.start_sec} s, after the recording ends "
                f"at {recording_sec:.3f} s"
            )
    words = tuple(
        Word(w.text, max(0.0, w.start_sec), min(w.end_sec, recording_sec), w.notes)
        for w in tune.words
    )
    tune = replace(tune, words=words)

    sung = _sing(samples, rate, tune)
    tail = np.zeros(int(round(tune.tail_beats * tune.beat_sec * rate)))
    out = np.concatenate([sung, tail]).astype(np.float32)

    wav_fd, wav_path = tempfile.mkstemp(prefix="audiolla-sing-out-", suffix=".wav")
    os.close(wav_fd)
    try:
        sf.write(wav_path, out, rate, subtype="FLOAT")
        data, _ = encode_audio(wav_path, output_format)
    finally:
        os.unlink(wav_path)
    _log.info(
        "sung",
        extra={
            "words": len(tune.words),
            "duration_sec": round(len(out) / rate, 3),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        },
    )
    return data, {"duration_sec": round(len(out) / rate, 3), "words": sung_words(tune)}


def _decode_mono(raw: bytes, filename: str) -> tuple[np.ndarray, int]:
    """Decode any input to mono float64 at its own sample rate."""
    import soundfile as sf

    in_path = write_temp_input(raw, filename)
    wav_fd, wav_path = tempfile.mkstemp(prefix="audiolla-sing-", suffix=".wav")
    os.close(wav_fd)
    try:
        _run_ffmpeg(["ffmpeg", "-y", "-i", in_path, "-ac", "1", "-c:a", "pcm_f32le", wav_path])
        audio, rate = sf.read(wav_path, dtype="float64", always_2d=True)
    finally:
        for path in (in_path, wav_path):
            if os.path.exists(path):
                os.unlink(path)
    if not len(audio):
        raise SingError("the recording has no samples")
    return audio[:, 0], int(rate)


def _pitch_track(samples: np.ndarray, rate: int, tune: Tune) -> np.ndarray:
    """The pitch in Hz of every frame, 0 where the voice has none."""
    import numpy as np

    size, hop = int(_WINDOW_SEC * rate), int(_FRAME_SEC * rate)
    shortest = max(1, int(rate / tune.pitch_ceiling_hz))
    longest = min(size - 1, int(rate / tune.pitch_floor_hz))
    padded = np.pad(samples, (size // 2, size))
    loudest = float(np.abs(samples).max()) or 1.0
    shape = np.hanning(size)
    # A window fades long lags, so they are weighed up again.
    window = np.fft.irfft(np.abs(np.fft.rfft(shape, size * 2)) ** 2)[: longest + 1]
    window = np.maximum(window, 1e-9)
    pitches = np.zeros(len(samples) // hop + 1)
    for index in range(len(pitches)):
        frame = padded[index * hop : index * hop + size]
        if np.sqrt((frame**2).mean()) < _QUIET * loudest:
            continue
        frame = (frame - frame.mean()) * shape
        likeness = np.fft.irfft(np.abs(np.fft.rfft(frame, size * 2)) ** 2)[: longest + 1]
        likeness = likeness / window
        if likeness[0] <= 0:
            continue
        lags = likeness[shortest : longest + 1]
        near = np.flatnonzero(lags >= lags.max() * _AS_GOOD)
        run = near[: 1 + int(np.argmax(np.append(np.diff(near) > 1, True)))]
        lag = shortest + int(run[np.argmax(lags[run])])
        if likeness[lag] / likeness[0] >= _VOICED:
            pitches[index] = rate / lag
    return _steady(pitches)


def _steady(pitches: np.ndarray) -> np.ndarray:
    """Fold frames that jumped an octave back, drop lone voiced frames, fill lone gaps."""
    voiced = pitches[pitches > 0]
    if not len(voiced):
        return pitches
    import numpy as np

    middle = float(np.median(voiced))
    folded = pitches.copy()
    folded[folded > middle * _OCTAVE_FOLD] /= 2
    folded[(folded > 0) & (folded < middle / _OCTAVE_FOLD)] *= 2
    for index in range(1, len(folded) - 1):
        around = folded[index - 1], folded[index + 1]
        if folded[index] and not any(around):
            folded[index] = 0
        if not folded[index] and all(around):
            folded[index] = sum(around) / 2
    return folded


def _pulses(samples: np.ndarray, pitches: np.ndarray, rate: int) -> np.ndarray:
    """Where each pitch pulse is; between voiced parts, one every few ms."""
    import numpy as np

    marks: list[int] = []
    at = 0
    while at < len(samples):
        pitch = pitches[min(len(pitches) - 1, round(at / rate / _FRAME_SEC))]
        if not pitch:
            marks.append(at)
            at += max(1, int(_HOP_UNVOICED_SEC * rate))
            continue
        period = rate / pitch
        reach = int(period * 0.3)
        first = max(0, at - reach)
        peak = first + int(np.argmax(samples[first : at + reach + 1]))
        if marks and peak - marks[-1] < period * 0.5:
            peak = at
        marks.append(peak)
        at = peak + max(1, int(period))
    return np.array(sorted(set(marks)))


def _voiced_core(pitches: np.ndarray, start: float, end: float) -> tuple[float, float]:
    """The longest voiced run of a word: what a singer holds."""
    first, last = round(start / _FRAME_SEC), round(end / _FRAME_SEC)
    best, begun = (0, 0), None
    for index in range(first, last + 1):
        is_voiced = index < min(last, len(pitches)) and pitches[index] > 0
        if is_voiced and begun is None:
            begun = index
        if not is_voiced and begun is not None:
            if index - begun > best[1] - best[0]:
                best = (begun, index)
            begun = None
    if best == (0, 0):
        return start, end
    return max(start, best[0] * _FRAME_SEC), min(end, best[1] * _FRAME_SEC)


def _time_map(pitches: np.ndarray, tune: Tune) -> tuple[list[float], list[float]]:
    """Matching times in the song and in the speech."""
    sung, spoken = [0.0], [tune.words[0].start_sec]
    at = 0.0
    for word in tune.words:
        lasts = word.beats * tune.beat_sec
        core = _voiced_core(pitches, word.start_sec, word.end_sec)
        head, tail = core[0] - word.start_sec, word.end_sec - core[1]
        squeeze = min(1.0, lasts * _EDGE_SHARE / max(1e-6, head + tail))
        for song_time, speech_time in (
            (at + 1e-4, word.start_sec),
            (at + head * squeeze, core[0]),
            (at + lasts - tail * squeeze, core[1]),
            (at + lasts, word.end_sec),
        ):
            sung.append(max(song_time, sung[-1] + 1e-6))
            spoken.append(max(speech_time, spoken[-1]))
        at += lasts
    return sung, spoken


def _nearest(marks: np.ndarray, sample: float) -> int:
    """The pulse mark closest to a sample position; marks are sorted."""
    import numpy as np

    index = int(np.searchsorted(marks, sample))
    if index == 0:
        return int(marks[0])
    if index == len(marks):
        return int(marks[-1])
    before, after = int(marks[index - 1]), int(marks[index])
    return before if sample - before <= after - sample else after


def _sing(samples: np.ndarray, rate: int, tune: Tune) -> np.ndarray:
    """The speech moved onto the notes, one pitch pulse after another."""
    import numpy as np

    pitches = _pitch_track(samples, rate, tune)
    if not (pitches > 0).any():
        raise SingError(
            "found no voiced speech in the recording between pitch_floor_hz "
            f"({tune.pitch_floor_hz}) and pitch_ceiling_hz ({tune.pitch_ceiling_hz})"
        )
    marks = _pulses(samples, pitches, rate)
    sung, spoken = _time_map(pitches, tune)
    melody = _Melody(tune)
    seconds = tune.sung_sec
    longest = int(rate / tune.pitch_floor_hz)
    unvoiced_hop = max(1, int(_HOP_UNVOICED_SEC * rate))
    out = np.zeros(int(seconds * rate) + longest * 4)
    weight = np.zeros_like(out)
    at = 0.0
    while at < seconds:
        source = float(np.interp(at, sung, spoken))
        pitch = pitches[min(len(pitches) - 1, round(source / _FRAME_SEC))]
        nearest = _nearest(marks, source * rate)
        period = int(rate / pitch) if pitch else unvoiced_hop
        grain = np.zeros(period * 2)
        first, last = nearest - period, nearest + period
        inside = slice(max(0, first), min(len(samples), last))
        grain[inside.start - first : inside.stop - first] = samples[inside]
        shape = np.hanning(period * 2)
        place = int(at * rate) + longest - period
        if place >= 0:
            out[place : place + period * 2] += grain * shape
            weight[place : place + period * 2] += shape
        at += 1 / melody.hertz_at(at) if pitch else _HOP_UNVOICED_SEC
    # Pulses set closer than they were spoken pile up; even them out.
    out /= np.maximum(weight, 1.0)
    out = out[longest : longest + int(seconds * rate)]
    fade = min(int(_FADE_SEC * rate), len(out) // 2)
    if fade:
        out[:fade] *= np.linspace(0, 1, fade)
        out[-fade:] *= np.linspace(1, 0, fade)
    return out
