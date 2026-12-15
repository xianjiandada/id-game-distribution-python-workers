"""Worker 在 Manager 不可用时直接发送飞书告警。"""

import asyncio
import base64
import logging
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .models import JobView

logger = logging.getLogger(__name__)


class ManagerCallbackAlerts:
    """只包裹发送及应答校验，避免把抓取失败或 SQLite 异常误报为 Manager 故障。"""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.notified: set[str] = set()

    @asynccontextmanager
    async def watch(self, url, run_id, job_id, context, query_id=None):
        if not self.settings.feishu_alert_webhook:
            yield
            return
        try:
            host = urlsplit(url or self.settings.java_callback_base_url).hostname or "Manager"
        except ValueError:
            host = "Manager"
        query = f" queryID={query_id}" if query_id is not None else ""
        info = (f"环境={self.settings.app_env} 目标={host}\n{context}\n"
                f"runID={run_id}{query} jobID={job_id}")
        try:
            yield
        except Exception as exc:
            if job_id not in self.notified:
                reason = type(exc).__name__
                if isinstance(exc, httpx.HTTPStatusError):
                    reason += f" HTTP {exc.response.status_code}"
                elif isinstance(exc, ValueError):
                    reason += " 回执格式或确认码异常"
                text = (f"【素材库预警】Worker → Manager 回调失败\n{info}\n"
                        f"CALLBACK_FAILED {reason}，保留结果并自动重试")
                if await _notify(self.settings, run_id, job_id, text):
                    self.notified.add(job_id)
            raise
        if job_id in self.notified:
            self.notified.discard(job_id)
            await _notify(self.settings, run_id, job_id, f"【素材库恢复】Worker → Manager 回调已确认\n{info}")


def _webhook(value: str) -> str:
    if value.startswith("dpapi:"):
        import win32crypt
        encrypted = base64.b64decode(value[6:], validate=True)
        return win32crypt.CryptUnprotectData(encrypted, None, None, None, 1)[1].decode("utf-8")
    return value


async def alert_google_limit(settings: Settings, job: JobView, event: str) -> None:
    if not settings.feishu_alert_webhook:
        return
    message = (f"【Google 素材发现】{event}\n环境={settings.app_env} queryID={job.queryID} runID={job.runID}"
               f"\n扫描={job.scanStats.get('candidates', 0)} 返回={job.fetchedCount}")
    await _send(settings, job, message)


async def _send(settings: Settings, job: JobView, message: str) -> None:
    await _notify(settings, job.runID, getattr(job, "jobID", None), message)


async def _notify(settings: Settings, run_id, job_id: str, message: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await asyncio.wait_for(client.post(
                _webhook(settings.feishu_alert_webhook), json={"msg_type": "text", "content": {"text": message}},
            ), timeout=5)
            response.raise_for_status()
            if response.json().get("code") != 0:
                raise ValueError("飞书机器人未接受告警")
            return True
    except Exception as exc:
        logger.error("飞书通知失败 runID=%s jobID=%s exception=%s", run_id, job_id, type(exc).__name__)
        return False
