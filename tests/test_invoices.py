"""Invoices: creating them, the lock, numbering, totals, and paid status."""
import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest

import app as tracker
from conftest import send_invoice


@pytest.fixture
def add(client, query):
    def add_entry(project_id, **fields):
        data = {"project_id": project_id, "entry_date": "2026-12-01", "minutes": "60", "rate": "100", **fields}
        client.post("/entries/new", data=data)
        return query("SELECT MAX(id) AS id FROM entries")[0]["id"]
    return add_entry


@pytest.fixture
def invoice(client, query):
    """Create an invoice through the app. Returns its id, or the page's text if it was refused."""
    def create(*ids, **fields):
        client_id = query("SELECT p.client_id FROM entries e JOIN projects p ON p.id = e.project_id"
                          " WHERE e.id = ?", (ids[0],))[0][0] if ids else 1
        data = {"client_id": client_id, "number": tracker_number(client), "invoice_date": "2026-12-15",
                "due_date": "2027-01-14", "entry_id": list(ids), **fields}
        resp = send_invoice(client, data)
        if resp.status_code == 302:
            return int(resp.headers["Location"].split("/")[2])
        return resp.get_data(as_text=True)
    return create


def tracker_number(_client):
    with tracker.app.app_context():
        return tracker.next_invoice_number()


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def entry(query, entry_id):
    return dict(query("SELECT * FROM entries WHERE id = ?", (entry_id,))[0])


def edit_invoice(client, invoice_id, **changes):
    """Turn an invoice back into a draft, change it, and return the page that follows."""
    data = {"number": "1", "invoice_date": "2026-12-15", "due_date": "", "note": "", **changes}
    client.post(f"/invoices/{invoice_id}/draft")
    return client.post(f"/invoices/{invoice_id}/edit", data=data, follow_redirects=True).get_data(as_text=True)


# --------------------------------------------------------------------------
# Creating
# --------------------------------------------------------------------------
def test_new_invoice_page_offers_only_that_clients_uninvoiced_billable_time(client, make_project, add):
    acme, beta = make_project(), make_project(client_name="Beta", project="App")
    add(acme, notes="note-open")
    add(acme, notes="note-free", billable="0")
    add(acme, notes="note-old", entry_date="2026-01-05")
    client.post("/entries/invoiced", data={"entry_id": add(acme, notes="note-marked")})
    add(beta, notes="note-beta")
    assert "Acme" in page(client, "/invoices/new") and "Beta" in page(client, "/invoices/new")

    def shown(url):
        text = page(client, url)
        return {n for n in ("open", "free", "old", "marked", "beta") if f"note-{n}" in text}
    assert shown("/invoices/new?client_id=1") == {"open", "old"}
    assert shown("/invoices/new?client_id=1&start=2026-12-01&end=2026-12-31") == {"open"}
    assert shown("/invoices/new?client_id=1&start=2026-12-31&end=2026-12-01") == {"open"}


def test_creating_locks_the_ticked_entries_only(client, query, make_project, add, invoice):
    pid = make_project()
    on, off = add(pid), add(pid)
    inv = invoice(on)
    assert (entry(query, on)["invoice_id"], entry(query, on)["invoiced_on"]) == (inv, "2026-12-15")
    assert (entry(query, off)["invoice_id"], entry(query, off)["invoiced_on"]) == (None, None)

    before = entry(query, on)
    client.post(f"/entries/{on}/edit", data={"project_id": pid, "entry_date": "2026-12-01", "minutes": "5", "rate": "1"})
    resp = client.post(f"/entries/{on}/delete", follow_redirects=True).get_data(as_text=True)
    assert "on invoice 1, so it&#39;s locked" in resp
    # The hand-marking buttons can't release it either.
    client.post("/entries/invoiced", data={"entry_id": on, "action": "unmark"})
    assert entry(query, on) == before


@pytest.mark.parametrize("fields, message", [
    ({"number": " "}, "Enter an invoice number"),
    ({"invoice_date": "soon"}, "valid invoice date"),
    ({"due_date": "soon"}, "valid due date"),
    ({"due_date": "2026-12-14"}, "be before the invoice date"),
    ({"tax_rate": "abc"}, "percentage from 0 to 100"),
    ({"tax_rate": "nan"}, "percentage from 0 to 100"),
    ({"tax_rate": "101"}, "percentage from 0 to 100"),
    ({"entry_id": []}, "Tick at least one item"),
    ({"client_id": 99}, "Choose a client"),
])
def test_bad_input_creates_nothing(query, make_project, add, invoice, fields, message):
    eid = add(make_project())
    assert message in invoice(eid, **fields)
    assert query("SELECT * FROM invoices") == []
    assert entry(query, eid)["invoiced_on"] is None


def test_refused_form_keeps_what_was_typed(make_project, add, invoice):
    pid = make_project()
    first, second = add(pid), add(pid)
    text = invoice(first, note="Thanks for the work", tax_rate="500")
    assert "Thanks for the work" in text
    ticked = {i for i in (first, second) if f'checked name="entry_id" value="{i}"' in text}
    assert ticked == {first}


def test_unusable_entries_cancel_the_whole_invoice(client, query, make_project, add, invoice):
    """An entry invoiced, made non-billable or deleted in another tab, or another client's."""
    acme, beta = make_project(), make_project(client_name="Beta", project="App")
    good = add(acme)
    marked = add(acme)
    client.post("/entries/invoiced", data={"entry_id": marked})
    for bad in (marked, add(acme, billable="0"), add(beta), 999):
        assert "nothing was saved" in invoice(good, bad)
    assert query("SELECT * FROM invoices") == [] and query("SELECT * FROM invoice_lines") == []
    assert entry(query, good)["invoiced_on"] is None


# --------------------------------------------------------------------------
# Numbers
# --------------------------------------------------------------------------
@pytest.mark.parametrize("last, following", [
    ("1", "2"), ("009", "010"), ("099", "100"), ("999", "1000"), ("2026-07", "2026-08"), ("INV 12", "INV 13"),
    ("Final", "Final-2"),
])
def test_next_number(client, make_project, add, invoice, last, following):
    assert tracker_number(client) == "1"
    invoice(add(make_project()), number=last)
    assert tracker_number(client) == following


def test_next_number_skips_numbers_in_use(client, make_project, add, invoice):
    pid = make_project()
    invoice(add(pid), number="6")
    invoice(add(pid), number="5")
    assert tracker_number(client) == "7"


def test_numbers_are_unique_ignoring_case(client, query, make_project, add, invoice):
    pid = make_project()
    invoice(add(pid), number="A1")
    eid = add(pid)
    assert "already an invoice with that number" in invoice(eid, number="a1")
    assert entry(query, eid)["invoiced_on"] is None
    other = invoice(eid, number="A2")
    assert "already an invoice with that number" in edit_invoice(client, other, number="a1")
    assert query("SELECT number FROM invoices WHERE id = ?", (other,))[0][0] == "A2"


# --------------------------------------------------------------------------
# Totals
# --------------------------------------------------------------------------
def sums(query, invoice_id):
    return tracker.invoice_sums(query("SELECT * FROM invoices WHERE id = ?", (invoice_id,))[0],
                                query("SELECT * FROM invoice_lines WHERE invoice_id = ?", (invoice_id,)))


def test_one_line_per_project_and_rate(query, make_project, add, invoice):
    web, app_ = make_project(), make_project(project="App")
    inv = invoice(add(web), add(web, minutes="30"), add(web, rate="150"), add(app_, entry_date="2026-12-09"))
    result = sums(query, inv)
    assert [(i["project"], i["rate"], i["minutes"], i["amount"]) for i in result["items"]] == [
        ("App", 100, 60, 100), ("Website", 100, 90, 150), ("Website", 150, 60, 150)]
    assert (result["total"], result["minutes"]) == (400, 210)
    assert (result["first"], result["last"]) == ("2026-12-01", "2026-12-09")


def test_every_entry_layout_shows_notes_in_date_order(client, make_project, add, invoice):
    pid = make_project()
    late, early = add(pid, notes="wrap-up", entry_date="2026-12-09"), add(pid, notes="kickoff")
    text = page(client, f"/invoices/{invoice(late, early, show_entries='1')}")
    assert text.index("kickoff") < text.index("wrap-up")
    summary = page(client, f"/invoices/{invoice(add(pid, notes='private'))}")
    assert "private" not in summary.split('class="card sheet"')[1]  # notes stay off unless every entry is listed


def test_printed_amounts_add_up(query, make_project, add, invoice):
    """Three 1-minute entries at $100 are $1.67 each, or $5.00 together."""
    pid = make_project()
    ids = [add(pid, minutes="1") for _ in range(6)]
    each, together = sums(query, invoice(*ids[:3], show_entries="1")), sums(query, invoice(*ids[3:]))
    assert [i["amount"] for i in each["items"]] == [Decimal("1.67")] * 3
    assert each["total"] == Decimal("5.01") and together["total"] == Decimal("5.00")


def test_half_cents_round_up_and_tax_is_added(client, query, make_project, add, invoice):
    pid = make_project()
    half = invoice(add(pid, minutes="60", rate="1.005"))  # as a float this would round down
    assert sums(query, half)["total"] == Decimal("1.01")
    inv = invoice(add(pid), tax_rate="8.875%", tax_label="Sales tax")
    result = sums(query, inv)
    assert (result["subtotal"], result["tax"], result["total"]) == (100, Decimal("8.88"), Decimal("108.88"))
    text = page(client, f"/invoices/{inv}")
    assert "Sales tax (8.875%)" in text and "$108.88" in text


def test_no_tax_line_by_default(client, make_project, add, invoice):
    pid = make_project()
    assert "Subtotal" not in page(client, f"/invoices/{invoice(add(pid))}")
    assert "Tax (5%)" in page(client, f"/invoices/{invoice(add(pid), tax_rate='5')}")


@pytest.mark.parametrize("rate", ["nan", "inf"])
def test_rate_must_be_a_real_number(client, query, make_project, rate):
    client.post("/entries/new", data={"project_id": make_project(), "entry_date": "2026-12-01", "minutes": "60",
                                      "rate": rate})
    assert query("SELECT * FROM entries") == []


# --------------------------------------------------------------------------
# A sent invoice doesn't change
# --------------------------------------------------------------------------
def test_details_come_from_settings_and_client_and_are_then_fixed(client, query, make_project, add, invoice):
    def set_details(tag):
        client.post("/settings/business", data={"name": f"Me {tag}", "address": f"1 {tag} St\r\nTown",
                                                "email": f"me@{tag}.test", "due_days": "14"})
        client.post("/settings/payments/1/edit", data={"name": f"Pay {tag}", "details": f"Account {tag}",
                                                       "link": f"https://{tag}.test/pay"})
        client.post("/clients/1/edit", data={"name": f"Client {tag}", "active": "1", "billing_name": f"Payables {tag}",
                                             "billing_email": f"ap@{tag}.test", "billing_address": f"2 {tag} Ave"})
        client.post(f"/projects/{pid}/edit", data={"client_id": 1, "name": f"Project {tag}", "default_rate": "1",
                                                   "active": "1"})
    pid = make_project()
    client.post("/settings/payments/new", data={"name": "First"})
    set_details("old")
    inv = invoice(add(pid), payment_id=[1])
    before = page(client, f"/invoices/{inv}")
    for text in ("Me old", "1 old St\nTown", "me@old.test", "Pay old", "Account old", 'href="https://old.test/pay"', "Payables old", "ap@old.test", "2 old Ave",
                 "Project old"):
        assert text in before
    set_details("new")
    client.post("/settings/payments/1/delete")
    after = page(client, f"/invoices/{inv}")
    # The first view also shows the "created" messages, so compare the invoice itself.
    assert after[after.index('class="card sheet"'):] == before[before.index('class="card sheet"'):]


def test_client_name_is_used_without_a_billing_name(client, make_project, add, invoice):
    assert "<b>Acme</b>" in page(client, f"/invoices/{invoice(add(make_project()))}")


def test_client_form_without_billing_fields_keeps_them(client, query, make_project):
    make_project()
    client.post("/clients/1/edit", data={"name": "Acme", "active": "1", "billing_address": "2 Ave"})
    client.post("/clients/1/edit", data={"name": "Acme Inc", "active": "1"})
    assert query("SELECT name, billing_address FROM clients")[0][:] == ("Acme Inc", "2 Ave")


def test_due_days_set_the_suggested_due_date(client, make_project, add):
    add(make_project())
    assert f'name="due_date" id="f-due_date" value="{date.today() + timedelta(days=30)}"' in page(client, "/invoices/new?client_id=1")
    client.post("/settings/business", data={"due_days": "7"})
    assert f'name="due_date" id="f-due_date" value="{date.today() + timedelta(days=7)}"' in page(client, "/invoices/new?client_id=1")
    client.post("/settings/business", data={"due_days": "-1", "name": "Lost"})
    assert "Lost" not in page(client, "/settings")


# --------------------------------------------------------------------------
# Editing, paying, deleting
# --------------------------------------------------------------------------
def test_editing_moves_the_entries_invoice_date(client, query, make_project, add, invoice):
    eid = add(make_project())
    inv = invoice(eid)
    text = edit_invoice(client, inv, number="77", invoice_date="2026-12-20", note="Thanks")
    assert "77" in text and "Thanks" in text
    client.post(f"/invoices/{inv}/send", data={"number": "77", "invoice_date": "2026-12-20"})
    assert entry(query, eid)["invoiced_on"] == "2026-12-20"
    assert "valid invoice date" in edit_invoice(client, inv, invoice_date="")
    assert query("SELECT number, due_date FROM invoices")[0][:] == ("77", None)


def test_status_and_outstanding(client, make_project, add, invoice):
    pid = make_project()
    today, past = date.today().isoformat(), "2020-01-31"
    paid = invoice(add(pid))
    client.post(f"/invoices/{paid}/paid", data={"paid_on": "2026-12-20"})
    invoice(add(pid, minutes="120"), invoice_date=today, due_date=today)  # due today isn't overdue yet
    invoice(add(pid, minutes="180"), invoice_date="2020-01-01", due_date=past)
    text = page(client, "/invoices")
    assert "Paid Dec 20, 2026" in text and ">Sent<" in text and text.count(">Overdue</span><b") == 1
    assert text.count('<span class="overdue">Overdue</span>') == 1
    assert "<b>$500.00</b>" in text and '<b class="overdue">$300.00</b>' in text


def test_paid_invoice_must_be_marked_unpaid_before_deleting(client, query, make_project, add, invoice):
    eid = add(make_project())
    inv = invoice(eid)
    client.post(f"/invoices/{inv}/paid", data={"paid_on": ""})
    assert query("SELECT paid_on FROM invoices")[0][0] is None
    client.post(f"/invoices/{inv}/paid", data={"paid_on": "2026-12-20"})
    client.post(f"/invoices/{inv}/delete")
    assert query("SELECT paid_on FROM invoices")[0][0] == "2026-12-20"
    client.post(f"/invoices/{inv}/paid", data={"action": "undo"})
    client.post(f"/invoices/{inv}/delete")
    assert query("SELECT * FROM invoices") == [] and query("SELECT * FROM invoice_lines") == []
    assert (entry(query, eid)["invoice_id"], entry(query, eid)["invoiced_on"]) == (None, None)


def test_deleting_leaves_other_invoices_alone_and_frees_the_number(client, query, make_project, add, invoice):
    pid = make_project()
    kept, gone = add(pid), add(pid)
    first, second = invoice(kept), invoice(gone)
    client.post(f"/invoices/{second}/delete")
    assert entry(query, kept)["invoice_id"] == first
    assert len(query("SELECT * FROM invoice_lines")) == 1
    assert tracker_number(client) == "2"
    assert isinstance(invoice(gone), int)


@pytest.mark.parametrize("method, url", [
    ("get", "/invoices/9"), ("get", "/invoices/9/edit"), ("post", "/invoices/9/paid"), ("post", "/invoices/9/delete"),
])
def test_missing_invoice(client, method, url):
    assert getattr(client, method)(url).status_code == 404


# --------------------------------------------------------------------------
# Elsewhere
# --------------------------------------------------------------------------
def test_marking_by_hand_takes_a_date(client, query, make_project, add):
    pid = make_project()
    eid, other = add(pid), add(pid)
    client.post("/entries/invoiced", data={"entry_id": eid, "invoiced_on": "2026-11-30"})
    client.post("/entries/invoiced", data={"entry_id": other, "invoiced_on": "soon"})
    assert entry(query, eid)["invoiced_on"] == "2026-11-30" and entry(query, eid)["invoice_id"] is None
    assert entry(query, other)["invoiced_on"] is None


def test_entries_page_and_csv_show_the_invoice(client, make_project, add, invoice):
    pid = make_project()
    eid, by_hand = add(pid), add(pid, entry_date="2026-12-02")
    inv = invoice(eid, number="INV-9")
    client.post("/entries/invoiced", data={"entry_id": by_hand})
    text = page(client, "/entries?month=2026-12")
    assert f'<a href="/invoices/{inv}">Invoice INV-9</a>' in text
    assert [f'name="entry_id" value="{i}"' in text for i in (eid, by_hand)] == [False, True]
    rows = list(csv.DictReader(io.StringIO(page(client, "/reports.csv?mode=year&year=2026&kind=entries"))))
    assert [r["invoice_number"] for r in rows] == ["INV-9", ""]


def test_text_on_an_invoice_is_escaped(client, make_project, add, invoice):
    text = page(client, f"/invoices/{invoice(add(make_project(project='<script>x</script>')), note='<b>hi</b>')}")
    assert "<script>x" not in text and "<b>hi" not in text


def test_new_invoice_starts_with_the_last_choice_of_lines(client, make_project):
    pid = make_project()
    with_notes = '<option value="1" selected>Every entry, with its date and notes'
    for number, choice, expected in [("1", "1", False), ("2", "0", True), ("3", "0", False)]:
        client.post("/entries/new", data={"project_id": pid, "entry_date": "2026-12-01", "minutes": "60", "rate": "100"})
        assert (with_notes in client.get("/invoices/new?client_id=1").get_data(as_text=True)) == expected
        entry_id = int(number)
        send_invoice(client, {"client_id": 1, "number": number, "invoice_date": "2026-12-15",
                                           "entry_id": [entry_id], "show_entries": choice})


# --------------------------------------------------------------------------
# Describing the work
# --------------------------------------------------------------------------
def describe(client, invoice_id, **boxes):
    client.post(f"/invoices/{invoice_id}/draft")
    return client.post(f"/invoices/{invoice_id}/describe", data={k.replace("_", "-"): v for k, v in boxes.items()},
                       follow_redirects=True).get_data(as_text=True).split('class="card sheet"')[1].split('<div class="card noprint">')[0]


def test_one_line_per_task_with_a_description(client, query, make_project, add):
    pid = make_project()
    for name in ("Design", "Build"):
        client.post(f"/projects/{pid}/tasks/new", data={"name": name})
    add(pid, notes="n-none")
    add(pid, task_id=1, notes="n-wireframes")
    add(pid, task_id=1, notes="n-colors")
    add(pid, task_id=2, notes="n-html")
    resp = send_invoice(client, {"client_id": 1, "number": "1", "invoice_date": "2026-12-15",
                                              "entry_id": [1, 2, 3, 4]})
    assert resp.headers["Location"] == "/invoices/1/describe"
    client.post("/invoices/1/draft")
    client.post("/invoices/1/send", data={"number": "1", "invoice_date": "2026-12-15"})
    assert [(i["task"], i["minutes"], i["id"]) for i in sums(query, 1)["items"]] == [
        ("", 60, 1), ("Build", 60, 4), ("Design", 120, 2)]
    total = sums(query, 1)["total"]
    client.post("/invoices/1/draft")
    text = page(client, "/invoices/1/describe")
    design = text[text.index('id="line-2"'):]
    assert "n-wireframes" in design and "n-colors" in design and "n-html" not in design
    sheet = describe(client, 1, description_2="Mockups\r\nof <three> pages", description_4="", description_99="lost")
    assert "Website / Design</td><td class=\"text\">Mockups\nof &lt;three&gt; pages</td>" in sheet
    assert "Time</h2>" in sheet and "Product/Service" in sheet and "n-" not in sheet and "lost" not in sheet
    assert f"${total:,.2f}" in sheet
    assert "Mockups\nof &lt;three&gt; pages</textarea>" in page(client, "/invoices/1/describe")
    assert "Mockups" not in describe(client, 1, description_2="New wording")


def test_every_entry_starts_with_its_notes_as_the_description(client, make_project, add, invoice):
    pid = make_project()
    inv = invoice(add(pid, notes="kickoff"), add(pid, notes="private"), show_entries="1")
    sheet = describe(client, inv, description_1="Kickoff meeting", description_2="")
    assert "Kickoff meeting" in sheet and "private" not in sheet


def test_descriptions_stay_on_their_own_invoice(client, query, make_project, add, invoice):
    pid = make_project()
    first, second = invoice(add(pid)), invoice(add(pid))
    describe(client, first, description_1="Mine", description_2="Not mine")
    client.post(f"/invoices/{first}/send", data={"number": "1", "invoice_date": "2026-12-15"})
    assert {r[0]: r[1] for r in query("SELECT invoice_id, description FROM invoice_lines")} == {first: "Mine", second: ""}
    assert client.get("/invoices/9/describe").status_code == 404
