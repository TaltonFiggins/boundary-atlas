"""One page per city council district and county board district, the county pages above them, the folded
/local-districts index, the sitemaps with lastmod, and the page groups that count their visits."""

from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET

import pytest
from shapely.geometry import box
from starlette.testclient import TestClient

from election_atlas import analytics, boundaries, db as adb, pages, server

NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def forget():
    """Pages and the district index are kept in memory; drop them when the database under them changes."""
    for f in vars(pages).values():
        if hasattr(f, "cache_clear"):
            f.cache_clear()


@pytest.fixture
def client():
    forget()
    app = server.OpenAccess(server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0"))
    with TestClient(app, client=("203.0.113.7", 5000)) as c:
        yield c
    forget()


@pytest.fixture
def atlas_copy(tmp_path, monkeypatch):
    """A writable copy of the fixture atlas; call the returned function once the rows are in to serve from it."""
    path = tmp_path / "atlas.db"
    src, dst = sqlite3.connect(os.environ["ATLAS_DB"]), sqlite3.connect(path)
    src.backup(dst)
    src.close(), dst.close()
    conn = adb.connect(path)

    def serve():
        conn.commit()
        monkeypatch.setattr(server, "_conn", adb.connect(path, readonly=True))
        forget()
    yield conn, serve
    conn.close()
    forget()


def add_district(conn, gid: str, name: str, parent: str, shape, extra: dict | None = None, source: str | None = None):
    level, code = gid.split(":")[1], gid.split(":")[2]
    conn.execute("INSERT INTO geographies (id, country, level, code, name, full_name, parent_id, region, population, lat, lon, "
                 "vintage, source_id, updated_at, extra) SELECT ?, 'US', ?, ?, ?, ?, id, region, 9000, ?, ?, vintage, "
                 "COALESCE(?, source_id), updated_at, ? FROM geographies WHERE id = ?",
                 (gid, level, code, name, name, shape.centroid.y, shape.centroid.x, source,
                  json.dumps(extra) if extra else None, parent))
    src = conn.execute("SELECT source_id FROM geographies WHERE id = ?", (gid,)).fetchone()[0]
    boundaries.store(conn, [(gid, shape)], src)


def _ld(page: str) -> dict:
    graph = json.loads(page.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])["@graph"]
    return {g["@type"]: g for g in graph}


# ---------- addresses ----------

def test_district_slugs_use_the_districts_own_words_and_never_collide():
    rows = [{"id": i, "level": "council_district", "code": f"1714000-{c}", "name": n} for i, (c, n) in enumerate([
        ("42", "Ward 42"), ("3", "District 3"), ("c", "District C"), ("braddock", "Braddock District"),
        ("2-homestead", "2 - Homestead District"), ("1a", "Ward 1A"), ("1-a", "Ward 1-A"), ("nino", "Distrito Niño"),
        ("x", "???"), ("iv", "Ward IV"), ("seat-a", "Seat A"), ("7", "Precinct 7")])]
    slugs = pages.district_slugs(rows)
    assert [slugs[i] for i in range(len(rows))] == [
        "ward-42", "district-3", "district-c", "braddock-district", "2-homestead-district", "ward-1a", "ward-1-a",
        "distrito-nino", "district", "ward-iv", "seat-a", "precinct-7"]
    # the same name twice: the first in district order keeps the plain address, the other takes its code
    twins = [{"id": "b", "level": "council_district", "code": "1-9", "name": "East Ward"},
             {"id": "a", "level": "council_district", "code": "1-2", "name": "East ward"},
             {"id": "c", "level": "council_district", "code": "1-12", "name": "East-Ward"}]
    assert pages.district_slugs(twins) == {"a": "east-ward", "b": "east-ward-9", "c": "east-ward-12"}
    assert pages.district_slugs(twins[::-1]) == pages.district_slugs(twins)            # order in, same answer out
    assert pages.district_slugs(twins[:2])["a"] == "east-ward"                         # a later district moves nothing
    assert [pages.district_noun(n) for n in ("Ward 42", "Supervisorial District 1", "Central District", "Precinct 2",
                                            "Seat A", "Braddock")] == ["ward", "district", "district", "precinct", "seat", "district"]


def _check_every_address_is_unique():
    by_parent, by_id = pages._district_index()
    assert by_id, "no local districts in this database"
    paths = [pages.district_path(g) for g in by_id]
    assert None not in paths and len(set(paths)) == len(paths)
    for pid, ds in by_parent.items():   # unique within each government, and made only of words and hyphens
        slugs = [d["slug"] for d in ds]
        assert len(set(slugs)) == len(slugs), pid
        assert all(re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", s) for s in slugs), (pid, slugs)
    govs = [pages.gov_path(pid, ds[0]["region"]) for pid, ds in by_parent.items()]
    assert None not in govs and len(set(govs)) == len(govs)
    assert all(re.fullmatch(r"/(city|county)/[a-z]{2}/[a-z0-9-]+", g) for g in govs)
    cities = {f"/city/{rg.lower()}/{sl}" for rg, sl in pages._city_slugs()[0]}
    towns = [g for pid, g in zip(by_parent, govs) if pid.startswith("us:county_subdivision:")]
    assert not cities & set(towns)                       # a town's address is never a city's
    return len(paths), len(govs)


def test_every_district_and_government_has_one_address(client):
    assert _check_every_address_is_unique() == (3, 2)
    assert pages.district_path("us:council_district:3451000-1") == "/city/nj/newark/ward-1"
    assert pages.district_path("us:county_district:34013-3") == "/county/nj/essex/district-3"
    assert pages.district_path("us:council_district:0000000-1") is None


@pytest.mark.skipif(not os.environ.get("ATLAS_FULL_DB"), reason="set ATLAS_FULL_DB to a full atlas build to run")
def test_addresses_are_unique_across_the_full_atlas(monkeypatch):
    """Every government in a real build: `ATLAS_FULL_DB=data/atlas.db uv run pytest -k full_atlas`."""
    monkeypatch.setattr(server, "_conn", adb.connect(os.environ["ATLAS_FULL_DB"], readonly=True))
    forget()
    try:
        districts, govs = _check_every_address_is_unique()
        assert districts > 10_000 and govs > 1_500
        for kind in pages.SITEMAP_KINDS:
            entries = pages.sitemap_entries(kind)
            assert 0 < len(entries) <= pages.SITEMAP_MAX, kind
            assert len({u for u, _ in entries}) == len(entries), kind
            assert all(d is None or re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for _, d in entries), kind
        listed = {u for k in ("council-districts", "county-districts") for u, _ in pages.sitemap_entries(k)}
        assert len(listed) == sum(pages.district_indexable(g) for g in pages._district_index()[1])
    finally:
        forget()


# ---------- a district page ----------

def test_council_district_page(client):
    r = client.get("/city/nj/newark/ward-1")
    assert r.status_code == 200 and r.headers["cache-control"].startswith("public")
    t = html.unescape(r.text)
    assert "<title>Newark Ward 1, New Jersey: council member, map and ZIP codes</title>" in t
    assert '<link rel=canonical href="https://atlas.test/city/nj/newark/ward-1">' in t
    assert "<h1>Newark Ward 1</h1>" in t and "noindex" not in t
    answer = ("Newark Ward 1 is a Municipal Council ward in Newark, New Jersey, with 160,000 residents in the 2020 Census. "
              "Its council member is Council One, as of the last review on November 20, 2026. It overlaps ZIP code 07102.")
    assert answer in t
    assert "<td>Council Member</td><td>Council One</td>" in t
    assert "From Newark's own official roster. Last reviewed November 20, 2026. Seats change after elections." in t
    assert '<time datetime="2026-11-20">November 20, 2026</time>' in t and "data-fb-open>Feedback</a> button" in t
    assert 'href="https://www.newarknj.gov/council"' in t                       # the council's own page (the city's link)
    assert '<a href="/zip/07102">07102</a> (50%)' in t
    assert '<a href="/city/nj/newark/ward-2">Ward 2</a>' in t and "Neighbouring wards" in t
    assert 'href="/city/nj/newark">All 2 Municipal Council wards in Newark</a>' in t
    assert 'href="/demo?district=us:council_district:3451000-1">See it on the map' in t
    assert "Boundary: Test. Map: 2020." in t and 'href="https://example.test"' in t
    assert 'find_officials(id="us:council_district:3451000-1")' in t
    words = re.sub(r"<[^>]+>", " ", t.split("<main", 1)[1].split("</main>")[0]).lower()
    assert "current" not in words and "free" not in words                        # no undated claim of who sits now
    ld = _ld(r.text)
    assert [i["name"] for i in ld["BreadcrumbList"]["itemListElement"]] == ["Home", "New Jersey", "Newark", "Ward 1"]
    assert ld["BreadcrumbList"]["itemListElement"][2]["item"] == "https://atlas.test/city/nj/newark"
    qa = {q["name"]: q["acceptedAnswer"]["text"] for q in ld["FAQPage"]["mainEntity"]}
    assert qa["Who is the council member for Newark Ward 1?"] == (
        "Its council member is Council One, as of the last review on November 20, 2026.")
    assert qa["What ZIP codes are in Newark Ward 1?"] == "It overlaps ZIP code 07102."
    assert ld["AdministrativeArea"]["containedInPlace"] == {"@type": "City", "name": "Newark, New Jersey"}
    assert ld["WebPage"]["dateModified"] == "2026-11-20"
    assert client.get("/city/NJ/Newark/Ward-1").status_code == 200                # case-insensitive, like the city page


def test_a_district_with_no_member_says_so_and_is_noindex(client):
    t = html.unescape(client.get("/city/nj/newark/ward-2").text)
    assert "No member is on record here for this ward." in t and "Council One" not in t
    assert "<title>Newark Ward 2, New Jersey: map and ZIP codes</title>" in t        # no title promised without a name
    assert '<a href="/zip/07102">07102</a> (40%)' in t and "noindex" in t        # facts shown, but no name: not offered to search
    assert '<a href="/city/nj/newark/ward-1">Ward 1</a>' in t


def test_district_page_lists_precincts_and_the_districts_above_it(atlas_copy, client):
    """Districts are reached through the ward's precincts: precinct residents x share in the ward x share in the
    district. A (9,000 people, all in NJ-10) is wholly in Ward 1; B (6,000; 75% NJ-10, 25% NJ-08) is 40% in it."""
    conn, serve = atlas_copy
    conn.executemany("INSERT INTO geo_links VALUES (?,?,?,?,?)", [
        ("us:precinct:34013A", "us:council_district:3451000-1", "within", 1.0, "test-source"),
        ("us:precinct:34013B", "us:council_district:3451000-1", "overlaps", 0.4, "test-source")])
    serve()
    t = html.unescape(client.get("/city/nj/newark/ward-1").text)
    assert "It spans 2 congressional districts: NJ-10 (95%) and NJ-08 (5.3%)." in t
    assert '<a href="/congressional-district/nj-10">New Jersey\'s 10th congressional district</a> (NJ-10)</td><td class=text-end>95%</td>' in t
    assert "<td>State Senate District 29</td><td class=text-end>100%</td>" in t
    assert "<td>General Assembly District 29</td>" in t or "<td>Assembly District 29</td>" in t
    assert "2 voting precincts overlap Newark Ward 1." in t
    assert "<li>Newark ward A</li><li>Newark ward B (40%)</li>" in t
    assert "where one precinct is split by both lines the share is an estimate" in t
    over = {r["id"]: r for r in pages._district_overlaps("us:council_district:3451000-1")}
    cd10, cd08 = over["us:congressional_district:3410"], over["us:congressional_district:3408"]
    assert round(cd10["pop"]) == 10_800 and round(cd10["sure"]) == 9_000          # B's part is the estimate
    assert round(cd08["pop"]) == 600 and cd08["sure"] == 0 and cd08["weight"] == pytest.approx(600 / 11_400)
    assert pages._district_overlaps("us:council_district:3451000-2") == []         # no precinct linked: left out
    assert "Congressional and state legislative districts" not in client.get("/city/nj/newark/ward-2").text


@pytest.mark.parametrize("url", ["/city/nj/newark/ward-9", "/city/nj/nowhere/ward-1", "/city/zz/newark/ward-1",
                                 "/city/nj/newark/ward-1/extra", "/county/nj/essex/district-9", "/county/nj/nowhere",
                                 "/county/zz/essex", "/county/nj/essex/ward-1", "/city/nj/essex/district-3",
                                 "/city/new/newark/ward-1"])
def test_local_pages_404_cleanly(client, url):
    r = client.get(url)
    assert r.status_code == 404
    if url.count("/") <= 4:
        assert "<h1>Not found</h1>" in r.text and 'href="/local-districts"' in r.text


# ---------- a county page ----------

def test_county_page_and_its_district(client):
    r = client.get("/county/nj/essex")
    assert r.status_code == 200
    t = html.unescape(r.text)
    assert "<title>Essex County, New Jersey: county commissioner districts, members and ZIP codes</title>" in t
    assert '<link rel=canonical href="https://atlas.test/county/nj/essex">' in t and "<h1>Essex County, New Jersey</h1>" in t
    assert ("Essex County, New Jersey has 1 Board of County Commissioners district on file here, with the member named "
            "for each (no review date on record). It has 850,000 residents. It spans 2 congressional districts: "
            "NJ-10 (80%) and NJ-08 (20%).") in t
    assert '<td><a href="/county/nj/essex/district-3">District 3</a></td><td>Commissioner Three</td>' in t
    assert 'href="/congressional-district/nj-10"' in t and "Test Rep Ten" in t      # the facts a city page gives
    assert '<a href="/city/nj/newark">Newark</a>' in t and '<a href="/zip/07102">07102</a>' in t
    assert 'href="https://essexcountynj.org"' in t and "data-fb-open>Feedback</a> button" in t
    assert _ld(r.text)["AdministrativeArea"]["name"] == "Essex County, New Jersey"
    d = client.get("/county/nj/essex/district-3")
    assert d.status_code == 200
    t = html.unescape(d.text)
    assert "<title>Essex County District 3, New Jersey: county commissioner, map and ZIP codes</title>" in t
    # no review date on record for this fixture seat: the member is named without a claim about today
    assert "Commissioner Three is on record here as county commissioner, with no review date." in t
    assert "Its county commissioner is" not in t and "Last reviewed" not in t
    assert 'href="https://essexcountynj.org/commissioners"' in t                   # the board's own page, from its member's row
    assert '<a href="/zip/07102">07102</a>' in t
    assert [i["name"] for i in _ld(d.text)["BreadcrumbList"]["itemListElement"]] == [
        "Home", "New Jersey", "Essex County", "District 3"]
    assert "dateModified" not in _ld(d.text)["WebPage"]


def test_review_date_comes_from_the_source_row_first(atlas_copy, client):
    conn, serve = atlas_copy
    conn.execute("INSERT INTO sources (id, name, publisher, url, license, vintage, refresh_interval_days, notes) VALUES "
                 "('us-county-board-nj-essex', 'Essex County, NJ: districts', 'Essex County GIS', 'https://gis.example.test/layer', "
                 "'none stated', '2022 map', 180, 'Layer: https://gis.example.test/0. Members: https://essexcountynj.org (read 2026-11-27). Note.')")
    conn.execute("UPDATE geographies SET source_id = 'us-county-board-nj-essex' WHERE id = 'us:county_district:34013-3'")
    serve()
    assert pages.reviewed_on("us:county:34013", "county_district") == "2026-11-27"
    assert pages.reviewed_on("us:place:3451000", "council_district") == "2026-11-20"     # from the member's note
    assert pages.reviewed_on("us:county:34013", "council_district") is None
    t = html.unescape(client.get("/county/nj/essex/district-3").text)
    assert "Its county commissioner is Commissioner Three, as of the last review on November 27, 2026." in t
    assert "Boundary: Essex County GIS. Map: 2022 map." in t and 'href="https://gis.example.test/layer"' in t
    assert "<lastmod>2026-11-27</lastmod>" in client.get("/sitemap-county-districts.xml").text
    assert "with the member named for each, as of the last review on November 27, 2026" in html.unescape(
        client.get("/county/nj/essex").text)


def test_a_township_with_wards_gets_a_page_beside_the_cities(atlas_copy, client):
    conn, serve = atlas_copy
    for n, shape in ((1, box(-74.13, 40.62, -74.115, 40.65)), (2, box(-74.115, 40.62, -74.10, 40.65))):
        add_district(conn, f"us:council_district:3401379800-{n}", f"Ward {n}", "us:county_subdivision:3401379800", shape,
                     {"body": "Township Council", "member_title": "Councilmember", "of": "West Orange"})
    serve()
    assert pages.district_path("us:council_district:3401379800-2") == "/city/nj/west-orange-township/ward-2"
    t = html.unescape(client.get("/city/nj/west-orange-township").text)
    assert "<h1>West Orange township, New Jersey</h1>" in t
    assert "West Orange township, New Jersey has 2 Township Council wards on file here, with no member named." in t
    assert '<a href="/city/nj/west-orange-township/ward-1">Ward 1</a>' in t
    w = client.get("/city/nj/west-orange-township/ward-1")
    assert w.status_code == 200 and "<h1>West Orange Ward 1</h1>" in w.text
    assert '<a href="/city/nj/west-orange-township/ward-2">Ward 2</a>' in w.text    # its neighbour
    assert "https://atlas.test/city/nj/west-orange-township</loc>" in client.get("/sitemap-cities.xml").text
    assert client.get("/city/nj/newark").status_code == 200 and client.get("/county/nj/west-orange-township").status_code == 404


# ---------- thin pages ----------

def test_a_district_with_no_member_and_no_crosswalk_is_noindex_and_off_the_sitemap(atlas_copy, client):
    conn, serve = atlas_copy
    add_district(conn, "us:council_district:3451000-3", "Ward 3", "us:place:3451000", box(-74.165, 40.72, -74.16, 40.75),
                 {"body": "Municipal Council", "member_title": "Council Member", "district": "3", "of": "Newark"})
    serve()
    assert not pages.district_indexable("us:council_district:3451000-3")
    assert pages.district_indexable("us:council_district:3451000-1")                # a member and a ZIP
    assert not pages.district_indexable("us:council_district:3451000-2")            # a ZIP, no member
    r = client.get("/city/nj/newark/ward-3")
    assert r.status_code == 200 and "<meta name=robots content=noindex>" in r.text  # served, not indexed
    assert "No member is on record here for this ward." in r.text and "<h2>ZIP codes</h2>" not in r.text
    for path in ("/city/nj/newark/ward-1", "/city/nj/newark", "/county/nj/essex"):
        assert "noindex" not in client.get(path).text, path
    sm = client.get("/sitemap-council-districts.xml").text
    assert "/city/nj/newark/ward-1</loc>" in sm and "ward-2" not in sm and "ward-3" not in sm
    assert 'href="/city/nj/newark/ward-3"' in client.get("/city/nj/newark").text    # still linked from its city


# ---------- linked in ----------

def test_city_zip_and_index_pages_link_the_new_pages(client):
    city = client.get("/city/nj/newark").text
    assert '<td><a href="/city/nj/newark/ward-1">Ward 1</a></td><td>Council One</td>' in city
    assert '<td><a href="/city/nj/newark/ward-2">Ward 2</a></td><td>Not on record</td>' in city
    z = client.get("/zip/07102").text
    assert '<a href="/city/nj/newark/ward-1">Newark Ward 1</a>' in z
    assert '<a href="/county/nj/essex/district-3">Essex County District 3</a>' in z
    idx = client.get("/local-districts")
    assert idx.status_code == 200
    t = html.unescape(idx.text)
    assert '<li><a href="#nj">New Jersey</a> (2)</li>' in t                                   # the state index
    assert '<details id="nj"><summary>New Jersey: 1 city or town and 1 county</summary>' in t  # one fold per state
    assert '<a href="/city/nj/newark">Newark</a>: 2 Municipal Council districts, 1 of 2 members named' in t
    assert '<a href="/county/nj/essex">Essex County</a>: 1 Board of County Commissioners districts, members named' in t
    assert t.index('href="#nj"') < t.index('<details id="nj">')
    assert "council districts and wards for 1 city or town and county board districts for 1 county" in t
    assert "named for 2 districts" in t


# ---------- sitemaps ----------

def test_sitemaps_list_the_new_pages_with_lastmod(client):
    index = ET.fromstring(client.get("/sitemap.xml").text)
    files = [e.text for e in index.findall("s:sitemap/s:loc", NS)]
    assert files == [f"https://atlas.test/sitemap-{k}.xml" for k in pages.SITEMAP_KINDS]
    assert {"counties", "council-districts", "county-districts"} <= set(pages.SITEMAP_KINDS)
    got: dict[str, dict[str, str | None]] = {}
    for kind in pages.SITEMAP_KINDS:
        r = client.get(f"/sitemap-{kind}.xml")
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
        urls = ET.fromstring(r.text).findall("s:url", NS)
        assert 0 < len(urls) <= pages.SITEMAP_MAX, kind
        got[kind] = {u.find("s:loc", NS).text: (u.find("s:lastmod", NS).text if u.find("s:lastmod", NS) is not None else None)
                     for u in urls}
        assert len(got[kind]) == len(urls), kind                                   # no address twice
        assert all(d is None or re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in got[kind].values()), kind
    base = "https://atlas.test"
    assert got["council-districts"] == {f"{base}/city/nj/newark/ward-1": "2026-11-20"}    # the day the seats were reviewed
    assert got["county-districts"] == {f"{base}/county/nj/essex/district-3": None}        # no date on record: none claimed
    assert got["counties"] == {f"{base}/county/nj/essex": None}
    built = server.db().execute("SELECT updated_at FROM geographies WHERE id = 'us:zcta:07102'").fetchone()[0][:10]
    assert got["zips"] == {f"{base}/zip/07102": built}                              # the day the record last changed
    assert got["cities"] == {f"{base}/city/nj/newark": built}
    assert got["pages"][f"{base}/state/nj"] == built and got["pages"][f"{base}/congressional-district/nj-10"] == built
    assert got["pages"][f"{base}/"] is None and got["pages"][f"{base}/guides"] is None     # no real date: no lastmod
    assert pages.sitemap_urls("zips") == [f"{base}/zip/07102"]
    assert pages.urlset(["https://a.test/x?a=1&b=2"]).endswith(
        "<url><loc>https://a.test/x?a=1&amp;b=2</loc></url></urlset>")


# ---------- counted apart ----------

def test_new_pages_have_their_own_page_groups():
    assert analytics.page_group("/city/il/chicago/ward-42") == "council-district"
    assert analytics.page_group("/county/mn/hennepin/district-3") == "county-district"
    assert analytics.page_group("/county/mn/hennepin") == "county"
    assert analytics.page_group("/city/il/chicago") == "city" and analytics.page_group("/zip/60611") == "zip"
    assert analytics.page_group("/congressional-district/il-07") == "district"
    assert analytics.page_group("/local-districts") == "other" and analytics.page_group("/sitemap-counties.xml") == "sitemap"


def test_visits_to_district_pages_are_counted_apart(tmp_path, monkeypatch):
    forget()
    monkeypatch.setenv("ANALYTICS_DB", str(tmp_path / "analytics.db"))
    for c in (analytics.COLLECTOR.counts, analytics.COLLECTOR.uniques, analytics.COLLECTOR.landed):
        c.clear()
    app = analytics.Analytics(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")))
    browser = {"user-agent": "Mozilla/5.0", "accept-language": "en-US,en;q=0.9", "sec-fetch-mode": "navigate",
               "sec-fetch-dest": "document", "referer": "https://www.google.com/"}   # counted at once, not on a ping
    with TestClient(app, base_url="https://boundarymcp.com", client=("198.51.100.21", 1234)) as c:
        for path in ("/city/nj/newark/ward-1", "/county/nj/essex/district-3", "/county/nj/essex", "/city/nj/newark"):
            assert c.get(path, headers=browser).status_code == 200
        c.get("/city/nj/newark/ward-2", headers={"user-agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"})
    s = analytics.summary()
    assert s["pages"] == {"council-district": 1, "county-district": 1, "county": 1, "city": 1}
    assert s["bot_pages"] == {"GPTBot → council-district": 1}
    forget()


def test_county_and_congressional_pages_link_to_their_own_outline_on_the_map(client):
    assert 'href="/demo?district=us:county:34013">See it on the map' in client.get("/county/nj/essex").text
    assert re.search(r'href="/demo\?district=us:congressional_district:34\d\d">See it on the map',
                     client.get("/congressional-district/nj-08").text)


def test_the_list_matching_table_scrolls_inside_its_own_box_on_a_phone(client):
    t = client.get("/match").text
    assert "<div class=table-responsive><table class=table><tr><th>Column</th>" in t
