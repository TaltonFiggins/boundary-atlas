"""Matching a list: /v1/batch, /v1/batch.csv, the /match page and the match_addresses tool (bulk.py)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import sys
import time
import zlib

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from election_atlas import analytics, api, bulk, demo, guides, pages, server

NEWARK = {"matched_address": "1 BROAD ST, NEWARK, NJ, 07102", "lat": 40.742, "lon": -74.19}   # Ward 1, precinct A, NJ-10
WEST_ORANGE = {"matched_address": "66 MAIN ST, WEST ORANGE, NJ, 07052", "lat": 40.635, "lon": -74.115}   # a township
BROAD = "1 Broad St, Newark NJ"
Q = f'"{BROAD}"'   # as a CSV cell
IP = "203.0.113.9"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """Each test starts with empty buckets, the default settings and no pause before a retry."""
    monkeypatch.setattr(bulk, "LIMITER", None)
    monkeypatch.setattr(api, "LIMITER", None)
    monkeypatch.setattr(bulk, "BUDGET", bulk.RowBudget())
    monkeypatch.setattr(bulk, "GATE", bulk.Gate())
    monkeypatch.setattr(bulk, "RETRY_PAUSE", 0)
    for name in bulk.SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BATCH_PER_MINUTE", "1000")   # tests send many requests; the limit has tests of its own

    def no_network(file: bytes) -> bytes:
        raise AssertionError("a test reached the Census batch geocoder")
    monkeypatch.setattr(bulk, "_census_post", no_network)


@pytest.fixture
def geocoder(monkeypatch):
    """The single-address Census Geocoder, mocked: records what it was asked."""
    asked = []

    def fake(address: str) -> dict:
        asked.append(address)
        if "Nowhere" in address:
            raise demo.DemoError("no match", 404)
        if "Down" in address:
            raise demo.DemoError("down", 502)
        if "West Orange" in address:
            return dict(WEST_ORANGE)
        if "Formula" in address:
            return {**NEWARK, "matched_address": "=HYPERLINK(\"http://evil.example\")"}
        return dict(NEWARK)
    monkeypatch.setattr(demo, "geocode", fake)
    return asked


@pytest.fixture
def census_file(monkeypatch):
    """The Census batch geocoder, mocked: records each file it was sent and answers as the real one does."""
    posts, state = [], {"busy": 0}

    def fake(file: bytes) -> bytes:
        assert state["busy"] == 0, "two requests to the geocoder at once"
        state["busy"] += 1
        posts.append(file)
        out = io.StringIO()
        w = csv.writer(out, quoting=csv.QUOTE_ALL)
        for i, street, city, st, zip_ in csv.reader(io.StringIO(file.decode())):
            asked = ", ".join((street, city, st, zip_))
            if "Nowhere" in street:
                w.writerow([i, asked, "No_Match"])
            elif "Tie" in street:
                w.writerow([i, asked, "Tie"])
            elif "Lost" in street:
                continue   # the geocoder left the row out of its answer
            else:
                w.writerow([i, asked, "Match", "Non_Exact" if "Close" in street else "Exact",
                            NEWARK["matched_address"], f"{NEWARK['lon']},{NEWARK['lat']}", "63467496", "L"])
        state["busy"] -= 1
        return out.getvalue().encode()
    monkeypatch.setattr(bulk, "_census_post", fake)
    return posts


@pytest.fixture
def client():
    app = server.OpenAccess(server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0"))
    with TestClient(app, client=(IP, 5000)) as c:
        yield c


def from_elsewhere(client) -> TestClient:
    """The same server, called from another IP address."""
    return TestClient(client.app, client=("198.51.100.4", 5000))


def post_csv(c, text, query="", **kw):
    body = text if isinstance(text, bytes) else text.encode()
    return c.post("/v1/batch.csv" + (f"?{query}" if query else ""), content=body, headers={"content-type": "text/csv"}, **kw)


def table(r) -> list[list[str]]:
    return list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"), newline="")))


def points(n: int) -> list[dict]:
    return [{"lat": 40.742, "lon": -74.19}] * n


# ---------- the row code holds no lookup logic of its own ----------

@pytest.mark.parametrize("lat,lon", [(40.742, -74.19), (40.728, -74.17), (40.728, -74.168), (40.635, -74.115), (10, 10)])
@pytest.mark.parametrize("levels", [None, ["congressional_district"], ["precinct", "place"],
                                    ["zcta", "council_district", "county_district", "state"]])
def test_locate_gives_what_the_single_lookup_gives(lat, lon, levels):
    """bulk.locate answers districts and officials from one pass; the answer must be /v1/point's."""
    for want in (False, True):
        status, body = api.point_answer({"lat": lat, "lon": lon, "levels": levels, "officials": want})
        assert status == 200
        assert api.shape(bulk.locate(lat, lon, levels, want), want) == body


# ---------- POST /v1/batch ----------

def test_batch_answers_each_row_with_its_own_status(client, geocoder):
    rows = [{"id": "m-1", "address": "1 Broad St,  Newark NJ"},
            {"id": 2, "street": "1 Broad St", "city": "Newark", "state": "NJ", "zip": "07102"},
            {"id": "p", "lat": 40.635, "lon": -74.115},
            {"id": "gone", "address": "1 Nowhere Rd, Atlantis"},
            {"address": ""}, "x", 5, {"lat": "north", "lon": 1}, {"id": {"a": 1}, "address": BROAD},
            {"lat": 10, "lon": 10}, {"street": "1 Broad St"}, BROAD, {"id": "both", "address": BROAD, "lat": 40.742, "lon": -74.19}]
    r = client.post("/v1/batch", json={"rows": rows, "officials": True})
    assert r.status_code == 200, r.text
    d = r.json()
    got = d["results"]
    assert [x["index"] for x in got] == list(range(len(rows)))   # in the order sent
    assert [x["status"] for x in got] == ["matched", "matched", "matched", "no_match", "bad_input", "bad_input", "bad_input",
                                          "bad_input", "bad_input", "no_match", "bad_input", "matched", "matched"]
    assert [x.get("id") for x in got] == ["m-1", 2, "p", "gone", None, None, None, None, None, None, None, None, "both"]
    # only addresses went to the geocoder, one line each; a row with a point was located as it is
    assert geocoder == [BROAD, "1 Broad St, Newark, NJ 07102", "1 Nowhere Rd, Atlantis", BROAD]
    assert d["summary"] == {"rows": 13, "matched": 5, "no_match": 2, "bad_input": 6, "error": 0}
    assert all(x["error"] for x in got if x["status"] != "matched")
    assert "Census Geocoder found no match" in got[3]["error"] and "Not inside" in got[9]["error"]
    # a matched row is what /v1/address answers, with the sources and notes sent once for the whole batch
    one = client.post("/v1/address", json={"address": BROAD, "officials": True}).json()
    assert {k: v for k, v in got[0].items() if k not in ("index", "id", "status")} == \
        {k: v for k, v in one.items() if k not in ("sources", "notes")}
    assert "sources" not in got[0] and "notes" not in got[0]
    assert d["sources"] == one["sources"] and set(one["notes"]) <= set(d["notes"])
    assert "matched_address" not in got[2] and got[2]["not_on_file"] == ["council_district"]
    assert [o["name"] for o in got[2]["officials"] if o["office"] == "Mayor"] == ["Test Township Mayor"]
    assert r.headers["cache-control"] == "no-store" and r.headers["access-control-allow-origin"] == "*"
    assert r.headers["x-match-rows"] == "13"


def test_batch_takes_a_bare_list_with_options_in_the_query(client, geocoder):
    r = client.post("/v1/batch?levels=congressional_district,place", json=[BROAD, {"lat": 40.742, "lon": -74.19}])
    assert r.status_code == 200, r.text
    for row in r.json()["results"]:
        assert [x["level"] for x in row["districts"]] == ["congressional_district", "place"]
        assert "officials" not in row
    r = client.post("/v1/batch", json={"rows": [BROAD], "levels": ["place"], "officials": "1"}, headers={"accept-encoding": "identity"})
    assert "content-encoding" not in r.headers and r.json()["results"][0]["officials"]


def test_batch_bad_requests(client, geocoder):
    for call in (lambda: client.post("/v1/batch", content=b"not json"), lambda: client.post("/v1/batch", json={}),
                 lambda: client.post("/v1/batch", json={"rows": []}), lambda: client.post("/v1/batch", json={"rows": "x"}),
                 lambda: client.post("/v1/batch", json=[]), lambda: client.post("/v1/batch", json="1 Broad St"),
                 lambda: client.post("/v1/batch", content=b"[" * 100_000)):
        r = call()
        assert r.status_code == 400 and r.json()["error"], r.text
        assert r.json()["docs"].endswith("/guides/match-address-list-to-districts-and-officials")
    r = client.post("/v1/batch", json={"rows": [BROAD], "levels": ["galaxy"]})
    assert r.status_code == 400 and "Unknown levels" in r.json()["error"]
    assert client.get("/v1/batch").status_code == 405
    assert geocoder == []


def test_batch_size_caps(client, geocoder, monkeypatch):
    monkeypatch.setenv("BATCH_MAX_ROWS", "3")
    r = client.post("/v1/batch", json=[BROAD] * 4)
    assert r.status_code == 413 and "more than 3 rows" in r.json()["error"]
    assert r.json()["more"].endswith("/local-officials-data") and r.json()["limits"]["rows_per_request"] == 3
    assert client.post("/v1/batch", json=[BROAD] * 3).status_code == 200
    monkeypatch.setenv("BATCH_MAX_BYTES", "300")
    r = client.post("/v1/batch", json=[{"address": BROAD, "id": "x" * 400}])
    assert r.status_code == 413 and "300 bytes" in r.json()["error"] and "/local-officials-data" in r.json()["error"]
    assert len(geocoder) == 3   # nothing refused reached the geocoder
    assert bulk.GATE.running == 0 and not bulk._limiter().inflight   # a refused request holds nothing


def test_oversize_body_is_refused_before_it_is_read(monkeypatch):
    monkeypatch.setenv("BATCH_MAX_BYTES", "1000")

    async def never():
        raise AssertionError("the body was read")
    req = Request({"type": "http", "method": "POST", "path": "/v1/batch.csv", "query_string": b"",
                   "headers": [(b"content-length", b"5000")]}, never)
    with pytest.raises(bulk.Refused) as e:
        asyncio.run(bulk._body(req))
    assert e.value.status == 413
    # no Content-Length to trust: reading stops as soon as the cap is passed
    sent = []

    async def drip():
        sent.append(1)
        return {"type": "http.request", "body": b"x" * 600, "more_body": True}
    req = Request({"type": "http", "method": "POST", "path": "/v1/batch.csv", "query_string": b"", "headers": []}, drip)
    with pytest.raises(bulk.Refused):
        asyncio.run(bulk._body(req))
    assert len(sent) == 2


def test_rate_limit_answers_429_and_points_to_the_data_page(client, geocoder, monkeypatch):
    monkeypatch.setenv("BATCH_PER_MINUTE", "2")
    for _ in range(2):
        assert client.post("/v1/batch", json=points(1)).status_code == 200
    r = client.post("/v1/batch", json=[BROAD])
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    d = r.json()
    assert "Rate limit reached (2 batches per minute)" in d["error"] and "/local-officials-data" in d["error"]
    assert d["more"].endswith("/local-officials-data") and d["retry_after_s"] >= 1
    assert d["limits"] == {"rows_per_request": 1000, "bytes_per_request": 2_000_000, "rows_per_day": 5000,
                           "requests_per_minute": 2, "requests_per_day": 200, "at_once": 1}
    assert r.headers["content-type"] == "application/json" and r.headers["access-control-allow-origin"] == "*"
    assert geocoder == []   # a limited call does no work
    assert post_csv(client, "Address\n" + Q + "\n").status_code == 429   # the CSV endpoint shares the bucket
    assert from_elsewhere(client).post("/v1/batch", json=points(1)).status_code == 200   # limits are per IP


def test_batch_bucket_is_apart_from_the_single_lookups(client, geocoder, monkeypatch):
    monkeypatch.setenv("LOOKUP_PER_MINUTE", "1")
    monkeypatch.setenv("BATCH_PER_MINUTE", "1")
    q = {"lat": "40.742", "lon": "-74.19"}
    assert client.get("/v1/point", params=q).status_code == 200
    assert client.get("/v1/point", params=q).status_code == 429
    assert client.post("/v1/batch", json=points(2)).status_code == 200   # the single-lookup limit doesn't touch batches
    assert client.post("/v1/batch", json=points(2)).status_code == 429
    monkeypatch.setenv("LOOKUP_PER_MINUTE", "5")
    assert client.get("/v1/point", params=q).status_code == 200          # nor the other way round


def test_daily_row_allowance(client, geocoder, monkeypatch):
    monkeypatch.setenv("BATCH_ROWS_PER_DAY", "5")
    assert client.post("/v1/batch", json=points(3)).status_code == 200
    r = client.post("/v1/batch", json=points(3))
    assert r.status_code == 429
    d = r.json()
    assert "5 rows per IP address in 24 hours" in d["error"] and "/local-officials-data" in d["error"]
    assert d["rows_left"] == 2 and d["more"].endswith("/local-officials-data") and int(r.headers["retry-after"]) >= 1
    assert client.post("/v1/batch", json=points(2) + ["x", 5]).status_code == 200   # rows with nothing to match cost nothing
    assert client.post("/v1/batch", json=points(1)).status_code == 429
    assert from_elsewhere(client).post("/v1/batch", json=points(5)).status_code == 200
    budget = bulk.RowBudget()   # the allowance comes back as the day passes
    assert budget.take("a", 5, now=1000.0)[0] and not budget.take("a", 1, now=2000.0)[0]
    assert budget.take("a", 1, now=1000.0 + 86400)[0]


def test_rows_the_geocoder_could_not_answer_are_given_back(client, geocoder, monkeypatch):
    monkeypatch.setenv("BATCH_ROWS_PER_DAY", "3")
    r = client.post("/v1/batch", json=["1 Down St, Newark NJ"] * 3)
    assert [x["status"] for x in r.json()["results"]] == ["error"] * 3 and r.json()["summary"]["error"] == 3
    assert "didn't answer" in r.json()["results"][0]["error"]
    assert client.post("/v1/batch", json=points(3)).status_code == 200


def test_a_down_geocoder_is_not_hammered(client, geocoder):
    r = client.post("/v1/batch", json=["1 Down St, Newark NJ"] * 6 + [BROAD])
    assert [x["status"] for x in r.json()["results"]] == ["error"] * 7
    assert len(geocoder) == 6   # three rows, each tried twice; then the rest of the list is not sent
    geocoder.clear()
    r = client.post("/v1/batch", json=["1 Down St, Newark NJ", BROAD, "1 Down St, Newark NJ", "1 Down St, Newark NJ", BROAD])
    assert [x["status"] for x in r.json()["results"]] == ["error", "matched", "error", "error", "matched"]


def test_only_so_many_batches_run_at_once(client, geocoder, monkeypatch):
    monkeypatch.setenv("BATCH_AT_ONCE", "1")
    assert bulk.GATE.enter()
    r = client.post("/v1/batch", json=points(1))
    assert r.status_code == 503 and r.headers["retry-after"] == "30" and "Try again" in r.json()["error"]
    monkeypatch.setenv("BATCH_MAX_BYTES", "100")   # the upload is read before a place is asked for, so a slow one holds none
    assert client.post("/v1/batch", json=points(20)).status_code == 413
    monkeypatch.delenv("BATCH_MAX_BYTES")
    bulk.GATE.leave()
    assert client.post("/v1/batch", json=points(1)).status_code == 200
    assert bulk.GATE.running == 0 and not bulk._limiter().inflight   # released when the answer has been sent


def test_cors_preflight_is_not_counted(client, monkeypatch):
    monkeypatch.setenv("BATCH_PER_MINUTE", "1")
    for path in ("/v1/batch", "/v1/batch.csv", "/v1/batch"):
        r = client.options(path, headers={"origin": "https://app.example", "access-control-request-method": "POST",
                                          "access-control-request-headers": "content-type"})
        assert r.status_code == 204 and r.headers["access-control-allow-origin"] == "*"
        assert "POST" in r.headers["access-control-allow-methods"]
    assert client.post("/v1/batch", json=points(1)).status_code == 200


# ---------- which geocoder ----------

def test_short_lists_use_the_single_geocoder_and_long_ones_the_batch_file(client, geocoder, census_file, monkeypatch):
    monkeypatch.setenv("BATCH_GEOCODER_MIN", "4")
    monkeypatch.setenv("BATCH_GEOCODER_CHUNK", "3")
    r = client.post("/v1/batch", json=[BROAD] * 3)
    assert r.json()["summary"]["matched"] == 3 and len(geocoder) == 3 and census_file == []
    geocoder.clear()
    rows = [{"id": "SECRET-MEMBER-1", "address": "1 Broad St, Newark NJ 07102"},
            {"id": "SECRET-MEMBER-2", "street": "9 Close Match Rd", "city": "Newark", "state": "NJ", "zip": "07102"},
            {"id": "SECRET-MEMBER-3", "lat": 40.742, "lon": -74.19},
            {"id": "SECRET-MEMBER-4", "address": "1 Nowhere Rd, Atlantis"},
            "x",
            {"id": "SECRET-MEMBER-5", "address": "5 Tie St, Newark NJ"},
            {"id": "SECRET-MEMBER-6", "address": "6 Lost Ln, Newark NJ"},
            {"id": "SECRET-MEMBER-7", "address": "7 Broad St, Newark NJ", "name": "Homer Simpson"}]
    r = client.post("/v1/batch", json={"rows": rows, "officials": True})
    assert r.status_code == 200, r.text
    got = r.json()["results"]
    assert [x["status"] for x in got] == ["matched", "matched", "matched", "no_match", "bad_input", "no_match", "error", "matched"]
    assert [x.get("match_type") for x in got] == ["exact", "non_exact", None, None, None, None, None, "exact"]
    assert "more than one" in got[5]["error"] and "didn't answer" in got[6]["error"]
    assert got[0]["matched_address"] == NEWARK["matched_address"] and got[0]["geocoder"].startswith("U.S. Census Geocoder")
    assert geocoder == []   # six addresses: the batch file, in two requests of at most three, one after the other
    sent = [list(csv.reader(io.StringIO(p.decode()))) for p in census_file]
    assert sent == [[["0", "1 Broad St, Newark NJ 07102", "", "", ""], ["1", "9 Close Match Rd", "Newark", "NJ", "07102"],
                     ["3", "1 Nowhere Rd, Atlantis", "", "", ""]],
                    [["5", "5 Tie St, Newark NJ", "", "", ""], ["6", "6 Lost Ln, Newark NJ", "", "", ""],
                     ["7", "7 Broad St, Newark NJ", "", "", ""]]]
    assert b"SECRET" not in b"".join(census_file) and b"Homer" not in b"".join(census_file)   # ids and other fields stay here


def test_a_failed_batch_file_falls_back_to_single_calls(client, geocoder, monkeypatch, capsys):
    monkeypatch.setenv("BATCH_GEOCODER_MIN", "2")
    posts = []

    def broken(file: bytes) -> bytes:
        posts.append(file)
        raise OSError("502 for 1 Broad St")
    monkeypatch.setattr(bulk, "_census_post", broken)
    r = client.post("/v1/batch", json=[BROAD, "1 Nowhere Rd, Atlantis", BROAD])
    assert [x["status"] for x in r.json()["results"]] == ["matched", "no_match", "matched"]
    assert len(posts) == 1 and len(geocoder) == 3   # the file is not sent again
    out = capsys.readouterr().out
    assert "OSError" in out and "Broad" not in out


def test_census_reply_is_read_defensively(monkeypatch):
    monkeypatch.setattr(bulk, "_census_post", lambda f: b'<html>Service unavailable</html>\n"x","y"\n"2","a","Match","Exact","A","oops"\n'
                                                        b'"3","a","Match","Exact","3 A ST","-74.19,40.742","1","L"\n"4","a","No_Match"\n')
    assert bulk.geocode_file([(2, "a", "", "", ""), (3, "a", "", "", ""), (4, "a", "", "", "")]) == {
        3: {"matched_address": "3 A ST", "lat": 40.742, "lon": -74.19, "match_type": "exact"}, 4: {}}


def test_the_request_to_the_batch_geocoder_carries_only_the_file(monkeypatch):
    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b""

    def fake_urlopen(req, timeout):
        seen.update(url=req.full_url, body=req.data, headers=dict(req.header_items()), timeout=timeout)
        return Reply()
    monkeypatch.undo()   # the real _census_post, with the network replaced underneath it
    monkeypatch.setattr(bulk.urllib.request, "urlopen", fake_urlopen)
    assert bulk._census_post(b"0,1 Broad St,Newark,NJ,07102\r\n") == b""
    assert seen["url"] == "https://geocoding.geo.census.gov/geocoder/locations/addressbatch" and "?" not in seen["url"]
    assert b'name="addressFile"; filename="addresses.csv"' in seen["body"] and b"0,1 Broad St,Newark,NJ,07102" in seen["body"]
    assert b'name="benchmark"\r\n\r\nPublic_AR_Current' in seen["body"]
    assert seen["headers"]["Content-type"].startswith("multipart/form-data; boundary=")
    assert seen["headers"]["User-agent"] == "boundary-atlas-batch/0.2" and 60 <= seen["timeout"] < 100


# ---------- CSV in, CSV out ----------

MEMBERS = ('Member ID,Name,Address,Notes,Dues\r\n'
           'A-1,"Doe, Jane","1 Broad St, Newark NJ","=HYPERLINK(""http://evil.example"",""x"")",-12.50\r\n'
           'A-2,José Ünïcode,1 Nowhere Rd Atlantis,"line one\nline two",+1 555 0100\r\n'
           'A-3,Short row\r\n'
           '\r\n'
           'A-4,Long row,"1 Broad St, Newark NJ",n,5,extra-1,@extra-2\r\n'
           'A-5,No address,  ,@mention,0\r\n')


def test_csv_round_trip_keeps_every_column_and_adds_the_districts(client, geocoder):
    r = post_csv(client, MEMBERS, "address=Address&officials=1&levels=congressional_district,place,council_district")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv") and "matched.csv" in r.headers["content-disposition"]
    assert (r.headers["x-match-rows"], r.headers["x-match-first-column"], r.headers["x-match-delimiter"]) == ("5", "7", "comma")
    sent = [rec for rec in csv.reader(io.StringIO(MEMBERS, newline="")) if rec]
    got = table(r)
    assert len(got) == len(sent)   # the blank line is dropped; every other row comes back, in order
    for before, after in zip(sent, got):
        assert after[:len(before)] == before                      # the caller's cells, exactly as sent
        assert after[len(before):7] == [""] * (7 - len(before))   # short rows are padded so the new columns line up
    assert got[0][7:] == ["match_status", "match_note", "matched_address", "lat", "lon",
                          "congressional_district_name", "congressional_district_id", "congressional_district_official",
                          "congressional_district_office", "place_name", "place_id", "place_official", "place_office",
                          "council_district_name", "council_district_id", "council_district_official", "council_district_office"]
    assert all(len(row) == len(got[0]) for row in got)
    assert got[1][7:] == ["matched", "", "1 BROAD ST, NEWARK, NJ, 07102", "40.742000", "-74.190000",
                          "NJ-10", "us:congressional_district:3410", "Test Rep Ten", "U.S. Representative",
                          "Newark", "us:place:3451000", "Mayor Newark", "Mayor",
                          "Ward 1", "us:council_district:3451000-1", "Council One", "Council Member"]
    assert got[2][7:9] == ["no_match", bulk.NO_MATCH] and set(got[2][9:]) == {""}
    assert got[3][7:9] == ["bad_input", bulk.NO_ADDRESS]
    assert got[4][7] == "matched" and got[5][7:9] == ["bad_input", bulk.NO_ADDRESS]
    # the address column is the only one read: nothing else reached the geocoder
    assert geocoder == [BROAD, "1 Nowhere Rd Atlantis", BROAD]
    text = r.content.decode()
    assert "line one\nline two" in text and text.count("\r\n") == len(got)   # line endings as they came
    assert not r.content.startswith(b"\xef\xbb\xbf")                         # no byte-order mark was sent, so none comes back
    assert '"=HYPERLINK(""http://evil.example"",""x"")"' in text and ",-12.50\r" not in text.replace(",-12.50,", "")


def test_csv_columns_by_name_by_number_and_by_guess(client, geocoder):
    parts = "Who,Street Address,City,State,Zip Code\nx,1 Broad St,Newark,NJ,07102\ny,66 Main St,West Orange,NJ,\nz,,Newark,NJ,07102\nq,5 Elm St,,,\n"
    want = ["1 Broad St, Newark, NJ 07102", "66 Main St, West Orange, NJ"]
    for query in ("", "street=Street+Address&city=city&state=STATE&zip=zip+code", "street=2&city=3&state=4&zip=5"):
        geocoder.clear()
        r = post_csv(client, parts, query)
        assert r.status_code == 200, r.text
        assert geocoder == want
        assert [row[5] for row in table(r)[1:]] == ["matched", "matched", "bad_input", "bad_input"]
    got = table(post_csv(client, parts, "officials=1&levels=place,county_subdivision"))
    head = got[0]
    # where towns are the local government, the town stands as the city, as on the lookup page
    assert got[2][head.index("place_name")] == "West Orange township"
    assert got[2][head.index("place_id")] == "us:county_subdivision:3401379800"
    assert got[2][head.index("place_official")] == "Test Township Mayor" and got[2][head.index("place_office")] == "Mayor"
    assert got[1][head.index("county_subdivision_name")] == "" and got[1][head.index("place_name")] == "Newark"
    geocoder.clear()
    assert post_csv(client, "Full Address,Other\n" + Q + ",x\n").status_code == 200 and geocoder == [BROAD]   # one column, guessed
    for text, query in (("Home,Other\n" + Q + ",x\n", ""), (parts, "address=Residence"), (parts, "address=9"),
                        (parts, "city=City&state=State")):
        r = post_csv(client, text, query)
        assert r.status_code == 400 and "column" in r.json()["error"], r.text
        assert "Street Address" not in r.text and "Residence" not in r.text   # nothing from the file or the query is echoed
    r = post_csv(client, parts, "levels=federal_electoral_district")
    assert r.status_code == 400 and "A CSV can carry these levels" in r.json()["error"]


def test_csv_default_levels_and_names_already_taken(client, geocoder):
    got = table(post_csv(client, "address,lat,match_status\n" + Q + ",keep,me\n"))
    assert got[0][:3] == ["address", "lat", "match_status"] and got[1][:3] == [BROAD, "keep", "me"]
    assert got[0][3:8] == ["match_status_2", "match_note", "matched_address", "lat_2", "lon"]
    names = [h[:-5] for h in got[0][8:] if h.endswith("_name")]
    assert names == ["congressional_district", "state_senate_district", "state_house_district", "county", "place",
                     "precinct", "council_district", "county_district", "state"]
    assert not any(h.endswith("_official") for h in got[0])   # officials only when asked for
    row = dict(zip(got[0], got[1]))
    assert (row["county_name"], row["precinct_id"], row["state_name"]) == ("Essex County", "us:precinct:34013A", "New Jersey")
    assert (row["state_house_district_name"], row["county_district_name"]) == ("Assembly District 29", "District 3")
    got = table(post_csv(client, "address\n" + Q + "\n", "officials=true&levels=state,county"))
    row = dict(zip(got[0], got[1]))
    assert row["state_official"] == "Senator One; Senator Two" and row["state_office"] == "U.S. Senator"
    assert "county_official" not in row


def test_cells_added_to_a_csv_cannot_run_as_formulas(client, geocoder):
    got = table(post_csv(client, "address,note\n9 Formula Way Newark NJ,=1+1\n"))
    row = dict(zip(got[0], got[1]))
    assert row["matched_address"] == "'=HYPERLINK(\"http://evil.example\")"   # a cell we add: neutralised
    assert row["note"] == "=1+1"                                              # the caller's own cell: as sent
    assert row["lon"] == "-74.190000"                                         # a plain number stays a number
    for raw, safe in (("=1+1", "'=1+1"), ("+1 555", "'+1 555"), ("-1+1", "'-1+1"), ("@SUM(A1)", "'@SUM(A1)"),
                      ("\t=1", "'\t=1"), ("\r=1", "'\r=1"), ("-74.19", "-74.19"), ("-12", "-12"), ("Ward 1", "Ward 1"),
                      ("", ""), (None, ""), ("1=1", "1=1")):
        assert bulk.safe(raw) == safe
    bad = {"row": {"index": 0}, "status": "no_match", "note": "=cmd|' /C calc'!A0", "res": None}
    assert bulk.csv_cells(bad, ["place"], False, 7)[1] == "'=cmd|' /C calc'!A0"
    m = bulk._finish({"index": 0, "lat": 40.742, "lon": -74.19}, None, ["place"], True)
    m["res"]["results"][0]["name"] = "=Newark"
    m["res"]["officials"][0]["name"] = "+Mayor"
    assert bulk.csv_cells(m, ["place"], True, 9)[5:8] == ["'=Newark", "us:place:3451000", "'+Mayor"]


def test_csv_in_other_shapes_and_encodings(client, geocoder, capsys):
    # semicolons, a byte-order mark and bare line feeds all come back as they were
    r = post_csv(client, "﻿Nom;Adresse\nJosé;" + BROAD + "\n", "address=Adresse&levels=place")
    assert r.status_code == 200 and r.headers["x-match-delimiter"] == "semicolon"
    assert r.content.startswith(b"\xef\xbb\xbf") and b"\r" not in r.content
    assert r.content.decode("utf-8-sig").splitlines()[1].startswith("José;" + BROAD + ";matched;;")
    # Windows-1252 (Excel's plain CSV): read, and sent back as UTF-8 with a byte-order mark so Excel shows the accents
    r = post_csv(client, ("Name,Address\nJosé Peña,%s\n" % Q).encode("cp1252"), "levels=place")
    assert r.status_code == 200 and r.content.startswith(b"\xef\xbb\xbf") and table(r)[1][:2] == ["José Peña", BROAD]
    # bytes that are not valid in either: still read, nothing lost
    r = post_csv(client, b"Name,Address\nJos\x81\x8d,%s\n" % Q.encode(), "levels=place")
    assert r.status_code == 200 and table(r)[1][0] == "Jos\x81\x8d" and table(r)[1][2] == "matched"
    r = post_csv(client, ("Name\tAddress\r\nJosé\t%s\r\n" % BROAD).encode("utf-16"), "levels=place")   # Excel's "Unicode text"
    assert r.status_code == 200 and r.headers["x-match-delimiter"] == "tab" and r.content.startswith(b"\xef\xbb\xbf")
    assert [line.split("\t")[:3] for line in r.content.decode("utf-8-sig").splitlines()] == [
        ["Name", "Address", "match_status"], ["José", BROAD, "matched"]]
    assert geocoder == [BROAD] * 4
    geocoder.clear()
    for body, word in ((b"PK\x03\x04" + b"\x00" * 50, "Excel"), (b"Name,Address\n\x00\x01\x02," + BROAD.encode() + b"\n", "plain text"),
                       (b"", "column names"), (b"Address\n", "column names"), (b"\n\n\n", "column names"),
                       (b"Address\n" + b'"' + b"x" * 140_000 + b"\n", "could not be read as CSV"),
                       (b"Address" + b",x" * 600 + b"\n1 Broad St\n", "more than 500 columns")):
        r = post_csv(client, body, "address=1")
        assert r.status_code == 400 and word in r.json()["error"], (word, r.text[:200])
    for body in (b'Name,Address\nx,"1 Broad St\ny,z\n', bytes(range(1, 256)) * 20, b"\xff\xfeA\x00", b"Address\r1 Broad St, Newark NJ\r",
                 b",,,\n,,,\n", b'"Address"\n"""', "Address\n  \n".encode()):
        r = post_csv(client, body)
        assert r.status_code in (200, 400), r.text[:200]   # never a server error
    printed = capsys.readouterr()
    assert "Traceback" not in printed.out + printed.err


def test_csv_upload_caps(client, geocoder, monkeypatch):
    monkeypatch.setenv("BATCH_MAX_ROWS", "3")
    r = post_csv(client, "Address\n" + (Q + "\n") * 4)
    assert r.status_code == 413 and "more than 3 rows" in r.json()["error"] and r.json()["more"].endswith("/local-officials-data")
    assert post_csv(client, "Address\n" + (Q + "\n\n") * 3).status_code == 200   # blank lines are not rows
    monkeypatch.setenv("BATCH_MAX_BYTES", "1000")
    r = post_csv(client, "Address,Notes\n" + Q + "," + "x" * 2000 + "\n")
    assert r.status_code == 413 and "1,000 bytes" in r.json()["error"]
    assert len(geocoder) == 3   # the oversize and overlong uploads did no work


# ---------- the response is streamed and always lets go ----------

def _request(accept: bytes = b"gzip") -> Request:
    return Request({"type": "http", "method": "POST", "path": "/v1/batch", "query_string": b"",
                    "headers": [(b"accept-encoding", accept)]})


def test_each_piece_is_flushed_as_it_is_made():
    done = []
    res = bulk._streamed(_request(), iter([b"one\n", b"two\n", b"three\n"]), "text/csv", {}, lambda: done.append(1))
    assert res.headers["content-encoding"] == "gzip"   # compressed here, so the server's gzip layer passes it through

    async def read():
        unpack, seen = zlib.decompressobj(16 + zlib.MAX_WBITS), []
        async for chunk in res.body_iterator:
            seen.append(unpack.decompress(chunk))
        return seen
    assert asyncio.run(read())[:3] == [b"one\n", b"two\n", b"three\n"]   # readable piece by piece, not only at the end
    plain = bulk._streamed(_request(b"identity"), iter([b"one\n"]), "text/csv", {}, lambda: None)
    assert "content-encoding" not in plain.headers


def test_the_limiter_is_released_even_when_the_caller_has_gone():
    done = []
    res = bulk._streamed(_request(), iter([b"one\n"]), "text/csv", {}, lambda: done.append(1))

    async def gone(message):
        raise OSError("client disconnected")

    async def receive():
        return {"type": "http.disconnect"}

    async def run():
        await res({"type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST", "path": "/v1/batch", "headers": []}, receive, gone)
    with pytest.raises(Exception):
        asyncio.run(run())
    assert done == [1]


def test_a_batch_that_stalls_is_cut_off_and_lets_go(monkeypatch):
    real = bulk.setting
    monkeypatch.setattr(bulk, "setting", lambda name: 0.05 if name == "BATCH_MAX_SECONDS" else real(name))
    done, sent = [], []

    def slow():
        yield b"one\n"
        time.sleep(0.3)   # the time runs out while this piece is being made; nothing after it is made or sent
        yield b"two\n"
        yield b"three\n"

    async def send(message):
        sent.append(message.get("body", b""))

    async def receive():
        await asyncio.sleep(3600)

    async def run():
        res = bulk._streamed(_request(b"identity"), slow(), "text/csv", {}, lambda: done.append(1))
        await res({"type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST", "path": "/v1/batch", "headers": []}, receive, send)
    asyncio.run(run())
    assert done == [1] and b"one\n" in sent and b"three\n" not in sent


# ---------- the MCP tool ----------

def test_tool_is_registered_like_lookup_address():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    tool, single = tools["match_addresses"], tools["lookup_address"]
    assert tool.title == "Match a list of addresses"
    same = {"title"}   # each tool carries its own title in its annotations; everything else matches
    assert tool.annotations.model_dump(exclude=same) == single.annotations.model_dump(exclude=same)
    assert tool.annotations.read_only_hint and tool.annotations.open_world_hint
    assert tool.annotations.title == tool.title
    assert server.match_addresses is bulk.match_addresses
    doc = " ".join(bulk.match_addresses.__doc__.split())
    assert doc.startswith("Batch address lookup, US addresses or points:") and "up to 50" in doc
    for words in ("districts", "elected officials", "lookup_address", "census.gov", "no_match", "/v1/batch", "levels"):
        assert words in doc, words
    assert tool.description.startswith("Batch address lookup")


def test_tool_matches_up_to_fifty_rows(geocoder, census_file, monkeypatch):
    monkeypatch.setenv("BATCH_GEOCODER_MIN", "1")   # the tool always geocodes one address at a time
    out = server.match_addresses([BROAD, {"id": "p", "lat": 40.635, "lon": -74.115}, {"address": "1 Nowhere Rd, Atlantis"}, 7],
                                 levels=["congressional_district"], include_officials=True)
    assert [r["status"] for r in out["results"]] == ["matched", "matched", "no_match", "bad_input"]
    assert out["summary"] == {"rows": 4, "matched": 2, "no_match": 1, "bad_input": 1, "error": 0}
    assert out["results"][1]["id"] == "p" and out["results"][0]["districts"][0]["id"] == "us:congressional_district:3410"
    assert out["results"][0]["officials"] and out["sources"] and out["notes"]
    assert geocoder == [BROAD, "1 Nowhere Rd, Atlantis"] and census_file == []
    status, body = api.point_answer({"lat": 40.635, "lon": -74.115, "levels": ["congressional_district"], "officials": True})
    assert {k: v for k, v in out["results"][1].items() if k not in ("index", "id", "status")} == \
        {k: v for k, v in body.items() if k not in ("sources", "notes")}
    assert "Up to 50 rows" in server.match_addresses([BROAD] * 51)["error"] and len(geocoder) == 2
    assert len(server.match_addresses(points(50))["results"]) == 50
    assert "error" in server.match_addresses([]) and "Unknown levels" in server.match_addresses([BROAD], levels=["galaxy"])["error"]


def test_tool_draws_on_the_same_daily_allowance_as_the_api(client, geocoder, monkeypatch):
    monkeypatch.setenv("BATCH_ROWS_PER_DAY", "4")
    assert client.post("/v1/batch", json=points(3)).status_code == 200
    token = server._KEY.set(server._anon_id(IP))   # as OpenAccess sets it for an MCP request from the same address
    try:
        out = server.match_addresses(points(2))
        assert "Daily limit reached" in out["error"] and out["rows_left"] == 1 and out["more"].endswith("/local-officials-data")
        assert server.match_addresses(points(1))["summary"]["matched"] == 1
    finally:
        server._KEY.reset(token)
    assert server.match_addresses(points(5))["summary"]["matched"] == 5   # over stdio there is no allowance to keep


# ---------- privacy ----------

SECRETS = (b"Evergreen", b"742", b"Simpson", b"Homer", b"SECRET-MEMBER", b"Springfield", b"donor since", b"Home Address",
           b"Home+Address", b"Home%20Address", b"203.0.113.77", b"40.742123", b"74.190456", b"app.example")


@pytest.fixture
def tracked(monkeypatch, tmp_path):
    monkeypatch.setenv("ANALYTICS_DB", str(tmp_path / "analytics.db"))
    analytics.COLLECTOR.counts.clear()
    analytics.COLLECTOR.uniques.clear()
    app = analytics.Analytics(server.OpenAccess(
        server.mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")))
    with TestClient(app, client=("203.0.113.77", 5000)) as c:
        yield c, tmp_path / "analytics.db"


_WATCH = {"on": False, "writes": []}


def _audit(event: str, args: tuple) -> None:
    """Notes every file opened for writing, and every temporary file made, while a test is watching."""
    if not _WATCH["on"]:
        return
    if event == "open" and isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND):
        if "__pycache__" not in str(args[0]):
            _WATCH["writes"].append(str(args[0]))
    elif event.startswith("tempfile."):
        _WATCH["writes"].append(event)


sys.addaudithook(_audit)


def test_nothing_from_a_list_is_stored_logged_or_counted(tracked, monkeypatch, capsys, caplog, tmp_path):
    c, db = tracked
    _WATCH.update(on=True, writes=[])
    (tmp_path / "probe.txt").write_text("the watch sees a file being written")
    _WATCH["on"] = False
    assert _WATCH["writes"] == [str(tmp_path / "probe.txt")]
    monkeypatch.setattr(demo, "geocode", lambda a: dict(NEWARK))
    sent = []
    monkeypatch.setattr(analytics.ga.SENDER, "event", lambda *a, **k: sent.append((a, k)))
    browser = {"user-agent": "Mozilla/5.0 Chrome/130", "accept-language": "en", "sec-fetch-mode": "cors",
               "referer": "https://app.example/members?who=Homer", "content-type": "text/csv"}
    upload = ("Member,Name,Home Address,Notes\n"
              "SECRET-MEMBER-1,Homer Simpson,\"742 Evergreen Terrace, Springfield\",donor since 1989\n"
              "SECRET-MEMBER-2,Marge Simpson,\"742 Evergreen Terrace, Springfield\",\n")
    people = [{"id": "SECRET-MEMBER-3", "address": "742 Evergreen Terrace, Springfield", "name": "Homer Simpson"},
              {"id": "SECRET-MEMBER-4", "lat": 40.742123, "lon": -74.190456}, {"id": "SECRET-MEMBER-5", "address": "x"}]
    caplog.set_level(logging.DEBUG)
    _WATCH.update(on=True, writes=[])
    try:
        r = c.post("/v1/batch.csv?address=Home%20Address&officials=1", content=upload.encode(), headers=browser)
        assert r.status_code == 200 and b"Homer Simpson" in r.content and r.text.count("matched,") == 2
        assert c.post("/v1/batch", json={"rows": people, "officials": True}).json()["summary"]["matched"] == 2
        assert c.post("/v1/batch.csv?address=Residence", content=upload.encode(), headers=browser).status_code == 400
        monkeypatch.setattr(bulk, "locate", lambda lat, lon, *a: (_ for _ in ()).throw(RuntimeError(f"no shape at {lat},{lon} for Homer")))
        r = c.post("/v1/batch", json=people[:2])
        assert [x["status"] for x in r.json()["results"]] == ["error", "error"] and "Homer" not in r.text
        monkeypatch.setenv("BATCH_PER_MINUTE", "1")
        assert c.post("/v1/batch", json=people).status_code == 429
        assert c.get("/match", headers={"user-agent": browser["user-agent"], "accept-language": "en",
                                        "sec-fetch-mode": "navigate"}).status_code == 200
    finally:
        _WATCH["on"] = False
    assert _WATCH["writes"] == []   # no file was opened for writing and no temporary file was made
    day = analytics.Collector.day()
    # the place and what-was-asked counts (who-and-what) are checked for planted values below, with everything else
    counts = {k: v for k, v in analytics.COLLECTOR.counts.items() if not k[1].startswith(("where_", "ask_"))}
    page = {k: v for k, v in counts.items() if k[1] in ("view", "suspect")}
    assert len(page) == 1 and next(iter(page))[2] == "match"   # the page view, by page type only
    assert {k: v for k, v in counts.items() if k not in page} == {
        (day, "batch", "csv", ""): 1, (day, "batch_rows", "csv", ""): 2,       # a batch ran, and how many rows it had
        (day, "batch", "json", ""): 2, (day, "batch_rows", "json", ""): 5,
        (day, "limited", "batch", ""): 1}
    assert sent == []   # nothing goes to Google
    s = analytics.summary()
    assert s["batch"] == {"json": 2, "csv": 1} and s["batch_rows"] == {"json": 5, "csv": 2}
    stored = db.read_bytes() + b"".join(p.read_bytes() for p in db.parent.glob("analytics.db-*"))
    printed = capsys.readouterr()
    logged = "\n".join(rec.getMessage() for rec in caplog.records if not rec.name.startswith("httpx"))   # not the test client's own log
    dump = (json.dumps(s) + printed.out + printed.err + logged).encode() + stored
    for secret in SECRETS:
        assert secret not in dump, secret
    assert "RuntimeError" in printed.out


def test_access_log_line_drops_the_query_and_the_peer_address():
    bulk._quiet_access_log()
    bulk._quiet_access_log()   # registering twice adds one filter
    log = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, bulk._AccessLogFilter) for f in log.filters) == 1
    fmt = '%s - "%s %s HTTP/%s" %d'

    def line(path: str) -> str:
        rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, fmt, ("203.0.113.77:5000", "POST", path, "1.1", 200), None)
        assert log.filter(rec)
        return rec.getMessage()
    assert line("/v1/batch.csv?address=Home+Address&officials=1") == '- - "POST /v1/batch.csv HTTP/1.1" 200'
    assert line("/v1/batch?levels=place") == '- - "POST /v1/batch HTTP/1.1" 200'
    assert line("/match?x=742+Evergreen") == '- - "POST /match HTTP/1.1" 200'
    assert line("/zip/07102") == '203.0.113.77:5000 - "POST /zip/07102 HTTP/1.1" 200'   # other paths are left alone


def test_analytics_never_reads_the_batch_paths():
    assert analytics.page_group("/v1/batch") is None and analytics.page_group("/v1/batch.csv") is None
    assert analytics.page_group("/match") == "match"
    assert analytics.page_group("/v1/address") == "api_v1_address" and analytics.page_group("/v1/boundaries.geojson") == "download"


# ---------- the page, the guide ----------

def test_match_page_states_the_limits_and_what_happens_to_the_file(client, monkeypatch):
    monkeypatch.delenv("BATCH_PER_MINUTE")
    r = client.get("/match")
    assert r.status_code == 200
    t = r.text
    main = t.split("<main", 1)[1].split("<footer", 1)[0]
    for needle in ("1,000 rows and 2 MB per file", "5,000 rows a day", "6 files a minute", 'href="/local-officials-data"',
                   "It is read in memory to answer this one request and is not stored, logged or", "kept afterwards.",
                   "Only the address columns are sent to the U.S. Census Geocoder", "every other column comes back as you sent it",
                   'type=file', "Match the list", "/v1/batch.csv", "match_status", "your own", "name=level"):
        assert needle in main, needle
    assert main.index("Limits.") < main.index("<form") and main.index("What happens to your file.") < main.index("<form")
    assert "free" not in main.lower() and "$" not in main.split("<script>", 1)[0] and "price" not in main.lower()
    assert pages.BOOTSTRAP in t and "navbar" in t                       # the shared layout
    assert not any(x in main for x in ("gradient", "border-start", "class=card", 'class="card'))
    assert main.count("checked>") == 9 + 1                              # nine districts ticked, and "in one column"
    # the page's own script tells Google nothing, never names the file, and puts only column numbers in the address
    for word in ("gtag", "dataLayer", "file.name", "ba:lookup", "localStorage", "sessionStorage", "innerHTML"):
        assert word not in bulk.SCRIPT, word
    assert "googletagmanager" not in t
    monkeypatch.setenv("GOOGLE_TAG_ID", "GTM-ABC1234")
    monkeypatch.setenv("BATCH_MAX_ROWS", "250")
    monkeypatch.setenv("BATCH_ROWS_PER_DAY", "2000")
    t = bulk.page_html()
    assert t.count("googletagmanager") == 1 and pages.google_tag() in t   # the tag other pages carry, and no more
    assert "250 rows and 2 MB per file" in t and "2,000 rows a day" in t


def test_guide_shows_the_batch_call_and_the_page(client):
    assert [g.slug for g in guides.GUIDES][-3:] == ["address-to-districts-and-officials-json-api",
                                                    "google-civic-representatives-api-replacement",
                                                    "match-address-list-to-districts-and-officials"]
    r = client.get("/guides/match-address-list-to-districts-and-officials")
    assert r.status_code == 200
    t = r.text
    for needle in ("curl -s", "--data-binary @members.csv", "/v1/batch.csv?address=Address", "POST /v1/batch", 'href="/match"',
                   "match_status", "Retry-After", "/local-officials-data", "1,000 rows", "5,000 rows in 24 hours",
                   "It is not stored, logged"):
        assert needle in t, needle
    assert "free" not in t.split("<main", 1)[1].split("<footer", 1)[0].lower()
    assert "/guides/match-address-list-to-districts-and-officials" in client.get("/guides").text
    assert "/guides/match-address-list-to-districts-and-officials" in client.get("/sitemap-pages.xml").text
    assert "How to match a list of addresses" in client.get("/llms-full.txt").text
    for slug in ("address-to-districts-and-officials-json-api", "google-civic-representatives-api-replacement"):
        assert client.get(f"/guides/{slug}").status_code == 200   # the guides beside it still answer


def test_guide_example_is_computed_from_the_atlas(monkeypatch):
    assert guides.ex_batch() == ("", "")   # the three buildings are not in the test atlas: no example, no failure
    monkeypatch.setattr(guides, "BATCH_EXAMPLE", [("City hall", NEWARK["matched_address"], NEWARK["lat"], NEWARK["lon"])])
    html, summary = guides.ex_batch()
    for needle in ("City hall", "NJ-10", "Test Rep Ten", "Mayor Newark", "Ward 1", "Council One", "<th>match_status</th>"):
        assert needle in html, needle
    assert "us:place:" not in html and "NJ-10, held by Test Rep Ten" in summary
