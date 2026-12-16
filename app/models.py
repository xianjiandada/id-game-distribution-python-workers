"""任务、状态和回调使用的统一数据模型。"""

from datetime import datetime, timezone
from enum import Enum
from typing import Any
from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    """生成带 UTC 时区的当前时间，统一任务和回调时间格式。"""
    return datetime.now(timezone.utc)


class JobStatus(str, Enum):
    """任务从接收到完成、失败或人工介入所经历的状态。"""
    CREATED = "CREATED"
    DISPATCHED = "DISPATCHED"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    FAILED = "FAILED"
    WAITING_MANUAL = "WAITING_MANUAL"
    TIMEOUT = "TIMEOUT"


class JobSubmitRequest(BaseModel):
    """提交任务的外部请求模型，拒绝未声明字段避免拼写错误。"""
    model_config = ConfigDict(extra="forbid")

    # Worker 注册名，例如 meta_library 或 google_transparency。
    worker: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_\-]+$")
    # Java 侧业务运行 ID，用于回调地址和最终入库关联。
    runID: int | str | None = None
    # 平台专属参数，例如关键词、国家和最大抓取数量。
    payload: dict[str, Any] = Field(default_factory=dict)
    # Java 先登记任务编号和本次运行专用凭据，独立提交可省略。
    jobID: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    callbackToken: str | None = Field(default=None, min_length=32, max_length=128, repr=False)
    # 可选的任务级回调地址；生产建议使用服务端默认地址。
    callbackUrl: str | None = Field(default=None, max_length=500)


class JobSubmitResponse(BaseModel):
    """任务接收接口的快速响应模型。"""
    jobID: str
    runID: int | str | None
    worker: str
    status: JobStatus
    acceptedAt: datetime


class JobView(BaseModel):
    """任务实时状态和抓取结果模型。"""
    jobID: str
    runID: int | str | None
    worker: str
    status: JobStatus
    payload: dict[str, Any]
    # 查询配置 ID，用于把一次抓取归属到具体的查询条件。
    queryID: int | str | None = None
    # 本次运行使用的搜索词或广告主名称快照。
    keyword: str | None = None
    # 统一平台来源快照，避免 Java 只能根据 Worker 名称猜来源。
    media: str | None = None
    # 固定的查询窗口，用于回调 Java 后按同一窗口重试和核对。
    windowStart: datetime | None = None
    windowEnd: datetime | None = None
    restrictionType: str | None = None
    restrictionEvidence: str | None = None
    fetchedCount: int = 0
    newCount: int = 0
    updatedCount: int = 0
    items: list[dict[str, Any]] = Field(default_factory=list)
    errorCode: str | None = None
    errorMessage: str | None = None
    processedCreatives: list[dict[str, Any]] = Field(default_factory=list)
    seenCreatives: list[dict[str, Any]] = Field(default_factory=list)
    scanStats: dict[str, int] = Field(default_factory=dict)
    acceptedAt: datetime
    startedAt: datetime | None = None
    finishedAt: datetime | None = None


class WorkerResult(BaseModel):
    """Worker 实现返回给宿主编排层的统一结果模型。"""
    processedCreatives: list[dict[str, Any]] = Field(default_factory=list)
    seenCreatives: list[dict[str, Any]] = Field(default_factory=list)
    scanStats: dict[str, int] = Field(default_factory=dict)
    status: JobStatus = JobStatus.SUCCESS
    fetchedCount: int = 0
    newCount: int = 0
    updatedCount: int = 0
    items: list[dict[str, Any]] = Field(default_factory=list)
    errorCode: str | None = None
    errorMessage: str | None = None
    restrictionType: str | None = None
    restrictionEvidence: str | None = None


class CallbackPayload(BaseModel):
    """Python 回调 Java Manager 时使用的统一 JSON 契约。"""
    runID: int | str | None
    jobID: str
    worker: str
    status: JobStatus
    # 查询配置上下文，Java 入库后按查询、平台、搜索词和日期统计。
    queryID: int | str | None = None
    keyword: str | None = None
    media: str | None = None
    startedAt: datetime | None = None
    finishedAt: datetime | None = None
    processedCreatives: list[dict[str, Any]] = Field(default_factory=list)
    seenCreatives: list[dict[str, Any]] = Field(default_factory=list)
    scanStats: dict[str, int] = Field(default_factory=dict)
    # 采集日期和采集时间，分别用于按天汇总和精确审计。
    collectionDate: str | None = None
    collectedAt: datetime | None = None
    # 查询窗口快照，重试时保持原窗口，避免日报边界漂移。
    windowStart: datetime | None = None
    windowEnd: datetime | None = None
    fetchedCount: int = 0
    newCount: int = 0
    updatedCount: int = 0
    items: list[dict[str, Any]] = Field(default_factory=list)
    errorCode: str | None = None
    errorMessage: str | None = None
    restrictionType: str | None = None
    restrictionEvidence: str | None = None
