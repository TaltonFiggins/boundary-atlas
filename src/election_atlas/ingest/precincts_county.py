"""Current precincts assembled county by county (registry: county_precinct_sources.json).

For states with no statewide file. Each county source's polygons are matched only against that county's 2020
blocks. A county counts as covered when its source places at least COVERAGE of the county's 2020 population; in
covered counties the source's precincts become `precinct` rows and the 2020 VTDs move to `vtd_2020`. Counties
without a usable source keep their 2020 VTDs as `precinct`, so every block still belongs to exactly one precinct.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections import Counter, defaultdict
from importlib import resources

import numpy as np
import shapely

from . import geom
from election_atlas import boundaries
from .common import Run, Source
from .crosswalk import block_attributes
from .precincts_current import ASSIGN_DIR, _slug, usable
from .us import STATES, USPS_TO_FIPS

COVERAGE = 0.9         # share of a unit's population a source must place (allowing ~1 km snapping)...
COVERAGE_EXACT = 0.95  # ...and the share that must fall strictly inside its polygons (rejects lacy/partial layers)
ROAD_GAP = 0.0003      # ~30 m: some county files are parcel mosaics with road-width gaps; fill them when storing


def registry() -> list[dict]:
    path = resources.files("election_atlas.ingest").joinpath("county_precinct_sources.json")
    if not path.is_file():
        return []
    return json.loads(path.read_text())["sources"]


def _usable(s: dict) -> bool:
    return usable({**s, "format": s.get("format")}) and bool(s.get("id_fields"))


def hybrid_states() -> set[str]:
    return {s["state"] for s in registry() if _usable(s)}


def covered_counties(usps: str) -> set[str]:
    path = ASSIGN_DIR / f"{USPS_TO_FIPS[usps]}.counties.json"
    return set(json.loads(path.read_text())) if path.exists() else set()


TOWN_STATES = {"CT", "ME"}  # elections run by towns: coverage is judged per town (county subdivision)


def _baf(fips: str, usps: str, suffix: str) -> dict[str, str]:
    """block -> '<fips><COUNTYFP><code>' from the 2020 block assignment file (VTD or MCD)."""
    import io
    import zipfile
    from .common import fetch
    from .crosswalk import BAF
    raw = fetch(BAF.format(fips=fips, usps=usps), cache_name=f"baf20_{fips}.zip", max_age_days=365)
    out = {}
    if not raw:
        return out
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        member = next((n for n in z.namelist() if n.endswith(suffix)), None)
        if member:
            for r in csv.DictReader(io.TextIOWrapper(z.open(member), "utf-8"), delimiter="|"):
                code = (r.get("DISTRICT") or r.get("COUSUBFP") or "").strip()
                if code and code.strip("Z"):
                    out[r["BLOCKID"]] = f"{fips}{r['COUNTYFP']}{code}"
    return out


def _unit_shapes(conn: sqlite3.Connection, units: set[str], town_mode: bool, town_counties: dict[str, list[str]]):
    """Union of the stored boundaries of counties (or CT/ME towns, every county piece of a split town), prepared;
    None if they aren't loaded."""
    ids = [f"us:county_subdivision:{c}{u[2:]}" for u in units if town_mode and len(u) == 7
           for c in town_counties.get(u, [])] + [f"us:county:{u}" for u in units if not (town_mode and len(u) == 7)]
    shapes = list(boundaries.load(conn, ids).values())
    if not shapes:
        return None
    try:
        area = shapely.coverage_union_all(np.array(shapes, dtype=object))
    except Exception:
        area = shapely.union_all(np.array(shapes, dtype=object))
    shapely.prepare(area)
    return area


CLOSE = 0.00016   # ~15 m: morphological close for parcel-mosaic precincts (fills road strips inside them)


def _close(g):
    """Close road-width strips inside a precinct drawn as a mosaic of pieces (buffer out ~15 m, back in). The
    overlap this creates with neighbours across a road is resolved by the coverage cleaning in store()."""
    if g is None or g.is_empty:
        return g
    try:
        c = shapely.buffer(shapely.buffer(g, CLOSE, quad_segs=2), -CLOSE, quad_segs=2)
        return boundaries.polygonal(shapely.union(shapely.make_valid(g), c)) or g
    except Exception:
        return g


def _clip_to_units(conn: sqlite3.Connection, geoms: list, covered: set[str], scopes: list[str], town_mode: bool,
                   town_counties: dict[str, list[str]]) -> list:
    """Intersect each shape with its own county/town (scoped files) or with the union of covered units (broad
    files), so overlaps between neighbouring counties' files are settled by the county line. A shape keeps its
    original geometry only if clipping would remove all of it or the unit shapes aren't loaded (run `shapes` first)."""
    if not geoms:
        return geoms
    areas = {"": _unit_shapes(conn, covered, town_mode, town_counties)}
    for sc in set(scopes) - {""}:
        areas[sc] = _unit_shapes(conn, {sc}, town_mode, town_counties) if sc in covered else None
    if areas[""] is None:
        print("    (unit boundaries not loaded; current precincts stored unclipped)")
        return geoms
    out = []
    for g, sc in zip(geoms, scopes):
        area = areas.get(sc) or areas[""]
        if g is None or area.contains(g):
            out.append(g)
            continue
        try:
            c = boundaries.polygonal(shapely.intersection(shapely.make_valid(g), area))
        except Exception:
            c = None
        out.append(c if c is not None else g)
    return out


def ingest_state(conn: sqlite3.Connection, usps: str, sources: list[dict]) -> None:
    fips = USPS_TO_FIPS[usps]
    sname = STATES[fips][1]
    blocks = block_attributes(fips)
    bids = np.array(list(blocks))
    bcounty = np.array([b[:5] for b in bids])
    lat = np.array([blocks[b][2] for b in bids])
    lon = np.array([blocks[b][3] for b in bids])
    pop = np.array([blocks[b][0] for b in bids])
    town_mode = usps in TOWN_STATES
    if town_mode:
        mcd = _baf(fips, usps, "_MCD.txt")  # '<fips><old county><cousub>'
        bunit = np.array([fips + mcd[b][5:] if b in mcd else b[:5] for b in bids])  # '<fips><cousub>'
        # Town -> current county (CT moved to planning regions; cousub codes kept).
        # A town split across counties (e.g. Maine's Indian Island reservation) maps to its largest piece.
        town_counties: dict[str, list[str]] = defaultdict(list)
        for code, _ in conn.execute("SELECT code, COALESCE(land_sqmi, 0) FROM geographies WHERE level='county_subdivision' "
                                    "AND region=? ORDER BY 2 DESC", (usps,)):
            town_counties[code[:2] + code[5:]].append(code[:5])
        town_county = {u: cs[0] for u, cs in town_counties.items()}
    else:
        bunit = bcounty
        town_county = {}
        town_counties = {}
    unit_pop = Counter()
    for u, p in zip(bunit, pop):
        unit_pop[u] += int(p)
    known_counties = dict(conn.execute("SELECT id, name FROM geographies WHERE level='county' AND region=?", (usps,)))

    # Pass 1: load every source and let it claim the unclaimed blocks in its scope (narrowest sources first).
    loaded = []   # (n, s, src, tag, keys, layer, error)
    claim: dict[int, tuple[int, int]] = {}   # block index -> (source n, polygon index)
    exact: set[int] = set()                  # blocks whose internal point is strictly inside the claiming polygon
    touched: dict[int, set] = defaultdict(set)
    scopes: dict[int, str] = {}
    for n, s in enumerate(sources):
        cf = (s.get("county_fips") or "").strip()
        town = (s.get("town") or "").strip()  # 10-digit county subdivision code (town states)
        scope = (fips + town[5:]) if town else (cf if len(cf) == 5 and not town_mode else "")
        tag = town[5:] if town else (cf[2:] if len(cf) == 5 else f"s{n}")
        label = s.get("county_name") or sname
        src = Source(f"us-precincts-{usps.lower()}-{tag}", f"{label}, {usps} precincts"[:200],
                     s.get("publisher") or "", s.get("dataset_page") or s["download_url"], s.get("license") or "unclear",
                     s.get("vintage") or "", 90,
                     notes=f"Commercial use: {s.get('commercial_ok')}. {s.get('notes') or ''}".strip()[:900])
        try:
            entry = {**s, "jurisdiction": f"{usps}{tag}", "kind": "precinct"}
            keys, layer = geom.keyed(geom.load(entry), s.get("id_fields"), bool(s.get("dissolve")), s.get("id_pattern"),
                                      s.get("id_fallback"))
            loaded.append((n, s, src, tag, keys, layer, None))
            scopes[n] = scope
        except Exception as e:
            loaded.append((n, s, src, tag, None, None, e))
    # Claim in two rounds so a broad source's ~1 km snapping can't take blocks that another source's polygons
    # actually contain: first every source claims the blocks strictly inside its polygons, then the leftovers snap.
    for snap in (0.0, 0.01):
        for n, s, src, tag, keys, layer, err in loaded:
            if err is not None:
                continue
            mask = (bunit == scopes[n]) if scopes[n] else np.ones(len(bids), bool)
            free = np.flatnonzero(mask)
            free = free[[k not in claim for k in free]] if len(free) else free
            if not len(free):
                continue
            idx = geom.assign_points(layer, lat[free], lon[free], max_snap_deg=snap)
            for k, i in zip(free[idx >= 0], idx[idx >= 0]):
                claim[int(k)] = (n, int(i))
                touched[n].add(bunit[k])
                if not snap:
                    exact.add(int(k))

    # A unit (county, or town in CT/ME) is current when its sources together place >= COVERAGE of its population.
    placed, placed_exact = Counter(), Counter()
    for k in claim:
        placed[bunit[k]] += int(pop[k])
        if k in exact:
            placed_exact[bunit[k]] += int(pop[k])
    # The strictly-inside test only applies where a 2020 VTD fallback exists: a unit with no VTDs (much of Maine)
    # would otherwise be left with no precinct at all.
    vtd = _baf(fips, usps, "_VTD.txt")
    vtd_pop = Counter()
    for b, u, p in zip(bids, bunit, pop):
        if b in vtd:
            vtd_pop[u] += int(p)
    covered = {u for u, p in placed.items() if unit_pop[u] and p / unit_pop[u] >= COVERAGE
               and (placed_exact[u] / unit_pop[u] >= COVERAGE_EXACT or vtd_pop[u] < 0.5 * unit_pop[u])}
    covered |= {u for u in {bunit[k] for k in claim} if unit_pop[u] == 0}
    claim = {k: v for k, v in claim.items() if bunit[k] in covered}
    # A covered unit with its own (county- or town-scoped) source belongs to that source alone: drop broader sources'
    # claims there (e.g. Maine's statewide town polygons under Brunswick's ward file); those blocks gap-fill below.
    narrow = {scopes[n] for k, (n, _) in claim.items() if scopes.get(n)} & covered
    claim = {k: v for k, v in claim.items() if scopes.get(v[0]) or bunit[k] not in narrow}
    # Blocks of covered units that fell in gaps: nearest polygon among that unit's sources.
    by_unit_src: dict[str, set[int]] = defaultdict(set)
    for k, (n, _) in claim.items():
        by_unit_src[bunit[k]].add(n)
    layers = {n: layer for n, _, _, _, _, layer, err in loaded if err is None}
    gaps = defaultdict(list)
    for k in np.flatnonzero(np.isin(bunit, list(covered))):
        if int(k) not in claim:
            gaps[bunit[k]].append(int(k))
    for u, ks in gaps.items():
        best = None
        for n in by_unit_src[u]:
            lyr = layers[n]
            valid = np.flatnonzero([g is not None and not g.is_empty for g in lyr.geoms])
            pts = shapely.points(lon[ks], lat[ks])
            near = shapely.STRtree(lyr.geoms[valid]).query_nearest(pts, all_matches=False, return_distance=True)
            (pi, gi), dist = near
            cand = {int(ks[a]): (dist[j], n, int(valid[gi[j]])) for j, a in enumerate(pi)}
            best = cand if best is None else {k: min(best[k], cand[k]) for k in best}
        for k, (_, n, i) in (best or {}).items():
            claim[k] = (n, i)

    # Pass 2: write rows for polygons that hold blocks of covered units.
    tree = None
    assignment: dict[str, str] = {}
    rows: list[dict] = []
    row_geoms: list = []
    blockless: list[bool] = []   # polygon kept without any 2020 block (tiny or unpopulated)
    broad: list[bool] = []       # from a statewide / multi-county file (not scoped to one county or town)
    row_scope: list[str] = []    # the county/town a scoped file covers ('' for broad files)
    mosaic: list[bool] = []      # from a parcel-mosaic file (precincts drawn as many pieces split by road gaps)
    # Some town files are parcel mosaics: each precinct is dozens of pieces separated by ~25-30 m road strips.
    mosaic_src = {n: bool(layer is not None and len(layer) and
                          np.mean(shapely.get_num_geometries(layer.geoms)) > 10)
                  for n, _, _, _, _, layer, err in loaded if err is None}
    report = []
    members: dict[int, dict[int, Counter]] = defaultdict(lambda: defaultdict(Counter))
    land: dict[int, Counter] = defaultdict(Counter)
    by_src: dict[int, list[int]] = defaultdict(list)
    for k, (n, i) in claim.items():
        by_src[n].append(k)
        b = bids[k]
        members[n][i][town_county.get(bunit[k], bcounty[k])] += int(pop[k]) or 1
        land[n][i] += blocks[b][1]
    for n, s, src, tag, keys, layer, err in loaded:
        label = s.get("county_name") or sname
        try:
            with Run(conn, src) as run:
                if err is not None:
                    raise err
                run.hash(json.dumps([len(layer), s["download_url"]]).encode())
                counties = members[n]
                if not counties:
                    best = max(((placed[u] / unit_pop[u], placed_exact[u] / unit_pop[u]) for u in touched[n]
                                if unit_pop[u]), default=(0, 0))
                    report.append(f"{label}: best unit {best[0]:.0%} placed, {best[1]:.0%} strictly inside "
                                  f"(with other sources); skipped")
                    continue
                ids = [f"us:precinct:{fips}-{tag}-{_slug(k)}" for k in keys]
                reps = shapely.point_on_surface(layer.geoms)
                # Polygons holding no block point: keep them only if the nearest block is in a unit this source
                # covers (drops neighbouring-county features some files include).
                mine = {bunit[k] for k in by_src[n]}
                orphans = [i for i in range(len(layer)) if i not in counties and reps[i] is not None and not reps[i].is_empty]
                if orphans:
                    if tree is None:
                        tree = shapely.STRtree(shapely.points(lon, lat))
                    near = tree.query_nearest(reps[orphans], all_matches=False)[1]
                    for i, j in zip(orphans, near):
                        # ...and that block isn't another source's (a statewide town polygon under ward sources).
                        if bunit[j] in mine and claim.get(int(j), (n,))[0] == n:
                            counties[i][town_county.get(bunit[j], bcounty[j])] += 0
                nf = s.get("name_field")
                prefix = s.get("name_prefix")
                out = []
                for i, (a, key, gid) in enumerate(zip(layer.attrs, keys, ids)):
                    if i not in counties:
                        continue  # outside the covered units
                    county = counties[i].most_common(1)[0][0]
                    parent = f"us:county:{county}" if f"us:county:{county}" in known_counties else f"us:state:{fips}"
                    name = str(a.get(nf)).strip() if nf and a.get(nf) not in (None, "") else key
                    if prefix and not name.lower().startswith(prefix.lower()):
                        name = f"{prefix} {name}"
                    pt = reps[i]
                    out.append({
                        "source_id": src.id, "vintage": s.get("vintage") or "", "id": gid, "country": "US", "level": "precinct", "code": key, "name": name,
                        "full_name": f"{name}, {known_counties.get(parent, sname)}, {sname}" if parent in known_counties else f"{name}, {sname}",
                        "parent_id": parent, "region": usps,
                        "land_sqmi": round(land[n][i] / 2589988.11, 4) if land[n][i] else None,
                        "lat": round(pt.y, 7) if pt is not None and not pt.is_empty else None,
                        "lon": round(pt.x, 7) if pt is not None and not pt.is_empty else None,
                        "extra": {kk: (v if isinstance(v, (str, int, float, bool)) else str(v)) for kk, v in a.items()
                                  if v not in (None, "") and v == v and not kk.lower().startswith("shape")},
                    })
                    row_geoms.append(layer.geoms[i])
                    blockless.append(sum(counties[i].values()) == 0)
                    broad.append(not scopes.get(n))
                    row_scope.append(scopes.get(n) or "")
                    mosaic.append(mosaic_src.get(n, False))
                for k in by_src[n]:
                    assignment[bids[k]] = ids[claim[k][1]]
                rows.extend(out)
                run.rows = len(out)
                report.append(f"{label}: {len(out)} precincts")
        except Exception as e:
            report.append(f"{label}: FAILED {type(e).__name__}: {str(e)[:150]}")

    # Broad-file polygons must not cover units that have their own file (Maine's statewide town polygon for Brunswick
    # under Brunswick's ward file): cut those units out; a polygon left with almost nothing is dropped and its blocks
    # go to the nearest remaining precinct.
    if rows and any(broad) and narrow:
        nunits = _unit_shapes(conn, narrow, town_mode, town_counties)
        if nunits is not None:
            gone = set()
            for i, is_broad in enumerate(broad):
                g = row_geoms[i]
                if not is_broad or g is None or g.is_empty or not nunits.intersects(g):
                    continue
                rest = boundaries.polygonal(shapely.difference(shapely.make_valid(g), nunits))
                if rest is None or rest.area < 0.01 * g.area:
                    gone.add(i)
                else:
                    row_geoms[i] = rest
            if gone:
                gone_ids = {rows[i]["id"] for i in gone}
                keep = [i for i in range(len(rows)) if i not in gone]
                ktree = shapely.STRtree(np.array([row_geoms[i] for i in keep], dtype=object))
                moved = [b for b, pid in assignment.items() if pid in gone_ids]
                if moved:
                    pos = {b: k for k, b in enumerate(bids)}
                    ks = np.array([pos[b] for b in moved])
                    near = ktree.query_nearest(shapely.points(lon[ks], lat[ks]), all_matches=False)
                    for a_, j in zip(near[0], near[1]):
                        assignment[moved[a_]] = rows[keep[j]]["id"]
                report.append(f"dropped {len(gone)} broad-file polygon(s) inside units with their own file")
                rows = [rows[i] for i in keep]
                row_geoms = [row_geoms[i] for i in keep]
                blockless = [blockless[i] for i in keep]
                broad = [broad[i] for i in keep]
                row_scope = [row_scope[i] for i in keep]
                mosaic = [mosaic[i] for i in keep]

    # Blockless polygons that mostly duplicate another precinct (a second copy of the same precinct from a broader
    # file) would make point lookups return two precincts: drop them.
    if rows and any(blockless):
        full = [i for i, bl in enumerate(blockless) if not bl]
        ftree = shapely.STRtree(np.array([row_geoms[i] for i in full], dtype=object))
        drop = set()
        for i, bl in enumerate(blockless):
            g = row_geoms[i]
            if not bl or g is None or g.is_empty or g.area == 0:
                continue
            cand = [full[j] for j in ftree.query(g, predicate="intersects")]
            covered_area = sum(shapely.intersection(g, row_geoms[j]).area for j in cand)
            if covered_area > 0.5 * g.area:
                drop.add(i)
        if drop:
            report.append(f"dropped {len(drop)} blockless polygon(s) duplicating other precincts")
            rows = [r for i, r in enumerate(rows) if i not in drop]
            row_geoms = [g for i, g in enumerate(row_geoms) if i not in drop]
            blockless = [x for i, x in enumerate(blockless) if i not in drop]
            row_scope = [x for i, x in enumerate(row_scope) if i not in drop]
            mosaic = [x for i, x in enumerate(mosaic) if i not in drop]

    # Blockless polygons (unpopulated townships, islands) got the county of the nearest block, which can be across a
    # county line: use the county holding most of the shape instead.
    if rows and any(blockless):
        cshapes = boundaries.load(conn, list(known_counties))
        if cshapes:
            ckeys = list(cshapes)
            ctree = shapely.STRtree(np.array([cshapes[c] for c in ckeys], dtype=object))
            for i, bl in enumerate(blockless):
                g = row_geoms[i]
                if not bl or g is None or g.is_empty:
                    continue
                best = max(((shapely.intersection(g, cshapes[ckeys[j]]).area, ckeys[j])
                            for j in ctree.query(g, predicate="intersects")), default=(0, None))[1]
                if best and best != rows[i]["parent_id"]:
                    rows[i]["parent_id"] = best
                    rows[i]["full_name"] = f"{rows[i]['name']}, {known_counties[best]}, {sname}"

    # 2020 VTDs: demote those mostly inside covered units; the rest stay as `precinct`.
    vtot, vcov = Counter(), Counter()
    for b, u, p in zip(bids, bunit, pop):
        v = vtd.get(b)
        if v:
            vtot[v] += int(p) + 1
            if u in covered:
                vcov[v] += int(p) + 1
    demote = {v for v in vtot if vcov[v] / vtot[v] > 0.5}
    # Uncovered blocks whose VTD is demoted go to the nearest current precinct.
    stray = [k for k, b in enumerate(bids) if b not in assignment and vtd.get(b) in demote]
    if stray and rows:
        rtree = shapely.STRtree(np.array(row_geoms, dtype=object))
        near = rtree.query_nearest(shapely.points(lon[stray], lat[stray]), all_matches=False)
        for k, j in zip(np.array(stray)[near[0]], near[1]):
            assignment[bids[k]] = rows[j]["id"]

    conn.execute("DELETE FROM geo_links WHERE from_id IN (SELECT id FROM geographies WHERE region=? AND level IN ('precinct','vtd_2020'))", (usps,))
    conn.execute("DELETE FROM geo_links WHERE to_id IN (SELECT id FROM geographies WHERE region=? AND level IN ('precinct','vtd_2020'))", (usps,))  # ZCTA links: re-run `ingest zcta`
    conn.execute("DELETE FROM geographies WHERE region=? AND level='precinct' AND source_id LIKE ?", (usps, f"us-precincts-{usps.lower()}-%"))
    conn.execute("DELETE FROM geographies WHERE region=? AND level='precinct' AND source_id='us-census-vtd-2020' "
                 "AND replace(id, 'us:precinct:', 'us:vtd_2020:') IN (SELECT id FROM geographies WHERE level='vtd_2020')", (usps,))
    conn.execute("UPDATE geographies SET level='precinct', id=replace(id, 'us:vtd_2020:', 'us:precinct:') WHERE region=? AND level='vtd_2020'", (usps,))
    conn.executemany("UPDATE geographies SET level='vtd_2020', id=replace(id, 'us:precinct:', 'us:vtd_2020:') "
                     "WHERE id=? AND source_id='us-census-vtd-2020'", [(f"us:precinct:{v}",) for v in demote])
    # 2020 VTDs whose 2020 county no longer exists (CT's old counties, replaced by planning regions in 2022) get
    # the current county holding most of their population.
    vcounty: dict[str, Counter] = defaultdict(Counter)
    for b, u, c, p in zip(bids, bunit, bcounty, pop):
        v = vtd.get(b)
        if v:
            vcounty[v][town_county.get(u, c)] += int(p) + 1
    reparent = []
    for v, cs in vcounty.items():
        parent = f"us:county:{cs.most_common(1)[0][0]}"
        if parent in known_counties:
            reparent += [(parent, f"{known_counties[parent]}, {sname}", f"us:{lvl}:{v}") for lvl in ("precinct", "vtd_2020")]
    conn.executemany("UPDATE geographies SET parent_id=?, full_name=name || ', ' || ? "
                     "WHERE id=? AND source_id='us-census-vtd-2020' AND parent_id NOT IN "
                     "(SELECT id FROM geographies WHERE level='county')", reparent)
    with Run(conn, Source(f"us-precincts-{usps.lower()}-assembled", f"{sname} precincts assembled from local sources",
                          "Election Atlas", "county_precinct_sources.json", "see per-county sources", "mixed", 90,
                          notes=f"{len(covered)} of {len(unit_pop)} {'towns' if town_mode else 'counties'} current; rest are 2020 Census VTDs.")) as run:
        run.hash(json.dumps(sorted(covered)).encode())
        run.upsert(rows)
        # Trim each current precinct to the covered counties/towns, so it can't overlap the 2020 VTDs kept next door
        # (source files often extend past their county line). Edges with those VTDs (a separate batch) stay
        # unsimplified on both sides.
        geoms_out = [_close(g) if m else g for g, m in zip(row_geoms, mosaic)]
        boundaries.store(conn, ((r["id"], g) for r, g in zip(rows, _clip_to_units(conn, geoms_out, covered, row_scope,
                                                                                town_mode, town_counties))),
                         run.source.id, simplify_boundary=False, gap_width=ROAD_GAP)
    ASSIGN_DIR.mkdir(parents=True, exist_ok=True)
    with open(ASSIGN_DIR / f"{fips}.csv", "w", newline="") as f:
        csv.writer(f).writerows(assignment.items())
    (ASSIGN_DIR / f"{fips}.counties.json").write_text(json.dumps(sorted(covered)))
    pop_cov = sum(unit_pop[u] for u in covered) / max(sum(unit_pop.values()), 1)
    print(f"    {usps}: {len(rows):,} current precincts in {len(covered)}/{len(unit_pop)} {'towns' if town_mode else 'counties'} "
          f"({pop_cov:.0%} of population); {len(demote):,} 2020 VTDs retired, {len(vtot) - len(demote):,} kept; {len(stray)} stray blocks")
    for line in report:
        print(f"      {line}")


def run_all(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    by_state: dict[str, list[dict]] = defaultdict(list)
    for s in registry():
        if _usable(s) and (not only or s["state"] in only):
            by_state[s["state"]].append(s)
    for usps, sources in sorted(by_state.items()):
        # Narrowest first (town, then county, then multi-county), so broader sources only fill gaps.
        sources.sort(key=lambda s: (not s.get("town"), len((s.get("county_fips") or "").strip()) != 5))
        ingest_state(conn, usps, sources)
