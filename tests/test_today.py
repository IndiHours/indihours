"""The Today page: greeting, setup checklist and what shows when."""
import re

import pytest

import app as tracker
from conftest import send_invoice


def today(client):
    return client.get("/").get_data(as_text=True)


def add_project(client):
    client.post("/clients/new", data={"name": "Acme"})
    client.post("/projects/new", data={"client_id": 1, "name": "Website", "default_rate": "100"})


def add_entry(client):
    client.post("/entries/new", data={"project_id": 1, "entry_date": "2026-12-01", "minutes": "60", "rate": "100"})


@pytest.mark.parametrize("hour, words", [(0, "evening"), (4, "evening"), (5, "morning"), (11, "morning"),
                                         (12, "afternoon"), (16, "afternoon"), (17, "evening"), (23, "evening")])
def test_greeting(hour, words):
    assert tracker.greeting(hour) == f"Good {words}"


def test_checklist_ticks_off_steps_and_leaves_once_time_is_logged(client):
    page = today(client)
    assert "get you set up" in page and page.count('<li class="done">') == 0
    assert "What are you working on?" not in page  # nothing to time yet
    client.post("/clients/new", data={"name": "Acme"})
    assert today(client).count('<li class="done">') == 1
    client.post("/projects/new", data={"client_id": 1, "name": "Website", "default_rate": "100"})
    page = today(client)
    assert page.count('<li class="done">') == 2 and "What are you working on?" in page
    client.post("/settings/business", data={"name": "Jordan Lee", "due_days": "30"})
    assert today(client).count('<li class="done">') == 3
    add_entry(client)
    page = today(client)
    assert "get you set up" not in page and "Website" in page


def test_checklist_makes_way_for_a_running_timer(client):
    add_project(client)
    client.post("/timer/start", data={"project_id": 1})
    page = today(client)
    assert "get you set up" not in page and 'id="clock"' in page


def test_all_projects_archived(client):
    add_project(client)
    add_entry(client)
    client.post("/projects/1/edit", data={"client_id": 1, "name": "Website", "default_rate": "100"})
    page = today(client)
    assert "All your projects are archived" in page and "What are you working on?" not in page


@pytest.mark.parametrize("path", [
    "/", "/entries?month=all", "/entries/1/edit", "/entries/products?month=all", "/products/1/edit", "/expenses?month=all", "/expenses/1/edit",
    "/projects", "/clients/1/edit", "/projects/1/edit", "/invoices", "/invoices/new", "/invoices/new?client_id=1", "/invoices/2",
    "/invoices/2/add", "/invoices/2/product", "/invoices/2/send", "/invoices/2/edit", "/invoices/2/describe", "/invoices/drafts",
    "/invoices/1", "/reports?mode=year&year=2026", "/settings"])
def test_every_label_names_one_field(client, path):
    add_project(client)
    client.post("/expenses/categories/new", data={"name": "Travel"})
    client.post("/settings/payments/new", data={"name": "Venmo", "link": "venmo.com/u/me"})
    client.post("/settings/payments/new", data={"name": "Check"})
    for name in ("Design", "Build"):
        client.post("/projects/1/tasks/new", data={"name": name})
    for _ in range(2):
        client.post("/products/new", data={"for": "t1", "product_date": "2026-12-01", "name": "Report",
                                           "quantity": "1", "rate": "250"})
    for _ in range(2):
        client.post("/expenses/new", data={"for": "p1", "expense_date": "2026-12-01", "description": "Train",
                                           "amount": "20", "category_id": "1"})
    for _ in range(3):
        add_entry(client)
    send_invoice(client, {"client_id": 1, "number": "7", "invoice_date": "2026-12-15",
                                       "payment_id": [1], "entry_id": [3], "expense_id": [2], "product_id": [2]})
    for number in ("8", "9"):  # drafts, one of them empty
        client.post("/invoices/new", data={"client_id": 1, "number": number, "invoice_date": "2026-12-15", "entry_id": [int(number) - 7]})
    client.post("/invoices/3/remove", data={"kind": "entries", "item_id": 2})
    resp = client.get(path)
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    ids = re.findall(r'\bid="([^"]+)"', page)
    assert len(ids) == len(set(ids))
    for attrs, inside in re.findall(r"<label([^>]*)>(.*?)</label>", page, re.S):
        named = re.search(r'for="([^"]+)"', attrs)
        assert named.group(1) in ids if named else 'type="checkbox"' in inside


def test_invoiced_column(client):
    add_project(client)
    for _ in range(3):
        add_entry(client)
    send_invoice(client, {"client_id": 1, "number": "7", "invoice_date": "2026-12-15", "entry_id": [1]})
    client.post("/entries/invoiced", data={"entry_id": [2], "action": "mark", "invoiced_on": "2026-12-20"})
    page = client.get("/entries?month=all").get_data(as_text=True)
    assert page.count("✓") == 2  # one from the invoice, without marking it by hand
    assert "Invoice 7</a>" in page and "Dec 20, 2026" in page


def test_project_pickers_name_the_client(client, make_project):
    """Two clients can each have a project with the same name."""
    make_project("Acme", "Website"), make_project("Beta", "Website")
    page = today(client)
    for name in ("Acme / Website", "Beta / Website"):
        assert page.count(f">{name}</option>") == 2  # the timer and the manual entry
    add_entry(client)
    assert "selected>Acme / Website</option>" in client.get("/entries/1/edit").get_data(as_text=True)


@pytest.mark.parametrize("path, name", [
    ("/invoices/1", "Invoices"), ("/invoices/1/add", "Invoices"), ("/invoices/1/send", "Invoices"), ("/invoices/1/product", "Invoices"),
    ("/invoices/drafts", "Invoices"), ("/reports/payments", "Reports")])
def test_the_menu_shows_where_you_are(client, path, name):
    add_project(client)
    for number in (1, 2):
        add_entry(client)
        client.post("/invoices/new", data={"client_id": 1, "number": number, "invoice_date": "2026-12-15", "entry_id": number})
    menu = client.get(path).get_data(as_text=True).split("<nav")[1].split("</nav>")[0]
    assert re.findall(r'aria-current="page">([^<]+)<', menu) == [name]


def test_settings_shows_the_license(client):
    text = client.get("/settings").get_data(as_text=True)
    assert "GNU General Public License, version 3" in text and "no warranty" in text
