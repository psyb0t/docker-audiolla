"""Voice glitch detection: find the robotic glitches a text-to-speech voice makes.

Stateless DSP with no engine slug, like `audio.clip_detect`. Each glitch type has
a detector and a settings dataclass whose defaults are the tuned values:

- `pitch_jump`: a sudden upward jump in pitch, inside one vowel, that is over within
  a moment.
- `rough_pitch`: a vowel that sits well above the usual pitch while its voice periods
  repeat only weakly, at that pitch and at half of it. Tuned on one real example.
- `pitch_step`: a loud vowel whose pitch steps up and stays up. Tuned on one real
  example.

numpy, scipy, soundfile and parselmouth are imported inside the functions that
use them, so the dev image (no ML stack) can import this module for unit tests.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from .audio import AudioConversionError, _run_ffmpeg, write_temp_input

if TYPE_CHECKING:
    import numpy as np

_log = logging.getLogger("audiolla.glitches")

GLITCH_TYPE_PITCH_JUMP = "pitch_jump"
GLITCH_TYPE_ROUGH_PITCH = "rough_pitch"
GLITCH_TYPE_PITCH_STEP = "pitch_step"

WORKING_RATE = 48000

# Pitch track and loudness measurement. These decide how the audio is measured,
# not what counts as a glitch, and the PitchJumpSettings defaults were tuned
# against them.
_PITCH_STEP_SEC = 0.005
_PITCH_REFERENCE_HZ = 100.0
_LOUDNESS_BAND_HZ = (70, 1200)
_LOUDNESS_WINDOW_SEC = 0.015
_LOUDNESS_FLOOR = 1e-10
_JUMP_FINDER_SMALLEST_SEMITONES = 2.5
_JUMP_SIDE_FRAMES = 4
_JUMP_LEVEL_FRAMES = 6

# Vowel shape comparison: two 25 ms windows, 35 ms before and 10 ms after the jump,
# compared as smoothed cepstral envelopes at 10 kHz.
_VOWEL_WINDOW_SEC = 0.025
_VOWEL_BEFORE_SEC = 0.035
_VOWEL_AFTER_SEC = 0.010
_VOWEL_RATE = 10000
_VOWEL_FFT_SIZE = 1024
_VOWEL_RANGE_DB = 60
_VOWEL_SKIP_BINS = 10
_SPECTRUM_FLOOR = 1e-6

# Period pass for glitches only a few voice periods long.
_PERIOD_MIN_COUNT = 12
_PERIOD_MAX_INSIDE = 10
_PERIOD_REFIRE_SEC = 0.05
_MERGE_DISTANCE_SEC = 0.1

# Repeat strength for rough_pitch: normalized correlation of 50 ms windows at 8 kHz,
# every 10 ms. The RoughPitchSettings defaults were tuned against these.
_REPEAT_RATE = 8000
_REPEAT_STEP_SEC = 0.01
_REPEAT_HALF_WINDOW_SEC = 0.025
_REPEAT_RANGE_HZ = (45, 400)
_REPEAT_KEEP_PEAKS = 4
_REPEAT_PAIR_PEAKS = 3
_REPEAT_HALF_TOLERANCE = 0.05
_REPEAT_CLEAN_STRENGTH = 0.75
_REPEAT_LOUD_PERCENTILE = 90
_REPEAT_SILENCE_DB = -40.0
_REPEAT_FLOOR = 1e-6

# pitch_step: the recording's loud level, and how far around the step its own level is
# read. A step that starts within a glitch of another type, or this close to it, is the
# same event.
_STEP_LOUD_PERCENTILE = 95
_STEP_LEVEL_REACH_SEC = 0.03
_SAME_GLITCH_SEC = 0.02

_TIME_DECIMALS = 3
_VALUE_DECIMALS = 2


class VoiceGlitchError(AudioConversionError):
    """A voice glitch request the caller can fix: an unknown type or bad settings."""


@dataclass(frozen=True)
class PitchJumpSettings:
    """Thresholds for `pitch_jump`. Field names match the OpenAPI settings schema."""

    min_jump_semitones: float = 3.6
    max_level_dip_db: float = 6.0
    max_vowel_change_db: float = 7.5
    max_duration_sec: float = 0.1
    max_gap_sec: float = 0.07
    run_split_semitones: float = 1.2
    min_run_sec: float = 0.02
    pitch_floor_hz: float = 65.0
    pitch_ceiling_hz: float = 450.0
    context_periods: int = 4
    max_context_sec: float = 0.14
    vowel_lifter: int = 14
    min_input_sec: float = 0.5


def pitch_jump_settings(values: Mapping[str, Any] | None) -> PitchJumpSettings:
    """Build pitch_jump settings from caller values; omitted or None fields keep defaults.

    Raises VoiceGlitchError when pitch_floor_hz is not below pitch_ceiling_hz.
    """
    given = {key: value for key, value in (values or {}).items() if value is not None}
    settings = PitchJumpSettings(**given)
    if settings.pitch_floor_hz >= settings.pitch_ceiling_hz:
        raise VoiceGlitchError("pitch_floor_hz must be < pitch_ceiling_hz")

    return settings


@dataclass(frozen=True)
class RoughPitchSettings:
    """Thresholds for `rough_pitch`. Field names match the OpenAPI settings schema."""

    min_duration_sec: float = 0.1
    min_raise_semitones: float = 3.9
    max_raise_semitones: float = 9.2
    max_repeat_strength: float = 0.65
    min_repeat_strength: float = 0.22
    max_level_drop_db: float = 10.0
    max_gap_sec: float = 0.04


def rough_pitch_settings(values: Mapping[str, Any] | None) -> RoughPitchSettings:
    """Build rough_pitch settings from caller values; omitted or None fields keep defaults.

    Raises VoiceGlitchError when a lower limit is not below its upper limit.
    """
    given = {key: value for key, value in (values or {}).items() if value is not None}
    settings = RoughPitchSettings(**given)
    if settings.min_raise_semitones >= settings.max_raise_semitones:
        raise VoiceGlitchError("min_raise_semitones must be < max_raise_semitones")
    if settings.min_repeat_strength >= settings.max_repeat_strength:
        raise VoiceGlitchError("min_repeat_strength must be < max_repeat_strength")

    return settings


@dataclass(frozen=True)
class PitchStepSettings:
    """Thresholds for `pitch_step`. Field names match the OpenAPI settings schema."""

    min_jump_semitones: float = 2.5
    min_duration_sec: float = 0.05
    max_level_dip_db: float = 6.0
    max_vowel_change_db: float = 6.0
    max_level_drop_db: float = 7.0
    max_gap_sec: float = 0.07
    pitch_floor_hz: float = 65.0
    pitch_ceiling_hz: float = 450.0
    min_input_sec: float = 0.5


def pitch_step_settings(values: Mapping[str, Any] | None) -> PitchStepSettings:
    """Build pitch_step settings from caller values; omitted or None fields keep defaults.

    Raises VoiceGlitchError when pitch_floor_hz is not below pitch_ceiling_hz.
    """
    given = {key: value for key, value in (values or {}).items() if value is not None}
    settings = PitchStepSettings(**given)
    if settings.pitch_floor_hz >= settings.pitch_ceiling_hz:
        raise VoiceGlitchError("pitch_floor_hz must be < pitch_ceiling_hz")

    return settings


def resolve_types(types: Iterable[str] | None) -> list[str]:
    """Return the glitch types to check: every type for None or empty.

    Raises VoiceGlitchError naming unknown types and the valid ones.
    """
    requested = list(types or [])
    if not requested:
        return list(_DETECTORS)

    unknown = [name for name in requested if name not in _DETECTORS]
    if unknown:
        raise VoiceGlitchError(f"unknown types {unknown}; valid: {sorted(_DETECTORS)}")

    return list(dict.fromkeys(requested))


def find_voice_glitches(
    raw: bytes,
    filename: str,
    types: Iterable[str] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict:
    """Find voice glitches in one recording.

    `settings` maps a type to its settings dataclass; a type left out runs with
    its defaults. Returns `duration_sec`, `checked` (types looked for),
    `settings` (per type, defaults filled in) and `glitches` sorted by
    `start_sec`. Raises VoiceGlitchError for an unknown type and
    AudioConversionError for audio that cannot be decoded.
    """
    checked = resolve_types(types)
    given = settings or {}
    settings_by_type = {
        name: given.get(name) or _DETECTORS[name].settings() for name in checked
    }
    started = time.monotonic()
    _log.info("voice glitch search started", extra={"types": checked, "input_name": filename})

    audio, rate = _decode_mono(raw, filename)
    duration_sec = len(audio) / rate
    found: list[dict] = []
    for name in checked:
        found.extend(_DETECTORS[name].detect(audio, rate, settings_by_type[name]))
    found = _without_repeated_steps(found)
    found.sort(key=lambda glitch: glitch["start_sec"])

    _log.info(
        "voice glitch search finished",
        extra={
            "types": checked,
            "glitches": len(found),
            "audio_duration_sec": round(duration_sec, _TIME_DECIMALS),
            "duration_ms": round((time.monotonic() - started) * 1000),
        },
    )
    return {
        "duration_sec": round(duration_sec, 6),
        "checked": checked,
        "settings": {name: asdict(settings_by_type[name]) for name in checked},
        "glitches": [_rounded(glitch) for glitch in found],
    }


def _without_repeated_steps(found: list[dict]) -> list[dict]:
    """Drop each pitch_step that starts inside a glitch of another type."""
    others = [g for g in found if g["type"] != GLITCH_TYPE_PITCH_STEP]
    steps = [
        g
        for g in found
        if g["type"] == GLITCH_TYPE_PITCH_STEP
        and not any(
            other["start_sec"] - _SAME_GLITCH_SEC
            <= g["start_sec"]
            <= other["end_sec"] + _SAME_GLITCH_SEC
            for other in others
        )
    ]
    return others + steps


def _decode_mono(raw: bytes, filename: str) -> tuple[np.ndarray, int]:
    """Decode any input to mono float64 at WORKING_RATE: channel mean, then polyphase resample."""
    import soundfile as sf
    from scipy.signal import resample_poly

    in_path = write_temp_input(raw, filename)
    wav_fd, wav_path = tempfile.mkstemp(prefix="audiolla-glitches-", suffix=".wav")
    os.close(wav_fd)
    try:
        _run_ffmpeg(["ffmpeg", "-y", "-i", in_path, "-c:a", "pcm_f32le", wav_path])
        audio, rate = sf.read(wav_path, dtype="float64", always_2d=True)
    finally:
        for path in (in_path, wav_path):
            if os.path.exists(path):
                os.unlink(path)

    mono = audio.mean(axis=1)
    if rate != WORKING_RATE:
        mono = resample_poly(mono, WORKING_RATE, rate)

    return mono, WORKING_RATE


def _find_pitch_jumps(
    audio: np.ndarray,
    rate: int,
    settings: PitchJumpSettings,
) -> list[dict]:
    """Pitch jump glitches from the pitch track, plus very short ones from single periods."""
    if len(audio) / rate < settings.min_input_sec:
        _log.debug(
            "recording shorter than min_input_sec, skipped",
            extra={"reason": "short_input", "min_input_sec": settings.min_input_sec},
        )
        return []

    import parselmouth

    try:
        from_track = _tracked_pitch_jumps(audio, rate, settings)
        from_periods = _short_pitch_jumps(audio, rate, settings)
    except parselmouth.PraatError as exc:
        raise AudioConversionError(f"pitch analysis failed: {exc}") from exc

    kept = [
        glitch
        for glitch in from_periods
        if all(
            abs(glitch["start_sec"] - other["start_sec"]) > _MERGE_DISTANCE_SEC
            for other in from_track
        )
    ]
    return from_track + kept


def _glitch(start: float, end: float, semitones: float, vowel_change_db: float) -> dict:
    """A pitch_jump item with unrounded values; `_rounded` shapes it for the response."""
    return {
        "type": GLITCH_TYPE_PITCH_JUMP,
        "start_sec": float(start),
        "end_sec": float(end),
        "semitones": float(semitones),
        "vowel_change_db": float(vowel_change_db),
    }


def _rounded(glitch: dict) -> dict:
    """Round times to milliseconds and measurements to two decimals."""
    return {
        key: round(value, _TIME_DECIMALS if key.endswith("_sec") else _VALUE_DECIMALS)
        if isinstance(value, float)
        else value
        for key, value in glitch.items()
    }


def _tracked_pitch_jumps(
    audio: np.ndarray,
    rate: int,
    settings: PitchJumpSettings,
) -> list[dict]:
    found = []
    for jump in _pitch_jumps(audio, rate, settings):
        if jump["semitones"] < settings.min_jump_semitones:
            continue
        if jump["dip_db"] > settings.max_level_dip_db:
            continue
        if jump["raised_sec"] > settings.max_duration_sec:
            continue
        change = _vowel_change(audio, rate, jump["at"], settings.vowel_lifter)
        if change >= settings.max_vowel_change_db:
            continue
        found.append(_glitch(jump["at"], jump["raised_end"], jump["semitones"], change))

    return found


def _pitch_track(
    audio: np.ndarray,
    rate: int,
    settings: PitchJumpSettings,
) -> tuple[np.ndarray, np.ndarray]:
    """Frame times and pitch in semitones above 100 Hz, NaN where unvoiced."""
    import numpy as np
    import parselmouth

    pitch = parselmouth.Sound(audio, rate).to_pitch_ac(
        time_step=_PITCH_STEP_SEC,
        pitch_floor=settings.pitch_floor_hz,
        pitch_ceiling=settings.pitch_ceiling_hz,
    )
    hertz = pitch.selected_array["frequency"]
    tone = np.where(hertz > 0, 12 * np.log2(np.maximum(hertz, 1) / _PITCH_REFERENCE_HZ), np.nan)
    return pitch.xs(), tone


def _steady_runs(tone: np.ndarray, settings: PitchJumpSettings) -> list[tuple[int, int]]:
    """(first, last) frame of each voiced stretch with no frame-to-frame step over the split."""
    import numpy as np

    runs, start = [], None
    for i, value in enumerate(np.append(tone, np.nan)):
        if start is not None and (
            np.isnan(value) or abs(value - tone[i - 1]) > settings.run_split_semitones
        ):
            runs.append((start, i - 1))
            start = None
        if start is None and not np.isnan(value):
            start = i

    return [run for run in runs if (run[1] - run[0]) * _PITCH_STEP_SEC >= settings.min_run_sec]


def _loudness(audio: np.ndarray, rate: int, times: np.ndarray) -> np.ndarray:
    """Level in dB of the voice band around each time."""
    import numpy as np
    from scipy.signal import butter, sosfiltfilt

    sos = butter(2, list(_LOUDNESS_BAND_HZ), "bandpass", fs=rate, output="sos")
    band = sosfiltfilt(sos, audio)
    half = int(_LOUDNESS_WINDOW_SEC / 2 * rate)
    total = np.concatenate([[0], np.cumsum(band**2)])
    at = np.clip((times * rate).astype(int), half, len(audio) - half - 1)
    return 10 * np.log10((total[at + half] - total[at - half]) / (2 * half) + _LOUDNESS_FLOOR)


def _pitch_jumps(audio: np.ndarray, rate: int, settings: PitchJumpSettings) -> list[dict]:
    """Every jump between two steady runs: its middle, size, dip and the raised run's end."""
    import numpy as np

    times, tone = _pitch_track(audio, rate, settings)
    level = _loudness(audio, rate, times)
    runs = _steady_runs(tone, settings)
    smallest = min(_JUMP_FINDER_SMALLEST_SEMITONES, settings.min_jump_semitones)
    side = _JUMP_SIDE_FRAMES
    found = []
    for (a, b), (c, d) in zip(runs, runs[1:]):
        size = np.median(tone[c : c + side]) - np.median(tone[b - side + 1 : b + 1])
        gap = times[c] - times[b]
        if abs(size) < smallest or gap > settings.max_gap_sec:
            continue
        sides = min(
            level[max(a, b - _JUMP_LEVEL_FRAMES) : b + 1].max(),
            level[c : min(d, c + _JUMP_LEVEL_FRAMES) + 1].max(),
        )
        found.append(
            {
                "at": (times[b] + times[c]) / 2,
                "semitones": size,
                "dip_db": sides - level[b : c + 1].min(),
                "raised_sec": times[d] - times[c],
                "raised_end": times[d],
            }
        )

    return found


def _vowel_change(audio: np.ndarray, rate: int, when: float, lifter: int) -> float:
    """Mean change in the smoothed vowel envelope across `when`, in dB; inf near the edges."""
    import numpy as np
    from scipy.signal import resample_poly

    size = int(_VOWEL_WINDOW_SEC * rate)
    shapes = []
    for start in (int((when - _VOWEL_BEFORE_SEC) * rate), int((when + _VOWEL_AFTER_SEC) * rate)):
        piece = audio[start : start + size]
        if start < 0 or len(piece) < size:
            return float("inf")
        piece = resample_poly(piece, _VOWEL_RATE, rate)
        spectrum = np.abs(np.fft.rfft(piece * np.hanning(len(piece)), _VOWEL_FFT_SIZE))
        log = 20 * np.log10(spectrum + _SPECTRUM_FLOOR)
        cepstrum = np.fft.irfft(np.maximum(log, log.max() - _VOWEL_RANGE_DB))
        cepstrum[lifter:-lifter] = 0
        cepstrum[0] = 0
        shapes.append(np.fft.rfft(cepstrum).real[_VOWEL_SKIP_BINS:])

    return float(np.abs(shapes[0] - shapes[1]).mean())


def _short_pitch_jumps(
    audio: np.ndarray,
    rate: int,
    settings: PitchJumpSettings,
) -> list[dict]:
    """Glitches a few periods long, too short for the pitch track, from single voice periods."""
    import numpy as np
    import parselmouth
    from parselmouth.praat import call

    beats = call(
        parselmouth.Sound(audio, rate),
        "To PointProcess (periodic, cc)",
        settings.pitch_floor_hz,
        settings.pitch_ceiling_hz,
    )
    count = int(call(beats, "Get number of points"))
    at = np.array([call(beats, "Get time from index", i) for i in range(1, count + 1)])
    if len(at) < _PERIOD_MIN_COUNT:
        return []

    sides = settings.context_periods
    length = np.diff(at)
    tone = np.where(
        length < 1 / settings.pitch_floor_hz,
        12 * np.log2(1 / length / _PITCH_REFERENCE_HZ),
        np.nan,
    )
    level = _loudness(audio, rate, at)
    found: list[dict] = []
    for first in range(sides, len(tone) - sides):
        if found and at[first] < found[-1]["start_sec"] + _PERIOD_REFIRE_SEC:
            continue
        glitch = _short_jump_at(first, at, tone, level, settings)
        if glitch is not None:
            found.append(glitch)

    return found


def _short_jump_at(
    first: int,
    at: np.ndarray,
    tone: np.ndarray,
    level: np.ndarray,
    settings: PitchJumpSettings,
) -> dict | None:
    """The shortest raised stretch of periods starting at `first` that counts, or None."""
    import numpy as np

    sides = settings.context_periods
    for last in range(first, min(first + _PERIOD_MAX_INSIDE, len(tone) - sides)):
        inside_sec = at[last + 1] - at[first]
        if inside_sec > settings.max_duration_sec:
            return None
        if at[last + 1 + sides] - at[first - sides] > settings.max_context_sec + inside_sec:
            continue
        before = tone[first - sides : first]
        inside = tone[first : last + 1]
        after = tone[last + 1 : last + 1 + sides]
        too_few_sides = min(np.isfinite(before).sum(), np.isfinite(after).sum()) < sides - 1
        if np.isnan(inside).any() or too_few_sides:
            continue
        left, right = np.nanmedian(before), np.nanmedian(after)
        size = min(np.median(inside) - left, np.median(inside) - right)
        side_level = min(
            np.median(level[first - sides : first]),
            np.median(level[last + 1 : last + 1 + sides]),
        )
        dip = side_level - level[first : last + 1].min()
        is_glitch = (
            size >= settings.min_jump_semitones
            and dip < settings.max_level_dip_db
            and abs(left - right) < settings.min_jump_semitones
        )
        if is_glitch:
            return _glitch(at[first], at[last + 1], size, 0.0)

    return None


@dataclass(frozen=True)
class _RepeatFrame:
    """One 10 ms step: its time, level, and the strongest repeats as (Hz, strength)."""

    at: float
    level_db: float
    peaks: list[tuple[float, float]]


def _find_rough_pitch(
    audio: np.ndarray,
    rate: int,
    settings: RoughPitchSettings,
) -> list[dict]:
    """Stretches well above the usual pitch where the voice repeats only weakly."""
    import numpy as np

    frames = _repeat_frames(audio, rate)
    clean = [f.peaks[0][0] for f in frames if f.peaks and f.peaks[0][1] > _REPEAT_CLEAN_STRENGTH]
    if not clean:
        _log.debug("no clean voice to compare with, skipped", extra={"reason": "no_usual_pitch"})
        return []

    usual_hz = float(np.median(clean))
    loudest = np.percentile([f.level_db for f in frames], _REPEAT_LOUD_PERCENTILE)
    quietest = loudest - settings.max_level_drop_db
    rough = []
    for frame in frames:
        if frame.level_db <= quietest:
            continue
        pair = _rough_pair(frame.peaks, usual_hz, settings)
        if pair is not None:
            rough.append((frame.at, *pair))

    return [
        {
            "type": GLITCH_TYPE_ROUGH_PITCH,
            "start_sec": float(run[0][0]),
            "end_sec": float(run[-1][0] + _REPEAT_STEP_SEC),
            "semitones": float(12 * np.log2(np.median([hz for _, hz, _ in run]) / usual_hz)),
            "repeat_strength": float(np.mean([strength for _, _, strength in run])),
        }
        for run in _rough_runs(rough, settings)
    ]


def _repeat_frames(audio: np.ndarray, rate: int) -> list[_RepeatFrame]:
    """How strongly the sound repeats, and at which rates, around every step."""
    import numpy as np
    from scipy.signal import resample_poly

    audio = resample_poly(audio, _REPEAT_RATE, rate)
    half = int(_REPEAT_HALF_WINDOW_SEC * _REPEAT_RATE)
    low_hz, high_hz = _REPEAT_RANGE_HZ
    shifts = np.arange(_REPEAT_RATE // high_hz, _REPEAT_RATE // low_hz)
    edge = half + int(shifts[-1])
    first = (edge - half - shifts // 2)[:, None] + np.arange(2 * half)
    second = first + shifts[:, None]
    frames = []
    for middle in range(edge, len(audio) - edge, int(_REPEAT_STEP_SEC * _REPEAT_RATE)):
        loudness = np.sqrt((audio[middle - half : middle + half] ** 2).mean())
        level_db = float(20 * np.log10(loudness + _REPEAT_FLOOR))
        at = middle / _REPEAT_RATE
        if level_db < _REPEAT_SILENCE_DB:
            frames.append(_RepeatFrame(at, level_db, []))
            continue
        part = audio[middle - edge : middle + edge]
        a, b = part[first], part[second]
        energy = np.sqrt((a * a).sum(1) * (b * b).sum(1)) + _REPEAT_FLOOR**2
        value = (a * b).sum(1) / energy
        inner = value[1:-1]
        top = np.flatnonzero((inner > value[:-2]) & (inner >= value[2:])) + 1
        top = top[np.argsort(-value[top])][:_REPEAT_KEEP_PEAKS]
        peaks = [(float(_REPEAT_RATE / shifts[i]), float(value[i])) for i in top]
        frames.append(_RepeatFrame(at, level_db, peaks))

    return frames


def _rough_pair(
    peaks: list[tuple[float, float]],
    usual_hz: float,
    settings: RoughPitchSettings,
) -> tuple[float, float] | None:
    """The raised (Hz, strength) that also repeats at half its rate, or None if not rough."""
    if not peaks or peaks[0][1] >= settings.max_repeat_strength:
        return None

    lowest_hz = usual_hz * 2 ** (settings.min_raise_semitones / 12)
    highest_hz = usual_hz * 2 ** (settings.max_raise_semitones / 12)
    strong = [p for p in peaks[:_REPEAT_PAIR_PEAKS] if p[1] > settings.min_repeat_strength]
    for hz, strength in strong:
        if not lowest_hz < hz < highest_hz:
            continue
        if any(abs(hz / (2 * half_hz) - 1) < _REPEAT_HALF_TOLERANCE for half_hz, _ in strong):
            return hz, strength

    return None


def _rough_runs(
    rough: list[tuple[float, float, float]],
    settings: RoughPitchSettings,
) -> list[list[tuple[float, float, float]]]:
    """Group rough steps across short gaps; keep groups with enough rough time in them."""
    tolerance = _REPEAT_STEP_SEC / 2
    runs: list[list[tuple[float, float, float]]] = []
    for step in rough:
        if runs and step[0] - runs[-1][-1][0] <= settings.max_gap_sec + tolerance:
            runs[-1].append(step)
            continue
        runs.append([step])

    needed = settings.min_duration_sec - tolerance
    return [run for run in runs if len(run) * _REPEAT_STEP_SEC >= needed]


def _find_pitch_steps(
    audio: np.ndarray,
    rate: int,
    settings: PitchStepSettings,
) -> list[dict]:
    """Upward steps inside a loud vowel after which the pitch stays up."""
    if len(audio) / rate < settings.min_input_sec:
        _log.debug(
            "recording shorter than min_input_sec, skipped",
            extra={"reason": "short_input", "min_input_sec": settings.min_input_sec},
        )
        return []

    import numpy as np
    import parselmouth

    tracking = PitchJumpSettings(
        min_jump_semitones=settings.min_jump_semitones,
        max_gap_sec=settings.max_gap_sec,
        pitch_floor_hz=settings.pitch_floor_hz,
        pitch_ceiling_hz=settings.pitch_ceiling_hz,
    )
    try:
        times, _ = _pitch_track(audio, rate, tracking)
        jumps = _pitch_jumps(audio, rate, tracking)
    except parselmouth.PraatError as exc:
        raise AudioConversionError(f"pitch analysis failed: {exc}") from exc

    level = _loudness(audio, rate, times)
    quietest = np.percentile(level, _STEP_LOUD_PERCENTILE) - settings.max_level_drop_db
    found = []
    for jump in jumps:
        if jump["semitones"] < settings.min_jump_semitones:
            continue
        if jump["raised_sec"] < settings.min_duration_sec:
            continue
        if jump["dip_db"] > settings.max_level_dip_db:
            continue
        if level[np.abs(times - jump["at"]) < _STEP_LEVEL_REACH_SEC].min() < quietest:
            continue
        change = _vowel_change(audio, rate, jump["at"], tracking.vowel_lifter)
        if change >= settings.max_vowel_change_db:
            continue
        glitch = _glitch(jump["at"], jump["raised_end"], jump["semitones"], change)
        found.append({**glitch, "type": GLITCH_TYPE_PITCH_STEP})

    return found


@dataclass(frozen=True)
class GlitchType:
    """One glitch type: its detector and the settings dataclass it takes."""

    detect: Callable[[Any, int, Any], list[dict]]
    settings: Callable[[], Any]


_DETECTORS: dict[str, GlitchType] = {
    GLITCH_TYPE_PITCH_JUMP: GlitchType(detect=_find_pitch_jumps, settings=PitchJumpSettings),
    GLITCH_TYPE_ROUGH_PITCH: GlitchType(detect=_find_rough_pitch, settings=RoughPitchSettings),
    GLITCH_TYPE_PITCH_STEP: GlitchType(detect=_find_pitch_steps, settings=PitchStepSettings),
}
