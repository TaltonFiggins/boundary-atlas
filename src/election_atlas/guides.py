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
    table = "".join(f"<tr><td>{E(n)}</td><td class=n>{pages.pct(w)}</td><td class=n>{round(1000 * w):,}</td></tr>" for n, w in items)
    html_ = (f"<p>ZIP <a href=\"/zip/{code}\">{code}</a> ({pop:,} residents) is split across {len(items)} counties. "
             f"A count of 1,000 recorded for this ZIP splits like this:</p><table><tr><th>County</th>"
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
    html_ = (f"<p>233 S Wacker Dr, Chicago (Willis Tower), at {lat}, {lon}:</p><table><tr><th>Level</th><th>Result</th></tr>{rows}</table>"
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
    html_ = ("<table><tr><th>Point</th><th>Place</th><th>Status</th></tr>" + "".join(rows) + "</table>"
             "<pre>locate_point(lat=38.9847, lon=-77.0947)   # Bethesda: a Census-designated place, not a city</pre>")
    return html_, "Bethesda, MD is a Census-designated place (unincorporated); Beverly Hills, CA is an incorporated city."


def ex_canada() -> tuple[str, str]:
    from election_atlas import lookup
    d = lookup.describe(43.6532, -79.3832)   # Toronto City Hall
    rows = "".join(f"<tr><td>{E(i['label'])}</td><td>{E(i['name'])}</td></tr>" for i in d["items"])
    riding = next((i["name"] for i in d["items"] if i["label"] == "Federal riding"), "")
    html_ = (f"<p>Toronto City Hall (43.6532, -79.3832):</p><table><tr><th>Level</th><th>Result</th></tr>{rows}</table>"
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
    html_ = (f"<p>233 S Wacker Dr, Chicago:</p><table><tr><th>Office</th><th>Name</th><th>Party</th></tr>{rows}</table>"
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
    return (f"<table><tr><th>Government</th><th>Official website</th></tr>{rows}</table>"
            "<pre>get_geography(id=\"us:place:1714000\")   # links: official website</pre>",
            "Official websites for 15,000+ US cities, towns and counties, each checked to load.")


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
    body = f"""{c_html}<h1>{E(g.title)}</h1><p class=answer>{E(g.lede)}</p>
<h2>Who this is for</h2><ul>{who}</ul>
<h2>Ask your agent</h2><p class=note>With Boundary Atlas added to Claude, ChatGPT, Cursor or Codex (free, no key;
<a href="/#connect">how</a>):</p><pre>{E(g.prompt)}</pre>
<h2>Step by step</h2><ol>{steps}</ol>
{f'<h2>Live example</h2>{ex_html}' if ex_html else ''}
<h2>Things to know</h2><ul>{caveats}</ul>
{f'<h2>Questions</h2>{faq}' if faq else ''}
<h2>More guides</h2><ul>{others}</ul>"""
    css = "<style>details{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:8px 0}summary{cursor:pointer;font-weight:600}ol li,ul li{margin:6px 0}</style>"
    ld = [c_ld,
          {"@type": "HowTo", "name": g.title, "description": g.lede, "url": f"{base}/guides/{g.slug}",
           "step": [{"@type": "HowToStep", "position": i + 1, "name": t, "text": d} for i, (t, d) in enumerate(g.steps)]}]
    faqs = list(g.faq) + ([(g.title.replace("How to", "How do I").rstrip(".") + "?", g.lede + (" " + ex_summary if ex_summary else ""))])
    ld.append(pages.faq_ld(faqs))
    return pages.layout(f"{g.title} | Boundary Atlas", g.lede[:300], f"/guides/{g.slug}", css + body, ld)


def guides_index() -> str:
    cards = "".join(f'<li><a href="/guides/{g.slug}"><b>{E(g.short)}</b></a><br><span class=note>{E(g.title)}</span></li>'
                    for g in GUIDES)
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Guides", None)])
    body = f"""{c_html}<h1>Guides: what you can do with Boundary Atlas</h1>
<p class=answer>Step-by-step guides for the common jobs: crosswalking ZIP data, finding districts for addresses, listing
the ZIPs in a city, routing by territory, mapping results by precinct, and more. Each has the prompt to give your AI
agent, the calls underneath, and a live example.</p>
<ul class=guide-list>{cards}</ul>"""
    css = "<style>.guide-list{list-style:none;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}.guide-list li{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}</style>"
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
