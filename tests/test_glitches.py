"""Voice glitch finder: type and settings validation, result shaping, and the REST route.

The pitch detector itself needs numpy, scipy and parselmouth, which the dev image
lacks; tests/image_smoke.py and tests/integration/test_audio_glitches_voice.py run
it on real audio.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from audiolla import glitches, server
from audiolla.audio import AudioConversionError
from audiolla.glitches import (
    GlitchType,
    PitchJumpSettings,
    PitchStepSettings,
    RoughPitchSettings,
    VoiceGlitchError,
    find_voice_glitches,
    pitch_jump_settings,
    pitch_step_settings,
    resolve_types,
    rough_pitch_settings,
)
from audiolla.jobs import JobQueue
from audiolla.schema import (
    AudioVoiceGlitchPitchJumpSettings,
    AudioVoiceGlitchPitchStepSettings,
    AudioVoiceGlitchRoughPitchSettings,
)
from audiolla.schema._generated import JobAcceptedResponse, JobRecord

_ENDPOINT = "/v1/audio/glitches/voice"
_DEFAULTS = asdict(PitchJumpSettings())


@pytest.mark.parametrize("types", [None, []])
def test_no_types_means_every_type(types):
    assert resolve_types(types) == ["pitch_jump", "rough_pitch", "pitch_step"]


def test_repeated_types_are_checked_once():
    assert resolve_types(["pitch_jump", "pitch_jump"]) == ["pitch_jump"]


def test_unknown_type_names_the_valid_ones():
    with pytest.raises(VoiceGlitchError) as caught:
        resolve_types(["pitch_jump", "click"])
    assert str(caught.value) == (
        "unknown types ['click']; valid: ['pitch_jump', 'pitch_step', 'rough_pitch']"
    )


def test_settings_defaults_match_the_api_schema():
    assert AudioVoiceGlitchPitchJumpSettings().model_dump() == _DEFAULTS
    assert AudioVoiceGlitchRoughPitchSettings().model_dump() == asdict(RoughPitchSettings())
    assert AudioVoiceGlitchPitchStepSettings().model_dump() == asdict(PitchStepSettings())


def test_pitch_step_settings_keep_defaults_and_reject_crossed_pitch_limits():
    settings = pitch_step_settings({"min_jump_semitones": 3.0, "max_gap_sec": None})
    assert settings == PitchStepSettings(min_jump_semitones=3.0)
    assert pitch_step_settings(None) == PitchStepSettings()
    with pytest.raises(VoiceGlitchError, match="pitch_floor_hz must be < pitch_ceiling_hz"):
        pitch_step_settings({"pitch_floor_hz": 300.0, "pitch_ceiling_hz": 200.0})


def test_rough_pitch_settings_keep_defaults_for_omitted_and_null_fields():
    settings = rough_pitch_settings({"min_duration_sec": 0.06, "max_gap_sec": None})
    assert settings == RoughPitchSettings(min_duration_sec=0.06)
    assert rough_pitch_settings(None) == RoughPitchSettings()


@pytest.mark.parametrize(
    "values, message",
    [
        (
            {"min_raise_semitones": 9.2},
            "min_raise_semitones must be < max_raise_semitones",
        ),
        (
            {"min_repeat_strength": 0.7},
            "min_repeat_strength must be < max_repeat_strength",
        ),
    ],
)
def test_rough_pitch_settings_reject_crossed_limits(values, message):
    with pytest.raises(VoiceGlitchError, match=message):
        rough_pitch_settings(values)


def test_settings_keep_defaults_for_omitted_and_null_fields():
    settings = pitch_jump_settings({"min_jump_semitones": 5.0, "max_gap_sec": None})
    assert asdict(settings) == {**_DEFAULTS, "min_jump_semitones": 5.0}
    assert pitch_jump_settings(None) == PitchJumpSettings()


@pytest.mark.parametrize("floor, ceiling", [(200.0, 200.0), (300.0, 200.0)])
def test_settings_reject_floor_not_below_ceiling(floor, ceiling):
    with pytest.raises(VoiceGlitchError, match="pitch_floor_hz must be < pitch_ceiling_hz"):
        pitch_jump_settings({"pitch_floor_hz": floor, "pitch_ceiling_hz": ceiling})


def _glitch(start: float, end: float) -> dict:
    return {
        "type": "pitch_jump",
        "start_sec": start,
        "end_sec": end,
        "semitones": 7.12345,
        "vowel_change_db": 2.0,
    }


def test_result_is_sorted_rounded_and_reports_settings(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="audiolla.glitches")
    seen = {}

    def detector(audio, rate, settings):
        seen["settings"] = settings
        return [_glitch(2.00049, 2.0612), _glitch(0.5, 0.56)]

    monkeypatch.setattr(glitches, "_decode_mono", lambda raw, name: ([0.0] * 96000, 48000))
    monkeypatch.setitem(
        glitches._DETECTORS, "pitch_jump", GlitchType(detect=detector, settings=PitchJumpSettings)
    )
    settings = PitchJumpSettings(min_jump_semitones=4.0)

    result = find_voice_glitches(b"audio", "a.wav", ["pitch_jump"], {"pitch_jump": settings})

    assert seen["settings"] is settings
    assert result == {
        "duration_sec": 2.0,
        "checked": ["pitch_jump"],
        "settings": {"pitch_jump": {**_DEFAULTS, "min_jump_semitones": 4.0}},
        "glitches": [
            {**_glitch(0.5, 0.56), "semitones": 7.12},
            {**_glitch(2.0, 2.061), "semitones": 7.12},
        ],
    }
    finished = [r for r in caplog.records if r.getMessage() == "voice glitch search finished"]
    assert len(finished) == 1
    assert (finished[0].glitches, finished[0].types) == (2, ["pitch_jump"])


@dataclass(frozen=True)
class _StubSettings:
    threshold: float = 1.0


def test_glitches_from_several_types_are_merged_by_start(monkeypatch):
    monkeypatch.setattr(glitches, "_decode_mono", lambda raw, name: ([0.0] * 48000, 48000))
    monkeypatch.setitem(
        glitches._DETECTORS,
        "pitch_jump",
        GlitchType(detect=lambda a, r, s: [_glitch(0.8, 0.9)], settings=PitchJumpSettings),
    )
    monkeypatch.setitem(
        glitches._DETECTORS,
        "stub",
        GlitchType(
            detect=lambda a, r, s: [{"type": "stub", "start_sec": 0.2, "end_sec": 0.3}],
            settings=_StubSettings,
        ),
    )

    result = find_voice_glitches(b"audio", "a.wav", ["pitch_jump", "stub"])

    assert result["checked"] == ["pitch_jump", "stub"]
    assert result["settings"] == {"pitch_jump": _DEFAULTS, "stub": {"threshold": 1.0}}
    assert [item["type"] for item in result["glitches"]] == ["stub", "pitch_jump"]


@pytest.mark.parametrize(
    "types, expected",
    [
        (["pitch_jump", "pitch_step"], [("pitch_jump", 0.5), ("pitch_step", 1.5)]),
        (["pitch_step", "pitch_jump"], [("pitch_jump", 0.5), ("pitch_step", 1.5)]),
        (["pitch_step"], [("pitch_step", 0.51), ("pitch_step", 1.5)]),
        (["rough_pitch", "pitch_step"], [("pitch_step", 0.51), ("rough_pitch", 1.4)]),
    ],
)
def test_a_step_inside_another_glitch_is_listed_once(monkeypatch, types, expected):
    steps = [{**_glitch(start, start + 0.08), "type": "pitch_step"} for start in (0.51, 1.5)]
    monkeypatch.setattr(glitches, "_decode_mono", lambda raw, name: ([0.0] * 96000, 48000))
    monkeypatch.setitem(
        glitches._DETECTORS,
        "pitch_jump",
        GlitchType(detect=lambda a, r, s: [_glitch(0.5, 0.58)], settings=PitchJumpSettings),
    )
    monkeypatch.setitem(
        glitches._DETECTORS,
        "pitch_step",
        GlitchType(detect=lambda a, r, s: steps, settings=PitchStepSettings),
    )
    rough = {**_glitch(1.4, 1.6), "type": "rough_pitch"}
    monkeypatch.setitem(
        glitches._DETECTORS,
        "rough_pitch",
        GlitchType(detect=lambda a, r, s: [rough], settings=RoughPitchSettings),
    )

    found = find_voice_glitches(b"audio", "a.wav", types)["glitches"]

    assert [(item["type"], item["start_sec"]) for item in found] == expected


def test_unknown_type_fails_before_decoding(monkeypatch):
    decode = MagicMock()
    monkeypatch.setattr(glitches, "_decode_mono", decode)
    with pytest.raises(VoiceGlitchError):
        find_voice_glitches(b"audio", "a.wav", ["click"])
    decode.assert_not_called()


_RESULT = {
    "duration_sec": 2.0,
    "checked": ["pitch_jump"],
    "settings": {"pitch_jump": _DEFAULTS},
    "glitches": [_glitch(0.5, 0.56)],
}


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    finder = MagicMock(return_value=_RESULT)
    queue = JobQueue()
    monkeypatch.setattr(server.config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(server, "JOB_QUEUE", queue)
    monkeypatch.setattr(server, "find_voice_glitches", finder)
    monkeypatch.setattr(
        server, "resolve_input", AsyncMock(return_value=(b"audio", "narration.wav"))
    )
    transport = httpx.ASGITransport(app=server.app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    return client, finder, queue


async def test_route_returns_the_result_with_default_settings(app_client):
    client, finder, _ = app_client
    async with client:
        response = await client.post(_ENDPOINT, json={"file_path": "narration.wav"})

    assert response.status_code == 200
    assert response.json() == _RESULT
    raw, filename, types, settings = finder.call_args.args
    assert (raw, filename, types) == (
        b"audio",
        "narration.wav",
        ["pitch_jump", "rough_pitch", "pitch_step"],
    )
    assert settings == {
        "pitch_jump": PitchJumpSettings(),
        "rough_pitch": RoughPitchSettings(),
        "pitch_step": PitchStepSettings(),
    }


async def test_route_passes_one_overridden_setting(app_client):
    client, finder, _ = app_client
    body = {
        "file_path": "narration.wav",
        "types": ["pitch_jump"],
        "pitch_jump": {"max_duration_sec": 0.05},
        "rough_pitch": {"min_duration_sec": 0.06},
        "pitch_step": {"min_jump_semitones": 3.0},
    }
    async with client:
        response = await client.post(_ENDPOINT, json=body)

    assert response.status_code == 200
    assert finder.call_args.args[3] == {
        "pitch_jump": PitchJumpSettings(max_duration_sec=0.05),
        "rough_pitch": RoughPitchSettings(min_duration_sec=0.06),
        "pitch_step": PitchStepSettings(min_jump_semitones=3.0),
    }


@pytest.mark.parametrize(
    "body, status, detail",
    [
        (
            {"types": ["click"]},
            400,
            "unknown types ['click']; valid: ['pitch_jump', 'pitch_step', 'rough_pitch']",
        ),
        (
            {"pitch_step": {"pitch_floor_hz": 300, "pitch_ceiling_hz": 200}},
            400,
            "pitch_floor_hz must be < pitch_ceiling_hz",
        ),
        ({"pitch_step": {"min_jump_semitones": 0.1}}, 422, None),
        (
            {"rough_pitch": {"min_raise_semitones": 10}},
            400,
            "min_raise_semitones must be < max_raise_semitones",
        ),
        ({"rough_pitch": {"max_repeat_strength": 1.1}}, 422, None),
        (
            {"pitch_jump": {"pitch_floor_hz": 300, "pitch_ceiling_hz": 200}},
            400,
            "pitch_floor_hz must be < pitch_ceiling_hz",
        ),
        ({"pitch_jump": {"min_jump_semitones": 0.1}}, 422, None),
        ({"pitch_jump": {"context_periods": 21}}, 422, None),
        ({"pitch_jump": {"vowel_lifter": 1.5}}, 422, None),
    ],
)
async def test_route_rejects_bad_types_and_settings(app_client, body, status, detail):
    client, finder, _ = app_client
    async with client:
        response = await client.post(_ENDPOINT, json={"file_path": "narration.wav", **body})

    assert response.status_code == status
    if detail is not None:
        assert response.json() == {"detail": detail}
    finder.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [{}, {"file_path": "narration.wav", "file_url": "https://example.com/a.wav"}],
)
async def test_route_needs_exactly_one_input(app_client, body):
    client, _, _ = app_client
    async with client:
        response = await client.post(_ENDPOINT, json=body)

    assert response.status_code == 400


async def test_route_turns_undecodable_audio_into_400(app_client):
    client, finder, _ = app_client
    finder.side_effect = AudioConversionError("ffmpeg failed: invalid data")
    async with client:
        response = await client.post(_ENDPOINT, json={"file_path": "narration.wav"})

    assert response.status_code == 400
    assert response.json() == {"detail": "ffmpeg failed: invalid data"}


async def test_async_job_result_matches_the_direct_result(app_client):
    client, _, queue = app_client
    async with client:
        response = await client.post(
            _ENDPOINT, json={"file_path": "narration.wav", "async_job": True}
        )
        assert response.status_code == 202
        accepted = JobAcceptedResponse.model_validate(response.json())
        job = await queue.get(str(accepted.job_id))
        assert job is not None
        await asyncio.wait_for(job._task, timeout=2)
        status = await client.get(accepted.status_url)

    assert status.status_code == 200
    assert JobRecord.model_validate(status.json()).result == _RESULT


async def test_route_is_listed_in_the_catalog(app_client):
    client, _, _ = app_client
    async with client:
        response = await client.get("/v1/catalog")

    speech = next(
        category for category in response.json()["categories"] if category["name"] == "speech"
    )
    assert {"method": "POST", "path": _ENDPOINT, "summary": "Find voice glitches (alpha, JSON only)"} in speech["endpoints"]
