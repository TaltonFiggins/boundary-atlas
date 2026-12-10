"""Tribal areas: Census American Indian, Alaska Native and Native Hawaiian (AIANNH) areas.

Source: TIGER/Line 2026 AIANNH (public domain; published October 2026), 867 areas. One level, `tribal_area`.
The names are the Census file's own: `name` is its NAMELSAD ('Navajo Nation Reservation', 'Cherokee OTSA',
'Hawaiian Home Land'), so a reservation and its off-reservation trust land, which share a base name, stay apart.
Codes: `code` is the Census GEOID, the 4-digit AIANNH code plus 'R' (the reservation or statistical area itself) or
'T' (off-reservation trust land), e.g. us:tribal_area:2430R; extra.aiannhce is the 4-digit code alone.

Reservations and statistical areas are told apart three ways, all kept in `extra`:
  legal_or_statistical  'legal' (Census FUNCSTAT A or N: a reservation, trust land, state reservation, Hawaiian Home
                        Land, or a joint-use area with legal status) or 'statistical' (FUNCSTAT S: Alaska Native
                        village, Oklahoma tribal, state-designated and tribal-designated statistical areas, and
                        statistical joint-use areas). Statistical areas are drawn for Census tabulation and carry no
                        government authority;
  area_type             what the Census Bureau's feature code (MTFCC) means, in words;
  mtfcc, classfp, comptyp, funcstat   the raw Census codes.

These areas can overlap (a joint-use area covers two reservations; a statistical area can sit over trust land), so
each type of area is cleaned and simplified as its own layer and a point can be in several.

Tribal areas have no state: `region` and `parent_id` are the state holding the largest share of the area, extra.states
lists every state it touches, and `geo_links` run tribal_area -> county with weight = share of the AREA'S LAND AREA
inside the county (computed on the stored, ~10 m simplified shapes: an approximation, not a legal description).
Population: 2020 Census residents of the blocks inside.

`uv run python -m election_atlas.ingest.tribal_areas` (after counties exist in the atlas).
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import defaultdict

import numpy as np
import shapely
from pyproj import Transformer

from election_atlas import boundaries
from election_atlas.db import connect

from . import geom
from .common import Run, Source
from .tiger import TIGER_BASE, TIGER_YEAR, block_population, download
from .us import STATES, USPS_TO_FIPS

LICENSE = "Public domain (U.S. Census Bureau)"
ATTR = "Source: U.S. Census Bureau, TIGER/Line Shapefiles"
SQM_PER_SQMI = 2589988.11
MIN_WEIGHT = 0.001
AREA_TYPE = {   # MTFCC -> (what it is, legal or statistical)
    "G2101": "Federally recognized American Indian reservation or state reservation",
    "G2102": "Off-reservation trust land",
    "G2120": "Hawaiian Home Land",
    "G2130": "Alaska Native village statistical area",
    "G2140": "Oklahoma tribal statistical area",
    "G2150": "State-designated tribal statistical area",
    "G2160": "Tribal designated statistical area",
    "G2170": "American Indian joint-use area",
}
SRC_ROWS = Source(f"us-census-tiger{TIGER_YEAR}-aiannh", f"American Indian, Alaska Native and Native Hawaiian areas (TIGER/Line {TIGER_YEAR} AIANNH)",
                  "U.S. Census Bureau", f"{TIGER_BASE}/AIANNH/", LICENSE, f"TIGER/Line {TIGER_YEAR}", 365, attribution=ATTR,
                  notes="Legal areas (reservations, off-reservation trust land, Hawaiian Home Lands) and statistical "
                        "areas (Alaska Native village, Oklahoma tribal, state-designated and tribal-designated "
                        "statistical areas), told apart by extra.legal_or_statistical. Census boundaries for "
                        "tabulation: not an authority on tribal jurisdiction. Population: 2020 Census blocks inside.")
SRC_LINKS = Source(f"us-census-tiger{TIGER_YEAR}-aiannh-county-links", "Tribal area to county overlap (share of the area's land)",
                   "U.S. Census Bureau", f"{TIGER_BASE}/AIANNH/", LICENSE, f"TIGER/Line {TIGER_YEAR}", 365, attribution=ATTR,
                   notes="weight = share of the tribal area's land inside the county, computed from ~10 m simplified "
                         "shapes (approximate).")


def run(conn: sqlite3.Connection, population: bool = True) -> None:
    path = download(f"{TIGER_BASE}/AIANNH/tl_{TIGER_YEAR}_us_aiannh.zip", "aiannh")
    layer = geom.read_file(path)
    ids, geoms, attrs = [], [], []
    for a, g in zip(layer.attrs, layer.geoms):
        if g is not None and not g.is_empty:
            ids.append(f"us:tribal_area:{a['GEOID']}")
            geoms.append(g)
            attrs.append(a)
    pop = block_population(ids, geoms) if population else {}
    # Which counties each area touches, by area, on an equal-area projection.
    cty = conn.execute("SELECT id, region FROM geographies WHERE country = 'US' AND level = 'county'").fetchall()
    shapes = boundaries.load(conn, [c["id"] for c in cty])
    cids = list(shapes)
    region_of = {c["id"]: c["region"] for c in cty}
    tf = Transformer.from_crs(4326, 6933, always_xy=True)
    def proj(g):
        return shapely.transform(g, lambda xy: np.column_stack(tf.transform(xy[:, 0], xy[:, 1])))
    ctree = shapely.STRtree(np.array([shapes[c] for c in cids], dtype=object))
    share: dict[str, dict[str, float]] = {}
    for gid, g in zip(ids, geoms):
        gp, total = None, 0.0
        out: dict[str, float] = {}
        for k in ctree.query(g, predicate="intersects"):
            if gp is None:
                gp = proj(g)
                total = gp.area
            if not total:
                break
            inter = gp.intersection(proj(shapes[cids[k]])).area
            if inter / total >= MIN_WEIGHT:
                out[cids[k]] = min(inter / total, 1.0)
        share[gid] = out
    rows = []
    for gid, g, a in zip(ids, geoms, attrs):
        by_state: dict[str, float] = defaultdict(float)
        for cid, w in share[gid].items():
            by_state[region_of[cid]] += w
        states = sorted(by_state, key=lambda s: -by_state[s])
        region = states[0] if states else None
        mtfcc = a["MTFCC"]
        fun = a.get("FUNCSTAT")
        rows.append({
            "id": gid, "country": "US", "level": "tribal_area", "code": a["GEOID"], "name": a["NAMELSAD"],
            "full_name": f"{a['NAMELSAD']}" + (f", {', '.join(STATES[USPS_TO_FIPS[s]][1] for s in states)}" if states else ""),
            "parent_id": f"us:state:{USPS_TO_FIPS[region]}" if region else None, "region": region,
            "land_sqmi": round(float(a.get("ALAND") or 0) / SQM_PER_SQMI, 3),
            "lat": round(float(a["INTPTLAT"]), 7), "lon": round(float(a["INTPTLON"]), 7),
            "population": pop.get(gid), "source_id": SRC_ROWS.id, "vintage": SRC_ROWS.vintage,
            "extra": {"aiannhce": a["AIANNHCE"], "base_name": a["NAME"], "legal_or_statistical":
                      "statistical" if fun == "S" else "legal", "area_type": AREA_TYPE.get(mtfcc, mtfcc),
                      "mtfcc": mtfcc, "classfp": a.get("CLASSFP"), "comptyp": a.get("COMPTYP"), "funcstat": fun,
                      "lsad": a.get("LSAD"), "states": states,
                      "water_sqmi": round(float(a.get("AWATER") or 0) / SQM_PER_SQMI, 3)},
        })
    links = [(gid, cid, "within" if w >= 0.9995 else "overlaps", round(w, 4), SRC_LINKS.id)
             for gid, d in share.items() for cid, w in sorted(d.items(), key=lambda kv: -kv[1])]
    legal = sum(1 for r in rows if r["extra"]["legal_or_statistical"] == "legal")   # before upsert JSON-encodes extra
    with Run(conn, SRC_ROWS) as rr, Run(conn, SRC_LINKS) as lr:
        rr.upsert(rows)
        # Overlapping areas can't be one coverage: clean and simplify each Census feature type on its own.
        by_type: dict[str, list] = defaultdict(list)
        for gid, g, a in zip(ids, geoms, attrs):
            by_type[a["MTFCC"]].append((gid, g))
        for items in by_type.values():
            boundaries.store(conn, items, SRC_ROWS.id)
        conn.execute("DELETE FROM geo_links WHERE source_id = ?", (SRC_LINKS.id,))
        for (gid,) in conn.execute("SELECT id FROM geographies WHERE level = 'tribal_area'").fetchall():
            if gid not in set(ids):
                conn.execute("DELETE FROM geographies WHERE id = ?", (gid,))
        conn.executemany("INSERT OR REPLACE INTO geo_links VALUES (?,?,?,?,?)", links)
        lr.rows = len(links)
        rr.hash(path.read_bytes())
        lr.hash(repr(links).encode())
    print(f"    {len(rows)} areas ({legal} legal, {len(rows) - legal} statistical), {len(links):,} county links")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--no-population", action="store_true")
    a = p.parse_args()
    c = connect()
    run(c, population=not a.no_population)
    from election_atlas.db import rebuild_fts
    rebuild_fts(c)
