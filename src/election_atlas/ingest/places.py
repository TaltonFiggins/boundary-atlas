"""Cities and towns: Census places (incorporated places and Census-designated places), with shapes and
population-weighted links to counties, districts and ZIP codes.

Source: TIGER/Line 2025 PLACE, one file per state (public domain). Incorporated places are cities, towns, villages
and boroughs with their own government; Census-designated places (CDPs) are named unincorporated communities
(Bethesda MD, Paradise NV). `extra.incorporated` tells them apart.

Population and links come from 2020 blocks: each block counts toward the place its internal point falls in (2025
boundaries, so recent annexations are approximate). Links:
  place -> county / congressional / state senate / state house district: weight = share of the place's 2020
           population inside that unit (like precinct and county links);
  zcta  -> place: weight = share of the ZIP's 2020 population living in that place.

Run after `links` and `zcta`: `uv run python -m election_atlas.ingest places [--states IL,CA]`.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

import numpy as np
import shapely

from election_atlas import boundaries

from . import geom
from .common import CACHE, Run, Source, fetch
from .crosswalk import DISTRICT_FILES, _state_assignments, block_attributes
from .us import STATES
from .zcta import _block_zctas, _split_relationship

URL = "https://www2.census.gov/geo/tiger/TIGER2025/PLACE/tl_2025_{fips}_place.zip"
LICENSE = "Public domain (U.S. Census Bureau)"
ATTR = "Source: U.S. Census Bureau, TIGER/Line Shapefiles"
MIN_WEIGHT = 0.0005
# LSAD codes -> what to call the place (TIGER NAMELSAD carries the same word, e.g. "Chicago city").
KIND = {"25": "city", "43": "town", "47": "village", "21": "borough", "53": "city and borough", "57": "CDP",
        "37": "municipality", "55": "comunidad", "62": "zona urbana", "00": "place"}

SRC_ROWS = Source("us-census-tiger2025-place", "Cities, towns and Census-designated places (TIGER/Line 2025 PLACE)",
                  "U.S. Census Bureau", URL.format(fips="{fips}"), LICENSE, "2025 (Jan 1, 2025)", 365, attribution=ATTR,
                  notes="Incorporated places (cities, towns, villages, boroughs) and Census-designated places (named "
                        "unincorporated communities; extra.incorporated = false). Population is the 2020 Census count "
                        "of blocks whose internal point lies inside the 2025 boundary.")
SRC_LINKS = Source("us-census-place-block-links", "City/town links to counties, districts and ZIP codes (2020 blocks)",
                   "U.S. Census Bureau", URL.format(fips="{fips}"), LICENSE,
                   "Places: 2025 boundaries; blocks: 2020; districts: plans in force 2026-11-03", 365, attribution=ATTR,
                   notes="place -> county/district weight: share of the place's 2020 population in the unit. "
                         "zcta -> place weight: share of the ZIP's 2020 population living in the place.")


def _layer(fips: str):
    name = f"shape_tl_2025_{fips}_place.zip"
    path = CACHE / name
    if not path.exists() and fetch(URL.format(fips=fips), cache_name=name, max_age_days=365) is None:
        return None
    return geom.read_file(path)


def _assign_blocks(geoms: list, ids: list[str], battrs: dict) -> dict[str, str]:
    """block GEOID -> place id, by the block's internal point (places don't overlap within a state)."""
    if not geoms:
        return {}
    tree = shapely.STRtree(np.array(geoms, dtype=object))
    bl = list(battrs)
    pts = shapely.points(np.array([battrs[b][3] for b in bl]), np.array([battrs[b][2] for b in bl]))
    pi, ti = tree.query(pts, predicate="intersects")
    out: dict[str, str] = {}
    for i, t in zip(pi, ti):
        out.setdefault(bl[i], ids[t])
    return out


def run(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    _split_relationship()
    zpop = dict(conn.execute("SELECT code, population FROM geographies WHERE level = 'zcta'"))
    known = {r[0] for r in conn.execute(
        "SELECT id FROM geographies WHERE country='US' AND level IN ('county', 'congressional_district', "
        "'state_senate_district', 'state_house_district', 'zcta')")}
    rows_run, links_run = Run(conn, SRC_ROWS).__enter__(), Run(conn, SRC_LINKS).__enter__()
    total_rows = total_links = 0
    failed = []
    try:
        for fips, (usps, sname) in STATES.items():
            if only and usps not in only:
                continue
            try:
                n_rows, n_links = _state(conn, fips, usps, sname, zpop, known)
            except Exception as e:   # one state's failure doesn't lose the others
                conn.rollback()
                failed.append(usps)
                print(f"    {usps}: FAILED {type(e).__name__}: {str(e)[:200]}")
                continue
            total_rows += n_rows
            total_links += n_links
            rows_run.hash(f"{fips}:{n_rows}".encode())
            links_run.hash(f"{fips}:{n_links}".encode())
            print(f"    {usps}: {n_rows:,} places, {n_links:,} links")
        rows_run.rows, links_run.rows = total_rows, total_links
    finally:
        exc = (RuntimeError, RuntimeError(f"failed: {', '.join(failed)}"), None) if failed else (None, None, None)
        rows_run.__exit__(*exc)
        links_run.__exit__(*exc)


def _state(conn, fips: str, usps: str, sname: str, zpop: dict, known: set) -> tuple[int, int]:
    layer = _layer(fips)
    if layer is None or not len(layer):
        return 0, 0
    ids, geoms, rows = [], [], []
    for a, g in zip(layer.attrs, layer.geoms):
        gid = f"us:place:{a['GEOID']}"
        ids.append(gid)
        geoms.append(g)
        classfp = str(a.get("CLASSFP") or "")
        rows.append({
            "id": gid, "country": "US", "level": "place", "code": a["GEOID"], "name": a["NAME"],
            "full_name": f"{a.get('NAMELSAD') or a['NAME']}, {sname}", "parent_id": f"us:state:{fips}", "region": usps,
            "land_sqmi": round(float(a.get("ALAND") or 0) / 2589988.11, 3),
            "lat": round(float(a["INTPTLAT"]), 7), "lon": round(float(a["INTPTLON"]), 7),
            "source_id": SRC_ROWS.id, "vintage": SRC_ROWS.vintage,
            "extra": {"kind": KIND.get(str(a.get("LSAD") or ""), "place"), "incorporated": classfp.startswith("C"),
                      "classfp": classfp, "funcstat": a.get("FUNCSTAT")},
        })
    battrs = block_attributes(fips)
    where = _assign_blocks(geoms, ids, battrs)
    assign = _state_assignments(fips, usps, conn)
    bz = _block_zctas(fips)
    pop: dict[str, int] = defaultdict(int)
    nblocks: dict[str, int] = defaultdict(int)
    pair: dict[tuple[str, str], float] = defaultdict(float)
    pair_blocks: dict[tuple[str, str], int] = defaultdict(int)
    zpair: dict[tuple[str, str], float] = defaultdict(float)
    for block, pid in where.items():
        p = battrs[block][0]
        pop[pid] += p
        nblocks[pid] += 1
        a = assign.get(block, {})
        for lvl in ("county", *DISTRICT_FILES):
            u = a.get(lvl)
            if u:
                pair[(pid, u)] += p
                pair_blocks[(pid, u)] += 1
        for z, share in bz.get(block, []):
            zpair[(z, pid)] += p * share
    for r in rows:
        r["population"] = pop.get(r["id"], 0)
    # Rows first (links and shapes need them), then shapes, then links.
    run = Run.__new__(Run)   # reuse the upsert logic without opening another refresh_log entry
    run.conn, run.source, run.rows = conn, SRC_ROWS, 0
    run.upsert(rows)
    boundaries.store(conn, list(zip(ids, geoms)), SRC_ROWS.id)
    place_ids = [r["id"] for r in rows]
    for k in range(0, len(place_ids), 900):
        chunk = place_ids[k:k + 900]
        q = ",".join("?" * len(chunk))
        conn.execute(f"DELETE FROM geo_links WHERE from_id IN ({q}) OR to_id IN ({q})", [*chunk, *chunk])
    links = []
    for (pid, u), p in pair.items():
        if u not in known:
            continue
        w = p / pop[pid] if pop[pid] else pair_blocks[(pid, u)] / nblocks[pid]
        if w >= MIN_WEIGHT:
            links.append((pid, u, "within" if w >= 0.9995 else "overlaps", round(w, 4), SRC_LINKS.id))
    for (z, pid), p in zpair.items():
        zid, zp = f"us:zcta:{z}", zpop.get(z) or 0
        if zid in known and zp > 0 and p / zp >= MIN_WEIGHT:
            w = min(p / zp, 1.0)
            links.append((zid, pid, "within" if w >= 0.9995 else "overlaps", round(w, 4), SRC_LINKS.id))
    conn.executemany("INSERT OR REPLACE INTO geo_links VALUES (?,?,?,?,?)", links)
    conn.commit()
    return len(rows), len(links)


def summary(conn: sqlite3.Connection, gid: str) -> dict:
    row = conn.execute("SELECT * FROM geographies WHERE id = ?", (gid,)).fetchone()
    links = conn.execute("SELECT to_id, weight FROM geo_links WHERE from_id = ? ORDER BY weight DESC", (gid,)).fetchall()
    return {"row": dict(row) if row else None, "links": [tuple(r) for r in links],
            "extra": json.loads(row["extra"]) if row and row["extra"] else None}
