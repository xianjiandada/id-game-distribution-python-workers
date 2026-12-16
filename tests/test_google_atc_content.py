from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.models import JobStatus
from app.workers.google_transparency.worker import GoogleTransparencyWorker


def test_text_renderer_attribute_preserves_copy_and_ignores_display_domain():
    source = (r'<c-wiz data-p\x3d\x22%.@.[1,[\x26quot;Find your files\x26quot;,'
              r'\x26quot;Photos \x26amp; videos\x26quot;,\x26quot;example.com\x26quot;,null]]\x22>')
    preview = GoogleTransparencyWorker._parse_atc_preview(source)
    assert preview["copyText"] == "Find your files\nPhotos & videos"
    assert preview["landingUrl"] is None


def test_quoted_preview_copy_keeps_apostrophes_and_escaped_quotes():
    body = r'''{"headline":"L'été en famille","description":"Try \"Restore\" today"}'''
    preview = GoogleTransparencyWorker._parse_atc_preview(body)
    assert preview["copyText"] == """L'été en famille\nTry "Restore" today"""


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected_code", [(200, "GOOGLE_SEARCH_INPUT_UNAVAILABLE"), (429, "GOOGLE_RATE_LIMITED")])
async def test_company_search_can_open_during_preview_cooldown(monkeypatch, status, expected_code):
    from app.workers.google_transparency import worker as module

    search_host = "adstransparency.google.com"
    cooldowns = {"displayads-formats.googleusercontent.com": module.time.monotonic() + 600}
    monkeypatch.setattr(module, "_cooldowns", cooldowns)
    monkeypatch.setattr(module, "_consecutive_limits", {})
    response = SimpleNamespace(url=f"https://{search_host}/", status=status, ok=status == 200,
                               headers={"retry-after": "120"})
    page = MagicMock()
    page.goto = AsyncMock(return_value=response)
    page.wait_for_timeout = AsyncMock()
    page.locator.return_value.count = AsyncMock(return_value=0)
    browser = AsyncMock()
    browser.new_context.return_value.new_page.return_value = page
    manager = MagicMock()
    manager.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
    monkeypatch.setattr(module, "async_playwright", lambda: manager)

    worker = GoogleTransparencyWorker()
    payload = {"keyword": "Test company"}
    result = await worker.run(payload)
    assert result.errorCode == expected_code
    page.goto.assert_awaited_once()
    if status == 429:
        assert cooldowns[search_host] > module.time.monotonic() + 115
        assert (await worker.run(payload)).errorCode == expected_code
        page.goto.assert_awaited_once()
    else:
        assert search_host not in cooldowns


@pytest.mark.asyncio
@pytest.mark.parametrize("next_page", [True, False])
async def test_empty_previews_do_not_fill_the_quota(monkeypatch, next_page):
    worker = GoogleTransparencyWorker()
    empty = {"2": "CR1", "3": {"1": {"4": "https://preview.test/empty"}}}
    pages = [{"1": [empty]}]
    if next_page:
        pages[0]["2"] = "next"
        landing = {"2": "CR2", "3": {"1": {"4": "https://preview.test/landing"}}}
        pages.append({"1": [empty, landing]})
    rpc = AsyncMock(side_effect=pages)
    monkeypatch.setattr(worker, "_atc_rpc", rpc)
    detail = AsyncMock(return_value={"17": [{"1": 2724}, {"1": "2484"}, {"1": 2724}, {"1": 999999}]})
    monkeypatch.setattr(GoogleTransparencyWorker, "_atc_detail", detail)

    async def get_preview(client, url):
        text = '{"finalUrl":"https://store.test/product"}' if url.endswith("/landing") else ""
        return httpx.Response(200 if text else 404, text=text)

    monkeypatch.setattr(httpx.AsyncClient, "get", get_preview)
    result = await worker.run({"keyword": "AR09354817122947039233", "maxResults": 1})
    assert result.status == JobStatus.SUCCESS
    assert result.fetchedCount == len(result.items) == int(next_page)
    if next_page:
        assert result.items[0]["externalAdID"] == "CR2"
        assert result.items[0]["landingUrl"] == "https://store.test/product"
        assert result.items[0]["regions"] == []
    detail.assert_not_awaited()
    assert rpc.await_count == len(pages)


def test_atc_country_filter_matches_the_public_search():
    worker = GoogleTransparencyWorker()
    assert "8" not in worker._atc_search_payload("AR1")["3"]
    assert worker._atc_search_payload("AR1", region="US")["3"]["8"] == [2840]
    assert worker._atc_regions({}) == []

@pytest.mark.parametrize("markup, key, expected", [
    ('<img src="https://tpc.googlesyndication.com/archive/simgad/123">', "mediaUrl",
     "https://tpc.googlesyndication.com/archive/simgad/123"),
    ("<div>Recover deleted photos</div><script>ignored</script>", "copyText", "Recover deleted photos"),
])
@pytest.mark.asyncio
async def test_inline_preview_without_script(monkeypatch, markup, key, expected):
    worker = GoogleTransparencyWorker()
    monkeypatch.setattr(worker, "_atc_rpc", AsyncMock(return_value={"1": [{"2": "CR42", "3": {"3": {"2": markup}}}]}))
    monkeypatch.setattr(worker, "_atc_detail", AsyncMock(return_value={}))
    result = await worker.run({"keyword": "AR09354817122947039233", "maxResults": 1})
    assert result.items[0][key] == expected


@pytest.mark.asyncio
async def test_rate_limited_preview_is_excluded_and_host_cools_down(monkeypatch):
    worker = GoogleTransparencyWorker()
    creative = {"2": "CR42", "3": {"1": {"4": "https://preview.test/ad.js"}}}
    monkeypatch.setattr(worker, "_atc_rpc", AsyncMock(return_value={"1": [creative]}))
    monkeypatch.setattr(worker, "_atc_detail", AsyncMock(return_value={}))
    from app.workers.google_transparency import worker as module
    monkeypatch.setattr(module, "_cooldowns", {})
    get = AsyncMock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    result = await worker.run({"keyword": "AR09354817122947039233", "maxResults": 1})
    assert result.items == [] and result.fetchedCount == 0
    assert result.status == JobStatus.FAILED and result.restrictionType == "RATE_LIMITED"
    repeated = await worker.run({"keyword": "AR09354817122947039233", "maxResults": 1})
    assert repeated.items == []
    assert get.await_count == 1


def test_google_snapshot_alone_is_not_content():
    from app.workers.google_transparency.worker import _has_content
    assert not _has_content({"snapshotUrl": "https://adstransparency.google.com/creative/CR1"})
    for field in ("mediaUrl", "previewImageUrl", "youtubeVideoId", "copyText", "landingUrl"):
        assert _has_content({field: "value"})


@pytest.mark.asyncio
async def test_daily_scan_skips_known_and_old_creatives_before_preview(monkeypatch):
    worker = GoogleTransparencyWorker()
    recent = {"1": "1900000000"}
    old = {"1": "1600000000"}
    rpc = AsyncMock(side_effect=[
        {"1": [{"2": "CR1", "7": recent}, {"2": "CR2", "7": old}], "2": "more"},
        {"1": [{"2": "CR3", "7": recent}], "2": "older"},
        {"1": [{"2": "CR4", "7": old}], "2": "stop"},
    ])
    preview = AsyncMock(return_value=([], {"copyText": "Recover files"}, {}))
    monkeypatch.setattr(worker, "_atc_rpc", rpc)
    monkeypatch.setattr(worker, "_atc_preview_urls", preview)
    result = await worker.run({"keyword": "AR09354817122947039233", "windowStart": "2026-11-25T00:00:00+08:00",
                               "knownCreativeIDs": ["CR1"]})
    assert [item["externalAdID"] for item in result.items] == ["CR3"]
    assert rpc.await_count == 3 and preview.await_count == 1


@pytest.mark.asyncio
async def test_candidate_budget_applies_even_if_every_row_is_known(monkeypatch):
    worker = GoogleTransparencyWorker()
    monkeypatch.setattr(worker, "_ATC_MAX_CREATIVES", 2)
    rpc = AsyncMock(return_value={"1": [{"2": "CR1"}, {"2": "CR2"}, {"2": "CR3"}], "2": "more"})
    preview = AsyncMock()
    monkeypatch.setattr(worker, "_atc_rpc", rpc)
    monkeypatch.setattr(worker, "_atc_preview_urls", preview)
    result = await worker.run({"keyword": "AR09354817122947039233", "knownCreativeIDs": ["CR1", "CR2"]})
    assert result.status == JobStatus.SUCCESS and result.items == []
    assert result.seenCreatives == [{"externalAdID": "CR1"}, {"externalAdID": "CR2"}]
    rpc.assert_awaited_once()
    preview.assert_not_awaited()


@pytest.mark.asyncio
async def test_actual_hits_survive_rate_limit_and_callback_retry(monkeypatch):
    from datetime import datetime, timezone
    from app.models import JobView
    from app.service import JobService
    from app.workers.google_transparency.worker import _RateLimited

    worker = GoogleTransparencyWorker()
    rows = [{"2": "CR1", "7": {"1": "1799000000"}}, {"2": "CR1", "7": {"1": 1799000010}},
            {"2": "CR2", "7": {"1": 100}}, {"2": "CR3"}]
    monkeypatch.setattr(worker, "_atc_rpc", AsyncMock(side_effect=[{"1": rows, "2": "next"}, _RateLimited("429")]))
    preview = AsyncMock()
    monkeypatch.setattr(worker, "_atc_preview_urls", preview)
    result = await worker.run({"keyword": "AR09354817122947039233", "windowStart": "2026-11-25T00:00:00Z",
                               "knownCreativeIDs": ["CR1", "CR2", "CR3", "CR4"]})
    assert result.errorCode == "GOOGLE_RATE_LIMITED"
    preview.assert_not_awaited()
    now = datetime.now(timezone.utc)
    job = JobView(jobID="test", runID=1, worker="google_transparency", status=result.status,
                  payload={}, acceptedAt=now, finishedAt=now)
    JobService._apply_result(job, result)
    payload = JobService._payload(JobView.model_validate_json(job.model_dump_json()))
    assert not payload.items and not payload.processedCreatives
    assert payload.seenCreatives == [{"externalAdID": "CR1", "lastShown": 1799000010}, {"externalAdID": "CR3"}]


@pytest.mark.asyncio
async def test_web_known_card_records_only_observed_id():
    page = MagicMock(url="https://adstransparency.google.com/advertiser/AR123")
    name, cards, scripts, link = (MagicMock() for _ in range(4))
    page.locator.side_effect = [name, cards]
    name.count = scripts.count = AsyncMock(return_value=0)
    cards.count = link.first.count = AsyncMock(return_value=1)
    link.first.get_attribute = AsyncMock(return_value="/advertiser/AR123/creative/CR123")
    cards.nth.return_value.get_attribute = AsyncMock(return_value="Ad")
    cards.nth.return_value.locator.side_effect = [scripts, link]
    hits = {}
    assert await GoogleTransparencyWorker._parse_creatives(
        page, 10, "ANYWHERE", 1000, {"CR123", "CR222"}, observed=hits) == ([], None)
    assert hits == {"CR123": {"externalAdID": "CR123"}}


@pytest.mark.asyncio
async def test_multi_country_merges_hits_and_preserves_limited_results():
    from app.models import WorkerResult
    from app.workers.countries import collect_countries

    worker = SimpleNamespace(run=AsyncMock(side_effect=[
        WorkerResult(items=[{"externalAdID": "CR2"}],
                     processedCreatives=[{"externalAdID": "CR2", "status": "REMOVED", "lastShown": "70"}],
                     seenCreatives=[{"externalAdID": "CR1", "lastShown": 80}]),
        WorkerResult(status=JobStatus.FAILED, errorCode="GOOGLE_RATE_LIMITED",
                     processedCreatives=[{"externalAdID": "CR2", "status": "FAILED", "lastShown": "75"}],
                     seenCreatives=[{"externalAdID": "CR1", "lastShown": 60}]),
    ]))
    result = await collect_countries(worker, {"countryCodes": ["JP", "US", "FR"]}, 60)
    assert result.status == JobStatus.PARTIAL_SUCCESS and worker.run.await_count == 2
    assert result.seenCreatives == [{"externalAdID": "CR1", "regions": ["JP", "US"], "lastShown": 80}]
    assert result.processedCreatives == [{"externalAdID": "CR2", "status": "REMOVED", "lastShown": 75}]


@pytest.mark.asyncio
async def test_detail_rate_limit_preserves_already_extracted_copy(monkeypatch):
    from app.workers.google_transparency.worker import _RateLimited
    worker = GoogleTransparencyWorker()
    rows = [{"2": "CR9", "3": {"3": {"2": "<div>Recover files</div>"}}}, {"2": "CR10"}]
    monkeypatch.setattr(worker, "_atc_rpc", AsyncMock(return_value={"1": rows}))
    detail = AsyncMock(side_effect=_RateLimited("HTTP 429"))
    monkeypatch.setattr(GoogleTransparencyWorker, "_atc_detail", detail)
    result = await worker.run({"keyword": "AR09354817122947039233"})
    assert result.status == JobStatus.PARTIAL_SUCCESS and result.restrictionType == "RATE_LIMITED"
    assert result.items[0]["copyText"] == "Recover files"
    assert detail.await_count == 1 and detail.await_args.args[-1] == "CR10"
    assert result.scanStats["candidates"] == 2


@pytest.mark.parametrize("markup,expected", [
    ("<VAST><AdTitle>Recover photos</AdTitle><Description><![CDATA[Restore <b>lost</b> photos]]>"
     "</Description></VAST>", "Recover photos\nRestore lost photos"),
    (r'<div data-asoch-targets=\"ochHeadline\">Save <span>files</span></div>'
     '<span data-asoch-targets="ochTitle">Save files</span>'
     '<div data-asoch-targets="ochDescription">Fast<br>recovery</div>', "Save files\nFast recovery"),
    ('<div data-asoch-targets="other">Tracking</div><Impression>https://pixel.test</Impression>'
     '<script><Description>internal</Description></script>'
     '<Description>https://pixel.test</Description>', None),
])
def test_explicit_preview_copy(markup, expected):
    assert GoogleTransparencyWorker._parse_atc_preview(markup)["copyText"] == expected


def test_video_app_metadata_does_not_pollute_copy():
    markup = (
        '<AdTitle>Google Responsive Display Ad Video</AdTitle>'
        '<a data-asoch-targets="ad0,ochAppName">Echo Music-Music Player<br>&amp; MP3</a>'
        '<a data-asoch-targets="ad0,ochAppName">Echo Music-Music Player &amp; MP3</a>'
        '<a data-asoch-targets="ad0,ochBody"><div><span>MP3 Player with Sound Effects</span></div></a>'
        '<a data-asoch-targets="ad0, ochBody">MP3 Player with Sound Effects</a>'
        '<a data-asoch-targets="ad0,ochDescription"><span>Play Music with Superior Sound Quality</span></a>'
        '<a data-asoch-targets="ad0,ochDeveloperName"><div class="metadata-label"><span>DEVELOPER</span>'
        '</div><div>Dorii Games Studio</div></a>'
        '<a data-asoch-targets="ad0,ochAppCategory">Category</a>'
        '<a data-asoch-targets="ad0,ochButton,stateEndcard">Install</a>'
        '<a data-asoch-targets="ad0,ochEndCardAppName">Echo Music-Music Player &amp;…</a>'
    )
    preview = GoogleTransparencyWorker._parse_atc_preview(markup)
    assert preview["productName"] == "Echo Music-Music Player & MP3"
    assert preview["copyText"] == "MP3 Player with Sound Effects"
    assert preview["description"] == "Play Music with Superior Sound Quality"
    assert preview["developerName"] == "Dorii Games Studio"
    assert preview["ctaText"] == "Install"
    assert not preview.get("appCategory") and not preview.get("endCardAppName")


@pytest.mark.parametrize("name,end,expected", [
    ("Future Self™", "Future Self™: AI Face Aging", "Future Self™: AI Face Aging"),
    ("Quick Recovery", "Quick Recovery: File…", "Quick Recovery"),
    ("Quick Recovery", "Other App", "Quick Recovery"),
])
def test_app_only_has_no_invented_copy(name, end, expected):
    preview = GoogleTransparencyWorker._parse_atc_preview(
        f'<a data-asoch-targets="ad0,ochAppName">{name}</a>'
        f'<a data-asoch-targets="ad0,ochEndCardAppName">{end}</a>'
        '<a data-asoch-targets="ad0,ochButton">Install</a>'
        '<AdTitle>Google Responsive Display Ad Video</AdTitle>'
    )
    assert preview["productName"] == expected
    assert not preview["copyText"] and not preview["description"]


@pytest.mark.asyncio
async def test_inline_google_callback_maps_separate_fields(monkeypatch):
    worker = GoogleTransparencyWorker()
    markup = ('<a data-asoch-targets="ad0,ochAppName">Test App</a>'
              '<a data-asoch-targets="ad0,ochBody">Recover files</a>'
              '<a data-asoch-targets="ad0,ochDescription">Get your files back</a>'
              '<a data-asoch-targets="ad0,ochButton">Install</a>')
    rpc = AsyncMock(return_value={"1": [{"2": "CR1", "3": {"3": {"2": markup}}}]})
    monkeypatch.setattr(worker, "_atc_rpc", rpc)
    item = (await worker.run({"keyword": "AR09354817122947039233"})).items[0]
    rpc.assert_awaited_once()
    assert item["title"] == "Test App" and item["copyText"] == "Recover files"
    assert item["description"] == "Get your files back" and item["platformData"]["ctaText"] == "Install"


@pytest.mark.asyncio
async def test_inline_cta_alone_is_not_copy():
    item = {"2": "CR1", "3": {"3": {"2": '<a data-asoch-targets="ad0,ochButton">Install</a>'},
                               "1": {"4": "https://preview.test/video"}}}
    urls, fields, _ = await GoogleTransparencyWorker._atc_preview_urls(None, "AR1", item)
    assert urls == ["https://preview.test/video"] and not fields.get("copyText")


@pytest.mark.asyncio
async def test_web_cards_forward_structured_ad_description():
    page = MagicMock(url="https://adstransparency.google.com/advertiser/AR123")
    name, cards, scripts, link, icon, frames = (MagicMock() for _ in range(6))
    page.locator.side_effect = [name, cards]
    name.count = link.first.count = icon.count = frames.count = AsyncMock(return_value=0)
    cards.count = scripts.count = AsyncMock(return_value=1)
    scripts.first.get_attribute = AsyncMock(return_value="https://preview.test/content.js?creativeId=123")
    card = cards.nth.return_value
    card.get_attribute = AsyncMock(return_value="Ad")
    card.inner_text = AsyncMock(return_value="")
    card.locator.side_effect = [scripts, link, icon, frames]
    markup = ('<a data-asoch-targets="ad0,ochAppName">Reader</a>'
              '<a data-asoch-targets="ad0,ochBody">Read today</a>'
              '<a data-asoch-targets="ad0,ochDescription">Free books</a>')
    page.context.request.get = AsyncMock(return_value=SimpleNamespace(
        status=200, ok=True, text=AsyncMock(return_value=markup)))
    rows, limited = await GoogleTransparencyWorker._parse_creatives(page, 1, "ANYWHERE", 1000)
    assert not limited and len(rows) == 1
    assert rows[0]["title"] == "Reader" and rows[0]["copyText"] == "Read today"
    assert rows[0]["description"] == "Free books"


@pytest.mark.asyncio
async def test_rpc_summary_counts_requests_and_outcomes(monkeypatch, caplog):
    from app.workers.google_transparency import worker as module
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def slot(host):
        module._check_cooldown(host)
        yield

    worker = GoogleTransparencyWorker()
    rows = [{"2": str(i), "3": {"1": {"4": f"https://preview.test/{i}"}}} for i in range(7)]
    rows[1]["7"] = {"1": "1000"}
    monkeypatch.setattr(module, "_cooldowns", {})
    monkeypatch.setattr(module, "_consecutive_limits", {})
    monkeypatch.setattr(module, "_preview_slot", slot)
    monkeypatch.setattr(worker, "_atc_rpc", AsyncMock(return_value={"1": rows}))
    monkeypatch.setattr(worker, "_atc_detail", AsyncMock(return_value={}))
    get = AsyncMock(side_effect=[
        httpx.Response(404), httpx.Response(200, text="opaque"), httpx.Response(200, text="<AdTitle>Keep me</AdTitle>"),
        httpx.Response(429),
    ])
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    payload = {"keyword": "AR09354817122947039233", "knownCreativeIDs": ["0"], "windowStart": "2026-11-25"}
    with caplog.at_level("INFO", logger="uvicorn.error"):
        result = await worker.run(payload)
        await worker.run(payload)
    assert result.items[0]["format"] == "TEXT"
    logs = [msg for msg in caplog.messages if "抓取汇总" in msg]
    assert len(logs) == 2
    assert "候选=6 窗口外=1 已入库跳过=1 预览请求=4 预览失败=2 预览成功但无内容=1" in logs[0]
    assert "无内容跳过=2 HTTP429=1 冷却拦截=0 返回=1" in logs[0]
    assert "预览请求=0" in logs[1] and "HTTP429=0 冷却拦截=1 返回=0" in logs[1]


@pytest.mark.asyncio
async def test_web_preview_counts_are_isolated_per_run(monkeypatch, caplog):
    import asyncio
    from app.models import WorkerResult

    worker = GoogleTransparencyWorker()
    async def search(payload, keyword):
        response = SimpleNamespace(ok=True, status=200, text=AsyncMock(return_value=payload["markup"]))
        page = MagicMock()
        page.context.request.get = AsyncMock(return_value=response)
        preview = await worker._extract_script_preview(page, f"https://{keyword}.test/ad", 1000)
        return WorkerResult(items=[preview] if preview.get("copyText") else [])

    monkeypatch.setattr(worker, "_search_web", search)
    with caplog.at_level("INFO", logger="uvicorn.error"):
        await asyncio.gather(worker.run({"keyword": "empty", "markup": ""}),
                             worker.run({"keyword": "full", "markup": '<span data-asoch-targets="ochBody">Try App</span>'}))
    logs = [msg for msg in caplog.messages if "抓取汇总" in msg]
    assert len(logs) == 2
    for msg in logs:
        assert "route=WEB" in msg and "预览请求=1" in msg
        empty = "keyword=empty" in msg
        assert f"预览成功但无内容={int(empty)}" in msg and f"返回={int(not empty)}" in msg


@pytest.mark.asyncio
async def test_rpc_pacing_cooldown_and_resume_after_restart(tmp_path, monkeypatch):
    """列表和详情共用请求间隔，重启后仍然遵守 Retry-After。"""
    from app.storage import JobStore
    from app.workers.google_transparency import worker as module

    store = JobStore(str(tmp_path / "cooldown.db"))
    clock = SimpleNamespace(now=0.0, time=module.time.time)
    clock.monotonic = lambda: clock.now

    async def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(module, "_cooldowns", {})
    monkeypatch.setattr(module, "_cooldown_store", store)
    monkeypatch.setattr(module, "_consecutive_limits", {})
    monkeypatch.setattr(module, "_next_rpc", 0)
    client = AsyncMock()
    client.post.side_effect = [httpx.Response(200, json={}),
                               httpx.Response(429, headers={"Retry-After": "3600"}),
                               httpx.Response(200, json={})]
    worker = GoogleTransparencyWorker()
    await worker._atc_rpc(client, "SearchService/SearchCreatives", {})
    with pytest.raises(module._RateLimited):
        await worker._atc_rpc(client, "LookupService/GetCreativeById", {})
    assert clock.now == 1.5
    module._cooldowns.clear()
    module.bind_cooldowns(JobStore(store.database_path))
    assert 3598 <= module.cooldown_seconds() <= 3600
    with pytest.raises(module._RateLimited):
        await worker._atc_rpc(client, "SearchService/SearchCreatives", {})
    assert client.post.await_count == 2
    clock.now += 3601
    await worker._atc_rpc(client, "SearchService/SearchCreatives", {})
    assert client.post.await_count == 3


@pytest.mark.asyncio
async def test_rpc_scan_cap_counts_known_and_skips_extra_details(monkeypatch):
    """500 条是每个地区的扫描上限，已入库的 16 条也占用额度。"""
    rows = [{"2": f"CR{i}", "3": {"3": {"2": "<div>Recover files</div>"}}} for i in range(520)]
    pages = [{"1": rows[i:i + 40], "2": str(i + 40)} for i in range(0, 520, 40)]
    worker = GoogleTransparencyWorker()
    rpc = AsyncMock(side_effect=pages)
    monkeypatch.setattr(worker, "_atc_rpc", rpc)
    detail = AsyncMock()
    monkeypatch.setattr(GoogleTransparencyWorker, "_atc_detail", detail)
    result = await worker.run({"keyword": "AR09354817122947039233",
                               "knownCreativeIDs": [f"CR{i}" for i in range(16)]})
    assert rpc.await_count == 13 and result.fetchedCount == 484
    assert result.scanStats["candidates"] == 500 and result.scanStats["known"] == 16
    detail.assert_not_awaited()


@pytest.mark.asyncio
async def test_country_limit_stops_next_region_and_keeps_disclosed_regions(monkeypatch):
    """详情兜底保留 Google 披露地区，第二地区限流后不再执行第三地区。"""
    from app.workers.countries import collect_countries
    from app.workers.google_transparency.worker import _RateLimited

    worker = GoogleTransparencyWorker()
    rpc = AsyncMock(side_effect=[{"1": [{"2": "CR1"}]}, _RateLimited("HTTP 429")])
    monkeypatch.setattr(worker, "_atc_rpc", rpc)
    detail = AsyncMock(return_value={"17": [{"1": 2724}], "5": [{"3": {"2": "<div>Recover files</div>"}}]})
    monkeypatch.setattr(GoogleTransparencyWorker, "_atc_detail", detail)
    result = await collect_countries(worker, {"keyword": "AR09354817122947039233",
                                             "countryCodes": ["US", "JP", "FR"]}, 900)
    assert result.status == JobStatus.PARTIAL_SUCCESS and result.errorCode == "GOOGLE_RATE_LIMITED"
    assert result.items[0]["regions"] == ["ES", "US"] and result.scanStats["candidates"] == 1
    assert rpc.await_count == 2 and detail.await_count == 1
