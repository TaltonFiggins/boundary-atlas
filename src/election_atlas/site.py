"""The public site around the MCP server: a crawlable home page, agent instructions and crawler files.

  /                 home page: what it is, live coverage counts, how to connect, example prompts, tools, FAQ, with
                    JSON-LD (WebSite, SoftwareApplication, Dataset, FAQPage) and Open Graph tags
  /llms.txt         short index for agents (llmstxt.org format)
  /llms-full.txt    everything an agent needs: usage guide, every tool with its parameters, IDs, limits, attribution
  /robots.txt       crawl everything human-readable (AI crawlers named and welcome); keep APIs out
  /sitemap.xml
  /og.jpg           share image

Text is generated from the server's own tool descriptions and the database, so it can't drift from what /mcp does.
"""

from __future__ import annotations

import html
import inspect
import json
import os
import threading
from importlib import resources

from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response

TOOLS = ("search_geographies", "lookup_address", "get_geography", "list_children", "list_geographies",
         "related_geographies", "find_officials", "locate_point", "get_boundaries", "nearest_geographies", "data_freshness", "coverage_summary")
REPO = "https://github.com/TaltonFiggins/boundary-atlas"

# What people ask an assistant, answered from what the atlas actually holds. Shown on the page and as FAQPage JSON-LD.
FAQ = [
    ("Is there an MCP server for US boundaries like cities, ZIP codes, counties and districts?",
     "Yes. Boundary Atlas is a free MCP server of US and Canadian boundaries: cities and towns, ZIP codes, counties, "
     "towns and townships, congressional and state legislative districts, and voting precincts, plus Canadian "
     "provinces, ridings and polling divisions. Add {mcp} to Claude, ChatGPT, Cursor or Codex; no key or sign-up."),
    ("What city, county and congressional district is an address in?",
     "Call lookup_address with the street address: it matches the address with the free U.S. Census Geocoder, then "
     "returns the city, county, town, ZIP code, congressional and state legislative districts and voting precinct "
     "containing it, and the people who represent it if asked. With coordinates, or in Canada, call locate_point."),
    ("What county or city is a ZIP code in?",
     "Often more than one: ZIP codes cross county lines and city limits (90210 is mostly Beverly Hills and partly Los "
     "Angeles). related_geographies on a ZIP (for example us:zcta:90210) returns every city, county and town it "
     "overlaps with each one's share of the ZIP's 2020 population, so you can split ZIP-level data correctly."),
    ("How do I find which congressional district a ZIP code is in?",
     "Many ZIP codes span more than one district, so a single answer is often wrong. Ask Boundary Atlas for the ZIP: "
     "related_geographies returns every congressional, state senate and state house district it overlaps with each "
     "one's share of the ZIP's residents, and get_boundaries draws them."),
    ("Which ZIP codes are in a city, county or district?",
     "Call related_geographies on the city, county or district with level='zcta'. Each ZIP comes with the share of its "
     "residents inside, so ZIPs that only clip the edge are easy to drop."),
    ("Where can I get GeoJSON boundaries for cities, counties, districts or precincts?",
     "get_boundaries returns GeoJSON for any single area, or everything at one level inside another: every city in a "
     "state, every precinct in a county or district, every county in a state. Three detail levels; water can be "
     "trimmed. Large sets come back as a download link."),
    ("Who is my city council member or county supervisor?",
     "For over 1,000 US cities and towns and about 850 counties, lookup_address and locate_point also return the city council district "
     "or ward and the county board district for an address, and find_officials names the member where the roster "
     "is on file. The district lines come from an official GIS layer (the city's or county's own, or its state's), "
     "read on the date shown; coverage keeps growing, "
     "and a place with no map on file (or a council elected at large) says so instead of guessing."),
    ("How current are the precincts and district maps?",
     "Precincts are current official files for about 92% of the US population (statewide files in 34 states and DC, "
     "plus 437 county, town and municipio sources), with 2020 Census voting districts elsewhere. Districts are the "
     "maps in force for the November 3, 2026 election, including the 2025–26 mid-decade redraws."),
    ("Are ZIP codes the same as ZCTAs?",
     "Not quite. ZIP Code Tabulation Areas are the Census Bureau's approximation of USPS ZIP Codes, built from 2020 "
     "blocks. PO-box-only and single-building ZIPs have none, and a mailing address's ZIP can differ from the ZCTA its "
     "location falls in. Boundary Atlas uses ZCTAs and says so."),
    ("Does it cover Canada?",
     "Yes: provinces, census divisions and subdivisions, the 343 federal ridings (2023 Representation Order), federal "
     "polling divisions from the 2025 general election, provincial electoral districts, and provincial polling "
     "divisions for most provinces."),
    ("Where does the data come from?",
     "Every record carries its source, licence, vintage and last update, and data_freshness lists each source with its "
     "refresh history. Sources include the U.S. Census Bureau (TIGER/Line and the 2020 Census; public domain), state "
     "and county election offices, Elections Canada and Statistics Canada. Keep their attribution in anything you "
     "publish."),
    ("Is it free?",
     "Yes. The hosted server needs no key. It is rate-limited per IP address ({per_minute} requests a minute, "
     "{per_day} a day) so it stays fast for everyone."),
]

USES = [   # (title, text, guide slug)
    ("Route by place", "Assign leads, accounts, service areas or field teams by city, county or district.", "route-leads-by-territory"),
    ("Join ZIP-level data", "Roll ZIP data up to cities, counties or districts with population weights: a ZIP crosswalk "
                            "that stays current.", "zip-to-county-crosswalk"),
    ("Who represents an address", "Members of Congress, state legislators and, in the largest cities and counties, the "
                                  "city council member and county supervisor for any address, with their districts "
                                  "and the voting precinct.",
     "who-represents-an-address"),
    ("Local government", "Official websites for 15,000+ cities, towns and counties, and where to find the local code "
                         "of ordinances.", "find-local-government-websites"),
    ("Draw maps", "GeoJSON for any city, county, district, ZIP or precinct, for dashboards, reports and apps.",
     "map-data-by-county-or-district"),
    ("Elections and civic data", "Current precincts for about 92% of the US, the 2026 district maps, and Canada's "
                                 "ridings and polling divisions.", "map-election-results-by-precinct"),
]

EXAMPLES = [
    "What city, county and congressional district is 233 S Wacker Dr, Chicago in?",
    "Which cities and counties does ZIP 90210 cover, and in what shares?",
    "Roll this CSV of ZIP-level sales up to counties using population weights.",
    "Which congressional districts does Houston span, and what share of residents is in each?",
    "Map every city in Ohio, and every precinct in Essex County, NJ, coloured by congressional district.",
    "List the ZIP codes in Austin, TX and the federal ridings in Toronto.",
]

LEVEL_LABELS = [
    ("US", "place", "cities and towns"), ("US", "zcta", "ZIP codes (ZCTAs)"), ("US", "county", "counties"),
    ("US", "county_subdivision", "towns and townships"), ("US", "congressional_district", "congressional districts"),
    ("US", "state_senate_district", "state senate districts"), ("US", "state_house_district", "state house districts"),
    ("US", "council_district", "city council districts"), ("US", "county_district", "county board districts"),
    ("US", "precinct", "voting precincts"),
    ("CA", "federal_electoral_district", "Canadian federal ridings"), ("CA", "polling_division", "federal polling divisions"),
    ("CA", "provincial_electoral_district", "provincial districts"),
]


def _guides():
    from election_atlas import guides
    return guides.GUIDES


def _server():
    from election_atlas import server
    return server


def base_url() -> str:
    return os.environ.get("PUBLIC_URL", "").rstrip("/") or "https://YOUR-HOST"


_COUNTS: dict | None = None
_COUNTS_LOCK = threading.Lock()


def counts() -> dict[tuple[str, str], int]:
    """Rows per (country, level), read once per process."""
    global _COUNTS
    with _COUNTS_LOCK:
        if _COUNTS is None:
            try:
                _COUNTS = {(c, lvl): n for c, lvl, n in _server().db().execute(
                    "SELECT country, level, COUNT(*) FROM geographies GROUP BY country, level")}
            except Exception:
                return {}
        return _COUNTS


def _tool_doc(name: str, full: bool = False) -> str:
    doc = inspect.getdoc(getattr(_server(), name)) or ""
    return doc if full else " ".join(doc.split("\n\n")[0].split())


def _limits() -> tuple[int, int]:
    return _server().MCP_LIMITER.limits()


def connect_lines(mcp: str) -> list[tuple[str, str]]:
    return [
        ("Claude Code", f"claude mcp add --transport http boundary-atlas {mcp}"),
        ("Cursor (~/.cursor/mcp.json)", json.dumps({"mcpServers": {"boundary-atlas": {"url": mcp}}})),
        ("Codex (~/.codex/config.toml)", f'[mcp_servers.boundary-atlas]\nurl = "{mcp}"'),
        ("Claude app (claude.ai or desktop)", f"Settings → Connectors → Add custom connector → {mcp}"),
        ("ChatGPT (developer mode)", f"Add a custom connector: URL {mcp}, no authentication"),
    ]


# ---------- agent files ----------

def llms_txt() -> str:
    base = base_url()
    mcp = f"{base}/mcp"
    per_minute, per_day = _limits()
    tools = "\n".join(f"- `{n}`: {_tool_doc(n)}" for n in TOOLS)
    donate = os.environ.get("DONATE_URL", "")
    return f"""# Boundary Atlas

> Free MCP server of US and Canadian boundaries: cities and towns, ZIP codes (Census ZCTAs), counties, towns and
> townships, congressional and state legislative districts (the maps in force for the Nov 3, 2026 election) and voting
> precincts, plus Canadian provinces, federal ridings, polling divisions and provincial districts. Find what contains
> any address or point, cross between them with population shares (ZIP to city, county or district), and get
> polygon boundaries as GeoJSON. Every record carries its source, licence and freshness.

Connect any MCP client to {mcp} (streamable HTTP). No key, no sign-up. Limits per IP address: {per_minute} requests a
minute, {per_day:,} a day, 4 at once.

## Docs

- [Full agent guide]({base}/llms-full.txt): how to use the tools well, every tool with its parameters, IDs, limits
  and attribution
- [Home]({base}/): what's in it, how to connect each client, FAQ
- [Map demo]({base}/demo?zip=07102): type a ZIP or address and see the tool calls behind the map
- [Compare]({base}/compare): Boundary Atlas next to the Census Geocoder, HUD ZIP crosswalk, Cicero, Geocodio and others,
  and when to use each
- [City council and county board districts]({base}/local-districts): which cities and counties are covered
- [Local district data for products]({base}/local-officials-data): bulk files, higher limits and more cities, on request
- [Privacy]({base}/privacy): daily counts only; no IP addresses, stored lookups or cookies

## Connect

{chr(10).join(f"- {label}: `{line}`" if chr(10) not in line else f"- {label}: `{line.replace(chr(10), ' then ')}`" for label, line in connect_lines(mcp))}

## Tools

{tools}

## Guides

{chr(10).join(f"- [{g.title}]({base}/guides/{g.slug})" for g in _guides())}
- [Look up an address]({base}/lookup): city, county, ZIP, districts and precinct for any US address

## Pages

- `{base}/zip/<5-digit ZIP>`: the cities, county, congressional, state senate and state house districts a ZIP is in,
  with population shares, plus its towns and precinct count (e.g. {base}/zip/90210)
- `{base}/city/<state>/<name>`: a city's counties, districts and ZIP codes with shares (e.g. {base}/city/il/chicago)
- `{base}/congressional-district/<state>-<number>`: a district's counties, ZIP codes and population (e.g. nj-10, ak-al)
- `{base}/state/<state>`: a state's cities, districts and ZIP codes (e.g. {base}/state/nj); index at {base}/states

## Optional

- IDs look like `us:place:1714000` (Chicago), `us:county:34013`, `us:congressional_district:3410`, `us:zcta:07102`,
  `ca:federal_electoral_district:35001`.
- ZIP codes are 2020 Census ZIP Code Tabulation Areas, which approximate USPS ZIP Codes.
{f"- Free to use. If it saves you time, support it: {donate}" if donate else ""}
""".rstrip() + "\n"


def llms_full_txt() -> str:
    S = _server()
    base = base_url()
    mcp = f"{base}/mcp"
    per_minute, per_day = _limits()
    guide = resources.files("election_atlas").joinpath("agent_guide.md").read_text().strip()
    guide = guide.replace("# Using Boundary Atlas", "## How to use the tools well", 1)
    c = counts()
    coverage = "\n".join(f"- {label}: {c[(cc, lvl)]:,}" for cc, lvl, label in LEVEL_LABELS if c.get((cc, lvl)))
    tool_docs = []
    for n in TOOLS:
        fn = getattr(S, n)
        try:
            sig = inspect.signature(fn, eval_str=True)
        except Exception:   # an annotation that can't be resolved: show it as written
            sig = inspect.signature(fn)
        sig = str(sig).replace(" -> dict", "")
        tool_docs.append(f"### {n}{sig}\n\n{_tool_doc(n, full=True)}")
    faq = "\n\n".join(f"**{q}**\n{a.format(mcp=mcp, per_minute=per_minute, per_day=f'{per_day:,}')}" for q, a in FAQ)
    return f"""# Boundary Atlas: full guide for agents

> Free MCP server of US and Canadian boundaries (cities, ZIP codes, counties, districts, precincts, ridings).
> MCP endpoint: {mcp} (streamable HTTP, no key).
> Home: {base}/ · Map demo: {base}/demo

## Connect

{chr(10).join(f"- **{label}:** `{line}`" if chr(10) not in line else f"- **{label}:**{chr(10)}  ```{chr(10)}  {line.replace(chr(10), chr(10) + '  ')}{chr(10)}  ```" for label, line in connect_lines(mcp))}

Limits per IP address: {per_minute} requests a minute, {per_day:,} a day, 4 at once (429 with `Retry-After` past
them). Large boundary results come back as a signed `download_url` that works for an hour.

## Server instructions

{S.INSTRUCTIONS}

{guide}

## Coverage

{coverage}

## Tools

{(chr(10) * 2).join(tool_docs)}

## Guides

{chr(10).join(f"### {g.title}{chr(10)}{chr(10)}{g.lede}{chr(10)}{chr(10)}Ask your agent: {g.prompt}{chr(10)}{chr(10)}{base}/guides/{g.slug}" for g in _guides())}

## FAQ

{faq}

## Attribution

Sources include the U.S. Census Bureau (TIGER/Line, 2020 Census; public domain), state and county election offices,
Elections Canada (Open Government Licence – Canada) and Statistics Canada ("Adapted from Statistics Canada…").
`data_freshness` lists every source with its licence and refresh history. Keep the attribution in anything you
publish.
"""


# ---------- home page ----------

def _ld(per_minute: int, per_day: int) -> str:
    base, mcp = base_url(), f"{base_url()}/mcp"
    desc = ("Free MCP server of US and Canadian boundaries for AI agents: cities and towns, ZIP codes, counties, "
            "congressional and state legislative districts and voting precincts, plus Canadian ridings and polling "
            "divisions. Point lookups, population-weighted crosswalks and GeoJSON boundaries.")
    graph = [
        {"@type": "WebSite", "@id": f"{base}/#website", "url": f"{base}/", "name": "Boundary Atlas", "description": desc},
        {"@type": "SoftwareApplication", "@id": f"{base}/#app", "name": "Boundary Atlas MCP server",
         "applicationCategory": "DeveloperApplication", "operatingSystem": "Any (remote MCP over HTTPS)",
         "url": f"{base}/", "description": desc, "isAccessibleForFree": True,
         "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
         "featureList": ["Point-in-polygon lookup (locate_point)", "GeoJSON boundaries (get_boundaries)",
                         "Population-weighted ZIP, city, county, district and precinct crosswalks (related_geographies)",
                         "Name search", "Source, licence and freshness on every record"],
         "softwareHelp": f"{base}/llms-full.txt", "installUrl": mcp},
        {"@type": "Dataset", "@id": f"{base}/#dataset", "name": "Boundary Atlas: US and Canadian boundaries",
         "description": desc, "url": f"{base}/", "isAccessibleForFree": True,
         "keywords": ["city boundaries", "ZIP codes", "ZCTA", "ZIP to county crosswalk", "counties",
                      "congressional districts", "state legislative districts", "precincts", "redistricting 2026",
                      "GeoJSON", "point in polygon", "Canada ridings", "polling divisions", "MCP"],
         "spatialCoverage": [{"@type": "Place", "name": "United States"}, {"@type": "Place", "name": "Canada"}],
         "temporalCoverage": "2020/2026",
         "isBasedOn": ["https://www.census.gov/geographies/mapping-files/time-series/geo/tiger-line-file.html",
                       "https://www.elections.ca/", "https://www.statcan.gc.ca/"],
         "distribution": [{"@type": "DataDownload", "encodingFormat": "application/geo+json", "contentUrl": mcp}]},
        {"@type": "FAQPage", "@id": f"{base}/#faq", "mainEntity": [
            {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a.format(
                mcp=mcp, per_minute=per_minute, per_day=f"{per_day:,}")}} for q, a in FAQ]},
    ]
    return json.dumps({"@context": "https://schema.org", "@graph": graph}, ensure_ascii=False).replace("</", "<\\/")


def verification_meta() -> str:
    """Search-console ownership tags, from env (paste the token only): GOOGLE_SITE_VERIFICATION, BING_SITE_VERIFICATION."""
    out = ""
    for env, name in (("GOOGLE_SITE_VERIFICATION", "google-site-verification"), ("BING_SITE_VERIFICATION", "msvalidate.01")):
        v = os.environ.get(env, "").strip()
        if v:
            out += f'<meta name="{name}" content="{html.escape(v)}">'
    return out


def home_html() -> str:
    base, mcp = base_url(), f"{base_url()}/mcp"
    per_minute, per_day = _limits()
    e = html.escape
    c = counts()
    stats = "".join(f"<div class=stat><b>{c[(cc, lvl)]:,}</b><span>{e(label)}</span></div>"
                    for cc, lvl, label in LEVEL_LABELS if c.get((cc, lvl)))
    connect = "".join(f"<div class=conn><h3>{e(label)}</h3><pre><code>{e(line)}</code></pre></div>"
                      for label, line in connect_lines(mcp))
    examples = "".join(f"<li>{e(x)}</li>" for x in EXAMPLES)
    tools = "".join(f"<tr><th><code>{e(n)}</code></th><td>{e(_tool_doc(n))}</td></tr>" for n in TOOLS)
    faq = "".join(f"<details><summary>{e(q)}</summary><p>{e(a.format(mcp=mcp, per_minute=per_minute, per_day=f'{per_day:,}'))}</p></details>"
                  for q, a in FAQ)
    from election_atlas import lookup, pages
    lookup_widget = lookup.WIDGET_CSS + lookup.widget_html()
    states_links = "<ul class=states>" + "".join(
        f'<li><a href="/state/{r.lower()}">{e(v["name"])}</a></li>'
        for r, v in sorted(pages.states().items(), key=lambda kv: kv[1]["name"])) + "</ul>"
    donate = os.environ.get("DONATE_URL", "")
    support = (f'<a class="btn ghost" href="{e(donate)}" target=_blank rel=noopener>Support it</a>' if donate else "")
    title = "Boundary Atlas: MCP server for US cities, ZIP codes, counties, districts and precincts"
    desc = ("Give your AI agent US and Canadian boundaries: cities, ZIP codes, counties, congressional and state "
            "legislative districts (2026 maps) and precincts. Point lookups, ZIP crosswalks and GeoJSON. No key needed.")
    uses = "".join(f'<a class=use href="/guides/{g}"><h3>{e(t)}</h3><p>{e(d)}</p></a>' for t, d, g in USES)
    return f"""<!doctype html>
<html lang=en>
<head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name=description content="{e(desc)}">
<link rel=canonical href="{e(base)}/">{verification_meta()}
<link rel=alternate type="text/markdown" href="/llms.txt" title="Boundary Atlas for agents (llms.txt)">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Boundary Atlas">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(desc)}">
<meta property="og:url" content="{e(base)}/">
<meta property="og:image" content="{e(base)}/og.jpg">
<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{e(title)}">
<meta name="twitter:description" content="{e(desc)}">
<meta name="twitter:image" content="{e(base)}/og.jpg">
<link rel=icon href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%231f5eff'/%3E%3Cpath d='M7 9l6-2 6 2 6-2v16l-6 2-6-2-6 2z' fill='none' stroke='white' stroke-width='2' stroke-linejoin='round'/%3E%3C/svg%3E">
<script type="application/ld+json">{_ld(per_minute, per_day)}</script>
<style>
:root {{ --bg:#f6f5f1; --panel:#fff; --ink:#1b1d22; --muted:#5d6270; --line:#e3e1da; --soft:#f0efe9; --accent:#1f5eff;
  --code-bg:#14161b; --code-ink:#e6e8ee; --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; }}
* {{ box-sizing:border-box; }}
html,body {{ margin:0; background:var(--bg); color:var(--ink); font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }}
a {{ color:var(--accent); }}
.wrap {{ max-width:1040px; margin:0 auto; padding:0 20px; }}
header {{ background:var(--panel); border-bottom:1px solid var(--line); }}
header .wrap {{ display:flex; align-items:center; gap:16px; height:56px; }}
.brand {{ font-weight:700; font-size:17px; text-decoration:none; color:var(--ink); }}
header nav {{ margin-left:auto; display:flex; gap:18px; font-size:14px; }}
header nav a {{ color:var(--muted); text-decoration:none; }}
.btn {{ display:inline-flex; align-items:center; border-radius:8px; padding:10px 16px; font-weight:600; text-decoration:none; }}
.btn.primary {{ background:var(--accent); color:#fff; }}
.btn.ghost {{ background:var(--soft); color:var(--ink); border:1px solid var(--line); }}
.hero {{ padding-top:64px; padding-bottom:40px; }}
.hero h1 {{ font-size:clamp(32px,5vw,50px); line-height:1.08; letter-spacing:-.02em; margin:0 0 16px; max-width:820px; }}
.hero p {{ font-size:19px; color:var(--muted); max-width:720px; margin:0 0 24px; }}
.cta {{ display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
.trybox {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:18px 20px 8px;
  margin:6px 0 24px; box-shadow:0 2px 12px rgba(0,0,0,.05); }}
.trybox h2 {{ margin:0 0 2px; font-size:20px; }} .trybox .sub {{ font-size:15px; margin:0 0 10px; }}
.endpoint {{ margin-top:18px; font-size:14px; color:var(--muted); }}
.endpoint code {{ word-break:break-all; font-family:var(--mono); background:var(--panel); border:1px solid var(--line); padding:3px 8px; border-radius:6px; color:var(--ink); }}
.shot {{ display:block; width:100%; height:auto; border-radius:12px; border:1px solid var(--line); box-shadow:0 8px 30px rgba(0,0,0,.08); margin-top:36px; }}
section {{ padding:44px 0; border-top:1px solid var(--line); }}
h2 {{ font-size:26px; letter-spacing:-.01em; margin:0 0 6px; }}
.lede {{ color:var(--muted); margin:0 0 22px; max-width:720px; }}
.uses {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(250px,1fr)); gap:12px; }}
.use {{ display:block; text-decoration:none; color:inherit; background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
.use h3 {{ margin:0 0 4px; font-size:16px; }} .use p {{ margin:0; color:var(--muted); font-size:15px; }}
.stats {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(180px,1fr)); gap:12px; }}
.stat {{ background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
.stat b {{ display:block; font-size:24px; font-variant-numeric:tabular-nums; }}
.stat span {{ color:var(--muted); font-size:14px; }}
.conns {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(300px,1fr)); gap:14px; }}
.conn h3 {{ font-size:14px; margin:0 0 6px; }}
pre {{ margin:0; background:var(--code-bg); color:var(--code-ink); font:13px/1.5 var(--mono); padding:12px 14px; border-radius:8px; overflow-x:auto; white-space:pre-wrap; word-break:break-all; }}
ul.ex {{ margin:0; padding-left:20px; }} ul.ex li {{ margin:6px 0; }}
table {{ width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--line); border-radius:10px; overflow:hidden; font-size:15px; }}
th,td {{ text-align:left; vertical-align:top; padding:10px 14px; border-top:1px solid var(--line); }}
th {{ white-space:nowrap; font-weight:600; }} th code,td code {{ font-family:var(--mono); font-size:13px; }}
ul.states {{ columns:4 160px; column-gap:18px; list-style:none; padding:0; margin:0; font-size:15px; }}
ul.states li {{ margin:3px 0; break-inside:avoid; }}
details {{ background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:12px 16px; margin:10px 0; }}
summary {{ cursor:pointer; font-weight:600; }}
details p {{ margin:10px 0 2px; color:#33363d; }}
footer {{ padding:32px 0 48px; color:var(--muted); font-size:13px; border-top:1px solid var(--line); }}
@media (max-width:640px) {{ header nav a.hide-sm {{ display:none; }} .hero {{ padding-top:36px; }} table,tbody,tr,th,td {{ display:block; }} th {{ white-space:normal; border-top:1px solid var(--line); padding-bottom:0; }} td {{ border-top:0; padding-top:4px; overflow-wrap:anywhere; }} }}
</style>
</head>
<body>
<header><div class=wrap>
  <a class=brand href="/">Boundary Atlas</a>
  <nav><a href="/lookup">Look up an address</a><a class=hide-sm href="/guides">Guides</a><a class=hide-sm href="/demo">Map</a><a class=hide-sm href="/states">States</a><a class=hide-sm href="#connect">Connect</a><a class=hide-sm href="#faq">FAQ</a><a href="/llms.txt">llms.txt</a></nav>
</div></header>
<main>
<div class="wrap hero">
  <h1>Boundaries for AI agents.</h1>
  <p>Boundary Atlas is an MCP server with every US city, ZIP code, county, congressional and state legislative
  district (the 2026 maps) and voting precinct, plus Canadian ridings and polling divisions. Your agent can find what
  contains any address, cross between them with population shares, and draw GeoJSON maps, with the source on every
  record. No key, no sign-up.</p>
  <div class=trybox>
    <h2>Look up any address</h2>
    <p class=sub>See it on the map with its city, county, ZIP code, districts and voting precinct, and who represents
    it: Congress, the state legislature and, in the largest cities and counties, the city council and county board.
    Your address isn't stored.</p>
    {lookup_widget}
  </div>
  <div class=cta><a class="btn primary" href="#connect">Add it to your agent</a><a class="btn ghost" href="/demo?zip=60611">Try the map</a>{support}</div>
  <div class=endpoint>MCP endpoint: <code>{e(mcp)}</code></div>
  <a href="/demo?zip=07102"><img class=shot src="/og.jpg" width=1200 height=630 alt="The Boundary Atlas map for ZIP 07102 in Newark: the ZIP outline, its 14 precincts, and the line where congressional districts 10 and 8 split it"></a>
</div>

<section><div class=wrap>
  <h2>What people use it for</h2>
  <p class=lede>Each links to a step-by-step guide with a live example. <a href="/guides">All guides</a> ·
  <a href="/lookup">Look up an address</a></p>
  <div class=uses>{uses}</div>
</div></section>

<section><div class=wrap>
  <h2>What's in it</h2>
  <p class=lede>Census cities, towns, ZIP codes and counties; congressional and state legislative districts as in force
  for the November 3, 2026 election, including the mid-decade redraws; and current official precincts for about 92% of
  the US population, from 34 statewide files and 437 county, town and municipio sources, with 2020 Census voting
  districts elsewhere.</p>
  <div class=stats>{stats}</div>
</div></section>

<section id=connect><div class=wrap>
  <h2>Connect</h2>
  <p class=lede>Streamable HTTP, no authentication. Limits per IP address: {per_minute} requests a minute,
  {per_day:,} a day. Agents can read <a href="/llms.txt">/llms.txt</a> or the full guide at
  <a href="/llms-full.txt">/llms-full.txt</a>.</p>
  <div class=conns>{connect}</div>
</div></section>

<section><div class=wrap>
  <h2>Ask your agent</h2>
  <ul class=ex>{examples}</ul>
</div></section>

<section><div class=wrap>
  <h2>Tools</h2>
  <p class=lede>Eleven read-only tools. IDs look like <code>us:county:34013</code>, <code>us:zcta:07102</code> and
  <code>ca:federal_electoral_district:35001</code>.</p>
  <table>{tools}</table>
</div></section>

<section id=browse><div class=wrap>
  <h2>Browse by state</h2>
  <p class=lede>Every state's cities, ZIP codes and districts, each with its own page: which city, county and districts
  a ZIP is in, which districts and ZIPs a city spans. <a href="/zip/90210">ZIP 90210</a>,
  <a href="/city/il/chicago">Chicago</a> and <a href="/congressional-district/nj-10">NJ-10</a> are examples.</p>
  {states_links}
</div></section>

<section id=faq><div class=wrap>
  <h2>Questions</h2>
  {faq}
</div></section>
</main>
<footer><div class=wrap>
  Sources: U.S. Census Bureau (TIGER/Line, 2020 Census; public domain), state and county election offices,
  Elections Canada, Statistics Canada. Every record lists its own source and licence (<code>data_freshness</code>).
  ZIP codes are Census ZIP Code Tabulation Areas, which approximate USPS ZIP Codes.
  · <a href="/demo">Map</a> · <a href="/local-districts">Council districts</a> · <a href="/local-officials-data">Data for products</a> · <a href="/guides">Guides</a> · <a href="/compare">Compare</a> · <a href="/privacy">Privacy</a> · <a href="/llms.txt">llms.txt</a> · <a href="/llms-full.txt">llms-full.txt</a> · <a href="{REPO}">GitHub</a>
</div></footer>
</body>
</html>"""


ROBOTS = """# Boundary Atlas: the site, demo and agent guides are open to all crawlers, AI crawlers included.
User-agent: *
Allow: /
Disallow: /mcp
Disallow: /demo/api/
Disallow: /v1/
Disallow: /stripe/
Disallow: /welcome
Disallow: /stats

# Named so it's explicit: AI search and assistant crawlers are welcome.
User-agent: GPTBot
User-agent: OAI-SearchBot
User-agent: ChatGPT-User
User-agent: ClaudeBot
User-agent: Claude-SearchBot
User-agent: Claude-User
User-agent: PerplexityBot
User-agent: Google-Extended
User-agent: Applebot-Extended
User-agent: CCBot
Allow: /
Disallow: /mcp
Disallow: /demo/api/
Disallow: /v1/

Sitemap: {base}/sitemap.xml
"""


def register(mcp) -> None:
    cache = {"Cache-Control": "public, max-age=900"}

    @mcp.custom_route("/", methods=["GET"])
    async def home(request: Request) -> Response:
        return HTMLResponse(home_html(), headers=cache)

    @mcp.custom_route("/llms.txt", methods=["GET"])
    async def llms(request: Request) -> Response:
        return PlainTextResponse(llms_txt(), media_type="text/markdown; charset=utf-8", headers=cache)

    @mcp.custom_route("/llms-full.txt", methods=["GET"])
    async def llms_full(request: Request) -> Response:
        return PlainTextResponse(llms_full_txt(), media_type="text/markdown; charset=utf-8", headers=cache)

    @mcp.custom_route("/robots.txt", methods=["GET"])
    async def robots(request: Request) -> Response:
        return PlainTextResponse(ROBOTS.format(base=base_url()), headers=cache)

    @mcp.custom_route("/sitemap.xml", methods=["GET"])
    async def sitemap(request: Request) -> Response:
        """Sitemap index: the site and its state and district pages, then one page per ZIP (see pages.py)."""
        items = "".join(f"<sitemap><loc>{html.escape(base_url())}/sitemap-{k}.xml</loc></sitemap>" for k in ("pages", "zips", "cities"))
        return Response('<?xml version="1.0" encoding="UTF-8"?>'
                        f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</sitemapindex>',
                        media_type="application/xml", headers=cache)

    @mcp.custom_route("/indexnow.txt", methods=["GET"])
    async def indexnow_key(request: Request) -> Response:
        """IndexNow key file (https://www.indexnow.org): proves we own the host when we tell Bing and others about
        new pages. Pings pass keyLocation=<site>/indexnow.txt."""
        key = os.environ.get("INDEXNOW_KEY", "")
        if not key:
            return PlainTextResponse("", status_code=404)
        return PlainTextResponse(key, headers=cache)

    @mcp.custom_route("/og.jpg", methods=["GET"])
    async def og(request: Request) -> Response:
        data = resources.files("election_atlas").joinpath("static/og.jpg").read_bytes()
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
