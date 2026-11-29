"""Boundaries for every level whose rows come from attribute tables (Census, Elections Canada, Statistics Canada),
plus land masks for trimming water at display time.

Current precincts and provincial districts store their shapes while they're ingested (precincts_current,
precincts_county, canada.provincial). This step adds the rest. Shapes are lookup-grade: full-resolution TIGER/Line
for US states, counties, towns, districts and 2020 VTDs (their legal extents, including water), Elections Canada
for ridings and polling divisions, Statistics Canada 2021 boundary files for census divisions and subdivisions
(census divisions and provinces are built from the subdivisions so shared edges match). Water is trimmed only when shapes are
served (get_boundaries clip_to_land), using the Census 1:500k state outlines and the StatCan province outlines.
Run after the rows exist: `uv run python -m election_atlas.ingest shapes [--states NJ,DE]`.
"""

from __future__ import annotations

import sqlite3
import string
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np
import shapely

from election_atlas import boundaries

from . import geom
from .common import CACHE, Run, Source, fetch
from .us import STATES

CENSUS_LICENSE = "Public domain (U.S. Census Bureau)"
CENSUS_ATTR = "Source: U.S. Census Bureau, TIGER/Line Shapefiles"
CB_ATTR = "Source: U.S. Census Bureau, 2025 Cartographic Boundary Files (generalized for display at 1:500,000)"
STATCAN_LICENSE = "Statistics Canada Open Licence"
STATCAN_ATTR = ("Adapted from Statistics Canada, 2021 Census Boundary Files. This does not constitute an "
                "endorsement by Statistics Canada of this product.")

TIGER25 = "https://www2.census.gov/geo/tiger/TIGER2025/"
TIGER26 = "https://www2.census.gov/geo/tiger/TIGER2026/"
GENZ25 = "https://www2.census.gov/geo/tiger/GENZ2025/shp/"
STATCAN_CBF = "https://geo.statcan.gc.ca/geo_wa/rest/services/2021/Cartographic_boundary_files/MapServer/"
# The service 500s on full-resolution pages; it generalizes each feature to ~10 m (our stored tolerance anyway),
# which can open gaps up to ~10 m between neighbours, so those sources clean with a 20 m gap fill.
STATCAN_QUERY = {"geometryPrecision": 5, "maxAllowableOffset": 0.0001}


@dataclass
class ShapeSource:
    """A polygon file whose features map onto existing atlas ids."""
    source_id: str
    name: str
    url: str                      # may contain {fips}
    ids: str                      # id template filled from the feature's attributes, e.g. 'us:county:{GEOID}'
    license: str = CENSUS_LICENSE
    vintage: str = ""
    publisher: str = "U.S. Census Bureau"
    attribution: str = CENSUS_ATTR
    per_state: bool = False       # url has {fips}: one file per state
    member: str | None = None     # file inside the zip, when it holds several
    alt_ids: list[str] = field(default_factory=list)   # other templates to try (e.g. renamed levels)
    reuse_source: bool = False    # source row already exists (registered by the attribute ingest)
    arcgis: dict | None = None    # url is an ArcGIS layer; extra query params
    cache_alias: str | None = None  # cache file the attribute ingest already downloaded (same URL), with {fips}
    page: int = 1000              # ArcGIS page size
    gap_width: float = boundaries.GAP_WIDTH  # widen when the server generalizes each feature separately
    state_urls: dict[str, str] = field(default_factory=dict)  # per-state replacement file, {fips: url}


SHAPE_SOURCES: list[ShapeSource] = [
    ShapeSource("us-census-tiger2025-state", "State boundaries (TIGER/Line 2025)", TIGER25 + "STATE/tl_2025_us_state.zip",
                "us:state:{GEOID}", vintage="2025 (Jan 1, 2025)"),
    ShapeSource("us-census-tiger2025-county", "County boundaries (TIGER/Line 2025)", TIGER25 + "COUNTY/tl_2025_us_county.zip",
                "us:county:{GEOID}", vintage="2025 (Jan 1, 2025)"),
    ShapeSource("us-census-tiger2025-cousub", "County subdivision boundaries (TIGER/Line 2025)",
                TIGER25 + "COUSUB/tl_2025_{fips}_cousub.zip", "us:county_subdivision:{GEOID}",
                vintage="2025 (Jan 1, 2025)", per_state=True),
    ShapeSource("us-census-tiger2026-cd120", "Congressional districts, 120th Congress (TIGER/Line 2026)",
                TIGER26 + "CD/tl_2026_{fips}_cd120.zip", "us:congressional_district:{GEOID}",
                vintage="120th Congress plans in force 2026-11-03", per_state=True,
                # TIGER 2026 draws Missouri's 2025 map (HB 1), used only in the Aug 4 primary; courts kept the 2022
                # map (HB 2909) for the Nov 3 election (US Supreme Court order 26A388, Sept 25, 2026), and the
                # 120th Congress block file matches it. The 119th Congress shapes are that 2022 map.
                state_urls={"29": TIGER25 + "CD/tl_2025_29_cd119.zip"}),
    ShapeSource("us-census-tiger2026-sldu", "State senate districts, 2026 plans (TIGER/Line 2026)",
                TIGER26 + "SLDU/tl_2026_{fips}_sldu.zip", "us:state_senate_district:{GEOID}",
                vintage="2026 plans (LSY 2026)", per_state=True),
    ShapeSource("us-census-tiger2026-sldl", "State house districts, 2026 plans (TIGER/Line 2026)",
                TIGER26 + "SLDL/tl_2026_{fips}_sldl.zip", "us:state_house_district:{GEOID}",
                vintage="2026 plans (LSY 2026)", per_state=True),
    ShapeSource("ca-statcan-cbf2021-csd", "Census subdivision boundaries (2021 Census cartographic boundary file)",
                STATCAN_CBF + "9", "ca:census_subdivision:{CSDUID}", STATCAN_LICENSE, "2021 Census",
                "Statistics Canada", STATCAN_ATTR, arcgis=STATCAN_QUERY, page=100, gap_width=0.0002),
]


def _vtd() -> ShapeSource:
    from .us import VTD_URL
    return ShapeSource("us-census-vtd-2020", "", VTD_URL, "us:precinct:{GEOID20}", vintage="2020", per_state=True,
                       alt_ids=["us:vtd_2020:{GEOID20}"], reuse_source=True, cache_alias="vtd20_{fips}.zip")


def _elections_canada() -> list[ShapeSource]:
    from .canada import EC_VECTOR
    fed, pd = "FederalElectoralDistricts_2025_SHP.zip", "PollingDivisionBoundaries_2025_SHP.zip"
    return [
        ShapeSource("ca-ec-fed-2025", "", EC_VECTOR.format(f=fed), "ca:federal_electoral_district:{FED_NUM}",
                    reuse_source=True, cache_alias=f"ec_{fed}"),
        ShapeSource("ca-ec-pd-2025", "", EC_VECTOR.format(f=pd), "ca:polling_division:{FED_NUM}-{PD_NUM_SFX}",
                    reuse_source=True, cache_alias=f"ec_{pd}"),
    ]


def _fmt(template: str, attrs: dict) -> str | None:
    """Fill an id template from feature attributes; None if any referenced field is missing or blank."""
    vals = {}
    for name in (f for _, f, _, _ in string.Formatter().parse(template) if f):
        v = attrs.get(name)
        s = "" if v is None else str(v).strip()
        if not s:
            return None
        vals[name] = s[:-2] if s.endswith(".0") and s[:-2].isdigit() else s   # numeric DBF fields, e.g. 24037.0
    return template.format(**vals)


def _layer(s: ShapeSource, fips: str | None) -> geom.Layer | None:
    url = s.state_urls.get(fips) or (s.url.format(fips=fips) if fips else s.url)
    if s.arcgis is not None:
        return geom.read_arcgis(url, page=s.page, extra=s.arcgis)
    name = "shape_" + url.rsplit("/", 1)[-1]
    path = CACHE / name
    alias = CACHE / s.cache_alias.format(fips=fips or "") if s.cache_alias else None
    if alias is not None and alias.exists():
        path = alias
    elif not path.exists() and fetch(url, cache_name=name, max_age_days=365) is None:
        return None
    return geom.read_file(path, member=s.member)


def load_source(conn: sqlite3.Connection, s: ShapeSource, only: list[str] | None = None) -> int:
    """Store one shape source. Per-state files are isolated: a failure in one state is logged and the rest go on."""
    targets = [fips for fips, (usps, _) in STATES.items() if not only or usps in only] if s.per_state else [None]
    src = Source(s.source_id, s.name, s.publisher, s.url, s.license, s.vintage, 365, attribution=s.attribution)
    stored, failed = 0, []
    run = None if s.reuse_source else Run(conn, src).__enter__()
    for fips in targets:
        usps = STATES[fips][0] if fips else ""
        try:
            layer = _layer(s, fips)
            if layer is None:
                if fips:
                    print(f"    {s.source_id} {usps}: no file")
                continue
            if run:
                run.hash(f"{s.url}:{fips}:{len(layer)}".encode())
            items = [(gid, g) for a, g in zip(layer.attrs, layer.geoms)
                     for gid in (_fmt(t, a) for t in [s.ids, *s.alt_ids]) if gid]
            n = boundaries.store(conn, items, s.source_id, gap_width=s.gap_width)
            conn.commit()
            stored += n
            if fips:
                print(f"    {s.source_id} {usps}: {n:,} shapes")
        except Exception as e:
            conn.rollback()
            failed.append(usps or s.source_id)
            print(f"    {s.source_id} {usps}: FAILED {type(e).__name__}: {str(e)[:200]}")
    if run:
        run.rows = stored
        if failed:
            run.__exit__(RuntimeError, RuntimeError(f"failed: {', '.join(failed)}"), None)
        else:
            run.__exit__(None, None, None)
    print(f"  {s.source_id}: {stored:,} shapes" + (f"; FAILED {', '.join(failed)}" if failed else ""))
    return stored


def _dissolve(conn: sqlite3.Connection, src: Source, child_level: str, parent_level: str, key_len: int,
              masks: bool = False) -> int:
    """Parent shapes = union of their children (codes nest by prefix), so edges match exactly across levels."""
    with Run(conn, src) as run:
        ids = [r[0] for r in conn.execute("SELECT id FROM geographies WHERE level=? AND country='CA'", (child_level,))]
        shapes = boundaries.load(conn, ids)
        groups: dict[str, list] = defaultdict(list)
        for gid, g in shapes.items():
            groups[f"ca:{parent_level}:{gid.rsplit(':', 1)[1][:key_len]}"].append(g)
        items = []
        for pid, parts in groups.items():
            arr = np.array(parts, dtype=object)
            try:
                items.append((pid, shapely.coverage_union_all(arr)))
            except Exception:
                items.append((pid, shapely.union_all(arr)))
        run.hash(str(sorted((k, len(v)) for k, v in groups.items())).encode())
        run.rows = boundaries.store(conn, items, src.id)
        if masks:  # cartographic files are shoreline-clipped: province outlines double as Canada's land masks
            boundaries.store_masks(conn, [(pid, shapely.buffer(g, MASK_MARGIN, quad_segs=2)) for pid, g in items], src.id)
    print(f"  {src.id}: {run.rows} {parent_level} shapes")
    return run.rows


def canada_from_subdivisions(conn: sqlite3.Connection) -> None:
    """Census divisions from their subdivisions (StatCan's service can't serve the big Arctic divisions), then
    provinces from the divisions."""
    _dissolve(conn, Source("ca-statcan-cbf2021-cd", "Census division boundaries (union of 2021 Census cartographic "
                           "census subdivisions)", "Statistics Canada", STATCAN_CBF + "9", STATCAN_LICENSE,
                           "2021 Census", 365, attribution=STATCAN_ATTR), "census_subdivision", "census_division", 4)
    _dissolve(conn, Source("ca-statcan-cbf2021-pr", "Province boundaries (union of 2021 Census cartographic census "
                           "divisions)", "Statistics Canada", STATCAN_CBF + "9", STATCAN_LICENSE, "2021 Census", 365,
                           attribution=STATCAN_ATTR), "census_division", "province", 2, masks=True)


MASK_MARGIN = 0.002   # ~200 m: the 1:500k shoreline is generalized; never trim land within this of it
ISLAND_DISC = 0.003   # ~300 m around land blocks the outline misses entirely (small islands, piers, spits)


def us_land_masks(conn: sqlite3.Connection, only: list[str] | None = None) -> int:
    """Per-state land outlines for trimming water at display time: the Census 1:500k state outline, widened by
    MASK_MARGIN, plus small discs around every 2020 land block (ALAND > 0) whose internal point the outline misses.
    So open water is trimmed while coastal land, piers and small islands stay."""
    from .crosswalk import block_attributes
    url = GENZ25 + "cb_2025_us_state_500k.zip"
    src = Source("us-census-cb2025-state", "State land outlines (2025 cartographic boundary file, widened ~200 m, "
                 "plus 2020 land blocks it misses; for trimming water)", "U.S. Census Bureau", url, CENSUS_LICENSE,
                 "2025 (Jan 1, 2025)", 365, attribution=CB_ATTR)
    with Run(conn, src) as run:
        name = "shape_cb_2025_us_state_500k.zip"
        if not (CACHE / name).exists():
            fetch(url, cache_name=name, max_age_days=365)
        layer = geom.read_file(CACHE / name)
        run.hash(f"{url}:{len(layer)}:{MASK_MARGIN}:{ISLAND_DISC}".encode())
        items = []
        for a, g in zip(layer.attrs, layer.geoms):
            fips = a.get("GEOID")
            if fips in ("60", "66", "69", "78") or fips not in STATES or (only and STATES[fips][0] not in only):
                continue
            outline = shapely.buffer(shapely.simplify(g, 0.0002), MASK_MARGIN, quad_segs=2)
            shapely.prepare(outline)
            blocks = block_attributes(fips)
            pts = [(b[3], b[2]) for b in blocks.values() if b[1] > 0]
            xs, ys = np.array([p[0] for p in pts]), np.array([p[1] for p in pts])
            out = ~shapely.contains_xy(outline, xs, ys)
            if out.any():
                discs = shapely.buffer(shapely.points(xs[out], ys[out]), ISLAND_DISC, quad_segs=4)
                outline = shapely.union_all(np.array([outline, shapely.union_all(discs)], dtype=object))
            items.append((f"us:state:{fips}", outline))
            print(f"    {STATES[fips][0]}: land mask (+{int(out.sum())} land blocks outside the 1:500k outline)")
        run.rows = boundaries.store_masks(conn, items, src.id)
    print(f"  {src.id}: {run.rows} land masks")
    return run.rows


def run_all(conn: sqlite3.Connection, only: list[str] | None = None, part: str | None = None) -> None:
    """part='us': land masks, TIGER levels and 2020 VTDs (county shapes are needed before county-assembled
    precincts are clipped); part='ca': Canadian levels; None: both."""
    if part in (None, "us"):
        us_land_masks(conn, only)
        for s in [*[x for x in SHAPE_SOURCES if x.source_id.startswith("us-")], _vtd()]:
            if only and not s.per_state and not s.source_id.startswith("us-census-tiger2025-"):
                continue  # --states: per-state files only (plus the small national US files)
            load_source(conn, s, only)
    if part in (None, "ca") and not only:
        for s in [*[x for x in SHAPE_SOURCES if x.source_id.startswith("ca-")], *_elections_canada()]:
            load_source(conn, s)
        canada_from_subdivisions(conn)
    missing = conn.execute(
        "SELECT g.country, g.level, COUNT(*) FROM geographies g LEFT JOIN boundaries b ON b.id = g.id "
        "WHERE b.id IS NULL AND g.level != 'country' GROUP BY 1, 2 ORDER BY 1, 2").fetchall()
    for c, lvl, n in missing:
        print(f"  no boundary: {c} {lvl} {n:,}")
