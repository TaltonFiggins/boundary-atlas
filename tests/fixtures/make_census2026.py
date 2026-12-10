"""Regenerates tests/fixtures/census2026/*.zip: tiny TIGER/Line-shaped shapefiles (real Census field names, invented
boxes around the Essex County, NJ fixture of tests/conftest.py) for the school district, metro area and tribal area
loaders. Run: uv run python tests/fixtures/make_census2026.py"""

import io
import zipfile
from pathlib import Path

import numpy as np
import pyogrio
import shapely

OUT = Path(__file__).parent / "census2026"
box = shapely.box


def write(name: str, member: str, fields: list[tuple[str, str]], rows: list[tuple]) -> None:
    """rows: (geometry, *values in field order). Writes a shapefile (EPSG:4269, like TIGER) into a zip."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        shp = Path(d) / f"{member}.shp"
        data = [np.array([r[i + 1] for r in rows], dtype=object if t == "str" else float) for i, (_, t) in enumerate(fields)]
        pyogrio.raw.write(shp, np.array([shapely.to_wkb(r[0]) for r in rows], dtype=object), data,
                          [n for n, _ in fields], geometry_type="Polygon", crs="EPSG:4269", driver="ESRI Shapefile")
        with zipfile.ZipFile(OUT / name, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(Path(d).iterdir()):
                z.write(f, f.name)


def school(code: str, lea: str, rows: list[tuple]) -> None:
    fields = [("STATEFP", "str"), (lea, "str"), ("GEOID", "str"), ("NAME", "str"), ("LSAD", "str"), ("LOGRADE", "str"),
              ("HIGRADE", "str"), ("MTFCC", "str"), ("SDTYP", "str"), ("FUNCSTAT", "str"), ("ALAND", "float"),
              ("AWATER", "float"), ("INTPTLAT", "str"), ("INTPTLON", "str")]
    mt = {"unsd": "G5420", "elsd": "G5400", "scsd": "G5410"}[code]
    out = []
    for geom, geoid, name, lo, hi, func in rows:
        c = geom.centroid
        out.append((geom, "34", geoid[2:], geoid, name, "00", lo, hi, mt, "", func, float(geom.area * 9.6e9), 0.0,
                    f"{c.y:+.7f}", f"{c.x:+.7f}"))
    write(f"tl_2026_34_{code}.zip", f"tl_2026_34_{code}", fields, out)


OUT.mkdir(parents=True, exist_ok=True)
# Unified: the north-west of the county; a "not defined" placeholder in the north-east.
school("unsd", "UNSDLEA", [
    (box(-74.40, 40.75, -74.25, 40.90), "3400010", "Test Township School District", "PK", "12", "E"),
    (box(-74.25, 40.75, -74.10, 40.90), "3499997", "School District Not Defined", "", "", "F"),
])
# A dual system in the south: elementary and secondary overlap; the fictitious "(9-12)" district is the high-school
# part of a unified district, drawn beside it (Census puts these over elementary districts, never over a unified one).
school("elsd", "ELSDLEA", [(box(-74.25, 40.60, -74.10, 40.75), "3400020", "Test Elementary School District", "KG", "08", "E")])
school("scsd", "SCSDLEA", [
    (box(-74.30, 40.60, -74.10, 40.75), "3400030", "Test Regional High School District", "09", "12", "E"),
    (box(-74.40, 40.60, -74.30, 40.75), "3499001", "Test Township School District (9-12)", "09", "12", "F"),
])
cbsa_fields = [("CSAFP", "str"), ("CBSAFP", "str"), ("GEOID", "str"), ("GEOIDFQ", "str"), ("NAME", "str"),
               ("NAMELSAD", "str"), ("LSAD", "str"), ("MEMI", "str"), ("MTFCC", "str"), ("ALAND", "float"),
               ("AWATER", "float"), ("INTPTLAT", "str"), ("INTPTLON", "str")]
write("tl_2026_us_cbsa.zip", "tl_2026_us_cbsa", cbsa_fields, [
    (box(-74.45, 40.55, -73.95, 40.95), "", "99990", "99990", "310M700US99990", "Testville-Newark, NJ-NY",
     "Testville-Newark, NJ-NY Metro Area", "M1", "1", "G3110", 2.0e9, 1.0e8, "+40.7500000", "-074.2000000"),
    (box(-75.50, 39.00, -75.00, 39.50), "", "99991", "99991", "310M700US99991", "Smallton, NJ",
     "Smallton, NJ Micro Area", "M2", "2", "G3110", 9.0e8, 1.0e7, "+39.2500000", "-075.2500000"),
])
aiannh_fields = [("AIANNHCE", "str"), ("AIANNHNS", "str"), ("GEOID", "str"), ("GEOIDFQ", "str"), ("NAME", "str"),
                 ("NAMELSAD", "str"), ("LSAD", "str"), ("CLASSFP", "str"), ("COMPTYP", "str"), ("AIANNHR", "str"),
                 ("MTFCC", "str"), ("FUNCSTAT", "str"), ("ALAND", "float"), ("AWATER", "float"), ("INTPTLAT", "str"),
                 ("INTPTLON", "str")]
def tribal(geom, ce, comp, name, lsad_name, lsad, cls, mt, func):
    c = geom.centroid
    return (geom, ce, "00000000", f"{ce}{comp}", f"2520000US{ce}{comp}", name, lsad_name, lsad, cls, comp, "F", mt, func,
            float(geom.area * 9.6e9), 0.0, f"{c.y:+.7f}", f"{c.x:+.7f}")
write("tl_2026_us_aiannh.zip", "tl_2026_us_aiannh", aiannh_fields, [
    tribal(box(-74.35, 40.62, -74.25, 40.72), "9990", "R", "Test Nation", "Test Nation Reservation", "78", "D2", "G2101", "A"),
    tribal(box(-74.14, 40.65, -74.06, 40.70), "9990", "T", "Test Nation", "Test Nation Off-Reservation Trust Land", "80", "D5", "G2102", "A"),
    tribal(box(-74.30, 40.62, -74.20, 40.70), "9991", "R", "Testfolk", "Testfolk Alaska Native Village Statistical Area", "B9", "E1", "G2130", "S"),
])
print(sorted(p.name for p in OUT.iterdir()))
