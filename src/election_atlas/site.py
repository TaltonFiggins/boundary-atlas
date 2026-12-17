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
         "related_geographies", "find_officials", "locate_point", "get_boundaries", "nearest_geographies", "data_freshness", "coverage_summary",
         "match_addresses", "federal_spending", "send_feedback")
# Tools that exist only while their own data file sits beside the atlas (profiles.py, results.py).
OPTIONAL_TOOLS = (("demographic_profile", "profiles"), ("election_results", "results"))
REPO = "https://github.com/TaltonFiggins/boundary-atlas"
BOOTSTRAP_PATH = "/assets/bootstrap-5.3.3.min.css"   # pages.BOOTSTRAP links it
SUPPORT_CLICK_PATH = "/api/support-click"   # pinged when a visitor clicks a Support link; analytics.py counts it

# The one job, said the same way on the home page, in llms.txt and in the structured data.
JOB = ("Boundary Atlas takes a US address and returns every district it sits in (city, county, ZIP code, "
       "congressional district, state senate and state house districts, voting precinct) and names the officials who "
       "represent it.")
FREE = "It is free: no key, no sign-in."

# What people ask an assistant, answered from what the atlas actually holds. Shown on the page and as FAQPage JSON-LD.
FAQ = [
    ("What is Boundary Atlas?",
     JOB + " " + FREE + " Type an address on the home page, or add the server address {mcp} to Claude, ChatGPT or "
     "Cursor and ask there."),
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


FAVICON_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><rect width='32' height='32' rx='7' fill='#0d6efd'/>"
               "<path d='M7 9l6-2 6 2 6-2v16l-6 2-6-2-6 2z' fill='none' stroke='white' stroke-width='2' stroke-linejoin='round'/></svg>")
FAVICON_DATA = "data:image/svg+xml," + FAVICON_SVG.replace("<", "%3C").replace(">", "%3E").replace("#", "%23")


def _guides():
    from election_atlas import guides
    return guides.GUIDES


def _privacy():
    from election_atlas import privacy
    return privacy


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


def tool_names() -> tuple[str, ...]:
    """Every tool the server offers right now: the fixed ones, then those whose data file is present."""
    import importlib
    extra = [n for n, mod in OPTIONAL_TOOLS if importlib.import_module(f"election_atlas.{mod}").available()]
    return (*TOOLS[:-1], *extra, TOOLS[-1])   # send_feedback stays last


def _tool_fn(name: str):
    import importlib
    mod = dict(OPTIONAL_TOOLS).get(name)
    return getattr(importlib.import_module(f"election_atlas.{mod}"), name) if mod else getattr(_server(), name)


def _tool_doc(name: str, full: bool = False) -> str:
    doc = inspect.getdoc(_tool_fn(name)) or ""
    return doc if full else " ".join(doc.split("\n\n")[0].split())


def _limits() -> tuple[int, int]:
    return _server().MCP_LIMITER.limits()


def connect_lines(mcp: str) -> list[tuple[str, str]]:
    return [
        ("Claude Code", f"claude mcp add --transport http boundary-atlas {mcp}"),
        ("Cursor (~/.cursor/mcp.json)", json.dumps({"mcpServers": {"boundary-atlas": {"url": mcp}}})),
        ("Codex (~/.codex/config.toml)", f'[mcp_servers.boundary-atlas]\nurl = "{mcp}"'),
        ("Claude app (claude.ai or desktop)", f"Settings → Connectors → Add custom connector → {mcp}"),
        ("ChatGPT (on the web)", f"Plugins → + → Add custom MCP server → Server URL {mcp}, No authentication"),
    ]


# ---------- agent files ----------

def llms_txt() -> str:
    base = base_url()
    mcp = f"{base}/mcp"
    per_minute, per_day = _limits()
    tools = "\n".join(f"- `{n}`: {_tool_doc(n)}" for n in tool_names())
    donate = os.environ.get("DONATE_URL", "")
    return f"""# Boundary Atlas

> {JOB} {FREE}
> Add it to Claude, ChatGPT or Cursor with the server address {mcp}. A person can type an address at {base}/.

Officials named: U.S. Representative and Senators (and members-elect), state senator and representative, and the
mayor, city council member and county board member where they are on file.

Behind that is an MCP server of US and Canadian boundaries: cities and towns, ZIP codes (Census ZCTAs), counties,
towns and townships, congressional and state legislative districts (the maps in force for the Nov 3, 2026 election)
and voting precincts, plus Canadian provinces, federal ridings, polling divisions and provincial districts. Find what
contains any address or point, cross between them with population shares (ZIP to city, county or district), and get
polygon boundaries as GeoJSON. Every record carries its source, licence and freshness.

Connect any MCP client to {mcp} (streamable HTTP). No key, no sign-in. Limits per IP address: {per_minute} requests a
minute, {per_day:,} a day, 4 at once.

## Docs

- [Full agent guide]({base}/llms-full.txt): how to use the tools well, every tool with its parameters, IDs, limits
  and attribution
- [Home]({base}/): what's in it, how to connect each client, FAQ
- [Map demo]({base}/demo?zip=07102): type a ZIP or address and see the tool calls behind the map
- [Compare]({base}/compare): Boundary Atlas next to the Census Geocoder, HUD ZIP crosswalk, Cicero, Geocodio and others,
  and when to use each
- [City council and county board districts]({base}/local-districts): which cities and counties are covered; each district has its own page under {base}/city/<state>/<city>/<district> or {base}/county/<state>/<county>/<district>
- JSON API, no key: `POST {base}/v1/address` and `GET {base}/v1/point?lat=..&lon=..` return every district and, with `officials=1`, the officials, for a US address or point ([guide]({base}/guides))
- [Local district data for products]({base}/local-officials-data): bulk files, higher limits and more cities, on request
- [Privacy]({base}/privacy): {_privacy().summary()}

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
    for n in tool_names():
        fn = _tool_fn(n)
        try:
            sig = inspect.signature(fn, eval_str=True)
        except Exception:   # an annotation that can't be resolved: show it as written
            sig = inspect.signature(fn)
        sig = str(sig).replace(" -> dict", "")
        tool_docs.append(f"### {n}{sig}\n\n{_tool_doc(n, full=True)}")
    faq = "\n\n".join(f"**{q}**\n{a.format(mcp=mcp, per_minute=per_minute, per_day=f'{per_day:,}')}" for q, a in FAQ)
    return f"""# Boundary Atlas: full guide for agents

> {JOB} {FREE}
> Add it to Claude, ChatGPT or Cursor with the server address {mcp} (MCP, streamable HTTP). A person can type an
> address at {base}/.
> Also holds US and Canadian boundaries as GeoJSON (cities, ZIP codes, counties, districts, precincts, ridings).
> Map: {base}/demo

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
    desc = (f"{JOB} {FREE} Add it to Claude, ChatGPT or Cursor with the server address {mcp}. Also US and Canadian "
            "boundaries as GeoJSON and population-weighted ZIP, city, county and district crosswalks.")
    graph = [
        {"@type": "WebSite", "@id": f"{base}/#website", "url": f"{base}/", "name": "Boundary Atlas", "description": desc},
        {"@type": "SoftwareApplication", "@id": f"{base}/#app", "name": "Boundary Atlas MCP server",
         "applicationCategory": "DeveloperApplication", "operatingSystem": "Any (remote MCP over HTTPS)",
         "url": f"{base}/", "description": desc, "isAccessibleForFree": True,
         "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
         "featureList": ["Districts and named officials for a US address (lookup_address, find_officials)",
                         "Point-in-polygon lookup (locate_point)", "GeoJSON boundaries (get_boundaries)",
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


def _connect_html(mcp: str, per_minute: int, per_day: int) -> str:
    """The "Add it to Claude, ChatGPT or Cursor" block: the server address with a Copy button, then one entry per client. With
    JavaScript the entries become tabs; without it they are all shown one after another."""
    e = html.escape
    lines = {label.split(" (")[0]: line for label, line in connect_lines(mcp)}

    def copy_box(text: str) -> str:
        return ('<div class="d-flex align-items-start gap-2"><pre class="flex-grow-1 mb-0 p-2 border rounded overflow-auto">'
                f'<code>{e(text)}</code></pre><button type=button class="btn btn-sm btn-outline-secondary" data-copy>Copy</button></div>')

    def steps(items: list[str]) -> str:
        return "<ol class=mb-0>" + "".join(f"<li>{i}</li>" for i in items) + "</ol>"

    entries = [
        ("Claude app", steps(["Open Settings, then Connectors.", "Choose Add custom connector.",
                              "Paste the server address above as the URL and save."])),
        ("ChatGPT", steps(["On the web, open Plugins.", "Select the plus button, then Add custom MCP server.",
                           "Give it a name and paste the server address above as the Server URL.",
                           "Choose No authentication, tick the box to continue, and select Create as a plugin."])
         + "<p class=\"text-secondary small mb-0\">OpenAI offers custom MCP servers on ChatGPT Business, Enterprise and Edu.</p>"),
        ("Claude Code", copy_box(lines["Claude Code"])),
        ("Cursor", f"<p class=mb-2>Add this to <code>~/.cursor/mcp.json</code>:</p>{copy_box(lines['Cursor'])}"),
        ("Codex", f"<p class=mb-2>Add this to <code>~/.codex/config.toml</code>:</p>{copy_box(lines['Codex'])}"),
    ]
    panels = "".join(f'<div class=client-panel data-client="{e(n)}"><h3 class="h6 mt-3">{e(n)}</h3>{b}</div>' for n, b in entries)
    return f"""<section id=connect class="mt-4 mb-5">
  <h2 class=mt-0>Add it to Claude, ChatGPT or Cursor</h2>
  <p class=mb-1>Server address (MCP over streamable HTTP, no sign-in):</p>
  <div class=input-group><input class=form-control readonly aria-label="Server address" value="{e(mcp)}"><button type=button class="btn btn-outline-secondary" data-copy>Copy</button></div>
  <div id=clients class=mt-3>{panels}</div>
  <p class="note mt-3">Limits per IP address: {per_minute} requests a minute, {per_day:,} a day. Agents can read
  <a href="/llms.txt">/llms.txt</a> or the full guide at <a href="/llms-full.txt">/llms-full.txt</a>.</p>
</section>
<script>
(function(){{
  function text(b){{var el=b.previousElementSibling;if(!el)return "";if(el.tagName=="INPUT")return el.value;return(el.querySelector("code")||el).textContent;}}
  document.querySelectorAll("#connect [data-copy]").forEach(function(b){{
    b.addEventListener("click",function(){{
      var t=text(b),done=function(){{b.textContent="Copied";setTimeout(function(){{b.textContent="Copy";}},1500);}};
      function old(){{var x=document.createElement("textarea");x.value=t;x.style.position="fixed";x.style.opacity="0";document.body.appendChild(x);x.select();
        try{{if(document.execCommand("copy"))done();}}catch(err){{}}document.body.removeChild(x);}}
      if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(t).then(done,old);}}else{{old();}}
    }});
  }});
  var box=document.getElementById("clients"),panels=box.querySelectorAll(".client-panel"),tabs=document.createElement("ul");
  tabs.className="nav nav-tabs";tabs.setAttribute("role","tablist");
  function show(i){{panels.forEach(function(p,j){{p.classList.toggle("d-none",i!=j);}});
    tabs.querySelectorAll(".nav-link").forEach(function(a,j){{a.classList.toggle("active",i==j);a.setAttribute("aria-selected",i==j);}});}}
  panels.forEach(function(p,i){{
    p.querySelector("h3").classList.add("d-none");
    var li=document.createElement("li"),a=document.createElement("button");
    li.className="nav-item";li.setAttribute("role","presentation");
    a.type="button";a.className="nav-link";a.setAttribute("role","tab");a.textContent=p.dataset.client;
    a.addEventListener("click",function(){{show(i);}});li.appendChild(a);tabs.appendChild(li);
  }});
  box.insertBefore(tabs,box.firstChild);
  panels.forEach(function(p){{p.classList.add("pt-3");}});
  show(0);
}})();
</script>"""


def home_html() -> str:
    base, mcp = base_url(), f"{base_url()}/mcp"
    per_minute, per_day = _limits()
    e = html.escape
    c = counts()
    stats = "".join(f"<tr><td>{e(label[:1].upper() + label[1:])}</td><td class=text-end>{c[(cc, lvl)]:,}</td></tr>"
                    for cc, lvl, label in LEVEL_LABELS if c.get((cc, lvl)))
    connect = _connect_html(mcp, per_minute, per_day)
    examples = "".join(f"<li>{e(x)}</li>" for x in EXAMPLES)
    tools = "".join(f"<tr><th scope=row class=text-nowrap><code>{e(n)}</code></th><td>{e(_tool_doc(n))}</td></tr>" for n in tool_names())
    faq = "".join(f"<details><summary>{e(q)}</summary><p>{e(a.format(mcp=mcp, per_minute=per_minute, per_day=f'{per_day:,}'))}</p></details>"
                  for q, a in FAQ)
    from election_atlas import feedback, lookup, pages
    lookup_widget = lookup.WIDGET_CSS + lookup.widget_html()
    states_links = "<ul class=grid-links>" + "".join(
        f'<li><a href="/state/{r.lower()}">{e(v["name"])}</a></li>'
        for r, v in sorted(pages.states().items(), key=lambda kv: kv[1]["name"])) + "</ul>"
    donate = os.environ.get("DONATE_URL", "")
    support = (f'<a class="btn btn-outline-secondary" href="{e(donate)}" target=_blank rel=noopener '
               f'onclick="navigator.sendBeacon&amp;&amp;navigator.sendBeacon(\'{SUPPORT_CLICK_PATH}\')">Support it</a>' if donate else "")
    title = "Boundary Atlas: every district and elected official for any US address"
    desc = (f"Type a US address and get every district it sits in, with the officials named. Free, no sign-in. "
            f"Add it to Claude, ChatGPT or Cursor: {mcp}")
    uses = "".join(f'<a class="list-group-item list-group-item-action" href="/guides/{g}"><div class=fw-semibold>{e(t)}</div>'
                   f'<div class=note>{e(d)}</div></a>' for t, d, g in USES)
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
<link rel=icon href="{FAVICON_DATA}">
<script type="application/ld+json">{_ld(per_minute, per_day)}</script>
{pages.head_css()}{pages.google_tag()}
</head>
<body>
{pages.navbar([("Look up an address", "/lookup", True), ("Guides", "/guides", False), ("Map", "/demo?zip=60611", False), ("States", "/states", False), ("Connect", "#connect", False), ("FAQ", "#faq", False), ("llms.txt", "/llms.txt", False)])}
<main>
<div class="container py-5">
  <h1>Type an address. Get every district it is in and who represents it.</h1>
  <p class=lead>{e(JOB)} {e(FREE)} Add it to Claude, ChatGPT or Cursor with the server address
  <code class=text-nowrap>{e(mcp)}</code>.</p>
  {lookup_widget}
  <p class="note mt-2">Officials named: Congress, the state legislature and, where on file, the mayor, city council and
  county board. Your address isn't stored.</p>
  {connect}
  <p class="d-flex flex-wrap gap-2 mt-4"><a class="btn btn-primary" href="/demo?zip=60611">Try the map</a>{support}</p>
  <a href="/demo?zip=07102"><img class="img-fluid border rounded mt-3" src="/og.jpg" width=1200 height=630 loading=lazy alt="The Boundary Atlas map for ZIP 07102 in Newark: the ZIP outline, its 14 voting precincts each in its own colour, and the Layers box listing city limits, districts and counties"></a>
</div>

<section class="border-top py-5"><div class=container>
  <h2 class=mt-0>What people use it for</h2>
  <p class=text-body-secondary>Each links to a step-by-step guide with a live example. <a href="/guides">All guides</a> ·
  <a href="/lookup">Look up an address</a></p>
  <div class=list-group>{uses}</div>
</div></section>

<section class="border-top py-5"><div class=container>
  <h2 class=mt-0>What's in it</h2>
  <p class=text-body-secondary>Behind the lookup is an MCP server of US and Canadian boundaries your assistant can
  query, cross with population shares and draw as GeoJSON, with the source on every record. Census cities, towns, ZIP codes and counties; congressional and state legislative districts as in force
  for the November 3, 2026 election, including the mid-decade redraws; and current official precincts for about 92% of
  the US population, from 34 statewide files and 437 county, town and municipio sources, with 2020 Census voting
  districts elsewhere.</p>
  <div class=row><div class=col-md-7><table class="table table-sm"><tr><th>Boundary</th><th class=text-end>On file</th></tr>{stats}</table></div></div>
</div></section>

<section class="border-top py-5"><div class=container>
  <h2 class=mt-0>Ask your agent</h2>
  <ul>{examples}</ul>
</div></section>

<section class="border-top py-5"><div class=container>
  <h2 class=mt-0>Tools</h2>
  <p class=text-body-secondary>{len(tool_names()) - 1} read-only tools, and one that sends feedback. IDs look like <code>us:county:34013</code>, <code>us:zcta:07102</code> and
  <code>ca:federal_electoral_district:35001</code>.</p>
  <div class=table-responsive><table class=table>{tools}</table></div>
</div></section>

<section id=browse class="border-top py-5"><div class=container>
  <h2 class=mt-0>Browse by state</h2>
  <p class=text-body-secondary>Every state's cities, ZIP codes and districts, each with its own page: which city, county and districts
  a ZIP is in, which districts and ZIPs a city spans. <a href="/zip/90210">ZIP 90210</a>,
  <a href="/city/il/chicago">Chicago</a> and <a href="/congressional-district/nj-10">NJ-10</a> are examples.</p>
  {states_links}
</div></section>

<section id=faq class="border-top py-5"><div class=container>
  <h2 class=mt-0>Questions</h2>
  {faq}
</div></section>
</main>
<footer class="border-top py-4 small text-body-secondary"><div class=container>
  Sources: U.S. Census Bureau (TIGER/Line, 2020 Census; public domain), state and county election offices,
  Elections Canada, Statistics Canada. Every record lists its own source and licence (<code>data_freshness</code>).
  ZIP codes are Census ZIP Code Tabulation Areas, which approximate USPS ZIP Codes.
  · <a href="/demo">Map</a> · <a href="/local-districts">Council districts</a> · <a href="/local-officials-data">Data for products</a> · <a href="/guides">Guides</a> · <a href="/compare">Compare</a> · <a href="/privacy">Privacy</a> · <a href="/llms.txt">llms.txt</a> · <a href="/llms-full.txt">llms-full.txt</a> · <a href="{REPO}">GitHub</a>
</div></footer>
{feedback.widget_html()}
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
        items = "".join(f"<sitemap><loc>{html.escape(base_url())}/sitemap-{k}.xml</loc></sitemap>" for k in ("pages", "zips", "cities", "counties", "council-districts", "county-districts"))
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

    @mcp.custom_route(SUPPORT_CLICK_PATH, methods=["POST"])
    async def support_click(request: Request) -> Response:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})   # the count happens in analytics.py

    @mcp.custom_route(BOOTSTRAP_PATH, methods=["GET"])
    async def bootstrap_css(request: Request) -> Response:
        """Bootstrap's stylesheet (MIT), served from here so pages make no request to another host. The version is
        in the path, so it can be cached for good."""
        data = resources.files("election_atlas").joinpath("static/bootstrap-5.3.3.min.css").read_bytes()
        return Response(data, media_type="text/css; charset=utf-8",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @mcp.custom_route("/favicon.svg", methods=["GET"])
    @mcp.custom_route("/favicon.ico", methods=["GET"])
    async def favicon(request: Request) -> Response:
        """The page icon, also at /favicon.ico for browsers and crawlers that ask for it there."""
        return Response(FAVICON_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=31536000"})

    @mcp.custom_route("/og.jpg", methods=["GET"])
    async def og(request: Request) -> Response:
        data = resources.files("election_atlas").joinpath("static/og.jpg").read_bytes()
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
