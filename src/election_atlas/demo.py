"""Public demo: /demo (a map page) and a keyless, rate-limited lookup API behind it.

A visitor types a ZIP code, an address or clicks the map; the page shows the ZIP Code Tabulation Area, the precincts
inside it, its county and the congressional / state senate / state house districts covering it, plus the MCP tool
calls that produced each layer (what an agent gets from the MCP server).

The demo API backs the page only, so it stays narrow (agents should use /mcp, which is free and does everything):
  * one ZCTA per request, one request in flight per visitor, per-IP hourly and daily limits;
  * boundaries at 'medium' or 'low' detail only; districts and counties only as the part inside the ZIP plus their
    lines in a window around it; no download links, no paging, no `children_level` except the precincts in the ZIP
    (never a whole state or country);
  * no generic tool endpoint: use /mcp.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict, defaultdict, deque
from importlib import resources
from typing import Any

import shapely
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from election_atlas import boundaries

DETAILS = ("medium", "low")
DISTRICT_LEVELS = ("congressional_district", "state_senate_district", "state_house_district")
LOCAL_LEVELS = ("council_district", "county_district")   # city council wards/districts, county board districts
AREA_LEVELS = (*LOCAL_LEVELS, "county", *DISTRICT_LEVELS)   # each can colour the map, one at a time
MAX_PRECINCTS = 400               # per ZIP (the densest ZCTAs touch ~150)
MAX_PER_LEVEL = 6                 # districts drawn per level (largest population share first)
MAX_COUNTIES = 4
MIN_CONTEXT_SHARE = 0.001         # districts/counties holding <0.1% of the ZIP's people are listed, not drawn
WINDOW_PAD = 0.5                  # districts are drawn exactly this far past the ZIP's box (share of its width/height)
WHOLE_RESOLUTION = 1500           # beyond that window a district is simplified to about 1/1500 of its own extent
MIN_PIECE_DEG2 = 2e-9             # ~20 m2: smaller scraps of a district inside the ZIP aren't drawn
VERTEX_BUDGET = 600_000           # stored vertices the map may build when an agent would get a link
GEOCODER = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
ZIP_RE = re.compile(r"^[0-9]{5}$")   # ASCII digits only (\d would take fullwidth digits)
MAX_CLIENTS = 200_000             # rate-limit memory bound (least recently seen visitors are forgotten first)
BUSY_ONE = "One lookup at a time: wait for the current one to finish."
BUSY_ALL = "The demo is busy right now. Try again in a few seconds."
MAX_PENDING = 8                   # lookups queued or running at once, across all visitors
NOTE = ("ZIP Code Tabulation Areas (ZCTAs) are the Census Bureau's approximation of USPS ZIP Codes, built from 2020 "
        "Census blocks. PO-box-only and single-building ZIPs have none, and a mailing address's ZIP can differ from "
        "the ZCTA its location falls in.")


class DemoError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------- limits ----------

def _limits() -> tuple[int, int]:
    return int(os.environ.get("DEMO_PER_HOUR", 40)), int(os.environ.get("DEMO_PER_DAY", 150))


class RateLimiter:
    """Per-client sliding windows (hour and day) plus one request in flight per client, and a cap on lookups
    pending across everyone. In-memory: one process. Behind several instances, use a sticky load balancer or move
    this to a shared store."""

    def __init__(self, max_clients: int = MAX_CLIENTS):
        # Ordered by when each client was last seen, so idle clients sit at the front and are dropped in O(1).
        self.hits: OrderedDict[str, deque] = OrderedDict()
        self.busy: set[str] = set()
        self.lock = threading.Lock()
        self.max_clients = max_clients

    def acquire(self, client: str, now: float | None = None) -> tuple[bool, int, str]:
        """(allowed, retry_after_s, reason). On success the caller must release(client)."""
        per_hour, per_day = _limits()
        now = time.time() if now is None else now
        with self.lock:
            q = self.hits.pop(client, None) or deque()
            self.hits[client] = q                     # most recently seen goes to the end
            while q and q[0] <= now - 86400:
                q.popleft()
            while len(self.hits) > 1:                 # forget clients idle for a day, and the oldest past the cap
                k, v = next(iter(self.hits.items()))
                if k == client or (len(self.hits) <= self.max_clients and v and v[-1] > now - 86400):
                    break
                self.hits.popitem(last=False)
            if client in self.busy:
                return False, 2, BUSY_ONE
            if len(self.busy) >= MAX_PENDING:
                return False, 5, BUSY_ALL
            last_hour = sum(1 for t in q if t > now - 3600)
            if len(q) >= per_day:
                return False, int(q[0] + 86400 - now) + 1, f"Daily demo limit reached ({per_day} lookups)."
            if last_hour >= per_hour:
                first = next(t for t in q if t > now - 3600)
                return False, int(first + 3600 - now) + 1, f"Hourly demo limit reached ({per_hour} lookups)."
            q.append(now)
            self.busy.add(client)
            return True, 0, ""

    def release(self, client: str) -> None:
        with self.lock:
            self.busy.discard(client)

    def remaining(self, client: str, now: float | None = None) -> dict:
        per_hour, per_day = _limits()
        now = time.time() if now is None else now
        q = self.hits.get(client, deque())
        return {"hour": max(per_hour - sum(1 for t in q if t > now - 3600), 0),
                "day": max(per_day - sum(1 for t in q if t > now - 86400), 0)}


LIMITER = RateLimiter()
_WORK = threading.Lock()          # one lookup computes at a time (shared SQLite connection, CPU-bound shapes)


# Cloudflare's own addresses (https://www.cloudflare.com/ips/, read 2026-12-09). A request is taken to have come
# through Cloudflare only when the address it arrived from is one of these.
CLOUDFLARE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32", "2a06:98c0::/29",
    "2c0f:f248::/32"))


def from_cloudflare(address: str) -> bool:
    try:
        a = ipaddress.ip_address(address.strip())
    except ValueError:
        return False
    return any(a.version == n.version and a in n for n in CLOUDFLARE_NETS)


def client_ip(request: Request) -> str:
    """The visitor's IP, used as the rate-limit bucket. Proxy headers are trusted only when DEMO_TRUST_PROXY is set,
    otherwise anyone could pick their own bucket:
      * DEMO_TRUST_PROXY=<header name> (e.g. fly-client-ip, cf-connecting-ip, x-real-ip): only that header, which
        your proxy sets and overwrites;
      * DEMO_TRUST_PROXY=1: the last X-Forwarded-For entry, the one your proxy appended (earlier entries are whatever
        the visitor sent).
    DEMO_TRUST_CLOUDFLARE=1 adds one step for a host that sits behind Cloudflare but still answers directly too: when
    the address found by the rule above is one of Cloudflare's, the visitor is whoever CF-Connecting-IP names. A
    request that did not come from Cloudflare cannot use that header to pick its bucket."""
    ip = _peer_ip(request)
    if os.environ.get("DEMO_TRUST_CLOUDFLARE", "").strip() == "1" and from_cloudflare(ip):
        return request.headers.get("cf-connecting-ip", "").strip() or ip
    return ip


def _peer_ip(request: Request) -> str:
    trust = os.environ.get("DEMO_TRUST_PROXY", "").strip().lower()
    if trust == "1":
        fwd = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if fwd:
            return fwd[-1]
    elif trust:
        v = request.headers.get(trust, "").strip()
        if v:
            return v
    return request.client.host if request.client else "unknown"


def guard_boundaries(g: dict, children_level: str | None, detail: str) -> None:
    """What the demo may draw: medium/low detail, a single geography, or the precincts inside one ZCTA."""
    if detail not in DETAILS:
        raise DemoError(f"The demo serves detail 'medium' or 'low' only (got {detail!r}); the MCP server at /mcp has 'high'.")
    if children_level is not None:
        if g["level"] in ("country", "state", "province"):
            raise DemoError("The demo doesn't draw every child of a state or country; use the MCP server at /mcp for that.")
        if not (g["level"] == "zcta" and children_level == "precinct"):
            raise DemoError("The demo only draws the precincts inside one ZIP.")


# ---------- trimming for the "what your agent sees" panel ----------

def trim(obj: Any, *, max_list: int = 4, max_coords: int = 2, depth: int = 0) -> Any:
    """Shorten big JSON for display: long lists keep their first items plus a '… N more' marker, coordinate
    arrays keep a couple of positions."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "coordinates":
                out[k] = _trim_coords(v, max_coords)
            elif k == "features" and isinstance(v, list):
                out[k] = [trim(f, max_list=max_list, max_coords=max_coords, depth=depth + 1) for f in v[:2]]
                if len(v) > 2:
                    out[k].append(f"… {len(v) - 2:,} more features")
            else:
                out[k] = trim(v, max_list=max_list, max_coords=max_coords, depth=depth + 1)
        return out
    if isinstance(obj, list):
        head = [trim(x, max_list=max_list, max_coords=max_coords, depth=depth + 1) for x in obj[:max_list]]
        return head + ([f"… {len(obj) - max_list:,} more"] if len(obj) > max_list else [])
    return obj


def _trim_coords(c: Any, keep: int) -> Any:
    def count(x):
        return 1 if x and isinstance(x[0], (int, float)) else sum(count(y) for y in x)
    if not isinstance(c, list) or not c:
        return c
    if isinstance(c[0], (int, float)):
        return c
    if isinstance(c[0], list) and c[0] and isinstance(c[0][0], (int, float)):   # a ring
        return c[:keep] + ([f"… {len(c) - keep:,} more positions"] if len(c) > keep else [])
    total = count(c)
    first = _trim_coords(c[0], keep)
    return [first] + ([f"… {total - count(c[0]):,} more positions in {len(c) - 1:,} more parts"] if len(c) > 1 else [])


# ---------- the lookup ----------

def _server():
    from election_atlas import server   # late import: server imports this module to register the routes
    return server


class Calls:
    """Records each MCP tool call the lookup makes, with a trimmed copy of the response."""

    def __init__(self):
        self.items: list[dict] = []

    def run(self, tool: str, args: dict, fn, *, show=None):
        t = time.perf_counter()
        res = fn()
        ms = round((time.perf_counter() - t) * 1000)
        self.items.append({"tool": tool, "args": args, "ms": ms, "result": trim(show(res) if show else res)})
        return res


def _window(bbox: list[float]) -> tuple[float, float, float, float] | None:
    """The ZIP's box widened by WINDOW_PAD on every side. None across the antimeridian (nothing is clipped there)."""
    w, s_, e, n = bbox
    if e < w:
        return None
    dx, dy = max(e - w, 0.004) * WINDOW_PAD, max(n - s_, 0.004) * WINDOW_PAD
    return w - dx, s_ - dy, e + dx, n + dy


def _geojson(g) -> dict:
    return json.loads(shapely.to_geojson(shapely.set_precision(g, 1e-5)))


def _district_parts(shape, zip_shape, window, detail: str):
    """(the district's part inside the ZIP, the whole district, a label point); the part and label can be None.
    The part is what gets coloured strongly. The whole district is drawn faintly around it with a closed outline, so
    a ZIP that sits inside a much larger district reads as a piece of it, not as a stray line."""
    part = boundaries.polygonal(shapely.intersection(shape, zip_shape))
    if part is not None and part.area < MIN_PIECE_DEG2:
        part = None
    label = None
    if part is not None:
        biggest = max(shapely.get_parts(part), key=lambda q: q.area)
        label = shapely.point_on_surface(biggest)
        part = shapely.orient_polygons(part, exterior_cw=False)
    return part, _whole(shape, window, detail), label


def _whole(shape, window, detail: str):
    """The whole district as a polygon light enough to send: exact in the window around the ZIP (where its border is
    read against streets), simplified in proportion to its size everywhere else."""
    tol = boundaries.DETAIL[detail] or 0
    w, s_, e, n = shape.bounds
    coarse = shapely.simplify(shape, max(math.hypot(e - w, n - s_) / WHOLE_RESOLUTION, tol / 2))
    box = shapely.box(*window) if window else None
    if box is None or not box.intersects(shape):
        whole = coarse
    else:
        near = shapely.intersection(shape, box)
        if tol:
            near = shapely.simplify(near, tol / 2)
        whole = shapely.union(shapely.make_valid(near), shapely.difference(shapely.make_valid(coarse), box))
    whole = boundaries.polygonal(shapely.make_valid(whole))
    return shapely.orient_polygons(whole, exterior_cw=False) if whole is not None else None


def _clip_to(fc: dict, zip_shape) -> dict:
    """Each precinct's part inside the ZIP (drawn strong; the whole precinct is drawn faint underneath)."""
    feats = []
    for f in fc["features"]:
        g = boundaries.polygonal(shapely.intersection(shapely.from_geojson(json.dumps(f["geometry"])), zip_shape))
        if g is None or g.area < 1e-9:
            continue
        g = shapely.orient_polygons(shapely.set_precision(g, 1e-5), exterior_cw=False)
        feats.append({"type": "Feature", "id": f["id"], "properties": f["properties"],
                      "geometry": json.loads(shapely.to_geojson(g))})
    return {"type": "FeatureCollection", "features": feats}


INLINE_KB = 100   # get_boundaries' default inline_max_kb (hosted cap is min(this, server.INLINE_CAP_KB))
LINK = "https://…/v1/boundaries.geojson?id=…&exp=…&sig=… (signed, tied to the caller's key)"


def get_boundaries(S, calls: Calls, gid: str, detail: str, *, children_level: str | None = None,
                   include_districts: bool = False) -> dict | None:
    """get_boundaries as the hosted server answers it (same code path and the same inline-or-link rule), behind the
    demo guard. Records the call; returns the FeatureCollection, or None when an agent would get a download link."""
    g = S.db().execute("SELECT * FROM geographies WHERE id = ?", (gid,)).fetchone()
    if g is None:
        raise DemoError(f"No geography with id {gid!r}.", 404)
    guard_boundaries(dict(g), children_level, detail)
    args = {"id": gid, "detail": detail}
    if children_level:
        args["children_level"] = children_level
    if include_districts:
        args["include_districts"] = True
    out: dict = {}

    def go():
        limit = MAX_PRECINCTS if children_level else 1
        plan, err = S._plan(gid, children_level, 0, limit)
        if err:
            raise DemoError(err["error"])
        plan.update(offset=0, children_level=children_level)
        cap = min(INLINE_KB, S.INLINE_CAP_KB)
        estimate_kb = plan["vertices"] * S.BYTES_PER_VERTEX / 1024
        link = {"download_url": LINK, "download_expires_in_s": S.DOWNLOAD_TTL}
        if estimate_kb > cap * 4:
            # The agent gets a link without the server building anything; the map still needs the shapes.
            if plan["vertices"] <= VERTEX_BUDGET:
                out["fc"] = S._collection(plan, detail, include_districts, True)[0]
            return {"id": gid, "children_level": children_level, "selection": plan["how"], "total": plan["total"],
                    "offset": 0, "detail": detail, "estimated_kb": round(estimate_kb), **link}
        fc, meta = S._collection(plan, detail, include_districts, True)
        size = len(json.dumps(fc, separators=(",", ":")))
        meta["size_kb"] = round(size / 1024, 1)
        out["fc"] = fc
        if size <= cap * 1024:
            return {**meta, "geojson": fc}
        return {**meta, **link}
    calls.run("get_boundaries", args, go)
    return out.get("fc")


def _who(officials: list[dict]) -> list[dict]:
    """Officials trimmed to what the page shows."""
    return [{k: o[k] for k in ("name", "office", "party", "website", "note") if o.get(k)} for o in officials]


def _area_layer(S, calls: Calls, rows: list[dict], detail: str, zip_shape, window, level: str) -> tuple[dict, dict]:
    """One district level for the map: (areas, wholes). Areas are each district's part inside the ZIP, with its name,
    who holds it and where to put the label; wholes are the same districts entire (with their box, for zooming out to
    one). The panel shows the get_boundaries call an agent would make; when that answer is a download link (a whole
    at-large state), the map uses the stored shape instead."""
    areas, wholes = [], []
    for r in rows:
        gid = r["id"]
        fc = get_boundaries(S, calls, gid, detail)
        if fc and fc["features"]:
            shape = shapely.from_geojson(json.dumps(fc["features"][0]["geometry"]))
        else:
            shape = boundaries.load(S.db(), [gid]).get(gid)
        if shape is None:
            continue
        part, whole, label = _district_parts(shape, zip_shape, window, detail)
        props = {"id": gid, "level": level, "name": r["name"], "share": r["share"],
                 "who": ", ".join(o["name"] for o in r.get("officials", []))}
        if part is not None:
            areas.append({"type": "Feature", "id": gid, "geometry": _geojson(part),
                          "properties": {**props, "lx": round(label.x, 5), "ly": round(label.y, 5)}})
        if whole is not None and part is not None:
            at = shapely.point_on_surface(max(shapely.get_parts(whole), key=lambda q: q.area))
            wholes.append({"type": "Feature", "id": gid, "geometry": _geojson(whole),
                           "properties": {**props, "bbox": [round(v, 5) for v in shape.bounds],
                                          "wx": round(at.x, 5), "wy": round(at.y, 5)}})
    return ({"type": "FeatureCollection", "features": areas}, {"type": "FeatureCollection", "features": wholes})


def _zcta_row(S, code: str) -> dict:
    r = S.db().execute("SELECT * FROM geographies WHERE id = ?", (f"us:zcta:{code}",)).fetchone()
    if not r:
        raise DemoError(f"No ZIP Code Tabulation Area {code}. It may be a PO-box-only or single-building ZIP "
                        "(those have no ZCTA), or not a US ZIP.", 404)
    return S._row(r)


def lookup_zcta(code: str, detail: str = "medium", calls: Calls | None = None, point: tuple | None = None) -> dict:
    """Everything the page draws for one ZCTA. Call with _WORK held."""
    S = _server()
    calls = calls or Calls()
    z = _zcta_row(S, code)
    zid = z["id"]
    if point is None:   # what an agent gets for a spot in the ZIP (its internal point)
        calls.run("locate_point", {"lat": z["lat"], "lon": z["lon"]}, lambda: S.locate_point(z["lat"], z["lon"]))
    rel = calls.run("related_geographies", {"id": zid}, lambda: S.related_geographies(zid, limit=1000))
    by_level: dict[str, list[dict]] = defaultdict(list)
    for r in rel["results"]:
        by_level[r["level"]].append(r)

    zfc = get_boundaries(S, calls, zid, detail)
    if not zfc or not zfc["features"]:
        raise DemoError(f"No boundary stored for {zid}.", 404)
    bbox = zfc["bbox"]
    zip_shape = shapely.from_geojson(json.dumps(zfc["features"][0]["geometry"]))
    window = _window(bbox)

    pfc = get_boundaries(S, calls, zid, detail, children_level="precinct", include_districts=True) \
        or {"type": "FeatureCollection", "features": []}
    share = {r["id"]: r["weight"] for r in by_level.get("precinct", [])}
    for f in pfc["features"]:
        f["properties"]["share"] = share.get(f["id"])

    layers = {"zcta": zfc, "precinct": pfc, "precinct_in_zip": _clip_to(pfc, zip_shape)}
    summary: dict[str, list] = {}
    held: dict[str, list] = defaultdict(list)
    for o in S.officials_for([r["id"] for lvl in AREA_LEVELS for r in by_level.get(lvl, [])]):
        held[o["geo_id"]].append(o)
    local_ids = [r["id"] for lvl in LOCAL_LEVELS for r in by_level.get(lvl, [])]
    bodies = {}   # 'San Francisco Board of Supervisors': whose district it is
    for gid, extra in S._in("SELECT id, extra FROM geographies WHERE id IN ({q})", local_ids):
        ex = json.loads(extra or "{}")
        bodies[gid] = " ".join(x for x in (ex.get("of"), ex.get("body")) if x)
    for level in AREA_LEVELS:
        cap = MAX_COUNTIES if level == "county" else MAX_PER_LEVEL
        rows = [{"id": r["id"], "name": r["name"], "share": r["weight"], "relation": r["relation"],
                 **({"body": bodies[r["id"]]} if bodies.get(r["id"]) else {}),
                 **({"officials": _who(held[r["id"]])} if held.get(r["id"]) else {})} for r in by_level.get(level, [])]
        summary[level] = rows
        # Districts holding under 0.1% of the ZIP's residents are slivers where its edge grazes a neighbour (07052
        # overshoots NJ-10 by 0.03 km2): listed in the panel, not drawn.
        drawn = [r for r in rows if r["share"] >= MIN_CONTEXT_SHARE][:cap]
        layers[level], layers[level + "_whole"] = _area_layer(S, calls, drawn, detail, zip_shape, window, level)
    vintages = sorted({f["properties"].get("vintage") for f in pfc["features"] if f["properties"].get("vintage")})
    summary["place"] = [{"id": r["id"], "name": r["name"], "share": r["weight"]} for r in by_level.get("place", [])]
    summary["precinct"] = {"count": len(by_level.get("precinct", [])), "drawn": len(pfc["features"]),
                           "vintages": vintages}
    return {"zcta": {**z, "note": NOTE}, "bbox": bbox, "layers": layers,
            "summary": summary, "calls": calls.items}


@functools.lru_cache(maxsize=256)
def _cached_zcta(code: str, detail: str) -> str:
    return json.dumps(lookup_zcta(code, detail), separators=(",", ":"))


def lookup_point(lat: float, lon: float, detail: str, calls: Calls, extra: dict | None = None) -> dict:
    S = _server()
    loc = calls.run("locate_point", {"lat": lat, "lon": lon}, lambda: S.locate_point(lat, lon))
    if loc.get("error"):
        raise DemoError(loc["error"])
    z = next((r for r in loc["results"] if r["level"] == "zcta"), None)
    if not z:
        if not any(r["id"].startswith("us:") for r in loc["results"]):
            raise DemoError("That point isn't in the US part of the atlas. The demo maps US ZIP codes; the MCP "
                            "API covers Canada too.", 404)
        raise DemoError("That point isn't inside any ZIP Code Tabulation Area (it may be water or a large "
                        "unpopulated area).", 404)
    out = lookup_zcta(z["code"], detail, calls, point=(lat, lon))
    from election_atlas import lookup   # late import: lookup imports this module
    try:
        cards = lookup.describe(lat, lon)["items"]   # the same cards /lookup shows: districts, who holds them, websites
    except DemoError:
        cards = []
    out["point"] = {"lat": lat, "lon": lon, "located": loc["results"], "cards": cards, **(extra or {})}
    return out


def geocode(address: str) -> dict:
    """US Census Geocoder (free, no key): one-line address -> matched address and lat/lon."""
    q = urllib.parse.urlencode({"address": address, "benchmark": "Public_AR_Current", "format": "json"})
    req = urllib.request.Request(f"{GEOCODER}?{q}", headers={"User-Agent": "boundary-atlas-demo/0.2"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.load(r)
    except Exception as e:  # network, timeout, bad JSON
        raise DemoError(f"The Census Geocoder didn't answer ({type(e).__name__}). Try a ZIP code instead.", 502)
    matches = (data.get("result") or {}).get("addressMatches") or []
    if not matches:
        raise DemoError("The Census Geocoder found no match for that address. Try adding the city and state, "
                        "or type a ZIP code.", 404)
    m = matches[0]
    return {"matched_address": m.get("matchedAddress"), "lat": float(m["coordinates"]["y"]),
            "lon": float(m["coordinates"]["x"])}


def run_lookup(params: dict) -> dict:
    """Validate and run one lookup (zip | address | lat+lon). Raises DemoError."""
    detail = params.get("detail") or "medium"
    if detail not in DETAILS:
        raise DemoError(f"The demo serves detail 'medium' or 'low' only (got {detail!r}).")
    given = [k for k in ("zip", "address", "lat") if params.get(k)]
    if len(given) != 1:
        raise DemoError("Give exactly one of zip, address, or lat+lon.")
    if params.get("zip"):
        code = params["zip"].strip()
        if not ZIP_RE.match(code):
            raise DemoError("One 5-digit ZIP code at a time, e.g. 07102.")
        with _WORK:
            return json.loads(_cached_zcta(code, detail))
    if params.get("address"):
        address = " ".join(params["address"].split())
        if not 5 <= len(address) <= 200:
            raise DemoError("Type a street address with city and state, or a ZIP code.")
        if ZIP_RE.match(address):
            return run_lookup({"zip": address, "detail": detail})
        calls = Calls()
        t = time.perf_counter()
        geo = geocode(address)
        calls.items.append({"tool": "Census Geocoder (free, not part of the MCP)", "args": {"address": address},
                            "ms": round((time.perf_counter() - t) * 1000), "result": geo})
        with _WORK:
            return lookup_point(geo["lat"], geo["lon"], detail, calls, {"address": geo["matched_address"]})
    try:
        lat, lon = float(params["lat"]), float(params.get("lon") or "")
    except (TypeError, ValueError):
        raise DemoError("lat and lon must both be numbers.")
    if not (17 <= lat <= 72 and -180 <= lon <= -64) and not (51 <= lat <= 53 and 172 <= lon <= 180):
        raise DemoError("The demo maps points in the US only.")
    with _WORK:
        return lookup_point(round(lat, 6), round(lon, 6), detail, Calls())


def warm() -> None:
    """Fill the server's per-process caches (levels per state, land masks) so the first visitor doesn't wait."""
    try:
        with _WORK:
            _server()._region_levels()
    except Exception as e:  # never block startup on this
        print(f"demo warm-up skipped: {type(e).__name__}: {e}")


# ---------- routes ----------

def _base() -> str:
    return os.environ.get("PUBLIC_URL", "").rstrip("/") or "https://YOUR-HOST"


def _cta() -> dict:
    return {"donate_url": os.environ.get("DONATE_URL", ""), "mcp_url": f"{_base()}/mcp"}


def register(mcp) -> None:
    if os.environ.get("DEBUG_IP_ECHO") == "1":   # diagnostics for choosing DEMO_TRUST_PROXY; off unless set
        @mcp.custom_route("/debug/ip", methods=["GET"])
        async def debug_ip(request: Request) -> Response:
            h = request.headers
            return JSONResponse({"x-forwarded-for": h.get("x-forwarded-for"), "x-real-ip": h.get("x-real-ip"),
                                 "socket": request.client.host if request.client else None,
                                 "bucket": client_ip(request)}, headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/demo", methods=["GET"])
    async def demo_page(request: Request) -> Response:
        page = resources.files("election_atlas").joinpath("demo.html").read_text()
        cta = _cta()
        page = page.replace("__CTA_JSON__", json.dumps(cta).replace("<", "\\u003c").replace(">", "\\u003e"))
        from election_atlas import feedback, pages
        # first in the head, so a looked-up point is out of the address before anything else can read it
        page = page.replace("<head>", "<head>" + pages.google_tag(hide_query=True), 1)
        page = page.replace("__FEEDBACK__", feedback.widget_html(bootstrap=False, button=False))
        return HTMLResponse(page, headers={"Cache-Control": "public, max-age=300"})

    @mcp.custom_route("/demo/api/lookup", methods=["GET", "POST"])
    async def demo_lookup(request: Request) -> Response:
        src = request.query_params
        if request.method == "POST":   # the page posts addresses, so they stay out of URLs and request logs
            try:
                src = await request.json()
                if not isinstance(src, dict):
                    raise ValueError
            except Exception:
                return JSONResponse({"error": "Send JSON: {\"address\": \"...\"}."}, status_code=400)
        params = {k: (None if src.get(k) is None else str(src.get(k))) for k in ("zip", "address", "lat", "lon", "detail")}
        client = client_ip(request)
        ok, retry, reason = LIMITER.acquire(client)
        if not ok:
            busy = reason in (BUSY_ONE, BUSY_ALL)
            return JSONResponse({"error": reason, "retry_after_s": retry, "kind": "busy" if busy else "limit",
                                 **({} if busy else {"mcp_url": _cta()["mcp_url"]})},
                                status_code=429, headers={"Retry-After": str(retry)})
        task = asyncio.ensure_future(run_in_threadpool(run_lookup, params))

        def done(t: asyncio.Future) -> None:
            # The visitor's slot is freed only when the work really ends: a timed-out lookup keeps running in its
            # thread, so releasing at the timeout would let one visitor stack up work behind _WORK.
            if not t.cancelled():
                t.exception()   # retrieved, so a late failure isn't logged as "never retrieved"
            LIMITER.release(client)
        task.add_done_callback(done)
        try:
            out = await asyncio.wait_for(asyncio.shield(task), timeout=45)
        except DemoError as e:
            return JSONResponse({"error": str(e)}, status_code=e.status)
        except asyncio.TimeoutError:
            return JSONResponse({"error": "That lookup took too long. Try again or try another ZIP."}, status_code=504)
        out["limits"] = LIMITER.remaining(client)
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
