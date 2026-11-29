"""Precinct / county / town -> congressional and state legislative district links, built from 2020 Census blocks.

Every 2020 block is assigned to exactly one VTD, county subdivision, congressional district (119th Congress) and
state legislative district (2024 plans). Summing block population per (unit, district) pair gives the share of
each precinct, county or town that falls in each district: `geo_links.weight` (1.0 = wholly inside).
Block population is read from the TIGER/Line tabblock20 attribute tables using HTTP range requests, so we
fetch only the .dbf inside each multi-hundred-MB shapefile zip.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import urllib.request
import zipfile
from collections import defaultdict

from election_atlas.db import now

from .common import CACHE, UA, Run, fetch, read_dbf
from .redistricting import PLANS, Plan, load as load_plan
from .us import STATES, _census

BEF = "https://www2.census.gov/programs-surveys/decennial/rdo/mapping-files/{p}"
# Census block equivalency files for the plans in force at the Nov 3 2026 election (120th Congress, 2026
# legislatures). These already include the 2025-26 mid-decade redraws (AL, CA, FL, LA, NC, OH, TN, TX, UT
# congressional; MI, MN, MS legislative) and Missouri's court-restored 2022 map.
DISTRICT_FILES = {  # level: (path, member, cache name)
    "congressional_district": ("2027/120-congressional-district-befs/cd120.zip", "NationalCD120.txt", "bef_cd120.zip"),
    "state_senate_district": ("2027/2026-state-legislative-bef/sldu26.zip", "NationalSLDU26.txt", "bef_sldu26.zip"),
    "state_house_district": ("2027/2026-state-legislative-bef/sldl26.zip", "NationalSLDL26.txt", "bef_sldl26.zip"),
}
PLAN_LABEL = {"congressional_district": "120th Congress (elected 2026-11-03)",
              "state_senate_district": "2026 legislative plans", "state_house_district": "2026 legislative plans"}
BAF = "https://www2.census.gov/geo/docs/maps-data/data/baf2020/BlockAssign_ST{fips}_{usps}.zip"
TABBLOCK = "https://www2.census.gov/geo/tiger/TIGER2020/TABBLOCK20/tl_2020_{fips}_tabblock20.zip"
SPLIT_DIR = CACHE / "blocks-cd120-sld26"


class RangeFile(io.RawIOBase):
    """Seekable read-only view of a remote file via HTTP Range requests (enough for zipfile)."""

    def __init__(self, url: str):
        self.url, self.pos = url, 0
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            self.size = int(r.headers["Content-Length"])

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = 0) -> int:
        self.pos = {0: offset, 1: self.pos + offset, 2: self.size + offset}[whence]
        return self.pos

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = self.size - self.pos
        if n == 0 or self.pos >= self.size:
            return b""
        end = min(self.pos + n, self.size) - 1
        req = urllib.request.Request(self.url, headers={"User-Agent": UA, "Range": f"bytes={self.pos}-{end}"})
        with urllib.request.urlopen(req, timeout=300) as r:
            data = r.read()
        self.pos += len(data)
        return data

    def readinto(self, b) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)


def block_attributes(fips: str) -> dict[str, tuple[int, int, float, float]]:
    """block GEOID -> (2020 population, land m², internal-point lat, lon)."""
    path = CACHE / f"tabblock20_{fips}.dbf"
    if not path.exists():
        with zipfile.ZipFile(io.BufferedReader(RangeFile(TABBLOCK.format(fips=fips)), 1 << 20)) as z:
            name = next(n for n in z.namelist() if n.endswith(".dbf"))
            path.write_bytes(z.read(name))
    return {r["GEOID20"]: (int(r["POP20"] or 0), int(r["ALAND20"] or 0), float(r["INTPTLAT20"]),
                           float(r["INTPTLON20"])) for r in read_dbf(path.read_bytes())}


def _split_district_files() -> None:
    """Split the national block->district files into per-state files once."""
    if (SPLIT_DIR / ".done").exists():
        return
    SPLIT_DIR.mkdir(parents=True, exist_ok=True)
    for level, (p, member, cache) in DISTRICT_FILES.items():
        raw = fetch(BEF.format(p=p), cache_name=cache, max_age_days=365)
        handles: dict[str, io.TextIOWrapper] = {}
        with zipfile.ZipFile(io.BytesIO(raw)) as z, z.open(member) as f:
            next(f)
            for line in io.TextIOWrapper(f, "utf-8"):
                st = line[:2]
                if st not in STATES:
                    continue
                if st not in handles:
                    handles[st] = open(SPLIT_DIR / f"{st}_{level}.txt", "w")
                handles[st].write(line)
        for h in handles.values():
            h.close()
    (SPLIT_DIR / ".done").write_text("ok")


TOWN_SNAP = 0.002   # degrees: a block point this close to a town shape (shoreline, simplification) still joins it


def _current_towns(conn: sqlite3.Connection, fips: str, battrs: dict, blocks: list[str]) -> dict[str, str]:
    """block GEOID -> current county subdivision id, by the block's 2020 internal point in the stored (2025 TIGER)
    town shapes. The 2020 block assignment files only carry towns in the 12 strong-MCD states and use 2020 codes,
    which miss towns recoded since (Methuen and Watertown MA, Mount Lebanon PA...)."""
    import numpy as np
    import shapely
    from election_atlas import boundaries

    ids = [r[0] for r in conn.execute("SELECT id FROM geographies WHERE level='county_subdivision' AND id LIKE ?",
                                      (f"us:county_subdivision:{fips}%",))]
    shapes = boundaries.load(conn, ids)
    if not shapes:
        return {}
    keys = list(shapes)
    tree = shapely.STRtree(np.array([shapes[k] for k in keys], dtype=object))
    bl = [b for b in blocks if b in battrs]
    pts = shapely.points(np.array([battrs[b][3] for b in bl]), np.array([battrs[b][2] for b in bl]))
    out: dict[str, str] = {}
    hit = np.zeros(len(bl), dtype=bool)
    pi, ti = tree.query(pts, predicate="intersects")
    # A point on a shared edge hits two towns: prefer the one in the block's own county.
    for i, t in zip(pi, ti):
        b, tid = bl[i], keys[t]
        if not hit[i] or tid[22:27] == b[:5]:
            out[b] = tid
            hit[i] = True
    miss = np.flatnonzero(~hit)
    if len(miss):
        mi, ti = tree.query_nearest(pts[miss], max_distance=TOWN_SNAP, all_matches=False)
        for i, t in zip(mi, ti):
            out[bl[miss[i]]] = keys[t]
    # Towns nest in counties. A block whose point fell in a town of another county (a county line redrawn or
    # simplified since 2020) takes the nearest town of its own county, so town and county totals agree.
    own: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        own[k[22:27]].append(k)
    stray = [i for i, b in enumerate(bl) if b in out and out[b][22:27] != b[:5] and own.get(b[:5])]
    by_county: dict[str, list[int]] = defaultdict(list)
    for i in stray:
        by_county[bl[i][:5]].append(i)
    for c, idx in by_county.items():
        ks = own[c]
        ctree = shapely.STRtree(np.array([shapes[k] for k in ks], dtype=object))
        near = ctree.query_nearest(pts[idx], max_distance=0.05, all_matches=False)
        for i, t in zip(near[0], near[1]):
            out[bl[idx[i]]] = ks[t]
    return out


def _state_assignments(fips: str, usps: str, conn: sqlite3.Connection | None = None) -> dict[str, dict[str, str]]:
    """block GEOID -> {level: geography id} for one state. With `conn`, towns come from the current town shapes
    (see _current_towns), falling back to the 2020 block assignment file's code where a point is in no shape."""
    out: dict[str, dict[str, str]] = defaultdict(dict)
    for level in DISTRICT_FILES:
        path = SPLIT_DIR / f"{fips}_{level}.txt"
        if not path.exists():
            continue
        with open(path) as f:
            for line in f:
                parts = line.strip().split(",")
                block, code = parts[0], parts[-1].strip()
                if code and code.strip("Z"):
                    out[block][level] = f"us:{level}:{fips}{code}"
    from .precincts_county import hybrid_states
    from .precincts_current import ASSIGN_DIR, covered_states
    current = ASSIGN_DIR / f"{fips}.csv"
    hybrid = usps in hybrid_states() and usps not in covered_states()
    use_current = (usps in covered_states() or hybrid) and current.exists()
    if use_current:
        with open(current) as f:
            for block, pid in csv.reader(f):
                out[block]["precinct"] = pid
    baf = fetch(BAF.format(fips=fips, usps=usps), cache_name=f"baf20_{fips}.zip", max_age_days=365)
    if baf:
        with zipfile.ZipFile(io.BytesIO(baf)) as z:
            for suffix, level in (("_VTD.txt", "precinct"), ("_MCD.txt", "county_subdivision")):
                if level == "precinct" and use_current and not hybrid:
                    continue
                member = next((n for n in z.namelist() if n.endswith(suffix)), None)
                if not member:
                    continue
                for r in csv.DictReader(io.TextIOWrapper(z.open(member), "utf-8"), delimiter="|"):
                    code = (r.get("DISTRICT") or r.get("COUSUBFP") or "").strip()
                    if code and code.strip("Z"):
                        if level == "precinct" and r["BLOCKID"] in out and "precinct" in out[r["BLOCKID"]]:
                            continue  # hybrid state: block already has a current county-sourced precinct
                        out[r["BLOCKID"]][level] = f"us:{level}:{fips}{r['COUNTYFP']}{code}"
    for block, a in out.items():
        a["county"] = f"us:county:{block[:5]}"
    if conn is not None:
        battrs = block_attributes(fips)
        towns = _current_towns(conn, fips, battrs, list(battrs))
        counties = {r[0] for r in conn.execute("SELECT id FROM geographies WHERE level='county' AND id LIKE ?",
                                               (f"us:county:{fips}%",))}
        for block, tid in towns.items():
            a = out[block]
            a["county_subdivision"] = tid
            if a.get("county") not in counties:   # 2020 county since replaced (CT planning regions): the town's
                a["county"] = f"us:county:{tid[22:27]}"
            if "county" not in a:
                a["county"] = f"us:county:{block[:5]}"
    return out


def _apply_plans(conn: sqlite3.Connection, fips: str, usps: str, assign: dict[str, dict[str, str]]) -> dict[str, Plan]:
    """Overwrite Census district assignments with newer state plans. Returns {level: plan applied}."""
    applied: dict[str, Plan] = {}
    for plan in (p for p in PLANS if p.usps == usps):
        with Run(conn, plan.source()) as run:
            blocks, raw = load_plan(plan)
            run.hash(raw)
            missing = 0
            for block, a in assign.items():
                code = blocks.get(block)
                if code is None:
                    missing += 1
                    a.pop(plan.level, None)
                else:
                    a[plan.level] = f"us:{plan.level}:{fips}{code}"
            run.rows = len(blocks)
            if missing > len(assign) * 0.01:
                raise RuntimeError(f"{plan.source_id}: {missing:,} of {len(assign):,} blocks unassigned")
        applied[plan.level] = plan
    return applied


def _refresh_district_rows(conn: sqlite3.Connection, members: dict[str, list[str]],
                           blocks: dict[str, tuple[int, int, float, float]], applied: dict[str, Plan]) -> None:
    """Recompute population, land area and an internal point for every district from its member blocks, so the
    district rows describe the plan in force rather than whatever map the Gazetteer was built on."""
    ts = now()
    for district, block_ids in members.items():
        attrs = [blocks[b] for b in block_ids if b in blocks]
        if not attrs:
            continue
        level = district.split(":")[1]
        w = [(a[0] or 1) for a in attrs]
        clat = sum(a[2] * x for a, x in zip(attrs, w)) / sum(w)
        clon = sum(a[3] * x for a, x in zip(attrs, w)) / sum(w)
        # The member block nearest the population-weighted centroid: always a point inside the district.
        _, _, lat, lon = min(attrs, key=lambda a: (a[2] - clat) ** 2 + (a[3] - clon) ** 2)
        plan = applied.get(level)
        label = plan.plan if plan else PLAN_LABEL[level]
        extra = ({"plan": plan.plan, "adopted": plan.adopted, "status": plan.status} if plan
                 else {"plan": label, "assignment": "Census block equivalency file"})
        args = (sum(a[0] for a in attrs), round(sum(a[1] for a in attrs) / 2589988.11, 3), round(lat, 7),
                round(lon, 7), label, json.dumps(extra, separators=(",", ":")))
        # Only touch updated_at when something actually changed.
        conn.execute(
            """UPDATE geographies SET population=?, land_sqmi=?, lat=?, lon=?, vintage=?, extra=?, updated_at=?
               WHERE id=? AND (population IS NOT ? OR land_sqmi IS NOT ? OR lat IS NOT ? OR lon IS NOT ?
                               OR vintage IS NOT ? OR extra IS NOT ?)""",
            (*args, ts, district, *args))
        if plan:
            conn.execute("UPDATE geographies SET source_id=? WHERE id=?", (plan.source_id, district))


def run_all(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    src = _census(
        "us-census-block-crosswalk",
        "Precinct/county/town to district links (2020 blocks; 120th Congress and 2026 legislative block equivalency files)",
        BEF.format(p="2027/"), "Districts: 120th Congress / 2026 legislative plans; blocks and VTDs: 2020", 90,
        "Weights are each unit's share of 2020 Census population inside the district. Districts are the plans in "
        "force for the Nov 3 2026 election per Census (includes 2025-26 redraws in AL, CA, FL, LA, NC, OH, TN, TX, UT "
        "and legislative changes in MI, MN, MS). Plans adopted after these files go in redistricting.PLANS.")
    _split_district_files()
    known = {r[0] for r in conn.execute("SELECT id FROM geographies WHERE country='US'")}
    with Run(conn, src) as run:
        for fips, (usps, _) in STATES.items():
            if only and usps not in only:
                continue
            conn.execute("DELETE FROM geo_links WHERE from_id IN (SELECT id FROM geographies WHERE region=? AND "
                         "level IN ('precinct','vtd_2020','county','county_subdivision'))", (usps,))
            assign = _state_assignments(fips, usps, conn)
            applied = _apply_plans(conn, fips, usps, assign)
            battrs = block_attributes(fips)
            pop = {b: a[0] for b, a in battrs.items()}
            run.hash(f"{fips}:{len(assign)}:{sum(pop.values())}".encode())
            members: dict[str, list[str]] = defaultdict(list)
            pair_pop: dict[tuple[str, str], int] = defaultdict(int)
            pair_blocks: dict[tuple[str, str], int] = defaultdict(int)
            unit_pop: dict[str, int] = defaultdict(int)
            unit_blocks: dict[str, int] = defaultdict(int)
            for block, a in assign.items():
                p = pop.get(block, 0)
                districts = [a[l] for l in DISTRICT_FILES if l in a]
                for unit_level in ("precinct", "county", "county_subdivision"):
                    unit = a.get(unit_level)
                    if not unit:
                        continue
                    unit_pop[unit] += p
                    unit_blocks[unit] += 1
                    for d in districts:
                        pair_pop[(unit, d)] += p
                        pair_blocks[(unit, d)] += 1
                for d in districts:
                    members[d].append(block)
            rows = []
            for (unit, d), p in pair_pop.items():
                if unit not in known or d not in known:
                    continue
                total = unit_pop[unit]
                w = p / total if total else pair_blocks[(unit, d)] / unit_blocks[unit]
                if w < 0.0005:
                    continue
                level = d.split(":")[1]
                sid = applied[level].source_id if level in applied else src.id
                rows.append((unit, d, "within" if w >= 0.9995 else "overlaps", round(w, 4), sid))
            # Precincts and towns too small to contain any block's internal point get the districts of the nearest
            # block.
            linked = {r[0] for r in rows}
            orphans = [r for r in conn.execute(
                "SELECT id, lat, lon FROM geographies WHERE region=? AND level IN ('precinct', 'county_subdivision') "
                "AND lat IS NOT NULL", (usps,))
                if r[0] not in linked]
            if orphans:
                import numpy as np
                import shapely
                bl = [b for b in assign if b in battrs]
                tree = shapely.STRtree(shapely.points(np.array([battrs[b][3] for b in bl]), np.array([battrs[b][2] for b in bl])))
                near = tree.query_nearest(shapely.points([o[2] for o in orphans], [o[1] for o in orphans]), all_matches=False)[1]
                for (uid, _, _), j in zip(orphans, near):
                    for level in DISTRICT_FILES:
                        d = assign[bl[j]].get(level)
                        if d in known:
                            sid = applied[level].source_id if level in applied else src.id
                            rows.append((uid, d, "approximate", 1.0, sid))
            conn.executemany("INSERT OR REPLACE INTO geo_links VALUES (?,?,?,?,?)", rows)
            # 2020 population for precincts and towns (counties/states keep the newer estimates)
            conn.executemany(
                "UPDATE geographies SET population=? WHERE id=? AND level IN ('precinct','county_subdivision')",
                [(p, u) for u, p in unit_pop.items()])
            _refresh_district_rows(conn, {d: b for d, b in members.items() if d in known}, battrs, applied)
            run.rows += len(rows)
            conn.commit()
            print(f"    {usps}: {len(rows):,} links" + (f" (plans: {', '.join(p.plan for p in applied.values())})" if applied else ""))
