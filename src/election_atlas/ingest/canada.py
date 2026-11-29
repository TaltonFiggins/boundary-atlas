"""Canadian geographies: Elections Canada (OGL-Canada) and Statistics Canada (StatCan Open Licence)."""

from __future__ import annotations

import csv
import io
import sqlite3
from collections import defaultdict

from .common import Run, Source, fetch, fnum, read_dbf, zip_member

PROVINCES = {  # SGC code: (abbr, English, French)
    "10": ("NL", "Newfoundland and Labrador", "Terre-Neuve-et-Labrador"),
    "11": ("PE", "Prince Edward Island", "Île-du-Prince-Édouard"),
    "12": ("NS", "Nova Scotia", "Nouvelle-Écosse"),
    "13": ("NB", "New Brunswick", "Nouveau-Brunswick"),
    "24": ("QC", "Quebec", "Québec"),
    "35": ("ON", "Ontario", "Ontario"),
    "46": ("MB", "Manitoba", "Manitoba"),
    "47": ("SK", "Saskatchewan", "Saskatchewan"),
    "48": ("AB", "Alberta", "Alberta"),
    "59": ("BC", "British Columbia", "Colombie-Britannique"),
    "60": ("YT", "Yukon", "Yukon"),
    "61": ("NT", "Northwest Territories", "Territoires du Nord-Ouest"),
    "62": ("NU", "Nunavut", "Nunavut"),
}

OGL = "Open Government Licence – Canada"
OGL_URL = "https://open.canada.ca/en/open-government-licence-canada"
OGL_ATTR = "Contains information licensed under the Open Government Licence – Canada."
STATCAN = "Statistics Canada Open Licence"
STATCAN_URL = "https://www.statcan.gc.ca/en/reference/licence"
EC_DATASET = "https://open.canada.ca/data/en/dataset/18bf3ea7-1940-46ec-af52-9ba3f77ed708"
EC_VECTOR = "https://www.elections.ca/res/cir/mapsCorner/vector/{f}"
SQM_PER_SQMI = 2589988.11


def provinces(conn: sqlite3.Connection) -> None:
    src = Source("ca-sgc-provinces", "Provinces and territories (Standard Geographical Classification)",
                 "Statistics Canada", "https://www.statcan.gc.ca/en/subjects/standard/sgc/2021/index", STATCAN,
                 "2021", 365, STATCAN_URL)
    with Run(conn, src) as run:
        run.hash(repr(sorted(PROVINCES.items())).encode())
        run.upsert([{"id": "ca:country:CA", "country": "CA", "level": "country", "code": "CA", "name": "Canada"}])
        run.upsert([
            {"id": f"ca:province:{code}", "country": "CA", "level": "province", "code": code, "name": en,
             "full_name": en, "parent_id": "ca:country:CA", "region": abbr, "extra": {"name_fr": fr, "abbr": abbr}}
            for code, (abbr, en, fr) in PROVINCES.items()
        ])


def census_geography(conn: sqlite3.Connection) -> None:
    """Census divisions (county analogue) and subdivisions (municipalities), 2021 Census, with population."""
    url = "https://www150.statcan.gc.ca/n1/tbl/csv/98100002-eng.zip"
    src = Source("ca-statcan-98100002", "Census divisions and subdivisions with 2021 population (table 98-10-0002-01)",
                 "Statistics Canada", url, STATCAN, "2021 Census", 365, STATCAN_URL,
                 "Adapted from Statistics Canada, Population and dwelling counts (table 98-10-0002-01), 2021. "
                 "This does not constitute an endorsement by Statistics Canada of this product.")
    with Run(conn, src) as run:
        raw = fetch(url, cache_name="statcan_98100002.zip", max_age_days=90)
        run.hash(raw)
        text = zip_member(raw, "98100002.csv").decode("utf-8-sig")
        reader = csv.reader(io.StringIO(text))
        header = next(reader)
        col = {name: i for i, name in enumerate(header)}
        pop_i = next(i for i, h in enumerate(header) if h.startswith("Population and dwelling counts (13): Population, 2021"))
        area_i = next(i for i, h in enumerate(header) if "Land area" in h)
        out = []
        for r in reader:
            if len(r) < len(header):  # footnotes after the data
                continue
            dguid, name = r[col["DGUID"]], r[col["GEO"]]
            pop = int(r[pop_i]) if r[pop_i].isdigit() else None
            sqmi = round(fnum(r[area_i]) / 2.589988, 3) if fnum(r[area_i]) is not None else None
            if dguid.startswith("2021A0002"):  # province: attach population only
                conn.execute("UPDATE geographies SET population=?, land_sqmi=? WHERE id=?",
                             (pop, sqmi, f"ca:province:{dguid[9:]}"))
                continue
            if dguid.startswith("2021A0003"):
                code, level, parent = dguid[9:], "census_division", f"ca:province:{dguid[9:11]}"
            elif dguid.startswith("2021A0005"):
                code, level, parent = dguid[9:], "census_subdivision", f"ca:census_division:{dguid[9:13]}"
            else:
                continue
            prov = PROVINCES[code[:2]]
            # Names arrive as 'Toronto (C)' style or 'Division No. 1'; keep the raw form in extra.
            clean = " ".join(name.split())
            out.append({"id": f"ca:{level}:{code}", "country": "CA", "level": level, "code": code, "name": clean,
                        "full_name": f"{clean}, {prov[1]}", "parent_id": parent, "region": prov[0],
                        "land_sqmi": sqmi, "population": pop, "extra": {"dguid": dguid}})
        run.upsert(out)


def ridings(conn: sqlite3.Connection) -> None:
    """Federal electoral districts (2023 Representation Order, 343) from Elections Canada's 45th GE boundary file."""
    f = "FederalElectoralDistricts_2025_SHP.zip"
    src = Source("ca-ec-fed-2025", "Federal electoral districts, 2023 Representation Order (45th GE boundary file)",
                 "Elections Canada", EC_DATASET, OGL, "2023 Representation Order (GE45, 2025)", 180, OGL_URL, OGL_ATTR)
    with Run(conn, src) as run:
        raw = fetch(EC_VECTOR.format(f=f), cache_name=f"ec_{f}", max_age_days=60)
        run.hash(raw)
        feds: dict[str, dict] = {}
        for r in read_dbf(zip_member(raw, ".dbf")):
            num = r["FED_NUM"]
            area = fnum(r["SHAPE_Area"]) or 0
            if num in feds:  # multipart districts appear once per part
                feds[num]["_area"] += area
                continue
            feds[num] = {"_area": area, "en": r["ED_NAMEE"], "fr": r["ED_NAMEF"], "order": r["REPORDER"]}
        out = []
        for num, d in sorted(feds.items()):
            prov = PROVINCES[num[:2]]
            out.append({"id": f"ca:federal_electoral_district:{num}", "country": "CA",
                        "level": "federal_electoral_district", "code": num, "name": d["en"],
                        "full_name": f"{d['en']} ({prov[1]})", "parent_id": f"ca:province:{num[:2]}",
                        "region": prov[0], "land_sqmi": round(d["_area"] / SQM_PER_SQMI, 3),
                        "extra": {"name_fr": d["fr"], "representation_order": d["order"]}})
        run.upsert(out)


def polling_divisions(conn: sqlite3.Connection) -> None:
    """Polling divisions used at the 45th general election (April 28, 2025)."""
    f = "PollingDivisionBoundaries_2025_SHP.zip"
    src = Source("ca-ec-pd-2025", "Polling divisions, 45th general election (2025)", "Elections Canada", EC_DATASET,
                 OGL, "GE45 (2025-04-28)", 180, OGL_URL, OGL_ATTR,
                 "Polling divisions are redrawn for each general election. No names or internal points in this "
                 "file; codes match the 'Polling Division Number' in Elections Canada poll-by-poll results.")
    with Run(conn, src) as run:
        raw = fetch(EC_VECTOR.format(f=f), cache_name=f"ec_{f}", max_age_days=60)
        run.hash(raw)
        parts: dict[str, dict] = defaultdict(lambda: {"area": 0.0})
        for r in read_dbf(zip_member(raw, ".dbf")):
            key = f"{r['FED_NUM']}-{r['PD_NUM_SFX']}"
            p = parts[key]
            p["area"] += fnum(r["SHAPE_Area"]) or 0
            p.update(fed=r["FED_NUM"], num=r["PD_NUM"], sfx=r["PD_NUM_SFX"], type=r["PD_TYPE"], adv=r["ADV_POLL_N"])
        fed_names = {r[0]: r[1] for r in conn.execute(
            "SELECT code, name FROM geographies WHERE level='federal_electoral_district'")}
        out = []
        for key, p in sorted(parts.items()):
            prov = PROVINCES[p["fed"][:2]]
            out.append({"id": f"ca:polling_division:{key}", "country": "CA", "level": "polling_division",
                        "code": key, "name": f"Polling division {p['sfx']}",
                        "full_name": f"Polling division {p['sfx']}, {fed_names.get(p['fed'], p['fed'])} ({prov[0]})",
                        "parent_id": f"ca:federal_electoral_district:{p['fed']}", "region": prov[0],
                        "land_sqmi": round(p["area"] / SQM_PER_SQMI, 4),
                        "extra": {"pd_num": p["num"], "pd_num_sfx": p["sfx"], "pd_type": p["type"],
                                  "advance_poll_district": p["adv"]}})
        run.upsert(out)


def run_all(conn: sqlite3.Connection) -> None:
    provinces(conn)
    census_geography(conn)
    ridings(conn)
    polling_divisions(conn)


# ---------- Provincial electoral districts and polling divisions (registry: precinct_sources.json) ----------

ABBR_TO_CODE = {v[0]: k for k, v in PROVINCES.items()}


def _safe(key: str) -> str:
    import re

    return re.sub(r"[^A-Za-z0-9._~-]+", "_", key).strip("_")


def _area_sqmi(geoms):
    import numpy as np
    import shapely
    from pyproj import Transformer

    tf = Transformer.from_crs(4326, 3347, always_xy=True)  # Statistics Canada Lambert (equal-area enough for sq mi)
    proj = shapely.transform(geoms, lambda xy: np.column_stack(tf.transform(xy[:, 0], xy[:, 1])))
    return shapely.area(proj) / SQM_PER_SQMI


def provincial(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    import re

    import shapely

    from . import geom
    from .precincts_current import registry, usable

    for kind in ("provincial_electoral_district", "provincial_polling_division"):
        for s in registry(kind):
            prov = s["jurisdiction"]
            if s["country"] != "CA" or not usable(s) or (only and prov not in only):
                continue
            code = ABBR_TO_CODE[prov]
            src = Source(f"ca-{prov.lower()}-{kind.replace('_', '-')}", f"{PROVINCES[code][1]} {kind.replace('_', ' ')}s "
                         f"({s.get('vintage')})", s.get("publisher") or "", s.get("dataset_page") or s["download_url"],
                         s.get("license") or "unclear", s.get("vintage") or "", 180,
                         notes=f"Commercial use: {s.get('commercial_ok')}. {s.get('notes') or ''}".strip()[:900])
            try:
                with Run(conn, src) as run:
                    keys, layer = geom.keyed(geom.load(s), s.get("id_fields"), bool(s.get("dissolve")))
                    run.hash(f"{len(layer)}:{s['download_url']}".encode())
                    reps = shapely.point_on_surface(layer.geoms)
                    areas = _area_sqmi(layer.geoms)
                    parents = {}
                    if kind == "provincial_polling_division":
                        # Parent district: the district polygon containing each division's interior point.
                        dsrc = next((d for d in registry("provincial_electoral_district")
                                     if d["jurisdiction"] == prov and usable(d)), None)
                        if dsrc:
                            dcodes, dl = geom.keyed(geom.load(dsrc), dsrc.get("id_fields"), bool(dsrc.get("dissolve")))
                            hit = geom.assign_points(dl, shapely.get_y(reps), shapely.get_x(reps))
                            parents = {i: f"ca:provincial_electoral_district:{code}-{_safe(dcodes[h])}"
                                       for i, h in enumerate(hit) if h >= 0}
                    seen: dict[str, dict] = {}
                    # Districts are rows; polling divisions point at the district containing them.
                    for i, a in enumerate(layer.attrs):
                        num = _safe(keys[i])
                        gid = f"ca:{kind}:{code}-{num}"
                        name = str(a.get(s.get("name_field")) or "").strip() or (
                            f"Polling division {num}" if kind == "provincial_polling_division" else num)
                        if gid in seen:  # multipart features: accumulate area
                            seen[gid]["land_sqmi"] = round((seen[gid]["land_sqmi"] or 0) + float(areas[i]), 3)
                            continue
                        pt = reps[i]
                        seen[gid] = {
                            "id": gid, "country": "CA", "level": kind, "code": num, "name": name,
                            "full_name": f"{name} ({PROVINCES[code][1]})",
                            "parent_id": parents.get(i, f"ca:province:{code}"), "region": prov,
                            "land_sqmi": round(float(areas[i]), 3),
                            "lat": round(pt.y, 7) if not pt.is_empty else None,
                            "lon": round(pt.x, 7) if not pt.is_empty else None,
                            "extra": {k: (v if isinstance(v, (str, int, float, bool)) else str(v)) for k, v in a.items()
                                      if v not in (None, "") and not k.lower().startswith("shape")},
                        }
                    run.upsert(list(seen.values()))
                    from election_atlas import boundaries
                    boundaries.store(conn, ((f"ca:{kind}:{code}-{_safe(k)}", g) for k, g in zip(keys, layer.geoms)),
                                     src.id)
                    # Drop rows this source no longer has; re-point any children to the province first.
                    gone = [r[0] for r in conn.execute("SELECT id FROM geographies WHERE source_id=?", (src.id,))
                            if r[0] not in seen]
                    for gid in gone:
                        conn.execute("UPDATE geographies SET parent_id=? WHERE parent_id=?", (f"ca:province:{code}", gid))
                        conn.execute("DELETE FROM geographies WHERE id=?", (gid,))
            except Exception as e:
                print(f"    {prov} {kind}: FAILED {type(e).__name__}: {e}")
