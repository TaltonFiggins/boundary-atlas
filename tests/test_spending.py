"""Federal spending: parser, join, redrawn-district rule, per-person arithmetic and the tool. No network."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from election_atlas import spending as tool
from election_atlas.ingest import spending as ing

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "usaspending_sample.json").read_text())


# ---- parser -----------------------------------------------------------------------------------------------------

def test_parse_layer_reads_codes_and_amounts():
    rows = ing.parse_layer(FIXTURE["geography_state"])
    assert len(rows) == 5
    name, amount = rows["IL"]
    assert name == "Illinois" and amount == pytest.approx(134617023259.04)


def test_parse_agencies_keeps_order_and_drops_empty():
    out = ing.parse_agencies(FIXTURE["awarding_agency"]["results"] + [{"name": "Zero", "amount": 0}, {"name": "Neg", "amount": -5}])
    assert [a["agency"] for a in out][:2] == ["Social Security Administration", "Department of Health and Human Services"]
    assert out[0]["agency_code"] == "SSA" and out[0]["obligations"] == pytest.approx(3083549105.04)
    assert all(a["obligations"] > 0 for a in out)


def test_recipients_drop_redacted_aggregates_and_individuals():
    results = FIXTURE["recipient"]["results"]
    assert results[0]["name"] == "MULTIPLE RECIPIENTS"
    kept, left_amount, left_rows = ing.parse_recipients(results, set())
    names = [r["recipient"] for r in kept]
    assert "MULTIPLE RECIPIENTS" not in names
    assert names[0] == "ASRC FEDERAL FACILITIES LOGISTICS, LLC"
    assert left_rows == 1 and left_amount == pytest.approx(4783374067.89)
    assert all("code" not in r for r in kept)           # the DUNS number is never kept
    assert kept[0]["uei"] == "MA1VZ6667CB1"
    # an individual USAspending names in the "individuals" recipient type is left out
    ind = FIXTURE["individuals_nj_essex"]["results"]
    person = next(r for r in ind if r["name"] == "JANE Q SAMPLE")
    rows = [{"amount": 1000.0, "recipient_id": person["recipient_id"], "name": person["name"], "uei": None},
            {"amount": 900.0, "recipient_id": "x-C", "name": "A COMPANY INC", "uei": "U1"}]
    ids = {r["recipient_id"] for r in ind if r["recipient_id"]}
    kept, _, n = ing.parse_recipients(rows, ids)
    assert [r["recipient"] for r in kept] == ["A COMPANY INC"] and n == 1


def test_recipients_top_n_and_redacted_by_name():
    rows = [{"amount": 100 - i, "recipient_id": f"id{i}-C", "name": f"ORG {i}", "uei": None} for i in range(15)]
    rows.insert(2, {"amount": 99.5, "recipient_id": "red-C", "name": "REDACTED DUE TO PII", "uei": None})
    kept, left_amount, left_rows = ing.parse_recipients(rows, set(), n=10)
    assert len(kept) == 10 and kept[0]["recipient"] == "ORG 0" and left_rows == 1 and left_amount == 99.5


def test_parse_over_time_maps_types_and_sums_to_total():
    out = ing.parse_over_time(FIXTURE["over_time_nj10_original"])
    assert sorted(out) == [2025, 2026]
    fy = out[2026]
    assert fy["total"] == pytest.approx(4128706227.04) and fy["grants"] == pytest.approx(610020543.8)
    assert fy["direct_payments"] == pytest.approx(3262773103.87) and fy["loans"] == pytest.approx(-65175.11)
    for row in out.values():
        assert sum(v for k, v in row.items() if k != "total") == pytest.approx(row["total"])


def test_type_groups_include_the_fy2026_assistance_codes():
    every = [c for codes in ing.TYPE_GROUPS.values() for c in codes]
    assert len(every) == len(set(every))
    for code in [f"F{n:03d}" for n in range(1, 11)]:
        assert code in every
    assert "F001" in ing.TYPE_GROUPS["grants"] and "F003" in ing.TYPE_GROUPS["loans"]


def test_district_location_uses_the_original_district():
    d = {"region": "NJ", "code": "3410"}
    assert ing.district_location(d, False) == {"country": "USA", "state": "NJ", "district_original": "10"}
    assert ing.district_location({"region": "DE", "code": "1000"}, True) == {"country": "USA", "state": "DE"}


# ---- per-person arithmetic --------------------------------------------------------------------------------------

def test_per_person():
    assert tool.per_person(1_000_000, 4_000) == 250.0
    assert tool.per_person(1_234_567.89, 1_000_000) == 1.23
    assert tool.per_person(-500, 100) == -5.0                  # deobligations stay negative
    assert tool.per_person(1000, None) is None and tool.per_person(1000, 0) is None and tool.per_person(None, 5) is None
    assert ing.per_person(10, 4) == tool.per_person(10, 4)


# ---- the redrawn-district rule ----------------------------------------------------------------------------------

def test_redrawn_states_are_withheld():
    for st in ("AL", "CA", "FL", "LA", "NC", "OH", "TN", "TX", "UT"):
        withhold, code, reason = ing.decide_district(st)
        assert withhold and code == "redrawn" and st in reason
    assert ing.REDRAWN_STATES == {"AL", "CA", "FL", "LA", "NC", "OH", "TN", "TX", "UT"}


def test_earlier_redraws_are_withheld_other_states_keep_figures():
    for st in ("GA", "NY"):
        assert ing.decide_district(st)[:2] == (True, "earlier_redraw")
    for st in ("NJ", "PA", "CT", "AK", "DC", "PR", "MI"):
        assert ing.decide_district(st) == (False, "ok", "")
        assert ing.decide_district(st, True, 0.99) == (False, "ok", "")
        assert ing.decide_district(st, False, None) == (False, "ok", "")       # untestable (Connecticut): kept


def test_footprint_rule_withholds_districts_whose_dollars_sit_elsewhere():
    withhold, code, reason = ing.decide_district("NJ", True, 0.4)
    assert withhold and code == "footprint" and "40%" in reason
    assert ing.decide_district("NJ", True, ing.FOOTPRINT_MIN)[0] is False
    assert ing.decide_district("TX", True, 1.0)[1] == "redrawn"                 # the state rule comes first


def test_footprint_share():
    known = {"34013", "34003", "48201"}
    tested, share, dollars = ing.footprint_share({"34013": 90.0, "34003": 10.0, "48201": 0.0, "99999": 20.0, "34000": -20.0},
                                                 {"34013"}, known)
    assert tested and share == pytest.approx(0.9) and dollars == 100.0      # unknown counties are not counted
    assert ing.footprint_share({"09001": 100.0}, {"09110"}, known) == (False, None, 0.0)   # Connecticut: untestable
    assert ing.footprint_share({}, {"34013"}, known)[0] is False


# ---- the join and the load, against a fake USAspending ----------------------------------------------------------

def _g(id, level, code, name, region, pop):
    return {"id": id, "level": level, "code": code, "name": name, "full_name": name, "region": region,
            "population": pop, "vintage": "2020"}


ATLAS = {
    "geo": {g["id"]: g for g in [
        _g("us:state:34", "state", "34", "New Jersey", "NJ", 9_000_000),
        _g("us:state:48", "state", "48", "Texas", "TX", 30_000_000),
        _g("us:state:09", "state", "09", "Connecticut", "CT", 3_600_000),
        _g("us:state:72", "state", "72", "Puerto Rico", "PR", None),
        _g("us:state:10", "state", "10", "Delaware", "DE", 1_000_000),
        _g("us:congressional_district:1000", "congressional_district", "1000", "DE-AL", "DE", 1_000_000),
        _g("us:county:34013", "county", "34013", "Essex County", "NJ", 800_000),
        _g("us:county:34003", "county", "34003", "Bergen County", "NJ", 900_000),
        _g("us:county:48201", "county", "48201", "Harris County", "TX", 4_700_000),
        _g("us:county:09110", "county", "09110", "Capitol Planning Region", "CT", 994_115),
        _g("us:congressional_district:3410", "congressional_district", "3410", "NJ-10", "NJ", 780_000),
        _g("us:congressional_district:3408", "congressional_district", "3408", "NJ-08", "NJ", 780_000),
        _g("us:congressional_district:4818", "congressional_district", "4818", "TX-18", "TX", 780_000),
        _g("us:congressional_district:0905", "congressional_district", "0905", "CT-05", "CT", 720_000),
    ]},
    "overlaps": {"us:congressional_district:3410": {"34013"}, "us:congressional_district:3408": {"34003"},
                 "us:congressional_district:4818": {"48201"}, "us:congressional_district:0905": {"09110"}},
}


class FakeClient:
    """Answers the kinds of USAspending request the loader makes, from small canned tables."""
    calls = 0
    hits = 0

    STATE = {"NJ": 100.0, "TX": 300.0, "CT": 50.0, "GU": 7.0, "DE": 5.0}
    COUNTY = {"34013": 60.0, "34003": 40.0, "48201": 200.0, "09001": 30.0, "60010": 3.0}
    DISTRICT = {"NJ10": 55.0, "NJ08": 30.0, "TX18": 90.0, "CT05": 20.0}
    # where USAspending puts the dollars of a district (the footprint check)
    FOOT = {"10": {"34013": 100.0}, "08": {"48201": 80.0, "34003": 5.0}, "18": {"48201": 70.0}, "05": {"09001": 20.0}}

    def __init__(self):
        self.seen = []

    def request(self, path, body=None):
        self.seen.append((path, body))
        f = body["filters"]
        loc = (f.get("place_of_performance_locations") or [None])[0]
        assert not (loc and "district_current" in loc)          # the "current" district is never used
        if path.endswith("spending_over_time/"):
            if "district_original" in loc:
                v = self.DISTRICT[loc["state"] + loc["district_original"]]
            else:
                v = self.STATE[loc["state"]]
            return {"results": [{"time_period": {"fiscal_year": str(fy)}, "aggregated_amount": v * 1e6,
                                 "Grant_Obligations": v * 0.5e6, "Contract_Obligations": v * 0.5e6,
                                 "Idv_Obligations": 0, "Loan_Obligations": 0, "Direct_Obligations": 0,
                                 "Other_Obligations": 0} for fy in (2025, 2026)]}
        if path.endswith("spending_by_geography/"):
            if loc and "district_original" in loc:
                table = self.FOOT[loc["district_original"]]
            else:
                table = {"state": self.STATE, "county": self.COUNTY}[body["geo_layer"]]
            scale = 0.5 if f.get("award_type_codes") == ing.TYPE_GROUPS["grants"] else 1.0
            if f.get("award_type_codes") and scale == 1.0:
                scale = 0.0
            return {"results": [{"shape_code": k, "display_name": k, "aggregated_amount": v * scale * 1e6,
                                 "population": None, "per_capita": None} for k, v in table.items() if v * scale]}
        if "recipient_type_names" in f:
            return {"results": [{"recipient_id": "p-R", "name": "JANE PERSON", "amount": 5.0}]}
        if "awarding_agency" in path:
            return {"results": [{"name": "Department of Defense", "code": "DOD", "amount": 9.0e6},
                                {"name": "Department of Energy", "code": "DOE", "amount": 0}]}
        return {"results": [{"recipient_id": None, "name": "MULTIPLE RECIPIENTS", "amount": 50.0e6},
                            {"recipient_id": "p-R", "name": "JANE PERSON", "amount": 20.0e6, "uei": "UJ"},
                            {"recipient_id": "o-C", "name": "ACME CORP", "amount": 7.0e6, "uei": "UA"}]}


@pytest.fixture(scope="module")
def loaded(tmp_path_factory):
    client = FakeClient()
    result = ing.run(client, ATLAS, years=(2025, 2026))
    path = tmp_path_factory.mktemp("extra") / "atlas.extra.db"
    import time
    ing.write(result, ATLAS, path, time.monotonic(), client)
    return result, path


def test_join_matches_atlas_rows_and_records_every_miss(loaded):
    result, _ = loaded
    t = result["totals"]
    assert t[("us:state:34", 2025, "total")] == 100.0e6
    assert t[("us:county:48201", 2026, "total")] == 200.0e6
    assert t[("us:congressional_district:3410", 2025, "total")] == 55.0e6
    assert t[("us:county:34013", 2025, "grants")] == 30.0e6          # a type group, not the total
    misses = {(m["level"], m["code"], m["side"]) for m in result["misses"] if m["fiscal_year"] == 2025}
    assert ("state", "GU", "usaspending_only") in misses                              # territory the atlas lacks
    assert ("county", "09001", "usaspending_only") in misses                          # Connecticut's old county
    assert ("county", "09110", "atlas_only") in misses                                # ... and the planning region
    assert t[("us:congressional_district:3410", 2026, "grants")] == 27.5e6
    assert t[("us:congressional_district:1000", 2025, "total")] == 5.0e6              # at-large: the whole state
    assert ("state", "72", "atlas_only") in misses or ("state", "72", "atlas_only") in {
        (m["level"], m["code"], m["side"]) for m in result["misses"]}
    ct = next(m for m in result["misses"] if m["code"] == "09001")
    assert "planning regions" in ct["note"] and ct["obligations"] == 30.0e6


def test_redrawn_and_mismatched_districts_get_no_figures(loaded):
    result, _ = loaded
    assert result["withheld"]["us:congressional_district:4818"][0] == "redrawn"       # Texas
    assert result["withheld"]["us:congressional_district:3408"][0] == "footprint"     # its dollars sit elsewhere
    assert result["district_check"]["us:congressional_district:3408"][1] < 0.1         # ... and the check is recorded
    assert ("us:congressional_district:3408", 2025, "total") not in result["totals"]
    assert "us:congressional_district:3410" not in result["withheld"]
    assert "us:congressional_district:0905" not in result["withheld"]                 # Connecticut: untested, kept
    assert result["district_check"]["us:congressional_district:0905"][0] is False
    # no agencies/recipients were even requested for withheld districts
    targets = set(result["targets"])
    assert "us:congressional_district:4818" not in targets and "us:congressional_district:3410" in targets


def test_written_file_has_no_figures_for_withheld_districts(loaded):
    _, path = loaded
    c = sqlite3.connect(path)
    have = {r[0] for r in c.execute("SELECT DISTINCT geo_id FROM spending_totals")}
    assert "us:congressional_district:4818" not in have and "us:congressional_district:3410" in have
    assert "us:county:48201" in have                                                   # counties in Texas are fine
    assert c.execute("SELECT COUNT(*) FROM spending_withheld").fetchone()[0] == 2
    assert c.execute("SELECT at_large FROM spending_district_check WHERE geo_id = 'us:congressional_district:1000'").fetchone()[0] == 1
    assert not c.execute("SELECT 1 FROM spending_recipients WHERE recipient LIKE '%PERSON%' OR recipient LIKE '%MULTIPLE%'").fetchall()
    cols = {r[1] for r in c.execute("PRAGMA table_info(spending_recipients)")}
    assert "duns" not in cols and "code" not in cols
    assert all(r[0].startswith("spending_") for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'"))


# ---- the tool ---------------------------------------------------------------------------------------------------

@pytest.fixture
def with_data(loaded, monkeypatch):
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(loaded[1]))


def test_tool_county(with_data):
    r = tool.federal_spending_for("us:county:34013")
    assert r["level"] == "county" and r["fiscal_years"] == [2025, 2026] and r["population"] == 800_000
    fy = r["figures"]["2025"]
    assert fy["obligations"]["total"] == 60_000_000 and fy["obligations"]["grants"] == 30_000_000
    assert fy["per_person"]["total"] == 75.0
    assert fy["top_agencies"][0] == {"agency": "Department of Defense", "obligations": 9_000_000}
    assert [x["recipient"] for x in fy["top_recipients"]] == ["ACME CORP"]
    assert fy["recipient_dollars_left_out"] == 70_000_000
    assert r["as_reported"]["obligations"] is True and "computed here" in r["as_reported"]["per_person"]
    assert "USAspending" in r["source"]["attribution"] and "license" in r["source"]
    assert "withheld" not in r
    assert "state level" in r["county_caveat"]


def test_tool_district_with_and_without_figures(with_data):
    ok = tool.federal_spending_for("us:congressional_district:3410")
    assert ok["figures"]["2026"]["obligations"]["total"] == 55_000_000
    assert ok["county_footprint"]["share_of_dollars_in_counties_the_district_touches"] == 1.0
    assert "when each transaction was reported" in ok["district_caveat"]
    ct = tool.federal_spending_for("us:congressional_district:0905")
    assert ct["figures"] and "county_footprint" not in ct
    tx = tool.federal_spending_for("us:congressional_district:4818")
    assert tx["figures"] is None and tx["withheld"]["reason_code"] == "redrawn" and "redrawn" in tx["withheld"]["reason"]
    nj8 = tool.federal_spending_for("us:congressional_district:3408")
    assert nj8["figures"] is None and nj8["withheld"]["reason_code"] == "footprint"
    de = tool.federal_spending_for("us:congressional_district:1000")
    assert de["figures"]["2026"]["obligations"]["total"] == 5_000_000 and "At-large" in de["district_caveat"]


def test_tool_state_without_population_and_misses(with_data):
    st = tool.federal_spending_for("us:state:34")
    assert st["figures"]["2025"]["per_person"]["total"] == round(100e6 / 9_000_000, 2)
    ctr = tool.federal_spending_for("us:county:09110")
    assert ctr["figures"] is None and "planning regions" in ctr["note"]
    assert "error" in tool.federal_spending_for("us:zcta:07102") and "error" in tool.federal_spending_for("nonsense")


def test_tool_with_no_data_file(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(tmp_path / "missing.db"))
    assert tool.federal_spending_for("us:state:34") == {
        "available": False, "error": "No federal spending data is loaded on this server."}
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()                       # a file with no spending_ tables
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(empty))
    assert tool.federal_spending_for("us:county:34013")["available"] is False


def test_extra_db_default_sits_beside_the_atlas_db(monkeypatch, tmp_path):
    monkeypatch.delenv("ATLAS_EXTRA_DB", raising=False)
    monkeypatch.setenv("ATLAS_DB", str(tmp_path / "x" / "atlas.build.db"))
    assert tool.extra_db_path() == tmp_path / "x" / "atlas.extra.db"
    monkeypatch.setenv("ATLAS_EXTRA_DB", "/elsewhere/e.db")
    assert tool.extra_db_path() == Path("/elsewhere/e.db")


def test_data_file_is_opened_read_only(with_data):
    conn = tool._open()
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM spending_meta")
    conn.close()


def test_registration_follows_the_existing_conventions():
    m = MCPServer("t")
    ro = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    tool.register(m, ro)
    tools = {t.name: t for t in asyncio.run(m.list_tools())}
    t = tools["federal_spending"]
    assert t.title == "Federal spending by place" and t.annotations.read_only_hint is True
    assert "US only" in t.description and "USAspending" in t.description


def test_real_server_lists_the_tool_and_starts_without_data(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(tmp_path / "none.db"))
    from election_atlas import server
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert "federal_spending" in names and "get_geography" in names
    assert server.federal_spending("us:state:34")["available"] is False


def test_merge_into_a_file_with_other_tables_touches_only_spending_tables(loaded, tmp_path):
    _, built = loaded
    target = tmp_path / "atlas.extra.db"
    c = sqlite3.connect(target)
    c.execute("CREATE TABLE official_people (id TEXT PRIMARY KEY, name TEXT)")
    c.execute("INSERT INTO official_people VALUES ('a', 'Someone')")
    c.execute("CREATE TABLE spending_meta (key TEXT)")        # a stale copy is replaced
    c.commit()
    c.close()
    copied = ing.merge(built, target)
    assert "spending_totals" in copied and "spending_meta" in copied
    for _ in range(2):                                       # running it again is harmless
        ing.merge(built, target)
    c = sqlite3.connect(target)
    assert c.execute("SELECT name FROM official_people").fetchall() == [("Someone",)]
    src = sqlite3.connect(built)
    for t in copied:
        assert c.execute(f"SELECT COUNT(*) FROM {t}").fetchone() == src.execute(f"SELECT COUNT(*) FROM {t}").fetchone()


def test_a_file_without_recipient_names_says_so_and_names_no_one(loaded, tmp_path, monkeypatch):
    """The hosted file ships without recipient names: the answer then carries no recipient list, only a note."""
    dst = tmp_path / "atlas.extra.db"
    dst.write_bytes(Path(loaded[1]).read_bytes())
    with sqlite3.connect(dst) as c:
        c.execute("DELETE FROM spending_recipients")
        c.execute("DELETE FROM spending_recipients_left_out")
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(dst))
    out = tool.federal_spending_for("us:county:34013")
    assert out["figures"]["2025"]["obligations"]["total"] == 60_000_000
    assert all("top_recipients" not in f and "recipient_dollars_left_out" not in f for f in out["figures"].values())
    assert "not included" in out["recipients_note"] and "top_recipients" not in out["as_reported"]
    assert "ACME" not in json.dumps(out)
