"""Expenses: recording them, invoicing them, the lock, and reports."""
import csv
import io
import re
from decimal import Decimal

import pytest

import app as tracker
from conftest import send_invoice

YEAR = "mode=year&year=2026"


@pytest.fixture
def add(client, query):
    """Add an expense through the app and return its id. `to` is the "for" picker's value."""
    def add_expense(to="c1", **fields):
        data = {"for": to, "expense_date": "2026-12-01", "description": "Hosting", "amount": "20", **fields}
        client.post("/expenses/new", data=data)
        return query("SELECT MAX(id) AS id FROM expenses")[0]["id"]
    return add_expense


@pytest.fixture
def add_time(client, query):
    def add_entry(project_id, **fields):
        data = {"project_id": project_id, "entry_date": "2026-12-01", "minutes": "60", "rate": "100", **fields}
        client.post("/entries/new", data=data)
        return query("SELECT MAX(id) AS id FROM entries")[0]["id"]
    return add_entry


@pytest.fixture
def invoice(client):
    """Create an invoice for client 1. Returns its id, or the page's text if it was refused."""
    def create(expenses=(), entries=(), **fields):
        data = {"client_id": 1, "number": "1", "invoice_date": "2026-12-15", "due_date": "",
                "expense_id": list(expenses), "entry_id": list(entries), **fields}
        resp = send_invoice(client, data)
        if resp.status_code == 302:
            return int(resp.headers["Location"].split("/")[2])
        return resp.get_data(as_text=True)
    return create


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def expense(query, expense_id):
    return dict(query("SELECT * FROM expenses WHERE id = ?", (expense_id,))[0])


def sums(query, invoice_id):
    return tracker.invoice_sums(query("SELECT * FROM invoices WHERE id = ?", (invoice_id,))[0],
                                query("SELECT * FROM invoice_lines WHERE invoice_id = ?", (invoice_id,)),
                                query("SELECT * FROM invoice_expenses WHERE invoice_id = ?", (invoice_id,)))


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------
def test_expense_for_a_project_a_client_or_nobody(query, make_project, add):
    pid = make_project()
    for to, billable, saved in [(f"p{pid}", "1", (1, pid, 1)), ("c1", "0", (1, None, 0)),
                                ("general", "1", (None, None, 0))]:  # a general cost can't be billable
        e = expense(query, add(to, billable=billable))
        assert (e["client_id"], e["project_id"], e["billable"]) == saved


@pytest.mark.parametrize("typed, cents", [("45", 4500), ("0.29", 29), ("$1,234.50", 123450), ("19.990", 1999)])
def test_amounts(query, make_project, add, typed, cents):
    make_project()
    assert expense(query, add(amount=typed))["amount_cents"] == cents


@pytest.mark.parametrize("fields", [
    {"amount": "abc"}, {"amount": ""}, {"amount": "0"}, {"amount": "-5"}, {"amount": "1.005"}, {"amount": "nan"},
    {"amount": "inf"}, {"amount": "1e99"}, {"description": " "}, {"expense_date": "soon"}, {"to": "p999"},
    {"to": "c999"}, {"to": "x1"}, {"to": "c"}, {"to": ""},
])
def test_bad_input_is_refused(query, make_project, add, fields):
    make_project()
    add(**fields)
    assert query("SELECT * FROM expenses") == []


def test_edit_and_delete(client, query, make_project, add):
    pid = make_project()
    eid = add()
    assert 'value="20.00"' in page(client, f"/expenses/{eid}/edit")
    data = {"for": f"p{pid}", "expense_date": "2026-11-30", "description": "Fonts", "amount": "12.34", "billable": "0"}
    client.post(f"/expenses/{eid}/edit", data=data)
    e = expense(query, eid)
    assert (e["project_id"], e["expense_date"], e["description"], e["amount_cents"], e["billable"]) == (
        pid, "2026-11-30", "Fonts", 1234, 0)
    client.post(f"/expenses/{eid}/delete")
    assert query("SELECT * FROM expenses") == []
    assert client.get(f"/expenses/{eid}/edit").status_code == 404


@pytest.mark.parametrize("args, expected", [
    ("month=", {"open", "sent", "own", "general", "old"}),
    ("month=2026-12", {"open", "sent", "own", "general"}),
    ("month=&client_id=1", {"open", "sent", "own", "old"}),
    ("month=&client_id=0", {"general"}),
    ("month=&status=uninvoiced", {"open", "old"}),
    ("month=&status=invoiced", {"sent"}),
    ("month=&status=nonbillable", {"own", "general"}),
])
def test_filters(client, make_project, add, args, expected):
    make_project()
    add(description="x-open")
    client.post("/expenses/invoiced", data={"expense_id": add(description="x-sent")})
    add(description="x-own", billable="0")
    add("general", description="x-general")
    add(description="x-old", expense_date="2026-01-05")
    text = page(client, f"/expenses?{args}")
    assert {n for n in ("open", "sent", "own", "general", "old") if f"x-{n}" in text} == expected


# --------------------------------------------------------------------------
# Categories
# --------------------------------------------------------------------------
@pytest.fixture
def category(client, query):
    """Add a category through the app and return its id."""
    def add_category(name):
        client.post("/expenses/categories/new", data={"name": name})
        return query("SELECT id FROM expense_categories WHERE name = ?", (name,))[0]["id"]
    return add_category


def test_expense_category_is_optional_and_can_change(client, query, make_project, add, category):
    make_project()
    travel, food = category("Travel"), category("Food")
    assert expense(query, add())["category_id"] is None
    eid = add(category_id=travel)
    assert expense(query, eid)["category_id"] == travel
    data = {"for": "c1", "expense_date": "2026-12-01", "description": "Lunch", "amount": "9"}
    client.post(f"/expenses/{eid}/edit", data={**data, "category_id": food})
    assert expense(query, eid)["category_id"] == food
    client.post(f"/expenses/{eid}/edit", data={**data, "category_id": "999"})
    assert expense(query, eid)["category_id"] == food


def test_category_names_are_unique_ignoring_case(client, query, category):
    travel, food = category("Travel"), category("Food")
    for name in ("travel", " "):
        client.post("/expenses/categories/new", data={"name": name})
        client.post(f"/expenses/categories/{food}/edit", data={"name": name, "active": "1"})
    assert [r["name"] for r in query("SELECT name FROM expense_categories ORDER BY id")] == ["Travel", "Food"]


def test_archived_category_leaves_the_picker_but_stays_on_its_expenses(client, make_project, add, category):
    make_project()
    travel = category("Travel")
    eid = add(category_id=travel)
    client.post(f"/expenses/categories/{travel}/edit", data={"name": "Trips"})  # not ticked: archived
    form = page(client, "/expenses?month=2026-12").split('id="categories"')[0]
    assert "Trips" not in form
    assert "Trips (archived)" in page(client, f"/expenses/{eid}/edit")
    assert "Trips" in page(client, f"/reports?{YEAR}")


def test_only_unused_categories_can_be_deleted(client, query, make_project, add, category):
    make_project()
    used, unused = category("Travel"), category("Food")
    add(category_id=used)
    for cid in (used, unused):
        client.post(f"/expenses/categories/{cid}/delete")
    assert [r["id"] for r in query("SELECT id FROM expense_categories")] == [used]


def test_category_changes_reply_without_leaving_the_page(client, query, make_project, add):
    make_project()
    reply = client.post("/expenses/categories/new", data={"name": "Travel <1>"}).get_json()
    assert reply["ok"] and reply["chosen"] == 1
    assert reply["categories"] == [{"id": 1, "name": "Travel <1>", "active": True}]
    assert "Travel &lt;1&gt;" in reply["list"] and "<1>" not in reply["list"]
    for name in ("", "travel <1>"):
        reply = client.post("/expenses/categories/new", data={"name": name}).get_json()
        assert not reply["ok"] and reply["chosen"] is None
    add(category_id=1)
    assert not client.post("/expenses/categories/1/delete").get_json()["ok"]
    reply = client.post("/expenses/categories/1/edit", data={"name": "Trips"}).get_json()
    assert reply["ok"] and reply["categories"] == [{"id": 1, "name": "Trips", "active": False}]


def test_picker_carries_each_projects_billable_setting(client, make_project):
    make_project()
    client.post("/projects/new", data={"client_id": 1, "name": "Pro bono", "default_rate": "0", "default_billable": "0"})
    text = page(client, "/expenses")
    for value, setting in (("c1", 1), ("p1", 1), ("p2", 0)):
        assert re.search(f'value="{value}" +data-billable="{setting}"', text)


def test_category_filter(client, make_project, add, category):
    make_project()
    travel = category("Travel")
    add(category_id=travel, description="x-train")
    add(description="x-stamp")
    for value, expected in ((travel, (True, False)), (0, (False, True)), ("", (True, True))):
        text = page(client, f"/expenses?month=&category_id={value}")
        assert ("x-train" in text, "x-stamp" in text) == expected


def test_report_by_category_and_client(client, make_project, add, category, invoice):
    make_project()
    make_project(client_name="Beta", project="App")
    travel, food = category("Travel"), category("food")
    invoice([add(category_id=travel, amount="10.10")])
    add(category_id=food, amount="5")
    add("c2", category_id=travel, amount="20.20")
    add("c2", category_id=travel, amount="1", billable="0")
    add("general", amount="7")
    with tracker.app.app_context():
        by_category, by_client, total = tracker.expense_report(tracker.date(2026, 1, 1), tracker.date(2026, 12, 31))

    def figures(r):
        return (r["name"], r["n"], r["amount"], r["billable"], r["uninvoiced"])
    assert [figures(r) for r in by_category] == [
        ("food", 1, 5, 5, 5), ("Travel", 3, 31.3, 30.3, 20.2), ("No category", 1, 7, 0, 0)]
    assert [(figures(c), [figures(r) for r in c["categories"]]) for c in by_client] == [
        (("Acme", 2, 15.1, 15.1, 5), [("food", 1, 5, 5, 5), ("Travel", 1, 10.1, 10.1, 0)]),
        (("Beta", 2, 21.2, 20.2, 20.2), [("Travel", 2, 21.2, 20.2, 20.2)]),
        (("General costs", 1, 7, 0, 0), [("No category", 1, 7, 0, 0)])]
    assert figures(total) == ("Total", 5, 43.3, 35.3, 25.2)
    assert [r["category"] for r in csv_rows(client, f"{YEAR}&kind=expenses")] == ["Travel", "food", "Travel", "Travel", ""]


def test_category_does_not_appear_on_the_invoice(client, make_project, add, category, invoice):
    make_project()
    text = page(client, f"/invoices/{invoice([add(category_id=category('Travel'))])}")
    assert "Travel" not in text.split('class="card sheet"')[1]


# --------------------------------------------------------------------------
# Clients and projects
# --------------------------------------------------------------------------
def test_clients_and_projects_with_expenses_cannot_be_deleted(client, query, make_project, add):
    pid = make_project()
    eid = add(f"p{pid}")
    client.post(f"/projects/{pid}/delete")
    assert len(query("SELECT * FROM projects")) == 1
    client.post(f"/expenses/{eid}/edit", data={"for": "c1", "expense_date": "2026-12-01", "description": "x", "amount": "1"})
    client.post(f"/projects/{pid}/delete")
    assert query("SELECT * FROM projects") == []
    client.post("/clients/1/delete")
    assert len(query("SELECT * FROM clients")) == 1
    assert "Delete client" not in page(client, "/clients/1/edit")


def test_moving_a_project_takes_its_expenses_unless_invoiced(client, query, make_project, add, invoice):
    pid = make_project()
    make_project(client_name="Beta", project="App")
    eid = add(f"p{pid}")

    def move(client_id):
        client.post(f"/projects/{pid}/edit", data={"client_id": client_id, "name": "Website", "default_rate": "1",
                                                   "active": "1"})
        return expense(query, eid)["client_id"]
    assert move(2) == 2 and move(1) == 1
    invoice([eid])
    assert move(2) == 1


# --------------------------------------------------------------------------
# Invoicing
# --------------------------------------------------------------------------
def test_new_invoice_offers_only_that_clients_uninvoiced_billable_expenses(client, make_project, add):
    make_project()
    make_project(client_name="Beta", project="App")
    add(description="x-open")
    add(description="x-old", expense_date="2026-01-05")
    add(description="x-own", billable="0")
    client.post("/expenses/invoiced", data={"expense_id": add(description="x-marked")})
    add("c2", description="x-beta")
    add("general", description="x-general")
    assert "Acme" in page(client, "/invoices/new") and "Beta" in page(client, "/invoices/new")

    def shown(url):
        text = page(client, url)
        return {n for n in ("open", "old", "own", "marked", "beta", "general") if f"x-{n}" in text}
    assert shown("/invoices/new?client_id=1") == {"open", "old"}
    assert shown("/invoices/new?client_id=1&start=2026-12-01") == {"open"}


def test_invoice_with_time_and_expenses(client, query, make_project, add, add_time, invoice):
    pid = make_project()
    inv = invoice([add(f"p{pid}", amount="19.99"), add(amount="0.02", description="Stamp")], [add_time(pid)])
    result = sums(query, inv)
    assert (result["time"], result["expenses"], result["total"]) == (100, Decimal("20.01"), Decimal("120.01"))
    text = page(client, f"/invoices/{inv}")
    for part in ("Hosting", "Stamp", "$19.99", "$20.01", "$120.01", "Time (1:00)"):
        assert part in text
    assert "<b>$120.01</b>" in page(client, "/invoices")


def test_invoice_with_only_expenses(client, make_project, add, invoice):
    make_project()
    text = page(client, f"/invoices/{invoice([add()], tax_rate='10')}")
    assert "$20.00" in text and "Total time" not in text and "Work from" not in text
    assert "<b>$20.00</b>" in page(client, "/invoices")


@pytest.mark.parametrize("choice, tax, label", [
    ({}, "10.00", "Tax (10% of time)"), ({"tax_expenses": "1"}, "12.00", "Tax (10%)"),
])
def test_tax_covers_expenses_only_if_chosen(client, query, make_project, add, add_time, invoice, choice, tax, label):
    pid = make_project()
    inv = invoice([add()], [add_time(pid)], tax_rate="10", **choice)
    assert sums(query, inv)["tax"] == Decimal(tax)
    assert label in page(client, f"/invoices/{inv}")


def test_locked_until_the_invoice_is_deleted(client, query, make_project, add, invoice):
    make_project()
    eid = add()
    inv = invoice([eid])
    before = expense(query, eid)
    assert (before["invoice_id"], before["invoiced_on"]) == (inv, "2026-12-15")
    client.post(f"/expenses/{eid}/edit", data={"for": "general", "expense_date": "2026-12-01", "description": "x", "amount": "1"})
    client.post("/expenses/invoiced", data={"expense_id": eid, "action": "unmark"})
    text = client.post(f"/expenses/{eid}/delete", follow_redirects=True).get_data(as_text=True)
    assert "This expense is on invoice 1" in text
    assert expense(query, eid) == before

    client.post(f"/invoices/{inv}/draft")
    client.post(f"/invoices/{inv}/send", data={"number": "1", "invoice_date": "2026-12-20"})
    assert expense(query, eid)["invoiced_on"] == "2026-12-20"
    client.post(f"/invoices/{inv}/delete")
    assert (expense(query, eid)["invoice_id"], expense(query, eid)["invoiced_on"]) == (None, None)
    assert query("SELECT * FROM invoice_expenses") == []


def test_marked_by_hand(client, query, make_project, add):
    make_project()
    eid, own = add(), add(billable="0")
    client.post("/expenses/invoiced", data={"expense_id": [eid, own], "invoiced_on": "2026-11-30"})
    assert expense(query, eid)["invoiced_on"] == "2026-11-30" and expense(query, own)["invoiced_on"] is None
    client.post(f"/expenses/{eid}/delete")
    assert expense(query, eid)["invoiced_on"] == "2026-11-30"
    client.post("/expenses/invoiced", data={"expense_id": eid, "action": "unmark"})
    assert expense(query, eid)["invoiced_on"] is None


def test_unusable_expense_cancels_the_whole_invoice(query, make_project, add, add_time, invoice):
    pid = make_project()
    make_project(client_name="Beta", project="App")
    good, entry_id = add(), add_time(pid)
    for bad in (add(billable="0"), add("c2"), add("general"), 999):
        assert "nothing was saved" in invoice([good, bad], [entry_id])
    for table in ("invoices", "invoice_lines", "invoice_expenses"):
        assert query(f"SELECT * FROM {table}") == []
    assert expense(query, good)["invoiced_on"] is None
    assert query("SELECT invoiced_on FROM entries")[0][0] is None


def test_refused_form_keeps_the_ticks(make_project, add, invoice):
    make_project()
    first, second = add(), add()
    text = invoice([second], number="")
    assert [f'checked name="expense_id" value="{i}"' in text for i in (first, second)] == [False, True]


def test_sent_invoice_keeps_the_project_name(client, make_project, add, invoice):
    pid = make_project()
    inv = invoice([add(f"p{pid}")])
    client.post(f"/projects/{pid}/edit", data={"client_id": 1, "name": "Renamed", "default_rate": "1", "active": "1"})
    text = page(client, f"/invoices/{inv}")
    assert "Website" in text and "Renamed" not in text


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------
def csv_rows(client, args):
    return list(csv.DictReader(io.StringIO(page(client, f"/reports.csv?{args}"))))


def test_reports_keep_expenses_apart_from_time(client, make_project, add, add_time, invoice):
    pid = make_project()
    add_time(pid)
    before = page(client, f"/reports.csv?{YEAR}&kind=summary")
    invoice([add(f"p{pid}")])
    add(amount="5.50")
    add("general", amount="300", description="Laptop")
    assert page(client, f"/reports.csv?{YEAR}&kind=summary") == before
    text = page(client, f"/reports?{YEAR}")
    for part in ("General costs", "$325.50", "$25.50", "$5.50"):
        assert part in text
    rows = csv_rows(client, f"{YEAR}&kind=expenses")
    assert rows[0] == {"date": "2026-12-01", "category": "", "client": "Acme", "project": "Website", "description": "Hosting",
                       "amount": "20.00", "billable": "yes", "invoiced_on": "2026-12-15", "invoice_number": "1"}
    assert [(r["client"], r["amount"], r["billable"]) for r in rows[1:]] == [("Acme", "5.50", "yes"), ("", "300.00", "no")]
    assert len(csv_rows(client, f"{YEAR}&kind=expenses&client_id=1")) == 2
    assert csv_rows(client, "mode=year&year=2025&kind=expenses") == []
