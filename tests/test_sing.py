"""Singing: request checks, sung word timings, the melody, the REST route and the MCP tool.

The singing itself needs numpy and soundfile, which the dev image lacks;
tests/image_smoke.py and tests/integration/test_audio_sing.py run it on real audio.
"""

from __future__ import annotations

import asyncio
import math
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from audiolla import config, server
from audiolla.audio import AudioConversionError
from audiolla.jobs import JobQueue
from audiolla.mcp_server import build_mcp_server
from audiolla.schema._generated import JobAcceptedResponse, JobRecord
from audiolla.sing import MAX_SUNG_SEC, Note, SingError, Tune, Word, _Melody, make_tune, sung_words

_ENDPOINT = "/v1/audio/sing"
_WORDS = [
    {"text": "rain", "start_sec": 0.1, "end_sec": 0.5, "notes": [{"pitch": 67, "beats": 1}]},
    {
        "text": "away",
        "start_sec": 0.5,
        "end_sec": 1.0,
        "notes": [{"pitch": 64, "beats": 0.5}, {"pitch": 62, "beats": 1.5}],
    },
]


def _hz(pitch: float) -> float:
    return 440.0 * 2 ** ((pitch - 69) / 12)


def test_tune_keeps_the_words_and_their_notes_in_order():
    tune = make_tune(bpm=120, words=_WORDS, tail_beats=1)

    assert tune.words == (
        Word("rain", 0.1, 0.5, (Note(67.0, 1.0),)),
        Word("away", 0.5, 1.0, (Note(64.0, 0.5), Note(62.0, 1.5))),
    )
    assert tune.beat_sec == 0.5
    assert tune.sung_sec == 1.5
    assert tune.duration_sec == 2.0


def test_hard_tune_turns_off_glide_and_vibrato():
    tune = make_tune(bpm=120, words=_WORDS, glide_sec=0.2, vibrato_cents=80, hard_tune=True)

    assert (tune.glide_sec, tune.vibrato_cents) == (0.0, 0.0)


def test_a_word_without_text_gets_an_empty_one():
    tune = make_tune(bpm=120, words=[{**_WORDS[0], "text": None}])

    assert tune.words[0].text == ""


@pytest.mark.parametrize(
    "change, message",
    [
        (
            {"words": [{**_WORDS[0], "end_sec": 0.1}]},
            "word 0 ends at 0.1 s, not after its start at 0.1 s",
        ),
        (
            {"words": [_WORDS[1], _WORDS[0]]},
            "word 1 starts at 0.1 s, before word 0 at 0.5 s; "
            "send the words in the order they are spoken",
        ),
        ({"words": [{**_WORDS[0], "notes": []}]}, "word 0 has no notes"),
        ({"words": []}, "words is empty; send at least one word with its notes"),
        (
            {"pitch_floor_hz": 300, "pitch_ceiling_hz": 300},
            "pitch_floor_hz (300) must be below pitch_ceiling_hz (300)",
        ),
        (
            {"bpm": 20, "tail_beats": 198},
            f"the song lasts 603.0 s at 20.0 bpm; the most one request sings is "
            f"{MAX_SUNG_SEC:.0f} s",
        ),
    ],
)
def test_bad_requests_say_what_to_fix(change, message):
    with pytest.raises(SingError) as caught:
        make_tune(**{"bpm": 120, "words": _WORDS, **change})

    assert str(caught.value) == message


def test_sung_words_sit_back_to_back_at_the_tempo():
    assert sung_words(make_tune(bpm=90, words=_WORDS)) == [
        {"text": "rain", "start_sec": 0.0, "end_sec": 0.667},
        {"text": "away", "start_sec": 0.667, "end_sec": 2.0},
    ]


def _melody(**settings) -> _Melody:
    return _Melody(make_tune(bpm=60, words=_WORDS, **settings))


def test_melody_is_on_each_note_after_the_glide():
    melody = _melody(vibrato_cents=0)

    assert melody.hertz_at(0.2) == pytest.approx(_hz(67))
    assert melody.hertz_at(1.2) == pytest.approx(_hz(64))
    assert melody.hertz_at(2.5) == pytest.approx(_hz(62))


def test_melody_glides_from_the_last_note_into_the_next():
    melody = _melody(vibrato_cents=0, glide_sec=0.1)

    assert melody.hertz_at(1.0) == pytest.approx(_hz(67))
    assert melody.hertz_at(1.05) == pytest.approx(_hz(65.5))
    assert melody.hertz_at(1.1) == pytest.approx(_hz(64))


def test_the_first_note_starts_on_pitch():
    assert _melody(vibrato_cents=0, glide_sec=0.1).hertz_at(0.0) == pytest.approx(_hz(67))


def test_hard_tune_jumps_straight_to_the_next_note():
    melody = _melody(hard_tune=True)

    assert melody.hertz_at(0.999) == pytest.approx(_hz(67))
    assert melody.hertz_at(1.0) == pytest.approx(_hz(64))
    assert melody.hertz_at(1.25) == pytest.approx(_hz(64))
    assert melody.hertz_at(1.5) == pytest.approx(_hz(62))


def test_vibrato_starts_late_and_swings_by_its_depth():
    melody = _melody(glide_sec=0, vibrato_hz=5, vibrato_cents=50, vibrato_after_sec=0.2)

    assert melody.hertz_at(0.15) == pytest.approx(_hz(67))
    # Halfway faded in at 0.35 s, at the top of a swing.
    assert melody.hertz_at(0.35) == pytest.approx(_hz(67 + 0.25 * math.sin(2 * math.pi * 1.75)))
    # Fully faded in from 0.5 s: at the top and bottom of a swing.
    assert melody.hertz_at(0.65) == pytest.approx(_hz(67.5))
    assert melody.hertz_at(0.55) == pytest.approx(_hz(66.5))


def test_melody_holds_the_last_note_past_the_end():
    melody = _Melody(Tune(bpm=60, words=(Word("", 0, 1, (Note(60, 1),)),), vibrato_cents=0))

    assert melody.hertz_at(5.0) == pytest.approx(_hz(60))


_RESULT = {"duration_sec": 2.0, "words": sung_words(make_tune(bpm=120, words=_WORDS))}


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    singer = MagicMock(return_value=(b"RIFFsung", _RESULT))
    queue = JobQueue()
    monkeypatch.setattr(server.config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(server, "JOB_QUEUE", queue)
    monkeypatch.setattr(server, "sing_audio", singer)
    monkeypatch.setattr(server, "resolve_input", AsyncMock(return_value=(b"audio", "line.wav")))
    transport = httpx.ASGITransport(app=server.app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    return client, singer, queue, tmp_path / "files"


def _body(**change) -> dict:
    return {"file_path": "line.wav", "output_path": "out/sung.wav", "bpm": 120, "words": _WORDS, **change}


async def test_route_stages_the_song_and_returns_the_word_times(app_client):
    client, singer, _, files = app_client
    async with client:
        response = await client.post(_ENDPOINT, json=_body(tail_beats=1))

    assert response.status_code == 200
    body = response.json()
    assert body["path"] == "out/sung.wav"
    assert body["size"] == len(b"RIFFsung")
    assert (body["duration_sec"], body["words"]) == (_RESULT["duration_sec"], _RESULT["words"])
    assert (files / "out" / "sung.wav").read_bytes() == b"RIFFsung"
    raw, filename, tune, output_format = singer.call_args.args
    assert (raw, filename, output_format) == (b"audio", "line.wav", "wav")
    assert tune == make_tune(bpm=120, words=_WORDS, tail_beats=1)


async def test_route_passes_the_sound_settings(app_client):
    client, singer, _, _ = app_client
    settings = {
        "glide_sec": 0.1,
        "vibrato_hz": 6.0,
        "vibrato_cents": 20,
        "vibrato_after_sec": 0.5,
        "pitch_floor_hz": 90,
        "pitch_ceiling_hz": 500,
    }
    async with client:
        response = await client.post(_ENDPOINT, json=_body(output_format="mp3", **settings))

    assert response.status_code == 200
    _, _, tune, output_format = singer.call_args.args
    assert output_format == "mp3"
    assert tune == make_tune(bpm=120, words=_WORDS, **settings)


@pytest.mark.parametrize(
    "change, status, detail",
    [
        (
            {"pitch_floor_hz": 200, "pitch_ceiling_hz": 150},
            400,
            "pitch_floor_hz (200.0) must be below pitch_ceiling_hz (150.0)",
        ),
        (
            {"words": [{**_WORDS[0], "start_sec": 0.6}]},
            400,
            "word 0 ends at 0.5 s, not after its start at 0.6 s",
        ),
        ({"bpm": 10}, 422, None),
        ({"words": [{**_WORDS[0], "start_sec": -0.5, "end_sec": 0}]}, 422, None),
        ({"words": []}, 422, None),
        ({"words": [{**_WORDS[0], "notes": [{"pitch": 67, "beats": 0}]}]}, 422, None),
        ({"words": [{**_WORDS[0], "notes": [{"pitch": 120, "beats": 1}]}]}, 422, None),
        ({"output_path": None}, 400, None),
        ({"output_format": "xyz"}, 422, None),
    ],
)
async def test_route_rejects_bad_requests_before_singing(app_client, change, status, detail):
    client, singer, _, _ = app_client
    async with client:
        response = await client.post(_ENDPOINT, json=_body(**change))

    assert response.status_code == status, response.text
    if detail is not None:
        assert response.json() == {"detail": detail}
    singer.assert_not_called()


async def test_route_takes_a_first_word_that_starts_before_zero(app_client):
    client, singer, _, _ = app_client
    words = [{**_WORDS[0], "start_sec": -0.52}, _WORDS[1]]
    async with client:
        response = await client.post(_ENDPOINT, json=_body(words=words))

    assert response.status_code == 200, response.text
    _, _, tune, _ = singer.call_args.args
    assert tune.words[0].start_sec == -0.52


async def test_route_turns_a_singing_failure_into_400(app_client):
    client, singer, _, _ = app_client
    singer.side_effect = SingError("word 0 starts at 9.0 s, after the recording ends at 1.000 s")
    async with client:
        response = await client.post(_ENDPOINT, json=_body())

    assert response.status_code == 400
    assert response.json() == {
        "detail": "word 0 starts at 9.0 s, after the recording ends at 1.000 s"
    }


async def test_async_job_returns_the_word_times_with_the_staged_file(app_client):
    client, _, queue, files = app_client
    async with client:
        response = await client.post(
            _ENDPOINT, json=_body(output_path=None, async_job=True)
        )
        assert response.status_code == 202
        accepted = JobAcceptedResponse.model_validate(response.json())
        job = await queue.get(str(accepted.job_id))
        assert job is not None
        await asyncio.wait_for(job._task, timeout=2)
        status = await client.get(accepted.status_url)

    result = JobRecord.model_validate(status.json()).result
    assert result["path"] == f"jobs/{accepted.job_id}.wav"
    assert result["words"] == _RESULT["words"]
    assert (files / result["path"]).read_bytes() == b"RIFFsung"


async def test_route_is_listed_in_the_catalog(app_client):
    client, _, _, _ = app_client
    async with client:
        response = await client.get("/v1/catalog")

    time_pitch = next(
        category
        for category in response.json()["categories"]
        if category["name"] == "time-pitch"
    )
    assert {
        "method": "POST",
        "path": _ENDPOINT,
        "summary": "Sing a spoken recording on given notes (PSOLA)",
    } in time_pitch["endpoints"]


@pytest.fixture
def mcp_tool(tmp_path, monkeypatch):
    files = tmp_path / "files"
    files.mkdir()
    (files / "line.wav").write_bytes(b"audio")
    monkeypatch.setattr(config, "FILES_DIR", files)
    singer = MagicMock(return_value=(b"RIFFsung", _RESULT))
    monkeypatch.setattr("audiolla.mcp_server.sing_audio", singer)
    mcp = build_mcp_server(engines={}, registry={})
    return mcp, singer, files


async def test_mcp_tool_stages_the_song_and_returns_the_word_times(mcp_tool):
    mcp, singer, files = mcp_tool
    _, result = await mcp.call_tool(
        "sing",
        {"file_path": "line.wav", "output_path": "out/sung.wav", "bpm": 120, "words": _WORDS},
    )

    assert result["path"] == "out/sung.wav"
    assert result["words"] == _RESULT["words"]
    assert (files / "out" / "sung.wav").read_bytes() == b"RIFFsung"
    assert singer.call_args.args[2] == make_tune(bpm=120, words=_WORDS)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"bpm": 1}, "invalid sing request"),
        ({"output_path": None}, "provide exactly one of: output_path, output_url"),
        ({"pitch_floor_hz": 400}, "pitch_floor_hz (400.0) must be below"),
    ],
)
async def test_mcp_tool_rejects_bad_requests(mcp_tool, change, message):
    mcp, singer, _ = mcp_tool
    args = {"file_path": "line.wav", "output_path": "out/sung.wav", "bpm": 120, "words": _WORDS}
    with pytest.raises(Exception) as caught:
        await mcp.call_tool("sing", {**args, **change})

    assert message in str(caught.value)
    singer.assert_not_called()


def test_a_singing_error_is_a_conversion_error():
    assert issubclass(SingError, AudioConversionError)
