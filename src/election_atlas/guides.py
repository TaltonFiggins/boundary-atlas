"""Use-case guides: /guides and /guides/<slug>.

Each guide answers a question people ask assistants ("how do I convert ZIP code data to counties?"), with steps for a
person, the prompt to give an agent, the MCP calls underneath, a live example computed from the atlas (real numbers are
what assistants quote), caveats and an FAQ. JSON-LD: HowTo, FAQPage, BreadcrumbList.
"""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass, field

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from election_atlas import pages, site

E = pages.E


def _S():
    return site._server()


def _rows(res: dict) -> list[dict]:
    return res.get("results", [])


# ---------- live examples (each returns (html, one-sentence summary)) ----------

def ex_zip_county() -> tuple[str, str]:
    """The most populous ZCTA whose residents are split across counties with at least 20% in each of two."""
    db = _S().db()
    row = db.execute(
        "SELECT z.code, z.population FROM geographies z WHERE z.level = 'zcta' AND z.population > 0 AND "
        "(SELECT COUNT(*) FROM geo_links l JOIN geographies c ON c.id = l.to_id WHERE l.from_id = z.id "
        " AND c.level = 'county' AND l.weight >= 0.2) >= 2 ORDER BY z.population DESC LIMIT 1").fetchone()
    if not row:
        return "", ""
    code, pop = row
    res = _S().related_geographies(f"us:zcta:{code}", level="county")
    items = [(r["name"], r["weight"]) for r in _rows(res)]
    table = "".join(f"<tr><td>{E(n)}</td><td class=text-end>{pages.pct(w)}</td><td class=text-end>{round(1000 * w):,}</td></tr>" for n, w in items)
    html_ = (f"<p>ZIP <a href=\"/zip/{code}\">{code}</a> ({pop:,} residents) is split across {len(items)} counties. "
             f"A count of 1,000 recorded for this ZIP splits like this:</p><table class=table><tr><th>County</th>"
             f"<th style='text-align:right'>Share of ZIP residents</th><th style='text-align:right'>Of 1,000</th></tr>{table}</table>"
             f"<pre>related_geographies(id=\"us:zcta:{code}\", level=\"county\")</pre>")
    summary = f"ZIP {code} splits across " + pages._join([f"{n} ({pages.pct(w)})" for n, w in items]) + "."
    return html_, summary


def ex_address() -> tuple[str, str]:
    lat, lon = 41.8786, -87.6362   # 233 S Wacker Dr, Chicago (Willis Tower)
    from election_atlas import lookup
    d = lookup.describe(lat, lon)
    rows = "".join(f"<tr><td>{E(i['label'])}</td><td>{E(i['name'])}</td></tr>" for i in d["items"])
    cd = next((i["name"] for i in d["items"] if i["label"] == "Congressional district"), "")
    html_ = (f"<p>233 S Wacker Dr, Chicago (Willis Tower), at {lat}, {lon}:</p><table class=table><tr><th>Level</th><th>Result</th></tr>{rows}</table>"
             f"<pre>locate_point(lat={lat}, lon={lon})</pre>")
    return html_, f"233 S Wacker Dr, Chicago is in {cd}."


def ex_zips_in_city() -> tuple[str, str]:
    S = _S()
    res = S.related_geographies("us:place:4835000", level="zcta", min_weight=0.5, limit=1000)   # Houston, TX
    zs = _rows(res)
    allz = S.related_geographies("us:place:4835000", level="zcta", limit=1000)["total"]
    items = "".join(f'<li><a href="/zip/{r["id"][8:]}">{r["id"][8:]}</a></li>' for r in zs[:40])
    html_ = (f"<p>Houston, TX touches {allz} ZIP codes; {len(zs)} have at least half of their residents inside the city. "
             f"The first 40 of those:</p><ul class=grid-links>{items}</ul>"
             f"<pre>related_geographies(id=\"us:place:4835000\", level=\"zcta\", min_weight=0.5)</pre>")
    return html_, f"Houston, TX touches {allz} ZIP codes; {len(zs)} are at least half inside the city."


def ex_precincts() -> tuple[str, str]:
    S = _S()
    county = "us:county:34013"   # Essex County, NJ
    res = S.list_children(county, level="precinct", limit=1)
    total = res["total"]
    vint = S.db().execute("SELECT vintage, COUNT(*) FROM geographies WHERE parent_id = ? AND level = 'precinct' "
                          "GROUP BY vintage ORDER BY 2 DESC LIMIT 1", (county,)).fetchone()
    html_ = (f"<p>Essex County, NJ has {total:,} precincts in the atlas (vintage: {E(vint[0] if vint else 'n/a')}). One call "
             f"returns all of them as GeoJSON, each tagged with its congressional and legislative districts:</p>"
             f"<pre>get_boundaries(id=\"{county}\", children_level=\"precinct\", detail=\"medium\", include_districts=True)</pre>")
    return html_, f"Essex County, NJ has {total:,} precincts; one get_boundaries call maps them all."


def ex_city_limits() -> tuple[str, str]:
    from election_atlas import lookup
    pts = [("Bethesda, MD", 38.9847, -77.0947), ("Beverly Hills, CA", 34.0736, -118.4004)]
    rows = []
    for label, lat, lon in pts:
        d = lookup.describe(lat, lon)
        city = next((i for i in d["items"] if i["label"] == "City or town"), None)
        rows.append(f"<tr><td>{E(label)}</td><td>{E(city['name'] if city else '–')}</td><td>{E((city or {}).get('detail') or 'Incorporated city')}</td></tr>")
    html_ = ("<table class=table><tr><th>Point</th><th>Place</th><th>Status</th></tr>" + "".join(rows) + "</table>"
             "<pre>locate_point(lat=38.9847, lon=-77.0947)   # Bethesda: a Census-designated place, not a city</pre>")
    return html_, "Bethesda, MD is a Census-designated place (unincorporated); Beverly Hills, CA is an incorporated city."


def ex_canada() -> tuple[str, str]:
    from election_atlas import lookup
    d = lookup.describe(43.6532, -79.3832)   # Toronto City Hall
    rows = "".join(f"<tr><td>{E(i['label'])}</td><td>{E(i['name'])}</td></tr>" for i in d["items"])
    riding = next((i["name"] for i in d["items"] if i["label"] == "Federal riding"), "")
    html_ = (f"<p>Toronto City Hall (43.6532, -79.3832):</p><table class=table><tr><th>Level</th><th>Result</th></tr>{rows}</table>"
             f"<pre>locate_point(lat=43.6532, lon=-79.3832)</pre>")
    return html_, f"Toronto City Hall is in the federal riding of {riding}."


def ex_choropleth() -> tuple[str, str]:
    n = _S().db().execute("SELECT COUNT(*) FROM geographies WHERE level = 'county' AND region = 'OH'").fetchone()[0]
    html_ = (f"<p>Ohio's {n} counties in one call, light enough for a web map:</p>"
             "<pre>get_boundaries(id=\"us:state:39\", children_level=\"county\", detail=\"low\")</pre>"
             "<p class=note>Features carry <code>id</code>, <code>code</code> (the county FIPS) and <code>name</code>: join "
             "your data on <code>code</code>, then colour by value in MapLibre, Leaflet, Datawrapper, Flourish or QGIS.</p>")
    return html_, f"Ohio's {n} counties come back as GeoJSON in one call."


def ex_who_represents() -> tuple[str, str]:
    lat, lon = 41.8786, -87.6362
    res = _S().find_officials(lat=lat, lon=lon)
    rows = "".join(f"<tr><td>{E(o['office'])}</td><td>{E(o['name'])}</td><td>{E(o.get('party') or '')}</td></tr>"
                   for o in res["officials"])
    if not rows:
        return "", ""
    rep = next((o["name"] for o in res["officials"] if o["office"] == "U.S. Representative"), "")
    html_ = (f"<p>233 S Wacker Dr, Chicago:</p><table class=table><tr><th>Office</th><th>Name</th><th>Party</th></tr>{rows}</table>"
             f"<pre>find_officials(lat={lat}, lon={lon})</pre>")
    return html_, f"233 S Wacker Dr, Chicago is represented in the U.S. House by {rep}."


def ex_local_websites() -> tuple[str, str]:
    links = _S().links_for(["us:place:1714000", "us:county:17031", "us:place:4835000", "us:county:48201"])
    names = {"us:place:1714000": "Chicago, IL", "us:county:17031": "Cook County, IL", "us:place:4835000": "Houston, TX",
             "us:county:48201": "Harris County, TX"}
    rows = "".join(f"<tr><td>{E(names[g])}</td><td><a href=\"{E(l['url'])}\" rel=\"nofollow noopener\">{E(l['url'])}</a></td></tr>"
                   for g in names for l in links.get(g, []) if l["kind"] == "website")
    if not rows:
        return "", ""
    return (f"<table class=table><tr><th>Government</th><th>Official website</th></tr>{rows}</table>"
            "<pre>get_geography(id=\"us:place:1714000\")   # links: official website</pre>",
            "Official websites for 15,000+ US cities, towns and counties, each checked to load.")


# ---------- the JSON API guides (api.py): live example, reference and coverage ----------

API_POINT = (41.8786, -87.6362)   # 233 S Wacker Dr, Chicago (Willis Tower)
API_ADDRESS = "233 S Wacker Dr, Chicago, IL 60606"


def _api_answer() -> dict | None:
    from election_atlas import api
    status, body = api.point_answer({"lat": API_POINT[0], "lon": API_POINT[1], "officials": "1"})
    return body if status == 200 and body["districts"] else None


def _api_coverage() -> dict:
    """What the atlas holds for the levels the API answers with, counted now."""
    from election_atlas import api
    db = _S().db()

    def one(sql: str, *args) -> int:
        return db.execute(sql, args).fetchone()[0]

    def total(level: str) -> int:
        return one("SELECT COUNT(*) FROM geographies WHERE country = 'US' AND level = ?", level)

    def held(level: str) -> int:
        return one("SELECT COUNT(DISTINCT o.geo_id) FROM officials o JOIN geographies g ON g.id = o.geo_id "
                   "WHERE g.level = ?", level)

    def bodies(level: str) -> int:
        return one("SELECT COUNT(DISTINCT parent_id) FROM geographies WHERE level = ?", level)

    def bodies_named(level: str) -> int:
        return one("SELECT COUNT(DISTINCT g.parent_id) FROM geographies g JOIN officials o ON o.geo_id = g.id "
                   "WHERE g.level = ?", level)

    c = {f"{k}_{lvl}": f(lvl) for lvl in ("congressional_district", "state_senate_district", "state_house_district",
                                         "council_district", "county_district")
         for k, f in (("total", total), ("held", held))}
    c.update({f"{k}_{lvl}": f(lvl) for lvl in ("council_district", "county_district")
              for k, f in (("bodies", bodies), ("named", bodies_named))})
    c["mayors"] = one("SELECT COUNT(DISTINCT o.geo_id) FROM officials o JOIN geographies g ON g.id = o.geo_id "
                      "WHERE g.level IN ('place', 'county_subdivision')")
    c["senators"] = one("SELECT COUNT(*) FROM officials o JOIN geographies g ON g.id = o.geo_id WHERE g.level = 'state'")
    matched = (api._ocd_tables() or {}).get("local", {})
    for lvl in ("council_district", "county_district"):
        c[f"ocd_{lvl}"] = sum(1 for (p,) in db.execute("SELECT DISTINCT parent_id FROM geographies WHERE level = ?", (lvl,))
                              if p in matched)
    return c


def _coverage_html() -> str:
    c = _api_coverage()
    n = lambda k: f"{c[k]:,}"
    return f"""<h2>Coverage, counted from the data</h2>
<table class=table><tr><th>Level</th><th>Districts</th><th>Officials</th></tr>
<tr><td>State, county, city or town, ZIP code</td><td>All states, DC and Puerto Rico; every county, Census place and ZIP Code Tabulation Area</td><td>{n('senators')} U.S. senators; a mayor for {n('mayors')} cities and towns</td></tr>
<tr><td>Congressional district</td><td>All {n('total_congressional_district')}, counting the delegate districts of DC and Puerto Rico (the maps elected November 3, 2026)</td><td>A member for {n('held_congressional_district')}; a district with none is listed under <code>vacant_districts</code></td></tr>
<tr><td>State senate district</td><td>All {n('total_state_senate_district')}</td><td>A member for {n('held_state_senate_district')}</td></tr>
<tr><td>State house district</td><td>All {n('total_state_house_district')}</td><td>A member for {n('held_state_house_district')}</td></tr>
<tr><td>Voting precinct</td><td>The current official precinct where the state or county publishes one, else the 2020 Census voting district (check <code>vintage</code>). Some Oregon counties have neither</td><td>None</td></tr>
<tr><td>City council district or ward</td><td>{n('bodies_council_district')} listed cities and towns ({n('total_council_district')} districts)</td><td>Members named in {n('named_council_district')} of those cities and towns ({n('held_council_district')} districts)</td></tr>
<tr><td>County board district</td><td>{n('bodies_county_district')} listed counties ({n('total_county_district')} districts)</td><td>Members named in {n('named_county_district')} of those counties ({n('held_county_district')} districts)</td></tr></table>
<p>Council and county board coverage is the cities and counties on the <a href="/local-districts">list of covered
cities and counties</a>, not every one. Elsewhere those two levels come back under <code>not_on_file</code>, and the
city's entry carries a link to its council page where one is held. Officials are held for the United States only;
<code>/v1/point</code> also returns districts for points in Canada.</p>
<p>Not held: the President and Vice President, governors and other statewide officers, judges, school boards, and
county officers such as sheriffs and clerks.</p>"""


def _ocd_html() -> str:
    c = _api_coverage()
    return f"""<h2>OCD-IDs</h2>
<p>A district or official carries <code>ocd_id</code>, its Open Civic Data division id
(<code>ocd-division/country:us/state:il/cd:7</code>), when the id can be given exactly. Each id is made by the
published naming rule and was checked against the published list
(<a href="https://github.com/opencivicdata/ocd-division-ids" rel="nofollow noopener">opencivicdata/ocd-division-ids</a>).
Every entry also has the atlas's own <code>id</code>, which is always present.</p>
<table class=table><tr><th>Level</th><th><code>ocd_id</code></th></tr>
<tr><td>State, DC, Puerto Rico; congressional district</td><td>Always</td></tr>
<tr><td>State senate and state house district</td><td>All states except Massachusetts and Vermont, whose districts are named, not numbered. One North Dakota house district that the published list lacks is also left out</td></tr>
<tr><td>County</td><td>Counties, Louisiana parishes and Puerto Rico municipios. Not Alaska's boroughs, Connecticut's planning regions or independent cities</td></tr>
<tr><td>City or town</td><td>Incorporated places that are in the published list. Not Census-designated places</td></tr>
<tr><td>City council district, county board district</td><td>Only where the districts on file are exactly the set published for that city or county:
{c['ocd_council_district']:,} of the {c['bodies_council_district']:,} cities and towns, {c['ocd_county_district']:,} of the {c['bodies_county_district']:,} counties. Left out everywhere else</td></tr>
<tr><td>Town or township, ZIP code, voting precinct</td><td>Never</td></tr></table>"""


def ref_api() -> str:
    from election_atlas import api
    base = E(site.base_url())
    per_minute, per_day = api._limiter().limits()
    return f"""<h2>Endpoints</h2>
<table class=table><tr><th>Call</th><th>Send</th></tr>
<tr><td class=text-nowrap><code>POST /v1/address</code><br><code>GET /v1/address</code></td><td><code>address</code>: a US street address on one line, with city and state. A ZIP code helps.</td></tr>
<tr><td class=text-nowrap><code>POST /v1/point</code><br><code>GET /v1/point</code></td><td><code>lat</code> and <code>lon</code> in decimal degrees, in the US or Canada.</td></tr>
<tr><td>Both</td><td><code>officials</code>: <code>1</code> or <code>true</code> adds the people who hold the seats (US only).<br>
<code>levels</code>: optional, comma separated, to narrow the districts: <code>state</code>, <code>county</code>,
<code>county_district</code>, <code>county_subdivision</code>, <code>place</code>, <code>council_district</code>,
<code>congressional_district</code>, <code>state_senate_district</code>, <code>state_house_district</code>,
<code>precinct</code>, <code>zcta</code>.</td></tr></table>
<p>POST takes a JSON object. GET takes the same fields in the query string, for a quick test in a browser or with
curl. No key and no sign-up. Every answer has CORS headers, so a page in a browser can call it.</p>
<h2>curl examples</h2>
<pre>curl -s {base}/v1/address \\
  -H 'content-type: application/json' \\
  -d '{{"address": "{E(API_ADDRESS)}", "officials": true}}'</pre>
<pre>curl -s '{base}/v1/address?address=233+S+Wacker+Dr,+Chicago,+IL+60606&amp;officials=1'</pre>
<pre>curl -s '{base}/v1/point?lat={API_POINT[0]}&amp;lon={API_POINT[1]}&amp;officials=1&amp;levels=congressional_district,council_district'</pre>
<p>From a page in a browser:</p>
<pre>const res = await fetch('{base}/v1/address', {{
  method: 'POST',
  headers: {{'content-type': 'application/json'}},
  body: JSON.stringify({{address: '{E(API_ADDRESS)}', officials: true}})
}});
const data = await res.json();</pre>
<h2>Response fields</h2>
<table class=table><tr><th>Field</th><th>What it holds</th></tr>
<tr><td><code>matched_address</code>, <code>geocoder</code></td><td><code>/v1/address</code> only: the address as the U.S. Census Geocoder matched it.</td></tr>
<tr><td><code>lat</code>, <code>lon</code>, <code>country</code></td><td>The point that was located; <code>US</code> or <code>CA</code>.</td></tr>
<tr><td><code>districts</code></td><td>One entry for each area that contains the point: <code>id</code> (the atlas id, such as
<code>us:congressional_district:1707</code>), <code>level</code>, <code>name</code>, <code>full_name</code>, <code>code</code>
(the Census code), <code>region</code> (the state), <code>parent_id</code>, <code>vintage</code> and <code>source_id</code>.
Where it applies: <code>ocd_id</code>; <code>body</code> (whose district a council or board district is);
<code>links</code> (the official website and council page of a city or county); <code>approximate</code> and
<code>distance_m</code> when the point was matched to the nearest shape.</td></tr>
<tr><td><code>not_found</code>, <code>no_data</code>, <code>not_on_file</code></td><td>Levels with no answer here. <code>not_on_file</code> names
<code>council_district</code> or <code>county_district</code> when no map of them is held for this city or county, or the body is elected at large.</td></tr>
<tr><td><code>officials</code></td><td>With <code>officials=1</code>. One entry per person: <code>id</code>, <code>name</code>, <code>office</code>,
<code>district_id</code> (the entry in <code>districts</code> they hold), <code>links</code> (<code>website</code>, <code>contact_form</code>),
<code>source_id</code> and <code>reviewed</code> (the date a council or board member's entry was read; for others, the day the source was last fetched).
Where held: <code>party</code>, <code>ocd_id</code>, <code>phone</code>, <code>address</code> (the office), <code>term_start</code>, <code>term_end</code>, <code>note</code>.</td></tr>
<tr><td><code>vacant_districts</code>, <code>no_member_on_record</code></td><td>With <code>officials=1</code>: congressional districts with no member, and state legislative districts with none on record.</td></tr>
<tr><td><code>sources</code></td><td>Every source behind the answer: <code>id</code>, <code>name</code>, <code>publisher</code>, <code>license</code>,
<code>attribution</code>, <code>vintage</code>, <code>fetched_at</code>. Keep the attribution in anything you publish.</td></tr>
<tr><td><code>notes</code></td><td>Caveats that apply to this answer, in plain sentences.</td></tr></table>
<p>Under <code>/v1/</code> fields may be added, but are not renamed or removed. A field with nothing to hold is left
out of its entry; the lists are always present.</p>
<h2>Status codes and limits</h2>
<table class=table><tr><th>Status</th><th>Meaning</th></tr>
<tr><td>200</td><td>An answer. A point outside the US and Canada gives an empty <code>districts</code> list.</td></tr>
<tr><td>400</td><td>Something is missing or malformed; <code>error</code> says what to send.</td></tr>
<tr><td>404</td><td>The Census Geocoder found no match for the address (<code>matched</code> is false). PO boxes and new construction may not match.</td></tr>
<tr><td>429</td><td>Over the limit: {per_minute} calls a minute or {per_day:,} a day per IP address, 2 at once. Wait <code>retry_after_s</code> seconds (also in the <code>Retry-After</code> header).</td></tr>
<tr><td>502</td><td>The Census Geocoder didn't answer (<code>retry</code> is true). Try again, or geocode another way and call <code>/v1/point</code>.</td></tr></table>
<p>Every error is JSON with an <code>error</code> sentence. For more than the limits allow,
<a href="/local-officials-data">ask about bulk files and higher limits</a>.</p>
{_ocd_html()}
{_coverage_html()}
<h2>Privacy</h2>
<p>An address is sent to the U.S. Census Geocoder to find its coordinates. Boundary Atlas does not store or log the
address, the coordinates or your IP address; it counts the call. Send real addresses with POST: a GET puts the address
in the URL, where networks between you and the server can record it. <a href="/privacy">Privacy policy</a>.</p>"""


def ex_api() -> tuple[str, str]:
    body = _api_answer()
    if not body:
        return "", ""
    show = ("congressional_district", "state_house_district", "place", "council_district")
    kept = [{k: v for k, v in d.items() if k != "links"} for d in body["districts"] if d["level"] in show]
    sample = {**body, "districts": kept + [f"… {len(body['districts']) - len(kept)} more"],
              "officials": body["officials"][:2] + [f"… {max(len(body['officials']) - 2, 0)} more"],
              "sources": body["sources"][:1] + [f"… {max(len(body['sources']) - 1, 0)} more"]}
    cd = next((d for d in body["districts"] if d["level"] == "congressional_district"), {})
    html_ = (f"<p>The answer for {E(API_ADDRESS)} (Willis Tower), computed now and shortened: {len(body['districts'])} districts "
             f"and {len(body['officials'])} officials.</p>"
             f"<pre>GET /v1/point?lat={API_POINT[0]}&amp;lon={API_POINT[1]}&amp;officials=1</pre>"
             f"<pre>{E(json.dumps(sample, indent=2, ensure_ascii=False))}</pre>")
    return html_, (f"For 233 S Wacker Dr, Chicago the API returns {len(body['districts'])} districts, among them "
                   f"{cd.get('full_name') or cd.get('name', '')} ({cd.get('ocd_id', '')}), and {len(body['officials'])} officials.")


def ref_google() -> str:
    base = E(site.base_url())
    return f"""<h2>How a representativeInfoByAddress call maps to /v1/address</h2>
<p>Before:</p>
<pre>GET https://www.googleapis.com/civicinfo/v2/representatives?address=233+S+Wacker+Dr,+Chicago,+IL&amp;key=YOUR_KEY</pre>
<p>Now:</p>
<pre>curl -s {base}/v1/address \\
  -H 'content-type: application/json' \\
  -d '{{"address": "{E(API_ADDRESS)}", "officials": true}}'</pre>
<table class=table><tr><th>Google Civic Information API</th><th>Boundary Atlas</th></tr>
<tr><td><code>address</code></td><td><code>address</code>, one line, US only</td></tr>
<tr><td><code>key</code></td><td>None. Limits are per IP address</td></tr>
<tr><td><code>includeOffices</code> (on unless turned off)</td><td><code>officials=1</code> (off unless asked for)</td></tr>
<tr><td><code>levels</code>, <code>roles</code></td><td><code>levels</code> narrows the districts by atlas level (<code>congressional_district</code>, <code>council_district</code>...). There is no roles filter: filter on each official's <code>office</code></td></tr>
<tr><td><code>normalizedInput</code></td><td><code>matched_address</code> (one line), with <code>lat</code> and <code>lon</code></td></tr>
<tr><td><code>divisions</code>, an object keyed by OCD-ID</td><td><code>districts</code>, a list. Each has the atlas <code>id</code> and, where it can be given exactly, <code>ocd_id</code></td></tr>
<tr><td><code>offices[].name</code>, <code>offices[].divisionId</code></td><td>Each official's <code>office</code>, <code>ocd_id</code> and <code>district_id</code>. There are no index arrays: one entry per person</td></tr>
<tr><td><code>officials[].name</code>, <code>party</code>, <code>phones</code>, <code>urls</code>, <code>address</code></td><td><code>name</code>, <code>party</code>, <code>phone</code>, <code>links.website</code> and <code>links.contact_form</code>, <code>address</code> (one line)</td></tr>
<tr><td><code>officials[].photoUrl</code>, <code>emails</code>, <code>channels</code></td><td>Not held</td></tr>
<tr><td><code>representativeInfoByDivision</code></td><td>No HTTP call takes an OCD-ID yet. Over MCP, <code>find_officials(id=...)</code> takes an atlas id for a district, city, county or ZIP code</td></tr></table>
<p>If your code expects Google's shape, this builds the two lists it read most:</p>
<pre>const r = await fetch('{base}/v1/address', {{
  method: 'POST',
  headers: {{'content-type': 'application/json'}},
  body: JSON.stringify({{address, officials: true}})
}}).then(res => res.json());
const offices = r.officials.map((o, i) => ({{
  name: o.office, divisionId: o.ocd_id ?? o.district_id, officialIndices: [i]}}));
const officials = r.officials.map(o => ({{
  name: o.name, party: o.party, phones: o.phone ? [o.phone] : [], urls: Object.values(o.links)}}));</pre>
<p>An official whose division has no exact OCD-ID (see below) falls back to the atlas id there, so check for the
<code>ocd-division/</code> prefix if you join on it.</p>
{_ocd_html()}
{_coverage_html()}
<p>The full list of fields, status codes and limits is in the
<a href="/guides/address-to-districts-and-officials-json-api">JSON API guide</a>.</p>"""


def ex_google() -> tuple[str, str]:
    body = _api_answer()
    if not body or not body["officials"]:
        return "", ""
    rows = "".join(f"<tr><td>{E(o['office'])}</td><td>{E(o['name'])}</td><td><code>{E(o.get('ocd_id') or o['district_id'])}</code></td></tr>"
                   for o in body["officials"])
    local = [o for o in body["officials"] if o["district_id"].startswith(("us:council_district:", "us:county_district:"))]
    html_ = (f"<p>The officials <code>/v1/address</code> returns for {E(API_ADDRESS)}, computed now, with the division each one holds:</p>"
             f"<table class=table><tr><th>Office</th><th>Official</th><th>Division</th></tr>{rows}</table>")
    return html_, (f"For 233 S Wacker Dr, Chicago, /v1/address returns {len(body['officials'])} elected officials, "
                   f"{len(local)} of them city council or county board members.")


@dataclass
class Guide:
    slug: str
    title: str                # the question as people ask it
    short: str                # card title
    lede: str                 # one-paragraph answer
    who: list[str]
    prompt: str               # what to ask an agent
    steps: list[tuple[str, str]]
    caveats: list[str]
    faq: list[tuple[str, str]] = field(default_factory=list)
    example: object = None    # function -> (html, summary)
    prompt_note: str = ""     # replaces the line above the prompt (the JSON API guides are not about adding the MCP)
    reference: object = None  # function -> html placed after the steps (endpoints, curl, fields)


GUIDES = [
    Guide("zip-to-county-crosswalk", "How to convert ZIP code data to counties (or cities, or districts)",
          "ZIP to county crosswalk",
          "ZIP codes don't nest inside counties, cities or districts, so a ZIP-level count can't simply be moved to one "
          "county. Split it by population instead: Boundary Atlas gives, for every ZIP, the share of its 2020 residents in "
          "each county, city, town and congressional or legislative district. Multiply your ZIP counts by those shares "
          "and add them up by county.",
          ["Analysts rolling up customer, sales or survey data", "Health departments and researchers with ZIP-level counts",
           "Insurers and marketers who need county or city totals"],
          "Here's a CSV of counts by ZIP code. Use Boundary Atlas to split each ZIP across counties by population share "
          "and give me totals by county.",
          [("Add Boundary Atlas to your agent", "Claude, ChatGPT, Cursor or Codex: add the MCP endpoint (free, no key)."),
           ("Get the shares for each ZIP", "related_geographies(id=\"us:zcta:<ZIP>\", level=\"county\") returns each county "
            "with weight = share of the ZIP's 2020 residents. Use level=\"place\" for cities or "
            "\"congressional_district\" for districts."),
           ("Multiply and sum", "For each ZIP, multiply your count by each weight, then sum by county. Shares add to 1, "
            "so your total stays the same."),
           ("Handle missing ZIPs", "PO-box-only and single-building ZIPs have no ZCTA. Assign them by the post office's "
            "location, or report them separately.")],
          ["Population shares assume your data is spread like residents. Business addresses or rural service areas can "
           "differ.", "ZCTAs approximate USPS ZIP Codes and are fixed for the decade; USPS routes change monthly.",
           "Shares come from 2020 Census blocks."],
          [("Is this the same as the HUD-USPS ZIP crosswalk?",
            "It answers the same question with a different base: HUD weights by addresses from USPS and updates "
            "quarterly; Boundary Atlas weights by 2020 Census population and also crosses to cities, towns, precincts "
            "and the 2026 districts, through an agent.")],
          ex_zip_county),
    Guide("find-districts-by-address", "How to find the congressional and state legislative districts for an address",
          "Districts for an address",
          "Geocode the address to latitude and longitude, then check which boundaries contain that point. Boundary Atlas "
          "does the second step for every level at once: city, county, ZIP, congressional district, state senate and "
          "state house districts and voting precinct, under the maps in force for November 3, 2026. For one address, use "
          "the free lookup page; for many, let an agent loop through them.",
          ["Anyone checking their own districts", "Advocacy groups and campaigns", "CRMs that need district fields"],
          "For each address in this list, find its congressional district, state senate and state house districts and "
          "county using Boundary Atlas. Geocode with the free Census Geocoder first.",
          [("One address", "Use the lookup page: type the address and read the cards."),
           ("Geocode", "Many addresses: the free U.S. Census batch geocoder takes up to 10,000 per file and returns "
            "latitude and longitude."),
           ("Locate", "Call locate_point(lat, lon) for each point. It returns every containing area, with source and "
            "vintage. Points within ~1 km of a gap snap to the nearest shape and say so (approximate=true)."),
           ("Store the IDs", "Keep the IDs (e.g. us:congressional_district:1707) rather than names; they're stable and "
            "join to everything else in the atlas.")],
          ["This gives districts, not the names of the people elected in them.",
           "Precincts change between elections; check vintage, and confirm polling places with the county."],
          [("What congressional district is my address in?",
            "Use the free lookup at /lookup, or ask an agent with Boundary Atlas to call lookup_address, or with coordinates "
            "locate_point.")],
          ex_address),
    Guide("zip-codes-in-a-city", "How to list the ZIP codes in a city, county or congressional district",
          "ZIP codes in a city",
          "Ask for the ZIP codes linked to the city, county or district, with each ZIP's share of residents inside it. "
          "That lets you keep ZIPs that are mostly inside and drop ones that only clip the edge, which a plain list "
          "can't tell you.",
          ["Direct mail and local marketing", "Service-area and delivery planning", "Grant and program eligibility"],
          "List the ZIP codes that are at least half inside Houston, TX, with the share of each ZIP's residents in the city.",
          [("Find the ID", "search_geographies(query=\"Houston\", level=\"place\", region=\"TX\") gives us:place:4835000."),
           ("List the ZIPs", "related_geographies(id=\"us:place:4835000\", level=\"zcta\", min_weight=0.5)."),
           ("Map them", "get_boundaries(id=\"us:zcta:<ZIP>\") for each, or ask the agent for one GeoJSON file.")],
          ["Shares are of 2020 residents; a ZIP of offices or warehouses can read 0%.",
           "City boundaries are as of January 1, 2025."],
          [("How many ZIP codes are in a city?",
            "It depends on the cut-off: count every ZIP touching the city, or only ZIPs mostly inside it. Boundary Atlas "
            "gives the share for each, so you can choose.")],
          ex_zips_in_city),
    Guide("route-leads-by-territory", "How to assign leads and accounts to sales territories by city, county or district",
          "Route leads by territory",
          "Define territories as sets of counties, cities, ZIPs or districts, then place each lead's address in them: "
          "geocode the address, call locate_point, and look the result up in your territory table. Because every area "
          "has a stable ID, territories survive renames, and you can draw them as GeoJSON for the team.",
          ["Sales and revenue operations", "Field service and franchise networks", "Government relations teams"],
          "Here are our territories as lists of counties. For each new lead's address, find the county with Boundary "
          "Atlas and tell me which territory owns it.",
          [("Define territories", "List each territory's county (or city, ZIP, district) IDs, e.g. us:county:17031."),
           ("Place each lead", "lookup_address(address), or locate_point(lat, lon) if you have coordinates; read the county, city or district ID."),
           ("Assign", "Look the ID up in your territory table. Leads in unincorporated areas have no city, so county-based "
            "territories are the safest."),
           ("Show the map", "get_boundaries on each territory's counties, merged, gives a map for the team.")],
          ["ZIP-based territories are approximate: ZIPs cross county and city lines. Use the ZIP crosswalk guide to see "
           "where."],
          [], ex_address),
    Guide("map-election-results-by-precinct", "How to map election results by precinct",
          "Map results by precinct",
          "Get the precinct boundaries for the county or district, join your results on the precinct code, and colour the "
          "map. Boundary Atlas has current official precincts for about 92% of the US population (2020 Census voting "
          "districts elsewhere), each tagged with its congressional and legislative districts.",
          ["Newsrooms and data journalists", "Campaigns and party organizations", "Election researchers"],
          "Get the precincts for Essex County, NJ from Boundary Atlas as GeoJSON with their districts, join this results "
          "CSV on precinct name, and make a choropleth.",
          [("List the precincts", "list_children(id=\"us:county:<FIPS>\", level=\"precinct\") gives codes and names."),
           ("Match names", "Results feeds rarely use Census names. List the county's precincts once and match locally."),
           ("Get the shapes", "get_boundaries(id=\"us:county:<FIPS>\", children_level=\"precinct\", include_districts=True)."),
           ("Check the vintage", "Each precinct has vintage and source_id; 2020 Census voting districts are marked, so you "
            "know where lines may have moved.")],
          ["Precinct lines change between elections; confirm the file matches the election you're mapping.",
           "Some licences limit commercial reuse; data_freshness lists each source's licence."],
          [], ex_precincts),
    Guide("match-members-to-districts", "How to match members or supporters to their legislative districts",
          "Members by district",
          "Place each member's address in its congressional, state senate and state house districts, then count members "
          "per district. The 2026 maps include the mid-decade redraws, so a list matched before 2025 may be out of date.",
          ["Advocacy groups and associations", "Unions and membership organizations", "Nonprofits doing district meetings"],
          "Match each member's address to their congressional and state legislative districts with Boundary Atlas and "
          "give me member counts per district.",
          [("Geocode", "Census batch geocoder, up to 10,000 addresses a file."),
           ("Locate", "locate_point for each point; keep the district IDs."),
           ("Count", "Group by district ID. related_geographies on a district lists its counties and cities for context."),
           ("Add officials", "Boundary Atlas has districts, not legislators. Join district IDs to a legislator dataset "
            "for names.")],
          ["Redraws: AL, CA, FL, LA, NC, OH, TN, TX and UT congressional maps and MI, MN and MS legislative maps changed "
           "in 2025–26."], [], ex_address),
    Guide("map-data-by-county-or-district", "How to make a map of your data by county, city or district",
          "Map your data",
          "Get the boundaries as GeoJSON, join your numbers on the area code, and colour by value. One get_boundaries call "
          "returns every county, city, ZIP, district or precinct inside a state or county, at a detail level that fits "
          "a web map.",
          ["Dashboard and BI builders", "Reporters and researchers", "Anyone with a spreadsheet by county or district"],
          "Using Boundary Atlas, get Ohio's counties as GeoJSON at low detail and make a choropleth of this CSV by county FIPS.",
          [("Pick the level", "county, place (city), zcta, congressional_district, state_senate_district, "
            "state_house_district or precinct."),
           ("Get the shapes", "get_boundaries(id=\"us:state:<FIPS>\", children_level=\"county\", detail=\"low\"). Large "
            "sets come back as a download link that works for an hour."),
           ("Join and colour", "Join on code (FIPS for counties) and colour by value in MapLibre, Leaflet, Datawrapper, "
            "Flourish or QGIS."),
           ("Trim water", "clip_to_land (on by default) trims open water so coastal shapes look right.")],
          ["Boundaries are simplified to about 10 m: right for maps, not for surveying."], [], ex_choropleth),
    Guide("inside-city-limits", "How to tell whether an address is inside city limits",
          "Inside city limits?",
          "Locate the address and see whether it falls in an incorporated city, town or village. If it lands in a "
          "Census-designated place, or no place at all, it's unincorporated and served by the county. That decides "
          "which taxes, permits, police and services apply.",
          ["Real estate and lending", "Tax and permitting", "Local services and utilities"],
          "Is 7700 Wisconsin Ave, Bethesda, MD inside city limits? Use Boundary Atlas.",
          [("Locate", "lookup_address(address), or locate_point(lat, lon) if you have coordinates."),
           ("Read the place", "A place with extra.incorporated = true is a city, town, village or borough. false means a "
            "Census-designated place: a named community with no city government."),
           ("No place", "No place at all means an unincorporated area.")],
          ["Boundaries are Census 2025; annexations since then won't show.",
           "Some states' towns and townships also govern; check county_subdivision too."], [], ex_city_limits),
    Guide("canada-riding-by-location", "How to find the federal riding and polling division for a place in Canada",
          "Canadian ridings",
          "Check the location against Elections Canada's boundaries: Boundary Atlas returns the federal riding (2023 "
          "Representation Order), the federal polling division from the 2025 general election, the provincial district "
          "and, for most provinces, the provincial polling division.",
          ["Canadian campaigns and newsrooms", "Advocacy groups", "Researchers"],
          "Which federal riding and polling division is Toronto City Hall in? Use Boundary Atlas.",
          [("Get coordinates", "Geocode the address (any geocoder), or use the device's location."),
           ("Locate", "locate_point(lat, lon) returns province, census division and subdivision, riding, polling "
            "division and provincial district."),
           ("Map", "get_boundaries(id=\"ca:federal_electoral_district:<code>\", children_level=\"polling_division\").")],
          ["Ontario and Alberta provincial polling divisions aren't included (their terms bar commercial use)."],
          [], ex_canada),
]
GUIDES += [
    Guide("who-represents-an-address", "How to find who represents an address in Congress and the state legislature",
          "Who represents an address",
          "Place the address in its districts, then look up who holds each seat. Boundary Atlas does both: its "
          "find_officials tool returns the member of the U.S. House, both U.S. senators, and the state senator and state "
          "representative for any point, with party, phone and website. Use the free lookup page for one address.",
          ["Residents contacting their representatives", "Advocacy and constituent services", "Journalists"],
          "Who are the members of Congress and state legislators for 233 S Wacker Dr, Chicago? Use Boundary Atlas.",
          [("One address", "Use the lookup page: the officials appear as cards below the districts."),
           ("Geocode", "Many addresses: the Census batch geocoder, up to 10,000 per file."),
           ("Find officials", "find_officials(lat, lon) for each point, or find_officials(id=...) for a district, city "
            "or ZIP (with shares when the area spans districts)."),
           ("Contact", "Each official has a website and phone; members of Congress also have a contact form.")],
          ["Members of Congress listed are those serving until January 3, 2027; in states that redrew for 2026 they were "
           "elected under the previous map, and the page says so.",
           "State legislators come from Open States; a few multi-member or renamed districts have no member on record.",
           "Mayors are included for about 1,000 cities (Open States, then Wikidata). City council members and county "
           "supervisors or commissioners are included for the largest cities and counties, from each government's own "
           "district map; elsewhere the city's council page is linked where known."],
          [("Who is my representative?",
            "Type your address at /lookup: it shows your member of the U.S. House, your senators and your state "
            "legislators.")], ex_who_represents),
    Guide("find-local-government-websites", "How to find a city's or county's official website and code of ordinances",
          "City and county websites",
          "Find the place, then read its links: Boundary Atlas has the official website for more than 15,000 US cities, "
          "towns and counties (from Wikidata and the federal .gov registry, each checked to load), and links to a search "
          "for the local code of ordinances, which most places publish through a code host such as Municode, American "
          "Legal or eCode360.",
          ["Residents, contractors and businesses checking local rules", "Real estate and permitting",
           "Agents that need a place's official source"],
          "Find the official websites for Chicago and Cook County, and where Chicago publishes its municipal code.",
          [("Find the place", "search_geographies(query=\"Chicago\", level=\"place\", region=\"IL\")."),
           ("Read its links", "get_geography(id=...) includes links: the official website (source and last check)."),
           ("Find the code", "Cities and counties publish their code of ordinances through a code host; the city page "
            "links to a search for it. Always confirm against the official site."),
           ("By address", "The lookup page shows the city and county websites for any address.")],
          ["Websites come from Wikidata and the .gov registry; a few may point to a tourism or chamber site rather than "
           "the government's own. Each was checked to load when added.",
           "Code-of-ordinances links are searches: code hosts don't publish open lists, and their terms forbid copying."],
          [("Where can I read my city's ordinances?",
            "Most cities publish their code of ordinances through a host such as Municode, American Legal or eCode360, "
            "linked from the city's website. Boundary Atlas links to both the official site and a search for the code.")],
          ex_local_websites),
]
API_NOTE = "Give this to a coding agent, or make the calls below yourself:"
GUIDES += [
    Guide("address-to-districts-and-officials-json-api",
          "How to get the districts and elected officials for an address with one HTTP call (JSON API)",
          "JSON API: districts and officials by address",
          "Send a US street address to /v1/address, or a latitude and longitude to /v1/point, and get JSON back: the "
          "city, county, ZIP code, congressional district, state senate and state house districts and voting precinct "
          "that contain it, and in the listed cities and counties the city council district and county commissioner "
          "or supervisor district. Add officials=1 for the elected officials who hold those seats. It is a plain HTTP "
          "address lookup: no key, no sign-up and no MCP client.",
          ["Developers who want JSON over HTTP rather than MCP", "Civic apps, CRMs and forms that need district fields",
           "Anyone who needs elected officials by address"],
          "Write a function that POSTs {\"address\": ..., \"officials\": true} to https://boundarymcp.com/v1/address and "
          "returns the congressional district, the city council district if there is one, and each official's name and "
          "office. Handle 404 (no match) and 429 (wait Retry-After). The fields are documented at "
          "https://boundarymcp.com/guides/address-to-districts-and-officials-json-api",
          [("Send the address", "POST a JSON object with address (one line, with city and state) to /v1/address. A GET "
            "with ?address= does the same for a quick test in a browser or with curl."),
           ("Or send a point", "If you already have coordinates, call /v1/point with lat and lon. It skips the geocoder "
            "and also answers for points in Canada."),
           ("Read the districts", "Each entry in districts has an id, a level and a name, and an ocd_id where one can be "
            "given exactly. Store the id: it is stable and it is what the rest of the atlas uses."),
           ("Ask for officials", "Add officials=1 (or \"officials\": true). Each official has a name, an office, the "
            "district_id they hold, links, and the source and date behind the entry."),
           ("Handle the other answers", "404: the Census Geocoder found no match. 429: over the per-IP limit, wait "
            "Retry-After seconds. A level under not_on_file has no council or board map on file for that city or county.")],
          ["City council and county board districts are held for the listed cities and counties only; everywhere else "
           "they come back under not_on_file.",
           "Typed addresses are US only, because the U.S. Census Geocoder matches them. /v1/point takes points in Canada "
           "too. Officials are US only.",
           "Seats change after elections. Each council or board member carries the date the roster was read; confirm on "
           "the linked website.",
           "Precincts change between elections; check vintage, and confirm polling places with the county.",
           "A ZIP code alone is not an address. ZIP code pages are at /zip/<zip>."],
          [("Do I need an API key?",
            "No. The API has no key and no sign-up. Calls are limited per IP address; past the limit the answer is 429 "
            "with a Retry-After header."),
           ("Is the address stored?",
            "No. The address is sent to the U.S. Census Geocoder to find its coordinates, and Boundary Atlas does not "
            "store or log it. Send real addresses with POST, so they are not part of a URL."),
           ("Can a web page call it from the browser?",
            "Yes. Every answer carries CORS headers that allow any origin, for GET and for POST with a JSON body.")],
          ex_api, API_NOTE, ref_api),
    Guide("google-civic-representatives-api-replacement",
          "How to replace the Google Civic Information API Representatives endpoint (representativeInfoByAddress)",
          "Replace Google's representativeInfoByAddress",
          "Google turned off the Representatives endpoints of its Civic Information API, representativeInfoByAddress "
          "and representativeInfoByDivision, in April 2025. Boundary Atlas's /v1/address answers the same question, "
          "elected officials by address, as JSON over HTTP with no key: the U.S. representative and senators, the state "
          "senator and state representative, the mayor where one is held, and city council members and county board "
          "members in the listed cities and counties. Each division comes with its OCD-ID where the id can be given "
          "exactly.",
          ["Developers whose representativeInfoByAddress calls stopped working", "Civic and advocacy tools that show "
           "\"who represents me\"", "Anyone looking for city council members by address"],
          "My code called Google's representativeInfoByAddress. Replace it with a POST to "
          "https://boundarymcp.com/v1/address with {\"address\": ..., \"officials\": true}, and map the answer to the "
          "shape my code expects using the table at "
          "https://boundarymcp.com/guides/google-civic-representatives-api-replacement",
          [("Change the call", "POST {\"address\": \"...\", \"officials\": true} to /v1/address. There is no key "
            "parameter."),
           ("Read officials directly", "Google returned divisions, offices and officials joined by index arrays. Here "
            "each official is one entry with its office and the division it holds (district_id, and ocd_id where given)."),
           ("Join on OCD-ID where you need to", "States, congressional districts, most state legislative districts, "
            "counties and incorporated cities carry ocd_id. Council and county board districts carry one only where it "
            "matches the published identifiers."),
           ("Check coverage for local offices", "City council and county board members come only for the listed "
            "cities and counties. Elsewhere, link people to the city's council page, which the answer carries where held."),
           ("Keep the attribution", "The sources list names each source and its licence. Show the attribution lines "
            "in anything you publish.")],
          ["This is not a copy of Google's data. Members of Congress come from the congress-legislators dataset, state "
           "legislators and some mayors from Open States, other mayors from Wikidata, and council and county board "
           "members from an official map layer or roster (the government's own, or its state's or region's).",
           "Not held: the President and Vice President, governors and other statewide officers, judges, school boards, "
           "and county officers such as sheriffs and clerks. Photos, email addresses and social media accounts are not "
           "held either.",
           "City council members and county board members are held for the listed cities and counties, not all of them.",
           "US only."],
          [("Is there a Google Civic Information API Representatives replacement?",
            "Boundary Atlas's /v1/address returns elected officials by address as JSON with no key: members of "
            "Congress, state legislators, mayors where held, and city council members and county board members for the "
            "cities and counties it lists at /local-districts. It does not hold governors, statewide officers, judges "
            "or school boards."),
           ("Does it return OCD-IDs?",
            "Yes, as ocd_id, for states, congressional districts, counties, incorporated cities and state legislative "
            "districts outside Massachusetts and Vermont. City council and county board districts carry an OCD-ID only "
            "where the districts on file match the published identifiers; the atlas's own id is always present."),
           ("Can I look up city council members by address?",
            "Yes, in the cities whose council district maps are on file, listed at /local-districts. For other cities "
            "the answer says the level is not on file and gives the city's council page where one is held.")],
          ex_google, API_NOTE, ref_google),
]


# ---------- matching a list (bulk.py): reference, live example and the guide ----------

BATCH_EXAMPLE = [("Willis Tower", "233 S WACKER DR, CHICAGO, IL, 60606", 41.878920, -87.636602),
                 ("Seattle City Hall", "600 4TH AVE, SEATTLE, WA, 98104", 47.603310, -122.330271),
                 ("Texas State Capitol", "1100 CONGRESS AVE, AUSTIN, TX, 78701", 30.276442, -97.739754)]


def ref_batch() -> str:
    from election_atlas import bulk
    base = E(site.base_url())
    lim = bulk.limits()
    levels = ", ".join(f"<code>{lvl}</code>" for lvl, _ in bulk.CSV_LEVELS)
    return f"""<h2>Three ways in</h2>
<table class=table><tr><th>Call</th><th>Send</th><th>Get back</th></tr>
<tr><td class=text-nowrap><a href="{bulk.PAGE_PATH}">The page at {bulk.PAGE_PATH}</a></td><td>A CSV file, picked in the browser</td><td>The same file with columns added</td></tr>
<tr><td class=text-nowrap><code>POST {bulk.CSV_PATH}</code></td><td>The CSV file as the request body (<code>content-type: text/csv</code>). In the query string:
<code>address=</code> for one address column, or <code>street=</code>, <code>city=</code>, <code>state=</code> and <code>zip=</code>, each a column name from the first row or a column number counting from 1.
Left out, columns named Address, City, State and ZIP are found for you.</td><td>The same file with columns added</td></tr>
<tr><td class=text-nowrap><code>POST {bulk.JSON_PATH}</code></td><td>A JSON list of rows, or <code>{{"rows": [...], "levels": [...], "officials": true}}</code>. A row is
<code>{{"address": "..."}}</code>, or <code>street</code> with <code>city</code> and <code>state</code> or <code>zip</code>, or <code>lat</code> and <code>lon</code>. An optional <code>id</code> comes back with the row.</td><td>JSON: one answer per row, in order</td></tr>
<tr><td>All three</td><td><code>officials</code>: <code>1</code> or <code>true</code> adds the people who hold the seats.<br><code>levels</code>: comma separated, to choose the districts.
A CSV takes {levels}; without <code>levels</code> it gets the first {bulk.DEFAULT_CSV}.</td><td></td></tr></table>
<h2>curl examples</h2>
<p>A CSV file in, the matched file out:</p>
<pre>curl -s '{base}{bulk.CSV_PATH}?address=Address&amp;officials=1' \\
  -H 'content-type: text/csv' --data-binary @members.csv -o members-matched.csv</pre>
<p>With the address in separate columns, and three districts only:</p>
<pre>curl -s '{base}{bulk.CSV_PATH}?street=Street&amp;city=City&amp;state=State&amp;zip=ZIP&amp;levels=congressional_district,state_senate_district,state_house_district' \\
  -H 'content-type: text/csv' --data-binary @members.csv -o members-matched.csv</pre>
<p>JSON rows:</p>
<pre>curl -s {base}{bulk.JSON_PATH} \\
  -H 'content-type: application/json' \\
  -d '{{"officials": true, "levels": ["congressional_district", "council_district"], "rows": [
        {{"id": "m-1", "address": "{E(API_ADDRESS)}"}},
        {{"id": "m-2", "street": "600 4th Ave", "city": "Seattle", "state": "WA", "zip": "98104"}},
        {{"id": "m-3", "lat": 30.276442, "lon": -97.739754}}]}}'</pre>
<h2>The JSON answer</h2>
<table class=table><tr><th>Field</th><th>What it holds</th></tr>
<tr><td><code>results</code></td><td>One entry per row, in the order sent: <code>index</code>, your <code>id</code>, <code>status</code>, and for a matched row
everything <a href="/guides/address-to-districts-and-officials-json-api">/v1/address</a> returns (<code>matched_address</code>, <code>lat</code>, <code>lon</code>, <code>districts</code>, <code>officials</code>...).
A row that was not matched has an <code>error</code> sentence.</td></tr>
<tr><td><code>status</code></td><td><code>matched</code>; <code>no_match</code> (the geocoder found no address, or more than one equally good one);
<code>bad_input</code> (nothing usable in the row); <code>error</code> (the geocoder didn't answer: send the row again).</td></tr>
<tr><td><code>match_type</code></td><td><code>exact</code> or <code>non_exact</code>, on rows that went through the Census batch geocoder. Check <code>matched_address</code> on a <code>non_exact</code> row.</td></tr>
<tr><td><code>summary</code></td><td>After the rows: how many there were and how many had each status.</td></tr>
<tr><td><code>sources</code>, <code>notes</code></td><td>After the rows, once for the whole answer. Keep the attribution in anything you publish.</td></tr></table>
<p>The answer is sent as the rows are finished, so <code>summary</code> comes last.</p>
<h2>The columns added to a CSV</h2>
<table class=table><tr><th>Column</th><th>What it holds</th></tr>
<tr><td><code>match_status</code>, <code>match_note</code></td><td>The row's status, and why it was not matched or that the match is close but not exact.</td></tr>
<tr><td><code>matched_address</code>, <code>lat</code>, <code>lon</code></td><td>The address as the U.S. Census Geocoder matched it, and its coordinates.</td></tr>
<tr><td><code>&lt;level&gt;_name</code>, <code>&lt;level&gt;_id</code></td><td>For each level asked for: the district's name (<code>IL-07</code>, <code>Cook County</code>, <code>Ward 42</code>) and its atlas id (<code>us:congressional_district:1707</code>).</td></tr>
<tr><td><code>&lt;level&gt;_official</code>, <code>&lt;level&gt;_office</code></td><td>With <code>officials=1</code>: who holds the seat, and the office. Several holders (two U.S. senators on <code>state</code>, a multi-member district) are separated by semicolons. The mayor is on <code>place</code>.</td></tr></table>
<p>Your own columns come back exactly as sent, in the same order, with the new ones after them. Rows keep their order;
blank lines are dropped. The file needs a first row of column names. It can be UTF-8 or Windows-1252, and separated by
commas, semicolons or tabs. A cell added here that begins with =, +, - or @ gets a leading apostrophe, so a
spreadsheet shows it as text; your own cells are not changed.</p>
<h2>Status codes and limits</h2>
<table class=table><tr><th>Status</th><th>Meaning</th></tr>
<tr><td>200</td><td>The list was matched. Each row carries its own status.</td></tr>
<tr><td>400</td><td>The request could not be read: not JSON, not CSV, or an address column that is not in the file. <code>error</code> says what to send.</td></tr>
<tr><td>413</td><td>More than {lim['rows_per_request']:,} rows or {lim['bytes_per_request']:,} bytes in one request. Split the list.</td></tr>
<tr><td>429</td><td>Over a limit for one IP address: {lim['rows_per_day']:,} rows in 24 hours, {lim['requests_per_minute']} requests a minute, {lim['requests_per_day']:,} requests a day, one request at a time.
Wait <code>retry_after_s</code> seconds (also in the <code>Retry-After</code> header).</td></tr>
<tr><td>503</td><td>Other lists are being matched. Try again in a minute.</td></tr></table>
<p>Send the parts of a long list one after another. A full request takes a few minutes: lists of
{bulk.setting('BATCH_GEOCODER_MIN'):,} addresses or more are geocoded by the Census Bureau's batch geocoder, shorter
ones an address at a time. For lists larger than the limits allow,
<a href="{bulk.MORE_PATH}">ask about bulk files and higher limits</a>.</p>
<h2>Privacy</h2>
<p>A list is held in memory while it is matched and dropped when the answer has been sent. It is not stored, logged
or cached. Each row's address, and nothing else from the row, is sent to the U.S. Census Geocoder to find its
coordinates. Boundary Atlas counts that a list was matched and how many rows it had. <a href="/privacy">Privacy policy</a>.</p>"""


def ex_batch() -> tuple[str, str]:
    """Three public buildings through the matcher's own row code, from the coordinates the Census Geocoder gives
    for them (no call is made to draw the page)."""
    from election_atlas import bulk
    levels = ["congressional_district", "state_senate_district", "county", "place", "council_district"]
    added = bulk.added_columns(levels, True, [])
    keep = [i for i, n in enumerate(added) if n not in ("match_note", "lat", "lon") and not n.endswith("_id")]
    rows = []
    for n, (label, matched, lat, lon) in enumerate(BATCH_EXAMPLE):
        m = bulk._finish({"index": n, "line": matched, "fields": (matched, "", "", "")},
                         {"matched_address": matched, "lat": lat, "lon": lon}, levels + ["county_subdivision"], True)
        if m["status"] != "matched":
            return "", ""
        cells = bulk.csv_cells(m, levels, True, len(added))
        rows.append((label, [cells[i] for i in keep]))
    head = "".join(f"<th>{E(added[i])}</th>" for i in keep)
    body = "".join(f"<tr><td>{E(label)}</td>" + "".join(f"<td>{E(c)}</td>" for c in cells) + "</tr>" for label, cells in rows)
    first = dict(zip([added[i] for i in keep], rows[0][1]))
    html_ = (f"<p>Three public buildings as rows of a list, matched now with officials and five levels (the id columns, "
             f"<code>match_note</code>, <code>lat</code> and <code>lon</code> are left out to fit):</p>"
             f"<div class=table-responsive><table class=\"table table-sm small\"><tr><th>Your columns</th>{head}</tr>{body}</table></div>")
    return html_, (f"For example, the row for 233 S Wacker Dr, Chicago comes back with congressional district "
                   f"{first.get('congressional_district_name', '')}, held by {first.get('congressional_district_official', '')}.")


GUIDES += [
    Guide("match-address-list-to-districts-and-officials",
          "How to match a list of addresses to legislative districts and elected officials",
          "Match an address list to districts and officials",
          "Send the whole list at once. Upload a CSV file at /match, or POST it to /v1/batch.csv, and get the same file "
          "back with columns added: each address's congressional district, state senate and state house districts, "
          "county, city and voting precinct, and in the listed cities and counties its city council and county board "
          "district. Ask for officials and each row also names who holds those seats. Code that wants JSON can POST "
          "the rows to /v1/batch.",
          ["Associations, unions and advocacy groups tagging members or supporters with their legislators",
           "Government-relations and campaign teams sorting a contact list by district",
           "Developers who would otherwise call /v1/address in a loop"],
          "Write a script that POSTs members.csv to https://boundarymcp.com/v1/batch.csv?address=Address&officials=1 "
          "with content type text/csv and saves the answer as members-matched.csv. If the file has more rows than one "
          "request takes, split it and send one part at a time. On 429 wait Retry-After seconds. The columns and "
          "limits are documented at https://boundarymcp.com/guides/match-address-list-to-districts-and-officials",
          [("Check the list", "One row per address, under a first row of column names. The address can sit in one "
            "column, or be split into street, city, state and ZIP code."),
           ("Upload it at /match", "Pick the file, say which columns hold the address, tick the districts you want and "
            "whether to add officials. The matched file downloads when it is done."),
           ("Or send it from code", "POST the file as the request body to /v1/batch.csv and name the address columns in "
            "the query string. For JSON, POST the rows to /v1/batch and read one answer per row."),
           ("Read each row's status", "matched, no_match, bad_input or error. A no_match row usually needs a ZIP code, "
            "a corrected street name, or a street address in place of a PO box."),
           ("Split longer lists", "One request takes a limited number of rows (see the limits below). Send the parts "
            "one after another, not at the same time.")],
          ["Addresses are matched by the U.S. Census Geocoder, so US addresses only. JSON rows with lat and lon are "
           "located directly, and those also work in Canada.",
           "Longer lists go through the Census batch geocoder, which also accepts close matches. Those rows say so "
           "(match_note in a CSV, match_type in JSON): check matched_address.",
           "City council and county board districts are held for the listed cities and counties only. Elsewhere "
           "those cells are empty.",
           "Seats change after elections, and precincts change between them. Check a sample of rows before you rely "
           "on a matched list.",
           "An AI agent with Boundary Atlas added can call match_addresses with up to 50 rows at a time."],
          [("Is my list stored?",
            "No. The list is held in memory while it is matched and dropped when the answer has been sent. It is not "
            "stored, logged or cached. Only each row's address is sent to the U.S. Census Geocoder; ids and other "
            "columns never leave the server."),
           ("What happens to the other columns in my CSV?",
            "They come back exactly as you sent them, in the same order, with the new columns after them. They are "
            "not read."),
           ("What if my list is longer than the limit?",
            "Split it and send the parts one after another, within the daily row limit. For lists larger than that, "
            "ask on the data page at /local-officials-data.")],
          ex_batch, API_NOTE, ref_batch),
]
BY_SLUG = {g.slug: g for g in GUIDES}


@functools.lru_cache(maxsize=64)
def guide_page(slug: str) -> str | None:
    g = BY_SLUG.get(slug)
    if not g:
        return None
    base = site.base_url()
    try:
        ex_html, ex_summary = g.example() if g.example else ("", "")
    except Exception:   # never fail the page because an example query did
        ex_html, ex_summary = "", ""
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Guides", "/guides"), (g.short, None)])
    steps = "".join(f"<li><b>{E(t)}.</b> {E(d)}</li>" for t, d in g.steps)
    who = "".join(f"<li>{E(w)}</li>" for w in g.who)
    caveats = "".join(f"<li>{E(c)}</li>" for c in g.caveats)
    faq = "".join(f"<details><summary>{E(q)}</summary><p>{E(a)}</p></details>" for q, a in g.faq)
    others = "".join(f'<li><a href="/guides/{o.slug}">{E(o.title)}</a></li>' for o in GUIDES if o.slug != g.slug)
    note = E(g.prompt_note) if g.prompt_note else ('With Boundary Atlas added to Claude, ChatGPT, Cursor or Codex (free, no key;\n'
                                                   '<a href="/#connect">how</a>):')
    try:
        reference = g.reference() if g.reference else ""
    except Exception:   # as with the example: a failed query never fails the page
        reference = ""
    body = f"""{c_html}<h1>{E(g.title)}</h1><p class=lead>{E(g.lede)}</p>
<h2>Who this is for</h2><ul>{who}</ul>
<h2>Ask your agent</h2><p class=note>{note}</p><pre>{E(g.prompt)}</pre>
<h2>Step by step</h2><ol>{steps}</ol>
{reference}
{f'<h2>Live example</h2>{ex_html}' if ex_html else ''}
<h2>Things to know</h2><ul>{caveats}</ul>
{f'<h2>Questions</h2>{faq}' if faq else ''}
<h2>More guides</h2><ul>{others}</ul>"""
    css = "<style>ol li,ul li{margin:6px 0}</style>"
    ld = [c_ld,
          {"@type": "HowTo", "name": g.title, "description": g.lede, "url": f"{base}/guides/{g.slug}",
           "step": [{"@type": "HowToStep", "position": i + 1, "name": t, "text": d} for i, (t, d) in enumerate(g.steps)]}]
    faqs = list(g.faq) + ([(g.title.replace("How to", "How do I").rstrip(".") + "?", g.lede + (" " + ex_summary if ex_summary else ""))])
    ld.append(pages.faq_ld(faqs))
    return pages.layout(f"{g.title} | Boundary Atlas", g.lede[:300], f"/guides/{g.slug}", css + body, ld)


def guides_index() -> str:
    cards = "".join(f'<a class="list-group-item list-group-item-action" href="/guides/{g.slug}"><div class=fw-semibold>{E(g.short)}</div><div class=note>{E(g.title)}</div></a>'
                    for g in GUIDES)
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Guides", None)])
    body = f"""{c_html}<h1>Guides: what you can do with Boundary Atlas</h1>
<p class=lead>Step-by-step guides for the common jobs: crosswalking ZIP data, finding districts for addresses, listing
the ZIPs in a city, routing by territory, mapping results by precinct, and more. Each has the prompt to give your AI
agent, the calls underneath, and a live example.</p>
<div class=list-group>{cards}</div>"""
    css = ""
    ld = [c_ld, {"@type": "ItemList", "itemListElement": [
        {"@type": "ListItem", "position": i + 1, "url": f"{site.base_url()}/guides/{g.slug}", "name": g.title}
        for i, g in enumerate(GUIDES)]}]
    return pages.layout("Guides: ZIP crosswalks, districts by address, precinct maps | Boundary Atlas",
                        "Step-by-step guides for using Boundary Atlas: ZIP to county crosswalks, districts for an address, "
                        "ZIP codes in a city, territories, precinct maps and more.", "/guides", css + body, ld)


def register(mcp) -> None:
    @mcp.custom_route("/guides", methods=["GET"])
    async def index(request: Request) -> Response:
        return HTMLResponse(guides_index(), headers={"Cache-Control": "public, max-age=3600"})

    @mcp.custom_route("/guides/{slug}", methods=["GET"])
    async def guide(request: Request) -> Response:
        page = guide_page(request.path_params["slug"].lower())
        if page is None:
            return pages.not_found("No such guide. See the list of guides.")
        return HTMLResponse(page, headers={"Cache-Control": "public, max-age=3600"})
