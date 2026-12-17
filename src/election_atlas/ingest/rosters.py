"""Who holds each seat across the January 2027 change-over: the roster layer.

The atlas's districts are the maps elected on November 3, 2026 (120th Congress, 2026 legislatures), while the officials
table holds the people serving now, elected under the previous maps. This module builds four small tables that let
`election_atlas.rosters` answer correctly on both sides of each swearing-in date, with no redeploy:

  roster_districts  every congressional and state legislative district: whether its lines changed from the previous
                    plan, and which previous district held most of its 2020 residents (Census block equivalency files
                    weighted by 2020 block population)
  members_elect     winners of the November 3, 2026 House and Senate races (or "undecided"), keyed to the atlas's
                    districts and states, with the swearing-in date
  roster_terms      per state and chamber: were seats on the ballot on November 3, 2026, and when the new term begins
  roster_local      cities and counties that elected council or county board members on November 3, 2026

Build into a local atlas, then export the patch that ships them:

  uv run python -m election_atlas.ingest.rosters build [--bef-cache DIR]
  uv run python -m election_atlas.ingest.rosters export data/atlas.rosters.db
  # upload it beside the hosted atlas.db as atlas.rosters.db, then restart the server

At startup the server calls apply_pending(): the four tables (and their `sources` rows) are replaced by the patch's in
one transaction, and the file is renamed `atlas.rosters.applied.db`. Nothing else in the atlas is touched.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import sys
import time
import zipfile
from collections import defaultdict
from datetime import date
from pathlib import Path

from election_atlas.db import DB_PATH, connect, now

from .common import CACHE, read_dbf
from .us import STATES

NAME = "atlas.rosters.db"
ROSTER_CACHE = CACHE / "rosters"
TAKES_OFFICE_CONGRESS = "2027-01-03"   # U.S. Constitution, 20th Amendment, section 1
HOUSE_TERM_END = "2029-01-03"          # two-year House term (Art. I, sec. 2) beginning 2027-01-03
SENATE_TERM_END = {"regular": "2033-01-03", "special": "2029-01-03"}   # class 2 seats; the 2026 specials are class 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS roster_districts (
    geo_id      TEXT PRIMARY KEY,   -- a 2026-map district
    level       TEXT NOT NULL,
    region      TEXT NOT NULL,
    population  INTEGER,            -- 2020 residents (sum of its Census blocks)
    changed     INTEGER NOT NULL,   -- 1 when its lines differ from the previous plan's district of the same number
    prev_geo_id TEXT,               -- the previous plan's district holding most of its residents (same id scheme)
    prev_share  REAL,               -- share of its residents who were in prev_geo_id
    overlaps    TEXT,               -- JSON [[prev geo id, share], ...] largest first, shares >= 1%
    source_id   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS members_elect (
    id               TEXT PRIMARY KEY,
    geo_id           TEXT NOT NULL,   -- us:congressional_district:... or us:state:...
    office           TEXT NOT NULL,   -- 'U.S. Representative', 'U.S. Senator', ...
    name             TEXT,            -- NULL when undecided
    party            TEXT,
    status           TEXT NOT NULL,   -- 'elected' | 'undecided'
    takes_office     TEXT,            -- ISO date; NULL when not on file (special elections)
    term_end         TEXT,
    winner_bioguide  TEXT,            -- when the winner is a sitting member of Congress
    replaces_bioguide TEXT,           -- Senate: the sitting senator whose seat this is
    election         TEXT NOT NULL,   -- 'regular' | 'special'
    result           TEXT,            -- the source's result line, e.g. 'Incumbent re-elected.' or 'Runoff ...'
    ids              TEXT,
    source_id        TEXT NOT NULL,
    as_of            TEXT NOT NULL    -- the source revision's date
);
CREATE INDEX IF NOT EXISTS ix_members_elect_geo ON members_elect(geo_id);
CREATE TABLE IF NOT EXISTS roster_terms (
    region       TEXT NOT NULL,
    chamber      TEXT NOT NULL,       -- 'upper' | 'lower' | 'legislature'
    seats_up     TEXT NOT NULL,       -- 'yes' | 'some' | 'no' (on the ballot 2026-11-03)
    takes_office TEXT,                -- ISO date the new term begins; NULL when not settled
    rule_text    TEXT,
    source       TEXT,
    source_url   TEXT,
    openstates_confirmed TEXT,        -- date from which Open States is known to list the new members (then no note)
    PRIMARY KEY (region, chamber)
);
CREATE TABLE IF NOT EXISTS roster_local (
    geo_id       TEXT PRIMARY KEY,    -- the city (us:place:...) or county (us:county:...)
    region       TEXT NOT NULL,
    name         TEXT NOT NULL,
    population   INTEGER,
    body         TEXT NOT NULL,       -- 'city_council' | 'county_board'
    reason       TEXT NOT NULL,       -- 'listed' (named in a list of Nov 3 elections) | 'state law' | 'state law, some'
    election     TEXT NOT NULL,       -- '2026-11-03'
    takes_office_rule TEXT,
    members      INTEGER,             -- members on file for its districts
    reviewed     TEXT,                -- latest review date among them
    source       TEXT,
    source_url   TEXT
);
CREATE TABLE IF NOT EXISTS roster_officials (
    id           TEXT PRIMARY KEY,    -- 'us:official:statewide:tx:governor:2027', 'us:official:elect:tx:lower:21'
    geo_id       TEXT NOT NULL,       -- us:state:... (statewide officers), a state legislative district, or a local
                                      -- geography (corrections: replace everyone on file for the office there)
    office       TEXT NOT NULL,       -- 'Governor', 'Attorney General', 'State Representative', ...
    name         TEXT,                -- NULL when undecided
    party        TEXT,
    status       TEXT NOT NULL,       -- 'serving' (in office now) | 'elected' (takes office term_start) | 'undecided'
    term_start   TEXT,                -- ISO; for 'elected' the day they take office
    term_end     TEXT,                -- ISO; the day the term ends (a serving officer is dropped from then)
    incumbent    INTEGER,             -- state legislators: 1 when the winner already holds the seat
    phone        TEXT,
    website      TEXT,
    contact_form TEXT,
    note         TEXT,
    source_id    TEXT NOT NULL,
    source_url   TEXT,
    as_of        TEXT NOT NULL        -- the date the list was checked
);
CREATE INDEX IF NOT EXISTS ix_roster_officials_geo ON roster_officials(geo_id);
"""
TABLES = ("roster_districts", "members_elect", "roster_terms", "roster_local", "roster_officials")
OPTIONAL = {"roster_officials"}   # a patch made before it existed is still applied (the table is left empty)

SOURCES = {
    "us-census-bef-plan-changes": dict(
        name="District line changes, previous plan to 2026 plan (Census block equivalency files)",
        publisher="U.S. Census Bureau", url="https://www2.census.gov/programs-surveys/decennial/rdo/mapping-files/",
        license="Public domain (U.S. Census Bureau)", vintage="119th vs 120th Congress; 2024 vs 2026 legislative plans",
        refresh_interval_days=365, attribution="Source: U.S. Census Bureau",
        notes="Each 2026-map district compared block by block with the previous plan, weighted by 2020 block "
              "population: a district is 'changed' when under 99.5% of its residents were in the previous district "
              "with the same number."),
    "wikipedia-2026-house-elections": dict(
        name="2026 U.S. House election results (Wikipedia)", publisher="Wikipedia contributors",
        url="https://en.wikipedia.org/wiki/2026_United_States_House_of_Representatives_elections",
        license="CC BY-SA 4.0", license_url="https://creativecommons.org/licenses/by-sa/4.0/",
        attribution="House results: Wikipedia, '2026 United States House of Representatives elections' (CC BY-SA 4.0)",
        vintage="", refresh_interval_days=7,
        notes="Unofficial: winners as marked on Wikipedia. The Clerk of the House had not posted its list of "
              "Members-elect when this was read; replace with it when it appears."),
    "wikipedia-2026-senate-elections": dict(
        name="2026 U.S. Senate election results (Wikipedia)", publisher="Wikipedia contributors",
        url="https://en.wikipedia.org/wiki/2026_United_States_Senate_elections",
        license="CC BY-SA 4.0", license_url="https://creativecommons.org/licenses/by-sa/4.0/",
        attribution="Senate results: Wikipedia, '2026 United States Senate elections' (CC BY-SA 4.0)",
        vintage="", refresh_interval_days=7,
        notes="Unofficial: winners as marked on Wikipedia, checked against the Senate Press Gallery's list of 2027 "
              "Senators-elect."),
    "roster-state-legislature-terms": dict(
        name="State legislatures: seats on the 2026-11-03 ballot and the date the new term begins",
        publisher="State constitutions and statutes (compiled for Boundary Atlas)",
        url="https://boundarymcp.com/", license="Public record (state constitutions and statutes)",
        vintage="Terms beginning after the 2026-11-03 general election", refresh_interval_days=90,
        notes="Seats up from NCSL's 2026 legislative races list checked against Wikipedia; term-start dates from each "
              "state's constitution or statutes. Blank where the rule could not be settled."),
    "roster-local-elections-2026": dict(
        name="Cities and counties that elected council or county board members on 2026-11-03",
        publisher="Wikipedia contributors; state election statutes (compiled for Boundary Atlas)",
        url="https://en.wikipedia.org/wiki/2026_United_States_local_elections",
        license="CC BY-SA 4.0 (Wikipedia lists); public record (statutes)",
        license_url="https://creativecommons.org/licenses/by-sa/4.0/",
        attribution="Local election lists: Wikipedia (CC BY-SA 4.0) and state statutes",
        vintage="General election of 2026-11-03", refresh_interval_days=30,
        notes="Marks council and county board members who may have changed at the 2026-11-03 election."),
    "roster-statewide-officers-2026": dict(
        name="Governors, lieutenant governors, attorneys general and secretaries of state, with 2026 winners",
        publisher="State election offices and the officers' own websites; Wikipedia (compiled for Boundary Atlas)",
        url="https://en.wikipedia.org/wiki/2026_United_States_gubernatorial_elections",
        license="Public record (state sites); CC BY-SA 4.0 (Wikipedia result tables)",
        license_url="https://creativecommons.org/licenses/by-sa/4.0/",
        attribution="Statewide officers: state election offices and Wikipedia (CC BY-SA 4.0)",
        vintage="Serving December 2026; winners of the 2026-11-03 general election", refresh_interval_days=30,
        notes="One row per officer serving now and per 2026 winner, with the day each term starts and ends; "
              "winners checked against the state's certified results where the state had posted them. "
              "Contacts are the office's own website, contact page and main line."),
    "roster-state-legislators-elect-2026": dict(
        name="State legislators elected on 2026-11-03, by district",
        publisher="State election offices; Wikipedia (compiled for Boundary Atlas)",
        url="https://en.wikipedia.org/wiki/2026_United_States_state_legislative_elections",
        license="Public record (state sites); CC BY-SA 4.0 (Wikipedia result tables)",
        license_url="https://creativecommons.org/licenses/by-sa/4.0/",
        attribution="State legislative results: state election offices and Wikipedia (CC BY-SA 4.0)",
        vintage="General election of 2026-11-03", refresh_interval_days=14,
        notes="Winners by district, each chamber's count checked against the seats up and a sample checked against "
              "the state's own results. Shown as members-elect until the chamber's new term begins; replaced by Open "
              "States once it lists the new members."),
    "roster-local-officials-2026": dict(
        name="Mayors, council and county board members re-read after the 2026 change-overs",
        publisher="City and county websites; Wikipedia (compiled for Boundary Atlas)",
        url="https://en.wikipedia.org/wiki/2026_United_States_local_elections",
        license="Public record (city and county sites); CC BY-SA 4.0 (Wikipedia)",
        license_url="https://creativecommons.org/licenses/by-sa/4.0/",
        attribution="Local officials: city and county websites and Wikipedia (CC BY-SA 4.0)",
        vintage="Serving December 2026, with winners not yet seated", refresh_interval_days=30,
        notes="Corrections where the list on file is out of date: each row replaces everyone on file for the same "
              "office in the same place or district (an at-large body is listed in full)."),
    "ca-house-of-commons-members": dict(
        name="Members of the House of Commons of Canada, by riding",
        publisher="House of Commons of Canada",
        url="https://www.ourcommons.ca/Members/en/search",
        license="Public record; reproduced with acknowledgement of the House of Commons",
        license_url="https://www.ourcommons.ca/en/important-notices",
        attribution="Members of Parliament: House of Commons of Canada",
        vintage="Current members (45th Parliament), with the date each took their seat", refresh_interval_days=14,
        notes="Read from the House's own member list (XML export) and matched to the 2023 representation order ridings "
              "by name, or through Open North's district code where a riding was renamed."),
    "ca-assnat-members": dict(
        name="Members of the National Assembly of Quebec, by riding",
        publisher="Assemblée nationale du Québec",
        url="https://www.assnat.qc.ca/en/deputes/index.html",
        license="Public record (assnat.qc.ca)",
        attribution="Quebec members: Assemblée nationale du Québec",
        vintage="Members elected at the general election of October 5, 2026", refresh_interval_days=14,
        notes="Read from the Assembly's list of members."),
    "bc-legislature-members": dict(
        name="Members of the Legislative Assembly of British Columbia, by electoral district",
        publisher="Legislative Assembly of British Columbia",
        url="https://www.leg.bc.ca/members",
        license="Public record (leg.bc.ca)",
        attribution="British Columbia members: Legislative Assembly of British Columbia",
        vintage="Members elected at the general election of October 24, 2026", refresh_interval_days=14,
        notes="Read from the Assembly's member database (the API behind its members page)."),
    "nl-assembly-members": dict(
        name="Members of the House of Assembly of Newfoundland and Labrador, by district",
        publisher="House of Assembly of Newfoundland and Labrador",
        url="https://www.assembly.nl.ca/Members/members.aspx",
        license="Public record (assembly.nl.ca)",
        attribution="Newfoundland and Labrador members: House of Assembly of Newfoundland and Labrador",
        vintage="Members of the 51st General Assembly (general election of October 14, 2025)",
        refresh_interval_days=14,
        notes="Read from the list behind the Assembly's members page. Three members sworn in late after November 2025 "
              "recounts; Keith Russell (Lake Melville) sits as an Independent since 2026-09-14."),
    "opennorth-represent": dict(
        name="Members of provincial and territorial legislatures (ON, AB, SK, MB, NB, NS, PE, NT)",
        publisher="Open North (Represent API), copying each legislature's member page",
        url="https://represent.opennorth.ca/",
        license="Public record (legislature websites), compiled by Open North",
        license_url="https://represent.opennorth.ca/api/",
        attribution="Provincial members: Open North Represent and the legislatures' own sites",
        vintage="Each legislature as elected at its last general election, with changes since", refresh_interval_days=30,
        notes="Only legislatures whose list was checked against their last general election are used; Yukon and "
              "Newfoundland and Labrador lists there predated their 2025 elections and are left out."),
}


# ---------- 1. district line changes ----------

BEF = {   # level: (old zip, old national member, new zip, new national member, id template)
    "congressional_district": ("bef_cd119.zip", "NationalCD119.txt", "bef_cd120.zip", "NationalCD120.txt"),
    "state_senate_district": ("bef_sldu24.zip", "NationalSLDU24.txt", "bef_sldu26.zip", "NationalSLDU26.txt"),
    "state_house_district": ("bef_sldl24.zip", "NationalSLDL24.txt", "bef_sldl26.zip", "NationalSLDL26.txt"),
}
CHANGED_BELOW = 0.995   # a district is unchanged when at least this share of its residents kept the same district


def _bef_lines(z: zipfile.ZipFile, member: str):
    with z.open(member) as f:
        rd = io.TextIOWrapper(f, "utf-8")
        head = next(rd).strip().split(",")
        gi = head.index("GEOID")
        for line in rd:
            parts = line.rstrip("\r\n").split(",")
            if len(parts) == len(head):
                yield parts[gi], parts[-1]


def _old_plan(path: Path, national: str) -> dict[int, str]:
    """Previous plan: block -> district code. The national file, overridden by any state file published after it
    (the 2024 national files predate several states' 2024 maps)."""
    out: dict[int, str] = {}
    with zipfile.ZipFile(path) as z:
        nat = z.getinfo(national).date_time
        for g, d in _bef_lines(z, national):
            out[int(g)] = d
        for info in z.infolist():
            if info.filename != national and info.date_time > nat:
                for g, d in _bef_lines(z, info.filename):
                    out[int(g)] = d
    return out


def _geo(level: str, fips: str, code: str) -> str | None:
    code = code.strip()
    if not code or code.upper().startswith("ZZ"):
        return None
    if level == "congressional_district":
        return f"us:congressional_district:{fips}{code.zfill(2)}"
    return f"us:{level}:{fips}{code.zfill(3)}"


def district_changes(conn: sqlite3.Connection, bef_cache: Path) -> list[tuple]:
    """roster_districts rows for every 2026-map congressional and state legislative district in the atlas."""
    known = {r[0]: r[1] for r in conn.execute(
        "SELECT id, region FROM geographies WHERE level IN ('congressional_district', 'state_senate_district', "
        "'state_house_district')")}
    rows = []
    for level, (old_zip, old_nat, new_zip, new_nat) in BEF.items():
        t = time.perf_counter()
        old = _old_plan(bef_cache / old_zip, old_nat)
        pair: dict[tuple[str, str], int] = defaultdict(int)
        pops: dict[str, int] = {}
        fips_now = None
        with zipfile.ZipFile(bef_cache / new_zip) as z:   # the atlas's districts come from the national file
            for g, d in _bef_lines(z, new_nat):
                fips = g[:2]
                if fips not in STATES:
                    continue
                if fips != fips_now:
                    pops = {k: v for k, v in _block_pop(bef_cache, fips).items()}
                    fips_now = fips
                new = _geo(level, fips, d)
                if not new:
                    continue
                prev = _geo(level, fips, old.get(int(g), ""))
                pair[(new, prev or "")] += pops.get(g, 0)
        del old
        by_new: dict[str, list[tuple[str, int]]] = defaultdict(list)
        for (new, prev), p in pair.items():
            by_new[new].append((prev, p))
        for new, lst in by_new.items():
            if new not in known:
                continue
            total = sum(p for _, p in lst)
            lst.sort(key=lambda x: -x[1])
            shares = [(prev, p / total) for prev, p in lst if prev] if total else []
            same = next((s for prev, s in shares if prev == new), 0.0)
            prev_geo, prev_share = (shares[0] if shares else (None, None))
            rows.append((new, level, known[new], total, int(same < CHANGED_BELOW), prev_geo,
                         round(prev_share, 4) if prev_share is not None else None,
                         json.dumps([[p, round(s, 4)] for p, s in shares if s >= 0.01], separators=(",", ":")),
                         "us-census-bef-plan-changes"))
        print(f"  {level}: {len(by_new)} districts compared in {time.perf_counter() - t:.0f}s", flush=True)
    return rows


def _block_pop(cache: Path, fips: str) -> dict[str, int]:
    path = cache / f"tabblock20_{fips}.dbf"
    if not path.exists():
        from .crosswalk import block_attributes   # downloads the attribute table by range requests
        return {g: a[0] for g, a in block_attributes(fips).items()}
    return {r["GEOID20"]: int(r["POP20"] or 0) for r in read_dbf(path.read_bytes())}


# ---------- 2. members-elect of the 120th Congress (Wikipedia result tables) ----------

WP_API = ("https://en.wikipedia.org/w/api.php?action=query&prop=revisions&rvprop=ids|timestamp|content&rvslots=main"
          "&format=json&titles={title}")
USPS_FIPS = {usps: fips for fips, (usps, _) in STATES.items()}
NAME_STATE = {name: usps for _, (usps, name) in STATES.items()}
PARTY = {"Democratic": "Democrat", "Republican": "Republican", "Independent": "Independent", "DFL": "Democrat",
         "Democratic–Farmer–Labor": "Democrat", "Libertarian": "Libertarian", "Green": "Green"}
AYE = re.compile(r"\{\{\s*aye\s*\}\}", re.I)
RESULT = re.compile(r"(incumbent|new member|re-?elected|runoff|gain\.|hold\.|TBD|recount|undecided|too close)", re.I)


def wiki_page(raw: bytes) -> tuple[str, int, str]:
    """(wikitext, revision id, revision timestamp) from a MediaWiki API revisions response."""
    d = json.loads(raw)
    page = next(iter(d["query"]["pages"].values()))
    rev = page["revisions"][0]
    return rev["slots"]["main"]["*"], rev["revid"], rev["timestamp"]


def _link_name(text: str) -> tuple[str | None, str | None]:
    """'''[[Target (dab)|Label]]''' -> (label, target); '''Name''' -> (name, None)."""
    m = re.search(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", text)
    if m:
        return (m.group(2) or m.group(1)).strip(), m.group(1).strip()
    m = re.search(r"'''\s*([^'\[]+?)\s*'''", text)
    return (m.group(1).strip(), None) if m else (None, None)


def _winner(block: str) -> dict | None:
    for line in block.split("\n"):
        if AYE.search(line):
            after = AYE.split(line, 1)[1]
            name, title = _link_name(after)
            party = re.search(r"\(([^()]+)\)\s*[\d.]*%?", re.sub(r"\[\[[^\]]*\]\]", "", after))
            return {"name": name, "wikipedia": title,
                    "party": PARTY.get(party.group(1).strip(), party.group(1).strip()) if party else None}
    return None


def _clean(text: str) -> str:
    text = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", text, flags=re.S)
    text = re.sub(r"\{\{[Pp]arty shading[^}]*\}\}\s*\|?", "", text)
    text = re.sub(r"\[\[[^\]|]*\|([^\]]*)\]\]|\[\[([^\]]*)\]\]", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"<br\s*/?>", " ", text).replace("'''", "")
    text = re.sub(r"(style=\"[^\"]*\"|data-sort-value=\S+)\s*\|?", "", text)
    return re.sub(r"\s+", " ", text).strip(" |")


def house_rows(wikitext: str) -> list[dict]:
    """One dict per district row of the per-state tables: state, district code, winner (or None), result text."""
    body = wikitext[wikitext.find("\n==Alabama=="):]
    heads = list(re.finditer(r"^!(?:rowspan=\d+\s*\|)?\s*\{\{ushr\|([A-Z]{2})\|([^|}]+)\|X\}\}", body, re.M))
    out = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        block = body[m.start():end]
        block = block.split("\n|}")[0]
        result = next((_clean(l) for l in block.split("\n")
                       if RESULT.search(l) and l.startswith("|") and "Party stripe" not in l
                       and "sortname" not in l and not re.match(r"\|\s*\[\[\d{4}", l)), None)
        runoff = "Runoff" in block or "runoff" in (result or "")
        out.append({"state": m.group(1), "district": m.group(2).strip(), "winner": _winner(block), "result": result,
                    "runoff": runoff})
    return out


def senate_rows(wikitext: str) -> list[dict]:
    """Rows of the 'Special elections during the preceding Congress' and 'Elections leading to the next Congress'
    tables: state, election kind, incumbent name, winner (or None), result text."""
    out = []
    for kind, head in (("special", "=== Special elections during the preceding Congress ==="),
                       ("regular", "=== Elections leading to the next Congress ===")):
        i = wikitext.find(head)
        if i < 0:
            continue
        table = wikitext[i:].split("\n|}", 1)[0]
        for row in re.split(r"\n\|-[^\n]*\n", table)[1:]:
            m = re.match(r"\s*!\s*\[\[[^\]|]*\|([^\]]+)\]\]", row)
            if not m or m.group(1).strip() not in NAME_STATE:
                continue
            cells = [c for c in row.split("\n")[1:] if c.startswith("|")]
            inc = re.search(r"\{\{sortname\|([^|}]+)\|([^|}]+)", row) or re.search(r"\|\s*\[\[([^\]|]+)\]\]", cells[0] if cells else "")
            incumbent = f"{inc.group(1)} {inc.group(2)}" if inc and inc.lastindex == 2 else (inc.group(1) if inc else None)
            result = next((_clean(c) for c in cells[3:5] if re.search(r"(elect|retired|lost|gain|hold|runoff)", c, re.I)), None)
            out.append({"state": NAME_STATE[m.group(1).strip()], "kind": kind, "incumbent": incumbent,
                        "winner": _winner(row), "result": result})
    return out


def _norm(name: str | None) -> str:
    import unicodedata
    n = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    n = re.sub(r"\b(jr|sr|ii|iii|iv)\b\.?", "", n)
    return re.sub(r"[^a-z]", "", n)


def members_elect_rows(house_wt: tuple[str, int, str], senate_wt: tuple[str, int, str], legislators: list[dict],
                       known: set[str]) -> tuple[list[tuple], list[str]]:
    """members_elect rows from the two Wikipedia pages plus congress-legislators (to recognize sitting members)."""
    by_wiki: dict[str, dict] = {}
    senators: dict[str, list[dict]] = defaultdict(list)
    for p in legislators:
        w = p["id"].get("wikipedia")
        if w:
            by_wiki[w.replace("_", " ")] = p
            by_wiki[_norm(w)] = p   # 'Carlos A. Giménez' and 'Carlos A. Gimenez' are the same article
        t = p["terms"][-1]
        if t["type"] == "sen":
            senators[t["state"]].append(p)

    def bioguide(w: dict | None) -> str | None:
        if not w:
            return None
        title = (w.get("wikipedia") or "").replace("_", " ")
        p = by_wiki.get(title) or by_wiki.get(w.get("name") or "") or (by_wiki.get(_norm(title)) if title else None)
        return p["id"]["bioguide"] if p else None

    rows, problems = [], []
    text, revid, ts = house_wt
    as_of = ts[:10]
    for r in house_rows(text):
        st, d = r["state"], r["district"]
        fips = USPS_FIPS.get(st)
        if not fips:
            continue   # territories the atlas doesn't cover
        if st in ("DC", "PR"):
            geo, office = f"us:congressional_district:{fips}98", ("Delegate to the U.S. House" if st == "DC" else "Resident Commissioner")
        else:
            geo, office = f"us:congressional_district:{fips}{0 if d == 'AL' else int(d):02d}", "U.S. Representative"
        if geo not in known:
            problems.append(f"{st}-{d}: no district {geo}")
            continue
        w = r["winner"]
        status = "elected" if w and w["name"] else "undecided"
        result = r["result"]
        if status == "undecided" and r["runoff"] and "runoff" not in (result or "").lower():
            result = " ".join(x for x in (result, "Runoff pending.") if x)
        rows.append((f"elect:{geo.rsplit(':', 1)[1]}:house", geo, office, w["name"] if w else None,
                     w["party"] if w else None, status, TAKES_OFFICE_CONGRESS, HOUSE_TERM_END, bioguide(w), None,
                     "regular", result,
                     json.dumps({"wikipedia": w["wikipedia"]} if w and w.get("wikipedia") else {}, separators=(",", ":")),
                     "wikipedia-2026-house-elections", as_of))
    text, revid, ts = senate_wt
    as_of = ts[:10]
    for r in senate_rows(text):
        st = r["state"]
        fips = USPS_FIPS[st]
        geo = f"us:state:{fips}"
        inc = r["incumbent"]
        cands = [p for p in senators.get(st, []) if inc and any(
            _norm(x) and _norm(x) in _norm(inc) for x in p["name"].get("last", "").split())]
        if len(cands) != 1 and r["kind"] == "regular":   # an interim appointee: the state's class 2 seat holder
            cands = [p for p in senators.get(st, []) if p["terms"][-1]["end"] == TAKES_OFFICE_CONGRESS]
        if len(cands) != 1:
            problems.append(f"Senate {st}: incumbent {inc!r} matched {len(cands)} sitting senators")
        replaces = cands[0]["id"]["bioguide"] if len(cands) == 1 else None
        w = r["winner"]
        status = "elected" if w and w["name"] else "undecided"
        special = r["kind"] == "special"
        rows.append((f"elect:{st.lower()}:senate:{r['kind']}", geo, "U.S. Senator", w["name"] if w else None,
                     w["party"] if w else None, status, None if special else TAKES_OFFICE_CONGRESS,
                     SENATE_TERM_END[r["kind"]], bioguide(w), replaces, r["kind"], r["result"],
                     json.dumps({"wikipedia": w["wikipedia"]} if w and w.get("wikipedia") else {}, separators=(",", ":")),
                     "wikipedia-2026-senate-elections", as_of))
    return rows, problems


def senate_press_gallery_names(html: str) -> list[tuple[str, str]]:
    """(name, state) pairs from the Senate Press Gallery's '2027 Senators Elect' page (used as a cross-check)."""
    i = html.find("<main")
    seg = re.sub(r"<[^>]+>", "\n", html[i: html.find("</main>", i)])
    return [(m.group(1).strip(), m.group(2).strip()) for m in re.finditer(r"^\s*([A-Z][^()\n]{2,40}?)\s+\(([A-Z][a-z]+(?: [A-Z][a-z]+)?)\)\s*$", seg, re.M)
            if m.group(2).strip() in NAME_STATE]


# ---------- 3. state legislatures ----------

def term_rows(path: Path) -> list[tuple]:
    out = []
    for r in csv.DictReader(path.open(encoding="utf-8")):
        to = (r.get("takes_office") or "").strip() or None
        if to:
            date.fromisoformat(to)
        out.append((r["state"].strip(), r["chamber"].strip(), r["seats_up_2026"].strip(), to,
                    (r.get("rule_text") or "").strip() or None, (r.get("source") or "").strip() or None,
                    (r.get("source_url") or "").strip() or None, (r.get("openstates_confirmed") or "").strip() or None))
    return out


# ---------- 3b. statewide officers and state legislators elected 2026-11-03 (roster_officials) ----------

STATEWIDE_CSV = "statewide_officers.csv"
LEG_ELECT_CSV = "state_legislators_elect.csv"
LOCAL_CSV = "local_officials.csv"
CANADA_CSV = "canada_officials.csv"   # written by ingest.canada_officials
STATEWIDE_OFFICES = {"Governor": "governor", "Lieutenant Governor": "lt-governor", "Attorney General": "attorney-general",
                     "Secretary of State": "secretary-of-state"}
FIPS = {usps: fips for fips, (usps, _) in STATES.items()}


def _slug(text: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


def _iso(v: str | None) -> str | None:
    v = (v or "").strip()
    if not v:
        return None
    date.fromisoformat(v)   # raises on a malformed date: the list is fixed, not loaded half-right
    return v


def statewide_rows(path: Path) -> tuple[list[tuple], list[str]]:
    """roster_officials rows from the statewide officers list (one row per officer serving now and per 2026 winner).

    Columns: state, office, name, party, status (serving | elect | undecided | none), reelected (yes | no), term_start,
    term_end, new_term_start, new_term_end, website, contact_url, phone, source_url, result_source_url,
    inauguration_rule, checked, notes. A re-elected officer is one 'serving' row whose term runs to new_term_end."""
    rows, problems, seen = [], [], set()
    for n, r in enumerate(csv.DictReader(path.open(encoding="utf-8")), 2):
        st, office, status = r["state"].strip().upper(), r["office"].strip(), r["status"].strip().lower()
        if status == "none":
            continue
        if st not in FIPS or office not in STATEWIDE_OFFICES or status not in ("serving", "elect", "undecided"):
            problems.append(f"line {n}: {st} {office} {status}: not a state, office or status this list takes")
            continue
        name = r["name"].strip() or None
        if status != "undecided" and not name:
            problems.append(f"line {n}: {st} {office}: no name")
            continue
        start, end = _iso(r["term_start"]), _iso(r["term_end"])
        reelected = r.get("reelected", "").strip().lower() == "yes"
        if status == "serving" and reelected:
            end = _iso(r.get("new_term_end")) or end
        if status == "elect" and not start:
            problems.append(f"line {n}: {st} {office} {name}: winner with no start date")
        rid = f"us:official:statewide:{st.lower()}:{STATEWIDE_OFFICES[office]}:{_slug(name or 'undecided')}"
        if rid in seen:
            problems.append(f"line {n}: {rid} twice")
            continue
        seen.add(rid)
        status = {"elect": "elected"}.get(status, status)
        note = "Re-elected November 3, 2026." if reelected else None
        rows.append((rid, f"us:state:{FIPS[st]}", office, name, (r["party"] or "").strip() or None, status, start, end,
                     None, (r["phone"] or "").strip() or None, (r["website"] or "").strip() or None,
                     (r["contact_url"] or "").strip() or None, note, "roster-statewide-officers-2026",
                     (r["result_source_url"] or r["source_url"] or "").strip() or None, _iso(r["checked"]) or now()[:10]))
    return rows, problems


def legislator_elect_rows(path: Path, geos: list[tuple[str, str, str, str]],
                          terms: dict[tuple[str, str], str | None]) -> tuple[list[tuple], list[str]]:
    """roster_officials rows from the list of state legislators elected 2026-11-03.

    Columns: state, chamber (upper | lower | legislature), district (as the state numbers or names it), winner, party,
    status (elected | undecided | vacant), incumbent_name, winner_is_incumbent (yes | no), takes_office, source,
    source_url, source_revid_or_date, crosschecked, notes, and optionally geo_id (the atlas district, which wins over
    the district name). `geos` are the atlas's (id, level, region, name) legislative
    districts; `terms` the takes_office date per (state, chamber) from roster_terms, used when a row has none."""
    from .officials import LOWER_TITLE, _norm
    by_name = {(region, level, _norm(name)): gid for gid, level, region, name in geos}
    known = {g[0] for g in geos}
    rows, problems, count = [], [], defaultdict(int)
    for n, r in enumerate(csv.DictReader(path.open(encoding="utf-8")), 2):
        st, chamber, district = r["state"].strip().upper(), r["chamber"].strip().lower(), r["district"].strip()
        status = r["status"].strip().lower()
        if status == "vacant" or st not in FIPS:
            continue
        level = "state_house_district" if chamber == "lower" else "state_senate_district"
        d = re.sub(r"^0+(?=\d)", "", district.upper())
        gid = (r.get("geo_id") or "").strip()
        gid = gid if gid in known else by_name.get((st, level, _norm(d)))
        if not gid and re.fullmatch(r"\d{1,3}[A-Z]?", d):
            cand = f"us:{level}:{FIPS[st]}{d.zfill(3)}"
            gid = cand if cand in known else None
        if not gid:
            problems.append(f"line {n}: {st} {chamber} {district!r}: no such district in the atlas")
            continue
        name = r["winner"].strip() or None
        if status not in ("elected", "undecided") or (status == "elected" and not name):
            problems.append(f"line {n}: {st} {chamber} {district}: status {status!r} with winner {name!r}")
            continue
        count[gid] += 1
        takes = _iso(r.get("takes_office")) or terms.get((st, chamber)) or terms.get((st, "legislature"))
        office = "State Senator" if level == "state_senate_district" else LOWER_TITLE.get(st, "State Representative")
        as_of = re.search(r"\d{4}-\d{2}-\d{2}", r.get("source_revid_or_date") or "")
        rows.append((f"us:official:elect:{st.lower()}:{chamber}:{_slug(district)}:{count[gid]}", gid, office,
                     name if status == "elected" else None, (r["party"] or "").strip() or None, status, takes, None,
                     1 if (r.get("winner_is_incumbent") or "").strip().lower() == "yes" else 0, None, None, None, None,
                     "roster-state-legislators-elect-2026", (r["source_url"] or "").strip() or None,
                     as_of.group(0) if as_of else now()[:10]))
    return rows, problems


def local_official_rows(path: Path, known: set[str], source_id: str = "roster-local-officials-2026",
                        prefix: str = "us:official:local") -> tuple[list[tuple], list[str]]:
    """roster_officials rows from the local corrections list (or the Canadian list, whose rows name their source in
    a source_id column).

    Columns: geo_id (the atlas place, county, council or county board district), office, name, party, status
    (serving | elect), term_start, term_end, website, contact_url, phone, source_url, checked, notes. A row replaces
    everyone on file for the same office in that geography, so list every member of an at-large body."""
    rows, problems, seen = [], [], set()
    for n, r in enumerate(csv.DictReader(path.open(encoding="utf-8")), 2):
        gid, office, status = r["geo_id"].strip(), r["office"].strip(), r["status"].strip().lower()
        name = r["name"].strip()
        if gid not in known:
            problems.append(f"line {n}: {gid}: not a geography in the atlas")
            continue
        if gid.startswith(("us:state:", "us:state_senate_district:", "us:state_house_district:")):
            problems.append(f"line {n}: {gid}: state offices go in the statewide or legislators list")
            continue
        if not office or not name or status not in ("serving", "elect"):
            problems.append(f"line {n}: {gid}: needs an office, a name and status serving or elect")
            continue
        start, end = _iso(r.get("term_start")), _iso(r.get("term_end"))
        if status == "elect" and not start:
            problems.append(f"line {n}: {gid} {name}: winner with no start date")
        pre = "ca:official:local" if gid.startswith("ca:") and prefix.startswith("us:") else prefix
        rid = f"{pre}:{_slug(gid)}:{_slug(office)}:{_slug(name)}"
        if rid in seen:
            problems.append(f"line {n}: {rid} twice")
            continue
        seen.add(rid)
        rows.append((rid, gid, office, name, (r.get("party") or "").strip() or None,
                     {"elect": "elected"}.get(status, status), start, end, None, (r.get("phone") or "").strip() or None,
                     (r.get("website") or "").strip() or None, (r.get("contact_url") or "").strip() or None,
                     (r.get("notes_public") or "").strip() or None, (r.get("source_id") or "").strip() or source_id,
                     (r.get("source_url") or "").strip() or None, _iso(r.get("checked")) or now()[:10]))
    return rows, problems


def load_officials(conn: sqlite3.Connection, geo_conn: sqlite3.Connection | None = None,
                   inputs: Path | None = None) -> tuple[int, list[str]]:
    """(Re)load roster_officials in `conn` from the two lists in roster_inputs/ (a list not there is skipped), with
    their sources. `geo_conn`: the atlas whose districts the legislators are keyed to (default `conn`)."""
    inputs = inputs or INPUTS
    geo_conn = geo_conn or conn
    conn.execute("DROP TABLE IF EXISTS roster_officials")
    _ensure(conn)
    rows, problems = [], []
    if (inputs / STATEWIDE_CSV).is_file():
        r, p = statewide_rows(inputs / STATEWIDE_CSV)
        rows += r
        problems += p
        _source(conn, "roster-statewide-officers-2026", len(r), fetched=max((x[15] for x in r), default=None))
    if (inputs / LEG_ELECT_CSV).is_file():
        geos = geo_conn.execute("SELECT id, level, region, name FROM geographies WHERE level IN "
                                "('state_senate_district', 'state_house_district')").fetchall()
        terms = {(r[0], r[1]): r[2] for r in conn.execute("SELECT region, chamber, takes_office FROM roster_terms")}
        r, p = legislator_elect_rows(inputs / LEG_ELECT_CSV, [tuple(g) for g in geos], terms)
        rows += r
        problems += p
        _source(conn, "roster-state-legislators-elect-2026", len(r), fetched=max((x[15] for x in r), default=None))
    if (inputs / LOCAL_CSV).is_file():
        known = {g for (g,) in geo_conn.execute("SELECT id FROM geographies")}
        r, p = local_official_rows(inputs / LOCAL_CSV, known)
        rows += r
        problems += p
        _source(conn, "roster-local-officials-2026", len(r), fetched=max((x[15] for x in r), default=None))
    if (inputs / CANADA_CSV).is_file():
        known = {g for (g,) in geo_conn.execute("SELECT id FROM geographies WHERE id LIKE 'ca:%'")}
        r, p = local_official_rows(inputs / CANADA_CSV, known, prefix="ca:official")
        problems += p + [f"{CANADA_CSV}: source {sid} is not described in SOURCES"
                         for sid in sorted({x[13] for x in r} - SOURCES.keys())]
        r = [x for x in r if x[13] in SOURCES]
        rows += r
        for sid in sorted({x[13] for x in r}):
            mine = [x for x in r if x[13] == sid]
            _source(conn, sid, len(mine), fetched=max(x[15] for x in mine))
    conn.executemany(f"INSERT INTO roster_officials VALUES ({','.join('?' * 16)})", rows)
    conn.commit()
    return len(rows), problems


# ---------- 4. local councils and county boards ----------

COUNCIL_WORDS = re.compile(r"council|commission|board|supervisor|alder|selectmen|assembly|legislat|freeholder", re.I)


def _key(name: str) -> str:
    n = re.sub(r"\b(city|town|village|borough|township|county|parish|municipality|consolidated government|"
               r"metropolitan government|unified government|urban county)\b", " ", name.lower())
    n = n.replace("saint", "st").replace("st.", "st")
    return re.sub(r"[^a-z]", "", n)


def local_rows(conn: sqlite3.Connection, places_csv: Path, rules_csv: Path) -> list[tuple]:
    """Cities and counties whose council or county board members on file may have changed on 2026-11-03."""
    bodies = conn.execute(
        """SELECT g.parent_id, p.level, p.region, p.name, p.population, COUNT(o.id),
                  MAX(substr(o.note, instr(o.note, 'read 20') + 5, 10))
           FROM geographies g JOIN geographies p ON p.id = g.parent_id JOIN officials o ON o.geo_id = g.id
           WHERE g.level IN ('council_district', 'county_district') GROUP BY g.parent_id""").fetchall()
    rules = {(r["state"], r["body"]): r for r in csv.DictReader(rules_csv.open(encoding="utf-8"))}
    listed: dict[tuple[str, str, str], dict] = {}
    for r in csv.DictReader(places_csv.open(encoding="utf-8")):
        if r.get("election_date") != "2026-11-03" or not COUNCIL_WORDS.search(r.get("offices") or ""):
            continue   # a mayor-only or sheriff-only listing says nothing about the council
        kind = "county" if r["kind"] == "county" else "city"
        listed[(r["state"], kind, _key(r["name"]))] = r
    out = []
    for parent, plevel, region, name, pop, n, reviewed in bodies:
        kind = "county" if plevel == "county" else "city"
        body = "county_board" if kind == "county" else "city_council"
        reviewed = reviewed if reviewed and re.fullmatch(r"\d{4}-\d{2}-\d{2}", reviewed) else None
        hit = listed.get((region, kind, _key(name)))
        rule = rules.get((region, body))
        if hit:
            reason, src, url = "listed", hit["source"].split(" [")[0][:300], hit["source_url"].split()[0]
        elif rule and rule["held_2026_11_03"] in ("yes", "some"):
            reason = "state law" if rule["held_2026_11_03"] == "yes" else "state law, some"
            src, url = rule["source"], rule["source_url"]
        else:
            continue
        out.append((parent, region, name, pop, body, reason, "2026-11-03",
                    (rule["takes_office_rule"] if rule else None) or None, n, reviewed, src, url))
    return out


# ---------- build, export, apply ----------

def _ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _source(conn: sqlite3.Connection, sid: str, rows: int, sha: str | None = None, vintage: str | None = None,
            fetched: str | None = None) -> None:
    s = {**SOURCES[sid]}
    if vintage:
        s["vintage"] = vintage
    if conn.execute("SELECT COUNT(*) FROM pragma_index_list('sources')").fetchone()[0] == 0:
        conn.execute("DELETE FROM sources WHERE id = ?", (sid,))   # a patch file's copy of the table has no key
    conn.execute(
        """INSERT INTO sources (id, name, publisher, url, license, license_url, attribution, vintage,
                                refresh_interval_days, fetched_at, checked_at, content_sha256, row_count, notes)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT DO UPDATE SET name=excluded.name, publisher=excluded.publisher, url=excluded.url,
             license=excluded.license, license_url=excluded.license_url, attribution=excluded.attribution,
             vintage=excluded.vintage, refresh_interval_days=excluded.refresh_interval_days,
             fetched_at=excluded.fetched_at, checked_at=excluded.checked_at, content_sha256=excluded.content_sha256,
             row_count=excluded.row_count, notes=excluded.notes""",
        (sid, s["name"], s["publisher"], s["url"], s["license"], s.get("license_url"), s.get("attribution"),
         s["vintage"], s["refresh_interval_days"], fetched or now(), now(), sha, rows, s.get("notes")))


INPUTS = Path(__file__).parent / "roster_inputs"   # compiled lists with their sources, kept in the repository
LEGISLATORS = "https://unitedstates.github.io/congress-legislators/legislators-current.json"


def _download(cache: Path) -> tuple[bytes, bytes, bytes]:
    """The two Wikipedia result pages (API JSON, one revision each) and congress-legislators, cached for a day."""
    from .common import fetch
    rel = cache.relative_to(CACHE) if cache.is_relative_to(CACHE) else None
    name = (lambda n: f"{rel}/{n}") if rel is not None else (lambda n: n)
    if rel is None:   # a cache outside data/cache: read what is there
        return tuple((cache / n).read_bytes() for n in ("wp-house-2026.json", "wp-senate-2026.json", "legislators-current.json"))
    cache.mkdir(parents=True, exist_ok=True)
    house = fetch(WP_API.format(title="2026_United_States_House_of_Representatives_elections"),
                  cache_name=name("wp-house-2026.json"), max_age_days=1)
    senate = fetch(WP_API.format(title="2026_United_States_Senate_elections"), cache_name=name("wp-senate-2026.json"),
                   max_age_days=1)
    legislators = fetch(LEGISLATORS, cache_name=name("legislators-current.json"), max_age_days=1)
    return house, senate, legislators


def build(conn: sqlite3.Connection, bef_cache: Path, cache: Path = ROSTER_CACHE, skip_districts: bool = False) -> dict:
    import hashlib
    for table in ("members_elect", "roster_terms", "roster_local"):   # rebuilt whole: take any newer columns
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    _ensure(conn)
    counts = {}
    if not skip_districts:
        rows = district_changes(conn, bef_cache)
        conn.execute("DELETE FROM roster_districts")
        conn.executemany("INSERT INTO roster_districts VALUES (?,?,?,?,?,?,?,?,?)", rows)
        _source(conn, "us-census-bef-plan-changes", len(rows))
        counts["roster_districts"] = len(rows)
    known = {r[0] for r in conn.execute("SELECT id FROM geographies WHERE level IN ('state', 'congressional_district') "
                                        "AND country = 'US'")}
    house_raw, senate_raw, leg_raw = _download(cache)
    house, senate = wiki_page(house_raw), wiki_page(senate_raw)
    legislators = json.loads(leg_raw)
    rows, problems = members_elect_rows(house, senate, legislators, known)
    conn.execute("DELETE FROM members_elect")
    conn.executemany("INSERT INTO members_elect VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    _source(conn, "wikipedia-2026-house-elections", sum(r[1].startswith("us:cong") for r in rows),
            hashlib.sha256(house_raw).hexdigest(), f"revision {house[1]} ({house[2]})", house[2])
    _source(conn, "wikipedia-2026-senate-elections", sum(r[1].startswith("us:state") for r in rows),
            hashlib.sha256(senate_raw).hexdigest(), f"revision {senate[1]} ({senate[2]})", senate[2])
    counts["members_elect"] = len(rows)
    for p in problems:
        print("  members-elect:", p)
    terms = term_rows(INPUTS / "state_legislature_terms.csv")
    conn.execute("DELETE FROM roster_terms")
    conn.executemany("INSERT INTO roster_terms VALUES (?,?,?,?,?,?,?,?)", terms)
    _source(conn, "roster-state-legislature-terms", len(terms))
    counts["roster_terms"] = len(terms)
    local = local_rows(conn, INPUTS / "local_places_with_elections.csv", INPUTS / "local_state_rules.csv")
    conn.execute("DELETE FROM roster_local")
    conn.executemany("INSERT INTO roster_local VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", local)
    _source(conn, "roster-local-elections-2026", len(local))
    counts["roster_local"] = len(local)
    conn.commit()
    counts["roster_officials"], problems = load_officials(conn)
    for p in problems:
        print("  roster officials:", p)
    return counts


def export(conn: sqlite3.Connection, out: Path | str) -> dict[str, int]:
    """Write the roster tables (and their sources) to a new patch file."""
    out = Path(out)
    out.unlink(missing_ok=True)
    conn.execute("ATTACH DATABASE ? AS patch", (str(out),))
    counts = {}
    try:
        for t in TABLES:
            conn.execute(f"CREATE TABLE patch.{t} AS SELECT * FROM main.{t}")
            counts[t] = conn.execute(f"SELECT COUNT(*) FROM patch.{t}").fetchone()[0]
        conn.execute(f"CREATE TABLE patch.sources AS SELECT * FROM main.sources WHERE id IN "
                     f"({','.join('?' * len(SOURCES))})", list(SOURCES))
        conn.execute("CREATE TABLE patch.meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO patch.meta VALUES ('made_at', ?)", (now(),))
        conn.commit()
    finally:
        conn.execute("DETACH DATABASE patch")
    return counts


def apply(db_path: Path | str, patch_path: Path | str) -> dict[str, int]:
    """Replace the atlas's roster tables with the patch's. One transaction; raises (and changes nothing) on error."""
    conn = connect(db_path)
    conn.execute("ATTACH DATABASE ? AS patch", (str(patch_path),))
    counts = {}
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM patch.sqlite_master WHERE type = 'table'")}
        missing = set(TABLES) - have - OPTIONAL
        if missing:
            raise RuntimeError(f"not a roster patch (no {', '.join(sorted(missing))})")
        conn.execute("BEGIN IMMEDIATE")
        for t in TABLES:
            conn.execute(f"DROP TABLE IF EXISTS main.{t}")
        for stmt in SCHEMA.split(";\n"):
            if stmt.strip():
                conn.execute(stmt)
        for t in TABLES:
            if t not in have:
                continue
            cols = ", ".join(r[1] for r in conn.execute(f"PRAGMA patch.table_info({t})")
                             if r[1] in {c[1] for c in conn.execute(f"PRAGMA main.table_info({t})")})
            conn.execute(f"INSERT INTO main.{t} ({cols}) SELECT {cols} FROM patch.{t}")
            counts[t] = conn.execute(f"SELECT COUNT(*) FROM main.{t}").fetchone()[0]
        cols = [r[1] for r in conn.execute("PRAGMA patch.table_info(sources)")]
        sets = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "id")
        conn.execute(f"INSERT INTO main.sources ({', '.join(cols)}) SELECT {', '.join(cols)} FROM patch.sources "
                     f"WHERE true ON CONFLICT(id) DO UPDATE SET {sets}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("DETACH DATABASE patch")
        conn.close()
    return counts


def apply_pending(db_path: Path | str = DB_PATH) -> dict[str, int] | None:
    """Apply `atlas.rosters.db` if it sits beside the atlas, then move it aside. Never raises."""
    patch = Path(db_path).parent / NAME
    if not patch.is_file():
        return None
    try:
        counts = apply(db_path, patch)
    except Exception as e:
        print(f"roster patch NOT applied: {type(e).__name__}: {e}", flush=True)
        try:
            patch.replace(patch.with_name("atlas.rosters.failed.db"))
        except OSError:
            pass
        return None
    patch.replace(patch.with_name("atlas.rosters.applied.db"))
    print("roster patch applied: " + ", ".join(f"{n:,} {t}" for t, n in counts.items()), flush=True)
    return counts


def recheck_csv(conn: sqlite3.Connection, out: Path) -> int:
    """The cities and counties to re-check, largest first (for the next research wave)."""
    rows = conn.execute("SELECT geo_id, region, name, body, population, members, reviewed, reason, takes_office_rule, "
                        "source_url FROM roster_local ORDER BY population DESC").fetchall()
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["geo_id", "state", "name", "body", "population_2020_or_latest", "members_on_file",
                    "reviewed", "why_flagged", "takes_office_rule", "source_url"])
        w.writerows([tuple(r) for r in rows])
    return len(rows)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["build"]:
        bef = Path(args[args.index("--bef-cache") + 1]) if "--bef-cache" in args else CACHE
        print(build(connect(), bef, skip_districts="--skip-districts" in args))
    elif len(args) == 2 and args[0] == "export":
        c = export(connect(), args[1])
        print(f"wrote {args[1]} ({Path(args[1]).stat().st_size / 1e6:.2f} MB): " + ", ".join(f"{n:,} {t}" for t, n in c.items()))
    elif len(args) == 2 and args[0] == "recheck":
        print(recheck_csv(connect(), Path(args[1])), "rows")
    elif len(args) == 2 and args[0] == "apply":
        print(apply(DB_PATH, args[1]))
    elif args[:1] == ["officials"] and len(args) in (2, 4):
        # Reload roster_officials into a roster patch (or an atlas) from roster_inputs/, keying legislators to the
        # districts of --atlas (default: the file itself), e.g. officials data/atlas.rosters.db --atlas data/atlas.db
        target = sqlite3.connect(args[1])
        geo = sqlite3.connect(f"file:{args[3]}?mode=ro", uri=True) if len(args) == 4 and args[2] == "--atlas" else None
        n, problems = load_officials(target, geo)
        target.execute("INSERT OR REPLACE INTO meta VALUES ('made_at', ?)", (now(),)) if target.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'meta'").fetchone() else None
        target.commit()
        for p in problems:
            print("  problem:", p)
        print(f"{n} roster officials loaded into {args[1]}")
    else:
        sys.exit("usage: python -m election_atlas.ingest.rosters build [--bef-cache DIR] [--skip-districts] | "
                 "export <out.db> | recheck <out.csv> | apply <patch.db> | officials <patch.db> [--atlas <atlas.db>]")
