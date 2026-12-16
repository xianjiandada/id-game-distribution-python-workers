"""按平台支持的单地区查询执行配置，按广告 ID 合并实际命中的国家。"""

import asyncio
import re
from collections import Counter
from itertools import zip_longest

from ..models import JobStatus, WorkerResult


async def collect_countries(worker, payload, timeout):
    codes = list(dict.fromkeys(str(v).strip().upper() for v in payload.get("countryCodes") or []))
    if any(v in ("ALL", "ANYWHERE") for v in codes):
        codes = []
    if any(not re.fullmatch("[A-Z]{2}", code) for code in codes):
        raise ValueError("国家代码格式错误")
    if payload.get("url") and codes:
        raise ValueError("指定搜索链接时请使用链接中的地区")
    scopes = codes or [None]
    pages = []
    processed = {}
    observed = {}
    failures = []
    stats = Counter()
    limited = None
    last_status = JobStatus.FAILED
    deadline = asyncio.get_running_loop().time() + timeout
    for index, country in enumerate(scopes):
        request = dict(payload, countryCodes=[country] if country else [])
        if country:
            request.update(country=country, region=country)
        budget = (deadline - asyncio.get_running_loop().time()) / (len(scopes) - index)
        request["_countryDeadline"] = asyncio.get_running_loop().time() + budget
        try:
            result = await asyncio.wait_for(worker.run(request), budget)
        except asyncio.TimeoutError:
            result = WorkerResult(status=JobStatus.TIMEOUT, errorCode="JOB_TIMEOUT", errorMessage="地区查询超时")
        except Exception as exc:
            result = WorkerResult(status=JobStatus.FAILED, errorCode="WORKER_EXCEPTION", errorMessage=str(exc)[:300])
        for item in result.items:
            request_regions = [country] if country else []
            # 与平台主动披露的覆盖地区分别保留，筛选字段收录两类有依据的地区。
            item["requestRegions"] = request_regions
            item["regions"] = sorted(set(request_regions + item.get("regions", [])))
        for entry in result.seenCreatives:
            key = entry["externalAdID"]
            hit = observed.setdefault(key, {"externalAdID": key})
            if country:
                hit.setdefault("regions", []).append(country)
            if entry.get("lastShown"):
                hit["lastShown"] = max(hit.get("lastShown", 0), entry["lastShown"])
        if len(scopes) == 1:
            result.seenCreatives = list(observed.values())
            return result
        stats.update(result.scanStats)
        # 各地区共用配置级去重。跨地区重复命中时保留最有用的结果。
        rank = {"FAILED": 0, "NO_MEDIA": 1, "SKIPPED": 2, "SUCCESS": 3, "REMOVED": 4}
        for entry in result.processedCreatives:
            key = entry["externalAdID"]
            previous = processed.get(key)
            if previous is None or rank[entry["status"]] > rank[previous["status"]]:
                processed[key] = dict(entry)
            timestamps = [int(e["lastShown"]) for e in (previous, entry) if e and str(e.get("lastShown")).isdigit()]
            if timestamps:
                processed[key]["lastShown"] = max(timestamps)
        pages.append(result.items)
        if result.status != JobStatus.SUCCESS:
            failures.append(f"{country}: {result.errorMessage or result.status.value}")
            last_status = result.status
            if result.errorCode == "GOOGLE_RATE_LIMITED":
                # 同一轮其他地区共享冷却，保留已完成地区和本地区的部分结果。
                limited = result
                break

    # 轮流取各国结果，拉取条数对整次运行生效。重复素材合并所有命中国家。
    limit = int(payload.get("maxResults") or 0)
    items = {}
    for group in zip_longest(*pages):
        for item in group:
            if not item:
                continue
            key = item["externalAdID"]
            if key in items:
                for field in ("regions", "requestRegions"):
                    items[key][field] = sorted(set(items[key][field] + item[field]))
            elif limit <= 0 or len(items) < limit:
                items[key] = item
    status = JobStatus.SUCCESS
    # 超出整次运行条数的创意不能标为已入库。
    returned = {item["externalAdID"] for page in pages for item in page}
    seen = [v for k, v in processed.items() if k in items or k not in returned]
    if limited:
        return WorkerResult(status=JobStatus.PARTIAL_SUCCESS if items else JobStatus.FAILED,
                            items=list(items.values()), fetchedCount=len(items), newCount=len(items),
                            processedCreatives=seen, seenCreatives=list(observed.values()), scanStats=dict(stats), errorCode=limited.errorCode, restrictionType="RATE_LIMITED",
                            errorMessage=limited.errorMessage, restrictionEvidence=limited.restrictionEvidence)
    if failures:
        status = JobStatus.PARTIAL_SUCCESS if items or len(failures) < len(scopes) else last_status
    return WorkerResult(status=status, processedCreatives=seen, seenCreatives=list(observed.values()), scanStats=dict(stats), items=list(items.values()), fetchedCount=len(items), newCount=len(items),
                        errorCode="COUNTRY_QUERY_FAILED" if failures else None,
                        errorMessage=" | ".join(failures)[:500] or None)
