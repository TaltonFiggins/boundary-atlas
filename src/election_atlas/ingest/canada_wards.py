"""City council wards for Canada's largest cities, each from the city's own open-data boundary file.

Level `council_district`, like US council districts: id 'ca:council_district:<census subdivision code>-<ward>',
e.g. 'ca:council_district:3520005-10' (Toronto Ward 10); parent = the city ('ca:census_subdivision:3520005').
The rows ride in the local patch (`ingest.patch export`), so load them into the same build atlas as the US districts:

  uv run python -m election_atlas.ingest.canada_wards [--from DIR]     # DIR holds <key>.geojson files

Without --from each file is downloaded from the city's portal (Montréal's portal refuses some clients; save the file
with a browser and pass --from). Councillors are not taken from the boundary files: they are rows in
`roster_inputs/local_officials.csv`, keyed on these ids, and reach the server through the roster patch.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import unicodedata
import sys
from pathlib import Path

import numpy as np
import shapely

from election_atlas import boundaries
from election_atlas.db import connect

from .canada import _area_sqmi
from .common import Run, Source, fetch

CITIES = [
    {"key": "toronto", "csd": "3520005", "region": "ON", "province": "Ontario", "city": "Toronto",
     "url": "https://ckan0.cf.opendata.inter.prod-toronto.ca/dataset/5e7a8234-f805-43ac-820f-03d7c360b588/resource/"
            "737b29e0-8329-4260-b6af-21555ab24f28/download/city-wards-data-4326.geojson",
     "page": "https://open.toronto.ca/dataset/city-wards/", "field": "AREA_SHORT_CODE", "name_field": "AREA_NAME",
     "wards": 25, "label": "Ward", "body": "Toronto City Council", "title": "Councillor",
     "publisher": "City of Toronto (Open Data)", "license": "Open Government Licence – Toronto",
     "vintage": "25-ward model in force since the 2018 election (used again on 2026-10-26)"},
    {"key": "montreal", "csd": "2466023", "region": "QC", "province": "Quebec", "city": "Montréal",
     "url": "https://donnees.montreal.ca/dataset/70acec75-c2b4-4d26-a399-facc7b0ad9bf/resource/"
            "fa1f8cfc-cdbf-42fd-9979-32c16b68b5ca/download/districts-electoraux-2025.json",
     "page": "https://donnees.montreal.ca/dataset/districts-electoraux", "field": "NO_DISTRICT",
     "name_field": "NOM_DISTRICT", "borough_field": "NOM_ARR", "wards": 58, "label": "District",
     "body": "Montréal City Council", "title": "City Councillor",
     "publisher": "Ville de Montréal (données ouvertes)", "license": "CC BY 4.0",
     "vintage": "Electoral districts of the 2025-11-02 election"},
    {"key": "calgary", "csd": "4806016", "region": "AB", "province": "Alberta", "city": "Calgary",
     "url": "https://data.calgary.ca/resource/tz8z-hyaz.geojson?$limit=50",
     "page": "https://data.calgary.ca/d/tz8z-hyaz", "field": "ward_num", "name_field": None, "wards": 14,
     "label": "Ward", "body": "Calgary City Council", "title": "Councillor",
     "publisher": "City of Calgary (Open Calgary)", "license": "Open Government Licence – City of Calgary",
     "vintage": "Wards in force for the 2025-10-20 election"},
    {"key": "ottawa", "csd": "3506008", "region": "ON", "province": "Ontario", "city": "Ottawa",
     "url": "https://maps.ottawa.ca/arcgis/rest/services/Wards/MapServer/0/query?where=1%3D1&outFields=*&outSR=4326"
            "&f=geojson",
     "page": "https://open.ottawa.ca/datasets/925dfae1c59a45f6b1f643366ce74b37", "field": "WARD_NUM",
     "name_field": "WARD_NAME_EN", "wards": 24, "label": "Ward", "body": "Ottawa City Council", "title": "Councillor",
     "publisher": "City of Ottawa (Open Ottawa)", "license": "Open Government Licence – City of Ottawa v2.0",
     "vintage": "Wards 2026-2030 (By-law 2021-3 as amended by By-law 2025-5), used for the 2026-10-26 election"},
    {"key": "edmonton", "csd": "4811061", "region": "AB", "province": "Alberta", "city": "Edmonton",
     "url": None, "page": "https://data.edmonton.ca/", "field": "name_1", "name_field": "name_2", "named": True,
     "wards": 12, "label": "Ward", "body": "Edmonton City Council", "title": "Councillor",
     "publisher": "City of Edmonton (Open Data)", "license": "City of Edmonton Open Data Terms of Use",
     "vintage": "Named wards in force since 2021-10-18, used for the 2025-10-20 election"},
    {"key": "mississauga", "csd": "3521005", "region": "ON", "province": "Ontario", "city": "Mississauga",
     "url": None, "page": "https://data.mississauga.ca/", "field": "WARD", "name_field": None, "wards": 11,
     "label": "Ward", "body": "Mississauga City Council", "title": "Councillor",
     "publisher": "City of Mississauga (Open Data)", "license": "Open Government Licence – Mississauga",
     "vintage": "Wards used for the 2026-10-26 election"},
    {"key": "winnipeg", "csd": "4611040", "region": "MB", "province": "Manitoba", "city": "Winnipeg",
     "url": "https://data.winnipeg.ca/resource/t4cg-yaxs.geojson", "page": "https://data.winnipeg.ca/d/t4cg-yaxs",
     "field": "number", "name_field": "name", "wards": 15, "label": "Ward", "body": "Winnipeg City Council",
     "title": "Councillor", "publisher": "City of Winnipeg (Open Data)", "license": "City of Winnipeg Open Data",
     "vintage": "Electoral wards used for the 2026-10-28 election"},
    {"key": "brampton", "csd": "3521010", "region": "ON", "province": "Ontario", "city": "Brampton",
     "url": None, "page": "https://geohub.brampton.ca/", "field": "WARD", "name_field": None, "wards": 10,
     "label": "Ward", "body": "Brampton City Council", "title": "Councillor",
     "publisher": "City of Brampton (GeoHub)", "license": "Open Government Licence – Brampton",
     "vintage": "Wards used for the 2026-10-26 election"},
    {"key": "hamilton", "csd": "3525005", "region": "ON", "province": "Ontario", "city": "Hamilton",
     "url": None, "page": "https://open.hamilton.ca/", "field": "WARD", "name_field": None, "wards": 15,
     "label": "Ward", "body": "Hamilton City Council", "title": "Councillor",
     "publisher": "City of Hamilton (Open Hamilton)", "license": "Open Government Licence – Hamilton",
     "vintage": "Wards used for the 2026-10-26 election"},
]


def source_for(c: dict) -> Source:
    return Source(f"ca-council-{c['key']}", f"{c['city']} council {c['label'].lower()}s", c["publisher"], c["page"],
                  c["license"], c["vintage"], 180,
                  notes="Ward lines from the city's own open-data file; councillors in local_officials.csv.")


def ward_code(raw) -> str:
    """'07' -> '7', 'WARD 5' -> '5'; a named ward ('O-day'min') -> 'o-day-min'."""
    s = re.sub(r"(?i)^ward\s+", "", str(raw).strip())
    if s.isdigit():
        return str(int(s))
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def wards(c: dict, data: dict) -> list[dict]:
    """One row per ward: code, name, shape (parts with the same code dissolved)."""
    parts: dict[str, list] = {}
    names: dict[str, str] = {}
    borough: dict[str, str] = {}
    for f in data["features"]:
        p, g = f.get("properties") or {}, f.get("geometry")
        if g is None or p.get(c["field"]) in (None, ""):
            continue
        code = ward_code(p[c["field"]])
        parts.setdefault(code, []).append(shapely.from_geojson(json.dumps(g)))
        if c.get("name_field") and p.get(c["name_field"]):
            names[code] = str(p[c["name_field"]]).strip()
        if c.get("borough_field") and p.get(c["borough_field"]):
            borough[code] = str(p[c["borough_field"]]).strip()
    out = []
    for code in sorted(parts, key=lambda x: (not x.isdigit(), int(x) if x.isdigit() else 0, x)):
        ps = parts[code]
        shape = ps[0] if len(ps) == 1 else shapely.union_all(np.array(ps, dtype=object))
        own = names.get(code)
        if c["label"] == "Ward" and not c.get("named"):
            name = f"Ward {code}" + (f" ({own})" if own else "")
        else:
            name = own or f"{c['label']} {code}"   # Montréal districts, Edmonton's named wards
        out.append({"code": code, "name": name, "borough": borough.get(code), "shape": shape})
    return out


def load_city(conn: sqlite3.Connection, c: dict, data: dict) -> int:
    parent_id = f"ca:census_subdivision:{c['csd']}"
    if not conn.execute("SELECT 1 FROM geographies WHERE id = ?", (parent_id,)).fetchone():
        raise RuntimeError(f"{parent_id} is not in the atlas")
    ws = wards(c, data)
    if len(ws) != c["wards"]:
        raise RuntimeError(f"{c['city']}: {len(ws)} wards in the file, expected {c['wards']}")
    shapes = np.array([w["shape"] for w in ws], dtype=object)
    total, covered = float(sum(g.area for g in shapes)), float(shapely.union_all(shapes).area)
    if covered and total / covered > 1.05:
        raise RuntimeError(f"{c['city']}: wards overlap ({total / covered:.2f}x their combined area)")
    area = _area_sqmi(shapes)
    ids = [f"ca:council_district:{c['csd']}-{w['code']}" for w in ws]
    rows = []
    for gid, w, a in zip(ids, ws, area):
        pt = shapely.point_on_surface(w["shape"])
        rows.append({
            "id": gid, "country": "CA", "level": "council_district", "code": f"{c['csd']}-{w['code']}",
            "name": w["name"], "full_name": f"{c['city']} {w['name']}, {c['province']}", "parent_id": parent_id,
            "region": c["region"], "land_sqmi": round(float(a), 3), "lat": round(pt.y, 7), "lon": round(pt.x, 7),
            "population": None, "vintage": c["vintage"],
            "extra": {"body": c["body"], "member_title": c["title"], "district": w["code"], "of": c["city"],
                      **({"borough": w["borough"]} if w["borough"] else {})},
        })
    src = source_for(c)
    with Run(conn, src) as run:
        run.hash(json.dumps([[r["id"], r["name"]] for r in rows], sort_keys=True).encode())
        run.hash(shapely.to_wkb(shapely.union_all(shapes)))
        old = [r[0] for r in conn.execute("SELECT id FROM geographies WHERE parent_id = ? AND level = 'council_district'",
                                          (parent_id,))]
        for g in old:
            conn.execute("DELETE FROM geo_links WHERE from_id = ? OR to_id = ?", (g, g))
            conn.execute("DELETE FROM officials WHERE geo_id = ?", (g,))
            if g not in ids:
                conn.execute("DELETE FROM boundaries WHERE id = ?", (g,))
                conn.execute("DELETE FROM geographies WHERE id = ?", (g,))
        run.upsert(rows)
        stored = boundaries.store(conn, list(zip(ids, shapes)), src.id)
    conn.commit()
    return stored


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--from", dest="src", help="folder with <key>.geojson files (default: download)")
    ap.add_argument("--only", help="comma-separated city keys")
    a = ap.parse_args(argv)
    conn = connect()
    for c in CITIES:
        if a.only and c["key"] not in a.only.split(","):
            continue
        if not a.src and not c["url"]:
            sys.exit(f"{c['city']}: no direct download on file; save {c['key']}.geojson from {c['page']} and pass --from")
        raw = (Path(a.src) / f"{c['key']}.geojson").read_bytes() if a.src else fetch(c["url"], max_age_days=1)
        if not raw:
            print(f"{c['city']}: download failed", file=sys.stderr)
            continue
        n = load_city(conn, c, json.loads(raw))
        print(f"{c['city']}: {n} wards stored")


if __name__ == "__main__":
    main()
