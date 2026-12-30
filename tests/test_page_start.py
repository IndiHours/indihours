"""After a change, the page starts at its message or the timer, and so does its title,
so screen readers read that first.

The script in base.html moves the focus. These tests check what it relies on.
"""
import re


def page(client, method, url, **data):
    return getattr(client, method)(url, data=data, follow_redirects=True).get_data(as_text=True)


def messages(html):
    return re.findall(r'<div class="flash (\w+)" tabindex="-1" role="(\w+)">([^<]*)</div>', html)


def start(html):
    found = re.search(r'<main id="main" tabindex="-1" data-title="[^"]*" data-start="([^"]+)">', html)
    return found and found[1]


def title(html):
    return re.search(r"<title>([^<]*)</title>", html)[1]


def test_titles_begin_with_the_message(client, make_project):
    """Screen readers read the title first when a page loads."""
    assert title(page(client, "post", "/clients/new", name="Acme")) == "Added client Acme. Clients and projects"
    html = page(client, "post", "/clients/new", name="Acme")
    assert title(html) == "Error: A client named Acme already exists. Clients and projects"
    assert 'data-title="Clients and projects"' in html  # what it goes back to
    assert title(page(client, "get", "/projects")) == "Clients and projects"
    project_id = make_project()
    client.get("/")
    assert title(page(client, "post", "/timer/start", project_id=project_id)) == "Timer running: Website. Today - IndiHours"
    assert title(page(client, "post", "/timer/pause")) == "On a break: Website. Today - IndiHours"
    assert title(page(client, "get", "/")) == "Today - IndiHours"


def test_messages_can_be_the_starting_point(client):
    assert messages(page(client, "post", "/clients/new", name="Acme")) == [("ok", "status", "Added client Acme.")]
    assert messages(page(client, "post", "/clients/new", name="Acme")) == [("error", "alert", "A client named Acme already exists.")]


def test_timer_buttons_start_the_page_at_the_timer(client, make_project):
    project_id = make_project()
    client.get("/")  # clears the messages from setting up
    for url, words in (("start", "Timer running:"), ("pause", "On a break:"), ("resume", "Timer running:")):
        html = page(client, "post", f"/timer/{url}", project_id=project_id)
        assert start(html) == "timer-title" and not messages(html)
        assert re.search(rf'<h2 id="timer-title" tabindex="-1"><span class="sr">{words}</span> Website', html)
    html = page(client, "post", "/timer/stop")
    assert not start(html) and messages(html)[0][0] == "ok"


def test_ordinary_visits_start_at_the_top(client, make_project):
    client.post("/timer/start", data={"project_id": make_project()})
    client.get("/")
    for url in ("/", "/projects", "/settings"):
        html = page(client, "get", url)
        assert not start(html) and not messages(html)
