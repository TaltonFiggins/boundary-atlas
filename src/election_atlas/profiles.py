"""Demographic profiles: the `demographic_profile` tool, read from `atlas.profiles.db`.

The figures live in their own SQLite file beside the atlas (`ATLAS_PROFILES_DB` to put it elsewhere), built by
`uv run python -m election_atlas.ingest demographics` (see ingest/demographics.py for what is in it and where it
comes from). The server only ever reads it. To ship it, upload the file next to the hosted atlas and restart; it is
independent of the atlas file, so swapping in a rebuilt atlas or applying a local-district patch leaves it alone.
Its tables are keyed by atlas id, so it can also be attached for SQL:
`ATTACH 'atlas.profiles.db' AS profiles; SELECT ... FROM geographies g JOIN profiles.acs_profile p ON p.geo_id = g.id`.

When the file is absent the tool is not registered and `data_freshness` lists nothing extra: the server behaves
exactly as it does without this module.

`uv run python -m election_atlas.ingest block-profiles` (ingest/block_profiles.py) adds a second set of tables to
the same file, for the geographies the Bureau publishes nothing for on their current lines: 2020 Census counts for
voting precincts, council districts, county board districts and redrawn districts (`block_counts`), and ACS
figures estimated from block groups for all of those except precincts (`est_profile`, `est_cvap`). With those
tables the same tool answers for them, and every figure says which of three things it is: `published` (the
Bureau's own ACS estimate for this geography), `counted_2020` (a 2020 Census count on current lines) or `estimated`
(allocated from block groups). Without them the tool answers exactly as it did before they existed. Those tables
follow the atlas's precinct, council and county board lines: after new local districts are loaded, run that loader
again (it reuses its saved work for states whose lines did not change) and ship the file again; until then a new
district answers as it did before.
"""

from __future__ import annotations

import math
import os
import sqlite3
from pathlib import Path

from mcp.types import ToolAnnotations

from election_atlas.db import DB_PATH

NAME = "atlas.profiles.db"
RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
LEVELS = ("state", "county", "county_subdivision", "place", "zcta", "congressional_district",
          "state_senate_district", "state_house_district")
# Levels the Census Bureau publishes no survey figures for, and what to say about them.
UNPUBLISHED = {"precinct": "voting precincts", "vtd_2020": "voting precincts", "council_district": "city council districts",
               "county_district": "county board districts"}
# CVAP by race in the tool's answer: group -> the special tabulation's lines it adds up (see ingest CVAP_LINES).
CVAP_GROUPS = {"total": ("total",), "hispanic": ("hispanic",), "white": ("white",), "black": ("black",),
               "asian": ("asian",), "aian": ("aian",), "nhpi": ("nhpi",),
               "two_or_more": ("aian_white", "asian_white", "black_white", "aian_black", "other_multi")}
FLAG_NOTES = {"open_ended": "beyond the published range (top- or bottom-coded), so it has no margin of error",
              "derived": "added up from other tables because this one is not published for this level"}
EST_FLAG_NOTES = {"interpolated": "interpolated from the allocated distribution, not an average of medians; no margin of error",
                  "open_ended": "the middle of the distribution falls in the top bracket: at or above this value; no margin of error"}
# Levels answered from 2020 Census blocks. A precinct gets counts and never an estimate.
PRECINCT_LEVELS = ("precinct", "vtd_2020")
LOCAL_LEVELS = ("council_district", "county_district")
DISTRICT_LEVELS = ("congressional_district", "state_senate_district", "state_house_district")
COUNT_GROUPS = ("hispanic", "white_nh", "black_nh", "asian_nh", "aian_nh", "nhpi_nh", "other_nh", "two_or_more_nh")
COUNT_LABEL = "2020 Census count on current lines"
EST_LABEL = "estimated from block groups"
# What the `basis` on every figure means (only the ones an answer uses are listed in its `labels`).
LABELS = {
    "published": "Census Bureau American Community Survey {period} 5-year estimate, published for this geography; "
                 "moe is the 90% margin of error",
    "counted_2020": COUNT_LABEL + ": the April 1 2020 Census counts of the blocks inside the lines the atlas holds "
                    "now. A count, not an estimate, and not current population; off only where a line splits a block",
    "estimated": EST_LABEL + ": ACS {period} block-group figures shared among each block group's 2020 Census blocks "
                 "and summed over the blocks inside the current lines. Not published by the Census Bureau; moe covers "
                 "sampling error only",
}
EST_METHOD = ("Each block group's ACS {period} figure is shared among its 2020 Census blocks in proportion to "
              "voting-age population (total population for all-ages measures, occupied housing units for household "
              "measures), then the blocks inside these lines are added up. Citizen voting-age population by race is "
              "the block-group CVAP special tabulation, allocated the same way. Foreign-born, naturalized and "
              "noncitizen figures are allocated from census tracts, the smallest area they are published for.")
EST_MARGINS = ("moe is the root of the summed squares of each block group's margin times the share of it taken: "
               "sampling error only. The allocation adds error the margin does not show; see `checked`.")
EST_MEDIANS = ("Medians (age, household income, home value) are interpolated from the allocated distribution, never "
               "averaged from block-group medians, and carry no margin.")

# How far an estimate made from block groups can be trusted depends on how big the area is and how much of it lies
# in block groups it has only part of. The loader checks the method per class (table est_validation, scope = the
# class's name) and the tool quotes the check for the class a district falls in.
SIZE_CLASSES = ((1_000, "under 1,000 people"), (2_500, "1,000 to 2,500 people"), (5_000, "2,500 to 5,000 people"),
                (10_000, "5,000 to 10,000 people"), (50_000, "10,000 to 50,000 people"),
                (200_000, "50,000 to 200,000 people"), (float("inf"), "200,000 people or more"))
SPLIT_CLASSES = ((0.15, "under 15% of adults in split block groups"), (0.5, "15% to 50% of adults in split block groups"),
                 (float("inf"), "half or more of adults in split block groups"))


def accuracy_class(population: float | None, split_share: float | None) -> str:
    size = next(name for top, name in SIZE_CLASSES if (population or 0) < top)
    split = next(name for top, name in SPLIT_CLASSES if (split_share or 0) < top)
    return f"{size}; {split}"


_conn: sqlite3.Connection | None = None
_conn_path: Path | None = None
_measures: list[sqlite3.Row] = []
_tables: set[str] = set()


def path() -> Path:
    return Path(os.environ.get("ATLAS_PROFILES_DB") or Path(DB_PATH).parent / NAME)


def available() -> bool:
    return path().is_file()


def conn() -> sqlite3.Connection | None:
    """A read-only connection to the profiles file, or None when there is no file."""
    global _conn, _conn_path, _measures, _tables
    p = path()
    if _conn is not None and _conn_path == p and p.is_file():
        return _conn
    if _conn is not None:
        _conn.close()
        _conn = None
    if not p.is_file():
        return None
    _conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn_path = p
    _measures = _conn.execute("SELECT * FROM measures ORDER BY position").fetchall()
    _tables = {r[0] for r in _conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return _conn


def has_block_profiles() -> bool:
    """Whether the file carries the tables the block-profiles loader adds."""
    return conn() is not None and {"block_counts", "est_profile", "est_cvap", "est_flags", "est_quality",
                                   "est_validation"} <= _tables


def source_rows() -> list[sqlite3.Row]:
    """The file's own `sources` rows (same columns as the atlas's), for data_freshness. Empty without the file."""
    c = conn()
    return c.execute("SELECT * FROM sources ORDER BY id").fetchall() if c is not None else []


def share_moe(n: float, n_moe: float | None, d: float, d_moe: float | None) -> float | None:
    """Margin of error of n / d as a percentage, where n is part of d (the Census Bureau's formula for a derived
    proportion; when the value under the root is negative it says to use the ratio formula instead)."""
    if not d or n_moe is None or d_moe is None:
        return None
    p = n / d
    under = n_moe ** 2 - p ** 2 * d_moe ** 2
    if under < 0:
        under = n_moe ** 2 + p ** 2 * d_moe ** 2
    return 100 * math.sqrt(under) / d


def _figure(est, moe, base=None, base_moe=None, of: str | None = None, basis: str | None = None) -> dict:
    out = {"estimate": est}
    if moe is not None:
        out["moe"] = moe
    if of and base:
        out["pct"] = round(100 * est / base, 1)
        pm = share_moe(est, moe, base, base_moe)
        if pm is not None:
            out["pct_moe"] = round(pm, 1)
        out["of"] = of
    if basis:
        out["basis"] = basis
    return out


def _profile(c: sqlite3.Connection, row: sqlite3.Row, basis: str | None = None) -> tuple[dict, list[str]]:
    """The profile's groups from an acs_profile row, or from an est_profile row when basis is 'estimated'."""
    estimated = basis == "estimated"
    flags = dict(c.execute(f"SELECT measure, flag FROM {'est_flags' if estimated else 'acs_flags'} WHERE geo_id = ?",
                           (row["geo_id"],)).fetchall())
    notes = EST_FLAG_NOTES if estimated else FLAG_NOTES
    groups: dict[str, dict] = {}
    derived = []
    for m in _measures:
        est = row[m["key"]]
        if est is None:
            continue
        base = m["share_of"]
        fig = _figure(est, row[m["key"] + "_moe"], row[base] if base else None, row[base + "_moe"] if base else None,
                      base, basis)
        if flags.get(m["key"]) in notes:
            fig["note"] = notes[flags[m["key"]]]
        if (m["moe"] == "derived" or flags.get(m["key"]) == "derived") and "moe" in fig:
            derived.append(m["key"])
        groups.setdefault(m["grp"], {})[m["key"]] = fig
    return groups, derived


def _count(n: int, base: int | None = None, of: str | None = None) -> dict:
    out = {"count": n}
    if of and base:
        out["pct"] = round(100 * n / base, 1)
        out["of"] = of
    out["basis"] = "counted_2020"
    return out


def _counts(c: sqlite3.Connection, geo_id: str) -> dict | None:
    """The 2020 Census counts on current lines for one geography, from block_counts."""
    r = c.execute("SELECT * FROM block_counts WHERE geo_id = ?", (geo_id,)).fetchone()
    if not r:
        return None
    day = c.execute("SELECT value FROM meta WHERE key = 'census_day'").fetchone()
    pop, vap = r["population"], r["voting_age"]
    return {
        "label": COUNT_LABEL, "as_of": day[0] if day else "2020-04-01", "blocks": r["blocks"],
        "totals": {"population": _count(pop), "voting_age": _count(vap, pop, "population")},
        "race_ethnicity": {g: _count(r[g], pop, "population") for g in COUNT_GROUPS},
        "voting_age_race_ethnicity": {g: _count(r[g + "_18plus"], vap, "voting_age") for g in COUNT_GROUPS},
        "housing": {"housing_units": _count(r["housing_units"]),
                    "occupied_units": _count(r["occupied_units"], r["housing_units"], "housing_units")},
        "note": "Counted on April 1 2020, so not current population. Each 2020 block is counted where its internal "
                "point falls; a line that splits a block puts the whole block on one side. The Bureau adds small "
                "random changes to 2020 block counts to protect privacy, which matter most for the smallest areas.",
    }


def _checked(c: sqlite3.Connection, population: float | None, split_share: float | None) -> dict | None:
    """What the loader's check of the estimating method found for areas like this one."""
    scope = accuracy_class(population, split_share)
    r = c.execute("SELECT n, median_abs, p95_abs FROM est_validation WHERE scope = ? AND measure = '*shares'", (scope,)).fetchone()
    if not r:
        return None
    out = {"class": scope,
           "against": "the Bureau's published ACS figures for cities, towns and districts of this class that it does "
                      "publish, estimated the same way",
           "share_points_off_median": round(r["median_abs"], 1), "share_points_off_95th_percentile": round(r["p95_abs"], 1),
           "comparisons": r["n"]}
    worst = c.execute("SELECT measure, p95_abs FROM est_validation WHERE scope = ? AND kind = 'share' AND measure != '*shares' "
                      "ORDER BY p95_abs DESC LIMIT 1", (scope,)).fetchone()
    if worst:
        out["least_reliable_share"] = {"measure": worst["measure"], "points_off_95th_percentile": round(worst["p95_abs"], 1)}
    return out


def _estimated(c: sqlite3.Connection, geo_id: str, period: str) -> dict | None:
    """profile, CVAP and method for a geography whose figures are estimated from block groups; None without a row."""
    row = c.execute("SELECT * FROM est_profile WHERE geo_id = ?", (geo_id,)).fetchone()
    if not row:
        return None
    groups, _ = _profile(c, row, "estimated")
    out: dict = {"profile": groups}
    cv = c.execute("SELECT * FROM est_cvap WHERE geo_id = ?", (geo_id,)).fetchone()
    cv = _cvap(cv, "estimated") if cv else None
    if cv:
        out["citizen_voting_age_by_race"] = cv
    q = c.execute("SELECT * FROM est_quality WHERE geo_id = ?", (geo_id,)).fetchone()
    method = {"label": EST_LABEL, "period": period, "method": EST_METHOD.format(period=period), "margins": EST_MARGINS,
              "medians": EST_MEDIANS}
    if q:
        method["block_groups"] = q["block_groups"]
        method["share_of_adults_in_split_block_groups"] = round(q["split_share"], 2)
        checked = _checked(c, row["population"], q["split_share"])
        if checked:
            method["checked"] = checked
        if q["uncovered_share"] and q["uncovered_share"] >= 0.005:
            method["not_covered"] = (f"{q['uncovered_share']:.1%} of this area's 2020 residents live in block groups "
                                     f"the {period} release has no figures for, so totals here are low by about that much.")
    out["estimate_method"] = method
    return out


def _containing(db: sqlite3.Connection, g: sqlite3.Row) -> list[dict]:
    """Larger areas a precinct lies in that do have a profile: its county, then council, county board, legislative
    and congressional districts, with the share of the precinct's 2020 residents inside each."""
    order = ("county", "county_subdivision", "place") + LOCAL_LEVELS + DISTRICT_LEVELS[::-1]
    out = []
    if g["parent_id"] and g["parent_id"].split(":")[1] in order:
        p = db.execute("SELECT id, level, name, full_name FROM geographies WHERE id = ?", (g["parent_id"],)).fetchone()
        if p:
            out.append({"id": p["id"], "level": p["level"], "name": p["full_name"] or p["name"]})
    rows = db.execute(
        "SELECT t.id, t.level, t.name, t.full_name, l.weight FROM geo_links l JOIN geographies t ON t.id = l.to_id "
        "WHERE l.from_id = ? AND l.relation IN ('within', 'overlaps', 'approximate')", (g["id"],)).fetchall()
    seen = {o["id"] for o in out}
    for r in sorted((r for r in rows if r["level"] in order and r["id"] not in seen),
                    key=lambda r: (order.index(r["level"]), -(r["weight"] or 0))):
        out.append({"id": r["id"], "level": r["level"], "name": r["full_name"] or r["name"],
                    **({"share_of_precinct": r["weight"]} if r["weight"] is not None else {})})
    return out[:12]


def _labels(period: str, *used: str) -> dict:
    return {k: LABELS[k].format(period=period) for k in used}


def _block_answer(db: sqlite3.Connection, c: sqlite3.Connection, g: sqlite3.Row, head: dict, period: str) -> dict | None:
    """The answer for a precinct, council district or county board district from the block-profile tables, or None
    when they hold nothing for it (the caller then answers as it did before those tables existed)."""
    counts = _counts(c, g["id"])
    precinct = g["level"] in PRECINCT_LEVELS
    est = None if precinct else _estimated(c, g["id"], period)
    if counts is None and est is None:
        return None
    out = {**head, "period": period,
           "labels": _labels(period, *(["counted_2020"] if counts else []), *(["estimated"] if est else []))}
    if counts:
        out["census_2020"] = counts
    sources = [_source(c, "us-census-pl94171-")] if counts else []
    if est:
        out.update(est)
        sources += [_source(c, "us-census-acs5-%-block-groups")]
    else:
        out["profile"] = None
        q = None if precinct else c.execute("SELECT * FROM est_quality WHERE geo_id = ? AND withheld > 0", (g["id"],)).fetchone()
        if q and q["withheld"] == 2:
            out["reason"] = (f"No survey estimates are given for this district: {q['uncovered_share']:.0%} of its 2020 "
                             f"residents live in block groups the {period} survey release has no figures for. Use the "
                             "2020 Census counts here, or the profile of the city or county it belongs to (`try`).")
        elif q:
            chk = _checked(c, q["population_estimate"], q["split_share"])
            seen = (f" Checked against published figures for areas of this class ({chk['class']}), shares estimated "
                    f"that way were off by more than {chk['share_points_off_95th_percentile']} points one time in "
                    "twenty.") if chk else ""
            out["reason"] = ("No survey estimates are given for this district: it is as small as a voting precinct "
                             "and made of pieces of block groups, so estimates allocated from block groups are too "
                             f"uncertain to give.{seen} Use the 2020 Census counts here, which are exact for 2020, "
                             "or the profile of the city or county it belongs to (`try`).")
        elif precinct:
            pop = counts["totals"]["population"]["count"] if counts else None
            chk = _checked(c, pop, 1.0)
            worst = chk.get("least_reliable_share") if chk else None
            seen = (f" Checked against published figures for areas of {chk['class'].split(';')[0]}, shares estimated "
                    f"that way were off by more than {chk['share_points_off_95th_percentile']} points one time in "
                    "twenty" + (f" (the least reliable, {worst['measure']}, by more than "
                                f"{worst['points_off_95th_percentile']})" if worst else "") + ".") if chk else ""
            out["reason"] = ("No survey estimates are given for a single voting precinct. The Census Bureau publishes "
                             "none, and estimates allocated from block groups are too uncertain for an area this "
                             f"small.{seen} Use the 2020 Census counts here (counts, not estimates, as of April 1 2020), or the profile "
                             "of a larger area that contains the precinct (`instead`).")
            out["instead"] = _containing(db, g)
        else:
            out["reason"] = "No block group with survey figures has a 2020 block inside this district."
        if g["parent_id"] and g["parent_id"].split(":")[1] in LEVELS:
            out["try"] = g["parent_id"]
    out["sources"] = [s for s in sources if s]
    return out


def _cvap(row: sqlite3.Row, basis: str | None = None) -> dict | None:
    total, total_moe = row["cvap_total"], row["cvap_total_moe"]
    if total is None:
        return None
    out = {}
    for group, lines in CVAP_GROUPS.items():
        ests = [row[f"cvap_{ln}"] for ln in lines]
        moes = [row[f"cvap_{ln}_moe"] for ln in lines]
        if any(e is None for e in ests):
            continue
        est = sum(ests)
        moe = moes[0] if len(lines) == 1 else (None if any(x is None for x in moes) else round(math.sqrt(sum(x * x for x in moes))))
        out[group] = (_figure(est, moe, basis=basis) if group == "total"
                      else _figure(est, moe, total, total_moe, "total", basis))
    return out


def _source(c: sqlite3.Connection, prefix: str) -> dict | None:
    r = c.execute("SELECT id, name, publisher, license, attribution, vintage, fetched_at FROM sources WHERE id LIKE ? "
                  "ORDER BY length(id)", (prefix + "%",)).fetchone()
    return {k: r[k] for k in r.keys() if r[k] is not None} if r else None


def demographic_profile(id: str) -> dict:
    """Demographic profile of one US geography, for weighting a poll or sizing an electorate: total and voting-age
    population, adults by age (18-29, 30-44, 45-64, 65+), median age, sex, race and ethnicity (Hispanic of any race,
    and each race not Hispanic), citizen voting-age population (CVAP) by age, foreign-born and naturalized,
    education (people 25 and over, and citizens 18 and over), median household income, poverty, owners and renters,
    median home value, language at home, veterans. US only.

    Every figure carries a `basis`, and `labels` spells out the ones used:
    - `published`: the Census Bureau's own American Community Survey 5-year estimate for this geography (`period`
      gives the years). States, counties, towns and townships (county subdivisions), cities (places), ZIP codes
      (ZCTAs), and congressional and state legislative districts whose lines have not changed since the survey.
    - `estimated`: worked out by Boundary Atlas from the survey's block-group figures, for city council districts,
      county board districts, and congressional and legislative districts redrawn since the survey (their answer has
      a `redrawn` note). Read `estimate_method`: its `checked` says how far such estimates were off where the
      Bureau's own figure exists, and `share_of_adults_in_split_block_groups` how much rests on allocation.
    - `counted_2020`: 2020 Census counts on the current lines, under `census_2020` (population and voting-age
      population by race and Hispanic origin, housing units), for voting precincts, council districts, county board
      districts and redrawn districts. Exact for April 1 2020; not current population. Never call these estimates,
      and never call an estimate a count.

    Survey figures have an `estimate` and a 90% margin of error `moe`; shares carry `pct` and `pct_moe` of the
    measure named in `of`. Small places have wide margins, so read `moe` before comparing two of them. Margins
    listed under `derived_margins` were worked out from several table cells and are approximate; margins of
    `estimated` figures cover sampling error only. `citizen_voting_age_by_race` is the Census CVAP special
    tabulation, the usual denominator for turnout and voting-rights work (race groups there are not Hispanic; none
    for ZIP codes).

    A voting precinct gets 2020 counts only, with `profile: null`: survey estimates are too uncertain for one
    precinct, and `instead` lists the county and districts that contain it. So does a council or county board
    district as small and as split as a precinct (`try` names its city or county).
    """
    from election_atlas import server   # late import: server imports this module to register the tool

    db = server.db()
    g = db.execute("SELECT id, country, level, name, full_name, parent_id FROM geographies WHERE id = ?", (id,)).fetchone()
    if not g:
        return {"error": f"No geography with id {id!r}. Use search_geographies to find IDs."}
    if g["country"] != "US":
        return {"error": "Demographic profiles cover the United States only."}
    c = conn()
    if c is None:
        return {"error": "Demographic profiles are not loaded on this server."}
    head = {"id": g["id"], "level": g["level"], "name": g["full_name"] or g["name"]}
    period = c.execute("SELECT value FROM meta WHERE key = 'acs_vintage'").fetchone()[0]
    blocks = has_block_profiles()
    if g["level"] in UNPUBLISHED:
        out = _block_answer(db, c, g, head, period) if blocks else None
        if out is not None:
            return out
        out = {**head, "profile": None,
               "reason": f"The Census Bureau publishes no survey figures for {UNPUBLISHED[g['level']]}."}
        if g["parent_id"] and g["parent_id"].split(":")[1] in LEVELS:
            out["try"] = g["parent_id"]
        return out
    if g["level"] not in LEVELS:
        return {**head, "profile": None, "reason": f"No demographic profiles at level {g['level']!r}."}
    w = c.execute("SELECT * FROM withheld_districts WHERE geo_id = ?", (id,)).fetchone()
    if w:
        est = _estimated(c, id, period) if blocks else None
        counts = _counts(c, id) if blocks else None
        if est is None:
            out = {**head, "period": period, "profile": None, "withheld": {
                "reason": f"Redrawn since the survey was tabulated. The {period} figures describe the district with "
                          f"this number on the {w['acs_lines']} lines; this one is on the lines of the "
                          f"{w['atlas_lines']}.",
                "share_of_2020_residents_changed": round(min(w["share_changed"], 1.0), 3),
                "instead": "Counties, cities, towns and ZIP codes were not redrawn: list the ones inside it with "
                           "related_geographies and read their profiles."}}
            if counts:               # no estimate could be made, but the 2020 counts on its lines are there
                out.update(labels=_labels(period, "counted_2020"), census_2020=counts,
                           sources=[s for s in (_source(c, "us-census-pl94171-"),) if s])
            return out
        out = {**head, "period": period,
               "labels": _labels(period, *(["counted_2020"] if counts else []), "estimated"),
               "redrawn": {
                   "reason": f"Redrawn since the survey was tabulated: the Bureau's published {period} figures describe "
                             f"the district with this number on the {w['acs_lines']} lines. This district is on the "
                             f"lines of the {w['atlas_lines']}, so its profile is estimated from block groups and "
                             "its 2020 counts are added up from blocks.",
                   "share_of_2020_residents_changed": round(min(w["share_changed"], 1.0), 3)}}
        if counts:
            out["census_2020"] = counts
        out.update(est)
        out["sources"] = [s for s in (_source(c, "us-census-acs5-%-block-groups"),
                                      _source(c, "us-census-pl94171-") if counts else None) if s]
        return out
    row = c.execute("SELECT * FROM acs_profile WHERE geo_id = ?", (id,)).fetchone()
    if not row:
        return {**head, "period": period, "profile": None,
                "reason": f"The {period} survey release has no figures for this geography. Usually that means it "
                          "was created or recoded after the survey's boundaries were set."}
    basis = "published" if blocks else None
    groups, derived = _profile(c, row, basis)
    out = {**head, "period": period, **({"labels": _labels(period, "published")} if blocks else {}), "profile": groups}
    cv = c.execute("SELECT * FROM cvap WHERE geo_id = ?", (id,)).fetchone()
    cv = _cvap(cv, basis) if cv else None
    if cv:
        out["citizen_voting_age_by_race"] = cv
    out["derived_margins"] = derived
    out["sources"] = [s for s in (_source(c, "us-census-acs5-"), _source(c, "us-census-cvap-") if cv else None) if s]
    return out


def register(mcp) -> None:
    """Add the tool, but only when the profiles file is there: without it the tool list is unchanged."""
    if available():
        mcp.tool(title="Demographic profile", annotations=RO)(demographic_profile)

