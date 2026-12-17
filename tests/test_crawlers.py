"""The refusal of unnamed automation on place pages (crawlers.py) and the people count that waits for the page's
script (analytics.py): what is refused, what never is, and who counts as a person."""

from __future__ import annotations

import sqlite3

import pytest
from starlette.testclient import TestClient

from election_atlas import analytics, crawlers, server

VISITOR = "198.51.100.20"
BROWSER = {"user-agent": "Mozilla/5.0 (Macintosh) Chrome/130", "accept-language": "en-US,en;q=0.9",
           "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
OLD_BROWSER = {"user-agent": "Mozilla/5.0 (iPhone) Safari/600", "accept-language": "en-US"}   # sends no fetch metadata
SEARCH = {"referer": "https://www.google.com/"}
CURL = {"user-agent": "curl/8.4.0"}
NAMED = ["ChatGPT-User/1.0", "Claude-User/1.0", "Perplexity-User/1.0", "MistralAI-User/1.0", "OAI-SearchBot/1.0",
         "PerplexityBot/1.0", "Claude-SearchBot/1.0", "Mozilla/5.0 (compatible; Googlebot/2.1)",
         "Mozilla/5.0 (compatible; bingbot/2.0)", "DuckDuckBot/1.1", "Mozilla/5.0 (Macintosh) Applebot/0.1",
         "Mozilla/5.0 (compatible; GPTBot/1.2)", "Mozilla/5.0 (compatible; ClaudeBot/1.0)",
         "meta-externalagent/1.1", "Amazonbot/0.1", "CCBot/2.0",
         "Slackbot-LinkExpanding 1.0", "Twitterbot/1.0", "facebookexternalhit/1.1", "LinkedInBot/1.0"]
PAGES = ["/zip/07102", "/city/nj/newark", "/county/nj/essex", "/state/nj", "/congressional-district/nj-08", "/states"]
OPEN = ["/robots.txt", "/llms.txt", "/llms-full.txt", "/sitemap.xml", "/healthz", "/", "/lookup"]
MCP = {"accept": "application/json, text/event-stream"}


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("ANALYTICS_DB", str(tmp_path / "analytics.db"))
    for v in ("CRAWL_GUARD", "CRAWL_OTHER_PER_MIN", "CRAWL_SUSPECT_PER_MIN", "CRAWL_IP_PER_MIN", "STATS_KEY",
              "DEMO_TRUST_PROXY", "DEMO_TRUST_CLOUDFLARE"):
        monkeypatch.delenv(v, raising=False)
    for part in (analytics.COLLECTOR.counts, analytics.COLLECTOR.uniques, analytics.COLLECTOR.landed,
                 analytics.COLLECTOR.once, analytics.COLLECTOR.pending, crawlers.GUARD.buckets, crawlers.GUARD.clients):
        part.clear()
    yield
    analytics.COLLECTOR.counts.clear()


def make(peer: str = VISITOR) -> TestClient:
    """The site as main() builds it: Analytics outermost, the guard inside, the app (with its stand-in routes) last."""
    app = analytics.Analytics(crawlers.PageGuard(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0"))))
    return TestClient(app, base_url="https://boundarymcp.com", client=(peer, 1234))


@pytest.fixture
def site():
    with make() as c:
        yield c


def stored(kind: str) -> dict:
    analytics.COLLECTOR.flush()
    conn = sqlite3.connect(analytics.db_path())
    try:
        return {(k, s): n for k, s, n in conn.execute("SELECT key, sub, n FROM counts WHERE kind = ?", (kind,))}
    except sqlite3.OperationalError:     # nothing has been written yet
        return {}
    finally:
        conn.close()


def nothing_is_refused(site, headers, paths=PAGES):
    for p in paths:
        r = site.get(p, headers=headers)
        assert r.status_code == 200, (p, headers, r.status_code)


# ---------- who is refused ----------

def test_a_program_that_names_no_one_is_refused_past_its_share(site, monkeypatch):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "3")
    codes = [site.get("/zip/07102", headers=CURL).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    r = site.get("/zip/07102", headers=CURL)
    assert r.headers["retry-after"].isdigit() and int(r.headers["retry-after"]) >= 1
    assert r.headers["cache-control"] == "no-store" and "Too many requests" in r.text


def test_the_whole_class_shares_one_limit_so_one_address_per_page_is_not_a_way_round(monkeypatch):
    monkeypatch.setenv("CRAWL_OTHER_PER_MIN", "1")            # a burst of 4, then one a minute for everyone together
    codes = []
    for n in range(8):
        with make(f"203.0.113.{n + 1}") as c:                 # a new address each time, one page each
            codes.append(c.get(f"/city/nj/newark", headers=CURL).status_code)
    assert codes == [200, 200, 200, 200, 429, 429, 429, 429]


def test_browser_lookalikes_are_limited_apart_from_other_programs(monkeypatch):
    monkeypatch.setenv("CRAWL_SUSPECT_PER_MIN", "1")
    monkeypatch.setenv("CRAWL_OTHER_PER_MIN", "50")
    codes = []
    for n in range(6):
        with make(f"203.0.113.{n + 1}") as c:
            codes.append(c.get("/zip/07102", headers=OLD_BROWSER).status_code)   # no fetch metadata, no referrer
    assert codes == [200, 200, 200, 200, 429, 429]
    with make("203.0.113.99") as c:
        assert c.get("/zip/07102", headers=CURL).status_code == 200              # the other class is untouched


def test_an_empty_user_agent_is_unnamed_automation(site, monkeypatch):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "0")
    assert site.get("/zip/07102", headers={"user-agent": ""}).status_code == 429


# ---------- who is never refused ----------

@pytest.mark.parametrize("ua", NAMED)
def test_named_assistants_search_engines_and_crawlers_are_never_refused(site, monkeypatch, ua):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "0")              # every unnamed request would be refused
    nothing_is_refused(site, {"user-agent": ua})


def test_a_browser_is_never_refused(site, monkeypatch):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "0")
    nothing_is_refused(site, BROWSER)                                    # straight to the page
    nothing_is_refused(site, {**OLD_BROWSER, **SEARCH})                  # an old browser from a search
    nothing_is_refused(site, {**OLD_BROWSER, "referer": "https://chatgpt.com/"})
    nothing_is_refused(site, {**OLD_BROWSER, "referer": "https://news.ycombinator.com/item?id=1"})


def test_a_visitor_whose_page_has_run_its_script_is_never_refused(site, monkeypatch):
    assert site.get("/zip/07102", headers=OLD_BROWSER).status_code == 200
    assert site.post("/api/seen", headers=OLD_BROWSER).status_code == 204
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "0")
    nothing_is_refused(site, {**OLD_BROWSER, "referer": "https://boundarymcp.com/zip/07102"})
    nothing_is_refused(site, OLD_BROWSER)


def test_the_mcp_endpoint_the_json_api_and_the_files_crawlers_read_are_never_limited(site, monkeypatch):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "0")
    monkeypatch.setenv("CRAWL_OTHER_PER_MIN", "0")
    monkeypatch.setenv("CRAWL_SUSPECT_PER_MIN", "0")
    for ua in (CURL, {"user-agent": "python-requests/2.31"}, {"user-agent": ""}, {"user-agent": "Mozilla/5.0"}):
        for p in OPEN:
            assert site.get(p, headers=ua).status_code in (200, 404), p       # none of them is a 429
            assert site.get(p, headers=ua).status_code != 429
        assert site.get("/v1/point", params={"lat": "40.742", "lon": "-74.19"}, headers=ua).status_code == 200
        r = site.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "coverage_summary", "arguments": {}}}, headers={**MCP, **ua})
        assert r.status_code == 200, r.text
    assert stored("refused") == {}


def test_a_post_and_a_head_are_never_refused(site, monkeypatch):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "0")
    assert site.head("/zip/07102", headers=CURL).status_code != 429
    assert site.post("/zip/07102", headers=CURL).status_code != 429


def test_the_guard_can_be_switched_off(site, monkeypatch):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "0")
    assert site.get("/zip/07102", headers=CURL).status_code == 429
    monkeypatch.setenv("CRAWL_GUARD", "off")
    assert site.get("/zip/07102", headers=CURL).status_code == 200


def test_the_bucket_refills(monkeypatch):
    g = crawlers.Guard()
    monkeypatch.setenv("CRAWL_OTHER_PER_MIN", "6")           # a burst of 12, then one every ten seconds
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "100")
    assert [g.check("other-bot", f"c{n}", now=0.0) for n in range(12)] == [0] * 12
    wait = g.check("other-bot", "c99", now=0.0)
    assert wait == 10
    assert g.check("other-bot", "c100", now=9.0) > 0 and g.check("other-bot", "c101", now=10.5) == 0


def test_idle_addresses_are_forgotten(monkeypatch):
    g = crawlers.Guard()
    monkeypatch.setattr(crawlers, "MAX_CLIENTS", 5)
    for n in range(20):
        g.check("other-bot", f"c{n}", now=float(n))
    assert len(g.clients) <= 5


# ---------- what the feed says ----------

def test_refusals_are_counted_apart_from_other_limits(site, monkeypatch):
    monkeypatch.setenv("CRAWL_IP_PER_MIN", "1")
    for p in ("/zip/07102", "/zip/07102", "/city/nj/newark", "/zip/07102"):
        site.get(p, headers=CURL)
    assert stored("refused") == {("other-bot", "zip"): 2, ("other-bot", "city"): 1} \
        or sum(stored("refused").values()) == 3
    assert stored("limited") == {}
    s = analytics.summary()
    day = s["daily"][-1]
    assert day["refused"] == 3 and day["refused_other_bot"] == 3
    assert sum(s["refused"].values()) == 3 and all(k.startswith("other-bot → ") for k in s["refused"])


# ---------- the people count ----------

def test_a_visit_with_no_referrer_counts_as_a_person_only_once_the_page_has_run(site):
    assert site.get("/zip/07102", headers=BROWSER).status_code == 200
    assert stored("view") == {} and stored("suspect") == {("zip", analytics.NO_BEACON): 1}
    assert stored("uniques").get(("site", "")) is None
    assert site.post("/api/seen", headers=BROWSER).status_code == 204
    assert stored("view") == {("zip", "direct"): 1}
    assert stored("suspect") == {("zip", analytics.NO_BEACON): 0}
    assert stored("uniques")[("site", "")] == 1
    assert stored("where_country")                           # the place is counted with the person
    s = analytics.summary()
    assert s["daily"][-1]["views"] == 1 and s["daily"][-1].get("suspect", 0) == 0


def test_an_old_browser_that_sends_no_fetch_metadata_counts_once_its_page_has_run(site):
    site.get("/zip/07102", headers=OLD_BROWSER)
    assert stored("view") == {} and stored("suspect") == {("zip", "no-fetch-metadata"): 1}
    site.post("/api/seen", headers=OLD_BROWSER)
    assert stored("view") == {("zip", "direct"): 1} and stored("suspect") == {("zip", "no-fetch-metadata"): 0}


def test_a_ping_with_no_visit_before_it_counts_for_nothing(site):
    assert site.post("/api/seen", headers=BROWSER).status_code == 204
    assert stored("view") == {} and stored("suspect") == {} and stored("uniques") == {}
    assert site.post("/api/seen", headers=BROWSER).status_code == 204     # nor does a second one


def test_one_ping_per_visitor_counts_the_visits_held_for_that_visitor_only(site):
    site.get("/zip/07102", headers=BROWSER)
    with make("203.0.113.5") as other:
        other.get("/city/nj/newark", headers=BROWSER)
        other.post("/api/seen", headers=BROWSER)
    assert stored("view") == {("city", "direct"): 1}
    assert stored("suspect") == {("zip", analytics.NO_BEACON): 1, ("city", analytics.NO_BEACON): 0}
    site.post("/api/seen", headers=BROWSER)
    assert sum(stored("view").values()) == 2


def test_a_scraper_that_clicks_through_without_running_the_page_is_never_a_person(site):
    """One page, then 'clicks' with our own address as the referrer: this used to count as people."""
    assert site.get("/zip/07102", headers=BROWSER).status_code == 200
    for p in ("/city/nj/newark", "/county/nj/essex"):
        site.get(p, headers={**BROWSER, "referer": "https://boundarymcp.com/zip/07102"})
    assert stored("view") == {}
    assert stored("suspect")[("city", "internal-no-landing")] == 1


def test_a_person_who_clicks_on_after_the_page_has_run_counts_each_page(site):
    site.get("/zip/07102", headers=BROWSER)
    site.post("/api/seen", headers=BROWSER)
    site.get("/city/nj/newark", headers={**BROWSER, "referer": "https://boundarymcp.com/zip/07102"})
    assert stored("view") == {("zip", "direct"): 1, ("city", "internal"): 1}


def test_a_visit_from_a_search_or_an_assistant_counts_at_once(site):
    site.get("/zip/07102", headers={**BROWSER, **SEARCH})
    site.get("/zip/07102", headers={**BROWSER, "referer": "https://chatgpt.com/"}, params={"utm_source": "chatgpt.com"})
    assert stored("view") == {("zip", "Google"): 1, ("zip", "ChatGPT"): 1}


def test_the_home_page_and_other_pages_that_are_not_places_count_at_once(site):
    site.get("/", headers=BROWSER)
    site.get("/guides", headers=BROWSER)
    assert stored("view") == {("home", "direct"): 1, ("guides", "direct"): 1}


def test_named_crawlers_are_counted_as_before(site):
    site.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"})
    assert stored("bot") == {("GPTBot", "zip"): 1} and stored("view") == {} and stored("suspect") == {}


def test_a_hold_for_a_visitor_who_never_pings_expires(site, monkeypatch):
    site.get("/zip/07102", headers=BROWSER)
    monkeypatch.setattr(analytics.COLLECTOR, "PENDING_TTL", -1)
    site.post("/api/seen", headers=BROWSER)
    assert stored("view") == {}
    assert stored("suspect") == {("zip", analytics.NO_BEACON): 1}


def test_the_waiting_list_is_bounded(site, monkeypatch):
    monkeypatch.setattr(analytics.COLLECTOR, "PENDING_MAX", 3)
    for n in range(10):
        analytics.COLLECTOR.hold(f"203.0.113.{n}", "ua", "zip", {}, analytics.NO_BEACON)
    assert len(analytics.COLLECTOR.pending) == 3


def test_the_ping_is_not_counted_as_a_page(site):
    site.post("/api/seen", headers=BROWSER)
    assert stored("view") == {} and stored("error") == {} and stored("limited") == {}
    assert analytics.page_group("/api/seen") is None


# ---------- the pages carry the ping ----------

@pytest.mark.parametrize("path", ["/zip/07102", "/city/nj/newark", "/county/nj/essex", "/state/nj", "/states", "/",
                                  "/guides", "/compare"])
def test_every_page_a_person_can_land_on_sends_the_ping(site, path):
    r = site.get(path, headers=BROWSER)
    assert r.status_code == 200
    assert "navigator.sendBeacon('/api/seen')" in r.text, path
