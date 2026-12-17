"""Boundary Atlas MCP server (package: election_atlas, its original name).

Local (no key):   uv run boundary-atlas            # stdio, for Claude Code / Cursor / Codex on your machine
Hosted:           uv run boundary-atlas --http     # streamable HTTP at /mcp: open to all, rate-limited per IP
                                                   # (a valid `Authorization: Bearer ea_live_...` key skips the limits)
"""

from __future__ import annotations

import argparse
import collections
import contextvars
import functools
import hashlib
import hmac
import html
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import UTC, date, datetime
from typing import Any

import numpy as np
import shapely
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from election_atlas import analytics, api, billing, boundaries, compare, demo, feedback, guides, lookup, offer, pages, privacy, site, staleness
from election_atlas.db import DB_PATH, connect, now
from election_atlas import profiles   # demographic_profile, from its own file beside the atlas (see profiles.py)
from election_atlas import rosters   # who holds each seat across the January 2027 change-over

LEVELS = {
    "US": ["country", "state", "county", "county_district", "county_subdivision", "congressional_district",
           "state_senate_district", "state_house_district", "place", "council_district", "precinct", "zcta", "vtd_2020",
           "school_district_unified", "school_district_elementary", "school_district_secondary", "metro_area",
           "tribal_area"],
    "CA": ["country", "province", "census_division", "census_subdivision", "federal_electoral_district",
           "provincial_electoral_district", "polling_division", "provincial_polling_division", "council_district"],
}

INSTRUCTIONS = """Boundary Atlas: US and Canadian boundaries and lookups. Cities and towns (Census places), ZIP codes
(Census ZCTAs), counties, towns and townships, congressional and state legislative districts (the maps in force for the
Nov 3, 2026 election), city council districts and wards and county board districts for the largest cities and
counties (with their members), voting precincts, and Canadian provinces, ridings and polling divisions.
IDs look like '<cc>:<level>:<code>': 'us:state:34', 'us:county:34013' (FIPS), 'us:place:1714000' (Chicago),
'us:zcta:07102', 'us:congressional_district:3410', 'us:council_district:0667000-3' (San Francisco supervisor
district 3; list a city's with list_children), 'us:precinct:...' (the current precinct where a state publishes
one, else the 2020 Census VTD; check `vintage`), 'us:vtd_2020:...' (2020 VTDs kept for historical joins),
'ca:province:35', 'ca:federal_electoral_district:35001'.
What contains a US street address: lookup_address (address lookup is US only). A point (lat, lon), or Canada:
locate_point. Who represents a point, district, city or ZIP: find_officials (in Canada members of Parliament and of the
provincial legislatures; for a US address, lookup_address with include_officials=True). Find IDs by name with search_geographies ('Austin, TX',
'Cook County', '78701', 'TX-21').
Cross between units that overlap with related_geographies (population shares: a ZIP's cities, counties and districts;
a city's districts; level='zcta' lists the ZIPs in a city, county or district). Walk down the hierarchy to the units
nested inside one with list_children.
Polygons: get_boundaries (GeoJSON; big sets come back as a download link, not inline). Every record carries its
source, vintage and updated_at; call data_freshness before relying on precincts, which change between elections.
lat/lon are internal points (inside the shape). Districts are not nested inside counties; their parent is the state.
ZCTAs approximate USPS ZIP Codes."""

RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
RO_OPEN = ToolAnnotations(readOnlyHint=True, openWorldHint=True)   # read-only, but asks an outside service
# the one tool that stores something: a note for the people who run the server (send_feedback)
NOTE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
mcp = MCPServer("boundary-atlas", title="Boundary Atlas", instructions=INSTRUCTIONS, version="0.4.0")
_conn: sqlite3.Connection | None = None
from election_atlas.spending import register as _register_spending   # federal spending, from the extra data file
federal_spending = _register_spending(mcp, RO)


def db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = connect(DB_PATH, readonly=True)
    return _conn


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = {k: r[k] for k in r.keys() if r[k] is not None}
    if "extra" in d:
        d["extra"] = json.loads(d["extra"])
    return d


def _about(rows: list[dict]) -> list[dict]:
    """`rows`, unchanged. Tells the day's counts which state or province they are in: analytics.note_region keeps
    the two-letter code and nothing else."""
    analytics.note_region(*{r.get("region") for r in rows})
    return rows


def _days_since(ts: str | None) -> float | None:
    if not ts:
        return None
    return round((datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds() / 86400, 1)


SEARCH_STOP = {"of", "the", "in", "for", "and"}
SEARCH_SYNONYM = {"saint": "st", "st": "saint", "fort": "ft", "ft": "fort", "mount": "mt", "mt": "mount"}
SEARCH_FIELDS = ("id", "level", "name", "full_name", "region", "population")
ADDRESS_LIKE = re.compile(r"^\s*\d+[a-z]?\s+\S.*\b(st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|ln|lane|way|ct|court|"
                          r"pl|place|hwy|highway|pkwy|parkway|cir|circle|ter|terrace|sq|square|trl|trail)\b", re.I)


def _search_tokens(query: str) -> list[str]:
    words = re.findall(r"\w+", re.sub(r"[’']s\b", "", query.lower()))
    kept = [w for w in words if w not in SEARCH_STOP]
    return kept or words


def _fts_term(tok: str) -> str:
    m = re.fullmatch(r"(\d+)(st|nd|rd|th)?", tok)
    if m:   # a number matches itself or its ordinal ('21st' finds 'District 21'), not every number starting with it
        n = m.group(1)
        return "(" + " OR ".join(f'"{n}{sfx}"' for sfx in ("", "st", "nd", "rd", "th")) + ")"
    if tok in SEARCH_SYNONYM:
        return f'("{tok}"* OR "{SEARCH_SYNONYM[tok]}")'
    return f'"{tok}"*'


def _congressional_alias(query: str) -> sqlite3.Row | None:
    """'TX-21', 'tx 21', 'AK-AL', "Texas's 21st congressional district", 'congressional district 21, Texas'."""
    st = pages.states()
    q = query.strip()
    m = re.fullmatch(r"([A-Za-z]{2})[\s-]*(\d{1,2}|AL|at[\s-]?large)", q, re.I)
    region = num = None
    if m and m.group(1).upper() in st:
        region, num = m.group(1).upper(), m.group(2)
    elif re.search(r"\bcongress(ional)?\b|\bCD\b", q, re.I):
        low = re.sub(r"[’']s\b", "", q.lower())
        names = sorted(((v["name"].lower(), k) for k, v in st.items()), key=lambda x: -len(x[0]))
        region = next((k for name, k in names if re.search(rf"\b{re.escape(name)}\b", low)), None)
        if not region:
            region = next((t for t in re.findall(r"\b[A-Z]{2}\b", q) if t in st and t != "CD"), None)
        n = re.search(r"\b(\d{1,2})(st|nd|rd|th)?\b", low)
        num = n.group(1) if n else ("al" if re.search(r"\bat[\s-]?large\b", low) else None)
    if not region or not num:
        return None
    fips = st[region]["fips"]
    codes = [f"{fips}00", f"{fips}98"] if not num.isdigit() else [f"{fips}{int(num):02d}"]
    return db().execute(f"SELECT * FROM geographies WHERE level = 'congressional_district' AND code IN "
                        f"({','.join('?' * len(codes))})", codes).fetchone()


def _search_row(r: sqlite3.Row) -> dict:
    d = {k: r[k] for k in SEARCH_FIELDS if r[k] is not None}
    if d.get("full_name") == d.get("name"):
        d.pop("full_name", None)
    return d


@mcp.tool(title="Search geographies", annotations=RO)
def search_geographies(query: str, country: str | None = None, level: str | None = None,
                       region: str | None = None, limit: int = 10) -> dict:
    """Find a city, county, ZIP code, congressional district, state legislative district, city council district or
    voting precinct by name and get its ID: 'Austin, TX', 'Cook County', '78701', 'Toronto Centre', 'Newark ward 5',
    or a congressional district as 'TX-21' or "Texas's 21st congressional district".

    Results are the best name matches, most populous first, as id, level, name, full_name, region and population;
    call get_geography(id) for the full record. `more` is true when there are further matches: add the state
    ('Springfield, MO') or a filter. country: 'US' or 'CA'. level: one of the levels from coverage_summary (e.g.
    'place', 'county', 'zcta', 'congressional_district', 'federal_electoral_district'). region: USPS state or
    province code ('NJ', 'ON'). This searches names, not street addresses: for a US street address call
    lookup_address.
    """
    limit = min(max(limit, 1), 100)
    if not level or level == "congressional_district":
        cd = _congressional_alias(query)
        if cd and (not region or region.upper() == cd["region"]) and (not country or country.upper() == "US"):
            return {"results": _about([_search_row(cd)])}
    tokens = _search_tokens(query)
    if not tokens:
        return {"results": [], "hint": "Give a name, e.g. 'Austin, TX', 'Cook County', '78701' or 'TX-21'."}
    def run(tokens: list[str], region: str | None) -> list[sqlite3.Row]:
        ql = " ".join(tokens)
        sql = ["SELECT g.* FROM geographies_fts f JOIN geographies g ON g.rowid = f.rowid WHERE geographies_fts MATCH ?"]
        args: list[Any] = [" AND ".join(_fts_term(t) for t in tokens)]
        for col, val in (("country", country and country.upper()), ("level", level), ("region", region and region.upper())):
            if val:
                sql.append(f"AND g.{col} = ?")
                args.append(val)
        # Real places before precincts; then names the query starts with or that start with the query ('Austin' and
        # 'Austin County' for 'austin texas'; 'Brooklyn borough' for 'brooklyn'); then the most populous first.
        sql.append("""ORDER BY CASE g.level WHEN 'precinct' THEN 1 WHEN 'polling_division' THEN 1
                          WHEN 'provincial_polling_division' THEN 1 WHEN 'vtd_2020' THEN 2 ELSE 0 END,
                      CASE WHEN lower(g.name) = ? OR ? LIKE lower(g.name) || ' %' OR lower(g.name) LIKE ? || ' %'
                          THEN 0 ELSE 1 END,
                      g.name LIKE '% CCD',   -- Census-made county divisions go after the city of the same name
                      g.population IS NULL, g.population DESC, rank LIMIT ?""")
        args += [ql, ql, ql, limit + 1]
        return db().execute(" ".join(sql), args).fetchall()

    rows = run(tokens, region)
    if not rows and not region and len(tokens) > 1:
        # 'newark new jersey' where the record's own text doesn't spell out the state: read the tail as the state.
        names = {r["name"].lower(): r["region"] for r in db().execute(
            "SELECT name, region FROM geographies WHERE level IN ('state', 'province')")}
        codes = set(names.values())
        for n in (3, 2, 1):
            tail = " ".join(tokens[-n:])
            st = names.get(tail) or (tail.upper() if n == 1 and tail.upper() in codes else None)
            if st and len(tokens) > n:
                rows = run(tokens[:-n], st)
                break
    out: dict[str, Any] = {"results": _about([_search_row(r) for r in rows[:limit]])}
    if len(rows) > limit:
        out["more"] = True
    if not rows:
        out["hint"] = ("This looks like a street address. Call lookup_address(address=...) instead."
                       if ADDRESS_LIKE.search(query) else
                       "No name matched. Try fewer words ('Austin, TX', 'Cook County', '78701', 'TX-21'), drop the "
                       "filters, or call lookup_address for a street address.")
    return out


@mcp.tool(title="Get a geography", annotations=RO)
def get_geography(id: str) -> dict:
    """Full record for one geography: attributes, parent chain up to the country, child counts by level,
    and the source it came from (licence, vintage, last fetched)."""
    g = _row(db().execute("SELECT * FROM geographies WHERE id = ?", (id,)).fetchone())
    if not g:
        return {"error": f"No geography with id {id!r}. Use search_geographies to find IDs."}
    _about([g])
    chain, pid = [], g.get("parent_id")
    while pid:
        p = db().execute("SELECT id, level, name, parent_id FROM geographies WHERE id = ?", (pid,)).fetchone()
        if not p:
            break
        chain.append({"id": p["id"], "level": p["level"], "name": p["name"]})
        pid = p["parent_id"]
    children = {r["level"]: r["n"] for r in db().execute(
        "SELECT level, COUNT(*) n FROM geographies WHERE parent_id = ? GROUP BY level", (id,))}
    src = _row(db().execute("SELECT id, name, publisher, license, attribution, vintage, fetched_at FROM sources WHERE id = ?",
                            (g["source_id"],)).fetchone())
    out = {"geography": g, "parents": chain, "children": children, "source": src}
    districts = [_row(r) for r in db().execute(
        "SELECT l.to_id AS id, d.level, d.name, l.relation, l.weight FROM geo_links l JOIN geographies d ON d.id = l.to_id "
        "WHERE l.from_id = ? ORDER BY d.level, l.weight DESC LIMIT 60", (id,))]
    if districts:
        out["districts"] = districts
    links = links_for([id]).get(id)
    if links:
        out["links"] = links
    return out


@mcp.tool(title="Related geographies (crosswalk)", annotations=RO)
def related_geographies(id: str, level: str | None = None, min_weight: float = 0.0,
                        limit: int = 500, offset: int = 0) -> dict:
    """Crosswalk: the geographies that overlap `id` without being nested under it, each with a population share
    (a ZIP code's cities, counties and districts; a city's congressional and state legislative districts; the ZIP
    codes in a city, county or district). To walk down the hierarchy instead (a state's counties, a county's voting
    precincts, a city's council districts), use list_children.

    Districts: for a precinct, county, town, city (place) or ZIP, the congressional, state senate and state house
    districts it falls in; for a district, the precincts, counties, towns, cities or ZIPs inside it (filter with
    `level`, e.g. 'precinct'). A city ('us:place:1714000') also lists its counties. A ZIP ('us:zcta:07102') lists the
    cities, counties, towns, precincts and districts it overlaps. Ask for `level='zcta'` on a city, county, town or
    district to list the ZIP codes in it.
    `weight` is the share of the smaller unit's 2020 population inside the other (for a ZIP, the share of the ZIP's
    residents in each unit; 0 for parts with land but no residents). relation 'within' means wholly inside (1.0),
    'overlaps' means split, 'approximate' means the unit was too small to contain any 2020 block's internal point and
    was placed by the nearest block. Use min_weight to drop slivers. ZCTAs approximate USPS ZIP Codes.
    """
    limit = min(max(limit, 1), 1000)
    g = db().execute("SELECT level, region FROM geographies WHERE id = ?", (id,)).fetchone()
    if not g:
        return {"error": f"No geography with id {id!r}."}
    analytics.note_region(g["region"])
    is_district = g["level"].endswith("_district")
    # Links point from the smaller or partial unit to the one it falls in (zcta -> place/county, place -> district).
    reverse = is_district or g["level"] == "metro_area" or (level == "zcta" and g["level"] != "zcta")
    mine, other = ("to_id", "from_id") if reverse else ("from_id", "to_id")
    where, args = f"l.{mine} = ? AND l.weight >= ?", [id, min_weight]
    if level:
        where += " AND o.level = ?"
        args.append(level)
    base = f"FROM geo_links l JOIN geographies o ON o.id = l.{other} WHERE {where}"
    total = db().execute(f"SELECT COUNT(*) {base}", args).fetchone()[0]
    rows = db().execute(
        f"SELECT o.id, o.level, o.name, o.parent_id, o.population, l.relation, l.weight {base} "
        "ORDER BY o.level, l.weight DESC, o.id LIMIT ? OFFSET ?", [*args, limit, offset])
    src_id = {"zcta": "us-census-zcta520-block-links", "place": "us-census-place-block-links",
              "council_district": "us-local-district-block-links", "county_district": "us-local-district-block-links"}.get(
        g["level"] if g["level"] in LOCAL_LEVELS else "zcta" if (g["level"] == "zcta" or level == "zcta") else g["level"],
        "us-census-block-crosswalk")
    census = {"metro_area": "cbsa", "tribal_area": "aiannh"}.get(g["level"]) or {"metro_area": "cbsa", "tribal_area": "aiannh"}.get(level or "")
    if census:   # metro and tribal links come from the Census TIGER files, not the block crosswalks
        src = db().execute("SELECT vintage, notes FROM sources WHERE id LIKE ?", (f"us-census-tiger%-{census}-county-links",)).fetchone()
    else:
        src = db().execute("SELECT vintage, notes FROM sources WHERE id = ?", (src_id,)).fetchone()
    direction = ("units inside" if is_district or g["level"] == "metro_area" else "ZIP codes overlapping it (weight: share of each ZIP's residents)"
                 if reverse else "units containing it")
    return {"id": id, "direction": direction,
            "total": total, "offset": offset, "results": [_row(r) for r in rows],
            "caveat": src["notes"] if src else None}


@mcp.tool(title="List children", annotations=RO)
def list_children(id: str, level: str | None = None, limit: int = 200, offset: int = 0) -> dict:
    """Hierarchy: the geographies whose parent is `id`, each wholly inside it (a state's counties and congressional
    and state legislative districts, a county's voting precincts, towns and county commissioner districts, a city's
    city council districts, a province's ridings). For units that overlap `id` without nesting (the ZIP codes or
    congressional districts of a city or county), use related_geographies instead.

    Filter with `level`; page with limit/offset (max 1000)."""
    limit = min(max(limit, 1), 1000)
    where, args = "parent_id = ?", [id]
    if level:
        where += " AND level = ?"
        args.append(level)
    total = db().execute(f"SELECT COUNT(*) FROM geographies WHERE {where}", args).fetchone()[0]
    rows = db().execute(
        f"SELECT id, level, code, name, region, population, land_sqmi, lat, lon FROM geographies WHERE {where} "
        # Council and board districts in number order (1, 2, ... 10), not text order (1, 10, 11, 2).
        "ORDER BY level, CASE WHEN level IN ('council_district', 'county_district') THEN length(code) END, code "
        "LIMIT ? OFFSET ?", [*args, limit, offset])
    return {"parent_id": id, "total": total, "offset": offset, "results": _about([_row(r) for r in rows])}


@mcp.tool(title="List geographies", annotations=RO)
def list_geographies(country: str, level: str, region: str | None = None, limit: int = 500, offset: int = 0) -> dict:
    """Every geography at one level, optionally within one state/province, e.g. all congressional districts or
    state legislative districts in 'NJ', or all federal ridings in 'ON'. Page with limit/offset (max 1000)."""
    limit = min(max(limit, 1), 1000)
    where, args = "country = ? AND level = ?", [country.upper(), level]
    if region:
        where += " AND region = ?"
        args.append(region.upper())
    total = db().execute(f"SELECT COUNT(*) FROM geographies WHERE {where}", args).fetchone()[0]
    rows = db().execute(
        f"SELECT id, code, name, region, parent_id, population, land_sqmi, lat, lon FROM geographies "
        f"WHERE {where} ORDER BY code LIMIT ? OFFSET ?", [*args, limit, offset])
    return {"total": total, "offset": offset, "results": _about([_row(r) for r in rows])}


@mcp.tool(title="Nearest geographies", annotations=RO)
def nearest_geographies(lat: float, lon: float, level: str, limit: int = 5) -> dict:
    """Geographies at `level` whose internal point is closest to (lat, lon). This is a nearest-point
    approximation, not point-in-polygon. To find the geography containing a point, use locate_point."""
    limit = min(max(limit, 1), 50)
    for box in (0.25, 1, 4, 20):
        rows = db().execute(
            "SELECT id, level, name, region, lat, lon FROM geographies WHERE level = ? "
            "AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (level, lat - box, lat + box, lon - box * 1.5, lon + box * 1.5)).fetchall()
        if len(rows) >= limit:
            break
    def km(r):
        p1, p2 = math.radians(lat), math.radians(r["lat"])
        a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(r["lon"] - lon) / 2) ** 2
        return 6371 * 2 * math.asin(math.sqrt(a))
    ranked = sorted(rows, key=km)[:limit]
    return {"approximate": True, "results": [{**_row(r), "distance_km": round(km(r), 2)} for r in ranked]}


FRESHNESS_PAGE, FRESHNESS_MAX = 25, 100


def _source_row(s: sqlite3.Row, notes: bool) -> dict:
    age = _days_since(s["checked_at"])
    d = {"source_id": s["id"], "name": s["name"], "publisher": s["publisher"], "vintage": s["vintage"],
         "license": s["license"], "rows": s["row_count"], "fetched_at": s["fetched_at"],
         "checked_at": s["checked_at"], "days_since_check": age,
         "refresh_interval_days": s["refresh_interval_days"],
         "overdue": age is None or age > s["refresh_interval_days"]}
    if notes:
        d["notes"] = s["notes"]
    return d


@mcp.tool(title="Data sources and freshness", annotations=RO)
def data_freshness(source_id: str | None = None, query: str | None = None, overdue_only: bool = False,
                   limit: int = FRESHNESS_PAGE, offset: int = 0) -> dict:
    """When each upstream dataset was last fetched and checked, what period it describes (vintage), its licence,
    how often it is re-checked, and whether it is overdue.

    source_id: one source in full, with its notes and its refresh history (the `source_id` on any record).
    query: words to find in a source's id, name or publisher, e.g. 'precincts nj', 'Elections Canada', 'Cook County'.
    overdue_only: only the sources past their re-check date. Without source_id the answer is one page of sources
    (limit up to 100, then offset) without their notes, with the totals and the latest refreshes, and `officials`:
    how many named officials may be out of date and why (source overdue, term ended, new term begun without the
    winners, council or county seats up on November 3, 2026), and the change-overs due in the next 60 days."""
    rows = [*db().execute("SELECT * FROM sources ORDER BY id"), *profiles.source_rows()]
    if source_id:
        one = next((s for s in rows if s["id"] == source_id), None)
        if one is None:
            return {"error": f"No source with id {source_id!r}. Find one with query, e.g. query='precincts nj'."}
        log = [_row(r) for r in db().execute(
            "SELECT source_id, started_at, finished_at, status, rows_upserted, message FROM refresh_log "
            "WHERE source_id = ? ORDER BY id DESC LIMIT 10", (source_id,))]
        return {"source": _source_row(one, notes=True), "recent_refreshes": log}
    out = [_source_row(s, notes=False) for s in rows]
    stale = staleness.cached(db())
    totals = {"sources": len(out), "overdue": sum(s["overdue"] for s in out), "officials": stale["officials"],
              "officials_flagged": stale["flagged"]}
    words = (query or "").lower().split()
    if words:
        def has(s: dict) -> bool:
            text = f"{s['source_id']} {s['name']} {s['publisher']}".lower()
            parts = set(re.split(r"[^a-z0-9]+", text))
            # a short word must be a whole part ('nj' is the state, not two letters inside a web address)
            return all(w in parts or (len(w) > 3 and w in text) for w in words)
        out = [s for s in out if has(s)]
    if overdue_only:
        out = [s for s in out if s["overdue"]]
    limit, offset = min(max(limit, 1), FRESHNESS_MAX), max(offset, 0)
    page = out[offset:offset + limit]
    res: dict[str, Any] = {"totals": totals, "matched": len(out), "offset": offset, "sources": page}
    if offset + len(page) < len(out):
        res["next_offset"] = offset + len(page)
    if not offset:
        res["officials"] = stale
        res["recent_refreshes"] = [_row(r) for r in db().execute(
            "SELECT source_id, started_at, finished_at, status, rows_upserted, message FROM refresh_log "
            "ORDER BY id DESC LIMIT 10")]
    return res


VINTAGES_SHOWN = 3
_LINK_LEVEL = "substr({c}, 4, instr(substr({c}, 4), ':') - 1)"   # the level inside an id like 'us:county:34013'
_coverage: tuple[sqlite3.Connection, dict] | None = None      # the answer, and the connection it was read through


def _coverage_counts() -> dict:
    """The counts behind coverage_summary. They are two passes over the biggest tables, and the data only changes
    when the server restarts, so the answer is kept for as long as the connection it was read through."""
    global _coverage
    conn = db()
    if _coverage is not None and _coverage[0] is conn:
        return _coverage[1]
    levels: dict[tuple[str, str], dict] = {}
    for r in conn.execute("SELECT country, level, vintage, COUNT(*) n, MAX(updated_at) last_change "
                          "FROM geographies GROUP BY country, level, vintage"):
        d = levels.setdefault((r["country"], r["level"]), {"country": r["country"], "level": r["level"], "n": 0,
                                                             "by_vintage": [], "last_change": None})
        d["n"] += r["n"]
        if r["vintage"]:
            d["by_vintage"].append((r["n"], r["vintage"]))
        if r["last_change"] and (d["last_change"] is None or r["last_change"] > d["last_change"]):
            d["last_change"] = r["last_change"]
    out = []
    for key in sorted(levels):
        d = levels[key]
        ranked = [v for _, v in sorted(d.pop("by_vintage"), key=lambda x: (-x[0], x[1]))]
        d["vintages"] = ranked[:VINTAGES_SHOWN]              # the commonest first
        if len(ranked) > VINTAGES_SHOWN:
            d["vintage_count"] = len(ranked)
        out.append({k: v for k, v in d.items() if v is not None})
    links = conn.execute(
        f"SELECT {_LINK_LEVEL.format(c='from_id')} AS from_level, {_LINK_LEVEL.format(c='to_id')} AS to_level, "
        "COUNT(*) n, SUM(relation = 'overlaps') split FROM geo_links GROUP BY 1, 2 ORDER BY 1, 2")
    answer = {"levels": out, "district_links": [_row(r) for r in links]}
    _coverage = (conn, answer)
    return answer


@mcp.tool(title="Coverage summary", annotations=RO)
def coverage_summary() -> dict:
    """What's in the atlas: row counts by country and level, with the vintage of each layer. A level put together
    from many sources (precincts, council districts) shows its three commonest vintages and how many there are;
    data_freshness has each source."""
    return {**_coverage_counts(), "planned_levels": LEVELS}


profiles.register(mcp)   # the demographic_profile tool, only when atlas.profiles.db is there (see profiles.py)


# ---------- Boundaries (polygons) ----------

_HTTP = {"on": False}
_URL_SECRET = (os.environ.get("ATLAS_URL_SECRET") or secrets.token_hex(32)).encode()
_KEY = contextvars.ContextVar("atlas_key_hash", default="")   # set by RequireApiKey for hosted requests
DOWNLOAD_TTL = 3600
INLINE_CAP_KB = 200                # hosted: never inline more than this
MAX_VERTICES = 4_000_000           # per request (~80 MB of GeoJSON at detail 'high')
BYTES_PER_VERTEX = 22              # rough GeoJSON size estimate for planning
DISTRICT_LEVELS = ("congressional_district", "state_senate_district", "state_house_district")
SNAP_M = 1000.0                    # locate_point: fall back to the nearest shape (same state/province) within 1 km
# City council and county board districts exist only for some cities and counties, so a point outside them is not
# "just off the edge" of one: never snapped to the nearest, and reported only when the point's own city/county has them.
LOCAL_LEVELS = ("council_district", "county_district")
SCHOOL_LEVELS = ("school_district_unified", "school_district_elementary", "school_district_secondary")  # boards in the corrections list
LOCAL_PARENT = {"council_district": ("place", "county", "county_subdivision", "census_subdivision"), "county_district": ("county",)}
# a consolidated city-county's council (Honolulu, Baton Rouge) hangs off the county; a town or township with no
# Census place of its own (Trumbull CT, Abington Township PA) holds its council districts itself
ALL_LEVELS = {lvl for lvls in LEVELS.values() for lvl in lvls}
# Census school districts (a point is in one unified district, or one elementary plus one secondary), metro/micro
# areas and tribal areas: most points are in some of these and not others, so a missing one is never "just off the
# edge" of a shape: they are never snapped to the nearest, and are not listed under not_found when another school
# level matched (or, for metro and tribal areas, ever: most places are in neither).
SCHOOL_LEVELS = ("school_district_unified", "school_district_elementary", "school_district_secondary")
SPARSE_LEVELS = (*SCHOOL_LEVELS, "metro_area", "tribal_area")


def _members(g: sqlite3.Row, children_level: str | None, offset: int, limit: int) -> tuple[list[str], int, str]:
    """Ids to draw: the geography itself, or everything at `children_level` inside it."""
    if not children_level:
        return [g["id"]], 1, "self"
    if g["level"] in ("state", "province"):
        sql, args, how = "FROM geographies WHERE country = ? AND region = ? AND level = ?", \
            [g["country"], g["region"], children_level], "in state/province"
    elif g["level"] == "country":
        sql, args, how = "FROM geographies WHERE country = ? AND level = ?", [g["country"], children_level], "in country"
    elif (g["level"] in DISTRICT_LEVELS and children_level in ("precinct", "vtd_2020", "county", "county_subdivision")) \
            or (g["level"] in LOCAL_LEVELS and children_level in ("precinct", "zcta")):
        sql = "FROM geo_links l JOIN geographies o ON o.id = l.from_id WHERE l.to_id = ? AND o.level = ?"
        args, how = [g["id"], children_level], "overlapping the district (any population share; see related_geographies)"
    elif g["level"] == "zcta" and children_level != "zcta":
        sql = "FROM geo_links l JOIN geographies o ON o.id = l.to_id WHERE l.from_id = ? AND o.level = ?"
        args, how = [g["id"], children_level], "overlapping the ZCTA (any population share; see related_geographies)"
    else:
        sql, args, how = "FROM geographies WHERE parent_id = ? AND level = ?", [g["id"], children_level], "children"
    col = "o.id" if sql.startswith("FROM geo_links") else "id"
    total = db().execute(f"SELECT COUNT(*) {sql}", args).fetchone()[0]
    ids = [r[0] for r in db().execute(f"SELECT {col} {sql} ORDER BY {col} LIMIT ? OFFSET ?", [*args, limit, offset])]
    return ids, total, how


def _majority_districts(ids: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        for r in db().execute(
                f"SELECT l.from_id, d.level, l.to_id, l.weight FROM geo_links l JOIN geographies d ON d.id = l.to_id "
                f"WHERE l.from_id IN ({','.join('?' * len(chunk))}) ORDER BY l.weight DESC", chunk):
            out.setdefault(r[0], {}).setdefault(r[1], {"id": r[2], "share": round(r[3], 4)})
    return out


def _in(sql: str, ids: list[str], extra: list | None = None):
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        yield from db().execute(sql.format(q=",".join("?" * len(chunk))), [*chunk, *(extra or [])])


def _bbox(geoms: list) -> list[float] | None:
    """[west, south, east, north]; across the antimeridian west > east (RFC 7946 section 5.2)."""
    if not geoms:
        return None
    arr = np.array(geoms, dtype=object)
    minx, miny, maxx, maxy = (float(v) for v in shapely.total_bounds(arr))
    if maxx - minx > 180:
        xs = np.concatenate([shapely.get_coordinates(g)[:, 0] for g in geoms])
        shifted = np.where(xs < 0, xs + 360, xs)
        if shifted.max() - shifted.min() < maxx - minx:
            minx, maxx = float(shifted.min()), float(shifted.max()) - 360
    return [round(minx, 5), round(miny, 5), round(maxx, 5), round(maxy, 5)]


_MASK_UNIONS: dict[tuple, Any] = {}


def _clip(geoms: list, regions: list, tolerance: float) -> list:
    """Trim open water with the state/province land mask (simplified to the requested detail). US masks are the
    1:500k shoreline widened ~200 m plus small discs around every land block it misses, so coastal land, piers and
    islands stay; inland lakes are not trimmed. A shape that would vanish entirely is kept whole.

    Each entry of `regions` is one region code, or a list of them for a shape that spans states (a ZCTA across a
    state line): it is clipped to the union of those states' masks."""
    region_ids = dict(db().execute("SELECT region, id FROM geographies WHERE level IN ('state', 'province')").fetchall())
    lists = [[r] if isinstance(r, str) else list(r) for r in regions]
    masks = boundaries.masks(db(), sorted({region_ids[r] for rs in lists for r in rs if r in region_ids}), tolerance)
    out = []
    for g, rs in zip(geoms, lists):
        ms = [masks[region_ids[r]] for r in rs if region_ids.get(r) in masks]
        if len(ms) != len(rs):   # a region without a mask: don't clip (clipping to the others would cut its part)
            m = None
        elif len(ms) > 1:
            key = (tuple(sorted(rs)), tolerance)
            if key not in _MASK_UNIONS:   # few distinct pairs (neighbouring states); built once per process
                u = shapely.union_all(ms)
                shapely.prepare(u)
                _MASK_UNIONS[key] = u
            m = _MASK_UNIONS[key]
        else:
            m = ms[0] if ms else None
        if m is None or g is None or m.contains(g):
            out.append(g)
            continue
        c = boundaries.polygonal(shapely.intersection(g, m))
        out.append(shapely.orient_polygons(c, exterior_cw=False) if c is not None else g)
    return out


def _plan(id: str, children_level: str | None, offset: int, limit: int) -> tuple[dict | None, dict | None]:
    """Resolve the selection and estimate its size without decoding any shapes."""
    g = db().execute("SELECT * FROM geographies WHERE id = ?", (id,)).fetchone()
    if not g:
        return None, {"error": f"No geography with id {id!r}. Use search_geographies to find IDs."}
    analytics.note_region(g["region"])
    if children_level is not None and children_level not in LEVELS.get(g["country"], []):
        return None, {"error": f"children_level must be one of {LEVELS.get(g['country'])}"}
    ids, total, how = _members(g, children_level, offset, limit)
    vertices = sum(r[0] or 0 for r in _in("SELECT vertices FROM boundaries WHERE id IN ({q})", ids))
    return {"g": g, "ids": ids, "total": total, "how": how, "vertices": vertices}, None


def _collection(plan: dict, detail: str, include_districts: bool, clip_to_land: bool) -> tuple[dict, dict]:
    ids = plan["ids"]
    shapes = boundaries.load(db(), ids)
    have = [i for i in ids if i in shapes]
    rows = {r["id"]: r for r in _in("SELECT g.id, g.level, g.code, g.name, g.parent_id, g.region, g.population, "
                                    "g.vintage, g.source_id, b.source_id AS shape_source, "
                                    "json_extract(g.extra, '$.also_in') AS also_in FROM geographies g "
                                    "JOIN boundaries b ON b.id = g.id WHERE g.id IN ({q})", have)}
    geoms = boundaries.simplify_set([shapes[i] for i in have], detail, [rows[i]["shape_source"] for i in have])
    if clip_to_land:
        geoms = _clip(geoms, [[rows[i]["region"], *json.loads(rows[i]["also_in"])] if rows[i]["also_in"]
                              else rows[i]["region"] for i in have], boundaries.DETAIL[detail])
    dist = _majority_districts(have) if include_districts else {}
    feats = []
    for gid, geo in zip(have, geoms):
        r = rows[gid]
        props = {k: r[k] for k in ("id", "level", "code", "name", "parent_id", "region", "population", "vintage",
                                   "source_id", "shape_source") if r[k] is not None}
        if include_districts and dist.get(gid):
            props["districts"] = dist[gid]
        feats.append({"type": "Feature", "id": gid, "properties": props, "geometry": json.loads(shapely.to_geojson(geo))})
    bbox = _bbox([g for g in geoms if g is not None])
    fc = {"type": "FeatureCollection", "features": feats}
    if bbox:
        fc["bbox"] = bbox
    srcs = sorted({r["source_id"] for r in rows.values()} | {r["shape_source"] for r in rows.values()})
    attribution = [_row(r) for r in _in("SELECT id, name, publisher, license, attribution FROM sources WHERE id IN ({q})",
                                        srcs)] if srcs else []
    offset, total = plan.get("offset", 0), plan["total"]
    meta = {"id": plan["g"]["id"], "children_level": plan.get("children_level"), "selection": plan["how"],
            "detail": detail, "clip_to_land": clip_to_land, "total": total, "offset": offset,
            "returned": len(feats), "next_offset": offset + len(ids) if offset + len(ids) < total else None,
            "missing_boundaries": len(ids) - len(have), "missing_sample": [i for i in ids if i not in shapes][:10],
            "bbox": bbox, "crs": "EPSG:4326 (lon, lat); rings follow RFC 7946 (exterior counter-clockwise)",
            "sources": attribution}
    return fc, meta


def _sign(params: dict) -> str:
    q = urllib.parse.urlencode(sorted((k, str(v)) for k, v in params.items() if k != "sig"))
    return hmac.new(_URL_SECRET, q.encode(), hashlib.sha256).hexdigest()[:32]


def _export_dir() -> str:
    """Per-user directory the local server owns for large results (never a caller-chosen path)."""
    base = os.environ.get("ATLAS_EXPORT_DIR") or os.path.join(
        os.path.expanduser("~/Library/Caches") if sys.platform == "darwin"
        else os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")), "election-atlas", "exports")
    os.makedirs(base, mode=0o700, exist_ok=True)
    st = os.lstat(base)
    if stat.S_ISLNK(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        raise RuntimeError(f"Refusing to write exports to {base}: not a directory owned by this user")
    return base


def _write_export(body: str, id: str, params: dict) -> str:
    digest = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()[:12]
    slug = "".join(c if c.isalnum() else "_" for c in id)[:60]
    d = _export_dir()
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".geojson")
    with os.fdopen(fd, "w") as f:
        f.write(body)
    path = os.path.join(d, f"{slug}_{digest}.geojson")
    os.replace(tmp, path)
    return path


@mcp.tool(title="Get boundaries (GeoJSON)", annotations=RO)
def get_boundaries(id: str, children_level: str | None = None, detail: str = "medium",
                   include_districts: bool = False, clip_to_land: bool = True, offset: int = 0, limit: int = 2000,
                   inline_max_kb: int = 100) -> dict:
    """Polygon boundaries as a GeoJSON FeatureCollection (EPSG:4326, RFC 7946 winding), for drawing dashboard maps:
    cities, counties, ZIP codes, congressional and state legislative districts, city council districts, voting
    precincts, Canadian ridings.

    id: the geography to draw, e.g. 'us:county:34013'. children_level: draw everything at that level inside it
    instead, e.g. every 'precinct' in a county or state, every 'county' in a state, every 'polling_division' in a
    riding, or every 'precinct' overlapping a congressional district (any share; use related_geographies for shares).
    detail: 'high' (~10 m), 'medium' (~50 m, default) or 'low' (~200 m). Neighbouring shapes from the same source
    share identical edges at every detail level. clip_to_land: trim open water (ocean, bays, Great Lakes) using
    the state/province shoreline outline (default true; inland lakes are not trimmed; shorelines are generalized
    to ~1:500k, widened ~200 m so land isn't cut); false gives legal extents. include_districts: add each feature's
    congressional / state senate / state house district holding the largest share of its population.
    Feature properties: id, level, code, name, parent_id, region, population (2020 Census for precincts and towns,
    latest estimate for counties and states), vintage and source_id (2020 Census VTDs have source_id
    'us-census-vtd-2020'; current precincts don't), shape_source.

    Small results come back inline as `geojson`. Larger ones are not returned inline (they'd flood the
    conversation): the hosted service returns a short-lived `download_url` (fetch it with curl into your project);
    a local server writes the file to its own export folder and returns `file` (copy it into your project). Page
    big selections with offset/limit (max 5000 features).
    """
    limit = min(max(limit, 1), 5000)
    if detail not in boundaries.DETAIL:
        return {"error": f"detail must be one of {sorted(boundaries.DETAIL)}"}
    plan, err = _plan(id, children_level, offset, limit)
    if err:
        return err
    plan.update(offset=offset, children_level=children_level)
    if plan["vertices"] > MAX_VERTICES:
        return {"error": f"Selection too large ({plan['vertices']:,} vertices). Use a smaller area, a lower "
                         f"`limit` with `offset`, or both.", "total": plan["total"]}
    cap = min(inline_max_kb, INLINE_CAP_KB) if _HTTP["on"] else inline_max_kb
    estimate_kb = plan["vertices"] * BYTES_PER_VERTEX / 1024
    params = {"id": id, "children_level": children_level or "", "detail": detail,
              "include_districts": int(include_districts), "clip_to_land": int(clip_to_land),
              "offset": offset, "limit": limit}
    if _HTTP["on"]:
        key = _KEY.get()
        if not key:
            return {"error": "No caller in context; large results need the hosted HTTP server."}
        params.update(k=key[:16], exp=int(time.time()) + DOWNLOAD_TTL)
        params["sig"] = _sign(params)
        link = {"download_url": f"{os.environ['PUBLIC_URL'].rstrip('/')}/v1/boundaries.geojson?"
                                f"{urllib.parse.urlencode(params)}", "download_expires_in_s": DOWNLOAD_TTL}
        if estimate_kb > cap * 4:   # clearly too big to inline: hand back the link without building anything
            return {"id": id, "children_level": children_level, "selection": plan["how"], "total": plan["total"],
                    "offset": offset, "detail": detail, "estimated_kb": round(estimate_kb), **link}
    fc, meta = _collection(plan, detail, include_districts, clip_to_land)
    body = json.dumps(fc, separators=(",", ":"))
    meta["size_kb"] = round(len(body) / 1024, 1)
    if len(body) <= cap * 1024:
        meta["geojson"] = fc
    elif _HTTP["on"]:
        meta.update(link)
    else:
        meta["file"] = _write_export(body, id, params)
    return meta


def _render_download(params: tuple) -> bytes:
    q = dict(params)
    plan, err = _plan(q["id"], q.get("children_level") or None, int(q.get("offset", 0)), int(q.get("limit", 2000)))
    if err:
        return json.dumps(err).encode()
    plan.update(offset=int(q.get("offset", 0)), children_level=q.get("children_level") or None)
    fc, meta = _collection(plan, q.get("detail", "medium"), q.get("include_districts") == "1",
                           q.get("clip_to_land", "1") == "1")
    fc["atlas"] = {k: v for k, v in meta.items() if k != "missing_sample"}
    return json.dumps(fc, separators=(",", ":")).encode()


_render_cached = functools.lru_cache(maxsize=8)(_render_download)


def _region_levels() -> dict[str, set[str]]:
    """{region: levels that have boundaries there} (cached for the process)."""
    global _REGION_LEVELS
    if _REGION_LEVELS is None:
        out: dict[str, set[str]] = {}
        for region, level in db().execute(
                "SELECT DISTINCT g.region, g.level FROM boundaries b JOIN geographies g ON g.id = b.id"):
            out.setdefault(region, set()).add(level)
        _REGION_LEVELS = out
    return _REGION_LEVELS


_REGION_LEVELS: dict[str, set[str]] | None = None


@mcp.tool(title="Locate a point", annotations=RO)
def locate_point(lat: float, lon: float, levels: list[str] | None = None) -> dict:
    """Which geographies contain a point (lat, lon): voting precinct, county, town, city, ZIP code, city council
    district and county board (commissioner or supervisor) district, congressional district, state legislative
    districts, school districts (unified, or elementary and secondary), metro or micro area and tribal area in the
    US; province, census division and subdivision, federal riding, polling divisions and provincial districts in
    Canada. Point-in-polygon on stored boundaries (simplified to ~10 m, so a point within ~10 m of a line can land on
    either side). For a US street address, call lookup_address instead.

    levels: restrict to some levels (default: all except 'vtd_2020'). If a point is just outside every shape of a
    level that its state/province has (a pier, a beach, a gap between precinct files), it is matched to the nearest
    shape of that level in the same state/province within ~1 km and flagged approximate=true with distance_m.
    not_found lists levels the state/province has data for but no shape here; no_data lists levels with no
    boundaries there at all (e.g. Nebraska has no state house; Ontario has no provincial polling divisions here).
    'council_district' (city council district or ward) and 'county_district' (county supervisor, commissioner or
    council district) are on file for the largest cities and counties only: elsewhere they come back under
    not_on_file, which means no map here yet or a body elected at large, not that the point is outside one.
    """
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return {"error": "lat must be -90..90 and lon -180..180"}
    bad = [lvl for lvl in (levels or []) if lvl not in ALL_LEVELS]
    if bad:
        return {"error": f"Unknown levels {bad}; use {sorted(ALL_LEVELS)}"}
    want = levels or sorted(ALL_LEVELS - {"country", "vtd_2020"})
    top = ["state", "province"]
    probe = {"county", "congressional_district", "federal_electoral_district", "provincial_electoral_district",
             *(p for lvl in LOCAL_LEVELS if lvl in want for p in LOCAL_PARENT[lvl])}
    hits: dict[str, float | None] = {gid: None for gid in boundaries.locate(db(), lon, lat, sorted(set(want) | set(top) | probe))}
    level_of = dict(_in("SELECT id, level FROM geographies WHERE id IN ({q})", list(hits)))
    tops = [gid for gid in hits if level_of.get(gid) in top]
    if not tops:  # just offshore: the nearest state/province within ~1 km
        for _, (gid, d) in boundaries.nearest(db(), lon, lat, top, SNAP_M).items():
            hits[gid], level_of[gid] = round(d), "state" if gid.startswith("us:") else "province"
            tops.append(gid)
    if tops:
        regions = sorted({r for r, in _in("SELECT region FROM geographies WHERE id IN ({q})", tops)})
    else:  # in a bay inside a riding/county shape but >1 km from the generalized province/state outline
        regions = sorted({r for r, in _in("SELECT region FROM geographies WHERE id IN ({q})", list(hits))} - {None})
        tops = [r[0] for r in _in("SELECT id FROM geographies WHERE level IN ('state', 'province') AND region IN ({q})",
                                  regions)]
    if not regions:
        return {"lat": lat, "lon": lon, "results": [],
                "note": "Not inside (or within ~1 km of) any US state or Canadian province in the atlas."}
    analytics.note_region(*regions)
    have = set().union(*(_region_levels().get(rg, set()) for rg in regions))
    found = {level_of[g] for g in hits}
    # Precincts never snap across a county line; they use the in-county fallback below.
    missing = [lvl for lvl in want if lvl in have and lvl not in found and lvl not in top
               and lvl not in LOCAL_LEVELS and lvl not in SPARSE_LEVELS and not (lvl == "precinct" and "county" in found)]
    if missing:  # snap only within the same state/province, only for levels it has
        for lvl, (gid, d) in boundaries.nearest(db(), lon, lat, missing, SNAP_M, regions).items():
            hits[gid], level_of[gid] = round(d), lvl
    # Inside a county whose precinct file leaves this spot out (shoreline, marsh, a gap in the source): the nearest
    # precinct in that county, however far, flagged approximate.
    if "precinct" in want and "precinct" in have and "precinct" not in {level_of[g] for g in hits}:
        county = next((g for g in hits if level_of.get(g) == "county"), None)
        if county:
            kids = [r[0] for r in db().execute("SELECT id FROM geographies INDEXED BY ix_geo_parent "
                                                "WHERE parent_id = ? AND level = 'precinct'", (county,))]
            shapes = boundaries.load(db(), kids)
            if shapes:
                k = max(math.cos(math.radians(lat)), 0.01)
                pt = shapely.Point(lon * k, lat)
                best = min(((shapely.transform(g, lambda xy: xy * np.array([k, 1.0])).distance(pt), gid)
                            for gid, g in shapes.items()), default=None)
                if best:
                    hits[best[1]], level_of[best[1]] = round(best[0] * boundaries.M_PER_DEG), "precinct"
    rows = [_row(r) for r in _in("SELECT id, level, code, name, region, parent_id, vintage, source_id FROM geographies "
                                 "WHERE id IN ({q})", [g for g in hits if level_of.get(g) in want])]
    for r in rows:
        if hits[r["id"]] is not None:
            r.update(approximate=True, distance_m=hits[r["id"]])
    inferred = [g for g in tops if g not in hits and level_of.get(g) is None]
    if inferred and any(lvl in want for lvl in top):  # province/state inferred from a riding or county hit
        for r in _in("SELECT id, level, code, name, region, parent_id, vintage, source_id FROM geographies "
                     "WHERE id IN ({q})", inferred):
            if r["level"] in want:
                rows.append({**_row(r), "approximate": True, "inferred_from": "containing district"})
    order = {lvl: i for lvls in LEVELS.values() for i, lvl in enumerate(lvls)}
    rows.sort(key=lambda r: (order.get(r["level"], 99), r["id"]))
    found = {r["level"] for r in rows}
    country = {g[:2].upper() for g in tops}
    # A local level is expected only where this point's own city (or county) has districts on file.
    on_file = set()
    for lvl in LOCAL_LEVELS:
        parents = [g for g in hits if level_of.get(g) in LOCAL_PARENT[lvl] and hits[g] is None]
        if any(db().execute("SELECT 1 FROM geographies INDEXED BY ix_geo_parent WHERE parent_id = ? AND level = ? "
                            "LIMIT 1", (parent, lvl)).fetchone() for parent in parents):
            on_file.add(lvl)
    expected = [lvl for lvl in want if any(lvl in LEVELS[c] for c in country) and lvl != "country"
                and (lvl not in LOCAL_LEVELS or lvl in on_file)
                and lvl not in ("metro_area", "tribal_area")
                and not (lvl in SCHOOL_LEVELS and any(f in SCHOOL_LEVELS for f in found))]
    out = {"lat": lat, "lon": lon, "results": rows,
           "not_found": [lvl for lvl in expected if lvl in have and lvl not in found and lvl not in top],
           "no_data": [lvl for lvl in expected if lvl not in have]}
    asked_local = [lvl for lvl in LOCAL_LEVELS if lvl in want and lvl not in found and lvl not in on_file]
    if asked_local and "US" in country:
        out["not_on_file"] = asked_local   # no map of these for this city/county yet (or it elects at large)
    return out


# ---------- Officials ----------

OFFICIAL_COLS = ("id", "geo_id", "office", "name", "party", "phone", "website", "contact_form", "address", "term_start",
                 "term_end", "note", "source_id")


@mcp.tool(title="Look up a US street address", annotations=RO_OPEN)
def lookup_address(address: str, levels: list[str] | None = None, include_officials: bool = False,
                   detail: bool = False) -> dict:
    """Address lookup, US only: the city or town, county, ZIP code, congressional district, state legislative
    districts, school districts, metro area, tribal area and voting precinct that contain a US street address (and,
    in the largest cities and counties, its city council district and county commissioner district), and optionally
    the elected officials who represent it.

    Give one line with street, city and state: '233 S Wacker Dr, Chicago, IL' (a ZIP helps). The address is matched
    by the free U.S. Census Geocoder (sent to census.gov, not stored here), then located exactly as locate_point does:
    the answer has `matched_address`, `lat`, `lon` and the same `results` (pass `levels` to narrow them).
    include_officials=True adds `officials`, the same list find_officials gives for that point. US addresses only:
    for Canada, or when you already have coordinates, call locate_point. PO boxes and new construction may not match;
    then fall back to the ZIP with get_geography('us:zcta:<zip>').
    detail=True (with include_officials) adds each official's contact offices, committees, term end and campaign totals, as in find_officials.
    """
    from election_atlas import demo
    address = " ".join(str(address).split())
    if not 5 <= len(address) <= 200:
        return {"error": "Give a street address with city and state, e.g. '233 S Wacker Dr, Chicago, IL'."}
    try:
        geo = demo.geocode(address)
    except demo.DemoError as e:
        if e.status == 404 and str(e) == demo.CANADA_NO_MATCH:
            return {"error": str(e), "matched": False, "canada": True}
        if e.status == 404:
            return {"error": "The U.S. Census Geocoder found no match for that address. Check the street, city and "
                             "state, or fall back to the ZIP: get_geography('us:zcta:<zip>').", "matched": False}
        return {"error": "The U.S. Census Geocoder didn't answer. Try again in a moment, or geocode the address "
                         "another way and call locate_point(lat, lon).", "retry": True}
    loc = locate_point(geo["lat"], geo["lon"], levels)
    out = {"matched_address": geo["matched_address"], "lat": geo["lat"], "lon": geo["lon"],
           "geocoder": "U.S. Census Geocoder (Public_AR_Current)", **{k: v for k, v in loc.items() if k not in ("lat", "lon")}}
    if include_officials and not loc.get("error"):
        off = find_officials(lat=geo["lat"], lon=geo["lon"], detail=detail)
        out.update({k: off[k] for k in ("officials", "vacant_districts", "no_member_on_record", "detail_sources", "detail_note") if off.get(k)})
    return out


def officials_for(geo_ids: list[str], today: date | None = None, point: bool = True) -> list[dict]:
    """Officials holding the given geographies (districts, states), in that order, as of `today` (default: today in
    Washington, D.C.). point=False when the geographies are a whole area's, not those containing one point."""
    if not geo_ids:
        return []
    try:
        rows = db().execute(f"SELECT {', '.join(OFFICIAL_COLS)} FROM officials WHERE geo_id IN "
                            f"({','.join('?' * len(geo_ids))})", geo_ids).fetchall()
    except sqlite3.OperationalError:   # database built before the officials table existed
        return []
    order = {g: i for i, g in enumerate(geo_ids)}
    rank = {"place": -1, "county_subdivision": -1, "council_district": -0.6, "county_district": -0.3,
            "congressional_district": 0, "state": 1, "state_senate_district": 2, "state_house_district": 3,
            "federal_electoral_district": 0, "province": 1, "provincial_electoral_district": 2, "census_subdivision": -1}
    out = [{k: r[k] for k in OFFICIAL_COLS if r[k] is not None} for r in rows]
    # Who holds each seat today: members-elect, previous-map members and dated notes (see rosters.py).
    out = rosters.adjust(out, geo_ids, db(), today, point)
    later = {"previous map": 1, "member-elect": 2, "undecided": 2}
    out.sort(key=lambda o: (rank.get(o["geo_id"].split(":")[1], 9), order.get(o["geo_id"], 99),
                            rosters.office_rank(o), later.get(o.get("status"), 0), o["name"]))
    return out


def _local_children(parent_id: str) -> list[str]:
    """A city's council districts or a county's board districts, in district order."""
    rows = db().execute("SELECT id, code FROM geographies INDEXED BY ix_geo_parent WHERE parent_id = ? "
                        "AND level IN ('council_district', 'county_district')", (parent_id,)).fetchall()
    def key(r):
        m = re.search(r"-(\d+)([a-z]?)$", r["code"])
        return (0, int(m.group(1)), m.group(2)) if m else (1, 0, r["code"])
    return [r["id"] for r in sorted(rows, key=key)]


def links_for(geo_ids: list[str]) -> dict[str, list[dict]]:
    """Government links (official website...) per geography."""
    if not geo_ids:
        return {}
    try:
        rows = db().execute(f"SELECT geo_id, kind, url, label, source_id, checked_at FROM gov_links WHERE geo_id IN "
                            f"({','.join('?' * len(geo_ids))}) ORDER BY kind = 'website' DESC, kind", geo_ids).fetchall()
    except sqlite3.OperationalError:   # database built before gov_links existed
        return {}
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["geo_id"], []).append({k: r[k] for k in ("kind", "url", "label", "source_id", "checked_at")})
    return out


@mcp.tool(title="Find elected officials", annotations=RO)
def find_officials(id: str | None = None, lat: float | None = None, lon: float | None = None,
                   state_legislators: bool = True, local: bool = True, detail: bool = False) -> dict:
    """Elected officials for a place in the US or Canada: in the US members of the U.S. House and Senate, the governor, lieutenant
    governor, attorney general and secretary of state, state legislators, the mayor, and the city council member and county supervisor or commissioner where their district maps are on file, with
    contacts.

    Give a geography `id` (a congressional district, state, city 'us:place:...', county, town or ZIP 'us:zcta:...')
    or a point (`lat`, `lon`; for a street address use lookup_address with include_officials=True). For a city, county or ZIP that spans several districts, each
    representative comes with `share` = share of that area's 2020 residents in the district; for an exact answer use a
    point. The districts are the 120th Congress maps elected November 3, 2026. Until January 3, 2027 the members
    serving now are listed, plus the member-elect (office '... -elect', `status` 'member-elect', `takes_office`) where
    someone else won, or 'Undecided'; where a district's lines changed (AL, CA, FL, LA, NC, OH, TN, TX, UT) the
    sitting member appears only if their old district held most of its residents (nearly all, for a point), with
    `status` 'previous map'. From January 3, 2027 the members-elect are the members. A district with no member is vacant.
    State legislators (state_legislators=True, except for a whole state, where pass it explicitly) come from Open
    States; where seats were on the November 2026 ballot a `note` gives the date the new term begins, and districts
    redrawn for 2026 (MI, MN) are handled like Congress's. Where the November 3, 2026 winners are on file the
    district lists them as members-elect until the new term begins (the sitting member's `note`: 'Serving until ...'),
    and as the members from that day. Statewide officers come with the state (any point or state id) the same way:
    the officer serving now, and the winner ('Governor-elect', `takes_office`) until their term starts.
    Mayors (local=True), of cities and, where towns and townships are the local government (NJ, PA, NY, New
    England, MI, MN, WI), of those too, come from Open States (larger cities, while their term runs) or, failing that, Wikidata
    (one current head of government, in office since 2010; their `note` says to confirm on the city's website).
    City council members and county supervisors/commissioners (local=True) come with the largest cities' and
    counties' own district maps: a point gets the one member for its district (several in multi-member districts);
    a city id 'us:place:...' or a county id lists the whole body by district; a district id
    'us:council_district:...' gives its member. Names are from the city's or county's own GIS layer or official
    roster, read on the date in `note`; seats change after each election, so confirm on the linked website
    (`may_have_changed` is true where the city or county elected members on November 3, 2026).
    Sources: the @unitedstates congress-legislators dataset (CC0), Open States (public domain), Wikidata (CC0);
    members-elect from Wikipedia's 2026 House and Senate results (CC BY-SA 4.0) until official lists are loaded.
    Canada: a point, a federal or provincial electoral district id, or a province id 'ca:province:35' gives the member
    of Parliament (from the House of Commons' own member list) and the member of the provincial or territorial
    legislature (Quebec from the National Assembly's list; Ontario, British Columbia, Alberta, Saskatchewan, Manitoba,
    New Brunswick, Nova Scotia, Prince Edward Island and the Northwest Territories from Open North's copy of each
    legislature's list), the province's premier, the mayor of the largest cities, and the ward councillor in Toronto,
    Montréal (with the borough mayor) and Calgary (Vancouver's council is elected at large: all ten). Not yet:
    Newfoundland and Labrador, Yukon and Nunavut members, most mayors, and other cities' councillors.
    detail=True adds to each member of Congress and state legislator a `detail` object (contact offices with phones, contact form, committees, term end, social links, campaign-finance totals, and the date the data was fetched) and a `detail_sources` list.
    """
    leg = ("state_senate_district", "state_house_district") if state_legislators else ()
    shares: dict[str, float] = {}
    if lat is not None and lon is not None:
        ca_leg = ("provincial_electoral_district",) if state_legislators else ()
        loc = locate_point(lat, lon, levels=["state", "congressional_district", *leg, "province", "federal_electoral_district", *ca_leg,
                                             *(("place", "county_subdivision", "county", "census_subdivision", *LOCAL_LEVELS,
                                                *SCHOOL_LEVELS) if local else ())])
        if loc.get("error"):
            return loc
        geos = [r["id"] for r in loc["results"]]   # a township's mayor only exists where townships govern
    elif id:
        g = db().execute("SELECT id, level, region, parent_id FROM geographies WHERE id = ?", (id,)).fetchone()
        if not g:
            return {"error": f"No geography with id {id!r}. Use search_geographies to find IDs."}
        if id.startswith("ca:") and g["level"] not in ("province", "federal_electoral_district",
                                                       "provincial_electoral_district", "census_subdivision",
                                                       "council_district"):
            return {"error": "For Canada, give a point (lat, lon), a federal or provincial electoral district id, a "
                             "municipality (census subdivision) id, a city ward id or a province id 'ca:province:..'."}
        if not id.startswith(("us:", "ca:")):
            return {"error": "Officials are for the US and Canada only."}
        analytics.note_region(g["region"])
        if g["level"] == "province":
            levels = ("federal_electoral_district", *(("provincial_electoral_district",) if state_legislators else ()))
            geos = [id] + [r[0] for r in db().execute(
                f"SELECT id FROM geographies WHERE level IN ({','.join('?' * len(levels))}) AND region = ? "
                "ORDER BY level, code", (*levels, g["region"]))]
        elif g["level"] == "census_subdivision":   # a Canadian municipality: its mayor (and ward council)
            geos = [id] + (_local_children(id) if local else [])
        elif g["level"] == "state":
            levels = ("congressional_district", *leg)
            geos = [id] + [r[0] for r in db().execute(
                f"SELECT id FROM geographies WHERE level IN ({','.join('?' * len(levels))}) AND region = ? "
                "ORDER BY level, code", (*levels, g["region"]))]
        elif g["level"].endswith("_district"):
            geos = [id, g["parent_id"]]
        elif g["level"] == "place":
            levels = ("congressional_district", *leg)
            links = db().execute("SELECT l.to_id, l.weight FROM geo_links l JOIN geographies d ON d.id = l.to_id "
                                 f"WHERE l.from_id = ? AND d.level IN ({','.join('?' * len(levels))}) "
                                 "ORDER BY d.level, l.weight DESC", (id, *levels)).fetchall()
            shares = {r[0]: r[1] for r in links}
            state = db().execute("SELECT id FROM geographies WHERE level = 'state' AND region = ?",
                                 (g["region"],)).fetchone()
            geos = [r[0] for r in links] + ([state[0]] if state else []) + ([id] if local else [])
            if local:   # the whole council, district by district
                geos += _local_children(id)
        else:
            levels = ("congressional_district", *leg)
            links = db().execute("SELECT l.to_id, l.weight FROM geo_links l JOIN geographies d ON d.id = l.to_id "
                                 f"WHERE l.from_id = ? AND d.level IN ({','.join('?' * len(levels))}) "
                                 "ORDER BY d.level, l.weight DESC", (id, *levels)).fetchall()
            shares = {r[0]: r[1] for r in links}
            state = db().execute("SELECT id FROM geographies WHERE level = 'state' AND region = ?",
                                 (g["region"],)).fetchone()
            geos = [r[0] for r in links] + ([state[0]] if state else [])
            if local and g["level"] == "county_subdivision":
                geos.append(id)
            if local and g["level"] == "county":   # the whole county board (or consolidated council), by district
                geos += _local_children(id)
            if local and g["level"] == "zcta":   # the council and county board districts its residents live in
                near = db().execute("SELECT l.to_id, l.weight FROM geo_links l JOIN geographies d ON d.id = l.to_id "
                                    "WHERE l.from_id = ? AND d.level IN ('council_district', 'county_district') "
                                    "AND l.weight >= 0.02 ORDER BY d.level, l.weight DESC", (id,)).fetchall()
                shares.update({r[0]: r[1] for r in near})
                geos += [r[0] for r in near]
            if local:
                cities = db().execute("SELECT l.to_id, l.weight FROM geo_links l JOIN geographies p ON p.id = l.to_id "
                                      "WHERE l.from_id = ? AND p.level IN ('place', 'county_subdivision') "
                                      "AND l.weight >= 0.2", (id,)).fetchall()
                shares.update({r[0]: r[1] for r in cities})
                geos += [r[0] for r in cities]
    else:
        return {"error": "Give an id, or lat and lon."}
    out = officials_for(geos, point=lat is not None and lon is not None)
    for o in out:
        if o["geo_id"] in shares:
            o["share"] = round(shares[o["geo_id"]], 4)
    held = {o["geo_id"] for o in out}
    vacant = [g for g in geos if g.startswith("us:congressional_district:") and g not in held]
    no_data = [g for g in geos if g.startswith(("us:state_senate_district:", "us:state_house_district:")) and g not in held]
    srcs = sorted({o["source_id"] for o in out})
    sources = [_row(r) for r in _in("SELECT id, name, license, attribution, vintage, fetched_at FROM sources "
                                    "WHERE id IN ({q})", srcs)] if srcs else []
    result = {"query": {"id": id, "lat": lat, "lon": lon}, "officials": out, "vacant_districts": vacant,
              "no_member_on_record": no_data, "sources": sources,
              "source": next((x for x in sources if x["id"] == "unitedstates-congress-legislators"), None)}
    if detail:
        from election_atlas import official_details
        official_details.add_details(out, result)
    return result


@mcp.tool(title="Send feedback", annotations=NOTE)
def send_feedback(message: str, found_what_was_needed: bool | None = None, reply_to: str | None = None) -> dict:
    """Send a note from the user to the people who run Boundary Atlas, when the user asks to pass something on: a
    place, district or official that is missing or wrong, or a tool that was confusing.

    The note is stored and read by a person; nothing is returned but a receipt. message: the note, up to 4,000
    characters; personal details (names, street addresses, coordinates) belong in it only if the user wants them
    sent. found_what_was_needed: true or false, when known. reply_to: an email address, when the user asks for a
    reply. A few notes a day for each caller."""
    d, why = feedback.clean({"message": message, "email": reply_to or "",
                             "helpful": {True: "yes", False: "no"}.get(found_what_was_needed, "")})
    if d is None or not d["message"]:
        return {"sent": False, "error": why or "Write a message first."}
    d["page"] = feedback.AGENT_PAGE   # set here, so a form on the site cannot claim to be an agent
    caller = _KEY.get() or "local"
    ok, retry, reason = feedback._limiter().acquire(caller)
    if not ok:
        return {"sent": False, "error": reason, "retry_after_s": retry}
    try:
        if not feedback.save(d):
            return {"sent": False, "error": "Too many messages today. Try again tomorrow."}
    finally:
        feedback._limiter().release(caller)
    analytics.COLLECTOR.add("feedback", "agent_message")
    return {"sent": True, "note": "Stored. A person reads these; a reply comes only if you gave reply_to."}


# ---------- HTTP: health, Stripe webhook, key reveal ----------

@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> Response:
    n = db().execute("SELECT COUNT(*) FROM geographies").fetchone()[0]
    return JSONResponse({"ok": True, "geographies": n})


_rw_conn: sqlite3.Connection | None = None


def _rw() -> sqlite3.Connection:
    global _rw_conn
    if _rw_conn is None:
        _rw_conn = connect(DB_PATH)
    return _rw_conn


@mcp.custom_route("/stripe/webhook", methods=["POST"])
async def stripe_webhook(request: Request) -> Response:
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
    body = await request.body()
    if not secret or not billing.verify_stripe_signature(body, request.headers.get("stripe-signature", ""), secret):
        return JSONResponse({"error": "bad signature"}, status_code=400)
    result = billing.handle_stripe_event(_rw(), json.loads(body))
    return JSONResponse({"received": True, "result": result})


@mcp.custom_route("/welcome", methods=["GET"])
async def welcome(request: Request) -> Response:
    sid = request.query_params.get("session_id", "")
    key = billing.reveal_key(_rw(), sid) if sid.startswith("cs_") else None
    if not key:   # the service is free now: no session billing knows (or one already shown) goes home
        return RedirectResponse("/", status_code=302)
    base = os.environ.get("PUBLIC_URL", str(request.base_url).rstrip("/"))
    k = html.escape(key)
    body = f"""<p>Your API key. Copy it now; it won't be shown again.</p><pre>{k}</pre>
<h3>Claude Code</h3><pre>claude mcp add --transport http boundary-atlas {base}/mcp --header "Authorization: Bearer {k}"</pre>
<h3>Cursor (~/.cursor/mcp.json)</h3><pre>{{"mcpServers": {{"boundary-atlas": {{"url": "{base}/mcp", "headers": {{"Authorization": "Bearer {k}"}}}}}}}}</pre>
<h3>Codex (~/.codex/config.toml)</h3><pre>[mcp_servers.boundary-atlas]
url = "{base}/mcp"
http_headers = {{ Authorization = "Bearer {k}" }}</pre>"""
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>Boundary Atlas</title>"
                        f"<body style='font:16px system-ui;max-width:760px;margin:40px auto;padding:0 16px'>"
                        f"<h1>Boundary Atlas</h1>{body}</body>")


@mcp.custom_route("/v1/boundaries.geojson", methods=["GET"])
def boundaries_download(request: Request) -> Response:
    """Signed, short-lived GeoJSON download, tied to the caller's key or (anonymous) address id; anonymous downloads
    are limited per IP (sync: Starlette runs it in a worker thread)."""
    q = dict(request.query_params)
    sig = q.get("sig", "")
    if not re.fullmatch(r"[0-9a-f]{32}", sig) or not hmac.compare_digest(sig, _sign(q)) \
            or not q.get("exp", "").isdigit() or int(q["exp"]) < time.time():
        return JSONResponse({"error": "Link invalid or expired; call get_boundaries again."}, status_code=403)
    client = None
    if q.get("k", "").startswith(ANON):
        client = demo.client_ip(request)
        ok, retry, reason = DOWNLOAD_LIMITER.acquire(client)
        if not ok:
            return JSONResponse({"error": reason, "retry_after_s": retry}, status_code=429,
                                headers={"Retry-After": str(retry)})
    else:
        key = _rw().execute("SELECT status, expires_at FROM api_keys WHERE substr(key_hash, 1, 16) = ?",
                            (q.get("k", ""),)).fetchone()
        if not key or key["status"] != "active" or (key["expires_at"] and key["expires_at"] < now()):
            return JSONResponse({"error": "The API key that created this link is no longer active."}, status_code=403)
    try:
        params = tuple(sorted((k, v) for k, v in q.items() if k not in ("sig", "exp", "k")))
        return Response(_render_cached(params), media_type="application/geo+json",
                        headers={"Cache-Control": "private, max-age=600"})
    finally:
        if client is not None:
            DOWNLOAD_LIMITER.release(client)


demo.register(mcp)   # public /demo page and its keyless, rate-limited lookup API (see demo.py)
site.register(mcp)   # home page, /llms.txt, /llms-full.txt, robots.txt, sitemap.xml (see site.py)
pages.register(mcp)  # /zip/<zip>, /state/<st>, /congressional-district/<st>-<n> fact pages (see pages.py)
lookup.register(mcp) # /lookup page and /api/address (see lookup.py)
api.register(mcp)    # the keyless JSON API: /v1/address and /v1/point (see api.py)
from election_atlas import bulk; match_addresses = bulk.register(mcp, RO_OPEN)   # /v1/batch, /v1/batch.csv, /match and the match_addresses tool (see bulk.py)
guides.register(mcp) # /guides and /guides/<slug> (see guides.py)
compare.register(mcp) # /compare (see compare.py)
privacy.register(mcp) # /privacy (see privacy.py)
offer.register(mcp)   # /local-officials-data and its form's /api/enquiry (see offer.py)
feedback.register(mcp)  # the feedback pop-up's /api/feedback (see feedback.py)
analytics.register(mcp)  # /stats, /stats.json behind STATS_KEY (see analytics.py)
from election_atlas import results as _results  # noqa: E402  (kept beside its one use)
_results.register(mcp)  # election_results tool, only when atlas.results.db is there (see results.py)


def _title_in_annotations() -> None:
    """Give every tool its display name in `annotations.title` as well as in the top-level `title`. Both are in the
    MCP spec; Claude's connector directory reads the one in annotations and flags a tool without it. Runs after the
    last tool is registered, so a tool added later gets it with no extra step."""
    for tool in mcp._tool_manager.list_tools():
        if tool.title and tool.annotations is not None and not tool.annotations.title:
            tool.annotations = tool.annotations.model_copy(update={"title": tool.title})


_title_in_annotations()


# ---------- open access: per-IP limits for /mcp and anonymous downloads ----------

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


class OpenLimiter:
    """Per-client sliding windows (minute and day) and a cap on requests in flight per client. In-memory, one
    process; the least recently seen clients are forgotten first once MAX_CLIENTS is reached."""

    MAX_CLIENTS = 200_000

    def __init__(self, minute_env: str, minute: int, day_env: str, day: int, inflight: int, what: str):
        self.minute_env, self.minute, self.day_env, self.day = minute_env, minute, day_env, day
        self.inflight_cap, self.what = inflight, what
        self.hits: collections.OrderedDict[str, collections.deque] = collections.OrderedDict()
        self.inflight: dict[str, int] = {}
        self.lock = threading.Lock()

    def limits(self) -> tuple[int, int]:
        return _env_int(self.minute_env, self.minute), _env_int(self.day_env, self.day)

    def acquire(self, client: str, now: float | None = None) -> tuple[bool, int, str]:
        """(allowed, retry_after_s, reason). On success the caller must release(client)."""
        per_minute, per_day = self.limits()
        now = time.time() if now is None else now
        with self.lock:
            q = self.hits.pop(client, None) or collections.deque()
            self.hits[client] = q
            while q and q[0] <= now - 86400:
                q.popleft()
            while len(self.hits) > self.MAX_CLIENTS:
                self.hits.popitem(last=False)
            if self.inflight.get(client, 0) >= self.inflight_cap:
                return False, 2, f"Too many {self.what} at once from your address ({self.inflight_cap}); wait for one to finish."
            if len(q) >= per_day:
                return False, int(q[0] + 86400 - now) + 1, f"Daily limit reached ({per_day:,} {self.what} per day)."
            recent = [t for t in q if t > now - 60]
            if len(recent) >= per_minute:
                return False, int(recent[0] + 60 - now) + 1, f"Rate limit reached ({per_minute} {self.what} per minute)."
            q.append(now)
            self.inflight[client] = self.inflight.get(client, 0) + 1
            return True, 0, ""

    def release(self, client: str) -> None:
        with self.lock:
            n = self.inflight.get(client, 0) - 1
            if n > 0:
                self.inflight[client] = n
            else:
                self.inflight.pop(client, None)


MCP_LIMITER = OpenLimiter("MCP_PER_MINUTE", 60, "MCP_PER_DAY", 3000, 4, "MCP requests")
DOWNLOAD_LIMITER = OpenLimiter("DOWNLOADS_PER_MINUTE", 6, "DOWNLOADS_PER_DAY", 100, 2, "boundary downloads")
ANON = "anon"


def _anon_id(client: str) -> str:
    """A 16-character id for an anonymous caller (download links are signed with it; never the raw IP)."""
    return ANON + hmac.new(_URL_SECRET, client.encode(), hashlib.sha256).hexdigest()[:12]


def _json_response(status: int, payload: dict, headers: list | None = None):
    body = json.dumps(payload).encode()
    return ({"type": "http.response.start", "status": status,
             "headers": [(b"content-type", b"application/json"), *(headers or [])]},
            {"type": "http.response.body", "body": body})


def is_browser_visit(scope) -> bool:
    """A person opening an address in a browser: GET or HEAD that accepts text/html and does not accept
    text/event-stream or application/json (every MCP client sends at least one of those)."""
    if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
        return False
    accept = dict(scope["headers"]).get(b"accept", b"").decode("latin-1").lower()
    return "text/html" in accept and "text/event-stream" not in accept and "application/json" not in accept


def _noindex(page: str) -> str:
    return page.replace("<title>", "<meta name=robots content=noindex><title>", 1)


def mcp_info_page() -> str:
    """What a browser sees at /mcp instead of the protocol's raw 406 error."""
    mcp_url = f"{site.base_url()}/mcp"
    lines = "".join(f"<dt class=col-sm-4>{html.escape(label)}</dt><dd class=col-sm-8><pre class=mb-0 style='white-space:pre-wrap'><code>"
                    f"{html.escape(line)}</code></pre></dd>" for label, line in site.connect_lines(mcp_url))
    body = f"""<h1 class=mt-4>This is the MCP endpoint</h1>
<p class=lead>This address is for AI agents. It is not a web page, so a browser has nothing to show here.</p>
<p>To use Boundary Atlas, add this URL to your AI agent as an MCP server (no key or sign-up needed):</p>
<p><code>{html.escape(mcp_url)}</code></p>
<dl class=row>{lines}</dl>
<p><a href="/#connect">More install steps on the home page</a> · <a href="/demo?zip=60611">Try the map</a> ·
<a href="/llms.txt">/llms.txt</a></p>"""
    return _noindex(pages.layout("MCP endpoint | Boundary Atlas",
                                 "This address is the Boundary Atlas MCP endpoint for AI agents, not a web page.",
                                 "/mcp", body, []))


class OpenAccess:
    """ASGI middleware for /mcp: free to use without a key, limited per IP (see OpenLimiter). A valid API key
    (`Authorization: Bearer ea_live_...`) skips the limits; an invalid one is refused, so a typo doesn't silently
    fall back to the anonymous limits. Custom routes are untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/mcp"):
            return await self.app(scope, receive, send)
        if scope["path"].rstrip("/") == "/mcp" and is_browser_visit(scope):
            resp = HTMLResponse(mcp_info_page(), headers={"Cache-Control": "no-cache"})
            return await resp(scope, receive, send)
        auth = dict(scope["headers"]).get(b"authorization", b"").decode()
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if token:
            row = billing.check_key(_rw(), token)
            if not row:
                for m in _json_response(401, {"error": "That API key isn't active. Boundary Atlas is free to use: "
                                                       "remove the Authorization header to connect without one."}):
                    await send(m)
                return
            _KEY.set(row["key_hash"])
            return await self.app(scope, receive, send)
        client = demo.client_ip(Request(scope))
        ok, retry, reason = MCP_LIMITER.acquire(client)
        if not ok:
            payload = {"error": reason, "retry_after_s": retry}
            if os.environ.get("DONATE_URL"):
                payload["support"] = os.environ["DONATE_URL"]
            for m in _json_response(429, payload, [(b"retry-after", str(retry).encode())]):
                await send(m)
            return
        _KEY.set(_anon_id(client))
        try:
            await self.app(scope, receive, send)
        finally:
            MCP_LIMITER.release(client)


RequireApiKey = OpenAccess   # old name, kept for anything importing it


NO_REDIRECT = ("/mcp", "/v1/", "/api/", "/demo/api/", "/healthz", "/indexnow.txt", "/stripe/", "/stats")


class CanonicalHost:
    """301 people (GET/HEAD) from any other hostname to CANONICAL_HOST (e.g. boundarymcp.com), keeping the path.
    MCP clients, downloads, APIs and health checks keep answering on every host, so existing setups don't break."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        target = os.environ.get("CANONICAL_HOST", "").strip().lower()
        if target and scope["type"] == "http" and scope["method"] in ("GET", "HEAD") \
                and not scope["path"].startswith(NO_REDIRECT):
            host = dict(scope["headers"]).get(b"host", b"").decode().split(":")[0].lower()
            if host and host != target:
                qs = scope.get("query_string", b"").decode()
                loc = f"https://{target}{scope['path']}" + (f"?{qs}" if qs else "")
                await send({"type": "http.response.start", "status": 301,
                            "headers": [(b"location", loc.encode()), (b"cache-control", b"public, max-age=3600")]})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)


API_PREFIXES = ("/demo/api/", "/api/", "/v1/", "/mcp")


async def _not_found(request: Request, exc: Exception) -> Response:
    """Unknown path: the site's Not found page for a browser, the bare 404 for everything else (and for API paths)."""
    accept = request.headers.get("accept", "").lower()
    if request.method in ("GET", "HEAD") and "text/html" in accept and not request.url.path.startswith(API_PREFIXES):
        resp = pages.not_found_html()
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp
    return Response("Not Found", status_code=404, media_type="text/plain")


def build_http_app(host: str = "127.0.0.1"):
    """The streamable HTTP app with open access (per-IP limits) and the 404 page."""
    inner = mcp.streamable_http_app(stateless_http=True, json_response=True, host=host)
    inner.add_exception_handler(404, _not_found)
    return OpenAccess(inner)


def warm_guides() -> None:
    """Build every guide page and the guides index once, so the first visitor after a restart doesn't wait for
    the queries behind them (guides.guide_page caches in the process). One at a time; errors are logged, never raised."""
    t0 = time.time()
    for name, build in [*((g.slug, lambda g=g: guides.guide_page(g.slug)) for g in guides.GUIDES),
                        ("index", guides.guides_index)]:
        try:
            build()
        except Exception as e:
            print(f"guide warm-up skipped {name}: {type(e).__name__}: {e}")
    print(f"guide warm-up done in {time.time() - t0:.1f}s")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--http", action="store_true", help="Serve streamable HTTP (open, rate-limited per IP)")
    p.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    a = p.parse_args()
    if not a.http:
        mcp.run("stdio")
        return
    import uvicorn

    missing = [v for v in ("ATLAS_URL_SECRET", "PUBLIC_URL") if not os.environ.get(v)]
    if missing:
        raise SystemExit(f"--http needs {' and '.join(missing)} (ATLAS_URL_SECRET: `openssl rand -hex 32`, the same on "
                         "every instance, so download links survive restarts; PUBLIC_URL: e.g. https://atlas.example.com)")
    _HTTP["on"] = True
    from election_atlas.ingest import patch
    patch.apply_pending(DB_PATH)   # a local-district update uploaded beside the atlas (see ingest/patch.py)
    from election_atlas.ingest import rosters as roster_patch
    roster_patch.apply_pending(DB_PATH)   # members-elect and roster notes uploaded beside it (see ingest/rosters.py)
    import threading
    threading.Thread(target=demo.warm, daemon=True).start()
    threading.Thread(target=warm_guides, daemon=True, name="guide-warm").start()
    threading.Thread(target=_coverage_counts, daemon=True, name="coverage-warm").start()

    from starlette.middleware.gzip import GZipMiddleware
    # GeoJSON compresses ~5x (a large Alaska ZIP's demo answer: 1.4 MB -> about 420 KB).
    from election_atlas.crawlers import PageGuard   # 429 for unnamed automation on place pages (crawlers.py)
    app = analytics.Analytics(CanonicalHost(PageGuard(GZipMiddleware(build_http_app(a.host),
                         minimum_size=1024))))
    # uvicorn would otherwise rewrite the client address from X-Forwarded-For whenever the peer is 127.0.0.1, which
    # lets a visitor pick their own demo rate-limit bucket; demo.client_ip handles proxies (DEMO_TRUST_PROXY).
    uvicorn.run(app, host=a.host, port=a.port, proxy_headers=False)


if __name__ == "__main__":
    main()
