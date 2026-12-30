"""The Payments received report: paid invoices by the date they were paid."""
import csv
import io

import pytest

from conftest import send_invoice


@pytest.fixture
def paid(client, make_project):
    """Acme paid invoice 1 in January and Beta paid 2 in February, for work in December. 3 is unpaid and 4 a draft."""
    make_project(), make_project("Beta", "App")
    for project in (1, 2, 1, 1):
        client.post("/entries/new", data={"project_id": project, "entry_date": "2026-12-01", "minutes": "60", "rate": "100"})
    client.post("/expenses/new", data={"for": "c1", "expense_date": "2026-12-01", "description": "Train", "amount": "20", "billable": "1"})
    client.post("/products/new", data={"for": "c1", "product_date": "2026-12-01", "name": "Logo", "quantity": "1", "rate": "50"})
    fields = {"invoice_date": "2026-12-15", "tax_rate": "10"}
    send_invoice(client, {**fields, "client_id": 1, "number": "1", "entry_id": 1, "expense_id": 1, "product_id": 1})
    send_invoice(client, {**fields, "client_id": 2, "number": "2", "entry_id": 2})
    send_invoice(client, {**fields, "client_id": 1, "number": "3", "entry_id": 3})
    client.post("/invoices/new", data={**fields, "client_id": 1, "number": "4", "entry_id": 4})
    client.post("/invoices/1/paid", data={"paid_on": "2027-01-31"})
    client.post("/invoices/2/paid", data={"paid_on": "2027-02-01"})


def rows(client, query):
    resp = client.get(f"/reports/payments.csv?{query}")
    return list(csv.DictReader(io.StringIO(resp.get_data(as_text=True)))), resp.headers["Content-Disposition"]


@pytest.mark.parametrize("period, numbers", [
    ("month=2027-01", ["1"]), ("month=2027-02", ["2"]), ("month=2026-12", []), ("mode=year&year=2027", ["1", "2"]),
    ("mode=year&year=2027&client_id=2", ["2"]), ("mode=range&start=2027-01-31&end=2027-02-01", ["1", "2"])])
def test_payments_are_found_by_the_date_paid(client, paid, period, numbers):
    assert [r["invoice_number"] for r in rows(client, period)[0]] == numbers
    page = client.get(f"/reports/payments?{period}").get_data(as_text=True)
    assert [n for n in "1234" if f'aria-label="Invoice {n}"' in page] == numbers
    assert ("No payments in this period" in page) == (not numbers)


def test_amounts_match_the_invoices(client, paid):
    found, name = rows(client, "mode=year&year=2027")
    assert found[0] == {"paid_on": "2027-01-31", "invoice_number": "1", "invoice_date": "2026-12-15", "client": "Acme",
                        "time": "100.00", "products": "50.00", "expenses": "20.00", "tax": "15.00", "total": "185.00"}
    assert "payments_2027-01-01_to_2027-12-31.csv" in name
    assert "$185.00" in client.get("/invoices/1").get_data(as_text=True)
    page = client.get("/reports/payments?mode=year&year=2027").get_data(as_text=True)
    assert "<h2>Payments received, 2027</h2>" in page and "$295.00" in page.split('class="total"')[1]


def test_marking_as_unpaid_takes_it_off(client, paid):
    client.post("/invoices/1/paid", data={"action": "undo"})
    assert [r["invoice_number"] for r in rows(client, "mode=year&year=2027")[0]] == ["2"]
