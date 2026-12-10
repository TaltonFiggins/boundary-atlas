"""Block profiles: 2020 Census counts and block-group estimates on current lines, and how `demographic_profile`
labels them. No network: `fixtures/block_profiles/` holds real rows cut from the District of Columbia's PL 94-171
file (the state and county rows, three tracts, four blocks); everything else is a handful of made-up blocks laid
over the fixture atlas (Newark's two wards, two precincts, NJ-8 and NJ-10)."""

from __future__ import annotations

import math
import sqlite3
import sys
import zipfile
from pathlib import Path

import numpy as np
import pytest

from election_atlas import profiles
from election_atlas.db import connect
from election_atlas.ingest import block_profiles as bp
from election_atlas.ingest import demographics as demo_ingest

from test_demographics import NJ8, NJ10, built  # noqa: F401  (the profiles file the block tables are added to)

FIX = Path(__file__).parent / "fixtures" / "block_profiles"
C = {name: i for i, name in enumerate(bp.COUNT_COLS)}
WARD1, WARD2 = "us:council_district:3451000-1", "us:council_district:3451000-2"
PA, PB = "us:precinct:34013A", "us:precinct:34013B"
BOARD = "us:county_district:34013-3"


# ---------- reading the 2020 Census file ----------

def _zip(tmp_path: Path, name: str, members: dict[str, str]) -> Path:
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as z:
        for member, text in members.items():
            z.writestr(member, text)
    return path


def test_read_pl_takes_block_rows_from_the_real_layout_and_the_published_county_count(tmp_path):
    path = _zip(tmp_path, "dc2020.pl.zip", {f.name: f.read_text("latin-1") for f in FIX.glob("dc*.pl")})
    geoid, counts, lat, lon, county_pop, county_hu = bp.read_pl(path)
    assert geoid == ["110010001011000", "110010001011001", "110010001011006", "110010001021007"]   # blocks only
    first = dict(zip(bp.COUNT_COLS, counts[0].tolist()))
    assert first == {"population": 607, "voting_age": 579, "hispanic": 66, "white_nh": 459, "black_nh": 24, "aian_nh": 0,
                     "asian_nh": 42, "nhpi_nh": 0, "other_nh": 3, "two_or_more_nh": 13, "hispanic_18plus": 61,
                     "white_nh_18plus": 437, "black_nh_18plus": 24, "aian_nh_18plus": 0, "asian_nh_18plus": 42,
                     "nhpi_nh_18plus": 0, "other_nh_18plus": 3, "two_or_more_nh_18plus": 12, "housing_units": 495,
                     "occupied_units": 423}
    # Hispanic plus the seven not-Hispanic groups is everyone, at all ages and at 18 and over.
    assert sum(first[g] for g in bp.GROUPS) == 607 and sum(first[g + "_18plus"] for g in bp.GROUPS) == 579
    assert counts[3].tolist() == [0] * len(bp.COUNT_COLS)
    assert (lat[0], lon[0]) == (38.9100683, -77.0528631)
    assert county_pop == {"11001": 689545} and county_hu == {"11001": 350364}


def test_read_pl_refuses_a_file_whose_tables_disagree_with_its_header(tmp_path):
    members = {f.name: f.read_text("latin-1") for f in FIX.glob("dc*.pl")}
    lines = members["dc000012020.pl"].splitlines()
    row = next(i for i, ln in enumerate(lines) if "|0004034|" in ln)
    p = lines[row].split("|")
    p[bp.P2_START] = "608"
    lines[row] = "|".join(p)
    members["dc000012020.pl"] = "\n".join(lines) + "\n"
    with pytest.raises(RuntimeError, match="disagree"):
        bp.read_pl(_zip(tmp_path, "dc2020.pl.zip", members))


# ---------- a few made-up blocks over the fixture atlas ----------

# block, lon, lat, population, voting age, Hispanic, occupied units. Two block groups: ...001 and ...002.
BLOCKS = [
    ("340130001001000", -74.190, 40.740, 100, 80, 40, 30),    # ward 1, precinct A, NJ-10
    ("340130001001001", -74.190, 40.730, 300, 240, 60, 90),   # ward 2, precinct A, NJ-10
    ("340130001001002", -74.175, 40.740, 100, 80, 10, 30),    # ward 1, precinct B, NJ-10
    ("340130001002000", -74.168, 40.730, 200, 150, 100, 50),  # ward 2, precinct B, NJ-8
    ("340130001002001", -74.162, 40.740, 50, 50, 0, 25),      # outside Newark: no ward; precinct B, NJ-8
    ("340130001002002", -74.190, 40.745, 0, 0, 0, 0),         # nobody lives here; ward 1, precinct A, NJ-10
]
PRECINCT = [PA, PA, PB, PB, PB, PA]
CD = [NJ10, NJ10, NJ10, NJ8, NJ8, NJ10]


def _pl_line(n: int, **at: str) -> str:
    p = [""] * n
    for i, v in at.items():
        p[int(i[1:])] = v
    return "|".join(p) + "\n"


def _nj_pl(tmp_path: Path, county_total: int | None = None) -> Path:
    """A PL 94-171 zip for the made-up blocks, with every field the reader uses at its real position."""
    geo = _pl_line(97, **{f"f{bp.G_SUMLEV}": "050", f"f{bp.G_GEOCOMP}": "00", f"f{bp.G_LOGRECNO}": "0000002",
                          f"f{bp.G_GEOCODE}": "34013", f"f{bp.G_POP100}": str(county_total or sum(b[3] for b in BLOCKS)),
                          f"f{bp.G_HU100}": "300"})
    s1 = s2 = ""
    for k, (g, lon, lat, pop, vap, hisp, occ) in enumerate(BLOCKS):
        rec = f"{k + 10:07d}"
        geo += _pl_line(97, **{f"f{bp.G_SUMLEV}": "750", f"f{bp.G_GEOCOMP}": "00", f"f{bp.G_LOGRECNO}": rec,
                               f"f{bp.G_GEOCODE}": g, f"f{bp.G_POP100}": str(pop), f"f{bp.G_HU100}": str(occ + 5 if pop else 0),
                               f"f{bp.G_LAT}": f"{lat:+.7f}", f"f{bp.G_LON}": f"{lon:+.7f}"})
        hv = round(hisp * vap / pop) if pop else 0
        zeros = {f"f{bp.P2_START + n}": "0" for n in range(11)}
        s1 += _pl_line(149, **{**zeros, f"f{bp.S_LOGRECNO}": rec, f"f{bp.P2_START}": str(pop), f"f{bp.P2_START + 1}": str(hisp),
                               f"f{bp.P2_START + 4}": str(pop - hisp)})
        s2 += _pl_line(152, **{**zeros, f"f{bp.S_LOGRECNO}": rec, f"f{bp.P4_START}": str(vap), f"f{bp.P4_START + 1}": str(hv),
                               f"f{bp.P4_START + 4}": str(vap - hv), f"f{bp.H1_START}": str(occ + 5 if pop else 0),
                               f"f{bp.H1_START + 1}": str(occ), f"f{bp.H1_START + 2}": "5"})
    return _zip(tmp_path, "nj2020.pl.zip", {"njgeo2020.pl": geo, "nj000012020.pl": s1, "nj000022020.pl": s2})


@pytest.fixture
def nj(tmp_path, monkeypatch):
    """The made-up blocks wired in where the loader would read New Jersey's files."""
    from election_atlas.ingest import crosswalk
    pl = _nj_pl(tmp_path)
    monkeypatch.setattr(bp, "pl_path", lambda fips: pl)
    monkeypatch.setattr(bp, "WORK", tmp_path / "work")
    monkeypatch.setattr(crosswalk, "_split_district_files", lambda: None)
    monkeypatch.setattr(crosswalk, "_state_assignments", lambda fips, usps: {
        b[0]: {"congressional_district": cd, "precinct": p, "state_senate_district": "us:state_senate_district:34029",
               "state_house_district": "us:state_house_district:34099"} for b, p, cd in zip(BLOCKS, PRECINCT, CD)})
    monkeypatch.setattr(bp, "_baf", lambda fips, usps, suffix: (
        [{"BLOCKID": b[0], "PLACEFP": "51000"} for b in BLOCKS[:4]] if suffix == "_INCPLACE_CDP.txt" else []))
    return pl


def _units() -> bp.Units:
    """Block-group figures for the two made-up block groups (and their one tract): each measure 100 in the first
    block group and 300 in the second, margins 30 and 40, except where a test sets its own."""
    n = len(bp.ESTS)
    bg_keys = [e.key for e in bp.ESTS if e.unit == "block_group"]
    tr_keys = [e.key for e in bp.ESTS if e.unit == "tract"]
    est = {"block_group": np.array([[100.0] * len(bg_keys), [300.0] * len(bg_keys)]),
           "tract": np.array([[40.0] * len(tr_keys)])}
    moe = {"block_group": np.array([[30.0] * len(bg_keys), [40.0] * len(bg_keys)]), "tract": np.array([[12.0] * len(tr_keys)])}
    assert len(bg_keys) + len(tr_keys) == n
    for k, v in (("population", (500, 250)), ("voting_age", (400, 200)), ("citizen_voting_age", (360, 100)), ("households", (150, 75))):
        est["block_group"][:, bg_keys.index(k)] = v
    brackets = {m.key: np.zeros((2, len(m.brackets))) for m in bp.MEDIANS}
    brackets["median_household_income"][0, 4] = 100      # block group 1: everyone at $25,000 to $29,999
    brackets["median_household_income"][1, 12] = 100     # block group 2: everyone at $100,000 to $124,999
    brackets["median_age"][:, 9] = 50                    # everyone 30 to 34
    cvap = np.zeros((2, len(bp.CVAP_NAMES)))
    cvap[:, bp.CVAP_NAMES.index("total")] = (360, 100)
    cvap[:, bp.CVAP_NAMES.index("hispanic")] = (90, 60)
    cvap[:, bp.CVAP_NAMES.index("white")] = (270, 40)
    return bp.Units({"block_group": ["340130001001", "340130001002"], "tract": ["34013000100"]}, est, moe,
                    {"block_group": bg_keys, "tract": tr_keys}, brackets, cvap, np.full(cvap.shape, 20.0), {})


# ---------- assignment ----------

def test_index_pairs_drops_ids_the_atlas_does_not_hold_and_counts_them():
    b, d, ids, dropped = bp.index_pairs(["x", None, "y", "gone", "x"], known={"x", "y"})
    assert (b.tolist(), d.tolist(), ids, dropped) == ([0, 2, 4], [0, 1, 0], ["x", "y"], 1)


def test_blocks_are_assigned_to_districts_precincts_and_wards_and_checked_against_the_county(nj):
    atlas = connect(readonly=True)
    bl = bp.build_blocks("34", atlas)
    atlas.close()
    assert bl.geoid.tolist() == [b[0] for b in BLOCKS] and bl.counts[:, C["population"]].tolist() == [100, 300, 100, 200, 50, 0]

    def members(level):
        b, d = bl.assign[level]
        out: dict[str, list[int]] = {}
        for i, j in zip(b.tolist(), d.tolist()):
            out.setdefault(bl.ids[level][j], []).append(i)
        return out

    assert members("congressional_district") == {NJ10: [0, 1, 2, 5], NJ8: [3, 4]}            # the equivalency file
    assert members("precinct") == {PA: [0, 1, 5], PB: [2, 3, 4]}                               # the precinct loader's file
    assert members("council_district") == {WARD1: [0, 2, 5], WARD2: [1, 3]}                    # internal point in the shape
    assert members("county_district") == {BOARD: [0, 1, 2, 3, 4, 5]}
    assert members("state_house_district") == {} and bl.check["dropped"] == {"state_house_district": 6}   # not in the atlas
    assert members("place") == {"us:place:3451000": [0, 1, 2, 3]}                              # 2020 lines, for checking only
    assert (bl.check["population"], bl.check["populated_blocks"], bl.check["counties"], bl.check["counties_matching"]) == (750, 5, 1, 1)
    assert bl.check["precinct_by_shape"] == 0
    assert bl.check["assigned_pop_council_district"] == 700 and bl.check["assigned_pop_precinct"] == 750


def test_precincts_fall_back_to_the_atlas_shapes_when_the_saved_assignment_is_stale(nj, monkeypatch):
    from election_atlas.ingest import crosswalk
    monkeypatch.setattr(crosswalk, "_state_assignments", lambda fips, usps: {
        b[0]: {"congressional_district": cd, "precinct": "us:precinct:34-an-old-id"} for b, cd in zip(BLOCKS, CD)})
    atlas = connect(readonly=True)
    bl = bp.build_blocks("34", atlas)
    atlas.close()
    b, d = bl.assign["precinct"]
    assert [bl.ids["precinct"][j] for j in d.tolist()] == PRECINCT and b.tolist() == list(range(6))
    assert bl.check["precinct_by_shape"] == 6 and "precinct" not in bl.check["dropped"]


def test_a_county_whose_blocks_do_not_add_up_to_the_published_count_is_reported(tmp_path, nj, monkeypatch):
    bad = _nj_pl(tmp_path, county_total=751)
    monkeypatch.setattr(bp, "pl_path", lambda fips: bad)
    atlas = connect(readonly=True)
    check = bp.build_blocks("34", atlas).check
    atlas.close()
    assert (check["counties"], check["counties_matching"], check["county_population_published"]) == (1, 0, 751)


def test_the_assignment_is_saved_and_reused_until_its_inputs_change(nj, tmp_path, monkeypatch):
    atlas = connect(readonly=True)
    first, rebuilt = bp.state_blocks("34", atlas)
    assert rebuilt and (bp.WORK / "blocks_34.npz").exists()
    monkeypatch.setattr(bp, "build_blocks", lambda *a: pytest.fail("the saved assignment should have been used"))
    again, rebuilt = bp.state_blocks("34", atlas)
    assert not rebuilt and again.ids == first.ids and again.check == first.check
    assert all(np.array_equal(again.assign[lv][k], first.assign[lv][k]) for lv in bp.ASSIGNED for k in (0, 1))
    assert np.array_equal(again.counts, first.counts)
    monkeypatch.undo()
    bigger = _zip(tmp_path, "nj2020b.pl.zip", {"njgeo2020.pl": "x" * 10})      # a different download: rebuild
    monkeypatch.setattr(bp, "WORK", tmp_path / "work")
    monkeypatch.setattr(bp, "pl_path", lambda fips: bigger)
    called = []
    monkeypatch.setattr(bp, "build_blocks", lambda fips, a: called.append(fips) or first)
    assert bp.state_blocks("34", atlas)[1] and called == ["34"]
    atlas.close()


# ---------- summing ----------

def test_counts_are_summed_block_by_block_into_each_district(nj):
    atlas = connect(readonly=True)
    bl = bp.build_blocks("34", atlas)
    atlas.close()
    ids, counts, blocks = bp.count_rows(bl, "council_district")
    got = {g: (int(c[C["population"]]), int(c[C["voting_age"]]), int(c[C["hispanic"]]), int(c[C["occupied_units"]]), int(n))
           for g, c, n in zip(ids, counts, blocks)}
    assert got == {WARD1: (200, 160, 50, 60, 3), WARD2: (500, 390, 160, 140, 2)}
    ids, counts, _ = bp.count_rows(bl, "precinct")
    assert dict(zip(ids, counts[:, C["population"]].tolist())) == {PA: 400, PB: 350}
    assert counts[:, C["population"]].sum() == bl.counts[:, C["population"]].sum()      # every block is in one precinct


# ---------- the allocation arithmetic ----------

def test_block_shares_add_to_one_in_every_block_group_and_fall_back_when_nobody_is_counted_there():
    unit = np.array([0, 0, 0, 1, 1, 2, 2, 3, -1])
    counts = np.zeros((9, len(bp.COUNT_COLS)), dtype=np.int32)
    counts[:, bp.VAP] = [80, 240, 80, 0, 0, 0, 0, 5, 9]      # block groups 1 and 2 had no adults in 2020
    counts[:, bp.POP] = [100, 300, 100, 30, 10, 0, 0, 5, 9]  # block group 2 had nobody at all
    w = bp.block_weights(unit, counts, bp.WEIGHTS["vap"])
    assert w.tolist() == [0.2, 0.6, 0.2, 0.75, 0.25, 0.5, 0.5, 1.0, 0.0]      # adults; then population; then equally
    for u in range(4):
        assert w[unit == u].sum() == pytest.approx(1.0)
    # Household measures are shared by occupied housing units instead.
    counts[:3, bp.OCC] = [10, 10, 20]
    assert bp.block_weights(unit, counts, bp.WEIGHTS["households"])[:3].tolist() == [0.25, 0.25, 0.5]


def test_allocated_block_figures_add_back_to_their_block_group():
    rng = np.random.default_rng(7)
    unit = rng.integers(0, 40, size=600)
    counts = np.zeros((600, len(bp.COUNT_COLS)), dtype=np.int32)
    counts[:, bp.VAP] = rng.integers(0, 90, size=600) * (rng.random(600) > 0.3)
    values = rng.integers(0, 5000, size=40).astype(float)
    w = bp.block_weights(unit, counts, bp.WEIGHTS["vap"])
    per_block = bp.allocate_to_blocks(unit, w, values)
    back = np.bincount(unit, weights=per_block, minlength=40)
    assert np.allclose(back, values)
    # And summing by district through the pair weights gives the same totals as summing the blocks.
    district = rng.integers(0, 7, size=600)
    pu, pd, share = bp.pair_weights(unit, w, np.arange(600), district)
    est, _ = bp.sum_pairs(pu, pd, share, 7, values.reshape(-1, 1), None)
    assert np.allclose(est[:, 0], np.bincount(district, weights=per_block, minlength=7))
    assert est.sum() == pytest.approx(values.sum())


def test_a_district_estimate_is_the_shares_times_the_block_group_figures_and_the_margin_their_root_sum_of_squares():
    # District 0 takes 25% of block group 0 and all of block group 1; district 1 takes the other 75%.
    pu, pd, share = np.array([0, 1, 0]), np.array([0, 0, 1]), np.array([0.25, 1.0, 0.75])
    est, moe = bp.sum_pairs(pu, pd, share, 2, np.array([[400.0], [100.0]]), np.array([[80.0], [30.0]]))
    assert est[:, 0].tolist() == [200.0, 300.0]
    assert moe[0, 0] == pytest.approx(math.sqrt((0.25 * 80) ** 2 + 30 ** 2)) and moe[1, 0] == pytest.approx(60.0)
    # Block groups whose estimate is zero count once, by the largest of their margins (the Bureau's rule).
    pu, pd, share = np.array([0, 1, 2]), np.array([0, 0, 0]), np.array([1.0, 1.0, 1.0])
    est, moe = bp.sum_pairs(pu, pd, share, 1, np.array([[0.0], [0.0], [50.0]]), np.array([[13.0], [20.0], [40.0]]))
    assert est[0, 0] == 50 and moe[0, 0] == pytest.approx(math.sqrt(20 ** 2 + 40 ** 2))


def test_cells_combine_like_the_published_profile_does():
    est = np.array([[10.0, 0.0, 0.0, 4.0]])
    moe = np.array([[3.0, 5.0, 7.0, 2.0]])
    total, margin = bp.combine_columns(est, moe, np.array([1.0, 1.0, 1.0, -1.0]))
    want = demo_ingest.combine([(10, 3, 1), (0, 5, 1), (0, 7, 1), (4, 2, -1)])
    assert (total[0], round(float(margin[0]))) == want == (6, 8)


def test_units_are_read_for_block_groups_and_tracts_only(tmp_path):
    f = tmp_path / "acsdt5y2024-b25003.dat"
    f.write_text("GEO_ID|B25003_E001|B25003_M001|B25003_E002|B25003_M002|B25003_E003|B25003_M003\n"
                 "0500000US34013|9|9|9|9|9|9\n"
                 "1400000US34013000100|700|50|400|45|300|40\n"
                 "1500000US340130001001|400|60|250|-555555555|150|-222222222\n"
                 "1500000US340130001002|300|40|150|35||\n")
    ids, est, moe = bp.read_units(f, "B25003", [1, 2, 3], "150")
    assert ids == ["340130001001", "340130001002"] and est[0].tolist() == [400, 250, 150]
    assert moe[0, 1] == 0 and math.isnan(moe[0, 2]) and math.isnan(est[1, 2])       # controlled; not available; blank
    assert bp.read_units(f, "B25003", [1], "140")[0] == ["34013000100"]


def test_connecticut_blocks_find_their_block_group_under_the_planning_region():
    geoid = np.array(["090010101001000", "090010101001001", "340130001001000"])
    ids = ["091200101001", "340130001001"]                 # the ACS names the block group by planning region 120
    towns = {"04720": "120"}
    block_town = {"090010101001000": "04720"}
    got = bp.unit_index(geoid, ids, 12, towns, block_town)
    assert got.tolist() == [0, -1, 1]                      # a block whose town is unknown has no block group


# ---------- medians ----------

def test_a_median_is_interpolated_from_the_summed_distribution_never_averaged():
    edges = (0, 10_000, 20_000, 50_000, math.inf)
    # 60 households at $10-20k and 40 at $20-50k: the 50th is five sixths of the way through the first of those.
    assert bp.interpolated_median(np.array([0, 60, 40, 0]), edges) == (pytest.approx(10_000 + 50 / 60 * 10_000), None)
    # Two block groups with medians of $15,000 and $35,000: their average is $25,000, the real median is not.
    poor, rich = np.array([0, 300, 0, 0]), np.array([0, 0, 100, 0])
    assert bp.interpolated_median(poor, edges)[0] == 15_000 and bp.interpolated_median(rich, edges)[0] == 35_000
    assert bp.interpolated_median(poor + rich, edges)[0] == pytest.approx(10_000 + 200 / 300 * 10_000)
    # The middle in the open-ended top bracket: the bracket's lower bound, flagged.
    assert bp.interpolated_median(np.array([0, 10, 10, 30]), edges) == (50_000, "open_ended")
    assert bp.interpolated_median(np.zeros(4), edges) == (None, None)
    assert bp.interpolated_median(np.array([math.nan, 4, 4, 0]), edges)[0] == 20_000


def test_every_median_has_one_more_edge_than_brackets_and_an_open_top():
    for m in bp.MEDIANS:
        assert len(m.edges) == len(m.brackets) + 1 and math.isinf(m.edges[-1]) and list(m.edges) == sorted(m.edges)
    assert {e.key for e in bp.ESTS} | {m.key for m in bp.MEDIANS} == {m.key for m in demo_ingest.MEASURES}


# ---------- the whole loader, and what the tool says ----------

@pytest.fixture
def loaded(built, nj, monkeypatch):  # noqa: F811
    """The block-profile tables added to the fixture profiles file by the real `run`, from the made-up blocks."""
    monkeypatch.setattr(bp, "_download", lambda url, path: path)
    monkeypatch.setattr(bp, "cached_units", lambda acs_dir, cvap_zip: _units())
    stats = bp.run(["NJ"])
    profiles.conn()
    return built[0], stats


def test_run_stores_counts_for_every_level_and_estimates_for_all_but_precincts(loaded):
    out, stats = loaded
    c = sqlite3.connect(out)
    c.row_factory = sqlite3.Row
    counts = {r["geo_id"]: r for r in c.execute("SELECT * FROM block_counts")}
    assert set(counts) == {PA, PB, WARD1, WARD2, BOARD, NJ8}          # NJ-10 was not redrawn: it keeps its published figures
    assert (counts[PA]["population"], counts[PA]["voting_age"], counts[PA]["hispanic"], counts[PA]["blocks"]) == (400, 320, 100, 3)
    assert (counts[NJ8]["population"], counts[NJ8]["level"]) == (250, "congressional_district")
    est = {r["geo_id"]: r for r in c.execute("SELECT * FROM est_profile")}
    assert set(est) == {WARD1, WARD2, BOARD, NJ8}                     # never a precinct
    assert not {r[0] for r in c.execute("SELECT geo_id FROM est_cvap")} & {PA, PB}
    assert not {r[0] for r in c.execute("SELECT geo_id FROM est_quality")} & {PA, PB}
    # Ward 1 has 160 of block group 1's 400 adults (2020) and none of block group 2's 200: 40% of every adult
    # measure of block group 1. By population it has 200 of 500: 40% as well.
    assert est[WARD1]["voting_age"] == 160 and est[WARD1]["citizen_voting_age"] == 144 and est[WARD1]["population"] == 200
    assert est[WARD1]["voting_age_moe"] == round(0.4 * 30) and est[WARD1]["veterans"] == 40
    # Ward 2: 60% of block group 1 and 150/200 of block group 2.
    assert est[WARD2]["voting_age"] == round(0.6 * 400 + 0.75 * 200)
    assert est[WARD2]["voting_age_moe"] == round(math.sqrt((0.6 * 30) ** 2 + (0.75 * 40) ** 2))
    assert est[WARD2]["households"] == round(90 / 150 * 150 + 50 / 75 * 75)      # by occupied housing units
    # The board district covers both block groups whole: it gets their totals back exactly.
    assert (est[BOARD]["voting_age"], est[BOARD]["population"], est[BOARD]["households"]) == (600, 750, 225)
    assert est[BOARD]["foreign_born"] == 40                                        # the tract's figure, all of it
    # Medians: interpolated from the summed distributions, flagged, with no margin.
    assert est[WARD1]["median_household_income"] == 27_500 and est[WARD1]["median_household_income_moe"] is None
    assert est[BOARD]["median_household_income"] not in (27_500, 112_500, 70_000)
    assert est[BOARD]["median_age"] == 32.5
    flags = {(r[0], r[1]): r[2] for r in c.execute("SELECT * FROM est_flags")}
    assert flags[(WARD1, "median_household_income")] == "interpolated"
    cv = {r["geo_id"]: r for r in c.execute("SELECT * FROM est_cvap")}
    assert (cv[BOARD]["cvap_total"], cv[BOARD]["cvap_hispanic"], cv[BOARD]["vap_total"]) == (460, 150, None)
    q = {r["geo_id"]: r for r in c.execute("SELECT * FROM est_quality")}
    assert (q[BOARD]["block_groups"], q[BOARD]["split_share"], q[BOARD]["withheld"]) == (2, 0.0, 0)
    assert q[WARD1]["split_share"] == 1.0 and q[WARD1]["accuracy_class"].startswith("under 1,000 people; half or more")
    # The check against what the Bureau published: NJ-10 and Newark were estimated only to be compared.
    scopes = {r[0] for r in c.execute("SELECT DISTINCT scope FROM est_validation")}
    assert {"congressional_district", "place"} <= scopes and NJ10 not in est and "us:place:3451000" not in est
    assert c.execute("SELECT counties, counties_matching, population FROM block_checks WHERE region = 'NJ'").fetchone()[:] == (1, 1, 750)
    assert {r[0] for r in c.execute("SELECT id FROM sources")} >= {"us-census-pl94171-2020-blocks", "us-census-acs5-2024-block-groups"}
    # The published tables are as they were.
    assert c.execute("SELECT population FROM acs_profile WHERE geo_id = 'us:county:34013'").fetchone()[0] == 863002
    assert c.execute("SELECT COUNT(*) FROM acs_profile WHERE geo_id IN (?, ?, ?)", (NJ8, WARD1, PA)).fetchone()[0] == 0
    assert stats["counts"]["precinct"] == 2 and stats["estimates"]["council_district"] == 2 and stats["withheld_missing"] == []
    c.close()


def _figures(node):
    """Every figure in an answer: a dict holding an `estimate` or a `count`."""
    if isinstance(node, dict):
        if "estimate" in node or "count" in node:
            yield node
        else:
            for v in node.values():
                yield from _figures(v)


def test_a_precinct_gets_counts_only_and_is_pointed_at_the_areas_that_contain_it(loaded):
    r = profiles.demographic_profile(PB)
    assert r["profile"] is None and "estimate_method" not in r and "citizen_voting_age_by_race" not in r
    assert "single voting precinct" in r["reason"] and "too uncertain" in r["reason"]
    c20 = r["census_2020"]
    assert c20["label"] == "2020 Census count on current lines" and c20["as_of"] == "2020-04-01" and c20["blocks"] == 3
    assert c20["totals"]["population"] == {"count": 350, "basis": "counted_2020"}
    assert c20["totals"]["voting_age"] == {"count": 280, "pct": 80.0, "of": "population", "basis": "counted_2020"}
    assert c20["race_ethnicity"]["hispanic"] == {"count": 110, "pct": 31.4, "of": "population", "basis": "counted_2020"}
    assert c20["voting_age_race_ethnicity"]["hispanic"]["of"] == "voting_age" and "not current population" in c20["note"]
    figs = list(_figures(r))
    assert figs and all(f["basis"] == "counted_2020" and "estimate" not in f and "moe" not in f for f in figs)
    assert list(r["labels"]) == ["counted_2020"] and "not an estimate" in r["labels"]["counted_2020"]
    assert [(i["id"], i.get("share_of_precinct")) for i in r["instead"]] == [
        ("us:county:34013", None), ("us:state_house_district:34029", 1.0), ("us:state_senate_district:34029", 1.0),
        (NJ10, 0.75), (NJ8, 0.25)]
    assert r["try"] == "us:county:34013" and [s["id"] for s in r["sources"]] == ["us-census-pl94171-2020-blocks"]
    assert r["sources"][0]["vintage"] == "2020-04-01"


def test_a_council_district_gets_counts_and_estimates_each_labelled(loaded):
    r = profiles.demographic_profile(WARD2)
    assert r["period"] == "2020-2024" and list(r["labels"]) == ["counted_2020", "estimated"]
    assert r["census_2020"]["totals"]["population"] == {"count": 500, "basis": "counted_2020"}
    p = r["profile"]
    assert p["totals"]["voting_age"] == {"estimate": 390, "moe": 35, "pct": 78.0, "pct_moe": 4.0, "of": "population",
                                         "basis": "estimated"}
    income = p["income"]["median_household_income"]
    assert income["basis"] == "estimated" and "moe" not in income and "not an average of medians" in income["note"]
    assert r["citizen_voting_age_by_race"]["hispanic"]["basis"] == "estimated"
    for f in _figures(r["profile"]):
        assert f["basis"] == "estimated" and "count" not in f
    for f in _figures(r["census_2020"]):
        assert f["basis"] == "counted_2020" and "estimate" not in f
    m = r["estimate_method"]
    assert m["label"] == "estimated from block groups" and m["period"] == "2020-2024"
    assert "voting-age population" in m["method"] and "sampling error only" in m["margins"] and "interpolated" in m["medians"]
    assert (m["block_groups"], m["share_of_adults_in_split_block_groups"]) == (2, 1.0)
    assert [s["id"] for s in r["sources"]] == ["us-census-pl94171-2020-blocks", "us-census-acs5-2024-block-groups"]
    assert "Not published by the Census Bureau" in r["labels"]["estimated"]
    assert "derived_margins" not in r and "withheld" not in r


def test_a_redrawn_district_gets_an_estimated_profile_instead_of_nothing(loaded):
    r = profiles.demographic_profile(NJ8)
    assert "withheld" not in r and "119th Congress" in r["redrawn"]["reason"] and "estimated from block groups" in r["redrawn"]["reason"]
    assert r["redrawn"]["share_of_2020_residents_changed"] == 0.228
    assert r["census_2020"]["totals"]["population"]["count"] == 250
    assert r["profile"]["totals"]["population"]["estimate"] == 250 and r["profile"]["totals"]["population"]["basis"] == "estimated"
    assert r["estimate_method"]["share_of_adults_in_split_block_groups"] == 0.0     # it has block group 2 whole
    assert all(f["basis"] in ("estimated", "counted_2020") for f in _figures(r))


def test_published_figures_are_untouched_and_labelled_published(loaded):
    r = profiles.demographic_profile("us:county:34013")
    assert r["profile"]["totals"]["population"] == {"estimate": 863002, "moe": 0, "basis": "published"}
    assert list(r["labels"]) == ["published"] and "census_2020" not in r and "estimate_method" not in r
    assert r["citizen_voting_age_by_race"]["total"] == {"estimate": 544911, "moe": 4026, "basis": "published"}
    assert all(f["basis"] == "published" for f in _figures(r))
    assert "voting_age" in r["derived_margins"] and [s["id"] for s in r["sources"]] == ["us-census-acs5-2024", "us-census-cvap-2024"]
    r = profiles.demographic_profile(NJ10)                  # not redrawn: the Bureau's figures, no block figures
    assert r["profile"]["totals"]["population"]["estimate"] == 777942 and "census_2020" not in r


def test_a_district_as_small_and_split_as_a_precinct_gets_the_precinct_treatment(built, nj, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bp, "_download", lambda url, path: path)
    monkeypatch.setattr(bp, "cached_units", lambda acs_dir, cvap_zip: _units())
    monkeypatch.setattr(bp, "MIN_COMPARISONS", 1)
    monkeypatch.setattr(bp, "MAX_P95_POINTS", 0.0)
    # Newark on its 2020 lines is two of the made-up blocks here: part of each block group, like the wards. The
    # Bureau publishes Newark, so its class is checked, and (with the bar set to zero) fails.
    monkeypatch.setattr(bp, "_baf", lambda fips, usps, suffix: (
        [{"BLOCKID": BLOCKS[i][0], "PLACEFP": "51000"} for i in (1, 3)] if suffix == "_INCPLACE_CDP.txt" else []))
    stats = bp.run(["NJ"])
    c = sqlite3.connect(built[0])
    failed = {r[0] for r in c.execute("SELECT scope FROM est_validation WHERE measure = '*shares' AND p95_abs > 0")}
    assert "under 1,000 people; half or more of adults in split block groups" in failed
    q = {r[0]: (r[1], r[2]) for r in c.execute("SELECT geo_id, accuracy_class, withheld FROM est_quality")}
    assert q[WARD1] == q[WARD2] == ("under 1,000 people; half or more of adults in split block groups", 1)
    assert q[NJ8][1] == 0                                    # the rule is for council and county board districts
    assert all(withheld == (cls in failed) for g, (cls, withheld) in q.items() if g != NJ8)
    kept = {r[0] for r in c.execute("SELECT geo_id FROM est_profile")}
    assert kept == {g for g, (cls, withheld) in q.items() if not withheld} and NJ8 in kept
    assert c.execute("SELECT COUNT(*) FROM est_cvap WHERE geo_id IN (?, ?)", (WARD1, WARD2)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM est_flags WHERE geo_id IN (?, ?)", (WARD1, WARD2)).fetchone()[0] == 0
    c.close()
    assert stats["too_small"]["council_district"] == 2 and stats["estimates"]["council_district"] == 0
    r = profiles.demographic_profile(WARD1)
    assert r["profile"] is None and r["census_2020"]["totals"]["population"]["count"] == 200
    assert "as small as a voting precinct" in r["reason"] and r["try"] == "us:place:3451000" and "estimate_method" not in r
    assert list(r["labels"]) == ["counted_2020"]


def test_no_estimate_where_the_survey_release_does_not_cover_the_district(built, nj, monkeypatch):  # noqa: F811
    units = _units()
    one = bp.Units({"block_group": units.ids["block_group"][:1], "tract": units.ids["tract"]},
                   {"block_group": units.est["block_group"][:1], "tract": units.est["tract"]},
                   {"block_group": units.moe["block_group"][:1], "tract": units.moe["tract"]}, units.keys,
                   {k: v[:1] for k, v in units.brackets.items()}, units.cvap[:1], units.cvap_moe[:1], {})
    monkeypatch.setattr(bp, "_download", lambda url, path: path)
    monkeypatch.setattr(bp, "cached_units", lambda acs_dir, cvap_zip: one)       # the release has no second block group
    stats = bp.run(["NJ"])
    c = sqlite3.connect(built[0])
    q = {r[0]: (r[1], r[2]) for r in c.execute("SELECT geo_id, uncovered_share, withheld FROM est_quality")}
    assert q == {WARD1: (0.0, 0), WARD2: (0.4, 2), BOARD: (0.3333, 2)}       # ward 2: 200 of its 500 residents uncovered
    assert {r[0] for r in c.execute("SELECT geo_id FROM est_profile")} == {WARD1}
    assert c.execute("SELECT json_extract(detail, '$.population_without_block_group') FROM block_checks").fetchone()[0] == 250
    c.close()
    r = profiles.demographic_profile(WARD2)
    assert r["profile"] is None and "40% of its 2020 residents" in r["reason"] and r["census_2020"]["totals"]["population"]["count"] == 500
    # NJ-8 lies wholly in the missing block group: nothing to estimate from, so it answers as a withheld district.
    assert stats["withheld_missing"] == [NJ8]
    r = profiles.demographic_profile(NJ8)
    assert r["profile"] is None and "Redrawn since the survey was tabulated" in r["withheld"]["reason"]
    assert r["census_2020"]["totals"]["population"] == {"count": 250, "basis": "counted_2020"} and list(r["labels"]) == ["counted_2020"]


def test_without_the_block_tables_the_tool_answers_as_it_did(built):  # noqa: F811
    assert not profiles.has_block_profiles()
    r = profiles.demographic_profile(PA)
    assert r == {"id": PA, "level": "precinct", "name": "Newark ward A", "profile": None,
                 "reason": "The Census Bureau publishes no survey figures for voting precincts.", "try": "us:county:34013"}
    assert "withheld" in profiles.demographic_profile(NJ8) and "redrawn" not in profiles.demographic_profile(NJ8)
    county = profiles.demographic_profile("us:county:34013")
    assert "labels" not in county and county["profile"]["totals"]["population"] == {"estimate": 863002, "moe": 0}


def test_the_loader_needs_the_profiles_file_and_never_opens_the_atlas_for_writing(monkeypatch, tmp_path):
    from election_atlas.ingest import __main__ as cli
    called = {}
    monkeypatch.setattr(bp, "run", lambda only=None: called.setdefault("only", only))
    monkeypatch.setattr(cli, "connect", lambda *a, **k: pytest.fail("the block-profiles loader must not open the atlas read-write"))
    monkeypatch.setattr(sys, "argv", ["ingest", "block-profiles", "--states", "nj,tx"])
    cli.main()
    assert called == {"only": ["NJ", "TX"]}
    monkeypatch.undo()
    monkeypatch.setenv("ATLAS_PROFILES_DB", str(tmp_path / "nothing.db"))
    with pytest.raises(SystemExit, match="demographics"):
        bp.run(["NJ"])


def test_accuracy_classes_cover_every_size_and_split():
    assert profiles.accuracy_class(800, 0.9) == "under 1,000 people; half or more of adults in split block groups"
    assert profiles.accuracy_class(760_000, 0.02) == "200,000 people or more; under 15% of adults in split block groups"
    assert profiles.accuracy_class(None, None) == "under 1,000 people; under 15% of adults in split block groups"
    assert profiles.accuracy_class(2_500, 0.15) == "2,500 to 5,000 people; 15% to 50% of adults in split block groups"
