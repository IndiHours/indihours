"""Products and services: recording them, invoicing them, the lock, and reports."""
import csv
import io
from decimal import Decimal

import pytest

import app as tracker
from conftest import send_invoice

YEAR = "mode=year&year=2026"


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


@pytest.fixture
def add(client, query):
    """Add a product through the app and return its id. `to` is the "for" picker's value."""
    def add_product(to="c1", **fields):
        data = {"for": to, "product_date": "2026-12-01", "name": "Report", "quantity": "1", "rate": "250", **fields}
        client.post("/products/new", data=data)
        return query("SELECT MAX(id) AS id FROM products")[0]["id"]
    return add_product


@pytest.fixture
def invoice(client):
    """Create an invoice for client 1. Returns its id, or the page's text if it was refused."""
    def create(products=(), **fields):
        resp = send_invoice(client, {"client_id": 1, "number": "1", "invoice_date": "2026-12-15",
                                                  "product_id": list(products), **fields})
        return int(resp.headers["Location"].split("/")[2]) if resp.status_code == 302 else resp.get_data(as_text=True)
    return create


def product(query, product_id):
    return dict(query("SELECT * FROM products WHERE id = ?", (product_id,))[0])


def sums(query, invoice_id):
    tables = ("invoice_lines", "invoice_expenses", "invoice_products")
    return tracker.invoice_sums(query("SELECT * FROM invoices WHERE id = ?", (invoice_id,))[0],
                                *(query(f"SELECT * FROM {t} WHERE invoice_id = ?", (invoice_id,)) for t in tables))


def test_product_for_a_client_a_project_or_a_task(client, query, make_project, add):
    pid = make_project()
    client.post(f"/projects/{pid}/tasks/new", data={"name": "Design"})
    for to, saved in [("c1", (1, None, None)), (f"p{pid}", (1, pid, None)), ("t1", (1, pid, 1))]:
        p = product(query, add(to))
        assert (p["client_id"], p["project_id"], p["task_id"]) == saved


@pytest.mark.parametrize("quantity, rate, cents", [
    ("1", "$1,200", 120000), ("1.5", "99.99", 14999), ("2,400", "0.125", 30000), ("3", "0.335", 101), ("1", "1.005", 101)])
def test_amounts_round_half_a_cent_up(query, make_project, add, quantity, rate, cents):
    make_project()
    assert product(query, add(quantity=quantity, rate=rate))["amount_cents"] == cents


@pytest.mark.parametrize("fields", [
    {"to": ""}, {"to": "general"}, {"to": "c9"}, {"to": "t9"}, {"name": " "}, {"product_date": "soon"}, {"quantity": "0"},
    {"quantity": "-1"}, {"quantity": "abc"}, {"quantity": "nan"}, {"rate": ""}, {"rate": "inf"}, {"rate": "0.00001"},
    {"rate": "0.001"}, {"quantity": "999999999", "rate": "999999999"}])
def test_bad_input_is_refused(query, make_project, add, fields):
    make_project()
    add(**fields)
    assert query("SELECT * FROM products") == []


def test_edit_and_delete(client, query, make_project, add):
    pid = make_project()
    p = add(description="Draft\r\nand final")
    assert "Draft\nand final</textarea>" in page(client, f"/products/{p}/edit")
    client.post(f"/products/{p}/edit", data={"for": f"p{pid}", "product_date": "2026-11-30", "name": "Workshop",
                                             "quantity": "2", "rate": "10.5"})
    row = product(query, p)
    assert (row["project_id"], row["name"], row["quantity"], row["amount_cents"]) == (pid, "Workshop", 2, 2100)
    client.post(f"/products/{p}/delete")
    assert query("SELECT * FROM products") == []
    assert client.get(f"/products/{p}/edit").status_code == 404


@pytest.mark.parametrize("args, expected", [
    ("month=", {"open", "sent", "beta", "old"}), ("month=2026-12", {"open", "sent", "beta"}),
    ("month=&client_id=1", {"open", "sent", "old"}), ("month=&status=uninvoiced", {"open", "beta", "old"}),
    ("month=&status=invoiced", {"sent"})])
def test_filters(client, make_project, add, args, expected):
    make_project(), make_project(client_name="Beta")
    add(name="x-open")
    client.post("/products/invoiced", data={"product_id": add(name="x-sent")})
    add("c2", name="x-beta")
    add(name="x-old", product_date="2026-01-05")
    page(client, "/settings")  # shows the "Added" messages, so they aren't on the next page
    text = page(client, f"/entries/products?{args}")
    assert {n for n in ("open", "sent", "beta", "old") if f"x-{n}" in text} == expected


def test_invoicing_locks_and_copies_the_product(client, query, make_project, add, invoice):
    make_project()
    p, other = add(name="Report", description="Q4 findings", quantity="3", rate="0.125"), add()
    assert "Report" in page(client, "/invoices/new?client_id=1") and "$250.38" in page(client, "/invoices/new")
    inv = invoice([p], show_entries="0")
    assert (product(query, p)["invoice_id"], product(query, p)["invoiced_on"]) == (inv, "2026-12-15")
    assert product(query, other)["invoiced_on"] is None
    sheet = page(client, f"/invoices/{inv}").split('class="card sheet"')[1]
    for text in ("Products &amp; services</h2>", "Report", "Q4 findings", "$0.125", "$0.38"):
        assert text in sheet
    assert "Time</h2>" not in sheet and "Expenses</h2>" not in sheet
    before = product(query, p)
    client.post(f"/products/{p}/edit", data={"for": "c1", "product_date": "2026-12-01", "name": "X", "quantity": "1", "rate": "1"})
    client.post(f"/products/{p}/delete")
    client.post("/products/invoiced", data={"product_id": p, "action": "unmark"})
    assert product(query, p) == before
    client.post(f"/invoices/{inv}/draft")
    client.post(f"/invoices/{inv}/send", data={"number": "1", "invoice_date": "2026-12-20"})
    assert product(query, p)["invoiced_on"] == "2026-12-20"
    client.post(f"/invoices/{inv}/delete")
    assert product(query, p)["invoiced_on"] is None and query("SELECT * FROM invoice_products") == []


def test_unusable_products_cancel_the_whole_invoice(client, query, make_project, add, invoice):
    make_project(), make_project(client_name="Beta")
    good, marked = add(), add()
    client.post("/products/invoiced", data={"product_id": marked})
    for bad in (marked, add("c2"), 99):
        assert "nothing was saved" in invoice([good, bad])
    assert query("SELECT * FROM invoices") == [] and product(query, good)["invoiced_on"] is None


@pytest.mark.parametrize("too, tax, words", [("0", 35, "Tax (10% of time and products)"), ("1", 37, "Tax (10%)")])
def test_products_are_taxed_like_time(client, query, make_project, add, invoice, too, tax, words):
    pid = make_project()
    client.post("/entries/new", data={"project_id": pid, "entry_date": "2026-12-01", "minutes": "60", "rate": "100"})
    client.post("/expenses/new", data={"for": "c1", "expense_date": "2026-12-01", "description": "Train", "amount": "20"})
    inv = invoice([add()], entry_id=[1], expense_id=[1], tax_rate="10", tax_expenses=too)
    result = sums(query, inv)
    assert (result["time"], result["products"], result["expenses"], result["tax"], result["total"]) == (
        100, 250, 20, tax, Decimal(370 + tax))
    assert words in page(client, f"/invoices/{inv}")
    assert f"${370 + tax}.00" in page(client, "/invoices")


def test_new_invoice_links_time_and_products_by_task(client, make_project, add):
    """The page's script uses these to warn about charging for the same task twice."""
    pid = make_project()
    client.post(f"/projects/{pid}/tasks/new", data={"name": "Design"})
    client.post("/entries/new", data={"project_id": pid, "task_id": 1, "entry_date": "2026-12-01", "minutes": "60", "rate": "1"})
    add("t1")
    text = page(client, "/invoices/new?client_id=1")
    assert 'data-task="1" data-kind="time" data-work="Website / Design"' in text
    assert 'data-task="1" data-kind="product"' in text and 'id="twice"' in text


def test_reports_keep_products_apart_from_time(client, make_project, add):
    pid = make_project()
    client.post("/entries/new", data={"project_id": pid, "entry_date": "2026-12-01", "minutes": "60", "rate": "100"})
    before = [page(client, f"/reports.csv?{YEAR}&kind={kind}") for kind in ("summary", "entries")]
    add(f"p{pid}", quantity="2")
    client.post("/products/invoiced", data={"product_id": add(quantity="1.5")})
    assert [page(client, f"/reports.csv?{YEAR}&kind={kind}") for kind in ("summary", "entries")] == before
    text = page(client, f"/reports?{YEAR}").split("Client / product</th>")[1]
    assert ">3.5<" in text and text.count("$875.00") == 3 and text.count("$500.00") == 3
    rows = list(csv.DictReader(io.StringIO(page(client, f"/reports.csv?{YEAR}&kind=products"))))
    assert [(r["project"], r["product"], r["quantity"], r["rate"], r["amount"]) for r in rows] == [
        ("Website", "Report", "2", "250.00", "500.00"), ("", "Report", "1.5", "250.00", "375.00")]


def test_moving_and_deleting_what_has_products(client, query, make_project, add):
    pid = make_project()
    make_project(client_name="Beta", project="App")
    p = add(f"p{pid}")
    client.post(f"/projects/{pid}/delete")
    data = {"client_id": 2, "name": "Website", "default_rate": "100", "active": "1"}
    client.post(f"/projects/{pid}/edit", data=data)
    assert product(query, p)["client_id"] == 2  # moved with its project
    client.post("/products/invoiced", data={"product_id": p})
    client.post(f"/projects/{pid}/edit", data={**data, "client_id": 1})
    assert query("SELECT client_id FROM projects WHERE id = ?", (pid,))[0][0] == 2
    client.post("/clients/new", data={"name": "Solo"})
    add("c3")
    client.post("/clients/3/delete")
    assert len(query("SELECT * FROM clients")) == 3
