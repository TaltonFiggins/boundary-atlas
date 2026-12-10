"""Election results: the MEDSL parsers, the county join, precinct matching and allocation, the arithmetic, the tool.

The two files under tests/fixtures/results are invented figures laid out like the MIT Election Data and Science Lab's
county file (doi:10.7910/DVN/VOQCHQ) and one of its 2024 precinct files (doi:10.7910/DVN/NYTPDU). No network.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from election_atlas import results as R
from election_atlas.db import connect
from election_atlas.ingest import results as I

FIX = Path(__file__).parent / "fixtures" / "results"
COUNTY = FIX / "countypres_sample.tab"
PRECINCT = FIX / "precinct_sample.tab"


# ---------- arithmetic ----------

def test_share_margin_lean_swing_and_labels():
    assert R.two_party_share(60, 40) == 0.6
    assert R.two_party_share(0, 0) is None and R.two_party_share(None, 5) is None
    assert R.margin(600, 300, 1000) == pytest.approx(30.0)            # other votes count in the denominator
    assert R.margin(300, 600, 1000) == pytest.approx(-30.0)
    assert R.margin(1, 2, 0) is None
    assert R.lean(0.55, 0.50) == pytest.approx(5.0)                   # five points more Democratic than the nation
    assert R.lean(0.40, 0.50) == pytest.approx(-10.0)
    assert R.lean(None, 0.5) is None and R.lean(0.5, None) is None
    assert R.swing(-10.0, -4.0) == pytest.approx(-6.0)                # six points toward Republicans
    assert R.swing(3.0, None) is None
    assert [R.label(x) for x in (4.24, -11.0, 0.04, None)] == ["D+4.2", "R+11.0", "Even", None]


def test_turnout_rate_needs_a_usable_cvap():
    assert R.turnout_rate(600, 1000) == 0.6
    assert R.turnout_rate(600, None) is None
    assert R.turnout_rate(600, 0) is None and R.turnout_rate(None, 1000) is None and R.turnout_rate(-1, 10) is None


# ---------- the county file ----------

def test_county_parser_reads_the_documented_layout():
    data = I.read_county_file(COUNTY)
    assert data[("NJ", "34013", "ESSEX", 2020)] == [6000, 1900, 100, 8000]
    # a TOTAL row beats the per-mode rows beside it; totalvotes above the listed candidates lands in `other`
    assert data[("NJ", "34013", "ESSEX", 2024)] == [5000, 2300, 200, 7500]
    # no TOTAL row: the modes add up
    assert data[("GA", "13121", "FULTON", 2020)] == [1300, 600, 100, 2000]
    assert data[("NJ", None, "STATEWIDE WRITEIN", 2024)] == [0, 0, 50, 50]      # 'NA' county code
    assert ("AK", "02001", "DISTRICT 1", 2024) in data                           # 2001 -> 02001
    assert ("MO", "2938000", "KANSAS CITY", 2024) in data                        # a longer pseudo-code is kept as written
    assert [I.fips5(v) for v in ("1001", "1001.0", "01001", "NA", "", None)] == ["01001", "01001", "01001", None, None, None]


def _mini_atlas() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE geographies (id TEXT, level TEXT, name TEXT, region TEXT)")
    c.executemany("INSERT INTO geographies VALUES (?,?,?,?)", [
        ("us:county:34013", "county", "Essex County", "NJ"), ("us:county:46102", "county", "Oglala Lakota County", "SD"),
        ("us:county:13121", "county", "Fulton County", "GA"), ("us:county:09110", "county", "Capitol Planning Region", "CT"),
        ("us:county:02020", "county", "Anchorage Municipality", "AK"), ("us:county:15005", "county", "Kalawao County", "HI"),
        *[(f"us:state:{f}", "state", n, po) for f, n, po in (("34", "New Jersey", "NJ"), ("46", "South Dakota", "SD"),
          ("13", "Georgia", "GA"), ("09", "Connecticut", "CT"), ("02", "Alaska", "AK"), ("29", "Missouri", "MO"))]])
    return c


def test_county_join_reports_the_units_that_do_not_line_up(tmp_path):
    out = I.open_out(tmp_path / "r.db")
    rep = I.load_county(out, _mini_atlas(), COUNTY)
    assert rep["years"] == [2012, 2016, 2020, 2024]
    assert (rep["county_year_rows"], rep["matched_rows"]) == (9, 5) and rep["match_rate"] == round(5 / 9, 4)
    why = {(u["state"], u["fips"]): u["reason"] for u in rep["unmatched"]}
    assert set(why) == {("NJ", None), ("AK", "02001"), ("CT", "09001"), ("MO", "2938000")}
    assert "election district" in why[("AK", "02001")] and "planning regions" in why[("CT", "09001")]
    assert "No county code" in why[("NJ", None)] and "Kansas City" in why[("MO", "2938000")]
    # the atlas's own units with nothing to show: the new Connecticut region, an Alaska borough, Kalawao
    assert {a["id"] for a in rep["atlas_counties_without_results"]} == {"us:county:09110", "us:county:02020", "us:county:15005"}
    # nothing was forced: no row for a Connecticut region or an Alaska borough
    ids = {r[0] for r in out.execute("SELECT geo_id FROM results WHERE level = 'county'")}
    assert ids == {"us:county:34013", "us:county:46102", "us:county:13121"}
    # Shannon County (46113) is the same county as Oglala Lakota (46102): both years sit under the current code
    assert [r[0] for r in out.execute("SELECT year FROM results WHERE geo_id = 'us:county:46102' ORDER BY year")] == [2012, 2016]
    # the gap rows are kept aside, so state totals still add up: New Jersey 2024 includes the write-in row
    nj = out.execute("SELECT dem, rep, other, total, basis FROM results WHERE geo_id = 'us:state:34' AND year = 2024").fetchone()
    assert tuple(nj) == (5000, 2300, 250, 7550, "reported")
    assert out.execute("SELECT total FROM results WHERE geo_id = 'us:state:02' AND year = 2024").fetchone()[0] == 710
    assert out.execute("SELECT COUNT(*) FROM county_unmatched").fetchone()[0] == 4


def test_county_lean_and_swing(tmp_path):
    out = I.open_out(tmp_path / "r.db")
    I.load_county(out, _mini_atlas(), COUNTY)
    nat = dict(out.execute("SELECT year, two_party_dem_share FROM national"))
    assert nat[2024] == pytest.approx(8700 / 13500) and nat[2020] == pytest.approx(7300 / 9800)
    r = out.execute("SELECT * FROM results WHERE geo_id = 'us:county:34013' AND year = 2024").fetchone()
    assert r["two_party_dem_share"] == pytest.approx(5000 / 7300)
    assert r["margin"] == pytest.approx(36.0)
    assert r["lean"] == pytest.approx((5000 / 7300 - 8700 / 13500) * 100)
    assert r["swing"] == pytest.approx(36.0 - 51.25)                     # 2020 margin was (6000 - 1900) / 8000
    first = out.execute("SELECT swing FROM results WHERE geo_id = 'us:county:34013' AND year = 2020").fetchone()
    assert first["swing"] is None                                         # nothing four years earlier


def test_county_loader_does_nothing_without_the_file(tmp_path, capsys):
    out = I.open_out(tmp_path / "r.db")
    assert I.load_county(out, _mini_atlas(), tmp_path / "countypres_2000-2024.tab") is None
    assert out.execute("SELECT COUNT(*) FROM results").fetchone()[0] == 0
    assert "nothing loaded" in capsys.readouterr().out


# ---------- the precinct file ----------

def test_precinct_parser_keeps_only_the_presidential_rows():
    votes, names, counts = I.read_precinct_file(PRECINCT)
    assert names == {"34013": "ESSEX"}
    assert votes[("34013", "Newark Ward A")] == {"ELECTION DAY": [300, 100, 10], "EARLY VOTING": [200, 50, 0]}
    assert votes[("34013", "34013b")] == {"ELECTION DAY": [100, 300, 5]}            # a blank party (write-in) is `other`
    assert I._by_mode(votes[("34013", "Newark Ward A")]) == [500, 150, 10]
    assert I._by_mode({"TOTAL": [5, 4, 1], "ELECTION DAY": [3, 2, 0], "EARLY VOTING": [2, 2, 1]}) == [5, 4, 1]
    assert counts == {"registered_voters": {("34013", "Newark Ward A"): 900}}        # a count the file carries, kept


def test_undervotes_and_the_like_are_not_votes(tmp_path):
    head = PRECINCT.read_text().splitlines()[0]
    cols = head.split("\t")
    def line(cand, party, votes):
        d = dict.fromkeys(cols, "")
        d.update(precinct="P1", office="US PRESIDENT", party_simplified=party, mode="TOTAL", votes=str(votes),
                 county_fips="2020", candidate=cand, stage="GEN", special="FALSE")
        return "\t".join(d[c] for c in cols)
    f = tmp_path / "x.tab"
    f.write_text("\n".join([head, line("KAMALA D HARRIS", "DEMOCRAT", 10), line("UNDERVOTES", "DEMOCRAT", 3),
                            line("OVERVOTES", "", 2), line("TOTAL VOTES CAST", "", 99), line("BLANKS", "", 4),
                            line("NONE OF THESE CANDIDATES", "", 1), line("WRITE-IN", "", 5)]) + "\n")
    votes, _, _ = I.read_precinct_file(f)
    assert votes[("02020", "P1")] == {"TOTAL": [10, 0, 6]}       # Harris; 'none of these' and write-ins are votes


def test_normalising_precinct_labels():
    assert I.norm("BE-3") == I.norm("be3") == "BE3"
    assert I.norm("0015") == "15" and I.norm("P01A") == "P1A" and I.norm("Pct. 4 A") == "PCT4A"
    assert I.norm("The Newnan Centre") == I.norm("NEWNAN CENTRE")
    assert I.norm("Smith & Jones") == "SMITHANDJONES"


def test_match_tiers_in_order():
    atlas = [("p1", ["SC01B"], ["121SC01B", "SC01B"]), ("p2", ["AD01", "ADDISON 01"], ["067AD01", "ADDISON 01"]),
             ("p3", ["7"], ["0077", "AUSTIN (DUN)"]), ("p4", ["9"], ["0099", "RUSSOM ELEMENTARY SCHOOL"]),
             ("p5", ["12"], ["0012", "LAST ONE"])]
    hit, rest = I.match_county(["sc01b", "Addison 01", "Austin", "Russom Elementary", "0012", "Something Else"], atlas)
    assert hit["sc01b"] == ("p1", "code")                       # the state's own code, case ignored
    assert hit["Addison 01"] == ("p2", "code")
    assert hit["0012"] == ("p5", "name")                        # the atlas's own code
    assert hit["Austin"] == ("p3", "normalised")                # the bracketed city tag is dropped
    assert hit["Russom Elementary"] == ("p4", "truncated")      # one name is the other cut short
    assert rest == {"Something Else": "unmatched"}
    # a county with one precinct on each side: they are the same precinct whatever it is called
    assert I.match_county(["Admin Building"], [("p9", ["BCAB"], ["035BCAB", "JUDICIAL CENTER"])])[0] == {
        "Admin Building": ("p9", "only_precinct")}


def test_match_never_guesses():
    # a key shared by two precincts is not used
    hit, rest = I.match_county(["WARD 1"], [("a", [], ["x1", "Ward 1"]), ("b", [], ["x2", "WARD 1"]), ("c", [], ["x3", "Other"])])
    assert hit == {} and rest == {"WARD 1": "unmatched"}
    # two labels that normalise to one key both stay out (1-11 and 11-1 are different precincts)
    hit, rest = I.match_county(["1-11", "11-1", "zz"], [("a", [], ["111", "A"]), ("b", [], ["B", "B"]), ("c", [], ["C", "C"]), ("d", [], ["D", "D"])])
    assert hit == {} and set(rest) == {"1-11", "11-1", "zz"}
    # a short code is never 'truncated' into a longer one, and similar spellings are not matched
    hit, rest = I.match_county(["PR07", "Wattson Govt Complex"], [("a", [], ["PR07A", "PR07A"]), ("b", [], ["9", "WATSON GOVERNMENT COMPLEX"]),
                                                                 ("c", [], ["10", "THIRD"])])
    assert hit == {}
    # a label that could be the start of two precincts stays unmatched
    hit, _ = I.match_county(["Austin"], [("a", [], ["1", "AUSTIN DRIVE"]), ("b", [], ["2", "AUSTIN PARK"]), ("c", [], ["3", "Z"])])
    assert hit == {}
    # the last pair left over in a county is NOT paired off by elimination
    hit, rest = I.match_county(["A", "Mystery"], [("a", [], ["A", "A"]), ("b", [], ["B", "B"])])
    assert "Mystery" not in hit and rest == {"Mystery": "unmatched"}
    assert I.match_county(["One", "Two"], [("a", [], ["9", "Sole"])])[0] == {}


def test_parts_and_countywide_labels():
    atlas = [("p1", ["791148"], ["1571148", "1148"]), ("p2", ["791150"], ["1571150", "1150"])]
    hit, rest = I.match_county(["791148A", "791148B", "791150", "ABSENTEE", "EV-CLAYTON", "792007"], atlas,
                               I.RULES["TX"].parts, lambda lab: bool(I.COUNTYWIDE.search(lab.upper())))
    assert hit["791148A"] == ("p1", "part") and hit["791148B"] == ("p1", "part")     # two pieces of one precinct
    assert hit["791150"] == ("p2", "code")
    assert rest == {"ABSENTEE": "countywide", "EV-CLAYTON": "countywide", "792007": "unmatched"}
    for lab in ("ABSENTEE BY MAIL", "PROVISIONAL", "EARLY VOTING NLB", "ONE STOP 2", "TRANSFER", "OFFICE EV"):
        assert I.COUNTYWIDE.search(lab), lab
    for lab in ("EVERGREEN", "AVERY", "MAILLARD", "PROVIDENCE 3", "LEVEL CROSS"):
        assert not I.COUNTYWIDE.search(lab), lab


def test_two_numbers_stay_two_numbers():
    assert I.norm("1-11") != I.norm("11-1") and I.norm("1-11") != I.norm("111")
    assert I.norm("01-011") == I.norm("1-11") and I.norm("BE-3") == "BE3" and I.norm("0015") == "15"
    # so a label is never matched to a precinct whose two numbers run together differently
    assert I.match_county(["1-11"], [("a", [], ["11-1", "X"]), ("b", [], ["9", "Y"])])[0] == {}


def test_state_spellings_are_one_label_to_one_precinct():
    atlas = [("p1", ["0707"], ["0707", "0707"]), ("p2", ["0711"], ["0711", "0711"])]
    last = I.RULES["RI"].spell
    hit, rest = I.match_county(["CRANSTON 0707", "CRANSTON 0711", "CRANSTON LIMITED", "CRANSTON PRESIDENTIAL"], atlas,
                               countywide=lambda lab: bool(I.COUNTYWIDE.search(lab.upper()) or I.RULES["RI"].countywide(lab)),
                               spellings=last)
    assert hit == {"CRANSTON 0707": ("p1", "spelling"), "CRANSTON 0711": ("p2", "spelling")}
    assert rest == {"CRANSTON LIMITED": "countywide", "CRANSTON PRESIDENTIAL": "countywide"}
    # two labels whose spelling lands on one precinct: neither is matched
    hit, rest = I.match_county(["CRANSTON 0707", "WARWICK 0707"], atlas, spellings=last)
    assert hit == {} and set(rest) == {"CRANSTON 0707", "WARWICK 0707"}


def test_pieces_may_join_a_precinct_already_matched_only_when_the_rule_says_so():
    atlas = [("p1", ["200100"], ["06001200100", "06001200100"]), ("p2", ["0050003A"], ["060370050003A", "x"])]
    ca = I.RULES["CA"]
    hit, _ = I.match_county(["200100", "200100A", "0050003A", "0050003AA"], atlas, ca.parts, variants_join=ca.parts_join)
    assert hit == {"200100": ("p1", "code"), "200100A": ("p1", "part"),          # in person + vote by mail
                   "0050003A": ("p2", "code"), "0050003AA": ("p2", "part")}      # a precinct whose own number ends in A
    hit, rest = I.match_county(["200100", "200100A"], atlas, ca.parts)           # without the say-so: not joined
    assert "200100A" not in hit and rest == {"200100A": "unmatched"}


def test_state_rules_read_the_code_the_returns_use():
    def keys(usps, extra, name="n", code="c"):
        return [k for k in I.RULES[usps].codes({"code": code, "name": name, "extra": extra}) if k]
    assert keys("AK", {"Precinct_N": "09-105 Girdwood"}) == ["09-105"] and I.norm("009-105") == I.norm("09-105")
    assert keys("DC", {}, name="Precinct 17") == ["17"]
    assert keys("NH", {"DISTRICT": "Colebrook- entire"}) == ["Colebrook"]
    assert keys("MA", {"TOWN": "BOSTON", "WP_DISTRIC": "1-3"}) == ["BOSTON|1-3"]
    assert I.RULES["MA"].spell("BOSTON_ward1_precinct3") == ["BOSTON|1-3"]
    assert I.RULES["MA"].spell("ACTON_ward0_precinct6") == ["ACTON|6"]
    assert I.RULES["MA"].parts("ACTON_ward0_precinct6A") == ["ACTON|6"] and I.RULES["MA"].parts("ACTON_ward0_precinct6") == []
    assert I.RULES["MD"].spell("001-021") == ["01-021"] and I.RULES["MD"].spell("016-000") == ["16-000", "16"]
    assert I.RULES["VA"].spell("332 - COATES") == ["332"] and I.RULES["VA"].spell("COATES") == []
    assert I.RULES["NM"].spell("PCT 057") == ["057"] and I.RULES["NM"].spell("PRECINCT 151") == ["151"]
    assert I.RULES["LA"].spell("02 028") == ["2-028", "2-28", "028"] and I.RULES["LA"].spell("00 151") == ["151"]
    assert I.RULES["LA"].spell("00 K014") == ["K014", "14-K"]
    assert I.RULES["LA"].parts("01 002 A") == ["1-002", "1-2", "002"] and "N24" in I.RULES["LA"].parts("00 N24 AK")
    assert I.RULES["HI"].parts("41-01 VSC") == ["41-01"] and I.RULES["HI"].parts("41-01") == []
    assert I.RULES["ID"].spell("37 Pocatello") == ["37 Pocatello", "Pocatello 37", "Pocatello"]
    assert I.RULES["OK"].countywide("559999") and not I.RULES["OK"].countywide("550334")
    mi = I.RULES["MI"]
    k = mi.codes({"code": "c", "name": "n", "extra": {"PrecinctLongName": "City of Allen Park, Precinct 6",
                                                       "JurisdictionName": "Allen Park", "Precinct": "006", "Ward": "00"}})
    assert k == ["ALLEN PARK CITY|6|0", "ALLEN PARK CITY|6"] and mi.spell("ALLEN PARK CITY 6 Ward 0") == k
    assert mi.countywide("DETROIT CITY 929 Ward 0CB") and mi.pool[0]("DETROIT CITY 929 Ward 0CB") == "DETROIT CITY"
    assert set(I.STATEWIDE) <= set(I.PRECINCT_FILES) and len(I.STATEWIDE) == 35 and "PA" not in I.STATEWIDE
    assert all(s in I.RULES for s in I.STATEWIDE)


def test_a_precinct_listed_twice_with_the_same_votes_is_counted_once(monkeypatch):
    monkeypatch.setitem(I.RULES, "ZZ", I.Rule("test", repeat_of=I.RULES["IN"].repeat_of))
    votes = {("99001", "A"): {"TOTAL": [600, 200, 0]}, ("99001", "110004"): {"TOTAL": [5, 5, 0]},
             ("99001", "PENN TWP 4 110004"): {"TOTAL": [5, 5, 0]},             # the same line again: dropped
             ("99001", "PENN TWP 5 110005"): {"TOTAL": [7, 7, 0]},             # no twin: kept
             ("99001", "110006"): {"TOTAL": [1, 1, 0]}, ("99001", "PENN TWP 6 110006"): {"TOTAL": [1, 2, 0]}}   # differs: kept
    rep = _tally(votes, withhold=False)["report"]
    assert rep["repeated_votes_dropped"] == 10 and rep["total_votes"] == 800 + 10 + 14 + 2 + 3


def test_votes_pooled_by_an_area_that_is_not_a_county(monkeypatch):
    # Alaska's way: absentee ballots reported per house district, with no county on the line
    monkeypatch.setitem(I.RULES, "ZZ", I.Rule(
        "test", pool=(lambda lab: lab.split()[1] if lab.startswith("District ") else None,
                      lambda p: p["extra"].get("hd"))))
    precincts = [{"id": "p:a", "code": "A", "name": "Alpha", "county": "99001", "extra": {"hd": "1"}},
                 {"id": "p:b", "code": "B", "name": "Beta", "county": "99001", "extra": {"hd": "2"}}]
    links = {"p:a": {"state_house_district": [("h:1", 1.0)]}, "p:b": {"state_house_district": [("h:2", 1.0)]},
             "us:county:99001": {"state_house_district": [("h:1", 0.5), ("h:2", 0.5)]}}
    votes = {("99001", "Alpha"): {"TOTAL": [60, 20, 0]}, ("99001", "Beta"): {"TOTAL": [20, 60, 0]},
             ("", "District 1 - Absentee"): {"TOTAL": [30, 10, 0]}, ("", "District 2 - Absentee"): {"TOTAL": [5, 15, 0]}}
    res = I.tally_state("ZZ", votes, {"99001": "ONE"}, precincts, links, {"us:county:99001"})
    rows = {r["geo_id"]: r for r in res["rows"]}
    assert (rows["h:1"]["dem"], rows["h:1"]["rep"]) == (90, 30) and (rows["h:2"]["dem"], rows["h:2"]["rep"]) == (25, 75)
    assert rows["h:1"]["allocated_vote_share"] == pytest.approx(40 / 120)
    assert "us:county:99001" not in rows and res["report"]["county_rows"] is False    # a county sum would miss the pools
    assert res["state_row"]["total"] == 220


def test_ballots_cast_and_registration_ride_on_precinct_county_and_state_rows():
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "beta"): {"TOTAL": [200, 600, 0]}}
    counts = {"ballots_cast": {("99001", "Alpha"): 820, ("99001", "beta"): 810},
              "registered_voters": {("99001", "Alpha"): 1000, ("99001", "beta"): 1200}, "TURNOUT PCT": {}}
    res = _tally(votes, counts=counts)
    rows = {r["geo_id"]: r for r in res["rows"]}
    assert (rows["p:a"]["ballots_cast"], rows["p:a"]["registered_voters"]) == (820, 1000)
    assert (rows["us:county:99001"]["ballots_cast"], res["state_row"]["registered_voters"]) == (1630, 2200)
    assert "ballots_cast" not in rows["d:1"] and res["report"]["carries"] == ["ballots_cast", "registered_voters"]


def test_report_gives_the_truncated_name_share():
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "Beta Elementary School Gym"): {"TOTAL": [100, 100, 0]}}
    precincts = [PRECINCTS[0], {**PRECINCTS[1], "name": "Beta Elementary"}, PRECINCTS[2]]
    rep = I.tally_state("ZZ", votes, {}, precincts, LINKS, COUNTIES)["report"]
    assert rep["truncated_name_vote_share"] == 0.2 and rep["match_tiers"]["truncated"] == 1


def test_allocation_rule():
    matched = {"a": [500.0, 150.0, 10.0], "b": [100.0, 300.0, 5.0]}
    parts = I.allocate(matched, [80.0, 40.0, 0.0])
    assert parts["a"] == pytest.approx([80 * 500 / 600, 40 * 150 / 450, 0])        # each party follows its own votes
    assert parts["b"] == pytest.approx([80 * 100 / 600, 40 * 300 / 450, 0])
    assert [parts["a"][i] + parts["b"][i] for i in range(3)] == pytest.approx([80, 40, 0])   # nothing lost
    # a party with no matched votes in the county follows the precincts' totals
    parts = I.allocate({"a": [30.0, 0.0, 0.0], "b": [10.0, 0.0, 0.0]}, [0.0, 8.0, 0.0])
    assert parts["a"][1] == pytest.approx(6.0) and parts["b"][1] == pytest.approx(2.0)
    assert I.allocate({}, [5.0, 5.0, 0.0]) == {} and I.allocate({"a": [0.0, 0.0, 0.0]}, [5.0, 0.0, 0.0]) == {}


PRECINCTS = [{"id": "p:a", "code": "A", "name": "Alpha", "county": "99001", "extra": {}},
             {"id": "p:b", "code": "B", "name": "Beta", "county": "99001", "extra": {}},
             {"id": "p:c", "code": "C", "name": "Gamma", "county": "99003", "extra": {}}]
LINKS = {"p:a": {"congressional_district": [("d:1", 1.0)]},
         "p:b": {"congressional_district": [("d:1", 0.5), ("d:2", 0.5)]},
         "us:county:99001": {"congressional_district": [("d:1", 0.7), ("d:2", 0.3)]},
         "us:county:99003": {"congressional_district": [("d:2", 1.0)]}}        # a county wholly inside one district
COUNTIES = {"us:county:99001", "us:county:99003"}


def _tally(votes, **kw):
    return I.tally_state("ZZ", votes, {"99001": "ONE", "99003": "THREE"}, PRECINCTS, LINKS, COUNTIES, **kw)


def test_tally_sums_to_districts_with_shares():
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "beta"): {"TOTAL": [200, 600, 0]},
             ("99001", "ABSENTEE"): {"TOTAL": [80, 80, 0]},
             ("99003", "Renamed Since"): {"TOTAL": [6, 20, 0]},              # unmatched, but their county is whole in d:2
             ("99003", "Also New"): {"TOTAL": [4, 10, 0]}}
    res = _tally(votes)
    rep = res["report"]
    assert rep["passed"] and rep["total_votes"] == 1800
    assert (rep["source_precincts"], rep["precincts_matched"], rep["source_countywide_labels"]) == (4, 2, 1)
    assert rep["matched_vote_share"] == round(1600 / 1800, 4) and rep["allocated_vote_share"] == round(160 / 1800, 4)
    assert rep["unmatched_vote_share"] == round(40 / 1800, 4)
    rows = {r["geo_id"]: r for r in res["rows"]}
    a, b = rows["p:a"], rows["p:b"]
    assert (a["dem"], a["rep"]) == pytest.approx((600 + 80 * 600 / 800, 200 + 80 * 200 / 800))
    assert a["allocated_vote_share"] == pytest.approx(80 / 880) and a["matched_vote_share"] == pytest.approx(800 / 880)
    assert a["dem"] + b["dem"] == pytest.approx(880) and a["rep"] + b["rep"] == pytest.approx(880)
    d1, d2 = rows["d:1"], rows["d:2"]
    assert d1["dem"] == pytest.approx(a["dem"] + b["dem"] / 2) and d1["rep"] == pytest.approx(a["rep"] + b["rep"] / 2)
    # d:2 takes half of Beta and all of county 99003, exactly, though that county's precinct never matched
    assert d2["dem"] == pytest.approx(b["dem"] / 2 + 10) and d2["rep"] == pytest.approx(b["rep"] / 2 + 30)
    assert d2["estimated_vote_share"] == 0 and d1["total"] + d2["total"] == pytest.approx(1800)
    # counties are straight sums and need no matching
    assert (rows["us:county:99001"]["total"], rows["us:county:99003"]["total"]) == (1760, 40)
    assert rows["us:county:99003"]["matched_vote_share"] == 1.0
    assert res["state_row"]["total"] == 1800 and res["state_row"]["level"] == "state"
    assert rows["p:a"]["lean_vs_state"] == pytest.approx((a["dem"] / (a["dem"] + a["rep"]) - 890 / 1800) * 100)
    assert ("99001", "ONE", "ABSENTEE", "countywide", 80, 80, 0) in res["leftovers"]


def test_state_fails_and_stores_nothing_when_too_many_votes_are_unmatched():
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "Old Seven"): {"TOTAL": [50, 50, 0]}}
    res = _tally(votes)
    assert not res["report"]["passed"] and res["rows"] == [] and res["state_row"] is None and res["leftovers"] == []
    assert "11.1%" in res["report"]["reason"] and "districts" not in res["report"]
    assert res["report"]["failed_on"] == "match"


def test_a_state_whose_file_is_known_to_be_wrong_stores_nothing(monkeypatch):
    monkeypatch.setitem(I.RULES, "ZZ", I.Rule("test", defect="The file holds half the votes."))
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "beta"): {"TOTAL": [200, 600, 0]}}
    res = _tally(votes)
    rep = res["report"]
    assert not rep["passed"] and res["rows"] == [] and res["state_row"] is None
    assert rep["reason"] == "The file holds half the votes." and rep["failed_on"] == "source_file"
    assert rep["matched_vote_share"] == 1.0                       # still measured and reported
    assert I.RULES["LA"].defect and I.RULES["IN"].defect and not I.RULES["GA"].defect


def test_unmatched_votes_in_a_districts_counties_bound_it_and_can_withhold_it(monkeypatch):
    # 60 votes in county 99001 match no precinct. d:1 and d:2 both draw on that county through its precincts, so all
    # 60 could belong to either; county 99003 lies whole in d:2, so its unmatched votes are already there, exactly.
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "beta"): {"TOTAL": [200, 600, 0]},
             ("99001", "Gone Since"): {"TOTAL": [30, 30, 0]}, ("99003", "Renamed Since"): {"TOTAL": [6, 20, 0]}}
    res = _tally(votes)
    rows = {r["geo_id"]: r for r in res["rows"]}
    assert rows["d:1"]["max_unplaced_vote_share"] == pytest.approx(60 / rows["d:1"]["total"])        # 4.9%: stored
    assert 0.02 < rows["d:1"]["max_unplaced_vote_share"] < 0.10 and "d:2" not in rows
    held = {w[0]: w for w in res["withheld"]}
    assert held["d:2"][2] == "unplaced" and held["d:2"][5] > 0.10
    rule = res["report"]["unplaced_rule"]
    assert (rule["applied"], rule["over_limit"], rule["over_caution"], rule["districts_otherwise_stored"]) == (True, 1, 2, 2)
    # precinct, county and state rows carry no bound
    assert all("max_unplaced_vote_share" not in r for r in res["rows"] if r["level"] in ("precinct", "county"))


def test_a_district_checked_against_the_states_own_figure_and_found_wrong_is_withheld_by_name(monkeypatch):
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "beta"): {"TOTAL": [200, 600, 0]}}
    monkeypatch.setitem(I.KNOWN_WRONG, "d:1", "State Board report")
    res = _tally(votes)
    assert "d:1" not in {r["geo_id"] for r in res["rows"]} and "d:2" in {r["geo_id"] for r in res["rows"]}
    w = [w for w in res["withheld"] if w[0] == "d:1"][0]
    assert (w[2], w[6]) == ("official_check", "State Board report")
    assert res["report"]["districts"]["congressional_district"]["withheld_official_check"] == 1
    assert all(k.startswith("us:") and v for k, v in I.KNOWN_WRONG.items() if k != "d:1")


def test_caution_starts_at_a_tenth_allocated_and_at_two_percent_unplaced():
    row = {"basis": "computed_from_precincts", "level": "congressional_district", "allocated_vote_share": 0.12,
           "max_unplaced_vote_share": 0.0}
    assert "several percent" in R._caution(row, None) and "about a point" in R._caution(row, None)
    assert R._caution({**row, "allocated_vote_share": 0.08}, None) is None
    both = R._caution({**row, "max_unplaced_vote_share": 0.031}, None)
    assert "several percent" in both and "3.1%" in both and "too low by up to that much" in both
    assert R._caution({**row, "basis": "reported"}, None) is None
    del row["max_unplaced_vote_share"]                       # a data file from before the column: no error, no words
    assert R._caution({**row, "allocated_vote_share": 0.0}, None) is None


def test_weak_districts_and_precincts_are_withheld():
    # under 3% of the state is unmatched (it passes), but all of it sits in the split county that makes up district d:1
    votes = {("99001", "Alpha"): {"TOTAL": [600, 200, 0]}, ("99001", "beta"): {"TOTAL": [200, 600, 0]},
             ("99001", "Gone"): {"TOTAL": [100, 100, 0]}, ("99003", "Gamma"): {"TOTAL": [3000, 3000, 0]}}
    res = _tally(votes)
    assert res["report"]["passed"] and res["report"]["unmatched_vote_share"] == round(200 / 7800, 4)
    d = res["report"]["districts"]["congressional_district"]
    assert (d["stored"], d["withheld_unmatched"], d["withheld_allocated"], d["votes_placed_share"]) == (1, 1, 0, 1.0)
    assert [r["geo_id"] for r in res["rows"] if r["level"] == "congressional_district"] == ["d:2"]
    assert [(w[0], w[2]) for w in res["withheld"]] == [("d:1", "unmatched")]
    # most of a precinct's votes allocated from a countywide pool: its own row is withheld, its district still counts it
    votes = {("99001", "Alpha"): {"ELECTION DAY": [30, 10, 0]}, ("99001", "beta"): {"ELECTION DAY": [10, 30, 0]},
             ("99001", "EARLY VOTING SITE"): {"EARLY VOTING": [100, 100, 0]}}
    res = _tally(votes)
    assert res["report"]["precinct_rows_withheld_allocated"] == 2
    assert not any(r["level"] == "precinct" for r in res["rows"])
    assert {w[0]: w[2] for w in res["withheld"]} == {"p:a": "allocated", "p:b": "allocated", "d:1": "allocated", "d:2": "allocated"}
    assert len(_tally(votes, withhold=False)["rows"]) == 2 + 2 + 1      # everything kept when asked (the test harness)


def test_a_label_with_no_election_day_votes_is_countywide_where_modes_are_reported():
    votes = {("99001", "Alpha"): {"ELECTION DAY": [300, 100, 0], "EARLY VOTING": [300, 100, 0]},
             ("99001", "beta"): {"ELECTION DAY": [100, 300, 0], "EARLY VOTING": [100, 300, 0]},
             ("99001", "CLAYTON LIBRARY"): {"EARLY VOTING": [50, 50, 0]},     # an early-vote site by behaviour, not by name
             ("99001", "Seven"): {"ELECTION DAY": [10, 10, 0]}}               # a real precinct the atlas does not have
    kinds = {x[2]: x[3] for x in _tally(votes)["leftovers"]}
    assert kinds == {"CLAYTON LIBRARY": "countywide", "Seven": "unmatched"}


def test_allocation_test_measures_the_rule_against_known_precinct_votes():
    votes = {("99001", "Alpha"): {"ELECTION DAY": [3000, 1000, 0], "EARLY VOTING": [6000, 2000, 0]},
             ("99001", "beta"): {"ELECTION DAY": [1000, 3000, 0], "EARLY VOTING": [2000, 6000, 0]}}
    t = I.allocation_test("ZZ", votes, {}, PRECINCTS, LINKS, COUNTIES)
    band = t["levels"]["congressional_district"]["over_60pct_allocated"]
    assert t["counties_tested"] == 1 and band["units"] == 2
    assert band["margin_error_max"] == 0 and band["votes_error_pct_max"] == 0    # early voters here vote like election day
    assert I.allocation_test("ZZ", {("99001", "Alpha"): {"TOTAL": [1, 1, 0]}}, {}, PRECINCTS, LINKS, COUNTIES) is None


# ---------- end to end against the fixture atlas, and the tool ----------

@pytest.fixture
def loaded(tmp_path, monkeypatch):
    """A results file built from the two fixtures against the test atlas (Essex County NJ, two precincts)."""
    path = tmp_path / R.NAME
    monkeypatch.setenv("ATLAS_RESULTS_DB", str(path))
    monkeypatch.setenv("ATLAS_PROFILES_DB", str(tmp_path / "atlas.profiles.db"))     # not there until a test makes it
    out = I.open_out(path)
    atlas = connect(readonly=True)
    rep = I.load_precincts(out, atlas, "NJ", PRECINCT)
    out.close()
    return path, rep


def test_precinct_load_end_to_end(loaded):
    path, rep = loaded
    assert rep["passed"] and rep["total_votes"] == 1225
    assert rep["match_tiers"] == {"name": 2}                         # 'Newark Ward A' by name, '34013b' by the atlas code
    assert rep["unmatched_vote_share"] == round(40 / 1225, 4) and rep["allocated_vote_share"] == round(120 / 1225, 4)
    assert rep["ballots_or_registration_offices"] == ["registered_voters"] and rep["carries"] == ["registered_voters"]
    out = I.open_out(path)
    got = dict(out.execute("SELECT level, registered_voters FROM results WHERE registered_voters IS NOT NULL"))
    assert got == {"precinct": 900, "county": 900, "state": 900}       # the one precinct line the fixture carries
    c = sqlite3.connect(path)
    get = lambda gid: c.execute("SELECT dem, rep, other, total, basis FROM results WHERE geo_id = ?", (gid,)).fetchone()
    assert get("us:county:34013") == (700, 510, 15, 1225, "computed_from_precincts")
    assert get("us:state:34")[:4] == (700, 510, 15, 1225)
    a, b = get("us:precinct:34013A"), get("us:precinct:34013B")
    assert a[0] == pytest.approx(500 + 100 * 500 / 600, abs=0.01) and a[1] == pytest.approx(150 + 60 * 150 / 450, abs=0.01)
    assert a[3] + b[3] == pytest.approx(1225, abs=0.02)
    # precinct B is split 75 / 25 between the two congressional districts
    d10, d08 = get("us:congressional_district:3410"), get("us:congressional_district:3408")
    assert d10[0] == pytest.approx(a[0] + 0.75 * b[0], abs=0.02)
    # the county's 40 unmatched votes could all belong to either district: 3.6% of the larger one's total (stored,
    # with the bound), 35% of the smaller one's (withheld)
    bound = c.execute("SELECT max_unplaced_vote_share FROM results WHERE geo_id = 'us:congressional_district:3410'").fetchone()[0]
    assert bound == pytest.approx(40 / d10[3], abs=1e-6) and d08 is None
    w = c.execute("SELECT reason, max_unplaced_vote_share FROM withheld WHERE geo_id = 'us:congressional_district:3408'").fetchone()
    assert w[0] == "unplaced" and w[1] == pytest.approx(40 / (1225 - d10[3]), abs=1e-4)
    assert rep["districts"]["congressional_district"]["withheld_unplaced"] == 1 and rep["unplaced_rule"]["applied"]
    assert "10%" in R.election_results("us:congressional_district:3408")["note"]
    r10 = R.election_results("us:congressional_district:3410")["results"][0]
    assert r10["max_unplaced_vote_share"] == round(bound, 4) and "too low by up to that much" in r10["caution"]
    assert get("us:state_senate_district:34029")[3] == pytest.approx(1225, abs=0.02)
    kinds = dict(c.execute("SELECT precinct, kind FROM precinct_unmatched"))
    assert kinds == {"ABSENTEE": "countywide", "Old Ward C": "unmatched"}
    src = c.execute("SELECT license, publisher FROM sources WHERE id = 'medsl-precinct-2024-nj'").fetchone()
    assert src == ("CC0 1.0", "MIT Election Data and Science Lab")


def test_tool_returns_computed_district_with_its_shares(loaded):
    res = R.election_results("us:congressional_district:3410")
    assert res["level"] == "congressional_district" and res["office"] == "U.S. President"
    r = res["results"][0]
    assert r["year"] == 2024 and r["basis"] == "computed_from_precincts"
    assert (r["dem"], r["rep"]) == (671, 425) and r["margin"].startswith("D+")
    assert r["matched_vote_share"] + r["allocated_vote_share"] + r["estimated_vote_share"] == pytest.approx(1, abs=0.001)
    assert 0 < r["estimated_vote_share"] < 0.05
    assert "not an official result" in res["caveat"] and res["state_match"]["stored"] is True
    assert res["computed_states"] == ["NJ"]
    assert res["sources"][0]["license"] == "CC0 1.0" and "MIT Election Data and Science Lab" in res["attribution"]
    assert "lean" not in r and "lean_vs_state" in r and "national" in res["lean_note"]
    # no CVAP anywhere: the vote count, a note, and no rate
    assert "turnout_rate" not in r and "No turnout rate" in res["turnout_note"]


def _profiles(path, period="2020-2024", withheld=()):
    """A stand-in for the demographics build's atlas.profiles.db: just the tables turnout rates read."""
    d = sqlite3.connect(path)
    d.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE cvap (geo_id TEXT PRIMARY KEY, cvap_total INTEGER, cvap_total_moe INTEGER);
        CREATE TABLE withheld_districts (geo_id TEXT PRIMARY KEY, level TEXT);
    """)
    d.execute("INSERT INTO meta VALUES ('cvap_release', ?)", (period,))
    d.executemany("INSERT INTO cvap VALUES (?,?,?)", [("us:county:34013", 2450, 60), ("us:congressional_district:3410", 2219, 80),
                                                      ("us:state:34", 2450, 60)])
    d.executemany("INSERT INTO withheld_districts VALUES (?, 'congressional_district')", [(w,) for w in withheld])
    d.commit()
    d.close()


def test_tool_gives_a_turnout_rate_only_with_cvap(loaded, tmp_path):
    # no demographics file: no figure, and the reason
    assert "cvap" not in R.cvap_for("us:county:34013", 2024) and "loaded" in R.cvap_for("us:county:34013", 2024)["why"]
    _profiles(tmp_path / "atlas.profiles.db")
    assert R.cvap_for("us:county:34013", 2024) == {"cvap": 2450, "moe": 60, "period": "2020-2024", "basis": "published"}
    assert "cvap" not in R.cvap_for("us:county:34013", 2016)          # an election outside the survey period
    assert "cvap" not in R.cvap_for("us:county:99999", 2024)          # a geography the tabulation does not have
    res = R.election_results("us:county:34013")
    r = res["results"][0]
    assert r["turnout_rate"] == 0.5 and (r["cvap"], r["cvap_moe"]) == (2450, 60)
    assert r["turnout_basis"] == "2024 presidential votes divided by citizen voting-age population, 2020-2024 estimate"
    assert "No turnout rate" not in res["turnout_note"] and "survey estimate" in res["turnout_note"]
    assert R.election_results("us:congressional_district:3410")["results"][0]["turnout_rate"] == pytest.approx(0.5, abs=0.001)
    # precincts never get a rate: the Census Bureau publishes no CVAP for them
    pid = I.open_out(loaded[0]).execute("SELECT geo_id FROM results WHERE level = 'precinct'").fetchone()[0]
    res = R.election_results(pid)
    assert "turnout_rate" not in res["results"][0] and "voting precincts" in res["turnout_note"]


def test_no_turnout_rate_for_a_district_redrawn_since_the_tabulation(loaded, tmp_path):
    _profiles(tmp_path / "atlas.profiles.db", withheld=["us:congressional_district:3410"])
    assert "redrawn" in R.cvap_for("us:congressional_district:3410", 2024)["why"]
    res = R.election_results("us:congressional_district:3410")
    assert "turnout_rate" not in res["results"][0] and "cvap" not in res["results"][0]
    assert "redrawn for 2026" in res["turnout_note"]
    assert "turnout_rate" in R.election_results("us:county:34013")["results"][0]       # counties are not redrawn


def test_a_file_that_is_not_the_profiles_file_gives_no_rate(loaded, tmp_path):
    sqlite3.connect(tmp_path / "atlas.profiles.db").execute("CREATE TABLE other (x)").connection.close()
    assert "cvap" not in R.cvap_for("us:county:34013", 2024)
    assert "turnout_rate" not in R.election_results("us:county:34013")["results"][0]


def test_tool_shows_reported_beside_computed_and_fills_lean(loaded):
    path, _ = loaded
    out = I.open_out(path)
    I.load_county(out, connect(readonly=True), COUNTY)       # the fixture atlas has Essex County only
    out.close()
    res = R.election_results("us:county:34013")
    got = [(r["year"], r["basis"]) for r in res["results"]]
    assert got == [(2024, "reported"), (2024, "computed_from_precincts"), (2020, "reported")]
    rep24 = res["results"][0]
    assert (rep24["dem"], rep24["rep"], rep24["total"]) == (5000, 2300, 7500)
    assert rep24["margin"] == "D+36.0" and rep24["swing"] == "R+15.2" and rep24["lean"] == "D+4.0"
    assert "matched_vote_share" not in rep24 and res["results"][1]["matched_vote_share"] == 1.0
    assert "lean" in res["results"][1] and "lean_note" not in res      # the national share now exists
    assert [r["year"] for r in R.election_results("us:county:34013", year=2020)["results"]] == [2020]
    assert R.election_results("us:state:34", year=2024)["results"][0]["total"] == 7550


def test_tool_answers_plainly_when_it_has_nothing(loaded):
    assert "No geography" in R.election_results("us:county:99999")["error"]
    res = R.election_results("us:place:3451000")
    assert res["results"] == [] and "states and counties" in res["note"]
    path, _ = loaded
    c = sqlite3.connect(path)
    c.execute("DELETE FROM results WHERE geo_id = 'us:congressional_district:3408'")
    c.execute("INSERT OR REPLACE INTO withheld VALUES ('us:congressional_district:3408', 'congressional_district', 'NJ', 2024, 'allocated', 0.71, 0.0, NULL, NULL)")
    c.execute("UPDATE coverage SET passed = 0, report = json_set(report, '$.reason', 'Too few matched.') WHERE region = 'NJ'")
    c.commit()
    assert "could not be matched" in R.election_results("us:congressional_district:3408")["note"]
    c.execute("UPDATE coverage SET passed = 1")
    c.commit()
    assert "71% of its 2024 votes were cast countywide" in R.election_results("us:congressional_district:3408")["note"]


def test_caution_on_heavily_allocated_figures(loaded):
    path, _ = loaded
    c = sqlite3.connect(path)
    c.execute("UPDATE results SET allocated_vote_share = 0.45, matched_vote_share = 0.52 WHERE geo_id = 'us:congressional_district:3410'")
    c.execute("""UPDATE coverage SET report = json_set(report, '$.allocation_test', json('{"levels": {"congressional_district":
                 {"30_to_60pct_allocated": {"units": 4, "margin_error_median": 0.5, "margin_error_max": 0.6}}}}'))""")
    c.commit()
    caution = R.election_results("us:congressional_district:3410")["results"][0]["caution"]
    assert "45% of these votes were cast countywide" in caution and "median of 0.5 and at most 0.6 points" in caution
    assert "caution" not in R.election_results("us:county:34013")["results"][0]


def test_server_is_unchanged_without_a_results_file(tmp_path, monkeypatch):
    from mcp.server.mcpserver import MCPServer

    from election_atlas import server
    # the test server was imported with no results file beside its atlas: the tool is not listed
    assert "election_results" not in {t.name for t in asyncio.run(server.mcp.list_tools())}
    monkeypatch.setenv("ATLAS_RESULTS_DB", str(tmp_path / "absent.db"))
    assert not R.available()
    assert R.election_results("us:county:34013") == {"error": "Election results are not loaded on this server."}
    fresh = MCPServer("t")
    R.register(fresh)
    assert asyncio.run(fresh.list_tools()) == []


def test_tool_is_registered_read_only_when_the_file_is_there(loaded):
    from mcp.server.mcpserver import MCPServer
    fresh = MCPServer("t")
    R.register(fresh)
    (tool,) = asyncio.run(fresh.list_tools())
    assert tool.name == "election_results" and tool.title == "Election results and partisan lean"
    a = tool.annotations.model_dump(by_alias=True)
    assert a["readOnlyHint"] is True and a["openWorldHint"] is False
    assert "US only" in tool.description and "never an official" in tool.description
    assert set(tool.model_dump(by_alias=True)["inputSchema"]["properties"]) == {"id", "year"}
    # called the way the server calls it (in a worker thread)
    out = asyncio.run(fresh.call_tool("election_results", {"id": "us:county:34013"}))
    assert '"computed_from_precincts"' in str(out) and "Essex County" in str(out)


def test_loader_refuses_to_write_into_the_atlas(tmp_path):
    with pytest.raises(SystemExit):
        I.main(["report", "--atlas", str(tmp_path / "a.db"), "--out", str(tmp_path / "a.db")])


def _block_tables(path, rows):
    """Add the block-profiles tables to a stand-in demographics file, with estimated CVAP rows (geo_id, cvap, moe)."""
    d = sqlite3.connect(path)
    d.executescript("""
        CREATE TABLE block_counts (geo_id TEXT); CREATE TABLE est_profile (geo_id TEXT PRIMARY KEY);
        CREATE TABLE est_flags (geo_id TEXT); CREATE TABLE est_validation (scope TEXT);
        CREATE TABLE est_cvap (geo_id TEXT PRIMARY KEY, cvap_total INTEGER, cvap_total_moe INTEGER);
        CREATE TABLE est_quality (geo_id TEXT PRIMARY KEY, uncovered_share REAL);""")
    d.executemany("INSERT INTO est_cvap VALUES (?,?,?)", rows)
    d.executemany("INSERT INTO est_quality VALUES (?, 0.012)", [(r[0],) for r in rows])
    d.commit()
    d.close()


def test_a_redrawn_district_gets_a_rate_from_the_estimated_cvap_when_the_block_tables_are_there(loaded, tmp_path):
    prof = tmp_path / "atlas.profiles.db"
    _profiles(prof, withheld=["us:congressional_district:3410"])
    gid = "us:congressional_district:3410"
    # block tables absent: exactly as before, no rate and the reason
    res = R.election_results(gid)
    assert "turnout_rate" not in res["results"][0] and "redrawn for 2026" in res["turnout_note"]
    assert R.cvap_for(gid, 2024) == {"why": "this district was redrawn for 2026, and the 2020-2024 citizen "
                                            "voting-age population is published only for its old lines"}
    # block tables present: the estimate, labelled as one, with a range from its margin
    _block_tables(prof, [(gid, 2000, 100), ("us:county:34013", 9999, 1)])
    assert R.cvap_for(gid, 2024) == {"cvap": 2000, "moe": 100, "period": "2020-2024", "basis": "estimated", "uncovered": 0.012}
    res = R.election_results(gid)
    r = res["results"][0]
    assert r["turnout_rate"] == pytest.approx(r["total"] / 2000, abs=0.001) and r["cvap_basis"] == "estimated" and r["cvap"] == 2000
    assert r["turnout_basis"] == ("2024 presidential votes (computed from precinct returns) divided by citizen voting-age "
                                  "population estimated by Boundary Atlas from 2020-2024 block-group figures on the 2026 lines")
    lo, hi = r["turnout_rate_range"]
    assert lo == pytest.approx(r["total"] / 2100, abs=0.001) and hi == pytest.approx(r["total"] / 1900, abs=0.001)
    assert lo < r["turnout_rate"] < hi
    assert "1.2%" in r["cvap_note"] and "estimate from block groups" in res["turnout_note"]
    # a geography with a published figure keeps it, and its wording, whatever the estimate table says
    c = R.election_results("us:county:34013")["results"][0]
    assert c["cvap"] == 2450 and "cvap_basis" not in c and "turnout_rate_range" not in c
    assert c["turnout_basis"] == "2024 presidential votes divided by citizen voting-age population, 2020-2024 estimate"
    # precincts never get a rate, estimate or not
    _block_tables_more = sqlite3.connect(prof)
    _block_tables_more.execute("INSERT INTO est_cvap VALUES ('us:precinct:34013A', 500, 10)")
    _block_tables_more.commit()
    assert "turnout_rate" not in R.election_results("us:precinct:34013A")["results"][0]
    # outside the survey period: no rate from the estimate either
    assert "why" in R.cvap_for(gid, 2016)


def test_local_districts_use_only_an_estimate(tmp_path, monkeypatch):
    prof = tmp_path / "atlas.profiles.db"
    _profiles(prof)
    monkeypatch.setenv("ATLAS_PROFILES_DB", str(prof))
    d = sqlite3.connect(prof)
    d.execute("INSERT INTO cvap (geo_id, cvap_total, cvap_total_moe) VALUES ('us:council_district:x', 700, 5)")
    d.commit()
    assert "why" in R.cvap_for("us:council_district:x", 2024, published=False)      # no block tables: nothing
    _block_tables(prof, [("us:council_district:x", 800, 20)])
    assert R.cvap_for("us:council_district:x", 2024, published=False)["cvap"] == 800
