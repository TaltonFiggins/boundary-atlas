"""Who calls and what they ask for (analytics.py): daily counts by place, by network, by level and by the state of
the answer. Nothing a caller typed, and nothing that locates them more finely than a city, may reach the database."""

from __future__ import annotations

import base64
import gzip
import io
import json
import re
import sqlite3

import pytest
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

from election_atlas import analytics, demo, ga, server

VISITOR = "198.51.100.20"            # an ordinary address
CLOUDFLARE = "173.245.48.5"          # one of Cloudflare's
SECRET = "edge-secret-0123456789abcdef"
# From a search, so each visit counts at once (a visit with no referrer counts only after the page's script pings).
BROWSER = {"user-agent": "Mozilla/5.0", "accept-language": "en-US,en;q=0.9", "sec-fetch-mode": "navigate",
           "sec-fetch-dest": "document", "referer": "https://www.google.com/"}
MCP = {"accept": "application/json, text/event-stream"}
# What Cloudflare adds with "Add visitor location headers" on, plus the network number from the Transform Rule.
NEWARK = {"cf-ipcountry": "US", "cf-region-code": "NJ", "cf-region": "New Jersey", "cf-ipcity": "Newark",
          "cf-metro-code": "501", "cf-iplatitude": "40.73566", "cf-iplongitude": "-74.17237", "cf-postal-code": "07102",
          "cf-timezone": "America/New_York", "cf-ipcontinent": "NA", "cf-connecting-ip": "203.0.113.99",
          "x-visitor-asn": "7922"}


def place(**over) -> dict:
    return {**NEWARK, **over}


def call(tool: str, **arguments) -> dict:
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("ANALYTICS_DB", str(tmp_path / "analytics.db"))
    for v in ("EDGE_AUTH_SECRET", "VISITOR_ASN_HEADER", "ASN_NAMES", "GA_MEASUREMENT_ID", "GA_API_SECRET", "STATS_KEY"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(analytics, "_CITIES", None)
    monkeypatch.setattr(analytics, "_NAMES", {})
    monkeypatch.setattr(analytics, "_NAMES_LOADER", [])
    for part in (analytics.COLLECTOR.counts, analytics.COLLECTOR.uniques, analytics.COLLECTOR.landed, analytics.COLLECTOR.once):
        part.clear()
    yield
    analytics.COLLECTOR.counts.clear()


def app_for(peer: str):
    app = analytics.Analytics(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")))
    return TestClient(app, base_url="https://boundarymcp.com", client=(peer, 1234))


@pytest.fixture
def direct():
    """A caller who reaches the host without Cloudflare."""
    with app_for(VISITOR) as c:
        yield c


@pytest.fixture
def edge(monkeypatch):
    """Requests that arrive from one of Cloudflare's addresses, on a host told to trust Cloudflare."""
    monkeypatch.setenv("DEMO_TRUST_CLOUDFLARE", "1")
    monkeypatch.setenv("VISITOR_ASN_HEADER", "X-Visitor-ASN")
    with app_for(CLOUDFLARE) as c:
        yield c


def counts(kind: str) -> dict:
    """{(key, sub): n} for one kind, from the database (so what is asserted is what was stored)."""
    analytics.COLLECTOR.flush()
    conn = sqlite3.connect(analytics.db_path())
    try:
        return {(k, s): n for k, s, n in conn.execute("SELECT key, sub, n FROM counts WHERE kind = ?", (kind,))}
    finally:
        conn.close()


def stored() -> bytes:
    analytics.COLLECTOR.flush()
    p = analytics.db_path()
    return b"".join(f.read_bytes() for f in p.parent.glob("analytics.db*") if f.is_file())


# ---------- the place is believed only from Cloudflare ----------

def test_location_headers_are_ignored_unless_the_request_came_through_cloudflare(direct, monkeypatch):
    monkeypatch.setenv("VISITOR_ASN_HEADER", "x-visitor-asn")
    direct.get("/zip/07102", headers={**BROWSER, **NEWARK})              # the host is not told to trust Cloudflare
    monkeypatch.setenv("DEMO_TRUST_CLOUDFLARE", "1")
    direct.get("/zip/07102", headers={**BROWSER, **NEWARK})              # told to, but this caller is not Cloudflare
    direct.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19), headers={**MCP, **NEWARK, "user-agent": "Cursor/1.0"})
    assert counts("where_country") == {("not through Cloudflare", "view"): 2, ("not through Cloudflare", "mcp:Cursor"): 1}
    assert counts("where_state") == {} and counts("where_city") == {} and counts("where_net") == {}


def test_cloudflare_is_known_by_its_address_only_when_the_host_trusts_it(monkeypatch):
    monkeypatch.setenv("VISITOR_ASN_HEADER", "x-visitor-asn")
    with app_for(CLOUDFLARE) as c:
        c.get("/zip/07102", headers={**BROWSER, **NEWARK})               # DEMO_TRUST_CLOUDFLARE is not set
        assert counts("where_country") == {("not through Cloudflare", "view"): 1}
        monkeypatch.setenv("DEMO_TRUST_CLOUDFLARE", "1")
        c.get("/zip/07102", headers={**BROWSER, **NEWARK})
    assert counts("where_country") == {("not through Cloudflare", "view"): 1, ("US", "view"): 1}
    assert counts("where_state") == {("NJ", "view"): 1} and counts("where_city") == {("Newark, NJ", "view"): 1}
    assert counts("where_net") == {("AS7922", "view"): 1}


def test_a_forged_address_header_does_not_make_a_caller_cloudflare(direct, monkeypatch):
    """X-Real-IP, X-Forwarded-For and CF-Connecting-IP are the caller's to write unless the host's proxy sets them."""
    monkeypatch.setenv("DEMO_TRUST_CLOUDFLARE", "1")
    forged = {"x-real-ip": CLOUDFLARE, "x-forwarded-for": CLOUDFLARE, "cf-connecting-ip": CLOUDFLARE, "cf-ray": "abc-EWR"}
    direct.get("/zip/07102", headers={**BROWSER, **NEWARK, **forged})
    assert counts("where_country") == {("not through Cloudflare", "view"): 1} and counts("where_city") == {}


def test_the_edge_secret_marks_cloudflare_where_the_proxy_reports_the_visitor(direct, monkeypatch):
    """Railway puts the visitor's own address in X-Real-IP, so the address check can't pass there: Cloudflare proves
    itself with a secret header instead. A wrong, missing or too-short secret proves nothing."""
    monkeypatch.setenv("DEMO_TRUST_PROXY", "x-real-ip")
    monkeypatch.setenv("DEMO_TRUST_CLOUDFLARE", "1")
    monkeypatch.setenv("VISITOR_ASN_HEADER", "x-visitor-asn")
    h = {**BROWSER, **NEWARK, "x-real-ip": "203.0.113.99"}
    direct.get("/zip/07102", headers=h)                                           # no secret configured
    direct.get("/zip/07102", headers={**h, "x-edge-auth": SECRET})
    monkeypatch.setenv("EDGE_AUTH_SECRET", "short")
    direct.get("/zip/07102", headers={**h, "x-edge-auth": "short"})               # too short to count as a secret
    monkeypatch.setenv("EDGE_AUTH_SECRET", SECRET)
    direct.get("/zip/07102", headers=h)                                           # header missing
    direct.get("/zip/07102", headers={**h, "x-edge-auth": SECRET + "x"})          # wrong
    direct.get("/zip/07102", headers={**h, "x-edge-auth": b"caf\xc3\xa9"})                # not ASCII: still just wrong
    assert counts("where_country") == {("not through Cloudflare", "view"): 6} and counts("where_state") == {}
    direct.get("/zip/07102", headers={**h, "x-edge-auth": SECRET})
    assert counts("where_country")[("US", "view")] == 1 and counts("where_city") == {("Newark, NJ", "view"): 1}
    assert SECRET.encode() not in stored() and b"x-edge-auth" not in stored()


def test_missing_or_odd_headers_mean_unknown(edge):
    edge.get("/zip/07102", headers=BROWSER)                                                   # no location headers at all
    edge.get("/zip/07102", headers={**BROWSER, "cf-ipcountry": "XX"})                         # Cloudflare's "don't know"
    edge.get("/zip/07102", headers={**BROWSER, "cf-ipcountry": "T1"})                         # Tor
    edge.get("/zip/07102", headers={**BROWSER, "cf-ipcountry": "<script>", "cf-region-code": "NJ"})
    edge.get("/zip/07102", headers={**BROWSER, "cf-ipcountry": "DE", "cf-region-code": "NJ", "cf-ipcity": "Newark"})
    edge.get("/zip/07102", headers={**BROWSER, "cf-ipcountry": "US", "cf-region-code": "ZZ", "cf-ipcity": "Newark"})
    edge.get("/zip/07102", headers={**BROWSER, "cf-ipcountry": "US", "x-visitor-asn": "7922; drop table"})
    assert counts("where_country") == {("unknown", "view"): 3, ("Tor", "view"): 1, ("DE", "view"): 1, ("US", "view"): 2}
    assert counts("where_state") == {} and counts("where_city") == {} and counts("where_net") == {}


# ---------- counts by place and by network, for each kind of use ----------

async def _stub_point(request):
    """What api.py's /v1/point does, as far as counting can tell: GET or POST, lat, lon, levels, officials."""
    if request.method == "OPTIONS":
        return Response(status_code=204)
    q = await request.json() if request.method == "POST" else dict(request.query_params)
    levels = q.get("levels")
    levels = levels.split(",") if isinstance(levels, str) else levels
    levels = [x for x in levels or [] if x in server.ALL_LEVELS] or None
    try:
        res = await run_in_threadpool(server.locate_point, float(q["lat"]), float(q["lon"]), levels)
    except (KeyError, ValueError):
        return JSONResponse({"error": "lat and lon"}, status_code=400)
    return JSONResponse(res, status_code=400 if res.get("error") else 200)


@pytest.fixture
def api(monkeypatch):
    """A stand-in for the JSON API (api.py is on another branch): its routes, behind the same middleware."""
    monkeypatch.setenv("DEMO_TRUST_CLOUDFLARE", "1")
    monkeypatch.setenv("VISITOR_ASN_HEADER", "x-visitor-asn")
    methods = ["GET", "POST", "OPTIONS"]
    app = analytics.Analytics(Starlette(routes=[Route("/v1/point", _stub_point, methods=methods),
                                                Route("/v1/address", _stub_point, methods=methods),
                                                Route("/v1/zip/{code}", _stub_point, methods=methods)]))
    with TestClient(app, base_url="https://boundarymcp.com", client=(CLOUDFLARE, 1234)) as c:
        yield c


def test_counts_by_place_and_network_for_each_kind_of_use(edge, api, monkeypatch):
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102", "lat": 40.742, "lon": -74.19})
    ohio = place(**{"cf-region-code": "OH", "cf-ipcity": "Columbus", "x-visitor-asn": "AS16591"})
    edge.get("/zip/07102", headers={**BROWSER, **NEWARK})                                              # a person's page view
    edge.get("/", headers={**BROWSER, **ohio})
    edge.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 (compatible; GPTBot/1.2)", **NEWARK})   # a crawler: not counted
    edge.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 Chrome/130", **NEWARK})                 # a scraper: not counted
    edge.post("/api/address", json={"address": "1 Broad St, Newark NJ"}, headers={**BROWSER, **NEWARK})   # site lookups
    edge.get("/demo/api/lookup", params={"zip": "07102"}, headers={**BROWSER, **ohio})
    edge.post("/api/address", json={"address": "1 Broad St, Newark NJ"}, headers={"user-agent": "curl/8.0", **NEWARK})   # a script
    edge.post("/api/address", json={}, headers={**BROWSER, **NEWARK})                                  # a 400: not a lookup
    api.get("/v1/point", params={"lat": "40.742", "lon": "-74.19"}, headers={"user-agent": "python-requests/2.32", **NEWARK})
    api.post("/v1/address", json={"lat": 40.742, "lon": -74.19}, headers={"user-agent": "my-app/1.0", **ohio})
    api.options("/v1/point", headers=NEWARK)                                                           # a preflight: not a call
    api.get("/v1/point", params={"lat": "x"}, headers=NEWARK)                                          # a 400
    for agent, where in (("codex-mcp-client/0.9", NEWARK), ("codex-mcp-client/0.9", NEWARK), ("Cursor/1.0", ohio)):
        edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19), headers={**MCP, **where, "user-agent": agent})
    edge.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={**MCP, **NEWARK})   # not a tool call

    assert counts("where_country") == {("US", "view"): 2, ("US", "lookup"): 2, ("US", "api"): 2,
                                       ("US", "mcp:codex-mcp-client"): 2, ("US", "mcp:Cursor"): 1}
    assert counts("where_state") == {("NJ", "view"): 1, ("OH", "view"): 1, ("NJ", "lookup"): 1, ("OH", "lookup"): 1,
                                     ("NJ", "api"): 1, ("OH", "api"): 1, ("NJ", "mcp:codex-mcp-client"): 2,
                                     ("OH", "mcp:Cursor"): 1}
    # Columbus, OH is not in the test atlas, so it is counted under Ohio only
    assert counts("where_city") == {("Newark, NJ", "view"): 1, ("Newark, NJ", "lookup"): 1, ("Newark, NJ", "api"): 1,
                                    ("Newark, NJ", "mcp:codex-mcp-client"): 2}
    assert counts("where_net") == {("AS7922", "view"): 1, ("AS16591", "view"): 1, ("AS7922", "lookup"): 1,
                                   ("AS16591", "lookup"): 1, ("AS7922", "api"): 1, ("AS16591", "api"): 1,
                                   ("AS7922", "mcp:codex-mcp-client"): 2, ("AS16591", "mcp:Cursor"): 1}

    w = analytics.summary()["who_and_what"]
    month, week = w["last_30_days"], w["last_7_days"]
    assert month == week                                                    # everything happened today
    assert month["where"]["page_views"] == {"countries": {"US": 2}, "states": {"NJ": 1, "OH": 1}, "cities": {"Newark, NJ": 1},
                                            "networks": {"AS7922": 1, "AS16591": 1},
                                            "network_kinds": {"home or mobile provider": 2}}
    assert month["where"]["mcp_tool_calls"]["states"] == {"NJ": 2, "OH": 1}
    assert month["where"]["mcp_tool_calls_by_client"]["codex-mcp-client"]["cities"] == {"Newark, NJ": 2}
    assert month["where"]["mcp_tool_calls_by_client"]["Cursor"]["states"] == {"OH": 1}
    assert w["network_names"] == {"AS7922": {"name": "Comcast", "kind": "home or mobile provider"},
                                  "AS16591": {"name": "Google Fiber", "kind": "home or mobile provider"}}


def test_a_data_centre_is_not_counted_as_a_place(edge):
    """An agent calling from a cloud provider in Virginia is not a person in Virginia."""
    aws = place(**{"cf-region-code": "VA", "cf-ipcity": "Ashburn", "x-visitor-asn": "16509"})
    for _ in range(3):
        edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19), headers={**MCP, **aws, "user-agent": "openai-mcp/1.0"})
    edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19), headers={**MCP, **NEWARK, "user-agent": "claude-code/2.0"})
    assert counts("where_country") == {("cloud or hosting network", "mcp:openai-mcp"): 3, ("US", "mcp:claude-code"): 1}
    assert counts("where_state") == {("NJ", "mcp:claude-code"): 1}                 # no Virginia
    assert counts("where_net") == {("AS16509", "mcp:openai-mcp"): 3, ("AS7922", "mcp:claude-code"): 1}
    w = analytics.summary()["who_and_what"]
    assert w["last_30_days"]["where"]["mcp_tool_calls"]["network_kinds"] == {"cloud or hosting": 3, "home or mobile provider": 1}
    assert w["network_names"]["AS16509"] == {"name": "Amazon Web Services", "kind": "cloud or hosting"}


# ---------- the small-place rule ----------

def test_a_city_is_named_only_when_it_is_large_enough(edge, monkeypatch):
    def view(city: str, state: str = "NJ"):
        edge.get("/zip/07102", headers={**BROWSER, **place(**{"cf-ipcity": city, "cf-region-code": state})})
    view("Newark")                       # 311,549 people in the test atlas
    view("newark")                       # however Cloudflare spells it
    view("West Orange")                  # a township of 48,000 in a state where townships are the local government
    view("Smallville")                   # not a city the atlas knows
    view("Newark", "OH")                 # a Newark the test atlas doesn't hold: Ohio only
    view("x" * 300)
    assert counts("where_city") == {("Newark, NJ", "view"): 2, ("West Orange, NJ", "view"): 1}
    assert counts("where_state") == {("NJ", "view"): 5, ("OH", "view"): 1}          # every call is still in its state
    monkeypatch.setattr(analytics, "CITY_MIN_POPULATION", 400_000)                  # now Newark is too small to name
    monkeypatch.setattr(analytics, "_CITIES", None)
    view("Newark")
    view("West Orange")
    assert counts("where_city") == {("Newark, NJ", "view"): 2, ("West Orange, NJ", "view"): 1}
    assert counts("where_state")[("NJ", "view")] == 7
    monkeypatch.setenv("CLOUDFLARE_PROXY", "1")      # the place sentence is shown only behind Cloudflare
    assert analytics.CITY_MIN_POPULATION == 400_000 and "10,000 or more people" in edge.get("/privacy").text


def test_city_names_match_however_they_are_written():
    assert analytics._plain("Saint Louis") == analytics._plain("St. Louis") == "st louis"
    assert analytics._plain("Cañon City") == "canon city" and analytics._plain("Winston-Salem") == "winston salem"


def test_the_privacy_page_states_the_rule_the_code_applies(edge, monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_PROXY", raising=False)
    monkeypatch.setenv("CLOUDFLARE_PROXY", "0")
    assert "Where use comes from" not in edge.get("/privacy").text   # not behind Cloudflare: no place is counted
    monkeypatch.setenv("CLOUDFLARE_PROXY", "1")
    page = edge.get("/privacy").text
    assert f"{analytics.CITY_MIN_POPULATION:,} or more people" in page
    for said in ("the country, US state and city", "number, which names an organisation", "never lists of visitors",
                 "the level asked for, whether officials were asked for, and the two-letter state or province"):
        assert said in page, said
    assert "only the tool's name is counted" not in page and "never written to disk" in page


# ---------- what is asked for ----------

def test_levels_officials_and_the_answers_state_are_counted_for_tool_calls(edge, monkeypatch):
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102", "lat": 40.742, "lon": -74.19})
    h = {**MCP, **NEWARK, "user-agent": "codex-mcp-client/0.9"}

    def tool(name: str, **arguments):
        r = edge.post("/mcp", json=call(name, **arguments), headers=h)
        assert r.status_code == 200, r.text
    tool("locate_point", lat=40.735, lon=-74.19, levels=["county", "congressional_district"])
    tool("locate_point", lat=40.735, lon=-74.19)
    tool("locate_point", lat=40.735, lon=-74.19, levels=["county", "742 Evergreen Terrace"])
    tool("lookup_address", address="1 Broad St, Newark NJ", include_officials=True)
    tool("lookup_address", address="1 Broad St, Newark NJ", levels=["precinct"])
    tool("find_officials", id="us:place:3451000")
    tool("search_geographies", query="Newark", level="place")
    tool("get_geography", id="us:county:34013")
    tool("list_children", id="us:state:34", level="county")
    tool("list_geographies", country="US", level="congressional_district", region="NJ")
    tool("related_geographies", id="us:zcta:07102", level="precinct")
    tool("get_boundaries", id="us:zcta:07102", children_level="precinct", detail="low")
    tool("coverage_summary")
    tool("locate_point", lat=10.0, lon=10.0)                                 # nowhere in the atlas: no state
    tool("get_geography", id="us:country:US")                                # a whole country: no state
    tool("no_such_tool 742 Evergreen Terrace")
    assert counts("ask_level") == {
        ("locate_point", "county"): 2, ("locate_point", "congressional_district"): 1, ("locate_point", "(none given)"): 2,
        ("locate_point", "(not a level)"): 1, ("lookup_address", "(none given)"): 1, ("lookup_address", "precinct"): 1,
        ("search_geographies", "place"): 1, ("list_children", "county"): 1,
        ("list_geographies", "congressional_district"): 1, ("related_geographies", "precinct"): 1,
        ("get_boundaries", "precinct"): 1}
    assert counts("ask_officials") == {("lookup_address", "yes"): 1, ("lookup_address", "no"): 1, ("find_officials", "yes"): 1}
    assert counts("ask_state") == {
        ("locate_point", "NJ"): 2,          # the call with a bad level was refused, and (10, 10) is nowhere
        ("lookup_address", "NJ"): 2, ("find_officials", "NJ"): 1, ("search_geographies", "NJ"): 1,
        ("get_geography", "NJ"): 1, ("list_children", "NJ"): 1, ("list_geographies", "NJ"): 1,
        ("related_geographies", "NJ"): 1, ("get_boundaries", "NJ"): 1}
    assert counts("ask_state_by") == {("NJ", "mcp:codex-mcp-client"): 11}
    asked = analytics.summary()["who_and_what"]["last_7_days"]["asked"]
    assert asked["levels"]["county"] == 3 and asked["levels"]["(none given)"] == 3
    assert asked["levels_by_endpoint"]["locate_point"]["county"] == 2
    assert asked["officials"] == {"lookup_address": {"yes": 1, "no": 1}, "find_officials": {"yes": 1}}
    assert asked["answer_states"] == {"NJ": 11} and asked["answer_states_by_endpoint"]["locate_point"] == {"NJ": 2}
    assert asked["answer_states_by_use"] == {"mcp_tool_calls": {"NJ": 11}}
    assert asked["answer_states_by_mcp_client"] == {"codex-mcp-client": {"NJ": 11}}
    assert "Evergreen" not in json.dumps(analytics.summary()["who_and_what"])      # a made-up tool name is not a key here


def test_json_api_and_site_lookups_are_counted_from_the_path_and_body_alone(edge, api, monkeypatch):
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102", "lat": 40.742, "lon": -74.19})
    api.get("/v1/point", params={"lat": "40.742", "lon": "-74.19", "levels": "county,precinct", "officials": "1"}, headers=NEWARK)
    api.get("/v1/point", params={"lat": "40.742", "lon": "-74.19"}, headers=NEWARK)
    api.post("/v1/address", json={"lat": 40.742, "lon": -74.19, "levels": ["county", "nonsense 123 Main St"], "officials": True},
             headers=NEWARK)
    api.post("/v1/address", json={"lat": 40.742, "lon": -74.19, "officials": "false"}, headers=NEWARK)
    api.get("/v1/zip/07102", params={"lat": "40.742", "lon": "-74.19"}, headers=NEWARK)     # a path that carries data
    edge.post("/api/address", json={"address": "1 Broad St, Newark NJ"}, headers={**BROWSER, **NEWARK})
    edge.post("/api/address", json={"lat": 40.742, "lon": -74.19}, headers={**BROWSER, **NEWARK})
    edge.post("/demo/api/lookup", json={"lat": "40.742", "lon": "-74.19"}, headers={**BROWSER, **NEWARK})
    assert counts("ask_level") == {("/v1/point", "county"): 1, ("/v1/point", "precinct"): 1, ("/v1/point", "(none given)"): 1,
                                   ("/v1/address", "county"): 1, ("/v1/address", "(not a level)"): 1,
                                   ("/v1/address", "(none given)"): 1, ("/v1/(other)", "(none given)"): 1}
    assert counts("ask_officials") == {("/v1/point", "yes"): 1, ("/v1/point", "no"): 1, ("/v1/address", "yes"): 1,
                                       ("/v1/address", "no"): 1, ("/v1/(other)", "no"): 1}
    assert counts("ask_state") == {("/v1/point", "NJ"): 2, ("/v1/address", "NJ"): 2, ("/v1/(other)", "NJ"): 1,
                                   ("/api/address", "NJ"): 2, ("/demo/api/lookup", "NJ"): 1}
    assert counts("ask_state_by") == {("NJ", "api"): 5, ("NJ", "lookup"): 3}
    assert counts("where_country") == {("US", "api"): 5, ("US", "lookup"): 3}
    by_use = analytics.summary()["who_and_what"]["last_30_days"]["asked"]["answer_states_by_use"]
    assert by_use == {"json_api": {"NJ": 5}, "site_lookups": {"NJ": 3}}


def test_only_a_two_letter_code_leaves_a_tool():
    token = analytics._ANSWER.set(set())
    try:
        analytics.note_region("nj", None, "us:county:34013", "40.742,-74.19", "New Jersey", "1 Broad St", 34, ["NJ"], "ZZ", "")
        assert analytics._ANSWER.get() == {"NJ"}
        analytics.note_region("ON", "nj")
        assert analytics._ANSWER.get() == {"NJ", "ON"}
    finally:
        analytics._ANSWER.reset(token)
    analytics.note_region("NJ")                      # outside a request: nothing to note, nothing breaks
    assert analytics._ANSWER.get() is None


def test_an_answer_about_two_states_has_no_state(edge, monkeypatch):
    about = ["NJ"]

    def answer(*a, **k):
        analytics.note_region(*about)
        return {"results": []}
    monkeypatch.setattr(server.mcp._tool_manager.get_tool("coverage_summary"), "fn", answer)
    h = {**MCP, **NEWARK, "user-agent": "Cursor/1.0"}
    edge.post("/mcp", json=call("coverage_summary"), headers=h)
    assert counts("ask_state") == {("coverage_summary", "NJ"): 1}             # one state: counted
    about.append("NY")
    edge.post("/mcp", json=call("coverage_summary"), headers=h)                # two: not counted under either
    about.pop()
    edge.post("/mcp", json=[call("coverage_summary"), call("data_freshness")], headers=h)   # two calls in one request:
    assert counts("ask_state") == {("coverage_summary", "NJ"): 1}             # whose answer it was is not known
    assert counts("ask_state_by") == {("NJ", "mcp:Cursor"): 1}


# ---------- nothing personal is stored, logged or sent on ----------

PRIVATE = [b"198.51.100", b"173.245.48", b"203.0.113", b"Evergreen", b"Broad", b"BROAD", b"40.742", b"40.735", b"40.73566",
           b"74.19", b"74.17237", b"07102", b"us:", b"34013", b"3451000", b"zip=", b"lat=", b"levels=",
           b"America/New_York", b"New Jersey", b"501", b"Smallville", b"Homer", b"/form", b"sessionid", b"hunter2",
           SECRET.encode(), b"Wiggum"]
ALLOWED = {
    "where_country": r"[A-Z]{2}|Tor|unknown|not through Cloudflare|cloud or hosting network",
    "where_state": r"[A-Z]{2}", "where_city": r"(Newark|West Orange), NJ", "where_net": r"AS\d{1,10}",
    "ask_level": None, "ask_officials": None, "ask_state": None, "ask_state_by": r"[A-Z]{2}",
}
USE = r"lookup|view|api|mcp:[A-Za-z0-9._-]{1,40}"


def test_no_address_coordinate_id_or_query_string_reaches_the_database(edge, api, monkeypatch, capsys):
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "742 EVERGREEN TER, NEWARK, NJ, 07102", "lat": 40.742, "lon": -74.19})
    monkeypatch.setenv("EDGE_AUTH_SECRET", SECRET)
    sent = []
    monkeypatch.setattr(analytics.ga.SENDER, "event", lambda *a, **k: sent.append((a, k)))
    who = {**NEWARK, "x-edge-auth": SECRET, "cookie": "sessionid=hunter2", "referer": "https://app.example/form?who=Homer"}
    h = {**MCP, **who, "user-agent": "codex-mcp-client/0.9"}
    address = "742 Evergreen Terrace, Newark NJ 07102"
    edge.get("/zip/07102?address=742%20Evergreen%20Terrace", headers={**BROWSER, **who})
    edge.get("/demo?lat=40.742&lon=-74.19", headers={**BROWSER, **who})
    edge.get("/zip/07102", headers={**BROWSER, **place(**{"cf-ipcity": "Smallville"})})
    edge.post("/api/address", json={"address": address}, headers={**BROWSER, **who})
    edge.post("/api/address", json={"lat": 40.742, "lon": -74.19}, headers={**BROWSER, **who})
    edge.get("/demo/api/lookup", params={"zip": "07102"}, headers={**BROWSER, **who})
    edge.post("/demo/api/lookup", json={"address": address}, headers={**BROWSER, **who})
    api.get("/v1/point", params={"lat": "40.742", "lon": "-74.19", "levels": "county,742 Evergreen Terrace", "officials": "1"}, headers=who)
    api.post("/v1/address", json={"address": address, "lat": 40.742, "lon": -74.19, "levels": ["us:county:34013"]}, headers=who)
    api.get("/v1/zip/07102", params={"lat": "40.742", "lon": "-74.19"}, headers=who)
    for name, args in (("lookup_address", {"address": address, "include_officials": True, "levels": ["county", address]}),
                       ("locate_point", {"lat": 40.742, "lon": -74.19, "levels": ["precinct"]}),
                       ("get_geography", {"id": "us:county:34013"}), ("find_officials", {"id": "us:place:3451000"}),
                       ("search_geographies", {"query": "Chief Wiggum 07102", "level": "us:zcta:07102"}),
                       ("related_geographies", {"id": "us:zcta:07102", "level": "40.742,-74.19"}),
                       ("get_boundaries", {"id": "us:zcta:07102", "children_level": "precinct"}),
                       ("no_such_tool", {"levels": ["county"], "address": address})):
        edge.post("/mcp", json=call(name, **args), headers=h)
    raw = stored()
    out = capsys.readouterr()
    s = analytics.summary()
    page = analytics.stats_html(s)
    for secret in PRIVATE:
        assert secret not in raw, secret
        assert secret not in (out.out + out.err).encode(), secret                            # nor in anything printed
        if secret not in (b"us:", b"501"):                                                   # ("status:", "AS16501"...)
            assert secret.decode() not in json.dumps(s["who_and_what"]) + analytics.who_what_html(s["who_and_what"]), secret
    assert "Evergreen" not in page and "40.742" not in page
    # ...and every stored row of the new kinds is made only of a place, a network number, a level name, a tool or
    # endpoint name, yes/no, a state code and the kind of use
    levels = "|".join(sorted(server.ALL_LEVELS)) + r"|\(none given\)|\(not a level\)"
    endpoints = "|".join(t.name for t in server.mcp._tool_manager.list_tools()) + r"|/v1/point|/v1/address|/v1/\(other\)|/api/address|/demo/api/lookup"
    ALLOWED.update(ask_level=endpoints, ask_officials=endpoints, ask_state=endpoints)
    subs = {"ask_level": levels, "ask_officials": "yes|no", "ask_state": "[A-Z]{2}"}
    conn = sqlite3.connect(analytics.db_path())
    rows = conn.execute("SELECT kind, key, sub FROM counts").fetchall()
    conn.close()
    seen = set()
    for kind, key, sub in rows:
        if kind in ALLOWED:
            seen.add(kind)
            assert re.fullmatch(ALLOWED[kind], key), (kind, key)
            assert re.fullmatch(subs.get(kind, USE), sub), (kind, sub)
    assert seen == set(ALLOWED) == set(analytics.WHO_WHAT)                                   # the run exercised every kind
    assert {k for k, _, _ in rows} - seen <= {"view", "ref", "api", "mcp", "tool", "uniques", "suspect", "error"}
    assert sent and all(set(k) == {"tool_name", "mcp_client"} for _, k in sent)              # Google gets no new field


def test_google_analytics_events_carry_none_of_the_new_fields(edge, monkeypatch):
    posts = []
    monkeypatch.setattr(ga, "post", lambda url, payload: posts.append(payload))
    monkeypatch.setattr(ga, "SENDER", ga.Sender())
    monkeypatch.setattr(ga, "SEND_EVERY", 3600)
    monkeypatch.setenv("GA_MEASUREMENT_ID", "G-TEST123")
    monkeypatch.setenv("GA_API_SECRET", "shh")
    edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19, levels=["county"]),
              headers={**MCP, **NEWARK, "user-agent": "claude-code/2.0"})
    ga.SENDER.flush()
    assert len(posts) == 1 and set(posts[0]["events"][0]["params"]) == {"tool_name", "mcp_client", "session_id", "engagement_time_msec"}
    sent = json.dumps(posts)
    for new in ("Newark", "NJ", "US", "7922", "county", "40.735"):
        assert new not in sent, new
    assert counts("where_city") == {("Newark, NJ", "mcp:claude-code"): 1}          # while the first-party count has them


# ---------- network names ----------

IPTOASN = ("1.0.0.0\t1.0.0.255\t13335\tUS\tCLOUDFLARENET\n"
           "1.0.1.0\t1.0.3.255\t0\tNone\tNot routed\n"
           "8.8.8.0\t8.8.8.255\t15169\tUS\tGOOGLE\n"
           "18.0.0.0\t18.31.255.255\t3\tUS\tMIT-GATEWAYS\n"
           "128.112.0.0\t128.112.255.255\t88\tUS\tPRINCETON-AS - Princeton University\n"
           "140.147.0.0\t140.147.255.255\t3745\tUS\tLOC-GOV-AS - Library of Congress, Department of Technology\n"
           "23.92.0.0\t23.92.31.255\t64500\tDE\tEXAMPLE-HOSTING-GMBH\n"
           "23.92.32.0\t23.92.63.255\t64500\tDE\tEXAMPLE-HOSTING-GMBH\n"
           "64.5.0.0\t64.5.255.255\t64501\tUS\tSMALLTOWN-TELEPHONE-COOP\n"
           "64.6.0.0\t64.6.255.255\t64502\tUS\tACME-WIDGETS\n")


def test_network_names_come_from_the_public_domain_table_when_it_is_there(tmp_path, monkeypatch, edge):
    assert analytics.network(64500, wait=True) == ("", "not known", False)          # no file: numbers only...
    assert analytics.network(16509) == ("Amazon Web Services", "cloud or hosting", False)   # ...but the large ones are known
    raw = tmp_path / "ip2asn-combined.tsv.gz"
    raw.write_bytes(gzip.compress(IPTOASN.encode()))
    names = analytics.read_asn_names(raw)                                           # iptoasn.com's own file
    assert names[88] == ("PRINCETON-AS - Princeton University", "US") and 0 not in names and len(names) == 8

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    asked = []
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: asked.append((req.full_url, dict(req.headers))) or Reply(raw.read_bytes()))
    out = tmp_path / "data" / "asn-names.tsv"
    assert analytics.fetch_asn_names(out) == 8                                      # the command's work, without the network
    assert asked == [("https://iptoasn.com/data/ip2asn-combined.tsv.gz", {"User-agent": "asn-names/1.0"})]
    assert out.read_text().splitlines()[0] == "3\tUS\tMIT-GATEWAYS" and analytics.read_asn_names(out) == names

    monkeypatch.setenv("ASN_NAMES", str(out))
    monkeypatch.setattr(analytics, "_NAMES_LOADER", [])
    assert analytics.network(88, wait=True) == ("PRINCETON-AS - Princeton University", "education", True)
    assert analytics.network(3745)[1] == "government" and analytics.network(64500)[1] == "cloud or hosting"
    assert analytics.network(64501)[1] == "home or mobile provider" and analytics.network(64502)[1] == "company or other"
    assert analytics.network(13335) == ("Cloudflare", "cloud or hosting", False)    # the built-in list comes first
    # a small host the built-in list doesn't know is still not counted as a place, once the table names it
    edge.get("/zip/07102", headers={**BROWSER, **place(**{"x-visitor-asn": "64500"})})
    edge.get("/zip/07102", headers={**BROWSER, **place(**{"x-visitor-asn": "88"})})
    assert counts("where_country") == {("cloud or hosting network", "view"): 1, ("US", "view"): 1}
    w = analytics.summary()["who_and_what"]
    assert w["network_names"]["AS88"] == {"name": "PRINCETON-AS - Princeton University", "kind": "education", "kind_is_a_guess": True}
    assert w["last_7_days"]["where"]["page_views"]["network_kinds"] == {"cloud or hosting": 1, "education": 1}


# ---------- /stats and /stats.json ----------

# Every key /stats.json had before this change, for the same traffic (the owner's daily script reads them).
EXISTING = {"since", "days", "suspects_split_since", "daily", "ai_referrals", "google_analytics", "pages", "referrers",
            "referrer_hosts", "bots", "bot_pages", "tools", "tool_clients", "mcp_methods", "mcp_clients", "api",
            "suspect_pages", "suspect_reasons", "rate_limited", "errors", "enquiries", "feedback_messages"}
EXISTING_DAILY = {"day", "views", "google_visits", "ai_link_visits", "uniques_site", "suspect", "bot", "tool_calls", "tool_callers",
                  "mcp_requests", "uniques_mcp", "lookups"}


def test_stats_json_keeps_every_existing_key_and_adds_the_new_ones(edge, monkeypatch):
    monkeypatch.setenv("STATS_KEY", "s3cret")
    monkeypatch.setenv("MCP_PER_MINUTE", "3")
    auth = {"authorization": "Basic " + base64.b64encode(b"stats:s3cret").decode()}
    edge.get("/", headers={**BROWSER, **NEWARK, "referer": "https://www.google.com/search?q=x"})
    edge.get("/zip/07102", headers={**BROWSER, **NEWARK, "referer": "https://chatgpt.com/"})
    edge.get("/guides", headers={**BROWSER, **NEWARK, "referer": "https://example.org/post"})
    edge.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"})
    edge.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 Chrome/130"})
    edge.get("/zip/99999", headers=BROWSER)
    edge.post("/api/address", json={"lat": 40.742, "lon": -74.19}, headers={**BROWSER, **NEWARK})
    h = {**MCP, **NEWARK, "user-agent": "claude-code/2.0"}
    edge.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "2.0"}}}, headers=h)
    edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19, levels=["county"]), headers=h)
    edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19), headers=h)
    assert edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19), headers=h).status_code == 429
    s = edge.get("/stats.json", headers=auth).json()
    assert EXISTING <= set(s), EXISTING - set(s)
    assert set(s) - EXISTING == {"who_and_what", "returning_callers"}         # two new keys; the new kinds don't leak out raw
    day = s["daily"][-1]
    assert EXISTING_DAILY <= set(day) and set(day) - EXISTING_DAILY == {"who_and_what", "tool_caller_people"}
    assert day["tool_caller_people"] == {"claude-code": 1} and s["returning_callers"]["came_back"] == []
    assert (day["views"], day["tool_calls"], day["lookups"], day["tool_callers"]) == (3, 2, 1, {"claude-code": 2})
    assert s["tools"] == {"locate_point": 2} and s["pages"] == {"home": 1, "zip": 1, "guides": 1} and s["rate_limited"] == {"mcp": 1}
    assert set(s["who_and_what"]) == {"last_30_days", "last_7_days", "network_names", "notes"}
    assert day["who_and_what"] == s["who_and_what"]["last_7_days"] == s["who_and_what"]["last_30_days"]
    assert day["who_and_what"]["where"]["site_lookups"]["cities"] == {"Newark, NJ": 1}
    assert day["who_and_what"]["asked"]["answer_states_by_use"] == {"site_lookups": {"NJ": 1}, "mcp_tool_calls": {"NJ": 2}}

    page = edge.get("/stats", headers=auth).text
    for title in ("Who and what: last 30 days", "Who and what: last 7 days", "Countries", "US states", "Cities", "Networks",
                  "Kind of network", "MCP tool calls by client", "Levels asked for", "Officials asked for",
                  "States and provinces asked about", "By day", "MCP tool calls", "Where visitors came from"):
        assert title in page, title
    assert "<td>Newark, NJ</td><td class=n>1</td><td class=n>3</td><td class=n>0</td><td class=n>2</td>" in page   # lookups, views, API, MCP
    assert "<td>AS7922</td><td>Comcast</td><td>home or mobile provider</td>" in page
    assert "<td>locate_point</td><td>county</td><td class=n>1</td>" in page
    assert "<td>claude-code</td><td>US 2</td><td>NJ 2</td><td>Newark, NJ 2</td><td>AS7922 2</td>" in page


def test_older_days_drop_out_of_the_seven_day_table(edge):
    from datetime import UTC, datetime, timedelta
    old = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d")
    conn = analytics.connect()
    conn.executemany("INSERT INTO counts (day, kind, key, sub, n) VALUES (?,?,?,?,?)", [
        (old, "where_state", "TX", "mcp:codex-mcp-client", 264), (old, "where_country", "US", "mcp:codex-mcp-client", 264),
        (old, "ask_state_by", "TX", "mcp:codex-mcp-client", 250), (old, "tool", "locate_point", "codex-mcp-client", 264)])
    conn.commit()
    conn.close()
    edge.post("/mcp", json=call("locate_point", lat=40.735, lon=-74.19), headers={**MCP, **NEWARK, "user-agent": "Cursor/1.0"})
    s = analytics.summary()
    w = s["who_and_what"]
    assert w["last_30_days"]["where"]["mcp_tool_calls"]["states"] == {"TX": 264, "NJ": 1}
    assert w["last_7_days"]["where"]["mcp_tool_calls"]["states"] == {"NJ": 1}
    assert w["last_30_days"]["asked"]["answer_states_by_mcp_client"] == {"codex-mcp-client": {"TX": 250}, "Cursor": {"NJ": 1}}
    then = next(d for d in s["daily"] if d["day"] == old)
    assert then["tool_calls"] == 264 and then["who_and_what"]["where"]["mcp_tool_calls_by_client"] == {
        "codex-mcp-client": {"countries": {"US": 264}, "states": {"TX": 264}}}
