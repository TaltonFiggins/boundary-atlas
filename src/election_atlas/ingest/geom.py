"""Read official boundary layers in whatever format a state ships, and assign points (2020 block internal points)
to polygons. Everything is returned in WGS84 (EPSG:4326)."""

from __future__ import annotations

import hashlib
import json
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pyogrio
import shapely
from pyproj import CRS, Transformer

from .common import CACHE, fetch


@dataclass
class Layer:
    attrs: list[dict]           # one dict of attributes per feature
    geoms: np.ndarray           # shapely geometries, EPSG:4326

    def __len__(self) -> int:
        return len(self.attrs)


def _to_wgs84(geoms: np.ndarray, crs: str | None) -> np.ndarray:
    if not crs:
        return geoms
    src = CRS.from_user_input(crs)
    if src.equals(CRS.from_epsg(4326)) or src.equals(CRS.from_epsg(4269)):
        return geoms
    tf = Transformer.from_crs(src, 4326, always_xy=True)
    return shapely.transform(geoms, lambda xy: np.column_stack(tf.transform(xy[:, 0], xy[:, 1])))


def read_file(path: str | Path, layer: str | int | None = None, member: str | None = None) -> Layer:
    """Shapefile zip, file geodatabase zip, GeoPackage, GeoJSON, KML/KMZ — anything GDAL reads."""
    p = str(path)
    if p.endswith(".zip"):
        if not member:  # pick the dataset inside the zip: largest .shp, else a .gdb/.gpkg/.geojson/.kml
            import zipfile
            with zipfile.ZipFile(p) as z:
                infos = [i for i in z.infolist() if not i.filename.startswith("__MACOSX")]
                shps = sorted((i for i in infos if i.filename.lower().endswith(".shp")), key=lambda i: -i.file_size)
                if shps:
                    member = shps[0].filename
                else:
                    gdb = next((i.filename.split(".gdb/")[0] + ".gdb" for i in infos if ".gdb/" in i.filename.lower()), None)
                    other = next((i.filename for i in infos if i.filename.lower().endswith((".gpkg", ".geojson", ".kml"))), None)
                    member = gdb or other
        p = f"/vsizip/{p}" + (f"/{member}" if member else "")
    meta, _, wkb, fields = pyogrio.raw.read(p, layer=layer, force_2d=True)
    names = list(meta["fields"])
    geoms = shapely.make_valid(shapely.from_wkb(wkb, on_invalid="fix"))
    attrs = [dict(zip(names, (None if v is None else (v.item() if hasattr(v, "item") else v) for v in row)))
             for row in zip(*fields)] if names else [{} for _ in range(len(geoms))]
    return Layer(attrs, _to_wgs84(geoms, meta.get("crs")))


def read_arcgis(layer_url: str, where: str = "1=1", page: int = 1000, extra: dict | None = None) -> Layer:
    """Page through an ArcGIS FeatureServer/MapServer layer as GeoJSON in EPSG:4326."""
    layer_url = layer_url.rstrip("/")
    info = json.loads(fetch(f"{layer_url}?f=json", cache_name=None, max_age_days=1) or b"{}")
    page = min(page, int(info.get("maxRecordCount") or page))
    attrs, geoms, offset = [], [], 0
    order = info.get("objectIdField", "")
    esri_json = "geojson" not in (info.get("supportedQueryFormats") or "geojson").lower()
    if esri_json or info.get("advancedQueryCapabilities", {}).get("supportsPagination") is False:
        return _read_arcgis_by_ids(layer_url, where, page, esri_json)
    while True:
        q = urllib.parse.urlencode({"where": where, "outFields": "*", "outSR": 4326, "f": "geojson",
                                    "resultOffset": offset, "resultRecordCount": page, "orderByFields": order,
                                    **(extra or {})})
        try:
            data = json.loads(fetch(f"{layer_url}/query?{q}", max_age_days=7, retries=2))
            if "error" in data:
                raise RuntimeError(str(data["error"])[:200])
        except Exception:
            # Servers 500 when a page of geometry is too large (or, rarely, on orderByFields): shrink and retry.
            if page > 50:
                page //= 2
            elif order:
                order = ""
            else:
                raise
            continue
        feats = data.get("features", [])
        for f in feats:
            attrs.append(f.get("properties") or {})
            geoms.append(shapely.from_geojson(json.dumps(f["geometry"])) if f.get("geometry") else None)
        if len(feats) < page and not data.get("exceededTransferLimit") and not data.get("properties", {}).get("exceededTransferLimit"):
            break
        offset += len(feats)
        if not feats:
            break
    if geoms and all(x is None for x in geoms):
        # Some servers return null GeoJSON geometry (e.g. when they can't project to 4326 in that format):
        # fall back to Esri JSON, which GDAL parses.
        return _read_arcgis_by_ids(layer_url, where, page, esri_json=True)
    g = np.array(geoms, dtype=object)
    return Layer(attrs, shapely.make_valid(g))


def _read_arcgis_by_ids(layer_url: str, where: str, page: int, esri_json: bool = False) -> Layer:
    """Older servers without pagination (or without GeoJSON output): list object ids, then fetch them in chunks.
    Esri JSON chunks are parsed by GDAL's ESRIJSON driver, which handles ring orientation and holes."""
    q = urllib.parse.urlencode({"where": where, "returnIdsOnly": "true", "f": "json"})
    ids = sorted(json.loads(fetch(f"{layer_url}/query?{q}", max_age_days=7, retries=2)).get("objectIds") or [])
    attrs, geoms = [], []
    chunk = min(page, 200)
    for k in range(0, len(ids), chunk):
        part = ",".join(map(str, ids[k:k + chunk]))
        body = urllib.parse.urlencode({"objectIds": part, "outFields": "*", "outSR": 4326,
                                       "f": "json" if esri_json else "geojson"})
        raw = fetch(f"{layer_url}/query?{body}", max_age_days=7, retries=2)
        data = json.loads(raw)
        if "error" in data:
            raise RuntimeError(str(data["error"])[:200])
        if esri_json:
            tmp = CACHE / "esrijson_chunk.json"
            tmp.write_bytes(raw)
            lyr = read_file(tmp)
            if lyr.geoms is None:
                raise RuntimeError("layer serves no geometry")
            attrs.extend(lyr.attrs)
            geoms.extend(lyr.geoms)
            continue
        for f in data.get("features", []):
            attrs.append(f.get("properties") or {})
            geoms.append(shapely.from_geojson(json.dumps(f["geometry"])) if f.get("geometry") else None)
    return Layer(attrs, shapely.make_valid(np.array(geoms, dtype=object)))


def _load_one(source: dict, url: str, n: int) -> Layer:
    fmt = source["format"]
    if fmt == "arcgis_rest_layer":
        return read_arcgis(url, source.get("where") or "1=1")
    suffix = {"shapefile_zip": ".zip", "file_geodatabase_zip": ".zip", "geojson": ".geojson",
              "geopackage": ".gpkg", "kml_kmz": ".kmz" if url.lower().endswith(".kmz") else ".kml"}.get(fmt, "")
    name = f"src_{source['jurisdiction'].lower()}_{source['kind']}{'_' + str(n) if n else ''}{suffix}"
    raw = fetch(url, cache_name=name, max_age_days=30)
    if raw is None:
        raise RuntimeError(f"{url} returned 404")
    member = source.get("member")
    if member and member.lower().endswith(".zip"):  # zip inside a zip: extract the inner zip, read that
        import zipfile
        inner = CACHE / f"{name}.inner.zip"
        with zipfile.ZipFile(CACHE / name) as z:
            inner.write_bytes(z.read(member))
        return read_file(inner, layer=source.get("layer"))
    return read_file(CACHE / name, layer=source.get("layer"), member=member)


def load(source: dict) -> Layer:
    """Load a registry entry (see precinct_sources.json); `extra_urls` are concatenated (e.g. split files)."""
    layers = [_load_one(source, u, n) for n, u in enumerate([source["download_url"], *source.get("extra_urls", [])])]
    if len(layers) == 1:
        return layers[0]
    return Layer([a for l in layers for a in l.attrs], np.concatenate([l.geoms for l in layers]))


def keyed(layer: Layer, id_fields: list[str] | None, dissolve: bool = False,
          pattern: str | None = None, fallback: list[str] | None = None) -> tuple[list[str], Layer]:
    """Feature keys from one or more id fields ('-'-joined), optionally reduced by a regex `pattern` whose first
    group is the key (e.g. '^([^.]+)' turns split pieces 'trenton7.mad' into 'trenton7'). With dissolve, features
    sharing a key (precinct parts) are unioned into one; otherwise duplicate keys get a '~n' suffix."""
    def norm(v):
        s = "" if v is None else str(v).strip().rstrip("-")  # e.g. NS '29-' is a detached piece of district 29
        return s[:-2] if s.endswith(".0") and s[:-2].lstrip("-").isdigit() else s
    keys = ["-".join(norm(a.get(f)) for f in id_fields) if id_fields else str(i) for i, a in enumerate(layer.attrs)]
    if fallback:  # features whose id fields are blank (e.g. MD Garrett precincts with no VTD code)
        keys = [k if k.strip("-") else "-".join(norm(a.get(f)) for f in fallback) for k, a in zip(keys, layer.attrs)]
    if pattern:
        import re
        rx = re.compile(pattern)
        keys = [(m.group(1) if (m := rx.search(k)) else k) for k in keys]
    # Features with no id: key them by a hash of their geometry, so the id survives reloads (row order can change).
    keys = [k if k.strip("-") else "unkeyed-" + hashlib.sha1(
        shapely.to_wkb(layer.geoms[i]) if layer.geoms[i] is not None else str(layer.attrs[i]).encode()).hexdigest()[:10]
        for i, k in enumerate(keys)]
    if dissolve and len(set(keys)) < len(keys):
        groups: dict[str, list[int]] = {}
        for i, k in enumerate(keys):
            groups.setdefault(k, []).append(i)
        geoms = np.array([shapely.union_all(layer.geoms[ix]) if len(ix) > 1 else layer.geoms[ix[0]]
                          for ix in groups.values()], dtype=object)
        return list(groups), Layer([layer.attrs[ix[0]] for ix in groups.values()], geoms)
    seen: dict[str, int] = {}
    out = []
    for k in keys:
        seen[k] = seen.get(k, 0) + 1
        out.append(k if seen[k] == 1 else f"{k}~{seen[k]}")
    return out, layer


def assign_points(layer: Layer, lats: np.ndarray, lons: np.ndarray, max_snap_deg: float = 0.01) -> np.ndarray:
    """Index of the containing polygon for each point; points in gaps snap to the nearest polygon within
    ~1 km, else -1."""
    pts = shapely.points(lons, lats)
    valid = np.array([g is not None and not g.is_empty for g in layer.geoms])
    idx_map = np.flatnonzero(valid)
    tree = shapely.STRtree(layer.geoms[valid])
    out = np.full(len(pts), -1, dtype=np.int64)
    p_idx, g_idx = tree.query(pts, predicate="intersects")
    # A point on a shared edge can match two polygons; keep the first.
    first = np.unique(p_idx, return_index=True)[1]
    out[p_idx[first]] = idx_map[g_idx[first]]
    missing = np.flatnonzero(out < 0)
    if len(missing) and max_snap_deg > 0:
        mp, mg = tree.query_nearest(pts[missing], max_distance=max_snap_deg, all_matches=False)
        out[missing[mp]] = idx_map[mg]
    return out
