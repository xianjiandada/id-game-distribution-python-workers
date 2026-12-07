from app.metric_reading import meta_readings, reading
from app.public_metrics import detail_data


def test_counts_preserve_zero_ranges_and_unknown():
    assert reading("x", 0)["status"] == "OK"
    assert reading("x", "1,000–1,999")["high"] == 1999
    assert reading("x", ">1M")["status"] == "TEXT"
    assert reading("x")["status"] == "UNDISCLOSED"
    assert reading("x", failed=True)["status"] == "FAILED"


def test_meta_ad_scope_and_separate_regions():
    data = {}
    detail_data([{"ad_archive_id": "22", "impressions_with_index": {"impressions_text": "900"}},
                 {"ad_archive_id": "11", "transparency_by_location": {
                     "eu_transparency": {"eu_total_reach": 0}, "uk_transparency": {"total_reach": 2}}}], "11", data)
    impressions, eu, uk = meta_readings(data)
    assert impressions["status"] == "UNDISCLOSED"
    assert (eu["low"], uk["low"]) == (0, 2)
