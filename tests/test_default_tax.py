"""The default tax in Settings, each client's own rate, and what new invoices start with."""
import re

import pytest

DETAILS = {"name": "Me", "due_days": "30"}


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def box(text, name):
    """The value of a text or hidden box."""
    return re.search(rf'<input[^>]*name="{name}"[^>]*?value="([^"]*)"', text).group(1)


def set_default(client, label="Sales tax", rate="8.5", expenses="0"):
    return client.post("/settings/business", follow_redirects=True, data={
        **DETAILS, "tax_label": label, "tax_rate": rate, "tax_expenses": expenses}).get_data(as_text=True)


def set_client(client, **fields):
    return client.post("/clients/1/edit", data={"name": "Acme", "active": "1", **fields},
                       follow_redirects=True).get_data(as_text=True)


@pytest.fixture
def work(client, make_project):
    """A client with an hour to invoice."""
    client.post("/entries/new", data={"project_id": make_project(), "entry_date": "2026-12-01", "minutes": "60", "rate": "100"})


def new_invoice(client):
    text = page(client, "/invoices/new?client_id=1")
    return box(text, "tax_label"), box(text, "tax_rate")


def test_no_tax_until_a_default_is_set(client, work):
    assert new_invoice(client) == ("", "")
    assert "Default rate (none set)" in page(client, "/clients/1/edit")


def test_new_invoices_start_with_the_default(client, work):
    assert "already started keep their due date and tax" in set_default(client, rate="8.5%")
    text = page(client, "/settings")
    assert (box(text, "tax_label"), box(text, "tax_rate")) == ("Sales tax", "8.5")
    assert new_invoice(client) == ("Sales tax", "8.5")
    assert "Default rate (8.5%)" in page(client, "/clients/1/edit") and "Default rate (8.5%)" in page(client, "/projects")


@pytest.mark.parametrize("rate", ["x", "-1", "101", "nan"])
def test_a_bad_default_is_refused(client, query, rate):
    set_default(client)
    assert "percentage from 0 to 100" in set_default(client, label="Lost", rate=rate)
    assert query("SELECT tax_label, tax_rate FROM business")[0][:] == ("Sales tax", 8.5)


def test_changing_the_default_leaves_started_invoices_alone(client, query, work):
    set_default(client)
    client.post("/invoices/new", data={"client_id": 1, "number": "1", "invoice_date": "2026-12-15", "entry_id": 1,
                                       "tax_label": "Sales tax", "tax_rate": "8.5"})
    set_default(client, label="VAT", rate="20")
    assert query("SELECT tax_label, tax_rate FROM invoices")[0][:] == ("Sales tax", 8.5)
    assert "$108.50" in page(client, "/invoices/1")


@pytest.mark.parametrize("fields, stored, starts", [
    ({"tax": ""}, None, ("Sales tax", "8.5")),
    ({"tax": "", "client_tax_rate": "5"}, None, ("Sales tax", "8.5")),  # left in the hidden box
    ({"tax": "other", "client_tax_rate": "5%"}, 5, ("Sales tax", "5")),
    ({"tax": "no", "client_tax_rate": "5"}, 0, ("", ""))])
def test_a_client_can_have_their_own_rate(client, query, work, fields, stored, starts):
    set_default(client)
    assert "Client updated" in set_client(client, **fields)
    assert query("SELECT tax_rate FROM clients")[0][0] == stored
    assert new_invoice(client) == starts
    set_client(client)  # a form without the choice leaves it alone
    assert query("SELECT tax_rate FROM clients")[0][0] == stored


@pytest.mark.parametrize("fields, chosen", [({"tax": "other", "client_tax_rate": "5"}, "other"), ({"tax": "no"}, "no")])
def test_the_edit_page_shows_the_clients_choice(client, work, fields, chosen):
    set_client(client, **fields)
    text = page(client, "/clients/1/edit")
    assert re.findall(r'<option value="(other|no)" selected>', text) == [chosen]
    assert box(text, "client_tax_rate") == fields.get("client_tax_rate", "")


def test_a_clients_rate_works_without_a_default(client, work):
    set_client(client, tax="other", client_tax_rate="5")
    set_default(client, label="", rate="20")
    assert new_invoice(client) == ("", "5")
    set_default(client, label="GST", rate="")  # the name is kept for clients with their own rate
    assert new_invoice(client) == ("GST", "5")


@pytest.mark.parametrize("rate, message", [("", "this client&#39;s tax rate"), ("0", "this client&#39;s tax rate"),
                                           ("abc", "percentage from 0 to 100"), ("150", "percentage from 0 to 100")])
def test_another_rate_must_be_a_rate(client, query, work, rate, message):
    assert message in set_client(client, tax="other", client_tax_rate=rate, billing_name="Lost")
    assert query("SELECT tax_rate, billing_name FROM clients")[0][:] == (None, "")
    text = client.post("/clients/new", data={"name": "Beta", "tax": "other", "client_tax_rate": rate}, follow_redirects=True)
    assert message in text.get_data(as_text=True)
    assert len(query("SELECT * FROM clients")) == 1


def test_a_new_client_can_have_their_own_rate(client, query):
    client.post("/clients/new", data={"name": "Exempt", "tax": "no"})
    client.post("/clients/new", data={"name": "Away", "tax": "other", "client_tax_rate": "6.25"})
    client.post("/clients/new", data={"name": "Usual", "tax": ""})
    assert [r[0] for r in query("SELECT tax_rate FROM clients ORDER BY id")] == [0, 6.25, None]


def test_taxing_expenses_is_kept_for_an_expense_added_later(client, query, work):
    set_default(client, rate="10", expenses="1")
    text = page(client, "/invoices/new?client_id=1")
    assert 'type="hidden" name="tax_expenses" value="1"' in text  # nothing to tax yet, so there's no question
    client.post("/invoices/new", data={"client_id": 1, "number": "1", "invoice_date": "2026-12-15", "entry_id": 1,
                                       "tax_label": "Tax", "tax_rate": "10", "tax_expenses": box(text, "tax_expenses")})
    client.post("/expenses/new", data={"for": "c1", "expense_date": "2026-12-02", "description": "Train", "amount": "20",
                                       "billable": "1"})
    client.post("/invoices/1/add", data={"expense_id": 1})
    assert "$132.00" in page(client, "/invoices/1")
