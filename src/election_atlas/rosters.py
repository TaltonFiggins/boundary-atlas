"""Who holds each seat on a given day, across the change-over after the November 3, 2026 election.

The officials table holds the people serving now; the atlas's districts are the maps elected on November 3, 2026.
`adjust()` reshapes a list of officials (as officials_for builds it) by date, from the roster tables that
`election_atlas.ingest.rosters` loads:

- Congress. Before January 3, 2027 a district whose lines changed shows the member-elect ("U.S. Representative-elect")
  and, only when most of its residents were in one old district, that district's sitting member with a plain note;
  a district whose lines did not change shows its sitting member, plus the member-elect when someone else won. On and
  after January 3, 2027 the member-elect is the member and the former member is dropped. Undecided races show as
  "Undecided" until the roster is reloaded. Senators work the same way, seat by seat.
- State legislators carry a dated note in states whose seats were on the November 2026 ballot, and in districts whose
  lines changed they are re-tied to the old district most of the new one's residents lived in.
- Governors, lieutenant governors, attorneys general and secretaries of state (table roster_officials, keyed to the
  state) are shown as serving until the day their successor takes office, the winner as "<office>-elect" until then.
  State legislators elected on November 3, 2026 (the same table, keyed to their district) appear as members-elect
  until their chamber's new term begins; from that day members who did not win are dropped.
- City council and county board members in places that elected members on November 3, 2026 carry
  `may_have_changed: true` and a note with their review date.

The date is the calendar date in Washington, D.C. (members are sworn in there at noon), so nothing needs redeploying on
the day. `phase()` is the whole of the date logic.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:   # no time zone database in the image: Eastern Standard Time is exact for December and January
    ET = timezone(timedelta(hours=-5))
CONGRESS_SRC = "unitedstates-congress-legislators"
STATE_LEG_SRC = "openstates-people"
CD = "us:congressional_district:"
LOCAL_SRC = "roster-local-officials-2026"   # local corrections in roster_officials (read after the change-over)
SLD = ("us:state_senate_district:", "us:state_house_district:")
LOCAL = ("us:council_district:", "us:county_district:")
TAKES_OFFICE = "2027-01-03"   # the 120th Congress (20th Amendment)
# Before the swearing-in, an old district's member is shown for a changed district only when that old district held
# this share of the new one's residents: nearly all of it for an address (otherwise the member may not be the one for
# that address), most of it when the question is about the whole district.
FOR_POINT, FOR_AREA = 0.9, 0.5
# Council and county board rosters re-read on or after this date are taken to show the members elected on
# November 3, 2026 (most take office by the first Monday in January); earlier ones in flagged places are marked.
LOCAL_RECHECK_FROM = "2027-01-04"
OLD_NOTE = re.compile(r"^Elected (in 2024 )?under \w\w's previous (congressional|legislative) map[^.]*\.( [^.]*\.)?\s*")


def today_et() -> date:
    return datetime.now(ET).date()


def phase(today: date, takes_office: str | None) -> str:
    """'before' until the swearing-in date, 'after' on and after it; 'before' while the date is not on file."""
    if not takes_office:
        return "before"
    return "after" if today >= date.fromisoformat(takes_office) else "before"


def long_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def _table(conn: sqlite3.Connection, sql: str, args: list) -> list[sqlite3.Row]:
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError:   # an atlas without the roster tables: nothing to adjust
        return []


def _q(n: int) -> str:
    return ",".join("?" * n)


def _norm_last(name: str) -> str:
    """'Carlos A. Giménez Jr.' -> 'gimenez': the last name, for matching reloaded officials to members-elect."""
    import unicodedata
    words = re.sub(r"\b(Jr|Sr|II|III|IV)\b\.?", "", unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()).split()
    return re.sub(r"[^a-z]", "", words[-1].lower()) if words else ""


def _bioguide(o: dict) -> str | None:
    return o["id"].rsplit(":", 1)[1] if o["id"].startswith("us:official:bioguide:") else None


def _elect_row(m: sqlite3.Row, ph: str, contact: dict | None) -> dict:
    """A members_elect row as an official: '-elect' before the swearing-in, the member after."""
    when = f"takes office {long_date(m['takes_office'])}" if m["takes_office"] else "the date they take office is not on file"
    src = f"result from Wikipedia as of {m['as_of']}"
    special = " (special election)" if m["election"] == "special" else ""
    if m["status"] != "elected":
        o = {"id": f"us:official:{m['id']}", "geo_id": m["geo_id"], "office": m["office"] + ("-elect" if ph == "before" else ""),
             "name": "Undecided", "status": "undecided",
             "note": f"The November 3, 2026 race{special} was not decided as of {m['as_of']}"
                     f"{' (runoff pending)' if m['result'] and 'unoff' in m['result'] else ''}"
                     + (f"; the winner {when}." if ph == "before" else "; no result on file yet."),
             "source_id": m["source_id"]}
        if m["takes_office"]:
            o["takes_office"] = m["takes_office"]
        return o
    o = {"id": f"us:official:bioguide:{m['winner_bioguide']}" if m["winner_bioguide"] else f"us:official:{m['id']}",
         "geo_id": m["geo_id"], "name": m["name"], "party": m["party"], "source_id": m["source_id"]}
    for k in ("phone", "website", "contact_form"):
        if contact and contact.get(k):
            o[k] = contact[k]
    if m["takes_office"]:
        o["term_start"] = m["takes_office"]
    if m["term_end"]:
        o["term_end"] = m["term_end"]
    if ph == "before":
        o.update(office=m["office"] + "-elect", status="member-elect",
                 note=f"{'Senator' if 'Senator' in m['office'] else 'Member'}-elect{special}, {when} "
                      f"(won on November 3, 2026; {src}).")
        if m["takes_office"]:
            o["takes_office"] = m["takes_office"]
    else:
        o.update(office=m["office"], note=f"Elected November 3, 2026{special} ({src}).")
    return {k: v for k, v in o.items() if v is not None}


def _congress(out: list[dict], geo_ids: list[str], conn: sqlite3.Connection, today: date, majority: float) -> list[dict]:
    cds = [g for g in geo_ids if g.startswith(CD)]
    states = [g for g in geo_ids if g.startswith("us:state:")]
    if not cds and not states:
        return out
    elect = _table(conn, f"SELECT * FROM members_elect WHERE geo_id IN ({_q(len(cds) + len(states))})", cds + states)
    lines = {r["geo_id"]: r for r in _table(conn, f"SELECT * FROM roster_districts WHERE geo_id IN ({_q(len(cds))})", cds)}
    if not elect and not lines:
        return out
    by_geo: dict[str, list] = {}
    for m in elect:
        by_geo.setdefault(m["geo_id"], []).append(m)
    winners = {m["winner_bioguide"] for m in elect if m["winner_bioguide"]}
    # Sitting members of the old districts that most of a changed district's residents lived in.
    prevs = {r["prev_geo_id"] for r in lines.values() if r["changed"] and r["prev_geo_id"] and (r["prev_share"] or 0) >= majority}
    old_rows: dict[str, list[dict]] = {}
    contacts: dict[str, dict] = {}
    want_ids = [f"us:official:bioguide:{b}" for b in winners]
    if prevs or want_ids:
        for r in _table(conn, f"SELECT * FROM officials WHERE source_id = ? AND (geo_id IN ({_q(len(prevs))}) OR id IN ({_q(len(want_ids))}))",
                        [CONGRESS_SRC, *prevs, *want_ids]):
            d = {k: r[k] for k in r.keys() if r[k] is not None and k != "updated_at" and k != "ids"}
            if r["geo_id"] in prevs:
                old_rows.setdefault(r["geo_id"], []).append(d)
            contacts[r["id"]] = d

    keep: list[dict] = []
    added: list[dict] = []
    fresh: dict[str, list[dict]] = {}
    for o in out:
        g = o["geo_id"]
        if o.get("source_id") != CONGRESS_SRC or not (g.startswith(CD) or g.startswith("us:state:")):
            keep.append(o)
            continue
        if (o.get("term_start") or "") >= TAKES_OFFICE:   # officials reloaded after the new Congress met: as loaded
            keep.append(o)
            fresh.setdefault(g, []).append(o)
            continue
        line = lines.get(g)
        ms = by_geo.get(g, [])
        bg = _bioguide(o)
        if g.startswith(CD):
            m = ms[0] if ms else None
            ph = phase(today, m["takes_office"] if m else None)
            if line and line["changed"]:
                continue   # replaced below by the old district's member (before) or the member-elect
            if line:   # lines unchanged: the blanket "previous map" note does not apply
                o = {**o}
                note = OLD_NOTE.sub("", o.get("note") or "").strip()
                o.pop("note", None)
                if note:
                    o["note"] = note
            if m and ph == "after" and not (m["status"] == "elected" and m["winner_bioguide"] == bg):
                continue   # their term ended; the member-elect is shown instead
            if m and ph == "after":   # re-elected
                o = {**o, "term_start": m["takes_office"], "term_end": m["term_end"]}
            elif m and m["status"] == "elected" and m["winner_bioguide"] != bg:
                o = {**o, "note": " ".join(x for x in (o.get("note"), "Serving until January 3, 2027.") if x)}
            keep.append(o)
        else:   # a senator
            m = next((x for x in ms if x["replaces_bioguide"] == bg or (x["winner_bioguide"] and x["winner_bioguide"] == bg)), None)
            if (phase(today, TAKES_OFFICE) == "after" and o.get("term_end") and o["term_end"] <= today.isoformat()
                    and bg not in winners):
                continue   # from the new Congress on, a term on file that has ended (an interim appointee) is over
            if m and phase(today, m["takes_office"]) == "after":
                if m["status"] == "elected" and m["winner_bioguide"] == bg:
                    o = {**o, "term_start": m["takes_office"], "term_end": m["term_end"]}
                else:
                    continue
            keep.append(o)

    for g in cds + states:
        ms = by_geo.get(g, [])
        sitting = {_bioguide(o) for o in keep if o["geo_id"] == g}
        line = lines.get(g)
        for m in ms:
            ph = phase(today, m["takes_office"])
            if g in fresh and (g.startswith(CD) or any(_norm_last(f["name"]) in _norm_last(m["name"] or "")
                                                       for f in fresh[g])):
                continue   # the reloaded officials already hold this seat's new member
            if m["status"] == "elected" and m["winner_bioguide"] and m["winner_bioguide"] in sitting:
                continue   # re-elected (or already seated): shown once, as the member
            added.append(_elect_row(m, ph, contacts.get(f"us:official:bioguide:{m['winner_bioguide']}")))
        if g.startswith(CD) and g not in fresh and line and line["changed"] and phase(today, ms[0]["takes_office"] if ms else None) == "before":
            share = line["prev_share"] or 0
            if line["prev_geo_id"] and share >= majority:
                for d in old_rows.get(line["prev_geo_id"], []):
                    pct = min(99, round(share * 100))
                    mine = next((a for a in added if a["geo_id"] == g and _bioguide(a) == _bioguide(d)), None)
                    if mine:   # the old district's member won the new one: one row, as member-elect
                        mine["note"] += (f" Serving until then under the previous map, in a district that held about "
                                         f"{pct}% of this district's residents.")
                        continue
                    added.append({**d, "geo_id": g, "status": "previous map",
                                  "note": f"Serving until January 3, 2027. Elected in 2024 under the previous map, for a "
                                          f"district that held about {pct}% of this district's residents."})
    return keep + added   # officials_for sorts them into place (sitting, previous map, then -elect)


def _state_legislators(out: list[dict], conn: sqlite3.Connection, today: date, majority: float) -> list[dict]:
    sld = [o for o in out if o["geo_id"].startswith(SLD) and o.get("source_id") == STATE_LEG_SRC]
    if not sld:
        return out
    gids = sorted({o["geo_id"] for o in sld})
    geo = {r["id"]: r for r in _table(conn, f"SELECT id, region, level FROM geographies WHERE id IN ({_q(len(gids))})", gids)}
    terms = {(r["region"], r["chamber"]): r for r in _table(conn, "SELECT * FROM roster_terms", [])}
    if not terms:
        return out
    lines = {r["geo_id"]: r for r in _table(conn, f"SELECT * FROM roster_districts WHERE geo_id IN ({_q(len(gids))})", gids)}
    src = _table(conn, "SELECT fetched_at FROM sources WHERE id = ?", [STATE_LEG_SRC])
    read = (src[0]["fetched_at"] or "")[:10] if src else ""
    prevs = {r["prev_geo_id"] for r in lines.values() if r["changed"] and r["prev_geo_id"] and (r["prev_share"] or 0) >= majority}
    old_rows: dict[str, list[dict]] = {}
    for r in _table(conn, f"SELECT * FROM officials WHERE source_id = ? AND geo_id IN ({_q(len(prevs))})", [STATE_LEG_SRC, *prevs]):
        old_rows.setdefault(r["geo_id"], []).append({k: r[k] for k in r.keys() if r[k] is not None and k not in ("updated_at", "ids")})

    def note_for(g: str) -> tuple[str | None, str]:
        """(dated note, phase) for a district's chamber; (None, 'none') when its seats were not on the ballot."""
        r = geo.get(g)
        if not r:
            return None, "none"
        chamber = "upper" if r["level"] == "state_senate_district" else "lower"
        t = terms.get((r["region"], chamber)) or terms.get((r["region"], "legislature"))
        if not t or t["seats_up"] not in ("yes", "some"):
            return None, "none"
        if t["openstates_confirmed"] and read >= t["openstates_confirmed"]:
            return None, "none"   # Open States, as loaded, already lists the members of the new term
        some = " Some of this chamber's seats were on the ballot." if t["seats_up"] == "some" else ""
        if not t["takes_office"]:
            return (f"Elected before the November 2026 election; seats in this chamber were on the November 3, 2026 "
                    f"ballot, and the date the new term begins is not on file here.", "before")
        ph = phase(today, t["takes_office"])
        if ph == "before":
            return f"Elected before the November 2026 election; the new term begins {long_date(t['takes_office'])}.{some}", ph
        return (f"Elected before the November 2026 election; the new term began {long_date(t['takes_office'])}, and this "
                f"list (Open States, read {read}) may not show who won.{some}", ph)

    res = []
    done: set[str] = set()
    for o in out:
        g = o["geo_id"]
        if not (g.startswith(SLD) and o.get("source_id") == STATE_LEG_SRC):
            res.append(o)
            continue
        note, ph = note_for(g)
        line = lines.get(g)
        if ph == "none":   # no election in this chamber (e.g. Mississippi): left as loaded
            res.append(o)
            continue
        base = OLD_NOTE.sub("", o.get("note") or "").strip() if line else (o.get("note") or "")
        if line and line["changed"]:
            if g in done:
                continue
            done.add(g)
            share = line["prev_share"] or 0
            if ph == "after" or not line["prev_geo_id"] or share < majority:
                continue   # cannot be tied to the new lines; listed as no member on record
            for d in old_rows.get(line["prev_geo_id"], []):
                pct = min(99, round(share * 100))
                n = f"Elected under the previous map, for a district that held about {pct}% of this district's residents."
                res.append({**d, "geo_id": g, "status": "previous map", "note": " ".join(x for x in (n, note) if x)})
            continue
        o = {**o}
        o.pop("note", None)
        full = " ".join(x for x in (base, note) if x)
        if full:
            o["note"] = full
        res.append(o)
    return res


def _local(out: list[dict], conn: sqlite3.Connection) -> list[dict]:
    loc = sorted({o["geo_id"] for o in out if o["geo_id"].startswith(LOCAL)})
    if not loc:
        return out
    parent = {r["id"]: r["parent_id"] for r in _table(conn, f"SELECT id, parent_id FROM geographies WHERE id IN ({_q(len(loc))})", loc)}
    ps = sorted({p for p in parent.values() if p})
    flags = {r["geo_id"]: r for r in _table(conn, f"SELECT * FROM roster_local WHERE geo_id IN ({_q(len(ps))})", ps)}
    if not flags:
        return out
    res = []
    for o in out:
        f = flags.get(parent.get(o["geo_id"]))
        m = re.search(r"read (\d{4}-\d{2}-\d{2})", o.get("note") or "")
        reviewed = m.group(1) if m else (f["reviewed"] if f else None)
        if f and o["geo_id"].startswith(LOCAL) and o.get("source_id") != LOCAL_SRC and not (reviewed and reviewed >= LOCAL_RECHECK_FROM):
            bodies = "County boards" if f["body"] == "county_board" else "City councils"
            why = {"listed": f"{f['name']} elected members of this body on November 3, 2026",
                   "state law": f"{bodies} in {f['region']} were elected on November 3, 2026",
                   "state law, some": f"Some {bodies.lower()} in {f['region']} were elected on November 3, 2026"
                   }.get(f["reason"], f"{f['name']} may have elected members on November 3, 2026")
            add = f"{'Reviewed ' + reviewed + '; ' if reviewed else ''}{why}, so some seats may have changed."
            o = {**o, "may_have_changed": True, "note": " ".join(x for x in (o.get("note"), add) if x)}
        res.append(o)
    return res


# ---------- statewide officers and state legislators elected on November 3, 2026 (table roster_officials) ----------

ROSTER_COLS = ("id", "geo_id", "office", "name", "party", "phone", "website", "contact_form", "term_start", "term_end",
               "source_id")
# The new-term sentence _state_legislators adds; replaced by a definite one where the winners are on file.
TERM_NOTE = re.compile(r"\s*Elected before the November 2026 election[^.]*\.( Some of this chamber's seats were on the ballot\.)?")
OFFICE_ORDER = {"U.S. Senator": 0, "Governor": 1, "Lieutenant Governor": 2, "Attorney General": 3,
                "Secretary of State": 4, "Mayor": 5}   # a city: its mayor, then the council


def office_rank(o: dict) -> int:
    """Order of offices within one geography (a state: senators, then the governor and the other statewide officers)."""
    return OFFICE_ORDER.get(o.get("office", "").removesuffix("-elect"), 9)


def _base(r: sqlite3.Row) -> dict:
    return {k: r[k] for k in ROSTER_COLS if r[k] is not None}


def _when(iso: str | None) -> str:
    return f"takes office {long_date(iso)}" if iso else "the date they take office is not on file"


def _elect(r: sqlite3.Row, ph: str, label: str) -> dict:
    """A winner (or 'Undecided') as an official: '<office>-elect' before their term starts, the officer after."""
    src = f"results checked {r['as_of']}"
    if r["status"] == "undecided":
        o = {"id": r["id"], "geo_id": r["geo_id"], "office": r["office"] + ("-elect" if ph == "before" else ""),
             "name": "Undecided", "status": "undecided", "source_id": r["source_id"],
             "note": f"The November 3, 2026 race was not decided as of {r['as_of']}"
                     + (f"; the winner {_when(r['term_start'])}." if ph == "before" else "; no result on file yet.")}
        if r["term_start"]:
            o["takes_office"] = r["term_start"]
        return o
    o = _base(r)
    # local winners come from elections on many dates (Chandler in July, Columbus GA in May): no date is claimed
    won = "elected" if r["source_id"] == LOCAL_SRC else "won on November 3, 2026"
    if ph == "before":
        o.update(office=r["office"] + "-elect", status="member-elect",
                 note=f"{label}-elect, {_when(r['term_start'])} ({won}; {src}).")
        if r["term_start"]:
            o["takes_office"] = r["term_start"]
    else:
        o["note"] = f"Elected ({src})." if r["source_id"] == LOCAL_SRC else f"Elected November 3, 2026 ({src})."
    return o


def _statewide(r: sqlite3.Row, rows: list[sqlite3.Row], today: date) -> dict | None:
    """One roster_officials row for a state (governor, attorney general...) as it stands on `today`, or None."""
    iso = today.isoformat()
    if r["term_end"] and r["term_end"] <= iso:
        return None   # the term has ended (its successor's row takes over the same day)
    if r["status"] == "serving":
        o = _base(r)
        nxt = [x for x in rows if x["geo_id"] == r["geo_id"] and x["office"] == r["office"] and x["status"] != "serving"
               and x["term_start"] and x["term_start"] > iso]
        notes = [r["note"]] if r["note"] else []
        # a council member whose seat was not on the ballot keeps it: only a statewide officer, or a local member
        # whose term ends when the winner's starts, is 'serving until' then
        if nxt and (r["geo_id"].startswith("us:state:") or (r["term_end"] and r["term_end"] <= nxt[0]["term_start"])):
            notes.append(f"Serving until {long_date(nxt[0]['term_start'])}.")
        if notes:
            o["note"] = " ".join(notes)
        return o
    return _elect(r, phase(today, r["term_start"]), r["office"])


BODY_WORDS = re.compile(r"council|alder|supervisor|commission|board|legislat|selectm|freeholder|trustee", re.I)


def _office_key(office: str) -> str:
    """'Councilmember', 'Council Member', 'Alderperson' -> 'body'; 'Mayor-elect' -> 'mayor'."""
    o = office.removesuffix("-elect").strip().lower()
    return "body" if BODY_WORDS.search(o) else o


def _same_person(winner: str, sitting: str, incumbent: bool) -> bool:
    """Same last name, and either the same first initial or the list marks the winner as the sitting member
    ('Bob Smith' re-elected as 'Robert Smith')."""
    if _norm_last(winner) != _norm_last(sitting):
        return False
    return incumbent or winner.strip()[:1].lower() == sitting.strip()[:1].lower()


def _roster_officials(out: list[dict], geo_ids: list[str], conn: sqlite3.Connection, today: date) -> list[dict]:
    rows = _table(conn, f"SELECT * FROM roster_officials WHERE geo_id IN ({_q(len(geo_ids))})", list(geo_ids))
    if not rows:
        return out
    added = [o for o in (_statewide(r, rows, today) for r in rows if r["geo_id"].startswith("us:state:")) if o]
    loc = [r for r in rows if not r["geo_id"].startswith(("us:state:",) + SLD)]
    if loc:   # local corrections: a row replaces everyone on file for the same office in the same geography
        held = {(r["geo_id"], _office_key(r["office"])) for r in loc}
        out = [o for o in out if (o["geo_id"], _office_key(o.get("office", ""))) not in held]
        added += [o for o in (_statewide(r, rows, today) for r in loc) if o]
    by_geo: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        if r["geo_id"].startswith(SLD):
            by_geo.setdefault(r["geo_id"], []).append(r)
    if not by_geo:
        return out + added
    res = []
    matched: set[str] = set()   # roster row ids already shown through a sitting member
    for o in out:
        g = o["geo_id"]
        rs = by_geo.get(g)
        if not rs or o.get("source_id") != STATE_LEG_SRC:
            res.append(o)
            continue
        takes = min((r["term_start"] for r in rs if r["term_start"]), default=None)
        ph = phase(today, takes)
        undecided = any(r["status"] == "undecided" for r in rs)
        hit = next((r for r in rs if r["status"] == "elected" and r["id"] not in matched
                    and _same_person(r["name"] or "", o["name"], bool(r["incumbent"]))), None)
        o = {**o}
        note = TERM_NOTE.sub("", o.pop("note", "") or "").strip()
        if hit:   # re-elected (or, after a reload, the new member already listed by Open States)
            matched.add(hit["id"])
            what = "Re-elected" if hit["incumbent"] else "Elected"
            add = (f"{what} November 3, 2026; the new term begins {long_date(takes)}." if ph == "before" and takes
                   else f"{what} November 3, 2026.")
        elif ph == "after" and not undecided:
            continue   # their term ended; the winner is shown instead
        elif ph == "before" and takes:
            add = f"Serving until {long_date(takes)}."
        else:
            add = ""
        full = " ".join(x for x in (note, add) if x)
        if full:
            o["note"] = full
        res.append(o)
    for g, rs in by_geo.items():
        takes = min((r["term_start"] for r in rs if r["term_start"]), default=None)
        ph = phase(today, takes)
        for r in rs:
            if r["id"] in matched or r["status"] not in ("elected", "undecided"):
                continue
            label = "Member" if r["office"] in ("Assembly Member", "Delegate") else r["office"].split()[-1]
            added.append(_elect(r, ph, label))
    return res + added


def adjust(out: list[dict], geo_ids: list[str], conn: sqlite3.Connection, today: date | None = None,
           point: bool = True) -> list[dict]:
    """Officials (as officials_for builds them) as they stand on `today` (default: today in Washington, D.C.).
    point=True when the geographies are the ones containing one point (an address); False for a whole area."""
    today = today or today_et()
    majority = FOR_POINT if point else FOR_AREA
    out = _congress(out, geo_ids, conn, today, majority)
    out = _state_legislators(out, conn, today, majority)
    out = _roster_officials(out, geo_ids, conn, today)
    return _local(out, conn)



def caveat(o: dict) -> str | None:
    """A few words for an official's line on an address card (lookup.py), from their status and note."""
    note = o.get("note") or ""
    if o.get("status") == "member-elect":
        office = o.get("office", "").removesuffix("-elect")
        who = "member-elect" if office not in OFFICE_ORDER or office == "U.S. Senator" else f"{office.lower()}-elect"
        return f"{who}, takes office {long_date(o['takes_office'])}" if o.get("takes_office") else who
    if o.get("status") == "undecided":
        return "race not yet decided"
    if o.get("status") == "previous map" or "previous" in note and "map" in note:
        return "elected under the previous map"
    if "Wikidata" in note:
        return "confirm on the city's website"
    if note.startswith("Elected before the November 2026 election"):
        return "elected before the November 2026 election"
    if note.startswith("Serving until"):
        return "s" + note.split(".")[0][1:]
    return None
