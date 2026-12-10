"""The opt-in `detail` view of officials: contact offices, committees, term end, links and campaign-finance totals.

The data lives in a second SQLite file (`ATLAS_EXTRA_DB`, default `atlas.extra.db` beside the atlas database), built by
`python -m election_atlas.ingest.official_details`, keyed by the person's identifier already stored in
`officials.id` (`us:official:bioguide:...`, `us:official:openstates:...`), so details follow the person, not the seat.
A missing file or missing table means "no data": the officials come back exactly as without `detail`.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from election_atlas.db import DB_PATH

FEC_NOTE = ("Candidate summary totals as filed with the FEC through the coverage end date. Total receipts include "
            "transfers from the candidate's other authorized committees, so they can overstate new money raised. "
            "Totals only: no contributor information is held.")
PERSON_PREFIXES = ("us:official:bioguide:", "us:official:openstates:")


def extra_db_path() -> Path:
    return Path(os.environ.get("ATLAS_EXTRA_DB") or DB_PATH.parent / "atlas.extra.db")


def _open() -> sqlite3.Connection | None:
    path = extra_db_path()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _rows(conn: sqlite3.Connection, sql: str, ids: list[str]) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql.format(q=",".join("?" * len(ids))), ids).fetchall()
    except sqlite3.Error:   # table missing or file not a details database: no data
        return []


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def details_for(ids: list[str]) -> tuple[dict[str, dict], list[dict]]:
    """({official id: detail}, [sources used]) for the ids that have details; people without any are left out."""
    ids = sorted({i for i in ids if i.startswith(PERSON_PREFIXES)})
    conn = _open() if ids else None
    if conn is None:
        return {}, []
    try:
        try:
            sources = {r["key"]: r for r in conn.execute("SELECT * FROM official_sources")}
        except sqlite3.Error:
            return {}, []
        used: dict[str, set[str]] = {}
        out: dict[str, dict] = {}

        def put(oid: str, key: str, src: str) -> dict:
            used.setdefault(oid, set()).add(src)
            return out.setdefault(oid, {})

        for r in _rows(conn, "SELECT * FROM official_profile WHERE official_id IN ({q})", ids):
            d = put(r["official_id"], "profile", r["source_key"])
            d.update(_clean({"chamber": r["chamber"], "party": r["party"], "district": r["district"],
                             "term_start": r["term_start"], "term_end": r["term_end"], "state_rank": r["state_rank"],
                             "senate_class": r["senate_class"], "website": r["website"],
                             "contact_form": r["contact_form"], "email": r["email"]}))
        for r in _rows(conn, "SELECT * FROM official_offices WHERE official_id IN ({q}) ORDER BY official_id, seq", ids):
            d = put(r["official_id"], "offices", r["source_key"])
            d.setdefault("offices", []).append(_clean({
                "type": r["kind"], "address": r["address"], "phone": r["phone"], "fax": r["fax"], "hours": r["hours"],
                "latitude": r["latitude"], "longitude": r["longitude"]}))
        for r in _rows(conn, "SELECT * FROM official_links WHERE official_id IN ({q}) ORDER BY official_id, kind, value", ids):
            d = put(r["official_id"], "links", r["source_key"])
            if r["kind"].startswith("social:"):
                d.setdefault("social", []).append(_clean({"network": r["kind"][7:], "handle": r["value"], "url": r["url"]}))
            else:
                d.setdefault("links", []).append(r["value"])
        for r in _rows(conn, "SELECT * FROM official_committees WHERE official_id IN ({q}) "
                             "ORDER BY official_id, parent_committee_id IS NOT NULL, committee", ids):
            d = put(r["official_id"], "committees", r["source_key"])
            d.setdefault("committees", []).append(_clean({
                "committee": r["committee"], "subcommittee_of": r["parent_committee"], "role": r["role"],
                "rank": r["rank"], "side": r["side"], "chamber": r["chamber"]}))
        for r in _rows(conn, "SELECT * FROM official_finance WHERE official_id IN ({q}) "
                             "ORDER BY official_id, cycle DESC, fec_candidate_id", ids):
            d = put(r["official_id"], "finance", r["source_key"])
            d.setdefault("campaign_finance", []).append(_clean({
                "cycle": r["cycle"], "fec_candidate_id": r["fec_candidate_id"],
                "total_receipts": r["total_receipts"], "total_disbursements": r["total_disbursements"],
                "cash_on_hand": r["cash_on_hand"], "coverage_end": r["coverage_end"]}))
        for oid, d in out.items():
            if "campaign_finance" in d:
                d["campaign_finance_note"] = FEC_NOTE
            d["as_of"] = min(sources[k]["fetched_at"] for k in used[oid] if k in sources)[:10] if any(
                k in sources for k in used[oid]) else None
            d["source_ids"] = sorted(k for k in used[oid] if k in sources)
        used_keys = sorted({k for ks in used.values() for k in ks if k in sources})
        return ({k: _clean(v) for k, v in out.items()},
                [{"id": k, "url": sources[k]["url"], "licence": sources[k]["licence"],
                  "fetched_at": sources[k]["fetched_at"]} for k in used_keys])
    finally:
        conn.close()


def add_details(officials: list[dict], result: dict) -> None:
    """Add a `detail` object to each official that has one, and `detail_sources` to the result. Nothing is removed."""
    details, sources = details_for([o["id"] for o in officials if "id" in o])
    for o in officials:
        if o.get("id") in details:
            o["detail"] = details[o["id"]]
    result["detail_sources"] = sources
    if not details and officials:
        result["detail_note"] = ("No contact or committee details are loaded for these officials "
                                 "(members of Congress and state legislators have them when the details file is present).")
