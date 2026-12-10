"""Match a list of addresses to districts and officials: /v1/batch, /v1/batch.csv, the /match page and the
match_addresses tool.

  POST /v1/batch       JSON rows in ({"address": ...}, {"street", "city", "state", "zip"} or {"lat", "lon"}, each with
                       an optional "id"), one answer per row out, in the shape /v1/address gives, with a status:
                       matched, no_match, bad_input or error
  POST /v1/batch.csv   a CSV file as the request body in, the same file out with columns added
  GET  /match          a page that does the same with a file picker
  match_addresses      the MCP tool: up to 50 rows a call

Every row is located by the functions behind the single lookups (server.locate_point, server.officials_for) and the
JSON rows are arranged by api.shape, so a row's answer is the one /v1/address would give for it.

Geocoding. Both of the Census Bureau's geocoders are used, never in parallel:
  * fewer than BATCH_GEOCODER_MIN (200) addresses: the single-address geocoder the lookups use, one call after
    another. Measured in December 2026: about 0.2 seconds an address, 25 of 25 calls answered, twice.
  * more: the batch geocoder, one file of up to BATCH_GEOCODER_CHUNK (500) addresses per request. Measured the same
    day on files of 3 to 25 rows: 0.2 to 31 seconds whatever the size, and 3 calls in 10 failed (two with a 502,
    one of them after 60 seconds). So it is used only where one request replaces hundreds, and when a file fails its rows fall back to
    single calls. It accepts 10,000 rows a file; smaller files keep the wait for one answer under the 100 seconds a
    proxy in front of the server allows between bytes.
Across all callers at most BATCH_AT_ONCE (2) requests to the Census Bureau are in flight from here; a failed single
call is retried once, and after three unanswered in a row the rest of a list is not sent.

Limits (each an environment variable; the default follows):
  BATCH_MAX_ROWS      1,000      rows in one request
  BATCH_MAX_BYTES     2,000,000  size of one request body
  BATCH_ROWS_PER_DAY  5,000      rows per IP address in any 24 hours (rows the geocoder could not answer are given back)
  BATCH_PER_MINUTE    6          requests per IP address
  BATCH_PER_DAY       200        requests per IP address (one request at a time per IP address)
  BATCH_AT_ONCE       2          batches running at once across all callers; a third is told to come back (503)
  BATCH_MAX_SECONDS   900        the longest one batch may run before it is cut off, so a stalled caller frees its place
Past a per-IP limit the answer is 429 with a JSON body that names the limit and points to /local-officials-data.

Privacy. A list of people's addresses is personal data. Nothing from a request is written to disk, logged, cached
or put in the analytics database: the body is read into memory (never spooled to a temporary file, which is why the
CSV travels as the raw request body and not as a multipart form), the answer is streamed, and both are dropped when
the response ends. The only thing sent anywhere is each row's address fields, with a row number, to the Census
Bureau's geocoder (_census_post and demo.geocode); the caller's ids and other columns never leave. Log lines for
these paths carry the method, path and status only (_AccessLogFilter), and a failure is logged by its type. The
analytics count is "a batch ran" and how many rows it had (kinds `batch` and `batch_rows`), per day.

CSV safety. The size is checked against Content-Length before the body is read and again while it arrives. Text is
decoded as UTF-8, else Windows-1252, else Latin-1, so no file fails on its encoding. Rows shorter or longer than the
header are padded to one width so the added columns line up. Every cell this module adds is passed through safe():
one that starts with = + - @ (or a tab or carriage return) gets a leading apostrophe, so a spreadsheet shows it as
text; plain numbers are left alone. The caller's own cells are written back exactly as they came, formulas included:
they are the caller's data, and the page promises they come back untouched.
"""

from __future__ import annotations

import codecs
import collections
import csv
import io
import json
import logging
import math
import os
import re
import threading
import time
import urllib.request
import uuid
import zlib
from collections.abc import Iterator

import anyio
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from election_atlas import analytics, api, demo, pages, site

E = pages.E
PAGE_PATH = "/match"
JSON_PATH = "/v1/batch"
CSV_PATH = "/v1/batch.csv"
DOCS_PATH = "/guides/match-address-list-to-districts-and-officials"
MORE_PATH = "/local-officials-data"
SETTINGS = {"BATCH_MAX_ROWS": 1000, "BATCH_MAX_BYTES": 2_000_000, "BATCH_ROWS_PER_DAY": 5000, "BATCH_PER_MINUTE": 6,
            "BATCH_PER_DAY": 200, "BATCH_AT_ONCE": 2, "BATCH_MAX_SECONDS": 900, "BATCH_GEOCODER_MIN": 200,
            "BATCH_GEOCODER_CHUNK": 500}
TOOL_MAX_ROWS = 50
CENSUS_FILE_MAX = 10_000   # the Census batch geocoder's own limit per file
CENSUS_BATCH = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
CENSUS_TIMEOUT = 70        # seconds for one batch file (the Census gateway gives up at 60): under the 100 s a proxy waits
USER_AGENT = "boundary-atlas-batch/0.2"
GEOCODER_NAME = "U.S. Census Geocoder (Public_AR_Current)"   # as lookup_address names it
RETRY_PAUSE = 1.0          # seconds before the one retry of a failed geocoder call
GIVE_UP_AFTER = 3          # unanswered single calls in a row before the rest of a list is left unasked
STATUSES = ("matched", "no_match", "bad_input", "error")
ADDRESS_MAX, PART_MAX, ID_MAX = 200, 100, 200
MAX_COLUMNS = 500          # cells in one CSV row; rows are padded to the widest, so this bounds the answer's size

CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "86400",
        "Access-Control-Expose-Headers": "Retry-After, X-Match-Rows, X-Match-First-Column, X-Match-Delimiter"}
HEADERS = {**CORS, "Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff"}

NO_MATCH = "The U.S. Census Geocoder found no match for this address. Check the street, city and state."
TIE = "The U.S. Census Geocoder found more than one equally good match. Add a ZIP code or a fuller street name."
NON_EXACT = "Close match, not exact: check matched_address."
GEOCODER_DOWN = "The U.S. Census Geocoder didn't answer for this row. Try it again later."
ROW_FAILED = "Something went wrong on the server for this row. Try it again."
NO_ADDRESS = "No address in this row."
ROW_HINT = "Give each row an address (one line, with city and state), or street with city and state or zip, or lat and lon."

# The levels a CSV can ask for, in the order their columns are added. The first DEFAULT_CSV are added when none are named.
CSV_LEVELS = [("congressional_district", "Congressional district"), ("state_senate_district", "State senate district"),
              ("state_house_district", "State house district"), ("county", "County"), ("place", "City or town"),
              ("precinct", "Voting precinct"), ("council_district", "City council district"),
              ("county_district", "County board district"), ("state", "State"),
              ("county_subdivision", "Town or township"), ("zcta", "ZIP code area")]
DEFAULT_CSV = 9
# The levels find_officials reads for a point; their seats are the ones an official can hold.
OFFICIAL_LEVELS = ("state", "congressional_district", "state_senate_district", "state_house_district", "place",
                   "county_subdivision", "council_district", "county_district")
BASE_COLUMNS = ("match_status", "match_note", "matched_address", "lat", "lon")
DELIMITERS = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}
# Column names that are taken for the address when the caller names none (compared in lower case, punctuation as spaces).
GUESS = {"street": ("address", "street", "street address", "address1", "address 1", "address line 1", "street1",
                    "street 1", "mailing address", "home address", "full address"),
         "city": ("city", "town", "municipality"),
         "state": ("state", "st", "state code", "state abbreviation"),
         "zip": ("zip", "zip code", "zipcode", "zip5", "postal code", "postcode")}
PARTS = ("street", "city", "state", "zip")
NUMBER = re.compile(r"-?\d+(\.\d+)?")


def setting(name: str) -> int:
    try:
        return max(1, int(os.environ.get(name, "")))
    except ValueError:
        return SETTINGS[name]


class Refused(Exception):
    """A request that gets an error answer instead of a batch."""

    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.body = status, {"error": message, **extra}


# ---------- limits ----------

class RowBudget:
    """Rows matched per caller in the last 24 hours. In memory, one process; the least recently seen callers are
    forgotten first once MAX_CALLERS is reached (the same trade as server.OpenLimiter)."""

    MAX_CALLERS = 200_000

    def __init__(self):
        self.used: collections.OrderedDict[str, collections.deque] = collections.OrderedDict()
        self.lock = threading.Lock()

    def take(self, caller: str, n: int, now: float | None = None) -> tuple[bool, int, int]:
        """(allowed, rows left today before this request, retry_after_s)."""
        cap = setting("BATCH_ROWS_PER_DAY")
        now = time.time() if now is None else now
        with self.lock:
            q = self.used.pop(caller, None) or collections.deque()
            self.used[caller] = q
            while q and q[0][0] <= now - 86400:
                q.popleft()
            while len(self.used) > self.MAX_CALLERS:
                self.used.popitem(last=False)
            spent = sum(rows for _, rows in q)
            if spent + n > cap:
                return False, max(cap - spent, 0), (int(q[0][0] + 86400 - now) + 1 if q else 1)
            if n:
                q.append([now, n])
            return True, cap - spent, 0

    def give_back(self, caller: str, n: int) -> None:
        """Return rows that were charged but never answered (the geocoder was down)."""
        with self.lock:
            q = self.used.get(caller)
            while q and n > 0:
                took = min(n, q[-1][1])
                q[-1][1] -= took
                n -= took
                if not q[-1][1]:
                    q.pop()


class Gate:
    """How many batches are running, across all callers."""

    def __init__(self):
        self.running = 0
        self.lock = threading.Lock()

    def enter(self) -> bool:
        with self.lock:
            if self.running >= setting("BATCH_AT_ONCE"):
                return False
            self.running += 1
            return True

    def leave(self) -> None:
        with self.lock:
            self.running = max(self.running - 1, 0)


BUDGET = RowBudget()
GATE = Gate()
LIMITER = None
_CENSUS = threading.BoundedSemaphore(setting("BATCH_AT_ONCE"))   # requests in flight to the Census Bureau from here


def _limiter():
    """Per IP address: batches a minute and a day, one at a time. Its own bucket, apart from the single lookups."""
    global LIMITER
    if LIMITER is None:
        LIMITER = site._server().OpenLimiter("BATCH_PER_MINUTE", SETTINGS["BATCH_PER_MINUTE"], "BATCH_PER_DAY",
                                             SETTINGS["BATCH_PER_DAY"], 1, "batches")
    return LIMITER


def limits() -> dict:
    per_minute, per_day = _limiter().limits()
    return {"rows_per_request": setting("BATCH_MAX_ROWS"), "bytes_per_request": setting("BATCH_MAX_BYTES"),
            "rows_per_day": setting("BATCH_ROWS_PER_DAY"), "requests_per_minute": per_minute,
            "requests_per_day": per_day, "at_once": 1}


def _more() -> str:
    return site.base_url() + MORE_PATH


def _too_many() -> Refused:
    return Refused(413, f"That list has more than {setting('BATCH_MAX_ROWS'):,} rows, the most one request takes. "
                        f"Split it, or for larger lists see {_more()}", limits=limits(), more=_more())


def _charge(caller: str, n: int) -> None:
    ok, left, retry = BUDGET.take(caller, n)
    if not ok:
        raise Refused(429, f"Daily limit reached: {setting('BATCH_ROWS_PER_DAY'):,} rows per IP address in 24 hours, "
                           f"and {left:,} are left. For larger lists see {_more()}",
                      retry_after_s=retry, rows_left=left, limits=limits(), more=_more())


# ---------- geocoding ----------

def _census_post(file: bytes) -> bytes:
    """One request to the Census batch geocoder: a CSV of (row number, street, city, state, ZIP) in, its CSV out.
    With demo.geocode, the only place anything from a list leaves this server."""
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="addressFile"; filename="addresses.csv"\r\n'
            "Content-Type: text/csv\r\n\r\n").encode() + file + (
        f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="benchmark"\r\n\r\nPublic_AR_Current\r\n'
        f"--{boundary}--\r\n").encode()
    req = urllib.request.Request(CENSUS_BATCH, data=body, headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=CENSUS_TIMEOUT) as r:
        return r.read()


def geocode_file(asks: list[tuple]) -> dict[int, dict] | None:
    """Geocode (row number, street, city, state, zip) tuples with one batch file. A one-line address goes in the
    street field with the others empty, which the geocoder parses. Returns, by row number: {matched_address, lat,
    lon, match_type} for a match, {"tie": True}, or {} for no match; a row number that is missing got no answer.
    None when the request failed (it is not sent again: the caller falls back to single calls)."""
    buf = io.StringIO()
    csv.writer(buf).writerows(asks)
    try:
        with _CENSUS:
            raw = _census_post(buf.getvalue().encode())
    except Exception as e:   # the type only: the message could carry what was sent
        print(f"batch: the Census batch geocoder failed: {type(e).__name__}", flush=True)
        return None
    out: dict[int, dict] = {}
    try:
        for rec in csv.reader(io.StringIO(raw.decode("utf-8", "replace"))):
            try:
                i, kind = int(rec[0]), rec[2].strip().lower()
            except (IndexError, ValueError):
                continue
            if kind == "match":
                try:
                    lon, lat = (float(x) for x in rec[5].split(","))
                except (IndexError, ValueError):
                    continue
                out[i] = {"matched_address": rec[4], "lat": lat, "lon": lon,
                          "match_type": "non_exact" if rec[3].strip().lower() == "non_exact" else "exact"}
            elif kind == "tie":
                out[i] = {"tie": True}
            elif kind == "no_match":
                out[i] = {}
    except csv.Error:
        pass
    return out


def geocode_one(address: str) -> dict | None:
    """One address through the single-address geocoder the lookups use: its match, {} for no match, None when the
    geocoder didn't answer (after one retry)."""
    for attempt in (0, 1):
        try:
            with _CENSUS:
                return demo.geocode(address)
        except demo.DemoError as e:
            if e.status == 404:
                return {}
        except Exception as e:
            print(f"batch: the Census geocoder failed: {type(e).__name__}", flush=True)
        if attempt == 0:
            time.sleep(RETRY_PAUSE)
    return None


# ---------- one row ----------

def _text(v) -> str | None:
    """A cell or JSON value as one line of text; None when it is not text or a number."""
    if v is None:
        return ""
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return None
    return " ".join(str(v).split())


def address_row(index: int, line: str | None = None, parts: tuple | None = None) -> dict:
    """A row to geocode from a one-line address or from (street, city, state, zip), or a bad_input row."""
    row: dict = {"index": index}
    if parts is not None:
        street, city, state, zip_ = parts
        if not any(parts):
            return {**row, "bad": NO_ADDRESS}
        if not street or not (zip_ or (city and state)):
            return {**row, "bad": "An address needs a street with a city and state, or a street with a ZIP code."}
        if any(len(p) > PART_MAX for p in parts):
            return {**row, "bad": f"An address part is longer than {PART_MAX} characters."}
        tail = " ".join(x for x in (state, zip_) if x)
        return {**row, "line": ", ".join(x for x in (street, city, tail) if x), "fields": parts}
    if not line:
        return {**row, "bad": NO_ADDRESS}
    if not 5 <= len(line) <= ADDRESS_MAX:
        return {**row, "bad": api.ADDRESS_HINT}
    return {**row, "line": line, "fields": (line, "", "", "")}


def read_row(index: int, raw) -> dict:
    """A row of a JSON batch (or of the tool's list) as a row to work on. A row with lat and lon is located as it
    is; its address, if it has one, is not sent to the geocoder."""
    if isinstance(raw, str):
        raw = {"address": raw}
    if not isinstance(raw, dict):
        return {"index": index, "bad": ROW_HINT}
    extra: dict = {}
    rid = raw.get("id")
    if rid is not None:
        if isinstance(rid, bool) or not isinstance(rid, (str, int, float)) or len(str(rid)) > ID_MAX:
            return {"index": index, "bad": f"id must be a string or a number, up to {ID_MAX} characters."}
        extra["id"] = rid
    if raw.get("lat") is not None or raw.get("lon") is not None:
        try:
            if isinstance(raw.get("lat"), bool) or isinstance(raw.get("lon"), bool):
                raise ValueError
            lat, lon = float(raw["lat"]), float(raw["lon"])
            if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return {"index": index, **extra, "bad": "lat must be a number from -90 to 90 and lon from -180 to 180."}
        return {"index": index, **extra, "lat": lat, "lon": lon}
    if raw.get("address") is not None:
        line = _text(raw["address"]) if isinstance(raw["address"], str) else None
        return {**(address_row(index, line) if line is not None else {"index": index, "bad": ROW_HINT}), **extra}
    parts = tuple(_text(raw.get(k)) for k in PARTS)
    if None in parts or not any(parts):
        return {"index": index, **extra, "bad": ROW_HINT}
    return {**address_row(index, parts=parts), **extra}


def locate(lat: float, lon: float, levels: list[str] | None, want: bool) -> dict:
    """What lookup_address returns for a point it has geocoded: locate_point's answer for `levels` and, with `want`,
    find_officials' lists. One point-in-polygon pass serves both (find_officials would run a second), which halves
    the work per row; tests hold the result equal to the single lookup's."""
    S = site._server()
    if not want:
        return S.locate_point(lat, lon, levels)
    asked = levels or sorted(S.ALL_LEVELS - {"country", "vtd_2020"})
    loc = S.locate_point(lat, lon, sorted(set(asked) | set(OFFICIAL_LEVELS)))
    if loc.get("error"):
        return loc
    geos = [r["id"] for r in loc["results"] if r["level"] in OFFICIAL_LEVELS]
    people = S.officials_for(geos)
    held = {o["geo_id"] for o in people}
    out = {**loc, "results": [r for r in loc["results"] if r["level"] in asked]}
    for k in ("not_found", "no_data", "not_on_file"):
        if k in loc:
            out[k] = [lvl for lvl in asked if lvl in loc[k]] if k != "not_on_file" else [lvl for lvl in loc[k] if lvl in asked]
    if "not_on_file" in out and not out["not_on_file"]:
        del out["not_on_file"]
    out.update(officials=people,
               vacant_districts=[g for g in geos if g.startswith("us:congressional_district:") and g not in held],
               no_member_on_record=[g for g in geos if g not in held and g.startswith(
                   ("us:state_senate_district:", "us:state_house_district:"))])
    return out


def _finish(row: dict, geo: dict | None, levels: list[str] | None, want: bool) -> dict:
    """A row with its outcome: status, note and, when it was located, `res` in lookup_address' shape."""
    def out(status: str, note: str = "", **more) -> dict:
        return {"row": row, "status": status, "note": note, "res": None, **more}
    if "bad" in row:
        return out("bad_input", row["bad"])
    if "line" in row:
        if geo is None:
            return out("error", GEOCODER_DOWN)
        if not geo or geo.get("tie"):
            return out("no_match", TIE if geo else NO_MATCH)
        lat, lon = geo["lat"], geo["lon"]
    else:
        geo, lat, lon = None, row["lat"], row["lon"]
    try:
        res = locate(lat, lon, levels, want)
    except Exception as e:   # the type only: the message could hold the point
        print(f"batch: a row failed: {type(e).__name__}", flush=True)
        return out("error", ROW_FAILED)
    if res.get("error"):
        return out("bad_input", res["error"])
    if not res["results"] and res.get("note"):   # outside every state and province in the atlas
        return out("no_match", res["note"])
    if geo:
        res = {"matched_address": geo["matched_address"], "geocoder": GEOCODER_NAME, **res}
    kind = (geo or {}).get("match_type")
    return {"row": row, "status": "matched", "note": NON_EXACT if kind == "non_exact" else "", "res": res,
            "match_type": kind}


def match(rows: list[dict], levels: list[str] | None, want: bool, use_file: bool) -> Iterator[dict]:
    """Every row with its outcome, in the order given. Geocoder calls are made one at a time: with use_file, one
    batch file per BATCH_GEOCODER_CHUNK addresses, and single calls for a file that failed; otherwise single calls."""
    size = min(setting("BATCH_GEOCODER_CHUNK"), CENSUS_FILE_MAX) if use_file else len(rows)
    down, i = 0, 0   # down: single calls in a row that got no answer
    while i < len(rows):
        chunk, asks = [], []
        while i < len(rows) and len(asks) < size:
            if "line" in rows[i]:
                asks.append((rows[i]["index"], *rows[i]["fields"]))
            chunk.append(rows[i])
            i += 1
        found = geocode_file(asks) if use_file and asks else None
        for row in chunk:
            geo = None
            if "line" in row and found is not None:
                geo = found.get(row["index"])
            elif "line" in row:
                geo = geocode_one(row["line"]) if down < GIVE_UP_AFTER else None
                down = down + 1 if geo is None else 0
            yield _finish(row, geo, levels, want)


def _use_file(rows: list[dict]) -> bool:
    return sum("line" in r for r in rows) >= setting("BATCH_GEOCODER_MIN")


def _levels(v) -> list[str] | None:
    """The `levels` option, checked: None for all."""
    levels = api._levels(v)
    known = site._server().ALL_LEVELS
    bad = [lvl for lvl in (levels or []) if lvl not in known]
    if bad:
        raise Refused(400, f"Unknown levels {bad}; use {sorted(known)}")
    return levels


# ---------- JSON ----------

def json_row(m: dict, want: bool, shared: dict) -> dict:
    """One row of the JSON answer: index, the caller's id, status, then what /v1/address gives. Sources and notes
    are collected in `shared` and sent once, after the rows."""
    row = m["row"]
    out = {"index": row["index"], **({"id": row["id"]} if "id" in row else {}), "status": m["status"]}
    if m["status"] != "matched":
        return {**out, "error": m["note"]}
    try:
        body = api.shape(m["res"], want)
    except Exception as e:
        print(f"batch: a row failed: {type(e).__name__}", flush=True)
        return {**out, "status": "error", "error": ROW_FAILED}
    for s in body.pop("sources"):
        shared["sources"].setdefault(s["id"], s)
    for n in body.pop("notes"):
        shared["notes"].setdefault(n)
    if m.get("match_type"):
        out["match_type"] = m["match_type"]
    return {**out, **body}


def _dumps(v) -> bytes:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":")).encode()


def json_answer(rows: list[dict], levels: list[str] | None, want: bool, use_file: bool, tally: collections.Counter) -> Iterator[bytes]:
    """The JSON answer a piece at a time: the rows as they are finished, then the summary, sources and notes."""
    shared: dict = {"sources": {}, "notes": {}}
    yield b'{"results":['
    for n, m in enumerate(match(rows, levels, want, use_file)):
        row = json_row(m, want, shared)
        tally[row["status"]] += 1
        yield (b",\n" if n else b"\n") + _dumps(row)
    yield b"\n]," + _dumps({"summary": summary(len(rows), tally), "sources": list(shared["sources"].values()),
                            "notes": list(shared["notes"])})[1:]


def summary(n: int, tally: collections.Counter) -> dict:
    return {"rows": n, **{k: tally[k] for k in STATUSES}}


def read_json(raw: bytes, query: dict) -> tuple[list[dict], list[str] | None, bool]:
    """(rows, levels, officials) from a /v1/batch body: a list of rows (options in the query string), or an object
    with `rows` and the options."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        body = None
    if isinstance(body, list):
        body = {"rows": body}
    if not isinstance(body, dict) or not isinstance(body.get("rows"), list) or not body["rows"]:
        raise Refused(400, 'Send a JSON list of rows, or {"rows": [...], "levels": [...], "officials": true}. ' + ROW_HINT)
    if len(body["rows"]) > setting("BATCH_MAX_ROWS"):
        raise _too_many()
    levels = _levels(body["levels"] if body.get("levels") is not None else query.get("levels"))
    want = api._flag(body["officials"] if body.get("officials") is not None else query.get("officials"))
    return [read_row(i, r) for i, r in enumerate(body["rows"])], levels, want


# ---------- CSV ----------

def safe(v) -> str:
    """A cell this module adds, made safe for a spreadsheet: text that starts like a formula gets a leading
    apostrophe. Plain numbers (a longitude is negative) are left as they are."""
    s = "" if v is None else str(v)
    if s and s[0] in "=+-@\t\r" and not NUMBER.fullmatch(s):
        return "'" + s
    return s


def _norm(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name.lower()).split())


def _delimiter(text: str) -> str:
    """The separator of the first line: the one of , ; tab | that appears most outside quotes."""
    counts, quoted = collections.Counter(), False
    for ch in text[:65536]:
        if ch == '"':
            quoted = not quoted
        elif ch in "\r\n" and not quoted:
            break
        elif ch in DELIMITERS and not quoted:
            counts[ch] += 1
    return max(DELIMITERS, key=lambda d: counts[d]) if counts else ","


def read_csv(raw: bytes) -> tuple[list[list[str]], dict]:
    """(records, format) for an uploaded file. Never fails on encoding; a file that is not CSV is Refused."""
    if raw[:4] == b"PK\x03\x04" or raw[:4] == b"\xd0\xcf\x11\xe0":
        raise Refused(400, "That is an Excel workbook, not a CSV file. In Excel choose Save As, then CSV.")
    bom, encoding = raw.startswith(codecs.BOM_UTF8), "utf-8"
    if raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        text, encoding = raw.decode("utf-16", "replace"), "utf-16"
    else:
        try:
            text = raw.decode("utf-8-sig" if bom else "utf-8")
        except UnicodeDecodeError:
            try:
                text, encoding = raw.decode("cp1252"), "cp1252"
            except UnicodeDecodeError:
                text, encoding = raw.decode("latin-1"), "latin-1"
    if "\x00" in text:
        raise Refused(400, "That file is not plain text. Save the list as CSV and send that.")
    fmt = {"delimiter": _delimiter(text), "newline": "\r\n" if "\r\n" in text else "\n", "bom": bom or encoding != "utf-8"}
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=fmt["delimiter"])
    records, cap = [], setting("BATCH_MAX_ROWS") + 1   # the header and the rows
    try:
        for rec in reader:
            if not rec:   # a blank line: left out of the answer
                continue
            if len(rec) > MAX_COLUMNS:
                raise Refused(400, f"A row near line {reader.line_num:,} has more than {MAX_COLUMNS} columns. Check "
                                   "that the file is CSV.")
            records.append(rec)
            if len(records) > cap:
                raise _too_many()
    except csv.Error:
        raise Refused(400, f"The file could not be read as CSV near line {reader.line_num:,}: a quoted cell is not "
                           "closed, or a cell is very long.") from None
    if len(records) < 2:
        raise Refused(400, "The file needs a first row of column names and at least one row under it.")
    return records, fmt


def _column(spec: str, header: list[str]) -> int:
    """The position of the column a caller named: by its name (case ignored), else by its number, counting from 1."""
    names = [h.strip().lower() for h in header]
    spec = spec.strip()
    if spec.lower() in names:
        return names.index(spec.lower())
    if spec.isdigit() and 1 <= int(spec) <= len(header):
        return int(spec) - 1
    raise Refused(400, "One of the columns named for the address is not in the file. Name a column as it is written in "
                       f"the first row, or give its number, counting from 1 (the file has {len(header)} columns).")


def address_columns(query: dict, header: list[str]) -> dict[str, int]:
    """Which columns hold the address: {"address": i} for one column, or some of street, city, state, zip."""
    if query.get("address"):
        return {"address": _column(query["address"], header)}
    named = {k: _column(query[k], header) for k in PARTS if query.get(k)}
    if named:
        if "street" not in named:
            raise Refused(400, "Say which column holds the street: street=<column name or number>.")
        return named
    norm = [_norm(h) for h in header]
    guess = {k: next((i for i, h in enumerate(norm) if h in names), None) for k, names in GUESS.items()}
    guess = {k: i for k, i in guess.items() if i is not None}
    if "street" in guess and ("zip" in guess or {"city", "state"} <= set(guess)):
        return guess
    if "street" in guess:
        return {"address": guess["street"]}
    raise Refused(400, "Say which column holds the address: address=<column name or number> for one column, or "
                       "street=, city=, state= and zip= for separate ones.")


def csv_levels(v) -> list[str]:
    known = [lvl for lvl, _ in CSV_LEVELS]
    asked = _levels(v)
    if asked is None:
        return known[:DEFAULT_CSV]
    bad = [lvl for lvl in asked if lvl not in known]
    if bad:
        raise Refused(400, f"A CSV can carry these levels: {known} (got {bad}).")
    return [lvl for lvl in known if lvl in asked]


def added_columns(levels: list[str], want: bool, header: list[str]) -> list[str]:
    """The names of the columns added to the file. A name the file already uses gets _2."""
    names = list(BASE_COLUMNS)
    for lvl in levels:
        names += [f"{lvl}_name", f"{lvl}_id"] + ([f"{lvl}_official", f"{lvl}_office"] if want and lvl in OFFICIAL_LEVELS else [])
    taken = {h.strip().lower() for h in header}
    return [f"{n}_2" if n in taken else n for n in names]


def _label(g: dict) -> str:
    """A district's name as a person reads it: 'IL-07' for a congressional district, the state's own word for its
    lower house, otherwise the name on file."""
    try:
        if g["level"] == "congressional_district":
            return pages.cd_label(g["code"], g["region"], True)
        if g["level"] in ("state_senate_district", "state_house_district"):
            return pages.leg_label(g["level"], g["name"], g["region"])
    except (KeyError, ValueError):
        pass
    return g["name"]


def csv_cells(m: dict, levels: list[str], want: bool, width: int) -> list[str]:
    """The cells added to one row, each made safe for a spreadsheet."""
    res = m["res"]
    if not res:
        return [m["status"], safe(m["note"])] + [""] * (width - 2)
    cells = [m["status"], m["note"], res.get("matched_address") or "", f"{res['lat']:.6f}", f"{res['lon']:.6f}"]
    by: dict[str, dict] = {}
    for r in res["results"]:
        by.setdefault(r["level"], r)
    town = by.get("county_subdivision")
    if "place" not in by and town and not pages.statistical(town["name"]) \
            and town["id"].rsplit(":", 1)[1][:2] in pages.MUNICIPAL_TOWNSHIP_STATES:
        by["place"] = town   # where towns and townships are the local government, the town is the "city or town"
    people = collections.defaultdict(list)
    for o in res.get("officials") or []:
        people[o["geo_id"]].append(o)
    for lvl in levels:
        g = by.get(lvl)
        cells += [_label(g), g["id"]] if g else ["", ""]
        if want and lvl in OFFICIAL_LEVELS:
            who = people.get(g["id"], []) if g else []
            offices = [o["office"] for o in who]
            cells += ["; ".join(o["name"] for o in who), offices[0] if len(set(offices)) == 1 else "; ".join(offices)]
    return [safe(c) for c in cells]


def read_upload(raw: bytes, query: dict) -> dict:
    """An uploaded CSV, ready to match: its records and format, the rows to work on, the levels and the new columns.
    Only the address columns are read; every other cell is carried to the output as it is."""
    records, fmt = read_csv(raw)
    header = records[0]
    cols = address_columns(query, header)
    levels, want = csv_levels(query.get("levels")), api._flag(query.get("officials"))

    def cell(rec: list[str], k: str) -> str:
        i = cols.get(k)
        return " ".join(rec[i].split()) if i is not None and i < len(rec) else ""
    if "address" in cols:
        rows = [address_row(n, cell(rec, "address")) for n, rec in enumerate(records[1:])]
    else:
        rows = [address_row(n, parts=tuple(cell(rec, k) for k in PARTS)) for n, rec in enumerate(records[1:])]
    width = max(len(rec) for rec in records)
    return {"records": records, "fmt": fmt, "rows": rows, "levels": levels, "want": want, "width": width,
            "added": added_columns(levels, want, header)}


def csv_answer(up: dict, use_file: bool, tally: collections.Counter) -> Iterator[bytes]:
    """The file back a line at a time: each record as it came, padded to the widest row, then the added cells."""
    fmt, width, added = up["fmt"], up["width"], up["added"]
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=fmt["delimiter"], lineterminator=fmt["newline"])

    def line(rec: list[str], more: list[str]) -> bytes:
        writer.writerow(rec + [""] * (width - len(rec)) + more)
        text = buf.getvalue()
        buf.seek(0)
        buf.truncate()
        return text.encode("utf-8")
    yield (codecs.BOM_UTF8 if fmt["bom"] else b"") + line(up["records"][0], added)
    # a town can stand in for the city, so it is located whenever the city is asked for
    located = up["levels"] + (["county_subdivision"] if "place" in up["levels"] and "county_subdivision" not in up["levels"] else [])
    for m in match(up["rows"], located, up["want"], use_file):
        tally[m["status"]] += 1
        yield line(up["records"][m["row"]["index"] + 1], csv_cells(m, up["levels"], up["want"], len(added)))


# ---------- the MCP tool ----------

def match_addresses(rows: list[dict | str], levels: list[str] | None = None, include_officials: bool = False) -> dict:
    """Batch address lookup, US addresses or points: match a list of up to 50 street addresses (or lat/lon points) to
    the districts that contain each one, and optionally the elected officials who represent it, in one call.

    Each row is an address on one line ('233 S Wacker Dr, Chicago, IL 60606'), or an object: {"address": ...},
    {"street", "city", "state", "zip"}, or {"lat", "lon"} (points also work in Canada), with an optional "id" that is
    echoed back. The answer has one entry per row, in order, with `index`, your `id` and a `status`: 'matched' (then
    `matched_address`, `lat`, `lon`, `districts` and, with include_officials=True, `officials`, as lookup_address and
    find_officials give them), 'no_match' (the geocoder found nothing; PO boxes and new construction may not match),
    'bad_input', or 'error' (the geocoder didn't answer: try that row again). `summary` counts the statuses;
    `sources` and `notes` apply to the whole answer. Pass `levels` (for example ['congressional_district',
    'state_senate_district', 'state_house_district']) to keep the answer small: all levels for 50 rows is long.
    Addresses are matched by the free U.S. Census Geocoder (sent to census.gov, not stored here), one after another,
    so 50 rows take about 10 seconds. For one address call lookup_address. For longer lists use the hosted server's
    POST /v1/batch (JSON) or the /match page (CSV in, CSV out).
    """
    S = site._server()
    if not isinstance(rows, list) or not rows:
        return {"error": "Give rows: a list of addresses, or of objects with address, or lat and lon."}
    if len(rows) > TOOL_MAX_ROWS:
        return {"error": f"Up to {TOOL_MAX_ROWS} rows a call (got {len(rows)}). Split the list and call again, or "
                         f"send up to {setting('BATCH_MAX_ROWS'):,} rows to POST /v1/batch on the hosted server."}
    try:
        levels = _levels(levels)
        work = [read_row(i, r) for i, r in enumerate(rows)]
        caller = S._KEY.get()   # empty over stdio: a local server has no daily allowance to keep
        if caller:
            _charge(caller, sum("bad" not in r for r in work))
    except Refused as e:
        return e.body
    tally: collections.Counter = collections.Counter()
    shared: dict = {"sources": {}, "notes": {}}
    results = []
    for m in match(work, levels, bool(include_officials), use_file=False):
        results.append(json_row(m, bool(include_officials), shared))
        tally[results[-1]["status"]] += 1
    if caller:
        BUDGET.give_back(caller, tally["error"])
    _count("tool", len(work))
    return {"results": results, "summary": summary(len(work), tally), "sources": list(shared["sources"].values()),
            "notes": list(shared["notes"])}


# ---------- routes ----------

def _count(kind: str, rows: int) -> None:
    """All that is recorded about a batch: that one ran, and how many rows it had (daily counts)."""
    analytics.COLLECTOR.add("batch", kind)
    analytics.COLLECTOR.add("batch_rows", kind, n=rows)


class _AccessLogFilter(logging.Filter):
    """As api._AccessLogFilter, for these paths: uvicorn's access-log line keeps the method, path and status, and
    loses the peer address and the query string (which names the address columns)."""

    def filter(self, record: logging.LogRecord) -> bool:
        a = record.args
        if isinstance(a, tuple) and len(a) == 5 and isinstance(a[2], str) and a[2].startswith((JSON_PATH, PAGE_PATH)):
            record.args = ("-", a[1], a[2].split("?", 1)[0], a[3], a[4])
        return True


def _quiet_access_log() -> None:
    log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _AccessLogFilter) for f in log.filters):
        log.addFilter(_AccessLogFilter())


def _json(status: int, body: dict, extra: dict | None = None) -> Response:
    return JSONResponse({**body, "docs": site.base_url() + DOCS_PATH}, status_code=status, headers={**HEADERS, **(extra or {})})


async def _body(request: Request) -> bytes:
    """The request body, refused before it is read when Content-Length says it is too large, and cut off while it
    arrives when there is no Content-Length to trust."""
    cap = setting("BATCH_MAX_BYTES")
    too_large = Refused(413, f"That is larger than one request can be ({cap:,} bytes). Split the list, or for larger "
                             f"lists see {_more()}", limits=limits(), more=_more())
    try:
        if int(request.headers.get("content-length", "0")) > cap:
            raise too_large
    except ValueError:
        pass
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > cap:
            raise too_large
    return bytes(buf)


class _Streamed(StreamingResponse):
    """A streamed response that calls `done` when it ends, however it ends: finished, failed, the caller gone
    before the first byte, or cut off after BATCH_MAX_SECONDS (a caller that stops reading must not keep one of
    the few places a batch can run in)."""

    done = staticmethod(lambda: None)

    async def __call__(self, scope, receive, send) -> None:
        try:
            with anyio.move_on_after(setting("BATCH_MAX_SECONDS")):
                await super().__call__(scope, receive, send)
        finally:
            self.done()


def _streamed(request: Request, pieces: Iterator[bytes], media_type: str, headers: dict, done) -> Response:
    """A response sent as its pieces are made, so a long list keeps bytes moving. It is compressed here, flushing
    after every piece, because the server's gzip layer would hold small pieces back."""
    gz = "gzip" in request.headers.get("accept-encoding", "").lower()
    packer = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS) if gz else None

    async def body():
        while True:
            piece = await run_in_threadpool(next, pieces, None)
            if piece is None:
                break
            yield packer.compress(piece) + packer.flush(zlib.Z_SYNC_FLUSH) if packer else piece
        if packer:
            yield packer.flush()
    res = _Streamed(body(), media_type=media_type, headers={
        **HEADERS, **headers, **({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"} if gz else {})})
    res.done = done
    return res


async def _handle(request: Request, kind: str) -> Response:
    if request.method == "OPTIONS":   # a browser's CORS preflight; not counted against the limits
        return Response(status_code=204, headers=CORS)
    S = site._server()
    client = demo.client_ip(request)
    ok, retry, reason = _limiter().acquire(client)
    if not ok:
        analytics.COLLECTOR.add("limited", "batch")
        return _json(429, {"error": f"{reason} For larger lists see {_more()}", "retry_after_s": retry,
                           "limits": limits(), "more": _more()}, {"Retry-After": str(retry)})
    handed = False   # True once the streamed response owns the release of the limiter and the gate
    try:
        try:
            raw = await _body(request)   # before a place is taken: a slow upload must not hold one
        except Refused as e:
            return _json(e.status, e.body)
        if not GATE.enter():
            return _json(503, {"error": "Other lists are being matched right now. Try again in a minute.",
                               "retry_after_s": 30}, {"Retry-After": "30"})
        try:
            query = dict(request.query_params)
            caller = S._anon_id(client)   # the id the MCP side knows this address by, so both draw on one allowance
            tally: collections.Counter = collections.Counter()
            if kind == "csv":
                up = await run_in_threadpool(read_upload, raw, query)
                del raw
                rows = up["rows"]
            else:
                rows, levels, want = await run_in_threadpool(read_json, raw, query)
                del raw
            _charge(caller, sum("bad" not in r for r in rows))
            use_file = _use_file(rows)
            if kind == "csv":
                pieces = csv_answer(up, use_file, tally)
                media, headers = "text/csv; charset=utf-8", {
                    "Content-Disposition": 'attachment; filename="matched.csv"', "X-Match-Rows": str(len(rows)),
                    "X-Match-First-Column": str(up["width"]), "X-Match-Delimiter": DELIMITERS[up["fmt"]["delimiter"]]}
            else:
                pieces = json_answer(rows, levels, want, use_file, tally)
                media, headers = "application/json", {"X-Match-Rows": str(len(rows))}
            _count(kind, len(rows))

            def done() -> None:
                GATE.leave()
                _limiter().release(client)
                BUDGET.give_back(caller, tally["error"])
            handed = True
            return _streamed(request, pieces, media, headers, done)
        except Refused as e:
            if e.status == 429:
                analytics.COLLECTOR.add("limited", "batch_rows")
            return _json(e.status, e.body, {"Retry-After": str(e.body["retry_after_s"])} if "retry_after_s" in e.body else None)
        except Exception as e:   # name the kind of failure only: the message could hold what was sent
            print(f"batch: {request.url.path} failed: {type(e).__name__}", flush=True)
            return _json(500, {"error": "Something went wrong on the server. Try again in a moment."})
        finally:
            if not handed:
                GATE.leave()
    finally:
        if not handed:
            _limiter().release(client)


# ---------- the page ----------

SCRIPT = r"""<script>
(() => {
  const $ = s => document.querySelector(s);
  const CFG = __CFG__;
  const DELIMS = {comma: ',', semicolon: ';', tab: '\t', pipe: '|'};
  const msg = $('#m-msg'), out = $('#m-out'), go = $('#m-go');
  let file = null, busy = false, url = null;

  // A CSV reader fed a piece of text at a time; row(cells) is called for each finished record.
  function reader(delim, row) {
    let cells = [], cell = '', quoted = false, closing = false, fresh = true, any = false;
    const end = () => { cells.push(cell); cell = ''; fresh = true; };
    return {
      feed(text) {
        for (const ch of text) {
          if (quoted) {
            if (closing) {
              closing = false;
              if (ch === '"') { cell += '"'; continue; }
              quoted = false;
            } else { if (ch === '"') closing = true; else cell += ch; continue; }
          }
          if (ch === '"' && fresh && cell === '') { quoted = true; fresh = false; any = true; }
          else if (ch === delim) { end(); any = true; }
          else if (ch === '\n') { end(); row(cells); cells = []; any = false; }
          else if (ch !== '\r') { cell += ch; fresh = false; any = true; }
        }
      },
      done() { if (any || cells.length) { end(); row(cells); } }
    };
  }
  function firstRow(buf) {
    const b = new Uint8Array(buf);
    let text;
    if (b[0] === 0xFF && b[1] === 0xFE) text = new TextDecoder('utf-16le').decode(b);
    else if (b[0] === 0xFE && b[1] === 0xFF) text = new TextDecoder('utf-16be').decode(b);
    else {
      text = new TextDecoder('utf-8').decode(b);
      if (text.split('\n', 1)[0].includes('�')) text = new TextDecoder('windows-1252').decode(b);
    }
    text = text.replace(/^﻿/, '');
    const counts = {}; let q = false;
    for (const ch of text) {
      if (ch === '"') q = !q;
      else if ((ch === '\n' || ch === '\r') && !q) break;
      else if (!q && Object.values(DELIMS).includes(ch)) counts[ch] = (counts[ch] || 0) + 1;
    }
    const delim = Object.values(DELIMS).reduce((a, d) => (counts[d] || 0) > (counts[a] || 0) ? d : a, ',');
    let header = null;
    const r = reader(delim, cells => { if (!header) header = cells; });
    r.feed(text); if (!header) r.done();
    return header || [];
  }
  const norm = s => s.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  function fill(header) {
    const guess = {};
    for (const k of Object.keys(CFG.guess)) {
      const i = header.findIndex(h => CFG.guess[k].includes(norm(h)));
      if (i >= 0) guess[k] = i + 1;
    }
    for (const k of ['address', 'street', 'city', 'state', 'zip']) {
      const sel = $('#c-' + k);
      sel.replaceChildren();
      if (k !== 'address' && k !== 'street') sel.add(new Option('(none)', ''));
      header.forEach((h, i) => sel.add(new Option(h.trim() || 'Column ' + (i + 1), String(i + 1))));
      const pick = guess[k === 'address' ? 'street' : k];
      if (pick) sel.value = String(pick);
    }
    const parts = guess.street && (guess.zip || (guess.city && guess.state));
    $(parts ? '#m-parts' : '#m-one').checked = true;
    mode();
  }
  function mode() {
    const parts = $('#m-parts').checked;
    $('#m-one-cols').hidden = parts; $('#m-parts-cols').hidden = !parts;
  }
  $('#m-one').onchange = $('#m-parts').onchange = mode;
  $('#m-file').onchange = async e => {
    file = e.target.files[0] || null;
    out.replaceChildren(); msg.textContent = ''; msg.className = 'note';
    $('#m-cols').disabled = true; go.disabled = true;
    if (!file) return;
    if (file.size > CFG.maxBytes) { file = null; return fail('That file is larger than ' + CFG.maxBytesText + '. Split the list into smaller files.'); }
    const header = firstRow(await file.slice(0, 262144).arrayBuffer());
    if (header.length < 1 || (header.length === 1 && !header[0].trim())) { file = null; return fail('That file has no first row of column names.'); }
    fill(header);
    $('#m-cols').disabled = false; go.disabled = false;
  };
  function fail(text, more) {
    msg.className = 'small text-danger'; msg.textContent = text + ' ';
    if (more) { const a = document.createElement('a'); a.href = CFG.more; a.textContent = 'Ask about larger lists'; msg.append(a); }
  }
  function table(title, rows) {
    const h = document.createElement('h2'); h.textContent = title;
    const t = document.createElement('table'); t.className = 'table'; const body = t.createTBody();
    for (const [k, v] of rows) {
      const tr = body.insertRow(), th = document.createElement('th');
      th.scope = 'row'; th.className = 'fw-normal text-body-secondary'; th.textContent = k; tr.append(th);
      const td = tr.insertCell(); td.className = 'text-end'; td.textContent = v.toLocaleString();
    }
    return [h, t];
  }
  $('#mf').addEventListener('submit', async e => {
    e.preventDefault();
    if (!file || busy) return;
    const q = new URLSearchParams();   // column numbers and options only: nothing from the file goes in the address
    if ($('#m-parts').checked) { for (const k of ['street', 'city', 'state', 'zip']) if ($('#c-' + k).value) q.set(k, $('#c-' + k).value); }
    else q.set('address', $('#c-address').value);
    const levels = [...document.querySelectorAll('#mf input[name=level]:checked')].map(i => i.value);
    if (!levels.length) return fail('Pick at least one district to add.');
    q.set('levels', levels.join(','));
    if ($('#m-officials').checked) q.set('officials', '1');
    busy = true; go.disabled = true; out.replaceChildren();
    msg.className = 'note'; msg.textContent = 'Matching… keep this page open.';
    try {
      const r = await fetch('__CSV_PATH__?' + q, {method: 'POST', headers: {'content-type': 'text/csv'}, body: file});
      if (!r.ok) {
        const d = await r.json().catch(() => ({error: 'Server error (' + r.status + ').'}));
        return fail(d.error || ('Error ' + r.status), r.status === 413 || r.status === 429);
      }
      const first = +r.headers.get('x-match-first-column'), total = +r.headers.get('x-match-rows');
      const tally = {matched: 0, no_match: 0, bad_input: 0, error: 0}, filled = {};
      let header = null, n = 0;
      const csv = reader(DELIMS[r.headers.get('x-match-delimiter')] || ',', cells => {
        if (!header) { header = cells; return; }
        n++; tally[cells[first]] = (tally[cells[first]] || 0) + 1;
        for (let i = first; i < header.length; i++) if (/_id(_2)?$/.test(header[i]) && cells[i]) filled[header[i]] = (filled[header[i]] || 0) + 1;
        if (n % 10 === 0) msg.textContent = 'Matching… ' + n.toLocaleString() + ' of ' + total.toLocaleString() + ' rows done. Keep this page open.';
      });
      const chunks = [], dec = new TextDecoder('utf-8'), rd = r.body.getReader();
      for (;;) { const {done, value} = await rd.read(); if (done) break; chunks.push(value); csv.feed(dec.decode(value, {stream: true})); }
      csv.done();
      if (url) URL.revokeObjectURL(url);
      url = URL.createObjectURL(new Blob(chunks, {type: 'text/csv'}));
      msg.textContent = '';
      const dl = document.createElement('button');
      dl.type = 'button'; dl.className = 'btn btn-primary'; dl.textContent = 'Download the matched file';
      // the link is never put in the page, so nothing else on the page can see the click or the file
      dl.onclick = () => { const a = document.createElement('a'); a.href = url; a.download = 'matched.csv'; a.click(); };
      const p = document.createElement('p'); p.className = 'mt-3'; p.append(dl);
      const levelRows = Object.entries(CFG.levels).filter(([k]) => header.includes(k + '_id') || header.includes(k + '_id_2'))
        .map(([k, label]) => [label, filled[k + '_id'] || filled[k + '_id_2'] || 0]);
      out.append(...table('Result', [['Rows', n], ['Matched', tally.matched], ['No match', tally.no_match],
        ['No usable address', tally.bad_input], ['Not answered (try these rows again)', tally.error]]), p,
        ...table('Rows with each district', levelRows));
      const note = document.createElement('p'); note.className = 'note';
      note.textContent = 'Each row has a match_status and a match_note. The file was matched in memory and has not been kept.';
      out.append(note);
    } catch (err) { fail('The connection was lost before the list was finished. Try again.'); }
    finally { busy = false; go.disabled = !file; }
  });
})();
</script>"""


def page_html() -> str:
    lim = limits()
    mb = lim["bytes_per_request"] / 1_000_000
    size = f"{mb:g} MB"
    checks = "".join(
        f'<div class="form-check form-check-inline"><input class=form-check-input type=checkbox name=level id=l-{lvl} '
        f'value={lvl}{" checked" if i < DEFAULT_CSV else ""}><label class=form-check-label for=l-{lvl}>{E(label)}</label></div>'
        for i, (lvl, label) in enumerate(CSV_LEVELS))
    selects = "".join(f'<div class="col-6 col-md-3"><label class=form-label for=c-{k}>{label}</label>'
                      f'<select id=c-{k} class=form-select></select></div>'
                      for k, label in (("street", "Street"), ("city", "City"), ("state", "State"), ("zip", "ZIP code")))
    cfg = {"maxBytes": lim["bytes_per_request"], "maxBytesText": size, "more": MORE_PATH, "guess": GUESS,
           "levels": dict(CSV_LEVELS)}
    script = SCRIPT.replace("__CFG__", json.dumps(cfg).replace("</", "<\\/")).replace("__CSV_PATH__", CSV_PATH)
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Match a list of addresses", None)])
    body = f"""{c_html}<h1>Match a list of addresses to districts and officials</h1>
<p class=lead>Upload a CSV file of US addresses. You get the same file back with each row's congressional district,
state legislative districts, county, city and voting precinct added, and the people who hold those seats if you ask
for them.</p>
<p><b>Limits.</b> {lim['rows_per_request']:,} rows and {size} per file. {lim['rows_per_day']:,} rows a day and
{lim['requests_per_minute']} files a minute from one IP address. A file of {lim['rows_per_request']:,} rows takes a few
minutes. For larger lists, <a href="{MORE_PATH}">ask about the data</a>.</p>
<p><b>What happens to your file.</b> It is read in memory to answer this one request and is not stored, logged or
kept afterwards. Only the address columns are sent to the U.S. Census Geocoder to find each address's coordinates;
every other column comes back as you sent it. <a href="/privacy">Privacy</a>.</p>
<form id=mf class="row g-3 mt-1" novalidate>
<div class=col-12><label class=form-label for=m-file>CSV file</label>
<input id=m-file class=form-control type=file accept=".csv,.txt,text/csv">
<div class=form-text>The first row must hold the column names.</div></div>
<fieldset id=m-cols class=col-12 disabled><legend class="fs-6 fw-semibold">Where is the address?</legend>
<div class=form-check><input class=form-check-input type=radio name=mode id=m-one checked><label class=form-check-label for=m-one>In one column</label></div>
<div class=form-check><input class=form-check-input type=radio name=mode id=m-parts><label class=form-check-label for=m-parts>In separate columns: street, city, state, ZIP code</label></div>
<div class="row g-2 mt-1" id=m-one-cols><div class=col-md-6><label class=form-label for=c-address>Address column</label><select id=c-address class=form-select></select></div></div>
<div class="row g-2 mt-1" id=m-parts-cols hidden>{selects}</div></fieldset>
<fieldset class=col-12><legend class="fs-6 fw-semibold">Districts to add</legend>{checks}
<div class=form-text>City council and county board districts are held for the
<a href="/local-districts">listed cities and counties</a>; elsewhere those cells stay empty.</div></fieldset>
<div class=col-12><div class=form-check><input class=form-check-input type=checkbox id=m-officials>
<label class=form-check-label for=m-officials>Add the people who hold those seats (name and office)</label></div>
<div class=form-text>U.S. senators come with State, and the mayor with City or town.</div></div>
<div class="col-12 d-flex align-items-center flex-wrap gap-3"><button class="btn btn-primary" type=submit id=m-go disabled>Match the list</button><span id=m-msg class=note role=status></span></div>
</form>
<div id=m-out></div>
<h2>What comes back</h2>
<p>Your file, with these columns added after your own:</p>
<div class=table-responsive><table class=table><tr><th>Column</th><th>What it holds</th></tr>
<tr><td><code>match_status</code></td><td><code>matched</code>, <code>no_match</code> (the geocoder found no address, or more than one),
<code>bad_input</code> (no usable address in the row) or <code>error</code> (the geocoder didn't answer; try the row again)</td></tr>
<tr><td><code>match_note</code></td><td>Why a row was not matched, or that a match is close but not exact</td></tr>
<tr><td><code>matched_address</code>, <code>lat</code>, <code>lon</code></td><td>The address as the U.S. Census Geocoder matched it, and its coordinates</td></tr>
<tr><td><code>&lt;level&gt;_name</code>, <code>&lt;level&gt;_id</code></td><td>For each district you ticked, its name (<code>IL-07</code>, <code>Cook County</code>) and its Boundary Atlas id (<code>us:congressional_district:1707</code>)</td></tr>
<tr><td><code>&lt;level&gt;_official</code>, <code>&lt;level&gt;_office</code></td><td>With officials: who holds the seat and the office. Two U.S. senators, or the members of a multi-member district, are separated by semicolons</td></tr></table></div>
<p class=note>Rows keep their order. Cells added here that begin with =, +, - or @ get a leading apostrophe so a spreadsheet shows them as text; your own cells are not changed.
Seats change after elections, and precincts change between them: check a sample before you rely on the file.</p>
<h2>From code</h2>
<p>The same matcher takes JSON at <code>POST {JSON_PATH}</code> and a CSV body at <code>POST {CSV_PATH}</code>.
<a href="{DOCS_PATH}">How to call it</a>. An AI agent with Boundary Atlas added can call <code>match_addresses</code>
with up to {TOOL_MAX_ROWS} rows.</p>
{script}"""
    title = "Match a list of addresses to districts and officials | Boundary Atlas"
    desc = ("Upload a CSV of US addresses and get it back with each row's congressional district, state legislative "
            "districts, county, city, voting precinct and elected officials added. The file is not kept.")
    return pages.layout(title, desc, PAGE_PATH, body, [c_ld])


def register(mcp, annotations=None):
    """The routes and the tool. Returns the tool's function, so server.py can keep it under its name."""
    _quiet_access_log()
    mcp.tool(title="Match a list of addresses", annotations=annotations)(match_addresses)

    @mcp.custom_route(PAGE_PATH, methods=["GET"])
    async def match_page(request: Request) -> Response:
        return HTMLResponse(page_html(), headers={"Cache-Control": "public, max-age=900"})

    @mcp.custom_route(JSON_PATH, methods=["POST", "OPTIONS"])
    async def v1_batch(request: Request) -> Response:
        return await _handle(request, "json")

    @mcp.custom_route(CSV_PATH, methods=["POST", "OPTIONS"])
    async def v1_batch_csv(request: Request) -> Response:
        return await _handle(request, "csv")

    return match_addresses
