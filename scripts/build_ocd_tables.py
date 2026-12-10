"""Rebuild and re-check src/election_atlas/ocd_ids.json, the checked exceptions behind the API's `ocd_id` field.

    uv run python scripts/build_ocd_tables.py --csv <country-us.csv> [--db <atlas.db>] [--check]

The CSV is identifiers/country-us.csv from github.com/opencivicdata/ocd-division-ids (the officials ingest keeps a
copy in data/cache/ocd-division-ids-us.csv). The atlas is opened read-only. For every US state, congressional
district, state legislative district, county and incorporated place, the id the naming rule gives
(election_atlas.api.ocd_rule) is compared with the published list:
  * a place whose published id (by Census GEOID) differs from the rule's goes in `place_as` with the published id;
  * a place with no published id for its GEOID goes in `place_none`, and gets no ocd_id;
  * any other geography whose rule-made id is not in the published list goes in `none`.
A city's council districts or a county's board districts go in `local` only when the labels the atlas holds are
exactly the set published under that city or county ('.../place:seattle/council_district' for labels 1 to 7).
--check writes nothing: it recomputes every id as the API would and fails if one is not a published id.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import sqlite3
import sys
from pathlib import Path

from election_atlas import api

OUT = Path(__file__).resolve().parents[1] / "src" / "election_atlas" / "ocd_ids.json"
RULE_LEVELS = ("state", "congressional_district", "state_senate_district", "state_house_district", "county", "place")
LOCAL_TYPES = {"council_district": ("council_district", "ward"),
               "county_district": ("council_district", "commissioner_district")}
DC_CITY = "us:place:1150000"   # Washington city is the District itself in the published list


def published(path: str):
    ids, by_geoid = {}, collections.defaultdict(set)
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("validThrough"):
                continue   # retired ids
            ids[r["id"]] = r
            g = (r.get("census_geoid") or "").strip()
            if g.startswith(("place-", "cd-")):
                by_geoid[g].add(r["id"])
    children = collections.defaultdict(lambda: collections.defaultdict(set))
    for i in ids:
        parent, _, last = i.rpartition("/")
        kind, _, label = last.partition(":")
        children[parent][kind].add(label)
    return ids, by_geoid, children


def rows(conn, levels):
    q = ",".join("?" * len(levels))
    for r in conn.execute(f"SELECT id, level, code, name, region, parent_id, extra FROM geographies WHERE country = 'US' "
                          f"AND level IN ({q}) ORDER BY id", levels):
        d = dict(r)
        d["extra"] = json.loads(d["extra"] or "{}")
        yield d


def build(conn, ids, by_geoid, children) -> dict:
    none, place_as, place_none, local = [], {}, [], {}
    for g in rows(conn, RULE_LEVELS):
        rule = api.ocd_rule(g)
        if rule is None:
            continue
        if g["level"] == "place":
            pub = by_geoid.get("place-" + g["code"], set())
            if rule in pub:
                continue
            if len(pub) == 1:
                place_as[g["code"]] = next(iter(pub))
            else:
                place_none.append(g["code"])
        elif rule not in ids:
            none.append(g["id"])
    groups = collections.defaultdict(list)
    for g in rows(conn, tuple(LOCAL_TYPES)):
        groups[(g["level"], g["parent_id"])].append(g)
    for (level, parent), ds in sorted(groups.items()):
        pub = by_geoid.get("place-" + parent.split(":")[2], set())
        prefix = f"{api.OCD_US}/district:dc" if parent == DC_CITY else next(iter(pub)) if len(pub) == 1 else None
        if not prefix:
            continue
        ours = {api.local_label(g["code"], g["extra"]) for g in ds}
        hits = [k for k in LOCAL_TYPES[level] if children.get(prefix, {}).get(k) == ours]
        if len(hits) > 1:   # both spellings published: take the one the atlas's own names use
            wards = all(g["name"].lower().startswith("ward") for g in ds)
            hits = [k for k in hits if (k == "ward") == wards][:1]
        if len(hits) == 1 and len(ours) == len(ds):
            local[parent] = f"{prefix}/{hits[0]}"
    return {"about": "Checked exceptions for election_atlas.api.ocd_id. Rebuild with scripts/build_ocd_tables.py.",
            "published_list": "github.com/opencivicdata/ocd-division-ids identifiers/country-us.csv",
            "none": sorted(none), "place_as": dict(sorted(place_as.items())), "place_none": sorted(place_none),
            "local": dict(sorted(local.items()))}


def check(conn, ids, by_geoid) -> int:
    """Every id the API would send must be a published id, and the published one for its GEOID where there is one."""
    api._ocd_tables.cache_clear()
    with_id, without, bad = collections.Counter(), collections.Counter(), []
    for g in rows(conn, RULE_LEVELS + tuple(LOCAL_TYPES)):
        o = api.ocd_id(g)
        if o is None:
            without[g["level"]] += 1
            continue
        with_id[g["level"]] += 1
        prefix = {"place": "place-", "county": "place-", "congressional_district": "cd-"}.get(g["level"])
        pub = by_geoid.get(prefix + g["code"], set()) if prefix else set()
        if o not in ids or (pub and o not in pub):
            bad.append((g["id"], o, sorted(pub)))
    for level in RULE_LEVELS + tuple(LOCAL_TYPES):
        print(f"{level:24} with ocd_id {with_id[level]:>6,}   without {without[level]:>6,}")
    for b in bad[:40]:
        print("NOT PUBLISHED:", b)
    return len(bad)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--csv", required=True)
    p.add_argument("--db", default=None, help="atlas database (default: ATLAS_DB)")
    p.add_argument("--check", action="store_true")
    a = p.parse_args()
    from election_atlas.db import DB_PATH
    conn = sqlite3.connect(f"file:{a.db or DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ids, by_geoid, children = published(a.csv)
    if not a.check:
        t = build(conn, ids, by_geoid, children)
        OUT.write_text(json.dumps(t, indent=0, ensure_ascii=False, separators=(",", ": ")) + "\n")
        print(f"wrote {OUT.name}: {len(t['place_as'])} places renamed, {len(t['place_none'])} places without, "
              f"{len(t['none'])} others without, {len(t['local'])} cities and counties with local districts")
    bad = check(conn, ids, by_geoid)
    sys.exit(f"{bad} ids are not in the published list" if bad else 0)


if __name__ == "__main__":
    main()
