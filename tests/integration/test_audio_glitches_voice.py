"""End-to-end tests for ``POST /v1/audio/glitches/voice`` and the glitches_voice MCP tool.

The fixtures are synthetic voiced vowels built in this file with the standard
library: a sum of harmonics of a moving pitch, each weighted by a fixed vowel
envelope, so the vowel shape stays the same while the pitch moves. They are
written under ``.fixtures/`` and staged through ``PUT /v1/files``.
"""

from __future__ import annotations

import math
import random
import secrets
import struct
import wave
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

_ENDPOINT = "/v1/audio/glitches/voice"
_FIXTURES_DIR = Path(__file__).parent / ".fixtures"
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

_RATE = 48000
_BASE_HZ = 120.0
_FORMANTS = ((700.0, 130.0), (1220.0, 70.0), (2600.0, 160.0))
_TOP_HZ = 4000.0
_JUMP_SEMITONES = 7.0
_JUMP_AT_SEC = 1.0
_JUMP_LONG_SEC = 0.06
_TOLERANCE_SEC = 0.02
_STEP_SEMITONES = 3.0
_STEP_LONG_SEC = 0.14
_ROUGH_LONG_SEC = 0.2
_ROUGH_UNEVENNESS = 0.1
_ROUGH_DICE = random.Random(7)
_ROUGH_STEPS = [_ROUGH_DICE.uniform(-_ROUGH_UNEVENNESS, _ROUGH_UNEVENNESS) for _ in range(99)]


def _vowel_weight(hertz: float) -> float:
    """Amplitude of a harmonic under a fixed /a/-like envelope."""
    return sum(1.0 / (1.0 + ((hertz - centre) / width) ** 2) for centre, width in _FORMANTS)


def _vowel(
    seconds: float,
    pitch: Callable[[float], float],
    loud: Callable[[float], float] = lambda t: 1.0,
    rate: int = _RATE,
) -> list[float]:
    """Samples of a vowel whose pitch in Hz and level (0 to 1) follow the given curves."""
    samples, phase = [], 0.0
    for n in range(int(seconds * rate)):
        t = n / rate
        f0 = pitch(t)
        phase += 2 * math.pi * f0 / rate
        value = sum(
            _vowel_weight(k * f0) * math.sin(k * phase) / k
            for k in range(1, int(_TOP_HZ / f0) + 1)
        )
        samples.append(loud(t) * value)
    peak = max(abs(value) for value in samples) or 1.0
    return [0.5 * value / peak for value in samples]


def _write(name: str, channels: list[list[float]], rate: int = _RATE) -> Path:
    path = _FIXTURES_DIR / name
    _FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(len(channels))
        out.setsampwidth(2)
        out.setframerate(rate)
        frames = b"".join(
            struct.pack("<" + "h" * len(channels), *(int(32767 * ch[i]) for ch in channels))
            for i in range(len(channels[0]))
        )
        out.writeframes(frames)
    return path


def _raised(t: float) -> float:
    inside = _JUMP_AT_SEC <= t < _JUMP_AT_SEC + _JUMP_LONG_SEC
    return _BASE_HZ * (2 ** (_JUMP_SEMITONES / 12) if inside else 1.0)


def _stepped(t: float) -> float:
    """A step too small and too long for pitch_jump."""
    inside = _JUMP_AT_SEC <= t < _JUMP_AT_SEC + _STEP_LONG_SEC
    return _BASE_HZ * (2 ** (_STEP_SEMITONES / 12) if inside else 1.0)


def _rough(t: float) -> float:
    """The raised pitch with every voice period a different length."""
    if not _JUMP_AT_SEC <= t < _JUMP_AT_SEC + _ROUGH_LONG_SEC:
        return _BASE_HZ
    top = _BASE_HZ * 2 ** (_JUMP_SEMITONES / 12)
    return top * (1 + _ROUGH_STEPS[int((t - _JUMP_AT_SEC) * top)])


def _glide(t: float) -> float:
    progress = min(max((t - _JUMP_AT_SEC) / 0.4, 0.0), 1.0)
    return _BASE_HZ * 2 ** (_JUMP_SEMITONES * progress / 12)


def _step_after_silence(t: float) -> float:
    return _BASE_HZ * (2 ** (_JUMP_SEMITONES / 12) if t >= _JUMP_AT_SEC else 1.0)


def _silent_gap(t: float) -> float:
    return 0.0 if _JUMP_AT_SEC - 0.1 <= t < _JUMP_AT_SEC else 1.0


@pytest.fixture(scope="module")
def fixtures() -> dict[str, Path]:
    steady = _vowel(2.0, lambda t: _BASE_HZ)
    planted = _vowel(2.0, _raised)
    return {
        "clean": _write("glitch-clean.wav", [steady]),
        "planted": _write("glitch-planted.wav", [planted]),
        "step": _write("glitch-step.wav", [_vowel(2.0, _stepped)]),
        "rough": _write("glitch-rough.wav", [_vowel(2.0, _rough)]),
        "glide": _write("glitch-glide.wav", [_vowel(2.0, _glide)]),
        "silence": _write(
            "glitch-silence.wav", [_vowel(2.0, _step_after_silence, _silent_gap)]
        ),
        "stereo44": _write(
            "glitch-planted-stereo44.wav",
            [_vowel(2.0, _raised, rate=44100)] * 2,
            rate=44100,
        ),
        "short": _write("glitch-short.wav", [_vowel(0.3, _raised)]),
    }


def _stage(client: httpx.Client, path: Path) -> str:
    rel = f"uploads/glitch-{secrets.token_hex(8)}.wav"
    r = client.put(
        f"/v1/files/{rel}",
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert r.status_code in (200, 201), r.text
    return rel


def _find(client: httpx.Client, path: Path, **body: object) -> dict:
    r = client.post(_ENDPOINT, json={"file_path": _stage(client, path), **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_clean_vowel_has_no_glitches(client: httpx.Client, fixtures) -> None:
    body = _find(client, fixtures["clean"])
    assert body["checked"] == ["pitch_jump", "rough_pitch", "pitch_step"]
    assert body["glitches"] == []
    assert body["duration_sec"] == pytest.approx(2.0, abs=0.01)
    assert body["settings"]["pitch_jump"]["min_jump_semitones"] == 3.6


def test_planted_jump_is_found_where_it_was_planted(client: httpx.Client, fixtures) -> None:
    glitches = _find(client, fixtures["planted"])["glitches"]
    assert len(glitches) == 1, glitches
    glitch = glitches[0]
    assert glitch["type"] == "pitch_jump"
    assert glitch["start_sec"] == pytest.approx(_JUMP_AT_SEC, abs=_TOLERANCE_SEC)
    assert glitch["end_sec"] == pytest.approx(
        _JUMP_AT_SEC + _JUMP_LONG_SEC, abs=_TOLERANCE_SEC
    )
    assert glitch["semitones"] == pytest.approx(_JUMP_SEMITONES, abs=1.0)


def test_step_is_found_where_it_was_planted(client: httpx.Client, fixtures) -> None:
    glitches = _find(client, fixtures["step"])["glitches"]
    assert len(glitches) == 1, glitches
    glitch = glitches[0]
    assert glitch["type"] == "pitch_step"
    assert glitch["start_sec"] == pytest.approx(_JUMP_AT_SEC, abs=_TOLERANCE_SEC)
    assert glitch["end_sec"] == pytest.approx(
        _JUMP_AT_SEC + _STEP_LONG_SEC, abs=_TOLERANCE_SEC
    )
    assert glitch["semitones"] == pytest.approx(_STEP_SEMITONES, abs=0.5)


@pytest.mark.parametrize(
    "body",
    [
        {"types": ["pitch_jump", "rough_pitch"]},
        {"pitch_step": {"min_jump_semitones": 4.0}},
        {"pitch_step": {"min_duration_sec": 0.2}},
    ],
)
def test_step_is_left_out_by_type_or_stricter_settings(
    client: httpx.Client, fixtures, body: dict
) -> None:
    assert _find(client, fixtures["step"], **body)["glitches"] == []


def test_rough_vowel_is_found_where_it_was_planted(client: httpx.Client, fixtures) -> None:
    glitches = _find(client, fixtures["rough"])["glitches"]
    assert len(glitches) == 1, glitches
    glitch = glitches[0]
    assert glitch["type"] == "rough_pitch"
    assert glitch["start_sec"] == pytest.approx(_JUMP_AT_SEC, abs=_TOLERANCE_SEC)
    assert glitch["end_sec"] == pytest.approx(
        _JUMP_AT_SEC + _ROUGH_LONG_SEC, abs=_TOLERANCE_SEC
    )
    assert glitch["semitones"] == pytest.approx(_JUMP_SEMITONES, abs=1.0)
    assert 0.22 < glitch["repeat_strength"] < 0.65


@pytest.mark.parametrize(
    "body",
    [
        {"types": ["pitch_jump"]},
        {"types": ["rough_pitch"], "rough_pitch": {"min_duration_sec": 0.3}},
    ],
)
def test_rough_vowel_is_left_out_by_type_or_stricter_settings(
    client: httpx.Client, fixtures, body: dict
) -> None:
    assert _find(client, fixtures["rough"], **body)["glitches"] == []


@pytest.mark.parametrize("name", ["glide", "silence"])
def test_glide_and_jump_after_silence_are_not_glitches(
    client: httpx.Client, fixtures, name: str
) -> None:
    assert _find(client, fixtures[name])["glitches"] == []


def test_stereo_44k_gives_the_same_finding_as_mono_48k(client: httpx.Client, fixtures) -> None:
    mono = _find(client, fixtures["planted"])["glitches"]
    stereo = _find(client, fixtures["stereo44"])["glitches"]
    assert len(stereo) == len(mono) == 1
    assert stereo[0]["start_sec"] == pytest.approx(mono[0]["start_sec"], abs=0.01)


def test_short_input_is_skipped_unless_min_input_sec_allows_it(
    client: httpx.Client, fixtures
) -> None:
    assert _find(client, fixtures["short"])["glitches"] == []
    body = _find(client, fixtures["short"], pitch_jump={"min_input_sec": 0})
    assert body["settings"]["pitch_jump"]["min_input_sec"] == 0


@pytest.mark.parametrize(
    "settings",
    [{"min_jump_semitones": 8.0}, {"max_duration_sec": 0.04}],
)
def test_stricter_settings_hide_the_planted_jump(
    client: httpx.Client, fixtures, settings: dict
) -> None:
    body = _find(client, fixtures["planted"], types=["pitch_jump"], pitch_jump=settings)
    assert body["glitches"] == []
    for key, value in settings.items():
        assert body["settings"]["pitch_jump"][key] == value


def test_bad_settings_and_types_are_rejected(client: httpx.Client, fixtures) -> None:
    rel = _stage(client, fixtures["clean"])
    unknown = client.post(_ENDPOINT, json={"file_path": rel, "types": ["click"]})
    assert unknown.status_code == 400
    assert unknown.json() == {
        "detail": "unknown types ['click']; valid: ['pitch_jump', 'pitch_step', 'rough_pitch']"
    }
    out_of_range = client.post(
        _ENDPOINT, json={"file_path": rel, "pitch_jump": {"min_jump_semitones": 0}}
    )
    assert out_of_range.status_code == 422


def test_mcp_tool_matches_rest(client: httpx.Client, fixtures) -> None:
    rel = _stage(client, fixtures["planted"])
    rest = client.post(_ENDPOINT, json={"file_path": rel}).json()
    r = client.post(
        "/v1/mcp/",
        headers=_MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "glitches_voice", "arguments": {"file_path": rel}},
        },
    )
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result.get("isError") is not True, result
    assert result["structuredContent"] == rest
