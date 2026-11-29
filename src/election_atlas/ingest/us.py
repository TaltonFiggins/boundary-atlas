"""US geographies from the Census Bureau (public domain, 17 U.S.C. 105)."""

from __future__ import annotations

import csv
import io
import sqlite3

from .common import Run, Source, fetch, fnum, read_dbf, zip_member

CENSUS_LICENSE = "Public domain (U.S. Government work, 17 U.S.C. 105)"
CENSUS_TERMS = "https://www.census.gov/about/policies/open-gov/open-data.html"
GAZ = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/{y}_Gazetteer/{y}_Gaz_{f}.zip"
GAZ_YEAR = "2025"

STATES = {  # FIPS: (USPS, name)
    "01": ("AL", "Alabama"), "02": ("AK", "Alaska"), "04": ("AZ", "Arizona"), "05": ("AR", "Arkansas"),
    "06": ("CA", "California"), "08": ("CO", "Colorado"), "09": ("CT", "Connecticut"), "10": ("DE", "Delaware"),
    "11": ("DC", "District of Columbia"), "12": ("FL", "Florida"), "13": ("GA", "Georgia"), "15": ("HI", "Hawaii"),
    "16": ("ID", "Idaho"), "17": ("IL", "Illinois"), "18": ("IN", "Indiana"), "19": ("IA", "Iowa"),
    "20": ("KS", "Kansas"), "21": ("KY", "Kentucky"), "22": ("LA", "Louisiana"), "23": ("ME", "Maine"),
    "24": ("MD", "Maryland"), "25": ("MA", "Massachusetts"), "26": ("MI", "Michigan"), "27": ("MN", "Minnesota"),
    "28": ("MS", "Mississippi"), "29": ("MO", "Missouri"), "30": ("MT", "Montana"), "31": ("NE", "Nebraska"),
    "32": ("NV", "Nevada"), "33": ("NH", "New Hampshire"), "34": ("NJ", "New Jersey"), "35": ("NM", "New Mexico"),
    "36": ("NY", "New York"), "37": ("NC", "North Carolina"), "38": ("ND", "North Dakota"), "39": ("OH", "Ohio"),
    "40": ("OK", "Oklahoma"), "41": ("OR", "Oregon"), "42": ("PA", "Pennsylvania"), "44": ("RI", "Rhode Island"),
    "45": ("SC", "South Carolina"), "46": ("SD", "South Dakota"), "47": ("TN", "Tennessee"), "48": ("TX", "Texas"),
    "49": ("UT", "Utah"), "50": ("VT", "Vermont"), "51": ("VA", "Virginia"), "53": ("WA", "Washington"),
    "54": ("WV", "West Virginia"), "55": ("WI", "Wisconsin"), "56": ("WY", "Wyoming"), "72": ("PR", "Puerto Rico"),
}
USPS_TO_FIPS = {v[0]: k for k, v in STATES.items()}


def _census(id: str, name: str, url: str, vintage: str, days: int, notes: str | None = None) -> Source:
    return Source(id, name, "U.S. Census Bureau", url, CENSUS_LICENSE, vintage, days, CENSUS_TERMS,
                  "Source: U.S. Census Bureau", notes)


def _gazetteer(f: str) -> tuple[list[dict], bytes]:
    url = GAZ.format(y=GAZ_YEAR, f=f)
    raw = fetch(url, cache_name=f"gaz_{GAZ_YEAR}_{f}.zip")
    text = zip_member(raw, ".txt").decode("utf-8-sig", "replace")
    rows = list(csv.DictReader(io.StringIO(text), delimiter="|"))
    return [{k.strip(): (v or "").strip() for k, v in r.items()} for r in rows], raw


def states(conn: sqlite3.Connection) -> None:
    src = _census("us-census-states", "US states, DC and Puerto Rico (FIPS)", "https://www.census.gov/library/reference/code-lists/ansi.html",
                  "2020", 365)
    with Run(conn, src) as run:
        run.hash(repr(sorted(STATES.items())).encode())
        run.upsert([{"id": "us:country:US", "country": "US", "level": "country", "code": "US", "name": "United States"}])
        run.upsert([
            {"id": f"us:state:{fips}", "country": "US", "level": "state", "code": fips, "name": name,
             "full_name": name, "parent_id": "us:country:US", "region": usps, "extra": {"usps": usps}}
            for fips, (usps, name) in STATES.items()
        ])


def counties(conn: sqlite3.Connection) -> None:
    url = GAZ.format(y=GAZ_YEAR, f="counties_national")
    with Run(conn, _census("us-census-gazetteer-counties", "Counties and equivalents (Gazetteer)", url, GAZ_YEAR, 90,
                            "Connecticut uses its 9 planning regions as county equivalents since 2022.")) as run:
        rows, raw = _gazetteer("counties_national")
        run.hash(raw)
        run.upsert([
            {"id": f"us:county:{r['GEOID']}", "country": "US", "level": "county", "code": r["GEOID"],
             "name": r["NAME"], "full_name": f"{r['NAME']}, {STATES[r['GEOID'][:2]][1]}",
             "parent_id": f"us:state:{r['GEOID'][:2]}", "region": r["USPS"], "land_sqmi": fnum(r["ALAND_SQMI"]),
             "lat": fnum(r["INTPTLAT"]), "lon": fnum(r["INTPTLONG"]), "extra": {"ansi": r.get("ANSICODE")}}
            for r in rows if r["GEOID"][:2] in STATES
        ])


def county_subdivisions(conn: sqlite3.Connection) -> None:
    url = GAZ.format(y=GAZ_YEAR, f="cousubs_national")
    with Run(conn, _census("us-census-gazetteer-cousubs", "County subdivisions: towns, townships, MCDs (Gazetteer)",
                            url, GAZ_YEAR, 90, "Where elections are run by town (New England, NJ, PA, MI, WI, ...).")) as run:
        rows, raw = _gazetteer("cousubs_national")
        run.hash(raw)
        run.upsert([
            {"id": f"us:county_subdivision:{r['GEOID']}", "country": "US", "level": "county_subdivision",
             "code": r["GEOID"], "name": r["NAME"],
             "full_name": f"{r['NAME']}, {STATES[r['GEOID'][:2]][1]}",
             "parent_id": f"us:county:{r['GEOID'][:5]}", "region": r["USPS"], "land_sqmi": fnum(r["ALAND_SQMI"]),
             "lat": fnum(r["INTPTLAT"]), "lon": fnum(r["INTPTLONG"]),
             "extra": {"ansi": r.get("ANSICODE"), "funcstat": r.get("FUNCSTAT")}}
            for r in rows if r["GEOID"][:2] in STATES and not r["GEOID"].endswith("00000")
        ])


def _district_name(level: str, code: str, gaz_name: str | None) -> str:
    if level == "congressional_district":
        n = code[2:]
        return "At-large congressional district" if n in ("00", "98") else f"Congressional District {int(n)}"
    return gaz_name or code


def districts(conn: sqlite3.Connection) -> None:
    for f, level, label in [
        ("119CDs_national", "congressional_district", "119th Congress congressional districts"),
        ("sldu_national", "state_senate_district", "State legislative districts, upper chamber"),
        ("sldl_national", "state_house_district", "State legislative districts, lower chamber"),
    ]:
        url = GAZ.format(y=GAZ_YEAR, f=f)
        src = _census(f"us-census-gazetteer-{level.replace('_', '-')}", f"{label} (Gazetteer)", url, GAZ_YEAR, 90,
                      "Mid-decade redistricting (e.g. court-ordered maps) can lag Census files; check state sources.")
        with Run(conn, src) as run:
            rows, raw = _gazetteer(f)
            run.hash(raw)
            out = []
            for r in rows:
                geoid, fips = r["GEOID"], r["GEOID"][:2]
                if fips not in STATES or geoid[2:].strip("Z") == "":
                    continue  # 'ZZ'/'ZZZ' = water / undefined
                name = _district_name(level, geoid, r.get("NAME"))
                out.append({
                    "id": f"us:{level}:{geoid}", "country": "US", "level": level, "code": geoid, "name": name,
                    "full_name": f"{STATES[fips][1]} {name}", "parent_id": f"us:state:{fips}", "region": r["USPS"],
                    "land_sqmi": fnum(r["ALAND_SQMI"]), "lat": fnum(r["INTPTLAT"]), "lon": fnum(r["INTPTLONG"]),
                })
            run.upsert(out)


VTD_URL = "https://www2.census.gov/geo/tiger/TIGER2020PL/LAYER/VTD/2020/tl_2020_{fips}_vtd20.zip"


def precincts(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    """2020 Census Voting Districts (VTDs): the only nationwide precinct layer. Many states have
    re-precincted since 2020, so state-specific current precinct files should override these."""
    src = _census("us-census-vtd-2020", "Voting districts / precincts (2020 Census VTDs, TIGER/Line PL 94-171)",
                  VTD_URL.format(fips="{fips}"), "2020", 365,
                  "Snapshot of precincts as of the 2020 redistricting data program. Not current everywhere; "
                  "states that did not participate, or re-precincted after 2020, need state-level sources.")
    from .precincts_current import covered_states
    current = covered_states()
    with Run(conn, src) as run:
        for fips, (usps, sname) in STATES.items():
            if only and usps not in only:
                continue
            level = "vtd_2020" if usps in current else "precinct"
            raw = fetch(VTD_URL.format(fips=fips), cache_name=f"vtd20_{fips}.zip", max_age_days=60)
            if raw is None:
                print(f"    {usps}: no VTD file")
                continue
            run.hash(raw)
            dbf = zip_member(raw, ".dbf")
            batch = []
            for r in read_dbf(dbf):
                geoid = r["GEOID20"]
                if r["VTDST20"].strip("Z") == "":
                    continue
                batch.append({
                    "id": f"us:{level}:{geoid}", "country": "US", "level": level, "code": geoid,
                    "name": r["NAME20"], "full_name": f"{r['NAMELSAD20']}, {sname}",
                    "parent_id": f"us:county:{fips}{r['COUNTYFP20']}", "region": usps,
                    "land_sqmi": round(int(r["ALAND20"] or 0) / 2589988.11, 4),
                    "lat": fnum(r["INTPTLAT20"]), "lon": fnum(r["INTPTLON20"]),
                    "extra": {"vtdst": r["VTDST20"], "vtdi": r["VTDI20"], "lsad": r["LSAD20"]},
                })
            # The 2025 county list reflects CT planning regions; 2020 VTDs point at old CT counties.
            known = {row[0] for row in conn.execute(
                "SELECT id FROM geographies WHERE level='county' AND region=?", (usps,))}
            for b in batch:
                if b["parent_id"] not in known:
                    b["parent_id"] = f"us:state:{fips}"
            run.upsert(batch)
            print(f"    {usps}: {len(batch):,} {'2020 VTDs (current precincts from state source)' if level == 'vtd_2020' else 'precincts'}")


POP_URLS = [
    "https://www2.census.gov/programs-surveys/popest/datasets/2020-2025/counties/totals/co-est2025-alldata.csv",
    "https://www2.census.gov/programs-surveys/popest/datasets/2020-2024/counties/totals/co-est2024-alldata.csv",
]


def populations(conn: sqlite3.Connection) -> None:
    for url in POP_URLS:
        raw = fetch(url, cache_name=url.rsplit("/", 1)[-1], max_age_days=90)
        if raw:
            break
    else:
        print("  population estimates: not found")
        return
    year = url.split("co-est")[1][:4]
    rows = list(csv.DictReader(io.StringIO(raw.decode("latin-1"))))
    col = f"POPESTIMATE{year}"
    with Run(conn, _census("us-census-popest-counties", f"Population estimates, states and counties (Vintage {year})",
                            url, f"July 1 {year}", 365)) as run:
        run.hash(raw)
        for r in rows:
            fips = r["STATE"] + r["COUNTY"]
            gid = f"us:state:{r['STATE']}" if r["SUMLEV"] == "040" else f"us:county:{fips}"
            conn.execute("UPDATE geographies SET population=? WHERE id=?", (int(r[col]), gid))
            run.rows += 1


def run_all(conn: sqlite3.Connection, only: list[str] | None = None) -> None:
    states(conn)
    counties(conn)
    county_subdivisions(conn)
    districts(conn)
    populations(conn)
    precincts(conn, only)
