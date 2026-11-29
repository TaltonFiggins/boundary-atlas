"""Official websites for cities, towns, counties and Canadian municipalities.

Sources (both public domain):
  * Wikidata "official website" (P856), joined on FIPS 6-4 county codes (P882), FIPS 55-3 place codes (P774,
    'SS-PPPPP' = Census place GEOID) and Statistics Canada census subdivision codes (P3012). CC0.
  * CISA's list of .gov domains (github.com/cisagov/dotgov-data, current-full.csv, CC0): fills counties and
    incorporated places that Wikidata lacks, by exact organization name + state ("Cook County", "City of Evanston").
    Only the domain is used; the file's contact emails are never read into the atlas.
Every URL is checked once (one polite request per site); only sites that answer are kept (403 counts as answering:
many government sites block automated clients). Stored in `gov_links` with kind 'website'.
Run after `places`: `uv run python -m election_atlas.ingest websites`.
"""

from __future__ import annotations

import concurrent.futures as cf
import csv
import io
import json
import re
import sqlite3
import urllib.parse
import urllib.request

from election_atlas.db import now

from .common import UA, Run, Source, fetch
from .officials import local_governments
from .us import STATES

SPARQL = "https://query.wikidata.org/sparql"
DOTGOV = "https://raw.githubusercontent.com/cisagov/dotgov-data/main/current-full.csv"
CHECK_UA = "BoundaryAtlas/0.2 link check (+https://boundarymcp.com/)"
SRC_WD = Source("wikidata-official-websites", "Official websites of counties, cities and municipalities (Wikidata P856)",
                "Wikidata contributors", "https://www.wikidata.org/wiki/Property:P856", "CC0 1.0 (public domain)",
                "Live (queried at ingest)", 30, license_url="https://www.wikidata.org/wiki/Wikidata:Licensing",
                attribution="Official websites: Wikidata (CC0)",
                notes="Joined on FIPS county (P882), FIPS place (P774) and StatCan census subdivision (P3012) codes. "
                      "Each URL was checked once at ingest; sites that didn't answer were left out.")
SRC_GOV = Source("cisa-dotgov-domains", ".gov domains of counties and cities (CISA dotgov-data, current-full.csv)",
                 "Cybersecurity and Infrastructure Security Agency", DOTGOV, "CC0 1.0 (public domain)", "Daily", 30,
                 license_url="https://github.com/cisagov/dotgov-data/blob/main/LICENSE.md",
                 attribution="County and city .gov domains: CISA dotgov-data (CC0)",
                 notes="Used where Wikidata has no website: exact organization name and state match only.")
USPS_NAME = {usps: name for _, (usps, name) in STATES.items()}
CITY_PREFIX = re.compile(r"^(city|town|village|borough|township|municipality|city and county|town and county) of ", re.I)


def _sparql(prop: str) -> list[tuple[str, str, str]]:
    q = (f"SELECT ?code ?site ?rank WHERE {{ ?i wdt:{prop} ?code; p:P856 ?s. ?s ps:P856 ?site; wikibase:rank ?rank. "
         f"FILTER(?rank != wikibase:DeprecatedRank) }}")
    req = urllib.request.Request(f"{SPARQL}?{urllib.parse.urlencode({'query': q})}",
                                 headers={"User-Agent": UA, "Accept": "application/sparql-results+json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = json.load(r)
    return [(b["code"]["value"], b["site"]["value"], b["rank"]["value"].rsplit("#", 1)[-1])
            for b in data["results"]["bindings"]]


def _score(url: str, rank: str) -> tuple:
    host = urllib.parse.urlsplit(url).hostname or ""
    return (rank == "PreferredRank", host.endswith(".gov") or host.endswith(".ca") or ".gc.ca" in host,
            url.startswith("https://"), -len(url))


def _best(cands: dict[str, list[tuple[str, str]]]) -> dict[str, str]:
    return {gid: max(v, key=lambda c: _score(*c))[0] for gid, v in cands.items()}


def _check(url: str) -> int:
    """HTTP status for a URL (HEAD, then GET when HEAD isn't allowed); 0 if unreachable."""
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers={"User-Agent": CHECK_UA})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (400, 403, 405, 501):
                continue
            return e.code
        except Exception:
            if method == "HEAD":
                continue
            return 0
    return 0


def run(conn: sqlite3.Connection) -> None:
    ids = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT id, level, name, region FROM geographies WHERE level IN ('county', 'place', 'census_subdivision')")}
    local = local_governments(conn)
    ids.update({gid: ("county_subdivision", name, region) for gid, name, region in local.values() if ":county_subdivision:" in gid})
    incorporated = {r[0] for r in conn.execute(
        "SELECT id FROM geographies WHERE level = 'place' AND json_extract(extra, '$.incorporated') = 1")}
    cands: dict[str, list[tuple[str, str]]] = {}
    for prop, fmt in (("P882", lambda c: f"us:county:{c}" if re.fullmatch(r"\d{5}", c) else None),
                      ("P774", lambda c: (local.get(c.replace("-", "")) or (None,))[0] if re.fullmatch(r"\d{2}-?\d{5}", c) else None),
                      ("P3012", lambda c: f"ca:census_subdivision:{c}" if re.fullmatch(r"\d{7}", c) else None)):
        for code, site, rank in _sparql(prop):
            gid = fmt(code)
            if gid in ids and site.startswith("http"):
                cands.setdefault(gid, []).append((site, rank))
    wd = _best(cands)
    print(f"    Wikidata: {len(wd):,} websites")

    # .gov fill: exact organization name + state, counties and incorporated places only.
    raw = fetch(DOTGOV, cache_name="dotgov-current-full.csv", max_age_days=7)
    gov: dict[str, str] = {}
    by_name: dict[tuple[str, str], list[str]] = {}
    for gid, (lvl, name, region) in ids.items():
        if lvl == "county" or gid in incorporated:
            by_name.setdefault((name.lower(), region), []).append(gid)
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8", "replace"))):
        kind = (row.get("Domain type") or row.get("Domain Type") or "").lower()
        if not kind.startswith(("city", "county")):
            continue
        org = (row.get("Organization name") or row.get("Organization") or "").strip()
        st = (row.get("State") or "").strip().upper()
        domain = (row.get("Domain name") or row.get("Domain Name") or "").strip().lower()
        if not org or not domain or st not in USPS_NAME:
            continue
        name = CITY_PREFIX.sub("", org).strip().lower()
        hits = by_name.get((name, st), [])
        if len(hits) == 1 and hits[0] not in wd and hits[0] not in gov:
            gov[hits[0]] = f"https://{domain}"
    print(f"    .gov fill: {len(gov):,} websites")

    todo = [(gid, url, SRC_WD.id) for gid, url in wd.items()] + [(gid, url, SRC_GOV.id) for gid, url in gov.items()]
    with cf.ThreadPoolExecutor(max_workers=32) as ex:
        statuses = list(ex.map(lambda t: _check(t[1]), todo))
    ts = now()
    keep = [(gid, "website", url, "Official website", src, ts, st)
            for (gid, url, src), st in zip(todo, statuses) if st and (st < 400 or st in (401, 403, 429))]
    print(f"    checked {len(todo):,}; {len(keep):,} answer, {len(todo) - len(keep):,} dropped")
    for src in (SRC_WD, SRC_GOV):
        with Run(conn, src) as run:
            rows = [k for k in keep if k[4] == src.id]
            run.hash(json.dumps(sorted((r[0], r[2]) for r in rows)).encode())
            conn.execute("DELETE FROM gov_links WHERE kind = 'website' AND source_id = ?", (src.id,))
            conn.executemany("INSERT OR REPLACE INTO gov_links VALUES (?,?,?,?,?,?,?)", rows)
            run.rows = len(rows)
