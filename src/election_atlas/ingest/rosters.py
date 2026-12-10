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
"""
TABLES = ("roster_districts", "members_elect", "roster_terms", "roster_local")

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
    conn.execute(
        """INSERT INTO sources (id, name, publisher, url, license, license_url, attribution, vintage,
                                refresh_interval_days, fetched_at, checked_at, content_sha256, row_count, notes)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name, publisher=excluded.publisher, url=excluded.url,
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
        missing = set(TABLES) - have
        if missing:
            raise RuntimeError(f"not a roster patch (no {', '.join(sorted(missing))})")
        conn.execute("BEGIN IMMEDIATE")
        for t in TABLES:
            conn.execute(f"DROP TABLE IF EXISTS main.{t}")
        for stmt in SCHEMA.split(";\n"):
            if stmt.strip():
                conn.execute(stmt)
        for t in TABLES:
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
    else:
        sys.exit("usage: python -m election_atlas.ingest.rosters build [--bef-cache DIR] [--skip-districts] | "
                 "export <out.db> | recheck <out.csv> | apply <patch.db>")
