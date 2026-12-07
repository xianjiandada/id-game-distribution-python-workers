"""公开素材指标采样。小时任务只访问已入库的原视频或广告详情。"""

import asyncio
import re
from urllib.parse import parse_qs
import json

from fastapi import APIRouter, HTTPException
from playwright.async_api import Error as BrowserError, async_playwright

from .metric_reading import meta_readings, observation, reading
from .youtube_meta import _fetch_sync, youtube_video_url
from .workers.meta_library.public_ad import json_documents

router = APIRouter(prefix="/public-metrics")
_slots = asyncio.Semaphore(4)
_meta_slot = asyncio.Semaphore(1)
def detail_data(document, ad_id, data):
    """仅采用当前广告 ID 对应的公开详情，避免把同页推荐广告的数值串入。"""
    if isinstance(document, list):
        for child in document:
            detail_data(child, ad_id, data)
    elif isinstance(document, dict):
        if str(document.get("ad_archive_id", "")) == ad_id:
            data["pageID"] = str(document.get("page_id") or data.get("pageID") or "")
            impressions = (document.get("impressions_with_index") or {}).get("impressions_text")
            if impressions is not None:
                data["impressions"] = impressions
            merge_regions(document, data)
        for child in document.values():
            if isinstance(child, (dict, list)):
                detail_data(child, ad_id, data)


def merge_regions(details, data):
    areas = details.get("transparency_by_location") or {}
    for area, key, field in (("EU", "eu_transparency", "eu_total_reach"),
                             ("UK", "uk_transparency", "total_reach")):
        reach = (areas.get(key) or {}).get(field)
        if reach is not None:
            data.setdefault("transparency", {})[area] = {"reach": reach}


def matches_detail(response, ad_id):
    form = parse_qs(response.request.post_data or "")
    if form.get("fb_api_req_friendly_name") not in (["AdLibraryV3AdDetailsQuery"], ["AdLibraryAdDetailsQuery"]):
        return False
    try:
        return str(json.loads(form.get("variables", ["{}"])[0]).get("adArchiveID")) == ad_id
    except (TypeError, ValueError):
        return False


async def meta_values(ad_id):
    """访问广告库自己的公开详情页，只读取匹配广告的页面数据和详情响应。"""
    data = {}
    async with _meta_slot, async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page(locale="en-US")
            responses = []

            def remember(response):
                if matches_detail(response, ad_id):
                    responses.append(response)

            page.on("response", remember)
            await page.goto(f"https://www.facebook.com/ads/library/?id={ad_id}",
                            wait_until="domcontentloaded", timeout=30000)
            await page.get_by_text(re.compile(rf"Library ID:\s*{ad_id}\b")).first.wait_for(timeout=12000)
            for script in await page.locator('script[type="application/json"]').all_text_contents():
                for document in json_documents(script):
                    detail_data(document, ad_id, data)
            if not responses and not data.get("transparency"):
                # 部分详情页需要展开广告卡片后才提供地区透明度。
                # 深链接会在原列表上方打开同一素材的浮层，最后一个匹配标签属于该浮层。
                label = page.get_by_text(f"Library ID: {ad_id}", exact=True).last
                card = label.locator("xpath=ancestor::div[.//div[normalize-space()='See ad details']][1]")
                button = card.get_by_text("See ad details", exact=True)
                if await button.count():
                    try:
                        async with page.expect_response(lambda resp: matches_detail(resp, ad_id), timeout=8000):
                            await button.click(timeout=3500)
                    except BrowserError:
                        # 同一广告主的列表可打开精确匹配的卡片，避开深链接浮层遮挡。
                        page_id = data.get("pageID", "")
                        if not re.fullmatch(r"[0-9]+", page_id):
                            raise
                        await page.goto("https://www.facebook.com/ads/library/?active_status=all&ad_type=all"
                                        f"&country=ALL&view_all_page_id={page_id}",
                                        wait_until="domcontentloaded", timeout=30000)
                        async with page.expect_response(lambda resp: matches_detail(resp, ad_id), timeout=10000):
                            await button.click(timeout=7500)
            for response in responses:
                for document in json_documents(await response.text()):
                    details = ((document.get("data") or {}).get("ad_library_main") or {}).get("ad_details")
                    if details:
                        merge_regions(details, data)
            return meta_readings(data)
        finally:
            await browser.close()


@router.get("/{platform}/{subject}")
async def sample(platform: str, subject: str):
    """只接受平台标识，不接受外部 URL；每次访问都读取当前公开数值。"""
    if platform == "youtube" and youtube_video_url(subject):
        async with _slots:
            metadata = await asyncio.to_thread(_fetch_sync, subject)
        return observation([reading("YOUTUBE_VIEWS", (metadata or {}).get("view_count"),
                                    failed=metadata is None)])
    if platform == "facebook" and re.fullmatch(r"[0-9]{1,30}", subject):
        return observation(await meta_values(subject))
    raise HTTPException(400, "平台或素材标识无效")
