"""School districts, metro areas, tribal areas: loaders, point lookups and the patch that ships them.

Everything runs on tiny TIGER-shaped fixtures (tests/fixtures/census2026, made by make_census2026.py) loaded into a
throwaway atlas; no network and no 1.8 GB database.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import shapely

from election_atlas import boundaries, server
from election_atlas.db import connect, now, rebuild_fts
from election_atlas.ingest import metro_areas, patch, school_districts, tribal_areas

FIX = Path(__file__).parent / "fixtures" / "census2026"
SRC = "test-base"
box = shapely.box

COUNTIES = [   # id, name, shape, internal point (lat, lon)
    ("us:county:34013", "Essex County", box(-74.40, 40.60, -74.10, 40.90), (40.75, -74.25)),
    ("us:county:34003", "Bergen County", box(-74.10, 40.60, -73.80, 40.90), (40.80, -74.00)),
    ("us:county:34011", "Cumberland County", box(-75.50, 39.00, -75.00, 39.50), (39.25, -75.25)),
    ("us:county:34027", "Morris County", box(-74.60, 41.00, -74.30, 41.30), (41.15, -74.45)),
]
STATE = box(-75.60, 38.90, -73.70, 41.40)


def _base_atlas(path: Path) -> sqlite3.Connection:
    """A state, four counties and their shapes, plus a council district that must survive every census patch."""
    c = connect(path)
    ts = now()
    c.execute("INSERT INTO sources (id, name, publisher, url, license, vintage, refresh_interval_days) "
              "VALUES (?, 'Test', 'Test', 'https://example.test', 'Public domain', '2025', 365)", (SRC,))
    rows = [("us:state:34", "state", "34", "New Jersey", None, 40.1, -74.6), *[
        (gid, "county", gid[-5:], name, "us:state:34", pt[0], pt[1]) for gid, name, _, pt in COUNTIES],
        ("us:council_district:3451000-1", "council_district", "3451000-1", "Ward 1", "us:state:34", 40.7, -74.2)]
    for gid, level, code, name, parent, lat, lon in rows:
        c.execute("INSERT INTO geographies (id, country, level, code, name, full_name, parent_id, region, lat, lon, "
                  "population, vintage, source_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (gid, "US", level, code, name, name, parent, "NJ", lat, lon, 1000, "2025", SRC, ts))
    boundaries.store(c, [("us:state:34", STATE)], SRC)
    boundaries.store(c, [(gid, shape) for gid, _, shape, _ in COUNTIES], SRC)
    c.commit()
    return c


def _fixture_download(url: str, folder: str, **_):
    name = url.rsplit("/", 1)[1]
    return FIX / name if (FIX / name).exists() else None


@pytest.fixture
def census_atlas(tmp_path, monkeypatch):
    """The base atlas with all three census layers loaded from the fixtures."""
    for mod in (school_districts, metro_areas, tribal_areas):
        monkeypatch.setattr(mod, "download", _fixture_download)
    c = _base_atlas(tmp_path / "atlas.db")
    school_districts.run(c, ["NJ"], population=False)
    metro_areas.run(c, population=False)
    tribal_areas.run(c, population=False)
    rebuild_fts(c)
    return c


@pytest.fixture
def served(census_atlas, tmp_path, monkeypatch):
    """The MCP tools reading the census atlas (read-only, like the hosted server)."""
    ro = connect(tmp_path / "atlas.db", readonly=True)
    monkeypatch.setattr(server, "_conn", ro)
    monkeypatch.setattr(server, "_REGION_LEVELS", None)
    yield server
    ro.close()


def _levels(res: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in res["results"]:
        out.setdefault(r["level"], []).append(r["id"])
    return out


# ---------- school districts ----------

def test_school_district_rows_keep_geoid_leaid_grades_and_area(census_atlas):
    r = census_atlas.execute("SELECT * FROM geographies WHERE id = 'us:school_district_unified:3400010'").fetchone()
    assert (r["name"], r["code"], r["region"], r["parent_id"]) == ("Test Township School District", "3400010", "NJ", "us:state:34")
    x = json.loads(r["extra"])
    assert (x["geoid"], x["leaid"], x["lea_code"], x["type"]) == ("3400010", "3400010", "00010", "unified")
    assert (x["lowest_grade"], x["highest_grade"], x["grades"]) == ("PK", "12", "PK-12")
    assert r["land_sqmi"] > 50 and r["lat"] and r["lon"]
    el = json.loads(census_atlas.execute("SELECT extra FROM geographies WHERE level = 'school_district_elementary'").fetchone()[0])
    sc = json.loads(census_atlas.execute("SELECT extra FROM geographies WHERE id = 'us:school_district_secondary:3400030'").fetchone()[0])
    assert (el["grades"], sc["grades"]) == ("KG-8", "9-12")


def test_not_defined_placeholder_is_skipped_and_fictitious_districts_have_no_nces_id(census_atlas):
    counts = dict(census_atlas.execute("SELECT level, COUNT(*) FROM geographies WHERE level LIKE 'school_district%' GROUP BY 1"))
    assert counts == {"school_district_unified": 1, "school_district_elementary": 1, "school_district_secondary": 2}
    assert census_atlas.execute("SELECT COUNT(*) FROM geographies WHERE name = 'School District Not Defined'").fetchone()[0] == 0
    fic = json.loads(census_atlas.execute("SELECT extra FROM geographies WHERE code = '3499001'").fetchone()[0])
    assert fic["fictitious"] is True and fic["leaid"] is None and fic["geoid"] == "3499001"
    assert census_atlas.execute("SELECT COUNT(*) FROM boundaries WHERE id LIKE 'us:school_district%'").fetchone()[0] == 4


def test_reloading_is_idempotent_and_drops_districts_a_state_no_longer_reports(census_atlas, monkeypatch):
    school_districts.run(census_atlas, ["NJ"], population=False)
    assert census_atlas.execute("SELECT COUNT(*) FROM geographies WHERE level LIKE 'school_district%'").fetchone()[0] == 4
    census_atlas.execute("INSERT INTO geographies (id, country, level, code, name, parent_id, region, vintage, source_id, "
                         "updated_at) VALUES ('us:school_district_unified:3400099', 'US', 'school_district_unified', "
                         "'3400099', 'Merged Away SD', 'us:state:34', 'NJ', '2025', ?, ?)",
                         ("us-census-tiger2026-unsd", now()))
    school_districts.run(census_atlas, ["NJ"], population=False)
    assert census_atlas.execute("SELECT COUNT(*) FROM geographies WHERE code = '3400099'").fetchone()[0] == 0


@pytest.mark.parametrize("lat,lon,expected", [
    (40.80, -74.35, {"school_district_unified": ["us:school_district_unified:3400010"]}),   # unified district: one
    (40.65, -74.15, {"school_district_elementary": ["us:school_district_elementary:3400020"],   # dual system: both
                     "school_district_secondary": ["us:school_district_secondary:3400030"]}),
    (40.65, -74.28, {"school_district_secondary": ["us:school_district_secondary:3400030"]}),   # secondary only here
])
def test_a_point_returns_every_school_district_it_is_in(served, lat, lon, expected):
    got = _levels(served.locate_point(lat, lon))
    assert {k: v for k, v in got.items() if k.startswith("school_district")} == expected
    assert "not_found" not in served.locate_point(lat, lon) or not any(
        lvl.startswith("school_district") for lvl in served.locate_point(lat, lon)["not_found"])


def test_school_levels_filter_and_a_point_outside_every_district_is_not_snapped(served):
    res = served.locate_point(40.65, -74.15, levels=["school_district_elementary"])
    assert [r["id"] for r in res["results"]] == ["us:school_district_elementary:3400020"]
    # In Essex County but inside no district (the "not defined" corner): nothing, and no 1 km snap to a neighbour.
    res = served.locate_point(40.85, -74.15, levels=["county", "school_district_unified", "school_district_elementary",
                                                     "school_district_secondary"])
    assert [r["level"] for r in res["results"]] == ["county"]
    assert set(res["not_found"]) >= {"school_district_unified", "school_district_elementary", "school_district_secondary"}


def test_address_lookup_returns_school_districts(served, monkeypatch):
    from election_atlas import demo
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 TEST ST, NEWARK, NJ", "lat": 40.65, "lon": -74.15})
    res = served.lookup_address("1 Test St, Newark, NJ")
    lv = _levels(res)
    assert lv["school_district_elementary"] and lv["school_district_secondary"] and "school_district_unified" not in lv


def test_school_districts_are_searchable_and_listed(served):
    res = served.search_geographies("Test Regional High School", level="school_district_secondary")
    assert [r["id"] for r in res["results"]] == ["us:school_district_secondary:3400030"]
    assert served.list_geographies("US", "school_district_unified", region="NJ")["total"] == 1
    levels = {r["level"]: r["n"] for r in served.coverage_summary()["levels"]}
    assert levels["school_district_secondary"] == 2 and levels["metro_area"] == 2 and levels["tribal_area"] == 3
    fresh = {s["source_id"] for s in served.data_freshness()["sources"]}
    assert {"us-census-tiger2026-unsd", "us-census-tiger2026-elsd", "us-census-tiger2026-scsd",
            "us-census-tiger2026-cbsa", "us-census-tiger2026-aiannh"} <= fresh


# ---------- metro areas ----------

def test_metro_rows_and_county_links(census_atlas):
    m = census_atlas.execute("SELECT * FROM geographies WHERE id = 'us:metro_area:99990'").fetchone()
    x = json.loads(m["extra"])
    assert (m["name"], m["full_name"], m["region"]) == ("Testville-Newark, NJ-NY", "Testville-Newark, NJ-NY Metro Area", "NJ")
    assert (x["kind"], x["states"], x["lsad"]) == ("metropolitan", ["NJ", "NY"], "M1")
    assert json.loads(census_atlas.execute("SELECT extra FROM geographies WHERE code = '99991'").fetchone()[0])["kind"] == "micropolitan"
    links = {(a, b) for a, b in census_atlas.execute("SELECT from_id, to_id FROM geo_links WHERE to_id LIKE 'us:metro_area:%'")}
    assert links == {("us:county:34013", "us:metro_area:99990"), ("us:county:34003", "us:metro_area:99990"),
                     ("us:county:34011", "us:metro_area:99991")}      # Morris County is in no metro or micro area


def test_metro_area_through_the_tools(served):
    assert "us:metro_area:99990" in _levels(served.locate_point(40.70, -74.20))["metro_area"]
    assert "metro_area" not in _levels(served.locate_point(41.15, -74.45))
    assert "metro_area" not in (served.locate_point(41.15, -74.45).get("not_found") or [])
    inside = served.related_geographies("us:metro_area:99990", level="county")
    assert sorted(r["id"] for r in inside["results"]) == ["us:county:34003", "us:county:34013"]
    assert [r["id"] for r in served.related_geographies("us:county:34013")["results"]] == ["us:metro_area:99990"]
    assert served.get_geography("us:county:34013")["districts"][0]["level"] == "metro_area"


# ---------- tribal areas ----------

def test_tribal_names_codes_and_legal_vs_statistical(census_atlas):
    rows = {r["code"]: r for r in census_atlas.execute("SELECT * FROM geographies WHERE level = 'tribal_area'")}
    assert set(rows) == {"9990R", "9990T", "9991R"}
    res, trust, stat = (json.loads(rows[k]["extra"]) for k in ("9990R", "9990T", "9991R"))
    assert rows["9990R"]["name"] == "Test Nation Reservation" and rows["9990T"]["name"] == "Test Nation Off-Reservation Trust Land"
    assert (res["legal_or_statistical"], res["area_type"], res["funcstat"], res["aiannhce"]) == (
        "legal", "Federally recognized American Indian reservation or state reservation", "A", "9990")
    assert trust["area_type"] == "Off-reservation trust land" and trust["legal_or_statistical"] == "legal"
    assert (stat["legal_or_statistical"], stat["mtfcc"], stat["funcstat"]) == ("statistical", "G2130", "S")


def test_tribal_area_county_shares_and_state(census_atlas):
    w = dict(census_atlas.execute("SELECT to_id, weight FROM geo_links WHERE from_id = 'us:tribal_area:9990T'"))
    assert set(w) == {"us:county:34013", "us:county:34003"}
    assert abs(w["us:county:34013"] - 0.5) < 0.02 and abs(w["us:county:34003"] - 0.5) < 0.02   # straddles the county line
    r = census_atlas.execute("SELECT region, parent_id FROM geographies WHERE id = 'us:tribal_area:9990T'").fetchone()
    assert (r["region"], r["parent_id"]) == ("NJ", "us:state:34")
    assert census_atlas.execute("SELECT relation FROM geo_links WHERE from_id = 'us:tribal_area:9990R'").fetchone()[0] == "within"


def test_overlapping_tribal_areas_both_come_back_for_a_point(served):
    got = _levels(served.locate_point(40.65, -74.27))["tribal_area"]
    assert sorted(got) == ["us:tribal_area:9990R", "us:tribal_area:9991R"]
    assert "tribal_area" not in _levels(served.locate_point(40.85, -74.15))


# ---------- the patch ----------

def _count(c, level):
    return c.execute("SELECT COUNT(*) FROM geographies WHERE level = ?", (level,)).fetchone()[0]


def test_census_patch_round_trip(census_atlas, tmp_path):
    out = tmp_path / "atlas.patch.census.db"
    counts = patch.export(census_atlas, out, "census")
    assert counts["geographies"] == 4 + 2 + 3 and counts["boundaries"] == 9    # school + metro + tribal
    assert counts["geo_links"] == 3 + 4                                         # county->metro, tribal->county shares
    live = _base_atlas(tmp_path / "live" / "atlas.db")
    sources_before = live.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
    live.close()
    applied = patch.apply(tmp_path / "live" / "atlas.db", out)
    assert applied["geographies"] == counts["geographies"]
    live = connect(tmp_path / "live" / "atlas.db")
    for level in ("school_district_unified", "school_district_elementary", "school_district_secondary", "metro_area", "tribal_area"):
        assert _count(live, level) == _count(census_atlas, level)
    assert live.execute("SELECT COUNT(*) FROM boundaries").fetchone()[0] == census_atlas.execute("SELECT COUNT(*) FROM boundaries").fetchone()[0]
    assert live.execute("SELECT COUNT(*) FROM geo_links").fetchone()[0] == counts["geo_links"]
    assert live.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == sources_before + 5 + 2
    assert _count(live, "council_district") == 1 and _count(live, "county") == 4    # nothing else touched
    # the same atlas through the tools: a point in a school district, the search index rebuilt
    assert live.execute("SELECT COUNT(*) FROM geographies_fts WHERE geographies_fts MATCH 'Regional'").fetchone()[0] == 1
    patch.apply(tmp_path / "live" / "atlas.db", out)      # idempotent
    assert _count(live, "metro_area") == 2
    live.close()


def test_a_census_patch_replaces_only_its_own_layer(census_atlas, tmp_path):
    out = tmp_path / "atlas.patch.census.db"
    patch.export(census_atlas, out, "census")
    # local layer exports hold none of the census rows, and vice versa
    local = patch.export(census_atlas, tmp_path / "local.db", "local")
    assert local["geographies"] == 1 and local["boundaries"] == 0
    live = _base_atlas(tmp_path / "live.db")
    live.execute("INSERT INTO geographies (id, country, level, code, name, parent_id, region, vintage, source_id, updated_at) "
                 "VALUES ('us:school_district_unified:3400099', 'US', 'school_district_unified', '3400099', 'Old SD', "
                 "'us:state:34', 'NJ', '2025', ?, ?)", (SRC, now()))
    live.commit()
    live.close()
    patch.apply(tmp_path / "live.db", out)
    live = connect(tmp_path / "live.db")
    assert live.execute("SELECT COUNT(*) FROM geographies WHERE code = '3400099'").fetchone()[0] == 0   # old row replaced
    assert _count(live, "council_district") == 1                                                    # local layer kept
    live.close()
    # applying the local patch to a census-loaded atlas leaves every census row alone
    patch.apply(tmp_path / "live.db", tmp_path / "local.db")
    live = connect(tmp_path / "live.db")
    assert _count(live, "metro_area") == 2 and _count(live, "school_district_secondary") == 2
    live.close()


def test_apply_pending_takes_each_layer_and_renames_the_files(census_atlas, tmp_path):
    live = _base_atlas(tmp_path / "live" / "atlas.db")
    live.close()
    patch.export(census_atlas, tmp_path / "live" / "atlas.patch.census.db", "census")
    (tmp_path / "live" / "atlas.patch.db").write_bytes(b"not a database")
    assert patch.apply_pending(tmp_path / "live" / "atlas.db") is not None
    names = sorted(p.name for p in (tmp_path / "live").glob("atlas.patch*"))
    assert names == ["atlas.patch.census.applied.db", "atlas.patch.failed.db"]   # the bad local patch is set aside
    assert _count(connect(tmp_path / "live" / "atlas.db"), "tribal_area") == 3


def test_old_local_patches_without_a_layer_name_still_apply(census_atlas, tmp_path):
    out = tmp_path / "old.db"
    patch.export(census_atlas, out)
    c = sqlite3.connect(out)
    c.execute("DROP TABLE meta")            # a patch made before layers existed
    c.commit()
    c.close()
    live = _base_atlas(tmp_path / "live.db")
    live.close()
    assert patch.apply(tmp_path / "live.db", out)["geographies"] == 1


def test_data_freshness_pages_its_sources_and_gives_one_in_full(served):
    first = served.data_freshness(limit=2)
    assert len(first["sources"]) == 2 and first["next_offset"] == 2 and first["offset"] == 0
    assert first["totals"]["sources"] == first["matched"] > 2 and "recent_refreshes" in first
    assert all("notes" not in s for s in first["sources"])                    # the long notes come with one source
    second = served.data_freshness(limit=2, offset=2)
    assert second["sources"] and "recent_refreshes" not in second
    assert not {s["source_id"] for s in first["sources"]} & {s["source_id"] for s in second["sources"]}
    assert len(served.data_freshness(limit=5000)["sources"]) <= server.FRESHNESS_MAX
    found = served.data_freshness(query="TIGER2026 unsd")                     # every word, any case
    assert [s["source_id"] for s in found["sources"]] == ["us-census-tiger2026-unsd"] and found["matched"] == 1
    assert found["totals"]["sources"] == first["totals"]["sources"]            # totals are of everything
    assert served.data_freshness(query="no such publisher")["sources"] == []
    assert served.data_freshness(query="un")["matched"] == 0                   # two letters inside 'unsd': not a match
    assert served.data_freshness(query="us unsd")["matched"] == 1              # a short word matches a whole part
    assert all(s["overdue"] for s in served.data_freshness(overdue_only=True)["sources"])
    one = served.data_freshness(source_id="us-census-tiger2026-unsd")
    assert one["source"]["source_id"] == "us-census-tiger2026-unsd" and "notes" in one["source"]
    assert isinstance(one["recent_refreshes"], list)
    assert "query" in served.data_freshness(source_id="nope")["error"]


def test_coverage_summary_is_short_and_counted_once(served):
    res = served.coverage_summary()
    by = {(r["country"], r["level"]): r for r in res["levels"]}
    unified = by[("US", "school_district_unified")]
    assert isinstance(unified["vintages"], list) and 1 <= len(unified["vintages"]) <= server.VINTAGES_SHOWN
    assert sum(r["n"] for r in res["levels"]) == served.db().execute("SELECT COUNT(*) FROM geographies").fetchone()[0]
    joined = [tuple(r) for r in served.db().execute(
        "SELECT f.level, t.level, COUNT(*), SUM(l.relation = 'overlaps') FROM geo_links l "
        "JOIN geographies f ON f.id = l.from_id JOIN geographies t ON t.id = l.to_id GROUP BY 1, 2 ORDER BY 1, 2")]
    assert [(r["from_level"], r["to_level"], r["n"], r.get("split", 0)) for r in res["district_links"]] == \
        [(a, b, n, split or 0) for a, b, n, split in joined]                   # the level read from the id is the row's
    assert res["planned_levels"] == server.LEVELS
    assert served._coverage_counts() is served._coverage_counts()             # kept for the life of the connection
    kept = served._coverage_counts()
    again = connect(served.db().execute("PRAGMA database_list").fetchone()[2], readonly=True)
    served._conn = again                                                      # a new connection is counted afresh
    assert served._coverage_counts() is not kept and served._coverage_counts() == kept
    again.close()
