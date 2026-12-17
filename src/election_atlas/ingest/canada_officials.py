"""Canadian elected officials for roster_inputs/canada_officials.csv: members of Parliament, of the provincial and
territorial legislatures, keyed to the atlas's electoral districts.

Sources, each read from the body itself or a list that copies it:
- Members of Parliament: the House of Commons' own member list (XML export, current members with the date each took
  their seat), matched to the 2023 representation order districts by name, or by Open North's district code.
- Quebec: the National Assembly's list of members (after the October 2026 general election).
- Newfoundland and Labrador: the House of Assembly's own member list (the script behind its members page, the 51st
  General Assembly elected October 14, 2025).
- British Columbia: the Legislative Assembly's own member database (the API behind leg.bc.ca/members), active members
  of the newest Parliament (the 44th, elected October 24, 2026).
- Ontario, Alberta, Saskatchewan, Manitoba, New Brunswick, Nova Scotia, Prince Edward Island and the
  Northwest Territories: Open North's Represent API, which copies each legislature's own member page. A legislature is
  taken only if it is in TRUSTED below: each was checked by hand against its last general election (party standings
  and seat count), because Represent's copy can lag an election by a year or more (Yukon and Newfoundland and Labrador
  still showed the assemblies elected before their autumn 2025 elections in December 2026, and British Columbia the
  assembly from before its October 24, 2026 election (so BC is read from the Assembly itself), and municipal councils in
  Ontario, British Columbia, Manitoba and Montreal showed the councils before their latest elections).

Run: python -m election_atlas.ingest.canada_officials <atlas.db with the Canadian geographies>
It downloads the lists (cached for a day), writes the CSV and prints what it could not match.
"""
from __future__ import annotations

import csv
import html
import json
import re
import sqlite3
import sys
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

OUT = Path(__file__).parent / "roster_inputs" / "canada_officials.csv"
COLS = ("geo_id", "office", "name", "party", "status", "term_start", "term_end", "website", "contact_url", "phone",
        "source_url", "checked", "notes", "source_id")
HOC_XML = "https://www.ourcommons.ca/Members/en/search/XML"
HOC_PAGE = "https://www.ourcommons.ca/Members/en/search"
ASSNAT = "https://www.assnat.qc.ca/en/deputes/index.html"
REPRESENT = "https://represent.opennorth.ca"
BC_API = "https://api.lims.leg.bc.ca/graphql"
BC_PAGE = "https://www.leg.bc.ca/members"
NL_JS = "https://www.assembly.nl.ca/js/members-index.js"
NL_PAGE = "https://www.assembly.nl.ca/Members/members.aspx"
# The House of Assembly's spelling -> the atlas's (Elections NL's file says 'aux').
NL_ALIAS = {"cartwrightlanseauclair": "cartwrightlanseauxclair"}
# Represent set -> (province, office, last general election, how it was checked). Add a set only after checking its
# members against that election (party standings, seat count): see the module's docstring.
TRUSTED = {
    "ontario-legislature": ("ON", "Member of Provincial Parliament", "2025-02-27",
                            "PC 78, NDP 26, Liberal 14 of 124 seats (PC won 80 in February 2025)"),
    "alberta-legislature": ("AB", "Member of the Legislative Assembly", "2023-05-29", "UCP 47, NDP 38"),
    "saskatchewan-legislature": ("SK", "Member of the Legislative Assembly", "2024-10-28",
                                 "government 33, opposition 26 (Saskatchewan Party 34, NDP 27 in October 2024)"),
    "manitoba-legislature": ("MB", "Member of the Legislative Assembly", "2023-10-03", "NDP 34, PC 19"),
    "new-brunswick-legislature": ("NB", "Member of the Legislative Assembly", "2024-10-21",
                                  "Liberal 31, PC 16, Green 2 (the October 2024 result)"),
    "nova-scotia-legislature": ("NS", "Member of the House of Assembly", "2024-11-26",
                                "PC 42, NDP 9, Liberal 3 (PC won 43 in November 2024)"),
    "pei-legislature": ("PE", "Member of the Legislative Assembly", "2023-04-03", "PC 19, Liberal 4, Green 3"),
    "northwest-territories-legislature": ("NT", "Member of the Legislative Assembly", "2023-11-14",
                                          "19 members, no parties"),
}
PROVINCE = {"Newfoundland and Labrador": "NL", "Prince Edward Island": "PE", "Nova Scotia": "NS",
            "New Brunswick": "NB", "Quebec": "QC", "Ontario": "ON", "Manitoba": "MB", "Saskatchewan": "SK",
            "Alberta": "AB", "British Columbia": "BC", "Yukon": "YT", "Northwest Territories": "NT", "Nunavut": "NU"}


def norm(name: str) -> str:
    """'Rivière-du-Loup—Témiscouata' and 'Riviere du Loup-Temiscouata' -> 'riviereduloupTemiscouata' (lower)."""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\bst(e?)\.\s*", lambda m: "sainte" if m.group(1) else "saint", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def districts(conn: sqlite3.Connection, level: str) -> dict[tuple[str, str], str]:
    """(province, normalized name) -> atlas id, for one level; also (province, code) for federal districts."""
    out = {}
    for gid, code, name, region in conn.execute("SELECT id, code, name, region FROM geographies WHERE level = ?",
                                                (level,)):
        for part in {name, *name.split(" / ")}:   # 'Moncton East / Moncton-Est': either language
            out[(region, norm(part))] = gid
        out[(region, "code:" + str(code))] = gid
    return out


def _row(**kw) -> dict:
    return {c: kw.get(c) or "" for c in COLS}


def hoc_rows(xml: bytes, feds: dict, represent: list[dict] | None, today: str) -> tuple[list[dict], list[str]]:
    """Members of Parliament from the House of Commons XML. Where the riding's name is not the atlas's (ridings
    renamed since the 2023 representation order), the district is found through Open North's MP list (`represent`:
    the same member's district code), then as the one atlas district in the province whose name starts the same."""
    by_person = {}
    for o in represent or []:
        code = (o.get("related", {}).get("boundary_url") or "").rstrip("/").split("/")[-1]
        if code.isdigit():
            by_person[norm(o["name"])] = code
    rows, problems = [], []
    for m in ET.fromstring(xml).findall("MemberOfParliament"):
        prov = PROVINCE.get(m.findtext("ConstituencyProvinceTerritoryName") or "")
        riding = m.findtext("ConstituencyName") or ""
        name = f"{m.findtext('PersonOfficialFirstName')} {m.findtext('PersonOfficialLastName')}".strip()
        gid = feds.get((prov, norm(riding))) or feds.get((prov, "code:" + by_person.get(norm(name), "")))
        if not gid:
            n = norm(riding)
            near = {g for (r, k), g in feds.items() if r == prov and not k.startswith("code:")
                    and (k.startswith(n) or n.startswith(k))}
            gid = near.pop() if len(near) == 1 else None
        if not gid:
            problems.append(f"MP {name}: no federal district named {riding!r} in {prov}")
            continue
        start = (m.findtext("FromDateTime") or "")[:10]
        pid = m.findtext("PersonId")
        slug = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", name).encode("ascii", "ignore")
                      .decode().lower()).strip("-")
        rows.append(_row(geo_id=gid, office="Member of Parliament", name=name, party=m.findtext("CaucusShortName"),
                         status="serving", term_start=start,
                         website=f"https://www.ourcommons.ca/Members/en/{slug}({pid})", source_url=HOC_PAGE,
                         checked=today, source_id="ca-house-of-commons-members"))
    return rows, problems


ASSNAT_ROW = re.compile(r'<a href="(/en/deputes/[a-z0-9-]+-\d+/index\.html)">([^<]+)</a>\s*</td>\s*<td>\s*([^<]+?)'
                        r'\s*</td>\s*<td>\s*([^<]+?)\s*</td>')


def assnat_rows(page: str, peds: dict, today: str) -> tuple[list[dict], list[str]]:
    """Members of Quebec's National Assembly from its list of members ('Last, First' names)."""
    rows, problems = [], []
    for url, name, riding, party in ASSNAT_ROW.findall(page):
        name, riding, party = (html.unescape(x).replace("\xa0", " ").strip() for x in (name, riding, party))
        last, _, first = name.partition(",")
        name = f"{first.strip()} {last.strip()}".strip()
        gid = peds.get(("QC", norm(riding)))
        if not gid:
            problems.append(f"MNA {name}: no Quebec district named {riding!r}")
            continue
        rows.append(_row(geo_id=gid, office="Member of the National Assembly", name=name, party=party,
                         status="serving", website="https://www.assnat.qc.ca" + url, source_url=ASSNAT,
                         checked=today, source_id="ca-assnat-members"))
    return rows, problems


def _bc_post(query: str) -> dict:
    import urllib.request
    from .common import UA
    req = urllib.request.Request(BC_API, data=json.dumps({"query": query}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())["data"]


def bc_fetch() -> list[dict]:
    """Active members of the newest Parliament in the BC Legislative Assembly's database."""
    parl = _bc_post("{ allParliaments(orderBy: NUMBER_DESC, first: 1) { nodes { id number } } }")
    pid = parl["allParliaments"]["nodes"][0]["id"]
    return _bc_post("{ allMemberParliaments(condition: {parliamentId: %d, active: true}) { nodes { isHonourable "
                    "legislativeEmail officePhone memberByMemberId { firstName lastName } partyByPartyId { name } "
                    "constituencyByConstituencyId { name } } } }" % pid)["allMemberParliaments"]["nodes"]


def bc_rows(nodes: list[dict], peds: dict, today: str) -> tuple[list[dict], list[str]]:
    rows, problems = [], []
    for n in nodes:
        m, riding = n["memberByMemberId"], (n["constituencyByConstituencyId"] or {}).get("name", "")
        name = f"{m['firstName']} {m['lastName']}".strip()
        gid = peds.get(("BC", norm(riding)))
        if not gid:
            problems.append(f"BC MLA {name}: no BC district named {riding!r}")
            continue
        rows.append(_row(geo_id=gid, office="Member of the Legislative Assembly", name=name,
                         party=(n["partyByPartyId"] or {}).get("name", ""), status="serving", website=BC_PAGE,
                         contact_url=_mailto(n.get("legislativeEmail")), phone=n.get("officePhone") or "",
                         source_url=BC_PAGE, checked=today, source_id="bc-legislature-members"))
    if len(rows) != 93:
        problems.append(f"BC: {len(rows)} members matched, expected 93")
    return rows, problems


NL_ROW = re.compile(r"""name:\s*'<a href="([^"]+)">([^<]+)</a>',\s*district:\s*'((?:[^'\\]|\\.)*)',\s*"""
                    r"""party:\s*'((?:[^'\\]|\\.)*)',\s*phone:\s*'([^']*)',\s*email:\s*'(?:<a href="mailto:([^"]+)")?""")


def nl_rows(js: str, peds: dict, today: str) -> tuple[list[dict], list[str]]:
    """Members of the Newfoundland and Labrador House of Assembly from the list its members page loads."""
    rows, problems = [], []
    for url, name, riding, party, phone, email in NL_ROW.findall(js):
        riding, party = (x.replace("\\'", "'") for x in (riding, party))
        last, _, first = html.unescape(name).replace("\\'", "'").partition(",")
        name = f"{first.strip()} {last.strip()}".strip()
        key = norm(riding)
        gid = peds.get(("NL", NL_ALIAS.get(key, key)))
        if not gid:
            problems.append(f"NL MHA {name}: no NL district named {riding!r}")
            continue
        rows.append(_row(geo_id=gid, office="Member of the House of Assembly", name=name, party=party,
                         status="serving", website="https://www.assembly.nl.ca" + url, contact_url=_mailto(email),
                         phone=phone, source_url=NL_PAGE, checked=today, source_id="nl-assembly-members"))
    if len(rows) != 40:
        problems.append(f"NL: {len(rows)} members matched, expected 40")
    return rows, problems


FREE_MAIL = {"gmail.com", "hotmail.com", "yahoo.com", "outlook.com"}


def _mailto(email):
    """A member's office address. Personal free-mail addresses are left out: the public copy of this repo refuses them,
    and the member's phone and website still reach them."""
    if not email or email.lower().rpartition("@")[2] in FREE_MAIL:
        return ""
    return f"mailto:{email}"


def represent_rows(slug: str, objects: list[dict], peds: dict, checked: str) -> tuple[list[dict], list[str]]:
    """Members of one TRUSTED legislature from Open North's copy."""
    prov, office, _, _ = TRUSTED[slug]
    rows, problems = [], []
    for o in objects:
        gid = peds.get((prov, norm(o["district_name"])))
        if not gid:
            problems.append(f"{prov} {o['name']}: no district named {o['district_name']!r}")
            continue
        phone = next((x.get("tel") for x in o.get("offices") or [] if x.get("tel")), None)
        rows.append(_row(geo_id=gid, office=office, name=o["name"], party=o.get("party_name"), status="serving",
                         website=o.get("url") or o.get("personal_url"), phone=phone,
                         contact_url=_mailto(o.get("email")),
                         source_url=o.get("source_url"), checked=checked, source_id="opennorth-represent"))
    return rows, problems


def _get(url: str, name: str) -> bytes:
    from .common import fetch
    data = fetch(url, cache_name="canada_" + name, max_age_days=1)
    if not data:
        raise RuntimeError(f"{url} returned nothing")
    return data


def build(conn: sqlite3.Connection, out: Path = OUT) -> tuple[int, list[str]]:
    today = date.today().isoformat()
    feds = districts(conn, "federal_electoral_district")
    peds = districts(conn, "provincial_electoral_district")
    rep = lambda slug: json.loads(_get(f"{REPRESENT}/representatives/{slug}/?limit=1000", slug + ".json"))
    rows, problems = hoc_rows(_get(HOC_XML, "hoc.xml"), feds, rep("house-of-commons")["objects"], today)
    r, p = assnat_rows(_get(ASSNAT, "assnat.html").decode("utf-8", "replace"), peds, today)
    rows += r
    problems += p
    r, p = bc_rows(bc_fetch(), peds, today)
    rows += r
    problems += p
    r, p = nl_rows(_get(NL_JS, "nl-members.js").decode("utf-8-sig", "replace"), peds, today)
    rows += r
    problems += p
    for slug in TRUSTED:
        r, p = represent_rows(slug, rep(slug)["objects"], peds, today)
        rows += r
        problems += p
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, lineterminator="\n")
        w.writeheader()
        w.writerows(sorted(rows, key=lambda x: (x["geo_id"], x["office"], x["name"])))
    return len(rows), problems


if __name__ == "__main__":
    n, problems = build(sqlite3.connect(sys.argv[1]))
    print(f"{n} officials written to {OUT}")
    for p in problems:
        print("  " + p)
