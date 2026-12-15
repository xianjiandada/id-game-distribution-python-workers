"""Python Worker 本地任务数据库，默认使用 SQLite 作为运行审计和断点记录。"""

from collections.abc import Iterator
from contextlib import contextmanager
import json
import math
import time
import sqlite3
from pathlib import Path

from .models import JobView


class JobStore:
    """保存 Worker 任务和素材结果；Java Manager 仍是业务主库。"""

    def __init__(self, database_path: str) -> None:
        """创建 SQLite 数据库目录并确保审计表存在。"""
        self.database_path = database_path
        if database_path != ":memory:":
            Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """为一次读写打开连接，提交或回滚后立即关闭底层句柄。"""
        connection = sqlite3.connect(self.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        """初始化任务表和素材表；唯一键保证同一素材不会重复保存。"""
        with self._connect() as connection:
            connection.executescript(
                """
                -- worker_job 保存 Python 任务的状态、计数、错误和时间。
                CREATE TABLE IF NOT EXISTS worker_job (
                    -- Python 任务唯一 ID。
                    jobID TEXT PRIMARY KEY,
                    -- Java 业务运行 ID，可为空以支持独立本地任务。
                    runID TEXT,
                    -- Java 侧素材查询配置 ID。
                    queryID TEXT,
                    -- 本次运行的搜索词或广告主名称。
                    keyword TEXT,
                    -- Worker 注册名称。
                    worker TEXT NOT NULL,
                    -- 任务当前状态。
                    status TEXT NOT NULL,
                    -- Worker 原始请求参数 JSON。
                    payloadJson TEXT NOT NULL,
                    -- 抓取素材总数。
                    fetchedCount INTEGER NOT NULL DEFAULT 0,
                    -- 新素材数量。
                    newCount INTEGER NOT NULL DEFAULT 0,
                    -- 更新素材数量。
                    updatedCount INTEGER NOT NULL DEFAULT 0,
                    -- 机器可读错误码。
                    errorCode TEXT,
                    -- 错误或人工介入说明。
                    errorMessage TEXT,
                    -- 访问限制分类和证据摘要。
                    restrictionType TEXT,
                    restrictionEvidence TEXT,
                    -- 任务接收时间。
                    acceptedAt TEXT NOT NULL,
                    -- Worker 开始执行时间。
                    startedAt TEXT,
                    -- Worker 结束时间。
                    finishedAt TEXT
                );
                -- Google 提供的冷却期限需跨重启保留，使用 Unix 秒。
                CREATE TABLE IF NOT EXISTS google_breaker (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    failures INTEGER NOT NULL,
                    untilEpoch REAL NOT NULL
                );
                INSERT OR IGNORE INTO google_breaker VALUES (1,0,0);
                CREATE TABLE IF NOT EXISTS google_cooldown (
                    host TEXT PRIMARY KEY, untilEpoch REAL NOT NULL
                );
                -- 回执确认前保留原始信封，重启后按可重试时间恢复。
                CREATE TABLE IF NOT EXISTS worker_callback (
                    jobID TEXT PRIMARY KEY, body TEXT NOT NULL, url TEXT, token TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0, nextAttempt INTEGER NOT NULL DEFAULT 0
                );
                -- worker_item 保存平台素材快照，按来源和外部素材 ID 幂等。
                CREATE TABLE IF NOT EXISTS worker_item (
                    -- 平台或标准化来源名称。
                    media TEXT NOT NULL,
                    -- 平台侧广告或素材外部 ID。
                    externalAdID TEXT NOT NULL,
                    -- 最近一次保存该素材的 Python 任务 ID。
                    jobID TEXT NOT NULL,
                    -- 查询配置 ID 快照。
                    queryID TEXT,
                    -- 搜索词快照。
                    keyword TEXT,
                    -- 素材标准化 JSON 快照。
                    itemJson TEXT NOT NULL,
                    -- 首次发现时间。
                    firstSeenAt TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    -- 最近一次发现或更新的时间。
                    lastSeenAt TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    -- 同一来源和外部 ID 只保留一条。
                    PRIMARY KEY (media, externalAdID),
                    FOREIGN KEY (jobID) REFERENCES worker_job(jobID)
                );
                """
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(worker_job)")}
            for name, definition in (
                ("resultJson", "TEXT"),
                ("restrictionType", "TEXT"),
                ("restrictionEvidence", "TEXT"),
            ):
                if name not in columns:
                    connection.execute(f"ALTER TABLE worker_job ADD COLUMN {name} {definition}")

    def breaker_seconds(self) -> int:
        with self._connect() as db:
            until = db.execute("SELECT untilEpoch FROM google_breaker WHERE id=1").fetchone()[0]
        return max(0, math.ceil(until - time.time()))

    def record_google_result(self, result, host_wait: int) -> str | None:
        """只累计真实 429 且无结果的轮次。到期允许试跑，正常完成才通知恢复。"""
        limited = result.scanStats.get("http429", 0) > 0
        if not limited and result.status.value != "SUCCESS":
            return None
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            failures, until = db.execute("SELECT failures,untilEpoch FROM google_breaker WHERE id=1").fetchone()
            now = time.time()
            if until > now:
                return None
            if not limited or result.items:
                # 部分成功会打断连续失败，但需等真正完成后才发送恢复消息。
                db.execute("UPDATE google_breaker SET failures=0,untilEpoch=? WHERE id=1", (until if limited else 0,))
                return "恢复" if until and not limited else None
            failures += 1
            hours = (0, 0, 2, 6, 24)[min(4, failures)]
            wait = max(host_wait, hours * 3600)
            db.execute("UPDATE google_breaker SET failures=?,untilEpoch=? WHERE id=1",
                       (failures, now + wait if hours else until))
            if 2 <= failures <= 4:
                return f"连续 {failures} 轮 HTTP 429 且无结果，暂停 {wait} 秒"
        return None

    def google_cooldowns(self):
        """读取仍在生效的域名冷却。"""
        with self._connect() as connection:
            return connection.execute(
                "SELECT host, untilEpoch FROM google_cooldown WHERE untilEpoch > CAST(strftime('%s','now') AS INTEGER)"
            ).fetchall()

    def clear_google_cooldown(self, host: str) -> bool:
        """仅清理指定域名的本地冷却，不修改抓取或回调记录。"""
        with self._connect() as connection:
            return connection.execute("DELETE FROM google_cooldown WHERE host=?", (host,)).rowcount > 0

    def save_google_cooldown(self, host: str, until: float) -> None:
        """重复写入只延长冷却，避免较短的等待时间覆盖已有期限。"""
        with self._connect() as connection:
            connection.execute("INSERT INTO google_cooldown VALUES (?, ?) ON CONFLICT(host) "
                               "DO UPDATE SET untilEpoch=max(untilEpoch,excluded.untilEpoch)", (host, until))

    def save_submitted(self, job: JobView) -> None:
        """保存刚接收的任务，由主键拒绝同一 jobID 的重复派发。"""
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO worker_job
                (jobID, runID, queryID, keyword, worker, status, payloadJson,
                 acceptedAt)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.jobID,
                    str(job.runID) if job.runID is not None else None,
                    str(job.queryID) if job.queryID is not None else None,
                    job.keyword,
                    job.worker,
                    job.status.value,
                    json.dumps(job.payload, ensure_ascii=False),
                    job.acceptedAt.isoformat(),
                ),
            )

    def save_finished(self, job: JobView, body: str | None = None, url: str | None = None,
                      token: str | None = None) -> None:
        """更新任务最终状态，并同步保存每条素材的最新快照。"""
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE worker_job SET status=?, fetchedCount=?, newCount=?, updatedCount=?,
                    errorCode=?, errorMessage=?, restrictionType=?, restrictionEvidence=?,
                    startedAt=?, finishedAt=? WHERE jobID=?
                """,
                (
                    job.status.value,
                    job.fetchedCount,
                    job.newCount,
                    job.updatedCount,
                    job.errorCode,
                    job.errorMessage,
                    job.restrictionType,
                    job.restrictionEvidence,
                    job.startedAt.isoformat() if job.startedAt else None,
                    job.finishedAt.isoformat() if job.finishedAt else None,
                    job.jobID,
                ),
            )
            connection.execute("UPDATE worker_job SET resultJson=? WHERE jobID=?", (job.model_dump_json(), job.jobID))
            if body is not None:
                connection.execute("INSERT INTO worker_callback(jobID, body, url, token) VALUES(?,?,?,?)",
                                   (job.jobID, body, url, token))
            for item in job.items:
                media = str(item.get("media") or job.worker)
                external_id = item.get("externalAdID")
                if not external_id:
                    continue
                connection.execute(
                    """
                    INSERT INTO worker_item (media, externalAdID, jobID, queryID, keyword, itemJson)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(media, externalAdID) DO UPDATE SET
                        jobID=excluded.jobID, queryID=excluded.queryID,
                        keyword=excluded.keyword, itemJson=excluded.itemJson,
                        lastSeenAt=CURRENT_TIMESTAMP
                    """,
                    (
                        media,
                        str(external_id),
                        job.jobID,
                        str(item.get("queryID") or job.queryID) if (item.get("queryID") or job.queryID) is not None else None,
                        item.get("keyword") or job.keyword,
                        json.dumps(item, ensure_ascii=False),
                    ),
                )

    def result(self, job_id: str) -> JobView | None:
        """完成后的任务按需读取审计，不在内存长期保留素材正文。"""
        with self._connect() as db:
            row = db.execute("SELECT resultJson FROM worker_job WHERE jobID=?", (job_id,)).fetchone()
        return JobView.model_validate_json(row[0]) if row and row[0] else None

    def due(self) -> list[str]:
        """每次只读取有限的任务编号，避免一次加载全部待回调正文。"""
        with self._connect() as db:
            return [row[0] for row in db.execute(
                "SELECT jobID FROM worker_callback WHERE nextAttempt<=strftime('%s','now') "
                "AND NOT EXISTS (SELECT 1 FROM worker_job j WHERE j.jobID=worker_callback.jobID "
                "AND j.worker='public_metrics') "
                "ORDER BY nextAttempt,jobID LIMIT 16")]

    def envelope(self, job_id: str):
        """只为即将发送的单个任务读取信封。"""
        with self._connect() as db:
            return db.execute("SELECT body,url,token FROM worker_callback WHERE jobID=?", (job_id,)).fetchone()

    def acknowledged(self, job_id: str) -> None:
        """收到 Manager 的幂等确认后清理凭据和待发正文。"""
        with self._connect() as db:
            db.execute("DELETE FROM worker_callback WHERE jobID=?", (job_id,))

    def retry_later(self, job_id: str) -> None:
        """暂时失败按指数退避，最多间隔一小时。"""
        with self._connect() as db:
            db.execute("UPDATE worker_callback SET nextAttempt=strftime('%s','now')+min(3600,10*(1<<min(attempts,9))),"
                       "attempts=attempts+1 WHERE jobID=?", (job_id,))
