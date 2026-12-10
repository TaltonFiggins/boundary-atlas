"""Federal spending by place, from USAspending.gov (US Treasury): `uv run python -m election_atlas.ingest.spending`.

Loads obligations for two fiscal years per state, county and congressional district into a SEPARATE SQLite file
(`ATLAS_EXTRA_DB`, default `atlas.extra.db` next to the atlas database), tables prefixed `spending_`. The atlas
database itself is only read (to know which geographies exist and their population).

What is loaded (all "place of performance": where the money is spent, not where the recipient has its office):
  * obligations per geography and fiscal year, in total and by award type (contracts, grants, loans, direct
    payments, other), summed over USAspending transactions whose action date falls in the fiscal year;
  * the top awarding (toptier) agencies and the top recipients per geography and fiscal year.
Recipients that are individuals (USAspending's own "individuals" recipient type), and rows USAspending redacts or
aggregates ("MULTIPLE RECIPIENTS", "REDACTED DUE TO PII", no recipient id), are left out. Recipient DUNS numbers are
Dun & Bradstreet data and are not stored; the UEI (a federal SAM.gov identifier) is.

Congressional districts: USAspending carries two district fields per transaction. The "current" one (derived by
USAspending from its own map lookup; also the key of its `district` map layer) does NOT locate the money: tested
against the counties, a "current" district's dollars spread over its whole state (NJ-01 had more in Bergen County,
at the far end of the state, than in Camden). So this loader uses the "original" district (as received or derived by
the Broker when each transaction was reported), whose dollars do sit in the district's own counties, filtered one
district at a time. Original districts are the lines in force when the money was obligated (FY2025-26: the 118th
Congress map until Jan 2025, then the 119th), and the atlas holds the 120th Congress (2026) maps. Where the lines
differ, or the county check fails, the district gets NO figures (`spending_withheld`): see `decide_district` and
`footprint_share`. At-large districts are the whole state and take the state's figures.
County figures are unaffected by redistricting; Connecticut's counties are the exception (the atlas uses the 2022 planning regions, USAspending still reports the eight old counties).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from election_atlas.db import DB_PATH, connect, now
from election_atlas.spending import extra_db_path
from election_atlas.ingest.usaspending_client import Client, Throttled

FISCAL_YEARS = (2025, 2026)   # FY2026 ended 2026-09-30; FY2025 ended 2025-09-30 (today is 2026-12-10)
TOP_AGENCIES = 5
TOP_RECIPIENTS = 10
RECIPIENT_FETCH = 25          # raw rows asked for, so that dropped (redacted / individual) rows can be replaced
WORKERS = 5

# The congressional redraws the atlas itself lists as in force for Nov 2026 (ingest/crosswalk.py).
REDRAWN_STATES = frozenset({"AL", "CA", "FL", "LA", "NC", "OH", "TN", "TX", "UT"})
# Maps that changed AFTER USAspending's documented "current map" (July 2023) but BEFORE the 2025-26 redraws: Georgia
# (Dec 2023) and New York (Feb 2024), plus AL, LA and NC, which are already in REDRAWN_STATES. NOT in the atlas's own
# sources: from the owner's agent's recollection of those redraws; remove a state here if you verify its lines unchanged.
EARLIER_REDRAWS = frozenset({"GA", "NY"})

# USAspending's award type codes, including the F001-F010 assistance codes used since FY2026 (without them FY2026
# grants, loans and payments by type fall short of the total). Its own group names differ: its
# "other_financial_assistance" is our direct_payments (06, 10, F006, F007) and its "direct_payments" is our other.
TYPE_GROUPS: dict[str, list[str]] = {
    "contracts": ["A", "B", "C", "D", "IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"],
    "grants": ["02", "03", "04", "05", "F001", "F002"],
    "loans": ["07", "08", "F003", "F004"],
    "direct_payments": ["06", "10", "F006", "F007"],
    "other": ["09", "11", "-1", "F005", "F008", "F009", "F010"],
}
# spending_over_time's per-type fields -> our award types (checked equal to the per-group sums, NJ-10, FY2025-26)
OVER_TIME_FIELDS = {"contracts": ("Contract_Obligations", "Idv_Obligations"), "grants": ("Grant_Obligations",),
                    "loans": ("Loan_Obligations",), "direct_payments": ("Direct_Obligations",),
                    "other": ("Other_Obligations",)}
FOOTPRINT_MIN = 0.95   # a district keeps its figures only if this share of its dollars sits in counties it touches
AWARD_TYPES = ("total", *TYPE_GROUPS)

SOURCE = {
    "name": "USAspending.gov: federal contracts, grants, loans and direct payments",
    "publisher": "U.S. Department of the Treasury, Bureau of the Fiscal Service",
    "url": "https://www.usaspending.gov",
    "api": "https://api.usaspending.gov",
    "license": ("Public data: \"The data on this site is available to copy, adapt, redistribute, or otherwise use for "
                "non-commercial or for commercial purposes, subject to the Limitation on Permissible Use of Dun & "
                "Bradstreet, Inc. Data\" (usaspending.gov/about, Licensing)"),
    "license_url": "https://www.usaspending.gov/about",
    "attribution": ("Source: USAspending.gov, U.S. Department of the Treasury, Bureau of the Fiscal Service. "
                    "Recipient names are D&B Open Data supplied through USAspending.gov (Dun & Bradstreet, Inc.)."),
}

_REDACTED = re.compile(r"REDACTED|MULTIPLE RECIPIENTS|MULTIPLE FOREIGN|MISCELLANEOUS FOREIGN|PRIVATE INDIVIDUAL|^\s*$", re.I)


SCHEMA = """
CREATE TABLE spending_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE spending_geo (
    geo_id TEXT PRIMARY KEY, level TEXT NOT NULL, name TEXT NOT NULL, region TEXT,
    population INTEGER, population_vintage TEXT);
CREATE TABLE spending_totals (
    geo_id TEXT NOT NULL, fiscal_year INTEGER NOT NULL, award_type TEXT NOT NULL, obligations REAL NOT NULL,
    PRIMARY KEY (geo_id, fiscal_year, award_type));
CREATE TABLE spending_agencies (
    geo_id TEXT NOT NULL, fiscal_year INTEGER NOT NULL, rank INTEGER NOT NULL, agency TEXT NOT NULL,
    agency_code TEXT, obligations REAL NOT NULL, PRIMARY KEY (geo_id, fiscal_year, rank));
CREATE TABLE spending_recipients (
    geo_id TEXT NOT NULL, fiscal_year INTEGER NOT NULL, rank INTEGER NOT NULL, recipient TEXT NOT NULL,
    uei TEXT, obligations REAL NOT NULL, PRIMARY KEY (geo_id, fiscal_year, rank));
CREATE TABLE spending_recipients_left_out (
    geo_id TEXT NOT NULL, fiscal_year INTEGER NOT NULL, obligations REAL NOT NULL, rows_left_out INTEGER NOT NULL,
    PRIMARY KEY (geo_id, fiscal_year));
CREATE TABLE spending_withheld (
    geo_id TEXT PRIMARY KEY, level TEXT NOT NULL, reason_code TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE spending_district_check (
    geo_id TEXT PRIMARY KEY, tested INTEGER NOT NULL, share_in_overlap REAL, obligations_tested REAL,
    at_large INTEGER NOT NULL DEFAULT 0);
CREATE TABLE spending_misses (
    level TEXT NOT NULL, fiscal_year INTEGER NOT NULL, side TEXT NOT NULL, code TEXT NOT NULL, name TEXT,
    obligations REAL, note TEXT);
"""


# ---- pure helpers (unit-tested without the network) -------------------------------------------------------------

def fy_range(fy: int) -> list[dict]:
    return [{"start_date": f"{fy - 1}-10-01", "end_date": f"{fy}-09-30"}]


def geo_body(layer: str, fy: int, group: str | None = None, location: dict | None = None) -> dict:
    filters: dict = {"time_period": fy_range(fy)}
    if group:
        filters["award_type_codes"] = TYPE_GROUPS[group]
    if location:
        filters["place_of_performance_locations"] = [location]
    return {"scope": "place_of_performance", "geo_layer": layer, "filters": filters}


def category_body(kind: str, filters: dict, limit: int) -> dict:
    return {"category": kind, "filters": filters, "limit": limit, "page": 1}


def parse_layer(resp: dict) -> dict[str, tuple[str, float]]:
    """{shape_code: (display_name, obligations)} from a spending_by_geography response."""
    return {r["shape_code"]: (r.get("display_name") or "", float(r["aggregated_amount"])) for r in resp.get("results", [])}


def parse_agencies(results: list[dict], n: int = TOP_AGENCIES) -> list[dict]:
    out = [{"agency": r["name"], "agency_code": r.get("code"), "obligations": round(float(r["amount"]), 2)}
           for r in results if r.get("name") and r.get("amount") and float(r["amount"]) > 0]
    return out[:n]


def is_left_out(row: dict, individual_ids: set[str]) -> bool:
    """True for recipients we do not publish: redacted or aggregated rows, and individuals."""
    rid = row.get("recipient_id")
    return (not rid) or bool(_REDACTED.search(row.get("name") or "")) or rid in individual_ids


def parse_recipients(results: list[dict], individual_ids: set[str], n: int = TOP_RECIPIENTS) -> tuple[list[dict], float, int]:
    """Top organisations, plus the dollars and row count of what was left out (of the rows the API returned)."""
    kept, out_amount, out_rows = [], 0.0, 0
    for r in results:
        amount = float(r.get("amount") or 0)
        if is_left_out(r, individual_ids):
            if amount > 0:
                out_amount += amount
                out_rows += 1
            continue
        if amount > 0 and len(kept) < n:
            kept.append({"recipient": r["name"], "uei": r.get("uei"), "obligations": round(amount, 2)})
    return kept, round(out_amount, 2), out_rows


def parse_over_time(resp: dict) -> dict[int, dict[str, float]]:
    """{fiscal_year: {award_type: obligations}} from a spending_over_time response grouped by fiscal year."""
    out: dict[int, dict[str, float]] = {}
    for r in resp.get("results", []):
        fy = int(r["time_period"]["fiscal_year"])
        row = {"total": float(r.get("aggregated_amount") or 0)}
        for atype, fields in OVER_TIME_FIELDS.items():
            row[atype] = sum(float(r.get(f) or 0) for f in fields)
        if any(row.values()):
            out[fy] = row
    return out


def district_location(d: dict, at_large: bool) -> dict:
    """USAspending location filter for an atlas district: its ORIGINAL district, or the whole state if at-large."""
    loc = {"country": "USA", "state": d["region"]}
    if not at_large:
        loc["district_original"] = d["code"][2:]
    return loc


def per_person(amount: float | None, population: int | None) -> float | None:
    """Dollars per resident, or None when the atlas holds no population for the place."""
    if amount is None or not population or population <= 0:
        return None
    return round(amount / population, 2)


def footprint_share(county_amounts: dict[str, float], overlap_counties: set[str], known_counties: set[str]) -> tuple[bool, float | None, float]:
    """A DIAGNOSTIC, not a rule: (tested, share, dollars tested): the share of positive dollars, in counties the atlas knows, that fall in
    counties the atlas says the district touches. `tested` is False when less than half the dollars are in counties
    the atlas knows (Connecticut) or there are no dollars at all."""
    positive = {c: a for c, a in county_amounts.items() if a > 0}
    total = sum(positive.values())
    known = sum(a for c, a in positive.items() if c in known_counties)
    if total <= 0 or known < 0.5 * total:
        return False, None, known
    inside = sum(a for c, a in positive.items() if c in overlap_counties)
    return True, inside / known, known


def decide_district(usps: str, tested: bool = False, share: float | None = None) -> tuple[bool, str, str]:
    """(withhold?, reason_code, reason) for one congressional district.

    Figures are by ORIGINAL district: the lines in force when each FY2025-26 transaction was reported (118th Congress
    map until Jan 2025, 119th after). The atlas holds the 120th (2026) maps. So:
      * a state the atlas lists as redrawn for 2026 gets no district figures;
      * nor does a state whose 118th and 119th maps differ (EARLIER_REDRAWS; AL, LA and NC are in both lists);
      * in every other state the three maps are the same lines, and a district keeps its figures if at least
        FOOTPRINT_MIN of its dollars sit in counties the atlas says it touches (where that can be tested)."""
    if usps in REDRAWN_STATES:
        return True, "redrawn", (f"{usps}'s congressional map was redrawn for the 2026 election. USAspending files each "
                                 "FY2025-26 transaction under the district in force when it was reported (the 118th or "
                                 "119th Congress's lines), so its figure describes the old district, not this one.")
    if usps in EARLIER_REDRAWS:
        return True, "earlier_redraw", (f"{usps}'s congressional map changed between the 118th and 119th Congresses, and "
                                        "FY2025 began under the older lines, so part of the figure describes a different district.")
    if tested and share is not None and share < FOOTPRINT_MIN:
        return True, "footprint", (f"Only {share:.0%} of the dollars USAspending files under this district number sit in "
                                   "counties the 2026 district touches, so the figure does not describe this district.")
    return False, "ok", ""


# ---- the load --------------------------------------------------------------------------------------------------

def _pmap(fn, items, label: str):
    """Run fn over items on a few threads (the client's single limiter keeps the request rate polite)."""
    items = list(items)
    results, t0 = [], time.monotonic()
    pool = ThreadPoolExecutor(WORKERS)
    try:
        futures = [pool.submit(fn, it) for it in items]
        for done, f in enumerate(futures, 1):
            results.append(f.result())
            if done % 500 == 0:
                print(f"    {label}: {done:,}/{len(items):,} ({time.monotonic() - t0:,.0f}s)", flush=True)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)   # a refusal stops everything queued
    return results


def load_atlas(conn: sqlite3.Connection) -> dict:
    """What the atlas holds: states, counties, districts with names, populations, the county-district overlaps."""
    geo: dict[str, dict] = {}
    for r in conn.execute("SELECT id, level, code, name, full_name, region, population, vintage FROM geographies "
                          "WHERE country = 'US' AND level IN ('state', 'county', 'congressional_district')"):
        geo[r["id"]] = dict(r)
    overlaps: dict[str, set[str]] = defaultdict(set)
    for r in conn.execute("SELECT from_id, to_id FROM geo_links WHERE from_id LIKE 'us:county:%' "
                          "AND to_id LIKE 'us:congressional_district:%'"):
        overlaps[r["to_id"]].add(r["from_id"].rsplit(":", 1)[1])
    return {"geo": geo, "overlaps": overlaps}


def run(client: Client, atlas: dict, years=FISCAL_YEARS, limit: int | None = None, states: set[str] | None = None,
        check_only: bool = False) -> dict:
    geo = atlas["geo"]
    by_level: dict[str, dict[str, dict]] = {"state": {}, "county": {}, "congressional_district": {}}
    for g in geo.values():
        by_level[g["level"]][g["code"]] = g
    result: dict = {"years": list(years), "totals": {}, "misses": [], "agencies": {}, "recipients": {}, "left_out": {},
                    "withheld": {}, "district_check": {}, "stats": {}}

    # 1. one call per (level, year, award type): every place in the country at once
    print("Totals by place and award type:", flush=True)
    # (USAspending's own `district` layer is keyed on its "current" district, which does not locate the money: not used)
    layers = {"state": "state", "county": "county"}
    jobs = [(lv, fy, grp) for lv in layers for fy in years for grp in (None, *TYPE_GROUPS)]
    layer_data = dict(zip(jobs, _pmap(lambda j: parse_layer(client.request(
        "/api/v2/search/spending_by_geography/", geo_body(layers[j[0]], j[1], j[2]))), jobs, "layers")))
    state_usps = {g["region"]: g for g in by_level["state"].values()}
    for (lv, fy, grp), rows in layer_data.items():
        atype = grp or "total"
        for code, (name, amount) in rows.items():
            if lv == "state":
                g = state_usps.get(code)
            else:
                g = by_level[lv].get(code)
            if g is None:
                if atype == "total":
                    result["misses"].append({"level": lv, "fiscal_year": fy, "side": "usaspending_only", "code": code,
                                             "name": name, "obligations": amount,
                                             "note": miss_note(lv, code)})
                continue
            result["totals"][(g["id"], fy, atype)] = amount
    for lv in layers:
        for fy in years:
            seen = {gid for (gid, y, a) in result["totals"] if y == fy and a == "total" and geo[gid]["level"] == lv}
            for g in by_level[lv].values():
                if g["id"] not in seen:
                    result["misses"].append({"level": lv, "fiscal_year": fy, "side": "atlas_only", "code": g["code"],
                                             "name": g["full_name"] or g["name"], "obligations": None,
                                             "note": atlas_only_note(lv, g["code"])})

    # 2. districts, one at a time by ORIGINAL district: where do its dollars sit (county check), and its totals
    print("District footprint check and totals:", flush=True)
    county_codes = set(by_level["county"])
    districts = sorted(by_level["congressional_district"].values(), key=lambda g: g["id"])
    per_state = defaultdict(int)
    for d in districts:
        per_state[d["region"]] += 1
    if states:
        districts = [d for d in districts if d["region"] in states]
    if limit:
        districts = districts[:limit]
    span = [{"start_date": f"{min(years) - 1}-10-01", "end_date": f"{max(years)}-09-30"}]

    def footprint(d):
        at_large = per_state[d["region"]] == 1
        loc = district_location(d, at_large)
        if at_large:     # the district is the whole state
            check = (False, None, 0.0)
        else:
            rows = parse_layer(client.request("/api/v2/search/spending_by_geography/",
                                              geo_body("county", years[0], location=loc)))
            check = footprint_share({c: a for c, (n, a) in rows.items()}, atlas["overlaps"].get(d["id"], set()), county_codes)
        withhold, code, reason = decide_district(d["region"], check[0], check[1])
        totals = None
        if not withhold:
            totals = parse_over_time(client.request("/api/v2/search/spending_over_time/", {
                "group": "fiscal_year", "filters": {"time_period": span, "place_of_performance_locations": [loc]}}))
        return d, at_large, check, (withhold, code, reason), totals

    matched_districts, at_large_ids = [], set()
    for d, at_large, check, (withhold, code, reason), totals in _pmap(footprint, districts, "districts"):
        result["district_check"][d["id"]] = check
        if at_large:
            at_large_ids.add(d["id"])
        if withhold:
            result["withheld"][d["id"]] = (code, reason)
            continue
        matched_districts.append(d)
        for fy in years:
            if fy in (totals or {}):
                for atype, v in totals[fy].items():
                    result["totals"][(d["id"], fy, atype)] = v
            else:
                result["misses"].append({"level": "congressional_district", "fiscal_year": fy, "side": "atlas_only",
                                         "code": d["code"], "name": d["full_name"] or d["name"], "obligations": None,
                                         "note": "no USAspending transactions under this original district"})
    result["at_large"] = at_large_ids

    if check_only:
        return result

    # 3. agencies and recipients per geography and year (+ one call per geography naming the individuals)
    targets: list[dict] = []
    totals_pos = {(gid, fy) for (gid, fy, a), v in result["totals"].items() if a == "total" and v > 0}
    for g in by_level["state"].values():
        targets.append(g)
    for g in by_level["county"].values():
        if any((g["id"], fy) in totals_pos for fy in years):
            targets.append(g)
    targets += matched_districts
    if states:
        targets = [g for g in targets if g["region"] in states]
    if limit:
        targets = targets[: limit * 3]
    print(f"Agencies and recipients for {len(targets):,} places:", flush=True)

    def location(g):
        if g["level"] == "congressional_district":
            return district_location(g, g["id"] in at_large_ids)
        loc = {"country": "USA", "state": g["region"]}
        if g["level"] == "county":
            loc["county"] = g["code"][2:]
        return loc

    def one(g):
        loc = location(g)
        span = [{"start_date": f"{min(years) - 1}-10-01", "end_date": f"{max(years)}-09-30"}]
        ind = client.request("/api/v2/search/spending_by_category/recipient/", category_body(
            "recipient", {"time_period": span, "place_of_performance_locations": [loc],
                          "recipient_type_names": ["individuals"]}, 100))
        individual_ids = {r["recipient_id"] for r in ind.get("results", []) if r.get("recipient_id")}
        out = {}
        for fy in years:
            f = {"time_period": fy_range(fy), "place_of_performance_locations": [loc]}
            ag = client.request("/api/v2/search/spending_by_category/awarding_agency/",
                                category_body("awarding_agency", f, TOP_AGENCIES + 3))
            rc = client.request("/api/v2/search/spending_by_category/recipient/",
                                category_body("recipient", f, RECIPIENT_FETCH))
            out[fy] = (parse_agencies(ag.get("results", [])), parse_recipients(rc.get("results", []), individual_ids))
        return g["id"], out

    for gid, out in _pmap(one, targets, "places"):
        for fy, (ag, (rc, left_amount, left_rows)) in out.items():
            result["agencies"][(gid, fy)] = ag
            result["recipients"][(gid, fy)] = rc
            result["left_out"][(gid, fy)] = (left_amount, left_rows)
    result["targets"] = [g["id"] for g in targets]
    return result


def atlas_only_note(level: str, code: str) -> str:
    if level == "county" and code.startswith("09"):
        return ("Connecticut planning regions: USAspending reports the eight old counties, which do not nest in the "
                "atlas's nine planning regions, so there are no figures")
    return "no USAspending row under this code"


def miss_note(level: str, code: str) -> str:
    if level == "county" and code.startswith("09"):
        return "Connecticut: USAspending reports the eight old counties; the atlas uses the nine 2022 planning regions"
    if level == "congressional_district" and code[2:] in ("90", "98", ""):
        return "USAspending's 'multiple districts' bucket or no district assigned"
    if level == "county" and code[:2] in ("60", "66", "69", "78"):
        return "US territory the atlas does not hold"
    return "code not in the atlas"


def write(result: dict, atlas: dict, path: Path, started: float, client: Client) -> dict:
    geo = atlas["geo"]
    tmp = path.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(tmp)
    c.executescript(SCHEMA)
    years = result["years"]
    meta = {**SOURCE, "fiscal_years": json.dumps(years), "loaded_at": now(),
            "fiscal_year_notes": json.dumps({
                str(y): (f"Oct 1 {y - 1} to Sep 30 {y}." + (" Department of Defense contract actions are published "
                         "with a 90-day delay, so the last weeks of this year may still be incomplete." if y == max(years) else ""))
                for y in years}),
            "geography": "place of performance (where the money is spent), not where the recipient is based",
            "measure": ("Federal obligations: the sum of federal_action_obligation over USAspending transactions with an "
                        "action date in the fiscal year. Loans count the subsidy cost, not the face value. Negative "
                        "amounts are deobligations."),
            "district_basis": ("Congressional district figures use USAspending's ORIGINAL district (as reported when each "
                               "transaction was made), filtered one district at a time; its 'current' district field was "
                               "found not to locate the money and is not used. At-large districts take the state's figures."),
            "recipient_note": ("Top organisations only. Individuals, redacted and aggregated rows are left out; DUNS numbers "
                               "are not stored.")}
    c.executemany("INSERT INTO spending_meta VALUES (?,?)", meta.items())
    stored = {gid for (gid, fy, a) in result["totals"]} - set(result["withheld"])
    for gid in stored | set(result["withheld"]):
        g = geo[gid]
        c.execute("INSERT INTO spending_geo VALUES (?,?,?,?,?,?)",
                  (gid, g["level"], g["full_name"] or g["name"], g["region"], g["population"], g["vintage"]))
    c.executemany("INSERT INTO spending_totals VALUES (?,?,?,?)",
                  [(gid, fy, a, round(v, 2)) for (gid, fy, a), v in result["totals"].items() if gid in stored])
    for (gid, fy), rows in result["agencies"].items():
        c.executemany("INSERT INTO spending_agencies VALUES (?,?,?,?,?,?)",
                      [(gid, fy, i, r["agency"], r["agency_code"], r["obligations"]) for i, r in enumerate(rows, 1)])
    for (gid, fy), rows in result["recipients"].items():
        c.executemany("INSERT INTO spending_recipients VALUES (?,?,?,?,?,?)",
                      [(gid, fy, i, r["recipient"], r["uei"], r["obligations"]) for i, r in enumerate(rows, 1)])
    c.executemany("INSERT INTO spending_recipients_left_out VALUES (?,?,?,?)",
                  [(gid, fy, a, n) for (gid, fy), (a, n) in result["left_out"].items()])
    c.executemany("INSERT INTO spending_withheld VALUES (?,?,?,?)",
                  [(gid, geo[gid]["level"], code, reason) for gid, (code, reason) in result["withheld"].items()])
    at_large = result.get("at_large", set())
    c.executemany("INSERT INTO spending_district_check VALUES (?,?,?,?,?)",
                  [(gid, int(t), s, d, int(gid in at_large)) for gid, (t, s, d) in result["district_check"].items()])
    c.executemany("INSERT INTO spending_misses VALUES (?,?,?,?,?,?,?)",
                  [(m["level"], m["fiscal_year"], m["side"], m["code"], m["name"], m["obligations"], m["note"])
                   for m in result["misses"]])
    c.executemany("INSERT INTO spending_meta VALUES (?,?)", [
        ("api_calls_this_load", str(client.calls)), ("cache_hits_this_load", str(client.hits)),
        ("load_seconds", str(round(time.monotonic() - started)))])
    c.commit()
    c.close()
    os.replace(tmp, path)
    return meta


def merge(src: Path, dst: Path) -> list[str]:
    """Copy the spending_ tables of a built file into another SQLite file (for example an atlas.extra.db that already
    holds other branches' tables), replacing only spending_ tables, in one transaction. Returns the tables copied."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(dst)
    try:
        c.execute("ATTACH DATABASE ? AS src", (str(src),))
        tables = [r[0] for r in c.execute("SELECT name FROM src.sqlite_master WHERE type = 'table' AND name LIKE 'spending\\_%' ESCAPE '\\' ORDER BY name")]
        if not tables:
            raise SystemExit(f"{src} holds no spending_ tables")
        old = [r[0] for r in c.execute("SELECT name FROM main.sqlite_master WHERE type = 'table' AND name LIKE 'spending\\_%' ESCAPE '\\'")]
        c.execute("BEGIN")
        for t in old:
            c.execute(f'DROP TABLE main."{t}"')
        # (executescript would commit midway, so the schema runs statement by statement)
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                c.execute(stmt)
        for t in tables:
            c.execute(f'INSERT INTO main."{t}" SELECT * FROM src."{t}"')
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise
    finally:
        c.close()
    return tables


def summarize(result: dict, atlas: dict) -> None:
    geo = atlas["geo"]
    print("\nMatch rates (atlas geographies with a USAspending figure):")
    for lv in ("state", "county", "congressional_district"):
        n = sum(1 for g in geo.values() if g["level"] == lv)
        for fy in result["years"]:
            have = sum(1 for (gid, y, a) in result["totals"] if y == fy and a == "total" and geo[gid]["level"] == lv)
            miss = [m for m in result["misses"] if m["level"] == lv and m["fiscal_year"] == fy and m["side"] == "usaspending_only"]
            print(f"  {lv:<24} FY{fy}: {have:,}/{n:,} atlas rows matched; {len(miss)} USAspending codes not in atlas "
                  f"(${sum(m['obligations'] for m in miss) / 1e9:,.1f}B)")
    w = defaultdict(int)
    for code, _ in result["withheld"].values():
        w[code] += 1
    print(f"  districts withheld: {dict(w)}; with figures: {sum(1 for g in geo.values() if g['level'] == 'congressional_district') - len(result['withheld'])}")


def verify(path: Path, client: Client, states: tuple[str, ...] = ("TX", "PA", "WY")) -> None:
    """Print the loaded totals beside figures USAspending publishes itself: the national total per fiscal year (its
    Spending over Time chart) and, for a few states, the state profile page's total and its split by award type."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    years = json.loads(c.execute("SELECT value FROM spending_meta WHERE key = 'fiscal_years'").fetchone()[0])
    print("National total (USAspending 'Spending over Time', all award types, all places) vs loaded:")
    for fy in years:
        pub = client.request("/api/v2/search/spending_over_time/", {"group": "fiscal_year", "filters": {"time_period": fy_range(fy)}})
        pub_total = pub["results"][0]["aggregated_amount"]
        loaded = c.execute("SELECT SUM(t.obligations) FROM spending_totals t JOIN spending_geo g ON g.geo_id = t.geo_id "
                           "WHERE g.level = 'state' AND t.fiscal_year = ? AND t.award_type = 'total'", (fy,)).fetchone()[0]
        other = c.execute("SELECT SUM(obligations) FROM spending_misses WHERE level = 'state' AND side = 'usaspending_only' "
                          "AND fiscal_year = ?", (fy,)).fetchone()[0] or 0
        print(f"  FY{fy}: published ${pub_total / 1e9:,.1f}B | loaded 52 atlas states ${loaded / 1e9:,.1f}B "
              f"+ territories/unassigned not in the atlas ${other / 1e9:,.1f}B = ${(loaded + other) / 1e9:,.1f}B "
              f"({(loaded + other) / pub_total:.2%} of published; the rest is spending abroad)")
    print("State profile pages (USAspending 'State Profile', total prime award obligations) vs loaded:")
    split = {"contracts": "contracts", "grants": "grants", "loans": "loans", "direct_payments": "direct_payments",
             "other": "other_financial_assistance"}
    for usps in states:
        row = c.execute("SELECT geo_id FROM spending_geo WHERE level = 'state' AND region = ?", (usps,)).fetchone()
        fips = row[0].rsplit(":", 1)[1]
        for fy in years:
            prof = client.request(f"/api/v2/recipient/state/{fips}/?year={fy}")
            awards = {a["type"]: a["amount"] for a in client.request(f"/api/v2/recipient/state/awards/{fips}/?year={fy}")}
            mine = dict(c.execute("SELECT award_type, obligations FROM spending_totals WHERE geo_id = ? AND fiscal_year = ?",
                                  (row[0], fy)).fetchall())
            parts = ", ".join(f"{k} {mine.get(k, 0) / 1e9:,.2f} vs {awards.get(v, 0) / 1e9:,.2f}" for k, v in split.items())
            print(f"  {usps} FY{fy}: loaded ${mine['total'] / 1e9:,.3f}B vs published ${prof['total_prime_amount'] / 1e9:,.3f}B "
                  f"(diff ${(mine['total'] - prof['total_prime_amount']):,.0f}); by type ($B, loaded vs published): {parts}")
    print("Counties and districts against their state's total (share of state dollars that sit in a county / a district):")
    for lv in ("county", "congressional_district"):
        for fy in years:
            st = c.execute("SELECT SUM(obligations) FROM spending_totals t JOIN spending_geo g USING (geo_id) WHERE g.level = 'state' "
                           "AND award_type = 'total' AND fiscal_year = ?", (fy,)).fetchone()[0]
            sm = c.execute("SELECT SUM(obligations) FROM spending_totals t JOIN spending_geo g USING (geo_id) WHERE g.level = ? "
                           "AND award_type = 'total' AND fiscal_year = ?", (lv, fy)).fetchone()[0]
            print(f"  {lv} FY{fy}: ${sm / 1e9:,.1f}B of ${st / 1e9:,.1f}B ({sm / st:.1%})")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--years", default=",".join(map(str, FISCAL_YEARS)), help="Fiscal years, comma-separated")
    p.add_argument("--states", help="Comma-separated USPS codes (testing)")
    p.add_argument("--limit", type=int, help="Only the first N districts / 3N places (testing)")
    p.add_argument("--out", help="Output file (default: ATLAS_EXTRA_DB)")
    p.add_argument("--check-only", action="store_true", help="Stop after the district map check and print it")
    p.add_argument("--verify", action="store_true", help="Compare the written file with figures USAspending publishes, then exit")
    p.add_argument("--offline", action="store_true", help="Use only cached responses")
    p.add_argument("--merge-from", help="Copy the spending_ tables of this built file into --out (other tables untouched), then exit")
    a = p.parse_args(argv)
    years = tuple(int(y) for y in a.years.split(","))
    if a.merge_from:
        out = Path(a.out) if a.out else extra_db_path()
        print(f"Copied {', '.join(merge(Path(a.merge_from), out))} into {out}")
        return
    if a.verify:
        verify(Path(a.out) if a.out else extra_db_path(), Client(offline=a.offline))
        return
    started = time.monotonic()
    atlas_conn = connect(DB_PATH, readonly=True)
    atlas = load_atlas(atlas_conn)
    client = Client(offline=a.offline)
    try:
        result = run(client, atlas, years, a.limit, set(a.states.upper().split(",")) if a.states else None,
                     check_only=a.check_only)
    except Throttled as e:
        print(f"STOPPED: {e}", file=sys.stderr)
        raise SystemExit(2)
    if a.check_only:
        for gid, (t, sh, d) in sorted(result["district_check"].items(), key=lambda kv: (kv[1][1] is None, kv[1][1] or 0)):
            print(f"  {gid[-4:]} {atlas['geo'][gid]['region']} tested={t} share={sh if sh is None else round(sh, 3)} "
                  f"${d / 1e6:,.0f}M {result['withheld'].get(gid, ('',))[0]}")
        print(f"{client.calls:,} API calls, {client.hits:,} cache hits, {time.monotonic() - started:,.0f}s")
        return
    out = Path(a.out) if a.out else extra_db_path()
    write(result, atlas, out, started, client)
    summarize(result, atlas)
    print(f"\nWrote {out} ({out.stat().st_size / 1e6:,.1f} MB); {client.calls:,} API calls, {client.hits:,} cache hits, "
          f"{time.monotonic() - started:,.0f}s")


if __name__ == "__main__":
    main()
