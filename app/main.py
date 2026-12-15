"""FastAPI 应用入口和内部任务接口。"""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, HTTPException, status

from .callback import JavaCallbackClient
from .config import settings
from .custom_youtube import router as custom_youtube_router
from .google_cooldowns import router as google_cooldowns_router
from .public_metrics import router as public_metrics_router
from .metric_jobs import MetricJobs, router as metric_jobs_router
from .models import JobSubmitRequest, JobSubmitResponse
from .registry import WorkerRegistry
from .service import JobService
from .workers.google_transparency.worker import GoogleTransparencyWorker, bind_cooldowns, cooldown_seconds
from .workers.meta_library.worker import MetaLibraryWorker


def create_app() -> FastAPI:
    """创建 FastAPI 应用并注册内置 Worker。"""
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bind_cooldowns(app.state.jobs.store)
        recovery = asyncio.create_task(app.state.jobs.recover())
        metric_recovery = asyncio.create_task(app.state.metrics.recover())
        try:
            yield
        finally:
            metric_recovery.cancel()
            await asyncio.gather(metric_recovery, return_exceptions=True)
            await app.state.metrics.close()
            recovery.cancel()
            with suppress(asyncio.CancelledError):
                await recovery
            if app.state.jobs.tasks:
                await asyncio.gather(*list(app.state.jobs.tasks.values()), return_exceptions=True)
            bind_cooldowns(None)

    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.include_router(custom_youtube_router)
    app.include_router(public_metrics_router)
    app.include_router(metric_jobs_router)
    app.include_router(google_cooldowns_router)
    registry = WorkerRegistry()
    registry.register(MetaLibraryWorker())
    registry.register(GoogleTransparencyWorker())
    app.state.registry = registry
    app.state.jobs = JobService(registry, JavaCallbackClient(settings), settings)
    app.state.metrics = MetricJobs(app.state.jobs.store, settings)

    @app.get("/health")
    @app.post("/health")
    async def health() -> dict:
        """返回进程存活状态，供 Supervisor、宝塔或负载均衡检查。"""
        return {"status": "UP", "service": settings.app_name, "environment": settings.app_env}

    @app.get("/workers")
    async def workers() -> dict:
        """列出当前进程已经注册的 Worker 名称。"""
        google_busy = any(job.worker == "google_transparency" and job.finishedAt is None
                          for job in app.state.jobs.jobs.values())
        return {"workers": registry.names(), "googleCooldownSeconds": max(cooldown_seconds(), app.state.jobs.store.breaker_seconds()), "googleBusy": google_busy}

    @app.post("/jobs", response_model=JobSubmitResponse, status_code=status.HTTP_202_ACCEPTED)
    async def submit_job(request: JobSubmitRequest) -> JobSubmitResponse:
        """登记并异步派发任务，接口不会等待网页抓取完成。"""
        try:
            job = app.state.jobs.submit(request)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="任务编号已登记") from exc
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JobSubmitResponse(jobID=job.jobID, runID=job.runID, worker=job.worker, status=job.status, acceptedAt=job.acceptedAt)

    @app.get("/jobs/{jobID}")
    async def get_job(jobID: str):
        """按 Python jobID 查询运行状态或 SQLite 中的已完成结果。"""
        job = app.state.jobs.get(jobID)
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    return app


app = create_app()
