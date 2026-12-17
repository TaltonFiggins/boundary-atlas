"""The keyless JSON API: /v1/address and /v1/point (api.py)."""

from __future__ import annotations

import json
import logging

import pytest
from starlette.testclient import TestClient

from election_atlas import analytics, api, demo, server

NEWARK = {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102", "lat": 40.742, "lon": -74.19}   # Ward 1, precinct A, NJ-10
SECRET = "742 Evergreen Terrace, Newark NJ"


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch):
    monkeypatch.setattr(api, "LIMITER", None)


@pytest.fixture
def geocoder(monkeypatch):
    """The Census Geocoder, mocked: records what it was asked and answers with a point in the fixture's Newark."""
    asked = []

    def fake(address: str) -> dict:
        asked.append(address)
        return dict(NEWARK)
    monkeypatch.setattr(demo, "geocode", fake)
    return asked


@pytest.fixture
def client():
    app = server.OpenAccess(server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0"))
    with TestClient(app, client=("203.0.113.9", 5000)) as c:
        yield c


def by_level(body: dict) -> dict:
    return {d["level"]: d for d in body["districts"]}


# ---------- /v1/address ----------

def test_address_post_returns_districts_and_officials(client, geocoder):
    r = client.post("/v1/address", json={"address": "1 Broad St,  Newark NJ", "officials": True})
    assert r.status_code == 200, r.text
    assert geocoder == ["1 Broad St, Newark NJ"]
    d = r.json()
    assert d["matched_address"] == NEWARK["matched_address"] and (d["lat"], d["lon"]) == (40.742, -74.19)
    assert d["country"] == "US" and "Census Geocoder" in d["geocoder"]
    got = by_level(d)
    assert {"state", "county", "place", "council_district", "county_district", "congressional_district",
            "state_senate_district", "state_house_district", "precinct", "zcta"} <= set(got)
    assert got["congressional_district"]["id"] == "us:congressional_district:3410"
    assert got["congressional_district"]["ocd_id"] == "ocd-division/country:us/state:nj/cd:10"
    assert got["state"]["ocd_id"] == "ocd-division/country:us/state:nj"
    assert got["state_senate_district"]["ocd_id"] == "ocd-division/country:us/state:nj/sldu:29"
    assert got["county"]["ocd_id"] == "ocd-division/country:us/state:nj/county:essex"
    assert got["place"]["ocd_id"] == "ocd-division/country:us/state:nj/place:newark"
    assert got["council_district"]["id"] == "us:council_district:3451000-1"
    assert got["council_district"]["body"] == "Newark Municipal Council"
    # the fixture's two Newark wards are not the set published for Newark, so they get no OCD id
    assert "ocd_id" not in got["council_district"] and "ocd_id" not in got["county_district"]
    assert "ocd_id" not in got["precinct"] and "ocd_id" not in got["zcta"]
    assert {"kind": "council", "url": "https://www.newarknj.gov/council"}.items() <= got["place"]["links"][1].items()
    schools = ["school_district_elementary", "school_district_secondary", "school_district_unified"]   # none in the fixture
    assert (d["not_found"], d["no_data"], d["not_on_file"]) == (["county_subdivision"], schools, [])   # always lists
    people = {o["office"]: o for o in d["officials"]}
    rep = people["U.S. Representative"]
    assert rep["name"] == "Test Rep Ten" and rep["party"] == "Democrat" and rep["phone"] == "202-555-0110"
    assert rep["district_id"] == "us:congressional_district:3410" and rep["ocd_id"].endswith("/state:nj/cd:10")
    assert rep["links"] == {"website": "https://rep10.example.gov"} and rep["source_id"] == "test-source"
    assert sum(o["office"] == "U.S. Senator" for o in d["officials"]) == 2
    member = people["Council Member"]
    assert member["name"] == "Council One" and member["reviewed"] == "2026-11-20" and "party" not in member
    assert "confirm on the linked website" in member["note"]
    assert d["vacant_districts"] == [] and d["no_member_on_record"] == ["us:state_house_district:34029"]
    assert [s["id"] for s in d["sources"]] == ["test-source"] and d["sources"][0]["license"] == "Public domain"
    assert any("Precincts change" in n for n in d["notes"]) and any("Seats change" in n for n in d["notes"])


def test_address_get_works_without_officials_and_narrows_levels(client, geocoder):
    r = client.get("/v1/address", params={"address": "1 Broad St, Newark NJ", "levels": "congressional_district,place"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert [x["level"] for x in d["districts"]] == ["congressional_district", "place"]
    assert "officials" not in d and "vacant_districts" not in d
    assert r.headers["cache-control"] == "no-store" and r.headers["x-robots-tag"] == "noindex"


def test_address_bad_input(client, geocoder, monkeypatch):
    for call in (lambda: client.get("/v1/address"), lambda: client.post("/v1/address", json={}),
                 lambda: client.post("/v1/address", json={"address": 5}),
                 lambda: client.post("/v1/address", json={"address": "x"}),
                 lambda: client.post("/v1/address", content=b"not json"),
                 lambda: client.post("/v1/address", json=["1 Broad St"])):
        r = call()
        assert r.status_code == 400 and r.json()["error"], r.text
        assert r.json()["docs"].endswith("/guides/address-to-districts-and-officials-json-api")
        assert r.headers["access-control-allow-origin"] == "*"
    assert geocoder == []   # nothing malformed reached the geocoder
    r = client.get("/v1/address", params={"address": "1 Broad St, Newark NJ", "levels": "galaxy"})
    assert r.status_code == 400 and "Unknown levels" in r.json()["error"]

    def no_match(a):
        raise demo.DemoError("no match", 404)
    monkeypatch.setattr(demo, "geocode", no_match)
    r = client.post("/v1/address", json={"address": "1 Nowhere Rd, Atlantis"})
    assert r.status_code == 404 and r.json()["matched"] is False and "get_geography" not in r.json()["error"]

    def down(a):
        raise demo.DemoError("down", 502)
    monkeypatch.setattr(demo, "geocode", down)
    r = client.post("/v1/address", json={"address": "1 Broad St, Newark NJ"})
    assert r.status_code == 502 and r.json()["retry"] is True and "/v1/point" in r.json()["error"]


# ---------- /v1/point ----------

def test_point_gives_the_same_answer_as_the_address(client, geocoder):
    a = client.post("/v1/address", json={"address": "1 Broad St, Newark NJ", "officials": True}).json()
    p = client.get("/v1/point", params={"lat": "40.742", "lon": "-74.19", "officials": "1"})
    assert p.status_code == 200, p.text
    p = p.json()
    assert "matched_address" not in p and "geocoder" not in p
    assert {k: v for k, v in a.items() if k not in ("matched_address", "geocoder")} == p
    assert client.post("/v1/point", json={"lat": 40.742, "lon": -74.19, "officials": True}).json() == p
    assert len(geocoder) == 1   # a point never goes to the geocoder


def test_point_matches_the_mcp_tools(client):
    """The API rearranges what the tools return; it holds no lookup logic of its own."""
    d = client.get("/v1/point", params={"lat": "40.728", "lon": "-74.17", "officials": "true"}).json()
    tool = server.locate_point(40.728, -74.17)
    assert [x["id"] for x in d["districts"]] == [r["id"] for r in tool["results"]]
    off = server.find_officials(lat=40.728, lon=-74.17)
    assert [(o["name"], o["district_id"]) for o in d["officials"]] == [(o["name"], o["geo_id"]) for o in off["officials"]]
    assert d["no_member_on_record"] == off["no_member_on_record"]


def test_point_outside_the_listed_cities_says_not_on_file(client):
    d = client.get("/v1/point", params={"lat": "40.635", "lon": "-74.115", "officials": "1"}).json()   # West Orange
    assert d["not_on_file"] == ["council_district"]
    assert "council_district" not in by_level(d) and "county_district" in by_level(d)
    assert any("not_on_file" in n for n in d["notes"])
    assert [o["name"] for o in d["officials"] if o["office"] == "Mayor"] == ["Test Township Mayor"]
    assert "ocd_id" not in by_level(d)["county_subdivision"]


def test_point_bad_input(client):
    for params in ({}, {"lat": "40.7"}, {"lat": "north", "lon": "-74"}, {"lat": "nan", "lon": "-74"},
                   {"lat": "91", "lon": "-74"}, {"lat": "40.7", "lon": "-181"}):
        r = client.get("/v1/point", params=params)
        assert r.status_code == 400 and r.json()["error"], (params, r.text)
    assert client.post("/v1/point", json={"lat": True, "lon": -74.19}).status_code == 400
    r = client.get("/v1/point", params={"lat": "10", "lon": "10"})   # the open ocean: an answer with no districts
    assert r.status_code == 200 and r.json()["districts"] == [] and r.json()["notes"]


# ---------- limits, CORS ----------

def test_rate_limit_answers_429_with_json(client, geocoder, monkeypatch):
    monkeypatch.setenv("LOOKUP_PER_MINUTE", "2")
    for _ in range(2):
        assert client.get("/v1/point", params={"lat": "40.742", "lon": "-74.19"}).status_code == 200
    r = client.post("/v1/address", json={"address": "1 Broad St, Newark NJ"})   # both endpoints share the limit
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    d = r.json()
    assert "Rate limit reached" in d["error"] and d["retry_after_s"] >= 1
    assert d["limits"] == {"per_minute": 2, "per_day": 300, "at_once": 2}
    assert r.headers["access-control-allow-origin"] == "*" and r.headers["content-type"] == "application/json"
    assert geocoder == []   # a limited call does no work
    other = TestClient(client.app, client=("198.51.100.4", 5000))   # limits are per IP
    assert other.get("/v1/point", params={"lat": "40.742", "lon": "-74.19"}).status_code == 200


def test_limiter_uses_the_same_client_ip_rule_as_the_map(client, monkeypatch):
    monkeypatch.setenv("LOOKUP_PER_MINUTE", "1")
    q = {"lat": "40.742", "lon": "-74.19"}
    assert client.get("/v1/point", params=q, headers={"x-forwarded-for": "1.1.1.1"}).status_code == 200
    assert client.get("/v1/point", params=q, headers={"x-forwarded-for": "2.2.2.2"}).status_code == 429   # not trusted
    monkeypatch.setenv("DEMO_TRUST_PROXY", "1")
    assert client.get("/v1/point", params=q, headers={"x-forwarded-for": "2.2.2.2"}).status_code == 200


def test_cors_preflight_and_headers(client, geocoder, monkeypatch):
    monkeypatch.setenv("LOOKUP_PER_MINUTE", "1")
    for _ in range(3):   # a preflight is not counted against the limit
        r = client.options("/v1/address", headers={"origin": "https://app.example", "access-control-request-method": "POST",
                                                   "access-control-request-headers": "content-type"})
        assert r.status_code == 204 and r.headers["access-control-allow-origin"] == "*"
        assert "POST" in r.headers["access-control-allow-methods"]
        assert "content-type" in r.headers["access-control-allow-headers"].lower()
    r = client.post("/v1/address", json={"address": "1 Broad St, Newark NJ"}, headers={"origin": "https://app.example"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"


def test_api_paths_keep_answering_on_any_host_and_stay_out_of_search(monkeypatch):
    monkeypatch.setenv("CANONICAL_HOST", "boundarymcp.com")
    app = server.CanonicalHost(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")))
    with TestClient(app, client=("203.0.113.9", 5000)) as c:
        r = c.get("/v1/point", params={"lat": "40.742", "lon": "-74.19"}, headers={"host": "old.example.app"},
                  follow_redirects=False)
        assert r.status_code == 200 and r.json()["districts"]
        assert c.get("/lookup", headers={"host": "old.example.app"}, follow_redirects=False).status_code == 301
        assert "Disallow: /v1/" in c.get("/robots.txt", headers={"host": "boundarymcp.com"}).text


# ---------- privacy ----------

@pytest.fixture
def tracked(monkeypatch, tmp_path):
    monkeypatch.setenv("ANALYTICS_DB", str(tmp_path / "analytics.db"))
    analytics.COLLECTOR.counts.clear()
    analytics.COLLECTOR.uniques.clear()
    app = analytics.Analytics(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")))
    with TestClient(app, client=("203.0.113.77", 5000)) as c:
        yield c, tmp_path / "analytics.db"


def test_nothing_personal_reaches_analytics(tracked, monkeypatch, capsys):
    c, db = tracked
    monkeypatch.setattr(demo, "geocode", lambda a: dict(NEWARK))
    sent = []
    monkeypatch.setattr(analytics.ga.SENDER, "event", lambda *a, **k: sent.append((a, k)))
    browser = {"user-agent": "Mozilla/5.0 Chrome/130", "accept-language": "en", "sec-fetch-mode": "cors",
               "referer": "https://app.example/form?who=" + "Homer"}
    assert c.get("/v1/address", params={"address": SECRET, "officials": "1"}, headers=browser).status_code == 200
    assert c.post("/v1/address", json={"address": SECRET}).status_code == 200
    assert c.get("/v1/point", params={"lat": "40.742123", "lon": "-74.190456"}).status_code == 200
    assert c.get("/v1/address", params={"address": "x"}).status_code == 400
    monkeypatch.setenv("LOOKUP_PER_MINUTE", "1")
    assert c.get("/v1/point", params={"lat": "40.742123", "lon": "-74.190456"}).status_code == 429
    day = analytics.Collector.day()
    keys = {k: v for k, v in analytics.COLLECTOR.counts.items() if not k[1].startswith(("where_", "ask_"))}
    assert all(k[0] == day and SECRET not in "".join(map(str, k)) for k in analytics.COLLECTOR.counts)
    assert keys == {(day, "api", "api_v1_address", ""): 3, (day, "api", "api_v1_point", ""): 1,
                    (day, "limited", "api_v1_point", ""): 1}   # counts only: no visitor, referrer or unique is recorded
    assert not analytics.COLLECTOR.uniques and sent == []      # nothing goes to Google either
    s = analytics.summary()
    assert s["api"] == {"api_v1_address": 3, "api_v1_point": 1} and s["rate_limited"] == {"api_v1_point": 1}
    stored = db.read_bytes() + b"".join(p.read_bytes() for p in db.parent.glob("analytics.db-*"))
    dump = (json.dumps(s) + capsys.readouterr().out).encode() + stored
    for secret in (b"Evergreen", b"742", b"40.742123", b"74.190456", b"203.0.113.77", b"Homer", b"app.example"):
        assert secret not in dump


def test_access_log_line_drops_the_query_and_the_peer_address():
    api._quiet_access_log()
    api._quiet_access_log()   # registering twice adds one filter
    log = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, api._AccessLogFilter) for f in log.filters) == 1
    fmt = '%s - "%s %s HTTP/%s" %d'

    def line(path: str) -> str:
        rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, fmt,
                                ("203.0.113.77:5000", "GET", path, "1.1", 200), None)
        assert log.filter(rec)
        return rec.getMessage()
    assert line("/v1/address?address=742+Evergreen+Terrace&officials=1") == '- - "GET /v1/address HTTP/1.1" 200'
    assert line("/v1/point?lat=40.742123&lon=-74.190456") == '- - "GET /v1/point HTTP/1.1" 200'
    assert line("/zip/07102") == '203.0.113.77:5000 - "GET /zip/07102 HTTP/1.1" 200'   # other paths are left alone


def test_a_server_error_does_not_echo_the_request(client, monkeypatch, capsys):
    def boom(address, levels=None, include_officials=False):
        raise RuntimeError(f"could not parse {address}")
    monkeypatch.setattr(server, "lookup_address", boom)
    r = client.post("/v1/address", json={"address": SECRET})
    assert r.status_code == 500 and "Evergreen" not in r.text
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "Evergreen" not in out


# ---------- Open Civic Data ids ----------

def g(id, name, region, **extra):
    _, level, code = id.split(":")
    return {"id": id, "level": level, "code": code, "name": name, "region": region, "extra": extra}


def test_ocd_ids_by_rule():
    us = "ocd-division/country:us"
    cases = [
        (g("us:state:17", "Illinois", "IL"), f"{us}/state:il"),
        (g("us:state:11", "District of Columbia", "DC"), f"{us}/district:dc"),
        (g("us:state:72", "Puerto Rico", "PR"), f"{us}/territory:pr"),
        (g("us:congressional_district:1707", "Congressional District 7", "IL"), f"{us}/state:il/cd:7"),
        (g("us:congressional_district:0200", "Congressional District (at Large)", "AK"), f"{us}/state:ak/cd:at-large"),
        (g("us:congressional_district:1198", "Delegate District (at Large)", "DC"), f"{us}/district:dc/cd:at-large"),
        (g("us:state_senate_district:17005", "State Senate District 5", "IL"), f"{us}/state:il/sldu:5"),
        (g("us:state_house_district:2401A", "State Legislative Subdistrict 1A", "MD"), f"{us}/state:md/sldl:1a"),
        (g("us:state_senate_district:0200A", "State Senate District A", "AK"), f"{us}/state:ak/sldu:a"),
        (g("us:state_senate_district:11002", "Ward 2", "DC"), f"{us}/district:dc/ward:2"),
        (g("us:state_house_district:33509", "State House District Hillsborough 09", "NH"),
         f"{us}/state:nh/sldl:hillsborough_9"),
        (g("us:state_house_district:25003", "3rd Barnstable District", "MA"), None),      # named: not exact
        (g("us:state_senate_district:50WSR", "Windsor Senatorial District", "VT"), None),
        (g("us:state_house_district:38009", "State House District 9", "ND"), None),        # not in the published list
        (g("us:county:17031", "Cook County", "IL"), f"{us}/state:il/county:cook"),
        (g("us:county:12109", "St. Johns County", "FL"), f"{us}/state:fl/county:st_johns"),
        (g("us:county:24037", "St. Mary's County", "MD"), f"{us}/state:md/county:st_mary~s"),
        (g("us:county:35013", "Doña Ana County", "NM"), f"{us}/state:nm/county:doña_ana"),
        (g("us:county:22071", "Orleans Parish", "LA"), f"{us}/state:la/parish:orleans"),
        (g("us:county:72001", "Adjuntas Municipio", "PR"), f"{us}/territory:pr/municipio:adjuntas"),
        (g("us:county:02020", "Anchorage Municipality", "AK"), None),
        (g("us:county:51510", "Alexandria city", "VA"), None),                            # an independent city
        (g("us:county:09110", "Capitol Planning Region", "CT"), None),
        (g("us:county:11001", "District of Columbia", "DC"), None),
        (g("us:place:5363000", "Seattle", "WA", incorporated=True), f"{us}/state:wa/place:seattle"),
        (g("us:place:2404000", "Baltimore", "MD", incorporated=True), f"{us}/state:md/place:baltimore"),
        (g("us:place:2407125", "Bethesda", "MD", incorporated=False), None),               # a Census-designated place
        (g("us:place:5578650", "Superior", "WI", incorporated=True), f"{us}/state:wi/place:superior_city"),   # as published
        (g("us:place:1150000", "Washington", "DC", incorporated=True), None),              # the list has only the District
        (g("us:place:1836003", "Indianapolis city (balance)", "IN", incorporated=True), None),
        (g("us:county_subdivision:1703114000", "Chicago city", "IL"), None),
        (g("us:zcta:60606", "60606", "IL"), None),
        (g("us:precinct:17-031-42014", "42014", "IL"), None),
        (g("ca:province:35", "Ontario", "ON"), None),
    ]
    for row, want in cases:
        assert api.ocd_id(row) == want, row["id"]


def test_ocd_ids_for_council_and_board_districts_only_where_matched():
    us = "ocd-division/country:us"
    seat = {"id": "us:council_district:5363000-7", "level": "council_district", "code": "5363000-7", "name": "District 7",
            "region": "WA", "parent_id": "us:place:5363000", "extra": {"district": "7"}}
    assert api.ocd_id(seat) == f"{us}/state:wa/place:seattle/council_district:7"
    ward = {**seat, "id": "us:council_district:1714000-42", "code": "1714000-42", "name": "Ward 42", "region": "IL",
            "parent_id": "us:place:1714000", "extra": {"district": "42"}}
    assert api.ocd_id(ward) == f"{us}/state:il/place:chicago/ward:42"
    dc = {**seat, "id": "us:council_district:1150000-2", "code": "1150000-2", "name": "Ward 2", "region": "DC",
          "parent_id": "us:place:1150000", "extra": {"district": "2"}}
    assert api.ocd_id(dc) == f"{us}/district:dc/ward:2"
    board = {"id": "us:county_district:17031-2", "level": "county_district", "code": "17031-2", "name": "District 2",
             "region": "IL", "parent_id": "us:county:17031", "extra": {"district": "2"}}
    assert api.ocd_id(board) == f"{us}/state:il/county:cook/council_district:2"
    unmatched = {**seat, "id": "us:council_district:9999999-1", "code": "9999999-1", "parent_id": "us:place:9999999"}
    assert api.ocd_id(unmatched) is None


def test_ocd_tables_are_well_formed():
    t = json.loads((api.resources.files("election_atlas") / "ocd_ids.json").read_text())
    assert set(t) >= {"none", "place_as", "place_none", "local"}
    assert all(v.startswith("ocd-division/country:us/") and "/place:" in v for v in t["place_as"].values())
    assert all(v.startswith("ocd-division/country:us/") and v.rsplit("/", 1)[1] in
               ("council_district", "ward", "commissioner_district") for v in t["local"].values())
    assert not set(t["place_as"]) & set(t["place_none"])


# ---------- analytics mapping, docs ----------

def test_page_group_counts_the_api_paths_as_api():
    assert analytics.page_group("/v1/address") == "api_v1_address"
    assert analytics.page_group("/v1/point") == "api_v1_point"
    assert analytics.page_group("/v1/boundaries.geojson") == "download"


def test_guides_document_the_api(client):
    doc = client.get("/guides/address-to-districts-and-officials-json-api")
    assert doc.status_code == 200
    t = doc.text
    for needle in ("/v1/address", "/v1/point", "curl -s", "officials=1", "ocd_id", "not_on_file", "Retry-After",
                   "/local-districts", "listed cities and towns"):
        assert needle in t, needle
    assert "free" not in t.split("<main", 1)[1].split("<footer", 1)[0].lower()
    civic = client.get("/guides/google-civic-representatives-api-replacement")
    assert civic.status_code == 200
    t = civic.text
    for needle in ("Google Civic Information API Representatives replacement", "representativeInfoByAddress",
                   "elected officials by address", "city council members", "OCD-ID", "/v1/address", "/local-districts",
                   "US only"):
        assert needle in t, needle
    assert "free" not in t.split("<main", 1)[1].split("<footer", 1)[0].lower()
    assert "/guides/google-civic-representatives-api-replacement" in client.get("/guides").text
    assert "/guides/address-to-districts-and-officials-json-api" in client.get("/sitemap-pages.xml").text
    llms = client.get("/llms-full.txt").text
    assert "## JSON API (plain HTTP, no MCP)" in llms and "POST /v1/address" in llms


def test_tool_descriptions_say_what_people_search_for():
    doc = {n: " ".join((getattr(server, n).__doc__ or "").split()) for n in (
        "search_geographies", "lookup_address", "locate_point", "find_officials", "list_children", "related_geographies")}
    first = {n: d.split(". ")[0] for n, d in doc.items()}
    assert "US only" in first["lookup_address"] and "Address lookup" in first["lookup_address"]
    assert "US or Canada" in first["find_officials"] and "Elected officials" in first["find_officials"]
    assert first["list_children"].startswith("Hierarchy:") and "related_geographies" in doc["list_children"]
    assert first["related_geographies"].startswith("Crosswalk:") and "list_children" in doc["related_geographies"]
    for words in ("congressional district", "state legislative district", "voting precinct", "ZIP code",
                  "city council district", "county commissioner district", "elected officials"):
        assert words in doc["lookup_address"], words
    for words in ("congressional district", "state legislative district", "voting precinct", "ZIP code",
                  "city council district"):
        assert words in doc["search_geographies"] and words in doc["locate_point"].replace("districts", "district"), words


def test_server_json_matches_the_server():
    from pathlib import Path
    j = json.loads((Path(__file__).parents[1] / "server.json").read_text())
    assert j["version"] == server.mcp.version
    assert 1 <= len(j["description"]) <= 100
    for words in ("elected officials", "address lookup", "city council districts"):
        assert words in j["description"]


def test_canadian_address_is_not_matched_to_a_us_city(client, monkeypatch):
    sent = []
    monkeypatch.setattr(demo.urllib.request, "urlopen", lambda *a, **k: sent.append(a) or 1 / 0)
    for a in ("453 W 12th Ave, Vancouver, BC", "100 Queen St W, Toronto, ON M5H 2N2", "10 Main St, Calgary, Alberta"):
        r = client.get("/v1/address", params={"address": a})
        assert r.status_code == 404 and "Canadian address" in r.json()["error"], a
    assert sent == []   # never sent to the US geocoder
    for a in ("1 Main St, Ontario, CA 91764", "500 Ontario St, Chicago, IL 60611", "1 Alberta St, Portland, OR"):
        assert not demo.CANADA.search(a), a
