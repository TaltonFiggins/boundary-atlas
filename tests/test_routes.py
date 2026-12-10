from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from election_atlas import server

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
MCP_HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


@pytest.fixture
def client():
    app = server.build_http_app("0.0.0.0")
    with TestClient(app, client=("203.0.113.7", 5000)) as c:
        yield c


def test_browser_visit_to_mcp_gets_a_page(client):
    r = client.get("/mcp", headers={"accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "MCP endpoint" in r.text and "not a web page" in r.text
    assert "claude mcp add --transport http boundary-atlas" in r.text
    for link in ('href="/#connect"', 'href="/demo?zip=60611"', 'href="/llms.txt"'):
        assert link in r.text
    assert "noindex" in r.text


@pytest.mark.parametrize("accept", ["text/html, application/json", "application/json"])
def test_non_browser_get_still_reaches_the_mcp_app(client, accept):
    r = client.get("/mcp", headers={"accept": accept} if accept else {})
    assert "MCP endpoint" not in r.text   # the protocol's own answer (an error), never the info page


@pytest.mark.parametrize("accept", ["text/event-stream", "text/html, text/event-stream"])
def test_event_stream_get_is_not_a_browser_visit(accept):
    scope = {"type": "http", "method": "GET", "headers": [(b"accept", accept.encode())]}
    assert not server.is_browser_visit(scope)
    assert not server.is_browser_visit({**scope, "method": "POST", "headers": [(b"accept", b"text/html")]})
    assert server.is_browser_visit({**scope, "method": "HEAD", "headers": [(b"accept", b"text/html")]})


def test_post_to_mcp_is_unchanged_even_with_html_in_accept(client):
    r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, "accept": "text/html, application/json, text/event-stream"})
    assert r.status_code == 200 and r.json()["result"]["serverInfo"]
    r = client.post("/mcp", json=INIT, headers={**MCP_HEADERS, "accept": "text/html"})
    assert "MCP endpoint" not in r.text


def test_initialize_works(client):
    r = client.post("/mcp", json=INIT, headers=MCP_HEADERS)
    assert r.status_code == 200 and "serverInfo" in r.json()["result"]


def test_unknown_path_gets_a_404_page_for_browsers(client):
    r = client.get("/nope", headers={"accept": "text/html,*/*;q=0.8"})
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    for link in ('href="/"', 'href="/lookup"', 'href="/demo?zip=60611"', 'href="/guides"'):
        assert link in r.text


def test_unknown_path_stays_plain_for_other_clients(client):
    for headers in ({}, {"accept": "application/json"}, {"accept": "*/*"}):
        r = client.get("/nope", headers=headers)
        assert r.status_code == 404 and r.text == "Not Found" and r.headers["content-type"].startswith("text/plain")
    r = client.post("/nope", headers={"accept": "text/html"})
    assert r.status_code == 404 and r.text == "Not Found"


def test_api_paths_keep_their_plain_404(client):
    for path in ("/demo/api/nope", "/api/nope", "/v1/nope"):
        r = client.get(path, headers={"accept": "text/html"})
        assert r.status_code == 404 and r.text == "Not Found"


def test_existing_not_found_pages_are_unchanged(client):
    r = client.get("/guides/nope", headers={"accept": "text/html"})
    assert r.status_code == 404 and "No such guide" in r.text


def test_warm_guides_builds_every_page_and_survives_errors(monkeypatch, capsys):
    built = []
    monkeypatch.setattr(server.guides, "guide_page", lambda slug: built.append(slug) or ("boom" == slug and 1 / 0))
    monkeypatch.setattr(server.guides, "guides_index", lambda: built.append("index"))
    monkeypatch.setattr(server.guides, "GUIDES", [type("G", (), {"slug": "a"}), type("G", (), {"slug": "boom"}),
                                                   type("G", (), {"slug": "c"})])
    server.warm_guides()
    assert built == ["a", "boom", "c", "index"]
    assert "guide warm-up skipped boom" in capsys.readouterr().out


def test_welcome_without_a_known_session_goes_home(client):
    for url in ("/welcome", "/welcome?session_id=cs_nope", "/welcome?session_id=junk"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/"


def test_welcome_still_shows_a_key_once_for_a_known_session(client, monkeypatch):
    keys = {"cs_real": "ea_live_test"}
    monkeypatch.setattr(server.billing, "reveal_key", lambda conn, sid: keys.pop(sid, None))
    r = client.get("/welcome?session_id=cs_real", follow_redirects=False)
    assert r.status_code == 200 and "ea_live_test" in r.text
    assert client.get("/welcome?session_id=cs_real", follow_redirects=False).status_code == 302


def test_dc_city_page_drops_ward_members_the_council_table_lists(monkeypatch):
    """With the city's council table on the page, DC's ward members are not repeated under Elected officials and
    the wards are not listed a third time as a legislative section."""
    from election_atlas import pages
    assert pages.legislative_section("DC", lambda level: "<table></table>", True) == ""
    assert "Council wards" in pages.legislative_section("DC", lambda level: "<table></table>", False)
