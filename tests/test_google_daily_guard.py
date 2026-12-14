"""验证真实 429、冷却拦截、部分成功与采集记录，所有上游调用均使用本地替身。"""
import time
from unittest.mock import AsyncMock

import pytest

from app.models import JobStatus, JobSubmitRequest, WorkerResult
from app.service import JobService
from app.storage import JobStore
from app.workers.google_transparency.worker import GoogleTransparencyWorker, _RateLimited
from app.workers.countries import collect_countries


def limited():
    return WorkerResult(status=JobStatus.FAILED, errorCode="GOOGLE_RATE_LIMITED", scanStats={"http429": 1})


def test_durable_backoff_and_recovery(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    store = JobStore(path)
    assert store.record_google_result(limited(), 60) is None
    for hours, notify in ((2, True), (6, True), (24, True), (24, False)):
        store = JobStore(path)
        event = store.record_google_result(limited(), 60)
        assert bool(event) == notify
        assert JobStore(path).breaker_seconds() == hours * 3600
        assert store.record_google_result(limited(), 60) is None
        now += hours * 3600
    assert store.record_google_result(WorkerResult(), 0) == "恢复"
    assert store.record_google_result(WorkerResult(), 0) is None
    assert store.record_google_result(limited(), 0) is None
    partial = limited()
    partial.items = [{"externalAdID": "CR1"}]
    assert store.record_google_result(partial, 60) is None
    assert store.record_google_result(limited(), 60) is None
    assert store.record_google_result(limited(), 50000)
    assert store.breaker_seconds() == 50000


@pytest.mark.asyncio
async def test_guard_blocks_manual_and_alerts_once(tmp_path, monkeypatch):
    from app.config import settings
    from app.registry import WorkerRegistry
    registry = WorkerRegistry()
    registry.register(GoogleTransparencyWorker())
    jobs = JobService(registry, AsyncMock(), settings, JobStore(str(tmp_path / "jobs.db")))
    notify = AsyncMock()
    collect = AsyncMock(side_effect=[limited(), limited(), WorkerResult()])
    monkeypatch.setattr("app.service.collect_countries", collect)
    monkeypatch.setattr("app.service.cooldown_seconds", lambda: 0)
    monkeypatch.setattr("app.service.alert_google_limit", notify)
    monkeypatch.setattr(jobs, "deliver", AsyncMock())
    for idx in range(4):
        if idx == 3:
            with jobs.store._connect() as db:
                db.execute("UPDATE google_breaker SET untilEpoch=1")
        job = jobs.submit(JobSubmitRequest(worker="google_transparency", runID=idx + 1))
        await jobs.tasks[job.jobID]
        if idx == 2:
            assert job.errorCode == "GOOGLE_COOLDOWN"
    assert collect.await_count == 3
    assert notify.await_count == 2
    assert notify.await_args.args[-1] == "恢复"


@pytest.mark.asyncio
async def test_seen_partial_and_no_429_tombstone(monkeypatch):
    worker = GoogleTransparencyWorker()
    monkeypatch.setattr(worker, "_atc_rpc", AsyncMock(return_value={"1": [{"2": "CR"+str(i)} for i in range(6)]}))
    preview = AsyncMock(side_effect=[
        ([], {"mediaUrl": "https://example.invalid/v.mp4", "mediaType": "VIDEO"}, None),
        ([], {"copyText": "ad"}, None),
        ([], {"youtubeVideoId": "12345678901", "mediaType": "VIDEO"}, None),
        ([], {}, None),
        _RateLimited("429")])
    monkeypatch.setattr(worker, "_atc_preview_urls", preview)
    monkeypatch.setattr(worker, "_enrich_before_deadline", AsyncMock(side_effect=lambda items, deadline: items))
    result = await worker.run({"keyword": "AR09354817122947039233", "knownCreativeIDs": ["CR0"]})
    assert result.status == JobStatus.PARTIAL_SUCCESS
    assert {x["externalAdID"]: x["status"] for x in result.processedCreatives} == {
        "CR1": "SUCCESS", "CR2": "SKIPPED", "CR3": "NO_MEDIA", "CR4": "FAILED"}


@pytest.mark.asyncio
async def test_country_limit_only_marks_returned_successes():
    fake = AsyncMock()
    fake.run.side_effect = [WorkerResult(items=[{"externalAdID": k}],
                                       processedCreatives=[{"externalAdID": k, "status": "SUCCESS"}])
                            for k in ("CR1", "CR2")]
    result = await collect_countries(fake, {"countryCodes": ["US", "HK"], "maxResults": 1}, 100)
    assert [r["externalAdID"] for r in result.processedCreatives] == ["CR1"]


@pytest.mark.asyncio
async def test_feishu_transition_messages_use_existing_webhook(monkeypatch):
    import json
    import httpx
    from types import SimpleNamespace
    from app.alerts import alert_google_limit
    from app.config import Settings

    sent = []

    def respond(request):
        assert request.url.host == "feishu.test"
        sent.append(json.loads(request.content)["content"]["text"])
        return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    settings = Settings(feishu_alert_webhook="https://feishu.test/robot")
    job = SimpleNamespace(queryID=1, runID=2, fetchedCount=0, scanStats={"http429": 1})
    for event in ("连续 2 轮 HTTP 429 且无结果，暂停 7200 秒", "恢复"):
        await alert_google_limit(settings, job, event)
    assert len(sent) == 2 and "7200" in sent[0] and "恢复" in sent[1]
    assert all("queryID=1 runID=2" in msg for msg in sent)
