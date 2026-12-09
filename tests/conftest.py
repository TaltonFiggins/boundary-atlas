"""A tiny fixture atlas (one NJ ZIP, two precincts, its county and districts) so tests don't need the 1 GB build.

ATLAS_DB must point at it before election_atlas.db is imported, so this runs at conftest import time.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

_DIR = Path(tempfile.mkdtemp(prefix="atlas-test-"))
os.environ["ATLAS_DB"] = str(_DIR / "atlas.db")
os.environ.setdefault("ATLAS_URL_SECRET", "test-secret")
os.environ.setdefault("PUBLIC_URL", "https://atlas.test")

import shapely  # noqa: E402

from election_atlas import boundaries  # noqa: E402
from election_atlas.db import connect, now, rebuild_fts  # noqa: E402

SRC = "test-source"


def box(w, s, e, n):
    return shapely.box(w, s, e, n)


# A 2 x 1 km-ish ZIP split down the middle into two precincts; the congressional line cuts precinct B.
ZIP = box(-74.20, 40.72, -74.16, 40.75)
PRECINCT_A = box(-74.20, 40.72, -74.18, 40.75)
PRECINCT_B = box(-74.18, 40.72, -74.16, 40.75)
COUNTY = box(-74.40, 40.60, -74.10, 40.90)
STATE = box(-75.60, 38.90, -73.80, 41.40)
CD10 = box(-74.40, 40.60, -74.17, 40.90)
CD08 = box(-74.17, 40.60, -74.00, 40.90)
LD29 = box(-74.30, 40.65, -74.10, 40.80)
NEWARK = box(-74.20, 40.72, -74.165, 40.75)
WEST_ORANGE = box(-74.13, 40.62, -74.10, 40.65)   # a township (no Census place of its own), inside the county
WARD_1 = box(-74.20, 40.735, -74.165, 40.75)      # Newark's two wards split it (and the ZIP) north / south
WARD_2 = box(-74.20, 40.72, -74.165, 40.735)
COMMISSION_3 = COUNTY                             # one county commissioner district covering the fixture county

EXTRA = {
    "us:council_district:3451000-1": {"body": "Municipal Council", "member_title": "Council Member", "district": "1", "of": "Newark"},
    "us:council_district:3451000-2": {"body": "Municipal Council", "member_title": "Council Member", "district": "2", "of": "Newark"},
    "us:county_district:34013-3": {"body": "Board of County Commissioners", "member_title": "County Commissioner",
                                   "district": "3", "of": "Essex County"},
}

GEOS = [
    # id, level, code, name, parent, shape, population, lat, lon
    ("us:country:US", "country", "US", "United States", None, None, 331_000_000, None, None),
    ("us:state:34", "state", "34", "New Jersey", "us:country:US", STATE, 9_290_000, 40.1, -74.6),
    ("us:county:34013", "county", "34013", "Essex County", "us:state:34", COUNTY, 850_000, 40.78, -74.25),
    ("us:zcta:07102", "zcta", "07102", "07102", "us:state:34", ZIP, 15_000, 40.735, -74.19),
    ("us:place:3451000", "place", "3451000", "Newark", "us:state:34", NEWARK, 311_549, 40.735, -74.18),
    ("us:county_subdivision:3401379800", "county_subdivision", "3401379800", "West Orange township", "us:county:34013",
     WEST_ORANGE, 48_000, 40.635, -74.115),
    ("us:council_district:3451000-1", "council_district", "3451000-1", "Ward 1", "us:place:3451000", WARD_1, 160_000, 40.742, -74.18),
    ("us:council_district:3451000-2", "council_district", "3451000-2", "Ward 2", "us:place:3451000", WARD_2, 151_000, 40.728, -74.18),
    ("us:county_district:34013-3", "county_district", "34013-3", "District 3", "us:county:34013", COMMISSION_3, 170_000, 40.78, -74.25),
    ("us:precinct:34013A", "precinct", "34013A", "Newark ward A", "us:county:34013", PRECINCT_A, 9_000, 40.735, -74.19),
    ("us:precinct:34013B", "precinct", "34013B", "Newark ward B", "us:county:34013", PRECINCT_B, 6_000, 40.735, -74.17),
    ("us:congressional_district:3410", "congressional_district", "3410", "Congressional District 10", "us:state:34",
     CD10, 780_000, 40.75, -74.25),
    ("us:congressional_district:3408", "congressional_district", "3408", "Congressional District 8", "us:state:34",
     CD08, 780_000, 40.75, -74.08),
    ("us:state_senate_district:34029", "state_senate_district", "34029", "State Senate District 29", "us:state:34",
     LD29, 230_000, 40.73, -74.2),
    ("us:state_house_district:34029", "state_house_district", "34029", "Assembly District 29", "us:state:34",
     LD29, 230_000, 40.73, -74.2),
]

LINKS = [
    ("us:zcta:07102", "us:precinct:34013A", "overlaps", 0.6),
    ("us:zcta:07102", "us:precinct:34013B", "overlaps", 0.4),
    ("us:zcta:07102", "us:county:34013", "within", 1.0),
    ("us:zcta:07102", "us:place:3451000", "overlaps", 0.9),
    ("us:zcta:07102", "us:council_district:3451000-1", "overlaps", 0.5),
    ("us:zcta:07102", "us:council_district:3451000-2", "overlaps", 0.4),
    ("us:zcta:07102", "us:county_district:34013-3", "within", 1.0),
    ("us:place:3451000", "us:county:34013", "within", 1.0),
    ("us:place:3451000", "us:congressional_district:3410", "overlaps", 0.85),
    ("us:place:3451000", "us:congressional_district:3408", "overlaps", 0.15),
    ("us:place:3451000", "us:state_senate_district:34029", "within", 1.0),
    ("us:place:3451000", "us:state_house_district:34029", "within", 1.0),
    ("us:zcta:07102", "us:congressional_district:3410", "overlaps", 0.9),
    ("us:zcta:07102", "us:congressional_district:3408", "overlaps", 0.1),
    ("us:zcta:07102", "us:state_senate_district:34029", "within", 1.0),
    ("us:zcta:07102", "us:state_house_district:34029", "within", 1.0),
    ("us:county:34013", "us:congressional_district:3410", "overlaps", 0.8),
    ("us:county:34013", "us:congressional_district:3408", "overlaps", 0.2),
    ("us:precinct:34013A", "us:congressional_district:3410", "within", 1.0),
    ("us:precinct:34013A", "us:state_senate_district:34029", "within", 1.0),
    ("us:precinct:34013A", "us:state_house_district:34029", "within", 1.0),
    ("us:precinct:34013B", "us:congressional_district:3410", "overlaps", 0.75),
    ("us:precinct:34013B", "us:congressional_district:3408", "overlaps", 0.25),
    ("us:precinct:34013B", "us:state_senate_district:34029", "within", 1.0),
    ("us:precinct:34013B", "us:state_house_district:34029", "within", 1.0),
]


def _build() -> None:
    c = connect()
    ts = now()
    c.execute("INSERT INTO sources (id, name, publisher, url, license, vintage, refresh_interval_days) "
              "VALUES (?, 'Test', 'Test', 'https://example.test', 'Public domain', '2020', 365)", (SRC,))
    for gid, level, code, name, parent, _, pop, lat, lon in GEOS:
        c.execute("INSERT INTO geographies (id, country, level, code, name, full_name, parent_id, region, lat, lon, "
                  "population, vintage, source_id, updated_at, extra) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (gid, "US", level, code, name,
                   f"ZIP Code Tabulation Area {code} (Essex County, New Jersey)" if level == "zcta" else name,
                   parent, None if level == "country" else "NJ", lat, lon, pop, "2020", SRC, ts,
                   json.dumps({"approximates": "USPS ZIP Code 07102"}) if level == "zcta" else
                   json.dumps({"kind": "city", "incorporated": True}) if level == "place" else
                   json.dumps(EXTRA[gid]) if gid in EXTRA else None))
    for g in GEOS:
        if g[5] is not None:
            boundaries.store(c, [(g[0], g[5])], f"{SRC}")
    c.executemany("INSERT INTO geo_links VALUES (?,?,?,?,?)", [(*link, SRC) for link in LINKS])
    c.executemany("INSERT INTO officials (id, geo_id, office, name, party, phone, website, contact_form, note, source_id, "
                  "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
        ("us:official:wikidata:Q1:3479800", "us:county_subdivision:3401379800", "Mayor", "Test Township Mayor", None, None,
         None, None, "From Wikidata (community-maintained); confirm on the city's website.", SRC, ts),
        ("us:official:bioguide:T000010", "us:congressional_district:3410", "U.S. Representative", "Test Rep Ten",
         "Democrat", "202-555-0110", "https://rep10.example.gov", None, None, SRC, ts),
        ("us:official:bioguide:S000001", "us:state:34", "U.S. Senator", "Senator One", "Democrat", "202-555-0001",
         "https://one.example.gov", "https://one.example.gov/contact", None, SRC, ts),
        ("us:official:bioguide:S000002", "us:state:34", "U.S. Senator", "Senator Two", "Republican", None,
         "https://two.example.gov", None, None, SRC, ts),
        ("us:official:openstates:mayor", "us:place:3451000", "Mayor", "Mayor Newark", None, "973-555-0100",
         "https://www.newarknj.gov/mayor", None, None, SRC, ts),
        ("us:official:openstates:leg29", "us:state_senate_district:34029", "State Senator", "Senator Twenty-Nine",
         "Democratic", "609-555-0029", "https://www.njleg.state.nj.us/s29", None, None, SRC, ts),
        ("us:official:local:3451000-1:council-one", "us:council_district:3451000-1", "Council Member", "Council One", None,
         None, "https://www.newarknj.gov/council", None,
         "From Newark's own official roster, read 2026-11-20. Seats change after each election: confirm on the linked website.",
         SRC, ts),
        ("us:official:local:34013-3:commissioner-three", "us:county_district:34013-3", "County Commissioner",
         "Commissioner Three", None, None, "https://essexcountynj.org/commissioners", None, None, SRC, ts),
    ])   # NJ-08 deliberately has no member: a vacancy; Newark's Ward 2 has no member on record
    c.executemany("INSERT INTO gov_links VALUES (?,?,?,?,?,?,?)", [
        ("us:place:3451000", "website", "https://www.newarknj.gov", "Official website", SRC, ts, 200),
        ("us:county:34013", "website", "https://essexcountynj.org", "Official website", SRC, ts, 200),
        ("us:place:3451000", "council", "https://www.newarknj.gov/council", "Newark Municipal Council", SRC, ts, None),
    ])
    c.commit()
    rebuild_fts(c)
    c.close()


_build()


@pytest.fixture(autouse=True)
def _fresh_demo_state(monkeypatch):
    """Each test starts with empty rate-limit buckets and an empty lookup cache."""
    from election_atlas import demo
    demo.LIMITER.hits.clear()
    demo.LIMITER.busy.clear()
    demo._cached_zcta.cache_clear()
    from election_atlas import server
    for lim in (server.MCP_LIMITER, server.DOWNLOAD_LIMITER):
        lim.hits.clear()
        lim.inflight.clear()
    from election_atlas import lookup
    if lookup.LIMITER is not None:
        lookup.LIMITER.hits.clear()
        lookup.LIMITER.inflight.clear()
    for v in ("DEMO_TRUST_PROXY", "DEMO_TRUST_CLOUDFLARE", "DONATE_URL", "CHECKOUT_URL"):
        monkeypatch.delenv(v, raising=False)
    yield
