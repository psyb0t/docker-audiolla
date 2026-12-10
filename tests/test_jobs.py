from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from audiolla import server
from audiolla.jobs import JobQueue
from audiolla.schema._generated import (
    JobCancelledResponse,
    JobDeletedResponse,
    JobRecord,
)

_JOBS = "/v1/jobs"


@pytest.mark.asyncio
async def test_job_limit_and_cancellation_preserve_poll_contract(tmp_path, monkeypatch):
    queue = JobQueue(max_concurrent=1)
    monkeypatch.setattr(server, "JOB_QUEUE", queue)
    monkeypatch.setattr(server.config, "FILES_DIR", tmp_path / "files")
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold_slot():
        started.set()
        await release.wait()
        return {"ok": True}

    first = await queue.submit(hold_slot, endpoint="/v1/audio/tag")
    skipped = AsyncMock(return_value={})
    queued = await queue.submit(skipped, endpoint="/v1/audio/tag")
    next_work = AsyncMock(return_value={"tags": []})
    next_job = await queue.submit(next_work, endpoint="/v1/audio/tag")
    try:
        await asyncio.wait_for(started.wait(), timeout=2)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        ) as client:
            response = await client.get(_JOBS, params={"status": "pending"})
            assert response.status_code == 200
            records = [JobRecord.model_validate(job) for job in response.json()["jobs"]]
            assert [str(job.id) for job in records] == [queued.id, next_job.id]
            assert all(job.started_at is None for job in records)
            next_work.assert_not_awaited()

            cancelled = await client.delete(f"{_JOBS}/{queued.id}")
            assert cancelled.status_code == 200
            assert JobCancelledResponse.model_validate(cancelled.json()).cancelled
            status = await client.get(f"{_JOBS}/{queued.id}")
            record = JobRecord.model_validate(status.json())
            assert record.status.value == "cancelled"
            assert record.started_at is None
            assert record.completed_at is not None
            skipped.assert_not_awaited()

            release.set()
            await asyncio.wait_for(next_job._task, timeout=2)
            assert next_job.result == {"tags": []}
            assert first.result == {"ok": True}

            deleted = await client.delete(f"{_JOBS}/{queued.id}")
            assert deleted.status_code == 200
            assert JobDeletedResponse.model_validate(deleted.json()).deleted
            assert (await client.get(f"{_JOBS}/{queued.id}")).status_code == 404
            assert (await client.get(f"{_JOBS}/{first.id}")).status_code == 200
    finally:
        release.set()
        await asyncio.gather(
            first._task, queued._task, next_job._task, return_exceptions=True
        )


@pytest.mark.asyncio
async def test_cancel_before_task_starts_sets_terminal_state_and_publishes_cleanup():
    queue = JobQueue(max_concurrent=1)
    work = AsyncMock()
    released = asyncio.Event()
    job = await queue.submit(work, endpoint="/v1/audio/tag", on_done=released.set)

    assert await queue.cancel(job.id)
    assert job.status.value == "cancelled"
    assert job.completed_at is not None
    await asyncio.wait_for(released.wait(), timeout=2)
    work.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_job_releases_execution_slot():
    queue = JobQueue(max_concurrent=1)

    async def fail():
        raise ValueError("could not decode audio")

    failed = await queue.submit(fail, endpoint="/v1/audio/tag")
    next_job = await queue.submit(AsyncMock(return_value={}), endpoint="/v1/audio/tag")
    await asyncio.wait_for(asyncio.gather(failed._task, next_job._task), timeout=2)
    assert failed.status.value == "failed"
    assert failed.error == "could not decode audio"
    assert next_job.status.value == "completed"


@pytest.mark.asyncio
async def test_running_cancel_holds_slot_until_work_unwinds():
    queue = JobQueue(max_concurrent=1)
    started = asyncio.Event()
    stopping = asyncio.Event()
    stopped = asyncio.Event()

    async def hold_slot():
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopping.set()
            await stopped.wait()

    first = await queue.submit(hold_slot, endpoint="/v1/audio/tag")
    work = AsyncMock(return_value={})
    second = await queue.submit(work, endpoint="/v1/audio/tag")
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert await queue.cancel(first.id)
        await asyncio.wait_for(stopping.wait(), timeout=2)
        assert second.status.value == "pending"
        work.assert_not_awaited()
    finally:
        stopped.set()
        await asyncio.wait_for(
            asyncio.gather(first._task, second._task, return_exceptions=True), timeout=2
        )

    assert first.status.value == "cancelled"
    assert second.status.value == "completed"
