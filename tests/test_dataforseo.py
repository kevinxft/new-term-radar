"""Direct DataForSEO v3 backend tests (no network)."""
import base64
import io
import json
import urllib.error

import pytest

from radar import aisa, backend, competition, dataforseo, feeds, new_sites, review, usecases


def dfs_response(result, cost=0.002, code=20000, message="Ok."):
    return {
        "status_code": 20000,
        "status_message": "Ok.",
        "cost": cost,
        "tasks": [{"status_code": code, "status_message": message, "cost": cost, "result": result}],
    }


def stub_opener(monkeypatch, *answers):
    seen = []
    queue = list(answers)

    def opener(req, timeout):
        seen.append(req)
        item = queue.pop(0)
        if callable(item):
            return item(req, timeout)
        return io.BytesIO(json.dumps(item).encode("utf-8"))

    monkeypatch.setattr(dataforseo._OPENER, "open", opener)
    monkeypatch.setattr(dataforseo.time, "sleep", lambda _: None)
    return seen


def test_auth_header_supports_base64_raw_basic_and_login_password(monkeypatch):
    expected = "Basic " + base64.b64encode(b"user@example.com:secret123").decode("ascii")
    b64 = base64.b64encode(b"user@example.com:secret123").decode("ascii")

    monkeypatch.setenv("DATAFORSEO_API_KEY", b64)
    assert dataforseo.auth_header() == expected

    monkeypatch.setenv("DATAFORSEO_API_KEY", "user@example.com:secret123")
    assert dataforseo.auth_header() == expected

    monkeypatch.setenv("DATAFORSEO_API_KEY", f"Basic {b64}")
    assert dataforseo.auth_header() == expected

    monkeypatch.delenv("DATAFORSEO_API_KEY")
    monkeypatch.setenv("DATAFORSEO_LOGIN", "user@example.com")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "secret123")
    assert dataforseo.auth_header() == expected


def test_direct_dataforseo_takes_priority_over_glasser_and_aisa(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_API_KEY", "u:p")
    monkeypatch.setenv("GLASSER_API_KEY", "g")
    monkeypatch.setattr(backend, "_aisa_key", lambda: "a")
    assert backend.name() == "DataForSEO + Glasser + AIsa"

    asked = []
    monkeypatch.setattr(
        backend.dataforseo,
        "call",
        lambda calls: (asked.append(("dfs", [c["call_id"] for c in calls])), ({c["call_id"]: {"d": 1} for c in calls}, 1200))[1],
    )
    monkeypatch.setattr(
        backend.glasser,
        "call",
        lambda calls: (asked.append(("glasser", [c["call_id"] for c in calls])), ({c["call_id"]: {"g": 1} for c in calls}, 500))[1],
    )
    monkeypatch.setattr(
        backend.aisa,
        "call",
        lambda calls: pytest.fail("should not fall back to AIsa for mapped calls"),
    )

    trends = {"call_id": "t", "tool": review.TOOL, "arguments": {"body": [{"keywords": ["photocraft"]}]}}
    x_call = {"call_id": "x", "tool": "get_twitter_user_last_tweets", "arguments": {"userName": "OpenAI"}}
    out, cost = backend.call([trends, x_call])
    assert out == {"t": {"d": 1}, "x": {"g": 1}} and cost == 1700
    assert asked == [("dfs", ["t"]), ("glasser", ["x"])]


def test_direct_dataforseo_handles_site_operator_queries(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_API_KEY", "u:p")
    page = dfs_response([{"items": [{"type": "organic", "url": "https://chromewebstore.google.com/detail/a/1", "title": "A"}]}], cost=0.002)
    seen = stub_opener(monkeypatch, page)

    items, cost = feeds.google_new({"google_new": ["chromewebstore.google.com/detail"]})
    assert cost == 2000
    assert len(items) == 1
    assert seen[0].full_url == "https://api.dataforseo.com/v3/serp/google/organic/live/regular"
    assert json.loads(seen[0].data)[0]["keyword"] == "site:chromewebstore.google.com/detail"


def test_direct_dataforseo_rest_and_caller_integration(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_API_KEY", "u:p")
    whois_resp = dfs_response([{"total_count": 1, "items": [{"domain": "demo.ai"}]}], cost=0.12)
    vol_resp = dfs_response(
        [{"keyword": "photo to anime", "search_volume": 3600, "monthly_searches": [{"year": 2026, "month": 11, "search_volume": 3600}]}],
        cost=0.05,
    )
    seen = stub_opener(monkeypatch, whois_resp, vol_resp)

    res, cost = backend.rest(new_sites.PATH, {"limit": 1})
    assert res == {"total_count": 1, "items": [{"domain": "demo.ai"}]} and cost == 120000
    assert seen[0].full_url == "https://api.dataforseo.com/v3/domain_analytics/whois/overview/live"

    vols, v_cost = usecases.volumes(["photo to anime"], 2840)
    assert vols["photo to anime"]["volume"] == 3600 and v_cost == 50000
    assert seen[1].full_url == "https://api.dataforseo.com/v3/keywords_data/google_ads/search_volume/live"


def test_direct_dataforseo_budget_guardrail_and_retry(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_API_KEY", "u:p")
    monkeypatch.setenv("DATAFORSEO_MAX_RUN_USD", "0.01")

    def rate_limited(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "0"}, io.BytesIO(b"slow down"))

    ok = dfs_response([{"items": []}], cost=0.012)
    stub_opener(monkeypatch, rate_limited, ok)

    # First call retries once and succeeds, spending $0.012 (> $0.01 cap)
    _, cost = competition.page_one("test keyword", 2840)
    assert cost == 12000

    # Next call is blocked before hitting the network
    with pytest.raises(dataforseo.DataForSeoError, match="budget cap reached"):
        competition.page_one("second keyword", 2840)


def test_missing_non_dfs_key_gives_clear_error_before_spending(monkeypatch):
    monkeypatch.setenv("DATAFORSEO_API_KEY", "u:p")
    monkeypatch.setattr(backend.dataforseo, "call", lambda calls: pytest.fail("must not bill DataForSEO when non-DFS call lacks key"))

    dfs_call = {"call_id": "t", "tool": review.TOOL, "arguments": {"body": [{"keywords": ["x"]}]}}
    x_call = {"call_id": "x", "tool": "get_twitter_user_last_tweets", "arguments": {"userName": "OpenAI"}}
    with pytest.raises(aisa.AisaError, match="non-DataForSEO"):
        backend.call([dfs_call, x_call])
