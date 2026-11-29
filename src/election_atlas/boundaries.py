"""Polygon boundaries: how they're cleaned, simplified and stored, and how the server reads them back.

Shapes serve two jobs: drawing dashboard maps and point-in-polygon lookups. Each source layer is stored as a batch:
  1. every feature is made valid and polygon-only, and parts sharing an id are unioned;
  2. the batch is cleaned as a polygonal coverage (overlaps resolved, slivers < GAP_WIDTH filled, shared edges made
     identical) and simplified as a coverage to ~10 m, so neighbouring shapes keep exactly matching edges;
  3. coordinates are snapped to a 1e-5 degree grid (~1 m) with a validity-preserving snap, and rings are oriented
     per RFC 7946 (exterior counter-clockwise).
Anything that fails a batch step falls back to per-shape processing; one bad shape is never dropped silently.
Stored as zlib-compressed GeoJSON geometry. A bounding-box R-tree backs point lookups; shapes crossing the
antimeridian (Alaska's Aleutians) get a second box. Land masks (shoreline outlines) trim water at display time.
"""

from __future__ import annotations

import sqlite3
import zlib
from collections.abc import Iterable

import numpy as np
import shapely

from election_atlas.db import now

STORE_TOLERANCE = 0.0001          # degrees, ~10 m
GRID = 1e-5                       # ~1 m
GAP_WIDTH = 0.00002               # fill source slivers narrower than ~2 m when cleaning a coverage
DETAIL = {"high": 0.0, "medium": 0.0005, "low": 0.002}   # extra query-time simplification (~0, 50 m, 200 m)


# ---------- geometry helpers ----------

def polygonal(g):
    """The polygon parts of a geometry (make_valid can return collections with stray lines/points)."""
    if g is None or g.is_empty:
        return None
    if g.geom_type in ("Polygon", "MultiPolygon"):
        return g
    polys = [p for part in shapely.get_parts(g) if part.geom_type in ("Polygon", "MultiPolygon")
             for p in shapely.get_parts(part)]
    if not polys:
        return None
    return polys[0] if len(polys) == 1 else shapely.multipolygons(polys)


def _valid(g):
    if g is None:
        return None
    try:
        return polygonal(g if g.is_valid else shapely.make_valid(g))
    except Exception:
        try:
            return polygonal(shapely.make_valid(g, method="structure", keep_collapsed=False))
        except Exception:
            return None


def snap(g):
    """Snap to the 1e-5 grid keeping the result valid; collapsed slivers are dropped. Falls back to the input
    (unsnapped) rather than losing the shape. Rings come out RFC 7946-oriented."""
    if g is None:
        return None
    out = None
    try:
        out = polygonal(shapely.set_precision(g, GRID))
    except Exception:
        out = None
    if out is None:
        out = _valid(g)
    if out is None:
        return None
    return shapely.orient_polygons(out, exterior_cw=False)


def _cut_nested(arr: np.ndarray, cov: np.ndarray) -> np.ndarray:
    """Shapes the cleaner merged away entirely (they sat inside another shape): restore each one and cut it out of
    the cleaned shapes it overlaps, so the outer shape gets a hole instead of a double cover."""
    gone = np.flatnonzero(shapely.is_empty(cov) | shapely.is_missing(cov))
    if not len(gone):
        return cov
    cov = cov.copy()
    keep = np.flatnonzero(~(shapely.is_empty(cov) | shapely.is_missing(cov)))
    tree = shapely.STRtree(cov[keep])
    for i in gone:
        cov[i] = arr[i]
        for j in keep[tree.query(arr[i], predicate="intersects")]:
            rest = polygonal(shapely.difference(cov[j], arr[i]))
            if rest is not None:
                cov[j] = rest
    return cov


def _drop_stray_slivers(arr: np.ndarray, cov: np.ndarray) -> np.ndarray:
    """Cleaning can hand a long, ~1 m wide sliver to a shape far from it. Drop parts that are hair-thin and don't
    touch the shape's original footprint."""
    out = cov.copy()
    for i, (orig, g) in enumerate(zip(arr, cov)):
        if g is None or g.geom_type != "MultiPolygon":
            continue
        near = shapely.buffer(orig, 0.0002)
        parts = [p for p in shapely.get_parts(g)
                 if p.intersects(near) or 2 * p.area / max(p.length, 1e-12) > GRID * 2]
        if 0 < len(parts) < len(shapely.get_parts(g)):
            out[i] = parts[0] if len(parts) == 1 else shapely.multipolygons(parts)
    return out


def simplify_batch(geoms: list, tolerance: float, *, simplify_boundary: bool = True, clean: bool = True,
                   gap_width: float = GAP_WIDTH) -> list:
    """Simplify a batch of valid polygonal geometries (None allowed) as one coverage when possible, so shared edges
    stay identical; shapes that still break the coverage after cleaning are simplified on their own. Output is
    snapped and oriented; never drops a non-None input."""
    idx = [i for i, g in enumerate(geoms) if g is not None and not g.is_empty]
    out = list(geoms)
    if not idx:
        return out
    arr = np.array([geoms[i] for i in idx], dtype=object)
    simplified = None
    if len(arr) > 1:
        try:
            cov = arr
            if clean:
                cov = shapely.coverage_clean(arr, gap_width=gap_width)
                cov = _drop_stray_slivers(arr, _cut_nested(arr, cov))
                if not shapely.coverage_is_valid(cov):
                    cov = _cut_nested(arr, shapely.coverage_clean(cov, gap_width=gap_width))
            ok = ~(shapely.is_empty(cov) | shapely.is_missing(cov))
            bad = ~shapely.is_empty(shapely.coverage_invalid_edges(cov)) & ok
            good = ok & ~bad
            simplified = np.where(ok, cov, arr)
            if tolerance:
                if good.sum() > 1 and shapely.coverage_is_valid(cov[good]):
                    simplified[good] = shapely.coverage_simplify(cov[good], tolerance,
                                                                 simplify_boundary=simplify_boundary)
                else:
                    good[:] = False
                rest = ~good
                if rest.any():
                    simplified[rest] = shapely.simplify(simplified[rest], tolerance, preserve_topology=True)
        except Exception:
            simplified = None
    if simplified is None:
        simplified = shapely.simplify(arr, tolerance, preserve_topology=True) if tolerance else arr
    for i, s, orig in zip(idx, simplified, arr):
        g = snap(s)
        out[i] = g if g is not None else snap(orig)
    return out


def encode(g) -> bytes:
    return zlib.compress(shapely.to_geojson(g).encode(), 6)


def decode(blob: bytes):
    return shapely.from_geojson(zlib.decompress(blob).decode())


def bboxes(g) -> tuple[tuple, tuple | None]:
    """Main bbox, plus a second one when the shape straddles the antimeridian (parts near both +180 and -180)."""
    minx, miny, maxx, maxy = g.bounds
    if maxx - minx <= 180:
        return (minx, miny, maxx, maxy), None
    parts = shapely.get_parts(g)
    west = [p for p in parts if p.centroid.x < 0]
    east = [p for p in parts if p.centroid.x >= 0]
    if not west or not east:
        return (minx, miny, maxx, maxy), None
    return (tuple(shapely.total_bounds(np.array(west, dtype=object))),
            tuple(shapely.total_bounds(np.array(east, dtype=object))))


# ---------- storage ----------

def store(conn: sqlite3.Connection, items: Iterable[tuple[str, object]], source_id: str, *,
          simplify_boundary: bool = True, gap_width: float = GAP_WIDTH) -> int:
    """Upsert boundaries for (geography id, geometry in EPSG:4326) pairs from ONE source layer (cleaned and
    simplified together as a coverage). Parts sharing an id are unioned. Ids not in `geographies` and shapes that
    cannot be repaired are skipped (and counted). Pass simplify_boundary=False when the batch borders shapes stored
    from another batch (e.g. county-assembled precincts next to 2020 VTDs), so the outer edges stay unsimplified on
    both sides. Does not commit. Returns the number stored."""
    groups: dict[str, list] = {}
    for gid, g in items:
        if g is not None and not g.is_empty:
            groups.setdefault(gid, []).append(g)
    if not groups:
        return 0
    known: set[str] = set()
    ids = list(groups)
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        known |= {r[0] for r in conn.execute(
            f"SELECT id FROM geographies WHERE id IN ({','.join('?' * len(chunk))})", chunk)}
    ids = [i for i in ids if i in known]
    merged, failed = [], 0
    for gid in ids:
        parts = [p for p in (_valid(x) for x in groups[gid]) if p is not None]
        g = None
        if parts:
            try:
                g = parts[0] if len(parts) == 1 else _valid(shapely.union_all(np.array(parts, dtype=object)))
            except Exception:
                g = _valid(shapely.multipolygons([q for p in parts for q in shapely.get_parts(p)]))
        merged.append(g)
        failed += g is None
    final = simplify_batch(merged, STORE_TOLERANCE, simplify_boundary=simplify_boundary, gap_width=gap_width)
    ts, rows = now(), []
    for gid, g in zip(ids, final):
        if g is None:
            continue
        (a, b) = bboxes(g)
        rows.append((gid, encode(g), *a, *(b or (None, None, None, None)),
                     int(shapely.get_num_coordinates(g)), source_id, ts))
    conn.executemany(
        """INSERT INTO boundaries (id, geom, minx, miny, maxx, maxy, minx2, miny2, maxx2, maxy2, vertices, source_id,
                                   updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET geom=excluded.geom, minx=excluded.minx, miny=excluded.miny,
             maxx=excluded.maxx, maxy=excluded.maxy, minx2=excluded.minx2, miny2=excluded.miny2,
             maxx2=excluded.maxx2, maxy2=excluded.maxy2, vertices=excluded.vertices, source_id=excluded.source_id,
             updated_at=CASE WHEN boundaries.geom = excluded.geom THEN boundaries.updated_at ELSE excluded.updated_at END""",
        rows)
    if failed:
        print(f"    boundaries: {failed} shape(s) could not be repaired and were skipped ({source_id})")
    return len(rows)  # the caller commits (inside an ingest Run, a failure rolls the shapes back with the rows)


def store_masks(conn: sqlite3.Connection, items: Iterable[tuple[str, object]], source_id: str) -> int:
    ts, rows = now(), []
    for region, g in items:
        g = _valid(g)
        g = snap(shapely.simplify(g, STORE_TOLERANCE, preserve_topology=True)) if g is not None else None
        if g is not None:
            rows.append((region, encode(g), source_id, ts))
    conn.executemany("INSERT OR REPLACE INTO land_masks (region, geom, source_id, updated_at) VALUES (?,?,?,?)", rows)
    return len(rows)


# ---------- reading ----------

def load(conn: sqlite3.Connection, ids: list[str]) -> dict[str, object]:
    out = {}
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        for gid, blob in conn.execute(
                f"SELECT id, geom FROM boundaries WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            out[gid] = decode(blob)
    return out


_MASK_CACHE: dict[tuple[str, float], object] = {}


def masks(conn: sqlite3.Connection, regions: list[str], tolerance: float = 0.0) -> dict[str, object]:
    """Land outlines for regions, simplified to the requested detail (so clipping doesn't add back more vertices
    than the shapes have) and prepared; cached per process."""
    out = {}
    for r in regions:
        key = (r, tolerance)
        if key not in _MASK_CACHE:
            row = conn.execute("SELECT geom FROM land_masks WHERE region = ?", (r,)).fetchone()
            if row is None:
                _MASK_CACHE[key] = None
            else:
                g = decode(row[0])
                if tolerance:
                    g = _valid(shapely.simplify(g, tolerance, preserve_topology=True)) or g
                shapely.prepare(g)
                _MASK_CACHE[key] = g
        if _MASK_CACHE[key] is not None:
            out[r] = _MASK_CACHE[key]
    return out


def simplify_set(geoms: list, detail: str, groups: list | None = None) -> list:
    """Query-time simplification of stored shapes. Each source's shapes are cleaned and simplified together as one
    coverage (outer edges too), so neighbours keep identical edges at every detail level."""
    tol = DETAIL[detail]
    if not tol or not geoms:
        return list(geoms)
    groups = groups or [None] * len(geoms)
    out = list(geoms)
    by: dict = {}
    for i, k in enumerate(groups):
        by.setdefault(k, []).append(i)
    for idx in by.values():
        res = simplify_batch([geoms[i] for i in idx], tol, simplify_boundary=True, clean=True)
        for i, g in zip(idx, res):
            out[i] = g
    return out


def _candidates(conn: sqlite3.Connection, minx: float, miny: float, maxx: float, maxy: float,
                levels: list[str] | None, regions: list[str] | None = None):
    sql = ("SELECT DISTINCT b.id, b.geom, g.level FROM boundaries_rtree r JOIN boundaries b ON b.rowid = r.rid >> 1 "
           "JOIN geographies g ON g.id = b.id WHERE r.minx <= ? AND r.maxx >= ? AND r.miny <= ? AND r.maxy >= ?")
    args: list = [maxx, minx, maxy, miny]
    if levels:
        sql += f" AND g.level IN ({','.join('?' * len(levels))})"
        args += levels
    if regions:
        sql += f" AND g.region IN ({','.join('?' * len(regions))})"
        args += regions
    return conn.execute(sql, args)


def locate(conn: sqlite3.Connection, lon: float, lat: float, levels: list[str] | None = None) -> list[str]:
    """Ids of geographies whose stored boundary contains the point (a point on an edge counts for both sides)."""
    return [gid for gid, blob, _ in _candidates(conn, lon, lat, lon, lat, levels)
            if shapely.intersects_xy(decode(blob), lon, lat)]


M_PER_DEG = 111_320.0


def nearest(conn: sqlite3.Connection, lon: float, lat: float, levels: list[str], within_m: float,
            regions: list[str] | None = None) -> dict[str, tuple]:
    """For each level, the closest shape within `within_m` metres (local equirectangular distance), optionally only
    in the given regions: {level: (id, metres)}."""
    k = max(np.cos(np.radians(lat)), 0.01)
    dlat, dlon = within_m / M_PER_DEG, within_m / (M_PER_DEG * k)
    pt = shapely.Point(lon * k, lat)
    best: dict[str, tuple] = {}
    for gid, blob, lvl in _candidates(conn, lon - dlon, lat - dlat, lon + dlon, lat + dlat, levels, regions):
        g = shapely.transform(decode(blob), lambda xy: xy * np.array([k, 1.0]))
        d = g.distance(pt) * M_PER_DEG
        if d <= within_m and (lvl not in best or d < best[lvl][1]):
            best[lvl] = (gid, d)
    return best
