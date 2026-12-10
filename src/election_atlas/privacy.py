"""/privacy: what the hosted site and MCP server collect (directory listings need a privacy policy URL).

Keep this in step with analytics.py, demo.py (client_ip, geocode), lookup.py, offer.py (the stored form) and
feedback.py (the feedback box and the send_feedback tool).
SUPPORT_EMAIL, when set, is the contact address; otherwise the page points to the contact link only.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from election_atlas import ga, pages

E = pages.E
UPDATED = "December 10, 2026"
NO_THIRD_PARTY = "No cookies, no accounts, no advertising or tracking scripts, and no third-party analytics."
LAST = "Nothing is sold or shared with anyone else."
# What replaces NO_THIRD_PARTY, and the line added under "Third parties", while Google is in use:
# the page tag (pages.google_tag, GOOGLE_TAG_ID) and/or the server-sent MCP events (ga.py).
MCP_ONLY = "No cookies, no accounts, and no advertising or tracking scripts on the site's pages."
WITH_TAG = "No accounts and no advertising. The site's pages load Google Analytics, which sets cookies (see Third parties)."
GOOGLE_TAG = ("Google Analytics on the site's pages: your browser loads Google's tag, which sets cookies and tells Google "
              "which page you opened, the site you came from, and standard browser details; Google sees your IP address. "
              "Addresses you type and points you look up are kept out of the page address, so they are not sent; "
              "when a lookup finishes, Google is told only that one happened and whether it was a ZIP code, an address "
              "or a point.")
CLOUDFLARE = ("Cloudflare: the site sits behind Cloudflare's network, so your requests pass through it and Cloudflare sees "
              "your IP address. Its page-performance beacon also runs on the pages; Cloudflare describes it as "
              "cookie-less.")
NO_THIRD_PARTY_CF = ("No cookies, no accounts, no advertising or tracking scripts, and no third-party analytics other "
                     "than Cloudflare's page-performance beacon (see Third parties).")
GOOGLE_MCP = ("Google Analytics for the MCP server: each connection and tool call is also counted in Google Analytics. "
              "What is sent is the tool's name, the client name the caller gives, and a random ID that changes every "
              "day. No IP address is sent, and no tool arguments (IDs, coordinates, addresses).")

def cloudflare_proxy() -> bool:
    """Whether the site is served through Cloudflare's proxy. CLOUDFLARE_PROXY=1 (or 0) decides; unset, it is on
    when PUBLIC_URL's host is boundarymcp.com. Keep docs/internal/hosting.md in step."""
    v = os.environ.get("CLOUDFLARE_PROXY", "").strip().lower()
    if v:
        return v not in ("0", "false", "no", "off")
    host = (urlparse(os.environ.get("PUBLIC_URL", "")).hostname or "").lower()
    return host == "boundarymcp.com" or host.endswith(".boundarymcp.com")


def summary() -> str:
    """One line for llms.txt, true under the same conditions as the page below."""
    parts = ["daily counts" + ("" if pages.google_tag_id() else " only"), "no IP addresses kept", "no stored lookups"]
    parts.append("pages load Google Analytics, which sets cookies" if pages.google_tag_id() else "no cookies")
    if cloudflare_proxy():
        parts.append("requests pass through Cloudflare")
    return "; ".join(parts)


# Counted only while the site is served through Cloudflare, which is what supplies the place and the network number.
WHERE = ("Where use comes from, counted per day for page views, lookups, API calls and MCP tool calls: the country, US "
         "state and city Cloudflare works out from a request's IP address, and the network's number, which names an "
         "organisation (a phone company, a university, a cloud provider), not a person. These are numbers of calls, "
         "never lists of visitors. A city is named only if 10,000 or more people live there; smaller places count under "
         "their state. Calls from cloud or hosting networks are counted as that, with no place.")

SECTIONS = [
    ("What is collected",
     ["Counts, per day: page views by page type, MCP requests, which tools were called, the client name an MCP client "
      "sends (for example \"claude-ai\"), the referring website's domain, crawler visits, clicks on the Support link, Yes and No answers to the feedback question, rate-limit hits and errors.",
      WHERE,
      "What is asked for, counted per day: the level a lookup, API call or tool call asks for (such as county), "
      "whether it asks for elected officials, and the state or province of the answer.",
      "A daily count of distinct visitors, made from a random salt that is held in memory and replaced every day, so "
      "visitors can't be linked from one day to the next.",
      NO_THIRD_PARTY,
      "The form on the data-for-products page: if you send it, the name, email address, organization and message you "
      "type are stored so the message can be answered.",
      "The feedback box: if you send it, your message and the page you were on are stored so it can be read, with "
      "your email address if you chose to give one. After a lookup the site may ask once whether you found what you "
      "needed; your browser keeps a note that it asked, so it doesn't ask again, and that note is not sent anywhere.",
      "The send_feedback tool on the MCP server: when an agent calls it, the note it sends is stored so it can be "
      "read, with an email address only if one was given for a reply.",
      "That form, the feedback box and the send_feedback tool are the only places that ask who you are, and in "
      "the last two it is optional."]),
    ("What is not stored",
     ["IP addresses: used in memory to apply the per-IP rate limits, then forgotten. They are never written to disk or "
      "to the analytics database.",
      "Addresses you type and points you share: used once to answer the lookup and not stored or logged. Tool "
      "arguments sent to the MCP server (IDs, coordinates, addresses) are not stored either; what is counted is the tool's name, "
      "the level asked for, whether officials were asked for, and the two-letter state or province of the answer. "
      "The one exception is the send_feedback tool: the note an agent sends with it is stored, as described above.",
      "The JSON API (/v1/address and /v1/point): the address or point you send is used once to answer and is not "
      "stored or logged, and neither is your IP address; calls are counted per day in the same way as tool calls.",
      "Lists you match (the /match page, /v1/batch and the match_addresses tool): the file or list is held in memory "
      "while it is matched and then dropped; it is not stored, logged or cached, only its address fields are sent to "
      "the U.S. Census Geocoder, and the only record kept is a daily count of batches and rows."]),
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
      "after an hour; the files are generated on request and not kept. Messages sent through the data form and the feedback box are kept "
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
    tag, mcp_events = bool(pages.google_tag_id()), ga.enabled()
    cf = cloudflare_proxy()
    google = ([GOOGLE_TAG] if tag else []) + ([GOOGLE_MCP] if mcp_events else [])
    third = google + ([CLOUDFLARE] if cf else [])
    parts = []
    for h, items in SECTIONS:
        if not cf:
            items = [i for i in items if i is not WHERE]
        if third or cf:
            items = [x for i in items for x in ((third + [i]) if i == LAST else
                                                [(WITH_TAG if tag else MCP_ONLY if google else NO_THIRD_PARTY_CF)
                                                 if i == NO_THIRD_PARTY else i])]
        parts.append(f"<h2>{E(h)}</h2><ul>" + "".join(f"<li>{E(i)}</li>" for i in items) + "</ul>")
    cookies = ("Its pages use Google Analytics, which sets cookies." if tag else "It sets no cookies.")
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Privacy", None)])
    body = f"""{c_html}<h1>Privacy policy</h1>
<p class=lead>Boundary Atlas is free and needs no account. It counts usage per day to see what's useful, keeps no IP
addresses and stores no addresses you look up. {cookies}</p>
{''.join(parts)}
<h2>Contact</h2><p>{contact}</p>
<p class=note>Last updated {E(UPDATED)}.</p>"""
    css = "<style>ul li{margin:6px 0}</style>"
    return pages.layout("Privacy policy | Boundary Atlas",
                        "What the Boundary Atlas site and MCP server collect: daily counts, no IP addresses kept, no "
                        "stored lookups." + ("" if tag else " No cookies."), "/privacy", css + body, [c_ld])


def register(mcp) -> None:
    @mcp.custom_route("/privacy", methods=["GET"])
    async def privacy(request: Request) -> Response:
        return HTMLResponse(page_html(), headers={"Cache-Control": "public, max-age=3600"})
