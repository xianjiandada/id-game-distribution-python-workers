"""公开指标的统一数值、区间及观测时间格式。"""

import re
import time

META_CODES = ("META_IMPRESSIONS", "META_REACH_EU", "META_REACH_UK")


def reading(code, value=None, *, failed=False):
    """精确值、披露区间、未披露和访问失败分别保存；零是有效读数。"""
    raw = str(value).strip() if value is not None else ""
    result = {"code": code, "status": "FAILED" if failed else "UNDISCLOSED"}
    if not raw or failed:
        return result
    result["raw"] = raw[:180]
    digits = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
    match = re.fullmatch(rf"({digits})(?:\s*[-–—]\s*({digits}))?", raw)
    if match:
        low = int(match[1].replace(",", ""))
        high = int((match[2] or match[1]).replace(",", ""))
        if 0 <= low <= high <= 2**63 - 1:
            result.update(low=low, high=high, status="OK" if low == high else "RANGE")
            return result
    # 开放区间及本地化文本保留原文，不参与精确增长排序。
    result["status"] = "TEXT"
    return result


def meta_readings(data):
    regions = data.get("transparency") or {}
    return [reading(META_CODES[0], data.get("impressions")),
            reading(META_CODES[1], (regions.get("EU") or {}).get("reach")),
            reading(META_CODES[2], (regions.get("UK") or {}).get("reach"))]


def observation(values):
    return {"checkedAt": time.time_ns() // 1_000_000, "values": values}
