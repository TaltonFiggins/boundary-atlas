"""/lookup: type an address (or share your location) and see your city, county, ZIP, districts and precinct.

The page is plain HTML (crawlable, with an FAQ) plus a small script that POSTs to /api/address. The address goes in the
request body, never the URL, so it doesn't land in access logs; it is sent to the U.S. Census Geocoder and not stored.
US addresses are geocoded by the Census Geocoder; a shared location works in Canada too (province, riding, polling
division). Limited per IP (LOOKUP_PER_MINUTE, LOOKUP_PER_DAY).
"""

from __future__ import annotations

import json

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from election_atlas import demo, pages, site
from election_atlas import rosters

E = pages.E

US_ORDER = [("place", "City or town"), ("council_district", "City council district"), ("county", "County"),
            ("county_district", "County board district"), ("county_subdivision", "Town or township"),
            ("zcta", "ZIP code"), ("congressional_district", "Congressional district"),
            ("state_senate_district", "State senate district"), ("state_house_district", "State house district"),
            ("precinct", "Voting precinct"), ("school_district_unified", "School district"),
            ("school_district_elementary", "Elementary school district"),
            ("school_district_secondary", "High school district"), ("metro_area", "Metro area"),
            ("tribal_area", "Tribal area"), ("state", "State")]
CA_ORDER = [("census_subdivision", "Municipality"), ("census_division", "Census division"),
            ("federal_electoral_district", "Federal riding"), ("polling_division", "Federal polling division"),
            ("provincial_electoral_district", "Provincial electoral district"),
            ("provincial_polling_division", "Provincial polling division"), ("province", "Province")]

FAQ = [
    ("What congressional district am I in?",
     "Type your street address above. The lookup finds your address's coordinates with the free U.S. Census Geocoder, "
     "then checks them against the congressional district maps in force for the November 3, 2026 election, including "
     "the 2025–26 mid-decade redraws."),
    ("What are my state senate and state house districts?",
     "The same lookup returns your state senate and state house (assembly, house of delegates) districts under the "
     "2026 legislative maps. Nebraska has a single-house legislature, so it shows only one."),
    ("What is my voting precinct?",
     "The lookup shows the precinct your address falls in, from the current official precinct file where your state "
     "or county publishes one, else the 2020 Census voting district. Confirm your polling place with your county "
     "election office; precinct lines change between elections."),
    ("Who is my city council member or county supervisor?",
     "In the largest cities and counties the lookup shows your city council district or ward and your county board "
     "district, with the member's name, from the city's or county's own district map. Seats change after each "
     "election, so the card links to the council's website to confirm. Elsewhere it links the council's page where "
     "known."),
    ("Am I inside city limits?",
     "If your address is inside an incorporated city, town or village, the lookup names it. In New Jersey, "
     "Pennsylvania, New York, New England, Michigan, Minnesota and Wisconsin, towns and townships are the local "
     "government, so an address outside any city shows its town or township instead. Elsewhere, a "
     "Census-designated place, or no city at all, means an unincorporated area served by the county."),
    ("Does this work in Canada?",
     "Use \"Use my location\": it returns your province, federal riding, federal polling division and provincial "
     "district. Typed addresses are US-only for now, because the free geocoder covers the US."),
    ("Do you keep my address?",
     "No. Your address is sent to the U.S. Census Geocoder to find its coordinates, and the answer comes back to your "
     "browser. Boundary Atlas doesn't store it or put it in any log."),
]

LIMITER = None


def _limiter():
    global LIMITER
    if LIMITER is None:
        LIMITER = site._server().OpenLimiter("LOOKUP_PER_MINUTE", 10, "LOOKUP_PER_DAY", 300, 2, "address lookups")
    return LIMITER


def _link(r: dict) -> str | None:
    lvl = r["level"]
    if lvl == "place":
        slug = pages.city_slug(r["id"])
        return f"/city/{r['region'].lower()}/{slug}" if slug else None
    if lvl == "zcta":
        return f"/zip/{r['code']}"
    if lvl == "congressional_district":
        return f"/congressional-district/{pages.cd_slug(r['code'], r['region'])}"
    if lvl == "state":
        return f"/state/{r['region'].lower()}"
    return None


def _name(r: dict) -> str:
    lvl = r["level"]
    if lvl == "congressional_district":
        return f"{pages.cd_label(r['code'], r['region'])} ({pages.cd_label(r['code'], r['region'], True)})"
    if lvl in ("state_senate_district", "state_house_district"):
        return pages.leg_label(lvl, r["name"], r["region"])
    if lvl == "zcta":
        return r["code"]
    return r["name"]


def describe(lat: float, lon: float) -> dict:
    """locate_point, arranged as cards a person can read."""
    S = site._server()
    loc = S.locate_point(lat, lon)
    if loc.get("error"):
        raise demo.DemoError(loc["error"])
    rows = loc["results"]
    by = {}
    for r in rows:
        by.setdefault(r["level"], r)
    if not rows:
        raise demo.DemoError("That spot isn't in the US or Canada.", 404)
    country = "CA" if any(r["id"].startswith("ca:") for r in rows) and not any(r["id"].startswith("us:") for r in rows) else "US"
    town = by.get("county_subdivision")
    town_is_city = bool(town and not by.get("place") and not pages.statistical(town["name"])
                        and town["id"].rsplit(":", 1)[1][:2] in pages.MUNICIPAL_TOWNSHIP_STATES)
    items = []
    dc_ward_shown = bool(by.get("council_district") and pages.ward_no(by["council_district"]["id"]) is not None
                         and by.get("state_senate_district") and pages.is_dc_ward(by["state_senate_district"]["id"])
                         and pages.ward_no(by["council_district"]["id"]) == pages.ward_no(by["state_senate_district"]["id"]))
    for lvl, label in (CA_ORDER if country == "CA" else US_ORDER):
        r = by.get(lvl)
        if lvl == "state_senate_district" and r:
            label = pages.level_name(lvl, r["id"])   # DC's council ward
            if dc_ward_shown:
                continue   # the city council district row already shows the same ward
        if lvl == "place" and not r:
            if town_is_city:   # the township is the municipality: show it as the city, once
                items.append({"label": label, "name": _name(town), "detail": "", "url": _link(town), "id": town["id"]})
            else:
                items.append({"label": label, "name": "Not inside a city or town (unincorporated)", "detail": "", "url": None})
            continue
        if lvl == "county_subdivision" and r and (town_is_city or pages.statistical(r["name"]) or (
                by.get("place") and pages.place_name(r["name"]) == by["place"]["name"])):
            continue   # shown as the city, Census-made, or the same as the city ("Washington city" under Washington)
        if not r:
            continue
        detail = []
        if lvl == "place":
            extra = S.db().execute("SELECT extra FROM geographies WHERE id = ?", (r["id"],)).fetchone()
            ex = json.loads(extra[0] or "{}") if extra else {}
            if ex.get("incorporated") is False:
                detail.append("Census-designated place (unincorporated)")
        if lvl in ("council_district", "county_district"):
            ex = json.loads(S.db().execute("SELECT extra FROM geographies WHERE id = ?", (r["id"],)).fetchone()[0] or "{}")
            detail.append(" ".join(x for x in (ex.get("of"), ex.get("body")) if x))
        if lvl == "precinct":
            detail.append("2020 Census voting district (no current file for this county)"
                          if r.get("source_id") == "us-census-vtd-2020" else "Current official precinct")
        if r.get("approximate"):
            detail.append(f"nearest match, about {r.get('distance_m', 0):,} m away")
        items.append({"label": label, "name": _name(r), "detail": "; ".join(detail), "url": _link(r), "id": r["id"]})
    city = by.get("place") or (town if town_is_city else None)   # the municipality: a city, or a township
    if country == "US":
        geos = ([city["id"]] if city else []) + [
            by[l]["id"] for l in ("council_district", "county", "county_district", "congressional_district", "state",
                                  "state_senate_district", "state_house_district") if l in by]
        names = {r["id"]: r["name"] for r in rows}
        for o in pages.dedupe_dc_wards(S.officials_for(geos)):
            party = pages.PARTY.get(o.get("party") or "", o.get("party") or "")
            caveat = None
            local = o["geo_id"].startswith(("us:council_district:", "us:county_district:"))
            if o.get("note") and not local:
                caveat = rosters.caveat(o)
            detail = " · ".join(x for x in (o.get("phone") or "", caveat) if x)
            if city and o["geo_id"] == city["id"]:
                detail = " · ".join(x for x in (city["name"], detail) if x)
            if local or o["geo_id"].startswith(("us:state_senate_district:", "us:state_house_district:")):
                dname = names.get(o["geo_id"], "")
                detail = " · ".join(x for x in (dname, detail) if x)
            items.append({"label": pages.office_title(o["office"], o["geo_id"]), "name": o["name"] + (f" ({party})" if party else ""),
                          "detail": detail, "url": o.get("website"), "id": o["id"], "external": True,
                          "kind": "official", "phone": o.get("phone"), "contact": o.get("contact_form")})
    units = {"place": city, "county": by.get("county"), "census_subdivision": by.get("census_subdivision")}
    links = S.links_for([u["id"] for u in units.values() if u])
    for lvl, label in (("place", "City website"), ("county", "County website"), ("census_subdivision", "Municipal website")):
        u = units[lvl]
        if u:
            for l in links.get(u["id"], []):
                if l["kind"] == "council":
                    items.append({"label": "City council", "name": l.get("label") or "City council", "detail": "",
                                  "url": l["url"], "id": u["id"], "external": True, "kind": "link"})
                if l["kind"] == "website":
                    items.append({"label": label, "name": l["url"].split("//", 1)[-1].rstrip("/"), "detail": u["name"],
                                  "url": l["url"], "id": u["id"], "external": True, "kind": "link"})
    return {"lat": lat, "lon": lon, "country": country, "items": items}


def run(body: dict) -> dict:
    address = " ".join(str(body.get("address") or "").split())
    if address:
        if not 5 <= len(address) <= 200:
            raise demo.DemoError("Type a street address with city and state, e.g. 233 S Wacker Dr, Chicago, IL.")
        geo = demo.geocode(address)
        out = describe(geo["lat"], geo["lon"])
        out["matched_address"] = geo["matched_address"]
        return out
    try:
        lat, lon = float(body["lat"]), float(body["lon"])
    except (KeyError, TypeError, ValueError):
        raise demo.DemoError("Send an address, or lat and lon.")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise demo.DemoError("lat must be -90..90 and lon -180..180.")
    return describe(round(lat, 5), round(lon, 5))


WIDGET_CSS = ""   # the widget uses Bootstrap classes only

EXAMPLES = [("Willis Tower, Chicago", "233 S Wacker Dr, Chicago, IL 60606"),
            ("Seattle City Hall", "600 4th Ave, Seattle, WA 98104"),
            ("The White House", "1600 Pennsylvania Ave NW, Washington, DC 20500")]


def widget_html(examples: bool = True) -> str:
    """The address form, example buttons (examples=True), results area and script. Used on /lookup, the home page and
    place pages that span districts. The address is POSTed in the body (never a URL), so it stays out of logs and
    history."""
    tries = " · ".join(f'<button type=button class="btn btn-link btn-sm p-0 align-baseline" data-addr="{E(addr)}">{E(label)}</button>'
                       for label, addr in EXAMPLES)
    return """<form id=f class="lookup row g-2" autocomplete=on>
  <label for=addr class=visually-hidden>Street address</label>
  <div class="col-12 col-md"><input id=addr class=form-control name=address type=text autocomplete="street-address" placeholder="233 S Wacker Dr, Chicago, IL 60606" maxlength=200 required></div>
  <div class=col-auto><button class="btn btn-primary" type=submit>Map it</button></div>
  <div class=col-auto><button class="btn btn-outline-secondary" type=button id=geo>Use my location</button></div>
</form>
""" + ('<div class="try note mt-2">Try: ' + tries + "</div>" if examples else "") + """
<div id=msg class="note mt-2" role=status></div>
<div id=out></div>
<script>
(() => {
  const $ = s => document.querySelector(s);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let busy = false;
  async function go(body, label) {
    if (busy) return; busy = true;
    $('#msg').textContent = 'Looking up ' + label + '…'; $('#out').innerHTML = '';
    try {
      const r = await fetch('/api/address', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body)});
      const d = await r.json().catch(() => ({error: 'Server error (' + r.status + ').'}));
      if (!r.ok) { $('#msg').textContent = d.error || ('Error ' + r.status); return; }
      if (!d.matched_address && d.country === 'US') { location.href = `/demo?lat=${d.lat}&lon=${d.lon}`; return; }
      $('#msg').textContent = d.matched_address ? 'Matched: ' + d.matched_address : 'Your location';
      // with Google's tag on the page: count a finished lookup; only its kind is sent, never the address or point
      window.gtag?.('event', 'lookup_done', {lookup_type: 'address' in body ? 'address' : 'point'});
      document.dispatchEvent(new Event('ba:lookup'));   // the feedback question may follow (feedback.py)
      $('#out').innerHTML = '<table class="table mt-3"><tbody>' + d.items.map(i => `<tr><th scope=row class="fw-normal text-body-secondary">${esc(i.label)}</th>
        <td>${i.url ? `<a href="${esc(i.url)}"${i.external ? ' rel="nofollow noopener" target="_blank"' : ''}>${esc(i.name)}</a>` : esc(i.name)}${i.detail ? `<div class=note>${esc(i.detail)}</div>` : ''}</td></tr>`).join('') + '</tbody></table>'
        + `<p><a class="btn btn-outline-secondary" href="/demo?lat=${d.lat}&lon=${d.lon}">See it on the map</a></p>`;
    } catch (e) { $('#msg').textContent = 'Couldn\\u2019t reach the server. Try again.'; }
    finally { busy = false; }
  }
  // A typed address opens the map, which shows the same answer beside it. It is handed over in this tab's
  // session storage, not in the URL; if the browser blocks that, the cards are shown here instead.
  function toMap(a) {
    try { sessionStorage.setItem('ba:q', a); } catch (e) { return false; }
    location.href = '/demo'; return true;
  }
  $('#f').onsubmit = e => { e.preventDefault(); const a = $('#addr').value.trim(); if (a && !toMap(a)) go({address: a}, a); };
  $('#geo').onclick = () => {
    if (!navigator.geolocation) { $('#msg').textContent = 'Your browser can\\u2019t share a location.'; return; }
    $('#msg').textContent = 'Asking your browser for your location…';
    navigator.geolocation.getCurrentPosition(p => go({lat: p.coords.latitude, lon: p.coords.longitude}, 'your location'),
      () => { $('#msg').textContent = 'Location not shared. Type an address instead.'; }, {timeout: 10000});
  };
})();
</script>
<script>document.querySelectorAll('.try button').forEach(b => b.onclick = () => {
  const i = document.querySelector('#addr'); i.value = b.dataset.addr; document.querySelector('#f').requestSubmit(); });</script>"""


def page_html() -> str:
    base = site.base_url()
    faq_html = "".join(f"<details><summary>{E(q)}</summary><p>{E(a)}</p></details>" for q, a in FAQ)
    c_html, c_ld = pages.crumbs([("Home", "/"), ("Look up an address", None)])
    body = f"""{c_html}<h1>What city, county and districts am I in?</h1>
<p class=lead>Type an address to see it on the map with its city, county, ZIP code, congressional district, state
senate and state house districts, voting precinct and who represents it, using the maps in force for the November 3,
2026 election. Free, and your address isn't stored.</p>
{widget_html()}
<p class=note>Have a list of addresses? <a href="/match">Match a whole file</a> to districts and officials.</p>
<h2>What you'll see</h2>
<p>The address on a map, with your city or town (or that you're in an unincorporated area), county, ZIP code,
congressional district, state senate and state house districts, and voting precinct. In the largest cities and
counties you also get your city council district or ward and your county board district. In Canada, "Use my location"
shows your province, federal riding and polling division.</p>
<p class=note>Officials shown: members of Congress serving now and the members-elect who take office on January 3, 2027, state
legislators, the mayor where known, and the city council member and county supervisor or commissioner where their district maps are on file.
For your polling place, check your county election office.</p>
<h2>Questions</h2>{faq_html}
{pages.mcp_box('locate_point(lat=41.8786, lon=-87.6362)', "Your AI agent can do this for any address, or thousands of them.")}
"""
    ld = [c_ld, pages.faq_ld(FAQ),
          {"@type": "WebApplication", "name": "Boundary Atlas address lookup", "url": f"{base}/lookup",
           "applicationCategory": "UtilitiesApplication", "operatingSystem": "Any", "isAccessibleForFree": True,
           "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
           "description": "Find the city, county, ZIP code, congressional and state legislative districts and voting "
                          "precinct for any US address."}]
    extra_css = WIDGET_CSS
    title = "What district am I in? Look up your city, county, districts and precinct by address"
    desc = ("Free address lookup: city, county, ZIP code, congressional district, state senate and state house districts "
            "and voting precinct for any US address, using the 2026 maps.")
    return pages.layout(title, desc, "/lookup", extra_css + body, ld)


def register(mcp) -> None:
    @mcp.custom_route("/lookup", methods=["GET"])
    async def lookup_page(request: Request) -> Response:
        return HTMLResponse(page_html(), headers={"Cache-Control": "public, max-age=900"})

    @mcp.custom_route("/api/address", methods=["POST"])
    async def address_api(request: Request) -> Response:
        client = demo.client_ip(request)
        ok, retry, reason = _limiter().acquire(client)
        if not ok:
            return JSONResponse({"error": reason, "retry_after_s": retry}, status_code=429,
                                headers={"Retry-After": str(retry)})
        try:
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError
            except Exception:
                return JSONResponse({"error": "Send JSON: {\"address\": \"...\"} or {\"lat\": ..., \"lon\": ...}."},
                                    status_code=400)
            out = await run_in_threadpool(run, body)
            return JSONResponse(out, headers={"Cache-Control": "no-store"})
        except demo.DemoError as e:
            return JSONResponse({"error": str(e)}, status_code=e.status)
        finally:
            _limiter().release(client)
