"""Route tests for POST /v1/midi/compose, /v1/midi/generate and /v1/midi/drum.

The compose engine is the real one (mido only); the FluidSynth render engine is a mock.
"""

from __future__ import annotations

import asyncio
import io
from unittest.mock import AsyncMock, MagicMock

import httpx
import mido
import pytest

from audiolla import server
from audiolla.engines.midi_compose import MidiComposeEngine
from audiolla.jobs import JobQueue
from audiolla.schema._generated import JobAcceptedResponse, JobRecord

_SCORE = {
    "tempo_bpm": 90,
    "time_signature": [3, 4],
    "key_signature": "Am",
    "tracks": [
        {
            "name": "Lead",
            "program": 40,
            "notes": [
                {"pitch": 57, "duration_beats": 1},
                {"pitch": 60, "start_beats": 1, "duration_beats": 2, "velocity": 80},
            ],
        }
    ],
}
_DRUMS = {
    "tempo_bpm": 100,
    "steps": 4,
    "bars": 2,
    "pattern": {"kick": [1, 0, 0, 0], "snare": [0, 0, 90, 0]},
}


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    compose = MidiComposeEngine(slug="midi-compose", entry={"executor": "midi_compose"})
    render = MagicMock()
    render.render = AsyncMock(return_value=b"RIFFaudio")
    queue = JobQueue()
    monkeypatch.setattr(server.config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(server, "JOB_QUEUE", queue)
    monkeypatch.setattr(server, "ENGINES", {"midi-compose": compose, "midi-render": render})
    transport = httpx.ASGITransport(app=server.app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    return client, render, queue, tmp_path / "files"


def _midi(path) -> mido.MidiFile:
    return mido.MidiFile(file=io.BytesIO(path.read_bytes()))


def _notes(track: mido.MidiTrack) -> list[tuple[int, int, int]]:
    """(absolute tick, note, velocity) of every note_on."""
    found, tick = [], 0
    for message in track:
        tick += message.time
        if message.type == "note_on":
            found.append((tick, message.note, message.velocity))
    return found


async def test_compose_writes_the_score_from_the_body(app_client):
    client, _, _, files = app_client
    async with client:
        response = await client.post(
            "/v1/midi/compose", json={**_SCORE, "output_path": "midi/song.mid"}
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["path"] == "midi/song.mid"
    assert body["engine"] == "midi-compose"
    assert body["size"] == (files / "midi" / "song.mid").stat().st_size
    song = _midi(files / "midi" / "song.mid")
    meta = {message.type: message for message in song.tracks[0]}
    assert round(mido.tempo2bpm(meta["set_tempo"].tempo)) == 90
    assert (meta["time_signature"].numerator, meta["time_signature"].denominator) == (3, 4)
    assert meta["key_signature"].key == "Am"
    lead = song.tracks[1]
    assert lead.name == "Lead"
    assert [m.program for m in lead if m.type == "program_change"] == [40]
    assert _notes(lead) == [(0, 57, 100), (480, 60, 80)]


async def test_generate_renders_the_score_with_the_body_settings(app_client):
    client, render, _, files = app_client
    body = {
        **_SCORE,
        "output_path": "audio/song.mp3",
        "output_format": "mp3",
        "gain": 0.8,
        "samplerate": 48000,
        "soundfont_path": "fonts/piano.sf2",
    }
    async with client:
        response = await client.post("/v1/midi/generate", json=body)

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["path"] == "audio/song.mp3"
    assert result["output_format"] == "mp3"
    assert result["midi_size"] > 0
    assert (files / "audio" / "song.mp3").read_bytes() == b"RIFFaudio"
    midi_bytes, filename = render.render.call_args.args
    assert midi_bytes.startswith(b"MThd")
    assert filename == "composed.mid"
    assert render.render.call_args.kwargs == {
        "soundfont_path": "fonts/piano.sf2",
        "soundfont": None,
        "channel_soundfonts": {},
        "output_format": "mp3",
        "gain": 0.8,
        "samplerate": 48000,
    }
    assert result["soundfont"] is None


async def test_generate_passes_named_and_per_channel_soundfonts(app_client):
    client, render, _, _ = app_client
    body = {
        **_SCORE,
        "output_path": "audio/song.wav",
        "soundfont": "fluidr3-gm",
        "channel_soundfonts": {"0": "vsco2-ce", "9": "musescore-general"},
    }
    async with client:
        response = await client.post("/v1/midi/generate", json=body)

    assert response.status_code == 200, response.text
    assert response.json()["soundfont"] == "fluidr3-gm"
    kwargs = render.render.call_args.kwargs
    assert kwargs["soundfont"] == "fluidr3-gm"
    assert kwargs["channel_soundfonts"] == {0: "vsco2-ce", 9: "musescore-general"}


async def test_generate_reports_the_default_soundfont(app_client):
    client, _, _, _ = app_client
    async with client:
        response = await client.post(
            "/v1/midi/generate", json={**_SCORE, "output_path": "audio/song.wav"}
        )

    assert response.status_code == 200, response.text
    assert response.json()["soundfont"] == "musescore-general"


@pytest.mark.parametrize("key", ["16", "-1", "drums", ""])
async def test_generate_rejects_a_bad_channel_key(app_client, key):
    client, render, _, _ = app_client
    body = {**_SCORE, "output_path": "a.wav", "channel_soundfonts": {key: "vsco2-ce"}}
    async with client:
        response = await client.post("/v1/midi/generate", json=body)

    assert response.status_code == 400
    assert "channel_soundfonts" in response.json()["detail"]
    render.render.assert_not_called()


async def test_soundfonts_lists_the_registry(app_client):
    client, _, _, _ = app_client
    async with client:
        response = await client.get("/v1/soundfonts")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["default"] == "musescore-general"
    fonts = {f["name"]: f for f in body["soundfonts"]}
    assert {"musescore-general", "fluidr3-gm", "generaluser-gs", "vsco2-ce", "sonatina",
            "salamander-piano"} <= set(fonts)
    assert fonts["vsco2-ce"]["type"] == "sfz"
    assert fonts["vsco2-ce"]["source"] == "download"
    assert fonts["vsco2-ce"]["drums"] is True
    assert 40 in fonts["vsco2-ce"]["programs"]
    assert fonts["musescore-general"]["programs"] is None
    assert fonts["salamander-piano"]["programs"] == list(range(8))


async def test_catalog_lists_the_soundfonts_route(app_client):
    client, _, _, _ = app_client
    async with client:
        response = await client.get("/v1/catalog")

    paths = [e["path"] for c in response.json()["categories"] for e in c["endpoints"]]
    assert "/v1/soundfonts" in paths


async def test_drum_writes_the_pattern_from_the_body(app_client):
    client, _, _, files = app_client
    async with client:
        response = await client.post(
            "/v1/midi/drum", json={**_DRUMS, "output_path": "midi/beat.mid"}
        )

    assert response.status_code == 200, response.text
    assert response.json()["size"] == (files / "midi" / "beat.mid").stat().st_size
    drums = _midi(files / "midi" / "beat.mid").tracks[1]
    # Four steps in a bar of four beats: one beat (480 ticks) per step, two bars.
    assert _notes(drums) == [(0, 36, 100), (960, 38, 90), (1920, 36, 100), (2880, 38, 90)]


@pytest.mark.parametrize(
    "endpoint, body",
    [
        ("/v1/midi/compose", _SCORE),
        ("/v1/midi/generate", _SCORE),
        ("/v1/midi/drum", _DRUMS),
    ],
)
async def test_output_in_the_query_string_is_no_longer_read(app_client, endpoint, body):
    client, _, _, _ = app_client
    async with client:
        response = await client.post(
            endpoint, params={"output_path": "midi/old.mid"}, json=body
        )

    assert response.status_code == 400
    assert "output_path" in response.json()["detail"]


@pytest.mark.parametrize(
    "endpoint, body",
    [
        ("/v1/midi/compose", {**_SCORE, "tracks": []}),
        ("/v1/midi/compose", {**_SCORE, "tempo_bpm": 0}),
        ("/v1/midi/compose", {"tracks": [{"notes": [{"pitch": 128, "duration_beats": 1}]}]}),
        ("/v1/midi/compose", {"tracks": [{"notes": [{"pitch": 60}]}]}),
        ("/v1/midi/compose", {**_SCORE, "key_signature": "H"}),
        ("/v1/midi/generate", {**_SCORE, "output_format": "xyz"}),
        ("/v1/midi/drum", {**_DRUMS, "swing": 0.7}),
        ("/v1/midi/drum", {**_DRUMS, "pattern": {"kick": [1, 200]}}),
    ],
)
async def test_bad_bodies_are_422(app_client, endpoint, body):
    client, render, _, files = app_client
    async with client:
        response = await client.post(endpoint, json={**body, "output_path": "midi/x.mid"})

    assert response.status_code == 422, response.text
    render.render.assert_not_called()
    assert not (files / "midi" / "x.mid").exists()


@pytest.mark.parametrize(
    "endpoint, body, detail",
    [
        (
            "/v1/midi/compose",
            {**_SCORE, "time_signature": [4, 3]},
            "time_signature denominator must be 1/2/4/8/16/32, got 3",
        ),
        ("/v1/midi/drum", {**_DRUMS, "pattern": {"gong": [1]}}, "unknown drum instrument 'gong'"),
        ("/v1/midi/drum", {**_DRUMS, "pattern": {}}, "spec.pattern must be a non-empty object"),
    ],
)
async def test_engine_rejections_are_400_with_the_reason(app_client, endpoint, body, detail):
    client, _, _, _ = app_client
    async with client:
        response = await client.post(endpoint, json={**body, "output_path": "midi/x.mid"})

    assert response.status_code == 400
    assert response.json()["detail"].startswith(detail)


async def test_compose_runs_as_a_background_job(app_client):
    client, _, queue, files = app_client
    async with client:
        response = await client.post("/v1/midi/compose", json={**_SCORE, "async_job": True})
        assert response.status_code == 202, response.text
        accepted = JobAcceptedResponse.model_validate(response.json())
        job = await queue.get(str(accepted.job_id))
        assert job is not None
        await asyncio.wait_for(job._task, timeout=2)
        status = await client.get(accepted.status_url)

    result = JobRecord.model_validate(status.json()).result
    assert result["path"] == f"jobs/{accepted.job_id}.mid"
    assert (files / result["path"]).read_bytes().startswith(b"MThd")


async def test_generate_without_a_render_engine_is_404(app_client, monkeypatch):
    client, _, _, _ = app_client
    monkeypatch.setitem(server.ENGINES, "midi-render", None)
    async with client:
        response = await client.post(
            "/v1/midi/generate", json={**_SCORE, "output_path": "audio/song.wav"}
        )

    assert response.status_code == 404
    assert response.json() == {"detail": "midi-compose and midi-render must both be configured"}
