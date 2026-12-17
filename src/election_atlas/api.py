"""Keyless JSON API over plain HTTP: /v1/address and /v1/point.

For people who want one HTTP call, not MCP: a US street address (or a lat/lon) in, every district that contains it
out, and on request the people who hold those seats. Both endpoints call the same functions the MCP tools do
(server.lookup_address, server.locate_point, server.find_officials) and only rearrange the answer:

  GET  /v1/address?address=233+S+Wacker+Dr,+Chicago,+IL&officials=1
  POST /v1/address   {"address": "233 S Wacker Dr, Chicago, IL", "officials": true}
  GET  /v1/point?lat=41.8786&lon=-87.6362&officials=1      (POST takes the same fields as JSON)

Optional `levels` (comma separated, or a JSON list) narrows the districts. Limits are per IP address, the numbers
/api/address uses (LOOKUP_PER_MINUTE, LOOKUP_PER_DAY, 2 at once); past them the answer is 429 with a JSON body and
Retry-After. Every answer carries permissive CORS headers, so a browser app can call it.

Privacy: nothing here stores or logs the address, the coordinates, the query string or the caller's IP. The
analytics middleware counts each call once per day under 'api' (analytics.page_group) and reads nothing else; the
answers are JSON, so Google's page tag never loads on them; and uvicorn's access-log line for these two paths is
cut down to method, path and status (see _AccessLogFilter). A GET still puts the address in a URL, which proxies
between the caller and this server may record: the docs tell people to POST real addresses.

Open Civic Data division ids (`ocd_id`) are made by rule and were checked against the published list
(opencivicdata/ocd-division-ids, identifiers/country-us.csv); ocd_ids.json holds the exceptions and the cities and
counties whose council or board districts match the published ones. scripts/build_ocd_tables.py rebuilds and
re-checks it.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import re
from importlib import resources

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from election_atlas import demo, site

PATHS = ("/v1/address", "/v1/point")
DOCS_PATH = "/guides/address-to-districts-and-officials-json-api"
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "86400"}
HEADERS = {**CORS, "Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}
ADDRESS_HINT = "Give a US street address with city and state, e.g. '233 S Wacker Dr, Chicago, IL'."
POINT_HINT = "Give lat and lon as numbers, e.g. lat=41.8786&lon=-87.6362."

# Notes sent with an answer when they apply (the same caveats the MCP tools' descriptions carry).
NOTES = {
    "precinct": "Precincts change between elections. Check each precinct's vintage and source_id (2020 Census "
                "voting districts have source_id 'us-census-vtd-2020') and confirm polling places with the county.",
    "zcta": "ZIP codes are 2020 Census ZIP Code Tabulation Areas, which approximate USPS ZIP Codes.",
    "approximate": "A district marked approximate was matched to the nearest shape within about 1 km (distance_m), "
                   "or to the nearest precinct in the county.",
    "not_on_file": "Levels under not_on_file: no map of this city's council districts or this county's board "
                   "districts is on file, or the body is elected at large. It does not mean the point is outside one.",
    "officials": "Officials are those on record on each source's fetched_at date; an official's note says when they "
                 "were elected under a previous district map. Council and county board members were read from the "
                 "government's own map layer or roster on the reviewed date. Seats change after elections: confirm on "
                 "the linked website.",
    "us_only": "Officials are held for the United States only.",
}
DISTRICT_KEYS = ("code", "region", "parent_id", "vintage", "source_id", "approximate", "distance_m", "inferred_from")
OFFICIAL_KEYS = ("address", "term_start", "term_end", "note", "source_id")
SOURCE_KEYS = ("id", "name", "publisher", "license", "attribution", "vintage", "fetched_at")

LIMITER = None


def _limiter():
    """The per-IP limiter: the same class, numbers and environment variables as /api/address (lookup.py)."""
    global LIMITER
    if LIMITER is None:
        LIMITER = site._server().OpenLimiter("LOOKUP_PER_MINUTE", 10, "LOOKUP_PER_DAY", 300, 2, "API lookups")
    return LIMITER


# ---------- Open Civic Data division ids ----------

OCD_US = "ocd-division/country:us"
NO_COUNTY_OCD = {"AK", "CT", "DC"}   # boroughs and census areas (published list out of date), planning regions, DC
NO_LEGISLATIVE_OCD = {"MA", "VT"}    # named districts; the published list lacks several of the current ones
COUNTY_KINDS = ((" County", "county"), (" Parish", "parish"), (" Municipio", "municipio"))


@functools.cache
def _ocd_tables() -> dict:
    try:
        t = json.loads(resources.files("election_atlas").joinpath("ocd_ids.json").read_text())
    except (OSError, ValueError):
        return {}
    return {"none": frozenset(t["none"]), "place_none": frozenset(t["place_none"]), "place_as": t["place_as"],
            "local": t["local"]}


def ocd_slug(name: str) -> str:
    """A name as an OCD id writes it: lower case, periods dropped, spaces to '_', anything else invalid to '~'."""
    return re.sub(r"[^\w\-~]", "~", name.strip().lower().replace(".", "").replace(" ", "_"))


def ocd_state(region: str) -> str:
    r = region.lower()
    return f"{OCD_US}/" + ("district:dc" if r == "dc" else "territory:pr" if r == "pr" else f"state:{r}")


def local_label(code: str, extra: dict) -> str:
    """A council or board district's label as OCD ids write it ('7', 'a'), from its `district` field or its code."""
    return str(extra.get("district") or code.rsplit("-", 1)[-1]).strip().lower().lstrip("0") or "0"


def ocd_rule(g: dict) -> str | None:
    """The OCD division id the naming rules give for a geography row (id, level, code, name, region, extra as a
    dict), before the checked exceptions in ocd_ids.json. None where no rule is exact."""
    level, code, region = g["level"], g["code"], g.get("region") or ""
    if not g["id"].startswith("us:") or not region:
        return None
    st = ocd_state(region)
    if level == "state":
        return st
    if level == "congressional_district":
        n = code[2:]
        if n in ("00", "98"):   # one seat for the whole state, or a delegate (DC, Puerto Rico)
            return f"{st}/cd:at-large"
        return f"{st}/cd:{int(n)}" if n.isdigit() else None
    if level in ("state_senate_district", "state_house_district"):
        kind = "sldu" if level == "state_senate_district" else "sldl"
        if region in NO_LEGISLATIVE_OCD:
            return None
        if region == "DC":   # the Census files DC's eight wards as its upper chamber
            return f"{st}/ward:{int(code[2:])}" if code[2:].isdigit() else None
        if region == "NH" and kind == "sldl":   # 'State House District Hillsborough 09' -> sldl:hillsborough_9
            name = re.sub(r"\b0+(\d)", r"\1", g["name"].replace("State House District", "").strip())
            return f"{st}/sldl:{ocd_slug(name)}" if name else None
        tail = code[2:].lstrip("0").lower()   # '021' -> '21', '01A' -> '1a', '00A' -> 'a'
        return f"{st}/{kind}:{tail}" if re.fullmatch(r"\d{1,3}[a-z]?|[a-z]", tail) else None
    if level == "county":
        if region in NO_COUNTY_OCD:
            return None
        for suffix, kind in COUNTY_KINDS:   # independent cities and other county equivalents get none
            if g["name"].endswith(suffix) and (kind == "municipio") == (region == "PR") \
                    and (kind == "parish") == (region == "LA"):
                return f"{st}/{kind}:{ocd_slug(g['name'][:-len(suffix)])}"
        return None
    if level == "place":   # incorporated places only: the published list leaves out Census-designated places
        return f"{st}/place:{ocd_slug(g['name'])}" if (g.get("extra") or {}).get("incorporated") else None
    return None


def ocd_id(g: dict) -> str | None:
    """The OCD division id for a geography row, or None where it can't be shown to be the published one."""
    t = _ocd_tables()
    if not t:   # without the checked exceptions the rule alone is not exact for places and local districts
        return ocd_rule(g) if g["level"] in ("state", "congressional_district") else None
    level = g["level"]
    if level in ("council_district", "county_district"):
        prefix = t["local"].get(g.get("parent_id") or "")
        return f"{prefix}:{local_label(g['code'], g.get('extra') or {})}" if prefix else None
    if g["id"] in t["none"]:
        return None
    if level == "place" and g["code"] in t["place_none"]:
        return None
    if level == "place" and g["code"] in t["place_as"]:
        return t["place_as"][g["code"]]
    return ocd_rule(g) or None


# ---------- the answer ----------

def _geo_rows(S, ids: list[str]) -> dict[str, dict]:
    out = {}
    for r in S._in("SELECT id, level, code, name, full_name, region, parent_id, extra FROM geographies WHERE id IN ({q})",
                   sorted(set(ids))):
        d = dict(r)
        d["extra"] = json.loads(d["extra"] or "{}")
        out[d["id"]] = d
    return out


def _reviewed(o: dict, fetched: dict[str, str]) -> str | None:
    """The date an official's entry was read: the date in a council or board member's note, else the day the
    source was last fetched."""
    m = re.search(r"\bread (\d{4}-\d{2}-\d{2})\b", o.get("note") or "")
    return m.group(1) if m else (fetched.get(o.get("source_id") or "") or "")[:10] or None


def shape(res: dict, want_officials: bool) -> dict:
    """An answer from lookup_address, or from locate_point with find_officials' lists added, as the API's JSON."""
    S = site._server()
    rows = res.get("results") or []
    officials = res.get("officials") or []
    geo = _geo_rows(S, [r["id"] for r in rows] + [o["geo_id"] for o in officials])
    links = S.links_for([r["id"] for r in rows])
    districts = []
    for r in rows:
        g = geo.get(r["id"], {})
        ex = g.get("extra") or {}
        d = {"id": r["id"], "level": r["level"], "name": r["name"],
             "full_name": g.get("full_name") if g.get("full_name") != r["name"] else None,
             # 'Seattle City Council': whose district a council or board district is
             "body": " ".join(x for x in (ex.get("of"), ex.get("body")) if x) if r["level"] in S.LOCAL_LEVELS else None,
             "ocd_id": ocd_id(g) if g else None,
             **{k: r.get(k) for k in DISTRICT_KEYS},
             "links": [{k: l[k] for k in ("kind", "url", "label", "checked_at") if l.get(k)}
                       for l in links.get(r["id"], [])]}
        districts.append({k: v for k, v in d.items() if v not in (None, "", [])})
    src_ids = sorted({r["source_id"] for r in rows if r.get("source_id")} | {o["source_id"] for o in officials})
    sources = [{k: s[k] for k in SOURCE_KEYS if s[k] is not None} for s in S._in(
        "SELECT id, name, publisher, license, attribution, vintage, fetched_at FROM sources WHERE id IN ({q})",
        src_ids)] if src_ids else []
    fetched = {s["id"]: s.get("fetched_at") or "" for s in sources}
    countries = {r["id"][:2].upper() for r in rows}
    out: dict = {}
    for k in ("matched_address", "geocoder"):
        if res.get(k):
            out[k] = res[k]
    out.update(lat=res["lat"], lon=res["lon"], country=next(iter(countries)) if len(countries) == 1 else None,
               districts=districts, not_found=res.get("not_found") or [], no_data=res.get("no_data") or [],
               not_on_file=res.get("not_on_file") or [])
    if want_officials:
        people = []
        for o in officials:
            p = {"id": o["id"], "name": o["name"], "office": o["office"], "party": o.get("party"),
                 "district_id": o["geo_id"], "ocd_id": ocd_id(geo[o["geo_id"]]) if o["geo_id"] in geo else None,
                 "phone": o.get("phone"), "links": {k: o[k] for k in ("website", "contact_form") if o.get(k)},
                 **{k: o.get(k) for k in OFFICIAL_KEYS}, "reviewed": _reviewed(o, fetched)}
            people.append({k: v for k, v in p.items() if v is not None})
        out.update(officials=people, vacant_districts=res.get("vacant_districts") or [],
                   no_member_on_record=res.get("no_member_on_record") or [])
    levels = {r["level"] for r in rows}
    notes = [res["note"]] if res.get("note") else []
    notes += [NOTES[k] for k, on in (
        ("precinct", "precinct" in levels), ("zcta", "zcta" in levels),
        ("approximate", any(r.get("approximate") for r in rows)), ("not_on_file", bool(out["not_on_file"])),
        ("officials", want_officials and bool(officials)), ("us_only", want_officials and "CA" in countries)) if on]
    out.update(sources=sources, notes=notes)
    return out


def _flag(v) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


def _levels(v) -> list[str] | None:
    if v is None or v == "" or v == []:
        return None
    items = v if isinstance(v, list) else str(v).split(",")
    return [str(x).strip() for x in items if str(x).strip()] or None


def address_answer(params: dict) -> tuple[int, dict]:
    """(HTTP status, JSON body) for one /v1/address call."""
    S = site._server()
    address = params.get("address")
    if not isinstance(address, str) or not address.strip():
        return 400, {"error": "Send an address. " + ADDRESS_HINT}
    want = _flag(params.get("officials"))
    res = S.lookup_address(address, _levels(params.get("levels")), include_officials=want)
    if res.get("error"):
        if res.get("canada"):
            return 404, {"error": res["error"], "matched": False}
        if res.get("matched") is False:
            return 404, {"error": "The U.S. Census Geocoder found no match for that address. Check the street, city "
                                  "and state. PO boxes and new construction may not match.", "matched": False}
        if res.get("retry"):
            return 502, {"error": "The U.S. Census Geocoder didn't answer. Try again in a moment, or geocode the "
                                  "address another way and call /v1/point.", "retry": True}
        return 400, {"error": ADDRESS_HINT if "street address" in res["error"] else res["error"]}
    return 200, shape(res, want)


def point_answer(params: dict) -> tuple[int, dict]:
    """(HTTP status, JSON body) for one /v1/point call."""
    S = site._server()
    try:
        if isinstance(params.get("lat"), bool) or isinstance(params.get("lon"), bool):
            raise ValueError
        lat, lon = float(params["lat"]), float(params["lon"])
        if not (math.isfinite(lat) and math.isfinite(lon)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return 400, {"error": POINT_HINT}
    want = _flag(params.get("officials"))
    res = S.locate_point(lat, lon, _levels(params.get("levels")))
    if res.get("error"):
        return 400, {"error": res["error"]}
    if want:
        off = S.find_officials(lat=lat, lon=lon)
        res = {**res, **{k: off[k] for k in ("officials", "vacant_districts", "no_member_on_record") if off.get(k)}}
    return 200, shape(res, want)


# ---------- routes ----------

class _AccessLogFilter(logging.Filter):
    """uvicorn's access-log line holds the peer address and the path with its query string. For the API's two paths
    keep neither: a GET can carry ?address= or ?lat=&lon=."""

    def filter(self, record: logging.LogRecord) -> bool:
        a = record.args
        if isinstance(a, tuple) and len(a) == 5 and isinstance(a[2], str) and a[2].startswith(PATHS):
            record.args = ("-", a[1], a[2].split("?", 1)[0], a[3], a[4])
        return True


def _quiet_access_log() -> None:
    log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessLogFilter) for f in log.filters):
        log.addFilter(_AccessLogFilter())


def _json(status: int, body: dict, extra: dict | None = None) -> Response:
    if status >= 400:
        body = {**body, "docs": site.base_url() + DOCS_PATH}
    return JSONResponse(body, status_code=status, headers={**HEADERS, **(extra or {})})


async def _handle(request: Request, answer) -> Response:
    if request.method == "OPTIONS":   # a browser's CORS preflight; not counted against the limits
        return Response(status_code=204, headers=CORS)
    client = demo.client_ip(request)
    ok, retry, reason = _limiter().acquire(client)
    if not ok:
        per_minute, per_day = _limiter().limits()
        return _json(429, {"error": reason, "retry_after_s": retry,
                           "limits": {"per_minute": per_minute, "per_day": per_day, "at_once": _limiter().inflight_cap}},
                     {"Retry-After": str(retry)})
    try:
        if request.method == "POST":
            try:
                params = await request.json()
                if not isinstance(params, dict):
                    raise ValueError
            except Exception:
                return _json(400, {"error": "Send a JSON object, e.g. {\"address\": \"233 S Wacker Dr, Chicago, IL\", "
                                            "\"officials\": true}."})
        else:
            params = dict(request.query_params)
        try:
            status, body = await run_in_threadpool(answer, params)
        except Exception as e:   # name the kind of failure only: the message could hold what was asked
            print(f"api: {request.url.path} failed: {type(e).__name__}", flush=True)
            return _json(500, {"error": "Something went wrong on the server. Try again in a moment."})
        return _json(status, body)
    finally:
        _limiter().release(client)


def register(mcp) -> None:
    _quiet_access_log()

    @mcp.custom_route("/v1/address", methods=["GET", "POST", "OPTIONS"])
    async def v1_address(request: Request) -> Response:
        return await _handle(request, address_answer)

    @mcp.custom_route("/v1/point", methods=["GET", "POST", "OPTIONS"])
    async def v1_point(request: Request) -> Response:
        return await _handle(request, point_answer)
