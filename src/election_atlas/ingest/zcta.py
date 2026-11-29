"""ZIP Code Tabulation Areas (2020 Census ZCTA5): rows, boundaries, and population-weighted links to precincts,
counties, towns and districts.

ZCTAs are the Census Bureau's generalized areal approximation of USPS ZIP Code service areas, built from 2020
blocks. They are NOT USPS ZIP Codes: PO-box-only and single-building ZIPs have no ZCTA, and USPS routes change
monthly while ZCTAs are fixed for the decade. Shapes: TIGER/Line 2020 `tl_2020_us_zcta520` (public domain).
Links: the 2020 ZCTA-to-block relationship file, joined to the same block assignments `crosswalk.py` uses (current
precincts, 2020 VTDs, counties, towns, 120th Congress and 2026 legislative plans), weighted by 2020 block
population. `geo_links.weight` on a `us:zcta:*` row is the share of the ZCTA's 2020 population inside the other
unit (by land area when the ZCTA has no residents).

Run after `links` (it reuses the precinct assignments): `uv run python -m election_atlas.ingest zcta`. Re-ingesting
a state's precincts drops that state's ZCTA-to-precinct links (precinct ids change), so re-run this afterwards.
"""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from collections import defaultdict

import numpy as np
import pyogrio
import shapely

from election_atlas import boundaries

from .common import CACHE, Run, Source, fetch
from .crosswalk import DISTRICT_FILES, _apply_plans, _state_assignments, block_attributes
from .us import STATES

LICENSE = "Public domain (U.S. Census Bureau)"
ATTR = "Source: U.S. Census Bureau, TIGER/Line Shapefiles and 2020 Census relationship files"
SHAPES_URL = "https://www2.census.gov/geo/tiger/TIGER2020/ZCTA520/tl_2020_us_zcta520.zip"
REL_URL = "https://www2.census.gov/geo/docs/maps-data/data/rel2020/zcta520/tab20_zcta520_tabblock20_natl.txt"
SHAPES_ZIP = "tl_2020_us_zcta520.zip"
REL_FILE = "tab20_zcta520_tabblock20_natl.txt"
SPLIT_DIR = CACHE / "zcta520-blocks"
SHP_DIR = CACHE / "zcta520-shp"
UNIT_LEVELS = ("precinct", "county", "county_subdivision")
MIN_WEIGHT = 0.0005
MIN_LAND = 0.005      # also link units holding >= 0.5% of a ZCTA's land even with no residents (weight then ~0)
NOTE = ("ZCTAs approximate USPS ZIP Codes: they are built from 2020 Census blocks by the Census Bureau, fixed for "
        "the decade, and leave out PO-box-only and single-building ZIPs. A mailing address's ZIP can differ from "
        "the ZCTA its location falls in.")

SRC_ROWS = Source("us-census-tiger2020-zcta520", "ZIP Code Tabulation Areas (TIGER/Line 2020 ZCTA5)",
                  "U.S. Census Bureau", SHAPES_URL, LICENSE, "2020 Census", 365, attribution=ATTR, notes=NOTE)
SRC_LINKS = Source("us-census-zcta520-block-links",
                   "ZCTA to precinct/county/town/district links (2020 ZCTA-to-block relationship file, 2020 "
                   "population; 120th Congress and 2026 legislative plans)", "U.S. Census Bureau", REL_URL, LICENSE,
                   "ZCTAs and blocks: 2020; districts: plans in force 2026-11-03", 365, attribution=ATTR,
                   notes="weight = share of the ZCTA's 2020 population inside the linked unit (land share when the "
                         "ZCTA has no residents). Units holding at least 0.5% of the ZCTA's land are linked even "
                         "when no residents live in that part (weight 0). " + NOTE)


def _path(name: str, url: str):
    p = CACHE / name
    if not p.exists():
        if fetch(url, cache_name=name, max_age_days=3650) is None:
            raise RuntimeError(f"Could not download {url}")
    return p


def _split_relationship() -> None:
    """National ZCTA-block file -> per-state 'block,zcta,land_part,land_block' files (once)."""
    if (SPLIT_DIR / ".done").exists():
        return
    src = _path(REL_FILE, REL_URL)
    SPLIT_DIR.mkdir(parents=True, exist_ok=True)
    handles: dict[str, io.TextIOWrapper] = {}
    with open(src, encoding="utf-8-sig") as f:
        header = next(f).rstrip("\n").split("|")
        iz, ib = header.index("GEOID_ZCTA5_20"), header.index("GEOID_TABBLOCK_20")
        ip, il = header.index("AREALAND_PART"), header.index("AREALAND_TABBLOCK_20")
        for line in f:
            r = line.rstrip("\n").split("|")
            if not r[iz]:
                continue   # block in no ZCTA (water, unpopulated land outside any ZIP)
            st = r[ib][:2]
            if st not in handles:
                handles[st] = open(SPLIT_DIR / f"{st}.csv", "w")
            handles[st].write(f"{r[ib]},{r[iz]},{r[ip] or 0},{r[il] or 0}\n")
    for h in handles.values():
        h.close()
    (SPLIT_DIR / ".done").write_text("ok")


def _block_zctas(fips: str) -> dict[str, list[tuple[str, float]]]:
    """block GEOID -> [(zcta, share of the block's land in it)] for one state."""
    out: dict[str, list[tuple[str, float]]] = defaultdict(list)
    path = SPLIT_DIR / f"{fips}.csv"
    if not path.exists():
        return out
    rows: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    with open(path) as f:
        for line in f:
            b, z, part, land = line.rstrip("\n").split(",")
            rows[b].append((z, int(part), int(land)))
    for b, parts in rows.items():
        total = sum(p for _, p, _ in parts)
        for z, p, _ in parts:
            out[b].append((z, p / total if total else 1 / len(parts)))
    return out


def _shapefile() -> str:
    """Unzip the national shapefile once (attribute-filtered reads on a zipped .shp re-inflate it each time)."""
    shp = SHP_DIR / "tl_2020_us_zcta520.shp"
    if not shp.exists():
        SHP_DIR.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(_path(SHAPES_ZIP, SHAPES_URL)) as z:
            z.extractall(SHP_DIR)
    return str(shp)


def _read(shp: str, where: str | None = None, geometry: bool = True):
    meta, _, wkb, fields = pyogrio.raw.read(shp, where=where, read_geometry=geometry, force_2d=True)
    names = list(meta["fields"])
    attrs = [dict(zip(names, (v.item() if hasattr(v, "item") else v for v in row))) for row in zip(*fields)]
    geoms = shapely.make_valid(shapely.from_wkb(wkb, on_invalid="fix")) if geometry else None
    return attrs, geoms   # TIGER is NAD83 (EPSG:4269): used as WGS84, like every other TIGER layer here


def _current_towns(conn: sqlite3.Connection, usps: str) -> dict[str, tuple[str, str]]:
    """5-digit town (cousub) code -> (current town id, current county id). Connecticut's 2020 blocks carry the old
    counties abolished in 2022; town codes were kept when towns moved to planning regions."""
    return {r[0][-5:]: (r[1], r[2]) for r in conn.execute(
        "SELECT code, id, parent_id FROM geographies WHERE level='county_subdivision' AND region=?", (usps,))}


def _repair_units(a: dict[str, str], known: set[str], towns: dict[str, tuple[str, str]]) -> None:
    """Point a block's county and town at current ids when its 2020 ones no longer exist (CT)."""
    if a.get("county") in known:
        return
    town = a.get("county_subdivision")
    if town and town[-5:] in towns:
        a["county_subdivision"], a["county"] = towns[town[-5:]]


def _pairs(conn: sqlite3.Connection, wanted: set[str] | None):
    """Population and land per ZCTA, per (ZCTA, state) and per (ZCTA, unit), from every state's 2020 blocks."""
    zpop: dict[str, float] = defaultdict(float)
    zland: dict[str, float] = defaultdict(float)
    pair_pop: dict[tuple[str, str], float] = defaultdict(float)
    pair_land: dict[tuple[str, str], float] = defaultdict(float)
    st_pop: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    st_land: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    known = {r[0] for r in conn.execute("SELECT id FROM geographies WHERE country='US' AND level IN "
                                        "('county', 'county_subdivision')")}
    for fips, (usps, _) in STATES.items():
        bz = _block_zctas(fips)
        if not bz or (wanted is not None and not any(z in wanted for ps in bz.values() for z, _ in ps)):
            continue
        assign = _state_assignments(fips, usps, conn)
        _apply_plans(conn, fips, usps, assign)
        battrs = block_attributes(fips)
        towns = _current_towns(conn, usps)
        for block, parts in bz.items():
            pop, land = battrs.get(block, (0, 0, 0, 0))[:2]
            a = assign.get(block, {})
            _repair_units(a, known, towns)
            units = [a[lvl] for lvl in (*UNIT_LEVELS, *DISTRICT_FILES) if lvl in a]
            for z, share in parts:
                if wanted is not None and z not in wanted:
                    continue
                p, la = pop * share, land * share
                zpop[z] += p
                zland[z] += la
                st_pop[z][fips] += p
                st_land[z][fips] += la
                for u in units:
                    pair_pop[(z, u)] += p
                    pair_land[(z, u)] += la
        print(f"    {usps}: {len(bz):,} blocks in ZCTAs")
    return zpop, zland, pair_pop, pair_land, st_pop, st_land


def run(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    _split_relationship()
    shp = _shapefile()
    info = {a["ZCTA5CE20"]: a for a in _read(shp, geometry=False)[0]}
    wanted: set[str] | None = None
    if only:   # ZCTAs touching the requested states (their blocks in other states are counted too)
        wanted = set()
        for fips, (usps, _) in STATES.items():
            if usps in only:
                wanted |= {z for parts in _block_zctas(fips).values() for z, _ in parts}
    zpop, zland, pair_pop, pair_land, st_pop, st_land = _pairs(conn, wanted)

    # Rows (primary state = most 2020 population, else most land) and shapes.
    county_names = dict(conn.execute("SELECT id, full_name FROM geographies WHERE level='county'"))
    top_county: dict[str, str] = {}
    best: dict[str, float] = {}
    for (z, u), p in pair_pop.items():
        if u.startswith("us:county:"):
            score = p + pair_land[(z, u)] * 1e-12
            if score > best.get(z, -1):
                best[z], top_county[z] = score, u
    rows = []
    for z in sorted(zland.keys() | zpop.keys()):
        a = info.get(z)
        if not a:
            continue
        states = st_pop[z] if zpop[z] > 0 else st_land[z]
        if not states:
            continue
        fips = max(states, key=states.get)
        usps, sname = STATES[fips]
        county = top_county.get(z)
        # Every other state the ZCTA has people or land in (map clipping uses each one's land mask).
        other = sorted({STATES[f][0] for f in (st_pop[z].keys() | st_land[z].keys())
                        if f != fips and (st_pop[z].get(f, 0) > 0 or st_land[z].get(f, 0) > 0)})
        rows.append({
            "id": f"us:zcta:{z}", "country": "US", "level": "zcta", "code": z, "name": z,
            "full_name": f"ZIP Code Tabulation Area {z} ({county_names.get(county) or sname})",
            "parent_id": f"us:state:{fips}", "region": usps,
            "land_sqmi": round(float(a["ALAND20"] or 0) / 2589988.11, 3),
            "lat": round(float(a["INTPTLAT20"]), 7), "lon": round(float(a["INTPTLON20"]), 7),
            "population": round(zpop[z]), "source_id": SRC_ROWS.id, "vintage": SRC_ROWS.vintage,
            "extra": {"approximates": f"USPS ZIP Code {z}", "primary_county": county,
                      **({"also_in": other} if other else {})},
        })
    ids = {r["id"] for r in rows}
    with Run(conn, SRC_ROWS) as run:
        run.hash(json.dumps([(r["id"], r["population"]) for r in rows]).encode())
        run.upsert(rows)
        conn.commit()
        # Batched by 2-digit ZIP prefix (neighbours, mostly one state); each batch's outer edges stay
        # unsimplified so batches still meet exactly.
        stored = 0
        for pre in sorted({z[8:10] for z in ids}):
            a2, g2 = _read(shp, where=f"ZCTA5CE20 LIKE '{pre}%'")
            items = [(f"us:zcta:{a['ZCTA5CE20']}", g) for a, g in zip(a2, g2) if f"us:zcta:{a['ZCTA5CE20']}" in ids]
            stored += boundaries.store(conn, items, SRC_ROWS.id, simplify_boundary=False)
            conn.commit()
        print(f"    {stored:,} ZCTA shapes")

    # Links.
    known = {r[0] for r in conn.execute("SELECT id FROM geographies WHERE country='US'")}
    with Run(conn, SRC_LINKS) as run:
        order = sorted(ids)
        for k in range(0, len(order), 900):
            chunk = order[k:k + 900]
            conn.execute(f"DELETE FROM geo_links WHERE from_id IN ({','.join('?' * len(chunk))})", chunk)
        links = []
        for (z, u), p in pair_pop.items():
            zid = f"us:zcta:{z}"
            if zid not in ids or u not in known:
                continue
            w = p / zpop[z] if zpop[z] > 0 else (pair_land[(z, u)] / zland[z] if zland[z] else 0)
            land_share = pair_land[(z, u)] / zland[z] if zland[z] else 0
            if w >= MIN_WEIGHT or land_share >= MIN_LAND:
                links.append((zid, u, "within" if w >= 0.9995 else "overlaps", round(w, 4), SRC_LINKS.id))
        links.sort()
        run.hash(json.dumps(links).encode())
        conn.executemany("INSERT OR REPLACE INTO geo_links VALUES (?,?,?,?,?)", links)
        run.rows = len(links)


def summary(conn: sqlite3.Connection, z: str) -> dict:
    """Debug helper: a ZCTA's row and links."""
    row = conn.execute("SELECT * FROM geographies WHERE id = ?", (f"us:zcta:{z}",)).fetchone()
    links = conn.execute("SELECT to_id, weight FROM geo_links WHERE from_id = ? ORDER BY weight DESC",
                         (f"us:zcta:{z}",)).fetchall()
    return {"row": dict(row) if row else None, "links": [tuple(r) for r in links],
            "extra": json.loads(row["extra"]) if row and row["extra"] else None}
