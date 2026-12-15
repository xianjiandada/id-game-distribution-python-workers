"""按平台异步采样。worker_job 保存目标，worker_callback 只保留当前未确认批次。"""
import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .alerts import ManagerCallbackAlerts, _send
from .config import Settings
from .models import JobView, utc_now
from .public_metrics import sample
from .storage import JobStore

router = APIRouter()
log = logging.getLogger(__name__)
BATCH_SIZE = 100
STALE_SECONDS = 90 * 60
CHANNELS = {"youtube": ("GOOGLE_TRANSPARENCY_WEB", "YOUTUBE_VIEWS"),
            "facebook": ("META_LIBRARY_WEB", "META_REACH_EU")}


def _saved(batch):
    return (batch["processed"] - batch["missing"] - batch["failed"]
            - batch.get("temporary", 0) - batch.get("removed", 0))


class MetricRequest(BaseModel):
    jobID: str = Field(pattern=r"^[0-9a-f]{32}$")
    runID: int = Field(gt=0)
    platform: Literal["youtube", "facebook"]
    subjects: list[str] = Field(min_length=1)
    # Quartz 已按视频 ID 去重并排除的数量，仅用于运行摘要，不计入本轮应采数。
    skippedRemoved: int = Field(default=0, ge=0)
    skippedTemporary: int = Field(default=0, ge=0)
    callbackToken: str = Field(min_length=32, max_length=128, repr=False)


@router.post("/public-metrics/jobs", status_code=202)
async def submit(request: Request, body: MetricRequest):
    return request.app.state.metrics.submit(body)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def encode(batch: dict) -> str:
    return json.dumps(batch, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


class MetricJobs:
    def __init__(self, store: JobStore, settings: Settings):
        self.store = store
        self.settings = settings
        self.callback_alerts = ManagerCallbackAlerts(settings)
        self.tasks: dict[str, asyncio.Task] = {}

    def submit(self, req: MetricRequest):
        base = self.settings.java_callback_base_url.rstrip("/")
        if not base:
            raise HTTPException(503, "未配置 JAVA_CALLBACK_BASE_URL")
        subjects = list(dict.fromkeys(req.subjects))
        job_id = req.jobID
        batch = dict(total=len(subjects), offset=0, processed=0, missing=0, failed=0,
                     skippedRemoved=req.skippedRemoved, skippedTemporary=req.skippedTemporary,
                     readings=[], previous=digest(f"{job_id}:{len(subjects)}"))
        with self.store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT runID,worker FROM worker_job WHERE jobID=?", (job_id,)).fetchone()
            if existing:
                if existing["worker"] != "public_metrics" or existing["runID"] != str(req.runID):
                    raise HTTPException(409, "任务编号冲突")
                return {"jobID": job_id, "duplicate": True}
            if db.execute("SELECT 1 FROM worker_job WHERE worker='public_metrics' AND keyword=? "
                          "AND finishedAt IS NULL LIMIT 1", (req.platform,)).fetchone():
                raise HTTPException(409, "同平台仍有采样任务")
            now = utc_now().isoformat()
            db.execute("INSERT INTO worker_job(jobID,runID,worker,keyword,status,payloadJson,acceptedAt,startedAt) "
                       "VALUES(?,?,'public_metrics',?,'RUNNING',?,?,?)",
                       (job_id, str(req.runID), req.platform, json.dumps(subjects), now, now))
            db.execute("INSERT INTO worker_callback(jobID,body,url,token) VALUES(?,?,?,?)",
                       (job_id, encode(batch), f"{base}/{req.runID}/callback", req.callbackToken))
        self.start(job_id)
        return {"jobID": job_id, "status": "DISPATCHED"}

    def start(self, job_id: str):
        if job_id not in self.tasks:
            task = asyncio.create_task(self.run(job_id))
            self.tasks[job_id] = task
            task.add_done_callback(lambda _: self.tasks.pop(job_id, None))

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def recover(self):
        while True:
            try:
                with self.store._connect() as db:
                    pending = db.execute("SELECT c.jobID FROM worker_callback c JOIN worker_job j ON j.jobID=c.jobID "
                                         "WHERE j.worker='public_metrics' AND c.nextAttempt<=?", (time.time(),)).fetchall()
                for row in pending:
                    self.start(row["jobID"])
            except Exception:
                log.exception("公开指标恢复扫描异常")
            await asyncio.sleep(5)

    async def run(self, job_id: str):
        try:
            with self.store._connect() as db:
                row = db.execute("SELECT j.runID,j.keyword,j.payloadJson,j.acceptedAt,c.* FROM worker_job j "
                                 "JOIN worker_callback c ON c.jobID=j.jobID WHERE j.jobID=?", (job_id,)).fetchone()
            if row is None:
                return
            targets = json.loads(row["payloadJson"])
            batch = json.loads(row["body"])
            platform = row["keyword"]
            # 重启或回调失联过久，先交付已有数据，不能把新时段的读数补作旧时段。
            expired = (utc_now() - datetime.fromisoformat(row["acceptedAt"])).total_seconds() >= STALE_SECONDS
            while True:
                # 先落本地再发送。若上次发送未收到确认，直接重发完全相同的正文。
                end = min(batch["offset"] + BATCH_SIZE, len(targets))
                if expired and batch["processed"] < end:
                    batch["stopped"] = True
                    self.checkpoint(job_id, batch)
                while batch["processed"] < end and not batch.get("stopped"):
                    subject = targets[batch["processed"]]
                    await self.collect(platform, subject, batch, job_id)
                    batch["processed"] += 1
                    self.checkpoint(job_id, batch)
                raw = encode(batch)
                body = dict(worker="public_metrics", runID=int(row["runID"]), jobID=job_id,
                            media=CHANNELS[platform][0], status="RUNNING", batch=raw)
                context = (f"公开指标 {platform} 批次={batch['offset'] // BATCH_SIZE + 1} "
                           f"已处理={batch['processed']}/{batch['total']}")
                async with self.callback_alerts.watch(row["url"], row["runID"], job_id, context):
                    await self.send(row["url"], row["token"], body)
                saved = _saved(batch)
                log.info("公开指标已确认 runID=%s platform=%s 批次=%s 已处理=%s/%s 已入库=%s 未披露=%s 失败=%s",
                         row["runID"], platform, batch["offset"] // BATCH_SIZE + 1, batch["processed"],
                         len(targets), saved, batch["missing"], batch["failed"])
                if batch["processed"] == len(targets) or batch.get("stopped"):
                    job = self.finish(row, batch, saved)
                    if self.settings.feishu_alert_webhook and ((not saved and (batch["failed"] or batch["missing"])) or batch.get("stopped")):
                        await _send(self.settings, job, f"【公开指标采样异常】{platform} runID={job.runID} {job.errorMessage}")
                    return
                batch.update(offset=end, readings=[], availability=[], previous=digest(raw))
                self.checkpoint(job_id, batch, confirmed=True)
        except Exception as exc:
            code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.error("指标任务中断，保留进度并退避重试 jobID=%s exception=%s http=%s",
                      job_id, type(exc).__name__, code)
            self.store.retry_later(job_id)
            # 长期无法确认的回执继续保留并重试，释放平台占用，避免影响以后的整点任务。
            with self.store._connect() as db:
                db.execute("UPDATE worker_job SET finishedAt=?,status='TIMEOUT',errorCode='METRIC_RECEIPT_TIMEOUT' "
                           "WHERE jobID=? AND finishedAt IS NULL AND datetime(acceptedAt)<=datetime('now','-90 minutes')",
                           (utc_now().isoformat(), job_id))

    async def collect(self, platform, subject, batch, job_id):
        try:
            obs = await asyncio.wait_for(sample(platform, subject), timeout=100)
            value = next(v for v in obs["values"] if v["code"] == CHANNELS[platform][1])
            state = obs.get("youtubeStatus") if platform == "youtube" else None
            if state in (1, 2) or (state == 0 and value["status"] == "UNDISCLOSED"):
                batch.setdefault("availability", []).append(dict(subject=subject, checkedAt=obs["checkedAt"], status=state))
                key = {0: "missing", 1: "temporary", 2: "removed"}[state]
                batch[key] = batch.get(key, 0) + 1
            elif value["status"] == "UNDISCLOSED":
                batch["missing"] += 1
            elif value["status"] in ("OK", "RANGE", "TEXT"):
                batch["readings"].append(dict(subject=subject, checkedAt=obs["checkedAt"], values=[value]))
            else:
                batch["failed"] += 1
        except Exception as exc:
            batch["failed"] += 1
            log.warning("公开指标单条失败 jobID=%s subject=%s exception=%s", job_id, subject, type(exc).__name__)

    def checkpoint(self, job_id, batch, confirmed=False):
        with self.store._connect() as db:
            db.execute("UPDATE worker_callback SET body=?,attempts=0,nextAttempt=0 WHERE jobID=?",
                       (encode(batch), job_id))
            if confirmed:
                db.execute("UPDATE worker_job SET fetchedCount=? WHERE jobID=?",
                           (_saved(batch), job_id))

    async def send(self, url, token, body):
        async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=10)) as client:
            response = await client.post(url, json=body, headers={"X-Creative-Callback": token})
            response.raise_for_status()
            if response.json().get("code") not in ("ACCEPTED", "DUPLICATE"):
                raise ValueError("指标回执未确认")

    def finish(self, row, batch, saved):
        handled = saved + batch.get("removed", 0) + batch.get("temporary", 0)
        status = "SUCCESS" if handled == batch["total"] else "PARTIAL_SUCCESS" if handled else "FAILED"
        now = utc_now()
        summary = (f"应采 {batch['total']}，已入库 {saved}，未披露 {batch['missing']}，失败 {batch['failed']}，"
                   f"未处理 {batch['total'] - batch['processed']}")
        if row["keyword"] == "youtube":
            summary += f"，已下架 {batch.get('removed', 0)}，暂不可用 {batch.get('temporary', 0)}"
        if not handled:
            log.error("公开指标全部无有效读数 runID=%s %s", row["runID"], summary)
        job = JobView(jobID=row["jobID"], runID=row["runID"], worker="public_metrics", keyword=row["keyword"],
                      status=status, payload={}, fetchedCount=saved, errorMessage=summary,
                      acceptedAt=row["acceptedAt"], startedAt=row["acceptedAt"], finishedAt=now)
        with self.store._connect() as db:
            db.execute("UPDATE worker_job SET status=?,fetchedCount=?,finishedAt=?,resultJson=?,errorMessage=?,errorCode=NULL,"
                       "payloadJson='{}' WHERE jobID=?",
                       (status, saved, now.isoformat(), job.model_dump_json(), summary, row["jobID"]))
            db.execute("DELETE FROM worker_callback WHERE jobID=?", (row["jobID"],))
        return job
