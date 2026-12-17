"""Which named officials may be out of date, and which change-overs are coming up.

The check behind the `officials` block of data_freshness, and the daily run that reports it:

  uv run python -m election_atlas.staleness [--db data/atlas.db] [--today 2027-01-04] [--list]

An official is flagged when any of these holds (one official can be in several; the total counts each once):

  source_overdue        the list they come from is past its re-check date (sources.checked_at + refresh_interval_days)
  term_ended            the term on file has ended and no successor is on file to take their place
  new_term_unconfirmed  a state legislator whose chamber's new term has begun, with no winners on file for the district
                        and Open States not yet known to list the new members
  local_may_have_changed a council or county board member in a place that elected members on November 3, 2026, read
                        before the change-over

Shown alongside, not counted in the total: officials from Wikidata (community-maintained, unconfirmed), and the
change-overs due in the next 60 days (members-elect and statewide officers taking office, chambers starting new terms).
"""

from __future__ import annotations

import argparse
import re
import sqlite3
from datetime import date, datetime, timedelta

from election_atlas import rosters

CATEGORIES = {
    "source_overdue": "the list they come from is past its re-check date",
    "term_ended": "their term on file has ended and no successor is on file",
    "new_term_unconfirmed": "their chamber's new term has begun and the list may not show who won",
    "local_may_have_changed": "their council or county board elected members on November 3, 2026 and the list was "
                              "read before the change-over",
}
COMMUNITY = ("wikidata-heads-of-government",)
AHEAD_DAYS = 60
SHOWN = 25   # officials listed per category with --list (and in data_freshness when asked for one category)

_cache: dict[tuple[int, str], dict] = {}


def _rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError:   # an atlas without that table (no roster patch yet)
        return []


def _age_days(ts: str | None, today: date) -> int | None:
    if not ts:
        return None
    return (today - datetime.fromisoformat(ts[:10]).date()).days


def check(conn: sqlite3.Connection, today: date | None = None, ids: bool = False) -> dict:
    """{'flagged': n, 'officials': n, 'by_category': {...}, 'community_sourced': n, 'upcoming': [...]} for `today`.
    ids=True adds up to SHOWN official ids per category (as 'examples')."""
    today = today or rosters.today_et()
    iso = today.isoformat()
    flagged: dict[str, set[str]] = {k: set() for k in CATEGORIES}
    names: dict[str, str] = {}
    officials = _rows(conn, "SELECT o.id, o.geo_id, o.name, o.office, o.term_end, o.note, o.source_id, s.checked_at, "
                            "s.fetched_at, s.refresh_interval_days FROM officials o LEFT JOIN sources s "
                            "ON s.id = o.source_id")
    for o in officials:
        names[o["id"]] = f"{o['name']} ({o['office']}, {o['geo_id']})"
        age = _age_days(o["checked_at"] or o["fetched_at"], today)
        if age is not None and o["refresh_interval_days"] and age > o["refresh_interval_days"]:
            flagged["source_overdue"].add(o["id"])

    # term_ended: Congress members are replaced from members_elect on the day (rosters._congress), so a seat with a
    # winner on file who has taken office is not stale; anyone else past their term end is.
    seated = {r["geo_id"] for r in _rows(conn, "SELECT geo_id FROM members_elect WHERE status = 'elected' AND "
                                               "(takes_office IS NULL OR takes_office <= ?)", (iso,))}
    for o in officials:
        if o["term_end"] and o["term_end"] <= iso and not (o["source_id"] == rosters.CONGRESS_SRC and o["geo_id"] in seated):
            flagged["term_ended"].add(o["id"])
    roster = _rows(conn, "SELECT r.*, s.checked_at, s.fetched_at, s.refresh_interval_days FROM roster_officials r "
                         "LEFT JOIN sources s ON s.id = r.source_id")
    for r in roster:
        age = _age_days(r["checked_at"] or r["fetched_at"], today)
        if r["status"] != "undecided" and age is not None and r["refresh_interval_days"] and age > r["refresh_interval_days"]:
            flagged["source_overdue"].add(r["id"])
            names[r["id"]] = f"{r['name']} ({r['office']}, {r['geo_id']})"
    for r in roster:
        if r["status"] == "undecided" or not r["term_end"] or r["term_end"] > iso:
            continue
        successor = any(x["geo_id"] == r["geo_id"] and x["office"] == r["office"] and x["id"] != r["id"]
                        and x["status"] == "elected" and (x["term_start"] or "") <= iso and (x["term_end"] or "9") > iso
                        for x in roster)
        if not successor:
            flagged["term_ended"].add(r["id"])
            names[r["id"]] = f"{r['name']} ({r['office']}, {r['geo_id']})"

    # new_term_unconfirmed: what rosters._state_legislators marks "may not show who won", less the districts whose
    # winners are on file (rosters._roster_officials then answers with them)
    terms = {(r["region"], r["chamber"]): r for r in _rows(conn, "SELECT * FROM roster_terms")}
    if terms:
        src = _rows(conn, "SELECT fetched_at FROM sources WHERE id = ?", (rosters.STATE_LEG_SRC,))
        read = (src[0]["fetched_at"] or "")[:10] if src else ""
        with_winners = {r["geo_id"] for r in roster if r["geo_id"].startswith(rosters.SLD)}
        for o in _rows(conn, "SELECT o.id, o.geo_id, g.region, g.level FROM officials o JOIN geographies g "
                             "ON g.id = o.geo_id WHERE o.source_id = ?", (rosters.STATE_LEG_SRC,)):
            chamber = "upper" if o["level"] == "state_senate_district" else "lower"
            t = terms.get((o["region"], chamber)) or terms.get((o["region"], "legislature"))
            if (not t or t["seats_up"] not in ("yes", "some") or not t["takes_office"] or t["takes_office"] > iso
                    or (t["openstates_confirmed"] and read >= t["openstates_confirmed"]) or o["geo_id"] in with_winners):
                continue
            flagged["new_term_unconfirmed"].add(o["id"])

    # local_may_have_changed: as rosters._local flags them on the answer
    places = {r["geo_id"] for r in _rows(conn, "SELECT geo_id FROM roster_local")}
    if places:
        for o in _rows(conn, "SELECT o.id, o.note, g.parent_id, l.reviewed FROM officials o JOIN geographies g "
                             "ON g.id = o.geo_id JOIN roster_local l ON l.geo_id = g.parent_id "
                             "WHERE o.geo_id LIKE 'us:council_district:%' OR o.geo_id LIKE 'us:county_district:%'"):
            m = re.search(r"read (\d{4}-\d{2}-\d{2})", o["note"] or "")
            reviewed = m.group(1) if m else o["reviewed"]
            if not (reviewed and reviewed >= rosters.LOCAL_RECHECK_FROM):
                flagged["local_may_have_changed"].add(o["id"])

    every = set().union(*flagged.values())
    out = {
        "as_of": iso,
        "officials": len(officials) + sum(1 for r in roster if r["status"] != "undecided"),
        "flagged": len(every),
        "by_category": {k: {"count": len(v), "meaning": CATEGORIES[k]} for k, v in flagged.items()},
        "community_sourced": sum(1 for o in officials if o["source_id"] in COMMUNITY),
        "upcoming": upcoming(conn, today),
    }
    if ids:
        for k, v in flagged.items():
            out["by_category"][k]["examples"] = [names.get(i, i) for i in sorted(v)[:SHOWN]]
    return out


def upcoming(conn: sqlite3.Connection, today: date, days: int = AHEAD_DAYS) -> list[dict]:
    """Change-overs due from `today` to `days` ahead: [{'date', 'what', 'officials'}], by date."""
    lo, hi = today.isoformat(), (today + timedelta(days=days)).isoformat()
    events: dict[tuple[str, str], int] = {}

    def add(day: str | None, what: str, n: int = 1) -> None:
        if day and lo <= day <= hi:
            events[(day, what)] = events.get((day, what), 0) + n

    for r in _rows(conn, "SELECT takes_office, COUNT(*) n FROM members_elect WHERE status = 'elected' GROUP BY 1"):
        add(r["takes_office"], "members of Congress elected November 3, 2026 take office", r["n"])
    for r in _rows(conn, "SELECT geo_id, office, term_start FROM roster_officials WHERE status = 'elected'"):
        what = ("state legislators elected November 3, 2026 take office" if r["geo_id"].startswith(rosters.SLD)
                else "statewide officers elected November 3, 2026 take office")
        add(r["term_start"], what)
    for r in _rows(conn, "SELECT region, chamber, takes_office FROM roster_terms WHERE seats_up IN ('yes', 'some')"):
        add(r["takes_office"], f"new legislative terms begin ({r['region']} {r['chamber']})", 0)
    merged: dict[str, dict] = {}
    for (day, what), n in sorted(events.items()):
        if what.startswith("new legislative terms"):
            e = merged.setdefault(f"{day}|terms", {"date": day, "what": "new legislative terms begin", "chambers": []})
            e["chambers"].append(what.split("(")[1].rstrip(")"))
        else:
            merged[f"{day}|{what}"] = {"date": day, "what": what, "officials": n}
    return sorted(merged.values(), key=lambda e: (e["date"], e["what"]))


def cached(conn: sqlite3.Connection, today: date | None = None) -> dict:
    """check() kept per connection and day: the data only changes when the server restarts."""
    today = today or rosters.today_et()
    key = (id(conn), today.isoformat())
    if key not in _cache:
        _cache.clear()
        _cache[key] = check(conn, today)
    return _cache[key]


def main(argv: list[str] | None = None) -> None:
    from election_atlas.db import DB_PATH, connect
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default=str(DB_PATH))
    ap.add_argument("--today", type=date.fromisoformat)
    ap.add_argument("--list", action="store_true", help=f"list up to {SHOWN} officials per category")
    a = ap.parse_args(argv)
    r = check(connect(a.db, readonly=True), a.today, ids=a.list)
    print(f"{r['flagged']:,} of {r['officials']:,} named officials flagged on {r['as_of']}")
    for k, v in r["by_category"].items():
        print(f"  {k}: {v['count']:,} ({v['meaning']})")
        for e in v.get("examples", []):
            print(f"      {e}")
    print(f"  community-sourced (Wikidata, not counted above): {r['community_sourced']:,}")
    for e in r["upcoming"]:
        extra = f"{e['officials']:,} officials" if "officials" in e else ", ".join(e["chambers"])
        print(f"  {e['date']}: {e['what']} ({extra})")


if __name__ == "__main__":
    main()
