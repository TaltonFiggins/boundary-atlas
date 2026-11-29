"""/compare: Boundary Atlas next to the other ways to get districts, ZIP crosswalks and boundaries.

Facts come from each product's own pages, read on CHECKED (sources linked per row). Be fair: say where others are the
better choice. Update the date and rows when re-checking.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from election_atlas import pages, site

E = pages.E
CHECKED = "November 6, 2026"
Y, N = "Yes", "No"

# name, what it is, precincts, population-weighted crosswalk, GeoJSON boundaries, Canada, MCP access, published price,
# better for, source URL
ROWS = [
    ("Boundary Atlas", "MCP server + site: cities, ZIPs, counties, towns, districts, precincts, Canadian ridings",
     "Yes, current official files for ~92% of the US", "Yes (2020 population)", Y, "Yes: ridings, polling divisions, provincial districts",
     "Yes, remote, no key", "Free (60 requests/min per IP)", "Agents that need lookups, crosswalks and maps together", "/"),
    ("U.S. Census Geocoder", "Free address and coordinate lookup to Census geographies, including 120th Congress and 2026 state legislative districts",
     N, N, N, N, "Community wrappers", "Free", "Geocoding addresses; official Census answers; tracts and blocks",
     "https://geocoding.geo.census.gov/geocoder/Geocoding_Services_API.html"),
    ("Census TIGER/Line files", "Raw shapefiles for every Census geography, including 2026 congressional districts",
     N, N, "No (shapefile, geodatabase)", N, "Community wrappers", "Free", "Complete official geometry: tracts, school districts, metros",
     "https://www.census.gov/geographies/mapping-files/time-series/geo/tiger-line-file.html"),
    ("HUD-USPS ZIP crosswalk", "Quarterly files mapping USPS ZIPs to tracts, counties, metros and congressional districts",
     N, "Address-based ratios (not population)", N, N, N, "Free (account and token)", "Real USPS ZIPs, updated quarterly",
     "https://www.huduser.gov/portal/datasets/usps_crosswalk.html"),
    ("Cicero (Melissa)", "Paid API: districts and elected officials, including local, school and judicial",
     "Not listed", "ZIP-to-district files (custom quote)", "No (map images)", Y, "None found", "$298 for 5,000 credits up to $8,848 for 1M",
     "Elected officials' names and local districts", "https://www.cicerodata.com/pricing/"),
    ("Geocodio", "Geocoding with congressional and legislative district appends, incl. 120th Congress maps",
     "Not listed", N, "Not listed", "Yes: federal and provincial ridings", "Third-party wrappers", "2,500 lookups/day free, then paid",
     "Geocoding addresses with district fields in one call", "https://www.geocod.io/pricing/"),
    ("zip-codes.com", "ZIP and postal-code database and API with district fields; official remote MCP server",
     N, "Radius overlap only", "Not stated", "Yes: postal codes", "Yes, remote, keyless demo", "2,500 credits/day free; $49–$499/month",
     "USPS ZIP attributes, school districts", "https://www.zip-codes.com/api/pricing"),
    ("Smarty", "Address validation and geocoding with congressional district",
     N, N, N, N, "Yes, first-party (needs an account)", "From $125/month", "Validating and standardizing addresses",
     "https://www.smarty.com/integrations/mcp-server"),
    ("Open States / Represent", "Legislators by location (US states); Canadian representatives and ward boundaries",
     N, "Represent: postal-code concordances", "Represent: yes", "Represent: yes", "Community servers", "Free tiers",
     "Who represents a location (names, contacts)", "https://docs.openstates.org/api-v3/"),
]
COLS = ["", "What it is", "Precincts", "Population-weighted crosswalk", "GeoJSON boundaries", "Canada", "MCP access",
        "Published price", "Best for"]

USE_SOMETHING_ELSE = [
    ("You need elected officials' names", "Cicero, Open States (US state legislators) or Represent (Canada). Boundary "
     "Atlas has districts, not people."),
    ("You need to geocode addresses", "The Census Geocoder (free) or Geocodio. Boundary Atlas uses the Census Geocoder "
     "for its own address lookup."),
    ("You need real USPS ZIPs, updated quarterly", "The HUD-USPS crosswalk. Boundary Atlas uses Census ZCTAs, which "
     "approximate ZIPs and are fixed for the decade."),
    ("You need tracts, school districts or metro areas", "TIGER/Line files, the Census Geocoder or zip-codes.com. "
     "Boundary Atlas doesn't have those yet."),
    ("You need a contract or SLA", "A paid provider. Boundary Atlas is free and best-effort."),
]

FAQ = [
    ("Is there a free alternative to Cicero for district lookups?",
     "For districts (not officials), yes: the Census Geocoder returns the 2026 congressional and state legislative "
     "districts for an address, and Boundary Atlas adds precincts, cities, population-weighted ZIP crosswalks, GeoJSON "
     "and Canada through a free MCP server. For officials' names, use Open States or Represent."),
    ("What replaced the Google Civic Information API's representatives lookup?",
     "Google announced the shutdown of its representatives endpoint in 2024, effective April 2025. For districts, use "
     "the Census Geocoder or Boundary Atlas; for elected officials, Open States, Represent (Canada) or Cicero."),
    ("Census Geocoder or Boundary Atlas?",
     "Use the Census Geocoder to turn an address into coordinates and official Census geographies. Use Boundary Atlas "
     "when you also need precincts, cities with shares, ZIP crosswalks, polygons or Canada, or want an agent to do it "
     "over MCP."),
    ("HUD crosswalk or Boundary Atlas for ZIP to county?",
     "HUD weights by USPS addresses and uses real ZIPs, updated quarterly. Boundary Atlas weights by 2020 population, "
     "uses Census ZCTAs, and also crosses to cities, towns, precincts and the 2026 districts. For business addresses, "
     "HUD's business ratio may fit better."),
]


def page_html() -> str:
    base = site.base_url()
    head = "".join(f"<th>{E(c)}</th>" for c in COLS)
    body_rows = []
    for r in ROWS:
        name, *vals, src = r
        link = src if src.startswith("http") else None
        cells = "".join(f"<td>{E(v)}</td>" for v in vals)
        nm = f'<a href="{E(link)}" rel="nofollow noopener" target=_blank>{E(name)}</a>' if link else f"<b>{E(name)}</b>"
        body_rows.append(f"<tr{' class=us' if not link else ''}><th>{nm}</th>{cells}</tr>")
    other = "".join(f"<li><b>{E(a)}:</b> {E(b)}</li>" for a, b in USE_SOMETHING_ELSE)
    faq = "".join(f"<details><summary>{E(q)}</summary><p>{E(a)}</p></details>" for q, a in FAQ)
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Compare", None)])
    body = f"""{c_html}<h1>Boundary Atlas compared: Census Geocoder, HUD crosswalk, Cicero, Geocodio and others</h1>
<p class=answer>Boundary Atlas is the only one of these that combines current voting precincts, population-weighted
crosswalks between ZIPs, cities, counties and districts, GeoJSON boundaries and Canada, through a free MCP server with no
key. The others are better for some jobs: elected officials' names (Cicero, Open States), geocoding (Census Geocoder,
Geocodio) and real USPS ZIPs (HUD).</p>
<div class=tablewrap><table class=cmp><tr>{head}</tr>{''.join(body_rows)}</table></div>
<p class=note>From each product's own pages, checked {E(CHECKED)}. Prices and features change; follow the links for
current terms. Spot an error? It'll be fixed.</p>
<h2>When to use something else</h2><ul>{other}</ul>
<h2>Questions</h2>{faq}"""
    css = """<style>.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px}.cmp{min-width:1100px;border:0;font-size:14px}
.cmp th,.cmp td{vertical-align:top}.cmp tr.us{background:#eef3ff}.cmp tr th{background:var(--soft);color:var(--ink);font-size:13px}
.cmp tr th:first-child{position:sticky;left:0;background:var(--panel);min-width:140px}.cmp tr.us th:first-child{background:#eef3ff}
details{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:8px 0}summary{cursor:pointer;font-weight:600}
ul li{margin:6px 0}</style>"""
    ld = [c_ld, pages.faq_ld(FAQ)]
    return pages.layout("Boundary Atlas vs Census Geocoder, HUD ZIP crosswalk, Cicero, Geocodio and zip-codes.com",
                        "How Boundary Atlas compares with the Census Geocoder, TIGER/Line, the HUD-USPS ZIP crosswalk, Cicero, "
                        "Geocodio, zip-codes.com, Smarty and Open States, and when to use each.",
                        "/compare", css + body, ld)


def register(mcp) -> None:
    @mcp.custom_route("/compare", methods=["GET"])
    async def compare(request: Request) -> Response:
        return HTMLResponse(page_html(), headers={"Cache-Control": "public, max-age=3600"})
