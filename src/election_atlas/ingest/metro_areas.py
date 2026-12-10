"""Metro and micro areas: Census core-based statistical areas (CBSAs), with the counties that make them up.

Source: TIGER/Line 2026 CBSA (public domain; published October 2026). The shapes follow the OMB delineation of July 2023
(Bulletin 23-01): 393 metropolitan statistical areas (an urban core of 50,000 or more people) and 542 micropolitan
ones (10,000 to 49,999), 935 in all, each a union of whole counties. The Census Bureau's own delineation page lists the
July 2023 files as the newest; OMB has not published a later set.

One level, `metro_area`, with extra.kind = 'metropolitan' | 'micropolitan' (LSAD M1 / M2). The id code is the 5-digit
CBSA code ('us:metro_area:16980' = Chicago-Naperville-Elgin, IL-IN-WI). A metro can span states: region and parent are
the first state in its title (the principal city's state), extra.states lists them all, and county links tell exactly
which counties are in it.

Links: county -> metro_area, relation 'within', weight 1.0 (every member county is wholly inside; a county outside any
metro or micro area has no link). Membership comes from the county's internal point falling in the CBSA shape; CBSAs
are unions of counties, so this is exact (no county straddles a CBSA edge).

Population: 2020 Census residents of the blocks inside the area.

`uv run python -m election_atlas.ingest.metro_areas` (after counties exist in the atlas).
"""

from __future__ import annotations

import argparse
import sqlite3

import numpy as np
import shapely

from election_atlas import boundaries
from election_atlas.db import connect

from . import geom
from .common import Run, Source
from .tiger import TIGER_BASE, TIGER_YEAR, block_population, download
from .us import STATES, USPS_TO_FIPS

LICENSE = "Public domain (U.S. Census Bureau)"
ATTR = "Source: U.S. Census Bureau, TIGER/Line Shapefiles"
SQM_PER_SQMI = 2589988.11
KIND = {"M1": "metropolitan", "M2": "micropolitan"}
DELINEATION = "OMB Bulletin 23-01 (July 2023)"
SRC_ROWS = Source(f"us-census-tiger{TIGER_YEAR}-cbsa", f"Metro and micro areas (TIGER/Line {TIGER_YEAR} CBSA)",
                  "U.S. Census Bureau", f"{TIGER_BASE}/CBSA/", LICENSE,
                  f"TIGER/Line {TIGER_YEAR}; {DELINEATION} delineation", 365, attribution=ATTR,
                  notes="Core-based statistical areas: metropolitan (urban core of 50,000+) and micropolitan (10,000 to "
                        "49,999) areas, each a group of whole counties. Delineation: OMB Bulletin 23-01 (July 2023), "
                        "the newest the Census Bureau lists. Population is the 2020 Census count of blocks inside.")
SRC_LINKS = Source(f"us-census-tiger{TIGER_YEAR}-cbsa-county-links", "County to metro/micro area membership",
                   "U.S. Census Bureau", f"{TIGER_BASE}/CBSA/", LICENSE, f"TIGER/Line {TIGER_YEAR}; {DELINEATION}", 365,
                   attribution=ATTR, notes="weight is always 1.0: a CBSA is a union of whole counties.")


def _states_of(name: str) -> list[str]:
    """'Chicago-Naperville-Elgin, IL-IN-WI' -> ['IL', 'IN', 'WI']."""
    tail = name.rsplit(",", 1)[-1].strip() if "," in name else ""
    return [s for s in tail.split("-") if s in USPS_TO_FIPS]


def run(conn: sqlite3.Connection, population: bool = True) -> None:
    path = download(f"{TIGER_BASE}/CBSA/tl_{TIGER_YEAR}_us_cbsa.zip", "cbsa")
    layer = geom.read_file(path)
    ids, geoms, rows = [], [], []
    for a, g in zip(layer.attrs, layer.geoms):
        states = _states_of(a["NAME"])
        if not states or g is None or g.is_empty:
            continue
        gid = f"us:metro_area:{a['CBSAFP']}"
        ids.append(gid)
        geoms.append(g)
        rows.append({
            "id": gid, "country": "US", "level": "metro_area", "code": a["CBSAFP"], "name": a["NAME"],
            "full_name": a["NAMELSAD"], "parent_id": f"us:state:{USPS_TO_FIPS[states[0]]}", "region": states[0],
            "land_sqmi": round(float(a.get("ALAND") or 0) / SQM_PER_SQMI, 3),
            "lat": round(float(a["INTPTLAT"]), 7), "lon": round(float(a["INTPTLON"]), 7),
            "source_id": SRC_ROWS.id, "vintage": SRC_ROWS.vintage,
            "extra": {"kind": KIND.get(a["LSAD"], "metropolitan" if a.get("MEMI") == "1" else "micropolitan"),
                      "cbsa": a["CBSAFP"], "csa": a.get("CSAFP"), "lsad": a["LSAD"], "states": states,
                      "mtfcc": a.get("MTFCC"), "delineation": DELINEATION,
                      "water_sqmi": round(float(a.get("AWATER") or 0) / SQM_PER_SQMI, 3)},
        })
    if population:
        pop = block_population(ids, geoms)
        for r in rows:
            r["population"] = pop[r["id"]]
    counties = conn.execute("SELECT id, lat, lon FROM geographies WHERE country = 'US' AND level = 'county'").fetchall()
    tree = shapely.STRtree(np.array(geoms, dtype=object))
    ci, mi = tree.query(shapely.points(np.array([c["lon"] for c in counties]), np.array([c["lat"] for c in counties])),
                        predicate="intersects")
    seen: dict[str, str] = {}
    for c, m in zip(ci, mi):
        seen.setdefault(counties[c]["id"], ids[m])
    links = [(c, m, "within", 1.0, SRC_LINKS.id) for c, m in sorted(seen.items())]
    by_kind = {k: sum(1 for r in rows if r["extra"]["kind"] == k) for k in KIND.values()}   # before upsert JSON-encodes extra
    with Run(conn, SRC_ROWS) as rr, Run(conn, SRC_LINKS) as lr:
        rr.upsert(rows)
        boundaries.store(conn, list(zip(ids, geoms)), SRC_ROWS.id)
        conn.execute("DELETE FROM geo_links WHERE source_id = ?", (SRC_LINKS.id,))
        for (gid,) in conn.execute("SELECT id FROM geographies WHERE level = 'metro_area'").fetchall():
            if gid not in set(ids):   # a CBSA a later delineation drops
                conn.execute("DELETE FROM geographies WHERE id = ?", (gid,))
        conn.executemany("INSERT OR REPLACE INTO geo_links VALUES (?,?,?,?,?)", links)
        lr.rows = len(links)
        rr.hash(path.read_bytes())
        lr.hash(repr(links).encode())
    print(f"    {len(rows)} areas ({by_kind}), {len(links):,} county links")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--no-population", action="store_true")
    a = p.parse_args()
    c = connect()
    run(c, population=not a.no_population)
    from election_atlas.db import rebuild_fts
    rebuild_fts(c)
