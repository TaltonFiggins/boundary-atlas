"""/local-officials-data: the council and county board district data, offered to teams building products on it.

The page states what is on file (live counts), how it is made and how to get it, and ends in a short form. The form
POSTs JSON to /api/enquiry. What is typed is stored in the `enquiries` table of the analytics database and shown on
/stats behind STATS_KEY; it is the only personal data the site keeps (see privacy.py). The sender's IP address is used
in memory for the per-IP limit (ENQUIRIES_PER_MINUTE, ENQUIRIES_PER_DAY) and never stored. A filled honeypot field is
answered as sent and dropped.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from election_atlas import analytics, demo, pages, site

E = pages.E
PATH = "/local-officials-data"
LOCAL = "('council_district', 'county_district')"
MAX_PER_DAY_ALL = 300     # across everyone: a flood stops here instead of filling the disk
LIMITER = None

NEEDS = [("bulk", "Bulk files of the districts and members"),
         ("api", "An API with higher limits"),
         ("coverage", "Cities or counties that aren't covered yet"),
         ("other", "Something else, or not sure yet")]
FIELDS = {"name": 120, "email": 200, "org": 160, "message": 4000}

GETS = [
    ("District lines", "Every council district, ward and county board district as GeoJSON, with its 2020 Census "
                       "residents and the government it belongs to."),
    ("Who holds the seat", "The sitting member's name and office, with the council's or board's website, where the "
                           "government publishes its members."),
    ("Address to district", "An address or point in a covered city or county returns its council district, county "
                            "board district and their members, with the congressional and state legislative "
                            "districts alongside."),
    ("The source on every record", "Each district names the GIS layer it came from and when it was read, so you can "
                                   "check it and cite it."),
]
MADE = [
    "Each map is the city's, county's or state's own GIS layer. Nothing is traced or estimated.",
    "A city or county is added only when its seats are elected by district. Councils elected at large are left out, "
    "so a district on file means a member answers for that area.",
    "Members are read from the government's own map layer or roster. Seats change after each election, and each "
    "record says when it was read.",
    "No national file of these districts exists. This one is put together a government at a time.",
]
USES = [
    ("Contact-your-official tools", "Send a supporter's message to the council member or county commissioner for their address."),
    ("Member and donor matching", "Tag every member of an association, union or chamber with their local districts."),
    ("Government relations", "See which local seats cover your sites, stores or service area, and who holds them."),
    ("Local news", "Put a reader's ward and council member next to a story, or map a result by district."),
]


def _limiter():
    global LIMITER
    if LIMITER is None:
        LIMITER = site._server().OpenLimiter("ENQUIRIES_PER_MINUTE", 3, "ENQUIRIES_PER_DAY", 10, 1, "messages")
    return LIMITER


# ---------- stored messages ----------

def _conn():
    conn = analytics.connect()
    conn.execute("CREATE TABLE IF NOT EXISTS enquiries (id INTEGER PRIMARY KEY, at TEXT NOT NULL, name TEXT NOT NULL, "
                 "email TEXT NOT NULL, org TEXT NOT NULL DEFAULT '', need TEXT NOT NULL DEFAULT '', message TEXT NOT NULL)")
    return conn


def clean(body) -> tuple[dict | None, str]:
    """(fields, '') for a message worth keeping, (None, why) otherwise."""
    if not isinstance(body, dict):
        return None, "Send the form as JSON."
    d = {k: " ".join(str(body.get(k) or "").split()) if k != "message" else str(body.get(k) or "").strip()
         for k in FIELDS}
    for k, cap in FIELDS.items():
        if len(d[k]) > cap:
            return None, f"That {'message' if k == 'message' else k} is too long (limit {cap:,} characters)."
    if not d["name"]:
        return None, "Add your name."
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]{2,}", d["email"]):
        return None, "Add an email address to reply to."
    if not d["message"]:
        return None, "Say what you're building or what you need."
    need = str(body.get("need") or "")
    d["need"] = need if need in dict(NEEDS) else ""
    return d, ""


def save(d: dict) -> bool:
    """Store one message. False when today's cap across everyone is reached."""
    now = datetime.now(UTC)
    conn = _conn()
    try:
        today = conn.execute("SELECT COUNT(*) FROM enquiries WHERE at >= ?", (now.strftime("%Y-%m-%d"),)).fetchone()[0]
        if today >= MAX_PER_DAY_ALL:
            return False
        conn.execute("INSERT INTO enquiries (at, name, email, org, need, message) VALUES (?, ?, ?, ?, ?, ?)",
                     (now.strftime("%Y-%m-%dT%H:%M:%SZ"), d["name"], d["email"], d["org"], d["need"], d["message"]))
        conn.commit()
        return True
    finally:
        conn.close()


def recent(limit: int = 100) -> list[dict]:
    """The latest messages, newest first (for /stats)."""
    conn = _conn()
    try:
        rows = conn.execute("SELECT at, name, email, org, need, message FROM enquiries ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [dict(zip(("at", "name", "email", "org", "need", "message"), r)) for r in rows]


# ---------- page ----------

def coverage() -> dict:
    db = pages._db()
    by = {r[0]: (r[1], r[2]) for r in db.execute(
        f"SELECT level, COUNT(DISTINCT parent_id), COUNT(*) FROM geographies WHERE level IN {LOCAL} GROUP BY level")}
    cities, city_d = by.get("council_district", (0, 0))
    counties, county_d = by.get("county_district", (0, 0))
    states = db.execute(f"SELECT COUNT(DISTINCT region) FROM geographies WHERE level IN {LOCAL}").fetchone()[0]
    named = db.execute("SELECT COUNT(DISTINCT o.geo_id) FROM officials o JOIN geographies x ON x.id = o.geo_id "
                       f"WHERE x.level IN {LOCAL}").fetchone()[0]
    return {"cities": cities, "counties": counties, "districts": city_d + county_d, "named": named, "states": states}


_SAMPLE: dict[str, tuple] = {}


def sample_city() -> tuple[str, str] | None:
    """(geo id, name) of the largest city with a short council whose every member is named. Kept for the life of
    the process: the atlas only changes with a restart."""
    key = str(site._server().DB_PATH)
    if key not in _SAMPLE:
        r = pages._db().execute(
            "SELECT p.id, p.name FROM geographies d JOIN geographies p ON p.id = d.parent_id "
            "LEFT JOIN officials o ON o.geo_id = d.id WHERE d.level = 'council_district' GROUP BY p.id "
            "HAVING COUNT(DISTINCT d.id) BETWEEN 2 AND 15 AND COUNT(DISTINCT o.geo_id) = COUNT(DISTINCT d.id) "
            "ORDER BY p.population DESC LIMIT 1").fetchone()
        _SAMPLE[key] = (r["id"], r["name"]) if r else ()
    return _SAMPLE[key] or None


CSS = """<style>
ul.plain{padding-left:20px;margin:0}ul.plain li{margin:7px 0}
.cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:13px 15px}
.card h3{margin:0 0 4px;font-size:16px}.card p{margin:0;color:var(--muted);font-size:15px}
form.enq{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px 18px 14px;display:grid;
grid-template-columns:1fr 1fr;gap:12px 14px;max-width:720px}
form.enq label{display:block;font-size:14px;font-weight:600}form.enq label.wide{grid-column:1/-1}
form.enq input,form.enq select,form.enq textarea{display:block;width:100%;margin-top:5px;font:inherit;font-weight:400;
color:var(--ink);background:#fff;border:1px solid #c9c6bc;border-radius:8px;padding:9px 11px}
form.enq textarea{resize:vertical;min-height:110px}
form.enq input:focus-visible,form.enq select:focus-visible,form.enq textarea:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
form.enq .row{grid-column:1/-1;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
form.enq button{border:0;cursor:pointer;font:inherit;font-weight:600;margin:0}form.enq button[disabled]{opacity:.6;cursor:default}
form.enq .hp{position:absolute;left:-9999px;width:1px;height:1px;overflow:hidden}
#enq-msg{font-size:14px;color:var(--muted)}#enq-msg.bad{color:#a4281b}
.sent{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--accent);border-radius:10px;padding:16px 18px;max-width:720px}
@media(max-width:640px){form.enq,.cards{grid-template-columns:1fr}}
</style>"""

SCRIPT = """<script>
(() => {
  const f = document.querySelector('#enq'), msg = document.querySelector('#enq-msg'), btn = f.querySelector('button');
  f.addEventListener('submit', async e => {
    e.preventDefault();
    if (!f.reportValidity()) return;
    const body = Object.fromEntries(new FormData(f));
    btn.disabled = true; msg.className = ''; msg.textContent = 'Sending…';
    try {
      const r = await fetch('/api/enquiry', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify(body)});
      const d = await r.json().catch(() => ({error: 'Server error (' + r.status + ').'}));
      if (!r.ok) { msg.className = 'bad'; msg.textContent = d.error || ('Error ' + r.status); btn.disabled = false; return; }
      const done = document.createElement('p'); done.className = 'sent'; done.setAttribute('role', 'status');
      done.textContent = 'Sent. The reply will come to ' + body.email + '.';
      f.replaceWith(done);
    } catch (err) { msg.className = 'bad'; msg.textContent = 'Couldn\\u2019t reach the server. Try again.'; btn.disabled = false; }
  });
})();
</script>"""


def form_html() -> str:
    needs = "".join(f'<option value="{E(v)}">{E(label)}</option>' for v, label in NEEDS)
    return f"""<form id=enq class=enq>
<label>Name <input name=name required maxlength={FIELDS['name']} autocomplete=name></label>
<label>Work email <input name=email type=email required maxlength={FIELDS['email']} autocomplete=email></label>
<label>Company or organization <input name=org maxlength={FIELDS['org']} autocomplete=organization></label>
<label>What you need <select name=need>{needs}</select></label>
<label class=wide>What you're building <textarea name=message required maxlength={FIELDS['message']} rows=5></textarea></label>
<label class=hp aria-hidden=true>Leave this empty <input name=website tabindex=-1 autocomplete=off></label>
<div class=row><button class=btn type=submit>Send</button><span id=enq-msg role=status></span></div>
</form>"""


def page_html() -> str:
    c = coverage()
    email = os.environ.get("SUPPORT_EMAIL", "").strip()
    answer = (f"Boundary Atlas has council districts and wards for {c['cities']:,} cities and towns and county board "
              f"districts for {c['counties']:,} counties across {c['states']} states, with the sitting member named for "
              f"{c['named']:,} of the {c['districts']:,} districts. Every map is an official GIS layer. If you're "
              "building a product that needs to know who represents an address locally, you can license it.")
    facts = "".join(f"<div class=fact><b>{n:,}</b><span>{E(label)}</span></div>" for n, label in (
        (c["cities"], "cities and towns"), (c["counties"], "counties"), (c["districts"], "districts"),
        (c["named"], "districts with the member named")))
    gets = "".join(f"<div class=card><h3>{E(t)}</h3><p>{E(d)}</p></div>" for t, d in GETS)
    uses = "".join(f"<div class=card><h3>{E(t)}</h3><p>{E(d)}</p></div>" for t, d in USES)
    made = "".join(f"<li>{E(m)}</li>" for m in MADE)
    s = sample_city()
    sample = pages.local_districts_html(s[0], heading=f"A sample: {s[1]}") if s else ""
    mail = f' Or write to <a href="mailto:{E(email)}">{E(email)}</a>.' if email else ""
    c_html, c_ld = pages.crumbs([("Home", "/"), ("City council and county board districts", "/local-districts"),
                                 ("Data for your product", None)])
    body = f"""{c_html}<h1>City council and county board data for your product</h1>
<p class=answer>{E(answer)}</p>
<p><a class=btn href="#ask">Ask about the data</a><a class="btn ghost" href="/local-districts">See every city and county covered</a></p>
<div class=facts>{facts}</div>
<h2>What's in it</h2><div class=cards>{gets}</div>
{sample}
<h2>How it's made</h2><ul class=plain>{made}</ul>
<h2>What teams build with it</h2><div class=cards>{uses}</div>
<h2>How to get it</h2>
<ul class=plain>
<li><b>Free, now:</b> the <a href="/lookup">address lookup</a> and the <a href="/#connect">MCP server</a>, with per-IP limits. Try them before you write.</li>
<li><b>On request:</b> bulk files of every district and member, an API without the public limits, updates after each election, and cities or counties added for you.</li>
<li>There is no price list yet. Say what you need and you'll get a price for that.</li>
</ul>
<h2 id=ask>Ask about the data</h2>
{form_html()}
<p class=note>What you send is stored so it can be answered, and used for nothing else. <a href="/privacy">Privacy</a>.{mail}</p>
{SCRIPT}"""
    title = "City council and county board district data for products | Boundary Atlas"
    desc = (f"License council districts, wards and county board districts for {c['cities']:,} US cities and towns and "
            f"{c['counties']:,} counties, with the sitting member for {c['named']:,} districts. From official GIS layers.")
    ld = [c_ld, {"@type": "Dataset", "name": "US city council and county board districts with sitting members",
                 "description": answer, "url": f"{site.base_url()}{PATH}", "spatialCoverage": "United States",
                 "keywords": ["city council districts", "wards", "county board districts", "local elected officials",
                              "GeoJSON"],
                 "creator": {"@type": "Organization", "name": "Boundary Atlas", "url": site.base_url()}}]
    return pages.layout(title, desc, PATH, CSS + body, ld)


def register(mcp) -> None:
    @mcp.custom_route(PATH, methods=["GET"])
    async def offer_page(request: Request) -> Response:
        return HTMLResponse(page_html(), headers={"Cache-Control": "public, max-age=900"})

    @mcp.custom_route("/api/enquiry", methods=["POST"])
    async def enquiry_api(request: Request) -> Response:
        client = demo.client_ip(request)
        ok, retry, reason = _limiter().acquire(client)
        if not ok:
            return JSONResponse({"error": reason, "retry_after_s": retry}, status_code=429,
                                headers={"Retry-After": str(retry)})
        try:
            raw = await request.body()
            if len(raw) > 20_000:
                return JSONResponse({"error": "That message is too long."}, status_code=413)
            try:
                body = json.loads(raw or b"null")
            except ValueError:
                body = None
            if isinstance(body, dict) and str(body.get("website") or "").strip():
                return JSONResponse({"ok": True})     # the hidden field was filled: a bot; say sent, keep nothing
            d, why = clean(body)
            if d is None:
                return JSONResponse({"error": why}, status_code=400)
            if not await run_in_threadpool(save, d):
                return JSONResponse({"error": "Too many messages today. Try again tomorrow."}, status_code=429)
            print("enquiry stored")                   # a marker in the host's log; nothing about the sender
            return JSONResponse({"ok": True})
        finally:
            _limiter().release(client)
