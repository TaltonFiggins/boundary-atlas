"""Federal spending by place: a read-only MCP tool over a separate SQLite file (`ATLAS_EXTRA_DB`).

The file is built by `election_atlas.ingest.spending` from USAspending.gov. This module never writes it, opens it
read-only, and treats a missing file or missing tables as "no data": the server behaves exactly as before.
Register with `register(mcp, annotations)` from server.py.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from election_atlas.db import DB_PATH

LEVEL_PREFIX = {"us:state:": "state", "us:county:": "county", "us:congressional_district:": "congressional_district"}
AWARD_TYPES = ("total", "contracts", "grants", "loans", "direct_payments", "other")


def extra_db_path() -> Path:
    """ATLAS_EXTRA_DB, else atlas.extra.db in the same folder as the atlas database."""
    env = os.environ.get("ATLAS_EXTRA_DB")
    return Path(env) if env else Path(os.environ.get("ATLAS_DB", DB_PATH)).parent / "atlas.extra.db"


def _open() -> sqlite3.Connection | None:
    path = extra_db_path()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    return conn


def per_person(amount: float | None, population: int | None) -> float | None:
    """Dollars per resident (None when the atlas holds no population for the place)."""
    if amount is None or not population or population <= 0:
        return None
    return round(amount / population, 2)


def _meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM spending_meta")}


def _source(meta: dict[str, str]) -> dict[str, Any]:
    return {k: meta[k] for k in ("name", "publisher", "url", "license", "attribution", "geography", "measure") if k in meta}


def federal_spending_for(id: str) -> dict:
    conn = _open()
    if conn is None:
        return {"available": False, "error": "No federal spending data is loaded on this server."}
    try:
        return _lookup(conn, id)
    except sqlite3.Error:     # a missing table, a half-built file
        return {"available": False, "error": "No federal spending data is loaded on this server."}
    finally:
        conn.close()


def _lookup(conn: sqlite3.Connection, id: str) -> dict:
    level = next((lv for prefix, lv in LEVEL_PREFIX.items() if id.startswith(prefix)), None)
    if level is None:
        return {"error": f"Federal spending covers US states, counties and congressional districts. {id!r} is not one: "
                         "use an id like 'us:state:48', 'us:county:48453' or 'us:congressional_district:4835' "
                         "(find ids with search_geographies)."}
    meta = _meta(conn)
    years = json.loads(meta.get("fiscal_years", "[]"))
    source = _source(meta)
    g = conn.execute("SELECT * FROM spending_geo WHERE geo_id = ?", (id,)).fetchone()
    if g is None:
        out: dict[str, Any] = {"id": id, "level": level, "fiscal_years": years, "figures": None, "source": source}
        miss = conn.execute("SELECT note FROM spending_misses WHERE side = 'atlas_only' AND level = ? AND code = ? LIMIT 1",
                            (level, id.rsplit(":", 1)[1])).fetchone()
        out["note"] = ("No USAspending figures for this place" + (f": {miss['note']}." if miss else
                       " (not in the loaded data; check the id with search_geographies)."))
        return out
    w = conn.execute("SELECT reason_code, reason FROM spending_withheld WHERE geo_id = ?", (id,)).fetchone()
    out = {"id": id, "name": g["name"], "level": level, "country": "US", "fiscal_years": years,
           "fiscal_year_notes": json.loads(meta.get("fiscal_year_notes", "{}"))}
    if w is not None:
        out["figures"] = None
        out["withheld"] = {"reason_code": w["reason_code"], "reason": w["reason"]}
        out["note"] = ("No figure is given on purpose: attaching USAspending's number to the 2026 district would "
                       "describe different ground. County figures (federal_spending on a county id) are unaffected.")
        out["source"] = source
        return out
    pop = g["population"]
    figures: dict[str, Any] = {}
    for fy in years:
        totals = {r["award_type"]: r["obligations"] for r in conn.execute(
            "SELECT award_type, obligations FROM spending_totals WHERE geo_id = ? AND fiscal_year = ?", (id, fy))}
        if not totals:
            continue
        obligations = {t: round(totals[t]) for t in AWARD_TYPES if t in totals}
        agencies = [{"agency": r["agency"], "obligations": round(r["obligations"])} for r in conn.execute(
            "SELECT agency, obligations FROM spending_agencies WHERE geo_id = ? AND fiscal_year = ? ORDER BY rank", (id, fy))]
        recipients = [{"recipient": r["recipient"], **({"uei": r["uei"]} if r["uei"] else {}),
                       "obligations": round(r["obligations"])} for r in conn.execute(
            "SELECT recipient, uei, obligations FROM spending_recipients WHERE geo_id = ? AND fiscal_year = ? ORDER BY rank",
            (id, fy))]
        left = conn.execute("SELECT obligations FROM spending_recipients_left_out WHERE geo_id = ? AND fiscal_year = ?",
                            (id, fy)).fetchone()
        figures[str(fy)] = {
            "obligations": obligations,
            "per_person": {t: per_person(v, pop) for t, v in obligations.items()} if pop else None,
            "top_agencies": agencies,
            **({"top_recipients": recipients} if recipients else {}),   # a file may ship without recipient names
            **({"recipient_dollars_left_out": round(left["obligations"])} if left and left["obligations"] else {}),
        }
    out["population"] = pop
    if pop is None:
        out["per_person_note"] = "The atlas holds no population for this place, so no per-person figures."
    out["figures"] = figures
    has_recipients = any("top_recipients" in f for f in figures.values())
    if not has_recipients:
        out["recipients_note"] = ("Recipient names are not included: see usaspending.gov for who received the money "
                                  "in this place.")
    out["as_reported"] = {
        "obligations": True, "top_agencies": True,
        **({"top_recipients": "as reported, minus individuals and redacted or aggregated rows (their dollars are in "
                              "recipient_dollars_left_out)"} if has_recipients else {}),
        "per_person": "computed here: obligations divided by the atlas's population for this place (not reported by USAspending)",
    }
    if level == "county":
        out["county_caveat"] = ("Only awards USAspending places in a county are counted; awards recorded at state level "
                                "(many statewide grants and payments) sit in no county, so a state's counties add up to "
                                "about 60-100% of its total.")
    if level == "congressional_district":
        c = conn.execute("SELECT * FROM spending_district_check WHERE geo_id = ?", (id,)).fetchone()
        if c and c["at_large"]:
            out["district_caveat"] = "At-large district: the figures are the whole state's."
        else:
            if c and c["tested"]:
                out["county_footprint"] = {
                    "share_of_dollars_in_counties_the_district_touches": round(c["share_in_overlap"], 3),
                    "note": "Check: the share of this district's dollars that USAspending places in counties the 2026 "
                            "district touches (figures are withheld below 95%)."}
            out["district_caveat"] = ("By the district USAspending recorded when each transaction was reported (the "
                                      "118th or 119th Congress's lines, the same as the 2026 map in this state). Awards "
                                      "reported as spanning several districts sit in none, so districts do not add up "
                                      "to the state.")
    out["source"] = source
    return out


def register(mcp, annotations):
    """Add the `federal_spending` tool to the server; returns the tool function."""

    @mcp.tool(title="Federal spending by place", annotations=annotations)
    def federal_spending(id: str) -> dict:
        """Federal money in a US state, county or congressional district: obligations for the two latest complete federal
        fiscal years from USAspending.gov (US Treasury), in total and by award type (contracts, grants, loans, direct
        payments, other), the top awarding agencies, and dollars per resident (obligations divided by the atlas's
        population; computed here, not reported). Recipient names are not included.
        Amounts are plain numbers of US dollars. Place of performance, not where a recipient is based. US only.
        Congressional districts in states redrawn for 2026 (and any district whose USAspending lines do not match the
        atlas's) return no figures and say why, because USAspending reports the older district lines. Connecticut's
        planning regions have no figures (USAspending reports the old counties). Takes an id such as 'us:state:48',
        'us:county:48453' or 'us:congressional_district:4835'; find ids with search_geographies. Source and attribution
        are in the result."""
        return federal_spending_for(id)

    return federal_spending
