"""Who holds each seat on either side of the January 2027 change-over (rosters.py, ingest/rosters.py).

Small saved fixtures only: synthetic Wikipedia API responses in tests/fixtures/ and a scratch atlas built here.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from election_atlas import rosters
from election_atlas.db import connect, now
from election_atlas.ingest import rosters as ingest

FIX = Path(__file__).parent / "fixtures"
BEFORE, ON, AFTER = date(2027, 1, 2), date(2027, 1, 3), date(2027, 1, 4)


# ---------- the date logic ----------

def test_phase_switches_on_the_swearing_in_date():
    assert rosters.phase(date(2026, 12, 10), "2027-01-03") == "before"
    assert rosters.phase(BEFORE, "2027-01-03") == "before"
    assert rosters.phase(ON, "2027-01-03") == "after"
    assert rosters.phase(AFTER, "2027-01-03") == "after"
    assert rosters.phase(date(2030, 1, 1), None) == "before"   # a date not on file never flips by itself


def test_today_is_the_date_in_washington():
    assert isinstance(rosters.today_et(), date)
    assert rosters.long_date("2027-01-03") == "January 3, 2027"


# ---------- parsing the result tables ----------

def test_house_rows_find_winners_runoffs_and_rowspans():
    text, revid, ts = ingest.wiki_page((FIX / "rosters_house.json").read_bytes())
    assert (revid, ts) == (1001, "2026-12-10T14:25:18Z")
    rows = {(r["state"], r["district"]): r for r in ingest.house_rows(text)}
    assert rows[("NJ", "8")]["winner"] == {"name": "New Eight", "wikipedia": "New Eight (politician)", "party": "Republican"}
    assert rows[("NJ", "8")]["result"] == "Incumbent lost re-election. Republican gain."
    assert rows[("NJ", "10")]["winner"]["name"] == "Test Rep Ten"          # a rowspan=2 row
    assert rows[("NJ", "11")]["winner"] is None and rows[("NJ", "11")]["runoff"]
    assert rows[("NJ", "11")]["result"].startswith("Incumbent retired")


def test_senate_rows_regular_and_special():
    text, _, _ = ingest.wiki_page((FIX / "rosters_senate.json").read_bytes())
    rows = ingest.senate_rows(text)
    assert [(r["state"], r["kind"], r["incumbent"], r["winner"]["name"]) for r in rows] == [
        ("NJ", "special", "Senator Two", "Special Winner"), ("NJ", "regular", "Senator One", "Senator One")]


def _legislators():
    def p(bio, first, last, wiki, kind, end, district=None):
        t = {"type": kind, "state": "NJ", "start": "2025-01-03", "end": end}
        if district is not None:
            t["district"] = district
        return {"id": {"bioguide": bio, "wikipedia": wiki}, "name": {"first": first, "last": last}, "terms": [t]}
    return [p("T000010", "Test Rep", "Ten", "Test Rep Ten", "rep", "2027-01-03", 10),
            p("S000001", "Senator", "One", "Senator One", "sen", "2027-01-03"),
            p("S000002", "Senator", "Two", "Senator Two", "sen", "2026-11-03")]


def test_members_elect_rows_key_to_atlas_districts():
    house = ingest.wiki_page((FIX / "rosters_house.json").read_bytes())
    senate = ingest.wiki_page((FIX / "rosters_senate.json").read_bytes())
    known = {"us:state:34", "us:congressional_district:3408", "us:congressional_district:3410",
             "us:congressional_district:3411"}
    rows, problems = ingest.members_elect_rows(house, senate, _legislators(), known)
    assert problems == []
    by = {r[0]: r for r in rows}
    assert set(by) == {"elect:3408:house", "elect:3410:house", "elect:3411:house", "elect:nj:senate:special",
                       "elect:nj:senate:regular"}   # Guam is not in the atlas
    assert by["elect:3408:house"][3:9] == ("New Eight", "Republican", "elected", "2027-01-03", "2029-01-03", None)
    assert by["elect:3410:house"][8] == "T000010"            # the winner is a sitting member
    assert by["elect:3411:house"][5] == "undecided" and "Runoff" in by["elect:3411:house"][11]
    special = by["elect:nj:senate:special"]
    assert special[6] is None and special[9] == "S000002"     # takes office: not on file; replaces Senator Two
    assert by["elect:nj:senate:regular"][8:10] == ("S000001", "S000001")


# ---------- a scratch atlas ----------

CONG, OS, LOC = "unitedstates-congress-legislators", "openstates-people", "us-council-nj-newark"


@pytest.fixture()
def atlas(tmp_path) -> sqlite3.Connection:
    conn = connect(tmp_path / "atlas.db")
    ts = now()
    for sid in (CONG, OS, LOC, "src"):
        conn.execute("INSERT INTO sources (id, name, publisher, url, license, vintage, refresh_interval_days, fetched_at) "
                     "VALUES (?,?,?,?,?,?,?,?)", (sid, sid, "p", "u", "l", "v", 7, "2026-11-07T00:00:00+00:00"))
    geos = [("us:state:34", "state", "34", None), ("us:place:3451000", "place", "3451000", "us:state:34"),
            ("us:council_district:3451000-1", "council_district", "3451000-1", "us:place:3451000"),
            ("us:state_senate_district:34029", "state_senate_district", "029", "us:state:34"),
            ("us:state_senate_district:34030", "state_senate_district", "030", "us:state:34"),
            ("us:state_house_district:34029", "state_house_district", "029", "us:state:34")]
    geos += [(f"us:congressional_district:34{n:02d}", "congressional_district", f"34{n:02d}", "us:state:34") for n in range(7, 13)]
    conn.executemany("INSERT INTO geographies (id, country, level, code, name, parent_id, region, source_id, updated_at) "
                     "VALUES (?, 'US', ?, ?, ?, ?, 'NJ', 'src', ?)", [(g, lvl, c, f"{lvl} {c}" if lvl != "place" else "Newark", p, ts)
                                                                       for g, lvl, c, p in geos])
    off = [  # id, geo, office, name, party, term_end, note, source
        ("us:official:bioguide:R000007", "us:congressional_district:3407", "U.S. Representative", "Rep Seven", "Republican", "2027-01-03", None, CONG),
        ("us:official:bioguide:O000008", "us:congressional_district:3408", "U.S. Representative", "Old Eight", "Democrat", "2027-01-03", None, CONG),
        ("us:official:bioguide:R000009", "us:congressional_district:3409", "U.S. Representative", "Rep Nine", "Democrat", "2027-01-03",
         "Elected in 2024 under NJ's previous congressional map; this district's lines changed for the 120th Congress (seated January 3, 2027).", CONG),
        ("us:official:bioguide:T000010", "us:congressional_district:3410", "U.S. Representative", "Test Rep Ten", "Democrat", "2027-01-03", None, CONG),
        ("us:official:bioguide:R000011", "us:congressional_district:3411", "U.S. Representative", "Retiring Eleven", "Republican", "2027-01-03", None, CONG),
        ("us:official:bioguide:R000012", "us:congressional_district:3412", "U.S. Representative", "Rep Twelve", "Democrat", "2027-01-03", None, CONG),
        ("us:official:bioguide:S000001", "us:state:34", "U.S. Senator", "Senator One", "Democrat", "2027-01-03", None, CONG),
        ("us:official:bioguide:S000002", "us:state:34", "U.S. Senator", "Senator Two", "Republican", "2026-12-15", None, CONG),
        ("us:official:os:a", "us:state_senate_district:34029", "State Senator", "Senator A", None, None, None, OS),
        ("us:official:os:b", "us:state_senate_district:34030", "State Senator", "Senator B", None, None, None, OS),
        ("us:official:os:c", "us:state_house_district:34029", "State Representative", "Member C", None, None, None, OS),
        ("us:official:local:1", "us:council_district:3451000-1", "Council Member", "Council One", None, None,
         "From Newark's own official roster, read 2026-11-20. Seats change after each election: confirm on the linked website.", LOC),
    ]
    conn.executemany("INSERT INTO officials (id, geo_id, office, name, party, term_start, term_end, note, source_id, updated_at, phone) "
                     "VALUES (?,?,?,?,?,'2025-01-03',?,?,?,?,?)",
                     [(*o[:5], o[5], o[6], o[7], ts, "202-555-0100" if o[2].startswith("U.S.") else None) for o in off])
    ingest._ensure(conn)
    cd = "congressional_district"
    conn.executemany("INSERT INTO roster_districts VALUES (?,?,?,?,?,?,?,?,?)", [
        # 3407, 3410, 3411: unchanged. 3408: unchanged lines, new winner. 3409: redrawn, 95% from old 3407.
        # 3412: redrawn, 60% from old 3412.
        ("us:congressional_district:3407", cd, "NJ", 100, 0, "us:congressional_district:3407", 1.0, "[]", "src"),
        ("us:congressional_district:3408", cd, "NJ", 100, 0, "us:congressional_district:3408", 1.0, "[]", "src"),
        ("us:congressional_district:3409", cd, "NJ", 100, 1, "us:congressional_district:3407", 0.95, "[]", "src"),
        ("us:congressional_district:3410", cd, "NJ", 100, 0, "us:congressional_district:3410", 1.0, "[]", "src"),
        ("us:congressional_district:3411", cd, "NJ", 100, 0, "us:congressional_district:3411", 1.0, "[]", "src"),
        ("us:congressional_district:3412", cd, "NJ", 100, 1, "us:congressional_district:3412", 0.6, "[]", "src"),
        ("us:state_senate_district:34029", "state_senate_district", "NJ", 100, 0, "us:state_senate_district:34029", 1.0, "[]", "src"),
        ("us:state_senate_district:34030", "state_senate_district", "NJ", 100, 1, "us:state_senate_district:34029", 0.7, "[]", "src"),
    ])
    house = ingest.wiki_page((FIX / "rosters_house.json").read_bytes())
    senate = ingest.wiki_page((FIX / "rosters_senate.json").read_bytes())
    known = {g for g, *_ in geos}
    rows, _ = ingest.members_elect_rows(house, senate, _legislators(), known)
    rows.append(("elect:3409:house", "us:congressional_district:3409", "U.S. Representative", "Nine Elect", "Democrat",
                 "elected", "2027-01-03", "2029-01-03", None, None, "regular", "New seat.", "{}", "wikipedia-2026-house-elections", "2026-12-10"))
    rows.append(("elect:3412:house", "us:congressional_district:3412", "U.S. Representative", "Rep Twelve", "Democrat",
                 "elected", "2027-01-03", "2029-01-03", "R000012", None, "regular", "Incumbent re-elected.", "{}", "wikipedia-2026-house-elections", "2026-12-10"))
    conn.executemany("INSERT INTO members_elect VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.executemany("INSERT INTO roster_terms VALUES (?,?,?,?,?,?,?,?)", [
        ("NJ", "upper", "yes", "2027-01-12", "rule", "NJ Const.", "u", None), ("NJ", "lower", "no", None, None, None, None, None)])
    conn.execute("INSERT INTO roster_local VALUES ('us:place:3451000', 'NJ', 'Newark', 300000, 'city_council', 'listed', "
                 "'2026-11-03', NULL, 1, '2026-11-20', 's', 'u')")
    conn.commit()
    return conn


def _view(conn, geos, today, point=True):
    rows = [dict(r) for r in conn.execute(f"SELECT id, geo_id, office, name, party, phone, term_start, term_end, note, "
                                          f"source_id FROM officials WHERE geo_id IN ({','.join('?' * len(geos))})", geos)]
    rows = [{k: v for k, v in r.items() if v is not None} for r in rows]
    return rosters.adjust(rows, geos, conn, today, point)


def _names(out, geo):
    return [(o["office"], o["name"], o.get("status")) for o in out if o["geo_id"] == geo]


def test_redrawn_district_before_and_after(atlas):
    g = "us:congressional_district:3409"
    before = _view(atlas, [g], BEFORE)
    # The old district holding 95% of its residents is tied to it; the same-numbered old member is not shown.
    assert _names(before, g) == [("U.S. Representative-elect", "Nine Elect", "member-elect"),
                                 ("U.S. Representative", "Rep Seven", "previous map")]
    elect, old = before
    assert elect["note"].startswith("Member-elect, takes office January 3, 2027") and elect["takes_office"] == "2027-01-03"
    assert "previous map" in old["note"] and "95%" in old["note"] and old["phone"] == "202-555-0100"
    assert _names(_view(atlas, [g], ON), g) == [("U.S. Representative", "Nine Elect", None)]


def test_redrawn_district_member_shown_only_when_it_can_be_tied(atlas):
    g = "us:congressional_district:3412"   # 60% from the old 3412, whose member was re-elected
    point = _view(atlas, [g], BEFORE)
    assert _names(point, g) == [("U.S. Representative-elect", "Rep Twelve", "member-elect")]
    assert "previous map" not in point[0]["note"]   # an address: 60% is not enough to say they represent it now
    assert point[0]["phone"] == "202-555-0100"      # contacts carried from the sitting member's row
    area = _view(atlas, [g], BEFORE, point=False)
    assert _names(area, g) == [("U.S. Representative-elect", "Rep Twelve", "member-elect")]   # one row, not two
    assert "under the previous map" in area[0]["note"] and "60%" in area[0]["note"]
    assert _names(_view(atlas, [g], ON), g) == [("U.S. Representative", "Rep Twelve", None)]


def test_unchanged_district_new_winner(atlas):
    g = "us:congressional_district:3408"
    before = _view(atlas, [g], BEFORE)
    assert _names(before, g) == [("U.S. Representative", "Old Eight", None),
                                 ("U.S. Representative-elect", "New Eight", "member-elect")]
    assert before[0]["note"] == "Serving until January 3, 2027."
    after = _view(atlas, [g], ON)
    assert _names(after, g) == [("U.S. Representative", "New Eight", None)]
    assert after[0]["term_end"] == "2029-01-03" and "Wikipedia" in after[0]["note"]


def test_unchanged_district_reelected_is_one_row(atlas):
    g = "us:congressional_district:3410"
    assert _names(_view(atlas, [g], BEFORE), g) == [("U.S. Representative", "Test Rep Ten", None)]
    after = _view(atlas, [g], AFTER)
    assert _names(after, g) == [("U.S. Representative", "Test Rep Ten", None)]
    assert (after[0]["term_start"], after[0]["term_end"]) == ("2027-01-03", "2029-01-03")


def test_unchanged_district_drops_the_blanket_redraw_note(atlas):
    atlas.execute("UPDATE roster_districts SET changed = 0, prev_share = 1.0 WHERE geo_id = 'us:congressional_district:3409'")
    out = _view(atlas, ["us:congressional_district:3409"], BEFORE)
    sitting = next(o for o in out if o["name"] == "Rep Nine")
    assert "previous" not in sitting.get("note", "")


def test_undecided_race(atlas):
    g = "us:congressional_district:3411"
    before = _view(atlas, [g], BEFORE)
    assert _names(before, g) == [("U.S. Representative", "Retiring Eleven", None),
                                 ("U.S. Representative-elect", "Undecided", "undecided")]
    assert "runoff pending" in before[1]["note"]
    after = _view(atlas, [g], ON)
    assert _names(after, g) == [("U.S. Representative", "Undecided", "undecided")]
    assert after[0]["note"].endswith("no result on file yet.")


def test_senators_seat_by_seat(atlas):
    g = "us:state:34"
    before = _names(_view(atlas, [g], BEFORE), g)
    assert ("U.S. Senator-elect", "Special Winner", "member-elect") in before
    assert ("U.S. Senator", "Senator Two", None) in before and ("U.S. Senator", "Senator One", None) in before
    after = _names(_view(atlas, [g], ON), g)
    # Senator One re-elected; Senator Two's interim term on file has ended; the special winner's date is not on file.
    assert ("U.S. Senator", "Senator One", None) in after and all(n != "Senator Two" for _, n, _ in after)
    assert ("U.S. Senator-elect", "Special Winner", "member-elect") in after


def test_state_legislators_dated_note(atlas):
    g = "us:state_senate_district:34029"
    before = _view(atlas, [g], date(2027, 1, 11))
    assert before[0]["note"] == "Elected before the November 2026 election; the new term begins January 12, 2027."
    after = _view(atlas, [g], date(2027, 1, 12))
    assert "the new term began January 12, 2027" in after[0]["note"] and "read 2026-11-07" in after[0]["note"]
    house = _view(atlas, ["us:state_house_district:34029"], BEFORE)   # no election in this chamber
    assert "note" not in house[0]


def test_state_legislators_redrawn_district(atlas):
    g = "us:state_senate_district:34030"   # changed, 70% from old 029
    assert [o["name"] for o in _view(atlas, [g], BEFORE)] == []             # an address: cannot be tied
    area = _view(atlas, [g], BEFORE, point=False)
    assert [(o["name"], o["geo_id"], o["status"]) for o in area] == [("Senator A", g, "previous map")]
    assert "70%" in area[0]["note"] and "January 12, 2027" in area[0]["note"]
    assert _view(atlas, [g], date(2027, 1, 12), point=False) == []


def test_local_members_flagged(atlas):
    out = _view(atlas, ["us:council_district:3451000-1"], BEFORE)
    assert out[0]["may_have_changed"] is True
    assert out[0]["note"].endswith("Reviewed 2026-11-20; Newark elected members of this body on November 3, 2026, "
                                   "so some seats may have changed.")


def test_atlas_without_roster_tables_is_unchanged(tmp_path):
    conn = connect(tmp_path / "bare.db")
    rows = [{"id": "us:official:bioguide:X", "geo_id": "us:congressional_district:3410", "office": "U.S. Representative",
             "name": "X", "source_id": CONG}]
    assert rosters.adjust([dict(r) for r in rows], ["us:congressional_district:3410"], conn, BEFORE) == rows


def test_officials_for_uses_the_roster(atlas, monkeypatch):
    from election_atlas import server
    monkeypatch.setattr(server, "db", lambda: atlas)
    out = server.officials_for(["us:congressional_district:3408", "us:state:34"], today=BEFORE)
    assert [o["name"] for o in out][:2] == ["Old Eight", "New Eight"]   # sitting member first, then the -elect
    assert [o["name"] for o in server.officials_for(["us:congressional_district:3408"], today=ON)] == ["New Eight"]


def test_patch_round_trip(atlas, tmp_path):
    for sid in ingest.SOURCES:
        ingest._source(atlas, sid, 1)
    atlas.commit()
    patch = tmp_path / "atlas.rosters.db"
    counts = ingest.export(atlas, patch)
    assert counts["members_elect"] == 7 and counts["roster_districts"] == 8
    target = tmp_path / "hosted" / "atlas.db"
    target.parent.mkdir()
    connect(target).close()
    (target.parent / ingest.NAME).write_bytes(patch.read_bytes())
    assert ingest.apply_pending(target)["members_elect"] == 7
    assert not (target.parent / ingest.NAME).exists() and (target.parent / "atlas.rosters.applied.db").exists()
    c = sqlite3.connect(target)
    assert c.execute("SELECT COUNT(*) FROM roster_terms").fetchone()[0] == 2
    assert c.execute("SELECT COUNT(*) FROM sources WHERE id = 'wikipedia-2026-house-elections'").fetchone()[0] == 1
    assert ingest.apply_pending(target) is None   # nothing pending: nothing done


def test_bad_patch_is_set_aside(tmp_path):
    target = tmp_path / "atlas.db"
    connect(target).close()
    sqlite3.connect(tmp_path / ingest.NAME).execute("CREATE TABLE x (a)").connection.commit()
    assert ingest.apply_pending(target) is None
    assert (tmp_path / "atlas.rosters.failed.db").exists()


def test_address_card_caveats():
    assert rosters.caveat({"status": "member-elect", "takes_office": "2027-01-03"}) == "member-elect, takes office January 3, 2027"
    assert rosters.caveat({"status": "previous map", "note": "x"}) == "elected under the previous map"
    assert rosters.caveat({"note": "Serving until January 3, 2027."}) == "serving until January 3, 2027"
    assert rosters.caveat({"note": "From Wikidata (community-maintained); confirm on the city's website."}) == "confirm on the city's website"
    assert rosters.caveat({"note": "Elected November 3, 2026 (result from Wikipedia as of 2026-12-10)."}) is None


def test_officials_reloaded_after_the_new_congress_are_kept_as_loaded(atlas):
    # After January 3 the congress-legislators reload brings the new members with their own ids and contacts.
    atlas.execute("INSERT INTO officials (id, geo_id, office, name, party, term_start, term_end, source_id, updated_at, phone) "
                  "VALUES ('us:official:bioguide:N000099', 'us:congressional_district:3409', 'U.S. Representative', "
                  "'Nine Elect', 'Democrat', '2027-01-03', '2029-01-03', ?, ?, '202-555-0199')", (CONG, now()))
    atlas.execute("DELETE FROM officials WHERE id = 'us:official:bioguide:R000009'")
    out = _view(atlas, ["us:congressional_district:3409"], AFTER)
    assert [(o["id"], o.get("phone")) for o in out] == [("us:official:bioguide:N000099", "202-555-0199")]


def test_state_legislators_note_ends_once_open_states_is_confirmed(atlas):
    atlas.execute("UPDATE roster_terms SET openstates_confirmed = '2027-02-05' WHERE region = 'NJ' AND chamber = 'upper'")
    assert "note" in _view(atlas, ["us:state_senate_district:34029"], date(2027, 2, 6))[0]   # loaded before that date
    atlas.execute("UPDATE sources SET fetched_at = '2027-02-06T00:00:00+00:00' WHERE id = ?", (OS,))
    out = _view(atlas, ["us:state_senate_district:34029", "us:state_senate_district:34030"], date(2027, 2, 6))
    assert [(o["name"], o.get("note")) for o in out] == [("Senator A", None), ("Senator B", None)]


def test_local_members_re_read_after_the_change_over_are_not_flagged(atlas):
    atlas.execute("UPDATE officials SET note = replace(note, '2026-11-20', '2027-01-05') WHERE id = 'us:official:local:1'")
    out = _view(atlas, ["us:council_district:3451000-1"], date(2027, 1, 6))
    assert "may_have_changed" not in out[0] and "may have changed" not in out[0]["note"]
