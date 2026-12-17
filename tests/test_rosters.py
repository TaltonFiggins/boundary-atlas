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


# ---------- statewide officers and state legislators elected 2026-11-03 (roster_officials) ----------

def _roster(conn, *rows):
    cols = ("id", "geo_id", "office", "name", "party", "status", "term_start", "term_end", "incumbent", "note", "source_id",
            "as_of")
    for r in rows:
        r = {"party": None, "term_end": None, "incumbent": 0, "note": None, "source_id": "roster-statewide-officers-2026",
             "as_of": "2026-12-17", **r}
        conn.execute(f"INSERT INTO roster_officials ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                     [r.get(c) for c in cols])


def test_governor_serving_until_successor_then_switches(atlas):
    _roster(atlas,
            dict(id="gov-old", geo_id="us:state:34", office="Governor", name="Old Governor", status="serving",
                 term_start="2018-01-16", term_end="2027-01-19"),
            dict(id="gov-new", geo_id="us:state:34", office="Governor", name="New Governor", status="elected",
                 term_start="2027-01-19", term_end="2031-01-20"),
            dict(id="ag", geo_id="us:state:34", office="Attorney General", name="Same AG", status="serving",
                 term_start="2023-01-01", term_end="2031-01-01", note="Re-elected November 3, 2026."))
    before = _view(atlas, ["us:state:34"], date(2027, 1, 18))
    gov = {o["name"]: o for o in before if o["office"].startswith("Governor")}
    assert gov["Old Governor"]["note"] == "Serving until January 19, 2027."
    assert gov["New Governor"]["office"] == "Governor-elect" and gov["New Governor"]["status"] == "member-elect"
    assert rosters.caveat(gov["New Governor"]) == "governor-elect, takes office January 19, 2027"
    after = _view(atlas, ["us:state:34"], date(2027, 1, 19))
    assert [(o["office"], o["name"]) for o in after if not o["office"].startswith("U.S.")] == [
        ("Governor", "New Governor"), ("Attorney General", "Same AG")]
    assert "status" not in next(o for o in after if o["name"] == "New Governor")


def test_statewide_officers_sorted_after_senators(atlas, monkeypatch):
    from election_atlas import server
    monkeypatch.setattr(server, "db", lambda: atlas)
    _roster(atlas, dict(id="sos", geo_id="us:state:34", office="Secretary of State", name="Sec", status="serving"),
            dict(id="gov", geo_id="us:state:34", office="Governor", name="Zed Governor", status="serving"))
    out = server.officials_for(["us:state:34"], today=BEFORE)
    assert [o["office"] for o in out][-2:] == ["Governor", "Secretary of State"]
    assert out[0]["office"].startswith("U.S. Senator")


def test_legislator_winners_before_and_after_the_new_term(atlas):
    src = "roster-state-legislators-elect-2026"
    _roster(atlas,
            dict(id="e1", geo_id="us:state_senate_district:34029", office="State Senator", name="Senator A",
                 status="elected", term_start="2027-01-12", incumbent=1, source_id=src),
            dict(id="e2", geo_id="us:state_house_district:34029", office="State Representative", name="New C",
                 status="elected", term_start="2027-01-12", source_id=src))
    g, h = "us:state_senate_district:34029", "us:state_house_district:34029"
    before = _view(atlas, [g, h], date(2027, 1, 11))
    a = next(o for o in before if o["name"] == "Senator A")
    assert a["note"] == "Re-elected November 3, 2026; the new term begins January 12, 2027."
    c = next(o for o in before if o["name"] == "Member C")
    assert c["note"] == "Serving until January 12, 2027."
    new = next(o for o in before if o["name"] == "New C")
    assert new["office"] == "State Representative-elect" and new["takes_office"] == "2027-01-12"
    after = _view(atlas, [g, h], date(2027, 1, 12))
    assert sorted((o["office"], o["name"]) for o in after) == [("State Representative", "New C"), ("State Senator", "Senator A")]
    assert all("may not show who won" not in (o.get("note") or "") for o in after)


def test_undecided_legislative_race_keeps_the_sitting_member(atlas):
    _roster(atlas, dict(id="u", geo_id="us:state_house_district:34029", office="State Representative", name=None,
                        status="undecided", term_start="2027-01-12", source_id="roster-state-legislators-elect-2026"))
    after = _view(atlas, ["us:state_house_district:34029"], date(2027, 1, 13))
    assert [(o["name"], o.get("status")) for o in after] == [("Member C", None), ("Undecided", "undecided")]


def test_statewide_rows_from_the_list(tmp_path):
    p = tmp_path / "s.csv"
    p.write_text("state,office,name,party,status,reelected,term_start,term_end,new_term_start,new_term_end,website,"
                 "contact_url,phone,source_url,result_source_url,inauguration_rule,checked,notes\n"
                 "NJ,Governor,Old Governor,D,serving,no,2018-01-16,2026-01-20,,,https://nj.gov,,,https://nj.gov,,,2026-12-17,\n"
                 "NJ,Attorney General,Same AG,D,serving,yes,2023-01-01,2027-01-01,2027-01-01,2031-01-01,,,,,,,2026-12-17,\n"
                 "NJ,Secretary of State,,,none,,,,,,,,,,,,2026-12-17,appointed\n"
                 "NJ,Lieutenant Governor,Someone,D,elect,,,,,,,,,,,,2026-12-17,\n"
                 "ZZ,Governor,Nobody,,serving,,,,,,,,,,,,2026-12-17,\n")
    rows, problems = ingest.statewide_rows(p)
    assert [r[0] for r in rows] == ["us:official:statewide:nj:governor:old-governor",
                                    "us:official:statewide:nj:attorney-general:same-ag",
                                    "us:official:statewide:nj:lt-governor:someone"]
    assert rows[1][7] == "2031-01-01" and rows[1][12] == "Re-elected November 3, 2026."
    assert len(problems) == 2 and "no start date" in problems[0] and "ZZ" in problems[1]


def test_legislator_rows_key_to_named_and_numbered_districts(tmp_path):
    p = tmp_path / "l.csv"
    p.write_text("state,chamber,district,winner,party,status,incumbent_name,winner_is_incumbent,takes_office,source,"
                 "source_url,source_revid_or_date,crosschecked,notes\n"
                 "NJ,upper,29,Senator A,D,elected,Senator A,yes,,wp,u,2026-12-15,,\n"
                 "MA,lower,3rd Barnstable,Some One,D,elected,,no,2027-01-06,wp,u,rev 5 2026-12-14,,\n"
                 "NJ,upper,99,X,D,elected,,no,,wp,u,,,\n"
                 "NJ,lower,29,,,vacant,,,,,,,,\n")
    geos = [("us:state_senate_district:34029", "state_senate_district", "NJ", "State Senate District 29"),
            ("us:state_house_district:25003", "state_house_district", "MA", "3rd Barnstable District")]
    rows, problems = ingest.legislator_elect_rows(p, geos, {("NJ", "upper"): "2027-01-12"})
    assert [(r[1], r[2], r[3], r[6], r[8]) for r in rows] == [
        ("us:state_senate_district:34029", "State Senator", "Senator A", "2027-01-12", 1),
        ("us:state_house_district:25003", "State Representative", "Some One", "2027-01-06", 0)]
    assert rows[1][15] == "2026-12-14" and problems == ["line 4: NJ upper '99': no such district in the atlas"]


# ---------- the staleness check (staleness.py, data_freshness) ----------

def test_staleness_counts_each_kind(atlas):
    from election_atlas import staleness
    _roster(atlas, dict(id="gov-old", geo_id="us:state:34", office="Governor", name="Old Governor", status="serving",
                        term_end="2027-01-19"))
    r = staleness.check(atlas, date(2027, 1, 20), ids=True)
    c = {k: v["count"] for k, v in r["by_category"].items()}
    assert c["term_ended"] >= 1 and "Old Governor (Governor, us:state:34)" in r["by_category"]["term_ended"]["examples"]
    # Congress members whose successor has taken office are not stale (the answer already shows the winner)
    assert not any("Old Eight" in e for e in r["by_category"]["term_ended"]["examples"])
    assert c["new_term_unconfirmed"] == 2           # NJ senate: Senator A, Senator B, no winners on file
    assert c["local_may_have_changed"] == 1         # Newark council, read 2026-11-20
    assert c["source_overdue"] == 12                # every source here was checked 2026-11-07 with a 7-day interval
    assert r["flagged"] == 13                       # and the governor whose term ended
    early = staleness.check(atlas, date(2026, 11, 10))
    assert early["by_category"]["source_overdue"]["count"] == 0 and early["by_category"]["new_term_unconfirmed"]["count"] == 0
    ahead = staleness.upcoming(atlas, date(2026, 12, 17))
    assert ("2027-01-03", "members of Congress elected November 3, 2026 take office") in {(e["date"], e["what"]) for e in ahead}
    assert any(e["date"] == "2027-01-12" and e.get("chambers") == ["NJ upper"] for e in ahead)


def test_data_freshness_shows_the_officials_count(atlas, monkeypatch):
    from election_atlas import server, staleness
    monkeypatch.setattr(server, "db", lambda: atlas)
    staleness._cache.clear()
    r = server.data_freshness()
    assert r["totals"]["officials"] == 12 and "officials_flagged" in r["totals"]
    assert set(r["officials"]["by_category"]) == set(staleness.CATEGORIES)


# ---------- local corrections (roster_officials rows for places, counties and their districts) ----------

def test_local_correction_replaces_the_member_on_file(atlas):
    src = "roster-local-officials-2026"
    _roster(atlas, dict(id="c", geo_id="us:council_district:3451000-1", office="Councilmember", name="New One",
                        status="serving", term_start="2026-12-01", source_id=src),
            dict(id="m", geo_id="us:place:3451000", office="Mayor", name="Mayor M", status="serving", source_id=src))
    out = _view(atlas, ["us:place:3451000", "us:council_district:3451000-1"], BEFORE)
    assert sorted((o["office"], o["name"]) for o in out) == [("Councilmember", "New One"), ("Mayor", "Mayor M")]
    assert all("may_have_changed" not in o for o in out)


def test_local_mayor_elect_kept_beside_the_sitting_mayor(atlas):
    src = "roster-local-officials-2026"
    _roster(atlas, dict(id="b", geo_id="us:place:3451000", office="Mayor", name="Sitting S", status="serving",
                        term_end="2027-01-02", source_id=src),
            dict(id="e", geo_id="us:place:3451000", office="Mayor", name="Elect E", status="elect",
                 term_start="2027-01-02", source_id=src))
    out = _view(atlas, ["us:place:3451000"], date(2026, 12, 20))
    assert sorted((o["office"], o["name"]) for o in out) == [("Mayor", "Sitting S"), ("Mayor-elect", "Elect E")]
    elect = next(o for o in out if o["name"] == "Elect E")
    assert "November 3" not in elect["note"] and "January 2, 2027" in elect["note"]
    assert [(o["office"], o["name"]) for o in _view(atlas, ["us:place:3451000"], BEFORE)] == [("Mayor", "Elect E")]


def test_local_rows_from_the_list(tmp_path):
    p = tmp_path / "l.csv"
    p.write_text("geo_id,office,name,party,status,term_start,term_end,website,contact_url,phone,source_url,checked,notes\n"
                 "us:place:3451000,Mayor,Mayor M,,serving,,,https://newark.gov,,,https://newark.gov,2026-12-17,\n"
                 "us:place:9999999,Mayor,Nobody,,serving,,,,,,,2026-12-17,\n"
                 "us:state:34,Governor,Nope,,serving,,,,,,,2026-12-17,\n"
                 "us:place:3451000,Mayor,Mayor M,,serving,,,,,,,2026-12-17,\n")
    rows, problems = ingest.local_official_rows(p, {"us:place:3451000", "us:state:34"})
    assert [r[0] for r in rows] == ["us:official:local:us-place-3451000:mayor:mayor-m"]
    assert rows[0][13] == "roster-local-officials-2026" and rows[0][10] == "https://newark.gov"
    assert len(problems) == 3


def test_county_wide_official_shown_at_a_point(atlas, monkeypatch):
    from election_atlas import server
    monkeypatch.setattr(server, "db", lambda: atlas)
    monkeypatch.setattr(server, "locate_point", lambda lat, lon, levels: {"results": [
        {"id": g} for g in ("us:state:34", "us:county:34013") if ("county" in levels or g != "us:county:34013")]})
    atlas.execute("INSERT INTO geographies (id, country, level, code, name, parent_id, region, source_id, updated_at) "
                  "VALUES ('us:county:34013', 'US', 'county', '34013', 'Essex County', 'us:state:34', 'NJ', 'src', '2026-11-07')")
    _roster(atlas, dict(id="x", geo_id="us:county:34013", office="County Executive", name="Exec E", status="serving",
                        source_id="roster-local-officials-2026"))
    out = server.find_officials(lat=40.7, lon=-74.2)
    assert ("County Executive", "Exec E") in [(o["office"], o["name"]) for o in out["officials"]]


def test_canadian_members_at_a_point_and_by_district(atlas, monkeypatch, tmp_path):
    from election_atlas import server
    monkeypatch.setattr(server, "db", lambda: atlas)
    for gid, level, code, name in (("ca:province:35", "province", "35", "Ontario"),
                                   ("ca:federal_electoral_district:35112", "federal_electoral_district", "35112",
                                    "University—Rosedale"),
                                   ("ca:provincial_electoral_district:35-101", "provincial_electoral_district", "101",
                                    "University—Rosedale")):
        atlas.execute("INSERT INTO geographies (id, country, level, code, name, parent_id, region, source_id, "
                      "updated_at) VALUES (?, 'CA', ?, ?, ?, 'ca:province:35', 'ON', 'src', '2026-12-17')",
                      (gid, level, code, name))
    p = tmp_path / "canada_officials.csv"
    p.write_text("geo_id,office,name,party,status,term_start,term_end,website,contact_url,phone,source_url,checked,"
                 "notes,source_id\n"
                 "ca:federal_electoral_district:35112,Member of Parliament,Danielle Martin,Liberal,serving,2026-04-13,,,,,"
                 "https://www.ourcommons.ca/Members/en/search,2026-12-17,,ca-house-of-commons-members\n"
                 "ca:provincial_electoral_district:35-101,Member of Provincial Parliament,Jessica Bell,NDP,serving,,,,,,"
                 "https://www.ola.org,2026-12-17,,opennorth-represent\n"
                 "ca:provincial_electoral_district:35-101,Member of Provincial Parliament,Nobody,,serving,,,,,,,"
                 "2026-12-17,,made-up-source\n")
    n, problems = ingest.load_officials(atlas, inputs=tmp_path)
    assert n == 2 and len(problems) == 1
    assert atlas.execute("SELECT id FROM sources WHERE id = 'ca-house-of-commons-members'").fetchone()
    monkeypatch.setattr(server, "locate_point", lambda lat, lon, levels: {"results": [
        {"id": g} for g in ("ca:federal_electoral_district:35112", "ca:provincial_electoral_district:35-101")
        if g.split(":")[1] in levels]})
    out = server.find_officials(lat=43.66, lon=-79.39)
    assert [(o["office"], o["name"]) for o in out["officials"]] == [
        ("Member of Parliament", "Danielle Martin"), ("Member of Provincial Parliament", "Jessica Bell")]
    assert [o["name"] for o in server.find_officials(id="ca:province:35")["officials"]] == [
        "Danielle Martin", "Jessica Bell"]
    assert [o["name"] for o in server.find_officials(id="ca:federal_electoral_district:35112")["officials"]] == [
        "Danielle Martin"]


def test_local_member_staying_on_is_not_serving_until(atlas):
    src = "roster-local-officials-2026"
    for i, (name, status, start, end) in enumerate((("Leaving L", "serving", None, "2027-01-01"),
                                                    ("Staying S", "serving", None, None),
                                                    ("Winner W", "elected", "2027-01-01", None))):
        _roster(atlas, dict(id=f"c{i}", geo_id="us:place:3451000", office="Borough Council Member", name=name,
                            status=status, term_start=start, term_end=end, source_id=src))
    out = {o["name"]: o for o in _view(atlas, ["us:place:3451000"], date(2026, 12, 20))}
    assert "Serving until January 1, 2027" in out["Leaving L"]["note"]
    assert "Serving until" not in (out["Staying S"].get("note") or "")
    after = [o["name"] for o in _view(atlas, ["us:place:3451000"], date(2027, 1, 2))]
    assert sorted(after) == ["Staying S", "Winner W"]


def test_canadian_premier_and_mayor(atlas, monkeypatch, tmp_path):
    from election_atlas import server
    monkeypatch.setattr(server, "db", lambda: atlas)
    for gid, level, code, name in (("ca:province:35", "province", "35", "Ontario"),
                                   ("ca:census_subdivision:3520005", "census_subdivision", "3520005", "Toronto"),
                                   ("ca:federal_electoral_district:35112", "federal_electoral_district", "35112",
                                    "University—Rosedale")):
        atlas.execute("INSERT INTO geographies (id, country, level, code, name, parent_id, region, source_id, "
                      "updated_at) VALUES (?, 'CA', ?, ?, ?, 'ca:province:35', 'ON', 'src', '2026-12-17')",
                      (gid, level, code, name))
    (tmp_path / "local_officials.csv").write_text(
        "geo_id,office,name,party,status,term_start,term_end,website,contact_url,phone,source_url,checked,notes\n"
        "ca:province:35,Premier,Doug Ford,PC,serving,,,,,,https://www.ontario.ca/page/premier,2026-12-17,\n"
        "ca:census_subdivision:3520005,Mayor,Olivia Chow,,serving,,,,,,https://www.toronto.ca,2026-12-17,\n")
    (tmp_path / "canada_officials.csv").write_text(
        "geo_id,office,name,party,status,term_start,term_end,website,contact_url,phone,source_url,checked,notes,"
        "source_id\nca:federal_electoral_district:35112,Member of Parliament,Danielle Martin,Liberal,serving,,,,,,"
        "https://www.ourcommons.ca,2026-12-17,,ca-house-of-commons-members\n")
    n, problems = ingest.load_officials(atlas, inputs=tmp_path)
    assert n == 3 and not problems
    monkeypatch.setattr(server, "locate_point", lambda lat, lon, levels: {"results": [
        {"id": g} for g in ("ca:province:35", "ca:federal_electoral_district:35112", "ca:census_subdivision:3520005")
        if g.split(":")[1] in levels]})
    out = server.find_officials(lat=43.65, lon=-79.38)
    assert [o["name"] for o in out["officials"]] == ["Olivia Chow", "Danielle Martin", "Doug Ford"]
    assert out["officials"][2]["id"].startswith("ca:official:local:")
    assert [o["name"] for o in server.find_officials(id="ca:census_subdivision:3520005")["officials"]] == [
        "Olivia Chow"]
    assert [o["name"] for o in server.find_officials(id="ca:province:35")["officials"]] == [
        "Danielle Martin", "Doug Ford"]
