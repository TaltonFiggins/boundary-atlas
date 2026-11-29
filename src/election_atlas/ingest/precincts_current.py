"""Current precincts from official statewide sources (registry: precinct_sources.json).

Where a state publishes current precinct boundaries, they become the `precinct` level for that state and the
2020 Census VTDs are kept as `vtd_2020` for historical joins. Each 2020 block's internal point is assigned to a
current precinct polygon; the crosswalk then uses that assignment for population and district links.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections import Counter, defaultdict
from importlib import resources

import numpy as np
import shapely

from . import geom
from election_atlas import boundaries
from .common import CACHE, Run, Source
from .crosswalk import block_attributes
from .us import STATES, USPS_TO_FIPS

ASSIGN_DIR = CACHE / "precinct_assign"


def registry(kind: str = "precinct") -> list[dict]:
    data = json.loads(resources.files("election_atlas.ingest").joinpath("precinct_sources.json").read_text())
    return [s for s in data["sources"] if s["kind"] == kind]


def usable(s: dict) -> bool:
    return bool(s.get("available") and s.get("http_verified") and s.get("download_url")
                and s.get("commercial_ok") != "no" and s.get("format") not in ("none", "other", "csv_block_assignment")
                and not s.get("skip"))


def covered_states() -> set[str]:
    return {s["jurisdiction"] for s in registry() if usable(s) and s["country"] == "US"}


def _slug(v: object) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(v).strip()).strip("_") or "x"


def ingest_state(conn: sqlite3.Connection, s: dict) -> None:
    usps = s["jurisdiction"]
    fips = USPS_TO_FIPS[usps]
    sname = STATES[fips][1]
    src = Source(f"us-precincts-{usps.lower()}", f"{sname} precincts", s.get("publisher") or "",
                 s.get("dataset_page") or s["download_url"], s.get("license") or "unclear",
                 s.get("vintage") or "", 90,
                 notes=f"Commercial use: {s.get('commercial_ok')}. {s.get('notes') or ''}".strip()[:900])
    with Run(conn, src) as run:
        layer = geom.load(s)
        run.hash(json.dumps([len(layer), s["download_url"]]).encode())
        codes, layer = geom.keyed(layer, s.get("id_fields"), bool(s.get("dissolve")), s.get("id_pattern"),
                                 s.get("id_fallback"))
        ids = [f"us:precinct:{fips}-{_slug(c)}" for c in codes]
        blocks = block_attributes(fips)
        bids = list(blocks)
        lat = np.array([blocks[b][2] for b in bids])
        lon = np.array([blocks[b][3] for b in bids])
        idx = geom.assign_points(layer, lat, lon)
        # Blocks more than ~1 km from every precinct (islands, offshore blocks): nearest precinct, so every block
        # (and every resident) belongs to one precinct and state totals reconcile.
        far = np.flatnonzero(idx < 0)
        if len(far):
            valid = np.flatnonzero([g is not None and not g.is_empty for g in layer.geoms])
            near = shapely.STRtree(layer.geoms[valid]).query_nearest(shapely.points(lon[far], lat[far]),
                                                                     all_matches=False)
            idx[far[near[0]]] = valid[near[1]]
        # Write the block -> precinct assignment for the crosswalk.
        ASSIGN_DIR.mkdir(parents=True, exist_ok=True)
        counties: dict[int, Counter] = defaultdict(Counter)
        land: Counter = Counter()
        with open(ASSIGN_DIR / f"{fips}.csv", "w", newline="") as f:
            w = csv.writer(f)
            for b, i in zip(bids, idx):
                if i >= 0:
                    w.writerow([b, ids[i]])
                    counties[i][b[:5]] += blocks[b][0] or 1
                    land[i] += blocks[b][1]
        unassigned = int((idx < 0).sum())
        # Precincts too small to contain any block's internal point: take the county of the nearest block.
        reps = shapely.point_on_surface(layer.geoms)
        orphans = [i for i in range(len(layer)) if not counties[i] and reps[i] is not None and not reps[i].is_empty]
        if orphans:
            tree = shapely.STRtree(shapely.points(lon, lat))
            near = tree.query_nearest(reps[orphans], all_matches=False)[1]
            for i, j in zip(orphans, near):
                counties[i][bids[j][:5]] += 0
        known_counties = dict(conn.execute("SELECT id, name FROM geographies WHERE level='county' AND region=?", (usps,)))
        # Demote 2020 VTDs for this state, then replace current precincts.
        conn.execute("DELETE FROM geo_links WHERE from_id IN (SELECT id FROM geographies WHERE region=? AND level IN ('precinct','vtd_2020'))", (usps,))
        conn.execute("DELETE FROM geo_links WHERE to_id IN (SELECT id FROM geographies WHERE region=? AND level IN ('precinct','vtd_2020'))", (usps,))  # ZCTA links: re-run `ingest zcta`
        conn.execute("DELETE FROM geographies WHERE region=? AND level='precinct' AND source_id=?", (usps, src.id))
        conn.execute("DELETE FROM geographies WHERE region=? AND level='precinct' AND source_id='us-census-vtd-2020' "
                     "AND replace(id, 'us:precinct:', 'us:vtd_2020:') IN (SELECT id FROM geographies WHERE level='vtd_2020')", (usps,))
        conn.execute("UPDATE geographies SET level='vtd_2020', id=replace(id, 'us:precinct:', 'us:vtd_2020:') "
                     "WHERE region=? AND level='precinct' AND source_id='us-census-vtd-2020'", (usps,))
        nf = s.get("name_field")
        rows = []
        for i, (a, code, gid) in enumerate(zip(layer.attrs, codes, ids)):
            county = counties[i].most_common(1)[0][0] if counties[i] else None
            parent = f"us:county:{county}" if county and f"us:county:{county}" in known_counties else f"us:state:{fips}"
            name = str(a.get(nf)).strip() if nf and a.get(nf) not in (None, "") else code
            pt = reps[i]
            rows.append({
                "id": gid, "country": "US", "level": "precinct", "code": code, "name": name,
                "full_name": f"{name}, {known_counties[parent]}, {sname}" if parent in known_counties else f"{name}, {sname}",
                "parent_id": parent, "region": usps,
                "land_sqmi": round(land[i] / 2589988.11, 4) if land[i] else None,
                "lat": round(pt.y, 7) if pt is not None and not pt.is_empty else None,
                "lon": round(pt.x, 7) if pt is not None and not pt.is_empty else None,
                "extra": {k: (v if isinstance(v, (str, int, float, bool)) else str(v)) for k, v in a.items()
                          if v not in (None, "") and not k.lower().startswith("shape")}
                         | {"blocks_assigned": sum(counties[i].values()) > 0},
            })
        run.upsert(rows)
        boundaries.store(conn, zip(ids, layer.geoms), src.id)
        print(f"    {usps}: {len(rows):,} precincts ({s.get('vintage')}); {unassigned:,} of {len(bids):,} blocks unassigned")


def run_all(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    for s in registry():
        if s["country"] != "US" or not usable(s) or (only and s["jurisdiction"] not in only):
            continue
        try:
            ingest_state(conn, s)
        except Exception as e:  # one bad state shouldn't stop the rest; Run already logged it
            print(f"    {s['jurisdiction']}: FAILED {type(e).__name__}: {e}")
