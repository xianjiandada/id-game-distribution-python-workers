"""使用隔离的 SQLite 文件和模拟时钟状态验证运维接口。"""

import sqlite3
import time

import httpx
import pytest

from app.main import create_app
from app.storage import JobStore
from app.workers.google_transparency import worker


URL = "/admin/google/cooldowns"
BODY = {"host": "search.test", "operator": "on-call", "reason": "incorrect timestamp"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_cooldowns", {})
    monkeypatch.setattr(worker, "_consecutive_limits", {"search.test": 3, "preview.test": 2})
    monkeypatch.setattr(worker, "_cooldown_store", None)
    application = create_app()
    store = JobStore(str(tmp_path / "worker.db"))
    application.state.jobs.store = store
    store.save_google_cooldown("search.test", time.time() + 3600)
    store.save_google_cooldown("preview.test", time.time() + 600)
    worker.bind_cooldowns(store)
    return application


@pytest.mark.asyncio
async def test_reset_requires_operator_and_reason(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(URL)).status_code == 200
        for field in ("operator", "reason"):
            response = await client.post(URL + "/reset", json={**BODY, field: " "})
            assert response.status_code == 422
        assert set(worker.active_cooldowns()) == {"search.test", "preview.test"}


@pytest.mark.asyncio
async def test_reset_one_host_survives_restart(app, caplog):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        records = (await client.get(URL)).json()["cooldowns"]
        assert len(records) == 2 and all(row["untilEpoch"] for row in records)
        assert (await client.post(URL + "/reset", json=dict(BODY, host="*"))).status_code == 422
        result = (await client.post(URL + "/reset", json=BODY)).json()
        assert result["cleared"] and 0 < result["googleCooldownSeconds"] <= 600
        assert worker._consecutive_limits == {"preview.test": 2}
        worker._check_cooldown("search.test")
        assert "on-call" in caplog.text and "incorrect timestamp" in caplog.text
        assert not (await client.post(URL + "/reset", json=BODY)).json()["cleared"]
        worker._cooldowns.clear()
        worker.bind_cooldowns(JobStore(app.state.jobs.store.database_path))
        assert set(worker.active_cooldowns()) == {"preview.test"}
        assert not app.state.jobs.tasks


@pytest.mark.asyncio
async def test_database_failure_preserves_memory(app, monkeypatch):
    def fail(host):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(app.state.jobs.store, "clear_google_cooldown", fail)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(URL + "/reset", json=BODY)).status_code == 503
        assert "search.test" in worker.active_cooldowns()
        assert worker._consecutive_limits["search.test"] == 3
