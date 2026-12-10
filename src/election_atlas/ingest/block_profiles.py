"""Demographics for the geographies the Census Bureau publishes nothing for on their current lines: voting
precincts, city council districts, county board districts, and congressional and legislative districts redrawn
since the American Community Survey was tabulated. Built from 2020 Census blocks.

  uv run python -m election_atlas.ingest block-profiles [--states TX,NJ]

Run it after `demographics`: it adds its own tables to the profiles file that loader builds (`atlas.profiles.db`)
and leaves every published figure alone. `demographics` rebuilds the whole file, so run this again after it. The
atlas is opened read-only. `--states` is for trying it out: the tables then hold those states only.

Two kinds of figure come out, and they are never mixed:

1. Counts. Every 2020 block is assigned to its district on the atlas's lines and the 2020 Census redistricting
   counts (PL 94-171 tables P2, P4 and H1: population, voting-age population, Hispanic origin and race for both,
   housing units) are added up. These are counts of April 1 2020 on current lines, exact except where a line
   splits a block (the block goes wherever its internal point is). Table `block_counts`.

2. Estimates. ACS 5-year block-group figures (and the block-group CVAP special tabulation) are shared among the
   blocks of each block group in proportion to 2020 voting-age population (total population for all-ages measures,
   occupied housing units for household measures), then summed by district. Tables `est_profile` and `est_cvap`,
   with the same columns as `acs_profile` and `cvap`. A margin of error is carried through as the root of the summed
   squares of each block group's margin times the share taken: sampling error only, the allocation adds error the
   margin does not show. Medians are never averaged: the bracketed distribution (household income, home value, age)
   is allocated and summed, and the median is interpolated inside the bracket that holds the middle; it has no
   margin. Three measures the Bureau stops at the tract (foreign-born, naturalized, not a citizen) are allocated
   from tracts.

Who gets an estimate. Redrawn districts, council districts and county board districts do; a single precinct never
does. Nor does a council or county board district as small and as split as a precinct (MAX_P95_POINTS: its class
of size and splitting must have checked out, see below), or a district the ACS release does not cover
(MAX_UNCOVERED_SHARE). `est_quality` has a row for every district either way, saying which.

Block assignment: congressional and legislative districts from the Census block equivalency files the crosswalk
uses (exact); precincts from the block-to-precinct assignment the precinct loaders wrote (falling back to the
atlas's precinct shapes when that file is older than the atlas); council and county board districts by the block's
internal point in the atlas's stored shapes, one government at a time, as the local district loader does. The
assignment and the block counts are saved per state under `data/cache/block-profiles/`, so a second run only redoes
states whose inputs changed. Downloads (PL 94-171 state files, 1.3 GB; five more ACS tables, 0.5 GB) are cached.

Checks are part of every run. Block sums are compared with the published 2020 county counts (`block_checks`). And
the estimating method is run on areas the Bureau does publish: districts that were NOT redrawn, and every city and
town (place) on its 2020 lines, thousands of them as small as a council district. The differences from the
published figures, per measure and per class of size and splitting, go in `est_validation`: that is the honest
error of the method, and the tool quotes it beside each estimate.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import sqlite3
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from election_atlas import profiles
from election_atlas.db import DB_PATH, connect, now

from .common import CACHE, Run, Source, fetch
from .demographics import (ACS_ATTR, ACS_PERIOD, ACS_URL, ACS_YEAR, CONTROLLED, CVAP_ATTR, CVAP_COLS, CVAP_LINES,
                           CVAP_URL, DISTRICT_LEVELS, MEASURES, NOT_AVAILABLE, OPEN_ENDED, REAL, _download)
from .us import CENSUS_LICENSE, CENSUS_TERMS, STATES, USPS_TO_FIPS

WORK = CACHE / "block-profiles"
PL_DIR = CACHE / "pl2020"
PL_URL = ("https://www2.census.gov/programs-surveys/decennial/2020/data/01-Redistricting_File--PL_94-171/"
          "{name}/{usps}2020.pl.zip")
CENSUS_DAY = "2020-04-01"
COUNT_LABEL = "2020 Census count on current lines"
EST_LABEL = "estimated from block groups"

# ---------- what is counted ----------

# The race and Hispanic-origin groups of profiles.py, and their line in PL 94-171 tables P2 (all ages) and P4 (18+).
GROUPS = {"hispanic": 2, "white_nh": 5, "black_nh": 6, "aian_nh": 7, "asian_nh": 8, "nhpi_nh": 9, "other_nh": 10,
          "two_or_more_nh": 11}
COUNT_COLS = (["population", "voting_age"] + list(GROUPS) + [g + "_18plus" for g in GROUPS]
              + ["housing_units", "occupied_units"])
POP, VAP, HU, OCC = 0, 1, len(COUNT_COLS) - 2, len(COUNT_COLS) - 1
# 0-based field positions in the PL 94-171 files. Geographic header: SUMLEV, GEOCOMP, LOGRECNO, GEOCODE, POP100,
# HU100, INTPTLAT, INTPTLON. Segment 1 is P1 (71 cells) then P2; segment 2 is P3 (71), P4 (73), then H1.
G_SUMLEV, G_GEOCOMP, G_LOGRECNO, G_GEOCODE, G_POP100, G_HU100, G_LAT, G_LON = 2, 4, 7, 9, 90, 91, 92, 93
S_LOGRECNO, P2_START, P4_START, H1_START = 4, 5 + 71, 5 + 71, 5 + 71 + 73

# Levels that get counts; the ones in ESTIMATED also get estimates. A precinct never gets an estimate.
TARGETS = ("congressional_district", "state_senate_district", "state_house_district", "precinct", "vtd_2020",
           "council_district", "county_district")
LOCAL = ("council_district", "county_district")
ESTIMATED = DISTRICT_LEVELS + LOCAL
# Cities and towns on their 2020 lines are assigned too, but only to check the method: the Bureau publishes ACS
# figures for every place, thousands of them as small as a council district, and nothing is stored for them here.
CHECK_ONLY = ("place",)
ASSIGNED = TARGETS + CHECK_ONLY
# The precinct rule, applied by evidence rather than by name: an estimate is stored only for a district whose class
# of size and splitting (profiles.accuracy_class) checked out with 95% of shares within this many percentage points
# of the published figure. A council or county board district as small and as split as a precinct gets counts only.
MAX_P95_POINTS = 8.0
MIN_COMPARISONS = 500           # a class checked on fewer comparisons than this is not judged
# No estimate either where more than this share of a district's 2020 residents live in block groups the ACS release
# has no figures for (the 2020-2024 release leaves out 14 tracts of Suffolk County, New York): its totals would be
# low by that much and its shares would describe the rest.
MAX_UNCOVERED_SHARE = 0.02

# ---------- what is estimated ----------


@dataclass(frozen=True)
class Est:
    """One measure estimated from small-area ACS cells. `key` is the acs_profile column it fills."""
    key: str
    table: str
    plus: tuple[int, ...]
    minus: tuple[int, ...] = ()
    weight: str = "vap"              # what a block's share of its block group is measured by: vap | pop | households
    unit: str = "block_group"        # block_group | tract (tables the Bureau does not publish for block groups)


@dataclass(frozen=True)
class Median:
    """A median worked out from an allocated distribution: `brackets` are the table lines in each bracket,
    `edges` the brackets' bounds (one more than the brackets; the last bracket is open-ended)."""
    key: str
    table: str
    brackets: tuple[tuple[int, ...], ...]
    edges: tuple[float, ...]
    weight: str
    digits: int = 0


def _r(a: int, b: int) -> tuple[int, ...]:
    return tuple(range(a, b + 1))


_B16004_LANG = (4, 9, 14, 19, 26, 31, 36, 41, 48, 53, 58, 63)     # each language group, in each of three age bands
ESTS: list[Est] = [
    Est("population", "B01001", (1,), weight="pop"),
    Est("voting_age", "B01001", (1,), (3, 4, 5, 6, 27, 28, 29, 30)),
    Est("male", "B01001", (2,), weight="pop"),
    Est("female", "B01001", (26,), weight="pop"),
    Est("age_18_29", "B01001", _r(7, 11) + _r(31, 35)),
    Est("age_30_44", "B01001", _r(12, 14) + _r(36, 38)),
    Est("age_45_64", "B01001", _r(15, 19) + _r(39, 43)),
    Est("age_65_plus", "B01001", _r(20, 25) + _r(44, 49)),
    Est("hispanic", "B03002", (12,), weight="pop"),
    Est("white_nh", "B03002", (3,), weight="pop"),
    Est("black_nh", "B03002", (4,), weight="pop"),
    Est("asian_nh", "B03002", (6,), weight="pop"),
    Est("aian_nh", "B03002", (5,), weight="pop"),
    Est("nhpi_nh", "B03002", (7,), weight="pop"),
    Est("other_nh", "B03002", (8,), weight="pop"),
    Est("two_or_more_nh", "B03002", (9,), weight="pop"),
    Est("citizen_voting_age", "B29001", (1,)),
    Est("citizen_18_29", "B29001", (2,)),
    Est("citizen_30_44", "B29001", (3,)),
    Est("citizen_45_64", "B29001", (4,)),
    Est("citizen_65_plus", "B29001", (5,)),
    # Place of birth and citizenship of everyone (B05002) stops at the tract.
    Est("foreign_born", "B05002", (13,), weight="pop", unit="tract"),
    Est("naturalized", "B05002", (14,), weight="pop", unit="tract"),
    Est("noncitizen", "B05002", (21,), weight="pop", unit="tract"),
    # B06009, B17001 and B06007 (the tables behind the published profile) stop at the tract; these block-group
    # tables have the same universes and add up to the same lines.
    Est("age_25_plus", "B15003", (1,)),
    Est("edu_hs_or_less", "B15003", _r(2, 18)),
    Est("edu_some_college", "B15003", (19, 20, 21)),
    Est("edu_bachelors_plus", "B15003", (22, 23, 24, 25)),
    Est("edu_graduate", "B15003", (23, 24, 25)),
    Est("citizen_edu_hs_or_less", "B29002", (2, 3, 4)),
    Est("citizen_edu_some_college", "B29002", (5, 6)),
    Est("citizen_edu_bachelors_plus", "B29002", (7, 8)),
    Est("poverty_universe", "C17002", (1,), weight="pop"),
    Est("below_poverty", "C17002", (2, 3), weight="pop"),
    Est("households", "B25003", (1,), weight="households"),
    Est("owner_occupied", "B25003", (2,), weight="households"),
    Est("renter_occupied", "B25003", (3,), weight="households"),
    Est("age_5_plus", "B16004", (1,), weight="pop"),
    Est("other_language_at_home", "B16004", (1,), (3, 25, 47), weight="pop"),
    Est("spanish_at_home", "B16004", (4, 26, 48), weight="pop"),
    # Everyone 5 and over, less those who speak only English, less those who speak another language and English
    # "very well" (the line after each language group).
    Est("english_less_than_very_well", "B16004", (1,), (3, 25, 47) + tuple(n + 1 for n in _B16004_LANG), weight="pop"),
    Est("civilian_adults", "B21001", (1,)),
    Est("veterans", "B21001", (2,)),
]
_AGE_EDGES = (0, 5, 10, 15, 18, 20, 21, 22, 25, 30, 35, 40, 45, 50, 55, 60, 62, 65, 67, 70, 75, 80, 85, math.inf)
MEDIANS: list[Median] = [
    Median("median_age", "B01001", tuple((m, m + 24) for m in range(3, 26)), _AGE_EDGES, "pop", digits=1),
    Median("median_household_income", "B19001", tuple((n,) for n in range(2, 18)),
           (0, 10e3, 15e3, 20e3, 25e3, 30e3, 35e3, 40e3, 45e3, 50e3, 60e3, 75e3, 100e3, 125e3, 150e3, 200e3, math.inf),
           "households"),
    Median("median_home_value", "B25075", tuple((n,) for n in range(2, 28)),
           (0, 10e3, 15e3, 20e3, 25e3, 30e3, 35e3, 40e3, 50e3, 60e3, 70e3, 80e3, 90e3, 100e3, 125e3, 150e3, 175e3,
            200e3, 250e3, 300e3, 400e3, 500e3, 750e3, 1e6, 1.5e6, 2e6, math.inf), "households"),
]
EST_KEYS = [e.key for e in ESTS]
# A block's share of its block group is measured by the first of these that is not zero for the whole block group;
# a block group with none of them at all is shared equally among its blocks.
WEIGHTS = {"vap": (VAP, POP, OCC, HU), "pop": (POP, OCC, HU), "households": (OCC, HU, POP)}
WEIGHT_LABEL = {"vap": "2020 voting-age population", "pop": "2020 total population",
                "households": "2020 occupied housing units"}
EXTRA_TABLES = ("B15003", "C17002", "B16004", "B19001", "B25075")      # beyond the ones `demographics` downloads
CVAP_NAMES = list(CVAP_LINES.values())

# ---------- reading the 2020 Census redistricting file ----------


@dataclass
class Blocks:
    """One state's 2020 blocks. `assign[level]` is (block index, district index) pairs and `ids[level]` the atlas
    ids the district index points into; a block can sit in two districts of a level only where two governments
    overlap (a village's wards inside a town's)."""
    fips: str
    geoid: np.ndarray                # 15-digit block GEOIDs
    counts: np.ndarray               # [blocks, COUNT_COLS] int32
    lat: np.ndarray
    lon: np.ndarray
    assign: dict[str, tuple[np.ndarray, np.ndarray]]
    ids: dict[str, list[str]]
    check: dict


def read_pl(path: Path) -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray, dict[str, int], dict[str, int]]:
    """A state's PL 94-171 zip -> (block GEOIDs, counts [blocks, COUNT_COLS], lat, lon, {county: published
    population}, {county: published housing units}). The published county rows (summary level 050) are returned so
    the block sums can be checked against them."""
    with zipfile.ZipFile(path) as z:
        names = {n[2:].lower(): n for n in z.namelist()}
        rec: dict[str, int] = {}
        geoid: list[str] = []
        lat: list[float] = []
        lon: list[float] = []
        header: list[tuple[int, int]] = []
        county_pop: dict[str, int] = {}
        county_hu: dict[str, int] = {}
        with z.open(names["geo2020.pl"]) as f:
            for line in io.TextIOWrapper(f, "latin-1"):
                p = line.split("|")
                if p[G_SUMLEV] == "750":
                    rec[p[G_LOGRECNO]] = len(geoid)
                    geoid.append(p[G_GEOCODE])
                    lat.append(float(p[G_LAT]))
                    lon.append(float(p[G_LON]))
                    header.append((int(p[G_POP100]), int(p[G_HU100])))
                elif p[G_SUMLEV] == "050" and p[G_GEOCOMP] == "00":
                    county_pop[p[G_GEOCODE]] = int(p[G_POP100])
                    county_hu[p[G_GEOCODE]] = int(p[G_HU100])
        counts = np.zeros((len(geoid), len(COUNT_COLS)), dtype=np.int32)
        lines = list(GROUPS.values())
        for member, start, first in (("000012020.pl", P2_START, POP), ("000022020.pl", P4_START, VAP)):
            with z.open(names[member]) as f:
                for line in io.TextIOWrapper(f, "latin-1"):
                    p = line.split("|")
                    i = rec.get(p[S_LOGRECNO])
                    if i is None:
                        continue
                    counts[i, first] = int(p[start])
                    base = 2 if first == POP else 2 + len(GROUPS)
                    for k, ln in enumerate(lines):
                        counts[i, base + k] = int(p[start + ln - 1])
                    if first == VAP:
                        counts[i, HU] = int(p[H1_START])
                        counts[i, OCC] = int(p[H1_START + 1])
    head = np.array(header, dtype=np.int64).reshape(-1, 2)
    if not (np.array_equal(head[:, 0], counts[:, POP]) and np.array_equal(head[:, 1], counts[:, HU])):
        raise RuntimeError(f"{path.name}: table totals disagree with the geographic header")
    return geoid, counts, np.array(lat), np.array(lon), county_pop, county_hu


def pl_path(fips: str) -> Path:
    usps, name = STATES[fips]
    return _download(PL_URL.format(name=name.replace(" ", "_"), usps=usps.lower()),
                     PL_DIR / f"{usps.lower()}2020.pl.zip")


# ---------- assigning blocks ----------


def index_pairs(values: list[str | None], known: set[str] | None = None) -> tuple[np.ndarray, np.ndarray, list[str], int]:
    """A per-block list of ids (None = unassigned) -> (block index, district index, ids, blocks dropped because
    their id is not in `known`)."""
    ids = sorted({v for v in values if v is not None and (known is None or v in known)})
    pos = {v: i for i, v in enumerate(ids)}
    b, d, dropped = [], [], 0
    for i, v in enumerate(values):
        if v is None:
            continue
        j = pos.get(v)
        if j is None:
            dropped += 1
        else:
            b.append(i)
            d.append(j)
    return np.array(b, dtype=np.int64), np.array(d, dtype=np.int64), ids, dropped


def assign_local(lat: np.ndarray, lon: np.ndarray, governments: dict[str, dict[str, object]]
                 ) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """Blocks -> council or county board districts by internal point. `governments` is {parent id: {district id:
    shape}}; each government is handled on its own (blocks inside its bounding box, no snapping), exactly as the
    local district loader counts a district's population."""
    from . import geom

    ids: list[str] = []
    bs, ds = [], []
    for parent in sorted(governments):
        shapes = {k: g for k, g in governments[parent].items() if g is not None and not g.is_empty}
        if not shapes:
            continue
        keys = sorted(shapes)
        layer = geom.Layer([{} for _ in keys], np.array([shapes[k] for k in keys], dtype=object))
        import shapely
        minx, miny, maxx, maxy = shapely.total_bounds(layer.geoms)
        near = np.flatnonzero((lon >= minx) & (lon <= maxx) & (lat >= miny) & (lat <= maxy))
        if not len(near):
            ids += keys
            continue
        hit = geom.assign_points(layer, lat[near], lon[near], max_snap_deg=0)
        ok = hit >= 0
        bs.append(near[ok])
        ds.append(hit[ok] + len(ids))
        ids += keys
    if not bs:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64), ids
    return np.concatenate(bs).astype(np.int64), np.concatenate(ds).astype(np.int64), ids


def _governments(atlas: sqlite3.Connection, usps: str, level: str) -> dict[str, dict[str, object]]:
    from election_atlas import boundaries

    rows = atlas.execute("SELECT id, parent_id FROM geographies WHERE country = 'US' AND level = ? AND region = ?",
                         (level, usps)).fetchall()
    shapes = boundaries.load(atlas, [r[0] for r in rows])
    out: dict[str, dict[str, object]] = defaultdict(dict)
    for gid, parent in rows:
        if gid in shapes:
            out[parent or gid][gid] = shapes[gid]
    return out


def _baf(fips: str, usps: str, suffix: str) -> list[dict[str, str]]:
    """One member of a state's 2020 block assignment file (cached by the crosswalk)."""
    from .crosswalk import BAF

    raw = fetch(BAF.format(fips=fips, usps=usps), cache_name=f"baf20_{fips}.zip", max_age_days=3650)
    if not raw:
        return []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        member = next((n for n in z.namelist() if n.endswith(suffix)), None)
        return list(csv.DictReader(io.TextIOWrapper(z.open(member), "utf-8"), delimiter="|")) if member else []


def _precincts_by_shape(atlas: sqlite3.Connection, usps: str, values: list[str | None], known: set[str],
                        lat: np.ndarray, lon: np.ndarray) -> tuple[list[str | None], int]:
    """The precinct loaders leave a block-to-precinct file in the cache, and normally every id in it is in the
    atlas. Where more than 1% of a state's blocks name a precinct the atlas does not hold (the file is missing or
    older than the atlas), those blocks are placed by their internal point in the atlas's own precinct shapes,
    snapping to the nearest within about 1 km as the precinct loader does. Returns (values, blocks placed so)."""
    stale = [i for i, v in enumerate(values) if v is not None and v not in known]
    if len(stale) <= 0.01 * len(values) or not any(k.startswith("us:precinct:") for k in known):
        return values, 0
    from election_atlas import boundaries
    from . import geom

    ids = sorted(k for k in known if k.startswith("us:precinct:"))
    shapes = boundaries.load(atlas, ids)
    keys = [k for k in ids if k in shapes]
    if not keys:
        return values, 0
    layer = geom.Layer([{} for _ in keys], np.array([shapes[k] for k in keys], dtype=object))
    idx = np.array(stale)
    hit = geom.assign_points(layer, lat[idx], lon[idx])
    values = list(values)
    placed = 0
    for i, t in zip(stale, hit.tolist()):
        if t >= 0:
            values[i] = keys[t]
            placed += 1
    return values, placed


def _vtd_2020(fips: str, usps: str) -> dict[str, str]:
    """block -> 'us:vtd_2020:<state><county><code>' from the 2020 block assignment file."""
    out: dict[str, str] = {}
    for r in _baf(fips, usps, "_VTD.txt"):
        code = (r.get("DISTRICT") or "").strip()
        if code and code.strip("Z"):
            out[r["BLOCKID"]] = f"us:vtd_2020:{fips}{r['COUNTYFP']}{code}"
    return out


def _places_2020(fips: str, usps: str) -> dict[str, str]:
    """block -> 'us:place:<state><place>' on 2020 lines, from the 2020 block assignment file."""
    return {r["BLOCKID"]: f"us:place:{fips}{r['PLACEFP']}" for r in _baf(fips, usps, "_INCPLACE_CDP.txt")
            if (r.get("PLACEFP") or "").strip().strip("9")}


def _signature(fips: str, atlas: sqlite3.Connection) -> str:
    """Changes when anything a state's block assignment is built from changes."""
    from .crosswalk import SPLIT_DIR
    from .precincts_current import ASSIGN_DIR
    from .redistricting import PLANS

    usps = STATES[fips][0]
    h = hashlib.sha256(json.dumps([COUNT_COLS, ASSIGNED, 5]).encode())
    for r in atlas.execute(
            "SELECT g.level, COUNT(*), MAX(g.updated_at), MAX(b.updated_at) FROM geographies g LEFT JOIN boundaries b "
            "ON b.id = g.id AND g.level IN ('council_district', 'county_district') WHERE g.country = 'US' AND "
            "g.region = ? AND g.level IN ('precinct', 'vtd_2020', 'council_district', 'county_district') "
            "GROUP BY 1 ORDER BY 1", (usps,)):
        h.update(repr(tuple(r)).encode())
    files = [SPLIT_DIR / f"{fips}_{lv}.txt" for lv in DISTRICT_LEVELS] + [ASSIGN_DIR / f"{fips}.csv", pl_path(fips)]
    for p in files:
        h.update(f"{p.name}:{p.stat().st_size if p.exists() else None}".encode())
    h.update(repr(sorted((p.source_id, p.adopted) for p in PLANS if p.usps == usps)).encode())
    return h.hexdigest()


def build_blocks(fips: str, atlas: sqlite3.Connection) -> Blocks:
    """Read one state's blocks and assign every one of them. No cache."""
    from .crosswalk import _split_district_files, _state_assignments
    from .redistricting import PLANS, load as load_plan

    usps = STATES[fips][0]
    geoid, counts, lat, lon, county_pop, county_hu = read_pl(pl_path(fips))
    _split_district_files()
    raw = _state_assignments(fips, usps)
    for plan in (p for p in PLANS if p.usps == usps):      # a plan newer than the Census files replaces them
        blocks, _ = load_plan(plan)
        for b in geoid:
            code = blocks.get(b)
            if code is None:
                raw[b].pop(plan.level, None)
            else:
                raw[b][plan.level] = f"us:{plan.level}:{fips}{code}"
    known = {r[0] for r in atlas.execute(
        f"SELECT id FROM geographies WHERE country = 'US' AND region = ? AND level IN ({','.join('?' * len(TARGETS))})",
        (usps, *TARGETS))}
    assign: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    ids: dict[str, list[str]] = {}
    dropped: dict[str, int] = {}
    for level in DISTRICT_LEVELS + ("precinct",):
        values = [raw.get(g, {}).get(level) for g in geoid]
        if level == "precinct":
            values, by_shape = _precincts_by_shape(atlas, usps, values, known, lat, lon)
        b, d, ids[level], dropped[level] = index_pairs(values, known)
        assign[level] = (b, d)
    vtd = _vtd_2020(fips, usps) if any(k.startswith("us:vtd_2020:") for k in known) else {}
    b, d, ids["vtd_2020"], dropped["vtd_2020"] = index_pairs([vtd.get(g) for g in geoid], known)
    assign["vtd_2020"] = (b, d)
    places = _places_2020(fips, usps)
    b, d, ids["place"], _ = index_pairs([places.get(g) for g in geoid])
    assign["place"] = (b, d)
    del raw, vtd, places
    for level in LOCAL:
        b, d, ids[level] = assign_local(lat, lon, _governments(atlas, usps, level))
        assign[level] = (b, d)
    # The published county counts against the blocks' own sums (2020 counties: Connecticut's are its old eight).
    county = np.array([g[:5] for g in geoid])
    pop = counts[:, POP].astype(np.int64)
    sums = _by_key(county, pop)
    check = {"blocks": len(geoid), "populated_blocks": int((pop > 0).sum()), "population": int(pop.sum()),
             "voting_age": int(counts[:, VAP].sum()), "counties": len(county_pop),
             "counties_matching": sum(1 for c, p in county_pop.items() if sums.get(c, 0) == p),
             "county_population_published": sum(county_pop.values()),
             "dropped": {k: v for k, v in dropped.items() if v}, "precinct_by_shape": by_shape}
    for level in TARGETS:
        bi = assign[level][0]
        one = np.unique(bi)
        check[f"assigned_{level}"] = int(len(one))
        check[f"assigned_pop_{level}"] = int(pop[one].sum())
    return Blocks(fips, np.array(geoid), counts, lat, lon, assign, ids, check)


def _by_key(keys: np.ndarray, values: np.ndarray) -> dict[str, int]:
    uniq, inv = np.unique(keys, return_inverse=True)
    return dict(zip(uniq.tolist(), np.bincount(inv, weights=values, minlength=len(uniq)).astype(np.int64).tolist()))


def state_blocks(fips: str, atlas: sqlite3.Connection) -> tuple[Blocks, bool]:
    """A state's blocks and their assignment, from the saved file when its inputs are unchanged. Returns (blocks,
    whether it was rebuilt)."""
    WORK.mkdir(parents=True, exist_ok=True)
    path = WORK / f"blocks_{fips}.npz"
    sig = _signature(fips, atlas)
    if path.exists():
        try:
            with np.load(path, allow_pickle=False) as z:
                if str(z["signature"]) == sig:
                    return Blocks(fips, z["geoid"], z["counts"], z["lat"], z["lon"],
                                  {lv: (z[f"b_{lv}"], z[f"d_{lv}"]) for lv in ASSIGNED},
                                  {lv: z[f"ids_{lv}"].tolist() for lv in ASSIGNED}, json.loads(str(z["check"]))), False
        except (OSError, KeyError, ValueError):
            pass
    bl = build_blocks(fips, atlas)
    arrays = {"signature": np.array(sig), "geoid": bl.geoid, "counts": bl.counts, "lat": bl.lat, "lon": bl.lon,
              "check": np.array(json.dumps(bl.check))}
    for lv in ASSIGNED:
        arrays[f"b_{lv}"], arrays[f"d_{lv}"] = bl.assign[lv]
        arrays[f"ids_{lv}"] = np.array(bl.ids[lv], dtype=str) if bl.ids[lv] else np.zeros(0, dtype="U1")
    tmp = path.with_name(path.name + ".part.npz")
    np.savez_compressed(tmp, **arrays)
    tmp.replace(path)
    return bl, True


# ---------- reading the small-area ACS and CVAP files ----------


def _cell(v: str, margin: bool = False) -> float:
    if v == "" or v in NOT_AVAILABLE or v == OPEN_ENDED:
        return math.nan
    if v == CONTROLLED:
        return 0.0 if margin else math.nan
    return float(v)


def read_units(path: Path, table: str, lines: list[int], sumlevel: str) -> tuple[list[str], np.ndarray, np.ndarray]:
    """One table-based summary file -> (unit GEOIDs, estimates [units, lines], margins [units, lines]) for every
    block group ('150') or tract ('140')."""
    ids: list[str] = []
    est: list[list[float]] = []
    moe: list[list[float]] = []
    with open(path, encoding="latin-1") as f:
        header = next(f).rstrip("\r\n").split("|")
        col = {name: i for i, name in enumerate(header)}
        ie = [col.get(f"{table}_E{n:03d}") for n in lines]
        im = [col.get(f"{table}_M{n:03d}") for n in lines]
        if any(i is None for i in ie + im):
            raise RuntimeError(f"{path.name}: missing a line of {table}")
        prefix = sumlevel + "0000US"
        for line in f:
            if not line.startswith(prefix):
                continue
            r = line.rstrip("\r\n").split("|")
            ids.append(r[0][9:])
            est.append([_cell(r[i]) for i in ie])
            moe.append([_cell(r[i], True) for i in im])
    return ids, np.array(est, dtype=np.float64).reshape(len(ids), len(lines)), \
        np.array(moe, dtype=np.float64).reshape(len(ids), len(lines))


def combine_columns(est: np.ndarray, moe: np.ndarray, signs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Row by row, add up cells (signs +1 or -1) and their margins: root of the summed squares, with the cells
    whose estimate is zero counted once, by their largest margin (the Bureau's rule, as in demographics.combine)."""
    total = (est * signs).sum(axis=1)
    sq = moe ** 2
    zero = est == 0
    var = np.where(zero, 0.0, sq).sum(axis=1) + np.where(zero, sq, 0.0).max(axis=1, initial=0.0)
    return total, np.sqrt(var)


@dataclass
class Units:
    """Small-area ACS figures: one row per block group (and per tract for the tract-only measures)."""
    ids: dict[str, list[str]]                 # unit kind -> GEOIDs
    est: dict[str, np.ndarray]                # unit kind -> [units, its measures]
    moe: dict[str, np.ndarray]
    keys: dict[str, list[str]]                # unit kind -> measure keys, in column order
    brackets: dict[str, np.ndarray]           # median key -> [block groups, brackets]
    cvap: np.ndarray                          # [block groups, CVAP_NAMES]
    cvap_moe: np.ndarray
    towns: dict[str, str]                     # Connecticut county subdivision code -> its planning region


def read_all_units(acs_dir: Path, cvap_zip: Path | None, year: int = ACS_YEAR) -> Units:
    def path(table: str) -> Path:
        return acs_dir / f"acsdt5y{year}-{table.lower()}.dat"

    ids: dict[str, list[str]] = {}
    est: dict[str, list[np.ndarray]] = defaultdict(list)
    moe: dict[str, list[np.ndarray]] = defaultdict(list)
    keys: dict[str, list[str]] = defaultdict(list)
    brackets: dict[str, np.ndarray] = {}
    for table in sorted({e.table for e in ESTS} | {m.table for m in MEDIANS}):
        for kind, level in (("block_group", "150"), ("tract", "140")):
            wanted = [e for e in ESTS if e.table == table and e.unit == kind]
            meds = [m for m in MEDIANS if m.table == table] if kind == "block_group" else []
            if not wanted and not meds:
                continue
            lines = sorted({n for e in wanted for n in e.plus + e.minus} | {n for m in meds for b in m.brackets for n in b})
            uid, e_, m_ = read_units(path(table), table, lines, level)
            if kind not in ids:
                ids[kind] = uid
            elif ids[kind] != uid:
                raise RuntimeError(f"{table}: its {kind} rows differ from the other tables'")
            at = {n: i for i, n in enumerate(lines)}
            for e in wanted:
                cols = [at[n] for n in e.plus + e.minus]
                signs = np.array([1.0] * len(e.plus) + [-1.0] * len(e.minus))
                a, b = combine_columns(e_[:, cols], m_[:, cols], signs)
                est[kind].append(a)
                moe[kind].append(b)
                keys[kind].append(e.key)
            for m in meds:
                brackets[m.key] = np.stack([e_[:, [at[n] for n in b]].sum(axis=1) for b in m.brackets], axis=1)
    n = len(ids["block_group"])
    cvap, cvap_moe = np.full((n, len(CVAP_NAMES)), np.nan), np.full((n, len(CVAP_NAMES)), np.nan)
    if cvap_zip:
        at = {g: i for i, g in enumerate(ids["block_group"])}
        with zipfile.ZipFile(cvap_zip) as z:
            member = next(nm for nm in z.namelist() if nm.rsplit("/", 1)[-1] == "BlockGr.csv")
            rd = csv.reader(io.TextIOWrapper(z.open(member), "latin-1"))
            head = next(rd)
            ig, il, ie, im = (head.index(c) for c in ("geoid", "lnnumber", "cvap_est", "cvap_moe"))
            for r in rd:
                i = at.get(r[ig][9:])
                ln = int(r[il]) - 1
                if i is not None and ln < len(CVAP_NAMES):
                    cvap[i, ln] = _cell(r[ie])
                    cvap_moe[i, ln] = _cell(r[im], True)
    return Units(ids, {k: np.stack(v, axis=1) for k, v in est.items()}, {k: np.stack(v, axis=1) for k, v in moe.items()},
                 dict(keys), brackets, cvap, cvap_moe, _ct_towns(path("B01001")))


def _ct_towns(b01001: Path) -> dict[str, str]:
    """Connecticut town (county subdivision) code -> planning region, read from the ACS file's own town rows. The
    ACS names Connecticut's block groups by planning region; 2020 blocks carry the old county."""
    out: dict[str, str] = {}
    with open(b01001, encoding="latin-1") as f:
        for line in f:
            if line.startswith("0600000US09"):
                code = line[9:19]
                out[code[5:]] = code[2:5]
    return out


def cached_units(acs_dir: Path, cvap_zip: Path | None) -> Units:
    """read_all_units, saved: reading the files takes a few minutes and they never change after release."""
    WORK.mkdir(parents=True, exist_ok=True)
    files = sorted(acs_dir.glob(f"acsdt5y{ACS_YEAR}-*.dat")) + ([cvap_zip] if cvap_zip else [])
    sig = hashlib.sha256(repr((ESTS, MEDIANS, [(p.name, p.stat().st_size) for p in files], 2)).encode()).hexdigest()
    path = WORK / f"units_{ACS_YEAR}.npz"
    if path.exists():
        try:
            with np.load(path, allow_pickle=False) as z:
                if str(z["signature"]) == sig:
                    kinds = json.loads(str(z["keys"]))
                    return Units({k: z[f"ids_{k}"].tolist() for k in kinds}, {k: z[f"est_{k}"] for k in kinds},
                                 {k: z[f"moe_{k}"] for k in kinds}, kinds,
                                 {m.key: z[f"brackets_{m.key}"] for m in MEDIANS}, z["cvap"], z["cvap_moe"],
                                 json.loads(str(z["towns"])))
        except (OSError, KeyError, ValueError):
            pass
    u = read_all_units(acs_dir, cvap_zip)
    arrays = {"signature": np.array(sig), "keys": np.array(json.dumps(u.keys)), "cvap": u.cvap, "cvap_moe": u.cvap_moe,
              "towns": np.array(json.dumps(u.towns))}
    for k in u.keys:
        arrays[f"ids_{k}"], arrays[f"est_{k}"], arrays[f"moe_{k}"] = np.array(u.ids[k]), u.est[k], u.moe[k]
    for k, v in u.brackets.items():
        arrays[f"brackets_{k}"] = v
    tmp = path.with_name(path.name + ".part.npz")
    np.savez_compressed(tmp, **arrays)
    tmp.replace(path)
    return u


# ---------- the arithmetic ----------


def block_weights(unit: np.ndarray, counts: np.ndarray, order: tuple[int, ...]) -> np.ndarray:
    """Each block's share of its unit (block group or tract; `unit` is an index, -1 = none). The share is by the
    first column in `order` whose unit total is above zero; a unit with nothing in any of them is shared equally.
    The shares of every unit's blocks add up to 1."""
    w = np.zeros(len(unit), dtype=np.float64)
    ok = unit >= 0
    if not ok.any():
        return w
    n = int(unit.max()) + 1
    todo = np.zeros(n, dtype=bool)
    todo[np.unique(unit[ok])] = True
    for col in order:
        c = np.where(ok, counts[:, col], 0).astype(np.float64)
        total = np.bincount(unit[ok], weights=c[ok], minlength=n)
        use = todo & (total > 0)
        pick = ok & use[np.where(ok, unit, 0)]
        w[pick] = c[pick] / total[unit[pick]]
        todo &= ~use
    if todo.any():
        size = np.bincount(unit[ok], minlength=n)
        pick = ok & todo[np.where(ok, unit, 0)]
        w[pick] = 1.0 / size[unit[pick]]
    return w


def allocate_to_blocks(unit: np.ndarray, weight: np.ndarray, values: np.ndarray) -> np.ndarray:
    """A unit's figure shared among its blocks (0 for a block in no unit): the blocks of a unit add back to it."""
    return np.where(unit >= 0, weight * values[np.where(unit >= 0, unit, 0)], 0.0)


def pair_weights(unit: np.ndarray, weight: np.ndarray, b: np.ndarray, d: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The share of each unit that falls in each district: (unit index, district index, share), one row per pair
    that shares anything, from the block weights and the (block, district) assignment."""
    u = unit[b]
    ok = u >= 0
    u, dd, w = u[ok], d[ok], weight[b][ok]
    if not len(u):
        return u, dd, w
    n = int(u.max()) + 1
    key, inv = np.unique(dd * n + u, return_inverse=True)
    share = np.bincount(inv, weights=w, minlength=len(key))
    return key % n, key // n, share


def sum_pairs(pu: np.ndarray, pd: np.ndarray, share: np.ndarray, n: int, est: np.ndarray, moe: np.ndarray | None
              ) -> tuple[np.ndarray, np.ndarray | None]:
    """District figures from unit figures: estimate = sum of share x unit estimate. The margin is the root of the
    summed squares of share x unit margin, with the units whose estimate is zero counted once by the largest of
    theirs. NaN where a contributing unit has no figure."""
    m = est.shape[1]
    out = np.zeros((n, m))
    out_moe = np.zeros((n, m)) if moe is not None else None
    live = share > 0
    pu, pd, share = pu[live], pd[live], share[live]
    for j in range(m):
        e = est[pu, j]
        out[:, j] = np.bincount(pd, weights=share * e, minlength=n)
        if moe is not None:
            sq = (share * moe[pu, j]) ** 2
            zero = e == 0
            var = np.bincount(pd, weights=np.where(zero, 0.0, sq), minlength=n)
            top = np.zeros(n)
            np.maximum.at(top, pd[zero], sq[zero])
            out_moe[:, j] = np.sqrt(var + top)
    return out, out_moe


def interpolated_median(counts: np.ndarray, edges: tuple[float, ...]) -> tuple[float | None, str | None]:
    """The median of a bracketed distribution, by straight-line interpolation inside the bracket that holds the
    middle case. Returns (value, flag): flag 'open_ended' and the top bracket's lower bound when the middle falls
    in the open-ended top bracket; (None, None) for an empty distribution."""
    total = float(np.nansum(counts))
    if not total > 0:
        return None, None
    half, run = total / 2, 0.0
    for k, c in enumerate(counts):
        c = 0.0 if c != c else float(c)
        if c > 0 and run + c >= half:
            lo, hi = edges[k], edges[k + 1]
            if math.isinf(hi):
                return lo, "open_ended"
            return lo + (half - run) / c * (hi - lo), None
        run += c
    return None, None


# ---------- one state ----------


def unit_index(geoid: np.ndarray, ids: list[str], width: int, towns: dict[str, str] | None = None,
               block_town: dict[str, str] | None = None) -> np.ndarray:
    """Each block's row in a list of block-group (width 12) or tract (width 11) GEOIDs; -1 when the ACS has no such
    unit. Connecticut blocks carry their 2020 county: there the county part is replaced by the planning region of
    the block's town."""
    at = {g: i for i, g in enumerate(ids)}
    out = np.full(len(geoid), -1, dtype=np.int64)
    for i, g in enumerate(geoid.tolist()):
        key = g[:width]
        if towns and g[:2] == "09":
            region = towns.get((block_town or {}).get(g, ""))
            if region:
                key = "09" + region + g[5:width]
        out[i] = at.get(key, -1)
    return out


def _block_towns(fips: str, usps: str) -> dict[str, str]:
    """block -> 2020 county subdivision code (Connecticut only needs it)."""
    return {r["BLOCKID"]: r["COUSUBFP"] for r in _baf(fips, usps, "_MCD.txt")}


def count_rows(bl: Blocks, level: str) -> tuple[list[str], np.ndarray, np.ndarray]:
    """(district ids, counts [districts, COUNT_COLS], blocks per district) for one level."""
    b, d = bl.assign[level]
    n = len(bl.ids[level])
    out = np.zeros((n, len(COUNT_COLS)), dtype=np.int64)
    for j in range(len(COUNT_COLS)):
        out[:, j] = np.bincount(d, weights=bl.counts[b, j], minlength=n).astype(np.int64)
    return bl.ids[level], out, np.bincount(d, minlength=n)


@dataclass
class Estimates:
    ids: list[str]
    est: np.ndarray                  # [districts, EST_KEYS]
    moe: np.ndarray
    medians: dict[str, list[tuple[float | None, str | None]]]
    cvap: np.ndarray                 # [districts, CVAP_NAMES]
    cvap_moe: np.ndarray
    split_share: np.ndarray          # share of the district's 2020 adults living in block groups it only has part of
    units: np.ndarray                # block groups it draws on
    uncovered: np.ndarray            # share of the district's 2020 residents in blocks the ACS has no block group for


def estimate(bl: Blocks, level: str, units: Units, bg: np.ndarray, tract: np.ndarray) -> Estimates:
    """ACS and CVAP figures for one level's districts, allocated through the blocks."""
    b, d = bl.assign[level]
    n = len(bl.ids[level])
    est = np.full((n, len(EST_KEYS)), np.nan)
    moe = np.full((n, len(EST_KEYS)), np.nan)
    pairs: dict[tuple[str, str], tuple] = {}
    for kind, index in (("block_group", bg), ("tract", tract)):
        for wname, order in WEIGHTS.items():
            cols = [i for i, k in enumerate(units.keys.get(kind, [])) if _EST[k].weight == wname]
            need = cols or (kind == "block_group" and (wname == "vap" or any(m.weight == wname for m in MEDIANS)))
            if not need:
                continue
            pairs[(kind, wname)] = pw = pair_weights(index, block_weights(index, bl.counts, order), b, d)
            if cols:
                e, m = sum_pairs(*pw, n, units.est[kind][:, cols], units.moe[kind][:, cols])
                for k, c in enumerate(cols):
                    j = EST_KEYS.index(units.keys[kind][c])
                    est[:, j], moe[:, j] = e[:, k], m[:, k]
    medians = {}
    for m in MEDIANS:
        dist, _ = sum_pairs(*pairs[("block_group", m.weight)], n, units.brackets[m.key], None)
        medians[m.key] = [interpolated_median(row, m.edges) for row in dist]
    pu, pd, share = pairs[("block_group", "vap")]
    cvap, cvap_moe = sum_pairs(pu, pd, share, n, units.cvap, units.cvap_moe)
    # How much of each district rests on a split block group: its adults (2020) in block groups it has only part of.
    vap_unit = np.bincount(bg[bg >= 0], weights=bl.counts[bg >= 0, VAP], minlength=len(units.ids["block_group"]))
    part = share * vap_unit[pu]
    whole = np.bincount(pd, weights=part, minlength=n)
    split = np.bincount(pd, weights=np.where(share < 0.9995, part, 0.0), minlength=n)
    pop = bl.counts[b, POP].astype(np.float64)
    everyone = np.bincount(d, weights=pop, minlength=n)
    lost = np.bincount(d, weights=np.where(bg[b] < 0, pop, 0.0), minlength=n)
    return Estimates(bl.ids[level], est, moe, medians, cvap, cvap_moe,
                     np.divide(split, whole, out=np.zeros(n), where=whole > 0), np.bincount(pd, minlength=n),
                     np.divide(lost, everyone, out=np.zeros(n), where=everyone > 0))


_EST = {e.key: e for e in ESTS}

# ---------- the tables ----------

SCHEMA = """
-- 2020 Census counts (April 1 2020) of the blocks whose internal point is inside each district as the atlas draws
-- it now. Counts, not estimates. <group> is all ages, <group>_18plus is 18 and over; every race group is "alone,
-- not Hispanic" except `hispanic` (any race) and `two_or_more_nh`.
CREATE TABLE block_counts (geo_id TEXT PRIMARY KEY, level TEXT, blocks INTEGER, {counts}) WITHOUT ROWID;
-- ACS figures estimated from block groups for the levels the Bureau does not publish on current lines. Same
-- columns as acs_profile; NULL where nothing could be estimated. Never holds a precinct.
CREATE TABLE est_profile (geo_id TEXT PRIMARY KEY, {profile}) WITHOUT ROWID;
CREATE TABLE est_cvap (geo_id TEXT PRIMARY KEY, {cvap}) WITHOUT ROWID;
-- 'interpolated' (a median worked out from the allocated distribution: no margin) or 'open_ended' (the middle
-- falls in the top bracket: the value is that bracket's lower bound).
CREATE TABLE est_flags (geo_id TEXT, measure TEXT, flag TEXT, PRIMARY KEY (geo_id, measure)) WITHOUT ROWID;
-- How much each estimate leans on the allocation: the block groups it draws on and the share of the district's
-- 2020 adults who live in block groups the district has only part of.
-- One row per district an estimate was worked out for. withheld = 1: the estimate was not stored, because districts
-- of its class (size and splitting) failed the check (est_validation; meta max_p95_points). withheld = 2: not
-- stored because too many of its residents live in block groups the ACS release has no figures for.
CREATE TABLE est_quality (geo_id TEXT PRIMARY KEY, level TEXT, block_groups INTEGER, split_share REAL,
    uncovered_share REAL, population_estimate INTEGER, accuracy_class TEXT, withheld INTEGER) WITHOUT ROWID;
-- How each measure is estimated.
CREATE TABLE est_measures (key TEXT PRIMARY KEY, source_unit TEXT, cells TEXT, weight TEXT, margin TEXT) WITHOUT ROWID;
-- The method checked where the Bureau's own figure is in acs_profile / cvap: districts that were NOT redrawn, and
-- cities and towns (places, on their 2020 lines), which supply thousands of areas as small as a council district.
-- `scope` is a level, or a class of size and of how much of the area lies in split block groups
-- (profiles.accuracy_class); `kind` is 'share' (difference in percentage points of the measure's share), 'total'
-- or 'median' (difference in percent of the published figure). Measure '*shares' pools every share measure.
-- moe_ratio is the median of our carried margin over the published one.
CREATE TABLE est_validation (scope TEXT, measure TEXT, kind TEXT, n INTEGER, median_abs REAL, p95_abs REAL,
    moe_ratio REAL, PRIMARY KEY (scope, measure)) WITHOUT ROWID;
-- Per state: block sums against the published 2020 county counts, and how many blocks found a district.
CREATE TABLE block_checks (region TEXT PRIMARY KEY, blocks INTEGER, populated_blocks INTEGER, population INTEGER,
    voting_age INTEGER, counties INTEGER, counties_matching INTEGER, county_population_published INTEGER,
    detail TEXT) WITHOUT ROWID;
"""
TABLES = ("block_counts", "est_profile", "est_cvap", "est_flags", "est_quality", "est_measures", "est_validation",
          "block_checks")
PROFILE_KEYS = [k for m in MEASURES for k in (m.key, m.key + "_moe")]


def _create(conn: sqlite3.Connection) -> None:
    for t in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {t}")
    conn.executescript(SCHEMA.format(
        counts=", ".join(f"{c} INTEGER" for c in COUNT_COLS),
        profile=", ".join(f"{m.key} {t}, {m.key}_moe {t}" for m in MEASURES for t in ("REAL" if m.key in REAL else "INTEGER",)),
        cvap=", ".join(c + " INTEGER" for c in CVAP_COLS)))
    med = {m.key: m for m in MEDIANS}
    for m in MEASURES:
        if m.key in _EST:
            e = _EST[m.key]
            cells = " + ".join(f"{e.table}_{n:03d}" for n in e.plus) + "".join(f" - {e.table}_{n:03d}" for n in e.minus)
            conn.execute("INSERT INTO est_measures VALUES (?,?,?,?,?)", (
                m.key, e.unit, cells, WEIGHT_LABEL[e.weight],
                "root of the summed squares of each unit's margin times the share of the unit taken; sampling error only"))
        elif m.key in med:
            d = med[m.key]
            conn.execute("INSERT INTO est_measures VALUES (?,?,?,?,?)", (
                m.key, "block_group", f"{d.table} distribution, {len(d.brackets)} brackets", WEIGHT_LABEL[d.weight],
                "none: interpolated inside the bracket holding the middle of the allocated distribution"))


def profile_row(e: Estimates, i: int) -> tuple[list, list[tuple[str, str]]]:
    """One district's est_profile values (in PROFILE_KEYS order) and its flags."""
    vals: dict[str, float | None] = {}
    flags: list[tuple[str, str]] = []
    for j, k in enumerate(EST_KEYS):
        x, m = e.est[i, j], e.moe[i, j]
        vals[k] = None if x != x else int(round(x))
        vals[k + "_moe"] = None if x != x or m != m else int(round(m))
    for m in MEDIANS:
        v, flag = e.medians[m.key][i]
        vals[m.key] = None if v is None else (round(v, m.digits) if m.digits else int(round(v)))
        vals[m.key + "_moe"] = None
        if v is not None:
            flags.append((m.key, flag or "interpolated"))
    return [vals.get(k) for k in PROFILE_KEYS], flags


def cvap_row(e: Estimates, i: int) -> list:
    at = {n: j for j, n in enumerate(CVAP_NAMES)}
    out = []
    for c in CVAP_COLS:
        kind, name = c.split("_", 1)
        margin = name.endswith("_moe")
        name = name[:-4] if margin else name
        x = (e.cvap_moe if margin else e.cvap)[i, at[name]] if kind == "cvap" else math.nan   # no 18+ by race for block groups
        out.append(None if x != x else int(round(x)))
    return out


# ---------- validation ----------

SHARE_OF = {m.key: m.of for m in MEASURES if m.of}
CVAP_GROUPS = profiles.CVAP_GROUPS


def _percentiles(diffs: list[float]) -> tuple[float, float]:
    a = np.array(diffs)
    return float(np.median(a)), float(np.percentile(a, 95))


def compare(ours: dict[str, dict], published: dict[str, dict], cvap_ours: dict[str, dict], cvap_pub: dict[str, dict],
            scope_of) -> list[tuple]:
    """Rows for est_validation. `ours` and `published` are {district id: {measure: value, measure_moe: margin}};
    `scope_of(id, published row)` names the scopes a district counts in."""
    diffs: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    ratios: dict[tuple[str, str, str], list[float]] = defaultdict(list)

    def add(gid, pub_row, measure, kind, diff, mine_moe=None, pub_moe=None):
        for scope in scope_of(gid, pub_row):
            diffs[(scope, measure, kind)].append(abs(diff))
            if kind == "share":
                diffs[(scope, "*shares", "share")].append(abs(diff))
            if mine_moe and pub_moe:
                ratios[(scope, measure, kind)].append(mine_moe / pub_moe)

    medians = {m.key for m in MEDIANS}
    for gid, mine in ours.items():
        pub = published.get(gid)
        if pub is None:
            continue
        for m in MEASURES:
            a, p = mine.get(m.key), pub.get(m.key)
            if a is None or p is None:
                continue
            if m.key in medians:
                if p:
                    add(gid, pub, m.key, "median", 100 * (a - p) / p)
                continue
            base = m.of
            if base and mine.get(base) and pub.get(base):
                add(gid, pub, m.key, "share", 100 * a / mine[base] - 100 * p / pub[base],
                    mine.get(m.key + "_moe"), pub.get(m.key + "_moe"))
            elif not base and p:
                add(gid, pub, m.key, "total", 100 * (a - p) / p, mine.get(m.key + "_moe"), pub.get(m.key + "_moe"))
        cm, cp = cvap_ours.get(gid), cvap_pub.get(gid)
        if cm and cp and cm.get("cvap_total") and cp.get("cvap_total"):
            add(gid, pub, "cvap_total", "total", 100 * (cm["cvap_total"] - cp["cvap_total"]) / cp["cvap_total"],
                cm.get("cvap_total_moe"), cp.get("cvap_total_moe"))
            for group, lines in CVAP_GROUPS.items():
                if group == "total" or any(cm.get(f"cvap_{ln}") is None or cp.get(f"cvap_{ln}") is None for ln in lines):
                    continue
                a, p = sum(cm[f"cvap_{ln}"] for ln in lines), sum(cp[f"cvap_{ln}"] for ln in lines)
                add(gid, pub, f"cvap_{group}", "share", 100 * a / cm["cvap_total"] - 100 * p / cp["cvap_total"],
                    cm.get(f"cvap_{lines[0]}_moe") if len(lines) == 1 else None,
                    cp.get(f"cvap_{lines[0]}_moe") if len(lines) == 1 else None)
    rows = []
    for (scope, measure, kind), v in sorted(diffs.items()):
        med, p95 = _percentiles(v)
        r = ratios.get((scope, measure, kind))
        rows.append((scope, measure, kind, len(v), round(med, 3), round(p95, 3), round(float(np.median(r)), 2) if r else None))
    return rows


# ---------- the run ----------


def _sources(n_counts: int, n_est: int) -> tuple[Source, Source]:
    counts = Source(
        "us-census-pl94171-2020-blocks", "2020 Census redistricting counts (PL 94-171), summed by block onto current lines",
        "U.S. Census Bureau", PL_URL.format(name="{State}", usps="{st}"), CENSUS_LICENSE, CENSUS_DAY, 3650, CENSUS_TERMS,
        "Source: U.S. Census Bureau, 2020 Census Redistricting Data (Public Law 94-171) Summary File",
        "Counts as of April 1 2020, not current population: total and voting-age population by Hispanic origin and "
        "race, and housing units, for voting precincts, city council districts, county board districts and redrawn "
        "congressional and legislative districts. Each 2020 block is counted in the district its internal point "
        "falls in (congressional and legislative districts: the Census block equivalency files), so a figure is "
        "off where a line splits a block. The 2020 counts carry the Bureau's disclosure-avoidance noise, which is "
        "largest for single blocks and small precincts.")
    est = Source(
        f"us-census-acs5-{ACS_YEAR}-block-groups", f"ACS {ACS_PERIOD} block-group and tract estimates, and block-group "
        "CVAP, allocated onto current lines", "U.S. Census Bureau", ACS_URL.format(y=ACS_YEAR, t="{table}"),
        CENSUS_LICENSE, ACS_PERIOD, 90, CENSUS_TERMS, f"{ACS_ATTR}; {CVAP_ATTR.removeprefix('Source: ')}",
        "Estimates made by Boundary Atlas, not published by the Bureau: each block group's figure is shared among "
        "its 2020 blocks in proportion to voting-age population (total population for all-ages measures, occupied "
        "housing units for household measures) and summed by district. For city council districts, county board "
        "districts and congressional and legislative districts redrawn since the survey was tabulated. Margins "
        "cover sampling error only. Medians are interpolated from the allocated distribution. Foreign-born and "
        "citizenship-of-everyone figures are allocated from tracts. No estimates for single precincts.")
    return counts, est


def run(only: list[str] | None = None) -> dict:
    """Assign blocks, count, estimate, validate, and write the block-profile tables into the profiles file."""
    out = profiles.path()
    if not out.is_file():
        raise SystemExit(f"{out} is not there: run `python -m election_atlas.ingest demographics` first.")
    if not Path(DB_PATH).is_file():
        raise SystemExit(f"{DB_PATH} is not there: this loader needs the atlas for precinct, council and county "
                         "board district lines.")
    acs_dir = CACHE / f"acs5-{ACS_YEAR}"
    for table in sorted({e.table for e in ESTS} | {m.table for m in MEDIANS}):
        _download(ACS_URL.format(y=ACS_YEAR, t=table.lower()), acs_dir / f"acsdt5y{ACS_YEAR}-{table.lower()}.dat")
    cvap_url = CVAP_URL.format(y=ACS_YEAR, p=ACS_PERIOD)
    cvap_zip = _download(cvap_url, CACHE / f"cvap-{ACS_YEAR}" / cvap_url.rsplit("/", 1)[-1])
    print("  reading block-group and tract estimates...", flush=True)
    units = cached_units(acs_dir, cvap_zip)
    atlas = connect(DB_PATH, readonly=True)
    prof = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    prof.row_factory = sqlite3.Row
    withheld = {r[0] for r in prof.execute("SELECT geo_id FROM withheld_districts")}
    published = {r["geo_id"]: dict(r) for r in prof.execute(
        "SELECT * FROM acs_profile WHERE geo_id LIKE 'us:congressional_district:%' OR geo_id LIKE "
        "'us:state_senate_district:%' OR geo_id LIKE 'us:state_house_district:%' OR geo_id LIKE 'us:place:%'")}
    published_cvap = {r["geo_id"]: dict(r) for r in prof.execute("SELECT * FROM cvap") if r["geo_id"] in published}
    prof.close()

    counts_rows, profile_rows, cvap_rows, flag_rows, quality_rows, check_rows = [], [], [], [], [], []
    ours: dict[str, dict] = {}
    ours_cvap: dict[str, dict] = {}
    ours_split: dict[str, float] = {}
    stats = {"counts": defaultdict(int), "estimates": defaultdict(int), "too_small": defaultdict(int), "rebuilt": 0}
    for fips, (usps, _) in STATES.items():
        if only and usps not in only:
            continue
        bl, rebuilt = state_blocks(fips, atlas)
        stats["rebuilt"] += rebuilt
        towns = _block_towns(fips, usps) if fips == "09" else None
        bg = unit_index(bl.geoid, units.ids["block_group"], 12, units.towns, towns)
        tract = unit_index(bl.geoid, units.ids["tract"], 11, units.towns, towns) if "tract" in units.ids else np.full(len(bl.geoid), -1)
        bl.check["blocks_without_block_group"] = int((bg < 0).sum())
        bl.check["population_without_block_group"] = int(bl.counts[bg < 0, POP].sum())
        for level in ASSIGNED:
            ids, c, nblocks = count_rows(bl, level)
            if level in TARGETS:
                for i, gid in enumerate(ids):
                    if level in DISTRICT_LEVELS and gid not in withheld:
                        continue
                    counts_rows.append([gid, level, int(nblocks[i])] + c[i].tolist())
                    stats["counts"][level] += 1
            if level not in ESTIMATED + CHECK_ONLY:
                continue
            e = estimate(bl, level, units, bg, tract)
            for i, gid in enumerate(ids):
                if e.units[i] == 0:
                    continue
                check_only = level in CHECK_ONLY or (level in DISTRICT_LEVELS and gid not in withheld)
                if check_only and gid not in published:
                    continue
                row, flags = profile_row(e, i)
                crow = cvap_row(e, i)
                if check_only:       # the Bureau published this one: keep ours only to compare
                    ours[gid] = dict(zip(PROFILE_KEYS, row))
                    ours_cvap[gid] = dict(zip(CVAP_COLS, crow))
                    ours_split[gid] = float(e.split_share[i])
                    continue
                profile_rows.append([gid] + row)
                cvap_rows.append([gid] + crow)
                flag_rows += [(gid, k, f) for k, f in flags]
                pop_est = row[PROFILE_KEYS.index("population")]
                quality_rows.append([gid, level, int(e.units[i]), round(float(e.split_share[i]), 4),
                                     round(float(e.uncovered[i]), 4), pop_est,
                                     profiles.accuracy_class(pop_est, float(e.split_share[i])), 0])
        ck = bl.check
        check_rows.append((usps, ck["blocks"], ck["populated_blocks"], ck["population"], ck["voting_age"], ck["counties"],
                           ck["counties_matching"], ck["county_population_published"],
                           json.dumps({k: v for k, v in ck.items() if k.startswith(("assigned", "dropped", "blocks_w", "population_w"))},
                                      separators=(",", ":"))))
        print(f"    {usps}: {ck['blocks']:,} blocks, {ck['population']:,} people; counties matching the published "
              f"count {ck['counties_matching']}/{ck['counties']}" + (" (assignment rebuilt)" if rebuilt else ""), flush=True)
    atlas.close()

    def scope_of(gid: str, pub: dict) -> list[str]:
        return [gid.split(":")[1], profiles.accuracy_class(ours[gid].get("population"), ours_split.get(gid))]

    validation = compare(ours, published, ours_cvap, published_cvap, scope_of)
    # The precinct rule by evidence: drop the estimates of districts whose class failed the check.
    failed = {scope for scope, measure, kind, n, med, p95, ratio in validation
              if measure == "*shares" and n >= MIN_COMPARISONS and p95 > MAX_P95_POINTS}
    drop = set()
    for q in quality_rows:
        if q[4] > MAX_UNCOVERED_SHARE:
            q[7] = 2
        elif q[1] in LOCAL and q[6] in failed:
            q[7] = 1
        if q[7]:
            drop.add(q[0])
    profile_rows = [r for r in profile_rows if r[0] not in drop]
    cvap_rows = [r for r in cvap_rows if r[0] not in drop]
    flag_rows = [r for r in flag_rows if r[0] not in drop]
    for q in quality_rows:
        stats["estimates" if not q[7] else "too_small"][q[1]] += 1
    conn = sqlite3.connect(out)
    conn.row_factory = sqlite3.Row
    src_counts, src_est = _sources(len(counts_rows), len(profile_rows))
    try:
        _create(conn)
        with Run(conn, src_counts) as r:
            r.hash(json.dumps(sorted((c[0], c[3], c[1]) for c in check_rows)).encode())
            r.hash(str(len(counts_rows)).encode())
            conn.executemany(f"INSERT OR REPLACE INTO block_counts VALUES ({','.join('?' * (3 + len(COUNT_COLS)))})", counts_rows)
            conn.executemany("INSERT INTO block_checks VALUES (?,?,?,?,?,?,?,?,?)", check_rows)
            r.rows = len(counts_rows)
        with Run(conn, src_est) as r:
            r.hash(json.dumps([len(profile_rows), sorted(p[0] for p in profile_rows)[:50]]).encode())
            conn.executemany(f"INSERT OR REPLACE INTO est_profile VALUES ({','.join('?' * (1 + len(PROFILE_KEYS)))})", profile_rows)
            conn.executemany(f"INSERT OR REPLACE INTO est_cvap VALUES ({','.join('?' * (1 + len(CVAP_COLS)))})", cvap_rows)
            conn.executemany("INSERT OR REPLACE INTO est_flags VALUES (?,?,?)", flag_rows)
            conn.executemany("INSERT OR REPLACE INTO est_quality VALUES (?,?,?,?,?,?,?,?)", quality_rows)
            conn.executemany("INSERT INTO est_validation VALUES (?,?,?,?,?,?,?)", validation)
            r.rows = len(profile_rows)
        conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", [
            ("block_profiles_made_at", now()), ("census_day", CENSUS_DAY), ("max_p95_points", str(MAX_P95_POINTS)),
            ("max_uncovered_share", str(MAX_UNCOVERED_SHARE)),
            ("block_profiles_states", ",".join(sorted(only)) if only else "all")])
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
    missing = sorted(g for g in withheld - {p[0] for p in profile_rows}
                     if not only or STATES[g.split(":")[2][:2]][0] in only)
    stats.update(validation=validation, withheld=len(withheld), withheld_missing=missing, size=out.stat().st_size)
    print(f"  wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")
    for level in TARGETS:
        print(f"  {level:<24} {stats['counts'][level]:>8,} with 2020 counts, {stats['estimates'][level]:>6,} with estimates"
              + (f", {stats['too_small'][level]:,} without one (too small and split, or not covered by the survey)"
                 if stats["too_small"][level] else ""))
    print(f"  redrawn districts without an estimate: {len(missing)}" + (f" ({', '.join(missing[:10])})" if missing else ""))
    for scope, measure, kind, n, med, p95, ratio in validation:
        if measure == "*shares":
            print(f"  check, {scope}: shares differ from the published by a median {med:.2f} points, 95% within "
                  f"{p95:.2f} ({n:,} comparisons)")
    return stats
