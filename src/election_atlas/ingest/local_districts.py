"""City council districts and wards, and county board districts, each from that government's own GIS layer.

Registry: local_district_sources.json (one entry per city or county, researched and verified by hand: the layer was
queried, its feature count matched the number of seats, and the publisher is the government itself). There is no
national file for these, so coverage is the largest cities and counties first and grows entry by entry.

Levels:
  council_district   a city/town council district or ward (a consolidated city-county's council too).
                     id 'us:council_district:<parent code>-<district>', e.g. 'us:council_district:0667000-3'
                     (San Francisco supervisorial district 3); parent = the city ('us:place:0667000').
                     A town or township with no place row is the parent itself
                     ('us:county_subdivision:4209100156' -> 'us:council_district:4209100156-7').
  county_district    a county supervisor / commissioner / council / legislature district.
                     id 'us:county_district:<county FIPS>-<district>'; parent = the county.

Each district gets its 2020 population (blocks whose internal point falls inside it), a link from every ZIP and
every voting precinct it shares residents with (zcta -> district and precinct -> district, weight = share of the
ZIP's or precinct's 2020 population living in the district), and `officials` rows for its sitting member(s): from the layer's own member field when it has one, else from the
official roster page named in `members_source`. Bodies elected entirely at large have no districts and are skipped.

An entry with `"multi": true` is one official layer holding many cities' districts (a state GIS office's municipal
wards, a county's or regional agency's council districts). It is split by `jurisdiction_field`; each city is matched
to its atlas row by `place_fips_field` or by name, and loaded like a single-city entry. A city with its own entry
keeps that one.

Run after `places` and `zcta`: `uv run python -m election_atlas.ingest local [--states CA,IL]`.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from importlib import resources

import numpy as np
import shapely
from pyproj import Geod

from election_atlas import boundaries
from election_atlas.db import now

from . import geom
from .common import Run, Source
from .crosswalk import _state_assignments, block_attributes
from .us import STATES, USPS_TO_FIPS
from .zcta import _block_zctas, _split_relationship

LEVEL = {"council_district": "council_district", "county_district": "county_district"}
MIN_WEIGHT = 0.0005
GEOD = Geod(ellps="WGS84")
TITLES = re.compile(r"^(hon\.?|honorable|council\s?member|councilmember|councilman|councilwoman|councilor|councillor|"
                    r"alderman|alderwoman|alderperson|alder|ald\.|supervisor|commissioner|legislator|dr\.|mr\.|mrs\.|ms\.)\s+",
                    re.I)

SRC_LINKS = Source(
    "us-local-district-block-links", "ZIP code and precinct links to city council and county board districts (2020 blocks)",
    "U.S. Census Bureau; district lines from each city or county", "https://www.census.gov/geographies/reference-files.html",
    "Public domain (U.S. Census Bureau) for the blocks; see each district's own source for its lines",
    "Districts: each government's current map; blocks: 2020", 365,
    notes="zcta -> council_district / county_district weight: share of the ZIP's 2020 population living in the "
          "district; precinct -> district weight: share of the precinct's. District population is the 2020 Census "
          "count of blocks whose internal point lies inside it.")


def registry() -> dict:
    path = resources.files("election_atlas.ingest").joinpath("local_district_sources.json")
    return json.loads(path.read_text()) if path.is_file() else {"sources": []}


def usable(s: dict) -> bool:
    return bool(s.get("available") and not s.get("at_large_only") and s.get("download_url") and s.get("district_field")
                and (s.get("parent_id") or s.get("multi")) and s.get("kind") in LEVEL
                and s.get("commercial_ok") != "no" and not s.get("hold"))


def _slug(v: object) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(v).lower()).strip("-")


LABEL = (r"(?:(?:city|county)\s+)?(?:(?:council|commission(?:er)?s?|supervisor(?:ial)?|aldermanic|alderman|legislative|"
         r"magisterial|election|single[- ]member)\s+)?(?:district|dist\.?|ward|precinct|zone)")
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10, "xi": 11, "xii": 12}


WORDS = {w: i + 1 for names in (("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"),
                                ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
                                 "eleventh", "twelfth")) for i, w in enumerate(names)}


def _core(value: object) -> str:
    """The part of a district value that tells it from its neighbours: 'Ward 03' -> '03', '1st Supervisorial
    District' -> '1st', 'Council District C' -> 'C', 'Braddock' -> 'Braddock'."""
    s = "" if value is None else re.sub(r"\s+", " ", str(value)).strip()
    if re.fullmatch(r"-?\d+\.0+", s):
        return s.split(".")[0]
    core = re.sub(rf"^{LABEL}\s*(?:no\.?|number|#)?\s*", "", s, flags=re.I)
    core = re.sub(rf"\s*{LABEL}$", "", core, flags=re.I).strip(" -:")
    return core or s


def is_roman(values) -> bool:
    """True when a government numbers its districts I, II, III... (Waco, Greeley), not A, B, C... I (Houston)."""
    cores = {_core(v).lower() for v in values}
    return bool(cores) and cores <= set(ROMAN) and "ii" in cores


def district_code(value: object, roman: bool = False) -> str:
    """'District 3', 'Ward 03', 3.0, '3rd Supervisorial District', 'CD 12' -> '3', '3', '3', '3', '12';
    'Braddock' -> 'braddock'; '4A' -> '4a'; 'Ward C' -> 'c'; with roman=True 'III' -> '3'."""
    core = _core(value)
    if roman and core.lower() in ROMAN:
        return str(ROMAN[core.lower()])
    if core.lower() in WORDS:   # 'DISTRICT FOUR', 'First Ward'
        return str(WORDS[core.lower()])
    m = re.fullmatch(r"0*(\d+)(?:st|nd|rd|th)?\s*([A-Za-z]?)", core, re.I)
    if m:
        return f"{int(m.group(1))}{m.group(2).lower()}"
    m = re.search(r"(\d+)\s*([A-Za-z]?)\s*$", core)
    if m and not re.search(r"[A-Za-z]{2,}\s*\d+\s*[A-Za-z]{2,}", core):
        return f"{int(m.group(1))}{m.group(2).lower()}"
    return _slug(core)


def district_name(value: object, label: str, roman: bool = False) -> str:
    """What to call one district: 'District 3', 'Ward 42', 'District C', 'Ward III', 'Braddock District'."""
    core = _core(value)
    code = district_code(value, roman)
    if roman and core.lower() in ROMAN:
        return f"{label} {core.upper()}"
    if re.fullmatch(r"\d+[a-z]?", code) or re.fullmatch(r"[a-z]", code):
        return f"{label} {code.upper()}"
    words = core.title() if (core.isupper() and len(core) > 2) or core.islower() else core
    return words if label.lower() in words.lower() else f"{words} {label}"


def _join_body(body: str, name: str) -> str:
    """'City Council' + 'Council District 33' -> 'City Council District 33' (no doubled word)."""
    last = body.split()[-1] if body.split() else ""
    if last and name.lower().startswith(last.lower() + " "):
        return f"{body} {name[len(last):].strip()}"
    return f"{body} {name}"


def _full_name(home: str, body: str, name: str) -> str:
    """'Richland County' + 'County Council' + 'District 4' -> 'Richland County Council District 4' (not 'County
    County'); a body that already names its government ('Metropolitan King County Council') stands alone."""
    joined = _join_body(body, name)
    if home.lower() in body.lower():
        return joined
    hw, bw = home.split(), joined.split()
    if hw and bw and hw[-1].lower() == bw[0].lower() and hw[-1].lower() in ("county", "parish"):
        joined = " ".join(bw[1:])
    return f"{home} {joined}"


def clean_member(name: object) -> str | None:
    s = re.sub(r"\s+", " ", str(name or "")).strip(" ,;-")
    for _ in range(3):
        s = TITLES.sub("", s)
    if not s or s.lower() in ("vacant", "tbd", "n/a", "none", "null", "open seat", "open"):
        return None
    return s.title() if s.isupper() else s


def source_for(s: dict) -> Source:
    county = s["kind"] == "county_district"
    what = f"{s['jurisdiction']}{' County' if county and 'county' not in s['jurisdiction'].lower() else ''}, {s['state']}"
    return Source(
        f"us-{'county-board' if county else 'council'}-{s['state'].lower()}-{_slug(s['jurisdiction'])}",
        f"{what}: {s.get('body') or ('county board' if county else 'city council')} districts"[:200],
        s.get("publisher") or what, s.get("dataset_page") or s["download_url"],
        s.get("license") or "none stated", s.get("vintage") or "current", 180,
        notes=" ".join(x for x in (
            f"Layer: {s['download_url']}.",
            f"Members: {'the layer itself' if s.get('members_source') == 'layer' else s.get('members_source') or 'not recorded'}"
            f" (read {s.get('reviewed') or ''}).".replace(" (read ).", "."),
            s.get("notes") or "") if x)[:900])


def _area_sqmi(g) -> float | None:
    try:
        return round(abs(GEOD.geometry_area_perimeter(g)[0]) / 2589988.11, 3)
    except Exception:
        return None


class Blocks:
    """One state's 2020 blocks as arrays, loaded once per run."""

    _cache: dict[str, "Blocks"] = {}

    def __init__(self, fips: str):
        battrs = block_attributes(fips)
        self.ids = list(battrs)
        self.pop = np.array([battrs[b][0] for b in self.ids])
        self.lat = np.array([battrs[b][2] for b in self.ids])
        self.lon = np.array([battrs[b][3] for b in self.ids])
        self.zctas = _block_zctas(fips)
        assign = _state_assignments(fips, STATES[fips][0])
        self.precinct = {b: a["precinct"] for b, a in assign.items() if a.get("precinct")}
        self.precinct_pop: dict[str, int] = defaultdict(int)   # 2020 residents per precinct, from the same blocks
        for b, pid in self.precinct.items():
            if b in battrs:
                self.precinct_pop[pid] += battrs[b][0]

    @classmethod
    def of(cls, fips: str) -> "Blocks":
        if fips not in cls._cache:
            cls._cache.clear()   # one state in memory at a time (California alone is ~520k blocks)
            cls._cache[fips] = cls(fips)
        return cls._cache[fips]


def _load(s: dict) -> geom.Layer:
    layer = geom.load({**s, "format": "geojson" if s.get("format") == "socrata_geojson" else s["format"]})
    d = s.get("derive")
    if d:   # one column holds both, e.g. 'Lenexa Ward 3': split it into `_jurisdiction` and `_district`
        pat = re.compile(d["pattern"], re.I)
        for a in layer.attrs:
            m = pat.search(str(a.get(d["field"]) or "").strip())
            g = m.groupdict() if m else {}
            a["_jurisdiction"] = (g.get("jurisdiction") or "").strip() or None
            a["_district"] = (g.get("district") or "").strip() or None
    return layer


SUFFIX = re.compile(r"\s+(city|town|township|borough|village|municipality)$", re.I)


def expand_multi(conn: sqlite3.Connection, s: dict, taken: set[str]) -> tuple[list[tuple[dict, geom.Layer]], list[str]]:
    """Split a many-cities layer into one (entry, layer) per city that is in the atlas and has no entry of its own.
    Returns them with the names that could not be matched."""
    layer = _load(s)
    fips = USPS_TO_FIPS[s["state"]]
    county = s["kind"] == "county_district"   # a statewide file of county commissioner districts
    if county:
        places = conn.execute("SELECT id, name, population FROM geographies WHERE level = 'county' AND region = ?",
                              (s["state"],)).fetchall()
    else:
        places = conn.execute("SELECT id, name, population FROM geographies WHERE level = 'place' AND region = ? "
                              "AND json_extract(extra, '$.incorporated') = 1", (s["state"],)).fetchall()
    by_name: dict[str, list] = defaultdict(list)
    for r in places:
        by_name[r["name"].lower()].append(r)
        if county:   # 'MUSKOGEE' in the layer, 'Muskogee County' in the atlas
            by_name[re.sub(r"\s+(county|parish|borough)$", "", r["name"].lower())].append(r)
    known = {r["id"] for r in places}
    groups: dict[str, list[int]] = defaultdict(list)
    for i, a in enumerate(layer.attrs):
        v = a.get(s["jurisdiction_field"])
        if v is not None and str(v).strip():
            groups[str(v).strip()].append(i)
    skip = {x.lower() for x in s.get("skip_jurisdictions", [])}
    alias = {k.lower(): v for k, v in (s.get("jurisdiction_names") or {}).items()}
    out, missed = [], []
    least = int(s.get("min_districts", 2))   # one "district" for a whole government is an at-large body
    for raw, ix in sorted(groups.items()):
        if raw.lower() in skip:
            continue
        if len({str(layer.attrs[i].get(s["district_field"]) or "").strip() for i in ix} - {""}) < least:
            continue
        name = alias.get(raw.lower()) or (raw.title() if raw.isupper() or raw.islower() else raw)
        pid = None
        code = str(layer.attrs[ix[0]].get(s["place_fips_field"]) or "").strip() if s.get("place_fips_field") else ""
        ccode = str(layer.attrs[ix[0]].get(s["county_fips_field"]) or "").strip() if s.get("county_fips_field") else ""
        if code and f"us:place:{fips}{code.zfill(5)}" in known:
            pid = f"us:place:{fips}{code.zfill(5)}"
        elif ccode and f"us:county:{fips}{ccode.zfill(3)[-3:]}" in known:
            pid, code = f"us:county:{fips}{ccode.zfill(3)[-3:]}", ccode
        else:
            for cand in dict.fromkeys((name.lower(), SUFFIX.sub("", name).lower())):
                hits = by_name.get(cand, [])
                if len(hits) == 1:
                    pid = hits[0]["id"]
                    name = hits[0]["name"]
                    break
        if pid is None:
            missed.append(raw)
            continue
        if pid in taken:
            continue
        one = {k: v for k, v in s.items() if k not in ("multi", "jurisdiction_field", "place_fips_field",
                                                       "county_fips_field", "seats", "derive", "min_districts")}
        atlas_name = conn.execute("SELECT name FROM geographies WHERE id = ?", (pid,)).fetchone()[0]
        if county:   # entries name a county without the word, e.g. 'Muskogee'
            atlas_name = re.sub(r"\s+(County|Parish|Borough)$", "", atlas_name)
        one.update(jurisdiction=atlas_name if (code or county) else name, parent_id=pid)
        if s.get("website_field"):
            url = next((str(layer.attrs[i].get(s["website_field"]) or "").strip() for i in ix
                        if str(layer.attrs[i].get(s["website_field"]) or "").strip().startswith("http")), None)
            if url:
                one["council_url"] = url
        out.append((one, geom.Layer([layer.attrs[i] for i in ix], layer.geoms[ix])))
    return out, missed


def load_districts(s: dict, layer: geom.Layer | None = None) -> tuple[list[str], list[str], list, dict[str, list[str]]]:
    """(codes, names, shapes, members by code) for one registry entry, districts dissolved by code."""
    layer = layer or _load(s)
    field, label = s["district_field"], s.get("district_label") or "District"
    groups: dict[str, list[int]] = {}
    rows = [(i, a.get(field)) for i, a in enumerate(layer.attrs)
            if a.get(field) is not None and str(a.get(field)).strip() != ""
            and layer.geoms[i] is not None and not layer.geoms[i].is_empty]
    roman = is_roman(raw for _, raw in rows)
    for i, raw in rows:
        groups.setdefault(district_code(raw, roman), []).append(i)
    skip = {district_code(x, roman) for x in s.get("skip_districts", [])}
    codes = [c for c in sorted(groups, key=lambda c: (not c[:1].isdigit(), int(re.match(r"\d+", c).group()) if c[:1].isdigit() else 0, c))
             if c and c not in skip]
    names, shapes, members = [], [], {}
    listed: dict[str, list[str]] = defaultdict(list)
    for m in s.get("members") or []:
        nm = None if m.get("vacant") else clean_member(m.get("name"))
        if nm:
            listed[district_code(m.get("district"), roman)].append(nm)
    for c in codes:
        ix = groups[c]
        names.append(s.get("names", {}).get(c) or district_name(layer.attrs[ix[0]].get(field), label, roman))
        shapes.append(shapely.union_all(layer.geoms[ix]) if len(ix) > 1 else layer.geoms[ix[0]])
        who = listed.get(c, [])
        if not who and s.get("member_field") and s.get("members_source") == "layer":
            fields = [f.strip() for f in s["member_field"].split("+")]   # 'First + Last' joins two columns
            who = [n for n in dict.fromkeys(
                clean_member(" ".join(str(layer.attrs[i].get(f) or "") for f in fields)) for i in ix) if n]
        members[c] = who
    return codes, names, shapes, members


def ingest_one(conn: sqlite3.Connection, s: dict, zpop: dict[str, int], reviewed: str,
               layer: geom.Layer | None = None, shared: Run | None = None) -> dict:
    """Load one government's districts. `shared` is the open Run of a many-city layer: its cities are all recorded
    under that one source (a statewide ward file is one source, not 250), and each is committed as it lands."""
    parent = conn.execute("SELECT id, code, name, full_name, region FROM geographies WHERE id = ?", (s["parent_id"],)).fetchone()
    if parent is None:
        raise RuntimeError(f"parent {s['parent_id']} is not in the atlas")
    level = LEVEL[s["kind"]]
    usps = s["state"]
    fips, sname = USPS_TO_FIPS[usps], STATES[USPS_TO_FIPS[usps]][1]
    s = {**s, "reviewed": s.get("reviewed") or reviewed}
    src = shared.source if shared else source_for(s)
    codes, names, shapes, members = load_districts(s, layer)
    if not codes:
        raise RuntimeError("the layer has no usable districts")
    total, covered = float(sum(g.area for g in shapes)), float(shapely.union_all(np.array(shapes, dtype=object)).area)
    if covered and total / covered > 1.2:   # at-large "districts" drawn over the whole city, or two maps in one layer
        raise RuntimeError(f"districts overlap ({total / covered:.2f}x their combined area): filter the layer with `where`")
    seats = s.get("districts") or s.get("seats")
    body = s.get("body") or ("County Board" if level == "county_district" else "City Council")
    title = s.get("member_title") or ("County Commissioner" if level == "county_district" else "Council Member")
    if level == "county_district" and "county" not in title.lower():
        title = f"County {title}"
    home = s["jurisdiction"] + (" County" if level == "county_district" and "county" not in s["jurisdiction"].lower()
                                and "parish" not in s["jurisdiction"].lower() else "")
    ids = [f"us:{level}:{parent['code']}-{c}" for c in codes]

    # 2020 population and ZIP shares, from the blocks whose internal point falls in each district.
    blocks = Blocks.of(fips)
    layer = geom.Layer([{} for _ in codes], np.array(shapes, dtype=object))   # the dissolved districts
    minx, miny, maxx, maxy = shapely.total_bounds(layer.geoms)
    near = np.flatnonzero((blocks.lon >= minx) & (blocks.lon <= maxx) & (blocks.lat >= miny) & (blocks.lat <= maxy))
    hit = geom.assign_points(layer, blocks.lat[near], blocks.lon[near], max_snap_deg=0)
    pop: dict[str, int] = defaultdict(int)
    zpair: dict[tuple[str, str], float] = defaultdict(float)
    ppair: dict[tuple[str, str], int] = defaultdict(int)
    for k, t in zip(near, hit):
        if t < 0:
            continue
        p = int(blocks.pop[k])
        pop[ids[t]] += p
        for z, share in blocks.zctas.get(blocks.ids[k], []):
            zpair[(z, ids[t])] += p * share
        pid = blocks.precinct.get(blocks.ids[k])
        if pid and p:
            ppair[(pid, ids[t])] += p

    rows = []
    for gid, c, name, g in zip(ids, codes, names, shapes):
        pt = shapely.point_on_surface(g)
        rows.append({
            "id": gid, "country": "US", "level": level, "code": f"{parent['code']}-{c}", "name": name,
            "full_name": f"{_full_name(home, body, name)}, {sname}", "parent_id": parent["id"], "region": usps,
            "land_sqmi": _area_sqmi(g), "lat": round(pt.y, 7), "lon": round(pt.x, 7), "population": pop.get(gid, 0),
            "extra": {"body": body, "member_title": title, "district": c, "of": home,
                      **({"members": len(members[c])} if len(members.get(c, [])) > 1 else {}),
                      **({"website": s["council_url"]} if s.get("council_url") else {})},
        })
    ts = now()
    from_layer = s.get("members_source") == "layer"
    if from_layer and shared:   # a state's or region's layer of many governments, not this government's own
        origin = f"From the district map layer published by {s.get('publisher') or 'the state'}"
    else:
        origin = f"From {home}'s own {'district map layer' if from_layer else 'official roster'}"
    note = f"{origin}, read {s['reviewed']}. Seats change after each election: confirm on the linked website."
    officials = [(f"us:official:local:{gid.split(':', 2)[2]}:{_slug(n)}", gid, title, n, None, None, s.get("council_url"),
                  None, None, None, None, note,
                  json.dumps({"members_source": s.get("members_source")}) if s.get("members_source") else None, src.id, ts)
                 for gid, c in zip(ids, codes) for n in members.get(c, [])]

    conn.execute("INSERT OR IGNORE INTO sources (id, name, publisher, url, license, vintage, refresh_interval_days, notes) "
                 "VALUES (?,?,?,?,?,?,?,?)", (SRC_LINKS.id, SRC_LINKS.name, SRC_LINKS.publisher, SRC_LINKS.url,
                                              SRC_LINKS.license, SRC_LINKS.vintage, SRC_LINKS.refresh_interval_days,
                                              SRC_LINKS.notes))   # link rows point at it (run() refreshes it)
    links: list[tuple] = []
    stored = 0

    def write(run: Run) -> None:
        nonlocal stored
        run.hash(json.dumps([[r["id"], r["name"], r["population"]] for r in rows] + [[o[0], o[3]] for o in officials],
                            sort_keys=True).encode())
        run.hash(shapely.to_wkb(shapely.union_all(layer.geoms)))
        # A redrawn map can drop or renumber districts: clear this government's old rows first (links, shapes and
        # officials go with them through ON DELETE CASCADE / the statements below).
        old = [r[0] for r in conn.execute("SELECT id FROM geographies WHERE parent_id = ? AND level = ?", (parent["id"], level))]
        gone = [g for g in old if g not in set(ids)]
        for g in old:
            conn.execute("DELETE FROM geo_links WHERE from_id = ? OR to_id = ?", (g, g))
            conn.execute("DELETE FROM officials WHERE geo_id = ?", (g,))
        for g in gone:
            conn.execute("DELETE FROM boundaries WHERE id = ?", (g,))
            conn.execute("DELETE FROM geographies WHERE id = ?", (g,))
        run.upsert(rows)
        stored = boundaries.store(conn, list(zip(ids, shapes)), src.id)
        conn.executemany("INSERT OR REPLACE INTO officials VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", officials)
        for (z, gid), p in zpair.items():
            zid, zp = f"us:zcta:{z}", zpop.get(z) or 0
            if zp > 0 and p / zp >= MIN_WEIGHT:
                w = min(p / zp, 1.0)
                links.append((zid, gid, "within" if w >= 0.9995 else "overlaps", round(w, 4), SRC_LINKS.id))
        have = set()   # precincts as the atlas has them now (ids change when a state's precinct file is reloaded)
        pids = sorted({pid for pid, _ in ppair})
        for i in range(0, len(pids), 900):
            chunk = pids[i:i + 900]
            have |= {r[0] for r in conn.execute(
                f"SELECT id FROM geographies WHERE id IN ({','.join('?' * len(chunk))})", chunk)}
        for (pid, gid), p in ppair.items():
            total = blocks.precinct_pop.get(pid) or 0
            if pid in have and total and p / total >= MIN_WEIGHT:
                w = min(p / total, 1.0)
                links.append((pid, gid, "within" if w >= 0.9995 else "overlaps", round(w, 4), SRC_LINKS.id))
        conn.executemany("INSERT OR REPLACE INTO geo_links VALUES (?,?,?,?,?)", links)
        if s.get("council_url"):
            conn.execute("INSERT OR REPLACE INTO gov_links VALUES (?,?,?,?,?,?,?)",
                         (parent["id"], "council", s["council_url"], body, src.id, ts, None))

    if shared:
        write(shared)
        conn.commit()
    else:
        with Run(conn, src) as run:
            write(run)
    return {"districts": len(rows), "stored": stored, "members": len(officials), "links": len(links),
            "precinct_links": sum(1 for x in links if x[0].startswith("us:precinct:")),
            "population": sum(pop.values()), "seats": seats,
            "without_member": [c for c in codes if not members.get(c)]}


def run(conn: sqlite3.Connection, only: list[str] | None = None, names: list[str] | None = None,
        new: bool = False) -> None:
    """Load the registry. `new` loads only governments whose districts from this source are not in the atlas yet
    (a research wave adds a few hundred entries; the rest need no second download)."""
    reg = registry()
    reviewed = reg.get("reviewed") or ""
    todo = [s for s in reg["sources"] if usable(s) and (not only or s["state"] in only)]
    todo.sort(key=lambda s: (s["state"], bool(s.get("multi")), s["kind"], s["jurisdiction"]))   # own layers first
    _split_relationship()
    zpop = {r[0]: r[1] for r in conn.execute("SELECT code, population FROM geographies WHERE level = 'zcta'")}
    links_run = Run(conn, SRC_LINKS).__enter__()   # registers the links source before any link row points at it
    done = failed = 0
    taken = {s["parent_id"] for s in reg["sources"] if s.get("parent_id") and not s.get("multi") and usable(s)}

    def one(s: dict, layer: geom.Layer | None = None, shared: Run | None = None) -> None:
        nonlocal done, failed
        if names and s["jurisdiction"] not in names:
            return
        if new and conn.execute("SELECT 1 FROM geographies WHERE parent_id = ? AND level = ? AND source_id = ? LIMIT 1",
                                (s["parent_id"], s["kind"], (shared.source if shared else source_for(s)).id)).fetchone():
            return
        tag = f"{s['jurisdiction']}, {s['state']} ({'county' if s['kind'] == 'county_district' else 'council'})"
        try:
            r = ingest_one(conn, s, zpop, reviewed, layer, shared)
        except Exception as e:   # one government's failure doesn't lose the others
            conn.rollback()
            failed += 1
            print(f"    {tag}: FAILED {type(e).__name__}: {str(e)[:200]}")
            return
        done += 1
        flags = []
        if r["seats"] and r["districts"] != r["seats"]:
            flags.append(f"expected {r['seats']} districts")
        if r["stored"] != r["districts"]:
            flags.append(f"{r['districts'] - r['stored']} shapes not stored")
        if r["without_member"]:
            flags.append(f"no member for {', '.join(r['without_member'][:6])}")
        if not r["population"]:
            flags.append("no population matched")
        print(f"    {tag}: {r['districts']} districts, {r['members']} members, "
              f"{r['links'] - r['precinct_links']} ZIP and {r['precinct_links']} precinct links, "
              f"pop {r['population']:,}" + (f"  [{'; '.join(flags)}]" if flags else ""))

    try:
        for s in todo:
            if not s.get("multi"):
                one(s)
                continue
            try:
                parts, missed = expand_multi(conn, s, taken)
            except Exception as e:
                failed += 1
                print(f"    {s['jurisdiction']}, {s['state']}: FAILED {type(e).__name__}: {str(e)[:200]}")
                continue
            print(f"  {s['jurisdiction']}, {s['state']}: {len(parts)} governments" +
                  (f"; not matched: {', '.join(missed[:12])}{' …' if len(missed) > 12 else ''}" if missed else ""))
            with Run(conn, source_for(s)) as shared:   # one source for the whole layer
                for entry, layer in parts:
                    one(entry, layer, shared)
        links_run.rows = conn.execute("SELECT COUNT(*) FROM geo_links WHERE source_id = ?", (SRC_LINKS.id,)).fetchone()[0]
        links_run.hash(str(links_run.rows).encode())
    finally:
        links_run.__exit__(None, None, None)
    print(f"  local districts: {done} governments loaded, {failed} failed, "
          f"{len(reg['sources']) - len(todo)} registry entries skipped (at large, no layer, held or filtered)")
