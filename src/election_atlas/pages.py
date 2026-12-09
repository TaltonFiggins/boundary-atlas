"""Crawlable fact pages, one per ZIP code, city, state and congressional district, generated from the atlas.

Assistants answer "what city / county / congressional district is ZIP 90210 in?" by citing a page that states it. Each page
leads with that answer in a plain sentence (with population shares where a ZIP is split), lists the counties, towns
and legislative districts, links to the map demo and to neighbouring pages, and shows the MCP call that returns the
same data. JSON-LD (Place, BreadcrumbList, FAQPage) restates the facts for machines.

  /zip/07102                       one per ZCTA (33,774)
  /city/il/chicago                 one per Census place (cities, towns and CDPs)
  /state/nj                        one per state, DC and Puerto Rico
  /congressional-district/nj-10    one per district in force for Nov 3, 2026 (at-large: /ak-al)
  /states                          index
  /sitemap-pages.xml, /sitemap-zips.xml, /sitemap-cities.xml (listed from /sitemap.xml)
"""

from __future__ import annotations

import functools
import html
import json
import os
import re

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from election_atlas import feedback, site
from election_atlas.db import MUNICIPAL_TOWNSHIP_STATES  # noqa: F401  (re-exported for lookup)

E = html.escape
LEVEL_NAMES = {"congressional_district": "Congressional district", "state_senate_district": "State senate district",
               "state_house_district": "State house district", "county": "County",
               "county_subdivision": "Town or county subdivision", "place": "City or town",
               "council_district": "City council district", "county_district": "County board district"}
LOCAL = ("us:council_district:", "us:county_district:")
DELEGATE = {"DC": "non-voting delegate", "PR": "Resident Commissioner (non-voting)"}
HOUSE_NAME = {"NJ": "General Assembly", "CA": "State Assembly", "NY": "State Assembly", "NV": "State Assembly",
              "WI": "State Assembly", "MD": "House of Delegates", "VA": "House of Delegates", "WV": "House of Delegates"}
CACHE = {"Cache-Control": "public, max-age=86400"}


def _db():
    return site._server().db()


def ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def pct(w: float | None) -> str:
    if w is None:
        return ""
    w = round(w, 4)   # 1 - 0.9 is 0.0999...
    if w >= 0.9995:
        return "100%"
    if w < 0.001:
        return "<0.1%"
    return f"{w * 100:.1f}%" if w < 0.1 else f"{w * 100:.0f}%"


@functools.lru_cache(maxsize=1)
def states() -> dict[str, dict]:
    """USPS code -> {fips, name}."""
    return {r["region"]: {"fips": r["code"], "name": r["name"]} for r in _db().execute(
        "SELECT code, name, region FROM geographies WHERE level = 'state' AND country = 'US'")}


TOWN_SUFFIX = re.compile(r"\s+(city and borough|consolidated government|unified government|metropolitan government|"
                         r"charter township|city|town|township|borough|village|municipality|Municipality|plantation|"
                         r"CDP|UT|gore|grant|location|purchase)$")


def statistical(name: str) -> bool:
    """Census-made county subdivisions (census county divisions, Alaska census subareas, unorganized territories):
    not places people name, so a ZIP isn't labelled with them."""
    return name.endswith((" CCD", " census subarea", " UT")) or "norganized" in name


def place_name(name: str) -> str:
    """'Newark city' -> 'Newark', 'Anchorage Municipality' -> 'Anchorage', 'Manhattan borough' -> 'Manhattan'."""
    return TOWN_SUFFIX.sub("", name).strip() or name


def cd_label(code: str, region: str, short: bool = False) -> str:
    """'3410' -> "New Jersey's 10th congressional district" (or 'NJ-10')."""
    n = int(code[2:])
    if short:
        return f"{region}-{'AL' if n in (0, 98) else f'{n:02d}'}"
    st = states().get(region, {}).get("name", region)
    if n in (0, 98):
        return f"{st}'s at-large congressional district"
    return f"{st}'s {ordinal(n)} congressional district"


def cd_slug(code: str, region: str) -> str:
    n = int(code[2:])
    return f"{region.lower()}-{'al' if n in (0, 98) else f'{n:02d}'}"


def cd_from_slug(slug: str) -> dict | None:
    m = re.fullmatch(r"([a-z]{2})-(al|\d{1,2})", slug)
    if not m or m.group(1).upper() not in states():
        return None
    region = m.group(1).upper()
    fips = states()[region]["fips"]
    codes = [f"{fips}00", f"{fips}98"] if m.group(2) == "al" else [f"{fips}{int(m.group(2)):02d}"]
    r = _db().execute(f"SELECT * FROM geographies WHERE level = 'congressional_district' AND code IN "
                      f"({','.join('?' * len(codes))})", codes).fetchone()
    return dict(r) if r else None


def leg_label(level: str, name: str, region: str) -> str:
    if level == "state_house_district" and region in HOUSE_NAME:
        return name.replace("State House", HOUSE_NAME[region])
    return name


# ---------- layout ----------

BOOTSTRAP = site.BOOTSTRAP_PATH

# The look is Bootstrap 5.3, served from this app (site.register). These rules cover only what it has no class for.
CSS = """.container{max-width:960px}main h2{font-size:1.5rem;margin-top:2.25rem}main h3{font-size:1.1rem;margin-top:1.25rem}
.note{font-size:.875em;color:var(--bs-secondary-color)}td.text-end,.facts dt{white-space:nowrap;font-variant-numeric:tabular-nums}
pre{background:var(--bs-tertiary-bg);border:1px solid var(--bs-border-color);border-radius:var(--bs-border-radius);padding:.75rem 1rem;white-space:pre-wrap;word-break:break-all}
.grid-links{columns:4 150px;column-gap:1.25rem;font-size:.875rem;margin:0 0 1rem;padding:0;list-style:none}.grid-links li{break-inside:avoid;margin:2px 0}
details{border-bottom:1px solid var(--bs-border-color);padding:.6rem 0}summary{font-weight:500}details p{margin:.5rem 0 0}"""


def google_tag_id() -> str:
    """The Google tag container (GTM-...) the site's pages load, from GOOGLE_TAG_ID; empty when unset or malformed."""
    tid = os.environ.get("GOOGLE_TAG_ID", "").strip()
    return tid if re.fullmatch(r"GTM-[A-Z0-9]{4,12}", tid) else ""


def google_tag(hide_query: bool = False) -> str:
    """Google's tag for a page head, or nothing when GOOGLE_TAG_ID is unset.

    The tag sends Google the page's full address, and its own page_location override is ignored by this kind of tag
    (checked Dec 2026). So a page whose address can hold a lookup (the map: ?lat=&lon=, ?address=) passes
    hide_query: the query is moved into window.__q and out of the address bar before the tag loads, and the page
    reads it from there. Keep privacy.py in step. Never put the tag on /welcome (an API key is shown) or /stats."""
    tid = google_tag_id()
    if not tid:
        return ""
    hide = ("<script>window.__q=location.search;if(/[?&](lat|lon|address)=/i.test(window.__q))"
            "history.replaceState(null,'',location.pathname);</script>" if hide_query else "")
    return (f'{hide}<script async src="https://www.googletagmanager.com/gtm.js?id={tid}"></script>'
            "<script>window.dataLayer=window.dataLayer||[];function gtag(){dataLayer.push(arguments);}"
            "gtag('js',new Date());</script>")


def head_css() -> str:
    return f'<link rel=stylesheet href="{BOOTSTRAP}"><style>{CSS}</style>'


def navbar(links: list[tuple[str, str, bool]]) -> str:
    """The top bar. links: (label, href, shown on phones)."""
    items = "".join(f'<a class="nav-link text-nowrap{"" if small else " d-none d-md-block"}" href="{E(h)}">{E(n)}</a>' for n, h, small in links)
    return ('<nav class="navbar navbar-expand bg-body-tertiary border-bottom"><div class=container>'
            f'<a class="navbar-brand fw-semibold" href="/">Boundary Atlas</a><div class="navbar-nav ms-auto small">{items}</div></div></nav>')


def facts_html(pairs: list[tuple[str, str]]) -> str:
    """Key figures as a definition list on one ruled line."""
    return ('<dl class="facts d-flex flex-wrap column-gap-5 row-gap-2 border-top border-bottom py-3 my-3">' + "".join(
        f'<div><dt class="fs-5 fw-semibold">{E(a)}</dt><dd class="small text-body-secondary mb-0">{E(b)}</dd></div>'
        for a, b in pairs) + "</dl>")


def layout(title: str, desc: str, path: str, body: str, ld: list[dict]) -> str:
    base = site.base_url()
    url = f"{base}{path}"
    ld_json = json.dumps({"@context": "https://schema.org", "@graph": ld}, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<title>{E(title)}</title><meta name=description content="{E(desc)}"><link rel=canonical href="{E(url)}">
<link rel=alternate type="text/markdown" href="/llms.txt" title="Boundary Atlas for agents (llms.txt)">
<meta property="og:type" content="website"><meta property="og:site_name" content="Boundary Atlas">
<meta property="og:title" content="{E(title)}"><meta property="og:description" content="{E(desc)}">
<meta property="og:url" content="{E(url)}"><meta property="og:image" content="{E(base)}/og.jpg">
<meta name="twitter:card" content="summary_large_image">{site.verification_meta()}
<script type="application/ld+json">{ld_json}</script>{head_css()}{google_tag()}</head>
<body>{navbar([("Look up an address", "/lookup", True), ("Guides", "/guides", False), ("Map", "/demo", False), ("States", "/states", False), ("Add to your agent", "/#connect", False), ("llms.txt", "/llms.txt", False)])}
<main class=container>{body}</main>
<footer class="border-top mt-5 py-4 small text-body-secondary"><div class=container>Cities are Census places (2025 boundaries). ZIP codes are 2020 Census ZIP Code Tabulation Areas
(ZCTAs), which approximate USPS ZIP Codes. Districts are the maps in force for the November 3, 2026 election. Shares are
of 2020 Census population. Sources: U.S. Census Bureau (public domain), state and county election offices. Boundary
Atlas is a free MCP server: add
<code>{E(base)}/mcp</code> to your AI agent. · <a href="/">Home</a> · <a href="/states">All states</a> ·
<a href="/guides">Guides</a> · <a href="/compare">Compare</a> · <a href="/local-officials-data">Data for products</a> · <a href="/privacy">Privacy</a> · <a href="/llms-full.txt">Agent guide</a></div></footer>{feedback.widget_html()}</body></html>"""


PARTY = {"Democrat": "D", "Republican": "R", "Independent": "I", "Libertarian": "L"}


def officials_html(res: dict, title: str = "Who represents it", show_share: bool = False, max_state: int = 14) -> str:
    """A find_officials() result as a table; notes (elected under a previous map) listed once below. More than
    `max_state` state legislators (a big city spans dozens of districts) are summarized instead of listed."""
    offs = res.get("officials", [])
    state_offs = [o for o in offs if o["geo_id"].startswith(("us:state_senate_district:", "us:state_house_district:"))]
    summary = ""
    if len(state_offs) > max_state:
        offs = [o for o in offs if o not in state_offs]
        n_d = len({o["geo_id"] for o in state_offs})
        summary = (f"<p class=note>Plus {len(state_offs)} state legislators across {n_d} districts. "
                   f"<a href=\"/lookup\">Look up an address</a> for the exact ones.</p>")
    named = [o["geo_id"] for o in offs if o["geo_id"].startswith(LOCAL)] + [o["geo_id"] for o in state_offs]
    dnames = dict(_db().execute(
        f"SELECT id, name FROM geographies WHERE id IN ({','.join('?' * len(named))})", named).fetchall()) if named else {}
    vacant = res.get("vacant_districts", [])
    if not offs and not vacant:
        return ""
    rows, notes = [], []
    for o in offs:
        name = f'<a href="{E(o["website"])}" rel="nofollow noopener" target=_blank>{E(o["name"])}</a>' if o.get("website") else E(o["name"])
        party = PARTY.get(o.get("party") or "", o.get("party") or "")
        district = ""
        if o["geo_id"].startswith("us:congressional_district:"):
            code = o["geo_id"].rsplit(":", 1)[1]
            region = next((k for k, v in states().items() if v["fips"] == code[:2]), "")
            district = f' (<a href="/congressional-district/{cd_slug(code, region)}">{E(cd_label(code, region, True))}</a>)' if region else ""
        elif o["geo_id"].startswith(LOCAL):
            district = f" ({E(dnames.get(o['geo_id'], ''))})"
        elif o["geo_id"] in dnames:
            lvl = o["geo_id"].split(":")[1]
            district = f" ({E(leg_label(lvl, dnames[o['geo_id']], ''))})"
        contact = " · ".join(x for x in (E(o["phone"]) if o.get("phone") else "",
                                         f'<a href="{E(o["contact_form"])}" rel="nofollow noopener" target=_blank>contact form</a>' if o.get("contact_form") else "") if x)
        share = "" if not show_share else (f"<td class=text-end>{pct(o['share'])}</td>" if "share" in o else
                                           "<td class=text-end></td>" if o["geo_id"].startswith(LOCAL) else
                                           ("<td class=text-end>citywide</td>" if o["geo_id"].startswith("us:place:") else "<td class=text-end>statewide</td>"))
        rows.append(f"<tr><td>{E(o['office'])}{district}</td><td>{name}{f' ({E(party)})' if party else ''}</td><td>{contact}</td>{share}</tr>")
        if o.get("note") and o["note"] not in notes:
            notes.append(o["note"])
    for v in vacant:
        code = v.rsplit(":", 1)[1]
        region = next((k for k, s in states().items() if s["fips"] == code[:2]), "")
        rows.append(f"<tr><td>U.S. Representative ({E(cd_label(code, region, True))})</td><td>Vacant</td><td></td>{'<td></td>' if show_share else ''}</tr>")
    share_h = "<th class=text-end>Share of residents</th>" if show_share else ""
    note_html = "".join(f"<p class=note>{E(n)}</p>" for n in notes)
    attrib = "; ".join(s.get("attribution") or s.get("name") for s in res.get("sources", []) if s)
    return (f"<h2>{E(title)}</h2><div class=table-responsive><table class=table><tr><th>Office</th><th>Member</th><th>Contact</th>{share_h}</tr>{''.join(rows)}</table></div>"
            f"{summary}{note_html}<p class=note>Officials serving now (members of Congress until January 3, 2027)."
            f"{' Sources: ' + E(attrib) + '.' if attrib else ''}</p>")


def _natural(code: str) -> tuple:
    m = re.match(r"(.*?-)?(\d+)(.*)$", code)
    return (0, int(m.group(2)), m.group(3)) if m else (1, 0, code)


def local_districts_html(parent_id: str, level: str = "council_district", heading: str | None = None) -> str:
    """A city's council districts (or a county's board districts) with their members and 2020 residents."""
    db = _db()
    rows = db.execute("SELECT id, code, name, population, extra, source_id FROM geographies INDEXED BY ix_geo_parent "
                      "WHERE parent_id = ? AND level = ?", (parent_id, level)).fetchall()
    if not rows:
        return ""
    rows = sorted(rows, key=lambda r: _natural(r["code"]))
    held: dict[str, list] = {}
    for o in site._server().officials_for([r["id"] for r in rows]):
        held.setdefault(o["geo_id"], []).append(o)
    ex = json.loads(rows[0]["extra"] or "{}")
    body, title = ex.get("body") or "Council", ex.get("member_title") or "Member"
    site_url = ex.get("website")
    trs = "".join(
        f"<tr><td>{E(r['name'])}</td><td>{E(', '.join(o['name'] for o in held.get(r['id'], [])) or 'Not on record')}</td>"
        f"<td class=text-end>{r['population']:,}</td></tr>" for r in rows)
    src = db.execute("SELECT publisher, vintage, url FROM sources WHERE id = ?", (rows[0]["source_id"],)).fetchone()
    note = next((o["note"] for os_ in held.values() for o in os_ if o.get("note")), "")
    link = f' <a href="{E(site_url)}" rel="nofollow noopener" target=_blank>{E(body)} website</a>.' if site_url else ""
    return (f"<h2>{E(heading or body + ' districts')}</h2><table class=table><tr><th>District</th><th>{E(title)}</th>"
            f"<th class=text-end>Residents (2020)</th></tr>{trs}</table>"
            f"<p class=note>District lines: {E(src['publisher'] if src else '')}{', ' + E(src['vintage']) if src and src['vintage'] else ''}. "
            f"{E(note)}{link} <a href=\"/lookup\">Look up an address</a> to find its district.</p>")


def local_label(r) -> str:
    """'Newark Ward 1', 'Essex County District 3': a district named with the government it belongs to."""
    ex = _db().execute("SELECT extra FROM geographies WHERE id = ?", (r["id"],)).fetchone()
    of = json.loads(ex[0] or "{}").get("of") if ex else None
    return f"{of} {r['name']}" if of else r["name"]


def gov_links_html(items: list[tuple[str, str, str]]) -> str:
    """[(label, place name, geo_id)] -> official website links and a code-of-ordinances search, as a list."""
    from urllib.parse import quote_plus
    links = site._server().links_for([g for _, _, g in items])
    lis = []
    for label, name, gid in items:
        for l in links.get(gid, []):
            if l["kind"] == "website":
                lis.append(f'<li>{E(label)} website: <a href="{E(l["url"])}" rel="nofollow noopener" target=_blank>{E(l["url"])}</a></li>')
            elif l["kind"] == "council":
                lis.append(f'<li>{E(label)} council: <a href="{E(l["url"])}" rel="nofollow noopener" target=_blank>{E(l.get("label") or "council")}</a></li>')
        q = quote_plus(f'"{name}" code of ordinances municipal code')
        lis.append(f'<li>{E(label)} laws: <a href="https://www.google.com/search?q={q}" rel="nofollow noopener" '
                   f'target=_blank>search for the {E(name)} code of ordinances</a></li>')
    return f"<h2>Local government</h2><ul>{''.join(lis)}</ul>" if lis else ""


def crumbs(items: list[tuple[str, str]]) -> tuple[str, dict]:
    base = site.base_url()
    h = "".join(f'<li class=breadcrumb-item><a href="{E(u)}">{E(n)}</a></li>' if u else
                f'<li class="breadcrumb-item active" aria-current=page>{E(n)}</li>' for n, u in items)
    ld = {"@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i + 1, "name": n, **({"item": base + u} if u else {})}
        for i, (n, u) in enumerate(items)]}
    return f'<nav class=mt-3 aria-label=Breadcrumb><ol class="breadcrumb small mb-2">{h}</ol></nav>', ld


def faq_ld(pairs: list[tuple[str, str]]) -> dict:
    return {"@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in pairs]}


def mcp_box(call: str, note: str) -> str:
    return (f"<h2>Get this in your AI agent</h2><p class=note>{E(note)} Add <code>{E(site.base_url())}/mcp</code> to "
            f"Claude, ChatGPT, Cursor or Codex (free, no key; <a href=\"/#connect\">how</a>), then:</p><pre>{E(call)}</pre>")


# ---------- ZIP ----------

def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _city_phrase(cities: list) -> tuple[str, str]:
    """('Beverly Hills (62% of residents) and Los Angeles (38%)', a sentence about the part outside any city)."""
    if not cities:
        return "", ""
    if len(cities) == 1 and cities[0]["weight"] >= 0.995:
        return cities[0]["name"], ""
    parts = [f"{r['name']} ({pct(r['weight'])}{' of residents' if i == 0 else ''})" for i, r in enumerate(cities)]
    covered = sum(r["weight"] for r in cities)
    rest = f" {pct(1 - covered)} of its residents live outside city limits." if covered < 0.95 else ""
    return _join(parts), rest


@functools.lru_cache(maxsize=4096)
def zip_page(code: str) -> str | None:
    db = _db()
    z = db.execute("SELECT * FROM geographies WHERE id = ?", (f"us:zcta:{code}",)).fetchone()
    if not z:
        return None
    extra = json.loads(z["extra"] or "{}")
    rows = db.execute(
        "SELECT g.id, g.level, g.code, g.name, g.region, l.weight FROM geo_links l JOIN geographies g ON g.id = l.to_id "
        "WHERE l.from_id = ? ORDER BY g.level, l.weight DESC", (z["id"],)).fetchall()
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r["level"], []).append(r)
    st = states().get(z["region"], {"name": z["region"]})
    cities = [r for r in by.get("place", []) if r["weight"] >= 0.01]
    towns = [r for r in by.get("county_subdivision", []) if r["weight"] >= 0.01 and not statistical(r["name"])]
    counties = by.get("county", [])
    if cities and cities[0]["weight"] >= 0.2:
        place = cities[0]["name"]
    else:
        place = place_name(towns[0]["name"]) if towns else (place_name(counties[0]["name"]) if counties else st["name"])
    cds = [r for r in by.get("congressional_district", []) if r["weight"] > 0]
    where = f"{place}, {z['region']}"
    county_txt = _join([r["name"] + (f" ({pct(r['weight'])})" if len(counties) > 1 else "") for r in counties]) if counties else ""
    city_txt, rest = _city_phrase(cities)
    title = f"ZIP code {code} ({where}): city, county, congressional and legislative districts"
    if city_txt:
        answer = f"ZIP code {code} is in {city_txt}, in {county_txt or st['name']}, {st['name']}.{rest}"
    else:
        answer = f"ZIP code {code} is in {county_txt or st['name']}, {st['name']}, outside any city or Census-designated place."
    if cds:
        cd_parts = [f"{cd_label(r['code'], r['region'])} ({pct(r['weight'])})" if len(cds) > 1
                    else cd_label(r["code"], r["region"]) for r in cds]
        answer += f" It is in {_join(cd_parts)}."
    leg = []
    for level, noun in (("state_senate_district", "state senate"), ("state_house_district", "state house")):
        ds = [r for r in by.get(level, []) if r["weight"] > 0]
        if ds:
            names = [f"{leg_label(level, r['name'], r['region'])}" + (f" ({pct(r['weight'])})" if len(ds) > 1 else "")
                     for r in ds]
            leg.append(f"{'Its' if not leg else 'its'} {noun} {'districts are' if len(ds) > 1 else 'district is'} {_join(names)}")
    if leg:
        answer += " " + "; ".join(leg) + "."
    desc = answer if len(answer) <= 300 else answer[:297] + "…"

    def table(level: str, link=None) -> str:
        rs = by.get(level, [])
        if not rs:
            return ""
        body = "".join(
            f"<tr><td>{(link(r) if link else E(leg_label(level, r['name'], r['region'])))}</td><td class=text-end>{pct(r['weight']) if r['weight'] > 0 else 'land only'}</td></tr>"
            for r in rs)
        return f"<table class=table><tr><th>{E(LEVEL_NAMES[level])}</th><th class=text-end>Share of ZIP residents</th></tr>{body}</table>"

    cd_link = lambda r: f'<a href="/congressional-district/{cd_slug(r["code"], r["region"])}">{E(cd_label(r["code"], r["region"]))}</a> ({E(cd_label(r["code"], r["region"], True))})'
    city_link = lambda r: (f'<a href="/city/{r["region"].lower()}/{city_slug(r["id"])}">{E(r["name"])}</a>'
                           if city_slug(r["id"]) else E(r["name"]))
    precincts = by.get("precinct", [])
    split = len(cds) > 1
    facts = [(f"{z['population']:,}" if z["population"] is not None else "–", "residents (2020 Census)"),
             (f"{z['land_sqmi']:,.1f} sq mi" if z["land_sqmi"] else "–", "land area"),
             (str(len(by.get("place", []))), "cities and towns"),
             (str(len(cds)), "congressional district" + ("s" if len(cds) != 1 else "")),
             (str(len(precincts)), "voting precincts")]
    c_html, c_ld = crumbs([("Home", "/"), (st["name"], f"/state/{z['region'].lower()}"), (f"ZIP {code}", None)])
    also = f" It also crosses into {_join(extra['also_in'])}." if extra.get("also_in") else ""
    body = f"""{c_html}<h1>ZIP code {E(code)}: {E(where)}</h1>
<p class=lead>{E(answer)}</p>
{facts_html(facts)}
<p class="d-flex flex-wrap gap-2"><a class="btn btn-primary" href="/demo?zip={E(code)}">See it on the map</a><a class="btn btn-outline-secondary" href="/state/{E(z['region'].lower())}">All of {E(st['name'])}</a></p>
<h2>City and county</h2>{table('place', city_link) or '<p class=note>Outside any city or Census-designated place.</p>'}<br>{table('county')}<br>{table('county_subdivision')}
<h2>Congressional district{'s' if split else ''}</h2>{table('congressional_district', cd_link)}
{('<p class=note>This ZIP is split between districts. A mailing address in it could be in either; '
  '<a href="/demo?zip=' + E(code) + '">the map</a> or <code>locate_point</code> gives the district for an exact address.</p>') if split else ''}
{officials_html(site._server().find_officials(id=z["id"]), "Elected officials", show_share=True)}
{gov_links_html([(f"{r['name']}", f"{r['name']}, {st['name']}", r["id"]) for r in cities[:3]] + [(r["name"], f"{r['name']}, {st['name']}", r["id"]) for r in counties[:2]])}
<h2>State legislative districts</h2>{table('state_senate_district')}<br>{table('state_house_district')}
{('<h2>City council and county board districts</h2>' + table('council_district', lambda r: E(local_label(r))) + '<br>' + table('county_district', lambda r: E(local_label(r)))) if by.get('council_district') or by.get('county_district') else ''}
<h2>Voting precincts</h2><p>{len(precincts)} voting precinct{'s' if len(precincts) != 1 else ''} overlap ZIP {E(code)}.{E(also)}
<a href="/demo?zip={E(code)}">Map them</a>, with each precinct's share of the ZIP's residents.</p>
{mcp_box(f'related_geographies(id="us:zcta:{code}")', "Your agent can get these cities, counties, districts and precincts with their shares, and their GeoJSON boundaries, from Boundary Atlas.")}
<p class=note>ZIP {E(code)} here is the Census Bureau's ZIP Code Tabulation Area, which approximates the USPS ZIP Code;
PO-box-only ZIPs have none. Districts are the maps in force for the November 3, 2026 election.</p>"""
    qa = [(f"What city and county is ZIP code {code} in?", answer)]
    if cds:
        qa.append((f"What congressional district is ZIP code {code} in?", answer))
    ld = [c_ld, faq_ld(qa),
          {"@type": "Place", "name": f"ZIP Code {code}", "description": answer,
           "address": {"@type": "PostalAddress", "postalCode": code, "addressRegion": z["region"], "addressCountry": "US",
                       **({"addressLocality": cities[0]["name"]} if cities and cities[0]["weight"] >= 0.2 else {})},
           "containedInPlace": {"@type": "State", "name": st["name"]},
           **({"geo": {"@type": "GeoCoordinates", "latitude": z["lat"], "longitude": z["lon"]}} if z["lat"] else {})}]
    return layout(title, desc, f"/zip/{code}", body, ld)


# ---------- cities (Census places) ----------

def _without_local(res: dict) -> dict:
    """find_officials() minus council members, which the city page lists in their own table by district."""
    return {**res, "officials": [o for o in res.get("officials", []) if not o["geo_id"].startswith(LOCAL)]}



def _slugify(name: str) -> str:
    import unicodedata
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", n.lower()).strip("-") or "place"


@functools.lru_cache(maxsize=1)
def _city_slugs() -> tuple[dict, dict]:
    """(region, slug) -> place id, and place id -> slug. Same-name places in one state (a city and a CDP, or two CDPs)
    get the place code appended to every name but the most populous one."""
    rows = _db().execute("SELECT id, code, name, region, population FROM geographies WHERE level = 'place' "
                         "ORDER BY region, population DESC, code").fetchall()
    by_key, by_id = {}, {}
    for r in rows:
        base = _slugify(r["name"])
        slug = base if (r["region"], base) not in by_key else f"{base}-{r['code']}"
        by_key[(r["region"], slug)] = r["id"]
        by_id[r["id"]] = slug
    return by_key, by_id


def city_slug(gid: str) -> str | None:
    return _city_slugs()[1].get(gid)


@functools.lru_cache(maxsize=4096)
def city_page(region: str, slug: str) -> str | None:
    gid = _city_slugs()[0].get((region.upper(), slug))
    if not gid:
        return None
    db = _db()
    c = db.execute("SELECT * FROM geographies WHERE id = ?", (gid,)).fetchone()
    extra = json.loads(c["extra"] or "{}")
    st = states().get(c["region"], {"name": c["region"]})
    out = db.execute(
        "SELECT g.id, g.level, g.code, g.name, g.region, l.weight FROM geo_links l JOIN geographies g ON g.id = l.to_id "
        "WHERE l.from_id = ? ORDER BY g.level, l.weight DESC", (gid,)).fetchall()
    by: dict[str, list] = {}
    for r in out:
        by.setdefault(r["level"], []).append(r)
    zips = db.execute(
        "SELECT g.code, l.weight FROM geo_links l JOIN geographies g ON g.id = l.from_id "
        "WHERE l.to_id = ? AND g.level = 'zcta' ORDER BY g.code", (gid,)).fetchall()
    kind = extra.get("kind", "place")
    cdp = not extra.get("incorporated", True)
    label = f"{c['name']}, {st['name']}"
    counties = by.get("county", [])
    cds = by.get("congressional_district", [])
    lead = (f"{c['name']} is a Census-designated place (an unincorporated community) in" if cdp else
            f"{c['name']} is a {kind} in")
    county_txt = _join([r["name"] + (f" ({pct(r['weight'])}{' of residents' if i == 0 else ''})" if len(counties) > 1 else "")
                        for i, r in enumerate(counties)]) if counties else st["name"]
    answer = f"{lead} {county_txt}, {st['name']}" + (f", with {c['population']:,} residents in 2020." if c["population"] else ".")
    if cds:
        if len(cds) == 1:
            answer += f" It is in {cd_label(cds[0]['code'], cds[0]['region'])}."
        else:
            answer += (f" It spans {len(cds)} congressional districts: "
                       + _join([f"{cd_label(r['code'], r['region'], True)} ({pct(r['weight'])})" for r in cds]) + ".")
    single, multi = [], []
    for level, noun in (("state_senate_district", "state senate"), ("state_house_district", "state house")):
        ds = by.get(level, [])
        if len(ds) == 1:
            single.append(f"its {noun} district is {leg_label(level, ds[0]['name'], ds[0]['region'])}")
        elif ds:
            multi.append(f"{len(ds)} {noun}")
    if multi:
        answer += f" It spans {_join(multi)} districts."
    if single:
        answer += " " + "; ".join(single)[0].upper() + "; ".join(single)[1:] + "."
    desc = answer if len(answer) <= 300 else answer[:297] + "…"
    title = f"{label}: county, ZIP codes, congressional and legislative districts"

    def table(level: str, link=None) -> str:
        rs = by.get(level, [])
        if not rs:
            return ""
        rows_h = "".join(f"<tr><td>{link(r) if link else E(leg_label(level, r['name'], r['region']))}</td><td class=text-end>{pct(r['weight'])}</td></tr>"
                         for r in rs)
        return f"<table class=table><tr><th>{E(LEVEL_NAMES[level])}</th><th class=text-end>Share of residents</th></tr>{rows_h}</table>"

    cd_link = lambda r: f'<a href="/congressional-district/{cd_slug(r["code"], r["region"])}">{E(cd_label(r["code"], r["region"]))}</a> ({E(cd_label(r["code"], r["region"], True))})'
    zip_items = "".join(f'<li><a href="/zip/{r["code"]}">{r["code"]}</a>{"" if r["weight"] >= 0.995 else f" ({pct(r["weight"])})"}</li>'
                        for r in zips)
    c_html, c_ld = crumbs([("Home", "/"), (st["name"], f"/state/{c['region'].lower()}"), (c["name"], None)])
    facts = [(f"{c['population']:,}" if c["population"] else "–", "residents (2020 Census)"),
             (f"{c['land_sqmi']:,.1f} sq mi" if c["land_sqmi"] else "–", "land area"),
             (str(len(zips)), "ZIP codes"), (str(len(cds)), "congressional district" + ("s" if len(cds) != 1 else ""))]
    body = f"""{c_html}<h1>{E(label)}</h1><p class=lead>{E(answer)}</p>
{facts_html(facts)}
<h2>County</h2>{table('county')}
<h2>Congressional district{'s' if len(cds) != 1 else ''}</h2>{table('congressional_district', cd_link)}
{officials_html(_without_local(site._server().find_officials(id=gid)), "Elected officials", show_share=True)}
{local_districts_html(gid)}
{gov_links_html([(c['name'], label, gid)] + [(r["name"], f"{r['name']}, {st['name']}", r["id"]) for r in counties[:2]])}
<h2>State legislative districts</h2>{table('state_senate_district')}<br>{table('state_house_district')}
<h2>ZIP codes</h2><p class=note>Percentages mark ZIPs only partly in {E(c['name'])}: the share of that ZIP's residents
living in it.</p><ul class=grid-links>{zip_items or '<li>None on record</li>'}</ul>
{mcp_box(f'related_geographies(id="{gid}")', f"Your agent can get {c['name']}'s counties and districts with shares, its ZIP codes (level='zcta'), and its boundary as GeoJSON (get_boundaries).")}
<p class=note>{E(c['name'])} here is the Census Bureau's place boundary as of January 1, 2025{' (a Census-designated place, which has no municipal government)' if cdp else ''}.
Shares are of 2020 Census population. Districts are the maps in force for the November 3, 2026 election.</p>"""
    ld = [c_ld, faq_ld([(f"What county is {label} in?", answer),
                        (f"What congressional district is {label} in?", answer)]),
          {"@type": "City" if not cdp else "Place", "name": label, "description": answer,
           "containedInPlace": {"@type": "State", "name": st["name"]},
           **({"geo": {"@type": "GeoCoordinates", "latitude": c["lat"], "longitude": c["lon"]}} if c["lat"] else {})}]
    return layout(title, desc, f"/city/{c['region'].lower()}/{slug}", body, ld)


# ---------- congressional district ----------

@functools.lru_cache(maxsize=1024)
def cd_page(slug: str) -> str | None:
    d = cd_from_slug(slug)
    if not d:
        return None
    db = _db()
    region, code = d["region"], d["code"]
    st = states()[region]
    label, short = cd_label(code, region), cd_label(code, region, True)
    extra = json.loads(d["extra"] or "{}")
    units = db.execute(
        "SELECT g.id, g.level, g.code, g.name, l.weight FROM geo_links l JOIN geographies g ON g.id = l.from_id "
        "WHERE l.to_id = ? AND g.level IN ('county', 'county_subdivision', 'zcta', 'precinct') "
        "ORDER BY g.level, l.weight DESC, g.name", (d["id"],)).fetchall()
    by: dict[str, list] = {}
    for r in units:
        by.setdefault(r["level"], []).append(r)
    counties = by.get("county", [])
    zips = sorted(by.get("zcta", []), key=lambda r: r["code"])
    whole_zips = [r for r in zips if r["weight"] >= 0.9995]
    county_names = [r["name"] for r in counties[:6]]
    if len(counties) == 1:
        where = f"lies within {counties[0]['name']}"
    elif len(counties) <= 6:
        where = f"covers parts or all of {_join(county_names)}"
    else:
        where = f"covers parts or all of {len(counties)} counties, including {_join(county_names)}"
    seat = f" It elects a {DELEGATE[region]}." if region in DELEGATE else ""
    answer = (f"{label} ({short}) {where}, and {len(zips):,} ZIP codes ({len(whole_zips):,} wholly inside it). "
              + (f"Its 2020 population was {d['population']:,}." if d["population"] else "")
              + seat + " This is the map in force for the November 3, 2026 election.")
    title = f"{label} ({short}): counties, ZIP codes and precincts, 2026 map"
    c_html, c_ld = crumbs([("Home", "/"), (st["name"], f"/state/{region.lower()}"), (short, None)])
    county_rows = "".join(f"<tr><td>{E(r['name'])}</td><td class=text-end>{pct(r['weight'])}</td></tr>" for r in counties)
    zip_items = "".join(f'<li><a href="/zip/{r["code"]}">{r["code"]}</a>{"" if r["weight"] >= 0.9995 else f" ({pct(r["weight"])})"}</li>'
                        for r in zips)
    towns = by.get("county_subdivision", [])
    body = f"""{c_html}<h1>{E(label)} ({E(short)})</h1><p class=lead>{E(answer)}</p>
{facts_html([(f"{d['population']:,}", "residents (2020 Census)"), (str(len(counties)), "counties"), (f"{len(zips):,}", "ZIP codes"), (f"{len(by.get('precinct', [])):,}", "voting precincts")])}
{officials_html(site._server().find_officials(id=d["id"], state_legislators=False), "Who represents " + short)}
<h2>Counties</h2><table class=table><tr><th>County</th><th class=text-end>Share of the county's residents in {E(short)}</th></tr>{county_rows}</table>
<h2>ZIP codes</h2><p class=note>Percentages mark ZIPs only partly in {E(short)}: the share of that ZIP's residents inside it.</p>
<ul class=grid-links>{zip_items}</ul>
{f'<h2>Towns</h2><p>{E(_join([r["name"] for r in towns[:40]]))}{" and others" if len(towns) > 40 else ""}.</p>' if towns else ''}
{mcp_box(f'get_boundaries(id="{d["id"]}", children_level="precinct", include_districts=True)', f"Your agent can draw every precinct in {short}, or list them with population shares (related_geographies).")}"""
    ld = [c_ld, faq_ld([(f"What counties are in {label}?", answer)]),
          {"@type": "AdministrativeArea", "name": f"{label} ({short})", "description": answer,
           "containedInPlace": {"@type": "State", "name": st["name"]}}]
    return layout(title, answer[:300], f"/congressional-district/{slug}", body, ld)


# ---------- state ----------

@functools.lru_cache(maxsize=64)
def state_page(abbr: str) -> str | None:
    region = abbr.upper()
    if region not in states():
        return None
    db = _db()
    st = states()[region]
    n = dict(db.execute("SELECT level, COUNT(*) FROM geographies WHERE country = 'US' AND region = ? GROUP BY level",
                        (region,)).fetchall())
    cds = db.execute("SELECT code, region, population FROM geographies WHERE level = 'congressional_district' AND region = ? "
                     "ORDER BY code", (region,)).fetchall()
    zips = [r[0] for r in db.execute("SELECT code FROM geographies WHERE level = 'zcta' AND region = ? ORDER BY code", (region,))]
    houses = n.get("state_house_district", 0)
    answer = (f"{st['name']} has {len(cds)} congressional district{'s' if len(cds) != 1 else ''}, "
              f"{n.get('state_senate_district', 0)} state senate districts"
              + (f" and {houses} state house districts" if houses else " (a single-house legislature)")
              + f" under the maps in force for November 3, 2026, plus {n.get('precinct', 0):,} voting precincts, "
              f"{n.get('county', 0)} counties, {n.get('place', 0):,} cities, towns and Census-designated places, and "
              f"{len(zips):,} ZIP codes.")
    title = f"{st['name']}: cities, counties, ZIP codes, congressional and legislative districts (2026)"
    cities = db.execute("SELECT id, name, population FROM geographies WHERE level = 'place' AND region = ? "
                        "ORDER BY population DESC, name", (region,)).fetchall()
    c_html, c_ld = crumbs([("Home", "/"), ("States", "/states"), (st["name"], None)])
    cd_rows = "".join(f'<tr><td><a href="/congressional-district/{cd_slug(r["code"], r["region"])}">{E(cd_label(r["code"], r["region"]))}</a></td>'
                      f'<td>{E(cd_label(r["code"], r["region"], True))}</td><td class=text-end>{(r["population"] or 0):,}</td></tr>' for r in cds)
    zip_items = "".join(f'<li><a href="/zip/{z}">{z}</a></li>' for z in zips)
    city_items = "".join(f'<li><a href="/city/{region.lower()}/{city_slug(r["id"])}">{E(r["name"])}</a></li>'
                         for r in cities if city_slug(r["id"]))
    body = f"""{c_html}<h1>{E(st['name'])}: cities, counties, ZIP codes and districts</h1><p class=lead>{E(answer)}</p>
<h2>Cities and towns</h2><p class=note>Largest first. Each page lists the city's county, districts and ZIP codes.</p>
<ul class=grid-links>{city_items}</ul>
{officials_html(site._server().find_officials(id=f"us:state:{st['fips']}", state_legislators=False), "Members of Congress from " + st['name'])}
<h2>Congressional districts (2026)</h2><table class=table><tr><th>District</th><th>Short</th><th class=text-end>2020 population</th></tr>{cd_rows}</table>
<h2>ZIP codes in {E(st['name'])}</h2><p class=note>Each page lists the ZIP's congressional and legislative districts, with population shares where it's split.</p>
<ul class=grid-links>{zip_items}</ul>
{mcp_box(f'list_geographies(country="US", level="congressional_district", region="{region}")', f"Your agent can list, look up and map every district and precinct in {st['name']}.")}"""
    ld = [c_ld, faq_ld([(f"How many congressional districts does {st['name']} have?", answer)]),
          {"@type": "State", "name": st["name"], "description": answer}]
    return layout(title, answer[:300], f"/state/{abbr.lower()}", body, ld)


def states_index() -> str:
    items = "".join(f'<li><a href="/state/{r.lower()}">{E(v["name"])}</a></li>'
                    for r, v in sorted(states().items(), key=lambda kv: kv[1]["name"]))
    c_html, c_ld = crumbs([("Home", "/"), ("States", None)])
    body = f"""{c_html}<h1>Boundaries by state</h1><p class=lead>Cities, counties, ZIP codes, congressional and state
legislative districts and voting precincts for every state, DC and Puerto Rico; districts as in force for the
November 3, 2026 election.</p>
<ul class=grid-links>{items}</ul>"""
    return layout("Boundaries by state: cities, ZIP codes, counties and districts",
                  "Cities, counties, ZIP codes, congressional and state legislative districts and precincts for every US state, DC and Puerto Rico.",
                  "/states", body, [c_ld])


# ---------- which cities and counties have council / board districts ----------

def local_index() -> str:
    """Every city and county whose council or board districts are on file, by state."""
    db = _db()
    rows = db.execute(
        "SELECT p.id, p.name, p.region, d.level, COUNT(*) AS n, MAX(json_extract(d.extra, '$.body')) AS body, "
        "MAX(json_extract(d.extra, '$.of')) AS of_name, "
        "(SELECT COUNT(DISTINCT o.geo_id) FROM officials o JOIN geographies x ON x.id = o.geo_id "
        " WHERE x.parent_id = p.id AND x.level = d.level) AS held "
        "FROM geographies d JOIN geographies p ON p.id = d.parent_id "
        "WHERE d.level IN ('council_district', 'county_district') GROUP BY p.id, d.level").fetchall()
    st = states()
    by_state: dict[str, dict[str, list]] = {}
    for r in rows:
        by_state.setdefault(r["region"], {"council_district": [], "county_district": []})[r["level"]].append(r)
    n_city = sum(len(v["council_district"]) for v in by_state.values())
    n_county = sum(len(v["county_district"]) for v in by_state.values())
    n_members = sum(r["held"] for r in rows)

    def item(r) -> str:
        name = r["of_name"] or r["name"]
        slug = city_slug(r["id"]) if r["id"].startswith("us:place:") else None
        link = f'<a href="/city/{r["region"].lower()}/{slug}">{E(name)}</a>' if slug else E(name)
        who = "members named" if r["held"] >= r["n"] else (f"{r['held']} of {r['n']} members named" if r["held"] else "district lines only")
        return f"<li>{link}: {r['n']} {E(r['body'] or 'council')} districts, {who}</li>"

    parts = []
    for region in sorted(by_state, key=lambda rg: st.get(rg, {}).get("name", rg)):
        v = by_state[region]
        cities = sorted(v["council_district"], key=lambda r: r["of_name"] or r["name"])
        counties = sorted(v["county_district"], key=lambda r: r["of_name"] or r["name"])
        parts.append(f'<h2 id="{region.lower()}">{E(st.get(region, {}).get("name", region))}</h2>'
                     + (f"<h3>Cities and towns</h3><ul class=cov>{''.join(item(r) for r in cities)}</ul>" if cities else "")
                     + (f"<h3>Counties</h3><ul class=cov>{''.join(item(r) for r in counties)}</ul>" if counties else ""))
    c_html, c_ld = crumbs([("Home", "/"), ("City council and county board districts", None)])
    answer = (f"Boundary Atlas has council districts and wards for {n_city:,} {'city or town' if n_city == 1 else 'cities and towns'} and "
              f"county board districts for {n_county:,} count{'y' if n_county == 1 else 'ies'}, with the sitting member "
              f"named for {n_members:,} districts. Each map comes from an official GIS layer: "
              "the city's or county's own, or its state's.")
    body = f"""{c_html}<h1>City council and county board districts</h1>
<p class=lead>{E(answer)}</p>
<p><a class="btn btn-primary" href="/lookup">Find my council district</a></p>
<p class=note>Coverage starts with the largest cities and counties and grows entry by entry, plus whole states
where the state publishes one official layer (among them Michigan, Wisconsin, South Carolina, Arkansas and Oklahoma);
there is no national file of these districts. A city that isn't listed either has no map on file yet or elects its
whole council at large.
Members are read from the government's own map layer or roster and change after each election: confirm on the council's
website, linked from each city page.</p>
<p class=note>Building a product on these districts? <a href="/local-officials-data">Bulk files, higher limits and more
cities on request</a>.</p>
{''.join(parts) or '<p>None on file yet.</p>'}
{mcp_box('find_officials(lat=37.7599, lon=-122.4148)', "Your agent gets the council district, county board district and their members for any point, or the whole council with list_children on a city.")}"""
    css = "<style>ul.cov{columns:2;column-gap:32px;padding-left:18px}ul.cov li{margin:3px 0;break-inside:avoid}@media(max-width:700px){ul.cov{columns:1}}</style>"
    title = "City council and county board districts: which cities and counties are covered"
    return layout(title, answer, "/local-districts", css + body,
                  [c_ld, faq_ld([("Which cities have city council district maps in Boundary Atlas?", answer)])])


# ---------- sitemaps and routes ----------

def sitemap_urls(kind: str) -> list[str]:
    base = site.base_url()
    if kind == "zips":
        return [f"{base}/zip/{r[0]}" for r in _db().execute("SELECT code FROM geographies WHERE level = 'zcta' ORDER BY code")]
    if kind == "cities":
        by_key = _city_slugs()[0]
        return [f"{base}/city/{rg.lower()}/{sl}" for (rg, sl) in sorted(by_key)]
    from election_atlas import guides
    urls = [f"{base}{p}" for p in ("/", "/lookup", "/guides", "/compare", "/privacy", "/demo", "/states", "/local-districts",
                                   "/local-officials-data",                                    "/llms.txt", "/llms-full.txt")]
    urls += [f"{base}/guides/{g.slug}" for g in guides.GUIDES]
    urls += [f"{base}/state/{r.lower()}" for r in sorted(states())]
    urls += [f"{base}/congressional-district/{cd_slug(r[0], r[1])}" for r in _db().execute(
        "SELECT code, region FROM geographies WHERE level = 'congressional_district' ORDER BY code")]
    return urls


def urlset(urls: list[str]) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<url><loc>{E(u)}</loc></url>" for u in urls) + "</urlset>")


def not_found(what: str) -> Response:
    body = f'<h1>Not found</h1><p class=lead>{E(what)}</p><p><a href="/states">Browse by state</a> · <a href="/demo">Map demo</a></p>'
    return HTMLResponse(layout("Not found · Boundary Atlas", what, "/", body, []), status_code=404)


def register(mcp) -> None:
    @mcp.custom_route("/zip/{code}", methods=["GET"])
    async def zip_route(request: Request) -> Response:
        code = request.path_params["code"]
        page = zip_page(code) if re.fullmatch(r"[0-9]{5}", code) else None
        if page is None:
            return not_found(f"No ZIP Code Tabulation Area {code}. PO-box-only and single-building ZIPs have none.")
        return HTMLResponse(page, headers=CACHE)

    @mcp.custom_route("/congressional-district/{slug}", methods=["GET"])
    async def cd_route(request: Request) -> Response:
        slug = request.path_params["slug"].lower()
        page = cd_page(slug) if len(slug) <= 6 else None
        if page is None:
            return not_found(f"No congressional district {slug}. Use the state's code and number, e.g. nj-10 or ak-al.")
        return HTMLResponse(page, headers=CACHE)

    @mcp.custom_route("/state/{abbr}", methods=["GET"])
    async def state_route(request: Request) -> Response:
        abbr = request.path_params["abbr"]
        page = state_page(abbr) if re.fullmatch(r"[A-Za-z]{2}", abbr) else None
        if page is None:
            return not_found(f"No US state {abbr}.")
        return HTMLResponse(page, headers=CACHE)

    @mcp.custom_route("/states", methods=["GET"])
    async def states_route(request: Request) -> Response:
        return HTMLResponse(states_index(), headers=CACHE)

    @mcp.custom_route("/local-districts", methods=["GET"])
    async def local_route(request: Request) -> Response:
        return HTMLResponse(local_index(), headers=CACHE)

    @mcp.custom_route("/city/{region}/{slug}", methods=["GET"])
    async def city_route(request: Request) -> Response:
        region, slug = request.path_params["region"], request.path_params["slug"].lower()
        page = city_page(region, slug) if re.fullmatch(r"[A-Za-z]{2}", region) and len(slug) <= 80 else None
        if page is None:
            return not_found(f"No city or town {slug} in {region.upper()}. Browse the state's list of cities.")
        return HTMLResponse(page, headers=CACHE)

    for kind in ("pages", "zips", "cities"):
        def make(kind=kind):
            async def sm(request: Request) -> Response:
                return Response(urlset(sitemap_urls(kind)), media_type="application/xml", headers=CACHE)
            return sm
        mcp.custom_route(f"/sitemap-{kind}.xml", methods=["GET"])(make())
