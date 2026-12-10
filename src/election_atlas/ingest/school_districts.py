"""School districts: Census TIGER/Line 2026 unified, elementary and secondary school district boundaries.

Three levels, because a point can sit in two districts at once:
  school_district_unified     one district teaches every grade (PK/KG-12) — most of the US;
  school_district_elementary  the lower grades only (KG-8, PK-6 ...); overlaps a secondary district;
  school_district_secondary   the upper grades only (9-12, 7-12 ...); overlaps one or more elementary districts.
A point in a dual system (parts of AZ, CA, CT, GA, IL, KY, ME, MA, MN, MT, NH, NJ, NY, ND, OK, OR, RI, TN, TX, VT, VA,
WI, WY) is in one elementary AND one secondary district; elsewhere it is in one unified district.

Source: TIGER/Line 2026 UNSD / ELSD / SCSD, one file per state (public domain; published October 2026). NCES EDGE
publishes the same release as its "School District Boundaries" for school year 2025-26. They are the districts as the
states reported them to the Census Bureau; the atlas generalizes them to ~10 m like every other layer. Each row keeps:
  code / extra.geoid   the Census GEOID, state FIPS + 5-digit LEA code (7 digits);
  extra.leaid          the NCES Local Education Agency id. For every real district it is the same 7 digits as the
                       GEOID (the Census Bureau builds its codes from the NCES Common Core of Data);
  extra.lowest_grade / highest_grade / grades   the grade span the district reports ('PK-12', 'KG-8', '9-12');
  land_sqmi            land area (ALAND, square miles).
Census also publishes FICTITIOUS ("pseudo") districts (FUNCSTAT 'F', ids like 0699001): the part of a unified district
that teaches only the upper grades inside a dual-system area (so that map is complete), or a one-town service area. They are kept,
flagged extra.fictitious = true, with no NCES id. The "School District Not Defined" placeholder (unorganized or
unassigned land, id 9997 / 99997) is not a district and is skipped.

Population: 2020 Census residents of the blocks whose internal point lies inside the district (like cities), so it
approximates the district's resident population, not its enrolment.

`uv run python -m election_atlas.ingest.school_districts [--states IL,CA]`.
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import defaultdict

from election_atlas import boundaries
from election_atlas.db import connect

from . import geom
from .common import Run, Source
from .crosswalk import block_attributes
from .places import _assign_blocks
from .tiger import TIGER_BASE, TIGER_YEAR, download
from .us import STATES

LICENSE = "Public domain (U.S. Census Bureau)"
ATTR = "Source: U.S. Census Bureau, TIGER/Line Shapefiles"
SQM_PER_SQMI = 2589988.11
VINTAGE = f"TIGER/Line {TIGER_YEAR} (school year 2025-26)"
TYPES = {   # file code -> (level, label, source, lea column)
    "unsd": ("school_district_unified", "unified", "UNSDLEA"),
    "elsd": ("school_district_elementary", "elementary", "ELSDLEA"),
    "scsd": ("school_district_secondary", "secondary", "SCSDLEA"),
}
LEVELS = tuple(v[0] for v in TYPES.values())
NOT_DEFINED = "School District Not Defined"


def _source(code: str) -> Source:
    level, label, _ = TYPES[code]
    return Source(f"us-census-tiger{TIGER_YEAR}-{code}", f"{label.capitalize()} school districts (TIGER/Line {TIGER_YEAR} {code.upper()})",
                  "U.S. Census Bureau", f"{TIGER_BASE}/{code.upper()}/", LICENSE, VINTAGE, 365, attribution=ATTR,
                  notes=f"{label.capitalize()} school districts as reported by the states. extra.leaid is the NCES id "
                        "(the same digits as the GEOID); fictitious districts (extra.fictitious) have none. Population "
                        "is 2020 Census residents of blocks whose internal point lies inside the district.")


def grade_label(lo: str | None, hi: str | None) -> str | None:
    """'KG','08' -> 'KG-8'; '09','12' -> '9-12'."""
    def one(g):
        g = (g or "").strip()
        return g.lstrip("0") or g if g.isdigit() else g
    lo, hi = one(lo), one(hi)
    return f"{lo}-{hi}" if lo and hi else (lo or hi or None)


def _rows(code: str, layer, fips: str, usps: str, sname: str, src: Source):
    level, label, lea_col = TYPES[code]
    ids, geoms, rows = [], [], []
    skipped = 0
    for a, g in zip(layer.attrs, layer.geoms):
        if a["NAME"] == NOT_DEFINED or g is None or g.is_empty:
            skipped += 1
            continue
        gid = f"us:{level}:{a['GEOID']}"
        fictitious = a.get("FUNCSTAT") == "F"
        ids.append(gid)
        geoms.append(g)
        rows.append({
            "id": gid, "country": "US", "level": level, "code": a["GEOID"], "name": a["NAME"],
            "full_name": f"{a['NAME']}, {sname}", "parent_id": f"us:state:{fips}", "region": usps,
            "land_sqmi": round(float(a.get("ALAND") or 0) / SQM_PER_SQMI, 3),
            "lat": round(float(a["INTPTLAT"]), 7), "lon": round(float(a["INTPTLON"]), 7),
            "source_id": src.id, "vintage": src.vintage,
            "extra": {"type": label, "geoid": a["GEOID"], "leaid": None if fictitious else a["GEOID"],
                      "lea_code": a.get(lea_col), "lowest_grade": a.get("LOGRADE"), "highest_grade": a.get("HIGRADE"),
                      "grades": grade_label(a.get("LOGRADE"), a.get("HIGRADE")), "mtfcc": a.get("MTFCC"),
                      "funcstat": a.get("FUNCSTAT"), "sdtyp": a.get("SDTYP"), "fictitious": fictitious,
                      "water_sqmi": round(float(a.get("AWATER") or 0) / SQM_PER_SQMI, 3)},
        })
    return ids, geoms, rows, skipped


def _state(conn: sqlite3.Connection, code: str, fips: str, usps: str, sname: str, src: Source, battrs: dict | None) -> tuple[int, int]:
    path = download(f"{TIGER_BASE}/{code.upper()}/tl_{TIGER_YEAR}_{fips}_{code}.zip", code)
    if path is None:
        return 0, 0
    ids, geoms, rows, skipped = _rows(code, geom.read_file(path), fips, usps, sname, src)
    if battrs is not None and geoms:
        where = _assign_blocks(geoms, ids, battrs)
        pop: dict[str, int] = defaultdict(int)
        for block, gid in where.items():
            pop[gid] += battrs[block][0]
        for r in rows:
            r["population"] = pop.get(r["id"], 0)
    run = Run.__new__(Run)   # reuse the upsert logic without a refresh_log entry per state
    run.conn, run.source, run.rows = conn, src, 0
    run.upsert(rows)
    boundaries.store(conn, list(zip(ids, geoms)), src.id)
    # A district the state no longer reports (merged, renamed) goes away with its shape.
    level = TYPES[code][0]
    have = {r[0] for r in conn.execute("SELECT id FROM geographies WHERE level = ? AND region = ?", (level, usps))}
    gone = sorted(have - set(ids))
    for k in range(0, len(gone), 900):
        chunk = gone[k:k + 900]
        conn.execute(f"DELETE FROM geographies WHERE id IN ({','.join('?' * len(chunk))})", chunk)
    conn.commit()
    return len(rows), skipped


def run(conn: sqlite3.Connection, only: list[str] | None = None, population: bool = True) -> None:
    srcs = {code: _source(code) for code in TYPES}
    runs = {code: Run(conn, s).__enter__() for code, s in srcs.items()}
    totals = dict.fromkeys(TYPES, 0)
    failed = []
    try:
        for fips, (usps, sname) in STATES.items():
            if only and usps not in only:
                continue
            try:
                battrs = block_attributes(fips) if population else None
                line = []
                for code in TYPES:
                    n, skipped = _state(conn, code, fips, usps, sname, srcs[code], battrs)
                    totals[code] += n
                    runs[code].hash(f"{fips}:{code}:{n}".encode())
                    if n:
                        line.append(f"{n} {TYPES[code][1]}" + (f" (+{skipped} undefined skipped)" if skipped else ""))
                print(f"    {usps}: " + ", ".join(line))
            except Exception as e:   # one state's failure doesn't lose the others
                conn.rollback()
                failed.append(usps)
                print(f"    {usps}: FAILED {type(e).__name__}: {str(e)[:200]}")
        for code in TYPES:
            runs[code].rows = totals[code]
    finally:
        exc = (RuntimeError, RuntimeError(f"failed: {', '.join(failed)}"), None) if failed else (None, None, None)
        for r in runs.values():
            r.__exit__(*exc)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--states", help="Comma-separated USPS codes (default: all)")
    p.add_argument("--no-population", action="store_true", help="skip the 2020-block population count")
    a = p.parse_args()
    c = connect()
    run(c, a.states.upper().split(",") if a.states else None, population=not a.no_population)
    from election_atlas.db import rebuild_fts
    rebuild_fts(c)
