"""任务提交、异步执行、超时和回调编排。"""

import asyncio
import hashlib
import json
import logging
from uuid import uuid4

from .alerts import ManagerCallbackAlerts, alert_google_limit
from .workers.google_transparency.worker import cooldown_seconds
from .callback import CallbackSender
from .config import Settings
from .models import CallbackPayload, JobStatus, JobSubmitRequest, JobView, WorkerResult, utc_now
from .storage import JobStore
from .registry import WorkerRegistry
from .workers.countries import collect_countries

logger = logging.getLogger(__name__)


class JobService:
    """统一负责任务登记、并发控制、超时处理、本地审计和 Java 回调。"""

    def __init__(self, registry: WorkerRegistry, callback: CallbackSender, settings: Settings, store: JobStore | None = None) -> None:
        """初始化宿主依赖和每个进程的任务运行状态。"""
        self.registry = registry
        self.callback = callback
        self.callback_alerts = ManagerCallbackAlerts(settings)
        self.settings = settings
        self.jobs: dict[str, JobView] = {}
        self.sending: set[str] = set()
        self.tasks: dict[str, asyncio.Task] = {}
        self.google_lock = asyncio.Lock()
        self.semaphore = asyncio.Semaphore(settings.max_concurrent_jobs)
        self.store = store or JobStore(settings.database_path)

    def submit(self, request: JobSubmitRequest) -> JobView:
        """校验请求、登记任务并立即创建后台协程。"""
        self.registry.get(request.worker)
        job_id = request.jobID or uuid4().hex
        job = JobView(
            jobID=job_id,
            runID=request.runID,
            worker=request.worker,
            status=JobStatus.DISPATCHED,
            payload=request.payload,
            queryID=request.payload.get("queryID"),
            keyword=request.payload.get("keyword"),
            media=_media_for_worker(request.worker),
            windowStart=request.payload.get("windowStart"),
            windowEnd=request.payload.get("windowEnd"),
            acceptedAt=utc_now(),
        )
        self.store.save_submitted(job)
        self.jobs[job_id] = job
        self.tasks[job_id] = asyncio.create_task(self._run(job_id, request.callbackUrl, request.callbackToken))
        return job

    def get(self, job_id: str) -> JobView | None:
        """返回进程内任务快照；任务不存在时返回空值。"""
        return self.jobs.get(job_id) or self.store.result(job_id)

    async def _run(self, job_id: str, url: str | None, token: str | None) -> None:
        """执行单个 Worker，并把成功、失败和超时统一转换为回调结果。"""
        job = self.jobs[job_id]
        alert = None
        try:
            async with self.semaphore:
                # 排队不计入实际抓取时间。
                job.status = JobStatus.RUNNING
                job.startedAt = utc_now()
                logger.info("开始任务 runID=%s queryID=%s jobID=%s worker=%s", job.runID, job.queryID, job.jobID, job.worker)
                worker = self.registry.get(job.worker)
                if job.worker == "google_transparency":
                    async with self.google_lock:
                        wait = max(cooldown_seconds(), self.store.breaker_seconds())
                        if wait:
                            result = WorkerResult(status=JobStatus.FAILED, errorCode="GOOGLE_COOLDOWN",
                                                  errorMessage=f"Google 本地冷却剩余 {wait} 秒",
                                                  restrictionType="RATE_LIMITED", scanStats={"cooldown": 1})
                        else:
                            result = await collect_countries(worker, job.payload, self.settings.job_timeout_seconds)
                            alert = self.store.record_google_result(result, cooldown_seconds())
                elif job.worker == "meta_library":
                    result = await collect_countries(worker, job.payload, self.settings.job_timeout_seconds)
                else:
                    result = await asyncio.wait_for(worker.run(job.payload), self.settings.job_timeout_seconds)
            self._apply_result(job, result)
        except asyncio.TimeoutError:
            self._apply_result(job, WorkerResult(status=JobStatus.TIMEOUT, errorCode="JOB_TIMEOUT", errorMessage="worker exceeded timeout"))
        except Exception as exc:  # noqa: BLE001 - Worker 异常必须回调 Java
            self._apply_result(job, WorkerResult(status=JobStatus.FAILED, errorCode="WORKER_EXCEPTION", errorMessage=str(exc)[:500]))
        finally:
            job.finishedAt = utc_now()
            # 审计、素材及待发信封一起提交，回执丢失时可重发同一份内容。
            payload = self._payload(job)
            self.store.save_finished(job, payload.model_dump_json(), url, token)
            try:
                await self.deliver(job_id, job)
                if alert:
                    await alert_google_limit(self.settings, job, alert)
            finally:
                level = logging.ERROR if job.status in (JobStatus.FAILED, JobStatus.TIMEOUT) else logging.INFO
                logger.log(level, "结束任务 runID=%s queryID=%s jobID=%s worker=%s status=%s fetchedCount=%s errorCode=%s",
                           job.runID, job.queryID, job.jobID, job.worker, job.status.value, job.fetchedCount, job.errorCode)
                self.jobs.pop(job_id, None)
                self.tasks.pop(job_id, None)

    @staticmethod
    def _apply_result(job: JobView, result: WorkerResult) -> None:
        """把 Worker 标准结果复制到可查询的任务模型。"""
        job.status = result.status
        job.processedCreatives = result.processedCreatives
        job.seenCreatives = result.seenCreatives
        job.scanStats = result.scanStats
        job.fetchedCount = result.fetchedCount
        job.newCount = result.newCount
        job.updatedCount = result.updatedCount
        # 统一给每条素材补齐查询上下文，平台 Worker 只负责平台字段解析。
        job.items = []
        for item in result.items:
            normalized = dict(item)
            normalized.setdefault("queryID", job.queryID)
            normalized.setdefault("keyword", job.keyword)
            normalized.setdefault("media", job.media)
            configured_function = job.payload.get("creativeFunction")
            # 配置任务使用派发时的分类快照，留空也覆盖平台推断值。
            if job.queryID is not None or "creativeFunction" in job.payload:
                normalized["creativeFunction"] = configured_function or None
            # 内容指纹忽略查询上下文，避免同一素材被不同搜索词发现时误判为内容更新。
            normalized.setdefault("contentHash", _content_hash(normalized))
            job.items.append(normalized)
        job.errorCode = result.errorCode
        job.errorMessage = result.errorMessage
        job.restrictionType = result.restrictionType or _restriction_type(result.errorCode, result.errorMessage)
        job.restrictionEvidence = result.restrictionEvidence or (
            result.errorMessage[:1000] if job.restrictionType and result.errorMessage else None
        )

    @staticmethod
    def _payload(job: JobView) -> CallbackPayload:
        """组装回调契约并发送给 Java；回调失败不覆盖原始抓取状态。"""
        return CallbackPayload(
            runID=job.runID,
            jobID=job.jobID,
            worker=job.worker,
            status=job.status,
            queryID=job.queryID,
            keyword=job.keyword,
            media=job.media,
            collectionDate=(job.finishedAt or utc_now()).date().isoformat(),
            collectedAt=job.finishedAt or utc_now(),
            startedAt=job.startedAt, finishedAt=job.finishedAt, scanStats=job.scanStats,
            windowStart=job.windowStart,
            windowEnd=job.windowEnd,
            fetchedCount=job.fetchedCount,
            newCount=job.newCount,
            updatedCount=job.updatedCount,
            items=job.items, processedCreatives=job.processedCreatives,
            seenCreatives=job.seenCreatives,
            errorCode=job.errorCode,
            errorMessage=job.errorMessage,
            restrictionType=job.restrictionType,
            restrictionEvidence=job.restrictionEvidence,
        )

    async def deliver(self, job_id: str, job: JobView | None = None) -> None:
        """重放已持久化的原始终态；同一进程中每个任务同时只发送一次。"""
        if job_id in self.sending:
            return
        row = self.store.envelope(job_id)
        if row is None:
            return
        self.sending.add(job_id)
        try:
            payload = CallbackPayload.model_validate_json(row["body"])
            context = f"素材发现 worker={payload.worker} 抓取状态={payload.status.value} fetchedCount={payload.fetchedCount}"
            async with self.callback_alerts.watch(row["url"], payload.runID, job_id, context, payload.queryID):
                if row["token"]:
                    await self.callback.send(payload, row["url"], row["token"])
                else:
                    await self.callback.send(payload, row["url"])
            self.store.acknowledged(job_id)
        except Exception as exc:  # 回调失败不覆盖原始 Worker 结果
            self.store.retry_later(job_id)
            if job is None:
                logger.warning("重试回调失败 jobID=%s exception=%s", job_id, type(exc).__name__)
                return
            logger.error("回调失败 runID=%s queryID=%s jobID=%s exception=%s",
                         job.runID, job.queryID, job.jobID, type(exc).__name__)
            job.errorCode = job.errorCode or "CALLBACK_FAILED"
            job.errorMessage = job.errorMessage or str(exc)[:500]
        finally:
            self.sending.discard(job_id)

    async def recover(self) -> None:
        """服务启动即恢复未确认回调，周期扫描同样负责运行期间的重试。"""
        while True:
            try:
                for job_id in self.store.due():
                    await self.deliver(job_id)
            except Exception:
                logger.exception("扫描待确认回调失败")
            await asyncio.sleep(5)


def _content_hash(item: dict) -> str:
    """根据平台素材字段生成稳定指纹，排除查询和抓取时间等上下文。"""
    ignored = {"queryID", "keyword", "media", "collectionDate", "collectedAt", "publicMetrics"}
    content = {key: value for key, value in item.items() if key not in ignored}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _media_for_worker(worker: str) -> str:
    """把 Worker 名称映射为稳定的平台来源值。"""
    if worker.startswith("google"):
        return "GOOGLE_TRANSPARENCY_WEB"
    return "META_LIBRARY_WEB"


def _restriction_type(error_code: str | None, error_message: str | None) -> str | None:
    """把平台挑战和限流错误归一化，供 Java 运行记录保存。"""
    text = f"{error_code or ''} {error_message or ''}".lower()
    if any(token in text for token in ("captcha", "verify you are human", "访问验证", "验证码")):
        return "CAPTCHA_REQUIRED"
    if any(token in text for token in ("429", "rate limit", "too many requests", "暂时不可用", "api_busy")):
        return "RATE_LIMITED"
    if any(token in text for token in ("page_challenge", "access denied", "forbidden", "blocked", "ip")):
        return "IP_RESTRICTED"
    return None
