"""公开指标异步派发、持久化和回执重放，全部使用离线替身。"""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app import metric_jobs as metrics
from app.config import Settings
from app.metric_reading import observation, reading
from app.storage import JobStore


def make_jobs(tmp_path):
    return metrics.MetricJobs(JobStore(str(tmp_path / "metrics.db")),
                              Settings(java_callback_base_url="http://manager.test/creative/runs", feishu_alert_webhook=""))


def job(size, platform="youtube"):
    return metrics.MetricRequest(jobID="a"*32, runID=1432914361174450176, callbackToken="t"*36,
                                 subjects=[str(i) for i in range(size)], platform=platform)


async def success(platform, subject):
    return observation([reading(metrics.CHANNELS[platform][1], int(subject))])


@pytest.mark.asyncio
async def test_submit_partial_and_remainder(monkeypatch, tmp_path):
    jobs = make_jobs(tmp_path)
    app = FastAPI()
    app.include_router(metrics.router)
    app.state.metrics = jobs
    gate = asyncio.Event()

    async def sample(platform, subject):
        await gate.wait()
        if subject == "1":
            raise TimeoutError()
        if subject == "2":
            return observation([reading("YOUTUBE_VIEWS")])
        return await success(platform, subject)

    monkeypatch.setattr(metrics, "sample", sample)
    jobs.send = AsyncMock()
    req = job(205)
    req.subjects.append("0")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as client:
        path = "/public-metrics/jobs"
        r = await client.post(path, json=req.model_dump())
        assert r.status_code == 202 and r.json()["jobID"] == req.jobID
        assert jobs.submit(req)["duplicate"]
        with pytest.raises(HTTPException) as ex:
            jobs.submit(req.model_copy(update={"jobID": "c"*32}))
        assert ex.value.status_code == 409
        gate.set()
        await jobs.tasks[req.jobID]
    bodies = [args.args[2]["batch"] for args in jobs.send.await_args_list]
    batches = list(map(json.loads, bodies))
    assert [b["processed"] for b in batches] == [100, 200, 205]
    assert [len(b["readings"]) for b in batches] == [98, 100, 5]
    assert batches[0]["readings"][0]["values"][0]["low"] == 0
    assert batches[1]["previous"] == metrics.digest(bodies[0])
    assert batches[-1]["missing"] == batches[-1]["failed"] == 1
    result = jobs.store.result(req.jobID)
    assert result.status.value == "PARTIAL_SUCCESS" and result.fetchedCount == 203
    assert jobs.store.envelope(req.jobID) is None


@pytest.mark.asyncio
async def test_replay_identical_batch_after_lost_ack(monkeypatch, tmp_path):
    jobs = make_jobs(tmp_path)
    req = job(200, "facebook")
    sample = AsyncMock(side_effect=success)
    monkeypatch.setattr(metrics, "sample", sample)
    jobs.send = AsyncMock(side_effect=OSError("lost ack"))
    jobs.submit(req)
    await jobs.tasks[req.jobID]
    assert sample.await_count == 100
    assert req.jobID not in jobs.store.due()
    recovered = make_jobs(tmp_path)
    recovered.send = AsyncMock()
    await recovered.run(req.jobID)
    assert recovered.send.await_args_list[0] == jobs.send.await_args
    assert recovered.send.await_count == 2 and sample.await_count == 200
    assert recovered.store.result(req.jobID).fetchedCount == 200


@pytest.mark.asyncio
async def test_restart_mid_batch_and_missing_results(monkeypatch, tmp_path):
    jobs = make_jobs(tmp_path)
    req = job(101)
    interrupted = asyncio.Event()
    calls = []

    async def missing(platform, subject):
        if subject == "47" and not interrupted.is_set():
            interrupted.set()
            await asyncio.Future()
        calls.append(subject)
        return observation([reading("YOUTUBE_VIEWS")])

    monkeypatch.setattr(metrics, "sample", missing)
    jobs.send = AsyncMock()
    jobs.submit(req)
    await asyncio.wait_for(interrupted.wait(), timeout=10)
    await jobs.close()
    recovered = make_jobs(tmp_path)
    recovered.send = AsyncMock()
    assert recovered.store.due() == []
    await recovered.run(req.jobID)
    assert calls == req.subjects
    assert recovered.send.await_count == 2
    assert recovered.store.result(req.jobID).status.value == "FAILED"
    assert json.loads(recovered.send.await_args.args[2]["batch"])["missing"] == 101


@pytest.mark.asyncio
async def test_old_run_flushes_partial_batch_without_collecting_new_samples(monkeypatch, tmp_path):
    jobs = make_jobs(tmp_path)
    req = job(150)
    interrupted = asyncio.Event()

    async def capture(platform, subject):
        if subject == "12":
            interrupted.set()
            await asyncio.Future()
        return await success(platform, subject)

    monkeypatch.setattr(metrics, "sample", capture)
    jobs.submit(req)
    await asyncio.wait_for(interrupted.wait(), timeout=10)
    await jobs.close()
    with jobs.store._connect() as db:
        db.execute("UPDATE worker_job SET acceptedAt='2020-01-01T00:00:00+00:00'")
    jobs.send = AsyncMock()
    monkeypatch.setattr(metrics, "sample", AsyncMock())
    await jobs.run(req.jobID)
    metrics.sample.assert_not_called()
    body = json.loads(jobs.send.await_args.args[2]["batch"])
    assert body["stopped"] and len(body["readings"]) == 12
    assert jobs.store.result(req.jobID).status.value == "PARTIAL_SUCCESS"
