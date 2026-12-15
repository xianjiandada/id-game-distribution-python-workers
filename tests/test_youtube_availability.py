import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app import metric_jobs, youtube_meta
from app.workers.google_transparency.worker import _processed
from tests.test_metric_jobs import job, make_jobs


@pytest.mark.parametrize("reason,state", [
    ("This video has been removed for violating YouTube's Terms of Service", 2),
    ("This video has been removed by the uploader", 2),
    ("该视频违反了 YouTube《服务条款》，已被移除", 2),
    ("Private video", 1),
    ("The uploader has not made this video available in your country", 1),
    ("Video unavailable", None),
    ("Sign in to confirm you're not a bot", None),
])
def test_explicit_availability(monkeypatch, reason, state):
    player = {"playabilityStatus": {"status": "ERROR", "reason": reason}}
    assert youtube_meta.video_status(player) == state
    if state is None:
        return
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(
        200, text="ytInitialPlayerResponse = " + json.dumps(player)))
    monkeypatch.setattr(youtube_meta, "_fetch_oembed", lambda *_: pytest.fail("unexpected fallback"))
    metadata = youtube_meta._fetch_sync("b-NRkX3d4wA")
    obs = youtube_meta.youtube_observation(metadata)
    assert obs["youtubeStatus"] == state
    record = _processed(dict(externalAdID="CR123", format="VIDEO", publicMetrics=obs, previewImageUrl="poster"))
    assert record["status"] == ("REMOVED" if state == 2 else "NO_MEDIA")


@pytest.mark.parametrize("code", [403, 429])
def test_request_failure_is_not_removal(monkeypatch, code):
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(code))
    obs = youtube_meta.youtube_observation(youtube_meta._fetch_sync("b-NRkX3d4wA"))
    assert "youtubeStatus" not in obs and obs["values"][0]["status"] == "FAILED"


@pytest.mark.asyncio
async def test_states_cross_batch_and_replay(tmp_path, monkeypatch):
    jobs = make_jobs(tmp_path)
    req = job(101)
    req.skippedRemoved = 5
    req.skippedTemporary = 4

    async def sample(_, subject):
        state = 1 if subject == "0" else 2 if subject == "100" else 0
        return youtube_meta.youtube_observation({"youtubeStatus": state, "view_count": None if state else 0})

    monkeypatch.setattr(metric_jobs, "sample", sample)
    jobs.send = AsyncMock(side_effect=[OSError("lost ack"), None, None])
    jobs.submit(req)
    await jobs.tasks[req.jobID]
    await jobs.run(req.jobID)
    raw = [a.args[2]["batch"] for a in jobs.send.await_args_list]
    assert raw[0] == raw[1]
    first, last = map(json.loads, raw[1:])
    assert first["temporary"] == 1 and len(first["readings"]) == 99
    assert last["removed"] == last["temporary"] == 1 and len(last["availability"]) == 1
    assert last["skippedRemoved"] == 5 and last["skippedTemporary"] == 4
    assert last["missing"] == last["failed"] == 0
    assert jobs.store.result(req.jobID).fetchedCount == 99
    assert jobs.store.result(req.jobID).status.value == "SUCCESS"
