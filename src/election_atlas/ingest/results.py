"""Election results, loaded into their own file beside the atlas (never into the atlas itself).

  uv run python -m election_atlas.ingest.results county                      # county presidential returns, 2000-2024
  uv run python -m election_atlas.ingest.results precincts --states GA,TX    # 2024 precinct returns onto 2026 districts
  uv run python -m election_atlas.ingest.results precincts --states STATEWIDE  # the 35 states with a statewide precinct file
  uv run python -m election_atlas.ingest.results report                      # what is in the file

Options: `--atlas PATH` (the atlas to match against, read as a frozen file and never written; default `ATLAS_DB`),
`--out PATH` (default `ATLAS_RESULTS_DB`, else data/atlas.results.db).

Sources, both from the MIT Election Data and Science Lab on Harvard Dataverse, both CC0 1.0:
  county     doi:10.7910/DVN/VOQCHQ `countypres_2000-2024.tab`. Dataverse asks for a guestbook entry before it serves
             this file, so it is NOT downloaded here: a person saves it to data/cache/medsl/ and this reads it. With no
             file there, `county` does nothing.
  precincts  doi:10.7910/DVN/NYTPDU, one file per state, fetched on request for the states named.

What `precincts` does for one state:
  1. Sum the file's presidential rows to precincts (county FIPS + precinct label), counties and the state.
  2. Match each precinct label to an atlas precinct in the same county (match_county): the state's own code first
     (RULES: one short rule per state saying which code or name the returns use), then the atlas code or name,
     then both sides normalised (case, punctuation, leading zeros), then the state's other spellings of a label,
     then a name that is the other cut short, then the only precinct of a one-precinct county. A key that points
     at two precincts is not used, and nothing is matched on a similarity score. Matching is by code or name
     only: a precinct redrawn since 2024 under the same code carries its old votes.
  3. Labels with no geography (absentee, early-vote sites, provisional) are `countywide`: their votes are spread over
     the county's matched precincts, each party in proportion to that party's matched votes. Labels that look like
     real precincts but did not match are `unmatched` and spread the same way, but counted as estimated.
  4. If unmatched votes are over 5% of the state's, the state FAILS and nothing but the reason is stored; so does
     a state whose file does not add up to the certified statewide result (a `defect` in its rule). Otherwise
     precinct, county, state and 2026 district rows are stored, each with its matched / allocated / estimated shares;
     a district with more than 5% estimated votes is withheld, and so is a precinct or district with more than 60%
     of its votes allocated (where a file splits votes by mode, allocation_test measures what that rule costs).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator

from election_atlas import results as R
from election_atlas.db import DB_PATH, ROOT, now

MEDSL_DIR = ROOT / "data" / "cache" / "medsl"
COUNTY_FILE = MEDSL_DIR / "countypres_2000-2024.tab"
UA = "boundary-atlas/0.1 (+https://boundarymcp.com/)"
WHOLE_COUNTY = 0.9995        # a county counts as wholly inside a district when this share of its residents is
ALLOCATED_LIMIT = 0.60       # a precinct or district with more of its votes than this allocated from countywide
                             # ballots is withheld: allocation_test measured errors of several points there
UNPLACED_LIMIT = 0.10        # a district is withheld when the unmatched votes of the counties it draws on exceed this
UNPLACED_CAUTION = 0.02      # share of its total (any of them could be its own); above this one it carries a caution
PASS_SHARE = 0.95            # a state (and each district) is stored only when at most 5% of its votes are estimated
OFFICE = "president"
DISTRICT_LEVELS = R.DISTRICT_LEVELS
LICENSE = ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/")
PUBLISHER = "MIT Election Data and Science Lab"

# Dataverse file ids of doi:10.7910/DVN/NYTPDU version 1.0 (2024 precinct returns), read from its public file list.
PRECINCT_FILES = {
    "AK": (13731163, "tab"), "AL": (13731172, "tab"), "AR": (13731179, "tab"), "AZ": (13731136, "csv"),
    "CA": (13731130, "csv"), "CO": (13731171, "tab"), "CT": (13731178, "tab"), "DC": (13731137, "tab"),
    "DE": (13731141, "tab"), "FL": (13731132, "tab"), "GA": (13731164, "tab"), "HI": (13731168, "tab"),
    "IA": (13731166, "tab"), "ID": (13731146, "tab"), "IL": (13731173, "csv"), "IN": (13731143, "tab"),
    "KS": (13731162, "tab"), "KY": (13731142, "tab"), "LA": (13731147, "tab"), "MA": (13731133, "tab"),
    "MD": (13731175, "tab"), "ME": (13731129, "tab"), "MI": (13731148, "tab"), "MN": (13731176, "tab"),
    "MO": (13731155, "tab"), "MS": (13731131, "tab"), "MT": (13731134, "tab"), "NC": (13731149, "csv"),
    "ND": (13731151, "tab"), "NE": (13731145, "tab"), "NH": (13731152, "tab"), "NJ": (13731174, "tab"),
    "NM": (13731177, "tab"), "NV": (13731154, "tab"), "NY": (13731135, "csv"), "OH": (13731161, "csv"),
    "OK": (13731165, "tab"), "OR": (13731150, "tab"), "PA": (13731153, "tab"), "RI": (13731139, "tab"),
    "SC": (13731158, "tab"), "SD": (13731169, "tab"), "TN": (13731160, "tab"), "TX": (13731167, "tab"),
    "UT": (13731170, "tab"), "VA": (13731156, "tab"), "VT": (13731144, "tab"), "WA": (13731157, "tab"),
    "WI": (13731159, "tab"), "WV": (13731138, "tab"), "WY": (13731140, "tab"),
}

# ---------- one rule per state: which code or name of the atlas precinct the returns label carries ----------

@dataclass(frozen=True)
class Rule:
    """How one state's returns name a precinct. Everything not said here is the same for every state (match_county).

    what        the rule in a sentence; stored with the state's match report
    codes       atlas precinct {'code', 'name', 'extra'} -> the keys the returns use for it
    spell       other spellings of a returns label to try against `codes` once the label itself found nothing
                (compared after norm()); one label to one precinct, and two labels that land on one precinct both
                stay unmatched
    parts       spellings under which a label is one piece of a precinct (compared exactly, ignoring case); the
                pieces add up to it
    parts_join  a piece may join a precinct that another label has already matched (the precinct's own row plus its
                mail or vote-centre rows); without it only precincts nothing else matched take pieces
    countywide  labels with no geography that the general list (COUNTYWIDE) does not know
    repeat_of   for a file that lists a precinct twice: label -> the other label it repeats. The label is dropped
                only when that other label is in the same county with exactly the same votes
    defect      why this state's file cannot be used at all, found by checking its statewide sum against the
                certified result (see STATE_TOTAL_LIMIT). The state is measured and reported, and nothing is stored
    pool        for returns that pool early and mail votes over an area that is not a county:
                (label -> area or None, atlas precinct -> area). The pooled votes are spread over that area's
                matched precincts. Such a state gets no county rows: its county sums would leave the pools out."""
    what: str
    codes: Callable[[dict], list] | None = None
    spell: Callable[[str], list] | None = None
    parts: Callable[[str], list] | None = None
    parts_join: bool = False
    countywide: Callable[[str], bool] | None = None
    repeat_of: Callable[[str], str | None] | None = None
    defect: str | None = None
    pool: tuple[Callable[[str], str | None], Callable[[dict], str | None]] | None = None


def _x(p: dict, *keys: str) -> list:
    """Values of the named source attributes of an atlas precinct."""
    return [p["extra"].get(k) for k in keys]


def _bare(lab: str) -> str:
    """A label without a leading 'Precinct' / 'Pct' / 'Prec' word: 'PCT 057' -> '057'."""
    return re.sub(r"^\s*(PRECINCT|PCT|PREC)\b[\s.:#-]*", "", lab.strip(), flags=re.I)


def _tok(lab: str) -> list[str]:
    return str(lab).strip().split()


def _whole(v) -> int | None:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _mi_key(juris: str, precinct, ward) -> str | None:
    """Michigan: 'ALLEN PARK CITY|1|0' from a jurisdiction, a precinct number and a ward number."""
    j = re.sub(r"\bCHARTER\b", " ", str(juris).upper())
    j = " ".join(re.sub(r"[^A-Z0-9]+", " ", j).split())
    pn, wn = _whole(precinct), _whole(ward)
    return f"{j}|{pn}|{wn}" if j and pn is not None and wn is not None else None


def _mi_codes(p: dict) -> list:
    e = p["extra"]
    long, j = str(e.get("PrecinctLongName") or ""), str(e.get("JurisdictionName") or "")
    if re.match(r"(?i)\s*city of\b", long) and not re.search(r"(?i)\bcity$", j):
        j += " City"
    # the second key leaves the ward out: Detroit's returns say 'Ward 0' where the map has a council district
    return [_mi_key(j, e.get("Precinct"), e.get("Ward")), (_mi_key(j, e.get("Precinct"), 0) or "")[:-2] or None]


def _mi_label(lab: str) -> list:
    m = re.match(r"(?i)^(.*?)\s+(\d+)\s+Ward\s+(\d+)$", lab.strip())
    return [_mi_key(m[1], m[2], m[3])] + ([_mi_key(m[1], m[2], 0)[:-2]] if m[3] == "0" else []) if m else []


def _ma_label(lab: str) -> list:
    m = re.match(r"(?i)^(.*)_ward(\d+)_precinct(\w+)$", lab.strip())
    if not m:
        return []
    return [f"{m[1]}|{m[3]}" if m[2] == "0" else f"{m[1]}|{m[2]}-{m[3]}"]


def _md_label(lab: str) -> list:
    m = re.match(r"^(\d+)-(\d+)$", lab.strip())
    if not m:
        return []
    return [f"{int(m[1]):02d}-{int(m[2]):03d}"] + ([str(int(m[1]))] if int(m[2]) == 0 else [])


def _la_label(lab: str) -> list:
    """Louisiana 'ward precinct': '02 028' is 2-28, '00 151' is 151, '00 01-12' is 1-12."""
    t = _tok(lab)
    if len(t) < 2 or not t[0].isdigit():
        return []
    rest = "".join(t[1:])
    if int(t[0]) == 0:
        m = re.fullmatch(r"([A-Z]{1,2})0*(\d+)", rest.upper())      # Jefferson: 'K014' is Kenner's 14-K
        return [rest] + ([f"{m[2]}-{m[1]}"] if m else [])
    # some parishes repeat the ward inside the precinct number ('03 3040' is 3040), so it also stands alone
    return [f"{int(t[0])}-{rest}", f"{int(t[0])}-{rest.lstrip('0')}", rest]


def _la_parts(lab: str) -> list:
    """A Louisiana precinct split for the count: by letter ('01 002 A'), by number ('02 21D -1') or by voters'
    surnames ('00 N24 AK', '00 N24 LZ'). The whole precinct's spellings, without the split."""
    whole = re.sub(r"\s+(-\d+|[A-Z]{2}|[A-Z]-[A-Z])$", "", lab.strip().upper())
    out = [v for v in _la_label(whole)] if whole != lab.strip().upper() else []
    return out + [re.sub(r"[A-Z]$", "", v) for v in _la_label(lab.strip().upper()) if re.search(r"\d[A-Z]$", v)]


def _id_label(lab: str) -> list:
    m = re.match(r"^#?\s*(\d+)\s*[- ]\s*(\D.*)$", lab.strip())
    return [_bare(lab)] + ([f"{m[2]} {m[1]}", m[2]] if m else [])


def _ny_label(lab: str) -> list:
    """New York City 'ED/AD': '001/50' is election district 1 of assembly district 50, which the map calls '50001'."""
    m = re.match(r"^(\d{1,3})/(\d{2})$", lab.strip())
    if m:
        return [f"{m[2]}{int(m[1]):03d}"]
    return [re.sub(r"(?i)^(town|city|village) of\s+", "", lab.strip())]


RULES: dict[str, Rule] = {
    "AK": Rule(
        "The Division of Elections' district-precinct number that starts the precinct name ('09-105 Girdwood'); the "
        "returns write it '009-105'. Absentee, early and question ballots are reported by house district "
        "('District 9 - Absentee'), not by precinct or borough, and are spread over that district's precincts.",
        codes=lambda p: _tok(p["extra"].get("Precinct_N") or p["name"])[:1],
        pool=(lambda lab: (lambda m: str(int(m[1])) if m else None)(re.match(r"(?i)^District (\d+)\b", lab.strip())),
              lambda p: (lambda n: None if n is None else str(n))(_whole(p["extra"].get("HouseDistr"))))),
    "AR": Rule(
        "The county's precinct name as the Secretary of State's map carries it (precinct); some counties put "
        "'Precinct' or 'PCT' in front of a number.",
        codes=lambda p: _x(p, "precinct", "precinct_code_1"), spell=lambda lab: [_bare(lab)]),
    "CA": Rule(
        "The Statewide Database's precinct number (SRPREC). A label with an added 'A' is the same precinct's "
        "vote-by-mail ballots; the two add up to it.",
        codes=lambda p: _x(p, "SRPREC"),
        parts=lambda lab: [lab.strip()[:-1]] if lab.strip().upper().endswith("A") else [], parts_join=True),
    "DC": Rule("The Board of Elections' precinct number ('Precinct 17' is '17').",
               codes=lambda p: [re.sub(r"(?i)^precinct\s+", "", str(p["name"]))]),
    "DE": Rule("The election district number (RDED, '03-11').", codes=lambda p: _x(p, "RDED")),
    "GA": Rule(
        "Counties report under the precinct's id (PRECINCT_I), its name (PRECINCT_N), or both together ('001 Harbins A').",
        codes=lambda p: [*_x(p, "PRECINCT_I", "PRECINCT_N"),
                         f"{p['extra']['PRECINCT_I']} {p['extra']['PRECINCT_N']}"
                         if p["extra"].get("PRECINCT_I") and p["extra"].get("PRECINCT_N") else None]),
    "HI": Rule(
        "The district-precinct number (dp, '41-01'). A label ending 'VSC' is the same precinct's ballots cast at a "
        "voter service centre; the two add up to it.",
        codes=lambda p: _x(p, "dp"),
        parts=lambda lab: [re.sub(r"(?i)\s+VSC$", "", lab.strip())] if re.search(r"(?i)\sVSC$", lab.strip()) else [],
        parts_join=True),
    "IA": Rule(
        "The precinct's official name (PctNameOfficial, Label); some counties' maps put a number before the name "
        "that the returns leave off ('071 Des Moines 71' is 'DES MOINES 71').",
        codes=lambda p: [*_x(p, "PctNameOfficial", "Label"),
                         re.sub(r"^\d+\s+(?=\S)", "", str(p["extra"].get("PctNameOfficial") or ""))]),
    "ID": Rule(
        "The county's precinct number or name (CNTY_PR_ID, PCNCT_NME); some counties write 'Precinct' before it, or "
        "the number before the name ('37 Pocatello' for 'Pocatello 037', '#2 Burton' for 'Burton').",
        codes=lambda p: _x(p, "CNTY_PR_ID", "PCNCT_NME"), spell=_id_label),
    "IN": Rule(
        "The precinct name in the Election Division's file (p26); some counties put the precinct's number before "
        "the name ('0067 GREEN 3', '1229-Washington 29'). St. Joseph County's precincts are in the file twice "
        "with the same votes; the second copy is dropped.",
        codes=lambda p: _x(p, "p26"),
        spell=lambda lab: [re.sub(r"^\d+\s*[- ]\s*(?=\S)", "", lab.strip())] if re.match(r"^\d+\s*[- ]", lab.strip()) else [],
        # St. Joseph County is in the file twice: '110004' and again as 'PENN TWP 4 110004', vote for vote
        repeat_of=lambda lab: (lambda t: t[-1] if len(t) > 1 and re.fullmatch(r"\d{6}", t[-1]) else None)(_tok(lab)),
        defect="The file does not add up to Indiana's certified result and no rule mends it. With St. Joseph County's "
               "repeated rows dropped it is still about 2% over the certified Republican vote and 0.7% over the "
               "Democratic one. Hendricks County's rows sum to more votes than it has adult citizens, with no column "
               "that repeats another, and Monroe County has 26 of its 83 precincts and about a quarter of the votes "
               "its size implies, so votes are both doubled and missing."),
    "KS": Rule("The precinct name in the Legislative Research Department's file (VTD_2022_N).",
               codes=lambda p: _x(p, "VTD_2022_N")),
    "KY": Rule("The State Board of Elections' precinct code (PrecinctCode, 'A101').",
               codes=lambda p: _x(p, "PrecinctCode")),
    "LA": Rule(
        "The parish precinct as ward and precinct ('02 028' is 2-28; ward '00' means the precinct stands alone; "
        "Jefferson's 'K014' is 14-K); a precinct the parish splits for the count, by letter ('01 002 A'), number "
        "('02 21D -1') or surname ('N24 AK', 'N24 LZ'), adds up to the whole one on the map.",
        codes=lambda p: _x(p, "VTD", "NAME20"), spell=_la_label, parts=_la_parts,
        defect="The file holds about half of Louisiana's certified presidential vote: election-day votes only, with "
               "the early and absentee votes missing. Sums from it would be wrong everywhere."),
    "MA": Rule(
        "Town, ward and precinct ('BOSTON_ward1_precinct3' is Boston 1-3; ward 0 means the town has no wards). A "
        "sub-precinct ('precinct6A') adds up with its precinct.",
        codes=lambda p: [f"{p['extra'].get('TOWN')}|{p['extra'].get('WP_DISTRIC')}"] if p["extra"].get("TOWN") else [],
        spell=_ma_label,
        parts=lambda lab: [re.sub(r"[A-Z]$", "", v) for v in _ma_label(lab.strip().upper()) if re.search(r"\d[A-Z]$", v)],
        parts_join=True),
    "MD": Rule("The State Board's district-precinct number (LABEL, '01-021'; the returns write '001-021').",
               codes=lambda p: _x(p, "LABEL"), spell=_md_label),
    "MI": Rule(
        "Jurisdiction, precinct number and ward ('ALLEN PARK CITY 1 Ward 0'), built from the Bureau of Elections' "
        "JurisdictionName, Precinct and Ward. A Detroit-style absent voter counting board ('Ward 0CB') has no "
        "precinct and is spread over its own city's precincts.",
        codes=_mi_codes, spell=_mi_label,
        countywide=lambda lab: bool(re.search(r"(?i)\bWard\s+\d+\s*CB$|Statistical Adjustments", lab)),
        pool=(lambda lab: (lambda m: _mi_key(m[1], 0, 0).split("|")[0] if m else None)(
                  re.match(r"(?i)^(.*?)\s+\d+\s+Ward\s+\d+\s*CB$", lab.strip())),
              lambda p: (lambda k: k.split("|")[0] if k else None)(_mi_codes(p)[0]))),
    "MN": Rule("The Secretary of State's precinct code within the county (PCTCODE, '0250').",
               codes=lambda p: _x(p, "PCTCODE")),
    "MT": Rule("The Secretary of State's precinct name (SOSPRECINC / NAME); 'PRECINCT 9' is also 'PCT 09' or '9'.",
               codes=lambda p: [*_x(p, "SOSPRECINC", "NAME"), _bare(str(p["extra"].get("NAME") or ""))],
               spell=lambda lab: [_bare(lab)]),
    "NC": Rule("The State Board's precinct code (prec_id).", codes=lambda p: _x(p, "prec_id")),
    "ND": Rule("The Secretary of State's six-digit precinct number (Precinct).", codes=lambda p: _x(p, "Precinct")),
    "NH": Rule("The town or city ward ('Colebrook- entire' is 'COLEBROOK'; 'Dover Ward 3').",
               codes=lambda p: [re.sub(r"(?i)\s*-\s*entire$", "", str(p["extra"].get("DISTRICT") or p["name"]))]),
    "NM": Rule("The precinct number within the county (VTD_NUM); the returns write 'PCT 057' or 'PRECINCT 057'. "
               "The file is short of votes for the minor candidates, so 'other' and 'total' run about 1.5% under "
               "the certified statewide count; the Democratic and Republican sums agree with it.",
               codes=lambda p: _x(p, "VTD_NUM"), spell=lambda lab: [_bare(lab)]),
    "NV": Rule(
        "The county's precinct number (LABEL, or the part of PPartName before the dot when the precinct has one "
        "part); Washoe writes its area before the number ('SPARKS 7407').",
        codes=lambda p: [p["extra"].get("LABEL"), str(p["extra"].get("PPartName") or "").split(".")[0]],
        spell=lambda lab: _tok(lab)[-1:] if len(_tok(lab)) > 1 and _tok(lab)[-1].isdigit() else []),
    "NY": Rule(
        "The election district name. New York City's returns give 'ED/AD' ('001/50'), which the map writes '50001'; "
        "elsewhere counties write 'Town of X 12' for the map's 'X ED 12'.",
        codes=lambda p: [p["extra"].get("Election_District"),
                         re.sub(r"(?i)\s+ED\s+(?=\d)", " ", str(p["extra"].get("Election_District") or ""))],
        spell=_ny_label),
    "OK": Rule("The State Election Board's six-digit precinct number (PCT_CEB). A number ending '9999' is a county's "
               "absentee and early votes together, with no precinct (Oklahoma and Tulsa counties).",
               codes=lambda p: _x(p, "PCT_CEB"), countywide=lambda lab: lab.strip().endswith("9999")),
    "RI": Rule("The four-digit precinct number (DISTRICT) that ends the label ('CRANSTON 0707'). 'PRESIDENTIAL' "
               "lines are presidential-only ballots with no precinct.",
               codes=lambda p: _x(p, "DISTRICT"),
               spell=lambda lab: _tok(lab)[-1:] if re.fullmatch(r"\d{4}", (_tok(lab) or [""])[-1]) else [],
               countywide=lambda lab: bool(re.search(r"(?i)\bPRESIDENTIAL\b", lab))),
    "SC": Rule("The statutory precinct name (PName).", codes=lambda p: _x(p, "PName")),
    "TN": Rule("The precinct name or number on the Comptroller's map (NEWVOTINGPRECINCT); some counties write a "
               "four-digit number as 'district-precinct' ('01-10' is '0110').",
               codes=lambda p: _x(p, "NEWVOTINGPRECINCT"),
               spell=lambda lab: [lab.strip().replace("-", "")] if re.fullmatch(r"\d{2}-\d{2}", lab.strip()) else []),
    "TX": Rule(
        "The Legislative Council's county number + precinct ('101' + '0130' -> '1010130'); a precinct in several "
        "pieces is reported as parts 'A', 'B', ... ('791148A' is part of 1148), which add up to it when the atlas "
        "has the whole precinct and not the part.",
        codes=lambda p: [f"{p['extra']['cntykey']}{p['extra']['PREC']}"]
        if p["extra"].get("cntykey") is not None and p["extra"].get("PREC") else [],
        parts=lambda lab: [re.sub(r"[A-Z]+$", "", lab.strip().upper())] if re.search(r"\d[A-Z]+$", lab.strip().upper()) else []),
    "UT": Rule("The county clerk's precinct code (PrecinctID without the county number, or AliasName).",
               codes=lambda p: [p["extra"].get("AliasName"), re.sub(r"^\d{2}", "", str(p["extra"].get("PrecinctID") or ""))]),
    "VA": Rule("The Department of Elections' precinct number (PrcnctNum) that starts the label ('332 - COATES').",
               codes=lambda p: _x(p, "PrcnctNum"),
               spell=lambda lab: _tok(lab)[:1] if re.match(r"^\d+\s*-", lab.strip()) else []),
    "VT": Rule("The town (TOWN), where the town is one polling area.", codes=lambda p: _x(p, "TOWN")),
    "WA": Rule("The county's precinct number or name (PrecinctNu, PrecinctNa).",
               codes=lambda p: _x(p, "PrecinctNu", "PrecinctNa")),
    "WI": Rule("The ward label (LABEL). The returns are by reporting unit, which is often several wards together.",
               codes=lambda p: _x(p, "LABEL")),
    "WV": Rule("The county's precinct number (SHORTNAME; the part of Precinct_I after the county name).",
               codes=lambda p: [p["extra"].get("SHORTNAME"), str(p["extra"].get("Precinct_I") or "").split("_", 1)[-1]]),
}
# Districts whose computed figure was checked against the figure the state itself publishes and found more than 2%
# off on the Democratic or the Republican votes. They are withheld by name rather than stored wrong. The official
# figures are not kept here; each entry says where they were read.
OFFICIAL_CHECK_LIMIT = 0.02
KNOWN_WRONG: dict[str, str] = {
    # North Carolina General Assembly, StatPack for SL 2025-95 (the congressional plan used in 2026), "2024 Election
    # Contest Report - US President", built from the State Board's precinct-sorted file. These four draw 13-29% of
    # their votes from countywide early-voting pools, and spreading those by rule put them 2.9% to 5.4% off.
    "us:congressional_district:3706": "North Carolina General Assembly StatPack for SL 2025-95",
    "us:congressional_district:3708": "North Carolina General Assembly StatPack for SL 2025-95",
    "us:congressional_district:3709": "North Carolina General Assembly StatPack for SL 2025-95",
    "us:congressional_district:3713": "North Carolina General Assembly StatPack for SL 2025-95",
    # Delaware Department of Elections, "2024 General Election Report" (official results), President by
    # Representative District. Election districts 02-27 and 41-16 voted in 2024 but are not on the precinct map, so
    # their votes were spread over the county: district 2 came out 7.9% low for Harris, district 41 2.8% low.
    "us:state_house_district:10002": "Delaware Department of Elections, 2024 General Election Report",
    "us:state_house_district:10041": "Delaware Department of Elections, 2024 General Election Report",
}
# A state's file is used only when its statewide Democratic and Republican sums are each within this share of the
# certified totals. That check is made by a person against the official figures (which are not stored here); a file
# that fails it carries a `defect` in its rule.
STATE_TOTAL_LIMIT = 0.005
# States whose atlas precincts are one official statewide file (the others are county files and 2020 Census voting
# districts mixed, which the returns' labels do not line up with: see Pennsylvania's report).
STATEWIDE = ("AK", "AR", "CA", "DC", "DE", "GA", "HI", "IA", "ID", "IN", "KS", "KY", "LA", "MA", "MD", "MI", "MN", "MT",
             "NC", "ND", "NH", "NM", "NV", "NY", "OK", "RI", "SC", "TN", "TX", "UT", "VA", "VT", "WA", "WI", "WV")
NO_RULE = Rule("No state rule: the atlas precinct's own code or name.")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, publisher TEXT NOT NULL, url TEXT NOT NULL, license TEXT NOT NULL,
    license_url TEXT, attribution TEXT, vintage TEXT NOT NULL, fetched_at TEXT, content_sha256 TEXT,
    row_count INTEGER, notes TEXT
);
-- One row per geography, election year, office and basis. Sign convention: positive is Democratic.
CREATE TABLE IF NOT EXISTS results (
    geo_id               TEXT NOT NULL,      -- the atlas id: 'us:county:37183', 'us:congressional_district:3701', ...
    level                TEXT NOT NULL,
    region               TEXT,               -- USPS state
    year                 INTEGER NOT NULL,
    office               TEXT NOT NULL,      -- 'president'
    dem                  REAL,
    rep                  REAL,
    other                REAL,
    total                REAL,               -- all votes for the office; the stand-in for ballots cast
    two_party_dem_share  REAL,               -- dem / (dem + rep)
    margin               REAL,               -- (dem - rep) / total, points
    lean                 REAL,               -- two-party share minus the nation's that year, points
    lean_vs_state        REAL,               -- two-party share minus the state's (computed rows)
    swing                REAL,               -- margin minus the margin four years earlier, points
    basis                TEXT NOT NULL,      -- 'reported' | 'computed_from_precincts'
    matched_vote_share   REAL,               -- computed rows: votes from matched precincts / total
    allocated_vote_share REAL,               -- computed rows: countywide votes spread across precincts / total
    estimated_vote_share REAL,               -- computed rows: unmatched precincts' votes placed by a weaker rule / total
    max_unplaced_vote_share REAL,            -- districts: unmatched votes of every county it draws on / its total
    ballots_cast         INTEGER,            -- only where the source carries it (DC), for precincts, counties, states
    registered_voters    INTEGER,            -- only where the source carries it (CA, DC), same levels
    source_id            TEXT NOT NULL REFERENCES sources(id),
    note                 TEXT,
    updated_at           TEXT NOT NULL,
    PRIMARY KEY (geo_id, year, office, basis)
);
CREATE INDEX IF NOT EXISTS ix_results_region ON results(region, level, year);
CREATE TABLE IF NOT EXISTS national (
    year INTEGER NOT NULL, office TEXT NOT NULL, dem REAL, rep REAL, other REAL, total REAL,
    two_party_dem_share REAL, source_id TEXT NOT NULL, PRIMARY KEY (year, office)
);
-- County-file rows that have no county in the atlas (kept so state totals still add up), and why.
CREATE TABLE IF NOT EXISTS county_unmatched (
    year INTEGER NOT NULL, region TEXT, county_fips TEXT, county_name TEXT, dem REAL, rep REAL, other REAL,
    total REAL, reason TEXT NOT NULL
);
-- One row per state whose precinct returns were tried: the measured match, and whether anything was stored.
CREATE TABLE IF NOT EXISTS coverage (
    region TEXT NOT NULL, year INTEGER NOT NULL, office TEXT NOT NULL, passed INTEGER NOT NULL, report TEXT NOT NULL,
    updated_at TEXT NOT NULL, PRIMARY KEY (region, year, office)
);
-- For states that passed: the precinct labels that were not matched, and what was done with their votes.
CREATE TABLE IF NOT EXISTS precinct_unmatched (
    region TEXT NOT NULL, year INTEGER NOT NULL, county_fips TEXT, county_name TEXT, precinct TEXT,
    kind TEXT NOT NULL,                      -- 'countywide' (no geography) | 'unmatched' (a precinct we could not place)
    dem REAL, rep REAL, other REAL
);
-- Precincts and districts of a state that passed whose own figure is too weak to store, and why.
CREATE TABLE IF NOT EXISTS withheld (
    geo_id TEXT NOT NULL, level TEXT NOT NULL, region TEXT NOT NULL, year INTEGER NOT NULL,
    reason TEXT NOT NULL,                    -- 'unmatched' (over 5% of votes estimated) | 'allocated' (over 60% allocated)
                                             -- | 'unplaced' (max_unplaced_vote_share over 10%)
                                             -- | 'official_check' (over 2% off the state's own published figure)
    allocated_vote_share REAL, estimated_vote_share REAL, max_unplaced_vote_share REAL, source TEXT,
    PRIMARY KEY (geo_id, year)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


# ---------- files ----------

def open_out(path: Path | str) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table, col, kind in (("results", "max_unplaced_vote_share", "REAL"), ("withheld", "max_unplaced_vote_share", "REAL"),
                             ("withheld", "source", "TEXT")):      # a data file made before these columns existed
        if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    return conn


def open_atlas(path: Path | str) -> sqlite3.Connection:
    """The atlas, strictly read-only: `immutable` keeps SQLite from touching even its -shm file."""
    conn = sqlite3.connect(f"file:{Path(path)}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def precinct_path(usps: str) -> Path:
    return MEDSL_DIR / f"2024-{usps.lower()}-precinct-general.{PRECINCT_FILES[usps][1]}"


def download_precinct_file(usps: str) -> Path:
    """Fetch one state's precinct file unless it is already cached. A refusal raises; nothing is retried elsewhere."""
    path = precinct_path(usps)
    if path.exists() and path.stat().st_size > 1000:
        return path
    MEDSL_DIR.mkdir(parents=True, exist_ok=True)
    url = f"https://dataverse.harvard.edu/api/access/datafile/{PRECINCT_FILES[usps][0]}"
    tmp = path.with_suffix(path.suffix + ".part")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=300) as r, \
                open(tmp, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
    except urllib.error.HTTPError as e:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{usps}: Dataverse refused the precinct file (HTTP {e.code}): {e.read(300)!r}") from e
    tmp.replace(path)
    return path


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _rows(path: Path) -> Iterator[dict]:
    """Rows of a MEDSL file as dicts. Parsed as delimited text only (comma for .csv, tab otherwise)."""
    csv.field_size_limit(1 << 27)
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        yield from csv.DictReader(f, delimiter="," if path.suffix.lower() == ".csv" else "\t")


def _int(v: str | None) -> int:
    try:
        return int(float(v)) if v not in (None, "", "NA", "NaN") else 0
    except ValueError:
        return 0


def _party(p: str | None) -> int:
    """0 Democratic, 1 Republican, 2 everything else (including write-ins and blank)."""
    p = (p or "").upper()
    return 0 if p.startswith("DEMOCRAT") else 1 if p.startswith("REPUBLICAN") else 2


def fips5(v: str | None) -> str | None:
    """'1001' / '1001.0' / '01001' -> '01001'. None for a missing code ('', 'NA'). Longer codes are kept as written."""
    v = (v or "").strip()
    if v.endswith(".0"):
        v = v[:-2]
    if not v.isdigit():
        return None
    return v.zfill(5)


def _by_mode(modes: dict[str, list[int]]) -> list[int]:
    """One vote vector from per-mode vectors: the TOTAL row when there is one, else the sum of the modes."""
    if "TOTAL" in modes:
        return list(modes["TOTAL"])
    return [sum(v[i] for v in modes.values()) for i in range(3)]


# ---------- Part 1: the county file ----------

# The same county under a new code: safe to carry over. Anything else that differs is left as a gap.
COUNTY_RECODE = {"46113": "46102",   # Shannon County SD renamed Oglala Lakota County (2015)
                 "02270": "02158"}   # Wade Hampton Census Area AK renamed Kusilvak (2015)


def read_county_file(path: Path) -> dict[tuple, list[int]]:
    """{(state_po, county_fips or None, county_name, year): [dem, rep, other, totalvotes]} for US President.

    Layout (Dataverse variable list for countypres_2000-2024.tab): state, county_name, year, state_po, county_fips,
    office, candidate, party, candidatevotes, totalvotes, version, mode. Some county-years carry one row per voting
    mode as well as, or instead of, a TOTAL row; the TOTAL row wins when present."""
    modes: dict[tuple, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    totals: dict[tuple, int] = {}
    for row in _rows(path):
        office = (row.get("office") or "").upper()
        if office and "PRESIDENT" not in office:
            continue
        key = ((row.get("state_po") or "").upper(), fips5(row.get("county_fips")),
               (row.get("county_name") or "").strip(), _int(row.get("year")))
        modes[key][(row.get("mode") or "TOTAL").upper() or "TOTAL"][_party(row.get("party"))] += _int(row.get("candidatevotes"))
        totals[key] = max(totals.get(key, 0), _int(row.get("totalvotes")))
    out = {}
    for key, m in modes.items():
        d, r, o = _by_mode(m)
        total = max(totals.get(key, 0), d + r + o)      # candidates left out of the file still count in the total
        out[key] = [d, r, total - d - r, total]
    return out


def county_gap_reason(state_po: str, fips: str | None, name: str) -> str:
    if fips is None:
        return "No county code in the source (statewide write-ins, overseas or federal-only ballots)."
    if len(fips) > 5:
        return "A city reported apart from its counties under its own code (Kansas City, Missouri); not a county."
    if state_po == "AK":
        return "Alaska reports by state house election district, not by borough or census area; the units differ."
    if state_po == "CT":
        return ("Connecticut replaced its eight counties with nine planning regions in 2022; these returns are by the "
                "old counties, which the atlas no longer has. Not mapped across.")
    if fips == "51515":
        return "Bedford city, Virginia became part of Bedford County in 2013; the atlas has only the county."
    return "This county code is not in the atlas."


def load_county(out: sqlite3.Connection, atlas: sqlite3.Connection, path: Path = COUNTY_FILE) -> dict | None:
    """Load the county file into `results` (basis 'reported'). Returns the join report, or None when there is no file."""
    if not Path(path).is_file():
        print(f"  no county file at {path}: nothing loaded. (Dataverse asks for a guestbook entry before serving it; "
              "save countypres_2000-2024.tab there and run this again.)")
        return None
    data = read_county_file(Path(path))
    counties = {r["id"]: (r["name"], r["region"]) for r in atlas.execute(
        "SELECT id, name, region FROM geographies WHERE level = 'county'")}
    states = {r["region"]: r["id"] for r in atlas.execute("SELECT id, region FROM geographies WHERE level = 'state'")}
    src = "medsl-county-president-2000-2024"
    ts = now()
    out.execute("BEGIN")
    out.execute("DELETE FROM results WHERE basis = 'reported'")
    out.execute("DELETE FROM county_unmatched")
    out.execute("DELETE FROM national")
    out.execute(
        "INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (src, "County Presidential Election Returns 2000-2024", PUBLISHER, "https://doi.org/10.7910/DVN/VOQCHQ",
         *LICENSE, R.ATTRIBUTION, f"{min(k[3] for k in data)}-{max(k[3] for k in data)}", ts, _sha256(Path(path)),
         len(data), "County returns as published. Alaska, Connecticut and a few other units do not line up with the "
                    "atlas's counties and are left out of the county rows (see county_unmatched); state and national "
                    "totals include them."))
    by_state: dict[tuple, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    nation: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    merged: dict[tuple, list[int]] = defaultdict(lambda: [0, 0, 0, 0])     # (geo_id, year): recoded rows fold together
    gaps: Counter = Counter()
    matched = 0
    for (po, fips, name, year), v in data.items():
        for acc in (by_state[(po, year)], nation[year]):
            for i in range(4):
                acc[i] += v[i]
        gid = f"us:county:{COUNTY_RECODE.get(fips, fips)}" if fips else None
        if gid in counties and counties[gid][1] == po:
            matched += 1
            for i in range(4):
                merged[(gid, po, year)][i] += v[i]
        else:
            reason = county_gap_reason(po, fips, name)
            gaps[(po, fips, name, reason)] += 1
            out.execute("INSERT INTO county_unmatched VALUES (?,?,?,?,?,?,?,?,?)", (year, po, fips, name, *v, reason))
    rows = [(gid, "county", po, year, v) for (gid, po, year), v in merged.items()]
    rows += [(states[po], "state", po, year, v) for (po, year), v in by_state.items() if po in states]
    out.executemany(
        "INSERT INTO results (geo_id, level, region, year, office, dem, rep, other, total, basis, source_id, note, "
        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,'reported',?,?,?)",
        [(gid, level, po, year, OFFICE, *v, src, "Sum of the state's county rows." if level == "state" else None, ts)
         for gid, level, po, year, v in rows])
    out.executemany("INSERT INTO national VALUES (?,?,?,?,?,?,?,?)",
                    [(y, OFFICE, *v, R.two_party_share(v[0], v[1]), src) for y, v in nation.items()])
    derive(out)
    out.commit()
    years = sorted(nation)
    have = {gid for gid, _, _ in merged}
    atlas_only = sorted((counties[c][1], c, counties[c][0]) for c in counties if c not in have)
    report = {
        "years": years, "county_year_rows": len(data), "matched_rows": matched,
        "match_rate": round(matched / len(data), 4) if data else None,
        "counties_with_results": len(have), "atlas_counties": len(counties),
        "unmatched": [{"state": po, "fips": f, "name": n, "years": c, "reason": why}
                      for (po, f, n, why), c in sorted(gaps.items(), key=lambda x: (x[0][0], x[0][1] or ""))],
        "atlas_counties_without_results": [{"state": s, "id": c, "name": n} for s, c, n in atlas_only],
        "state_totals": {f"{po} {y}": v for (po, y), v in sorted(by_state.items())},
    }
    out.execute("INSERT OR REPLACE INTO meta VALUES ('county_report', ?)", (json.dumps(report),))
    out.commit()
    return report


def derive(out: sqlite3.Connection) -> None:
    """Fill the derived columns of every row: two-party share, margin, lean against the nation, swing over four years."""
    nat = {r["year"]: r["two_party_dem_share"] for r in out.execute("SELECT * FROM national WHERE office = ?", (OFFICE,))}
    margins: dict[tuple, float | None] = {}
    rows = out.execute("SELECT rowid, geo_id, year, basis, dem, rep, total FROM results WHERE office = ?", (OFFICE,)).fetchall()
    for r in rows:
        m = R.margin(r["dem"], r["rep"], r["total"])
        # the reported figure, when there is one, is what a later year's swing is measured from
        if r["basis"] == "reported" or (r["geo_id"], r["year"]) not in margins:
            margins[(r["geo_id"], r["year"])] = m
    for r in rows:
        share = R.two_party_share(r["dem"], r["rep"])
        m = R.margin(r["dem"], r["rep"], r["total"])
        out.execute("UPDATE results SET two_party_dem_share = ?, margin = ?, lean = ?, swing = ? WHERE rowid = ?",
                    (share, m, R.lean(share, nat.get(r["year"])), R.swing(m, margins.get((r["geo_id"], r["year"] - 4))),
                     r["rowid"]))


# ---------- Part 2: precinct returns ----------

COUNTYWIDE = re.compile(
    r"(?<![A-Z])(ABSENTEE|ABSEN|ABS|MAIL|MAIL-IN|VBM|EARLY|EARLYVOTE|ADVANCED?|ONE[ -]?STOP|PROVISIONALS?|PROV|"
    r"CURBSIDE|TRANSFER|UOCAVA|MILITARY|OVERSEAS|FEDERAL|LIMITED|COUNTYWIDE|CENTRAL COUNT|EV|AV|FAILSAFE|EMERGENCY)"
    r"(?![A-Z])")


# Lines some files list among the candidates that are not votes for anyone (Alaska's even carry a party).
NOT_VOTES = re.compile(r"^(UNDER ?VOTES?|OVER ?VOTES?|UNDERVOTES-VOIDS|VOIDS?|BLANKS?|BLANK VOTES?|SPOILED|"
                       r"INVALID( VOTES)?|TOTAL VOTES CAST|TOTAL)$")
COUNT_OFFICES = {"BALLOTS CAST": "ballots_cast", "BALLOTS CAST - TOTAL": "ballots_cast",
                 "REGISTERED VOTERS": "registered_voters", "REGISTERED VOTERS - TOTAL": "registered_voters",
                 "TOTAL REGISTRATION": "registered_voters"}


def read_precinct_file(path: Path) -> tuple[dict[tuple, dict[str, list[int]]], dict[str, str], dict[str, dict[tuple, int]]]:
    """Presidential rows of one state's precinct file.

    Returns ({(county_fips, precinct): {mode: [dem, rep, other]}}, {county_fips: county_name}, and the ballots-cast
    and registered-voter lines where a file carries them: {'ballots_cast' | 'registered_voters': {(county_fips,
    precinct): n}}; other offices that look like such counts are kept under their own name with nothing in them)."""
    votes: dict[tuple, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    names: dict[str, str] = {}
    counts: dict[str, dict[tuple, int]] = {}
    for row in _rows(path):
        office = (row.get("office") or "").upper().strip()
        if office != "US PRESIDENT":
            if office in COUNT_OFFICES:
                if (row.get("stage") or "GEN").upper() == "GEN" and (row.get("mode") or "TOTAL").upper() in ("", "TOTAL"):
                    key = (fips5(row.get("county_fips")) or fips5(row.get("jurisdiction_fips")) or "",
                           (row.get("precinct") or "").strip())
                    held = counts.setdefault(COUNT_OFFICES[office], {})
                    held[key] = held.get(key, 0) + _int(row.get("votes"))
            elif re.search(r"BALLOTS? CAST|REGISTERED VOTERS|REGISTRATION|TURNOUT", office):
                counts.setdefault(office, {})
            continue
        if (row.get("stage") or "GEN").upper() != "GEN" or (row.get("special") or "FALSE").upper() == "TRUE":
            continue
        if NOT_VOTES.match((row.get("candidate") or "").upper().strip()):
            continue
        fips = fips5(row.get("county_fips")) or fips5(row.get("jurisdiction_fips")) or ""
        names.setdefault(fips, (row.get("county_name") or "").strip())
        votes[(fips, (row.get("precinct") or "").strip())][(row.get("mode") or "TOTAL").upper() or "TOTAL"][
            _party(row.get("party_simplified"))] += _int(row.get("votes"))
    return votes, names, counts


def norm(s: str) -> str:
    """Case, punctuation, spacing, leading zeros and a leading 'The' removed: 'BE-3' = 'BE3', '0015' = '15',
    'Pct. 4 A' = 'PCT4A', 'The Newnan Centre' = 'NEWNANCENTRE'. Two numbers stay two numbers: '1-11' is '1_11',
    which is neither '11-1' nor '111'."""
    s = re.sub(r"[^A-Z0-9]+", " ", str(s).upper().replace("&", " AND ")).strip()
    s = re.sub(r"^THE (?=\S)", "", s)
    s = re.sub(r"(?<![0-9])0+(?=[0-9])", "", s)
    s = re.sub(r"(?<=[0-9]) (?=[0-9])", "_", s)
    return s.replace(" ", "")


def _keys(k: str) -> list[str]:
    """A key and the same key without a bracketed tag: 'AUSTIN (DUN)' is also 'AUSTIN'."""
    bare = re.sub(r"\s*\([^)]*\)", "", k).strip()
    return [k, bare] if bare and bare != k else [k]


def _starts(a: str, b: str) -> bool:
    """One normalised name is the other cut short. The shorter must carry at least four letters, so codes never count."""
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return short != long and long.startswith(short) and sum(c.isalpha() for c in short) >= 4


def match_county(labels: Iterable[str], atlas: list[tuple[str, list[str], list[str]]],
                 variants: Callable[[str], list[str]] | None = None,
                 countywide: Callable[[str], bool] | None = None,
                 spellings: Callable[[str], list[str]] | None = None,
                 variants_join: bool = False) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Match one county's precinct labels to its atlas precincts.

    `atlas` is [(id, code_keys, other_keys)]: the state's own codes, then the atlas code and name.
    Returns ({label: (atlas_id, tier)}, {label: 'countywide' | 'unmatched'} for the rest). Tiers, in order:
      code         the label equals one of the state's code keys
      name         the label equals the atlas code or name
      normalised   equal after norm() (case, punctuation, leading zeros), also trying keys without a bracketed tag
      spelling     a `spellings` form of the label equals a code key after norm(), one label to one precinct
      part         a `variants` spelling of the label equals a code key (several parts may share one precinct; with
                   `variants_join` also a precinct an earlier tier matched)
      truncated    one name is the other cut short, one-to-one within the county (see below)
      only_precinct  the county has one precinct in the atlas and one precinct label in the returns
    Comparison ignores case and outer spaces. A key shared by two atlas precincts is never used; an atlas precinct
    taken in one tier is not offered to the next; in the normalised tier two labels that collapse to one key both
    stay unmatched. Nothing is matched on similarity scores."""
    labels = list(dict.fromkeys(labels))
    out: dict[str, tuple[str, str]] = {}
    taken: set[str] = set()

    def index(pick: Callable[[tuple], list[str]], f: Callable[[str], str], expand: bool = False,
              free_only: bool = True) -> dict[str, str]:
        ix: dict[str, set[str]] = defaultdict(set)
        for a in atlas:
            if free_only and a[0] in taken:
                continue
            for k in pick(a):
                if k is not None and str(k).strip():
                    for k2 in (_keys(str(k)) if expand else [str(k)]):
                        ix[f(k2)].add(a[0])
        return {k: next(iter(v)) for k, v in ix.items() if len(v) == 1 and k}

    def exact(s: str) -> str:
        return s.strip().upper()

    for tier, pick, f in (("code", lambda a: a[1], exact), ("name", lambda a: a[2], exact),
                          ("normalised", lambda a: a[1] + a[2], norm)):
        ix = index(pick, f, expand=tier == "normalised")
        todo = [lab for lab in labels if lab not in out]
        keys = Counter(f(lab) for lab in todo)
        hits = {}
        for lab in todo:
            k = f(lab)
            if k in ix and (tier != "normalised" or keys[k] == 1):
                hits[lab] = ix[k]
        for lab, gid in hits.items():
            out[lab] = (gid, tier)
        taken.update(hits.values())
    if spellings:
        ix, ixn = index(lambda a: a[1], exact), index(lambda a: a[1], norm)
        found: dict[str, list[str]] = defaultdict(list)
        for lab in labels:
            if lab not in out:
                forms = [str(v) for v in spellings(lab) if v not in (None, "")]
                gid = next((ix[exact(v)] for v in forms if exact(v) in ix), None) or next(
                    (ixn[norm(v)] for v in forms if norm(v) in ixn), None)
                if gid:
                    found[gid].append(lab)
        for gid, labs in found.items():
            if len(labs) == 1:
                out[labs[0]] = (gid, "spelling")
                taken.add(gid)
    if variants:
        ix = index(lambda a: a[1], exact, free_only=not variants_join)
        hits = {}
        for lab in labels:
            if lab not in out:
                gid = next((ix[exact(v)] for v in variants(lab) if exact(v) in ix), None)
                if gid:
                    hits[lab] = gid
        for lab, gid in hits.items():
            out[lab] = (gid, "part")
        taken.update(hits.values())
    rest = {lab: "countywide" if (not lab or (countywide and countywide(lab))) else "unmatched"
            for lab in labels if lab not in out}
    # truncated: reporting systems cut names short ('SENIOR CITIZEN CENTE', 'Russom Elementary' for 'RUSSOM
    # ELEMENTARY SCHOOL'). One side must be the start of the other, be mostly a name (4+ letters), and pair off
    # one-to-one within the county; a label that could be the start of two precincts stays unmatched.
    free = {a[0]: {norm(k2) for k in a[1] + a[2] if k is not None and str(k).strip() for k2 in _keys(str(k))}
            for a in atlas if a[0] not in taken}
    cand: dict[str, list[str]] = {}
    for lab, kind in rest.items():
        n = norm(lab)
        if kind == "unmatched":
            cand[lab] = [gid for gid, ks in free.items() if any(_starts(k, n) for k in ks)]
    for lab, c in cand.items():
        if len(c) == 1 and sum(1 for c2 in cand.values() if c[0] in c2) == 1:
            out[lab] = (c[0], "truncated")
            taken.add(c[0])
            del rest[lab]
    left = [lab for lab, kind in rest.items() if kind == "unmatched"]
    if len(atlas) == 1 and not out and len(left) == 1:
        out[left[0]] = (atlas[0][0], "only_precinct")
        del rest[left[0]]
    return out, rest


def allocate(matched: dict[str, list[float]], pool: list[float]) -> dict[str, list[float]]:
    """Spread a county's pool of [dem, rep, other] votes over its matched precincts.

    Each party's pooled votes go to the precincts in proportion to that party's matched votes there; a party with no
    matched votes in the county follows the precincts' total votes instead. The pieces sum to the pool. Returns {}
    when the county has no matched votes at all (the caller keeps the pool at county level)."""
    totals = {p: sum(v) for p, v in matched.items()}
    grand = sum(totals.values())
    if grand <= 0:
        return {}
    out = {p: [0.0, 0.0, 0.0] for p in matched}
    for i in range(3):
        if not pool[i]:
            continue
        party = sum(v[i] for v in matched.values())
        for p, v in matched.items():
            out[p][i] = pool[i] * (v[i] / party if party > 0 else totals[p] / grand)
    return out


def _weights(links: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Crosswalk weights made to sum to 1; equal parts when they are all zero (a unit with no 2020 residents)."""
    s = sum(w or 0 for _, w in links)
    return [(d, (w or 0) / s) for d, w in links] if s > 0 else [(d, 1 / len(links)) for d, _ in links]


def tally_state(usps: str, votes: dict[tuple, dict[str, list[int]]], county_names: dict[str, str],
                precincts: list[dict], links: dict[str, dict[str, list[tuple[str, float]]]],
                known_counties: set[str], withhold: bool = True,
                counts: dict[str, dict[tuple, int]] | None = None) -> dict:
    """Match, allocate and sum one state. Pure: takes parsed returns and atlas rows, returns everything to store.
    `withhold=False` keeps every row whatever its quality (used by allocation_test, never for storing).

    precincts: [{'id', 'code', 'name', 'county' (5-digit FIPS or None), 'extra'}]
    links: {from_id: {level: [(district_id, weight)]}} for precincts and for counties ('us:county:37183').
    counts: the file's ballots-cast and registered-voter lines (read_precinct_file); summed onto precinct, county
            and state rows only, never spread onto districts.
    """
    counts = {k: v for k, v in (counts or {}).items() if k in ("ballots_cast", "registered_voters") and v}
    rule = RULES.get(usps, NO_RULE)
    by_county: dict[str, list[tuple[str, list[str], list[str]]]] = defaultdict(list)
    area_of: dict[str, str] = {}
    for p in precincts:
        p = {**p, "extra": p["extra"] or {}}
        if p["county"]:
            keys = rule.codes(p) if rule.codes else []
            by_county[p["county"]].append((p["id"], [str(k) for k in keys if k not in (None, "")], [p["code"], p["name"]]))
            if rule.pool and (area := rule.pool[1](p)) is not None:
                area_of[p["id"]] = f"area:{area}"
    repeats = 0
    if rule.repeat_of:
        drop = {(fips, lab) for (fips, lab), m in votes.items()
                if (other := rule.repeat_of(lab)) and other != lab and votes.get((fips, other)) == m}
        repeats = int(sum(sum(_by_mode(votes[k])) for k in drop))
        votes = {k: m for k, m in votes.items() if k not in drop}
    has_modes = any("ELECTION DAY" in m for m in votes.values())
    eday_counties = {fips for (fips, _), m in votes.items() if sum(m.get("ELECTION DAY", [0])) > 0}
    labels: dict[str, list[str]] = defaultdict(list)
    for fips, lab in votes:
        labels[fips].append(lab)
    state = [0.0, 0.0, 0.0]
    county_tot: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    direct: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])     # atlas precinct -> matched votes
    precinct_county: dict[str, str] = {}
    pool = {"countywide": defaultdict(lambda: [0.0, 0.0, 0.0]), "unmatched": defaultdict(lambda: [0.0, 0.0, 0.0])}
    leftovers: list[tuple] = []
    tiers: Counter = Counter()
    n_labels = Counter()
    tier_votes: Counter = Counter()
    matched_labels: set[tuple[str, str]] = set()
    extra_counts: dict[str, dict[str, int]] = defaultdict(dict)       # geo id -> ballots cast / registered voters
    pooled_without_county = False      # early and mail votes pooled over areas with no county: no county sums then
    for fips, labs in labels.items():
        def is_countywide(lab: str, fips: str = fips) -> bool:
            # a label with a no-geography word in it, or (where the file splits votes by mode) one with no
            # election-day votes at all: an early-voting site or an absentee / provisional line, not a precinct
            # (only in a county that reports election-day votes by precinct, and never for a label with a TOTAL row)
            m = votes[(fips, lab)]
            return bool(COUNTYWIDE.search(lab.upper())) or bool(rule.countywide and rule.countywide(lab)) or (
                has_modes and fips in eday_counties and "TOTAL" not in m and sum(m.get("ELECTION DAY", [0])) == 0)
        hit, rest = match_county(labs, by_county.get(fips, []), rule.parts, is_countywide, rule.spell, rule.parts_join)
        for lab in labs:
            v = _by_mode(votes[(fips, lab)])
            for i in range(3):
                state[i] += v[i]
                county_tot[fips][i] += v[i]
            if lab in hit:
                gid, tier = hit[lab]
                matched_labels.add((fips, lab))
                tiers[tier] += 1
                tier_votes[tier] += sum(v)
                n_labels["matched"] += 1
                precinct_county[gid] = fips
                for i in range(3):
                    direct[gid][i] += v[i]
                for what, per in counts.items():
                    if (fips, lab) in per:
                        extra_counts[gid][what] = extra_counts[gid].get(what, 0) + per[(fips, lab)]
                continue
            kind = rest[lab]
            n_labels[kind] += 1
            area = rule.pool[0](lab) if rule.pool and kind == "countywide" else None
            if area is not None and not fips:
                pooled_without_county = True
            for i in range(3):
                pool[kind][fips if area is None else f"area:{area}"][i] += v[i]
            leftovers.append((fips, county_names.get(fips, ""), lab, kind, *v))
    total = sum(state)
    # --- allocation: per county, countywide and unmatched pools over the matched precincts
    alloc = {"countywide": defaultdict(lambda: [0.0, 0.0, 0.0]), "unmatched": defaultdict(lambda: [0.0, 0.0, 0.0])}
    county_left: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])   # counties with nothing to spread over
    in_county: dict[str, dict[str, list[float]]] = defaultdict(dict)
    for gid, v in direct.items():
        in_county[precinct_county[gid]][gid] = v
        if gid in area_of:
            in_county[area_of[gid]][gid] = v
    for kind in pool:
        for fips, pv in pool[kind].items():
            parts = allocate(in_county.get(fips, {}), pv)
            if not parts:
                for i in range(3):
                    county_left[fips][i] += pv[i]
                continue
            for gid, a in parts.items():
                for i in range(3):
                    alloc[kind][gid][i] += a[i]
    # --- precinct rows
    rows: list[dict] = []
    comp = {}                         # precinct -> (direct, countywide, unmatched) vectors
    precincts_withheld = 0
    held: list[tuple] = []
    for gid, d in direct.items():
        comp[gid] = (d, alloc["countywide"][gid], alloc["unmatched"][gid])
        r = _row(gid, "precinct", usps, comp[gid])
        r.update(extra_counts.get(gid, {}))
        if withhold and r["total"] > 0 and r["allocated_vote_share"] > ALLOCATED_LIMIT:
            precincts_withheld += 1      # still counted in its districts and county; only the precinct row is dropped
            held.append((gid, "precinct", "allocated", r["allocated_vote_share"], r["estimated_vote_share"], None, None))
            continue
        rows.append(r)
    # --- districts. A county wholly inside one district gives it all its votes, exactly, whatever happened to its
    # precincts; a split county goes through its matched precincts and the precinct -> district crosswalk.
    split_votes: Counter = Counter()
    dist: dict[str, dict[str, list[list[float]]]] = {lvl: defaultdict(lambda: [[0.0] * 3 for _ in range(3)]) for lvl in DISTRICT_LEVELS}
    # the counties each district draws votes from through precincts (a county wholly inside the district is not one:
    # its unmatched votes are already in the district's sum, exactly)
    draws: dict[str, dict[str, set[str]]] = {lvl: defaultdict(set) for lvl in DISTRICT_LEVELS}
    for lvl in DISTRICT_LEVELS:
        whole = {}
        for fips, v in ([] if pooled_without_county else county_tot.items()):   # there, county sums leave the pools out
            lk = links.get(f"us:county:{fips}", {}).get(lvl) or []
            if len(lk) == 1 and (lk[0][1] or 0) >= WHOLE_COUNTY:
                whole[fips] = lk[0][0]
                for i in range(3):
                    dist[lvl][lk[0][0]][0][i] += v[i]
        for gid, (d, cw, un) in comp.items():
            if precinct_county[gid] in whole:
                continue
            lk = links.get(gid, {}).get(lvl)
            if not lk:      # a precinct the crosswalk does not place: fall back on its county's population shares
                for did, w in _weights(links.get(f"us:county:{precinct_county[gid]}", {}).get(lvl) or []):
                    draws[lvl][did].add(precinct_county[gid])
                    for i in range(3):
                        dist[lvl][did][2][i] += (d[i] + cw[i] + un[i]) * w
                continue
            lk = _weights(lk)
            if len(lk) > 1:
                split_votes[lvl] += sum(d) + sum(cw) + sum(un)
            for did, w in lk:
                draws[lvl][did].add(precinct_county[gid])
                for c, vec in enumerate((d, cw, un)):
                    for i in range(3):
                        dist[lvl][did][c][i] += vec[i] * w
        for fips, v in county_left.items():   # a split county with no matched precinct: the county's population shares
            if fips in whole or fips.startswith("area:"):
                continue
            for did, w in _weights(links.get(f"us:county:{fips}", {}).get(lvl) or []):
                draws[lvl][did].add(fips)
                for i in range(3):
                    dist[lvl][did][2][i] += v[i] * w
    # --- the worst case for each district: every unmatched vote of every county it draws on could be its own
    county_unmatched = {fips: sum(v) for fips, v in pool["unmatched"].items()}
    made: dict[str, list[dict]] = {}
    for lvl in DISTRICT_LEVELS:
        made[lvl] = []
        for did, c in dist[lvl].items():
            r = _row(did, lvl, usps, c)
            r["max_unplaced_vote_share"] = (sum(county_unmatched.get(f, 0.0) for f in draws[lvl][did]) / r["total"]
                                            if r["total"] > 0 else None)
            made[lvl].append(r)
    def weak(r: dict) -> str | None:          # the two older rules
        if r["total"] > 0 and r["estimated_vote_share"] > 1 - PASS_SHARE:
            return "unmatched"
        return "allocated" if r["total"] > 0 and r["allocated_vote_share"] > ALLOCATED_LIMIT else None
    sound = [r for lvl in DISTRICT_LEVELS for r in made[lvl] if not weak(r)]
    bounds = sorted(r["max_unplaced_vote_share"] or 0.0 for r in sound)
    over = sum(1 for b in bounds if b > UNPLACED_LIMIT)
    unplaced_rule = {
        "limit": UNPLACED_LIMIT, "caution_above": UNPLACED_CAUTION, "districts_otherwise_stored": len(sound),
        "over_limit": over, "over_caution": sum(1 for b in bounds if b > UNPLACED_CAUTION),
        "median": round(bounds[len(bounds) // 2], 4) if bounds else None,
        "p90": round(bounds[int(len(bounds) * 0.9)], 4) if bounds else None,
        "max": round(bounds[-1], 4) if bounds else None,
        "applied": True}   # one rule in every state, however many districts it takes
    districts = {}
    for lvl in DISTRICT_LEVELS:
        kept = withheld = too_allocated = unplaced = wrong = 0
        placed = 0.0
        for r in made[lvl]:
            did, bound = r["geo_id"], r["max_unplaced_vote_share"]
            placed += r["total"]
            why = weak(r) if withhold else None
            if withhold and not why and unplaced_rule["applied"] and (bound or 0) > UNPLACED_LIMIT:
                why = "unplaced"
            if withhold and not why and did in KNOWN_WRONG:
                why = "official_check"
            if why:
                withheld += why == "unmatched"
                too_allocated += why == "allocated"
                unplaced += why == "unplaced"
                wrong += why == "official_check"
                held.append((did, lvl, why, r["allocated_vote_share"], r["estimated_vote_share"], bound, KNOWN_WRONG.get(did)))
                continue
            kept += 1
            rows.append(r)
        districts[lvl] = {"stored": kept, "withheld_unmatched": withheld, "withheld_allocated": too_allocated,
                          "withheld_unplaced": unplaced, "withheld_official_check": wrong,
                          "votes_placed_share": round(placed / total, 5) if total else None,
                          "split_precinct_vote_share": round(split_votes[lvl] / total, 4) if total else None}
    # --- counties and the state: straight sums by the county code in the source
    unit = [[0.0] * 3, [0.0] * 3]
    for fips, v in county_tot.items():
        if f"us:county:{fips}" in known_counties and not pooled_without_county:
            rows.append(_row(f"us:county:{fips}", "county", usps, (v, *unit),
                             note="Sum of the county's precinct returns; needs no precinct matching."))
            for what, per in counts.items():
                rows[-1][what] = sum(n for (f, _), n in per.items() if f == fips)
    state_row = _row(None, "state", usps, (state, *unit), note="Sum of the state's precinct returns.")
    for what, per in counts.items():
        state_row[what] = sum(per.values())
    s_share = R.two_party_share(state[0], state[1])
    for r in rows:
        r["lean_vs_state"] = R.lean(R.two_party_share(r["dem"], r["rep"]), s_share)
    matched_votes = sum(sum(v) for v in direct.values())
    cw_votes = sum(sum(v) for v in pool["countywide"].values())
    un_votes = sum(sum(v) for v in pool["unmatched"].values())
    real = n_labels["matched"] + n_labels["unmatched"]
    un_by_county = Counter()
    for fips, name, lab, kind, d, r_, o in leftovers:
        if kind == "unmatched":
            un_by_county[f"{name} ({fips})"] += d + r_ + o
    have = set(direct)
    report = {
        "state": usps, "year": 2024, "total_votes": int(total), "dem": int(state[0]), "rep": int(state[1]), "other": int(state[2]),
        "source_precincts": real, "source_countywide_labels": n_labels["countywide"],
        "precincts_matched": n_labels["matched"],
        "precincts_matched_share": round(n_labels["matched"] / real, 4) if real else None,
        "match_tiers": dict(tiers),
        "match_tier_vote_share": {k: round(v / total, 4) for k, v in tier_votes.items()} if total else {},
        "truncated_name_vote_share": round(tier_votes["truncated"] / total, 4) if total else None,
        "rule": rule.what, "county_rows": not pooled_without_county, "repeated_votes_dropped": repeats,
        "carries": sorted(counts),
        "votes_in_pools_with_no_match": int(sum(sum(v) for f, v in county_left.items() if f.startswith("area:"))),
        "matched_vote_share": round(matched_votes / total, 4) if total else None,
        "allocated_vote_share": round(cw_votes / total, 4) if total else None,
        "unmatched_vote_share": round(un_votes / total, 4) if total else None,
        "votes_in_counties_with_no_match": int(sum(sum(v) for f, v in county_left.items() if not f.startswith("area:"))),
        "votes_without_county": int(sum(sum(v) for f, v in county_tot.items() if f"us:county:{f}" not in known_counties)),
        "atlas_precincts": len(precincts), "atlas_precincts_with_votes": len(have),
        "precinct_rows_withheld_allocated": precincts_withheld,
        "districts": districts, "unplaced_rule": unplaced_rule,
        "unmatched_by_county": [{"county": k, "votes": int(v)} for k, v in un_by_county.most_common(12)],
        "unmatched_examples": [{"county": n, "precinct": lab, "votes": int(d + r_ + o)} for _, n, lab, kind, d, r_, o in
                               sorted((x for x in leftovers if x[3] == "unmatched"), key=lambda x: -(x[4] + x[5] + x[6]))[:12]],
        "countywide_examples": [{"county": n, "precinct": lab, "votes": int(d + r_ + o)} for _, n, lab, kind, d, r_, o in
                                sorted((x for x in leftovers if x[3] == "countywide"), key=lambda x: -(x[4] + x[5] + x[6]))[:8]],
    }
    report["passed"] = bool(total) and un_votes / total <= 1 - PASS_SHARE + 1e-12 and not (rule.defect and withhold)
    if not report["passed"]:
        del report["districts"], report["unplaced_rule"]         # nothing is stored for a state that fails
        report["reason"] = ("No presidential rows in the file." if not total else rule.defect if (
            rule.defect and un_votes / total <= 1 - PASS_SHARE + 1e-12) else
            f"{un_votes / total:.1%} of {usps}'s 2024 presidential votes were cast in precincts that "
            f"could not be matched to an atlas precinct by code or name (limit 5%).")
        report["failed_on"] = "source_file" if report["reason"] == rule.defect else "match"
    keep = report["passed"] or not withhold
    return {"report": report, "rows": rows if keep else [], "state_row": state_row if keep else None,
            "leftovers": leftovers if keep else [], "withheld": held if report["passed"] else [],
            "matched_labels": matched_labels, "used_ids": set(direct)}


def allocation_test(usps: str, votes: dict[tuple, dict[str, list[int]]], county_names: dict[str, str],
                    precincts: list[dict], links: dict, known_counties: set[str]) -> dict | None:
    """How far off is the countywide-allocation rule? Measured where the truth is known.

    Only for a file that splits votes by mode. Take the counties that report early votes by precinct, keep their
    matched precincts, then hide everything but election-day votes in a countywide pool (which is what the other
    counties' returns look like) and run the same tally. Returns, per district level and band of allocated share, the
    median and largest error in margin (points) and in total votes (%). None when the file has no modes."""
    if not any("ELECTION DAY" in m for m in votes.values()):
        return None
    early, early_nowhere = Counter(), Counter()
    for (fips, lab), m in votes.items():
        ev = sum(sum(v) for mode, v in m.items() if mode != "ELECTION DAY")
        early[fips] += ev
        if sum(m.get("ELECTION DAY", [0])) == 0:
            early_nowhere[fips] += ev
    by_precinct = {f for f in early if early[f] and early_nowhere[f] / early[f] < 0.01}
    base = tally_state(usps, {k: v for k, v in votes.items() if k[0] in by_precinct}, county_names, precincts, links,
                       known_counties, withhold=False)
    truth = {k: votes[k] for k in base["matched_labels"]}
    hidden: dict[tuple, dict[str, list[int]]] = {}
    for (fips, lab), m in truth.items():
        hidden[(fips, lab)] = {"ELECTION DAY": list(m.get("ELECTION DAY", [0, 0, 0]))}
        pool = hidden.setdefault((fips, "EARLY VOTING (TEST)"), {"EARLY VOTING": [0, 0, 0]})
        for mode, v in m.items():
            if mode != "ELECTION DAY":
                for i in range(3):
                    pool["EARLY VOTING"][i] += v[i]
    a = {r["geo_id"]: r for r in tally_state(usps, truth, county_names, precincts, links, known_counties, withhold=False)["rows"]}
    b = {r["geo_id"]: r for r in tally_state(usps, hidden, county_names, precincts, links, known_counties, withhold=False)["rows"]}
    out: dict = {"counties_tested": len(by_precinct), "votes_tested": int(sum(sum(_by_mode(m)) for m in truth.values())),
                 "levels": {}}
    for lvl in (*DISTRICT_LEVELS, "precinct"):
        for name, lo, hi in (("under_30pct_allocated", 0.02, 0.3), ("30_to_60pct_allocated", 0.3, 0.6),
                             ("over_60pct_allocated", 0.6, 1.01)):
            errs = []
            for gid, r in a.items():
                q = b.get(gid)
                if (r["level"] == lvl and q and r["total"] >= (5000 if lvl != "precinct" else 200)
                        and lo <= (q["allocated_vote_share"] or 0) < hi):
                    errs.append((abs(R.margin(q["dem"], q["rep"], q["total"]) - R.margin(r["dem"], r["rep"], r["total"])),
                                 abs(q["total"] / r["total"] - 1) * 100))
            if errs:
                m, t = sorted(e[0] for e in errs), sorted(e[1] for e in errs)
                out["levels"].setdefault(lvl, {})[name] = {
                    "units": len(errs), "margin_error_median": round(m[len(m) // 2], 2), "margin_error_max": round(m[-1], 2),
                    "votes_error_pct_median": round(t[len(t) // 2], 1), "votes_error_pct_max": round(t[-1], 1)}
    return out


def _row(gid: str | None, level: str, usps: str, comp: tuple | list, note: str | None = None) -> dict:
    d, cw, un = comp
    v = [d[i] + cw[i] + un[i] for i in range(3)]
    total = sum(v)
    return {"geo_id": gid, "level": level, "region": usps, "dem": v[0], "rep": v[1], "other": v[2], "total": total,
            "matched_vote_share": sum(d) / total if total else None,
            "allocated_vote_share": sum(cw) / total if total else None,
            "estimated_vote_share": sum(un) / total if total else None, "note": note}


def atlas_state(atlas: sqlite3.Connection, usps: str) -> tuple[list[dict], dict, set[str], str | None]:
    """What the tally needs from the atlas for one state: precincts, crosswalk links, county ids, the state's id."""
    precincts = [{"id": r["id"], "code": r["code"], "name": r["name"],
                  "county": r["parent_id"][-5:] if (r["parent_id"] or "").startswith("us:county:") else None,
                  "extra": json.loads(r["extra"]) if r["extra"] else {}}
                 for r in atlas.execute("SELECT id, code, name, parent_id, extra FROM geographies "
                                        "WHERE level = 'precinct' AND region = ?", (usps,))]
    links: dict[str, dict[str, list[tuple[str, float]]]] = defaultdict(lambda: defaultdict(list))
    q = ",".join(f"'{lvl}'" for lvl in DISTRICT_LEVELS)
    for r in atlas.execute(
            f"SELECT l.from_id, l.to_id, l.weight, t.level FROM geo_links l JOIN geographies f ON f.id = l.from_id "
            f"JOIN geographies t ON t.id = l.to_id WHERE f.region = ? AND f.level IN ('precinct', 'county') "
            f"AND t.level IN ({q})", (usps,)):
        links[r["from_id"]][r["level"]].append((r["to_id"], r["weight"]))
    counties = {r[0] for r in atlas.execute("SELECT id FROM geographies WHERE level = 'county' AND region = ?", (usps,))}
    st = atlas.execute("SELECT id FROM geographies WHERE level = 'state' AND region = ?", (usps,)).fetchone()
    return precincts, links, counties, st[0] if st else None


def load_precincts(out: sqlite3.Connection, atlas: sqlite3.Connection, usps: str, path: Path | None = None) -> dict:
    """Tally one state's 2024 precinct file against the atlas and store it if it passes. Returns the match report."""
    path = Path(path) if path else precinct_path(usps)
    t = time.perf_counter()
    votes, names, counts = read_precinct_file(path)
    precincts, links, counties, state_id = atlas_state(atlas, usps)
    res = tally_state(usps, votes, names, precincts, links, counties, counts=counts)
    rep = res["report"]
    rep["ballots_or_registration_offices"] = sorted(counts)
    if rep["passed"]:
        test = allocation_test(usps, votes, names, precincts, links, counties)
        if test:
            rep["allocation_test"] = test
    vint = atlas.execute("SELECT GROUP_CONCAT(DISTINCT vintage) FROM geographies WHERE level = 'precinct' AND region = ?",
                         (usps,)).fetchone()[0]
    rep["atlas_precinct_vintage"] = (vint or "")[:200]
    rep["seconds"] = round(time.perf_counter() - t, 1)
    src = f"medsl-precinct-2024-{usps.lower()}"
    ts = now()
    out.execute("BEGIN")
    out.execute("DELETE FROM results WHERE region = ? AND basis = 'computed_from_precincts' AND year = 2024", (usps,))
    out.execute("DELETE FROM precinct_unmatched WHERE region = ? AND year = 2024", (usps,))
    out.execute("DELETE FROM withheld WHERE region = ? AND year = 2024", (usps,))
    out.execute("INSERT OR REPLACE INTO coverage VALUES (?,?,?,?,?,?)", (usps, 2024, OFFICE, int(rep["passed"]), json.dumps(rep), ts))
    if rep["passed"]:
        out.execute(
            "INSERT OR REPLACE INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (src, f"{usps} 2024 precinct-level returns (general election)", PUBLISHER, "https://doi.org/10.7910/DVN/NYTPDU",
             *LICENSE, R.ATTRIBUTION, "2024 general (Nov 5 2024)", ts, _sha256(path), len(votes),
             f"Matched to atlas precincts ({rep['atlas_precinct_vintage'][:80]}) by code or name within each county: "
             f"{rep['matched_vote_share']:.1%} of votes in matched precincts, {rep['allocated_vote_share']:.1%} cast "
             f"countywide and spread across them, {rep['unmatched_vote_share']:.1%} in precincts that did not match. "
             "District figures are sums through the atlas's precinct-to-district crosswalk; not official results."))
        res["state_row"]["geo_id"] = state_id
        rows = res["rows"] + ([res["state_row"]] if state_id else [])
        out.executemany(
            "INSERT INTO results (geo_id, level, region, year, office, dem, rep, other, total, lean_vs_state, basis, "
            "matched_vote_share, allocated_vote_share, estimated_vote_share, max_unplaced_vote_share, ballots_cast, "
            "registered_voters, source_id, note, updated_at) "
            "VALUES (?,?,?,2024,?,?,?,?,?,?,'computed_from_precincts',?,?,?,?,?,?,?,?,?)",
            [(r["geo_id"], r["level"], usps, OFFICE, round(r["dem"], 2), round(r["rep"], 2), round(r["other"], 2),
              round(r["total"], 2), r.get("lean_vs_state"), r["matched_vote_share"], r["allocated_vote_share"],
              r["estimated_vote_share"], r.get("max_unplaced_vote_share"), r.get("ballots_cast"),
              r.get("registered_voters"), src, r["note"], ts)
             for r in rows])
        out.executemany("INSERT OR REPLACE INTO withheld (geo_id, level, region, year, reason, allocated_vote_share, "
                        "estimated_vote_share, max_unplaced_vote_share, source) VALUES (?,?,?,2024,?,?,?,?,?)",
                        [(gid, lvl, usps, why, a, e, b, src_) for gid, lvl, why, a, e, b, src_ in res["withheld"]])
        out.executemany("INSERT INTO precinct_unmatched VALUES (?,2024,?,?,?,?,?,?,?)",
                        [(usps, f, n, lab, kind, d, r_, o) for f, n, lab, kind, d, r_, o in res["leftovers"]])
    derive(out)
    out.commit()
    return rep


def summary(out: sqlite3.Connection) -> None:
    for r in out.execute("SELECT basis, level, COUNT(*) n, COUNT(DISTINCT year) y, COUNT(DISTINCT region) s FROM results "
                         "GROUP BY 1, 2 ORDER BY 1, 2"):
        print(f"  {r['basis']:<24} {r['level']:<24} {r['n']:>8,} rows  {r['y']} year(s)  {r['s']} state(s)")
    for r in out.execute("SELECT region, passed, report FROM coverage ORDER BY region"):
        rep = json.loads(r["report"])
        d = rep.get("districts") or {}
        kept = sum(v["stored"] for v in d.values())
        held = sum(v["withheld_unmatched"] + v["withheld_allocated"] + v.get("withheld_unplaced", 0) +
                   v.get("withheld_official_check", 0) for v in d.values())
        u = rep.get("unplaced_rule") or {}
        print(f"  {r['region']}: {'stored' if r['passed'] else 'NOT stored'}; precincts matched "
              f"{rep['precincts_matched']:,}/{rep['source_precincts']:,} ({rep['precincts_matched_share']:.1%}); votes: "
              f"matched {rep['matched_vote_share']:.1%}, countywide {rep['allocated_vote_share']:.1%}, "
              f"unmatched {rep['unmatched_vote_share']:.1%}; truncated-name {rep.get('truncated_name_vote_share') or 0:.1%}"
              + (f"; districts stored {kept}, withheld {held} (unplaced "
                 f"{sum(v.get('withheld_unplaced', 0) for v in d.values())}, official check "
                 f"{sum(v.get('withheld_official_check', 0) for v in d.values())}); unplaced bound over "
                 f"{u.get('limit', 0):.0%}: {u.get('over_limit')} of {u.get('districts_otherwise_stored')}"
                 f"{'' if u.get('applied', True) else ' RULE NOT APPLIED, over a quarter'}, over "
                 f"{u.get('caution_above', 0):.0%}: {u.get('over_caution')}, median {u.get('median')}, p90 {u.get('p90')}, "
                 f"max {u.get('max')}" if r["passed"] else ""))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m election_atlas.ingest.results", description=__doc__.split("\n")[0])
    p.add_argument("what", choices=["county", "precincts", "all", "report"])
    p.add_argument("--states", help="Comma-separated USPS codes for `precincts` (each state is one download), or "
                                    "STATEWIDE for the 35 states whose atlas precincts are one statewide file")
    p.add_argument("--atlas", default=str(DB_PATH), help="Atlas to match against (read-only)")
    p.add_argument("--out", default=os.environ.get("ATLAS_RESULTS_DB") or str(ROOT / "data" / R.NAME))
    p.add_argument("--county-file", default=str(COUNTY_FILE))
    p.add_argument("--no-download", action="store_true", help="Use only precinct files already in data/cache/medsl")
    a = p.parse_args(argv)
    if Path(a.out).resolve() == Path(a.atlas).resolve():
        sys.exit("--out must not be the atlas itself")
    out = open_out(a.out)
    if a.what == "report":
        summary(out)
        return
    atlas = open_atlas(a.atlas)
    if a.what in ("county", "all"):
        print("County presidential returns:")
        rep = load_county(out, atlas, Path(a.county_file))
        if rep:
            print(f"  years {rep['years'][0]}-{rep['years'][-1]}; {rep['matched_rows']:,} of {rep['county_year_rows']:,} "
                  f"county-year rows matched ({rep['match_rate']:.2%}); {rep['counties_with_results']:,} of "
                  f"{rep['atlas_counties']:,} atlas counties have results")
            for u in rep["unmatched"]:
                print(f"    unmatched: {u['state']} {u['fips']} {u['name']} ({u['years']} year(s)): {u['reason']}")
    if a.what in ("precincts", "all"):
        states = [s.strip().upper() for s in (a.states or "").split(",") if s.strip()]
        if states == ["STATEWIDE"]:
            states = list(STATEWIDE)
        if not states and a.what == "precincts":
            sys.exit("precincts needs --states (e.g. --states GA,NC)")
        print("2024 precinct returns onto current precincts and 2026 districts:")
        for usps in states:
            if usps not in PRECINCT_FILES:
                print(f"  {usps}: no precinct file")
                continue
            if not a.no_download:
                download_precinct_file(usps)
            elif not precinct_path(usps).exists():
                print(f"  {usps}: file not in cache, skipped")
                continue
            rep = load_precincts(out, atlas, usps)
            print(f"  {usps}: {'stored' if rep['passed'] else 'NOT stored'} in {rep['seconds']}s; precincts matched "
                  f"{rep['precincts_matched']:,}/{rep['source_precincts']:,} ({rep['precincts_matched_share']:.1%}); "
                  f"votes: matched {rep['matched_vote_share']:.1%}, countywide {rep['allocated_vote_share']:.1%}, "
                  f"unmatched {rep['unmatched_vote_share']:.1%}" + (f". {rep['reason']}" if not rep["passed"] else ""))
    summary(out)


if __name__ == "__main__":
    main()
