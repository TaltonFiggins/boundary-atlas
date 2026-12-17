from __future__ import annotations

import html
import json
import re

import pytest
import shapely
from starlette.testclient import TestClient

from election_atlas import demo, pages, server, site


@pytest.fixture
def client():
    # host=0.0.0.0 as in production (the SDK only pins the Host header for localhost binds)
    app = server.OpenAccess(server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0"))
    with TestClient(app, client=("203.0.113.7", 5000)) as c:
        yield c


# ---------- page ----------

def test_demo_page_is_free_with_a_donate_link(client, monkeypatch):
    monkeypatch.setenv("DONATE_URL", "https://donate.stripe.com/test_123")
    r = client.get("/demo")
    assert r.status_code == 200
    assert "maplibre-gl@4.7.1" in r.text                       # pinned version
    assert "https://donate.stripe.com/test_123" in r.text
    assert "Add to your agent</a>" in r.text and "/assets/bootstrap-5.3.3.min.css" in r.text   # the site's top bar and Bootstrap
    assert 'class="navbar' in r.text and 'href="/guides"' in r.text and 'id="donateTop"' in r.text
    assert "__NAVBAR__" not in r.text and "__BOOTSTRAP__" not in r.text
    assert "linear-gradient(180deg" not in r.text and 'class="cards"' not in r.text and "warn-bg" not in r.text
    assert "$25" not in r.text and "Bearer" not in r.text and "Subscribe" not in r.text
    assert "https://atlas.test/mcp" in r.text                   # install snippets point at PUBLIC_URL
    assert "approximation of USPS ZIP Codes" in r.text or "ZCTA" in r.text


def test_feedback_question_waits_for_the_answer_to_be_seen(client):
    t = client.get("/demo").text
    assert "new IntersectionObserver" in t and "$('#result') || $('#out')" in t and "min-width: 861px" in t
    assert "setTimeout(arm, 15000)" in t and "setTimeout(arm, 6000)" in t and "layers.getBoundingClientRect()" in t
    assert "#layers:not(.closed) ~ #mapnote" in t
    assert "(max-width:575.98px){.fb-btn{position:static" in client.get("/").text   # no floating button over a phone's page buttons


def test_empty_map_says_what_to_do_and_no_match_mentions_canada(client, monkeypatch):
    t = client.get("/demo").text
    assert 'id="emptyhint"' in t and "Pick an example above, or type a ZIP code" in t
    import io
    monkeypatch.setattr(demo.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b'{"result": {"addressMatches": []}}'))
    with pytest.raises(demo.DemoError) as e:
        demo.geocode("10 Rue Sherbrooke, Montreal QC")
    assert e.value.status == 404 and "Typed addresses are US only" in str(e.value) and "/lookup" in str(e.value)


def test_demo_page_has_a_copy_link_button_and_reads_the_fragment(client):
    t = client.get("/demo").text
    assert 'id="copyLink"' in t and "hs.get('lat')" in t and "location.hash" in t
    assert "'#lat=' + (+d.point.lat).toFixed(6)" in t                         # only the looked-up point, never the typed address
    assert "address=" not in t.split("function remember")[1].split("function submit")[0]


def test_demo_page_leads_an_address_with_its_officials_and_offers_the_next_step(client):
    t = client.get("/demo").text
    answer, mapdiv, result = t.index('<div id="answer"'), t.index('<div id="map"'), t.index('<div id="result"')
    assert mapdiv < answer < result                           # in the panel, above the ZIP's lists
    assert "#panel { display: contents; }" in t and "#answer { order: 1; }" in t and "#map { order: 2;" in t   # phone: answer, then map
    render = t[t.index("function renderAnswer"):t.index("function renderCalls")]
    assert render.index("Who represents") < render.index("<h3>Districts</h3>")
    assert "c.kind === 'official'" in render and 'href="tel:' in render and "Contact form" in render
    assert "Copy the answer" in render and 'href="#get">Add to Claude, ChatGPT or Cursor' in render
    text = render[render.index("function answerText"):]
    assert "pointHash" not in text and "shareUrl" not in text and "lat" not in text   # the copied text carries no link to the lookup
    assert "Add it to Claude, ChatGPT or Cursor. Free." in t


def test_demo_page_escapes_injected_config(client, monkeypatch):
    monkeypatch.setenv("DONATE_URL", "https://x.test/</script><script>alert(1)</script>")
    r = client.get("/demo")
    assert "</script><script>alert(1)" not in r.text


# ---------- lookups ----------

def test_zip_lookup_draws_zcta_precincts_county_and_districts(client):
    r = client.get("/demo/api/lookup", params={"zip": "07102"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["zcta"]["id"] == "us:zcta:07102"
    assert "approximation of USPS ZIP Codes" in d["zcta"]["note"]
    layers = d["layers"]
    assert [f["id"] for f in layers["zcta"]["features"]] == ["us:zcta:07102"]
    precincts = {f["id"]: f["properties"] for f in layers["precinct"]["features"]}
    assert set(precincts) == {"us:precinct:34013A", "us:precinct:34013B"}
    assert precincts["us:precinct:34013A"]["share"] == 0.6
    assert precincts["us:precinct:34013B"]["districts"]["congressional_district"]["id"] == "us:congressional_district:3410"
    # Each district is drawn as its part of the ZIP (an area to colour), with who holds it and a label point inside.
    zip_shape = shapely.from_geojson(json.dumps(layers["zcta"]["features"][0]["geometry"]))
    cds = {f["id"]: f for f in layers["congressional_district"]["features"]}
    assert set(cds) == {"us:congressional_district:3410", "us:congressional_district:3408"}
    parts = {k: shapely.from_geojson(json.dumps(f["geometry"])) for k, f in cds.items()}
    assert all(g.geom_type in ("Polygon", "MultiPolygon") and zip_shape.buffer(1e-6).contains(g) for g in parts.values())
    assert abs(parts["us:congressional_district:3410"].area / zip_shape.area - 0.75) < 0.01   # CD 10 / CD 8 split at -74.17
    ten = cds["us:congressional_district:3410"]["properties"]
    assert ten["who"] == "Test Rep Ten" and ten["share"] == 0.9
    assert parts["us:congressional_district:3410"].contains(shapely.Point(ten["lx"], ten["ly"]))
    assert cds["us:congressional_district:3408"]["properties"]["who"] == ""        # vacant
    # Each is also sent whole, as a closed shape with its own box (the map tints it and can zoom out to it): the
    # ZIP part lies inside it, and the two districts still meet on the line at lon -74.17.
    wholes = {f["id"]: f for f in layers["congressional_district_whole"]["features"]}
    assert set(wholes) == set(cds)
    for gid, f in wholes.items():
        g = shapely.from_geojson(json.dumps(f["geometry"]))
        assert g.geom_type in ("Polygon", "MultiPolygon") and g.buffer(1e-6).contains(parts[gid])
        assert g.area > parts[gid].area * 1.5 and len(f["properties"]["bbox"]) == 4
        assert -74.17 in {round(x, 5) for x, _ in shapely.get_coordinates(g)}
    # A district covering the whole ZIP is an area (the whole ZIP in one colour) inside its whole shape.
    for level in ("county", "state_senate_district", "state_house_district", "county_district"):
        assert len(layers[level]["features"]) == 1 and len(layers[level + "_whole"]["features"]) == 1
        whole = shapely.from_geojson(json.dumps(layers[level + "_whole"]["features"][0]["geometry"]))
        assert whole.buffer(1e-6).contains(zip_shape)
        assert d["summary"][level][0]["share"] == 1.0
    assert layers["state_senate_district"]["features"][0]["properties"]["who"] == "Senator Twenty-Nine"
    # City council wards and the county board district, with their members.
    wards = {f["properties"]["name"]: f["properties"] for f in layers["council_district"]["features"]}
    assert set(wards) == {"Ward 1", "Ward 2"} and wards["Ward 1"]["who"] == "Council One" and wards["Ward 2"]["who"] == ""
    assert d["summary"]["council_district"][0]["body"] == "Newark Municipal Council"
    assert d["summary"]["council_district"][0]["officials"] == [
        {"name": "Council One", "office": "Council Member", "website": "https://www.newarknj.gov/council",
         "note": "From Newark's own official roster, read 2026-11-20. Seats change after each election: confirm on the linked website."}]
    assert "officials" not in d["summary"]["council_district"][1]
    assert d["summary"]["council_district"][1]["body"] == "Newark Municipal Council"
    assert d["summary"]["county_district"][0]["officials"][0]["name"] == "Commissioner Three"
    # Each precinct's part inside the ZIP, for the strong fill (the fixture precincts lie inside the ZIP).
    inside = {f["id"]: shapely.from_geojson(json.dumps(f["geometry"])) for f in layers["precinct_in_zip"]["features"]}
    assert set(inside) == set(precincts)
    assert all(zip_shape.buffer(1e-6).contains(g) for g in inside.values())
    s = d["summary"]
    assert [x["share"] for x in s["congressional_district"]] == [0.9, 0.1]
    assert s["precinct"]["count"] == 2
    tools = [c["tool"] for c in d["calls"]]
    assert tools[:2] == ["locate_point", "related_geographies"]
    # zcta, precincts; the city, 2 wards, county board district, county, 2 CDs, senate, house
    assert tools.count("get_boundaries") == 2 + 1 + 2 + 1 + 1 + 2 + 1 + 1
    city = d["layers"]["place"]["features"]               # city limits: the part inside the ZIP, and the whole city
    assert [f["properties"]["name"] for f in city] == [r["name"] for r in s["place"]]
    assert [f["id"] for f in d["layers"]["place_whole"]["features"]] == [f["id"] for f in city]
    assert d["layers"]["place_whole"]["features"][0]["properties"]["bbox"]
    assert d["limits"]["hour"] == demo._limits()[0] - 1


def test_sliver_district_is_listed_not_drawn(client, monkeypatch):
    """A district that only grazes the ZIP's edge isn't a split: the ZIP is drawn as its one real district."""
    from election_atlas import demo as d
    monkeypatch.setattr(d, "MIN_CONTEXT_SHARE", 0.2)           # CD 8's 10% of the ZIP now counts as a sliver
    r = client.get("/demo/api/lookup", params={"zip": "07102"}).json()
    assert [f["id"] for f in r["layers"]["congressional_district"]["features"]] == ["us:congressional_district:3410"]
    assert [f["id"] for f in r["layers"]["congressional_district_whole"]["features"]] == ["us:congressional_district:3410"]
    assert len(r["summary"]["congressional_district"]) == 2    # still listed in the panel


def test_point_lookup_carries_the_address_cards(client):
    """A point's answer comes with the cards /lookup shows: its districts and who holds them, most local first."""
    d = client.get("/demo/api/lookup", params={"lat": "40.742", "lon": "-74.19"}).json()
    cards = [(c["label"], c["name"]) for c in d["point"]["cards"]]
    assert ("City council district", "Ward 1") in cards and ("Council Member", "Council One") in cards
    assert ("County board district", "District 3") in cards and ("County Commissioner", "Commissioner Three") in cards
    member = next(c for c in d["point"]["cards"] if c["label"] == "Council Member")
    assert member["detail"] == "Ward 1" and member["url"] == "https://www.newarknj.gov/council"
    ward = next(c for c in d["point"]["cards"] if c["label"] == "City council district")
    assert ward["detail"] == "Newark Municipal Council"
    labels = [c["label"] for c in d["point"]["cards"]]
    assert labels.index("Mayor") < labels.index("Council Member") < labels.index("County Commissioner") < labels.index("U.S. Representative")


def test_addresses_are_posted_not_put_in_the_url(client, monkeypatch):
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102",
                                                    "lat": 40.728, "lon": -74.17})
    r = client.post("/demo/api/lookup", json={"address": "1 Broad St, Newark NJ"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["point"]["address"] == "1 BROAD ST, NEWARK, NJ, 07102"
    assert ("City council district", "Ward 2") in [(c["label"], c["name"]) for c in d["point"]["cards"]]
    assert client.post("/demo/api/lookup", content=b"not json").status_code == 400
    page = client.get("/demo").text
    assert "method: 'POST'" in page and "sessionStorage.getItem('ba:q')" in page
    assert "sessionStorage.setItem('ba:q'" in client.get("/lookup").text     # the lookup form hands off to the map


def test_tool_calls_are_trimmed_for_display(client):
    d = client.get("/demo/api/lookup", params={"zip": "07102"}).json()
    precinct_call = next(c for c in d["calls"] if c["args"].get("children_level") == "precinct")
    assert precinct_call["args"] == {"id": "us:zcta:07102", "detail": "medium", "children_level": "precinct",
                                     "include_districts": True}
    ring = precinct_call["result"]["geojson"]["features"][0]["geometry"]["coordinates"][0]
    assert isinstance(ring[-1], str) and "more positions" in ring[-1]


def test_zip_results_match_locate_point(client):
    """Every precinct the demo draws for a ZIP contains the point locate_point reports inside it."""
    d = client.get("/demo/api/lookup", params={"zip": "07102"}).json()
    for lat, lon, want in ((40.735, -74.19, "us:precinct:34013A"), (40.735, -74.17, "us:precinct:34013B")):
        hits = {r["id"] for r in server.locate_point(lat, lon)["results"]}
        assert want in hits and "us:zcta:07102" in hits
        assert want in {f["id"] for f in d["layers"]["precinct"]["features"]}


def test_point_lookup_marks_the_point(client):
    r = client.get("/demo/api/lookup", params={"lat": "40.735", "lon": "-74.19"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["point"]["lat"] == 40.735
    assert any(x["id"] == "us:precinct:34013A" for x in d["point"]["located"])
    assert d["calls"][0]["tool"] == "locate_point"
    assert d["zcta"]["code"] == "07102"


def test_address_lookup_uses_geocoder(client, monkeypatch):
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102",
                                                    "lat": 40.735, "lon": -74.17})
    r = client.get("/demo/api/lookup", params={"address": "1 Broad St, Newark NJ"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["point"]["address"] == "1 BROAD ST, NEWARK, NJ, 07102"
    assert d["calls"][0]["tool"].startswith("Census Geocoder")
    assert any(x["id"] == "us:precinct:34013B" for x in d["point"]["located"])


@pytest.mark.parametrize("params,status", [
    ({"zip": "7102"}, 400),
    ({"zip": "07102,07103"}, 400),
    ({"zip": "99999"}, 404),
    ({"zip": "07102", "detail": "high"}, 400),
    ({"zip": "07102", "address": "1 Broad St Newark NJ"}, 400),
    ({}, 400),
    ({"lat": "51.5", "lon": "-0.12"}, 400),   # London: outside the US
    ({"lat": "abc", "lon": "1"}, 400),
    ({"address": "x"}, 400),
    ({"lat": "40.7"}, 400),                   # lat without lon
    ({"zip": "\uff10\uff17\uff11\uff10\uff12"}, 400),   # fullwidth digits aren't a ZIP
])
def test_bad_requests(client, params, status):
    r = client.get("/demo/api/lookup", params=params)
    assert r.status_code == status, r.text
    assert "error" in r.json()


def test_low_detail_is_allowed(client):
    assert client.get("/demo/api/lookup", params={"zip": "07102", "detail": "low"}).status_code == 200


# ---------- limits ----------

def test_hourly_limit_returns_429_with_retry_after(client, monkeypatch):
    monkeypatch.setenv("DEMO_PER_HOUR", "3")
    for _ in range(3):
        assert client.get("/demo/api/lookup", params={"zip": "07102"}).status_code == 200
    r = client.get("/demo/api/lookup", params={"zip": "07102"})
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
    assert "Hourly demo limit" in r.json()["error"]
    assert r.json()["kind"] == "limit" and r.json()["mcp_url"] == "https://atlas.test/mcp"


def test_daily_limit(monkeypatch):
    monkeypatch.setenv("DEMO_PER_HOUR", "100")
    monkeypatch.setenv("DEMO_PER_DAY", "5")
    lim = demo.RateLimiter()
    t = 1_000_000.0
    for i in range(5):   # spread over the day so the hourly window never fills
        ok, *_ = lim.acquire("a", now=t + i * 7200)
        lim.release("a")
        assert ok
    ok, retry, reason = lim.acquire("a", now=t + 5 * 7200)
    assert not ok and "Daily" in reason and retry > 0
    ok, *_ = lim.acquire("a", now=t + 86400 + 1)   # the first hit has aged out
    assert ok


def test_one_lookup_in_flight_per_client():
    lim = demo.RateLimiter()
    assert lim.acquire("a")[0]
    ok, _, reason = lim.acquire("a")
    assert not ok and "One lookup at a time" in reason
    assert lim.acquire("b")[0]          # other visitors aren't blocked
    lim.release("a")
    assert lim.acquire("a")[0]


def test_limits_are_per_ip_and_proxy_headers_need_opt_in(client, monkeypatch):
    monkeypatch.setenv("DEMO_PER_HOUR", "1")
    assert client.get("/demo/api/lookup", params={"zip": "07102"},
                      headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 200
    # Spoofed header is ignored by default: same bucket (the socket address), so this is limited.
    assert client.get("/demo/api/lookup", params={"zip": "07102"},
                      headers={"X-Forwarded-For": "198.51.100.2"}).status_code == 429
    monkeypatch.setenv("DEMO_TRUST_PROXY", "1")
    assert client.get("/demo/api/lookup", params={"zip": "07102"},
                      headers={"X-Forwarded-For": "198.51.100.3, 10.0.0.1"}).status_code == 200
    # With DEMO_TRUST_PROXY=1 the bucket is the entry the proxy appended (the last); a visitor-supplied first entry
    # can't open a new bucket.
    assert client.get("/demo/api/lookup", params={"zip": "07102"},
                      headers={"X-Forwarded-For": "203.0.113.9, 10.0.0.1"}).status_code == 429


def _req(headers: dict, host: str = "10.0.0.2"):
    from starlette.requests import Request
    return Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                    "client": (host, 1234)})


def test_client_ip_trust_modes(monkeypatch):
    spoof = {"X-Forwarded-For": "1.1.1.1, 9.9.9.9", "CF-Connecting-IP": "2.2.2.2", "Fly-Client-IP": "3.3.3.3"}
    monkeypatch.delenv("DEMO_TRUST_PROXY", raising=False)
    assert demo.client_ip(_req(spoof)) == "10.0.0.2"
    monkeypatch.setenv("DEMO_TRUST_PROXY", "1")
    assert demo.client_ip(_req(spoof)) == "9.9.9.9"
    monkeypatch.setenv("DEMO_TRUST_PROXY", "fly-client-ip")
    assert demo.client_ip(_req(spoof)) == "3.3.3.3"
    assert demo.client_ip(_req({"CF-Connecting-IP": "2.2.2.2"})) == "10.0.0.2"   # only the named header


def test_client_ip_behind_cloudflare_trusts_its_header_only_from_cloudflare(monkeypatch):
    monkeypatch.setenv("DEMO_TRUST_PROXY", "x-real-ip")
    via = {"X-Real-IP": "172.68.1.9", "CF-Connecting-IP": "203.0.113.7"}          # arrived from a Cloudflare address
    direct = {"X-Real-IP": "198.51.100.4", "CF-Connecting-IP": "203.0.113.7"}     # arrived directly, header made up
    assert demo.client_ip(_req(via)) == "172.68.1.9"                              # off unless asked for
    monkeypatch.setenv("DEMO_TRUST_CLOUDFLARE", "1")
    assert demo.client_ip(_req(via)) == "203.0.113.7"
    assert demo.client_ip(_req(direct)) == "198.51.100.4"
    assert demo.client_ip(_req({"X-Real-IP": "2606:4700:10::1", "CF-Connecting-IP": "2001:db8::5"})) == "2001:db8::5"
    assert demo.client_ip(_req({"X-Real-IP": "172.68.1.9"})) == "172.68.1.9"      # no header: the address it came from
    assert not demo.from_cloudflare("not an address")


def test_limiter_forgets_idle_and_caps_clients():
    lim = demo.RateLimiter(max_clients=3)
    t = 1_000_000.0
    for i, c in enumerate("abcde"):
        assert lim.acquire(c, now=t + i)[0]
        lim.release(c)
    assert list(lim.hits) == ["c", "d", "e"]          # oldest past the cap dropped
    assert lim.acquire("f", now=t + 86400 + 10)[0]    # a day later: the idle ones go
    assert list(lim.hits) == ["f"]


def test_global_pending_cap(monkeypatch):
    monkeypatch.setattr(demo, "MAX_PENDING", 2)
    lim = demo.RateLimiter()
    assert lim.acquire("a")[0] and lim.acquire("b")[0]
    ok, retry, reason = lim.acquire("c")
    assert not ok and "busy" in reason and retry > 0
    lim.release("a")
    assert lim.acquire("c")[0]


# ---------- what the demo refuses to do ----------

def test_guard_refuses_bulk_and_high_detail():
    state = {"id": "us:state:34", "level": "state"}
    zcta = {"id": "us:zcta:07102", "level": "zcta"}
    county = {"id": "us:county:34013", "level": "county"}
    with pytest.raises(demo.DemoError):
        demo.guard_boundaries(state, "precinct", "medium")
    with pytest.raises(demo.DemoError):
        demo.guard_boundaries({"id": "us:country:US", "level": "country"}, "county", "low")
    with pytest.raises(demo.DemoError):
        demo.guard_boundaries(county, "precinct", "medium")
    with pytest.raises(demo.DemoError):
        demo.guard_boundaries(zcta, "county", "medium")
    with pytest.raises(demo.DemoError):
        demo.guard_boundaries(zcta, None, "high")
    demo.guard_boundaries(zcta, "precinct", "medium")
    demo.guard_boundaries(state, None, "low")


def test_no_generic_tool_or_download_route(client):
    assert client.get("/demo/api/boundaries", params={"id": "us:state:34"}).status_code == 404
    r = client.get("/v1/boundaries.geojson", params={"id": "us:state:34", "children_level": "precinct"})
    assert r.status_code == 403   # unsigned


MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def _mcp(client, method="tools/list", params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, **({"params": params} if params else {})}
    return client.post("/mcp", json=body, headers={**MCP_HEADERS, **(headers or {})})


def test_mcp_is_open_without_a_key(client):
    r = _mcp(client)
    assert r.status_code == 200, r.text
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"locate_point", "get_boundaries", "related_geographies"} <= names
    r = _mcp(client, "tools/call", {"name": "locate_point", "arguments": {"lat": 40.735, "lon": -74.19}})
    assert r.status_code == 200 and "us:zcta:07102" in r.text


def test_mcp_refuses_a_bad_key_instead_of_falling_back(client):
    r = _mcp(client, headers={"authorization": "Bearer ea_live_not_a_real_key"})
    assert r.status_code == 401
    assert "remove the Authorization header" in r.json()["error"]


def test_mcp_is_rate_limited_per_ip(client, monkeypatch):
    monkeypatch.setenv("MCP_PER_MINUTE", "3")
    monkeypatch.setenv("DONATE_URL", "https://donate.test/x")
    for _ in range(3):
        assert _mcp(client).status_code == 200
    r = _mcp(client)
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0
    assert "per minute" in r.json()["error"] and r.json()["support"] == "https://donate.test/x"


def test_open_limiter_daily_and_inflight_caps(monkeypatch):
    monkeypatch.setenv("T_MIN", "100")
    monkeypatch.setenv("T_DAY", "3")
    lim = server.OpenLimiter("T_MIN", 0, "T_DAY", 0, 2, "calls")
    assert lim.acquire("a", now=1000)[0] and lim.acquire("a", now=1001)[0]
    ok, _, reason = lim.acquire("a", now=1002)
    assert not ok and "at once" in reason            # two in flight
    lim.release("a"); lim.release("a")
    assert lim.acquire("a", now=1003)[0]
    lim.release("a")
    ok, retry, reason = lim.acquire("a", now=1004)
    assert not ok and "Daily" in reason and retry > 80000
    assert lim.acquire("a", now=1000 + 86401)[0]      # the first call aged out
    assert lim.acquire("b", now=1004)[0]              # other callers unaffected


def test_anonymous_download_links_work_and_are_limited(client, monkeypatch):
    monkeypatch.setitem(server._HTTP, "on", True)
    token = server._KEY.set(server._anon_id("203.0.113.7"))
    try:
        res = server.get_boundaries("us:state:34", children_level="precinct", inline_max_kb=0)
    finally:
        server._KEY.reset(token)
    url = res["download_url"]
    assert "k=anon" in url and "203.0.113.7" not in url
    path = url.split("https://atlas.test", 1)[1]
    r = client.get(path)
    assert r.status_code == 200 and r.json()["type"] == "FeatureCollection"
    monkeypatch.setenv("DOWNLOADS_PER_MINUTE", "1")
    assert client.get(path).status_code == 429
    assert client.get(path.replace("sig=", "sig=0")).status_code == 403   # tampered


def test_llms_txt(client):
    r = client.get("/llms.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    t = r.text
    assert t.startswith("# Boundary Atlas\n\n> ")                   # llmstxt.org: H1, then a blockquote summary
    top = t.split("\n\n")[1]                                          # the summary says the one job, free, and how to add it
    assert "takes a US address" in top and "names the officials" in top and "free" in top and "no sign-in" in top
    assert "Claude, ChatGPT or Cursor" in top and "https://atlas.test/mcp" in top
    assert "https://atlas.test/mcp" in t and "claude mcp add --transport http boundary-atlas" in t
    assert "/city/<state>/<name>" in t and "Election Atlas" not in t
    assert "https://atlas.test/llms-full.txt" in t
    for name in site.TOOLS:
        assert f"`{name}`" in t
    assert "support it" not in t.lower()                              # no DONATE_URL set


def test_llms_full_txt_has_guide_tools_and_coverage(client, monkeypatch):
    monkeypatch.setattr(site, "_COUNTS", None)
    t = client.get("/llms-full.txt").text
    assert "## How to use the tools well" in t and "related_geographies" in t
    for name in site.TOOLS:
        assert f"### {name}(" in t                                      # every tool, with its parameters
    assert "### locate_point(lat: float, lon: float" in t
    assert "- ZIP codes (ZCTAs): 1" in t                                # live counts from the fixture atlas
    assert "Keep the attribution" in t


def test_home_page_is_crawlable_with_structured_data(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    t = r.text
    assert "<h1>Type an address. Get every district it is in and who represents it.</h1>" in t and "Election Atlas" not in t
    assert "<title>Boundary Atlas: every district and elected official for any US address</title>" in t
    assert "What people use it for" in t and "voting precincts" in t
    assert '<link rel=canonical href="https://atlas.test/">' in t and 'og:image" content="https://atlas.test/og.jpg"' in t
    ld = json.loads(t.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    types = {g["@type"] for g in ld["@graph"]}
    assert {"WebSite", "SoftwareApplication", "Dataset", "FAQPage"} <= types
    faq = next(g for g in ld["@graph"] if g["@type"] == "FAQPage")
    assert len(faq["mainEntity"]) == len(site.FAQ)
    assert all("{" not in q["acceptedAnswer"]["text"] for q in faq["mainEntity"])   # every placeholder filled
    for q, _ in site.FAQ:
        assert html.escape(q) in t                                      # the same FAQ is visible on the page


def test_robots_sitemap_and_share_image(client):
    robots = client.get("/robots.txt").text
    assert "User-agent: GPTBot" in robots and "User-agent: ClaudeBot" in robots
    assert "Disallow: /mcp" in robots and "Sitemap: https://atlas.test/sitemap.xml" in robots
    sm = client.get("/sitemap.xml")
    assert sm.headers["content-type"].startswith("application/xml") and "<sitemapindex" in sm.text
    for kind in ("pages", "zips"):
        assert f"<loc>https://atlas.test/sitemap-{kind}.xml</loc>" in sm.text
    pages_sm = client.get("/sitemap-pages.xml").text
    for path in ("/", "/demo", "/states", "/llms.txt", "/llms-full.txt", "/state/nj", "/congressional-district/nj-10",
                 "/congressional-district/nj-08"):
        assert f"<loc>https://atlas.test{path}</loc>" in pages_sm
    assert "<loc>https://atlas.test/zip/07102</loc>" in client.get("/sitemap-zips.xml").text
    og = client.get("/og.jpg")
    assert og.status_code == 200 and og.content[:3] == b"\xff\xd8\xff"


def test_plugin_skill_matches_the_agent_guide():
    from importlib import resources
    from pathlib import Path
    guide = resources.files("election_atlas").joinpath("agent_guide.md").read_text()
    skill = (Path(__file__).parents[1] / "plugins/election-atlas/skills/election-atlas/SKILL.md").read_text()
    assert skill.split("\n---\n", 1)[1].strip() == guide.strip()


# ---------- ZCTA support in the MCP tools ----------

def test_get_boundaries_precincts_in_a_zcta():
    res = server.get_boundaries("us:zcta:07102", children_level="precinct", include_districts=True)
    assert {f["id"] for f in res["geojson"]["features"]} == {"us:precinct:34013A", "us:precinct:34013B"}
    assert "ZCTA" in res["selection"]


def test_related_geographies_for_a_zcta():
    res = server.related_geographies("us:zcta:07102", level="congressional_district")
    assert [(r["id"], r["weight"]) for r in res["results"]] == [
        ("us:congressional_district:3410", 0.9), ("us:congressional_district:3408", 0.1)]


def test_locate_point_reports_the_zcta():
    res = server.locate_point(40.735, -74.19)
    assert "us:zcta:07102" in {r["id"] for r in res["results"]}


def test_trim_keeps_structure():
    fc = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}}
        for _ in range(5)]}
    t = demo.trim(fc)
    assert len(t["features"]) == 3 and "3 more features" in t["features"][-1]
    assert t["features"][0]["geometry"]["coordinates"][0][-1] == "… 3 more positions"
    assert json.dumps(t)


def test_busy_429_is_marked_busy_without_upsell(client, monkeypatch):
    monkeypatch.setattr(demo, "client_ip", lambda request: "visitor")
    monkeypatch.setattr(demo.LIMITER, "busy", {"visitor"})
    r = client.get("/demo/api/lookup", params={"zip": "07102"})
    assert r.status_code == 429
    assert r.json()["kind"] == "busy" and "mcp_url" not in r.json()



# ---------- fact pages (GEO) ----------

def _ld(page: str) -> list[dict]:
    return json.loads(page.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])["@graph"]


def test_zip_page_answers_the_district_question(client):
    r = client.get("/zip/07102")
    assert r.status_code == 200 and r.headers["cache-control"].startswith("public")
    t = r.text
    answer = ("ZIP code 07102 (Newark, NJ) spans 2 congressional districts, New Jersey's 10th congressional district "
              "(90% of residents) and New Jersey's 8th congressional district (10%), in Essex County. Its state senate "
              "district is State Senate District 29; its state house district is Assembly District 29.")
    reps = ("It is represented by Newark Mayor Mayor Newark; U.S. Representative Test Rep Ten (D) in NJ-10 or a vacant "
            "seat in NJ-08, depending on the address; U.S. Senators Senator One (D) and Senator Two (R); and State "
            "Senator Senator Twenty-Nine (D).")
    place = "ZIP code 07102 is in Newark (90% of residents), in Essex County, New Jersey. 10% of its residents live outside city limits."
    # the answer is in the HTML the server sends, at the top: districts and county, then the officials by name
    assert f"<h1>What district is ZIP code 07102 in?</h1>\n<p class=lead>{html.escape(answer + ' ' + reps)}</p>" in t
    assert html.unescape(t.split("<title>")[1].split("</title>")[0]).startswith("What district is ZIP code 07102 in? Newark, NJ")
    desc = html.unescape(t.split('<meta name=description content="')[1].split('"')[0])
    assert desc.startswith("ZIP code 07102 (Newark, NJ) spans 2 congressional districts") and "Test Rep Ten" in desc
    # it spans districts: say so and put the address box there, before the tables
    assert "ZIP code 07102 crosses district lines" in t and "Try:" not in t
    assert t.index("<p class=lead>") < t.index("crosses district lines") < t.index("<form id=f ") < t.index("<table")
    assert f"<p>{html.escape(place)}</p>" in t
    assert "General Assembly District 29" not in t                       # fixture names it "Assembly District 29"
    assert '<link rel=canonical href="https://atlas.test/zip/07102">' in t
    assert 'href="/congressional-district/nj-10"' in t and 'href="/state/nj"' in t and 'href="/demo?zip=07102"' in t
    assert 'related_geographies(id="us:zcta:07102")' in html.unescape(t)
    ld = {g["@type"]: g for g in _ld(t)}
    assert [(q["name"], q["acceptedAnswer"]["text"]) for q in ld["FAQPage"]["mainEntity"]] == [
        ("What district is ZIP code 07102 in?", answer), ("Who represents ZIP code 07102?", reps),
        ("What city and county is ZIP code 07102 in?", place)]
    assert ld["Place"]["description"] == answer + " " + reps
    assert ld["Place"]["address"]["addressLocality"] == "Newark"
    assert 'href="/city/nj/newark"' in t
    assert ld["Place"]["address"]["postalCode"] == "07102"
    assert [i["name"] for i in ld["BreadcrumbList"]["itemListElement"]] == ["Home", "New Jersey", "ZIP 07102"]


def test_city_page_names_who_represents_it_and_offers_the_address_box(client):
    t = client.get("/city/nj/newark").text
    lead = html.unescape(t.split("<p class=lead>")[1].split("</p>")[0])
    assert lead == ("Newark is a city in Essex County, New Jersey, with 311,549 residents in 2020. It spans 2 congressional "
                    "districts: NJ-10 (85%) and NJ-08 (15%). Its state senate district is State Senate District 29; its "
                    "state house district is Assembly District 29. It is represented by Mayor Mayor Newark; U.S. "
                    "Representative Test Rep Ten (D) in NJ-10 or a vacant seat in NJ-08, depending on the address; U.S. "
                    "Senators Senator One (D) and Senator Two (R); and State Senator Senator Twenty-Nine (D).")
    assert "<h1>What district is Newark, New Jersey in?</h1>" in t
    assert "<title>What district is Newark, New Jersey in? " in t
    assert "Newark crosses district lines" in t and t.index("<p class=lead>") < t.index("<form id=f ") < t.index("<table")
    qa = {q["name"]: q["acceptedAnswer"]["text"] for q in {g["@type"]: g for g in _ld(t)}["FAQPage"]["mainEntity"]}
    assert qa["Who represents Newark, New Jersey?"].startswith("It is represented by Mayor Mayor Newark; ")


def test_reps_sentence_rules():
    from election_atlas import pages
    rep = lambda n, gid, **kw: {"geo_id": gid, "office": "U.S. Representative", "name": n, "party": "Democrat", **kw}
    one = pages.reps_sentence({"officials": [rep("A", "us:congressional_district:3410")]}, "NJ-10")
    assert one == "NJ-10 is represented by U.S. Representative A (D)."
    # a member-elect is a clause of their own, with the date
    elect = {**rep("B", "us:congressional_district:3410", status="member-elect", takes_office="2027-01-03"),
             "office": "U.S. Representative-elect"}
    assert pages.reps_sentence({"officials": [rep("A", "us:congressional_district:3410"), elect]}) == (
        "It is represented by U.S. Representative A (D), and U.S. Representative-elect B (D), from January 3, 2027.")
    # a sitting member who won their redrawn district is named as its member; the newcomer next door keeps "-elect"
    kept = {**elect, "name": "K", "geo_id": "us:congressional_district:3411", "share": 0.8,
            "note": "Member-elect, takes office January 3, 2027. Serving until then under the previous map, in a district "
                    "that held about 74% of this district's residents."}
    old = rep("O", "us:congressional_district:3410", share=0.2, status="previous map")
    assert pages.reps_sentence({"officials": [kept, old, {**elect, "share": 0.2}]}) == (
        "It is represented by U.S. Representative K (D) in NJ-11 or O (D) in NJ-10, depending on the address, and "
        "U.S. Representative-elect B (D) in NJ-10, from January 3, 2027.")
    assert pages.reps_sentence({"officials": [{**kept, "share": 1.0}]}) == "It is represented by U.S. Representative K (D)."
    # past three districts only the count; a district with under 2% of residents is left to the table
    many = [rep(f"M{i}", f"us:congressional_district:34{i:02d}", share=0.25) for i in range(1, 5)]
    assert pages.reps_sentence({"officials": many}) == "It is represented by one of 4 U.S. Representatives, depending on the address."
    sliver = [rep("A", "us:congressional_district:3410", share=0.99), rep("Z", "us:congressional_district:3408", share=0.01)]
    assert pages.reps_sentence({"officials": sliver}) == "It is represented by U.S. Representative A (D)."
    assert pages.reps_sentence({"officials": []}) == ""
    # at the state only the U.S. Senators are named; the governor and other statewide officers stay in the table
    state = [{"geo_id": "us:state:34", "office": "U.S. Senator", "name": "S One", "party": "Democrat"},
             {"geo_id": "us:state:34", "office": "Governor", "name": "G One", "party": "Democratic"},
             {"geo_id": "us:state:34", "office": "Attorney General-elect", "name": "AG Two", "status": "member-elect",
              "takes_office": "2027-01-19"}]
    assert pages.reps_sentence({"officials": state}) == "It is represented by U.S. Senator S One (D)."
    assert pages.reps_sentence({"officials": [], "vacant_districts": ["us:congressional_district:3408"]}) == "Its U.S. House seat is vacant."


def test_district_and_state_pages(client):
    t = client.get("/congressional-district/nj-10").text
    assert "<h1>New Jersey&#x27;s 10th congressional district (NJ-10)</h1>" in t
    assert "<title>Who represents NJ-10? New Jersey&#x27;s 10th congressional district" in t
    assert html.unescape(t.split("<p class=lead>")[1].split("</p>")[0]).startswith(
        "New Jersey's 10th congressional district (NJ-10) is represented by U.S. Representative Test Rep Ten (D), and "
        "U.S. Senators Senator One (D) and Senator Two (R). It lies within Essex County")
    assert "crosses district lines" not in t
    v = html.unescape(client.get("/congressional-district/nj-08").text.split("<p class=lead>")[1].split("</p>")[0])
    assert v.startswith("New Jersey's 8th congressional district (NJ-08) is represented by U.S. Senators Senator One (D) "
                        "and Senator Two (R). Its U.S. House seat is vacant. It lies within")
    assert 'href="/zip/07102"' in t and "Essex County" in t
    assert client.get("/congressional-district/NJ-10").status_code == 200   # case-insensitive
    s = client.get("/state/nj").text
    assert "New Jersey has 2 congressional districts" in s and 'href="/zip/07102"' in s
    assert 'href="/congressional-district/nj-08"' in s
    assert 'href="/state/nj"' in client.get("/states").text


@pytest.mark.parametrize("url", ["/zip/99999", "/zip/abcde", "/zip/0710", "/congressional-district/nj-99",
                                 "/congressional-district/zz-01", "/congressional-district/nj", "/state/zz", "/state/new"])
def test_fact_pages_404_cleanly(client, url):
    r = client.get(url)
    assert r.status_code == 404 and "<h1>Not found</h1>" in r.text


def test_ordinals_and_district_labels():
    from election_atlas import pages
    assert [pages.place_name(n) for n in ("Newark city", "Anchorage Municipality", "Manhattan borough", "Chicago city")] == [
        "Newark", "Anchorage", "Manhattan", "Chicago"]
    assert pages.statistical("Los Angeles CCD") and pages.statistical("Anchorage census subarea")
    assert not pages.statistical("Newark city") and not pages.statistical("Evanston township")
    assert [pages.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 23, 101, 111)] == [
        "1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "23rd", "101st", "111th"]
    assert pages.cd_label("3410", "NJ", short=True) == "NJ-10"
    assert pages.cd_slug("1198", "DC") == "dc-al" and pages.cd_slug("0200", "AK") == "ak-al"


def test_home_links_states_and_verification_meta(client, monkeypatch):
    monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", "g-token-123")
    monkeypatch.setenv("BING_SITE_VERIFICATION", "b-token-456")
    t = client.get("/").text
    assert 'href="/state/nj"' in t and 'href="/zip/90210"' in t and 'href="/city/il/chicago"' in t
    assert '<meta name="google-site-verification" content="g-token-123">' in t
    assert '<meta name="msvalidate.01" content="b-token-456">' in t
    assert "/zip/<5-digit ZIP>" in client.get("/llms.txt").text


def test_indexnow_key_file(client, monkeypatch):
    assert client.get("/indexnow.txt").status_code == 404
    monkeypatch.setenv("INDEXNOW_KEY", "abc123def456")
    r = client.get("/indexnow.txt")
    assert r.status_code == 200 and r.text == "abc123def456"



def test_city_page(client):
    r = client.get("/city/nj/newark")
    assert r.status_code == 200
    t = html.unescape(r.text)
    assert ("Newark is a city in Essex County, New Jersey, with 311,549 residents in 2020. It spans 2 congressional "
            "districts: NJ-10 (85%) and NJ-08 (15%). Its state senate district is State Senate District 29; its state "
            "house district is Assembly District 29.") in t
    assert 'href="/zip/07102"' in t and "07102</a> (90%)" in t
    assert 'related_geographies(id="us:place:3451000")' in t
    ld = {g["@type"]: g for g in _ld(r.text)}
    assert ld["City"]["name"] == "Newark, New Jersey"
    assert "https://atlas.test/city/nj/newark" in client.get("/sitemap-cities.xml").text
    assert 'href="/city/nj/newark"' in client.get("/state/nj").text
    assert client.get("/city/nj/nowhere").status_code == 404


def test_related_geographies_lists_zips_in_a_city_or_county():
    res = server.related_geographies("us:place:3451000", level="zcta")
    assert [(r["id"], r["weight"]) for r in res["results"]] == [("us:zcta:07102", 0.9)]
    assert "ZIP codes" in res["direction"]
    res = server.related_geographies("us:county:34013", level="zcta")
    assert [r["id"] for r in res["results"]] == ["us:zcta:07102"]
    res = server.related_geographies("us:place:3451000")
    assert {r["level"] for r in res["results"]} == {"county", "congressional_district", "state_senate_district",
                                                    "state_house_district"}


def test_locate_point_returns_the_city():
    res = server.locate_point(40.735, -74.18)
    assert "us:place:3451000" in {r["id"] for r in res["results"]}


# ---------- address lookup ----------

def test_lookup_page_is_crawlable(client):
    r = client.get("/lookup")
    assert r.status_code == 200
    t = r.text
    assert "<h1>What city, county and districts am I in?</h1>" in t
    assert {g["@type"] for g in _ld(t)} >= {"FAQPage", "WebApplication", "BreadcrumbList"}
    assert 'href="/lookup"' in client.get("/").text


def test_lookup_api_by_address(client, monkeypatch):
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102",
                                                    "lat": 40.735, "lon": -74.18})
    r = client.post("/api/address", json={"address": "1 Broad St, Newark NJ"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matched_address"] == "1 BROAD ST, NEWARK, NJ, 07102"
    cards = {i["label"]: i for i in d["items"]}
    assert cards["City or town"]["name"] == "Newark" and cards["City or town"]["url"] == "/city/nj/newark"
    assert cards["ZIP code"]["name"] == "07102" and cards["ZIP code"]["url"] == "/zip/07102"
    assert cards["Congressional district"]["name"].startswith("New Jersey's 10th congressional district (NJ-10)")
    assert cards["County"]["name"] == "Essex County"
    assert "Voting precinct" in cards and "State house district" in cards


def test_lookup_api_by_location_and_errors(client, monkeypatch):
    r = client.post("/api/address", json={"lat": 40.735, "lon": -74.19})
    assert r.status_code == 200 and r.json()["country"] == "US"
    assert client.post("/api/address", json={"address": "x"}).status_code == 400
    assert client.post("/api/address", content=b"not json").status_code == 400
    assert client.post("/api/address", json={"lat": 51.5, "lon": -0.12}).status_code == 404   # London
    monkeypatch.setenv("LOOKUP_PER_MINUTE", "1")
    from election_atlas import lookup
    lookup._limiter().hits.clear()
    assert client.post("/api/address", json={"lat": 40.735, "lon": -74.19}).status_code == 200
    assert client.post("/api/address", json={"lat": 40.735, "lon": -74.19}).status_code == 429


def test_township_is_the_city_where_townships_govern(client):
    """West Orange, NJ has no Census place: the lookup shows its township (and mayor) as the city, not 'unincorporated'."""
    items = client.post("/api/address", json={"lat": 40.635, "lon": -74.115}).json()["items"]
    by = {i["label"]: i for i in items}
    assert by["City or town"]["name"] == "West Orange township"
    assert "Town or township" not in by                      # not shown twice
    assert not any("unincorporated" in i["name"] for i in items)
    assert by["Mayor"]["name"].startswith("Test Township Mayor")
    from election_atlas import server
    mayors = [o for o in server.find_officials(lat=40.635, lon=-74.115)["officials"] if o["office"] == "Mayor"]
    assert [o["name"] for o in mayors] == ["Test Township Mayor"]            # the MCP tool returns it too
    assert [o["name"] for o in server.find_officials(id="us:county_subdivision:3401379800")["officials"]
            if o["office"] == "Mayor"] == ["Test Township Mayor"]
    # a point in a place keeps working, and a point outside any municipality still says so
    newark = {i["label"]: i for i in client.post("/api/address", json={"lat": 40.735, "lon": -74.19}).json()["items"]}
    assert newark["City or town"]["name"] == "Newark"


def test_address_stays_out_of_urls():
    from pathlib import Path
    src = (Path(__file__).parents[1] / "src/election_atlas/lookup.py").read_text()
    assert "method: 'POST'" in src and "?address=" not in src


# ---------- guides ----------

def test_guides_index_and_pages(client):
    from election_atlas import guides
    t = client.get("/guides").text
    for g in guides.GUIDES:
        assert f'href="/guides/{g.slug}"' in t
    for g in guides.GUIDES:
        r = client.get(f"/guides/{g.slug}")
        assert r.status_code == 200, g.slug
        types = {x["@type"] for x in _ld(r.text)}
        assert {"HowTo", "FAQPage", "BreadcrumbList"} <= types, g.slug
        assert html.escape(g.prompt) in r.text
    assert client.get("/guides/nope").status_code == 404


def test_zip_crosswalk_guide_has_a_live_example(client):
    t = client.get("/guides/find-districts-by-address").text
    assert "<h2>Live example</h2>" in t or "Things to know" in t       # example can't fail the page
    sm = client.get("/sitemap-pages.xml").text
    assert "https://atlas.test/guides/zip-to-county-crosswalk" in sm and "https://atlas.test/lookup" in sm
    llms = client.get("/llms.txt").text
    assert "## Guides" in llms and "/guides/zip-to-county-crosswalk" in llms
    assert "How to convert ZIP code data to counties" in client.get("/llms-full.txt").text
    home = client.get("/").text
    assert 'href="/guides/zip-to-county-crosswalk"' in home and 'href="/guides"' in home


def test_compare_page(client):
    r = client.get("/compare")
    assert r.status_code == 200
    t = r.text
    for name in ("U.S. Census Geocoder", "HUD-USPS ZIP crosswalk", "Cicero (Melissa)", "Geocodio", "zip-codes.com"):
        assert html.escape(name) in t
    assert "When to use something else" in t and "checked November 6, 2026" in t
    assert {g["@type"] for g in _ld(t)} >= {"FAQPage", "BreadcrumbList"}
    assert "https://atlas.test/compare" in client.get("/sitemap-pages.xml").text
    assert "/compare" in client.get("/llms.txt").text



def test_privacy_page(client, monkeypatch):
    r = client.get("/privacy")
    assert r.status_code == 200 and "Privacy policy" in r.text
    assert "never written to disk" in r.text and "mailto:" not in r.text
    monkeypatch.setenv("SUPPORT_EMAIL", "help@atlas.test")
    assert 'href="mailto:help@atlas.test"' in client.get("/privacy").text
    assert "https://atlas.test/privacy" in client.get("/sitemap-pages.xml").text
    assert "/privacy" in client.get("/llms.txt").text and 'href="/privacy"' in client.get("/").text


def test_every_tool_has_title_and_read_only_hint():
    import asyncio
    from election_atlas import server
    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) >= 12
    for t in tools:
        assert t.title, t.name
        a = t.annotations.model_dump(by_alias=True)
        assert a["readOnlyHint"] is (t.name != "send_feedback"), t.name
        assert a["title"] == t.title, t.name   # Claude's connector directory reads the title from annotations
    assert tools[0].annotations is not tools[1].annotations   # each tool has its own, not one shared object

def test_privacy_page_and_llms_txt_agree(client, monkeypatch):
    monkeypatch.delenv("GOOGLE_TAG_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_PROXY", raising=False)           # atlas.test is not behind Cloudflare
    assert "no cookies" in client.get("/llms.txt").text and "Cloudflare" not in client.get("/privacy").text
    monkeypatch.setenv("CLOUDFLARE_PROXY", "1")
    llms, page = client.get("/llms.txt").text, client.get("/privacy").text
    assert "pass through Cloudflare" in llms and "Cloudflare sees your IP address" in page and "no cookies" in llms
    monkeypatch.setenv("GOOGLE_TAG_ID", "GTM-TEST1234")
    llms, page = client.get("/llms.txt").text, client.get("/privacy").text
    assert "Google Analytics, which sets cookies" in llms and "sets cookies" in page and "no cookies" not in llms
    assert "December 10, 2026" in page
    monkeypatch.delenv("CLOUDFLARE_PROXY")
    monkeypatch.setenv("PUBLIC_URL", "https://boundarymcp.com")
    assert "Cloudflare" in client.get("/privacy").text


# ---------- officials ----------

def test_find_officials_by_district_place_point_and_vacancy():
    res = server.find_officials(id="us:congressional_district:3410")
    assert [o["name"] for o in res["officials"]] == ["Test Rep Ten", "Senator One", "Senator Two"]
    res = server.find_officials(id="us:place:3451000")
    rep = next(o for o in res["officials"] if o["office"] == "U.S. Representative")
    assert rep["share"] == 0.85 and res["vacant_districts"] == ["us:congressional_district:3408"]
    res = server.find_officials(lat=40.742, lon=-74.19)
    assert {o["name"] for o in res["officials"]} == {"Test Rep Ten", "Senator One", "Senator Two", "Senator Twenty-Nine",
                                                    "Mayor Newark", "Council One", "Commissioner Three"}
    assert [o["name"] for o in res["officials"]][:3] == ["Mayor Newark", "Council One", "Commissioner Three"]
    assert {o["name"] for o in server.find_officials(lat=40.742, lon=-74.19, local=False)["officials"]} == {
        "Test Rep Ten", "Senator One", "Senator Two", "Senator Twenty-Nine"}
    assert [o["name"] for o in res["officials"]][3:6] == ["Test Rep Ten", "Senator One", "Senator Two"]
    assert "error" in server.find_officials()
    assert "error" in server.find_officials(id="us:nowhere:1")


def test_officials_on_pages_and_lookup(client, monkeypatch):
    t = client.get("/congressional-district/nj-10").text
    assert "Who represents NJ-10" in t and 'href="https://rep10.example.gov"' in t and "202-555-0110" in t
    z = client.get("/zip/07102").text
    assert "Elected officials" in z and "Vacant" in z and "Senator One" in z and "Senator Twenty-Nine" in z
    assert 'href="https://www.newarknj.gov"' in z and "code of ordinances" in z
    assert "Members of Congress from New Jersey" in client.get("/state/nj").text
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "X", "lat": 40.735, "lon": -74.19})
    d = client.post("/api/address", json={"address": "1 Broad St, Newark NJ"}).json()
    labels = [i["label"] for i in d["items"]]
    assert "U.S. Representative" in labels and labels.count("U.S. Senator") == 2
    rep = next(i for i in d["items"] if i["label"] == "U.S. Representative")
    assert rep["name"] == "Test Rep Ten (D)" and rep["external"] is True
    assert rep["kind"] == "official" and "phone" in rep and "contact" in rep   # the map page lists officials first
    assert all(i.get("kind") in (None, "link") for i in d["items"] if i["label"] in ("County", "City website"))



def test_state_legislators_and_links_in_tools_and_lookup(client, monkeypatch):
    res = server.find_officials(lat=40.735, lon=-74.19)
    assert "Senator Twenty-Nine" in {o["name"] for o in res["officials"]}
    assert "us:state_house_district:34029" in res["no_member_on_record"]
    assert server.find_officials(id="us:state:34", state_legislators=False)["officials"][0]["office"] in (
        "U.S. Representative", "U.S. Senator")
    assert server.get_geography("us:place:3451000")["links"][0]["url"] == "https://www.newarknj.gov"
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "X", "lat": 40.735, "lon": -74.18})
    d = client.post("/api/address", json={"address": "1 Broad St, Newark NJ"}).json()
    cards = {i["label"]: i for i in d["items"]}
    assert cards["State Senator"]["name"].startswith("Senator Twenty-Nine")
    assert cards["City website"]["url"] == "https://www.newarknj.gov"
    assert cards["County website"]["url"] == "https://essexcountynj.org"
    t = client.get("/city/nj/newark").text
    assert "Local government" in t and 'href="https://www.newarknj.gov"' in t


def test_legislator_district_names_match():
    from election_atlas.ingest import officials
    n = officials._norm
    assert n("State House District Carroll 01") == n("Carroll 1")
    assert n("10th Bristol District") == n("10th Bristol") != n("20th Middlesex District")
    assert n("State Legislative Subdistrict 11A") == n("11A")
    assert n("State Representative District 38") == n("38")
    assert n("Addison-1 State House District") == n("Addison-1")



def test_mayors_and_council_links():
    res = server.find_officials(lat=40.735, lon=-74.18)
    assert res["officials"][0]["name"] == "Mayor Newark"            # local first
    res = server.find_officials(id="us:place:3451000")
    assert "Mayor Newark" in {o["name"] for o in res["officials"]}
    res = server.find_officials(id="us:zcta:07102")
    m = next(o for o in res["officials"] if o["office"] == "Mayor")
    assert m["share"] == 0.9                                       # 90% of the ZIP lives in Newark
    assert "Mayor Newark" not in {o["name"] for o in server.find_officials(id="us:place:3451000", local=False)["officials"]}


def test_mayor_and_council_on_city_page_and_lookup(client, monkeypatch):
    t = client.get("/city/nj/newark").text
    assert "Mayor Newark" in t and "Newark Municipal Council" in t and "citywide" in t
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "X", "lat": 40.735, "lon": -74.18})
    d = client.post("/api/address", json={"address": "1 Broad St, Newark NJ"}).json()
    cards = {i["label"]: i for i in d["items"]}
    assert cards["Mayor"]["name"] == "Mayor Newark" and "Newark" in cards["Mayor"]["detail"]
    assert cards["City council"]["url"] == "https://www.newarknj.gov/council"


def test_canonical_host_redirects_pages_but_not_apis(monkeypatch):
    monkeypatch.setenv("CANONICAL_HOST", "boundarymcp.com")
    app = lambda: server.CanonicalHost(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")))
    with TestClient(app(), base_url="https://old-host.example") as c:
        r = c.get("/zip/07102?x=1", follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == "https://boundarymcp.com/zip/07102?x=1"
        assert c.get("/healthz", follow_redirects=False).status_code == 200
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"accept": "application/json, text/event-stream"})
        assert r.status_code == 200                                       # agents keep working on the old host
    with TestClient(app(), base_url="https://boundarymcp.com") as c:
        assert c.get("/zip/07102", follow_redirects=False).status_code == 200
    monkeypatch.delenv("CANONICAL_HOST")
    with TestClient(app(), base_url="https://old-host.example") as c:
        assert c.get("/zip/07102", follow_redirects=False).status_code == 200   # off unless set


def test_pages_use_the_bootstrap_stylesheet_served_here(client):
    from election_atlas import pages
    for path in ("/", "/lookup", "/zip/07102", "/guides", "/compare", "/privacy"):
        t = client.get(path).text
        assert f'<link rel=stylesheet href="{pages.BOOTSTRAP}">' in t, path
        assert "http" not in pages.BOOTSTRAP                           # no request to another host
        assert "border-left:4px" not in t and "#f6f5f1" not in t, path
    r = client.get(pages.BOOTSTRAP)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/css") and "Bootstrap  v5.3.3" in r.text[:200]
    assert "immutable" in r.headers["cache-control"]


def test_home_page_leads_with_the_one_job_then_the_address_box_then_the_install_block(client):
    t = client.get("/").text
    assert t.count('id=connect') == 1 and 'href="#connect"' in t
    lead = t.split("<p class=lead>", 1)[1].split("</p>", 1)[0]       # what an assistant reads first, in the HTML itself
    assert "takes a US address" in lead and "names the officials" in lead and "free" in lead and "no sign-in" in lead
    assert "Claude, ChatGPT or Cursor" in lead and "https://atlas.test/mcp" in lead
    assert t.index("<h1>") < t.index("<p class=lead>") < t.index("<form id=f") < t.index("id=connect") < t.index('src="/og.jpg"')
    assert "Add it to Claude, ChatGPT or Cursor</h2>" in t
    assert f"{len(site.tool_names()) - 1} read-only tools" in t
    assert t.count("claude mcp add --transport http boundary-atlas") == 1          # the snippets are on the page once
    assert t.count("data-copy") >= 4 and "navigator.clipboard" in t and "loading=lazy" in t
    assert "<li>Choose Add custom connector.</li>" in t and "requests a minute" in t


def test_favicon_and_home_links(client):
    for path in ("/favicon.svg", "/favicon.ico"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml") and "<svg" in r.text
        assert "max-age=31536000" in r.headers["cache-control"]
    t = client.get("/").text
    assert 'href="/demo?zip=60611">Map</a>' in t and "<link rel=icon href=\"data:image/svg+xml," in t
    assert "\\_" not in t and "\\_" not in client.get("/llms.txt").text and "\\_" not in client.get("/llms-full.txt").text


def test_home_page_has_the_address_lookup(client):
    t = client.get("/").text
    assert '<form id=f class="lookup' in t and "Your address isn't stored." in t
    assert "fetch('/api/address'" in t and 'data-addr="233 S Wacker Dr, Chicago, IL 60606"' in t
    assert "?address=" not in t                                        # the address never goes in a URL
    l = client.get("/lookup").text
    assert '<form id=f class="lookup' in l and "the mayor" in l and "are coming" not in l


# ---------- search and address lookup (MCP) ----------

def test_search_puts_the_obvious_match_first_and_stays_small():
    ids = lambda q, **kw: [r["id"] for r in server.search_geographies(q, **kw)["results"]]
    assert ids("Newark")[0] == "us:place:3451000"                       # the city, before 'Newark ward A'
    assert ids("Newark, NJ")[0] == "us:place:3451000"
    assert ids("newark new jersey")[0] == "us:place:3451000"
    assert ids("Essex")[0] == "us:county:34013" and ids("essex county nj")[0] == "us:county:34013"
    assert ids("07102") == ["us:zcta:07102"]
    assert ids("West Orange")[0] == "us:county_subdivision:3401379800"
    precincts = ids("Newark ward")
    assert precincts and all(i.startswith("us:precinct:") for i in precincts)
    r = server.search_geographies("Newark")["results"][0]
    assert set(r) <= {"id", "level", "name", "full_name", "region", "population"}     # compact rows
    assert server.search_geographies("Newark", limit=1).get("more") is True


def test_search_understands_congressional_district_names():
    one = lambda q, **kw: [r["id"] for r in server.search_geographies(q, **kw)["results"]]
    for q in ("NJ-10", "nj 10", "NJ10", "New Jersey's 10th congressional district",
              "congressional district 10, New Jersey", "10th Congressional District of NJ"):
        assert one(q) == ["us:congressional_district:3410"], q
    assert one("NJ-08") == ["us:congressional_district:3408"]
    assert one("NJ-10", level="county") == []                             # a level filter still wins
    assert "us:congressional_district:3410" in one("nj 10th district")    # no 'congressional': plain search finds it


def test_search_hints_when_nothing_matches():
    r = server.search_geographies("1 Broad St, Newark NJ")
    assert r["results"] == [] and "lookup_address" in r["hint"] and "street address" in r["hint"]
    r = server.search_geographies("zzzzqq")
    assert r["results"] == [] and "No name matched" in r["hint"]
    assert "hint" in server.search_geographies("  ")


def test_lookup_address_geocodes_then_locates(monkeypatch):
    seen = []
    def fake(address):
        seen.append(address)
        return {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102", "lat": 40.735, "lon": -74.19}
    monkeypatch.setattr(demo, "geocode", fake)
    r = server.lookup_address("  1 Broad St,   Newark NJ ")
    assert seen == ["1 Broad St, Newark NJ"]
    assert r["matched_address"].startswith("1 BROAD ST") and (r["lat"], r["lon"]) == (40.735, -74.19)
    got = {x["level"]: x["id"] for x in r["results"]}
    assert got["place"] == "us:place:3451000" and got["congressional_district"] == "us:congressional_district:3410"
    assert got == {x["level"]: x["id"] for x in server.locate_point(40.735, -74.19)["results"]}
    assert "officials" not in r
    r = server.lookup_address("1 Broad St, Newark NJ", levels=["county"], include_officials=True)
    assert [x["level"] for x in r["results"]] == ["county"]
    assert "Test Rep Ten" in [o["name"] for o in r["officials"]]


def test_lookup_address_errors_are_actionable(monkeypatch):
    def none(address):
        raise demo.DemoError("no match", 404)
    monkeypatch.setattr(demo, "geocode", none)
    r = server.lookup_address("999 Nowhere Rd, Newark NJ")
    assert r["matched"] is False and "us:zcta:" in r["error"]
    def down(address):
        raise demo.DemoError("down", 502)
    monkeypatch.setattr(demo, "geocode", down)
    r = server.lookup_address("1 Broad St, Newark NJ")
    assert r["retry"] is True and "locate_point" in r["error"]
    assert "error" in server.lookup_address("x")


def test_lookup_address_is_listed_as_reaching_outside():
    import asyncio
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    a = tools["lookup_address"].annotations.model_dump(by_alias=True)
    assert a["readOnlyHint"] is True and a["openWorldHint"] is True
    assert "lookup_address" in tools["locate_point"].description and "lookup_address" in tools["find_officials"].description


# ---------- analytics ----------

@pytest.fixture
def tracked(tmp_path, monkeypatch):
    from election_atlas import analytics
    monkeypatch.setenv("ANALYTICS_DB", str(tmp_path / "analytics.db"))
    analytics.COLLECTOR.counts.clear()
    analytics.COLLECTOR.uniques.clear()
    analytics.COLLECTOR.landed.clear()   # the same test visitor 'landed' in an earlier test
    app = analytics.Analytics(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")))
    with TestClient(app, base_url="https://boundarymcp.com", client=("198.51.100.20", 1234)) as c:
        yield c, analytics


BROWSER = {"user-agent": "Mozilla/5.0", "accept-language": "en-US,en;q=0.9", "sec-fetch-mode": "navigate",
           "sec-fetch-dest": "document"}


def test_analytics_counts_pages_referrers_bots_and_mcp(tracked):
    c, analytics = tracked
    c.get("/zip/07102", headers={**BROWSER, "referer": "https://chatgpt.com/"})
    c.get("/city/nj/newark?utm_source=perplexity.ai", headers=BROWSER)
    c.get("/", headers={**BROWSER, "referer": "https://www.google.com/search?q=x"})
    c.get("/guides", headers={**BROWSER, "referer": "https://example.org/post/123?secret=1"})
    c.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)"})
    c.get("/zip/99999", headers={"user-agent": "Mozilla/5.0 (compatible; ClaudeBot/1.0)"})
    c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "2.0"}}},
        headers={"accept": "application/json, text/event-stream", "user-agent": "claude-code/2.0"})
    c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "locate_point", "arguments": {"lat": 40.735, "lon": -74.19}}},
        headers={"accept": "application/json, text/event-stream", "user-agent": "claude-code/2.0"})
    s = analytics.summary()
    assert s["pages"] == {"zip": 1, "city": 1, "home": 1, "guides": 1}
    assert s["ai_referrals"] == {"ChatGPT": 1, "Perplexity": 1}
    assert s["referrers"]["Google"] == 1 and s["referrer_hosts"] == {"example.org": 1}
    assert s["bots"] == {"GPTBot": 1, "ClaudeBot": 1}
    assert s["bot_pages"] == {"GPTBot → zip": 1, "ClaudeBot → zip:404": 1}
    assert s["tools"] == {"locate_point": 1} and s["tool_clients"] == {"claude-code": 1}
    assert s["mcp_clients"] == {"claude-code": 1}
    assert s["daily"][-1]["uniques_site"] == 1 and s["daily"][-1]["uniques_mcp"] == 1


def test_analytics_splits_the_signs_of_real_use_by_day(tracked):
    c, analytics = tracked
    c.get("/", headers={**BROWSER, "referer": "https://www.google.com/search?q=x"})
    c.get("/zip/07102", headers={**BROWSER, "referer": "https://chatgpt.com/"})
    c.get("/local-officials-data", headers={**BROWSER, "referer": "https://www.bing.com/"})
    c.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 AppleWebKit/537.36; compatible; ChatGPT-User/1.0"})
    c.get("/zip/07102", headers={"user-agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"})        # a crawl, not a fetch for someone
    c.get("/api/address?address=x", headers=BROWSER)
    for agent in ("Cursor/1.0", "Cursor/1.0", "some-probe/0.1"):
        c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "locate_point", "arguments": {"lat": 40.735, "lon": -74.19}}},
            headers={"accept": "application/json, text/event-stream", "user-agent": agent})
    day = analytics.summary()["daily"][-1]
    assert (day["google_visits"], day["ai_link_visits"], day["data_page_views"]) == (1, 1, 1)
    assert day["assistant_fetches"] == 1 and day["lookups"] == 1
    assert day["tool_calls"] == 3 and day["tool_callers"] == {"Cursor": 2, "some-probe": 1}


def _tool_call(c, agent, tool="locate_point", ip=None):
    headers = {"accept": "application/json, text/event-stream", "user-agent": agent}
    return c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": tool, "arguments": {"lat": 40.735, "lon": -74.19}}}, headers=headers)


def test_who_came_back_names_an_app_on_its_third_day(tracked):
    c, analytics = tracked
    from datetime import UTC, datetime, timedelta
    day = lambda n: (datetime.now(UTC) - timedelta(days=n)).strftime("%Y-%m-%d")
    for agent in ("Cursor/1.0", "Cursor/1.0", "BrickBlueBot/2.0", "python-httpx/0.27"):
        _tool_call(c, agent)
    _tool_call(c, "Cursor/1.0", tool="__no_such_tool__")              # a probe for a made-up tool is not use
    _tool_call(c, "codex-mcp-client/0.9", tool="__no_such_tool__")
    assert analytics.summary()["returning_callers"]["came_back"] == []   # one day is not coming back
    conn = analytics.connect()
    conn.executemany("INSERT INTO counts (day, kind, key, sub, n) VALUES (?, 'tool', ?, ?, ?)", [
        (day(1), "locate_point", "Cursor", 4), (day(40), "find_officials", "Cursor", 1),      # Cursor: 3 days in all
        (day(1), "locate_point", "BrickBlueBot", 2), (day(2), "locate_point", "BrickBlueBot", 2),
        (day(1), "locate_point", "claude-code", 1), (day(2), "locate_point", "claude-code", 1),   # only 2 days
        (day(1), "locate_point", "python-httpx", 1), (day(2), "locate_point", "python-httpx", 1),
        (day(120), "locate_point", "Windsurf", 9)])                                               # too long ago
    conn.commit()
    conn.close()
    s = analytics.summary()
    r = s["returning_callers"]
    assert r["came_back"] == ["Cursor"] and r["return_days"] == 3 and r["window_days"] == 90
    by = {p["name"]: p for p in r["programs"]}
    assert set(by) == {"Cursor", "claude-code", "python-httpx", "BrickBlueBot"}
    assert [p["name"] for p in r["programs"]] == ["Cursor", "claude-code", "python-httpx", "BrickBlueBot"]
    cursor = by["Cursor"]
    assert (cursor["kind"], cursor["days"], cursor["calls"]) == ("app", 3, 7)
    assert cursor["first"] == day(40) and cursor["last"] == day(0) and cursor["recent_days"] == [day(40), day(1), day(0)]
    assert cursor["tools"] == {"locate_point": 6, "find_officials": 1}
    assert cursor["most_callers_in_a_day"] == 1                      # two calls today, one caller
    assert (by["BrickBlueBot"]["kind"], by["BrickBlueBot"]["days"]) == ("tester", 3)
    assert (by["python-httpx"]["kind"], by["python-httpx"]["days"]) == ("plain", 3)
    assert by["claude-code"]["most_callers_in_a_day"] is None        # no call since callers were counted
    today = s["daily"][-1]
    assert today["tool_caller_people"] == {"Cursor": 1, "BrickBlueBot": 1, "python-httpx": 1}   # no probe-only caller
    assert not any(k.startswith("uniques_tool") for k in today)
    page = analytics.stats_html(s)
    assert "Back on 3 or more days: Cursor." in page and "<b>Cursor</b>" in page and "Windsurf" not in page


@pytest.mark.parametrize("name,kind", [
    ("Cursor", "app"), ("Claude-User", "app"), ("codex-mcp-client", "app"), ("claude-code", "app"),
    ("Visual Studio Code", "app"), ("openai-mcp", "app"),
    ("BrickBlueBot", "tester"), ("KitScout-LiveCheck", "tester"), ("FaceabotProbe", "tester"), ("mcp-index", "tester"),
    ("directory-self-test", "tester"), ("mcp-geo-measurement", "tester"), ("claude-directory-probe", "tester"),
    ("Toolhub-Crawler", "tester"), ("agent2tool-verify", "tester"),
    ("curl", "plain"), ("Go-http-client", "plain"), ("python-httpx", "plain"), ("node", "plain"), ("Mozilla", "plain"),
    ("unknown", "plain")])
def test_caller_kind(name, kind):
    from election_atlas import analytics
    assert analytics.caller_kind(name) == kind


def test_links_from_the_sites_other_addresses_are_not_referrals(tracked, monkeypatch):
    c, analytics = tracked
    old = {**BROWSER, "referer": "https://atlas-old.up.railway.app/zip/07102"}
    c.get("/", headers={**BROWSER, "referer": "https://example.org/post"})
    c.get("/zip/07102", headers=old)                       # before the old address is named: counted as another site
    s = analytics.summary()
    assert s["referrers"] == {"other site": 2} and s["referrer_hosts"] == {"example.org": 1, "atlas-old.up.railway.app": 1}
    monkeypatch.setenv("OWN_HOSTS", "atlas-old.up.railway.app, www.second.example")
    s = analytics.summary()                                # the days already counted are put right too
    assert s["referrers"] == {"other site": 1, "internal": 1} and s["referrer_hosts"] == {"example.org": 1}
    c.get("/zip/07102", headers=old)
    c.get("/zip/07102", headers={**BROWSER, "referer": "https://second.example/x"})
    s = analytics.summary()
    assert s["referrers"] == {"other site": 1, "internal": 3} and s["referrer_hosts"] == {"example.org": 1}


def test_analytics_separates_suspected_automation_from_people(tracked):
    c, analytics = tracked
    ua = {"user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/130"}   # a browser UA, nothing else
    c.get("/zip/07102", headers=ua)                                                  # no Accept-Language
    c.get("/zip/07102", headers={**ua, "accept-language": "en-US"})                  # no Sec-Fetch-*
    c.get("/zip/07102", headers={**BROWSER, "sec-fetch-mode": "cors"})               # not a navigation
    c.head("/zip/07102", headers=BROWSER)                                            # browsers don't HEAD pages
    c.get("/city/nj/newark", headers={**BROWSER, "referer": "https://boundarymcp.com/zip/07102"})   # never landed
    s = analytics.summary()
    assert s.get("pages", {}) == {} and s["daily"][-1].get("uniques_site", 0) == 0
    assert s["suspect_reasons"] == {"no-language": 1, "no-fetch-metadata": 1, "not-navigation": 1, "not-get": 1,
                                    "internal-no-landing": 1}
    # a person lands from Google, then follows our links: counted, and the internal clicks count too
    c.get("/", headers={**BROWSER, "referer": "https://www.google.com/"})
    c.get("/zip/07102", headers={**BROWSER, "referer": "https://boundarymcp.com/"})
    s = analytics.summary()
    assert s["pages"] == {"home": 1, "zip": 1} and s["daily"][-1]["uniques_site"] == 1
    assert s["suspect_pages"] == {"zip": 4, "city": 1} and s["daily"][-1]["suspect"] == 5
    assert s["suspects_split_since"] == s["daily"][-1]["day"]


def test_analytics_stores_nothing_personal(tracked):
    c, analytics = tracked
    c.get("/zip/07102?address=1%20Main%20St", headers={**BROWSER, "referer": "https://example.org/a?b=c"})
    c.post("/api/address", json={"address": "233 S Wacker Dr, Chicago, IL"})
    analytics.COLLECTOR.flush()
    raw = analytics.db_path().read_bytes() + b"".join(
        p.read_bytes() for p in analytics.db_path().parent.glob("analytics.db*") if p.is_file())
    for secret in (b"198.51.100.20", b"Wacker", b"1 Main", b"address=", b"b=c", b"/a?"):
        assert secret not in raw, secret


def test_stats_page_needs_the_key(tracked, monkeypatch):
    import base64
    c, analytics = tracked
    assert c.get("/stats").status_code == 404                           # off without STATS_KEY
    monkeypatch.setenv("STATS_KEY", "s3cret")
    r = c.get("/stats")
    assert r.status_code == 401 and "Basic" in r.headers["www-authenticate"]
    bad = base64.b64encode(b"stats:nope").decode()
    assert c.get("/stats", headers={"authorization": f"Basic {bad}"}).status_code == 401
    good = base64.b64encode(b"stats:s3cret").decode()
    r = c.get("/stats", headers={"authorization": f"Basic {good}"})
    assert r.status_code == 200 and "Boundary Atlas stats" in r.text and "noindex" in r.text
    assert c.get("/stats.json", headers={"authorization": f"Basic {good}"}).json()["days"] == 30


def test_rate_limited_mcp_is_counted(tracked, monkeypatch):
    c, analytics = tracked
    monkeypatch.setenv("MCP_PER_MINUTE", "1")
    h = {"accept": "application/json, text/event-stream"}
    c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=h)
    assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=h).status_code == 429
    assert analytics.summary()["rate_limited"] == {"mcp": 1}


# ---------- city council and county board districts ----------

def test_locate_point_finds_the_council_ward_and_county_district():
    res = server.locate_point(40.742, -74.19)
    by = {r["level"]: r for r in res["results"]}
    assert by["council_district"]["id"] == "us:council_district:3451000-1" and by["council_district"]["name"] == "Ward 1"
    assert by["county_district"]["id"] == "us:county_district:34013-3"
    assert "approximate" not in by["council_district"]
    assert server.locate_point(40.728, -74.19, levels=["council_district"])["results"][0]["name"] == "Ward 2"


def test_local_districts_are_never_snapped_and_say_when_not_on_file():
    """West Orange has no ward map on file: a point there gets no council district (the nearest one is not offered)
    and `not_on_file` says so; the county board district still applies."""
    res = server.locate_point(40.635, -74.115)
    levels = {r["level"] for r in res["results"]}
    assert "council_district" not in levels and "county_district" in levels
    assert res["not_on_file"] == ["council_district"]
    assert "council_district" not in res["not_found"] and "council_district" not in res["no_data"]
    # Just outside Newark's limits (east of -74.165) but inside the county: not snapped to a ward ~50 m away.
    res = server.locate_point(40.74, -74.1645)
    assert "council_district" not in {r["level"] for r in res["results"]}


def test_find_officials_lists_a_citys_council_and_a_countys_board():
    res = server.find_officials(id="us:place:3451000")
    names = [o["name"] for o in res["officials"]]
    assert names[:2] == ["Mayor Newark", "Council One"]
    res = server.find_officials(id="us:council_district:3451000-1")
    assert [o["name"] for o in res["officials"]] == ["Mayor Newark", "Council One"]     # the member, and the city's mayor
    res = server.find_officials(id="us:county:34013")
    assert "Commissioner Three" in [o["name"] for o in res["officials"]]
    res = server.find_officials(id="us:zcta:07102")
    council = next(o for o in res["officials"] if o["name"] == "Council One")
    assert council["share"] == 0.5 and council["office"] == "Council Member"
    assert "Seats change after each election" in council["note"]


def test_a_township_can_hold_council_districts(tmp_path, monkeypatch):
    """A town or township with no Census place of its own is the parent of its wards: a point in a ward gets it,
    and a point elsewhere in the township is `not_found` (the map is on file), not `not_on_file`."""
    import os
    import sqlite3
    from shapely.geometry import box
    from election_atlas import boundaries, db as adb
    path = tmp_path / "atlas.db"
    src, dst = sqlite3.connect(os.environ["ATLAS_DB"]), sqlite3.connect(path)
    src.backup(dst)
    src.close(), dst.close()
    conn = adb.connect(path)
    gid = "us:council_district:3401379800-1"
    conn.execute("INSERT INTO geographies (id, country, level, code, name, full_name, parent_id, region, population, "
                 "vintage, source_id, updated_at) SELECT ?, 'US', 'council_district', '3401379800-1', 'Ward 1', "
                 "'West Orange Ward 1', id, region, 9000, vintage, source_id, updated_at FROM geographies "
                 "WHERE id = 'us:county_subdivision:3401379800'", (gid,))
    src_id = conn.execute("SELECT source_id FROM geographies WHERE id = ?", (gid,)).fetchone()[0]
    boundaries.store(conn, [(gid, box(-74.13, 40.62, -74.115, 40.65))], src_id)   # the township's western half
    conn.commit()
    conn.close()
    monkeypatch.setattr(server, "_conn", adb.connect(path, readonly=True))
    res = server.locate_point(40.635, -74.12)
    assert {r["level"]: r["id"] for r in res["results"]}["council_district"] == gid
    assert "not_on_file" not in res
    res = server.locate_point(40.635, -74.105)   # the eastern half: in the township, in no ward
    assert "council_district" not in {r["level"] for r in res["results"]}
    assert "council_district" in res["not_found"] and "not_on_file" not in res


def test_council_districts_hang_off_their_city():
    kids = server.list_children("us:place:3451000", level="council_district")
    assert [r["name"] for r in kids["results"]] == ["Ward 1", "Ward 2"]
    rel = server.related_geographies("us:zcta:07102", level="council_district")
    assert [(r["name"], r["weight"]) for r in rel["results"]] == [("Ward 1", 0.5), ("Ward 2", 0.4)]
    inside = server.related_geographies("us:council_district:3451000-1")
    assert [r["id"] for r in inside["results"]] == ["us:zcta:07102"]
    fc = server.get_boundaries("us:place:3451000", children_level="council_district")
    assert fc["returned"] == 2


def test_district_codes_and_names_are_normalised():
    from election_atlas.ingest import local_districts as ld
    assert [ld.district_code(v) for v in ("District 3", "Ward 03", 3.0, "3.0", "CD 12", "4A", "Braddock", " 07 ")] == \
        ["3", "3", "3", "3", "12", "4a", "braddock", "7"]
    assert [ld.district_code(v) for v in ("1st Supervisorial District", "Ward C", "Council District 12", "Indianapolis 010",
                                          "Southwest District", "Commission District 2", "A")] == \
        ["1", "c", "12", "10", "southwest", "2", "a"]
    assert ld.district_name("03", "Ward") == "Ward 3" and ld.district_name("District 7", "District") == "District 7"
    assert ld.district_name("BRADDOCK", "District") == "Braddock District"
    assert ld.district_name("Delaware District", "District") == "Delaware District"
    assert ld.district_name("1ST SUPERVISORIAL DISTRICT", "Supervisorial District") == "Supervisorial District 1"
    assert ld.district_name("C", "District") == "District C" and ld.district_name("Ward A", "Ward") == "Ward A"
    assert ld.district_name("NE", "District") == "NE District" and ld.district_name("Palo Verde", "District") == "Palo Verde District"
    # I, II, III... are numbers where a government uses them that way; Houston's District I is a letter.
    assert ld.is_roman(["I", "II", "III", "IV"]) and not ld.is_roman(["A", "B", "I"]) and not ld.is_roman(["I"])
    assert ld.district_code("III", roman=True) == "3" and ld.district_name("iii", "Ward", roman=True) == "Ward III"
    assert ld.district_code("I") == "i" and ld.district_name("I", "District") == "District I"
    assert ld._join_body("City Council", "Council District 33") == "City Council District 33"
    assert ld._join_body("Board of Supervisors", "District 9") == "Board of Supervisors District 9"
    assert ld.clean_member("Council Member  Jane Q. Public ") == "Jane Q. Public"
    assert ld.clean_member("VACANT") is None and ld.clean_member("ALD. JOHN DOE") == "John Doe"


def test_local_district_loader_end_to_end(tmp_path, monkeypatch):
    """One registry entry -> district rows, shapes, members, ZIP links; a shared many-city layer is split by city
    and skips a city that has its own entry. Blocks and the layer are faked; the fixture atlas is copied."""
    import os
    import sqlite3
    import numpy as np
    from election_atlas import db as adb
    from election_atlas.ingest import geom, local_districts as ld
    path = tmp_path / "atlas.db"
    src, dst = sqlite3.connect(os.environ["ATLAS_DB"]), sqlite3.connect(path)
    src.backup(dst)
    src.close(), dst.close()
    conn = adb.connect(path)
    conn.execute("DELETE FROM geo_links WHERE to_id LIKE 'us:council_district:%'")
    conn.execute("DELETE FROM geographies WHERE level = 'council_district'")
    conn.execute("INSERT INTO geographies (id, country, level, code, name, full_name, parent_id, region, population, "
                 "source_id, updated_at, extra) VALUES ('us:place:3474000', 'US', 'place', '3474000', 'Trenton', "
                 "'Trenton city, New Jersey', 'us:state:34', 'NJ', 90000, 'test-source', '2026-01-01', "
                 "'{\"incorporated\": true}')")
    conn.commit()

    class FakeBlocks:   # four blocks of 100 people: two in each Newark ward, all in ZIP 07102
        ids = ["b1", "b2", "b3", "b4"]
        pop = np.array([100, 100, 100, 100])
        lat = np.array([40.745, 40.74, 40.73, 40.725])
        lon = np.array([-74.19, -74.18, -74.19, -74.18])
        zctas = {b: [("07102", 1.0)] for b in ids}
        precinct = {"b1": "us:precinct:34013A", "b2": "us:precinct:34013B", "b3": "us:precinct:34013A", "b4": "us:precinct:GONE"}
        precinct_pop = {"us:precinct:34013A": 200, "us:precinct:34013B": 100, "us:precinct:GONE": 100}
    monkeypatch.setattr(ld.Blocks, "of", classmethod(lambda cls, fips: FakeBlocks))
    wards = geom.Layer(
        [{"WARD": "Ward 01", "REP": "Ald. JANE ROE", "CITY": "NEWARK"}, {"WARD": "2", "REP": "Vacant", "CITY": "NEWARK"},
         {"WARD": "2", "REP": "", "CITY": "NEWARK"},                       # ward 2 in two pieces
         {"WARD": "1", "REP": "Pat Poe", "CITY": "TRENTON CITY"}, {"WARD": "9", "REP": "X", "CITY": "NOWHERE"}],
        np.array([shapely.box(-74.20, 40.735, -74.165, 40.75), shapely.box(-74.20, 40.72, -74.18, 40.735),
                  shapely.box(-74.18, 40.72, -74.165, 40.735), shapely.box(-74.80, 40.20, -74.70, 40.25),
                  shapely.box(-75.0, 40.0, -74.9, 40.1)], dtype=object))
    monkeypatch.setattr(ld, "_load", lambda s: wards if s.get("multi") else geom.Layer(wards.attrs[:3], wards.geoms[:3]))
    entry = {"jurisdiction": "Newark", "state": "NJ", "kind": "council_district", "available": True, "seats": 2,
             "format": "arcgis_rest_layer", "download_url": "https://example.test/FeatureServer/0", "district_field": "WARD",
             "member_field": "REP", "members_source": "layer", "district_label": "Ward", "body": "Municipal Council",
             "member_title": "Council Member", "council_url": "https://example.test/council", "publisher": "City of Newark",
             "parent_id": "us:place:3451000"}
    r = ld.ingest_one(conn, entry, {"07102": 400}, "2026-11-20")
    assert r["districts"] == 2 and r["stored"] == 2 and r["members"] == 1 and r["without_member"] == ["2"]
    rows = {x["id"]: dict(x) for x in conn.execute("SELECT * FROM geographies WHERE level = 'council_district'")}
    assert set(rows) == {"us:council_district:3451000-1", "us:council_district:3451000-2"}
    one = rows["us:council_district:3451000-1"]
    assert one["name"] == "Ward 1" and one["full_name"] == "Newark Municipal Council Ward 1, New Jersey"
    assert one["population"] == 200 and one["parent_id"] == "us:place:3451000"
    assert json.loads(one["extra"])["website"] == "https://example.test/council"
    off = conn.execute("SELECT name, office, note, source_id FROM officials WHERE geo_id = ?", (one["id"],)).fetchall()
    assert [(o["name"], o["office"]) for o in off] == [("Jane Roe", "Council Member")]
    assert "district map layer, read 2026-11-20" in off[0]["note"] and off[0]["source_id"] == "us-council-nj-newark"
    links = {x["to_id"]: x["weight"] for x in conn.execute(
        "SELECT to_id, weight FROM geo_links WHERE from_id = 'us:zcta:07102' AND to_id LIKE 'us:council_district:%'")}
    assert links == {"us:council_district:3451000-1": 0.5, "us:council_district:3451000-2": 0.5}
    # Precinct A is split between the wards, B is wholly in Ward 1; a precinct the atlas no longer has gets no link.
    plinks = {(x["from_id"][-1], x["to_id"][-1]): (x["relation"], x["weight"]) for x in conn.execute(
        "SELECT from_id, to_id, relation, weight FROM geo_links WHERE from_id LIKE 'us:precinct:%' "
        "AND to_id LIKE 'us:council_district:%'")}
    assert plinks == {("A", "1"): ("overlaps", 0.5), ("A", "2"): ("overlaps", 0.5), ("B", "1"): ("within", 1.0)}
    assert r["precinct_links"] == 3
    assert conn.execute("SELECT COUNT(*) FROM boundaries WHERE id LIKE 'us:council_district:3451000-%'").fetchone()[0] == 2

    # The shared layer: Newark has its own entry (skipped), Trenton is matched by name minus "City", Nowhere isn't a city.
    multi = {**entry, "jurisdiction": "NJ wards", "multi": True, "jurisdiction_field": "CITY"}
    multi.pop("parent_id")
    # A city with a single "ward" in the layer is an at-large body: left out unless the entry says otherwise.
    assert ld.expand_multi(conn, multi, {"us:place:3451000"})[0] == []
    multi["min_districts"] = 1
    parts, missed = ld.expand_multi(conn, multi, {"us:place:3451000"})
    assert [(e["jurisdiction"], e["parent_id"], len(lyr)) for e, lyr in parts] == [("Trenton", "us:place:3474000", 1)]
    assert missed == ["NOWHERE"]
    assert ld.usable(multi) and not ld.usable({**entry, "hold": "doubtful"}) and not ld.usable({**entry, "at_large_only": True})
    # A statewide file of county commissioner districts: counties matched by FIPS, else by name without "County".
    monkeypatch.setattr(ld, "_load", lambda s: geom.Layer(
        [{"CO": "ESSEX", "FIPS": "", "D": "1"}, {"CO": "elsewhere", "FIPS": "013", "D": "2"}, {"CO": "ATLANTIS", "FIPS": "999", "D": "1"}],
        np.array([wards.geoms[0], wards.geoms[1], wards.geoms[4]], dtype=object)))
    statewide = {**multi, "kind": "county_district", "jurisdiction_field": "CO", "county_fips_field": "FIPS", "district_field": "D"}
    parts, missed = ld.expand_multi(conn, statewide, set())
    assert sorted((e["jurisdiction"], e["parent_id"]) for e, _ in parts) == [("Essex", "us:county:34013"), ("Essex", "us:county:34013")]
    assert missed == ["ATLANTIS"]
    # At-large seats drawn as city-wide polygons on top of the wards: refused, with the reason.
    monkeypatch.setattr(ld, "_load", lambda s: geom.Layer(
        [{"WARD": "1"}, {"WARD": "2"}, {"WARD": "3"}],
        np.array([wards.geoms[0], shapely.box(-74.20, 40.72, -74.165, 40.735), shapely.box(-74.20, 40.72, -74.165, 40.75)], dtype=object)))
    with pytest.raises(RuntimeError, match="districts overlap"):
        ld.ingest_one(conn, entry, {"07102": 400}, "2026-11-20")
    conn.close()


def test_local_district_patch_round_trip(tmp_path):
    """export() takes the local layer out of one atlas; apply() replaces another atlas's local layer with it, and a
    patch that doesn't fit changes nothing."""
    import os
    import sqlite3
    from election_atlas import db as adb
    from election_atlas.ingest import patch
    full, bare = tmp_path / "full" / "atlas.db", tmp_path / "bare" / "atlas.db"
    for path in (full, bare):
        path.parent.mkdir()
        src, dst = sqlite3.connect(os.environ["ATLAS_DB"]), sqlite3.connect(path)
        src.backup(dst)
        src.close(), dst.close()
    a = adb.connect(full)   # give the local rows patch-shaped sources, as the ingester does
    a.execute("INSERT INTO sources (id, name, publisher, url, license, vintage, refresh_interval_days) "
              "VALUES ('us-council-nj-newark', 'Newark wards', 'City of Newark', 'https://example.test', 'none stated', '2022', 180)")
    a.execute("UPDATE geographies SET source_id = 'us-council-nj-newark' WHERE level = 'council_district'")
    a.execute("UPDATE officials SET source_id = 'us-council-nj-newark' WHERE geo_id LIKE 'us:council_district:%'")
    a.commit()
    counts = patch.export(a, tmp_path / "bare" / patch.NAME)
    a.close()
    assert counts["geographies"] == 3 and counts["boundaries"] == 3 and counts["officials"] == 2 and counts["geo_links"] == 3

    b = adb.connect(bare)   # the hosted atlas: an older local layer, with a district the new one no longer has
    b.execute("INSERT INTO geographies (id, country, level, code, name, parent_id, region, source_id, updated_at) "
              "VALUES ('us:council_district:3451000-9', 'US', 'council_district', '3451000-9', 'Ward 9', 'us:place:3451000', "
              "'NJ', 'test-source', '2026-01-01')")
    b.execute("UPDATE officials SET name = 'Old Member' WHERE geo_id = 'us:council_district:3451000-1'")
    b.commit()
    b.close()
    assert patch.apply_pending(bare) == counts
    assert not (tmp_path / "bare" / patch.NAME).exists() and (tmp_path / "bare" / "atlas.patch.applied.db").exists()
    b = adb.connect(bare)
    assert [r[0] for r in b.execute("SELECT name FROM geographies WHERE level = 'council_district' ORDER BY code")] == ["Ward 1", "Ward 2"]
    assert b.execute("SELECT name, source_id FROM officials WHERE geo_id = 'us:council_district:3451000-1'").fetchone()[:] == (
        "Council One", "us-council-nj-newark")
    assert b.execute("SELECT COUNT(*) FROM geo_links WHERE to_id LIKE 'us:council_district:%'").fetchone()[0] == 2
    assert b.execute("SELECT COUNT(*) FROM boundaries WHERE id LIKE 'us:county_district:%'").fetchone()[0] == 1
    assert b.execute("SELECT COUNT(*) FROM geographies_fts WHERE geographies_fts MATCH 'ward'").fetchone()[0] >= 2
    assert b.execute("SELECT COUNT(*) FROM geographies WHERE level = 'precinct'").fetchone()[0] == 2    # the rest untouched
    b.close()
    assert patch.apply_pending(bare) is None                         # nothing pending now

    # A patch for cities this atlas doesn't have: refused whole, set aside, atlas unchanged.
    bad = sqlite3.connect(tmp_path / "bare" / patch.NAME)
    src = sqlite3.connect(tmp_path / "bare" / "atlas.patch.applied.db")
    src.backup(bad)
    src.close()
    bad.execute("UPDATE geographies SET parent_id = 'us:place:9999999' WHERE id = 'us:council_district:3451000-2'")
    bad.commit(), bad.close()
    assert patch.apply_pending(bare) is None and (tmp_path / "bare" / "atlas.patch.failed.db").exists()
    b = adb.connect(bare)
    assert b.execute("SELECT COUNT(*) FROM geographies WHERE level = 'council_district'").fetchone()[0] == 2
    b.close()


def test_local_districts_coverage_page(client):
    t = client.get("/local-districts").text
    assert "council districts and wards for 1 city or town and county board districts for 1 county" in t
    assert '<a href="/city/nj/newark">Newark</a>: 2 Municipal Council districts, 1 of 2 members named' in t
    assert '<a href="/county/nj/essex">Essex County</a>: 1 Board of County Commissioners districts, members named' in t
    assert "/local-districts" in client.get("/sitemap-pages.xml").text and "/local-districts" in client.get("/llms.txt").text
    assert 'href="/local-districts"' in client.get("/").text


def test_local_layer_splits_a_combined_name_column(monkeypatch):
    """A county layer that names rows 'Lenexa Ward 3' is split into a city and a district on load."""
    import numpy as np
    from election_atlas.ingest import geom, local_districts as ld
    rows = [{"NAME": "Lenexa Ward 3"}, {"NAME": "Prairie Village Ward 12"}, {"NAME": "Unincorporated"}]
    monkeypatch.setattr(geom, "load", lambda s: geom.Layer([dict(r) for r in rows],
                                                           np.array([shapely.box(0, 0, 1, 1)] * 3, dtype=object)))
    layer = ld._load({"format": "arcgis_rest_layer",
                      "derive": {"field": "NAME", "pattern": r"^(?P<jurisdiction>.+?) Ward (?P<district>\d+)$"}})
    assert [(a["_jurisdiction"], a["_district"]) for a in layer.attrs] == [
        ("Lenexa", "3"), ("Prairie Village", "12"), (None, None)]
    # A pattern with only a district part (Indiana's 'Co Council Dist 4') leaves the jurisdiction to another column.
    layer = ld._load({"format": "arcgis_rest_layer", "derive": {"field": "NAME", "pattern": r"(?P<district>\d+)\s*$"}})
    assert [a["_district"] for a in layer.attrs] == ["3", "12", None]


def test_local_district_full_names_do_not_double_the_county():
    from election_atlas.ingest import local_districts as ld
    assert ld._full_name("Richland County", "County Council", "District 4") == "Richland County Council District 4"
    assert ld._full_name("King County", "Metropolitan King County Council", "District 1") == "Metropolitan King County Council District 1"
    assert ld._full_name("Oklahoma City", "City Council", "Ward 2") == "Oklahoma City City Council Ward 2"
    assert ld._full_name("Los Angeles County", "Board of Supervisors", "District 4") == "Los Angeles County Board of Supervisors District 4"


def test_local_district_codes_read_number_words():
    from election_atlas.ingest import local_districts as ld
    assert ld.district_code("DISTRICT FOUR") == "4" and ld.district_name("DISTRICT FOUR", "District") == "District 4"
    assert ld.district_code("First Ward") == "1" and ld.district_name("Seventh Ward", "Ward") == "Ward 7"
    assert ld.district_code("Stone") == "stone" and ld.district_name("Jack Jouett", "District") == "Jack Jouett District"


# ---------- the data offer page and its form ----------

def test_data_offer_page_and_form(tracked, monkeypatch):
    c, analytics = tracked
    from election_atlas import offer
    monkeypatch.setattr(offer, "LIMITER", None)
    monkeypatch.setenv("ENQUIRIES_PER_MINUTE", "50")
    monkeypatch.setenv("ENQUIRIES_PER_DAY", "50")
    r = c.get("/local-officials-data", headers=BROWSER)
    t = r.text
    assert r.status_code == 200 and "City council and county board data for your product" in t
    assert '>1</dt><dd class="small text-body-secondary mb-0">cities and towns</dd>' in t
    assert '>3</dt><dd class="small text-body-secondary mb-0">districts</dd>' in t
    assert '>2</dt><dd class="small text-body-secondary mb-0">districts with the member named</dd>' in t      # live counts from the fixture atlas
    assert 'id=enq' in t and "/api/enquiry" in t and "mailto:" not in t
    assert "A sample:" not in t                                              # Newark names only 1 of its 2 members
    assert "/local-officials-data" in c.get("/sitemap-pages.xml").text and "/local-officials-data" in c.get("/llms.txt").text
    assert 'href="/local-officials-data"' in c.get("/").text and 'href="/local-officials-data"' in c.get("/local-districts").text
    assert "data-for-products page" in c.get("/privacy").text

    good = {"name": " Ada  Lovelace ", "email": "ada@example.org", "org": "Civic Co", "need": "bulk",
            "message": "A contact-your-council tool.\nNeed 200 cities.", "website": ""}
    assert c.post("/api/enquiry", json={**good, "email": "nope"}).status_code == 400
    assert c.post("/api/enquiry", json={**good, "message": " "}).json()["error"].startswith("Say what")
    assert c.post("/api/enquiry", json={**good, "message": "x" * 4001}).status_code == 400
    assert c.post("/api/enquiry", content=b"not json").status_code == 400
    assert c.post("/api/enquiry", json={**good, "website": "http://spam.example"}).json() == {"ok": True}   # dropped
    assert offer.recent() == []
    assert c.post("/api/enquiry", json={**good, "need": "<script>"}).json() == {"ok": True}
    assert c.post("/api/enquiry", json=good).json() == {"ok": True}
    got = offer.recent()
    assert [g["need"] for g in got] == ["bulk", ""] and got[0]["name"] == "Ada Lovelace" and got[0]["org"] == "Civic Co"
    assert got[0]["message"] == "A contact-your-council tool.\nNeed 200 cities." and set(got[0]) == {"at", "name", "email", "org", "need", "message"}

    s = analytics.summary()
    assert s["pages"]["data-offer"] == 1 and s["api"]["api_enquiry"] == 7
    monkeypatch.setenv("STATS_KEY", "k")
    import base64
    auth = {"authorization": "Basic " + base64.b64encode(b"stats:k").decode()}
    assert c.get("/stats.json").status_code == 401
    assert c.get("/stats.json", headers=auth).json()["enquiries"][0]["email"] == "ada@example.org"
    page = c.get("/stats", headers=auth).text
    assert "Messages from the data page" in page and "mailto:ada@example.org" in page and "&lt;script&gt;" not in page


def test_feedback_popup_is_on_every_page_and_stores_what_is_sent(tracked, monkeypatch):
    c, analytics = tracked
    from election_atlas import feedback
    monkeypatch.setattr(feedback, "LIMITER", None)
    monkeypatch.setenv("FEEDBACK_PER_MINUTE", "50")
    monkeypatch.setenv("FEEDBACK_PER_DAY", "50")
    for path in ("/", "/lookup", "/zip/07102", "/privacy", "/local-officials-data"):
        t = c.get(path, headers=BROWSER).text
        assert t.count("id=fb-dialog") == 1 and "data-fb-open>Feedback</button>" in t and "/api/feedback" in t, path
        assert ".fb .form-control" not in t, path                             # Bootstrap styles the controls here
    t = c.get("/demo", headers=BROWSER).text                                 # the map opens the box from its top bar
    assert t.count("id=fb-dialog") == 1 and 'id="fbTop"' in t and "fb-btn btn" not in t and ".fb .form-control" not in t
    assert "__FEEDBACK__" not in t and "new Event('ba:lookup')" in t
    assert "new Event('ba:lookup')" in c.get("/lookup").text
    assert "feedback box" in c.get("/privacy").text

    good = {"message": " The ward map for my town is missing.\nCan you add it? ", "email": " ada@example.org ",
            "page": "/zip/07102", "helpful": "no", "website": ""}
    assert c.post("/api/feedback", json={**good, "email": "nope"}, headers=BROWSER).status_code == 400
    assert c.post("/api/feedback", json={"message": " "}, headers=BROWSER).json()["error"].startswith("Write a message")
    assert c.post("/api/feedback", json={**good, "message": "x" * 4001}, headers=BROWSER).status_code == 400
    assert c.post("/api/feedback", content=b"not json", headers=BROWSER).status_code == 400
    assert c.post("/api/feedback", json={**good, "website": "http://spam.example"}, headers=BROWSER).json() == {"ok": True}
    assert c.post("/api/feedback", json=good, headers={"user-agent": "Googlebot/2.1"}).json() == {"ok": True}   # dropped
    assert feedback.recent() == []
    assert c.post("/api/feedback", json=good, headers=BROWSER).json() == {"ok": True}
    assert c.post("/api/feedback", json={"message": "Thanks", "page": "https://evil.example/<script>", "helpful": "maybe"},
                  headers=BROWSER).json() == {"ok": True}
    got = feedback.recent()
    assert got[1] == {"at": got[1]["at"], "page": "/zip/07102", "helpful": "no", "email": "ada@example.org",
                      "message": "The ward map for my town is missing.\nCan you add it?"}
    assert got[0]["page"] == "" and got[0]["helpful"] == "" and got[0]["email"] == ""

    # a Yes or No on its own is counted once per visitor per day and stores nothing
    for answer in ("yes", "yes", "no"):
        assert c.post("/api/feedback", json={"helpful": answer, "page": "/demo"}, headers=BROWSER).json() == {"ok": True}
    assert c.post("/api/feedback", json={"helpful": "no"}, headers={**BROWSER, "user-agent": "Mozilla/5.0 other"}).json() == {"ok": True}
    assert len(feedback.recent()) == 2
    s = analytics.summary()
    assert s["feedback"] == {"message": 2, "yes": 1, "no": 1} and "api_feedback" not in s.get("api", {})
    day = s["daily"][-1]
    assert (day["feedback_message"], day["feedback_yes"], day["feedback_no"]) == (2, 1, 1)
    monkeypatch.setenv("STATS_KEY", "k")
    import base64
    auth = {"authorization": "Basic " + base64.b64encode(b"stats:k").decode()}
    assert c.get("/stats.json", headers=auth).json()["feedback_messages"][1]["email"] == "ada@example.org"
    page = c.get("/stats", headers=auth).text
    assert "Feedback from the pop-up" in page and "mailto:ada@example.org" in page and "id=fb-dialog" not in page
    assert c.post("/api/feedback", json={"message": "Not an agent", "page": "mcp"}, headers=BROWSER).json() == {"ok": True}
    assert feedback.recent()[0]["page"] == ""                               # a form cannot claim to be an agent


def test_send_feedback_tool_stores_a_note_from_an_agent(tracked, monkeypatch):
    c, analytics = tracked
    import asyncio
    from election_atlas import feedback
    monkeypatch.setattr(feedback, "LIMITER", None)
    monkeypatch.setenv("FEEDBACK_PER_MINUTE", "50")
    monkeypatch.setenv("FEEDBACK_PER_DAY", "3")
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    a = tools["send_feedback"].annotations.model_dump(by_alias=True)
    assert a["readOnlyHint"] is False and a["destructiveHint"] is False and tools["send_feedback"].title == "Send feedback"
    said = " ".join(tools["send_feedback"].description.split())
    assert "when the user asks to pass something on" in said and "could not give" not in said   # never on its own
    assert "send_feedback" in c.get("/llms.txt").text and "send_feedback" in c.get("/llms-full.txt").text
    assert "send_feedback" in c.get("/").text and "send_feedback tool" in c.get("/privacy").text

    assert server.send_feedback("  ") == {"sent": False, "error": "Write a message first."}
    assert server.send_feedback("x" * 4001)["sent"] is False
    assert "email" in server.send_feedback("Hello", reply_to="nope")["error"]
    assert feedback.recent() == []
    assert server.send_feedback(" No school board districts for Ohio. ", found_what_was_needed=False)["sent"] is True
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "send_feedback", "arguments": {"message": "Ward 3 of Newark has the wrong member.",
                                                              "reply_to": "ada@example.org"}}}
    r = c.post("/mcp", json=call, headers={"accept": "application/json, text/event-stream", "user-agent": "claude-code/2.0"})
    assert r.status_code == 200 and json.loads(r.json()["result"]["content"][0]["text"])["sent"] is True
    got = feedback.recent()
    assert [(g["page"], g["helpful"], g["email"]) for g in got] == [("mcp", "", "ada@example.org"), ("mcp", "no", "")]
    assert got[1]["message"] == "No school board districts for Ohio."
    assert server.send_feedback("Two")["sent"] is True and server.send_feedback("Three")["sent"] is True
    r = server.send_feedback("Four")                                         # the fourth from one caller today
    assert r["sent"] is False and "per day" in r["error"] and len(feedback.recent()) == 4
    s = analytics.summary()
    assert s["feedback"] == {"agent_message": 4} and s["tools"]["send_feedback"] == 1
    assert s["daily"][-1]["feedback_agent_message"] == 4


def test_feedback_is_limited_per_sender_and_per_day(tracked, monkeypatch):
    c, _ = tracked
    from election_atlas import feedback
    monkeypatch.setattr(feedback, "LIMITER", None)
    monkeypatch.setenv("FEEDBACK_PER_MINUTE", "50")
    monkeypatch.setenv("FEEDBACK_PER_DAY", "3")
    monkeypatch.setattr(feedback, "MAX_PER_DAY_ALL", 1)
    assert c.post("/api/feedback", json={"message": "One"}, headers=BROWSER).status_code == 200
    r = c.post("/api/feedback", json={"message": "Two"}, headers=BROWSER)      # the cap across everyone
    assert r.status_code == 429 and "tomorrow" in r.json()["error"] and len(feedback.recent()) == 1
    monkeypatch.setattr(feedback, "MAX_PER_DAY_ALL", 300)
    assert c.post("/api/feedback", json={"message": "Three"}, headers=BROWSER).status_code == 200
    r = c.post("/api/feedback", json={"message": "Four"}, headers=BROWSER)     # the fourth from one address today
    assert r.status_code == 429 and "per day" in r.json()["error"] and len(feedback.recent()) == 2


def test_data_offer_form_is_limited_per_sender_and_per_day(tracked, monkeypatch):
    c, _ = tracked
    from election_atlas import offer
    monkeypatch.setattr(offer, "LIMITER", None)
    monkeypatch.setenv("ENQUIRIES_PER_MINUTE", "50")
    monkeypatch.setenv("ENQUIRIES_PER_DAY", "5")
    good = {"name": "A", "email": "a@example.org", "message": "Hello"}
    monkeypatch.setattr(offer, "MAX_PER_DAY_ALL", 1)
    assert c.post("/api/enquiry", json=good).status_code == 200
    r = c.post("/api/enquiry", json=good)                                   # the cap across everyone
    assert r.status_code == 429 and "tomorrow" in r.json()["error"] and len(offer.recent()) == 1
    monkeypatch.setattr(offer, "MAX_PER_DAY_ALL", 300)
    for _ in range(3):
        c.post("/api/enquiry", json=good)
    r = c.post("/api/enquiry", json=good)                                   # the sixth from one address today
    assert r.status_code == 429 and "per day" in r.json()["error"] and len(offer.recent()) == 4


def test_mcp_events_go_to_google_analytics_only_when_configured(tracked, monkeypatch):
    from election_atlas import ga
    c, analytics = tracked
    posts = []
    monkeypatch.setattr(ga, "post", lambda url, payload: posts.append((url, payload)))
    monkeypatch.setattr(ga, "SENDER", ga.Sender())
    monkeypatch.setattr(ga, "SEND_EVERY", 3600)            # the test flushes by hand
    h = {"accept": "application/json, text/event-stream", "user-agent": "claude-code/2.0"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "2.0"}}}
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "locate_point", "arguments": {"lat": 40.735, "lon": -74.19}}}

    c.post("/mcp", json=init, headers=h)                    # not configured: nothing is queued or sent
    ga.SENDER.flush()
    assert posts == [] and analytics.summary()["google_analytics"]["on"] is False
    assert "no third-party analytics" in c.get("/privacy").text and "Google Analytics" not in c.get("/privacy").text

    monkeypatch.setenv("GA_MEASUREMENT_ID", "G-TEST123")
    monkeypatch.setenv("GA_API_SECRET", "shh")
    c.post("/mcp", json=init, headers=h)
    c.post("/mcp", json=call, headers=h)
    c.post("/mcp", json={**call, "params": {"name": "bad<name>\n" + "x" * 300}}, headers=h)
    c.get("/zip/07102", headers=BROWSER)                    # page views are not sent
    ga.SENDER.flush()
    assert len(posts) == 1                                  # one caller, one request
    url, body = posts[0]
    assert url == "https://www.google-analytics.com/mp/collect?measurement_id=G-TEST123&api_secret=shh"
    assert re.fullmatch(r"\d+\.\d+", body["client_id"])
    names = [(e["name"], e["params"].get("tool_name"), e["params"]["mcp_client"]) for e in body["events"]]
    assert names[:2] == [("mcp_connect", None, "claude-code"), ("mcp_tool_call", "locate_point", "claude-code")]
    assert names[2][1].startswith("badnamexxx") and len(names[2][1]) == 100
    assert all(e["params"]["session_id"].isdigit() and e["params"]["engagement_time_msec"] == 1 for e in body["events"])
    sent = json.dumps(posts)
    for private in ("198.51.100.20", "40.735", "-74.19", "claude-code/2.0", "arguments"):
        assert private not in sent, private
    s = analytics.summary()["google_analytics"]
    assert s == {"on": True, "sent": 3, "failed": 0, "dropped": 0, "last_error": ""}
    page = c.get("/privacy").text
    assert "Google Analytics for the MCP server: each connection and tool call" in page
    assert "no third-party analytics" not in page and "It sets no cookies." in page

    def boom(url, payload):
        raise OSError("down")
    monkeypatch.setattr(ga, "post", boom)                   # Google being down never reaches the caller
    assert c.post("/mcp", json=call, headers=h).status_code == 200
    ga.SENDER.flush()
    s = analytics.summary()["google_analytics"]
    assert s["failed"] == 1 and s["last_error"] == "OSError"


def test_google_tag_is_on_pages_only_when_configured_and_keeps_lookups_out(client, monkeypatch):
    from election_atlas import pages

    def forget():                       # whole pages are kept in memory; the setting is read when one is built
        for f in vars(pages).values():
            if hasattr(f, "cache_clear"):
                f.cache_clear()
    paths = ("/", "/lookup", "/zip/07102", "/demo", "/privacy", "/local-officials-data")
    monkeypatch.delenv("GOOGLE_TAG_ID", raising=False)
    forget()
    for path in paths:
        assert "googletagmanager" not in client.get(path).text, path
    assert "It sets no cookies." in client.get("/privacy").text
    monkeypatch.setenv("GOOGLE_TAG_ID", "GTM-\"><script>")           # a malformed id is ignored, not printed
    assert "googletagmanager" not in client.get("/").text
    monkeypatch.setenv("GOOGLE_TAG_ID", "GTM-TEST123")
    forget()
    for path in paths:
        page = client.get(path).text
        assert page.count('src="https://www.googletagmanager.com/gtm.js?id=GTM-TEST123"') == 1, path
        assert page.index("googletagmanager") < page.index("</head>"), path
    # the map page moves a looked-up point out of its address before Google's tag loads, and stops writing it back
    page = client.get("/demo").text
    hide = "window.__q=location.search;if(/[?&](lat|lon|address)=/i.test(window.__q))history.replaceState(null,'',location.pathname);"
    assert hide in page and page.index(hide) < page.index("googletagmanager")
    assert "new URLSearchParams(window.__q ?? location.search)" in page and "const tagOn = window.__q !== undefined;" in page
    # the fragment is taken out of the address before the tag loads, and only when the tag is on
    keep = "window.__h=location.hash;if(/[#&](lat|lon)=/i.test(window.__h))history.replaceState(null,'',location.pathname+location.search);"
    assert keep in page and page.index(keep) < page.index(hide) < page.index("googletagmanager")
    assert "if (tagOn && !zipLookup) { if (location.search || location.hash) history.replaceState(null, '', location.pathname); return; }" in page and "pointHash(data)" in page
    assert "window.__q=" not in client.get("/zip/07102").text
    monkeypatch.delenv("GOOGLE_TAG_ID")
    forget()
    assert "window.__h=" not in client.get("/demo").text and "window.__q=" not in client.get("/demo").text
    monkeypatch.setenv("GOOGLE_TAG_ID", "GTM-TEST123")
    forget()
    # a finished lookup is reported to Google by kind only (the call does nothing when the tag is off)
    for path in ("/demo", "/lookup", "/"):
        assert "window.gtag?.('event', 'lookup_done', {lookup_type: " in client.get(path).text, path
    assert "googletagmanager" not in client.get("/welcome", follow_redirects=False).text   # a key is shown on that page
    page = client.get("/privacy").text
    assert "Its pages use Google Analytics, which sets cookies." in page and "Google sees your IP address" in page
    assert "It sets no cookies." not in page and "no third-party analytics" not in page and "No cookies" not in page
    monkeypatch.delenv("GOOGLE_TAG_ID")
    forget()                            # leave no tagged pages behind for other tests


def test_support_link_clicks_are_counted_for_people_only(tracked, monkeypatch):
    c, analytics = tracked
    monkeypatch.setenv("DONATE_URL", "https://donate.stripe.com/test_123")
    home = c.get("/", headers=BROWSER).text
    assert ('href="https://donate.stripe.com/test_123" target=_blank rel=noopener '
            "onclick=\"navigator.sendBeacon&amp;&amp;navigator.sendBeacon('/api/support-click')\">Support it</a>") in home
    assert "navigator.sendBeacon?.('/api/support-click')" in c.get("/demo", headers=BROWSER).text
    analytics.COLLECTOR.once.clear()
    assert c.post("/api/support-click", headers=BROWSER).status_code == 204
    assert c.post("/api/support-click", headers=BROWSER).status_code == 204          # the same visitor again: not counted
    c.post("/api/support-click", headers={**BROWSER, "user-agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/140"})
    c.post("/api/support-click", headers={"user-agent": "python-requests/2.32"})      # a script, not a click
    c.get("/api/support-click", headers=BROWSER)                                        # a crawler following the path
    s = analytics.summary()
    assert s["support"] == {"click": 2} and s["daily"][-1]["support_clicks"] == 2
    assert s["pages"] == {"home": 1, "demo": 1}                                         # clicks are not page views


# ---------- Washington DC council wards (filed as state senate districts) ----------

def test_dc_ward_helpers():
    assert pages.is_dc_ward("us:state_senate_district:11002")
    assert not pages.is_dc_ward("us:state_senate_district:17001")
    assert not pages.is_dc_ward("us:council_district:1150000-2")
    assert pages.ward_no("us:state_senate_district:11002") == 2
    assert pages.ward_no("us:council_district:1150000-8") == 8
    assert pages.ward_no("us:state_senate_district:17001") is None
    assert pages.level_name("state_senate_district", "DC") == "Council ward"
    assert pages.level_name("state_senate_district", "DC", plural=True) == "Council wards"
    assert pages.level_name("state_senate_district", "us:state_senate_district:11005") == "Council ward"
    assert pages.level_name("state_senate_district", "IL") == "State senate district"
    assert pages.level_name("county", "DC") == "County"
    assert pages.office_title("State Senator", "us:state_senate_district:11002") == "Councilmember"
    assert pages.office_title("State Senator", "us:state_senate_district:17001") == "State Senator"
    assert pages.office_title("State Representative", "us:state_senate_district:11002") == "State Representative"


def test_dc_ward_member_is_listed_once_keeping_party_and_phone():
    council = {"geo_id": "us:council_district:1150000-2", "office": "Councilmember", "name": "Brooke Pinto"}
    senate = {"geo_id": "us:state_senate_district:11002", "office": "State Senator", "name": "Brooke Pinto",
              "party": "Democratic", "phone": "202-724-8058"}
    other = {"geo_id": "us:council_district:1150000-3", "office": "Councilmember", "name": "Matthew Frumin"}
    illinois = {"geo_id": "us:state_senate_district:17001", "office": "State Senator", "name": "A. Senator"}
    for order in ([council, senate], [senate, council]):
        out = pages.dedupe_dc_wards(order + [other, illinois])
        assert [o["name"] for o in out if pages.ward_no(o["geo_id"]) == 2] == ["Brooke Pinto"]
        assert senate in out and council not in out
        assert other in out and illinois in out
    both_bare = pages.dedupe_dc_wards([{"geo_id": "us:state_senate_district:11004", "name": "x"},
                                       {"geo_id": "us:council_district:1150000-4", "name": "x"}])
    assert [o["geo_id"] for o in both_bare] == ["us:council_district:1150000-4"]


def test_unknown_path_page_has_the_main_links():
    r = pages.not_found_html()
    assert r.status_code == 404
    body = r.body.decode()
    for href in ('href="/"', 'href="/lookup"', 'href="/demo?zip=60611"', 'href="/guides"'):
        assert href in body


def test_navbar_collapses_on_phones():
    nav = pages.navbar([("Look up an address", "/lookup", True), ("Guides", "/guides", False)])
    assert "navbar-expand-md" in nav and "navbar-toggler" in nav and "id=site-menu" in nav and "onclick=" in nav
    assert "<noscript>" in nav
    assert nav.count('href="/lookup"') == 2 and nav.count('href="/guides"') == 1


# ---------- Washington DC: wards once, as council districts ----------

def test_dc_wards_are_dropped_from_state_senate_when_council_districts_are_present():
    ward = {"id": "us:state_senate_district:11002", "name": "Ward 2"}
    md = {"id": "us:state_senate_district:24020", "name": "District 20"}
    by_level = {"council_district": [{"id": "us:council_district:1150000-2"}]}
    assert demo._without_dc_state_rows("state_senate_district", [ward, md], "DC", by_level) == [md]
    assert demo._without_dc_state_rows("state_senate_district", [ward], "DC", by_level) == []
    assert demo._without_dc_state_rows("state_senate_district", [ward], "DC", {}) == [ward]   # no council map: keep it
    assert demo._without_dc_state_rows("county", [ward], "DC", by_level) == [ward]


def test_demo_page_hides_levels_the_answer_leaves_out(client):
    t = client.get("/demo").text
    assert "!(l.key in data.summary)" in t and "!(l.key in s)" in t       # DC: no state senate or state house rows
    assert "DC_WARD" in t                                                  # nor in a precinct's pop-up


# ---------- a point in Canada ----------

def test_lookup_canada_draws_the_riding_and_its_polling_division(monkeypatch):
    """The fixture atlas has no Canada, so the data calls are stubbed; this runs lookup_canada's own logic."""
    from election_atlas import lookup
    square = lambda x0, y0, x1, y1: {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}
    shapes = {"ca:federal_electoral_district:35079": square(-75.8, 45.3, -75.6, 45.5),
              "ca:polling_division:35079-2-0": square(-75.71, 45.41, -75.69, 45.43)}
    def fake(S, calls, gid, detail, **kw):
        calls.items.append({"tool": "get_boundaries", "args": {"id": gid}, "ms": 1, "result": {}})
        return {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": shapes[gid]}]}
    monkeypatch.setattr(demo, "get_boundaries", fake)
    monkeypatch.setattr(lookup, "describe", lambda lat, lon: {"items": [{"label": "Federal riding", "name": "Ottawa Centre"}]})
    rows = [{"level": "province", "id": "ca:province:35", "name": "Ontario"},
            {"level": "census_subdivision", "id": "ca:census_subdivision:3506008", "name": "Ottawa"},
            {"level": "federal_electoral_district", "id": "ca:federal_electoral_district:35079", "name": "Ottawa Centre"},
            {"level": "polling_division", "id": "ca:polling_division:35079-2-0", "name": "Polling division 2-0"}]
    out = demo.lookup_canada(None, rows, 45.42, -75.70, "medium", demo.Calls())
    assert "zcta" not in out and out["country"] == "CA"
    assert out["title"] == "Ottawa Centre" and out["where"] == "Ottawa · Ontario"
    assert list(out["layers"]) == ["federal_electoral_district", "polling_division"]
    riding = out["layers"]["federal_electoral_district"]["features"][0]
    assert riding["properties"]["name"] == "Ottawa Centre" and riding["properties"]["bbox"] == [-75.8, 45.3, -75.6, 45.5]
    assert out["bbox"] == riding["properties"]["bbox"]
    assert [c["tool"] for c in out["calls"]] == ["get_boundaries", "get_boundaries"]
    assert out["point"]["cards"] == [{"label": "Federal riding", "name": "Ottawa Centre"}]
    # no riding on file: the answer still carries the point and a small box around it
    out = demo.lookup_canada(None, rows[:2], 45.42, -75.70, "medium", demo.Calls())
    assert out["layers"] == {} and out["title"] == "Ottawa" and out["bbox"][0] < -75.70 < out["bbox"][2]


def test_a_point_outside_both_countries_has_a_clear_error(client):
    r = client.get("/demo/api/lookup", params={"lat": "45", "lon": "-30"})
    assert r.status_code == 400 and "US and Canada" in r.json()["error"]
    assert client.get("/demo/api/lookup", params={"lat": "46.1", "lon": "-60"}).status_code in (200, 404)   # Nova Scotia is in range


def test_demo_page_copy_says_a_click_in_canada_works(client):
    t = client.get("/demo").text
    assert "US ZIP codes and addresses" in t and "a click in Canada works too" in t
    assert "renderCanada" in t and "federal_electoral_district" in t


def test_city_limits_can_colour_the_map(client):
    t = client.get("/demo").text
    assert "legend: 'City limits'" in t and "key: 'place'" in t
    assert "AREA_LEVELS" not in t   # the page reads the levels from LEVELS, the server from AREA_LEVELS
    assert "place" in demo.AREA_LEVELS


def test_top_bar_support_and_feedback_sit_in_the_bars_link_list(client, monkeypatch):
    monkeypatch.setenv("DONATE_URL", "https://donate.stripe.com/test_123")
    t = client.get("/demo").text
    tail = t[t.index('id="donateTop"'):t.index("</nav>")]
    assert tail.count("</div>") == 3 and 'id="fbTop"' in tail and "data-fb-open" in tail   # inside the nav-list div
    assert 'class="nav-link text-nowrap" id="donateTop"' in t
    monkeypatch.delenv("DONATE_URL")
    t = client.get("/demo").text
    assert 'id="donateTop"' not in t and 'id="fbTop"' in t                                  # no link set: no Support item
    assert ".form-check-input:not(:checked)" in t                                           # darker unselected radios


# ---------- a link that opens the map on one district ----------

def _drawn(d, level):
    return {f["id"] for f in d["layers"][level]["features"]}, {f["id"] for f in d["layers"][level + "_whole"]["features"]}


@pytest.mark.parametrize("gid,level,bbox", [
    ("us:council_district:3451000-2", "council_district", [-74.2, 40.72, -74.165, 40.735]),
    ("us:county_district:34013-3", "county_district", [-74.4, 40.6, -74.1, 40.9]),
    ("us:congressional_district:3408", "congressional_district", [-74.17, 40.6, -74.0, 40.9]),
    ("us:state_senate_district:34029", "state_senate_district", [-74.3, 40.65, -74.1, 40.8]),
    ("us:state_house_district:34029", "state_house_district", [-74.3, 40.65, -74.1, 40.8]),
    ("us:county:34013", "county", [-74.4, 40.6, -74.1, 40.9]),
    ("us:place:3451000", "place", [-74.2, 40.72, -74.165, 40.75]),
])
def test_district_link_opens_the_map_on_that_district(client, gid, level, bbox):
    r = client.get("/demo/api/lookup", params={"district": gid})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["focus"]["id"] == gid and d["focus"]["level"] == level and d["focus"]["bbox"] == bbox
    assert d["focus"]["name"]
    assert "point" not in d                                   # no pin, no "At this spot" claim
    assert d["zcta"]["code"] == "07102" and d["layers"]["precinct"]["features"]
    assert gid in _drawn(d, level)[0] and gid in _drawn(d, level)[1]
    assert d["calls"][0]["tool"] == "locate_point"            # how the spot inside the district was found
    assert gid in {x["id"] for x in d["summary"][level]}


def test_district_link_draws_a_district_the_zip_answer_would_cut(client, monkeypatch):
    """NJ-08 holds 10% of the ZIP: with the limits raised past it, it is dropped from the ZIP's own answer but drawn here."""
    monkeypatch.setattr(demo, "MIN_CONTEXT_SHARE", 0.5)
    assert "us:congressional_district:3408" not in _drawn(demo.lookup_zcta("07102"), "congressional_district")[0]
    demo._cached_district.cache_clear()
    d = demo.run_lookup({"district": "us:congressional_district:3408"})
    assert "us:congressional_district:3408" in _drawn(d, "congressional_district")[0]
    assert "us:congressional_district:3408" in _drawn(d, "congressional_district")[1]


def test_district_link_is_cached_and_counted_like_any_lookup(client, monkeypatch):
    demo._cached_district.cache_clear()
    for _ in range(3):
        assert client.get("/demo/api/lookup", params={"district": "us:county:34013"}).status_code == 200
    assert demo._cached_district.cache_info().hits == 2
    assert demo.LIMITER.remaining("203.0.113.7")["hour"] == demo._limits()[0] - 3
    monkeypatch.setenv("DEMO_PER_HOUR", "3")
    r = client.get("/demo/api/lookup", params={"district": "us:county:34013"})
    assert r.status_code == 429 and r.json()["kind"] == "limit"


@pytest.mark.parametrize("gid", ["nope", "us:council_district:1714000-42; drop", "us:council_district:" + "1" * 60,
                                 "us:zcta:07102", "us:precinct:34013A", "us:state:34", "ca:province:35", "us:county",
                                 "us:county:34013:x", "us:county:34013 x"])
def test_a_bad_district_id_is_refused_in_plain_words(client, gid):
    with pytest.raises(demo.DemoError):
        demo.run_lookup({"district": gid})
    r = client.get("/demo/api/lookup", params={"district": gid})
    assert r.status_code == 400 and r.json()["error"] and "Traceback" not in r.text


def test_an_unknown_district_id_is_a_404(client):
    with pytest.raises(demo.DemoError, match="No district with that id") as e:
        demo.run_lookup({"district": "us:council_district:9999999-9"})
    assert e.value.status == 404
    r = client.get("/demo/api/lookup", params={"district": "us:county:99999"})
    assert r.status_code == 404 and r.json()["error"] == "No district with that id."


def test_district_must_be_the_only_input(client):
    for extra in ({"zip": "07102"}, {"address": "1 Main St Newark"}, {"lat": "40.7", "lon": "-74.1"}):
        with pytest.raises(demo.DemoError, match="exactly one"):
            demo.run_lookup({"district": "us:county:34013", **extra})


def test_a_dc_ward_link_opens_on_the_council_district():
    assert demo.dc_council_for("us:state_senate_district:11002") == "us:council_district:1150000-2"
    assert demo.dc_council_for("us:council_district:1150000-2") == "us:council_district:1150000-2"
    assert demo.dc_council_for("us:state_senate_district:34029") == "us:state_senate_district:34029"
    assert demo.dc_council_for("us:council_district:1714000-42") == "us:council_district:1714000-42"


def test_demo_page_reads_and_keeps_the_district_in_the_address(client):
    t = client.get("/demo").text
    assert "qs.get('district')" in t and "lookup({district: qs.get('district').trim()}" in t
    assert "!qs.get('district')" in t                                      # a reload with Google's tag on still reads it
    assert "'?district=' + encodeURIComponent(d.focus.id)" in t            # kept in the address and by Copy link
    assert "zipQuery(data)" in t and "zipQuery(d)" in t
    assert "if (data.focus) { mode = data.focus.level; picked = true; }" in t
    assert "wide = !!data.focus;" in t and "fit(data.focus ? data.focus.bbox : data.bbox)" in t
    assert "_f = f.id === fid ? 1 : 0" in t                                # the focused district is the strong one
    assert "fo ? titleOf(fo.level, fo.name)" in t                          # the panel names it first
    assert "'district' in params ? 'district'" in t                        # counted by kind only
    assert "district=" not in re.sub(r"\?district='", "", t.split("window.__q")[0])   # the head's address scrubbing leaves it alone


def test_google_tag_does_not_hide_a_district_link(client, monkeypatch):
    from election_atlas import pages
    monkeypatch.setenv("GOOGLE_TAG_ID", "GTM-TEST123")
    for f in vars(pages).values():
        if hasattr(f, "cache_clear"):
            f.cache_clear()
    try:
        page = client.get("/demo").text
        scrub = page[page.index("window.__q=location.search"):page.index("googletagmanager")]
        assert "district" not in scrub
    finally:
        monkeypatch.delenv("GOOGLE_TAG_ID")
        for f in vars(pages).values():
            if hasattr(f, "cache_clear"):
                f.cache_clear()


def test_point_links_work_on_an_open_map_and_survive_an_early_reload(client):
    """A #lat=&lon= link opened while the map is showing is looked up (only the fragment changes, so the page is not
    loaded again). With Google's tag on, the point is kept for a reload from the start of the lookup, and a point
    answer leaves a bare /demo in the address, so an earlier ?zip= does not come back on reload."""
    t = client.get("/demo").text
    assert "addEventListener('hashchange'" in t
    assert "if (tagOn) history.replaceState(null, '', location.pathname);" in t
    assert "if (tagOn && 'lat' in params) { try { sessionStorage.setItem('ba:pt'" in t
    assert "if (tagOn && !zipLookup) { if (location.search || location.hash) history.replaceState(null, '', location.pathname); return; }" in t
