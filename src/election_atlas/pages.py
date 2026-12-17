"""Crawlable fact pages, one per ZIP code, city, state and congressional district, generated from the atlas.

Assistants answer "what city / county / congressional district is ZIP 90210 in?" by citing a page that states it. Each page
leads with that answer in a plain sentence (with population shares where a ZIP is split), lists the counties, towns
and legislative districts, links to the map demo and to neighbouring pages, and shows the MCP call that returns the
same data. JSON-LD (Place, BreadcrumbList, FAQPage) restates the facts for machines.

  /zip/07102                       one per ZCTA (33,774)
  /city/il/chicago                 one per Census place (cities, towns and CDPs)
  /state/nj                        one per state, DC and Puerto Rico
  /congressional-district/nj-10    one per district in force for Nov 3, 2026 (at-large: /ak-al)
  /city/il/chicago/ward-42         one per city council district or ward on file (the district's own word and name)
  /county/mn/hennepin              one per county whose board (or consolidated council) districts are on file
  /county/mn/hennepin/district-3   one per county board district
  /states                          index
  /local-districts                 which cities and counties have districts on file, by state
  /sitemap-<kind>.xml for each kind in SITEMAP_KINDS (listed from /sitemap.xml), with lastmod where a date is on record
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

# ---------- Washington DC: council wards filed as state senate districts ----------
# DC has no state legislature. The Census Bureau files its eight council wards with the state senate districts and Open
# States lists the ward councilmembers as state senators, so the data says state_senate_district (ids ...:11001-11008).
# The data stays as it is; these helpers change what is shown.

DC_WARD_PREFIX = "us:state_senate_district:11"
DC_COUNCIL_PREFIX = "us:council_district:1150000-"


def is_dc_ward(geo_id: str) -> bool:
    """True for DC's council wards as the Census files them (us:state_senate_district:11001 ... 11008)."""
    return geo_id.startswith(DC_WARD_PREFIX)


def ward_no(geo_id: str) -> int | None:
    """The ward number of either DC record (state senate id or the city's own council district id), else None."""
    try:
        if is_dc_ward(geo_id):
            return int(geo_id.rsplit(":", 1)[1][2:])
        if geo_id.startswith(DC_COUNCIL_PREFIX):
            return int(geo_id[len(DC_COUNCIL_PREFIX):])
    except ValueError:
        pass
    return None


def level_name(level: str, region: str = "", plural: bool = False) -> str:
    """LEVEL_NAMES, except that DC's state_senate_district is a 'Council ward'. region is the USPS code or a geo id."""
    if level == "state_senate_district" and (region == "DC" or is_dc_ward(region)):
        return "Council wards" if plural else "Council ward"
    name = LEVEL_NAMES.get(level, level)
    return name + "s" if plural else name


def office_title(office: str, geo_id: str) -> str:
    """'State Senator' is a 'Councilmember' when the seat is a DC ward."""
    return "Councilmember" if is_dc_ward(geo_id) and office == "State Senator" else office


def dedupe_dc_wards(officials: list[dict]) -> list[dict]:
    """Drop the second record of a ward's member when both the Census ward (state senate) and the city's council
    district list them. The record that carries party and phone is kept; on a tie, the council district one."""
    def score(o):
        return bool(o.get("party")) + bool(o.get("phone"))
    best: dict[int, dict] = {}
    for o in officials:
        w = ward_no(o["geo_id"])
        if w is None:
            continue
        cur = best.get(w)
        if cur is None or score(o) > score(cur) or (score(o) == score(cur) and o["geo_id"].startswith(DC_COUNCIL_PREFIX)):
            best[w] = o
    return [o for o in officials if ward_no(o["geo_id"]) is None or best[ward_no(o["geo_id"])] is o]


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
    """The top bar. links: (label, href, shown on phones). Below 768 px the links flagged True stay in the bar beside
    the menu button and the rest fold into the menu; from 768 px every link sits in the bar. Bootstrap's script is not
    loaded, so the button toggles the menu with a short inline handler, and with scripts off the menu is simply open."""
    on_phone = "".join(f'<a class="nav-link text-nowrap" href="{E(h)}">{E(n)}</a>' for n, h, small in links if small)
    in_menu = "".join(f'<a class="nav-link text-nowrap{"" if not small else " d-none d-md-block"}" href="{E(h)}">{E(n)}</a>'
                      for n, h, small in links)
    toggle = ("var m=document.getElementById('site-menu');"
              "this.setAttribute('aria-expanded',m.classList.toggle('show'))")
    return ('<noscript><style>.navbar-toggler{display:none}.navbar-collapse.collapse{display:block}</style></noscript>'
            '<nav class="navbar navbar-expand-md bg-body-tertiary border-bottom"><div class=container>'
            '<a class="navbar-brand fw-semibold" href="/">Boundary Atlas</a>'
            f'<div class="navbar-nav flex-row ms-auto me-2 small d-md-none">{on_phone}</div>'
            '<button class=navbar-toggler type=button aria-controls=site-menu aria-expanded=false '
            f'aria-label="Menu" onclick="{toggle}"><span class=navbar-toggler-icon></span></button>'
            f'<div class="collapse navbar-collapse" id=site-menu><div class="navbar-nav ms-auto small">{in_menu}</div></div>'
            '</div></nav>')


def facts_html(pairs: list[tuple[str, str]]) -> str:
    """Key figures as a definition list on one ruled line."""
    return ('<dl class="facts d-flex flex-wrap column-gap-5 row-gap-2 border-top border-bottom py-3 my-3">' + "".join(
        f'<div><dt class="fs-5 fw-semibold">{E(a)}</dt><dd class="small text-body-secondary mb-0">{E(b)}</dd></div>'
        for a, b in pairs) + "</dl>")


def layout(title: str, desc: str, path: str, body: str, ld: list[dict], noindex: bool = False) -> str:
    base = site.base_url()
    url = f"{base}{path}"
    ld_json = json.dumps({"@context": "https://schema.org", "@graph": ld}, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">
<title>{E(title)}</title>{'<meta name=robots content=noindex>' if noindex else ''}<meta name=description content="{E(desc)}"><link rel=canonical href="{E(url)}">
<link rel=alternate type="text/markdown" href="/llms.txt" title="Boundary Atlas for agents (llms.txt)">
<meta property="og:type" content="website"><meta property="og:site_name" content="Boundary Atlas">
<meta property="og:title" content="{E(title)}"><meta property="og:description" content="{E(desc)}">
<meta property="og:url" content="{E(url)}"><meta property="og:image" content="{E(base)}/og.jpg">
<meta name="twitter:card" content="summary_large_image">{site.verification_meta()}
<script type="application/ld+json">{ld_json}</script>{head_css()}{google_tag()}</head>
<body>{navbar([("Look up an address", "/lookup", True), ("Guides", "/guides", False), ("Map", "/demo?zip=60611", False), ("States", "/states", False), ("Add to your agent", "/#connect", False), ("llms.txt", "/llms.txt", False)])}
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
    offs = dedupe_dc_wards(res.get("officials", []))
    state_offs = [o for o in offs if o["geo_id"].startswith(("us:state_senate_district:", "us:state_house_district:"))
                  and not is_dc_ward(o["geo_id"])]
    summary = ""
    if len(state_offs) > max_state:
        offs = [o for o in offs if o not in state_offs]
        n_d = len({o["geo_id"] for o in state_offs})
        summary = (f"<p class=note>Plus {len(state_offs)} state legislators across {n_d} districts. "
                   f"<a href=\"/lookup\">Look up an address</a> for the exact ones.</p>")
    named = [o["geo_id"] for o in offs if o["geo_id"].startswith(LOCAL) or is_dc_ward(o["geo_id"])] + [o["geo_id"] for o in state_offs]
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
        rows.append(f"<tr><td>{E(office_title(o['office'], o['geo_id']))}{district}</td><td>{name}{f' ({E(party)})' if party else ''}</td><td>{contact}</td>{share}</tr>")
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
            f"{summary}{note_html}<p class=note>Officials serving now, with members-elect of the 120th Congress (sworn in January 3, 2027) where the seat changes hands."
            f"{' Sources: ' + E(attrib) + '.' if attrib else ''}</p>")


_PARTY_SHORT = {**PARTY, "Democratic": "D"}
_SEAT_LEVELS = ("congressional_district", "state", "state_senate_district", "state_house_district")


def reps_sentence(res: dict, subject: str = "It") -> str:
    """A find_officials() result as one sentence for the top of a page: 'It is represented by U.S. Representative A (R);
    U.S. Senators B (R) and C (R); State Senator D (D); and State Representative E (D).'
    Where the area spans two or three districts of a kind, each member is named with the district ('A (R) in TX-11 or
    B (R) in TX-10, depending on the address'); past three only the count is given. A member-elect is a clause of their
    own with the date they take office. A mayor is named for a city, and for a ZIP nearly all inside one city."""
    offs = [o for o in dedupe_dc_wards(res.get("officials", [])) if o.get("status") != "undecided"]
    ids = sorted({o["geo_id"] for o in offs})
    dnames = dict(_db().execute(f"SELECT id, name FROM geographies WHERE id IN ({','.join('?' * len(ids))})",
                                ids).fetchall()) if ids else {}

    def who(o: dict) -> str:
        party = (o.get("party") or "").split("/")[0]   # 'Democratic/Working Families' -> D
        party = _PARTY_SHORT.get(party, party)
        return o["name"] + (f" ({party})" if party else "")

    def district(gid: str) -> str:
        level, code = gid.split(":")[1], gid.rsplit(":", 1)[1]
        if level == "congressional_district":
            region = next((k for k, v in states().items() if v["fips"] == code[:2]), "")
            return cd_label(code, region, True) if region else ""
        m = re.search(r"(District|Ward) \S+$", dnames.get(gid, ""))
        return m.group(0) if m else dnames.get(gid, "")

    # A sitting member who won their redrawn district is listed once, as its member-elect, with a note that they serve
    # until then under the previous map: they represent it now, so they are named as the member, not as an "-elect".
    serving = lambda o: o.get("status") != "member-elect" or "Serving until then" in (o.get("note") or "")
    clauses, vacant = [], ""
    for o in offs:
        if o["geo_id"].split(":")[1] in ("place", "county_subdivision") and o["office"].lower() == "mayor":
            if "share" not in o:
                clauses.append(f"Mayor {who(o)}")
            elif o["share"] >= 0.9:
                clauses.append(f"{place_name(dnames.get(o['geo_id'], ''))} Mayor {who(o)}".strip())
            break
    for level in _SEAT_LEVELS:
        groups: dict[str, list] = {}
        for o in offs:
            if o["geo_id"].split(":")[1] != level:
                continue
            if level == "state" and o["office"].removesuffix("-elect") != "U.S. Senator":
                continue   # the governor and the other statewide officers are in the table below
            groups.setdefault(o["geo_id"], []).append(o)
        if level == "congressional_district":
            if not groups and res.get("vacant_districts"):
                vacant = " Its U.S. House seat is vacant."
            elif groups:
                groups.update({v: [] for v in res.get("vacant_districts", [])})
        if not groups:
            continue
        share = lambda members: max((o.get("share", 1.0) for o in members), default=0.5)
        first = next(m for m in groups.values() if m)[0]
        office = office_title(first["office"].removesuffix("-elect"), first["geo_id"])
        total = len(groups)   # the count matches the districts counted in the sentence before
        if any(share(m) >= 0.02 for m in groups.values()):   # a district holding under 2% of residents is left to the table
            groups = {g: m for g, m in groups.items() if share(m) >= 0.02}
        split = len(groups) > 1
        if len(groups) > 3:
            clauses.append(f"one of {total} {office}s, depending on the address")
            continue
        ordered = sorted(groups.items(), key=lambda kv: -share(kv[1]))
        sitting, elect = [], []
        for gid, members in ordered:
            where = f" in {district(gid)}" if split and district(gid) else ""
            now = [o for o in members if serving(o)]
            if now:
                sitting.append((len(now), _join([who(o) for o in now]) + where))
            elif not members:
                sitting.append((1, "a vacant seat" + where))
            for o in members:
                if not serving(o):
                    when = f", from {long_date(o['takes_office'])}" if o.get("takes_office") else ""
                    elect.append(f"{office_title(o['office'], gid)} {who(o)}{where}{when}")
        if sitting:
            plural = "s" if max(n for n, _ in sitting) > 1 else ""
            names = [t for _, t in sitting]
            clauses.append(f"{office}{plural} " + (", ".join(names[:-1]) + " or " + names[-1] if len(names) > 1 else names[0])
                           + (", depending on the address" if split else ""))
        clauses += elect
    if not clauses:
        return vacant.strip()
    body = ", and ".join(clauses) if len(clauses) < 3 else "; ".join(clauses[:-1]) + "; and " + clauses[-1]
    return f"{subject} is represented by {body}.{vacant}"


def address_box(what: str) -> str:
    """The address form, for a place that spans districts: the exact answer needs the street address."""
    from election_atlas import lookup
    return (f"<p class=mb-2>{E(what)} crosses district lines, so the exact districts and officials depend on the street "
            f"address. Type yours:</p>{lookup.WIDGET_CSS}{lookup.widget_html(examples=False)}")


def legislative_section(region: str, table, council_shown: bool = False) -> str:
    """The 'State legislative districts' block of a ZIP or city page. DC has no legislature: its wards are shown as
    council wards (and left out when the page already lists the city's council districts), and it has no state house."""
    if region == "DC":
        return "" if council_shown or not table("state_senate_district") else (
            f"<h2>{level_name('state_senate_district', 'DC', True)}</h2>{table('state_senate_district')}")
    return f"<h2>State legislative districts</h2>{table('state_senate_district')}<br>{table('state_house_district')}"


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
        f"<tr><td>{district_link(r['id'], r['name'])}</td><td>{E(', '.join(o['name'] for o in held.get(r['id'], [])) or 'Not on record')}</td>"
        f"<td class=text-end>{(r['population'] or 0):,}</td></tr>" for r in rows)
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
    title = f"What district is ZIP code {code} in? {where}: congressional and state districts, county, representatives"
    if city_txt:
        place_answer = f"ZIP code {code} is in {city_txt}, in {county_txt or st['name']}, {st['name']}.{rest}"
    else:
        place_answer = f"ZIP code {code} is in {county_txt or st['name']}, {st['name']}, outside any city or Census-designated place."
    in_county = f", in {county_txt}" if county_txt else f", in {st['name']}"
    if len(cds) == 1:
        answer = f"ZIP code {code} ({where}) is in {cd_label(cds[0]['code'], cds[0]['region'])}{in_county}."
    elif cds:
        cd_parts = [f"{cd_label(r['code'], r['region'])} ({pct(r['weight'])}{' of residents' if i == 0 else ''})"
                    for i, r in enumerate(cds)]
        answer = f"ZIP code {code} ({where}) spans {len(cds)} congressional districts, {_join(cd_parts)}{in_county}."
    else:
        answer = f"ZIP code {code} ({where}) is{in_county[1:]}."
    leg, leg_split = [], False
    for level, noun in (("state_senate_district", "state senate"), ("state_house_district", "state house")):
        ds = [r for r in by.get(level, []) if r["weight"] > 0]
        leg_split = leg_split or len(ds) > 1
        if ds and level == "state_senate_district" and z["region"] == "DC":
            noun = level_name(level, "DC").lower()
        if ds:
            names = [f"{leg_label(level, r['name'], r['region'])}" + (f" ({pct(r['weight'])})" if len(ds) > 1 else "")
                     for r in ds]
            if z["region"] == "DC" and level == "state_senate_district":
                leg.append(f"Its {noun}{'s are' if len(ds) > 1 else ' is'} {_join(names)}")
            else:
                leg.append(f"{'Its' if not leg else 'its'} {noun} {'districts are' if len(ds) > 1 else 'district is'} {_join(names)}")
    officials = site._server().find_officials(id=z["id"])
    reps = reps_sentence(officials)
    desc = answer + (" " + reps if reps else "")   # the names before the state districts: search results cut it short
    desc = desc if len(desc) <= 300 else desc[:297] + "…"
    lead = answer + (" " + "; ".join(leg) + "." if leg else "") + (" " + reps if reps else "")

    def table(level: str, link=None) -> str:
        rs = by.get(level, [])
        if not rs:
            return ""
        body = "".join(
            f"<tr><td>{(link(r) if link else E(leg_label(level, r['name'], r['region'])))}</td><td class=text-end>{pct(r['weight']) if r['weight'] > 0 else 'land only'}</td></tr>"
            for r in rs)
        return f"<table class=table><tr><th>{E(level_name(level, rs[0]['region']))}</th><th class=text-end>Share of ZIP residents</th></tr>{body}</table>"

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
    body = f"""{c_html}<h1>What district is ZIP code {E(code)} in?</h1>
<p class=lead>{E(lead)}</p>
{address_box(f"ZIP code {code}") if split or leg_split else ''}
<p>{E(place_answer)}</p>
{facts_html(facts)}
<p class="d-flex flex-wrap gap-2"><a class="btn btn-primary" href="/demo?zip={E(code)}">See it on the map</a><a class="btn btn-outline-secondary" href="/state/{E(z['region'].lower())}">All of {E(st['name'])}</a></p>
<h2>City and county</h2>{table('place', city_link) or '<p class=note>Outside any city or Census-designated place.</p>'}<br>{table('county')}<br>{table('county_subdivision')}
<h2>Congressional district{'s' if split else ''}</h2>{table('congressional_district', cd_link)}
{officials_html(officials, "Elected officials", show_share=True)}
{gov_links_html([(f"{r['name']}", f"{r['name']}, {st['name']}", r["id"]) for r in cities[:3]] + [(r["name"], f"{r['name']}, {st['name']}", r["id"]) for r in counties[:2]])}
{legislative_section(z['region'], table, bool(by.get('council_district')))}
{('<h2>City council and county board districts</h2>' + table('council_district', lambda r: district_link(r["id"], local_label(r))) + '<br>' + table('county_district', lambda r: district_link(r["id"], local_label(r)))) if by.get('council_district') or by.get('county_district') else ''}
<h2>Voting precincts</h2><p>{len(precincts)} voting precinct{'s' if len(precincts) != 1 else ''} overlap ZIP {E(code)}.{E(also)}
<a href="/demo?zip={E(code)}">Map them</a>, with each precinct's share of the ZIP's residents.</p>
{mcp_box(f'related_geographies(id="us:zcta:{code}")', "Your agent can get these cities, counties, districts and precincts with their shares, and their GeoJSON boundaries, from Boundary Atlas.")}
<p class=note>ZIP {E(code)} here is the Census Bureau's ZIP Code Tabulation Area, which approximates the USPS ZIP Code;
PO-box-only ZIPs have none. Districts are the maps in force for the November 3, 2026 election.</p>"""
    qa = [(f"What district is ZIP code {code} in?", answer + (" " + "; ".join(leg) + "." if leg else ""))]
    if reps:
        qa.append((f"Who represents ZIP code {code}?", reps))
    qa.append((f"What city and county is ZIP code {code} in?", place_answer))
    ld = [c_ld, faq_ld(qa),
          {"@type": "Place", "name": f"ZIP Code {code}", "description": lead,
           "address": {"@type": "PostalAddress", "postalCode": code, "addressRegion": z["region"], "addressCountry": "US",
                       **({"addressLocality": cities[0]["name"]} if cities and cities[0]["weight"] >= 0.2 else {})},
           "containedInPlace": {"@type": "State", "name": st["name"]},
           **({"geo": {"@type": "GeoCoordinates", "latitude": z["lat"], "longitude": z["lon"]}} if z["lat"] else {})}]
    return layout(title, desc, f"/zip/{code}", body, ld)


# ---------- cities (Census places) ----------

def _without_local(res: dict) -> dict:
    """find_officials() minus council members, which the city page lists in their own table by district."""
    return {**res, "officials": [o for o in res.get("officials", []) if not o["geo_id"].startswith(LOCAL)]}



def _slugify(name: str, empty: str = "place") -> str:
    import unicodedata
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", n.lower()).strip("-") or empty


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
        if ds and level == "state_senate_district" and c["region"] == "DC":
            noun = level_name(level, "DC").lower()
        if len(ds) == 1:
            single.append(f"its {noun} district is {leg_label(level, ds[0]['name'], ds[0]['region'])}")
        elif ds:
            multi.append(f"{len(ds)} {noun}" if c["region"] != "DC" else f"{len(ds)} {level_name(level, 'DC', True).lower()}")
    if multi:
        answer += f" It spans {_join(multi)}{'' if c['region'] == 'DC' else ' districts'}."
    if single:
        answer += " " + "; ".join(single)[0].upper() + "; ".join(single)[1:] + "."
    title = f"What district is {label} in? County, congressional and state districts, representatives, ZIP codes"

    def table(level: str, link=None) -> str:
        rs = by.get(level, [])
        if not rs:
            return ""
        rows_h = "".join(f"<tr><td>{link(r) if link else E(leg_label(level, r['name'], r['region']))}</td><td class=text-end>{pct(r['weight'])}</td></tr>"
                         for r in rs)
        return f"<table class=table><tr><th>{E(level_name(level, rs[0]['region']))}</th><th class=text-end>Share of residents</th></tr>{rows_h}</table>"

    cd_link = lambda r: f'<a href="/congressional-district/{cd_slug(r["code"], r["region"])}">{E(cd_label(r["code"], r["region"]))}</a> ({E(cd_label(r["code"], r["region"], True))})'
    zip_items = "".join(f'<li><a href="/zip/{r["code"]}">{r["code"]}</a>{"" if r["weight"] >= 0.995 else f" ({pct(r["weight"])})"}</li>'
                        for r in zips)
    c_html, c_ld = crumbs([("Home", "/"), (st["name"], f"/state/{c['region'].lower()}"), (c["name"], None)])
    facts = [(f"{c['population']:,}" if c["population"] else "–", "residents (2020 Census)"),
             (f"{c['land_sqmi']:,.1f} sq mi" if c["land_sqmi"] else "–", "land area"),
             (str(len(zips)), "ZIP codes"), (str(len(cds)), "congressional district" + ("s" if len(cds) != 1 else ""))]
    council = local_districts_html(gid)
    offs = _without_local(site._server().find_officials(id=gid))
    reps = reps_sentence(offs)
    lead = answer + (" " + reps if reps else "")
    desc = lead if len(lead) <= 300 else lead[:297] + "…"
    if council and c["region"] == "DC":   # the ward members are in the council table just below: list them once
        offs = {**offs, "officials": [o for o in offs.get("officials", []) if not is_dc_ward(o["geo_id"])]}
    body = f"""{c_html}<h1>What district is {E(label)} in?</h1><p class=lead>{E(lead)}</p>
{address_box(c['name']) if len(cds) > 1 or multi else ''}
{facts_html(facts)}
<h2>County</h2>{table('county')}
<h2>Congressional district{'s' if len(cds) != 1 else ''}</h2>{table('congressional_district', cd_link)}
{officials_html(offs, "Elected officials", show_share=True)}
{council}
{gov_links_html([(c['name'], label, gid)] + [(r["name"], f"{r['name']}, {st['name']}", r["id"]) for r in counties[:2]])}
{legislative_section(c['region'], table, bool(council))}
<h2>ZIP codes</h2><p class=note>Percentages mark ZIPs only partly in {E(c['name'])}: the share of that ZIP's residents
living in it.</p><ul class=grid-links>{zip_items or '<li>None on record</li>'}</ul>
{mcp_box(f'related_geographies(id="{gid}")', f"Your agent can get {c['name']}'s counties and districts with shares, its ZIP codes (level='zcta'), and its boundary as GeoJSON (get_boundaries).")}
<p class=note>{E(c['name'])} here is the Census Bureau's place boundary as of January 1, 2025{' (a Census-designated place, which has no municipal government)' if cdp else ''}.
Shares are of 2020 Census population. Districts are the maps in force for the November 3, 2026 election.</p>"""
    ld = [c_ld, faq_ld([(f"What district is {label} in?", answer)]
                       + ([(f"Who represents {label}?", reps)] if reps else [])
                       + [(f"What county is {label} in?", answer)]),
          {"@type": "City" if not cdp else "Place", "name": label, "description": lead,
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
    title = f"Who represents {short}? {label}: representative, counties, ZIP codes, 2026 map"
    officials = site._server().find_officials(id=d["id"], state_legislators=False)
    reps = reps_sentence(officials, f"{label} ({short})")
    lead = f"{reps} It{answer.removeprefix(f'{label} ({short})')}" if reps else answer
    c_html, c_ld = crumbs([("Home", "/"), (st["name"], f"/state/{region.lower()}"), (short, None)])
    county_rows = "".join(f"<tr><td>{E(r['name'])}</td><td class=text-end>{pct(r['weight'])}</td></tr>" for r in counties)
    zip_items = "".join(f'<li><a href="/zip/{r["code"]}">{r["code"]}</a>{"" if r["weight"] >= 0.9995 else f" ({pct(r["weight"])})"}</li>'
                        for r in zips)
    towns = by.get("county_subdivision", [])
    body = f"""{c_html}<h1>{E(label)} ({E(short)})</h1><p class=lead>{E(lead)}</p>
{facts_html([(f"{d['population']:,}", "residents (2020 Census)"), (str(len(counties)), "counties"), (f"{len(zips):,}", "ZIP codes"), (f"{len(by.get('precinct', [])):,}", "voting precincts")])}
<p class="d-flex flex-wrap gap-2"><a class="btn btn-primary" href="/demo?district={E(d["id"])}">See it on the map</a><a class="btn btn-outline-secondary" href="/lookup">Find a district by address</a></p>
{officials_html(officials, "Who represents " + short)}
<h2>Counties</h2><table class=table><tr><th>County</th><th class=text-end>Share of the county's residents in {E(short)}</th></tr>{county_rows}</table>
<h2>ZIP codes</h2><p class=note>Percentages mark ZIPs only partly in {E(short)}: the share of that ZIP's residents inside it.</p>
<ul class=grid-links>{zip_items}</ul>
{f'<h2>Towns</h2><p>{E(_join([r["name"] for r in towns[:40]]))}{" and others" if len(towns) > 40 else ""}.</p>' if towns else ''}
{mcp_box(f'get_boundaries(id="{d["id"]}", children_level="precinct", include_districts=True)', f"Your agent can draw every precinct in {short}, or list them with population shares (related_geographies).")}"""
    ld = [c_ld, faq_ld(([(f"Who represents {short}?", reps)] if reps else []) + [(f"What counties are in {label}?", answer)]),
          {"@type": "AdministrativeArea", "name": f"{label} ({short})", "description": lead,
           "containedInPlace": {"@type": "State", "name": st["name"]}}]
    return layout(title, lead if len(lead) <= 300 else lead[:297] + "…", f"/congressional-district/{slug}", body, ld)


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
    if region == "DC":
        legislature = f"{n.get('state_senate_district', 0)} {level_name('state_senate_district', 'DC', True).lower()}"
    else:
        legislature = (f"{n.get('state_senate_district', 0)} state senate districts"
                       + (f" and {houses} state house districts" if houses else " (a single-house legislature)"))
    answer = (f"{st['name']} has {len(cds)} congressional district{'s' if len(cds) != 1 else ''}, "
              + legislature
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


# ---------- city council and county board districts: one page each ----------

LOCAL_LEVELS = ("council_district", "county_district")
COUNTY_SUFFIX = re.compile(r"\s+(County|Parish)$")
NOUNS = ("ward", "district", "precinct", "zone", "place", "post", "seat")
READ = re.compile(r"\bread (\d{4}-\d{2}-\d{2})")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
MAX_PRECINCTS_LISTED = 300


def long_date(iso: str) -> str:
    """'2026-11-20' -> 'November 20, 2026'."""
    y, m, d = iso.split("-")
    return f"{MONTHS[int(m) - 1]} {int(d)}, {y}"


def _natkey(text: str) -> list:
    """Sort key that reads numbers as numbers: 'P-2' before 'P-10'."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def district_noun(name: str) -> str:
    """The district's own word, as its name has it: 'Ward 42' -> 'ward', 'Supervisorial District 1' -> 'district'."""
    words = re.findall(r"[a-z]+", name.lower())
    return next((w for w in reversed(words) if w in NOUNS), "district")


def district_slugs(rows) -> dict[str, str]:
    """District id -> the last part of its address, for the districts of one government: the name as the data has
    it ('Ward 42' -> 'ward-42', 'Braddock District' -> 'braddock-district', 'District C' -> 'district-c').
    Two names that come out the same are kept apart by district code; the first in district order keeps the plain
    one, so adding a district never moves an address that already exists."""
    out: dict[str, str] = {}
    taken: set[str] = set()
    for r in sorted(rows, key=lambda r: (r["level"], _natural(r["code"]), r["code"])):
        base = _slugify(r["name"], "district")
        slug = base
        if slug in taken:
            slug = f"{base}-{_slugify(r['code'].split('-', 1)[-1], 'x')}"
        if slug in taken:
            slug = _slugify(f"{r['level']}-{r['code']}")   # the code is unique within its level
        taken.add(slug)
        out[r["id"]] = slug
    return out


@functools.lru_cache(maxsize=1)
def _district_index() -> tuple[dict[str, list[dict]], dict[str, dict]]:
    """(government id -> its districts in district order, district id -> district). Each district: id, level, code,
    name, parent_id, region, source_id, slug."""
    rows = _db().execute("SELECT id, level, code, name, parent_id, region, source_id FROM geographies "
                         "WHERE country = 'US' AND level IN ('council_district', 'county_district')").fetchall()
    by_parent: dict[str, list] = {}
    for r in rows:
        by_parent.setdefault(r["parent_id"], []).append(r)
    out: dict[str, list[dict]] = {}
    by_id: dict[str, dict] = {}
    for pid, rs in by_parent.items():
        slugs = district_slugs(rs)
        out[pid] = [{**dict(r), "slug": slugs[r["id"]]}
                    for r in sorted(rs, key=lambda r: (r["level"], _natural(r["code"]), r["code"]))]
        by_id.update((d["id"], d) for d in out[pid])
    return out, by_id


@functools.lru_cache(maxsize=1)
def _county_slugs() -> tuple[dict, dict]:
    """(region, slug) -> county id, and county id -> slug, over every county so an address never depends on which
    counties have districts on file. 'Hennepin County' -> 'hennepin', 'East Baton Rouge Parish' -> 'east-baton-rouge';
    other kinds keep their word ('Richmond city' -> 'richmond-city', apart from Richmond County)."""
    rows = _db().execute("SELECT id, code, name, region FROM geographies WHERE country = 'US' AND level = 'county' "
                         "ORDER BY region, code").fetchall()
    by_key, by_id = {}, {}
    for r in rows:
        base = _slugify(COUNTY_SUFFIX.sub("", r["name"]), "county")
        slug = base if (r["region"], base) not in by_key else f"{base}-{r['code']}"
        by_key[(r["region"], slug)] = r["id"]
        by_id[r["id"]] = slug
    return by_key, by_id


@functools.lru_cache(maxsize=1)
def _town_slugs() -> tuple[dict, dict]:
    """(region, slug) -> id and back, for the towns and townships that hold wards themselves (they have no Census
    place row, so no city page). They share /city/{st}/ with the cities: 'Trumbull town' -> 'trumbull-town'. A name
    that several towns in the state share takes its county ('abington-township-montgomery'), whether or not the
    others have wards on file."""
    towns = [pid for pid in _district_index()[0] if pid.startswith("us:county_subdivision:")]
    if not towns:
        return {}, {}
    db = _db()
    rows = db.execute(f"SELECT id, code, name, region, parent_id FROM geographies WHERE id IN ({','.join('?' * len(towns))}) "
                      "ORDER BY code", towns).fetchall()
    shared: dict[tuple, int] = {}
    for region in {r["region"] for r in rows}:
        for (name,) in db.execute("SELECT name FROM geographies WHERE country = 'US' AND level = 'county_subdivision' "
                                  "AND region = ?", (region,)):
            shared[(region, name)] = shared.get((region, name), 0) + 1
    cities = _city_slugs()[0]
    by_key, by_id = {}, {}
    for r in rows:
        base = _slugify(r["name"], "town")
        slug = base
        if shared.get((r["region"], r["name"]), 0) > 1 or (r["region"], slug) in cities:
            slug = f"{base}-{_county_slugs()[1].get(r['parent_id'], r['code'])}"
        if (r["region"], slug) in cities or (r["region"], slug) in by_key:
            slug = f"{base}-{r['code']}"
        by_key[(r["region"], slug)] = r["id"]
        by_id[r["id"]] = slug
    return by_key, by_id


def gov_path(pid: str, region: str) -> str | None:
    """The page of a government that has districts: a city, a town or township, or a county."""
    if pid.startswith("us:place:"):
        kind, slug = "city", city_slug(pid)
    elif pid.startswith("us:county_subdivision:"):
        kind, slug = "city", _town_slugs()[1].get(pid)
    elif pid.startswith("us:county:") and pid in _district_index()[0]:
        kind, slug = "county", _county_slugs()[1].get(pid)
    else:
        return None
    return f"/{kind}/{region.lower()}/{slug}" if slug else None


def district_path(gid: str) -> str | None:
    """'/city/il/chicago/ward-42', '/county/mn/hennepin/district-3'."""
    d = _district_index()[1].get(gid)
    base = gov_path(d["parent_id"], d["region"]) if d else None
    return f"{base}/{d['slug']}" if base else None


def district_link(gid: str, text: str) -> str:
    path = district_path(gid)
    return f'<a href="{E(path)}">{E(text)}</a>' if path else E(text)


@functools.lru_cache(maxsize=1)
def _reviewed_by_source() -> dict[str, str]:
    """Source id -> the day its layer and members were read (the registry's `reviewed`, as the loader recorded it)."""
    ids = sorted({d["source_id"] for d in _district_index()[1].values()})
    out = {}
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        for sid, notes in _db().execute(f"SELECT id, notes FROM sources WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            m = READ.search(notes or "")
            if m:
                out[sid] = m.group(1)
    return out


@functools.lru_cache(maxsize=4096)
def reviewed_on(pid: str, level: str) -> str | None:
    """The day a government's districts and members were last reviewed (ISO date), or None when none is on record.
    From the source row; failing that, from the latest 'read' date on its members."""
    ds = [d for d in _district_index()[0].get(pid, []) if d["level"] == level]
    if not ds:
        return None
    got = _reviewed_by_source().get(ds[0]["source_id"])
    if got:
        return got
    dates = [m.group(1) for o in site._server().officials_for([d["id"] for d in ds])
             if (m := READ.search(o.get("note") or ""))]
    return max(dates) if dates else None


@functools.lru_cache(maxsize=1)
def _district_facts() -> tuple[frozenset, frozenset]:
    """(districts with a member named, districts with any ZIP or precinct link)."""
    db = _db()
    held, linked = set(), set()
    for level in LOCAL_LEVELS:
        lo, hi = f"us:{level}:", f"us:{level};"   # ';' sorts right after ':'
        linked |= {r[0] for r in db.execute("SELECT DISTINCT to_id FROM geo_links WHERE to_id >= ? AND to_id < ?", (lo, hi))}
        try:
            held |= {r[0] for r in db.execute("SELECT DISTINCT geo_id FROM officials WHERE geo_id >= ? AND geo_id < ?", (lo, hi))}
        except Exception:   # a database built before the officials table existed
            pass
    return frozenset(held), frozenset(linked)


def district_indexable(gid: str) -> bool:
    """A district page that names no member has too little to say to a searcher asking who holds the seat: it is
    served, marked noindex and left out of the sitemap. Search engines have already passed over the site's thinner
    templated pages, so only pages with a named member are offered to them."""
    held, _linked = _district_facts()
    return gid in held


def _district_overlaps(gid: str) -> list[dict]:
    """The congressional and state legislative districts a local district falls in, each with its share of the local
    district's 2020 residents. Nothing links these levels directly; both are linked from voting precincts, so the
    share is summed over them: precinct residents x share in the local district x share in the other district.
    That is exact wherever a precinct lies wholly inside either one (`sure`), and an estimate for a precinct split by
    both. A district is kept when some of it is sure or its share reaches 1%."""
    rows = _db().execute(
        "SELECT t.id, t.level, t.code, t.name, t.region, SUM(p.population * a.weight * b.weight) AS pop, "
        "SUM(CASE WHEN a.weight >= 0.9995 OR b.weight >= 0.9995 THEN p.population * a.weight * b.weight ELSE 0 END) AS sure "
        "FROM geo_links a JOIN geographies p ON p.id = a.from_id JOIN geo_links b ON b.from_id = a.from_id "
        "JOIN geographies t ON t.id = b.to_id WHERE a.to_id = ? AND p.level = 'precinct' "
        "AND t.level IN ('congressional_district', 'state_senate_district', 'state_house_district') "
        "GROUP BY t.id ORDER BY t.level, pop DESC, t.code", (gid,)).fetchall()
    total: dict[str, float] = {}
    for r in rows:
        total[r["level"]] = total.get(r["level"], 0) + (r["pop"] or 0)
    out = []
    for r in rows:
        share = (r["pop"] or 0) / total[r["level"]] if total.get(r["level"]) else 0
        if (r["sure"] or 0) > 0 or share >= 0.01:
            out.append({**dict(r), "weight": share})
    return out


@functools.lru_cache(maxsize=512)
def _neighbours(pid: str, level: str) -> dict[str, tuple[str, ...]]:
    """District id -> the districts of the same government that share a stretch of boundary with it (a corner is not
    enough). The shapes of one government are stored as one coverage, so neighbours have identical edges."""
    ids = [d["id"] for d in _district_index()[0].get(pid, []) if d["level"] == level]
    if len(ids) < 2:
        return {}
    import numpy as np
    import shapely
    from election_atlas import boundaries
    try:
        shapes = boundaries.load(_db(), ids)
        have = [i for i in ids if shapes.get(i) is not None]
        arr = np.array([shapes[i] for i in have], dtype=object)
        a, b = shapely.STRtree(arr).query(arr, predicate="intersects")
        near: dict[str, list[str]] = {}
        for i, j in zip(a.tolist(), b.tolist()):
            if i < j:
                shared = shapely.intersection(arr[i], arr[j])
                if shared.length > 1e-4:   # about 10 m of common line (or an overlap)
                    near.setdefault(have[i], []).append(have[j])
                    near.setdefault(have[j], []).append(have[i])
    except Exception:   # no stored shapes, or one that can't be read: the page goes without this part
        return {}
    order = {g: n for n, g in enumerate(ids)}
    return {g: tuple(sorted(v, key=order.get)) for g, v in near.items()}


def agent_box(call: str, note: str) -> str:
    return (f"<h2>Get this in your AI agent</h2><p class=note>{E(note)} Add <code>{E(site.base_url())}/mcp</code> to "
            f"Claude, ChatGPT, Cursor or Codex (<a href=\"/#connect\">how</a>), then:</p><pre>{E(call)}</pre>")


def _a(word: str) -> str:
    return f"{'an' if word[:1].lower() in 'aeiou' else 'a'} {word}"


def _source_html(source_id: str, reviewed: str | None, what: str, full: bool = True) -> str:
    """Where the lines come from, when they were last reviewed, and how to report an error. `full` is the district
    page's own section; otherwise one note under a table that already names the publisher."""
    src = _db().execute("SELECT publisher, vintage, url FROM sources WHERE id = ?", (source_id,)).fetchone()
    link = (f' <a href="{E(src["url"])}" rel="nofollow noopener" target=_blank>Source layer</a>.'
            if src and (src["url"] or "").startswith("http") else "")
    when = (f'Last reviewed: <time datetime="{E(reviewed)}">{E(long_date(reviewed))}</time>. ' if reviewed else "")
    tail = (f"Seats change after elections, and {E(what)} can be redrawn. If something here is wrong, tell us with the "
            "<a href=\"#\" data-fb-open>Feedback</a> button on this page.")
    if not full:
        return f"<p class=note>{when}{link.strip()} {tail}</p>"
    line = (f"<p>Boundary: {E(src['publisher'])}{'. Map: ' + E(src['vintage'].rstrip('.')) if src['vintage'] else ''}.{link}</p>"
            if src else "")
    return f"<h2>Source and review date</h2>{line}<p>{when}{tail}</p>"


def district_page(kind: str, region: str, gov_slug: str, slug: str) -> str | None:
    """One council district or ward under /city/, or one county board district under /county/ (None: no such page)."""
    key = (region.upper(), gov_slug)
    pid = _county_slugs()[0].get(key) if kind == "county" else (_city_slugs()[0].get(key) or _town_slugs()[0].get(key))
    d0 = next((x for x in _district_index()[0].get(pid, []) if x["slug"] == slug), None) if pid else None
    return _district_html(d0["id"]) if d0 else None


@functools.lru_cache(maxsize=2048)
def _district_html(gid: str) -> str:
    d0 = _district_index()[1][gid]
    pid, slug = d0["parent_id"], d0["slug"]
    db = _db()
    d = db.execute("SELECT * FROM geographies WHERE id = ?", (gid,)).fetchone()
    p = db.execute("SELECT id, name, level FROM geographies WHERE id = ?", (pid,)).fetchone()
    level = d["level"]
    ex = json.loads(d["extra"] or "{}")
    st = states().get(d["region"], {"name": d["region"]})
    county = level == "county_district"
    home = ex.get("of") or (p["name"] if p["level"] == "county" else place_name(p["name"]))
    label = f"{home} {d['name']}"
    noun = district_noun(d["name"])
    body_name = re.sub(r"\s*\(.*?\)", "", ex.get("body") or ("County Board" if county else "City Council")).strip()
    members = site._server().officials_for([gid])
    office = (members[0]["office"] if members else ex.get("member_title")) or ("County Commissioner" if county else "Council Member")
    reviewed = reviewed_on(pid, level)
    as_of = f", as of the last review on {long_date(reviewed)}" if reviewed else ""
    home_path = gov_path(pid, d["region"])
    path = f"{home_path}/{slug}"
    siblings = [x for x in _district_index()[0][pid] if x["level"] == level]

    links = db.execute("SELECT g.level, g.code, g.name, g.population, l.weight FROM geo_links l JOIN geographies g "
                       "ON g.id = l.from_id WHERE l.to_id = ? AND g.level IN ('zcta', 'precinct')", (gid,)).fetchall()
    zips = sorted((r for r in links if r["level"] == "zcta"), key=lambda r: r["code"])
    precincts = sorted((r for r in links if r["level"] == "precinct"), key=lambda r: _natkey(r["name"]))
    over: dict[str, list] = {}
    for r in _district_overlaps(gid):
        over.setdefault(r["level"], []).append(r)
    cds = over.get("congressional_district", [])

    # the answer, in plain sentences
    answer = (f"{label} is {_a(body_name)} {noun} in {home}, {st['name']}"
              + (f", with {d['population']:,} residents in the 2020 Census." if d["population"] else "."))
    names = [o["name"] for o in members]
    if names and not reviewed:   # never a present-tense claim without the day it was checked
        who = f"{_join(names)} {'is' if len(names) == 1 else 'are'} on record here as {office.lower()}, with no review date."
    elif len(names) == 1:
        who = f"Its {office.lower()} is {names[0]}{as_of}."
    elif names:
        who = f"Its members are {_join(names)} ({office}){as_of}."
    else:
        who = f"No member is on record here for this {noun}."
    answer += " " + who
    zip_txt = ""
    if zips:
        top = sorted(zips, key=lambda r: -(r["population"] or 0) * (r["weight"] or 0))[:3]
        if len(zips) <= 3:
            zip_txt = f"It overlaps ZIP code{'s' if len(zips) != 1 else ''} {_join([r['code'] for r in zips])}."
        else:
            zip_txt = (f"It overlaps {len(zips)} ZIP codes; the ones with the most of its residents are "
                       f"{_join([r['code'] for r in top])}.")
        answer += " " + zip_txt
    cd_txt = ""
    if len(cds) == 1:
        cd_txt = f"It is in {cd_label(cds[0]['code'], cds[0]['region'])}."
    elif cds:
        cd_txt = (f"It spans {len(cds)} congressional districts: "
                  + _join([f"{cd_label(r['code'], r['region'], True)} ({pct(r['weight'])})" for r in cds]) + ".")
    if cd_txt:
        answer += " " + cd_txt
    desc = answer if len(answer) <= 300 else answer[:297] + "…"
    # the member's title only where a member is named: a page must not promise a name it does not have
    title = f"{label}, {st['name']}: " + (f"{office.lower()}, map{' and ZIP codes' if zips else ''}" if names else
                                          _join(["map"] + ["ZIP codes"] * bool(zips) + ["districts"] * bool(over)))

    # who holds the seat
    site_url = ex.get("website")
    if members:
        rows_h = "".join(f"<tr><td>{E(o['office'])}</td><td>{E(o['name'])}</td></tr>" for o in members)
        origin = next((o["note"].split(", read ")[0] for o in members if ", read " in (o.get("note") or "")), "")
        seat = (f"<table class=table><tr><th>Title</th><th>Member</th></tr>{rows_h}</table>"
                f"<p class=note>{E(origin + '. ' if origin else '')}"
                + (f"Last reviewed {E(long_date(reviewed))}. " if reviewed else "")
                + "Seats change after elections.</p>")
    else:
        seat = f"<p>No member is on record here for this {E(noun)}. The boundary is on file; the name is not.</p>"
    own = site._server().links_for([pid]).get(pid, [])
    site_url = (site_url or next((l["url"] for l in own if l["kind"] == "council"), None)
                or next((o["website"] for o in members if o.get("website")), None))
    city_url = next((l["url"] for l in own if l["kind"] == "website"), None)
    if site_url:
        seat += (f'<p>The {E(body_name)}\'s own page: <a href="{E(site_url)}" rel="nofollow noopener" target=_blank>'
                 f"{E(site_url)}</a></p>")
    elif city_url:
        seat += (f'<p>{E(home)}\'s own website: <a href="{E(city_url)}" rel="nofollow noopener" target=_blank>'
                 f"{E(city_url)}</a></p>")

    def table(lv: str, link=None) -> str:
        rs = over.get(lv, [])
        if not rs:
            return ""
        body = "".join(f"<tr><td>{link(r) if link else E(leg_label(lv, r['name'], r['region']))}</td>"
                       f"<td class=text-end>{E(pct(r['weight']))}</td></tr>" for r in rs)
        return (f"<table class=table><tr><th>{E(LEVEL_NAMES[lv])}</th><th class=text-end>Share of the {E(noun)}'s residents"
                f"</th></tr>{body}</table>")

    cd_link = lambda r: f'<a href="/congressional-district/{cd_slug(r["code"], r["region"])}">{E(cd_label(r["code"], r["region"]))}</a> ({E(cd_label(r["code"], r["region"], True))})'
    districts_h = ""
    if over:
        districts_h = (f"<h2>Congressional and state legislative districts</h2>{table('congressional_district', cd_link)}"
                       f"{table('state_senate_district')}{table('state_house_district')}"
                       f"<p class=note>Shares are of 2020 Census residents, added up from the voting precincts in the "
                       f"{E(noun)}; where one precinct is split by both lines the share is an estimate. Districts are the maps "
                       "in force for the November 3, 2026 election. <a href=\"/lookup\">Look up an address</a> for an exact answer.</p>")
    zips_h = ""
    if zips:
        items = "".join(f'<li><a href="/zip/{E(r["code"])}">{E(r["code"])}</a>{"" if (r["weight"] or 0) >= 0.995 else f" ({E(pct(r["weight"]))})"}</li>'
                        for r in zips)
        zips_h = (f"<h2>ZIP codes</h2><p class=note>Percentages mark ZIPs only partly in {E(d['name'])}: the share of that "
                  f"ZIP's residents living in it.</p><ul class=grid-links>{items}</ul>")
    precincts_h = ""
    if precincts:
        shown = precincts[:MAX_PRECINCTS_LISTED]
        items = "".join(f'<li>{E(r["name"])}{"" if (r["weight"] or 0) >= 0.995 else f" ({E(pct(r["weight"]))})"}</li>' for r in shown)
        more = (f"<p class=note>The first {len(shown)} of {len(precincts):,} are listed.</p>" if len(precincts) > len(shown) else "")
        precincts_h = (f"<h2>Voting precincts</h2><p>{len(precincts):,} voting precinct{'s' if len(precincts) != 1 else ''} "
                       f"overlap{'s' if len(precincts) == 1 else ''} {E(label)}. Percentages mark precincts only partly in it.</p>"
                       f"<ul class=grid-links>{items}</ul>{more}")
    by_id = _district_index()[1]
    near = [by_id[g] for g in _neighbours(pid, level).get(gid, ())]
    near_h = ""
    if near:
        near_h = (f"<h2>Neighbouring {E(noun)}s</h2><ul class=grid-links>"
                  + "".join(f'<li><a href="{E(home_path)}/{E(x["slug"])}">{E(x["name"])}</a></li>' for x in near) + "</ul>")
    all_h = (f'<p><a href="{E(home_path)}">All {len(siblings)} {E(body_name)} {E(noun)}s in {E(home)}</a></p>'
             if len(siblings) > 1 else "")
    map_btn = f'<a class="btn btn-primary" href="/demo?district={E(d["id"])}">See it on the map</a>'
    c_html, c_ld = crumbs([("Home", "/"), (st["name"], f"/state/{d['region'].lower()}"), (home, home_path), (d["name"], None)])
    facts = [(f"{d['population']:,}" if d["population"] else "–", "residents (2020 Census)"),
             (f"{d['land_sqmi']:,.1f} sq mi" if d["land_sqmi"] else "–", "area"),
             (str(len(zips)), "ZIP code" + ("s" if len(zips) != 1 else "")),
             (f"{len(precincts):,}", "voting precinct" + ("s" if len(precincts) != 1 else ""))]
    body = f"""{c_html}<h1>{E(label)}</h1><p class=lead>{E(answer)}</p>
{facts_html(facts)}
<p class="d-flex flex-wrap gap-2">{map_btn}<a class="btn btn-outline-secondary" href="{E(home_path)}">{E(home)}</a><a class="btn btn-outline-secondary" href="/lookup">Find a {E(noun)} by address</a></p>
<h2>Who holds the seat</h2>{seat}
{zips_h}
{districts_h}
{precincts_h}
{near_h}{all_h}
{_source_html(d['source_id'], reviewed, f"a {noun} map")}
{agent_box(f'find_officials(id="{gid}")', f"Your agent can get this {noun}'s member, its ZIP codes and precincts (related_geographies) and its boundary as GeoJSON (get_boundaries).")}"""
    qa = [(f"Who is the {office.lower()} for {label}?", who)]
    if zips:
        qa.append((f"What ZIP codes are in {label}?", zip_txt))
    if cd_txt:
        qa.append((f"What congressional district is {label} in?", cd_txt))
    ld = [c_ld, faq_ld(qa),
          {"@type": "AdministrativeArea", "name": f"{label}, {st['name']}", "description": answer,
           "containedInPlace": {"@type": "AdministrativeArea" if p["level"] == "county" else "City", "name": f"{home}, {st['name']}"},
           **({"geo": {"@type": "GeoCoordinates", "latitude": d["lat"], "longitude": d["lon"]}} if d["lat"] is not None else {})},
          {"@type": "WebPage", "url": site.base_url() + path, "name": title, **({"dateModified": reviewed} if reviewed else {})}]
    return layout(title, desc, path, body, ld, noindex=not district_indexable(gid))


def gov_page(kind: str, region: str, slug: str) -> str | None:
    """A county whose board (or consolidated council) districts are on file (kind 'county'), or a town or township
    that holds wards itself (kind 'city', beside the cities). None: no such page."""
    key = (region.upper(), slug)
    pid = _county_slugs()[0].get(key) if kind == "county" else _town_slugs()[0].get(key)
    return _gov_html(pid) if pid and pid in _district_index()[0] else None


@functools.lru_cache(maxsize=1024)
def _gov_html(pid: str) -> str:
    """Its districts and members, then the facts a city page gives where the atlas holds them."""
    ds = _district_index()[0][pid]
    db = _db()
    c = db.execute("SELECT * FROM geographies WHERE id = ?", (pid,)).fetchone()
    st = states().get(c["region"], {"name": c["region"]})
    is_county = c["level"] == "county"
    label = f"{c['name']}, {st['name']}"
    path = gov_path(pid, c["region"])
    out = db.execute(
        "SELECT g.id, g.level, g.code, g.name, g.region, l.weight FROM geo_links l JOIN geographies g ON g.id = l.to_id "
        "WHERE l.from_id = ? ORDER BY g.level, l.weight DESC", (pid,)).fetchall()
    by: dict[str, list] = {}
    for r in out:
        by.setdefault(r["level"], []).append(r)
    inside = db.execute(
        "SELECT g.id, g.level, g.code, g.name, g.region, g.population, l.weight FROM geo_links l JOIN geographies g "
        "ON g.id = l.from_id WHERE l.to_id = ? AND g.level IN ('zcta', 'place') ORDER BY g.code", (pid,)).fetchall()
    zips = [r for r in inside if r["level"] == "zcta"]
    cities = sorted((r for r in inside if r["level"] == "place" and city_slug(r["id"])),
                    key=lambda r: (-(r["population"] or 0), r["name"]))
    cds = by.get("congressional_district", [])
    held, _ = _district_facts()
    levels = [lv for lv in LOCAL_LEVELS if any(d["level"] == lv for d in ds)]
    parts, tables, reviews, offices = [], [], [], []
    for lv in levels:
        mine = [d for d in ds if d["level"] == lv]
        ex = json.loads(db.execute("SELECT extra FROM geographies WHERE id = ?", (mine[0]["id"],)).fetchone()[0] or "{}")
        body_name = re.sub(r"\s*\(.*?\)", "", ex.get("body") or ("County Board" if lv == "county_district" else "Council")).strip()
        noun = district_noun(mine[0]["name"])
        named = sum(1 for d in mine if d["id"] in held)
        reviewed = reviewed_on(pid, lv)
        as_of = f", as of the last review on {long_date(reviewed)}" if reviewed else ""
        who = ("no member named" if not named else
               f"the member named for {'each' if named == len(mine) else named}{as_of or ' (no review date on record)'}")
        parts.append(f"{len(mine)} {body_name} {noun}{'s' if len(mine) != 1 else ''} on file here, with {who}")
        tables.append(local_districts_html(pid, lv, f"{body_name} {noun}s")
                      + _source_html(mine[0]["source_id"], reviewed, f"{noun} maps", full=False))
        reviews.append(reviewed)
        offices.append((ex.get("member_title") or "member", noun, named))
    answer = f"{label} has {_join(parts)}."
    if c["population"]:
        est = db.execute("SELECT vintage FROM sources WHERE id = 'us-census-popest-counties'").fetchone() if is_county else None
        answer += f" It has {c['population']:,} residents{f' (Census estimate, {est[0]})' if est else ''}."
    if len(cds) == 1:
        answer += f" It is in {cd_label(cds[0]['code'], cds[0]['region'])}."
    elif cds:
        answer += (f" It spans {len(cds)} congressional districts: "
                   + _join([f"{cd_label(r['code'], r['region'], True)} ({pct(r['weight'])})" for r in cds]) + ".")
    desc = answer if len(answer) <= 300 else answer[:297] + "…"
    office, noun, named = offices[0]
    title = f"{label}: {office.lower()} {noun}s, {'members' if named else 'map'} and ZIP codes"

    def table(level: str, link=None) -> str:
        rs = by.get(level, [])
        if not rs:
            return ""
        rows_h = "".join(f"<tr><td>{link(r) if link else E(leg_label(level, r['name'], r['region']))}</td><td class=text-end>{E(pct(r['weight']))}</td></tr>"
                         for r in rs)
        return f"<table class=table><tr><th>{E(LEVEL_NAMES[level])}</th><th class=text-end>Share of residents</th></tr>{rows_h}</table>"

    cd_link = lambda r: f'<a href="/congressional-district/{cd_slug(r["code"], r["region"])}">{E(cd_label(r["code"], r["region"]))}</a> ({E(cd_label(r["code"], r["region"], True))})'
    zip_items = "".join(f'<li><a href="/zip/{r["code"]}">{r["code"]}</a>{"" if (r["weight"] or 0) >= 0.995 else f" ({E(pct(r["weight"]))})"}</li>'
                        for r in zips)
    city_items = "".join(f'<li><a href="/city/{r["region"].lower()}/{city_slug(r["id"])}">{E(r["name"])}</a></li>' for r in cities)
    leg = table("state_senate_district") + table("state_house_district")
    c_html, c_ld = crumbs([("Home", "/"), (st["name"], f"/state/{c['region'].lower()}"), (c["name"], None)])
    facts = [(f"{c['population']:,}" if c["population"] else "–", "residents"),
             (f"{c['land_sqmi']:,.1f} sq mi" if c["land_sqmi"] else "–", "land area"),
             (str(len(ds)), f"{noun}s on file"), (str(len(zips)), "ZIP codes"),
             (str(len(cds)), "congressional district" + ("s" if len(cds) != 1 else ""))]
    body = f"""{c_html}<h1>{E(label)}</h1><p class=lead>{E(answer)}</p>
{facts_html(facts)}
<p class="d-flex flex-wrap gap-2"><a class="btn btn-primary" href="/demo?district={E(c["id"])}">See it on the map</a><a class="btn btn-outline-secondary" href="/lookup">Find a {E(noun)} by address</a><a class="btn btn-outline-secondary" href="/local-districts#{E(c['region'].lower())}">Other places in {E(st['name'])}</a></p>
{''.join(tables)}
{('<h2>Congressional district' + ('s' if len(cds) != 1 else '') + '</h2>' + table('congressional_district', cd_link)) if cds else ''}
{officials_html(_without_local(site._server().find_officials(id=pid)), "Elected officials", show_share=True)}
{gov_links_html([(c['name'], label, pid)])}
{('<h2>State legislative districts</h2>' + leg) if leg else ''}
{('<h2>Cities and towns</h2><p class=note>Largest first.</p><ul class=grid-links>' + city_items + '</ul>') if city_items else ''}
{('<h2>ZIP codes</h2><p class=note>Percentages mark ZIPs only partly in ' + E(c['name']) + ': the share of that ZIP&#x27;s residents living in it.</p><ul class=grid-links>' + zip_items + '</ul>') if zip_items else ''}
{agent_box(f'find_officials(id="{pid}")', f"Your agent can list {c['name']}'s {noun}s (list_children) with their members, and get each boundary as GeoJSON (get_boundaries).")}
<p class=note>Shares are of 2020 Census population. Congressional and legislative districts are the maps in force for the November 3, 2026 election.</p>"""
    qa = [(f"How many {office.lower()} {noun}s does {label} have?", answer)]
    if cds:
        qa.append((f"What congressional district is {label} in?", answer))
    dated = max((r for r in reviews if r), default=None)
    ld = [c_ld, faq_ld(qa),
          {"@type": "AdministrativeArea", "name": label, "description": answer,
           "containedInPlace": {"@type": "State", "name": st["name"]},
           **({"geo": {"@type": "GeoCoordinates", "latitude": c["lat"], "longitude": c["lon"]}} if c["lat"] is not None else {})},
          {"@type": "WebPage", "url": site.base_url() + path, "name": title, **({"dateModified": dated} if dated else {})}]
    return layout(title, desc, path, body, ld)


# ---------- which cities and counties have council / board districts ----------

@functools.lru_cache(maxsize=1)
def local_index() -> str:
    """Every city and county whose council or board districts are on file: a state index, then one folded list per
    state, each government linked to its page."""
    db = _db()
    by_parent, _ = _district_index()
    held, _ = _district_facts()
    names = {}
    ids = sorted(by_parent)
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        names.update(db.execute(f"SELECT id, name FROM geographies WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall())
    groups = [[d for d in ds if d["level"] == lv] for ds in by_parent.values() for lv in LOCAL_LEVELS]
    firsts = [g[0]["id"] for g in groups if g]   # one district speaks for its government: body and name
    extra = {}
    for k in range(0, len(firsts), 900):
        chunk = firsts[k:k + 900]
        extra.update(db.execute(f"SELECT id, extra FROM geographies WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall())
    st = states()
    by_state: dict[str, dict[str, list]] = {}
    n_members = 0
    for mine in groups:
        if not mine:
            continue
        pid, lv = mine[0]["parent_id"], mine[0]["level"]
        ex = json.loads(extra.get(mine[0]["id"]) or "{}")
        named = sum(1 for d in mine if d["id"] in held)
        n_members += named
        by_state.setdefault(mine[0]["region"], {"council_district": [], "county_district": []})[lv].append(
            {"id": pid, "region": mine[0]["region"], "name": ex.get("of") or names.get(pid, ""), "n": len(mine),
             "held": named, "body": ex.get("body") or "council"})
    n_city = sum(len(v["council_district"]) for v in by_state.values())
    n_county = sum(len(v["county_district"]) for v in by_state.values())

    def item(r) -> str:
        path = gov_path(r["id"], r["region"])
        link = f'<a href="{E(path)}">{E(r["name"])}</a>' if path else E(r["name"])
        who = "members named" if r["held"] >= r["n"] else (f"{r['held']} of {r['n']} members named" if r["held"] else "district lines only")
        return f"<li>{link}: {r['n']} {E(r['body'])} districts, {who}</li>"

    parts, index = [], []
    for region in sorted(by_state, key=lambda rg: st.get(rg, {}).get("name", rg)):
        v = by_state[region]
        cities = sorted(v["council_district"], key=lambda r: r["name"])
        counties = sorted(v["county_district"], key=lambda r: r["name"])
        sname = st.get(region, {}).get("name", region)
        count = _join([x for x in (
            f"{len(cities):,} {'city or town' if len(cities) == 1 else 'cities and towns'}" if cities else "",
            f"{len(counties):,} count{'y' if len(counties) == 1 else 'ies'}" if counties else "") if x])
        index.append(f'<li><a href="#{region.lower()}">{E(sname)}</a> ({len(cities) + len(counties):,})</li>')
        parts.append(f'<details id="{region.lower()}"><summary>{E(sname)}: {count}</summary>'
                     + (f"<h3>Cities and towns</h3><ul class=cov>{''.join(item(r) for r in cities)}</ul>" if cities else "")
                     + (f"<h3>Counties</h3><ul class=cov>{''.join(item(r) for r in counties)}</ul>" if counties else "")
                     + "</details>")
    c_html, c_ld = crumbs([("Home", "/"), ("City council and county board districts", None)])
    answer = (f"Boundary Atlas has council districts and wards for {n_city:,} {'city or town' if n_city == 1 else 'cities and towns'} and "
              f"county board districts for {n_county:,} count{'y' if n_county == 1 else 'ies'}, with the sitting member "
              f"named for {n_members:,} districts. Each map comes from an official GIS layer: "
              "the city's or county's own, or its state's.")
    body = f"""{c_html}<h1>City council and county board districts</h1>
<p class=lead>{E(answer)}</p>
<p><a class="btn btn-primary" href="/lookup">Find my council district</a></p>
<h2 id=states>By state</h2><p class=note>Pick a state to open its list. The number is how many cities, towns and counties are on file there.</p>
<ul class=grid-links>{''.join(index)}</ul>
{''.join(parts) or '<p>None on file yet.</p>'}
<h2>About this list</h2>
<p class=note>Coverage starts with the largest cities and counties and grows entry by entry, plus whole states
where the state publishes one official layer (among them Michigan, Wisconsin, South Carolina, Arkansas and Oklahoma);
there is no national file of these districts. A city that isn't listed either has no map on file yet or elects its
whole council at large.
Members are read from the government's own map layer or roster and change after each election: each district's page
gives the date it was last reviewed and links the council's own website.</p>
<p class=note>Building a product on these districts? <a href="/local-officials-data">Bulk files, higher limits and more
cities on request</a>.</p>
{agent_box('find_officials(lat=37.7599, lon=-122.4148)', "Your agent gets the council district, county board district and their members for any point, or the whole council with list_children on a city.")}
<script>(function(){{function o(){{var e=location.hash&&document.getElementById(location.hash.slice(1));if(e&&e.tagName==='DETAILS'){{e.open=true;e.scrollIntoView();}}}}addEventListener('hashchange',o);o();}})();</script>"""
    css = "<style>ul.cov{columns:2;column-gap:32px;padding-left:18px;margin-top:.5rem}ul.cov li{margin:3px 0;break-inside:avoid}details h3{margin-top:.75rem}@media(max-width:700px){ul.cov{columns:1}}</style>"
    title = "City council and county board districts: which cities and counties are covered"
    return layout(title, answer, "/local-districts", css + body,
                  [c_ld, faq_ld([("Which cities have city council district maps in Boundary Atlas?", answer)])])


# ---------- sitemaps and routes ----------

SITEMAP_KINDS = ("pages", "zips", "cities", "counties", "council-districts", "county-districts")
SITEMAP_MAX = 50_000   # URLs per sitemap file (sitemaps.org). The largest kind, zips, has 33,774; a kind that nears
#                        the limit must be split into two kinds here and in the index (site.py). The tests check it.


def sitemap_entries(kind: str) -> list[tuple[str, str | None]]:
    """(URL, lastmod) for one sitemap file. lastmod is a date the data holds, never today's: the day a district's
    source was last reviewed, or the day the atlas record behind a page last changed (its `updated_at`); pages with
    neither (the home page, guides) carry none."""
    base, db = site.base_url(), _db()
    day = lambda ts: ts[:10] if ts and re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", ts) else None
    if kind == "zips":
        return [(f"{base}/zip/{r[0]}", day(r[1])) for r in db.execute(
            "SELECT code, updated_at FROM geographies WHERE level = 'zcta' ORDER BY code")]
    if kind == "cities":
        by_key = _city_slugs()[0]
        when = dict(db.execute("SELECT id, updated_at FROM geographies WHERE level = 'place'").fetchall())
        out = [(f"{base}/city/{rg.lower()}/{sl}", day(when.get(gid))) for (rg, sl), gid in sorted(by_key.items())]
        return out + [(f"{base}/city/{rg.lower()}/{sl}", reviewed_on(gid, "council_district"))
                      for (rg, sl), gid in sorted(_town_slugs()[0].items())]
    if kind == "counties":
        by_parent = _district_index()[0]
        return [(f"{base}/county/{rg.lower()}/{sl}", max((d for d in (reviewed_on(gid, lv) for lv in LOCAL_LEVELS) if d), default=None))
                for (rg, sl), gid in sorted(_county_slugs()[0].items()) if gid in by_parent]
    if kind in ("council-districts", "county-districts"):
        level = kind[:-1].replace("-", "_")
        out = []
        for pid, ds in _district_index()[0].items():
            for d in ds:
                path = district_path(d["id"]) if d["level"] == level and district_indexable(d["id"]) else None
                if path:
                    out.append((base + path, reviewed_on(pid, level)))
        return sorted(out)
    from election_atlas import guides
    urls = [(f"{base}{p}", None) for p in ("/", "/lookup", "/match", "/guides", "/compare", "/privacy", "/demo", "/states", "/local-districts",
                                           "/local-officials-data", "/llms.txt", "/llms-full.txt")]
    urls += [(f"{base}/guides/{g.slug}", None) for g in guides.GUIDES]
    urls += [(f"{base}/state/{r['region'].lower()}", day(r["updated_at"])) for r in db.execute(
        "SELECT region, updated_at FROM geographies WHERE level = 'state' AND country = 'US' ORDER BY region")]
    urls += [(f"{base}/congressional-district/{cd_slug(r[0], r[1])}", day(r[2])) for r in db.execute(
        "SELECT code, region, updated_at FROM geographies WHERE level = 'congressional_district' ORDER BY code")]
    return urls


def sitemap_urls(kind: str) -> list[str]:
    return [u for u, _ in sitemap_entries(kind)]


def urlset(entries: list) -> str:
    """A sitemap file from URLs or (URL, lastmod) pairs."""
    pairs = [(e, None) if isinstance(e, str) else e for e in entries]
    return ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<url><loc>{E(u)}</loc>{f'<lastmod>{E(d)}</lastmod>' if d else ''}</url>" for u, d in pairs) + "</urlset>")


NOT_FOUND_LINKS = ('<p><a href="/">Home</a> · <a href="/lookup">Look up an address</a> · '
                   '<a href="/demo?zip=60611">Map</a> · <a href="/guides">Guides</a> · <a href="/states">Browse by state</a> · '
                   '<a href="/local-districts">Council and county board districts</a></p>')


def not_found_html(what: str = "That page doesn't exist.") -> Response:
    """A styled 404 page for any unknown path. Other modules call this with no argument, or with a sentence saying
    what was not found."""
    body = f'<div class=pt-4></div><h1>Not found</h1><p class=lead>{E(what)}</p>{NOT_FOUND_LINKS}'
    return HTMLResponse(layout("Not found · Boundary Atlas", what, "/", body, []), status_code=404)


not_found = not_found_html   # the name the ZIP, city, state and guide routes already use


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
        ok = re.fullmatch(r"[A-Za-z]{2}", region) and len(slug) <= 80
        page = (city_page(region, slug) or gov_page("city", region, slug)) if ok else None   # a town that holds wards
        if page is None:
            return not_found(f"No city or town {slug} in {region.upper()}. Browse the state's list of cities.")
        return HTMLResponse(page, headers=CACHE)

    @mcp.custom_route("/county/{region}/{slug}", methods=["GET"])
    async def county_route(request: Request) -> Response:
        region, slug = request.path_params["region"], request.path_params["slug"].lower()
        page = gov_page("county", region, slug) if re.fullmatch(r"[A-Za-z]{2}", region) and len(slug) <= 80 else None
        if page is None:
            return not_found(f"No page for a county {slug} in {region.upper()}. Counties have one when their board "
                             "districts are on file: see the list of cities and counties covered.")
        return HTMLResponse(page, headers=CACHE)

    def district_route(kind: str):
        async def route(request: Request) -> Response:
            region, gov, slug = (request.path_params[k].lower() for k in ("region", "gov", "district"))
            ok = re.fullmatch(r"[a-z]{2}", region) and len(gov) <= 80 and len(slug) <= 80
            page = district_page(kind, region, gov, slug) if ok else None
            if page is None:
                return not_found(f"No district {slug} on file for {gov} in {region.upper()}. See the list of cities and "
                                 "counties covered.")
            return HTMLResponse(page, headers=CACHE)
        return route
    mcp.custom_route("/city/{region}/{gov}/{district}", methods=["GET"])(district_route("city"))
    mcp.custom_route("/county/{region}/{gov}/{district}", methods=["GET"])(district_route("county"))

    for kind in SITEMAP_KINDS:
        def make(kind=kind):
            async def sm(request: Request) -> Response:
                return Response(urlset(sitemap_entries(kind)), media_type="application/xml", headers=CACHE)
            return sm
        mcp.custom_route(f"/sitemap-{kind}.xml", methods=["GET"])(make())
