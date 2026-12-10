from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from audiolla import server
from audiolla.audio import AudioConversionError
from audiolla.engines.tag_engine import TagEngine, _window_ranges
from audiolla.jobs import JobQueue
from audiolla.schema._generated import JobAcceptedResponse, JobRecord

_ENDPOINT = "/v1/audio/tag"


@pytest.mark.parametrize(
    ("samples", "expected"),
    [
        (2, [(0, 2)]),
        (8, [(0, 8)]),
        (9, [(0, 8), (4, 9)]),
        (16, [(0, 8), (4, 12), (8, 16)]),
    ],
)
def test_window_ranges_cover_once_at_the_tail(samples, expected):
    assert _window_ranges(samples, window=8) == expected


def test_window_count_limit_and_empty_recording():
    assert len(_window_ranges(964, window=8)) == 240
    with pytest.raises(AudioConversionError, match="more than 240 windows"):
        _window_ranges(965, window=8)
    with pytest.raises(AudioConversionError, match="no audio samples"):
        _window_ranges(0, window=8)


def test_audio_set_labels_are_scored_independently():
    engine = TagEngine(slug="ast-tag", entry={})
    engine._extractor = MagicMock(return_value={"input_values": "features"})
    engine._torch = MagicMock()
    model = MagicMock()

    assert engine._score([0.0], model) is engine._torch.sigmoid.return_value
    engine._torch.sigmoid.assert_called_once_with(model.return_value.logits)
    model.assert_called_once_with(input_values="features")


@pytest.mark.asyncio
@pytest.mark.parametrize("top_k, window", [(0, 8), (1, 0), (1, 11)])
async def test_tag_rejects_bad_options_before_model_load(monkeypatch, top_k, window):
    engine = TagEngine(slug="ast-tag", entry={})
    load = AsyncMock()
    monkeypatch.setattr(engine, "get_model", load)
    with pytest.raises(AudioConversionError):
        await engine.tag(b"audio", "sound.wav", top_k=top_k, window_seconds=window)
    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_tag_http_sync_and_job_return_same_timeline(tmp_path, monkeypatch):
    tags = [{"label": "Laughter", "score": 0.9}]
    payload = {
        "duration": 8,
        "tags": tags,
        "windows": [{"start": 0, "end": 8, "tags": tags}],
    }
    engine = MagicMock()
    engine.tag = AsyncMock(return_value=payload)
    queue = JobQueue()
    monkeypatch.setattr(server.config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(server, "ENGINES", {"ast-tag": engine})
    monkeypatch.setattr(server, "JOB_QUEUE", queue)
    monkeypatch.setattr(
        server, "resolve_input", AsyncMock(return_value=(b"audio", "sound.wav"))
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app), base_url="http://test"
    ) as client:
        request = {"file_path": "sound.wav"}
        response = await client.post(_ENDPOINT, json=request)
        assert response.status_code == 200
        assert response.json() == payload
        engine.tag.assert_awaited_once_with(
            b"audio", "sound.wav", top_k=10, window_seconds=8
        )

        response = await client.post(_ENDPOINT, json={**request, "async_job": True})
        assert response.status_code == 202
        accepted = JobAcceptedResponse.model_validate(response.json())
        job = await queue.get(str(accepted.job_id))
        assert job is not None
        await asyncio.wait_for(job._task, timeout=2)
        status = await client.get(accepted.status_url)
        assert status.status_code == 200
        assert JobRecord.model_validate(status.json()).result == payload

        assert (
            await client.post(_ENDPOINT, json={**request, "window_seconds": 11})
        ).status_code == 422
        assert (await client.post(_ENDPOINT, json={"top_k": 1})).status_code == 400
