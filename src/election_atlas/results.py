"""Election results beside the atlas: presidential votes, margin, swing and partisan lean per geography.

The figures live in their own SQLite file, `atlas.results.db`, next to the atlas (or wherever `ATLAS_RESULTS_DB`
points). It is built by `uv run python -m election_atlas.ingest.results` and is only ever read here. When the file is
absent the server starts as before and the `election_results` tool is not listed.

Two kinds of figure, always labelled in `basis`:
  reported                  a county's or state's returns as published (MIT Election Data and Science Lab county file)
  computed_from_precincts   precinct returns matched to the atlas's precincts and summed to counties, states and the
                            2026 districts. Never an official result: each row carries the share of its votes that came
                            from matched precincts, from countywide ballots spread across them, and from estimates.

Sign convention everywhere: positive is Democratic, negative is Republican, in percentage points.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from election_atlas.db import DB_PATH

NAME = "atlas.results.db"
RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
ATTRIBUTION = "Election returns: MIT Election Data and Science Lab (CC0 1.0)."
DISTRICT_LEVELS = ("congressional_district", "state_senate_district", "state_house_district")
NO_CVAP_LEVELS = {"precinct": "voting precincts", "council_district": "city council districts",
                  "county_district": "county board districts"}    # no published figure; the last two may have an estimate
NEVER_A_RATE = ("precinct",)
PROFILES_NAME = "atlas.profiles.db"     # the demographics file (see profiles.py); turnout rates read its `cvap` table
RATE_LABEL = "{year} presidential votes divided by citizen voting-age population, {period} estimate"
EST_RATE_LABEL = ("{year} presidential votes{computed} divided by citizen voting-age population estimated by Boundary "
                  "Atlas from {period} block-group figures on the 2026 lines")
# the tables the block-profiles build adds to the demographics file; estimates are read only when all are there
BLOCK_TABLES = {"block_counts", "est_profile", "est_cvap", "est_flags", "est_quality", "est_validation"}


# ---------- arithmetic (pure; used by the loader and the tool) ----------

def two_party_share(dem: float | None, rep: float | None) -> float | None:
    """Democratic share of the Democratic + Republican vote, 0..1. None when neither party has a vote."""
    if dem is None or rep is None or dem + rep <= 0:
        return None
    return dem / (dem + rep)


def margin(dem: float | None, rep: float | None, total: float | None) -> float | None:
    """Democratic minus Republican votes as a percentage of all votes cast for the office (points; R is negative)."""
    if dem is None or rep is None or not total or total <= 0:
        return None
    return (dem - rep) / total * 100


def lean(share: float | None, reference_share: float | None) -> float | None:
    """A place's two-party share minus the reference (national, or state) two-party share, in points."""
    if share is None or reference_share is None:
        return None
    return (share - reference_share) * 100


def swing(margin_now: float | None, margin_before: float | None) -> float | None:
    """Change in margin between two elections, in points. Positive: moved toward Democrats."""
    if margin_now is None or margin_before is None:
        return None
    return margin_now - margin_before


def label(points: float | None) -> str | None:
    """'D+3.2', 'R+12.0' or 'Even' for a margin, lean or swing in points."""
    if points is None:
        return None
    r = round(points, 1)
    return "Even" if r == 0 else f"{'D' if r > 0 else 'R'}+{abs(r):.1f}"


def turnout_rate(votes: float | None, cvap: float | None) -> float | None:
    """Ballots (or votes) divided by citizen voting-age population, 0..1. None without a usable CVAP figure."""
    if votes is None or cvap is None or cvap <= 0 or votes < 0:
        return None
    return votes / cvap


# ---------- the results file ----------

def db_path() -> Path:
    return Path(os.environ.get("ATLAS_RESULTS_DB") or Path(DB_PATH).parent / NAME)


_conn: tuple[Path, sqlite3.Connection] | None = None


def db() -> sqlite3.Connection | None:
    """Read-only connection to the results file, or None when there is none."""
    global _conn
    p = db_path()
    if _conn is not None and _conn[0] == p and p.is_file():
        return _conn[1]
    if not p.is_file():
        _conn = None
        return None
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _conn = (p, conn)
    return conn


def available() -> bool:
    try:
        c = db()
        return c is not None and c.execute("SELECT 1 FROM sqlite_master WHERE name = 'results'").fetchone() is not None
    except sqlite3.Error:
        return False


def profiles_path() -> Path:
    """The demographics file, found the way profiles.py finds it: `ATLAS_PROFILES_DB`, else beside the atlas."""
    return Path(os.environ.get("ATLAS_PROFILES_DB") or Path(DB_PATH).parent / PROFILES_NAME)


def cvap_for(geo_id: str, year: int, published: bool = True) -> dict:
    """The citizen voting-age population to divide `year`'s votes by: {'cvap', 'moe', 'period', 'basis'}, or
    {'why': ...}.

    `basis` 'published': the demographics file's `cvap` table (`geo_id` = the atlas id, `cvap_total`,
    `cvap_total_moe`), the Census Bureau's CVAP special tabulation; its 5-year period is `meta.cvap_release`
    ('2020-2024'). Never for a district in `withheld_districts` (redrawn since the tabulation, so the published
    figure describes other lines).

    `basis` 'estimated': where there is no published figure to use and the file carries the block-profiles tables,
    the `est_cvap` row, built from block groups on the lines the atlas holds now (the table holds only estimates that
    build did not withhold). Its margin is sampling error only. `published=False` skips the published table, for
    levels the Census Bureau does not tabulate.

    A figure is given only for an election inside the period. No file, no table or no row: no figure."""
    p = profiles_path()
    if not p.is_file():
        return {"why": "no citizen voting-age population figures are loaded on this server"}
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            period = (conn.execute("SELECT value FROM meta WHERE key = 'cvap_release'").fetchone() or [None])[0]
            years = [int(y) for y in str(period or "").split("-") if y.isdigit()]
            if len(years) != 2:
                return {"why": "the citizen voting-age population figures carry no survey period"}
            if not years[0] <= year <= years[1]:
                return {"why": f"the citizen voting-age population figures are the {period} estimate, used only for "
                               "elections in those years"}
            redrawn = bool(conn.execute("SELECT 1 FROM withheld_districts WHERE geo_id = ?", (geo_id,)).fetchone())
            row = None if redrawn or not published else conn.execute(
                "SELECT cvap_total, cvap_total_moe FROM cvap WHERE geo_id = ?", (geo_id,)).fetchone()
            est = None
            if not (row and row[0] and row[0] > 0):
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if BLOCK_TABLES <= tables:
                    est = conn.execute(
                        "SELECT e.cvap_total, e.cvap_total_moe, q.uncovered_share FROM est_cvap e "
                        "LEFT JOIN est_quality q ON q.geo_id = e.geo_id WHERE e.geo_id = ?", (geo_id,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:      # not the file we expect: no CVAP here
        return {"why": "no citizen voting-age population figures are loaded on this server"}
    if row and row[0] and row[0] > 0:
        return {"cvap": int(row[0]), "moe": None if row[1] is None else int(row[1]), "period": period, "basis": "published"}
    if est and est[0] and est[0] > 0:
        return {"cvap": int(est[0]), "moe": None if est[1] is None else int(est[1]), "period": period,
                "basis": "estimated", "uncovered": est[2] or 0.0}
    if redrawn:
        return {"why": f"this district was redrawn for 2026, and the {period} citizen voting-age population "
                       "is published only for its old lines"}
    return {"why": f"the {period} citizen voting-age population tabulation has no figure for this geography"}


# ---------- the tool ----------

def _num(v: float | None) -> int | float | None:
    if v is None:
        return None
    return int(round(v))


def _atlas_row(geo_id: str) -> sqlite3.Row | None:
    from election_atlas import site
    return site._server().db().execute(
        "SELECT id, level, name, full_name, region, country FROM geographies WHERE id = ?", (geo_id,)).fetchone()


def _coverage(conn: sqlite3.Connection, region: str | None) -> dict | None:
    """The measured match for a state's precinct returns (latest year), trimmed for output."""
    r = conn.execute("SELECT region, year, passed, report FROM coverage WHERE region = ? ORDER BY year DESC LIMIT 1",
                     (region,)).fetchone()
    if not r:
        return None
    rep = json.loads(r["report"])
    out = {"state": r["region"], "year": r["year"], "stored": bool(r["passed"])}
    for k in ("precincts_matched_share", "matched_vote_share", "allocated_vote_share", "unmatched_vote_share",
              "truncated_name_vote_share", "reason"):
        if rep.get(k) is not None:
            out[k] = rep[k]
    out["_test"] = rep.get("allocation_test")
    out["_county_rows"] = rep.get("county_rows", True)
    return out


CAUTION_ALLOCATED = 0.10     # computed rows with more of their votes than this spread from countywide pools carry a caution
CAUTION_UNPLACED = 0.02      # ...and districts whose max_unplaced_vote_share is above this
UNPLACED_MEANING = ("votes in this district's counties that could not be placed in any precinct, as a share of the "
                    "district's total; the true figure could be higher by up to this much")


def _has(row: sqlite3.Row, key: str):
    return row[key] if key in row.keys() else None      # a data file made before the column existed


def _caution(row: sqlite3.Row, cov: dict | None) -> str | None:
    """Words of warning for a computed figure whose votes were partly placed by rule, with the measured error."""
    if row["basis"] == "reported":
        return None
    msgs = []
    alloc = row["allocated_vote_share"] or 0
    if alloc >= CAUTION_ALLOCATED:
        msg = (f"{alloc:.0%} of these votes were cast countywide (early-voting sites, mail, provisional) and spread across "
               "precincts in proportion to each party's precinct votes. Checked against North Carolina's own published "
               "district figures, districts built this way had vote counts off by several percent (up to 5%) and the "
               "two-party share off by about a point.")
        band = ((cov or {}).get("_test") or {}).get("levels", {}).get(row["level"], {}).get(
            "over_60pct_allocated" if alloc >= 0.6 else "30_to_60pct_allocated") if alloc >= 0.30 else None
        if band:
            msg += (f" Where the true figures are known, {band['units']} such {row['level'].replace('_', ' ')}s were off by a "
                    f"median of {band['margin_error_median']} and at most {band['margin_error_max']} points of margin.")
        msgs.append(msg)
    bound = _has(row, "max_unplaced_vote_share") or 0
    if bound > CAUTION_UNPLACED:
        msgs.append(f"Votes equal to {bound:.1%} of this district's total were cast in its counties in precincts that "
                    "could not be matched to a current precinct. They were spread across those counties by rule; if "
                    "they really belong here, this district's votes are too low by up to that much. The bound is on "
                    "the total: one candidate's votes can be off by more where the missing precincts were lopsided.")
    return " ".join(msgs) or None


def election_results(id: str, year: int | None = None) -> dict:
    """Presidential election results and partisan lean for a US geography: votes for the Democratic and Republican
    candidates and all others, total votes, two-party share, margin, swing since the previous presidential election
    and lean (the place's two-party share minus the nation's), one entry per election year.

    Covers US states and counties ('us:state:37', 'us:county:37183') and, in the states listed in `computed_states`,
    precincts and the 2026 congressional and state legislative districts ('us:congressional_district:4835').
    `basis` says what each figure is. 'reported' is the published county or state return. 'computed_from_precincts'
    is 2024 precinct returns matched to current precincts and summed by this server: an estimate, never an official
    result. Its `matched_vote_share` is the part of the votes that came from matched precincts or whole counties,
    `allocated_vote_share` the part cast countywide (early, mail, provisional) and spread across precincts in
    proportion to their votes, `estimated_vote_share` the part from precincts that could not be matched. For a
    district, `max_unplaced_vote_share` is the votes in this district's counties that could not be placed in any
    precinct, as a share of the district's total; the true figure could be higher by up to this much. A figure with
    too much of any of these, or one found more than 2% off the state's own published figure, is withheld and
    `results` comes back empty with a `note`; `caution` appears on a figure to quote with care. `state_match` gives the
    state's own match, including `truncated_name_vote_share`, the part matched because one precinct name was the
    other cut short. Margin, lean and swing are percentage points, positive toward Democrats ('D+4.2'), negative
    toward Republicans ('R+11.0'). `total` is presidential votes, the stand-in for ballots cast (`ballots_cast` and
    `registered_voters` appear in the few states whose returns carry them). `turnout_rate` is 2024 presidential votes
    divided by citizen voting-age population (the Census Bureau's 2020-2024 estimate), and `turnout_basis` says so.
    For a district redrawn for 2026 the Bureau has no figure on the new lines; where Boundary Atlas has estimated one
    from block groups the rate uses it, `cvap_basis` is 'estimated', `turnout_basis` says so and
    `turnout_rate_range` gives the estimate's margin; otherwise there is no rate. Precincts never have one. Pass
    `year` for one election. US only; nothing for
    cities, ZIP codes or local districts."""
    conn = db()
    if conn is None or not available():
        return {"error": "Election results are not loaded on this server."}
    g = _atlas_row(id)
    if not g:
        return {"error": f"No geography with id {id!r}. Use search_geographies to find IDs."}
    if g["country"] != "US":
        return {"error": "Election results cover the United States only."}
    where, args = "geo_id = ?", [id]
    if year is not None:
        where += " AND year = ?"
        args.append(year)
    rows = conn.execute(f"SELECT * FROM results WHERE {where} ORDER BY year DESC, basis DESC", args).fetchall()
    states = [r[0] for r in conn.execute("SELECT region FROM coverage WHERE passed = 1 ORDER BY region")]
    cov = _coverage(conn, g["region"])
    out: dict[str, Any] = {"id": id, "name": g["full_name"] or g["name"], "level": g["level"], "office": "U.S. President"}
    if not rows:
        why = "No results for this geography."
        if g["level"] in (*DISTRICT_LEVELS, "precinct"):
            if cov and not cov["stored"]:
                why = (f"No precinct or district results are stored for {g['region']}: its precinct returns could not "
                       f"be matched to the atlas's precincts well enough. {cov.get('reason', '')}").strip()
            elif not cov:
                why = (f"Precinct and district results are computed for these states only: {', '.join(states) or 'none yet'}."
                       " Ask for the county or the state instead.")
            else:
                w = conn.execute("SELECT * FROM withheld WHERE geo_id = ? ORDER BY year DESC", (id,)).fetchone()
                if w and w["reason"] == "allocated":
                    why = (f"No figure is stored for this one: {w['allocated_vote_share']:.0%} of its 2024 votes were "
                           "cast countywide (early-voting sites, mail, provisional) rather than in a precinct, too many "
                           "to place by rule. Its county and state totals are available.")
                elif w and w["reason"] == "unplaced":
                    why = (f"No figure is stored for this one: votes equal to {w['max_unplaced_vote_share']:.0%} of its "
                           "2024 total were cast in its counties in precincts that could not be matched to a current "
                           "precinct, and any of them could belong to it; the limit is 10%. Its county and state "
                           "totals are available.")
                elif w and w["reason"] == "official_check":
                    why = ("No figure is stored for this one: the computed figure was more than 2% off the one the "
                           f"state itself publishes ({w['source']}), so it is withheld rather than given wrong. Use "
                           "the published figure.")
                elif w:
                    why = (f"No figure is stored for this one: {w['estimated_vote_share']:.0%} of its 2024 votes were "
                           "cast in precincts that could not be matched to a current precinct (redrawn or renamed "
                           "since 2024); the limit is 5%.")
                else:
                    why = ("No figure is stored for this one: no 2024 precinct return matched it (a precinct created, "
                           "renamed or renumbered since 2024).")
        elif g["level"] not in ("state", "county"):
            why = "Results are held for states and counties, and for precincts and districts in the computed states."
        elif g["level"] == "county" and cov and cov["stored"] and not cov["_county_rows"]:
            why = (f"No county figure for {g['region']}: its returns give absentee and early votes by legislative "
                   "district, not by county, so a county sum would leave them out. Its state and district totals "
                   "are available.")
        elif year is None:
            why = "No results are loaded for this state or county yet."
        out.update(results=[], note=why, computed_states=states)
        return out
    results, sources, no_rate = [], {}, {}
    estimated_rate = False
    for r in rows:
        d: dict[str, Any] = {
            "year": r["year"], "basis": r["basis"], "dem": _num(r["dem"]), "rep": _num(r["rep"]),
            "other": _num(r["other"]), "total": _num(r["total"]),
            "two_party_dem_share": None if r["two_party_dem_share"] is None else round(r["two_party_dem_share"], 4),
            "margin": label(r["margin"]), "margin_pts": None if r["margin"] is None else round(r["margin"], 2),
            "lean": label(r["lean"]), "lean_pts": None if r["lean"] is None else round(r["lean"], 2),
            "lean_vs_state": label(r["lean_vs_state"]),
            "swing": label(r["swing"]), "swing_pts": None if r["swing"] is None else round(r["swing"], 2),
        }
        if r["basis"] != "reported":
            for k in ("matched_vote_share", "allocated_vote_share", "estimated_vote_share", "max_unplaced_vote_share"):
                d[k] = None if _has(r, k) is None else round(r[k], 4)
            d["caution"] = _caution(r, cov)
        d["ballots_cast"], d["registered_voters"] = r["ballots_cast"], r["registered_voters"]
        no_published = {"why": "the Census Bureau publishes no citizen voting-age population for "
                               f"{NO_CVAP_LEVELS.get(g['level'])}"}
        if g["level"] in NEVER_A_RATE:
            c = no_published
        elif g["level"] in NO_CVAP_LEVELS:      # council and county board districts: an estimate or nothing
            c = cvap_for(id, r["year"], published=False)
            c = c if "cvap" in c else no_published
        else:
            c = cvap_for(id, r["year"])
        rate = turnout_rate(r["total"], c.get("cvap"))      # always presidential votes, so places compare alike
        if rate is not None:
            d["turnout_rate"] = round(rate, 4)
            d["cvap"] = c["cvap"]
            d["cvap_moe"] = c["moe"]
            if c["basis"] == "estimated":
                estimated_rate = True
                d["cvap_basis"] = "estimated"
                d["turnout_basis"] = EST_RATE_LABEL.format(
                    year=r["year"], period=c["period"],
                    computed="" if r["basis"] == "reported" else " (computed from precinct returns)")
                if c["moe"] and c["cvap"] - c["moe"] > 0:
                    d["turnout_rate_range"] = [round(r["total"] / (c["cvap"] + c["moe"]), 4),
                                               round(r["total"] / (c["cvap"] - c["moe"]), 4)]
                if c.get("uncovered", 0) >= 0.005:
                    d["cvap_note"] = (f"{c['uncovered']:.1%} of this area's 2020 residents live in block groups the "
                                      f"{c['period']} release has no figures for, so `cvap` is low by about that much.")
            else:
                d["turnout_basis"] = RATE_LABEL.format(year=r["year"], period=c["period"])
        else:
            no_rate.setdefault(c.get("why") or "the figures do not give a rate", None)
        d["note"] = r["note"]
        results.append({k: v for k, v in d.items() if v is not None})
        sources[r["source_id"]] = None
    out["results"] = results
    out["turnout_note"] = "`total` is presidential votes, the usual stand-in for ballots cast."
    if estimated_rate:
        out["turnout_note"] += (" This district was redrawn for 2026 or has no published figure, so its `cvap` is "
                                "Boundary Atlas's estimate from block groups on the current lines, not a Census Bureau "
                                "figure for the district; `turnout_rate_range` carries the estimate's 90% sampling "
                                "margin only, and fitting block groups to the lines adds error it does not show.")
    if any("turnout_rate" in x for x in results):
        out["turnout_note"] += (" `turnout_rate` divides it by `cvap`, a survey estimate of citizens aged 18 and over "
                                "across the years named (90% margin of error `cvap_moe`), not a count of eligible or "
                                "registered voters.")
    if no_rate:
        some = any("turnout_rate" in x for x in results)
        out["turnout_note"] += f" No turnout rate{' for the other years' if some else ''}: {'; '.join(no_rate)}."
    if any(x["basis"] != "reported" for x in results):
        if g["level"] in ("state", "county"):
            out["caveat"] = ("Summed by Boundary Atlas from precinct returns; not the certified total, which can "
                             "differ by a few votes.")
        else:
            out["caveat"] = ("Computed by Boundary Atlas from 2024 precinct returns; not an official result. Precincts "
                             "are matched by code or name within a county, so a precinct redrawn since 2024 under the "
                             "same code carries its old votes.")
            if cov:
                out["state_match"] = {k: v for k, v in cov.items() if not k.startswith("_")}
    if all(x.get("lean") is None for x in results):
        out["lean_note"] = ("Lean against the nation needs the national two-party share, which is not loaded yet; "
                            "`lean_vs_state` compares with the state instead.")
    out["computed_states"] = states
    q = ",".join("?" * len(sources))
    out["sources"] = [{k: s[k] for k in s.keys() if s[k] is not None} for s in conn.execute(
        f"SELECT id, name, publisher, url, license, vintage, fetched_at FROM sources WHERE id IN ({q})", list(sources))]
    out["attribution"] = ATTRIBUTION
    return out


def register(mcp) -> None:
    """Add the election_results tool, but only when a results file is there: without one the server is as before."""
    if not available():
        return
    mcp.tool(title="Election results and partisan lean", annotations=RO)(election_results)
