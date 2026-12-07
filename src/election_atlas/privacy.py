"""/privacy: what the hosted site and MCP server collect (directory listings need a privacy policy URL).

Keep this in step with analytics.py, demo.py (client_ip, geocode), lookup.py and offer.py (the stored form).
SUPPORT_EMAIL, when set, is the contact address; otherwise the page points to the contact link only.
"""

from __future__ import annotations

import os

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from election_atlas import ga, pages

E = pages.E
UPDATED = "December 7, 2026"
NO_THIRD_PARTY = "No cookies, no accounts, no advertising or tracking scripts, and no third-party analytics."
# shown instead, with the Google line under "Third parties", only while MCP events are copied to Google (ga.py)
WITH_GOOGLE = "No cookies, no accounts, and no advertising or tracking scripts on the site's pages."
GOOGLE = ("Google Analytics: each connection and tool call on the MCP server is also counted in Google Analytics. What "
          "is sent is the tool's name, the client name the caller gives, and a random ID that changes every day. No IP "
          "address is sent, and no tool arguments (IDs, coordinates, addresses). The site's pages load no Google script.")
LAST = "Nothing is sold or shared with anyone else."

SECTIONS = [
    ("What is collected",
     ["Counts, per day: page views by page type, MCP requests, which tools were called, the client name an MCP client "
      "sends (for example \"claude-ai\"), the referring website's domain, crawler visits, rate-limit hits and errors.",
      "A daily count of distinct visitors, made from a random salt that is held in memory and replaced every day, so "
      "visitors can't be linked from one day to the next.",
      NO_THIRD_PARTY,
      "The form on the data-for-products page: if you send it, the name, email address, organization and message you "
      "type are stored so the message can be answered. It is the only place the site asks who you are."]),
    ("What is not stored",
     ["IP addresses: used in memory to apply the per-IP rate limits, then forgotten. They are never written to disk or "
      "to the analytics database.",
      "Addresses you type and points you share: used once to answer the lookup and not stored or logged. Tool "
      "arguments sent to the MCP server (IDs, coordinates, addresses) are not stored either; only the tool's name is counted."]),
    ("Third parties",
     ["U.S. Census Geocoder: a US address typed on the site, or sent to the lookup_address tool, goes to the Census Bureau's free geocoder to get its coordinates "
      "(census.gov privacy policy applies).",
      "OpenFreeMap and unpkg.com: the map demo loads basemap tiles from OpenFreeMap and the MapLibre library from "
      "unpkg, so your browser contacts them directly.",
      "Stripe: the Support link opens a Stripe payment page; Stripe handles any payment under its own privacy policy, "
      "and Boundary Atlas never sees card details.",
      "Railway hosts the server. Its request logs record the requested path and status, with an internal proxy address "
      "instead of your IP.",
      LAST]),
    ("Retention",
     ["Daily counts are kept so trends can be compared over time; they contain no personal data. Hosting request logs "
      "are kept for the hosting provider's standard log retention period. Download links for large GeoJSON sets expire "
      "after an hour; the files are generated on request and not kept. Messages sent through the data form are kept "
      "until you ask for them to be deleted."]),
    ("The data itself",
     ["Boundaries and officials come from public sources (U.S. Census Bureau, state and county election offices, "
      "Elections Canada, Statistics Canada, Open States, Wikidata, congress-legislators). Each record names its source "
      "and licence; call data_freshness for the list."]),
]


def page_html() -> str:
    email = os.environ.get("SUPPORT_EMAIL", "").strip()
    contact = (f'Questions or corrections: <a href="mailto:{E(email)}">{E(email)}</a>.' if email
               else "Questions or corrections: use the contact link on the home page.")
    parts = []
    for h, items in SECTIONS:
        if ga.enabled():
            items = [x for i in items for x in (([GOOGLE, i] if i == LAST else [WITH_GOOGLE if i == NO_THIRD_PARTY else i]))]
        parts.append(f"<h2>{E(h)}</h2><ul>" + "".join(f"<li>{E(i)}</li>" for i in items) + "</ul>")
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Privacy", None)])
    body = f"""{c_html}<h1>Privacy policy</h1>
<p class=lead>Boundary Atlas is free and needs no account. It counts usage per day to see what's useful, keeps no IP
addresses, stores no addresses you look up, and sets no cookies.</p>
{''.join(parts)}
<h2>Contact</h2><p>{contact}</p>
<p class=note>Last updated {E(UPDATED)}.</p>"""
    css = "<style>ul li{margin:6px 0}</style>"
    return pages.layout("Privacy policy | Boundary Atlas",
                        "What the Boundary Atlas site and MCP server collect: daily counts only, no IP addresses, no "
                        "stored lookups, no cookies.", "/privacy", css + body, [c_ld])


def register(mcp) -> None:
    @mcp.custom_route("/privacy", methods=["GET"])
    async def privacy(request: Request) -> Response:
        return HTMLResponse(page_html(), headers={"Cache-Control": "public, max-age=3600"})
