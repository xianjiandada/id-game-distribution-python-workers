"""验证多轮任务释放，以及重启后回执丢失场景的重放。"""
import asyncio
import sqlite3

import pytest

from app.config import Settings
from app.models import JobSubmitRequest
from app.registry import WorkerRegistry
from app.service import JobService
from tests.test_api import MockWorker, RecordingCallback


@pytest.mark.asyncio
async def test_release_and_restore(tmp_path):
    settings = Settings(database_path=str(tmp_path / "jobs.db"))
    registry = WorkerRegistry()
    registry.register(MockWorker())
    callback = RecordingCallback()
    service = JobService(registry, callback, settings)
    for i in range(80):
        job = service.submit(JobSubmitRequest(worker="mock", runID=i, payload={"items": [{"externalAdID": str(i)}]}))
        await service.tasks[job.jobID]
        assert not service.jobs and not service.tasks and not service.sending
    assert service.get(job.jobID).items[0]["externalAdID"] == "79"

    class Unavailable:
        async def send(self, payload, url):
            raise OSError("测试断线")

    service.callback = Unavailable()
    failed = service.submit(JobSubmitRequest(worker="mock", runID=81, payload={"items": [{"externalAdID": "pending"}]}))
    await service.tasks[failed.jobID]
    assert not service.jobs and not service.tasks
    with sqlite3.connect(settings.database_path) as db:
        db.execute("UPDATE worker_callback SET nextAttempt=0")
    restored = JobService(registry, callback, settings)
    recovery = asyncio.create_task(restored.recover())
    try:
        for _ in range(50):
            if not restored.store.due():
                break
            await asyncio.sleep(0.01)
        assert callback.payloads[-1].jobID == failed.jobID
        assert callback.payloads[-1].items[0]["externalAdID"] == "pending"
        assert restored.store.envelope(failed.jobID) is None
    finally:
        recovery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recovery
