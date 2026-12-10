"""Demographic profiles: parsing the ACS and CVAP files, the join onto atlas ids, the redrawn-district rule and the
`demographic_profile` tool. No network: `fixtures/demographics/` holds a dozen real rows cut from each 2020-2024 ACS
table file and from the CVAP special tabulation (New Jersey, Essex County, Newark, West Orange, ZIP 07102, NJ-8 and
NJ-10, legislative district 29, Puerto Rico, Atherton CA, plus rows the loader must skip)."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

from election_atlas import profiles, server
from election_atlas.db import connect
from election_atlas.ingest import demographics as demo_ingest
from election_atlas.ingest.demographics import LineCheck, atlas_id, combine, compare_assignments, derive, parse_table

FIX = Path(__file__).parent / "fixtures" / "demographics"
NJ8, NJ10 = "us:congressional_district:3408", "us:congressional_district:3410"


# ---------- parsing ----------

def test_geo_id_becomes_an_atlas_id_only_for_whole_areas_at_atlas_levels():
    assert atlas_id("0400000US34") == "us:state:34"
    assert atlas_id("0500000US34013") == "us:county:34013"
    assert atlas_id("0600000US3401379800") == "us:county_subdivision:3401379800"
    assert atlas_id("1600000US3451000") == "us:place:3451000"
    assert atlas_id("860Z200US07102") == "us:zcta:07102"
    assert atlas_id("5001900US3410") == NJ10                     # '19' = 119th Congress; any vintage code reads the same
    assert atlas_id("5002000US3410") == NJ10
    assert atlas_id("610U900US34029") == "us:state_senate_district:34029"
    assert atlas_id("620L900US2708A") == "us:state_house_district:2708A"
    assert atlas_id("0400001US34") is None                       # component 01: the urban part of New Jersey
    assert atlas_id("5001900US09ZZ") is None                     # 'districts not defined'
    assert atlas_id("0600000US3400100000") is None               # 'county subdivisions not defined'
    assert atlas_id("1400000US34013000100") is None              # a census tract
    assert atlas_id("0400000US78") is None                       # not a state the atlas holds
    assert atlas_id("0100000US") is None


def test_parse_table_reads_estimates_margins_and_the_bureaus_codes():
    lines = [
        "GEO_ID|B19013_E001|B19013_M001|B01001_E001|B01001_M001\n",
        "0500000US34013|80789|1638|863002|-555555555\n",         # controlled estimate: no sampling error
        "1600000US0603092|250001|-333333333|7000|25\n",          # median above the top of the range
        "1600000US3451000|-666666666|-222222222|300000|40\n",    # too few cases to publish
        "0400001US34|1|1|1|1\n",                                 # an urban component: skipped
        "1400000US34013000100|1|1|1|1\n",                        # a tract: skipped
    ]
    got = dict(parse_table(lines))
    assert set(got) == {"us:county:34013", "us:place:0603092", "us:place:3451000"}
    assert got["us:county:34013"] == {"B19013_001": (80789, 1638, None), "B01001_001": (863002, 0, None)}
    assert got["us:place:0603092"]["B19013_001"] == (250001, None, "open_ended")
    assert got["us:place:3451000"]["B19013_001"] == (None, None, None)


def test_puerto_rico_table_variants_fold_into_the_main_table():
    lines = ["GEO_ID|B06009PR_E001|B06009PR_M001|B06009PR_E002|B06009PR_M002\n", "0400000US72|2421176|150|489000|5000\n"]
    assert dict(parse_table(lines)) == {"us:state:72": {"B06009_001": (2421176, 150, None), "B06009_002": (489000, 5000, None)}}
    with open(FIX / "acsdt5y2024-b01002.dat") as f:              # median age is a decimal
        ages = dict(parse_table(f))
    assert isinstance(ages["us:state:34"]["B01002_001"][0], float)


def test_margin_of_a_sum_is_the_root_of_summed_squares_with_zero_cells_counted_once():
    assert combine([(100, 30, 1), (50, 40, 1)]) == (150, 50)
    assert combine([(100, 30, 1), (40, 40, -1)]) == (60, 50)                 # a difference: same margin rule
    assert combine([(100, 30, 1), (0, 12, 1), (0, 40, 1), (0, 9, 1)]) == (100, 50)   # only the largest zero margin
    assert combine([(100, 0, 1), (40, 7, -1)]) == (60, 7)                    # controlled total
    assert combine([(100, 30, 1), (None, None, 1)]) == (None, None)
    assert combine([(100, 30, 1), (5, None, 1)]) == (105, None)


def test_derive_builds_the_measures_from_real_rows():
    cells = demo_ingest.read_acs(FIX)
    assert "us:state:34" in cells and all(g.startswith("us:") for g in cells)
    row, flags = derive(cells["us:county:34013"])
    assert row["population"] == 863002 and row["population_moe"] == 0
    assert row["voting_age"] == 659361 and row["voting_age_moe"] == 103      # total minus under 18
    assert row["age_18_29"] + row["age_30_44"] + row["age_45_64"] + row["age_65_plus"] == row["voting_age"]
    assert row["male"] + row["female"] == row["population"]
    races = ("hispanic", "white_nh", "black_nh", "asian_nh", "aian_nh", "nhpi_nh", "other_nh", "two_or_more_nh")
    assert sum(row[k] for k in races) == row["population"]
    assert row["citizen_voting_age"] == 544911 and row["citizen_voting_age_moe"] == 4026    # published cell
    assert sum(row[f"citizen_{b}"] for b in ("18_29", "30_44", "45_64", "65_plus")) == row["citizen_voting_age"]
    assert row["edu_hs_or_less"] + row["edu_some_college"] + row["edu_bachelors_plus"] == row["age_25_plus"]
    assert row["owner_occupied"] + row["renter_occupied"] == row["households"]
    assert row["median_household_income"] == 80789 and row["median_age"] == 37.7
    assert row["spanish_at_home"] <= row["other_language_at_home"] <= row["age_5_plus"]
    assert flags == {}
    # A town: the citizen tables (B29001, B29002) are not published, so CVAP is added up from B05003 and flagged.
    row, flags = derive(cells["us:county_subdivision:3401379800"])
    assert row["citizen_voting_age"] and row["citizen_18_29"] is None and row["citizen_edu_hs_or_less"] is None
    assert flags == {"citizen_voting_age": "derived"}
    # Atherton CA: income and home value sit above the top of the published range.
    row, flags = derive(cells["us:place:0603092"])
    assert row["median_household_income"] == 250001 and row["median_household_income_moe"] is None
    assert flags["median_household_income"] == "open_ended"
    # Puerto Rico's education and language come from its own table variants.
    row, _ = derive(cells["us:state:72"])
    assert row["age_25_plus"] > 2_000_000 and row["spanish_at_home"] > 2_500_000


def test_every_measure_has_a_column_and_a_known_base():
    keys = [m.key for m in demo_ingest.MEASURES]
    assert len(keys) == len(set(keys))
    for m in demo_ingest.MEASURES:
        assert m.of is None or m.of in keys, m.key
        assert m.derived == (len(m.cells) + len(m.minus) > 1)


# ---------- redrawn districts ----------

def test_a_district_keeps_its_figures_only_if_no_resident_moved():
    pop = {"b1": 100, "b2": 200, "b3": 50, "b4": 0, "b5": 300, "b6": 10}
    old = {"b1": "01", "b2": "01", "b3": "02", "b4": "02", "b5": "03", "b6": "ZZ"}
    new = {"b1": "01", "b2": "02", "b3": "02", "b4": "03", "b5": "03", "b6": "ZZ"}
    got = compare_assignments("34", "congressional_district", old, new, pop)
    assert set(got) == {f"us:congressional_district:34{d}" for d in ("01", "02", "03")}      # never 'ZZ'
    d1, d2, d3 = (got[f"us:congressional_district:34{d}"] for d in ("01", "02", "03"))
    assert (d1.blocks_changed, d1.residents_out, d1.residents_in, d1.residents) == (1, 200, 0, 100) and d1.withheld
    assert (d2.blocks_changed, d2.residents_in, d2.residents_out, d2.residents) == (2, 200, 0, 250) and d2.withheld
    # District 3 only gained an unpopulated block: the people the survey describes are the same.
    assert (d3.blocks_changed, d3.residents_in, d3.residents_out, d3.residents) == (1, 0, 0, 300) and not d3.withheld
    assert d2.share == pytest.approx(0.8)
    # A district number that is new on the atlas's lines is wholly changed.
    got = compare_assignments("34", "congressional_district", {"b1": "01", "b2": "01"}, {"b1": "01", "b2": "09"}, pop)
    assert got["us:congressional_district:3409"].withheld and got["us:congressional_district:3401"].withheld
    assert LineCheck("x", blocks_changed=3).withheld is False


def _bef(path: Path, member: str, rows: list[str], header: str = "GEOID,CDFP") -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(member, "\n".join([header, *rows]) + "\n")
    return path


@pytest.fixture
def lines(tmp_path, monkeypatch):
    """Tiny block equivalency files: New Jersey's NJ-8 gains a populated block from NJ-10 on the atlas's lines;
    Delaware is identical in both; a third file layout (extra columns) is read the same way."""
    from election_atlas.ingest import crosswalk, redistricting
    old = {"congressional_district": ["340130001001000,10", "340130001001001,10", "340130001001002,08", "100010001001000,00"],
           "state_senate_district": ["340130001001000,029", "340130001001001,029", "340130001001002,029", "100010001001000,001"],
           "state_house_district": ["340130001001000,029", "340130001001001,029", "340130001001002,029", "100010001001000,001"]}
    new_cd = ["340130001001000,34,013,000100,1000,10", "340130001001001,34,013,000100,1001,08",
              "340130001001002,34,013,000100,1002,08", "100010001001000,10,001,000100,1000,00"]
    files = {}
    for level, (url, member, cache) in demo_ingest.ACS_DISTRICT_FILES.items():
        files[cache] = _bef(tmp_path / cache, member, old[level])
    for level, (p, member, cache) in crosswalk.DISTRICT_FILES.items():
        rows = new_cd if level == "congressional_district" else [r.replace(",", ",x,x,x,x,", 1) for r in old[level]]
        files[cache] = _bef(tmp_path / cache, member, rows, "GEOID,STATEFP,COUNTYFP,TRACTCE,BLOCKCE,D")
    monkeypatch.setattr(redistricting, "PLANS", [])
    pops = {"34": {"340130001001000": 500, "340130001001001": 120, "340130001001002": 300}}
    return lambda only=None: demo_ingest.district_lines(only, fetch_file=lambda url, path: files[path.name],
                                                        block_pop=lambda fips: pops[fips])


def test_district_lines_compares_the_two_vintages_state_by_state(lines):
    checks, summary = lines()
    assert set(checks) == {NJ8, NJ10}                      # only the state and chamber where a block differs
    assert checks[NJ8].withheld and checks[NJ8].residents_in == 120 and checks[NJ8].residents == 420
    assert checks[NJ10].withheld and checks[NJ10].residents_out == 120
    by = {(r["level"], r["region"]): r for r in summary}
    nj = by["congressional_district", "NJ"]
    assert (nj["blocks_changed"], nj["districts_changed"], nj["withheld"], nj["districts"]) == (1, 2, 2, 2)
    assert nj["acs_lines"] == "119th Congress" and nj["atlas_lines"].startswith("120th Congress")
    assert by["congressional_district", "DE"]["withheld"] == 0 and by["state_senate_district", "NJ"]["blocks_changed"] == 0
    assert len(summary) == 6


def test_a_state_plan_newer_than_the_census_file_is_what_the_atlas_is_compared_on(lines, monkeypatch):
    from election_atlas.ingest import redistricting
    plan = redistricting.Plan("NJ", "state_senate_district", "Test Plan", "2026-12-01", "2027 primary", "in force",
                              "https://example.test/plan.csv", "Test", "block", "district")
    monkeypatch.setattr(redistricting, "PLANS", [plan])
    monkeypatch.setattr(redistricting, "load", lambda p: ({"340130001001000": "029", "340130001001001": "029",
                                                           "340130001001002": "030"}, b""))
    monkeypatch.setattr(demo_ingest, "MAX_MOVED_SHARE", 0.0)
    checks, summary = lines()
    assert checks["us:state_senate_district:34030"].withheld and checks["us:state_senate_district:34029"].withheld
    row = next(r for r in summary if (r["level"], r["region"]) == ("state_senate_district", "NJ"))
    assert row["atlas_lines"] == "Test Plan" and row["withheld"] == 2


# ---------- the file, the join and the tool ----------

@pytest.fixture
def built(tmp_path, monkeypatch):
    """A profiles file built from the fixture rows, with NJ-8 marked redrawn, pointed at by ATLAS_PROFILES_DB."""
    cvap = tmp_path / "cvap.zip"
    with zipfile.ZipFile(cvap, "w") as z:
        for f in sorted((FIX / "cvap").glob("*.csv")):
            z.write(f, f.name)
    checks = {NJ8: LineCheck(NJ8, blocks_changed=40, residents_in=90_000, residents_out=88_000, residents=780_000),
              NJ10: LineCheck(NJ10, blocks_changed=2, residents=780_000)}        # NJ-10: unpopulated blocks only
    summary = [{"level": "congressional_district", "region": "NJ", "acs_lines": "119th Congress",
                "atlas_lines": "120th Congress (elected 2026-11-03)", "districts": 12, "blocks_changed": 42,
                "districts_changed": 2, "withheld": 1}]
    out = tmp_path / "atlas.profiles.db"
    atlas = connect(readonly=True)
    stats = demo_ingest.build(out, FIX, cvap, checks, summary, atlas)
    atlas.close()
    monkeypatch.setenv("ATLAS_PROFILES_DB", str(out))
    yield out, stats
    monkeypatch.delenv("ATLAS_PROFILES_DB")
    assert profiles.conn() is None                               # closes the cached connection to the temp file


def test_build_joins_on_atlas_ids_and_reports_the_match_per_level(built):
    out, stats = built
    assert {lvl: (s["matched"], s["atlas_rows"]) for lvl, s in stats.items()} == {
        "state": (1, 1), "county": (1, 1), "county_subdivision": (1, 1), "place": (1, 1), "zcta": (1, 1),
        "congressional_district": (1, 2), "state_senate_district": (1, 1), "state_house_district": (1, 1)}
    assert stats["congressional_district"]["withheld"] == 1 and stats["congressional_district"]["missing"] == []
    assert stats["state"]["acs_rows"] == 2 and stats["zcta"]["cvap_rows"] == 0   # Puerto Rico; no CVAP for ZIPs
    c = sqlite3.connect(out)
    ids = {r[0] for r in c.execute("SELECT geo_id FROM acs_profile")}
    assert NJ10 in ids and "us:state:72" in ids and "us:place:0603092" in ids
    assert not any("ZZ" in i or i.startswith("us:tract") for i in ids)
    # The redrawn district has no figures anywhere in the file, only a row saying why.
    assert NJ8 not in ids and c.execute("SELECT COUNT(*) FROM cvap WHERE geo_id = ?", (NJ8,)).fetchone()[0] == 0
    assert c.execute("SELECT acs_lines, share_changed FROM withheld_districts").fetchall() == [("119th Congress", 0.228205)]
    assert c.execute("SELECT withheld FROM district_lines WHERE geo_id = ?", (NJ10,)).fetchone()[0] == 0
    assert dict(c.execute("SELECT id, attribution FROM sources")) == {
        "us-census-acs5-2024": "Source: U.S. Census Bureau, 2020-2024 American Community Survey 5-Year Estimates",
        "us-census-cvap-2024": "Source: U.S. Census Bureau, Citizen Voting Age Population by Race and Ethnicity special "
                               "tabulation, 2020-2024 American Community Survey 5-Year Estimates"}
    assert {r[0] for r in c.execute("SELECT license FROM sources")} == {"Public domain (U.S. Government work, 17 U.S.C. 105)"}
    assert dict(c.execute("SELECT key, value FROM meta"))["acs_vintage"] == "2020-2024"
    assert c.execute("SELECT moe FROM measures WHERE key = 'voting_age'").fetchone()[0] == "derived"
    assert c.execute("SELECT flag FROM acs_flags WHERE geo_id = 'us:place:0603092' AND measure = 'median_household_income'"
                     ).fetchone()[0] == "open_ended"
    # The file attaches beside the atlas and joins on the id.
    a = connect(readonly=True)
    a.execute("ATTACH DATABASE ? AS profiles", (f"file:{out}?mode=ro",))
    assert a.execute("SELECT g.name, p.population FROM geographies g JOIN profiles.acs_profile p ON p.geo_id = g.id "
                     "WHERE g.level = 'county'").fetchall()[0][:] == ("Essex County", 863002)
    a.close()
    c.close()


def test_rebuilding_from_the_same_files_is_logged_as_unchanged(built, tmp_path):
    out, _ = built
    atlas = connect(readonly=True)
    demo_ingest.build(out, FIX, None, {}, [], atlas, only=["NJ"])
    atlas.close()
    c = sqlite3.connect(out)
    assert [r[0] for r in c.execute("SELECT status FROM refresh_log WHERE source_id = 'us-census-acs5-2024' ORDER BY id")] == ["ok", "unchanged"]
    ids = {r[0] for r in c.execute("SELECT geo_id FROM acs_profile")}
    assert "us:state:72" not in ids and "us:place:0603092" not in ids and "us:zcta:07102" in ids   # --states NJ
    assert NJ8 in ids                                            # no line check given this time, so nothing withheld
    assert not out.with_name(out.name + ".building").exists()
    c.close()


def test_share_margin_uses_the_proportion_formula_and_falls_back_to_the_ratio_one():
    assert profiles.share_moe(50, 10, 200, 20) == pytest.approx(100 * (10 ** 2 - 0.25 ** 2 * 20 ** 2) ** 0.5 / 200)
    assert profiles.share_moe(190, 5, 200, 30) == pytest.approx(100 * (5 ** 2 + 0.95 ** 2 * 30 ** 2) ** 0.5 / 200)
    assert profiles.share_moe(50, 10, 200, 0) == 5.0
    assert profiles.share_moe(50, None, 200, 20) is None and profiles.share_moe(0, 3, 0, 0) is None


def test_demographic_profile_returns_estimates_margins_vintage_and_attribution(built):
    r = profiles.demographic_profile("us:county:34013")
    assert (r["id"], r["level"], r["period"]) == ("us:county:34013", "county", "2020-2024")
    p = r["profile"]
    assert list(p) == ["totals", "sex", "adults_by_age", "race_ethnicity", "citizenship", "education", "income",
                       "housing", "language", "veterans"]
    assert p["totals"]["population"] == {"estimate": 863002, "moe": 0}
    assert p["totals"]["voting_age"] == {"estimate": 659361, "moe": 103, "pct": 76.4, "pct_moe": 0.0, "of": "population"}
    assert p["race_ethnicity"]["black_nh"]["pct"] == 35.4 and p["race_ethnicity"]["black_nh"]["of"] == "population"
    assert p["adults_by_age"]["age_18_29"]["of"] == "voting_age" and p["education"]["edu_bachelors_plus"]["pct"] == 39.1
    assert p["income"]["median_household_income"] == {"estimate": 80789, "moe": 1638}
    assert p["housing"]["owner_occupied"]["of"] == "households" and p["veterans"]["veterans"]["pct"] == 2.6
    cv = r["citizen_voting_age_by_race"]
    assert cv["total"] == {"estimate": 544911, "moe": 4026} and cv["black"]["pct"] == 39.3 and cv["hispanic"]["of"] == "total"
    assert cv["two_or_more"]["estimate"] == 11072             # the tabulation's five multiracial lines
    assert "voting_age" in r["derived_margins"] and "hispanic" not in r["derived_margins"]
    acs, cvap = r["sources"]
    assert acs["attribution"].startswith("Source: U.S. Census Bureau, 2020-2024 American Community Survey")
    assert acs["vintage"] == "2020-2024" and "Public domain" in acs["license"] and cvap["id"] == "us-census-cvap-2024"

    z = profiles.demographic_profile("us:zcta:07102")           # ZIPs: no CVAP tabulation, no citizen age bands
    assert "citizen_voting_age_by_race" not in z and len(z["sources"]) == 1
    assert "citizen_18_29" not in z["profile"]["citizenship"]
    assert "added up" in z["profile"]["citizenship"]["citizen_voting_age"]["note"]
    assert "citizen_voting_age" in z["derived_margins"]
    assert profiles.demographic_profile(NJ10)["profile"]["totals"]["population"]["estimate"] == 777942


def test_redrawn_districts_and_levels_the_census_does_not_publish_have_no_profile(built):
    r = profiles.demographic_profile(NJ8)
    assert r["profile"] is None and "sources" not in r and "citizen_voting_age_by_race" not in r
    assert "119th Congress" in r["withheld"]["reason"] and "120th Congress" in r["withheld"]["reason"]
    assert r["withheld"]["share_of_2020_residents_changed"] == 0.228 and "related_geographies" in r["withheld"]["instead"]
    r = profiles.demographic_profile("us:precinct:34013A")
    assert r["profile"] is None and "no survey figures for voting precincts" in r["reason"] and r["try"] == "us:county:34013"
    r = profiles.demographic_profile("us:council_district:3451000-1")
    assert r["profile"] is None and "city council districts" in r["reason"] and r["try"] == "us:place:3451000"
    assert "county board districts" in profiles.demographic_profile("us:county_district:34013-3")["reason"]
    assert profiles.demographic_profile("us:country:US")["profile"] is None
    assert "search_geographies" in profiles.demographic_profile("us:nowhere:1")["error"]


def test_open_ended_medians_carry_a_note(built):
    c = profiles.conn()
    groups, _ = profiles._profile(c, c.execute("SELECT * FROM acs_profile WHERE geo_id = 'us:place:0603092'").fetchone())
    income = groups["income"]["median_household_income"]
    assert income["estimate"] == 250001 and "moe" not in income and "beyond the published range" in income["note"]


def test_tool_is_registered_with_a_title_and_read_only_hint_when_the_file_is_there(built):
    from mcp.server.mcpserver import MCPServer
    m = MCPServer("t")
    profiles.register(m)
    (tool,) = asyncio.run(m.list_tools())
    a = tool.annotations.model_dump(by_alias=True)
    assert (tool.name, tool.title) == ("demographic_profile", "Demographic profile")
    assert a["readOnlyHint"] is True and a["openWorldHint"] is False
    assert "US only" in tool.description and "margin of error" in tool.description
    fresh = {s["source_id"]: s for s in server.data_freshness()["sources"]}
    assert fresh["us-census-acs5-2024"]["vintage"] == "2020-2024" and fresh["us-census-acs5-2024"]["rows"] == 10
    assert fresh["us-census-acs5-2024"]["overdue"] is False and "test-source" in fresh


def test_without_the_file_the_server_is_exactly_as_before():
    from mcp.server.mcpserver import MCPServer
    assert not profiles.available() and profiles.conn() is None and profiles.source_rows() == []
    m = MCPServer("t")
    profiles.register(m)
    assert asyncio.run(m.list_tools()) == []
    assert "demographic_profile" not in {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert [s["source_id"] for s in server.data_freshness()["sources"]] == ["test-source"]
    assert profiles.demographic_profile("us:county:34013") == {"error": "Demographic profiles are not loaded on this server."}


def test_ingest_command_builds_the_profiles_without_opening_the_atlas_for_writing(monkeypatch):
    from election_atlas.ingest import __main__ as cli
    called = {}
    monkeypatch.setattr(demo_ingest, "run", lambda only=None: called.setdefault("only", only))
    monkeypatch.setattr(cli, "connect", lambda *a, **k: pytest.fail("the demographics loader must not open the atlas read-write"))
    monkeypatch.setattr(sys, "argv", ["ingest", "demographics", "--states", "nj,de"])
    cli.main()
    assert called == {"only": ["NJ", "DE"]}
