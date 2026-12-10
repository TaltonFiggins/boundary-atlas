"""Demographic profiles from the American Community Survey 5-year estimates, plus the Census Bureau's Citizen
Voting Age Population (CVAP) special tabulation by race and ethnicity.

  uv run python -m election_atlas.ingest demographics [--states NJ,DE]

Unlike the other loaders this one never writes to the atlas. It builds its own SQLite file, `atlas.profiles.db`,
beside the atlas (`ATLAS_PROFILES_DB` to put it elsewhere), which the server opens read-only when it is there (see
`election_atlas/profiles.py`). Each run rebuilds the whole file and swaps it in, so a run is idempotent and a failed
run leaves the old file in place. The atlas is opened read-only, and only to count how many of its geographies got a
profile.

Levels: state, county, county subdivision, place, ZCTA, congressional district, state senate and house district.
The Census Bureau publishes nothing for precincts, city council districts or county board districts.

Source files (public domain, no API key, no API calls): the ACS "table-based summary file", one pipe-delimited file
per detailed table holding every geography in the country, and the CVAP zip of CSVs. They are downloaded once into
`data/cache/acs5-<year>/` and `data/cache/cvap-<year>/`.

Figures come from detailed tables, not the Data Profiles (DP02-DP05), which the Bureau does not publish in bulk.
Estimates are the same numbers the profiles show. A margin of error is the published one when the measure is a
single table cell; when it is a sum or difference of cells it is derived the way the Bureau's handbook says
(root sum of squares; several zero estimates count once), which is an approximation. `measures.moe` says which.

Redrawn districts. The ACS tabulates congressional and legislative districts on the lines in force when it was
produced (the 2020-2024 release: 119th Congress, 2024 legislative plans); the atlas holds the plans in force at the
Nov 3 2026 election. `district_lines()` compares the two block by block, using the Census block equivalency file
for the ACS vintage against the assignments the atlas's crosswalk ingests (the newer equivalency files, overridden
by `redistricting.PLANS`). A district keeps its figures only if no 2020 resident moved in or out of it; otherwise
it gets no row at all and is listed in `withheld_districts` with how much of it changed.
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
import shutil
import sqlite3
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Iterable, Iterator

from election_atlas import profiles
from election_atlas.db import DB_PATH, connect, now

from .common import CACHE, UA, Run, Source
from .us import CENSUS_LICENSE, CENSUS_TERMS, STATES, USPS_TO_FIPS

# ---------- which release ----------

ACS_YEAR = 2024                      # end year of the 5-year period: the 2020-2024 release (published 2026-01-29)
ACS_PERIOD = f"{ACS_YEAR - 4}-{ACS_YEAR}"
ACS_URL = ("https://www2.census.gov/programs-surveys/acs/summary_file/{y}/table-based-SF/data/5YRData/"
           "acsdt5y{y}-{t}.dat")
CVAP_URL = ("https://www2.census.gov/programs-surveys/decennial/rdo/datasets/{y}/{y}-cvap/"
            "CVAP_{p}_ACS_csv_files.zip")
# The district lines this ACS release is tabulated on, and the Census block equivalency files that define them.
ACS_LINES = {"congressional_district": "119th Congress", "state_senate_district": "2024 legislative plans",
             "state_house_district": "2024 legislative plans"}
BEF = "https://www2.census.gov/programs-surveys/decennial/rdo/mapping-files/"
ACS_DISTRICT_FILES = {  # level: (url, member, cache name)
    "congressional_district": (BEF + "2025/119-congressional-district-befs/cd119.zip", "NationalCD119.txt", "bef_cd119.zip"),
    "state_senate_district": (BEF + "2025/2024-state-legislative-bef/sldu24.zip", "NationalSLDU24.txt", "bef_sldu24.zip"),
    "state_house_district": (BEF + "2025/2024-state-legislative-bef/sldl24.zip", "NationalSLDL24.txt", "bef_sldl24.zip"),
}
# A district keeps its ACS figures when at most this share of its 2020 residents sit in blocks that moved in or out.
# 0 means none at all: only changes confined to unpopulated blocks are let through.
MAX_MOVED_SHARE = 0.0

SUMLEVELS = {"040": "state", "050": "county", "060": "county_subdivision", "160": "place", "860": "zcta",
             "500": "congressional_district", "610": "state_senate_district", "620": "state_house_district"}
DISTRICT_LEVELS = ("congressional_district", "state_senate_district", "state_house_district")

ACS_ATTR = f"Source: U.S. Census Bureau, {ACS_PERIOD} American Community Survey 5-Year Estimates"
CVAP_ATTR = (f"Source: U.S. Census Bureau, Citizen Voting Age Population by Race and Ethnicity special tabulation, "
             f"{ACS_PERIOD} American Community Survey 5-Year Estimates")

# ---------- measures ----------


@dataclass(frozen=True)
class Measure:
    key: str                         # column name in acs_profile (its margin of error is <key>_moe)
    group: str                       # section of the tool's answer
    label: str
    cells: tuple[str, ...]           # table cells added together, e.g. 'B03002_012'
    minus: tuple[str, ...] = ()      # cells taken away
    of: str | None = None            # the measure this one is a share of
    unit: str = "people"             # people | households | years | dollars
    fallback: tuple[str, ...] = ()   # cells added together where `cells` is not published for the level

    @property
    def tables(self) -> list[str]:
        return sorted({c.split("_")[0] for c in self.cells + self.minus + self.fallback})

    @property
    def derived(self) -> bool:
        return len(self.cells) + len(self.minus) > 1


def _b(table: str, *lines: int) -> tuple[str, ...]:
    return tuple(f"{table}_{n:03d}" for n in lines)


def _age(m: range, f: range) -> tuple[str, ...]:
    return _b("B01001", *m, *f)


MEASURES: list[Measure] = [
    Measure("population", "totals", "Total population", _b("B01001", 1)),
    Measure("voting_age", "totals", "Voting-age population (18 and over)", _b("B01001", 1), _b("B09001", 1),
            of="population"),
    Measure("median_age", "totals", "Median age", _b("B01002", 1), unit="years"),
    Measure("male", "sex", "Male", _b("B01001", 2), of="population"),
    Measure("female", "sex", "Female", _b("B01001", 26), of="population"),
    # B01001 lines: male 7-11 = 18 to 29, 12-14 = 30 to 44, 15-19 = 45 to 64, 20-25 = 65 and over; female +24.
    Measure("age_18_29", "adults_by_age", "Adults 18 to 29", _age(range(7, 12), range(31, 36)), of="voting_age"),
    Measure("age_30_44", "adults_by_age", "Adults 30 to 44", _age(range(12, 15), range(36, 39)), of="voting_age"),
    Measure("age_45_64", "adults_by_age", "Adults 45 to 64", _age(range(15, 20), range(39, 44)), of="voting_age"),
    Measure("age_65_plus", "adults_by_age", "Adults 65 and over", _age(range(20, 26), range(44, 50)), of="voting_age"),
    Measure("hispanic", "race_ethnicity", "Hispanic or Latino (any race)", _b("B03002", 12), of="population"),
    Measure("white_nh", "race_ethnicity", "White alone, not Hispanic", _b("B03002", 3), of="population"),
    Measure("black_nh", "race_ethnicity", "Black or African American alone, not Hispanic", _b("B03002", 4), of="population"),
    Measure("asian_nh", "race_ethnicity", "Asian alone, not Hispanic", _b("B03002", 6), of="population"),
    Measure("aian_nh", "race_ethnicity", "American Indian and Alaska Native alone, not Hispanic", _b("B03002", 5),
            of="population"),
    Measure("nhpi_nh", "race_ethnicity", "Native Hawaiian and Other Pacific Islander alone, not Hispanic",
            _b("B03002", 7), of="population"),
    Measure("other_nh", "race_ethnicity", "Some other race alone, not Hispanic", _b("B03002", 8), of="population"),
    Measure("two_or_more_nh", "race_ethnicity", "Two or more races, not Hispanic", _b("B03002", 9), of="population"),
    # B29001 is not published for county subdivisions or ZCTAs; there the total comes from B05003 (native and
    # naturalized citizens 18 and over, by sex), with a derived margin.
    Measure("citizen_voting_age", "citizenship", "Citizen voting-age population (CVAP)", _b("B29001", 1),
            of="voting_age", fallback=_b("B05003", 9, 11, 20, 22)),
    Measure("citizen_18_29", "citizenship", "Citizens 18 to 29", _b("B29001", 2), of="citizen_voting_age"),
    Measure("citizen_30_44", "citizenship", "Citizens 30 to 44", _b("B29001", 3), of="citizen_voting_age"),
    Measure("citizen_45_64", "citizenship", "Citizens 45 to 64", _b("B29001", 4), of="citizen_voting_age"),
    Measure("citizen_65_plus", "citizenship", "Citizens 65 and over", _b("B29001", 5), of="citizen_voting_age"),
    Measure("foreign_born", "citizenship", "Foreign-born", _b("B05002", 13), of="population"),
    Measure("naturalized", "citizenship", "Naturalized U.S. citizens", _b("B05002", 14), of="population"),
    Measure("noncitizen", "citizenship", "Not a U.S. citizen", _b("B05002", 21), of="population"),
    Measure("age_25_plus", "education", "People 25 and over", _b("B06009", 1)),
    Measure("edu_hs_or_less", "education", "High school or less (25 and over)", _b("B06009", 2, 3), of="age_25_plus"),
    Measure("edu_some_college", "education", "Some college or associate's degree (25 and over)", _b("B06009", 4),
            of="age_25_plus"),
    Measure("edu_bachelors_plus", "education", "Bachelor's degree or higher (25 and over)", _b("B06009", 5, 6),
            of="age_25_plus"),
    Measure("edu_graduate", "education", "Graduate or professional degree (25 and over)", _b("B06009", 6),
            of="age_25_plus"),
    Measure("citizen_edu_hs_or_less", "education", "High school or less (citizens 18 and over)",
            _b("B29002", 2, 3, 4), of="citizen_voting_age"),
    Measure("citizen_edu_some_college", "education", "Some college or associate's degree (citizens 18 and over)",
            _b("B29002", 5, 6), of="citizen_voting_age"),
    Measure("citizen_edu_bachelors_plus", "education", "Bachelor's degree or higher (citizens 18 and over)",
            _b("B29002", 7, 8), of="citizen_voting_age"),
    Measure("median_household_income", "income", f"Median household income ({ACS_YEAR} dollars)", _b("B19013", 1),
            unit="dollars"),
    Measure("poverty_universe", "income", "People whose poverty status is determined", _b("B17001", 1)),
    Measure("below_poverty", "income", "Below the poverty line", _b("B17001", 2), of="poverty_universe"),
    Measure("households", "housing", "Households (occupied housing units)", _b("B25003", 1), unit="households"),
    Measure("owner_occupied", "housing", "Owner-occupied", _b("B25003", 2), of="households", unit="households"),
    Measure("renter_occupied", "housing", "Renter-occupied", _b("B25003", 3), of="households", unit="households"),
    Measure("median_home_value", "housing", "Median value of owner-occupied homes", _b("B25077", 1), unit="dollars"),
    Measure("age_5_plus", "language", "People 5 and over", _b("B06007", 1)),
    Measure("other_language_at_home", "language", "Speak a language other than English at home", _b("B06007", 3, 6),
            of="age_5_plus"),
    Measure("spanish_at_home", "language", "Speak Spanish at home", _b("B06007", 3), of="age_5_plus"),
    Measure("english_less_than_very_well", "language", "Speak English less than very well", _b("B06007", 5, 8),
            of="age_5_plus"),
    Measure("civilian_adults", "veterans", "Civilians 18 and over", _b("B21001", 1)),
    Measure("veterans", "veterans", "Veterans", _b("B21001", 2), of="civilian_adults"),
]
REAL = {"median_age"}
# Tables the Bureau publishes under another id for Puerto Rico, with the same lines.
PR_VARIANTS = ("B06007", "B06009")
TABLES = sorted({t for m in MEASURES for t in m.tables})

# CVAP special tabulation: line number -> column suffix. Every race line is "not Hispanic or Latino".
CVAP_LINES = {1: "total", 2: "not_hispanic", 3: "aian", 4: "asian", 5: "black", 6: "nhpi", 7: "white",
              8: "aian_white", 9: "asian_white", 10: "black_white", 11: "aian_black", 12: "other_multi",
              13: "hispanic"}
CVAP_FILES = ("State.csv", "County.csv", "Place.csv", "MCD.csv", "CD.csv", "SLDUC.csv", "SLDLC.csv")
CVAP_COLS = [f"{kind}_{name}{suffix}" for name in CVAP_LINES.values() for kind in ("cvap", "vap") for suffix in ("", "_moe")]

# ---------- reading the files ----------

# Estimates and margins the Bureau could not publish arrive as these codes.
NOT_AVAILABLE = {"-666666666", "-999999999", "-888888888", "-222222222"}
OPEN_ENDED = "-333333333"    # margin of a median that falls in the lowest or highest interval (e.g. 250,000+)
CONTROLLED = "-555555555"    # margin of an estimate fixed to the population controls: no sampling error


def atlas_id(geo_id: str) -> str | None:
    """Census GEO_ID -> atlas id, for the levels the atlas holds; None for anything else.

    A GEO_ID is summary level (3) + geographic variant (2) + component (2) + 'US' + code: '0500000US34013',
    '5001900US3410' (119th Congress), '610U900US34029', '860Z200US07102'. Component '00' is the whole area; others
    (urban, rural, ...) are skipped, as are the 'not defined' remainders (district 'ZZ', county subdivision '00000').
    """
    level = SUMLEVELS.get(geo_id[:3])
    if level is None or geo_id[5:9] != "00US":
        return None
    code = geo_id[9:]
    if not code or (level != "zcta" and code[:2] not in STATES):
        return None
    if level in DISTRICT_LEVELS and code[2:].strip("Z") == "":
        return None
    if level == "county_subdivision" and code.endswith("00000"):
        return None
    return f"us:{level}:{code}"


def _num(v: str) -> int | float | None:
    if v == "" or v in NOT_AVAILABLE or v == OPEN_ENDED or v == CONTROLLED:
        return None
    return float(v) if "." in v else int(v)


def parse_table(lines: Iterable[str]) -> Iterator[tuple[str, dict[str, tuple]]]:
    """Rows of one table-based summary file -> (atlas id, {cell: (estimate, margin, flag)}).

    The header names each column 'B01001_E001' (estimate) or 'B01001_M001' (margin); cells come back as
    'B01001_001'. Puerto Rico's variants ('B06009PR_E001') are folded into the main table id. flag is 'open_ended'
    for a median beyond the published range (no margin), else None. A controlled estimate has margin 0.
    """
    it = iter(lines)
    header = next(it).rstrip("\r\n").split("|")
    cols: dict[str, list[int | None]] = {}
    for i, name in enumerate(header[1:], 1):
        m = re.fullmatch(r"([A-Z]\d+[A-Z]*?)(?:PR)?_([EM])(\d{3})", name)
        if m:
            cols.setdefault(f"{m[1]}_{m[3]}", [None, None])[m[2] == "M"] = i
    for line in it:
        if line[:3] not in SUMLEVELS:
            continue
        r = line.rstrip("\r\n").split("|")
        gid = atlas_id(r[0])
        if gid is None:
            continue
        out = {}
        for cell, (ie, im) in cols.items():
            est = _num(r[ie]) if ie is not None else None
            raw = r[im] if im is not None else ""
            moe = 0 if raw == CONTROLLED else _num(raw)
            out[cell] = (est, moe if est is not None else None, "open_ended" if raw == OPEN_ENDED and est is not None else None)
        yield gid, out


def combine(terms: list[tuple]) -> tuple:
    """Add up (estimate, margin, sign) terms. The margin of a sum or difference is the root of the summed squares
    of its parts' margins; when several parts have a zero estimate, only the largest of their margins counts (the
    Bureau's guidance, which keeps many empty cells from inflating the result)."""
    if any(t[0] is None for t in terms):
        return None, None
    est = sum(t[0] * t[2] for t in terms)
    if any(t[1] is None for t in terms):
        return est, None
    zero = [t[1] for t in terms if t[0] == 0]
    sq = sum(t[1] ** 2 for t in terms if t[0] != 0) + (max(zero) ** 2 if zero else 0)
    return est, round(math.sqrt(sq))


def derive(cells: dict[str, tuple]) -> tuple[dict, dict[str, str]]:
    """One geography's table cells -> ({measure: estimate, measure_moe: margin}, {measure: flag})."""
    row: dict = {}
    flags: dict[str, str] = {}
    for m in MEASURES:
        use = m.cells if all(c in cells and cells[c][0] is not None for c in m.cells) else (m.fallback or m.cells)
        minus = m.minus if use is m.cells else ()
        if len(use) + len(minus) == 1:
            est, moe, flag = cells.get(use[0], (None, None, None))
            if flag:
                flags[m.key] = flag
        else:
            est, moe = combine([(*cells.get(c, (None, None))[:2], 1) for c in use]
                               + [(*cells.get(c, (None, None))[:2], -1) for c in minus])
            if use is not m.cells and est is not None:
                flags[m.key] = "derived"      # this level has no published cell for it: built from the fallback
        row[m.key], row[m.key + "_moe"] = est, moe
    return row, flags


def read_acs(folder: Path, year: int = ACS_YEAR, only: set[str] | None = None) -> dict[str, dict[str, tuple]]:
    """Every wanted cell for every geography at the atlas's levels: {atlas id: {cell: (estimate, margin, flag)}}."""
    wanted = {c for m in MEASURES for c in m.cells + m.minus + m.fallback}
    out: dict[str, dict[str, tuple]] = defaultdict(dict)
    for table in TABLES:
        for name in (table, table + "PR") if table in PR_VARIANTS else (table,):
            path = folder / f"acsdt5y{year}-{name.lower()}.dat"
            with open(path, encoding="latin-1") as f:
                for gid, cells in parse_table(f):
                    if only and gid.split(":")[1] != "zcta" and gid.split(":")[2][:2] not in only:
                        continue
                    out[gid].update({c: v for c, v in cells.items() if c in wanted})
    return out


def read_cvap(zip_path: Path, only: set[str] | None = None) -> dict[str, dict]:
    """The CVAP special tabulation: {atlas id: {cvap_<group>, cvap_<group>_moe, vap_<group>, vap_<group>_moe}}.
    `vap` is everyone 18 and over, `cvap` citizens 18 and over; 13 lines per geography (CVAP_LINES)."""
    out: dict[str, dict] = defaultdict(dict)
    with zipfile.ZipFile(zip_path) as z:
        names = {n.rsplit("/", 1)[-1]: n for n in z.namelist()}
        for f in CVAP_FILES:
            if f not in names:
                continue
            for r in csv.DictReader(io.TextIOWrapper(z.open(names[f]), "latin-1")):
                gid = atlas_id(r["geoid"])
                name = CVAP_LINES.get(int(r["lnnumber"]))
                if gid is None or name is None or (only and gid.split(":")[2][:2] not in only):
                    continue
                for kind, col in (("cvap", "cvap"), ("vap", "adu")):
                    out[gid][f"{kind}_{name}"] = _num(r[f"{col}_est"])
                    out[gid][f"{kind}_{name}_moe"] = _num(r[f"{col}_moe"])
    return out


# ---------- redrawn districts ----------


@dataclass
class LineCheck:
    """One atlas district compared with the district of the same code on the ACS vintage's lines."""
    geo_id: str
    blocks_changed: int = 0          # 2020 blocks that are in one of the two and not the other
    residents_in: int = 0            # 2020 residents of blocks the atlas district has and the ACS district lacks
    residents_out: int = 0           # ... and the reverse
    residents: int = 0               # 2020 residents of the atlas district

    @property
    def share(self) -> float:
        return (self.residents_in + self.residents_out) / self.residents if self.residents else (
            1.0 if self.residents_in + self.residents_out else 0.0)

    @property
    def withheld(self) -> bool:
        return self.share > MAX_MOVED_SHARE


def _bef_rows(path: Path, member: str) -> Iterator[tuple[str, str, str]]:
    """(state FIPS, block GEOID, district code) from a national block equivalency file inside a zip. The block is
    the first field and the district the last, whatever sits between (newer files add state, county and tract)."""
    with zipfile.ZipFile(path) as z, z.open(member) as f:
        next(f)
        for line in io.TextIOWrapper(f, "utf-8"):
            if line[:2] in STATES:
                p = line.rstrip("\r\n").split(",")
                yield line[:2], p[0], p[-1].strip()


def compare_assignments(fips: str, level: str, old: dict[str, str], new: dict[str, str],
                        pop: dict[str, int]) -> dict[str, LineCheck]:
    """Compare one state's block -> district code maps (`old`: the ACS vintage's lines, `new`: the atlas's).
    Returns a LineCheck for every district on the atlas's lines, keyed by atlas id; an untouched district has
    blocks_changed == 0. A code that only exists on the atlas's lines comes out wholly changed."""
    out: dict[str, LineCheck] = {}

    def check(code: str | None) -> LineCheck | None:
        if not code or code.strip("Z") == "":
            return None
        return out.setdefault(code, LineCheck(f"us:{level}:{fips}{code}"))

    for block in old.keys() | new.keys():
        a, b, p = old.get(block), new.get(block), pop.get(block, 0)
        mine = check(b)
        if mine is not None:
            mine.residents += p
        if a == b:
            continue
        if mine is not None:           # the atlas district has this block; the ACS district of that code did not
            mine.blocks_changed += 1
            mine.residents_in += p
        theirs = check(a)
        if theirs is not None:         # the ACS district had it; the atlas district of that code does not
            theirs.blocks_changed += 1
            theirs.residents_out += p
    on_atlas = set(new.values())
    return {c.geo_id: c for code, c in out.items() if code in on_atlas}


def district_lines(only: list[str] | None = None, fetch_file=None, block_pop=None) -> tuple[dict[str, LineCheck], list[dict]]:
    """Compare the ACS vintage's district lines with the atlas's, block by block.

    Returns ({atlas district id: LineCheck} for every district in a state and chamber where any block differs,
    [one summary row per state and chamber]). Pass 1 streams both national files and keeps one order-independent
    digest per state; pass 2 loads only the states whose digests differ and weighs the difference by 2020 block
    population. A plan in `redistricting.PLANS` replaces the Census assignment for its state and chamber, exactly as
    it does in the crosswalk.
    """
    from .crosswalk import BEF as NEW_BEF, DISTRICT_FILES, PLAN_LABEL, block_attributes
    from .redistricting import PLANS, load as load_plan

    fetch_file = fetch_file or _download
    block_pop = block_pop or (lambda fips: {b: a[0] for b, a in block_attributes(fips).items()})
    checks: dict[str, LineCheck] = {}
    summary: list[dict] = []
    for level in DISTRICT_LEVELS:
        url, member, cache = ACS_DISTRICT_FILES[level]
        old_path = fetch_file(url, CACHE / cache)
        p, new_member, new_cache = DISTRICT_FILES[level]
        new_path = fetch_file(NEW_BEF.format(p=p), CACHE / new_cache)
        plans = {USPS_TO_FIPS[pl.usps]: pl for pl in PLANS if pl.level == level}
        digest: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
        codes: dict[str, set[str]] = defaultdict(set)
        for side, (path, mem) in enumerate(((old_path, member), (new_path, new_member))):
            for fips, block, code in _bef_rows(path, mem):
                d = digest[fips]
                d[side * 2] += 1
                d[side * 2 + 1] = (d[side * 2 + 1] + hash((block, code))) & 0xFFFFFFFFFFFFFFFF
                if side == 1 and code.strip("Z"):
                    codes[fips].add(code)
        differ = {f for f, d in digest.items() if d[:2] != d[2:]} | set(plans)
        if only:
            differ &= {USPS_TO_FIPS[u] for u in only}
        old: dict[str, dict[str, str]] = {f: {} for f in differ}
        new: dict[str, dict[str, str]] = {f: {} for f in differ}
        if differ:
            for fips, block, code in _bef_rows(old_path, member):
                if fips in differ:
                    old[fips][block] = code
            for fips, block, code in _bef_rows(new_path, new_member):
                if fips in differ and fips not in plans:
                    new[fips][block] = code
        for fips, plan in plans.items():
            if fips in differ:
                new[fips] = load_plan(plan)[0]
        for fips in sorted(digest):
            usps = STATES[fips][0]
            if only and usps not in only:
                continue
            row = {"level": level, "region": usps, "acs_lines": ACS_LINES[level],
                   "atlas_lines": plans[fips].plan if fips in plans else PLAN_LABEL[level],
                   "districts": len(codes[fips]), "blocks_changed": 0, "districts_changed": 0, "withheld": 0}
            if fips in differ:
                res = compare_assignments(fips, level, old[fips], new[fips], block_pop(fips))
                row["districts"] = len(res)
                row["blocks_changed"] = sum(1 for b in old[fips].keys() | new[fips].keys()
                                            if old[fips].get(b) != new[fips].get(b))
                row["districts_changed"] = sum(1 for c in res.values() if c.blocks_changed)
                row["withheld"] = sum(1 for c in res.values() if c.withheld)
                checks.update(res)
            summary.append(row)
    return checks, summary


# ---------- the profiles file ----------

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
-- One row per measure: what it is, which ACS cells it comes from, what it is a share of, and whether its margin of
-- error is the published one or derived from several cells.
CREATE TABLE measures (
    key TEXT PRIMARY KEY, position INTEGER, grp TEXT, label TEXT, unit TEXT, share_of TEXT, acs_cells TEXT,
    fallback_cells TEXT, moe TEXT);
-- A value that needs a caveat: 'open_ended' (a median beyond the published range, e.g. 250,001 = $250,000 or more;
-- no margin) or 'derived' (the level has no published cell for it, so it was added up from others).
CREATE TABLE acs_flags (geo_id TEXT, measure TEXT, flag TEXT, PRIMARY KEY (geo_id, measure)) WITHOUT ROWID;
-- Districts whose lines differ between the ACS vintage and the atlas, and so have no acs_profile or cvap row.
CREATE TABLE withheld_districts (
    geo_id TEXT PRIMARY KEY, level TEXT, region TEXT, acs_lines TEXT, atlas_lines TEXT, blocks_changed INTEGER,
    residents_in INTEGER, residents_out INTEGER, residents_2020 INTEGER, share_changed REAL) WITHOUT ROWID;
-- Every district in a state and chamber where any block differs, kept or withheld (the audit trail of the rule).
CREATE TABLE district_lines (
    geo_id TEXT PRIMARY KEY, level TEXT, region TEXT, blocks_changed INTEGER, residents_in INTEGER,
    residents_out INTEGER, residents_2020 INTEGER, share_changed REAL, withheld INTEGER) WITHOUT ROWID;
CREATE TABLE district_line_summary (
    level TEXT, region TEXT, acs_lines TEXT, atlas_lines TEXT, districts INTEGER, blocks_changed INTEGER,
    districts_changed INTEGER, withheld INTEGER, PRIMARY KEY (level, region)) WITHOUT ROWID;
-- How the join onto the atlas went, per level (filled only when the atlas was there to count against).
CREATE TABLE coverage (
    level TEXT PRIMARY KEY, atlas_rows INTEGER, acs_rows INTEGER, matched INTEGER, withheld INTEGER,
    atlas_without_profile INTEGER, cvap_rows INTEGER, cvap_matched INTEGER) WITHOUT ROWID;
"""


def _create(conn: sqlite3.Connection) -> None:
    schema = resources.files("election_atlas").joinpath("schema.sql").read_text()
    for table in ("sources", "refresh_log"):     # the atlas's own bookkeeping tables, so Run and data_freshness work
        conn.execute(re.search(rf"CREATE TABLE IF NOT EXISTS {table} \(.*?\n\);", schema, re.S)[0])
    conn.executescript(SCHEMA)
    cols = ", ".join(f"{m.key} {'REAL' if m.key in REAL else 'INTEGER'}, {m.key}_moe {'REAL' if m.key in REAL else 'INTEGER'}"
                     for m in MEASURES)
    # geo_id is the atlas id ('us:county:34013'), so `ATTACH ... AS profiles` joins straight onto geographies.id.
    conn.execute(f"CREATE TABLE acs_profile (geo_id TEXT PRIMARY KEY, {cols}) WITHOUT ROWID")
    conn.execute(f"CREATE TABLE cvap (geo_id TEXT PRIMARY KEY, {', '.join(c + ' INTEGER' for c in CVAP_COLS)}) WITHOUT ROWID")
    conn.executemany("INSERT INTO measures VALUES (?,?,?,?,?,?,?,?,?)", [
        (m.key, i, m.group, m.label, m.unit, m.of,
         " + ".join(m.cells) + "".join(f" - {c}" for c in m.minus), " + ".join(m.fallback) or None,
         "derived" if m.derived else "published") for i, m in enumerate(MEASURES)])


def _carry_history(conn: sqlite3.Connection, previous: Path) -> None:
    """Copy `sources` and `refresh_log` from the file about to be replaced, so a rebuild from the same downloads is
    logged as 'unchanged' and the refresh history survives."""
    if not previous.is_file():
        return
    try:
        conn.execute("ATTACH DATABASE ? AS prev", (f"file:{previous}?mode=ro",))
        conn.execute("INSERT INTO sources SELECT * FROM prev.sources")
        conn.execute("INSERT INTO refresh_log SELECT * FROM prev.refresh_log")
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
    finally:
        try:
            conn.execute("DETACH DATABASE prev")
        except sqlite3.Error:
            pass


def _sources(withheld: int, summary: list[dict]) -> tuple[Source, Source]:
    changed = defaultdict(list)
    for r in summary:
        if r["withheld"]:
            changed[r["level"]].append(f"{r['region']} {r['withheld']} of {r['districts']}")
    lines = "; ".join(f"{lvl.replace('_', ' ')}: {', '.join(v)}" for lvl, v in changed.items())
    redrawn = (f" Districts are tabulated on the {ACS_LINES['congressional_district']} and "
               f"{ACS_LINES['state_senate_district']} lines; {withheld} districts redrawn since have no figures"
               + (f" ({lines})." if lines else "."))
    acs = Source(
        f"us-census-acs5-{ACS_YEAR}", f"American Community Survey 5-year estimates, {ACS_PERIOD} (detailed tables)",
        "U.S. Census Bureau", ACS_URL.format(y=ACS_YEAR, t="{table}"), CENSUS_LICENSE, ACS_PERIOD, 90, CENSUS_TERMS,
        ACS_ATTR,
        "Survey estimates with 90% margins of error, for states, counties, county subdivisions, places, ZCTAs and "
        "congressional and state legislative districts. Margins of measures added up from several table cells are "
        "derived (root sum of squares), not published. Places and county subdivisions are tabulated on their "
        f"January 1, {ACS_YEAR} boundaries, ZCTAs on the 2020 ones. A new 5-year release comes out about once a "
        "year." + redrawn)
    cvap = Source(
        f"us-census-cvap-{ACS_YEAR}", f"Citizen Voting Age Population by Race and Ethnicity, {ACS_PERIOD} (special tabulation)",
        "U.S. Census Bureau", CVAP_URL.format(y=ACS_YEAR, p=ACS_PERIOD), CENSUS_LICENSE, ACS_PERIOD, 90, CENSUS_TERMS,
        CVAP_ATTR,
        "Citizens 18 and over, and everyone 18 and over, by Hispanic origin and race, with 90% margins of error. "
        "States, counties, places, county subdivisions in the 12 states where towns are governments, and "
        "congressional and state legislative districts. Not published for ZCTAs." + redrawn)
    return acs, cvap


def _download(url: str, path: Path) -> Path:
    """Fetch a release file once (they never change after release), streamed to disk."""
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    except urllib.error.HTTPError as e:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{url} returned {e.code}: is the {ACS_PERIOD} release published there?") from e
    tmp.replace(path)
    return path


def _sha(paths: Iterable[Path]) -> bytes:
    h = hashlib.sha256()
    for p in paths:
        with open(p, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
    return h.digest()


def build(out: Path, acs_dir: Path, cvap_zip: Path | None, checks: dict[str, LineCheck], summary: list[dict],
          atlas: sqlite3.Connection | None = None, only: list[str] | None = None) -> dict:
    """Write a complete profiles file to `out` (replacing it in one step) and return what was loaded."""
    fips = {USPS_TO_FIPS[u] for u in only} if only else None
    withheld = {g: c for g, c in checks.items() if c.withheld}
    acs = read_acs(acs_dir, only=fips)
    cvap = read_cvap(cvap_zip, only=fips) if cvap_zip else {}
    if only:   # a ZCTA's code does not say which state it is in: keep the ones the atlas places in these states
        keep = {r[0] for r in atlas.execute(
            f"SELECT id FROM geographies WHERE level = 'zcta' AND region IN ({','.join('?' * len(only))})", only)
        } if atlas is not None else set()
        acs = {g: v for g, v in acs.items() if g.split(":")[1] != "zcta" or g in keep}
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".building")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(f"file:{tmp}", uri=True)
    conn.row_factory = sqlite3.Row
    _create(conn)
    _carry_history(conn, out)
    src_acs, src_cvap = _sources(len(withheld), summary)
    keys = [k for m in MEASURES for k in (m.key, m.key + "_moe")]
    with Run(conn, src_acs) as run:
        run.hash(_sha(sorted(acs_dir.glob(f"acsdt5y{ACS_YEAR}-*.dat"))))
        rows, flags = [], []
        for gid in sorted(acs):
            if gid in withheld:
                continue
            row, fl = derive(acs[gid])
            if row["population"] is None:
                continue
            rows.append([gid] + [row[k] for k in keys])
            flags += [(gid, m, f) for m, f in fl.items()]
        conn.executemany(f"INSERT INTO acs_profile VALUES ({','.join('?' * (len(keys) + 1))})", rows)
        conn.executemany("INSERT INTO acs_flags VALUES (?,?,?)", flags)
        run.rows = len(rows)
    if cvap_zip:
        with Run(conn, src_cvap) as run:
            run.hash(_sha([cvap_zip]))
            rows = [[gid] + [r.get(c) for c in CVAP_COLS] for gid, r in sorted(cvap.items()) if gid not in withheld]
            conn.executemany(f"INSERT INTO cvap VALUES ({','.join('?' * (len(CVAP_COLS) + 1))})", rows)
            run.rows = len(rows)
    by = {r["level"] + r["region"]: r for r in summary}
    for gid, c in sorted(checks.items()):
        level, region = gid.split(":")[1], STATES[gid.split(":")[2][:2]][0]
        s = by.get(level + region, {})
        conn.execute("INSERT INTO district_lines VALUES (?,?,?,?,?,?,?,?,?)",
                     (gid, level, region, c.blocks_changed, c.residents_in, c.residents_out, c.residents,
                      round(c.share, 6), int(c.withheld)))
        if c.withheld:
            conn.execute("INSERT INTO withheld_districts VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (gid, level, region, s.get("acs_lines"), s.get("atlas_lines"), c.blocks_changed,
                          c.residents_in, c.residents_out, c.residents, round(c.share, 6)))
    conn.executemany("INSERT INTO district_line_summary VALUES (:level,:region,:acs_lines,:atlas_lines,:districts,"
                     ":blocks_changed,:districts_changed,:withheld)", summary)
    stats = _coverage(conn, atlas, set(acs), set(cvap), set(withheld), only)
    conn.executemany("INSERT INTO meta VALUES (?,?)", [
        ("made_at", now()), ("acs_vintage", ACS_PERIOD), ("acs_year", str(ACS_YEAR)), ("cvap_release", ACS_PERIOD),
        ("max_moved_share", str(MAX_MOVED_SHARE)), ("states", ",".join(sorted(only)) if only else "all")])
    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    tmp.replace(out)
    return stats


def _coverage(conn: sqlite3.Connection, atlas: sqlite3.Connection | None, acs: set[str], cvap: set[str],
              withheld: set[str], only: list[str] | None) -> dict:
    """Count the join per level and store it. Without an atlas only the ACS side is counted."""
    have = {r[0] for r in conn.execute("SELECT geo_id FROM acs_profile")}
    have_cvap = {r[0] for r in conn.execute("SELECT geo_id FROM cvap")}
    stats = {}
    for level in SUMLEVELS.values():
        mine = {g for g in acs if g.split(":")[1] == level}
        s = {"acs_rows": len(mine), "atlas_rows": None, "matched": None, "withheld": None,
             "atlas_without_profile": None, "cvap_rows": sum(1 for g in cvap if g.split(":")[1] == level),
             "cvap_matched": None, "missing": []}
        if atlas is not None:
            ids = {r[0] for r in atlas.execute(
                "SELECT id, region FROM geographies WHERE country = 'US' AND level = ?", (level,))
                if not only or r[1] in only}
            s["atlas_rows"] = len(ids)
            s["matched"] = len(ids & have)
            s["withheld"] = len(ids & withheld)
            s["missing"] = sorted(ids - have - withheld)
            s["atlas_without_profile"] = len(s["missing"])
            s["cvap_matched"] = len(ids & have_cvap)
        conn.execute("INSERT INTO coverage VALUES (?,?,?,?,?,?,?,?)",
                     (level, s["atlas_rows"], s["acs_rows"], s["matched"], s["withheld"], s["atlas_without_profile"],
                      s["cvap_rows"], s["cvap_matched"]))
        stats[level] = s
    return stats


def run(only: list[str] | None = None) -> dict:
    """Download what is missing, compare the district lines, and rebuild the profiles file."""
    acs_dir = CACHE / f"acs5-{ACS_YEAR}"
    for table in TABLES:
        for name in (table, table + "PR") if table in PR_VARIANTS else (table,):
            _download(ACS_URL.format(y=ACS_YEAR, t=name.lower()), acs_dir / f"acsdt5y{ACS_YEAR}-{name.lower()}.dat")
    cvap_url = CVAP_URL.format(y=ACS_YEAR, p=ACS_PERIOD)
    cvap_zip = _download(cvap_url, CACHE / f"cvap-{ACS_YEAR}" / cvap_url.rsplit("/", 1)[-1])
    print(f"  comparing {ACS_LINES['congressional_district']} / {ACS_LINES['state_senate_district']} lines with the atlas's, block by block...")
    checks, summary = district_lines(only)
    for r in summary:
        if r["districts_changed"]:
            print(f"    {r['region']} {r['level']}: {r['districts_changed']} of {r['districts']} districts differ "
                  f"({r['blocks_changed']:,} blocks); {r['withheld']} withheld")
    atlas = connect(DB_PATH, readonly=True) if Path(DB_PATH).is_file() else None
    out = profiles.path()
    stats = build(out, acs_dir, cvap_zip, checks, summary, atlas, only)
    if atlas is not None:
        atlas.close()
    print(f"  wrote {out} ({out.stat().st_size / 1e6:.1f} MB)")
    for level, s in stats.items():
        if s["atlas_rows"] is None:
            print(f"  {level:<24} {s['acs_rows']:>7,} ACS rows (no atlas to join onto)")
        else:
            rate = s["matched"] / s["atlas_rows"] if s["atlas_rows"] else 0
            print(f"  {level:<24} {s['matched']:>7,} of {s['atlas_rows']:>7,} atlas rows have a profile ({rate:.2%}); "
                  f"{s['withheld']} withheld (redrawn), {s['atlas_without_profile']} not in the ACS; "
                  f"CVAP for {s['cvap_matched']:,}")
    return stats
