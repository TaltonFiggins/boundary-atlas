"""The feedback pop-up on every page, and /api/feedback behind it.

Two ways in. A "Feedback" button on every page opens a box with a message and an optional email address. And once
per browser, a few seconds after a lookup finishes (the pages fire a `ba:lookup` event), a small question asks "Did
you find what you needed?": Yes and No are counted, No opens the box. The browser remembers it was asked in its local
storage (`ba:fb`), which is never sent.

A sent message is stored in the `feedback` table of the analytics database with the page it came from, the Yes/No
answer if there was one, and the email address if one was typed; it is shown on /stats behind STATS_KEY. A Yes or No
on its own is only counted (kind `feedback` in analytics.py), once per visitor per day. The sender's IP address is
used in memory for the per-IP limit (FEEDBACK_PER_MINUTE, FEEDBACK_PER_DAY) and never stored. A filled honeypot field
is answered as sent and dropped. Keep privacy.py in step.

People who use the server through an agent never see a page, so the same table also takes notes from the
send_feedback tool (server.py); those carry the page `mcp` and are limited per caller instead of per IP address.

This module imports nothing from the page modules at load, so pages.py, site.py and demo.py can all use widget_html.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from election_atlas import analytics

PATH = "/api/feedback"
AGENT_PAGE = "mcp"        # the `page` of a note sent through the send_feedback tool (server.py)
FIELDS = {"message": 4000, "email": 200, "page": 200}
MAX_PER_DAY_ALL = 300     # across everyone: a flood stops here instead of filling the disk
ASK_AFTER_MS = 6000       # how long the answer has to stay on screen before the question appears
ASK_WIDE_MS = 15000       # on the map page with the result panel beside the map: this long after the lookup
LIMITER = None


def _limiter():
    global LIMITER
    if LIMITER is None:
        from election_atlas import site
        LIMITER = site._server().OpenLimiter("FEEDBACK_PER_MINUTE", 5, "FEEDBACK_PER_DAY", 20, 1, "messages")
    return LIMITER


# ---------- stored messages ----------

def _conn():
    conn = analytics.connect()
    conn.execute("CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY, at TEXT NOT NULL, page TEXT NOT NULL DEFAULT '', "
                 "helpful TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '', message TEXT NOT NULL)")
    return conn


def clean(body) -> tuple[dict | None, str]:
    """(fields, '') for something worth acting on, (None, why) otherwise. A message may be empty when there is a
    Yes or No: that is a vote."""
    if not isinstance(body, dict):
        return None, "Send the form as JSON."
    d = {"message": str(body.get("message") or "").strip(), "email": "".join(str(body.get("email") or "").split()),
         "page": str(body.get("page") or "").strip()}
    for k in ("message", "email"):
        if len(d[k]) > FIELDS[k]:
            return None, f"That {k} is too long (limit {FIELDS[k]:,} characters)."
    if d["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]{2,}", d["email"]):
        return None, "That email address doesn't look right. Fix it or leave it empty."
    d["page"] = d["page"][:FIELDS["page"]] if re.fullmatch(r"/[\w\-./~%]*", d["page"]) else ""
    helpful = str(body.get("helpful") or "")
    d["helpful"] = helpful if helpful in ("yes", "no") else ""
    if not d["message"] and not d["helpful"]:
        return None, "Write a message first."
    return d, ""


def save(d: dict) -> bool:
    """Store one message. False when today's cap across everyone is reached."""
    now = datetime.now(UTC)
    conn = _conn()
    try:
        today = conn.execute("SELECT COUNT(*) FROM feedback WHERE at >= ?", (now.strftime("%Y-%m-%d"),)).fetchone()[0]
        if today >= MAX_PER_DAY_ALL:
            return False
        conn.execute("INSERT INTO feedback (at, page, helpful, email, message) VALUES (?, ?, ?, ?, ?)",
                     (now.strftime("%Y-%m-%dT%H:%M:%SZ"), d["page"], d["helpful"], d["email"], d["message"]))
        conn.commit()
        return True
    finally:
        conn.close()


def recent(limit: int = 100) -> list[dict]:
    """The latest messages, newest first (for /stats)."""
    conn = _conn()
    try:
        rows = conn.execute("SELECT at, page, helpful, email, message FROM feedback ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()
    return [dict(zip(("at", "page", "helpful", "email", "message"), r)) for r in rows]


# ---------- the pop-up ----------

# Where the button, the question and the box sit. The controls are Bootstrap's on the pages that load it.
CSS = """.fb-btn{position:fixed;right:1rem;bottom:1rem;z-index:1030}
#fb-ask{position:fixed;right:1rem;bottom:1rem;z-index:1031;width:min(20rem,calc(100vw - 2rem));background:#fff;color:#212529;border:1px solid #dee2e6;border-radius:.5rem;box-shadow:0 .5rem 1rem rgba(0,0,0,.15);padding:.75rem 1rem}
#fb-ask p{margin:0 0 .5rem;font-weight:500}#fb-ask div,#fb-form .fb-row{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem}
#fb-dialog{border:1px solid #dee2e6;border-radius:.5rem;padding:0;width:min(30rem,calc(100vw - 2rem));background:#fff;color:#212529;box-shadow:0 1rem 3rem rgba(0,0,0,.175)}
#fb-dialog::backdrop{background:rgba(0,0,0,.5)}#fb-form{display:block;padding:1.25rem;margin:0}
#fb-form h2{font-size:1.25rem;margin:0 0 1rem}#fb-form label{display:block;margin:0 0 .375rem}#fb-form textarea,#fb-form input{margin-bottom:1rem}
#fb-form .fb-hp{position:absolute;left:-9999px;width:1px;height:1px;overflow:hidden}
#fb-form .fb-note{font-size:.875em;color:#6c757d;margin:0 0 1rem}#fb-msg{font-size:.875em}#fb-msg.fb-err{color:#dc3545}
#fb-ask[hidden],.fb-btn[hidden]{display:none}
@media (max-width:575.98px){.fb-btn{position:static;display:block;margin:0 1rem 1rem auto}}"""

# The same controls for a page that doesn't load Bootstrap (the map), in Bootstrap's own values.
PLAIN_CSS = """.fb .btn{display:inline-block;font:inherit;font-weight:400;line-height:1.5;padding:.375rem .75rem;border:1px solid transparent;border-radius:.375rem;cursor:pointer;text-decoration:none;white-space:nowrap}
.fb .btn-sm{padding:.25rem .5rem;font-size:.875rem;border-radius:.25rem}
.fb .btn-primary{background:#0d6efd;border-color:#0d6efd;color:#fff}.fb .btn-primary:hover{background:#0b5ed7}
.fb .btn-outline-secondary{background:#fff;border-color:#6c757d;color:#6c757d}.fb .btn-outline-secondary:hover{background:#6c757d;color:#fff}
.fb .btn-link{background:none;color:#0d6efd;text-decoration:underline}.fb .btn:disabled{opacity:.65;cursor:default}
.fb .btn:focus-visible,.fb .form-control:focus{outline:0;box-shadow:0 0 0 .25rem rgba(13,110,253,.25)}
.fb .form-control{display:block;width:100%;font:inherit;line-height:1.5;padding:.375rem .75rem;color:#212529;background:#fff;border:1px solid #dee2e6;border-radius:.375rem}
.fb .form-control:focus{border-color:#86b7fe}#fb-form{font-size:1rem;line-height:1.5}
#fb-ask{bottom:2.5rem}"""   # the last rule keeps the question clear of the map's credit line

# The first line tells the server a browser ran this page (analytics.py counts a visit with no referrer as a person
# only after it): a scraper that reads pages without running them never sends it.
SCRIPT = """<script>try{if(navigator.sendBeacon)navigator.sendBeacon('/api/seen');else fetch('/api/seen',{method:'POST',keepalive:true})}catch(e){}</script>
<script>
(() => {
  const $ = s => document.querySelector(s);
  const dlg = $('#fb-dialog'), ask = $('#fb-ask'), form = $('#fb-form'), msg = $('#fb-msg'), send = form.querySelector('[type=submit]');
  const openers = document.querySelectorAll('[data-fb-open]');
  if (!dlg.showModal) { openers.forEach(b => b.hidden = true); return; }   // a browser without <dialog>: no pop-up
  const DEFAULT = $('#fb-label').textContent;
  let helpful = '', timer = null;
  const asked = () => { try { return !!localStorage.getItem('ba:fb'); } catch (e) { return true; } };   // storage blocked: never ask
  const remember = () => { try { localStorage.setItem('ba:fb', '1'); } catch (e) {} };
  const post = body => fetch('__PATH__', {method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({page: location.pathname, ...body})});
  const floating = $('.fb-btn');
  function closeAsk() { ask.hidden = true; if (floating) floating.hidden = false; }
  function open(label) {
    closeAsk(); $('#fb-label').textContent = label || DEFAULT; msg.textContent = ''; msg.className = '';
    if (!dlg.open) dlg.showModal();
    $('#fb-message').focus();
  }
  openers.forEach(b => b.addEventListener('click', e => { e.preventDefault(); open(); }));
  dlg.querySelectorAll('[data-fb-close]').forEach(b => b.addEventListener('click', () => dlg.close()));
  dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close(); });   // a click on the backdrop

  // Once per browser, after the answer to a lookup has been on screen for a few seconds. The answer is the map page's
  // #result or the lookup page's #out. With the result panel beside the map (wide screen) it is always in view, so
  // the wait runs from the lookup instead. The question never sits on the map's Layers box: it waits while that is open.
  const layers = $('#layers');
  let ready = false;
  const sync = () => {   // show it, unless it would land on the Layers box: then keep it away until they part
    if (!ready || dlg.open || asked()) return;
    if (floating) floating.hidden = true;
    ask.hidden = false;
    if (layers && !layers.hidden) {
      const a = ask.getBoundingClientRect(), l = layers.getBoundingClientRect();
      if (a.left < l.right && a.right > l.left && a.top < l.bottom && a.bottom > l.top) { ask.hidden = true; if (floating) floating.hidden = false; }
    }
  };
  if (layers) new MutationObserver(sync).observe(layers, {attributes: true, attributeFilter: ['class', 'hidden']});
  addEventListener('scroll', sync, {passive: true}); addEventListener('resize', sync);
  const arm = () => { ready = true; sync(); };
  document.addEventListener('ba:lookup', () => {
    if (timer || asked()) return;
    const answer = $('#result') || $('#out');
    if (!answer) { timer = setTimeout(arm, __ASK_AFTER_MS__); return; }
    if ($('#result') && matchMedia('(min-width: 861px)').matches) { timer = setTimeout(arm, __ASK_WIDE_MS__); return; }
    if (!window.IntersectionObserver) { timer = setTimeout(arm, __ASK_AFTER_MS__); return; }
    let seen = null;      // the answer must stay in view for the whole wait; leaving the screen starts it over
    timer = 1;
    new IntersectionObserver(entries => {
      const on = entries[entries.length - 1].isIntersecting;
      if (on && !seen) seen = setTimeout(arm, __ASK_AFTER_MS__);
      else if (!on && seen) { clearTimeout(seen); seen = null; }
    }, {rootMargin: '0px 0px -40% 0px'}).observe(answer);   // counts only once it is in the upper part of the screen
  });
  ask.querySelectorAll('[data-fb-vote]').forEach(b => b.addEventListener('click', () => {
    remember(); helpful = b.dataset.fbVote;
    if (helpful) post({helpful}).catch(() => {});
    if (helpful === 'no') return open('What were you looking for?');
    if (helpful !== 'yes') return closeAsk();
    $('#fb-ask-q').textContent = 'Thanks for letting us know.';
    ask.querySelector('div').innerHTML = '<button type=button class="btn btn-sm btn-outline-secondary">Add a comment</button><button type=button class="btn btn-sm btn-link">Close</button>';
    const [more, close] = ask.querySelectorAll('button');
    more.onclick = () => open(); close.onclick = closeAsk;
  }));

  form.addEventListener('submit', async e => {
    e.preventDefault();
    if (!form.reportValidity()) return;
    const body = Object.fromEntries(new FormData(form));
    send.disabled = true; msg.className = ''; msg.textContent = 'Sending…';
    try {
      const r = await post({...body, helpful});
      const d = await r.json().catch(() => ({error: 'Server error (' + r.status + ').'}));
      if (!r.ok) { msg.className = 'fb-err'; msg.textContent = d.error || ('Error ' + r.status); send.disabled = false; return; }
      remember();
      form.innerHTML = '<h2 id=fb-title>Sent. Thank you.</h2><div class=fb-row><button type=button class="btn btn-primary">Close</button></div>';
      form.querySelector('button').onclick = () => dlg.close();
      form.querySelector('button').focus();
      openers.forEach(b => b.hidden = true);
    } catch (err) { msg.className = 'fb-err'; msg.textContent = 'Couldn\\u2019t reach the server. Try again.'; send.disabled = false; }
  });
})();
</script>""".replace("__PATH__", PATH).replace("__ASK_AFTER_MS__", str(ASK_AFTER_MS)).replace("__ASK_WIDE_MS__", str(ASK_WIDE_MS))


def widget_html(bootstrap: bool = True, button: bool = True) -> str:
    """The pop-up's markup, styles and script, for the end of a page's body.

    bootstrap: the page loads Bootstrap; otherwise the controls' styles come with the pop-up.
    button: show the "Feedback" button in the bottom corner. A page that leaves it out opens the box from any element
    of its own that carries data-fb-open."""
    corner = ('<button type=button class="fb-btn btn btn-sm btn-light border shadow-sm" data-fb-open>Feedback</button>'
              if button else "")
    return f"""<div class=fb><style>{CSS}{"" if bootstrap else PLAIN_CSS}</style>
{corner}
<div id=fb-ask role=region aria-label="Feedback" hidden><p id=fb-ask-q>Did you find what you needed?</p>
<div><button type=button class="btn btn-sm btn-primary" data-fb-vote=yes>Yes</button><button type=button class="btn btn-sm btn-outline-secondary" data-fb-vote=no>No</button><button type=button class="btn btn-sm btn-link" data-fb-vote="">Not now</button></div></div>
<dialog id=fb-dialog aria-labelledby=fb-title><form id=fb-form>
<h2 id=fb-title>Send feedback</h2>
<label for=fb-message id=fb-label>What's missing, wrong or confusing?</label>
<textarea id=fb-message class=form-control name=message required maxlength={FIELDS['message']} rows=4></textarea>
<label for=fb-email>Email, if you'd like a reply (optional)</label>
<input id=fb-email class=form-control name=email type=email maxlength={FIELDS['email']} autocomplete=email>
<label class=fb-hp aria-hidden=true>Leave this empty <input name=website tabindex=-1 autocomplete=off></label>
<p class=fb-note>Your message is stored so it can be read, and used for nothing else. <a href="/privacy">Privacy</a>.</p>
<div class=fb-row><button class="btn btn-primary" type=submit>Send</button><button class="btn btn-outline-secondary" type=button data-fb-close>Cancel</button><span id=fb-msg role=status></span></div>
</form></dialog>{SCRIPT}</div>"""


# ---------- route ----------

def register(mcp) -> None:
    from election_atlas import demo

    @mcp.custom_route(PATH, methods=["POST"])
    async def feedback_api(request: Request) -> Response:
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
            ua = request.headers.get("user-agent", "")
            if analytics.bot_name(ua):
                return JSONResponse({"ok": True})     # a crawler pressing buttons: keep nothing
            if not d["message"]:                      # a Yes or No on its own: counted once per visitor per day
                if analytics.COLLECTOR.first_today("feedback", client, ua):
                    analytics.COLLECTOR.add("feedback", d["helpful"])
                return JSONResponse({"ok": True})
            if not await run_in_threadpool(save, d):
                return JSONResponse({"error": "Too many messages today. Try again tomorrow."}, status_code=429)
            analytics.COLLECTOR.add("feedback", "message")
            print("feedback stored")                  # a marker in the host's log; nothing about the sender
            return JSONResponse({"ok": True})
        finally:
            _limiter().release(client)
