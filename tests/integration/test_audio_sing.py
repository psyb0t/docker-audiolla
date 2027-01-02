"""End-to-end tests for ``POST /v1/audio/sing`` and the sing MCP tool.

The fixture is three synthetic spoken "words": voiced vowels built in this file with
the standard library, each drifting in pitch the way speech does, with silence
between them. The test sings them onto fixed notes and measures the pitch of every
sung note with an autocorrelation, also in plain Python. No engine is needed.
"""

from __future__ import annotations

import io
import math
import secrets
import struct
import wave
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

_ENDPOINT = "/v1/audio/sing"
_FIXTURES_DIR = Path(__file__).parent / ".fixtures"
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}

_RATE = 24000
_FORMANTS = ((700.0, 130.0), (1220.0, 70.0), (2600.0, 160.0))
_TOP_HZ = 4000.0
_GAP_SEC = 0.08
_BPM = 90
# Each word: how long it is spoken, its spoken pitch curve, and the notes it is sung on.
_SPOKEN: list[tuple[float, Callable[[float], float], list[tuple[int, float]]]] = [
    (0.35, lambda t: 130 - 20 * t, [(55, 1)]),
    (0.30, lambda t: 140 - 40 * t, [(59, 1)]),
    (0.40, lambda t: 120 + 15 * t, [(62, 0.5), (57, 1.5)]),
]
_CENTS_TOLERANCE = 50


def _vowel_weight(hertz: float) -> float:
    return sum(1.0 / (1.0 + ((hertz - centre) / width) ** 2) for centre, width in _FORMANTS)


def _vowel(seconds: float, pitch: Callable[[float], float]) -> list[float]:
    samples, phase = [], 0.0
    for n in range(int(seconds * _RATE)):
        f0 = pitch(n / _RATE)
        phase += 2 * math.pi * f0 / _RATE
        samples.append(
            sum(
                _vowel_weight(k * f0) * math.sin(k * phase) / k
                for k in range(1, int(_TOP_HZ / f0) + 1)
            )
        )
    peak = max(abs(value) for value in samples) or 1.0
    return [0.5 * value / peak for value in samples]


@pytest.fixture(scope="module")
def speech() -> tuple[Path, list[dict]]:
    """The spoken words as one WAV, and the request words with their times and notes."""
    gap = [0.0] * int(_GAP_SEC * _RATE)
    samples, words = list(gap), []
    for index, (seconds, pitch, notes) in enumerate(_SPOKEN):
        start = len(samples) / _RATE
        samples += _vowel(seconds, pitch)
        words.append(
            {
                "text": f"word{index}",
                "start_sec": round(start, 4),
                "end_sec": round(len(samples) / _RATE, 4),
                "notes": [{"pitch": p, "beats": b} for p, b in notes],
            }
        )
        samples += gap
    path = _FIXTURES_DIR / "sing-speech.wav"
    _FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(_RATE)
        out.writeframes(b"".join(struct.pack("<h", int(32767 * s)) for s in samples))
    return path, words


def _stage(client: httpx.Client, path: Path) -> str:
    rel = f"uploads/sing-{secrets.token_hex(8)}.wav"
    r = client.put(
        f"/v1/files/{rel}",
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert r.status_code in (200, 201), r.text
    return rel


def _read(content: bytes) -> tuple[list[float], int]:
    with wave.open(io.BytesIO(content), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        pcm = wav.readframes(wav.getnframes())
        rate = wav.getframerate()
    return [s[0] / 32768 for s in struct.iter_unpack("<h", pcm)], rate


def _pitch(samples: list[float], rate: int, start: float, end: float) -> float:
    """Median autocorrelation pitch of 40 ms frames between two times.

    A wave repeats at every multiple of its period too, so the first lag that scores
    nearly as well as the best one is the period.
    """
    size = int(0.04 * rate)
    shortest, longest = int(rate / 500), int(rate / 60)
    found = []
    at = int(start * rate)
    while at + size + longest < int(end * rate):
        frame = samples[at : at + size + longest]
        scores = [
            sum(frame[i] * frame[i + lag] for i in range(size))
            for lag in range(shortest, longest)
        ]
        best = max(scores)
        first = next(i for i, score in enumerate(scores) if score >= 0.9 * best)
        while first + 1 < len(scores) and scores[first + 1] > scores[first]:
            first += 1
        found.append(rate / (shortest + first))
        at += size
    found.sort()
    return found[len(found) // 2]


def _sing(client: httpx.Client, speech, **body: object) -> tuple[dict, list[float], int]:
    path, words = speech
    out = f"out/sung-{secrets.token_hex(8)}.wav"
    r = client.post(
        _ENDPOINT,
        json={"file_path": _stage(client, path), "output_path": out, "bpm": _BPM, "words": words, **body},
    )
    assert r.status_code == 200, r.text
    fetched = client.get(f"/v1/files/{out}")
    assert fetched.status_code == 200
    samples, rate = _read(fetched.content)
    return r.json(), samples, rate


@pytest.mark.parametrize("hard_tune", [False, True])
def test_every_note_is_sung_on_pitch(client: httpx.Client, speech, hard_tune: bool) -> None:
    body, samples, rate = _sing(client, speech, hard_tune=hard_tune)

    beat = 60 / _BPM
    at = 0.0
    for _, _, notes in _SPOKEN:
        for pitch, beats in notes:
            length = beats * beat
            want = 440 * 2 ** ((pitch - 69) / 12)
            got = _pitch(samples, rate, at + length * 0.3, at + length * 0.8)
            cents = 1200 * math.log2(got / want)
            assert abs(cents) < _CENTS_TOLERANCE, (pitch, got, want)
            at += length
    assert rate == _RATE


def test_length_and_word_times_follow_the_tempo(client: httpx.Client, speech) -> None:
    body, samples, rate = _sing(client, speech, tail_beats=1)

    beat = 60 / _BPM
    # Four beats of notes and one of tail.
    assert body["duration_sec"] == pytest.approx(5 * beat, abs=0.002)
    assert len(samples) / rate == pytest.approx(body["duration_sec"], abs=0.002)
    assert [w["text"] for w in body["words"]] == ["word0", "word1", "word2"]
    assert [(w["start_sec"], w["end_sec"]) for w in body["words"]] == [
        (0.0, round(beat, 3)),
        (round(beat, 3), round(2 * beat, 3)),
        (round(2 * beat, 3), round(4 * beat, 3)),
    ]
    tail = samples[-int(beat * rate * 0.9) :]
    assert max(abs(s) for s in tail) == 0.0


def test_a_start_before_zero_sings_like_a_start_at_zero(client: httpx.Client, speech) -> None:
    """Transcribers put the first word of a cut line before the cut; that must not
    read pitch from the end of the recording or shift the song."""
    path, words = speech
    _, at_zero, _ = _sing(client, (path, [{**words[0], "start_sec": 0.0}, *words[1:]]))
    _, before_zero, _ = _sing(client, (path, [{**words[0], "start_sec": -0.5}, *words[1:]]))

    assert before_zero == at_zero


def test_a_word_past_the_end_of_the_recording_is_refused(client: httpx.Client, speech) -> None:
    path, words = speech
    late = [*words, {**words[-1], "start_sec": 9.0, "end_sec": 9.5}]
    r = client.post(
        _ENDPOINT,
        json={"file_path": _stage(client, path), "output_path": "out/late.wav", "bpm": _BPM, "words": late},
    )

    assert r.status_code == 400
    assert r.json()["detail"].startswith("word 3 starts at 9.0 s, after the recording ends at")


def test_silence_is_refused_as_no_voice(client: httpx.Client) -> None:
    path = _FIXTURES_DIR / "sing-silence.wav"
    _FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(_RATE)
        out.writeframes(b"\x00\x00" * _RATE)
    r = client.post(
        _ENDPOINT,
        json={
            "file_path": _stage(client, path),
            "output_path": "out/silence.wav",
            "bpm": _BPM,
            "words": [{"start_sec": 0.1, "end_sec": 0.5, "notes": [{"pitch": 60, "beats": 1}]}],
        },
    )

    assert r.status_code == 400
    assert r.json()["detail"].startswith("found no voiced speech in the recording")


def test_mcp_tool_sings_and_returns_the_word_times(client: httpx.Client, speech) -> None:
    path, words = speech
    out = f"out/mcp-sung-{secrets.token_hex(8)}.wav"
    r = client.post(
        "/v1/mcp",
        headers=_MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "sing",
                "arguments": {"file_path": _stage(client, path), "output_path": out, "bpm": _BPM, "words": words},
            },
        },
    )

    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert not result.get("isError"), result
    content = result["structuredContent"]
    assert content["path"] == out
    assert [w["text"] for w in content["words"]] == ["word0", "word1", "word2"]
    assert client.get(f"/v1/files/{out}").status_code == 200
