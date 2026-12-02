"""按原视频 ID 补全自制素材字段。"""

import asyncio

from fastapi import APIRouter, HTTPException

from .config import settings
from .youtube_meta import enrich, youtube_video_url

router = APIRouter(prefix="/custom/youtube")
slots = asyncio.Semaphore(max(1, settings.max_concurrent_jobs))


def watch_url(video_id: str) -> str:
    url = youtube_video_url(video_id)
    if not url:
        raise HTTPException(400, "无效的 YouTube 视频 ID")
    return url


@router.get("/{video_id}/metadata")
async def metadata(video_id: str):
    watch_url(video_id)
    async with slots:
        item, = await enrich([{"youtubeVideoId": video_id}])
    if not item.get("youtubeTitle") and item.get("youtubeViewCount") is None and not item.get("youtubeDurationSeconds"):
        raise HTTPException(422, "未读取到 YouTube 公开元数据")
    return item
