"""Members of Congress, keyed to the geographies they represent.

Source: the @unitedstates project's congress-legislators dataset (legislators-current.json, CC0 public domain):
names, party, office address, phone, website and contact form, with bioguide and other IDs. Representatives join to
`us:congressional_district:<state fips><district>` (at-large 00; DC's and Puerto Rico's non-voting members to 98);
senators join to `us:state:<fips>`. Territories outside the atlas are skipped.

Timing: these are the members serving now (the 119th Congress, until January 3, 2027), while the atlas's districts are
the 120th Congress maps elected on November 3, 2026. In states that redrew mid-decade the district numbers point at
new lines, so those representatives carry a note saying they were elected under the previous map. Re-run after the
120th Congress is seated: `uv run python -m election_atlas.ingest officials`.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3

from election_atlas.db import MUNICIPAL_TOWNSHIP_STATES, now

from .common import UA, Run, Source, fetch
from .us import STATES

URL = "https://unitedstates.github.io/congress-legislators/legislators-current.json"
SRC = Source("unitedstates-congress-legislators", "Members of Congress (congress-legislators, legislators-current.json)",
             "The @unitedstates project (github.com/unitedstates/congress-legislators)", URL,
             "CC0 1.0 (public domain dedication)", "Current members (119th Congress until 2027-01-03)", 7,
             license_url="https://creativecommons.org/publicdomain/zero/1.0/",
             attribution="Members of Congress: the @unitedstates project, congress-legislators (CC0)",
             notes="Representatives join to the 120th Congress district with the same number. In states that redrew "
                   "for 2026 (REDRAWN), today's member was elected under the previous map.")
# States whose congressional map for the 120th Congress (elected 2026-11-03) differs from the 119th's.
REDRAWN = {"AL", "CA", "FL", "LA", "NC", "OH", "TN", "TX", "UT"}
USPS_FIPS = {usps: fips for fips, (usps, _) in STATES.items()}


def rows_from(legislators: list[dict], known: set[str]) -> list[tuple]:
    out, ts = [], now()
    for p in legislators:
        t = p["terms"][-1]
        st = t.get("state")
        fips = USPS_FIPS.get(st)
        if not fips:
            continue   # territories the atlas doesn't cover (GU, VI, AS, MP)
        bioguide = p["id"]["bioguide"]
        name = p["name"].get("official_full") or f"{p['name'].get('first', '')} {p['name'].get('last', '')}".strip()
        note = None
        if t["type"] == "sen":
            geo, office = f"us:state:{fips}", "U.S. Senator"
        else:
            d = int(t.get("district") or 0)
            if st in ("DC", "PR"):
                geo = f"us:congressional_district:{fips}98"
                office = "Delegate to the U.S. House" if st == "DC" else "Resident Commissioner"
            else:
                geo = f"us:congressional_district:{fips}{d:02d}"
                office = "U.S. Representative"
            if st in REDRAWN:
                note = (f"Elected in 2024 under {st}'s previous congressional map; this district's lines changed for "
                        "the 120th Congress (seated January 3, 2027).")
        if geo not in known:
            continue
        ids = {k: v for k, v in p["id"].items() if k in ("bioguide", "govtrack", "opensecrets", "wikipedia", "wikidata", "ballotpedia")}
        out.append((f"us:official:bioguide:{bioguide}", geo, office, name, t.get("party"), t.get("phone"), t.get("url"),
                    t.get("contact_form"), t.get("address"), t.get("start"), t.get("end"), note,
                    json.dumps(ids, separators=(",", ":")), SRC.id, ts))
    return out


def run(conn: sqlite3.Connection) -> None:
    with Run(conn, SRC) as run:
        raw = fetch(URL, cache_name="legislators-current.json", max_age_days=1)
        run.hash(raw)
        known = {r[0] for r in conn.execute(
            "SELECT id FROM geographies WHERE level IN ('state', 'congressional_district') AND country = 'US'")}
        rows = rows_from(json.loads(raw), known)
        conn.execute("DELETE FROM officials WHERE source_id = ?", (SRC.id,))
        conn.executemany("INSERT INTO officials VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        run.rows = len(rows)
    print(f"  {SRC.id}: {len(rows)} members of Congress")


# ---------- state legislators (Open States) ----------

OS_URL = "https://data.openstates.org/people/current/{st}.csv"
OCD_URL = "https://raw.githubusercontent.com/opencivicdata/ocd-division-ids/master/identifiers/country-us.csv"
SRC_OS = Source("openstates-people", "State legislators (Open States / Plural people data, current CSVs)",
                "Open States / Plural (openstates.org)", "https://open.pluralpolicy.com/data/", "Public domain (CC0)",
                "Current legislators", 7, license_url="https://github.com/openstates/people",
                attribution="State legislators: Open States (public domain)",
                notes="Joined to Census legislative districts through the Open Civic Data division ID crosswalk "
                      "(opencivicdata/ocd-division-ids, CC0). In states that redrew legislative maps for 2026 (MI, MN, "
                      "MS), sitting members were elected under the previous map.")
LEG_REDRAWN = {"MI", "MN", "MS"}
LOWER_TITLE = {"CA": "Assembly Member", "NY": "Assembly Member", "NV": "Assembly Member", "WI": "Assembly Member",
               "NJ": "Assembly Member", "MD": "Delegate", "VA": "Delegate", "WV": "Delegate"}


def _crosswalk() -> dict[str, str]:
    """Open States district key ('il-upper-5') and OCD division id -> our district id."""
    raw = fetch(OCD_URL, cache_name="ocd-division-ids-us.csv", max_age_days=7)
    out: dict[str, str] = {}
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8", "replace"))):
        g = (r.get("census_geoid_12") or r.get("census_geoid") or "").strip()
        if not g.startswith(("sldu-", "sldl-")):
            continue
        level = "state_senate_district" if g.startswith("sldu-") else "state_house_district"
        gid = f"us:{level}:{g.split('-', 1)[1]}"
        out[r["id"]] = gid
        if r.get("openstates_district"):
            out[r["openstates_district"].strip().lower()] = gid
    return out


def _norm(name: str) -> str:
    """Comparable district name: '10th Bristol District' / '10th Bristol' -> '10thbristol'; 'State House District
    Carroll 01' / 'Carroll 1' -> 'carroll1'; 'State Legislative Subdistrict 11A' / '11A' -> '11a'."""
    n = re.sub(r"\b(district|subdistrict|legislative|county|no|state|house|senate|assembly|delegate|representative)\b", " ", name.lower())
    n = re.sub(r"\d+", lambda m: str(int(m.group())), n)
    return re.sub(r"[^a-z0-9]", "", n)


def _website(links: list[str]) -> str | None:
    """The member's page on the legislature's site (the last one listed is the current one), else their first link."""
    official = [u for u in links if re.search(r"(\.gov|legis|\.leg\.|senate\.|house\.|assembly\.)", u.lower())
                and not re.search(r"(ballotpedia|wikipedia|twitter|facebook)", u.lower())]
    return official[-1] if official else (links[0] if links else None)


def state_rows(conn: sqlite3.Connection) -> tuple[list[tuple], list[str]]:
    xw = _crosswalk()
    known = {r[0] for r in conn.execute(
        "SELECT id FROM geographies WHERE level IN ('state_senate_district', 'state_house_district')")}
    by_name: dict[tuple[str, str, str], str] = {}
    names: dict[str, str] = {}
    for gid, level, region, name in conn.execute(
            "SELECT id, level, region, name FROM geographies WHERE level IN ('state_senate_district', 'state_house_district')"):
        by_name.setdefault((region, level, _norm(name)), gid)
        names[gid] = name
    rows, missed, ts = [], [], now()
    for fips, (usps, _) in STATES.items():
        st = usps.lower()
        raw = fetch(OS_URL.format(st=st), cache_name=f"openstates-{st}.csv", max_age_days=1)
        if not raw:
            continue
        for p in csv.DictReader(io.StringIO(raw.decode("utf-8", "replace"))):
            chamber, district = (p.get("current_chamber") or "").strip(), (p.get("current_district") or "").strip()
            if chamber not in ("upper", "lower", "legislature") or not district:
                continue   # executives, councils etc. are not in this pass
            kind = "sldu" if chamber in ("upper", "legislature") else "sldl"
            keys = [f"{st}-{chamber}-{district}".lower(),
                    f"ocd-division/country:us/state:{st}/{kind}:{district.lower().replace(' ', '_')}"]
            level = "state_senate_district" if kind == "sldu" else "state_house_district"
            d = district.upper()
            if usps == "ID" and kind == "sldl":
                d = re.sub(r"[AB]$", "", d)      # Idaho house seats A/B share one district
            want = _norm(d)
            # The district's 2026 name must match: Census renumbered some states' districts between vintages, so a
            # code from the OCD crosswalk can now belong to a different district (MA "10th Bristol" -> 20th Middlesex).
            cands = [by_name.get((usps, level, want))] + [xw.get(k) for k in keys]
            if re.fullmatch(r"\d{1,3}[A-Z]?", d):
                cands.append(f"us:{level}:{fips}{d.zfill(3)}")
            gid = next((c for c in cands if c in known and _norm(names[c]) == want), None)
            if gid not in known:
                missed.append(f"{usps} {chamber} {district}")
                continue
            office = ("State Senator" if kind == "sldu" else LOWER_TITLE.get(usps, "State Representative"))
            links = [u for u in (p.get("links") or "").split(";") if u.startswith("http")]
            note = (f"Elected under {usps}'s previous legislative map; the district's lines changed for 2026."
                    if usps in LEG_REDRAWN else None)
            ids = {"openstates": p["id"]}
            if p.get("wikidata"):
                ids["wikidata"] = p["wikidata"]
            rows.append((f"us:official:{p['id'].replace('ocd-person/', 'openstates:')}", gid, office, p["name"],
                         p.get("current_party") or None, p.get("capitol_voice") or p.get("district_voice") or None,
                         _website(links), None, p.get("capitol_address") or None, None, None, note,
                         json.dumps(ids, separators=(",", ":")), SRC_OS.id, ts))
    return rows, missed


def run_state(conn: sqlite3.Connection) -> None:
    with Run(conn, SRC_OS) as run:
        rows, missed = state_rows(conn)
        run.hash(json.dumps(sorted((r[0], r[1]) for r in rows)).encode())
        conn.execute("DELETE FROM officials WHERE source_id = ?", (SRC_OS.id,))
        conn.executemany("INSERT OR REPLACE INTO officials VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        run.rows = len(rows)
    print(f"  {SRC_OS.id}: {len(rows):,} state legislators; {len(missed)} unmatched"
          + (f" (e.g. {', '.join(missed[:6])})" if missed else ""))


# ---------- local officials: mayors (Open States, then Wikidata) and city council links ----------

OS_TARBALL = "https://codeload.github.com/openstates/people/tar.gz/refs/heads/main"
SRC_OS_LOCAL = Source("openstates-municipal-people", "Mayors (Open States people data, municipalities)",
                      "Open States / Plural (openstates.org)", "https://github.com/openstates/people",
                      "Public domain (CC0)", "Current mayors", 7, license_url="https://github.com/openstates/people",
                      attribution="Mayors: Open States (public domain)",
                      notes="Mayors of larger cities in every state, kept only while their term is running. Matched to "
                            "Census places through the OCD division crosswalk, checked by place name.")
SRC_WD_MAYORS = Source("wikidata-heads-of-government", "Mayors and other heads of city government (Wikidata P6)",
                       "Wikidata contributors", "https://www.wikidata.org/wiki/Property:P6", "CC0 1.0 (public domain)",
                       "Live (queried at ingest)", 7, license_url="https://www.wikidata.org/wiki/Wikidata:Licensing",
                       attribution="Mayors: Wikidata (CC0)",
                       notes="Used only where Open States has no mayor, and only when the place has exactly one current "
                             "head of government with a start date in 2010 or later, no end date, and no date of death. "
                             "Community-maintained: confirm on the city's website.")
SRC_WD_COUNCILS = Source("wikidata-city-councils", "City council websites (Wikidata P194 + P856)", "Wikidata contributors",
                         "https://www.wikidata.org/wiki/Property:P194", "CC0 1.0 (public domain)",
                         "Live (queried at ingest)", 30, license_url="https://www.wikidata.org/wiki/Wikidata:Licensing",
                         attribution="City council links: Wikidata (CC0)")


LOCAL_SUFFIX = re.compile(r"\s+(charter township|township|town|borough|city|village|plantation)$")


def local_governments(conn: sqlite3.Connection) -> dict[str, tuple[str, str, str]]:
    """Municipalities by state FIPS + FIPS 55 code ('3479800'): Census places, plus the towns, townships and boroughs
    of MUNICIPAL_TOWNSHIP_STATES that have no place with the same code (West Orange township, NJ). Value: id, name,
    state postal code. Wikidata's P774 and Open States' crosswalk use these codes for both."""
    out = {}
    for gid, name, region in conn.execute("SELECT id, name, region FROM geographies WHERE level = 'place'"):
        out[gid.rsplit(":", 1)[1]] = (gid, name, region)
    for gid, name, region in conn.execute("SELECT id, name, region FROM geographies WHERE level = 'county_subdivision'"):
        geoid = gid.rsplit(":", 1)[1]
        if len(geoid) != 10 or geoid[:2] not in MUNICIPAL_TOWNSHIP_STATES:
            continue
        if name.endswith((" CCD", " UT")) or "norganized" in name or "not defined" in name.lower():
            continue
        out.setdefault(geoid[:2] + geoid[5:], (gid, name, region))
    return out


def _yaml_scalar(text: str, key: str) -> str | None:
    m = re.search(rf"^{key}:\s*(.+)$", text, re.M)
    return m.group(1).strip().strip("'\"") if m else None


def _os_mayors(conn: sqlite3.Connection, today: str) -> list[tuple]:
    """Current mayors from Open States' municipal people files (one small YAML per person)."""
    import tarfile
    raw = fetch(OS_TARBALL, cache_name="openstates-people-main.tar.gz", max_age_days=1)
    xw_raw = fetch(OCD_URL, cache_name="ocd-division-ids-us.csv", max_age_days=7)
    places = {}
    for r in csv.DictReader(io.StringIO(xw_raw.decode("utf-8", "replace"))):
        g = (r.get("census_geoid") or "").strip()
        if g.startswith("place-"):   # 7 digits: a Census place; 10: a town or township (county subdivision)
            places[r["id"]] = f"us:place:{g[6:]}" if len(g) == 13 else f"us:county_subdivision:{g[6:]}"
    local = local_governments(conn)
    names = {gid: name for gid, name, _ in local.values()}
    saint = lambda n: _norm(re.sub(r"\bsaint\b", "st", LOCAL_SUFFIX.sub("", n.lower())))
    by_state_name: dict[tuple[str, str], list[str]] = {}
    for gid, name, region in local.values():
        by_state_name.setdefault((region, saint(name)), []).append(gid)
    rows, ts = [], now()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
        for m in tf.getmembers():
            if "/municipalities/" not in m.name or not m.name.endswith(".yml"):
                continue
            t = tf.extractfile(m).read().decode("utf-8", "replace")
            for role in re.split(r"^- ", t.split("roles:", 1)[1].split("\noffices:", 1)[0].split("\nlinks:", 1)[0], flags=re.M)[1:] if "roles:" in t else []:
                rtype = (re.search(r"type:\s*(\w+)", role) or [None, None])[1]
                juris = (re.search(r"jurisdiction:\s*(\S+)", role) or [None, None])[1]
                start = (re.search(r"start_date:\s*'?([\d-]+)", role) or [None, None])[1]
                end = (re.search(r"end_date:\s*'?([\d-]+)", role) or [None, None])[1]
                if rtype != "mayor" or not juris or (start and start > today) or (end and end < today):
                    continue
                division = juris.replace("ocd-jurisdiction/", "ocd-division/").replace("/government", "")
                gid = places.get(division)
                city = division.rsplit("place:", 1)[-1].replace("_", " ")
                st = (re.search(r"/state:([a-z]{2})/", division) or [None, ""])[1].upper()
                if not gid:   # not in the crosswalk: the one place in the state with that name, if exactly one
                    hits = by_state_name.get((st, saint(city)), [])
                    gid = hits[0] if len(hits) == 1 else None
                if not gid or gid not in names or saint(names[gid]) != saint(city):
                    continue   # unknown place, or the crosswalk points somewhere else (checked by name)
                pid = _yaml_scalar(t, "id") or m.name
                voice = (re.search(r"voice:\s*'?([^'\n]+)", t) or [None, None])[1]
                link = (re.search(r"^- url:\s*(\S+)", t.split("links:", 1)[1], re.M) or [None, None])[1] if "links:" in t else None
                rows.append((f"us:official:{pid.replace('ocd-person/', 'openstates:')}", gid, "Mayor", _yaml_scalar(t, "name"),
                             None, voice, link, None, None, start, end, None,
                             json.dumps({"openstates": pid}, separators=(",", ":")), SRC_OS_LOCAL.id, ts))
    return rows


def _wikidata(query: str) -> list[dict]:
    import urllib.parse
    import urllib.request
    req = urllib.request.Request("https://query.wikidata.org/sparql?" + urllib.parse.urlencode({"query": query}),
                                 headers={"User-Agent": UA, "Accept": "application/sparql-results+json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)["results"]["bindings"]


def _wd_mayors(conn: sqlite3.Connection, skip: set[str]) -> list[tuple]:
    q = """SELECT ?code ?m ?mLabel ?start ?officeLabel WHERE {
      ?i wdt:P774 ?code; p:P6 ?s. ?s ps:P6 ?m. ?s pq:P580 ?start.
      FILTER NOT EXISTS { ?s pq:P582 ?end } FILTER NOT EXISTS { ?m wdt:P570 ?died }
      FILTER NOT EXISTS { ?s wikibase:rank wikibase:DeprecatedRank }
      OPTIONAL { ?i wdt:P1313 ?office }
      SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } }"""
    local = local_governments(conn)
    by_place: dict[str, list[dict]] = {}
    for b in _wikidata(q):
        code = b["code"]["value"]
        if not re.fullmatch(r"\d{2}-?\d{5}", code) or code.replace("-", "") not in local:
            continue
        gid = local[code.replace("-", "")][0]
        start = b["start"]["value"][:10]
        if gid not in skip and start >= "2010-01-01":
            by_place.setdefault(gid, []).append(b)
    rows, ts = [], now()
    for gid, bs in by_place.items():
        people = {b["m"]["value"] for b in bs}
        if len(people) != 1:
            continue   # two "current" heads: someone forgot an end date, so trust neither
        b = bs[0]
        if re.fullmatch(r"Q\d+", b["mLabel"]["value"]):
            continue   # no English name on the item: nothing we can show
        office = (b.get("officeLabel") or {}).get("value") or "Mayor"
        office = re.sub(r"\s+of\s+.+$", "", office) if office.lower().startswith(("mayor", "first selectman")) else office
        if re.fullmatch(r"Q\d+", office):
            office = "Mayor"
        qid = b["m"]["value"].rsplit("/", 1)[-1]
        rows.append((f"us:official:wikidata:{qid}:{gid.rsplit(':', 1)[1]}", gid, office, b["mLabel"]["value"], None, None,
                     None, None, None, b["start"]["value"][:10], None,
                     "From Wikidata (community-maintained); confirm on the city's website.",
                     json.dumps({"wikidata": qid}, separators=(",", ":")), SRC_WD_MAYORS.id, ts))
    return rows


def _wd_councils(conn: sqlite3.Connection) -> list[tuple]:
    q = """SELECT ?code ?bLabel ?w WHERE { ?i wdt:P774 ?code; wdt:P194 ?b. ?b wdt:P856 ?w.
      SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } }"""
    local = local_governments(conn)
    best: dict[str, tuple[str, str]] = {}
    for b in _wikidata(q):
        code = b["code"]["value"]
        if not re.fullmatch(r"\d{2}-?\d{5}", code) or code.replace("-", "") not in local:
            continue
        gid = local[code.replace("-", "")][0]
        url, label = b["w"]["value"], b["bLabel"]["value"]
        if (gid not in best or (".gov" in url and ".gov" not in best[gid][0])):
            best[gid] = (url, label)
    ts = now()
    return [(gid, "council", url, label, SRC_WD_COUNCILS.id, ts, None) for gid, (url, label) in best.items()]


def run_local(conn: sqlite3.Connection) -> None:
    from datetime import date
    today = date.today().isoformat()
    with Run(conn, SRC_OS_LOCAL) as run:
        rows = _os_mayors(conn, today)
        run.hash(json.dumps(sorted((r[0], r[1]) for r in rows)).encode())
        conn.execute("DELETE FROM officials WHERE source_id = ?", (SRC_OS_LOCAL.id,))
        conn.executemany("INSERT OR REPLACE INTO officials VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        run.rows = len(rows)
    covered = {r[1] for r in rows}
    with Run(conn, SRC_WD_MAYORS) as run:
        wd = _wd_mayors(conn, covered)
        run.hash(json.dumps(sorted((r[0], r[1]) for r in wd)).encode())
        conn.execute("DELETE FROM officials WHERE source_id = ?", (SRC_WD_MAYORS.id,))
        conn.executemany("INSERT OR REPLACE INTO officials VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", wd)
        run.rows = len(wd)
    with Run(conn, SRC_WD_COUNCILS) as run:
        cl = _wd_councils(conn)
        run.hash(json.dumps(sorted((r[0], r[2]) for r in cl)).encode())
        conn.execute("DELETE FROM gov_links WHERE kind = 'council' AND source_id = ?", (SRC_WD_COUNCILS.id,))
        conn.executemany("INSERT OR REPLACE INTO gov_links VALUES (?,?,?,?,?,?,?)", cl)
        run.rows = len(cl)
    print(f"  mayors: {len(rows)} from Open States, {len(wd)} from Wikidata; council links: {len(cl)}")
