import json

import httpx
import pytest

from app.callback import JavaCallbackClient
from app.config import Settings
from app.models import JobSubmitRequest
from app.registry import WorkerRegistry
from app.service import JobService
from tests.test_api import MockWorker


@pytest.mark.asyncio
@pytest.mark.parametrize("status,receipt,alert_count", [
    (200, {"code": "ACCEPTED"}, 0), (200, {"code": "DUPLICATE"}, 0),
    (200, {}, 1), (503, {}, 1),
])
async def test_callback_alert_is_independent_of_manager(tmp_path, monkeypatch, status, receipt, alert_count):
    notifications = []

    def respond(request):
        if request.url.host == "manager.test":
            return httpx.Response(status, json=receipt)
        assert request.url.host == "feishu.test"
        notifications.append(json.loads(request.content)["content"]["text"])
        return httpx.Response(200, json={"code": 19024})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    settings = Settings(java_callback_base_url="https://manager.test", feishu_alert_webhook="https://feishu.test/robot",
                        database_path=str(tmp_path / "worker.db"))
    registry = WorkerRegistry()
    registry.register(MockWorker())
    jobs = JobService(registry, JavaCallbackClient(settings), settings)
    job = jobs.submit(JobSubmitRequest(worker="mock", runID=123, payload={"queryID": 456}))
    await jobs.tasks[job.jobID]
    assert len(notifications) == alert_count
    if alert_count:
        assert f"runID=123 queryID=456 jobID={job.jobID}" in notifications[0]
        assert job.errorCode == "CALLBACK_FAILED"
        if status == 503:
            assert "HTTP 503" in notifications[0]
    assert job.status.value == "SUCCESS"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_metric", [False, True])
async def test_callback_outage_and_recovery(tmp_path, monkeypatch, is_metric):
    from app import metric_jobs
    from app.storage import JobStore
    from tests.test_metric_jobs import job, success

    messages, requests = [], []

    def respond(request):
        if request.url.host == "feishu.test":
            messages.append(json.loads(request.content)["content"]["text"])
            return httpx.Response(200, json={"code": 0})
        assert request.url.host == "manager.test"
        requests.append(request.content)
        if len(requests) == 1:
            if is_metric:
                raise httpx.ReadTimeout("private-value")
            return httpx.Response(503, text="private-value")
        if len(requests) == 2:
            return httpx.Response(200, json={"code": "UNCONFIRMED"})
        return httpx.Response(200, json={"code": "DUPLICATE"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    settings = Settings(java_callback_base_url="https://manager.test/creative/runs",
                        feishu_alert_webhook="https://feishu.test/robot", database_path=str(tmp_path / "jobs.db"))
    if is_metric:
        monkeypatch.setattr(metric_jobs, "sample", success)
        jobs = metric_jobs.MetricJobs(JobStore(settings.database_path), settings)
        task = job(2)
        jobs.submit(task)
        retry = jobs.run
    else:
        registry = WorkerRegistry()
        registry.register(MockWorker())
        jobs = JobService(registry, JavaCallbackClient(settings), settings)
        task = jobs.submit(JobSubmitRequest(worker="mock", runID=123, payload={"queryID": 456}))
        retry = jobs.deliver
    await jobs.tasks[task.jobID]
    assert len(messages) == 1 and "Worker → Manager" in messages[0] and "manager.test" in messages[0]
    assert ("ReadTimeout" if is_metric else "HTTP 503") in messages[0]
    assert ("youtube 批次=1 已处理=2/2" if is_metric else "queryID=456") in messages[0]
    await retry(task.jobID)
    assert len(messages) == 1 and jobs.store.envelope(task.jobID) is not None
    await retry(task.jobID)
    assert len(messages) == 2 and "恢复" in messages[-1]
    assert jobs.store.envelope(task.jobID) is None
    assert len(requests) == 3 and len(set(requests)) == 1
    assert all("private-value" not in msg and "t"*36 not in msg for msg in messages)
