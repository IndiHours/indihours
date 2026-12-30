"""Ways to pay, client billing details, and reports by invoice status."""
import csv
import io

import pytest

import app as tracker
from conftest import send_invoice

YEAR = "mode=year&year=2026"


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def option(client, name, **fields):
    return client.post("/settings/payments/new", data={"name": name, **fields}, follow_redirects=True).get_data(as_text=True)


def add_time(client, **fields):
    client.post("/entries/new", data={"project_id": 1, "entry_date": "2026-12-01", "minutes": "60", "rate": "100", **fields})


def invoice(client, number="1", **fields):
    send_invoice(client, {"client_id": 1, "number": number, "invoice_date": "2026-12-15", **fields})


def edit(client, **fields):
    client.post("/invoices/1/draft")
    client.post("/invoices/1/edit", data={"number": "1", "invoice_date": "2026-12-15", **fields})


def shown(query, invoice_id=1):
    return [r["name"] for r in query("SELECT name FROM invoice_payments WHERE invoice_id = ? ORDER BY id", (invoice_id,))]


@pytest.mark.parametrize("raw, saved", [
    ("", ""), ("venmo.com/u/me", "https://venmo.com/u/me"), (" https://buy.stripe.com/a?b=1&c=2 ", "https://buy.stripe.com/a?b=1&c=2"),
    ("http://pay.example.com:8080/x", "http://pay.example.com:8080/x")])
def test_links_are_saved(client, query, raw, saved):
    option(client, "Venmo", link=raw)
    assert query("SELECT link FROM payment_options")[0]["link"] == saved


@pytest.mark.parametrize("raw", [
    "javascript:alert(1)", "javascript://x.com/%0aalert(1)", "data:text/html,x", "file://a.b/c", "venmo", "https://", "https://a b.com",
    'https://a.com/"onclick=x', "https://a.com:x/"])
def test_other_links_are_refused(client, query, raw):
    assert "Enter a web address" in option(client, "Venmo", link=raw)
    assert query("SELECT * FROM payment_options") == []


def test_a_way_to_pay_needs_a_name(client, query):
    assert "Enter a name" in option(client, " ", details="Account 1")
    assert query("SELECT * FROM payment_options") == []


def test_only_ticked_ways_to_pay_go_on_the_invoice(client, query, make_project):
    make_project()
    for name in ("Venmo", "Stripe", "Check"):
        option(client, name)
    add_time(client)
    assert page(client, "/invoices/new?client_id=1").count('name="payment_id"') == 3
    assert page(client, "/invoices/new?client_id=1").count("checked> <span>") == 3  # all of them, to start
    invoice(client, entry_id=1, payment_id=[1, 3, 99])
    assert shown(query) == ["Venmo", "Check"]
    sheet = page(client, "/invoices/1").split('class="card sheet"')[1]
    assert "Venmo" in sheet and "Stripe" not in sheet


def test_a_refused_invoice_keeps_the_ticks(client, make_project):
    make_project()
    option(client, "Venmo"), option(client, "Stripe")
    add_time(client)
    text = send_invoice(client, {"client_id": 1, "number": "", "entry_id": 1, "payment_id": 2}).get_data(as_text=True)
    assert 'name="payment_id" value="2" checked' in text and 'name="payment_id" value="1" >' in text


def test_ways_to_pay_can_change_on_a_draft(client, query, make_project):
    make_project()
    option(client, "Venmo"), option(client, "Stripe")
    add_time(client)
    invoice(client, entry_id=1, payment_id=1)
    edit(client)  # without the ways to pay on the form, they stay
    assert shown(query) == ["Venmo"]
    text = page(client, "/invoices/1/edit")
    assert 'name="kept_payment_id" value="1" checked' in text and 'name="payment_id" value="2" >' in text
    edit(client, payments="1", kept_payment_id=1, payment_id=2)
    assert shown(query) == ["Venmo", "Stripe"]
    edit(client, payments="1", kept_payment_id=2)
    assert shown(query) == ["Stripe"]
    client.post("/invoices/1/send", data={"number": "1", "invoice_date": "2026-12-15"})
    client.post("/invoices/1/edit", data={"number": "1", "invoice_date": "2026-12-15", "payments": "1"})
    assert shown(query) == ["Stripe"]


def test_deleting_an_invoice_deletes_its_ways_to_pay(client, query, make_project):
    make_project()
    option(client, "Venmo")
    add_time(client)
    invoice(client, entry_id=1, payment_id=1)
    client.post("/invoices/1/delete")
    assert query("SELECT * FROM invoice_payments") == [] and len(query("SELECT * FROM payment_options")) == 1


def test_client_can_be_added_with_an_address_that_prints(client, make_project):
    client.post("/clients/new", data={"name": "Acme", "billing_name": "Acme Payables", "billing_email": "ap@acme.test",
                                      "billing_address": "2 Main St\r\nTown"})
    make_project()
    add_time(client)
    invoice(client, entry_id=1)
    sheet = page(client, "/invoices/1").split('class="card sheet"')[1]
    for text in ("Acme Payables", "ap@acme.test", "2 Main St\nTown"):
        assert text in sheet


@pytest.fixture
def every_status(client, make_project):
    """One entry, expense and product with each status. Hours tell them apart."""
    make_project()
    for n in range(1, 5):
        add_time(client, minutes=str(60 * n), notes=f"n{n}")
        client.post("/expenses/new", data={"for": "c1", "expense_date": "2026-12-01", "description": f"n{n}", "amount": str(n)})
        client.post("/products/new", data={"for": "c1", "product_date": "2026-12-01", "name": f"n{n}", "description": f"n{n}",
                                           "quantity": "1", "rate": str(n)})
    add_time(client, minutes="300", billable="0", notes="n5")  # products are always billable
    client.post("/expenses/new", data={"for": "c1", "expense_date": "2026-12-01", "description": "n5", "amount": "5",
                                       "billable": "0"})
    for number in (2, 3):
        invoice(client, str(number), entry_id=number, expense_id=number, product_id=number)
    client.post("/invoices/2/paid", data={"paid_on": "2027-01-05"})
    for page_name, field in (("entries", "entry_id"), ("expenses", "expense_id"), ("products", "product_id")):
        client.post(f"/{page_name}/invoiced", data={field: 4, "action": "mark", "invoiced_on": "2026-12-20"})


@pytest.mark.parametrize("status, found", [
    ("uninvoiced", {1}), ("unpaid", {2}), ("paid", {3}), ("elsewhere", {4}), ("nonbillable", {5}),
    ("", {1, 2, 3, 4, 5}), ("nonsense", {1, 2, 3, 4, 5})])
def test_reports_by_invoice_status(client, every_status, status, found):
    query = f"{YEAR}&client_id=1&status={status}"
    for kind, column in (("entries", "notes"), ("expenses", "description"), ("products", "description")):
        rows = list(csv.DictReader(io.StringIO(client.get(f"/reports.csv?{query}&kind={kind}").get_data(as_text=True))))
        assert {r[column] for r in rows} == {f"n{n}" for n in found - ({5} if kind == "products" else set())}
    rows = list(csv.DictReader(io.StringIO(client.get(f"/reports.csv?{query}&kind=summary").get_data(as_text=True))))
    assert rows[-1]["minutes"] == str(60 * sum(found))
    dates = tracker.date(2026, 1, 1), tracker.date(2026, 12, 31)
    with tracker.app.app_context():
        assert tracker.expense_report(*dates, 1, status)[2]["amount"] == sum(found)
        assert tracker.product_report(*dates, 1, status)[1]["amount"] == 100 * sum(found - {5})


def test_general_costs_are_in_the_non_billable_report(client):
    client.post("/expenses/new", data={"for": "general", "expense_date": "2026-12-01", "description": "Software", "amount": "9"})
    text = page(client, "/reports?month=2026-12&status=nonbillable")
    assert "Expenses, December 2026 (non-billable)" in text and "General costs" in text and "$9.00" in text
    assert "General costs" not in page(client, "/reports?month=2026-12&status=uninvoiced")


def test_report_title_names_the_period_and_filter(client):
    assert "<h2>Time, December 2026</h2>" in page(client, "/reports?month=2026-12")
    text = page(client, "/reports?month=2026-12&status=paid")
    assert "<h2>Time, December 2026 (paid)</h2>" in text and "when the work was done" in text
    assert "_paid.csv" in client.get("/reports.csv?month=2026-12&status=paid").headers["Content-Disposition"]
