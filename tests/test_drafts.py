"""Draft invoices: what can change on them, marking them as sent, and going back."""
import csv
import io
from datetime import date, timedelta

import pytest

import app as tracker
from conftest import send_invoice

DATES = {"number": "1", "invoice_date": "2026-12-15", "due_date": "2027-01-14"}


@pytest.fixture
def draft(client, make_project):
    """Draft 1 for Acme, with one entry, product and expense, each with the id 1. Items 2 aren't on it."""
    make_project()
    client.post("/projects/1/tasks/new", data={"name": "Design"})
    for n in (1, 2):
        client.post("/entries/new", data={"project_id": 1, "entry_date": "2026-12-01", "minutes": "60", "rate": "100",
                                          "notes": f"time-{n}"})
        client.post("/products/new", data={"for": "p1", "product_date": "2026-12-02", "name": f"product-{n}",
                                           "quantity": "1", "rate": "50"})
        client.post("/expenses/new", data={"for": "p1", "expense_date": "2026-12-03", "description": f"expense-{n}",
                                           "amount": "7", "billable": "1"})
    resp = client.post("/invoices/new", data={"client_id": 1, "entry_id": 1, "product_id": 1, "expense_id": 1, **DATES})
    assert resp.headers["Location"] == "/invoices/1/describe"
    return 1


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def sheet(client, invoice_id=1):
    return page(client, f"/invoices/{invoice_id}").split('class="card sheet"')[1].split('<div class="card noprint">')[0].split("</main>")[0].rstrip()


def post(client, url, **data):
    return client.post(url, data=data, follow_redirects=True).get_data(as_text=True)


def edit_entry(client, entry_id=1, query="", **fields):
    return client.post(f"/entries/{entry_id}/edit{query}", data={
        "project_id": 1, "entry_date": "2026-12-01", "minutes": "60", "rate": "100", "notes": f"time-{entry_id}",
        "billable": "1", **fields})


def on_invoice(query, table):
    return [r["id"] for r in query(f"SELECT id FROM {table} WHERE invoice_id = 1 ORDER BY id")]


TABLES = ("entries", "products", "expenses")
COPIES = ("invoice_lines", "invoice_products", "invoice_expenses")


# --------------------------------------------------------------------------
# While it's a draft
# --------------------------------------------------------------------------
def test_a_draft_locks_and_copies_nothing(client, query, draft):
    for table in TABLES:
        assert on_invoice(query, table) == [1]
        assert query(f"SELECT * FROM {table} WHERE invoiced_on IS NOT NULL") == []
    for table in COPIES:
        assert query(f"SELECT * FROM {table}") == []
    text = sheet(client)
    assert "<h1>Draft invoice</h1>" in text and "$157.00" in text and "product-1" in text and "product-2" not in text


def test_editing_the_work_updates_the_draft(client, query, draft):
    resp = edit_entry(client, query="?from=draft", minutes="90")
    assert resp.headers["Location"] == "/invoices/1"
    assert edit_entry(client, minutes="120").headers["Location"] == "/entries?month=2026-12"
    client.post("/products/1/edit", data={"for": "p1", "product_date": "2026-12-02", "name": "Logo", "quantity": "2", "rate": "50"})
    client.post("/expenses/1/edit", data={"for": "p1", "expense_date": "2026-12-03", "description": "Taxi", "amount": "8",
                                          "billable": "1"})
    text = sheet(client)
    assert "2:00" in text and "Logo" in text and "Taxi" in text and "$308.00" in text


def test_a_refused_edit_comes_back_to_the_same_form(client, draft):
    assert edit_entry(client, query="?from=draft", rate="x").headers["Location"].endswith("/entries/1/edit?from=draft")
    assert 'href="/invoices/1">Cancel' in page(client, "/entries/1/edit?from=draft")
    assert 'href="/entries?month=2026-12">Cancel' in page(client, "/entries/2/edit?from=draft")  # it isn't on a draft


def test_work_on_a_draft_must_stay_billable_to_its_client(client, query, make_project, draft):
    other = make_project("Beta", "App")
    before = [tuple(r) for t in TABLES for r in query(f"SELECT * FROM {t}")]
    edit_entry(client, billable="0")
    edit_entry(client, project_id=other)
    for target in ("general", "c2"):
        client.post("/expenses/1/edit", data={"for": target, "expense_date": "2026-12-03", "description": "x", "amount": "7"})
    client.post("/expenses/1/edit", data={"for": "p1", "expense_date": "2026-12-03", "description": "x", "amount": "7", "billable": "0"})
    client.post("/products/1/edit", data={"for": "c2", "product_date": "2026-12-02", "name": "x", "quantity": "1", "rate": "1"})
    for table in TABLES:
        assert "on draft invoice 1. Remove it from the draft first" in post(client, f"/{table}/1/delete")
        client.post(f"/{table}/invoiced", data={{"entries": "entry_id"}.get(table, table[:-1] + "_id"): 1, "action": "mark"})
    assert "can&#39;t be moved to another client" in post(client, "/projects/1/edit", client_id=2, name="Website", default_rate="1", active="1")
    assert [tuple(r) for t in TABLES for r in query(f"SELECT * FROM {t}")] == before


def test_details_stay_current_until_sent(client, draft):
    client.post("/settings/payments/new", data={"name": "Venmo", "details": "old"})
    client.post("/invoices/1/edit", data={**DATES, "payments": "1", "payment_id": 1})

    def change(tag):
        client.post("/settings/business", data={"name": f"Me {tag}", "address": f"{tag} St", "email": "", "due_days": "30"})
        client.post("/clients/1/edit", data={"name": "Acme", "active": "1", "billing_name": f"Payables {tag}", "billing_address": f"{tag} Ave"})
        client.post("/settings/payments/1/edit", data={"name": "Venmo", "details": f"@{tag}"})
        client.post("/projects/1/edit", data={"client_id": 1, "name": f"Site {tag}", "default_rate": "1", "active": "1"})
        return [f"Me {tag}", f"{tag} St", f"Payables {tag}", f"{tag} Ave", f"@{tag}", f"Site {tag}"]
    for tag in ("one", "two"):
        words, text = change(tag), sheet(client)
        assert [w for w in words if w not in text] == []
    client.post("/invoices/1/send", data=DATES)
    sent = sheet(client)
    assert sent == text.replace("Draft invoice", "Invoice")
    change("three")
    client.post("/settings/payments/1/delete")
    assert sheet(client) == sent


def test_deleting_a_way_to_pay_takes_it_off_drafts(client, query, draft):
    for name in ("Venmo", "Check"):
        client.post("/settings/payments/new", data={"name": name})
    client.post("/invoices/1/edit", data={**DATES, "payments": "1", "payment_id": [1, 2]})
    client.post("/settings/payments/1/delete")
    assert [r["name"] for r in query("SELECT name FROM invoice_payments")] == ["Check"]


def test_tax_and_layout_can_change_on_a_draft_only(client, query, draft):
    fields = {**DATES, "tax_label": "GST", "tax_rate": "10", "tax_expenses": "1", "show_entries": "1"}
    client.post("/invoices/1/edit", data=fields)
    text = sheet(client)
    assert "GST (10%)" in text and "$172.70" in text and "time-1" in text
    assert 'value="10" inputmode' in page(client, "/invoices/1/edit")
    assert "percentage from 0 to 100" in post(client, "/invoices/1/edit", **{**fields, "tax_rate": "x", "number": "9"})
    assert query("SELECT number, tax_rate FROM invoices")[0][:] == ("1", 10)
    client.post("/invoices/1/send", data=DATES)
    client.post("/invoices/1/edit", data={**fields, "tax_rate": "50"})
    assert "GST (10%)" in sheet(client)


# --------------------------------------------------------------------------
# Adding and removing
# --------------------------------------------------------------------------
def test_adding_to_a_draft(client, query, make_project, draft):
    text = page(client, "/invoices/1/add")
    assert [f'name="entry_id" value="{n}"' in text for n in (1, 2)] == [False, True]
    assert "checked" not in text.split("<script>")[0].split('id="invoice-form"')[1]
    client.post("/invoices/1/add", data={"entry_id": 2, "product_id": 2, "expense_id": 2})
    assert [on_invoice(query, t) for t in TABLES] == [[1, 2]] * 3
    assert "$314.00" in sheet(client)
    assert "nothing else to invoice" in page(client, "/invoices/1/add")
    assert "all caught up" in page(client, "/invoices/new")


def test_unusable_items_add_nothing(client, query, make_project, draft):
    beta = make_project("Beta", "App")
    for project, billable in ((beta, "1"), (1, "0")):
        client.post("/entries/new", data={"project_id": project, "entry_date": "2026-12-01", "minutes": "60", "rate": "1", "billable": billable})
    for bad in (1, 3, 4, 99):
        assert "nothing was saved" in post(client, "/invoices/1/add", entry_id=[2, bad])
    assert "Tick at least one" in post(client, "/invoices/1/add")
    # Work on one draft can't go on another either.
    assert "nothing was saved" in client.post("/invoices/new", data={"client_id": 1, "entry_id": 1, **DATES, "number": "2"}).get_data(as_text=True)
    assert on_invoice(query, "entries") == [1] and len(query("SELECT * FROM invoices")) == 1


def test_removing_from_a_draft(client, query, draft):
    client.post("/invoices/1/describe", data={"description-1": "Words"})
    for table in TABLES:
        client.post("/invoices/1/remove", data={"kind": table, "item_id": 2})  # not on it
        client.post("/invoices/1/remove", data={"kind": table, "item_id": 1})
        assert query(f"SELECT * FROM {table} WHERE invoice_id IS NOT NULL") == []
    client.post("/invoices/1/remove", data={"kind": "clients", "item_id": 1})
    assert query("SELECT * FROM draft_descriptions") == []
    assert "Nothing yet" in page(client, "/invoices/1")
    assert "nothing on this draft" in post(client, "/invoices/1/send", **DATES)
    assert query("SELECT draft FROM invoices")[0][0] == 1
    client.post("/entries/1/delete")
    assert len(query("SELECT * FROM entries")) == 1


def test_a_new_product_goes_straight_on_the_draft(client, query, make_project, draft):
    make_project("Beta", "App")
    page(client, "/")  # clears the messages about adding them
    text = page(client, "/invoices/1/product")
    assert 'value="c1" selected' in text and 'value="t1"' in text and "Beta" not in text
    fields = {"for": "p1", "product_date": "2026-12-05", "name": "Logo", "quantity": "2", "rate": "40"}
    for bad, message in (({"for": "c2"}, "Choose this invoice&#39;s client"), ({"rate": "x"}, "Rate must be")):
        assert message in post(client, "/invoices/1/product", **{**fields, **bad})
    assert len(query("SELECT * FROM products")) == 2
    text = post(client, "/invoices/1/product", **fields)
    assert "Added Logo, $80.00, to the draft." in text and "$237.00" in text and "double billing" not in text
    assert on_invoice(query, "products") == [1, 3]
    edit_entry(client, 1, task_id=1)
    assert "Check for double billing" in post(client, "/invoices/1/product", **{**fields, "for": "t1"})


def test_sections_with_nothing_waiting_say_so(client, draft):
    client.post("/invoices/1/add", data={"product_id": 2, "expense_id": 2})
    for url in ("/invoices/1/add", "/invoices/new?client_id=1"):
        text = page(client, url)
        assert "No products or services waiting to be invoiced." in text and "No billable expenses waiting" in text
        assert "No billable time" not in text
        assert "No products or services waiting to be invoiced in these dates." in page(client, url + ("&" if "?" in url else "?") + "start=2026-12-01")


def test_choosing_a_draft(client, make_project, draft):
    assert "Add to a draft invoice" in page(client, "/invoices")
    assert client.get("/invoices/drafts").headers["Location"] == "/invoices/1/add"
    text = page(client, "/invoices/new?client_id=1")
    assert "already has a draft invoice" in text and 'href="/invoices/1/add"' in text
    client.post("/invoices/new", data={"client_id": 1, "entry_id": 2, **DATES, "number": "2"})
    text = page(client, "/invoices/drafts")
    assert 'href="/invoices/1/add"' in text and 'href="/invoices/2/add"' in text
    for n in (1, 2):
        client.post(f"/invoices/{n}/delete")
    assert "You have no draft invoices" in page(client, "/invoices/drafts")
    assert "Add to a draft invoice" not in page(client, "/invoices")


# --------------------------------------------------------------------------
# Descriptions
# --------------------------------------------------------------------------
def test_each_layout_keeps_its_own_descriptions(client, draft):
    client.post("/invoices/1/add", data={"entry_id": 2})
    client.post("/invoices/1/describe", data={"description-1": "Grouped words"})
    client.post("/invoices/1/edit", data={**DATES, "show_entries": "1"})
    assert "time-1" in sheet(client) and "Grouped words" not in sheet(client)
    client.post("/invoices/1/describe", data={"description-1": "First entry", "description-2": "time-2"})
    edit_entry(client, 2, notes="new notes")  # it wasn't reworded, so it follows the notes
    text = sheet(client)
    assert "First entry" in text and "new notes" in text and "time-" not in text
    client.post("/invoices/1/edit", data={**DATES, "show_entries": "0"})
    assert sheet(client).count("Grouped words") == 1
    client.post("/invoices/1/describe", data={"description-1": ""})
    assert "Grouped words" not in sheet(client)


def test_time_added_later_joins_the_description(client, draft):
    client.post("/entries/new", data={"project_id": 1, "entry_date": "2026-11-01", "minutes": "30", "rate": "100"})
    client.post("/invoices/1/describe", data={"description-1": "Words"})
    client.post("/invoices/1/add", data={"entry_id": 3})  # earlier, so it's the first in its line
    assert "Words" in sheet(client) and "1:30" in sheet(client)
    edit_entry(client, 1, task_id=1)  # moves to a line of its own, without the words
    client.post("/invoices/1/send", data=DATES)
    assert "Words" not in sheet(client)


def test_a_describe_page_opened_before_sending_changes_nothing(client, query, draft):
    client.post("/invoices/1/send", data=DATES)
    assert "has been sent" in post(client, "/invoices/1/describe", **{"description-1": "Late"})
    assert [r["description"] for r in query("SELECT description FROM invoice_lines")] == [""]


# --------------------------------------------------------------------------
# Sending and going back
# --------------------------------------------------------------------------
def test_sending_locks_everything(client, query, draft):
    client.post("/invoices/1/describe", data={"description-1": "Words"})
    text = post(client, "/invoices/1/send", number="A-7", invoice_date="2026-12-20", due_date="")
    assert "marked as sent" in text and "Words" in text
    assert query("SELECT number, invoice_date, due_date, draft FROM invoices")[0][:] == ("A-7", "2026-12-20", None, 0)
    for table in TABLES:
        assert query(f"SELECT invoiced_on FROM {table} WHERE id = 1")[0][0] == "2026-12-20"
    assert query("SELECT * FROM draft_descriptions") == []
    edit_entry(client, minutes="5")
    for url, data in (("add", {"entry_id": 2}), ("remove", {"kind": "entries", "item_id": 1}), ("send", DATES)):
        assert "has been sent" in post(client, f"/invoices/1/{url}", **data)
    assert query("SELECT minutes, invoice_id FROM entries ORDER BY id")[0][:] == (60, 1) and on_invoice(query, "entries") == [1]
    assert [len(query(f"SELECT * FROM {t}")) for t in COPIES] == [1, 1, 1]


@pytest.mark.parametrize("change, message", [
    ({"number": ""}, "Enter an invoice number"), ({"number": "2"}, "already an invoice with that number"),
    ({"due_date": "2026-12-01"}, "be before the invoice date")])
def test_a_refused_send_changes_nothing(client, query, draft, change, message):
    client.post("/invoices/new", data={"client_id": 1, "entry_id": 2, **DATES, "number": "2"})
    text = client.post("/invoices/1/send", data={**DATES, "invoice_date": "2026-12-19", **change}).get_data(as_text=True)
    assert message in text and 'value="2026-12-19"' in text
    assert query("SELECT number, draft FROM invoices WHERE id = 1")[0][:] == ("1", 1)
    assert query("SELECT * FROM invoice_lines") == [] and query("SELECT * FROM entries WHERE invoiced_on IS NOT NULL") == []


@pytest.mark.parametrize("age, due, dates", [
    (10, 30, (0, 30)), (0, 30, (0, 30)), (-5, 30, (5, 35)), (10, None, (0, None))])
def test_sending_suggests_today_and_as_long_to_pay(client, query, draft, age, due, dates):
    def day(n):
        return "" if n is None else (date.today() + timedelta(days=n)).isoformat()
    client.post("/invoices/1/edit", data={"number": "1", "invoice_date": day(-age), "due_date": day(None if due is None else due - age)})
    text = page(client, "/invoices/1/send")
    assert f'id="f-invoice_date" value="{day(dates[0])}"' in text and f'id="f-due_date" value="{day(dates[1])}"' in text


@pytest.mark.parametrize("layout", ["0", "1"])
def test_back_to_draft_and_sent_again(client, query, draft, layout):
    client.post("/invoices/1/add", data={"entry_id": 2})
    client.post("/invoices/1/edit", data={**DATES, "show_entries": layout})
    client.post("/invoices/1/describe", data={"description-1": "Reworded", **({"description-2": ""} if layout == "1" else {})})
    client.post("/invoices/1/send", data=DATES)
    sent = sheet(client)
    assert "Reworded" in sent and "time-2" not in sent
    client.post("/invoices/1/draft")
    for table in TABLES:
        assert query(f"SELECT * FROM {table} WHERE invoiced_on IS NOT NULL") == []
    assert [query(f"SELECT * FROM {t}") for t in COPIES] == [[], [], []]
    assert sheet(client) == sent.replace("<h1>Invoice", "<h1>Draft invoice")
    client.post("/invoices/1/send", data=DATES)
    assert sheet(client) == sent


def test_a_corrected_invoice_keeps_its_dates(client, draft):
    client.post("/invoices/1/send", data={"number": "1", "invoice_date": "2026-01-05", "due_date": "2026-02-04"})
    client.post("/invoices/1/draft")
    text = page(client, "/invoices/1/send")
    assert 'value="2026-01-05"' in text and 'value="2026-02-04"' in text and "sent this invoice before" in text


@pytest.mark.parametrize("paid", [False, True])
def test_only_drafts_can_be_edited(client, query, draft, paid):
    links = [f'/invoices/1/{p}"' for p in ("edit", "describe", "add", "product")]
    assert all(link in page(client, "/invoices/1") for link in links)
    client.post("/invoices/1/send", data=DATES)
    if paid:
        client.post("/invoices/1/paid", data={"paid_on": "2026-12-20"})
    text, before = page(client, "/invoices/1"), [tuple(r) for r in query("SELECT * FROM invoices")]
    assert not any(link in text for link in links) and "Back to draft" in text
    message = "mark it as unpaid, then turn it back" if paid else "turn it back into a draft first"
    for link in links:
        assert client.get(link[:-1]).headers["Location"] == "/invoices/1"
        assert message in post(client, link[:-1], **{**DATES, "number": "9", "note": "x", "for": "c1", "name": "x", "quantity": "1", "rate": "1",
                                                     "product_date": "2026-12-01", "entry_id": 2, "description-1": "x"})
    assert [tuple(r) for r in query("SELECT * FROM invoices")] == before and len(query("SELECT * FROM products")) == 2


def test_paid_and_draft_invoices_keep_to_their_steps(client, query, draft):
    assert "before you mark it as paid" in post(client, "/invoices/1/paid", paid_on="2026-12-20")
    client.post("/invoices/1/send", data=DATES)
    client.post("/invoices/1/paid", data={"paid_on": "2026-12-20"})
    assert "Mark it as unpaid first" in post(client, "/invoices/1/draft")
    assert query("SELECT draft, paid_on FROM invoices")[0][:] == (0, "2026-12-20")


def test_deleting_a_draft_frees_its_work(client, query, draft):
    client.post("/invoices/1/describe", data={"description-1": "Words"})
    client.post("/invoices/1/delete")
    for table in ("invoices", "draft_descriptions"):
        assert query(f"SELECT * FROM {table}") == []
    assert 'name="entry_id" value="1"' in page(client, "/invoices/new?client_id=1")


def test_a_client_with_only_an_empty_draft_is_not_deleted(client, query):
    client.post("/clients/new", data={"name": "Solo"})
    client.post("/expenses/new", data={"for": "c1", "expense_date": "2026-12-01", "description": "x", "amount": "1", "billable": "1"})
    client.post("/invoices/new", data={"client_id": 1, "expense_id": 1, **DATES})
    client.post("/invoices/1/remove", data={"kind": "expenses", "item_id": 1})
    client.post("/expenses/1/delete")
    assert "Delete the draft first" in post(client, "/clients/1/delete")
    client.post("/invoices/1/delete")
    client.post("/clients/1/delete")
    assert query("SELECT * FROM clients") == []


@pytest.mark.parametrize("method, url", [("get", "add"), ("post", "add"), ("get", "send"), ("post", "send"), ("post", "remove"), ("post", "draft")])
def test_missing_draft(client, method, url):
    assert getattr(client, method)(f"/invoices/9/{url}").status_code == 404


# --------------------------------------------------------------------------
# Totals and reports
# --------------------------------------------------------------------------
def test_drafts_have_their_own_total(client, draft):
    send_invoice(client, {"client_id": 1, "entry_id": 2, "number": "2", "invoice_date": "2020-01-01", "due_date": "2020-01-31"})
    text = page(client, "/invoices")
    assert 'Drafts</span><b>$157.00</b>' in text and 'Outstanding</span><b>$100.00</b>' in text
    assert '<td>Draft</td>' in text and text.index("/invoices/1\"") < text.index("/invoices/2\"")


def test_a_draft_counts_as_not_invoiced_in_reports(client, draft):
    def found(status):
        text = page(client, f"/reports.csv?mode=year&year=2026&kind=entries&status={status}")
        return [(r["notes"], r["invoiced_on"], r["invoice_number"]) for r in csv.DictReader(io.StringIO(text))]
    assert found("draft") == [("time-1", "", "")]
    assert [r[0] for r in found("uninvoiced")] == ["time-1", "time-2"]
    assert found("unpaid") == []
    client.post("/invoices/1/send", data=DATES)
    assert found("draft") == [] and found("unpaid") == [("time-1", "2026-12-15", "1")]


def test_item_pages_link_to_the_draft(client, draft):
    for path in ("/entries", "/entries/products", "/expenses"):
        text = page(client, f"{path}?month=2026-12")
        assert '<a href="/invoices/1">Draft 1</a>' in text and "✓" not in text
        assert text.count(">Edit</a>") == 2 and text.count(">Delete</button>") == 1
