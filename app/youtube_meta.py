"""YouTube 视频元数据提取与本地缓存。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
from urllib.parse import quote
from pathlib import Path
from typing import Any

import httpx

from .config import settings
from .metric_reading import observation, reading

_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
_FETCH_LIMIT = 4


def youtube_video_url(video_id: str | None) -> str | None:
    """返回经过校验的 YouTube 观看地址。"""
    value = str(video_id or "").strip()
    return f"https://www.youtube.com/watch?v={value}" if _ID_PATTERN.fullmatch(value) else None


def _ensure_table(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS youtube_video_meta (
            video_id TEXT PRIMARY KEY,
            title TEXT,
            duration_seconds INTEGER,
            language TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    # 兼容旧 SQLite 表，历史数值列无需搬迁；新版本只读取静态元数据。
    if "duration_seconds" not in {row[1] for row in connection.execute("PRAGMA table_info(youtube_video_meta)")}:
        connection.execute("ALTER TABLE youtube_video_meta ADD COLUMN duration_seconds INTEGER")


def _lookup(video_ids: list[str], database_path: str) -> dict[str, dict[str, Any]]:
    if not video_ids:
        return {}
    if database_path != ":memory:":
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database_path, timeout=30) as connection:
        connection.row_factory = sqlite3.Row
        _ensure_table(connection)
        placeholders = ",".join("?" for _ in video_ids)
        rows = connection.execute(
            "SELECT video_id, title, duration_seconds, language "
            f"FROM youtube_video_meta WHERE video_id IN ({placeholders})",
            video_ids,
        ).fetchall()
    return {str(row["video_id"]): dict(row) for row in rows}


def _store(video_id: str, metadata: dict[str, Any], database_path: str) -> None:
    if database_path != ":memory:":
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database_path, timeout=30) as connection:
        _ensure_table(connection)
        connection.execute(
            "INSERT INTO youtube_video_meta "
            "(video_id, title, duration_seconds, language) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(video_id) DO UPDATE SET title=COALESCE(excluded.title, title), "
            "language=COALESCE(excluded.language, language), "
            "duration_seconds=COALESCE(excluded.duration_seconds, duration_seconds), "
            "updated_at=CURRENT_TIMESTAMP",
            (
                video_id,
                metadata.get("title") or None,
                metadata.get("duration_seconds"),
                metadata.get("language") or None,
            ),
        )


def _fetch_oembed(video_id: str) -> dict[str, Any] | None:
    """通过 YouTube oEmbed 获取公开标题，避免依赖页面脚本和 yt-dlp。"""
    url = "https://www.youtube.com/oembed?format=json&url=" + quote(
        f"https://www.youtube.com/watch?v={video_id}", safe=""
    )
    try:
        response = httpx.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
            follow_redirects=True,
        )
        if response.status_code != 200:
            return None
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    title = str(payload.get("title") or "").strip()
    if not title:
        return None
    return {
        "title": title,
        "author_name": str(payload.get("author_name") or "").strip(),
    }


def _view_count(value: Any) -> int | None:
    digits = str(value)
    return int(digits) if re.fullmatch(r"[0-9]{1,18}", digits) else None


def video_status(player: dict) -> int | None:
    """仅识别播放器给出的明确结论。登录验证、通用不可用和网络异常不改变状态。"""
    status = player.get("playabilityStatus") or {}
    if not isinstance(status, dict):
        return None
    if status.get("status") == "OK":
        return 0
    if status.get("status") not in ("ERROR", "UNPLAYABLE", "LOGIN_REQUIRED"):
        return None
    reason = str(status.get("reason") or "").casefold()
    if any(term in reason for term in (
        "this video has been removed for violating", "this video has been removed by the uploader",
        "this video has been deleted by the uploader", "account associated with this video has been terminated",
        "该视频已被上传者移除", "此视频已被上传者删除",
    )) or ("违反" in reason and "已被移除" in reason):
        return 2
    if any(term in reason for term in (
        "private video", "this video is private", "not available in your country",
        "not made this video available in your country", "此视频为私享视频", "私享视频", "私人视频",
        "您所在的国家/地区无法观看",
    )):
        return 1
    return None


def youtube_observation(metadata):
    point = observation([reading("YOUTUBE_VIEWS", (metadata or {}).get("view_count"), failed=metadata is None)])
    if metadata and metadata.get("youtubeStatus") is not None:
        point["youtubeStatus"] = metadata["youtubeStatus"]
    return point


def _fetch_sync(video_id: str) -> dict[str, Any] | None:
    """读取原视频播放器公开的累计播放量，保留仅有标题的部分结果。"""
    try:
        response = httpx.get(youtube_video_url(video_id), headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US"},
                             timeout=12, follow_redirects=True)
        if response.status_code in (403, 429):
            return None
        if response.is_success:
            marker = re.search(r"\bytInitialPlayerResponse\s*=\s*", response.text)
            if marker:
                player, _ = json.JSONDecoder().raw_decode(response.text, marker.end())
                details = player.get("videoDetails") if isinstance(player, dict) else None
                state = video_status(player) if isinstance(player, dict) else None
                if isinstance(details, dict) and details.get("videoId") not in (None, video_id):
                    return None
                if state in (1, 2):
                    return {"youtubeStatus": state}
                if isinstance(details, dict) and details.get("videoId") == video_id:
                    return {"youtubeStatus": state, "title": details.get("title"), "view_count": _view_count(details.get("viewCount")),
                            "duration_seconds": _view_count(details.get("lengthSeconds")) or None}
    except (httpx.HTTPError, ValueError):
        pass
    oembed = _fetch_oembed(video_id)
    if oembed:
        return oembed
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--dump-single-json",
        "--skip-download",
        "--no-warnings",
        "--no-playlist",
        "--ignore-errors",
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=35,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return None
    output = (process.stdout or "").strip()
    if not output:
        return None
    try:
        payload = json.loads(output.splitlines()[-1])
    except (IndexError, ValueError):
        return None
    if not isinstance(payload, dict) or not payload.get("title"):
        return None
    return {
        "title": str(payload.get("title") or "").strip(),
        "view_count": _view_count(payload.get("view_count")),
        "duration_seconds": _view_count(payload.get("duration")) or None,
        "language": str(payload.get("language") or payload.get("original_language") or "").strip(),
    }


async def enrich(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为素材补充 YouTube URL、标题和播放量，并写入本地缓存。"""
    ids = list(dict.fromkeys(str(item.get("youtubeVideoId") or "").strip() for item in items))
    ids = [video_id for video_id in ids if _ID_PATTERN.fullmatch(video_id)]
    if not ids:
        return items
    cached = await asyncio.to_thread(_lookup, ids, settings.database_path)
    # 数值必须来自本轮公开响应；本地缓存只用于补齐标题、语言和时长。
    semaphore = asyncio.Semaphore(_FETCH_LIMIT)

    async def fetch(video_id: str):
        async with semaphore:
            metadata = await asyncio.to_thread(_fetch_sync, video_id)
            return video_id, metadata, youtube_observation(metadata)

    fetched = await asyncio.gather(*(fetch(video_id) for video_id in ids))
    points = {}
    for video_id, metadata, point in fetched:
        points[video_id] = point
        if metadata:
            await asyncio.to_thread(_store, video_id, metadata, settings.database_path)
        cached.setdefault(video_id, {}).update({k: v for k, v in (metadata or {}).items() if v is not None and v != ""})
    for item in items:
        video_id = str(item.get("youtubeVideoId") or "").strip()
        if not _ID_PATTERN.fullmatch(video_id):
            continue
        item["publicMetrics"] = points[video_id]
        item["youtubeVideoUrl"] = youtube_video_url(video_id)
        metadata = cached.get(video_id)
        if metadata:
            item["youtubeTitle"] = metadata.get("title") or None
            item["youtubeViewCount"] = metadata.get("view_count")
            item["youtubeDurationSeconds"] = metadata.get("duration_seconds")
            if metadata.get("language"):
                item["language"] = metadata["language"]
    return items
