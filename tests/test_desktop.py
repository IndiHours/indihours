"""Running as a desktop app: finding a port, telling IndiHours apart from
other programs, quitting, and the icon."""
import os
import socket
import threading

import pytest

import app as tracker


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------
# Ping and Quit
# --------------------------------------------------------------------------
def test_ping_identifies_indihours(client):
    assert client.get("/__indihours/ping").get_json() == {"app": "IndiHours", "version": tracker.__version__}


def test_ping_works_while_data_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(tracker, "DATA_PROBLEM", "folder missing")
    monkeypatch.setattr(tracker, "open_data", lambda: None)
    assert client.get("/__indihours/ping").status_code == 200
    assert client.get("/entries").status_code == 302


def test_quit_calls_the_stop_hook_after_responding(client, monkeypatch):
    stopped = threading.Event()
    monkeypatch.setitem(tracker.app.config, "QUIT", stopped.set)
    resp = client.post("/quit")
    assert b"has stopped" in resp.data
    assert stopped.wait(2)


def test_quit_without_a_hook_explains(client, monkeypatch):
    monkeypatch.delitem(tracker.app.config, "QUIT", raising=False)
    resp = client.post("/quit", follow_redirects=True)
    assert "can&#39;t be stopped from here" in resp.get_data(as_text=True)


def test_power_button_is_on_every_page_only_when_quit_works(client, monkeypatch):
    monkeypatch.delitem(tracker.app.config, "QUIT", raising=False)
    body = client.get("/settings").get_data(as_text=True)
    assert f"IndiHours {tracker.__version__}" in body
    assert "Quit IndiHours" not in body
    monkeypatch.setitem(tracker.app.config, "QUIT", lambda: None)
    for path in ("/", "/entries", "/invoices", "/settings"):
        assert "Quit IndiHours</button>" in client.get(path).get_data(as_text=True)


# --------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------
def test_probe_free_port():
    assert tracker.probe(free_port()) == "free"


def test_probe_port_held_by_another_program():
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        assert tracker.probe(other.getsockname()[1], timeout=0.3) == "busy"


def test_probe_recognizes_running_indihours(db_path):
    server = tracker.make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert tracker.probe(server.server_port) == "indihours"
    finally:
        server.shutdown()


def test_starting_the_server_looks_up_no_network_names(db_path, monkeypatch):
    """On a Mac, a lookup can be slow and may bring up a "find devices on local
    networks" question, which IndiHours has no reason to ask."""
    def lookup(*args):
        raise AssertionError("looked up a network name")
    for name in ("getfqdn", "gethostbyaddr", "gethostbyname", "gethostname"):
        monkeypatch.setattr(socket, name, lookup)
    server = tracker.make_server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert server.server_port != 0
        assert tracker.probe(server.server_port) == "indihours"
    finally:
        server.shutdown()


@pytest.mark.parametrize("states, expected", [
    (["free"] * 10, (5055, False)),
    (["busy", "free", "free"] + ["free"] * 7, (5056, False)),        # another program has 5055
    (["busy", "free", "indihours"] + ["free"] * 7, (5057, True)),    # already running further up
    (["indihours"] + ["free"] * 9, (5055, True)),
    (["busy"] * 10, (None, False)),
])
def test_find_port(monkeypatch, states, expected):
    monkeypatch.setattr(tracker, "PORT", 5055)
    lookup = dict(zip(range(5055, 5065), states))
    monkeypatch.setattr(tracker, "probe", lambda port: lookup[port])
    assert tracker.find_port() == expected


# --------------------------------------------------------------------------
# Asking a running copy to quit (used by the Windows installer)
# --------------------------------------------------------------------------
def test_ask_to_quit_stops_a_running_copy(db_path, monkeypatch):
    server = tracker.make_server(0)
    stopped = threading.Event()
    monkeypatch.setitem(tracker.app.config, "QUIT", stopped.set)
    monkeypatch.setattr(tracker, "find_port", lambda: (server.server_port, True))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert tracker.ask_to_quit() is True
        assert stopped.wait(2)
    finally:
        server.shutdown()


def test_ask_to_quit_reports_when_it_cannot_ask(monkeypatch):
    port = free_port()
    monkeypatch.setattr(tracker, "find_port", lambda: (port, True))
    assert tracker.ask_to_quit() is False


def test_quit_option_does_not_open_or_create_a_database(tmp_path, monkeypatch):
    import launcher
    monkeypatch.setattr(tracker, "APP_DIR", str(tmp_path / "IndiHours"))
    monkeypatch.setattr(tracker, "open_data", lambda: pytest.fail("opened the database"))
    monkeypatch.setattr(tracker, "find_port", lambda: (5055, False))  # nothing is running
    assert launcher.main(["--quit"]) == 0
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------
# Icon
# --------------------------------------------------------------------------
@pytest.mark.parametrize("size", [16, 64, 256])
def test_icon_image(size):
    pytest.importorskip("PIL")
    from launcher import icon_image
    img = icon_image(size)
    assert img.size == (size, size) and img.mode == "RGBA"
    assert img.getpixel((size // 2, size // 2))[3] == 255  # solid in the middle


def test_small_icons_use_the_simpler_drawing():
    pytest.importorskip("PIL")
    from launcher import icon_image
    assert icon_image(32).tobytes() == icon_image(32, simple=True).tobytes() != icon_image(32, simple=False).tobytes()
    assert icon_image(64).tobytes() == icon_image(64, simple=False).tobytes()


def test_browser_tabs_show_the_icon(client):
    from urllib.parse import unquote
    text = client.get("/").get_data(as_text=True)
    assert unquote(text.split('<link rel="icon" href="data:image/svg+xml,')[1].split('"')[0]) == tracker.ICON
    with open(os.path.join(os.path.dirname(tracker.__file__), "site", "img", "icon.svg"), encoding="utf-8") as f:
        assert f.read().strip() == tracker.ICON  # the homepage uses the same one
