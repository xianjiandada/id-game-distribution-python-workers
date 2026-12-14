"""Google 抓取的本地冷却维护接口，供管理员核对异常记录。"""

import logging
import sqlite3

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .workers.google_transparency.worker import active_cooldowns, cooldown_seconds, reset_cooldown

logger = logging.getLogger("uvicorn.error")


router = APIRouter(prefix="/admin/google/cooldowns")


class ResetRequest(BaseModel):
    """每次只处理一个域名，操作人和原因写入审计日志。"""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    host: str = Field(min_length=1, max_length=253, pattern=r"^[a-zA-Z0-9.-]+$")
    operator: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=256)


@router.get("")
async def list_cooldowns(request: Request) -> dict:
    """并列展示内存和持久化状态，便于发现两者不一致的情况。"""
    memory = active_cooldowns()
    saved = dict(request.app.state.jobs.store.google_cooldowns())
    breaker = request.app.state.jobs.store.breaker_seconds()
    return {"googleCooldownSeconds": max(cooldown_seconds(), breaker), "breakerSeconds": breaker, "cooldowns": [
        {"host": host, "remainingSeconds": memory.get(host, 0), "untilEpoch": saved.get(host)}
        for host in sorted(memory.keys() | saved.keys())
    ]}


@router.post("/reset")
async def clear_cooldown(body: ResetRequest, request: Request) -> dict:
    """重置本地异常冷却。不会派发新任务，也不会修改请求间隔。"""
    host = body.host.lower()
    store = request.app.state.jobs.store
    remaining = active_cooldowns().get(host, 0)
    try:
        until = dict(store.google_cooldowns()).get(host)
        cleared = reset_cooldown(host, store)
    except sqlite3.Error as exc:
        raise HTTPException(503, "冷却记录重置失败，内存状态已保留") from exc
    logger.warning("Google 冷却重置 host=%s operator=%r reason=%r untilEpoch=%s remainingSeconds=%d cleared=%s",
                   host, body.operator, body.reason, until, remaining, cleared)
    return {"host": host, "cleared": cleared, "previousRemainingSeconds": remaining,
            "googleCooldownSeconds": max(cooldown_seconds(), store.breaker_seconds())}
