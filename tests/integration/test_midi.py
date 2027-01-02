"""End-to-end tests for the MIDI compose / render / generate suite.

Covers ``POST /v1/midi/compose``, ``POST /v1/midi/render``,
``POST /v1/midi/generate``. Compose takes a JSON song spec, produces a
Standard MIDI File; render takes a staged MIDI file and produces audio
through fluidsynth (SF2) or sfizz (SFZ); generate is the one-shot
composition that chains compose + render. ``GET /v1/soundfonts`` lists
the named fonts.
"""

from __future__ import annotations

import math
import secrets
import struct

import httpx
import pytest

from .helpers import assert_mp3, assert_midi, assert_wav

pytestmark = pytest.mark.engine("midi-compose", "midi-render")


SPEC = {
    "tempo_bpm": 120,
    "time_signature": [4, 4],
    "tracks": [
        {
            "name": "Lead",
            "program": 0,
            "channel": 0,
            "notes": [
                {"pitch": 60, "start_beats": 0.0, "duration_beats": 0.5, "velocity": 100},
                {"pitch": 64, "start_beats": 0.5, "duration_beats": 0.5, "velocity": 100},
                {"pitch": 67, "start_beats": 1.0, "duration_beats": 0.5, "velocity": 100},
                {"pitch": 72, "start_beats": 1.5, "duration_beats": 0.5, "velocity": 100},
            ],
        },
        {
            "name": "Drums",
            "program": 0,
            "channel": 9,
            "notes": [
                {"pitch": 36, "start_beats": 0.0, "duration_beats": 0.1, "velocity": 110},
                {"pitch": 36, "start_beats": 1.0, "duration_beats": 0.1, "velocity": 110},
                {"pitch": 36, "start_beats": 2.0, "duration_beats": 0.1, "velocity": 110},
                {"pitch": 36, "start_beats": 3.0, "duration_beats": 0.1, "velocity": 110},
            ],
        },
    ],
}


def _stage_composed_midi(client: httpx.Client, dest: str) -> None:
    """Compose the demo SPEC and write the result into ``dest`` under /v1/files."""
    r = client.post("/v1/midi/compose", json={**SPEC, "output_path": dest})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == dest


# ── compose ────────────────────────────────────────────────────────────────


def test_midi_compose_output_path(client: httpx.Client) -> None:
    """compose with output_path stages a real MThd file under /v1/files."""
    dest = f"midi/song-{secrets.token_hex(4)}.mid"
    r = client.post("/v1/midi/compose", json={**SPEC, "output_path": dest})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == dest
    assert body["size"] >= 50

    fetched = client.get(f"/v1/files/{dest}")
    assert fetched.status_code == 200
    assert_midi(fetched.content, min_bytes=50)


def test_midi_compose_bad_pitch_422(client: httpx.Client) -> None:
    """Out-of-range pitch (200) → 422 naming the pitch field."""
    r = client.post(
        "/v1/midi/compose",
        json={
            "output_path": "midi/bad.mid",
            "tempo_bpm": 120,
            "tracks": [{
                "program": 0,
                "channel": 0,
                "notes": [
                    {"pitch": 200, "start_beats": 0, "duration_beats": 1, "velocity": 100}
                ],
            }],
        },
    )
    assert r.status_code == 422, r.text
    assert "pitch" in r.text.lower()


def test_midi_compose_ignores_output_in_the_query_string(client: httpx.Client) -> None:
    """The output goes in the body; a query-string output_path alone is a 400."""
    r = client.post("/v1/midi/compose", params={"output_path": "midi/old.mid"}, json=SPEC)
    assert r.status_code == 400, r.text
    assert "output_path" in r.text


# ── render ────────────────────────────────────────────────────────────────


def test_midi_render_returns_audio(client: httpx.Client) -> None:
    """Compose then render via file_path → staged WAV."""
    src = f"midi/in-{secrets.token_hex(4)}.mid"
    _stage_composed_midi(client, src)
    dest = f"midi/rendered-{secrets.token_hex(4)}.wav"

    r = client.post(
        "/v1/midi/render",
        json={
            "file_path": src,
            "output_format": "wav",
            "output_path": dest,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == dest

    fetched = client.get(f"/v1/files/{dest}")
    assert fetched.status_code == 200
    assert_wav(fetched.content, min_bytes=1000)


def test_midi_render_with_mp3_output(client: httpx.Client) -> None:
    """Render with output_format=mp3 → staged MP3."""
    src = f"midi/in-{secrets.token_hex(4)}.mid"
    _stage_composed_midi(client, src)
    dest = f"midi/rendered-{secrets.token_hex(4)}.mp3"

    r = client.post(
        "/v1/midi/render",
        json={
            "file_path": src,
            "output_format": "mp3",
            "output_path": dest,
        },
    )
    assert r.status_code == 200, r.text

    fetched = client.get(f"/v1/files/{dest}")
    assert fetched.status_code == 200
    assert_mp3(fetched.content)


def _render(client: httpx.Client, src: str, **settings: object) -> httpx.Response:
    dest = f"midi/rendered-{secrets.token_hex(4)}.wav"
    return client.post(
        "/v1/midi/render",
        json={"file_path": src, "output_path": dest, **settings},
    )


def _sine_wav(seconds: float = 1.0, rate: int = 44100, hz: float = 261.63) -> bytes:
    """A mono 16-bit sine at middle C, to use as an SFZ sample."""
    frames = int(seconds * rate)
    pcm = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * hz * i / rate)))
        for i in range(frames)
    )
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    return header + fmt + b"data" + struct.pack("<I", len(pcm)) + pcm


def _put(client: httpx.Client, path: str, data: bytes) -> None:
    r = client.put(
        f"/v1/files/{path}",
        content=data,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert r.status_code in (200, 201), r.text


def test_soundfonts_listing(client: httpx.Client) -> None:
    """Both fonts in the image are installed; MuseScore General is the default."""
    r = client.get("/v1/soundfonts")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["default"] == "musescore-general"
    fonts = {f["name"]: f for f in body["soundfonts"]}
    for name in ("musescore-general", "fluidr3-gm"):
        assert fonts[name]["installed"] is True
        assert fonts[name]["type"] == "sf2"
    assert fonts["vsco2-ce"]["type"] == "sfz"


def test_midi_render_named_soundfont(client: httpx.Client) -> None:
    """A registry name picks the font and the response reports it."""
    src = f"midi/in-{secrets.token_hex(4)}.mid"
    _stage_composed_midi(client, src)
    r = _render(client, src, soundfont="fluidr3-gm")
    assert r.status_code == 200, r.text
    assert r.json()["soundfont"] == "fluidr3-gm"
    assert_wav(client.get(f"/v1/files/{r.json()['path']}").content, min_bytes=1000)


def test_midi_render_channel_soundfonts_split(client: httpx.Client) -> None:
    """Two SF2 fonts on different channels render as separate parts and mix."""
    src = f"midi/in-{secrets.token_hex(4)}.mid"
    _stage_composed_midi(client, src)
    r = _render(client, src, channel_soundfonts={"9": "fluidr3-gm"})
    assert r.status_code == 200, r.text
    assert r.json()["soundfont"] == "musescore-general"
    assert_wav(client.get(f"/v1/files/{r.json()['path']}").content, min_bytes=1000)


def test_midi_render_staged_sfz_plays_through_sfizz(client: httpx.Client) -> None:
    """A staged SFZ instrument with its sample renders through sfizz."""
    lib = f"sfz-{secrets.token_hex(4)}"
    _put(client, f"{lib}/samples/c4.wav", _sine_wav())
    _put(
        client,
        f"{lib}/sine.sfz",
        b"<region> sample=samples/c4.wav pitch_keycenter=60 ampeg_release=0.2\n",
    )
    src = f"midi/in-{secrets.token_hex(4)}.mid"
    _stage_composed_midi(client, src)
    r = _render(client, src, soundfont_path=f"{lib}/sine.sfz")
    assert r.status_code == 200, r.text
    assert_wav(client.get(f"/v1/files/{r.json()['path']}").content, min_bytes=1000)


def test_midi_render_staged_sfz_outside_staging_400(client: httpx.Client) -> None:
    """A staged SFZ file whose sample leaves the staging area is refused."""
    lib = f"sfz-{secrets.token_hex(4)}"
    _put(client, f"{lib}/bad.sfz", b"<region> sample=../../../etc/passwd\n")
    src = f"midi/in-{secrets.token_hex(4)}.mid"
    _stage_composed_midi(client, src)
    r = _render(client, src, soundfont_path=f"{lib}/bad.sfz")
    assert r.status_code == 400, r.text


def test_midi_render_downloaded_sfz_library(client: httpx.Client) -> None:
    """VSCO 2 plays the lead; runs only when the container downloaded it."""
    fonts = {f["name"]: f for f in client.get("/v1/soundfonts").json()["soundfonts"]}
    if not fonts["vsco2-ce"]["installed"]:
        pytest.skip("set AUDIOLLA_SOUNDFONTS_DOWNLOAD=vsco2-ce to run this test")
    src = f"midi/in-{secrets.token_hex(4)}.mid"
    _stage_composed_midi(client, src)
    r = _render(client, src, channel_soundfonts={"0": "vsco2-ce"})
    assert r.status_code == 200, r.text
    assert_wav(client.get(f"/v1/files/{r.json()['path']}").content, min_bytes=1000)


def test_midi_render_non_midi_400(client: httpx.Client) -> None:
    """Render rejects non-MIDI bytes with 400 + MThd in the detail."""
    bogus = f"uploads/not-midi-{secrets.token_hex(4)}.bin"
    put = client.put(
        f"/v1/files/{bogus}",
        content=b"not a midi file at all",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert put.status_code in (200, 201)

    r = client.post(
        "/v1/midi/render",
        json={
            "file_path": bogus,
            "output_path": f"midi/rendered-{secrets.token_hex(4)}.wav",
        },
    )
    assert r.status_code == 400, r.text
    assert "mthd" in r.text.lower()


# ── generate (compose + render in one call) ────────────────────────────────


def test_midi_generate_output_path(client: httpx.Client) -> None:
    """generate with output_path stages a real RIFF/WAVE file."""
    dest = f"midi/generated-{secrets.token_hex(4)}.wav"
    r = client.post(
        "/v1/midi/generate",
        json={**SPEC, "output_format": "wav", "output_path": dest, "samplerate": 48000},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["path"] == dest

    fetched = client.get(f"/v1/files/{dest}")
    assert fetched.status_code == 200
    assert_wav(fetched.content, min_bytes=1000)
