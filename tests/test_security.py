"""Other websites open in the same browser can't change, read, or frame IndiHours."""
import threading

import pytest

import app as tracker

EVIL = "https://evil.example"


def client_count(query):
    return query("SELECT COUNT(*) AS n FROM clients")[0]["n"]


# --------------------------------------------------------------------------
# Cross-site request forgery: changes sent from other websites are refused
# --------------------------------------------------------------------------
@pytest.mark.parametrize("headers", [
    {"Origin": EVIL},
    {"Origin": "null"},                                # sandboxed frame or privacy redirect
    {"Origin": "http://127.0.0.1:8080"},               # another program on this computer
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},                   # same host name, different port
    {"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost"},  # either label is enough
    {"Referer": EVIL + "/page"},                       # older browsers: Referer only
])
def test_changes_from_other_websites_are_blocked(client, query, headers):
    resp = client.post("/clients/new", data={"name": "Planted"}, headers=headers)
    assert resp.status_code == 403
    assert "Nothing was changed" in resp.get_data(as_text=True)
    assert client_count(query) == 0


@pytest.mark.parametrize("headers", [
    {"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"},   # a form in IndiHours
    {"Origin": "http://localhost"},
    {"Referer": "http://localhost/projects"},
    {},                                                                # curl, scripts, tests
])
def test_changes_from_indihours_itself_are_allowed(client, query, headers):
    resp = client.post("/clients/new", data={"name": "Acme"}, headers=headers)
    assert resp.status_code == 302
    assert client_count(query) == 1


def test_works_at_127_0_0_1_with_a_port(client, query):
    resp = client.post("/clients/new", data={"name": "Acme"}, base_url="http://127.0.0.1:5056",
                       headers={"Origin": "http://127.0.0.1:5056", "Sec-Fetch-Site": "same-origin"})
    assert resp.status_code == 302
    assert client_count(query) == 1


def test_origin_must_match_the_port_in_use(client, query):
    resp = client.post("/clients/new", data={"name": "Acme"}, base_url="http://127.0.0.1:5056",
                       headers={"Origin": "http://127.0.0.1:5055"})
    assert resp.status_code == 403


def test_other_websites_cannot_quit_indihours(client, monkeypatch):
    stopped = threading.Event()
    monkeypatch.setitem(tracker.app.config, "QUIT", stopped.set)
    assert client.post("/quit", headers={"Origin": EVIL}).status_code == 403
    assert not stopped.wait(0.5)


def test_other_websites_cannot_move_the_data_folder(home_client, home, tmp_path):
    before = tracker.DB_PATH
    target = tmp_path / "attacker"
    target.mkdir()
    resp = home_client.post("/settings/data-folder", data={"folder": str(target)},
                            headers={"Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403
    assert tracker.DB_PATH == before
    assert not (target / "indihours.db").exists()


def test_page_views_are_not_blocked_by_origin_headers(client):
    # Reading needs no check here: browsers don't let other sites see the response.
    assert client.get("/projects", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200


# --------------------------------------------------------------------------
# DNS rebinding: only requests addressed to this computer are answered
# --------------------------------------------------------------------------
@pytest.mark.parametrize("base_url", [
    "http://evil.example:5055",
    "http://127.0.0.1.evil.example:5055",
    "http://192.168.1.20:5055",
])
@pytest.mark.parametrize("method", ["get", "post"])
def test_requests_for_other_host_names_are_refused(client, base_url, method):
    resp = getattr(client, method)("/reports.csv?kind=entries", base_url=base_url)
    assert resp.status_code == 403
    assert "only answers at 127.0.0.1 or localhost" in resp.get_data(as_text=True)


@pytest.mark.parametrize("base_url", ["http://127.0.0.1:5055", "http://localhost:5055", "http://LOCALHOST"])
def test_local_host_names_are_answered(client, base_url):
    assert client.get("/", base_url=base_url).status_code == 200


def test_ping_still_works_for_the_launcher(client):
    resp = client.get("/__indihours/ping", base_url="http://127.0.0.1:5055")
    assert resp.get_json()["app"] == "IndiHours"


# --------------------------------------------------------------------------
# Framing, and other response headers
# --------------------------------------------------------------------------
@pytest.mark.parametrize("url", ["/", "/settings", "/reports.csv", "/__indihours/ping"])
def test_security_headers(client, url):
    h = client.get(url).headers
    assert h["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["Referrer-Policy"] == "same-origin"
    assert h["Cross-Origin-Resource-Policy"] == "same-origin"


def test_blocked_responses_also_carry_headers(client):
    h = client.post("/clients/new", headers={"Origin": EVIL}).headers
    assert h["X-Frame-Options"] == "DENY"


def test_session_cookie_is_strict(client):
    client.post("/clients/new", data={"name": "Acme"})  # sets a flash message cookie
    cookie = client.get_cookie("session")
    assert cookie is not None and cookie.same_site == "Strict"
