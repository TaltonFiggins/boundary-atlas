"""Official details: parsers (saved fixtures, no network), the join by identifier, the contributor-file refusal,
and the `detail` option of find_officials / lookup_address.

The loader reads YAML with PyYAML's safe loader, which is an ingest-time tool and not a dependency of the server:
run these with `uv run --with pyyaml pytest` (without PyYAML the parser tests are skipped, the rest still run)."""

from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
import tarfile
import zipfile
from pathlib import Path

import pytest

from election_atlas import official_details as read
from election_atlas import server
from election_atlas.ingest import official_details as load

FIX = Path(__file__).parent / "fixtures" / "official_details"
needs_yaml = pytest.mark.skipif(importlib.util.find_spec("yaml") is None,
                                reason="PyYAML not installed (run with: uv run --with pyyaml pytest)")


def _y(name: str):
    return load._yaml((FIX / name).read_bytes())


# ---------------------------------------------------------------- Congress

@needs_yaml
def test_congress_profile_and_washington_office():
    profiles, offices = load.congress_profiles(_y("legislators-current.yaml"))
    by = {p["official_id"]: p for p in profiles}
    sen = by["us:official:bioguide:O000174"]
    assert (sen["chamber"], sen["party"], sen["state_rank"], sen["senate_class"]) == ("senate", "Democrat", "senior", 2)
    assert sen["term_end"] == "2027-01-03" and sen["contact_form"].startswith("https://")
    rep = by["us:official:bioguide:B001323"]
    assert rep["chamber"] == "house" and rep["party"] == "Republican" and rep["website"].startswith("https://")
    assert rep["term_end"] == "2027-01-03" and rep["state_rank"] is None
    wash = {o["official_id"]: o for o in offices}
    assert wash["us:official:bioguide:B001323"]["kind"] == "washington"
    assert "Washington DC" in wash["us:official:bioguide:B001323"]["address"]
    assert wash["us:official:bioguide:B001323"]["phone"].startswith("202-")


@needs_yaml
def test_congress_district_offices_social_and_committees():
    offs = load.congress_district_offices(_y("legislators-district-offices.yaml"))
    assert offs and all(o["kind"] == "district" and o["phone"] for o in offs if o["official_id"].endswith("B001323"))
    assert any(", AK " in (o["address"] or "") or " AK " in (o["address"] or "") for o in offs)
    social = load.congress_social(_y("legislators-social-media.yaml"))
    assert not any(s["kind"].endswith("_id") for s in social)
    tw = [s for s in social if s["kind"] == "social:twitter"]
    assert tw and tw[0]["url"] == "https://x.com/" + tw[0]["value"]
    coms = load.congress_committees(_y("committees-current.yaml"), _y("committee-membership-current.yaml"))
    subs = [c for c in coms if c["parent_committee_id"]]
    assert subs and all(c["parent_committee"] for c in subs)
    assert {c["official_id"] for c in coms} == {"us:official:bioguide:B001323", "us:official:bioguide:O000174"}
    assert any(c["role"] for c in coms)


# ---------------------------------------------------------------- Open States

@needs_yaml
def test_openstates_person_keeps_office_details_and_drops_home_and_personal():
    nj = load.openstates_person(_y("openstates/nj-legislature-Al-Abdelaziz.yml"))
    profile, offices, links = nj
    assert profile["official_id"] == "us:official:openstates:d358cf84-b9ae-4bce-bb28-aa083fe082b4"
    assert (profile["chamber"], profile["party"], profile["district"]) == ("house", "Democratic", "35")
    assert profile["email"] == "asmabdelaziz@njleg.org"        # a legislature address is kept
    assert [o["kind"] for o in offices] == ["capitol", "district"] and offices[0]["phone"] == "609-847-3905"
    assert any(l["value"].endswith("Alaa-Al-Abdelaziz---District-35") for l in links)

    vt = load.openstates_person(_y("openstates/vt-legislature-Test-Member.yml"))
    profile, offices, links = vt
    assert profile["email"] is None                              # a free webmail address is treated as personal
    assert profile["term_end"] == "2027-01-05" and profile["chamber"] == "senate"
    assert [o["kind"] for o in offices] == ["capitol"]           # `home` and `primary` offices left out
    assert all("Elm Street" not in (o["address"] or "") and "Unlabelled" not in (o["address"] or "") for o in offices)
    assert [l["url"] for l in links if l["kind"] == "social:twitter"] == ["https://x.com/testmember"]


def test_personal_email_rule():
    for e in ("a@gm" "ail.com", "a@Yahoo.com", "a@comcast.net", "a@sbcglobal.net", "a@mail.aol.com"):
        assert load.is_personal_email(e), e
    for e in ("a@njleg.org", "a@house.ga.gov", "a@legis.iowa.gov", "a@mahouse.gov"):
        assert not load.is_personal_email(e), e


def _tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, member in (("nj-legislature-Al-Abdelaziz.yml", "nj/legislature/Al-Abdelaziz.yml"),
                             ("vt-legislature-Test-Member.yml", "vt/legislature/Test-Member.yml"),
                             ("nj-committees-legislature-Public-Schools.yml", "nj/committees/legislature-Public-Schools.yml"),
                             ("nj-committees-sub.yml", "nj/committees/legislature-School-Funding.yml")):
            data = (FIX / "openstates" / name).read_bytes()
            ti = tarfile.TarInfo("people-main/data/" + member)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        # a congress copy under data/us and a path that tries to leave the folder are both ignored
        for member in ("us/legislature/Someone.yml", "../../evil/legislature/x.yml"):
            ti = tarfile.TarInfo("people-main/data/" + member)
            ti.size = 5
            tf.addfile(ti, io.BytesIO(b"id: x"))
    return buf.getvalue()


@needs_yaml
def test_openstates_tarball_read_in_memory_with_committees():
    got = load.openstates_from_tarball(_tarball())
    assert len(got["persons"]) == 2 and len(got["committees"]) == 2
    assert got["skipped"]["committee_members_without_person_id"] == 1
    sub = next(c for c in got["committees"] if c["parent_committee_id"])
    assert sub["parent_committee"] == "Public Schools" and sub["committee"] == "School Funding"
    chair = next(c for c in got["committees"] if not c["parent_committee_id"])
    assert chair["chamber"] == "legislature" and chair["role"] == "Chair" and chair["official_id"].endswith("d358cf84-b9ae-4bce-bb28-aa083fe082b4")


# ---------------------------------------------------------------- FEC: totals only, never contributor data

def test_weball_totals_and_join_by_candidate_id():
    recs = load.parse_weball((FIX / "weball26-sample.txt").read_bytes(), 2026)
    begich = recs["H2AK01083"]
    assert begich == {"cycle": 2026, "fec_candidate_id": "H2AK01083", "total_receipts": 6809422.38,
                      "total_disbursements": 6578917.53, "cash_on_hand": 334834.91, "coverage_end": "2026-11-23"}
    assert set(begich) == {"cycle", "fec_candidate_id", "total_receipts", "total_disbursements", "cash_on_hand", "coverage_end"}
    legislators = [{"id": {"bioguide": "B001323", "fec": ["H2AK01083", "H0NOPE000"]}},
                   {"id": {"bioguide": "X000000", "fec": ["H9ZZ99999"]}}, {"id": {"bioguide": "Y000000"}}]
    rows = load.finance_rows(legislators, {2026: recs, 2024: {}})
    assert [(r["official_id"], r["cycle"], r["fec_candidate_id"]) for r in rows] == [
        ("us:official:bioguide:B001323", 2026, "H2AK01083")]


@pytest.mark.parametrize("bad", [
    # individual-contributions layout (21 columns, pipe delimited): names, city, state, zip, employer...
    b"C00401224|A|M3|P|202001|15|IND|DOE, JANE|SPRINGFIELD|IL|62701|ACME|ENGINEER|01012026|250||SA11AI|1|||1\n",
    # a header naming contributor columns
    b"CMTE_ID|NAME|CITY|STATE|ZIP_CODE|EMPLOYER|OCCUPATION|TRANSACTION_DT|TRANSACTION_AMT\nC00401224|DOE, JANE|X|IL|1|A|B|C|D\n",
    # a header that is not the candidate summary header
    b"CAND_ID|CAND_NAME|TTL_RECEIPTS\nH2AK01083|BEGICH|1\n",
    # the right first column but an extra column carrying a name
    b"H2AK01083|BEGICH, NICHOLAS III|C|1|REP|" + b"0|" * 22 + b"11/23/2026|0|0|DOE, JANE\n",
    b"",
])
def test_weball_refuses_files_with_contributor_level_columns(bad):
    with pytest.raises(load.ContributorDataRefused):
        load.parse_weball(bad, 2026)


def test_fec_zip_must_hold_only_the_summary_file_and_downloads_are_allowlisted():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("itcont.txt", "x")
    with pytest.raises(load.ContributorDataRefused):
        load.read_weball_zip(buf.getvalue(), "26")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("weball26.txt", (FIX / "weball26-sample.txt").read_text())
    assert load.read_weball_zip(buf.getvalue(), "26").startswith(b"H2AK01083")
    for url in ("https://www.fec.gov/files/bulk-downloads/2026/indiv26.zip",
                "https://www.fec.gov/files/bulk-downloads/2026/weball26.zip.evil",
                "https://www.house.gov/representatives", "https://example.com/weball26.zip",
                "https://raw.githubusercontent.com/someone-else/repo/main/x.yaml"):
        with pytest.raises(ValueError):
            load.download(url, "never-written", use_cached=False)
    for url in (load.FEC_URL.format(year=2024, yy="24"), load.OS_URL, load.CL_BASE + "legislators-current.yaml"):
        assert load.ALLOWED_URL.match(url)


# ---------------------------------------------------------------- the details file, the join and the tools

def _source(key, url, kind, at):
    return {"key": key, "url": url, "licence": load.LICENCES[kind][0], "licence_url": load.LICENCES[kind][1],
            "fetched_at": at, "sha256": "0" * 64, "bytes": 1, "rows": 1}


@pytest.fixture
def extra_db(tmp_path, monkeypatch):
    path = tmp_path / "atlas.extra.db"
    sources = [_source("congress-legislators:legislators-current", "https://x.test/cl", "congress-legislators", "2026-12-10T09:00:00+00:00"),
               _source("openstates-people", "https://x.test/os", "openstates-people", "2026-12-09T09:00:00+00:00"),
               _source("fec-weball-2026", "https://x.test/fec", "fec", "2026-12-10T09:05:00+00:00")]
    cl, osk, fec = (s["key"] for s in sources)
    def prof(oid, src, **kw):
        base = dict(official_id=oid, chamber="house", party="Democrat", district="10", term_start=None, term_end="2027-01-03",
                    state_rank=None, senate_class=None, website=None, contact_form=None, email=None, source_key=src)
        return {**base, **kw}
    profiles = [prof("us:official:bioguide:T000010", cl),
                prof("us:official:bioguide:S000001", cl, chamber="senate", state_rank="senior", senate_class=2,
                     term_end="2031-01-03", contact_form="https://one.example.gov/contact"),
                prof("us:official:openstates:leg29", osk, chamber="senate", term_end=None, email="s29@njleg.org"),
                prof("us:official:bioguide:NOTINATLAS", cl)]
    offices = [{"official_id": "us:official:bioguide:T000010", "kind": "washington", "address": "1 Cannon HOB Washington DC 20515",
                "phone": "202-225-0110", "fax": None, "hours": None, "latitude": None, "longitude": None, "source_key": cl},
               {"official_id": "us:official:bioguide:T000010", "kind": "district", "address": "5 Main St, Newark, NJ 07102",
                "phone": "973-555-0110", "fax": "973-555-0111", "hours": "9-5", "latitude": 40.7, "longitude": -74.1, "source_key": cl},
               {"official_id": "us:official:openstates:leg29", "kind": "capitol", "address": "State House, Trenton, NJ",
                "phone": "609-555-0029", "fax": None, "hours": None, "latitude": None, "longitude": None, "source_key": osk}]
    links = [{"official_id": "us:official:bioguide:T000010", "kind": "social:twitter", "value": "RepTen", "url": "https://x.com/RepTen", "source_key": cl}]
    committees = [{"official_id": "us:official:bioguide:T000010", "committee_id": "HSAP01", "committee": "Subcommittee X",
                   "parent_committee_id": "HSAP", "parent_committee": "Appropriations", "chamber": "house", "role": None, "rank": 3,
                   "side": "majority", "source_key": cl},
                  {"official_id": "us:official:bioguide:T000010", "committee_id": "HSAP", "committee": "Appropriations",
                   "parent_committee_id": None, "parent_committee": None, "chamber": "house", "role": "Chairman", "rank": 1,
                   "side": "majority", "source_key": cl}]
    finance = [{"official_id": "us:official:bioguide:T000010", "cycle": 2026, "fec_candidate_id": "H2NJ10000", "total_receipts": 1000.5,
                "total_disbursements": 900.25, "cash_on_hand": 100.0, "coverage_end": "2026-11-23", "source_key": fec}]
    load.write_db(path, sources, profiles, offices, links, committees, finance)
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(path))
    return path


def test_write_db_tables_are_prefixed_and_hold_no_contributor_columns(extra_db):
    conn = sqlite3.connect(extra_db)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert tables and all(t.startswith("official_") for t in tables)
    cols = {c[1].upper() for t in tables for c in conn.execute(f"PRAGMA table_info({t})")}
    assert not (cols & load.CONTRIBUTOR_COLUMNS)


def test_details_join_by_person_identifier_not_district(extra_db):
    details, sources = read.details_for(["us:official:bioguide:T000010", "us:official:openstates:leg29",
                                         "us:official:wikidata:Q1:3479800", "us:official:bioguide:NOBODY"])
    assert set(details) == {"us:official:bioguide:T000010", "us:official:openstates:leg29"}
    rep = details["us:official:bioguide:T000010"]
    assert [o["type"] for o in rep["offices"]] == ["washington", "district"]
    assert [c["committee"] for c in rep["committees"]] == ["Appropriations", "Subcommittee X"]
    assert rep["committees"][1]["subcommittee_of"] == "Appropriations" and rep["committees"][0]["role"] == "Chairman"
    assert rep["social"] == [{"network": "twitter", "handle": "RepTen", "url": "https://x.com/RepTen"}]
    assert rep["campaign_finance"][0]["total_receipts"] == 1000.5 and "Totals only" in rep["campaign_finance_note"]
    assert rep["term_end"] == "2027-01-03" and rep["as_of"] == "2026-12-10"
    assert details["us:official:openstates:leg29"]["as_of"] == "2026-12-09"
    assert {s["id"] for s in sources} == {"congress-legislators:legislators-current", "openstates-people", "fec-weball-2026"}
    assert all(s["fetched_at"] and s["licence"] for s in sources)


def test_a_member_who_leaves_loses_their_details_with_them(extra_db):
    # the changeover agent drops the person's atlas row: asking about other people never surfaces their details
    details, _ = read.details_for(["us:official:bioguide:S000002"])
    assert details == {}


KEYS = {"query", "officials", "vacant_districts", "no_member_on_record", "sources", "source"}


def test_default_output_is_unchanged_byte_for_byte(extra_db, monkeypatch):
    with_file = json.dumps(server.find_officials(id="us:congressional_district:3410"), sort_keys=True)
    explicit = json.dumps(server.find_officials(id="us:congressional_district:3410", detail=False), sort_keys=True)
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(extra_db.parent / "missing.db"))
    without_file = json.dumps(server.find_officials(id="us:congressional_district:3410"), sort_keys=True)
    assert with_file == explicit == without_file
    res = json.loads(with_file)
    assert set(res) == KEYS and all("detail" not in o for o in res["officials"])


def test_find_officials_with_detail_adds_and_removes_nothing(extra_db):
    plain = server.find_officials(id="us:congressional_district:3410")
    rich = server.find_officials(id="us:congressional_district:3410", detail=True)
    assert set(rich) == KEYS | {"detail_sources"}
    for p, r in zip(plain["officials"], rich["officials"]):
        assert {k: v for k, v in r.items() if k != "detail"} == p
    by = {o["id"]: o for o in rich["officials"]}
    assert by["us:official:bioguide:T000010"]["detail"]["offices"][0]["phone"] == "202-225-0110"
    assert by["us:official:bioguide:S000001"]["detail"]["state_rank"] == "senior"
    assert "detail" not in by["us:official:bioguide:S000002"]      # no details on file for this one
    assert {s["id"] for s in rich["detail_sources"]} == {"congress-legislators:legislators-current", "fec-weball-2026"}


def test_detail_without_a_details_file_is_no_data(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(tmp_path / "nope.db"))
    res = server.find_officials(id="us:congressional_district:3410", detail=True)
    assert all("detail" not in o for o in res["officials"]) and res["detail_sources"] == [] and "detail_note" in res
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()                                  # a file with no tables
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(empty))
    assert server.find_officials(id="us:congressional_district:3410", detail=True)["detail_sources"] == []
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database at all" * 10)
    monkeypatch.setenv("ATLAS_EXTRA_DB", str(junk))
    assert all("detail" not in o for o in server.find_officials(id="us:congressional_district:3410", detail=True)["officials"])


def test_default_extra_db_path_sits_beside_the_atlas(monkeypatch):
    monkeypatch.delenv("ATLAS_EXTRA_DB", raising=False)
    assert read.extra_db_path().name == "atlas.extra.db"
    assert read.extra_db_path().parent == server.DB_PATH.parent


def test_lookup_address_passes_detail_through(extra_db, monkeypatch):
    from election_atlas import demo
    monkeypatch.setattr(demo, "geocode", lambda a: {"matched_address": "1 TEST ST, NEWARK, NJ, 07102", "lat": 40.735, "lon": -74.19})
    plain = server.lookup_address("1 Test St, Newark, NJ 07102", include_officials=True)
    rich = server.lookup_address("1 Test St, Newark, NJ 07102", include_officials=True, detail=True)
    assert "detail_sources" not in plain and all("detail" not in o for o in plain["officials"])
    assert rich["detail_sources"] and any("detail" in o for o in rich["officials"])
    assert [o["name"] for o in plain["officials"]] == [o["name"] for o in rich["officials"]]
