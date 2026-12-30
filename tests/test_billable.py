"""Billable and non-billable time, and the lock on invoiced entries."""
import csv
import io
from datetime import date

import pytest

ALL_2026 = "mode=year&year=2026"


@pytest.fixture
def add(client, query, make_project):
    """Add an entry through the app and return its id."""
    def add_entry(project_id, **fields):
        data = {"project_id": project_id, "entry_date": "2026-12-01", "minutes": "60", "rate": "100", **fields}
        client.post("/entries/new", data=data)
        return query("SELECT MAX(id) AS id FROM entries")[0]["id"]
    return add_entry


@pytest.fixture
def mark(client):
    def post(*ids, action="mark"):
        return client.post("/entries/invoiced", data={"entry_id": list(ids), "action": action},
                           follow_redirects=True).get_data(as_text=True)
    return post


def entry(query, entry_id):
    return dict(query("SELECT * FROM entries WHERE id = ?", (entry_id,))[0])


def edit_project(client, query, project_id, **changes):
    p = query("SELECT * FROM projects WHERE id = ?", (project_id,))[0]
    data = {"client_id": p["client_id"], "name": p["name"], "default_rate": p["default_rate"], "active": "1"}
    return client.post(f"/projects/{project_id}/edit", data={**data, **changes}, follow_redirects=True)


def csv_rows(client, kind):
    resp = client.get(f"/reports.csv?{ALL_2026}&kind={kind}")
    return list(csv.DictReader(io.StringIO(resp.get_data(as_text=True))))


# --------------------------------------------------------------------------
# Billable
# --------------------------------------------------------------------------
def test_entry_uses_project_default_unless_overridden(client, query, make_project, add):
    pid = make_project()
    assert entry(query, add(pid))["billable"] == 1
    assert entry(query, add(pid, billable="0"))["billable"] == 0
    edit_project(client, query, pid, default_billable="0")
    assert entry(query, add(pid))["billable"] == 0
    assert entry(query, add(pid, billable="1"))["billable"] == 1


def test_changing_project_default_does_not_rewrite_past_entries(client, query, make_project, add):
    pid = make_project()
    eid = add(pid)
    edit_project(client, query, pid, default_billable="0")
    assert entry(query, eid)["billable"] == 1


def test_new_project_can_be_non_billable(client, query, make_project):
    make_project()
    client.post("/projects/new", data={"client_id": 1, "name": "Admin", "default_rate": "0", "default_billable": "0"})
    assert query("SELECT default_billable FROM projects WHERE name = 'Admin'")[0][0] == 0


def test_editing_a_project_without_the_field_keeps_its_default(client, query, make_project):
    pid = make_project()
    edit_project(client, query, pid, default_billable="0")
    edit_project(client, query, pid, name="Renamed")
    assert query("SELECT name, default_billable FROM projects")[0][:] == ("Renamed", 0)


def test_timer_uses_project_default_when_it_stops(client, query, make_project):
    pid = make_project()
    client.post("/timer/start", data={"project_id": pid})
    edit_project(client, query, pid, default_billable="0")
    client.post("/timer/stop")
    assert query("SELECT billable FROM entries")[0]["billable"] == 0


def test_non_billable_time_has_no_amount_but_keeps_its_rate(client, query, make_project, add):
    pid = make_project()
    eid = add(pid, billable="0")
    assert csv_rows(client, "entries")[0]["amount"] == "0.00"
    data = {"project_id": pid, "entry_date": "2026-12-01", "minutes": "60", "rate": "100"}
    client.post(f"/entries/{eid}/edit", data=data)  # field missing: unchanged
    assert entry(query, eid)["billable"] == 0 and entry(query, eid)["rate"] == 100
    client.post(f"/entries/{eid}/edit", data={**data, "billable": "1"})
    assert csv_rows(client, "entries")[0]["amount"] == "100.00"


def test_unknown_project_is_refused(client, query, make_project, add):
    make_project()
    client.post("/entries/new", data={"project_id": 999, "entry_date": "2026-12-01", "minutes": "60", "rate": "1"})
    assert query("SELECT * FROM entries") == []


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------
def test_reports_split_billable_and_uninvoiced(client, make_project, add, mark):
    pid = make_project()
    invoiced = add(pid)
    add(pid, minutes="30")
    add(pid, minutes="120", billable="0")
    mark(invoiced)

    row, total = csv_rows(client, "summary")
    for r in (row, total):
        assert (r["hours"], r["amount"], r["billable_hours"], r["uninvoiced_amount"]) == ("3.50", "150.00", "1.50", "50.00")

    page = client.get(f"/reports?{ALL_2026}").get_data(as_text=True)
    assert "$100.00" in page  # avg rate is 150 / 1.5 billable hours
    assert "$42.86" not in page  # not 150 / 3.5 hours

    rows = csv_rows(client, "entries")
    assert [(r["billable"], r["invoiced_on"]) for r in rows] == [
        ("yes", date.today().isoformat()), ("yes", ""), ("no", "")]


def test_report_with_only_non_billable_time(client, make_project, add):
    add(make_project(), billable="0")
    assert client.get(f"/reports?{ALL_2026}").status_code == 200


# --------------------------------------------------------------------------
# Invoiced lock
# --------------------------------------------------------------------------
def test_invoiced_entry_cannot_be_edited_or_deleted_until_unmarked(client, query, make_project, add, mark):
    pid = make_project()
    eid = add(pid)
    mark(eid)
    before = entry(query, eid)
    assert before["invoiced_on"] == date.today().isoformat()

    data = {"project_id": pid, "entry_date": "2026-12-01", "minutes": "5", "rate": "1", "billable": "0"}
    assert client.get(f"/entries/{eid}/edit").status_code == 302
    page = client.post(f"/entries/{eid}/edit", data=data, follow_redirects=True).get_data(as_text=True)
    assert "locked" in page
    client.post(f"/entries/{eid}/delete")
    assert entry(query, eid) == before

    mark(eid, action="unmark")
    assert entry(query, eid) == {**before, "invoiced_on": None}
    client.post(f"/entries/{eid}/edit", data=data)
    assert entry(query, eid)["minutes"] == 5
    client.post(f"/entries/{eid}/delete")
    assert query("SELECT * FROM entries") == []


def test_marking_skips_non_billable_and_already_invoiced(query, make_project, add, mark):
    pid = make_project()
    old, new, free, untouched = add(pid), add(pid), add(pid, billable="0"), add(pid)
    mark(old)
    query("UPDATE entries SET invoiced_on = '2026-01-31' WHERE id = ?", (old,))
    page = mark(old, new, free, new)  # a repeated id counts once
    assert "marked as invoiced: 1." in page and "already invoiced or on a draft: 2." in page
    assert entry(query, old)["invoiced_on"] == "2026-01-31"  # keeps its original date
    assert entry(query, new)["invoiced_on"] == date.today().isoformat()
    assert entry(query, free)["invoiced_on"] is None
    assert entry(query, untouched)["invoiced_on"] is None


def test_marking_nothing_explains(mark):
    assert "Tick the entries first" in mark()


def test_project_with_invoiced_entries_cannot_change_client(client, query, make_project, add, mark):
    pid, other = make_project(), make_project(client_name="Beta", project="App")
    beta = query("SELECT client_id FROM projects WHERE id = ?", (other,))[0][0]
    eid = add(pid)
    mark(eid)
    page = edit_project(client, query, pid, client_id=beta).get_data(as_text=True)
    assert "be moved to another client" in page
    assert query("SELECT client_id FROM projects WHERE id = ?", (pid,))[0][0] != beta
    edit_project(client, query, pid, name="Renamed")
    assert query("SELECT name FROM projects WHERE id = ?", (pid,))[0][0] == "Renamed"
    mark(eid, action="unmark")
    edit_project(client, query, pid, client_id=beta)
    assert query("SELECT client_id FROM projects WHERE id = ?", (pid,))[0][0] == beta


# --------------------------------------------------------------------------
# Entries page
# --------------------------------------------------------------------------
@pytest.mark.parametrize("args, expected", [
    ("month=", {"open", "sent", "free", "beta", "old"}),
    ("month=2026-12", {"open", "sent", "free", "beta"}),
    ("month=&client_id=1", {"open", "sent", "free", "old"}),
    ("month=&status=uninvoiced", {"open", "beta", "old"}),
    ("month=&status=invoiced", {"sent"}),
    ("month=&status=nonbillable", {"free"}),
    ("month=&client_id=1&status=uninvoiced", {"open", "old"}),
    ("month=2026-12&client_id=1&status=uninvoiced", {"open"}),
])
def test_entry_filters(client, make_project, add, mark, args, expected):
    acme, beta = make_project(), make_project(client_name="Beta", project="App")
    add(acme, notes="note-open")
    mark(add(acme, notes="note-sent"))
    add(acme, notes="note-free", billable="0")
    add(beta, notes="note-beta")
    add(acme, notes="note-old", entry_date="2026-01-05")
    page = client.get(f"/entries?{args}").get_data(as_text=True)
    assert {n for n in ("open", "sent", "free", "beta", "old") if f"note-{n}" in page} == expected


def test_only_markable_entries_have_a_tick_box_and_locked_ones_have_no_buttons(client, make_project, add, mark):
    pid = make_project()
    open_, sent, free = add(pid), add(pid), add(pid, billable="0")
    mark(sent)
    page = client.get("/entries?month=2026-12").get_data(as_text=True)
    assert [f'name="entry_id" value="{i}"' in page for i in (open_, sent, free)] == [True, True, False]
    assert [f"/entries/{i}/edit" in page for i in (open_, sent, free)] == [True, False, True]
