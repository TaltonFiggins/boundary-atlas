"""Contact details, committees, term ends and campaign-finance totals for elected officials, in a separate SQLite file.

    uv run --with pyyaml python -m election_atlas.ingest.official_details [--use-cached] [--out PATH]

(PyYAML is read with `yaml.safe_load` only; it is not a dependency of the server, only of this loader.)

Sources, all public data used as published, never scraped from house.gov, senate.gov or any legislature's site:

* unitedstates/congress-legislators (CC0 1.0): legislators-current.yaml (Washington office, party, term end, state
  rank, contact form), legislators-district-offices.yaml, legislators-social-media.yaml, committees-current.yaml
  and committee-membership-current.yaml.
* openstates/people (CC0 1.0 for the people data): data/<state>/legislature/*.yml (offices, email, links, party) and
  data/<state>/committees/*.yml (memberships).
* fec.gov bulk "all candidates" summary files weball26.zip and weball24.zip: total receipts, total disbursements, cash
  on hand and coverage end date, joined on the FEC candidate id congress-legislators records.

Rules applied to what is kept
* Only office details are loaded. Open States offices classed `home` (and the unlabelled `primary`) are left out, and
  an email at a free webmail or consumer ISP domain (gmail.com, yahoo.com, comcast.net...) is treated as personal
  and left out. Nothing else in these files is marked personal or home, so nothing else is filtered.
* FEC contributor information is never loaded. 52 U.S.C. 30111(a)(4) forbids using contributor information from FEC
  reports for commercial purposes or solicitation. Only the candidate-level totals above are read, from the
  candidate summary file; the itemised-contributions files are never downloaded, and `parse_weball` refuses any file
  that is not exactly the 30-column candidate summary layout (see CONTRIBUTOR_COLUMNS).

Everything is keyed to the person's identifier already stored in the atlas's `officials.id`
(`us:official:bioguide:<id>`, `us:official:openstates:<uuid>`), never to the district, so details follow the person
when the 120th Congress is seated on January 3, 2027. The date each source file was fetched is in `official_sources`.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tarfile
import urllib.parse
import urllib.request
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

from election_atlas.db import DB_PATH, ROOT

UA = "boundary-atlas/0.1 (+https://boundarymcp.com/)"
FOLDER = ROOT / "data" / "official-details"

CL_BASE = "https://raw.githubusercontent.com/unitedstates/congress-legislators/main/"
CL_FILES = {
    "legislators-current": "legislators-current.yaml",
    "legislators-district-offices": "legislators-district-offices.yaml",
    "legislators-social-media": "legislators-social-media.yaml",
    "committees-current": "committees-current.yaml",
    "committee-membership-current": "committee-membership-current.yaml",
}
OS_URL = "https://codeload.github.com/openstates/people/tar.gz/refs/heads/main"
FEC_CYCLES = (2026, 2024)
FEC_URL = "https://www.fec.gov/files/bulk-downloads/{year}/weball{yy}.zip"
ALLOWED_URL = re.compile(
    r"^https://(raw\.githubusercontent\.com/unitedstates/congress-legislators/"
    r"|codeload\.github\.com/openstates/people/"
    r"|www\.fec\.gov/files/bulk-downloads/20\d\d/weball\d\d\.zip$)")
MAX_BYTES = 120_000_000

LICENCES = {
    "congress-legislators": ("CC0 1.0 Universal (public domain dedication)",
                             "https://github.com/unitedstates/congress-legislators/blob/main/LICENSE"),
    "openstates-people": ("CC0 1.0 Universal (public domain dedication)", "https://github.com/openstates/people"),
    "fec": ("U.S. government data; candidate summary totals only (contributor information is not loaded)",
            "https://www.fec.gov/campaign-finance-data/all-candidates-file-description/"),
}
FEC_NOTE = ("Candidate summary totals as filed with the FEC through the coverage end date. Total receipts include "
            "transfers from the candidate's other authorized committees, so they can overstate new money raised. "
            "Totals only: no contributor information is held.")

SCHEMA = """
CREATE TABLE IF NOT EXISTS official_sources (
    key         TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    licence     TEXT,
    licence_url TEXT,
    fetched_at  TEXT NOT NULL,   -- when the file was downloaded (UTC, ISO 8601)
    sha256      TEXT,
    bytes       INTEGER,
    rows        INTEGER
);
CREATE TABLE IF NOT EXISTS official_profile (
    official_id  TEXT PRIMARY KEY,   -- the atlas's officials.id
    chamber      TEXT,
    party        TEXT,
    district     TEXT,
    term_start   TEXT,
    term_end     TEXT,
    state_rank   TEXT,               -- senators: 'senior' | 'junior'
    senate_class INTEGER,
    website      TEXT,
    contact_form TEXT,
    email        TEXT,
    source_key   TEXT NOT NULL REFERENCES official_sources(key)
);
CREATE TABLE IF NOT EXISTS official_offices (
    official_id TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    kind        TEXT NOT NULL,       -- washington | capitol | district | capitol_mail | district_mail
    address     TEXT,
    phone       TEXT,
    fax         TEXT,
    hours       TEXT,
    latitude    REAL,
    longitude   REAL,
    source_key  TEXT NOT NULL REFERENCES official_sources(key),
    PRIMARY KEY (official_id, seq)
);
CREATE TABLE IF NOT EXISTS official_links (
    official_id TEXT NOT NULL,
    kind        TEXT NOT NULL,       -- 'social:twitter', 'social:facebook', ..., 'link'
    value       TEXT NOT NULL,       -- a handle or a URL as published
    url         TEXT,
    source_key  TEXT NOT NULL REFERENCES official_sources(key),
    PRIMARY KEY (official_id, kind, value)
);
CREATE TABLE IF NOT EXISTS official_committees (
    official_id         TEXT NOT NULL,
    committee_id        TEXT NOT NULL,
    committee           TEXT NOT NULL,
    parent_committee_id TEXT,
    parent_committee    TEXT,
    chamber             TEXT,
    role                TEXT,
    rank                INTEGER,
    side                TEXT,         -- Congress: 'majority' | 'minority'
    source_key          TEXT NOT NULL REFERENCES official_sources(key),
    PRIMARY KEY (official_id, committee_id)
);
CREATE TABLE IF NOT EXISTS official_finance (
    official_id         TEXT NOT NULL,
    cycle               INTEGER NOT NULL,
    fec_candidate_id    TEXT NOT NULL,
    total_receipts      REAL,
    total_disbursements REAL,
    cash_on_hand        REAL,
    coverage_end        TEXT,
    source_key          TEXT NOT NULL REFERENCES official_sources(key),
    PRIMARY KEY (official_id, cycle, fec_candidate_id)
);
"""
TABLES = ("official_sources", "official_profile", "official_offices", "official_links", "official_committees",
          "official_finance")

# ---------------------------------------------------------------- personal-contact rules

PERSONAL_EMAIL_DOMAINS = re.compile(
    r"(^|\.)(gmail|googlemail|yahoo|ymail|aol|hotmail|outlook|live|msn|icloud|me|mac|comcast|att|sbcglobal|bellsouth|"
    r"verizon|cox|charter|earthlink|protonmail|proton|mail)\.(com|net|me)$", re.I)
OFFICE_KINDS = {"capitol": "capitol", "district": "district", "capitol-mail": "capitol_mail",
                "district-mail": "district_mail"}   # `home` and `primary` are deliberately absent


def is_personal_email(email: str) -> bool:
    return bool(PERSONAL_EMAIL_DOMAINS.search(email.rsplit("@", 1)[-1].strip()))


def _iso(v) -> str | None:
    if v is None or v == "":
        return None
    return v.isoformat() if isinstance(v, (date, datetime)) else str(v)


def _s(v) -> str | None:
    v = None if v is None else str(v).strip()
    return v or None


def _yaml(data: bytes):
    import yaml   # PyYAML, safe loader only: files are untrusted data
    return yaml.load(data, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


# ---------------------------------------------------------------- Congress (congress-legislators)

SOCIAL_URLS = {"twitter": "https://x.com/{}", "facebook": "https://www.facebook.com/{}",
               "instagram": "https://www.instagram.com/{}", "youtube": "https://www.youtube.com/{}",
               "bluesky": "https://bsky.app/profile/{}", "threads": "https://www.threads.net/@{}",
               "tiktok": "https://www.tiktok.com/@{}"}


def congress_profiles(legislators: list[dict]) -> tuple[list[dict], list[dict]]:
    """(profiles, washington offices) of the members in legislators-current.yaml, from each one's latest term."""
    profiles, offices = [], []
    for p in legislators:
        t = p["terms"][-1]
        oid = f"us:official:bioguide:{p['id']['bioguide']}"
        profiles.append({"official_id": oid, "chamber": "senate" if t["type"] == "sen" else "house",
                         "party": _s(t.get("party")), "district": _s(t.get("district")),
                         "term_start": _iso(t.get("start")), "term_end": _iso(t.get("end")),
                         "state_rank": _s(t.get("state_rank")), "senate_class": t.get("class"),
                         "website": _s(t.get("url")), "contact_form": _s(t.get("contact_form")), "email": None})
        if t.get("address") or t.get("phone"):
            offices.append({"official_id": oid, "kind": "washington", "address": _s(t.get("address")),
                            "phone": _s(t.get("phone")), "fax": _s(t.get("fax")), "hours": None,
                            "latitude": None, "longitude": None})
    return profiles, offices


def _district_address(o: dict) -> str | None:
    parts = [_s(o.get("building")), _s(o.get("address")), _s(o.get("suite"))]
    line = ", ".join(x for x in parts if x)
    tail = " ".join(x for x in (_s(o.get("state")), _s(o.get("zip"))) if x)
    city = _s(o.get("city"))
    return ", ".join(x for x in (line, city, tail) if x) or None


def congress_district_offices(rows: list[dict]) -> list[dict]:
    out = []
    for p in rows:
        bio = (p.get("id") or {}).get("bioguide")
        if not bio:
            continue
        for o in p.get("offices") or []:
            out.append({"official_id": f"us:official:bioguide:{bio}", "kind": "district",
                        "address": _district_address(o), "phone": _s(o.get("phone")), "fax": _s(o.get("fax")),
                        "hours": _s(o.get("hours")),
                        "latitude": o.get("latitude"), "longitude": o.get("longitude")})
    return out


def congress_social(rows: list[dict]) -> list[dict]:
    out = []
    for p in rows:
        bio = (p.get("id") or {}).get("bioguide")
        for net, handle in (p.get("social") or {}).items():
            if not bio or net.endswith("_id") or handle in (None, ""):
                continue   # numeric account ids are not useful to people
            h = str(handle).strip()
            tmpl = SOCIAL_URLS.get(net)
            out.append({"official_id": f"us:official:bioguide:{bio}", "kind": f"social:{net}", "value": h,
                        "url": h if h.startswith("http") else (tmpl.format(h.lstrip("@")) if tmpl else None)})
    return out


def congress_committees(committees: list[dict], membership: dict[str, list[dict]]) -> list[dict]:
    """Memberships with committee and subcommittee names (subcommittee id = parent thomas_id + two digits)."""
    names: dict[str, tuple[str, str | None, str]] = {}
    for c in committees:
        cid = c["thomas_id"]
        names[cid] = (c["name"], None, c["type"])
        for s in c.get("subcommittees") or []:
            names[cid + s["thomas_id"]] = (s["name"], cid, c["type"])
    out = []
    for cid, members in membership.items():
        if cid not in names:
            continue
        name, parent, ctype = names[cid]
        for m in members:
            out.append({"official_id": f"us:official:bioguide:{m['bioguide']}", "committee_id": cid,
                        "committee": name, "parent_committee_id": parent,
                        "parent_committee": names[parent][0] if parent else None, "chamber": ctype,
                        "role": _s(m.get("title")), "rank": m.get("rank"), "side": _s(m.get("party"))})
    return out


# ---------------------------------------------------------------- State legislators (Open States)

def openstates_person(d: dict) -> tuple[dict, list[dict], list[dict]] | None:
    """(profile, offices, links) for one Open States person file, or None for a file with no legislative seat."""
    seats = [r for r in d.get("roles") or [] if r.get("type") in ("upper", "lower", "legislature")]
    if not seats:
        return None
    role = max(seats, key=lambda r: _iso(r.get("start_date")) or "")
    oid = "us:official:" + str(d["id"]).replace("ocd-person/", "openstates:")
    parties = d.get("party") or []
    live = [x for x in parties if not x.get("end_date")] or parties
    email = _s(d.get("email"))
    links = []
    for x in d.get("links") or []:
        u = _s(x.get("url"))
        if u and u.startswith("http"):
            links.append({"official_id": oid, "kind": "link", "value": u, "url": u})
    for net, handle in (d.get("ids") or {}).items():
        if net in SOCIAL_URLS and handle:
            h = str(handle).strip().lstrip("@")
            links.append({"official_id": oid, "kind": f"social:{net}", "value": h, "url": SOCIAL_URLS[net].format(h)})
    offices = []
    for o in d.get("offices") or []:
        kind = OFFICE_KINDS.get(o.get("classification"))
        if not kind:
            continue   # `home`, `primary` and anything unlabelled stay out
        if not (_s(o.get("address")) or _s(o.get("voice"))):
            continue
        offices.append({"official_id": oid, "kind": kind, "address": _s(o.get("address")),
                        "phone": _s(o.get("voice")), "fax": _s(o.get("fax")), "hours": None,
                        "latitude": None, "longitude": None})
    profile = {"official_id": oid, "chamber": {"upper": "senate", "lower": "house"}.get(role["type"], "legislature"),
               "party": _s(live[-1].get("name")) if live else None, "district": _s(role.get("district")),
               "term_start": _iso(role.get("start_date")), "term_end": _iso(role.get("end_date")),
               "state_rank": None, "senate_class": None, "website": None, "contact_form": None,
               "email": email if email and not is_personal_email(email) else None}
    return profile, offices, links


def openstates_committees(com: dict, state: str) -> list[dict]:
    """Memberships from one Open States committee file; members without a person_id cannot be keyed and are skipped."""
    parent = com.get("parent")
    out = []
    for m in com.get("members") or []:
        pid = _s(m.get("person_id"))
        if not pid:
            continue
        out.append({"official_id": "us:official:" + pid.replace("ocd-person/", "openstates:"),
                    "committee_id": com["id"], "committee": _s(com.get("name")) or "", "parent_committee_id": _s(parent),
                    "parent_committee": None,
                    "chamber": {"upper": "senate", "lower": "house"}.get(_s(com.get("chamber")) or "", _s(com.get("chamber"))),
                    "role": _s(m.get("role")) if _s(m.get("role")) != "member" else None, "rank": None, "side": None})
    return out


def openstates_from_tarball(raw: bytes) -> dict:
    """Read the people tarball in memory (nothing is extracted to disk): persons, offices, links, committees."""
    persons, offices, links, coms = [], [], [], []
    names: dict[str, str] = {}
    skipped = {"no_seat": 0, "committee_members_without_person_id": 0}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
        for m in tf:
            if not m.isfile() or not m.name.endswith(".yml"):
                continue
            parts = m.name.split("/")   # people-main/data/<st>/<kind>/<file>.yml
            if len(parts) != 5 or parts[1] != "data" or parts[2] in ("us",) or parts[3] not in ("legislature", "committees"):
                continue
            d = _yaml(tf.extractfile(m).read())
            if not isinstance(d, dict):
                continue
            if parts[3] == "legislature":
                got = openstates_person(d)
                if not got:
                    skipped["no_seat"] += 1
                    continue
                persons.append(got[0]); offices += got[1]; links += got[2]
            else:
                names[d["id"]] = _s(d.get("name")) or ""
                skipped["committee_members_without_person_id"] += sum(1 for x in d.get("members") or [] if not x.get("person_id"))
                coms += openstates_committees(d, parts[2])
    for c in coms:
        if c["parent_committee_id"]:
            c["parent_committee"] = names.get(c["parent_committee_id"])
    return {"persons": persons, "offices": offices, "links": links, "committees": coms, "skipped": skipped}


# ---------------------------------------------------------------- FEC candidate summary

WEBALL_COLUMNS = ("CAND_ID", "CAND_NAME", "CAND_ICI", "PTY_CD", "CAND_PTY_AFFILIATION", "TTL_RECEIPTS",
                  "TRANS_FROM_AUTH", "TTL_DISB", "TRANS_TO_AUTH", "COH_BOP", "COH_COP", "CAND_CONTRIB", "CAND_LOANS",
                  "OTHER_LOANS", "CAND_LOAN_REPAY", "OTHER_LOAN_REPAY", "DEBTS_OWED_BY", "TTL_INDIV_CONTRIB",
                  "CAND_OFFICE_ST", "CAND_OFFICE_DISTRICT", "SPEC_ELECTION", "PRIM_ELECTION", "RUN_ELECTION",
                  "GEN_ELECTION", "GEN_ELECTION_PERCENT", "OTHER_POL_CMTE_CONTRIB", "POL_PTY_CONTRIB", "CVG_END_DT",
                  "INDIV_REFUNDS", "CMTE_REFUNDS")
# Column names of the itemised files (individual contributions, committee-to-candidate...): never accepted.
CONTRIBUTOR_COLUMNS = frozenset({"NAME", "CITY", "STATE", "ZIP_CODE", "EMPLOYER", "OCCUPATION", "TRANSACTION_AMT",
                                 "TRANSACTION_DT", "TRANSACTION_TP", "SUB_ID", "FILE_NUM", "MEMO_TEXT", "OTHER_ID",
                                 "ENTITY_TP", "IMAGE_NUM", "CMTE_ID", "TRAN_ID", "CONTRIBUTOR", "CONTRIBUTOR_NAME"})
CAND_ID = re.compile(r"^[HSP]\d[A-Z0-9]{7}$")


class ContributorDataRefused(ValueError):
    """The file is not the candidate summary layout, so it could carry contributor-level data. Nothing is read."""


def parse_weball(data: bytes, cycle: int) -> dict[str, dict]:
    """{FEC candidate id: totals} from a weball file (pipe-delimited, no header). Refuses anything else.

    Only receipts, disbursements, ending cash and the coverage end date are taken from the 30 documented columns;
    the file holds no contributor names, addresses or employers, and a file that has more, fewer or differently
    named columns (an itemised-contributions file, say) is refused before any row is read."""
    text = data.decode("utf-8", "replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ContributorDataRefused("empty file")
    first = lines[0].split("|")
    if CAND_ID.match(first[0].strip()) is None:   # a header row: it must be exactly the candidate summary header
        header = tuple(h.strip().upper() for h in first)
        if CONTRIBUTOR_COLUMNS & set(header):
            raise ContributorDataRefused("contributor-level columns: " + ", ".join(sorted(CONTRIBUTOR_COLUMNS & set(header))))
        if header != WEBALL_COLUMNS:
            raise ContributorDataRefused("header is not the FEC all-candidates summary header")
        lines = lines[1:]
    out: dict[str, dict] = {}
    for n, ln in enumerate(lines, 1):
        f = ln.split("|")
        if len(f) != len(WEBALL_COLUMNS):
            raise ContributorDataRefused(f"line {n} has {len(f)} columns, expected {len(WEBALL_COLUMNS)} "
                                         "(all-candidates summary layout)")
        cid = f[0].strip()
        if not CAND_ID.match(cid):
            raise ContributorDataRefused(f"line {n}: first column is not an FEC candidate id")
        end = None
        if f[27].strip():
            try:
                end = datetime.strptime(f[27].strip(), "%m/%d/%Y").date().isoformat()
            except ValueError:
                end = None
        out[cid] = {"cycle": cycle, "fec_candidate_id": cid, "total_receipts": _num(f[5]),
                    "total_disbursements": _num(f[7]), "cash_on_hand": _num(f[10]), "coverage_end": end}
    return out


def _num(v: str) -> float | None:
    v = v.strip().replace(",", "")
    try:
        return round(float(v), 2) if v else None
    except ValueError:
        return None


def finance_rows(legislators: list[dict], by_cycle: dict[int, dict[str, dict]]) -> list[dict]:
    """Join each member's FEC candidate ids (congress-legislators `id.fec`) to each cycle's summary records."""
    out = []
    for p in legislators:
        oid = f"us:official:bioguide:{p['id']['bioguide']}"
        for cycle, recs in by_cycle.items():
            for fid in p["id"].get("fec") or []:
                if fid in recs:
                    out.append({"official_id": oid, **recs[fid]})
    return out


def read_weball_zip(data: bytes, yy: str) -> bytes:
    """The one member `weballYY.txt` of the FEC zip; any other member means the wrong file."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        if names != [f"weball{yy}.txt"]:
            raise ContributorDataRefused(f"unexpected members in the FEC zip: {names}")
        info = z.getinfo(names[0])
        if info.file_size > MAX_BYTES:
            raise ContributorDataRefused("file too large")
        return z.read(names[0])


# ---------------------------------------------------------------- download

def download(url: str, name: str, use_cached: bool) -> tuple[bytes, str]:
    """(bytes, fetched_at). Only the three named hosts and paths are allowed. Files go under data/official-details/."""
    if not ALLOWED_URL.match(url):
        raise ValueError(f"refusing to download {url}")
    FOLDER.mkdir(parents=True, exist_ok=True)
    path, meta = FOLDER / name, FOLDER / (name + ".fetched")
    if use_cached and path.exists() and meta.exists():
        return path.read_bytes(), json.loads(meta.read_text())["fetched_at"]
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=300) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{url} is larger than {MAX_BYTES} bytes")
    fetched = datetime.now(UTC).replace(microsecond=0).isoformat()
    path.write_bytes(data)
    meta.write_text(json.dumps({"url": url, "fetched_at": fetched}))
    return data, fetched


# ---------------------------------------------------------------- build

def extra_db_path() -> Path:
    return Path(os.environ.get("ATLAS_EXTRA_DB") or DB_PATH.parent / "atlas.extra.db")


def write_db(path: Path, sources: list[dict], profiles, offices, links, committees, finance) -> dict:
    """Write a fresh file next to `path` and move it into place, so a running server never sees a half-built one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO official_sources VALUES (:key,:url,:licence,:licence_url,:fetched_at,:sha256,:bytes,:rows)", sources)
    for table, cols, rows in (
            ("official_profile", ("official_id", "chamber", "party", "district", "term_start", "term_end", "state_rank",
                                  "senate_class", "website", "contact_form", "email", "source_key"), profiles),
            ("official_links", ("official_id", "kind", "value", "url", "source_key"), links),
            ("official_committees", ("official_id", "committee_id", "committee", "parent_committee_id", "parent_committee",
                                     "chamber", "role", "rank", "side", "source_key"), committees),
            ("official_finance", ("official_id", "cycle", "fec_candidate_id", "total_receipts", "total_disbursements",
                                  "cash_on_hand", "coverage_end", "source_key"), finance)):
        conn.executemany(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                         [tuple(r[c] for c in cols) for r in rows])
    seq: dict[str, int] = {}
    orows = []
    for o in offices:
        seq[o["official_id"]] = seq.get(o["official_id"], 0) + 1
        orows.append((o["official_id"], seq[o["official_id"]], o["kind"], o["address"], o["phone"], o["fax"], o["hours"],
                      o["latitude"], o["longitude"], o["source_key"]))
    conn.executemany("INSERT INTO official_offices VALUES (?,?,?,?,?,?,?,?,?,?)", orows)
    conn.commit()
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
    conn.execute("VACUUM")
    conn.close()
    os.replace(tmp, path)
    return counts


def build(out: Path, use_cached: bool = False) -> dict:
    srcs: list[dict] = []

    def src(key, url, kind, fetched, data, rows):
        lic, lic_url = LICENCES[kind]
        srcs.append({"key": key, "url": url, "licence": lic, "licence_url": lic_url, "fetched_at": fetched,
                     "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "rows": rows})
        return key

    cl = {}
    for key, fname in CL_FILES.items():
        raw, at = download(CL_BASE + fname, "congress-legislators-" + fname, use_cached)
        cl[key] = (_yaml(raw), raw, at)
    legislators = cl["legislators-current"][0]
    profiles, offices = congress_profiles(legislators)
    offices += congress_district_offices(cl["legislators-district-offices"][0])
    links = congress_social(cl["legislators-social-media"][0])
    committees = congress_committees(cl["committees-current"][0], cl["committee-membership-current"][0])
    # each row is tagged with the congress-legislators file it came from
    tag = {"profile": "legislators-current", "washington": "legislators-current",
           "district": "legislators-district-offices", "social": "legislators-social-media",
           "committee": "committee-membership-current"}
    for rows, which in ((profiles, "profile"), (links, "social"), (committees, "committee")):
        for r in rows:
            r["source_key"] = "congress-legislators:" + tag[which]
    for o in offices:
        o["source_key"] = "congress-legislators:" + tag["washington" if o["kind"] == "washington" else "district"]
    nrows = {"legislators-current": len(profiles), "legislators-district-offices": sum(o["kind"] == "district" for o in offices),
             "legislators-social-media": len(links), "committee-membership-current": len(committees),
             "committees-current": len(cl["committees-current"][0])}
    for key, fname in CL_FILES.items():
        src("congress-legislators:" + key, CL_BASE + fname, "congress-legislators", cl[key][2], cl[key][1], nrows[key])

    raw, at = download(OS_URL, "openstates-people-main.tar.gz", use_cached)
    os_data = openstates_from_tarball(raw)
    for k in ("persons", "offices", "links", "committees"):
        for r in os_data[k]:
            r["source_key"] = "openstates-people"
    src("openstates-people", OS_URL, "openstates-people", at, raw, len(os_data["persons"]))
    profiles += os_data["persons"]; offices += os_data["offices"]; links += os_data["links"]
    committees += os_data["committees"]

    by_cycle = {}
    for year in FEC_CYCLES:
        yy = str(year)[2:]
        url = FEC_URL.format(year=year, yy=yy)
        zraw, at = download(url, f"weball{yy}.zip", use_cached)
        by_cycle[year] = parse_weball(read_weball_zip(zraw, yy), year)
        src(f"fec-weball-{year}", url, "fec", at, zraw, len(by_cycle[year]))
    finance = finance_rows(legislators, by_cycle)
    for r in finance:
        r["source_key"] = f"fec-weball-{r['cycle']}"

    counts = write_db(out, srcs, profiles, offices, links, committees, finance)
    counts["openstates_skipped"] = os_data["skipped"]
    counts["fec_records"] = {y: len(v) for y, v in by_cycle.items()}
    return counts


def main() -> None:
    p = argparse.ArgumentParser(description="Load official details into the extra database (ATLAS_EXTRA_DB).")
    p.add_argument("--use-cached", action="store_true", help="use files already under data/official-details/")
    p.add_argument("--out", help="output file (default: ATLAS_EXTRA_DB, else atlas.extra.db beside the atlas)")
    a = p.parse_args()
    out = Path(a.out) if a.out else extra_db_path()
    try:
        counts = build(out, a.use_cached)
    except ContributorDataRefused as e:
        sys.exit(f"Refused: {e}")
    print(f"Official details written to {out}")
    for k, v in counts.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
