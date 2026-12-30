"""Tests for the rules listed under "Decisions to preserve" in HANDOFF.md."""
import csv
import io
import sqlite3
from datetime import datetime, timedelta

import pytest

import app as tracker


def add_entry(client, project_id, **fields):
    data = {"project_id": project_id, "entry_date": "2026-12-01", "rate": "100", "notes": ""}
    data.update(fields)
    return client.post("/entries/new", data=data)


# --------------------------------------------------------------------------
# Typed durations
# --------------------------------------------------------------------------
@pytest.mark.parametrize("raw, minutes", [
    ("90", 90), ("1:30", 90), ("1.5h", 90), ("0:45", 45), ("2H", 120), (" 15 ", 15),
])
def test_parse_minutes_accepts_documented_formats(raw, minutes):
    assert tracker.parse_minutes(raw) == minutes


@pytest.mark.parametrize("raw", ["", "0", "0:00", "-5", "abc", "1.5"])
def test_parse_minutes_rejects_bad_input(raw):
    with pytest.raises(ValueError):
        tracker.parse_minutes(raw)


@pytest.mark.parametrize("raw, rate", [("100", 100.0), ("$1,250.50", 1250.5), ("0", 0.0)])
def test_parse_rate(raw, rate):
    assert tracker.parse_rate(raw) == rate


@pytest.mark.parametrize("raw", ["-1", "lots", ""])
def test_parse_rate_rejects_bad_input(raw):
    with pytest.raises(ValueError):
        tracker.parse_rate(raw)


# --------------------------------------------------------------------------
# Rates are snapshots
# --------------------------------------------------------------------------
def test_changing_default_rate_does_not_rewrite_past_entries(client, query, make_project):
    pid = make_project(rate="100")
    add_entry(client, pid, minutes="60", rate="100")
    client_id = query("SELECT client_id FROM projects WHERE id = ?", (pid,))[0]["client_id"]

    client.post(f"/projects/{pid}/edit", data={"client_id": client_id, "name": "Website",
                                                "default_rate": "150", "active": "1"})

    assert query("SELECT default_rate FROM projects WHERE id = ?", (pid,))[0]["default_rate"] == 150
    assert [r["rate"] for r in query("SELECT rate FROM entries")] == [100]


def test_timer_logs_at_projects_current_rate(client, query, make_project):
    pid = make_project(rate="80")
    client.post("/timer/start", data={"project_id": pid})
    client_id = query("SELECT client_id FROM projects WHERE id = ?", (pid,))[0]["client_id"]
    client.post(f"/projects/{pid}/edit", data={"client_id": client_id, "name": "Website",
                                                "default_rate": "95", "active": "1"})
    client.post("/timer/stop")
    assert query("SELECT rate FROM entries")[0]["rate"] == 95


# --------------------------------------------------------------------------
# Amounts are calculated, summed before rounding
# --------------------------------------------------------------------------
def test_report_totals_sum_before_rounding(client, make_project):
    pid = make_project(rate="1")
    for _ in range(3):  # each is $0.0167; rounding each first would give $0.06
        add_entry(client, pid, minutes="1", rate="1")

    resp = client.get("/reports.csv?mode=month&month=2026-12&kind=summary")
    rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
    assert rows[0] == ["client", "project", "entries", "minutes", "hours", "amount",
                       "billable_hours", "uninvoiced_amount", "task"]
    assert rows[-1] == ["TOTAL", "", "3", "3", "0.05", "0.05", "0.05", "0.05", ""]


def test_entry_csv_amount_and_times(client, make_project):
    pid = make_project()
    add_entry(client, pid, start_time="09:00", end_time="10:30", rate="100", notes="kickoff")

    resp = client.get("/reports.csv?mode=month&month=2026-12&kind=entries")
    rows = list(csv.DictReader(io.StringIO(resp.get_data(as_text=True))))
    assert rows == [{"date": "2026-12-01", "start": "2026-12-01 09:00", "end": "2026-12-01 10:30",
                     "client": "Acme", "project": "Website", "minutes": "90", "hours": "1.50",
                     "rate": "100.00", "amount": "150.00", "notes": "kickoff",
                     "billable": "yes", "invoiced_on": "", "invoice_number": "",
                     "break_minutes": "0", "task": ""}]


def test_report_filters_by_period_and_client(client, query, make_project):
    a = make_project(client_name="Acme", project="Site")
    b = make_project(client_name="Beta", project="App")
    add_entry(client, a, entry_date="2026-12-01", minutes="60")
    add_entry(client, b, entry_date="2026-12-02", minutes="30")
    add_entry(client, a, entry_date="2026-11-30", minutes="999")  # outside December

    client_a = query("SELECT id FROM clients WHERE name = 'Acme'")[0]["id"]
    resp = client.get(f"/reports.csv?mode=month&month=2026-12&kind=summary&client_id={client_a}")
    rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
    assert rows[1:] == [["Acme", "Site", "1", "60", "1.00", "100.00", "1.00", "100.00", ""],
                        ["TOTAL", "", "1", "60", "1.00", "100.00", "1.00", "100.00", ""]]


# --------------------------------------------------------------------------
# Start/end times drive the duration
# --------------------------------------------------------------------------
def test_start_and_end_times_set_minutes(client, query, make_project):
    pid = make_project()
    add_entry(client, pid, start_time="09:15", end_time="11:00", minutes="5")  # typed 5 is ignored
    e = query("SELECT * FROM entries")[0]
    assert (e["minutes"], e["started_at"], e["ended_at"]) == (105, "2026-12-01T09:15", "2026-12-01T11:00")


def test_overnight_entry_is_dated_by_its_start(client, query, make_project):
    pid = make_project()
    add_entry(client, pid, entry_date="2026-12-01", start_time="23:30",
              end_date="2026-12-02", end_time="01:00")
    e = query("SELECT * FROM entries")[0]
    assert (e["entry_date"], e["minutes"]) == ("2026-12-01", 90)


@pytest.mark.parametrize("fields", [
    {"start_time": "10:00", "end_time": "09:00"},  # end before start
    {"start_time": "10:00"},                        # only one time
    {"minutes": ""},                                # no duration at all
])
def test_invalid_entries_are_not_saved(client, query, make_project, fields):
    pid = make_project()
    add_entry(client, pid, **fields)
    assert query("SELECT COUNT(*) AS n FROM entries")[0]["n"] == 0


def test_duration_only_entry_has_no_times(client, query, make_project):
    pid = make_project()
    add_entry(client, pid, minutes="1:30")
    e = query("SELECT * FROM entries")[0]
    assert (e["minutes"], e["started_at"], e["ended_at"]) == (90, None, None)


def test_editing_notes_keeps_timer_seconds_and_duration(client, query, make_project):
    pid = make_project()
    query("INSERT INTO entries (project_id, entry_date, minutes, rate, notes, started_at, ended_at)"
          " VALUES (?, '2026-12-01', 61, 100, 'old', '2026-12-01T09:00:40', '2026-12-01T10:01:10')", (pid,))
    eid = query("SELECT id FROM entries")[0]["id"]

    client.post(f"/entries/{eid}/edit", data={
        "project_id": pid, "entry_date": "2026-12-01", "start_time": "09:00",
        "end_date": "2026-12-01", "end_time": "10:01", "rate": "100", "notes": "new"})

    e = query("SELECT * FROM entries")[0]
    assert (e["notes"], e["minutes"], e["started_at"], e["ended_at"]) == (
        "new", 61, "2026-12-01T09:00:40", "2026-12-01T10:01:10")


def test_editing_times_recalculates_duration(client, query, make_project):
    pid = make_project()
    query("INSERT INTO entries (project_id, entry_date, minutes, rate, notes, started_at, ended_at)"
          " VALUES (?, '2026-12-01', 61, 100, '', '2026-12-01T09:00:40', '2026-12-01T10:01:10')", (pid,))
    eid = query("SELECT id FROM entries")[0]["id"]

    client.post(f"/entries/{eid}/edit", data={
        "project_id": pid, "entry_date": "2026-12-01", "start_time": "09:00",
        "end_date": "2026-12-01", "end_time": "09:30", "rate": "100", "notes": ""})

    e = query("SELECT * FROM entries")[0]
    assert (e["minutes"], e["started_at"], e["ended_at"]) == (30, "2026-12-01T09:00", "2026-12-01T09:30")


# --------------------------------------------------------------------------
# Timer rules
# --------------------------------------------------------------------------
def set_timer_start(query, when):
    query("UPDATE timer SET started_at = ? WHERE id = 1", (when.isoformat(timespec="seconds"),))


def test_timer_rounds_to_nearest_minute(client, query, make_project):
    pid = make_project()
    client.post("/timer/start", data={"project_id": pid, "notes": "focus"})
    set_timer_start(query, datetime.now() - timedelta(minutes=90, seconds=40))
    client.post("/timer/stop", data={"notes": "focus"})

    e = query("SELECT * FROM entries")[0]
    assert e["minutes"] == 91
    assert e["notes"] == "focus"
    assert query("SELECT COUNT(*) AS n FROM timer")[0]["n"] == 0


def test_timer_minimum_is_one_minute(client, query, make_project):
    pid = make_project()
    client.post("/timer/start", data={"project_id": pid})
    client.post("/timer/stop")
    assert query("SELECT minutes FROM entries")[0]["minutes"] == 1


def test_timer_is_logged_on_the_day_it_started(client, query, make_project):
    pid = make_project()
    client.post("/timer/start", data={"project_id": pid})
    started = (datetime.now() - timedelta(days=1)).replace(hour=23, minute=50, second=0, microsecond=0)
    set_timer_start(query, started)
    client.post("/timer/stop")
    assert query("SELECT entry_date FROM entries")[0]["entry_date"] == started.date().isoformat()


def test_only_one_timer_at_a_time(client, query, make_project):
    a = make_project(project="One")
    b = make_project(project="Two")
    client.post("/timer/start", data={"project_id": a})
    client.post("/timer/start", data={"project_id": b})
    rows = query("SELECT project_id FROM timer")
    assert [r["project_id"] for r in rows] == [a]


def test_discarding_timer_saves_nothing(client, query, make_project):
    pid = make_project()
    client.post("/timer/start", data={"project_id": pid})
    client.post("/timer/discard")
    assert query("SELECT COUNT(*) AS n FROM entries")[0]["n"] == 0
    assert query("SELECT COUNT(*) AS n FROM timer")[0]["n"] == 0


# --------------------------------------------------------------------------
# Archive, don't delete
# --------------------------------------------------------------------------
def test_client_with_projects_cannot_be_deleted(client, query, make_project):
    make_project()
    client_id = query("SELECT id FROM clients")[0]["id"]
    client.post(f"/clients/{client_id}/delete")
    assert query("SELECT COUNT(*) AS n FROM clients")[0]["n"] == 1


def test_empty_client_can_be_deleted(client, query):
    client.post("/clients/new", data={"name": "Empty"})
    client_id = query("SELECT id FROM clients")[0]["id"]
    client.post(f"/clients/{client_id}/delete")
    assert query("SELECT COUNT(*) AS n FROM clients")[0]["n"] == 0


def test_project_with_entries_cannot_be_deleted(client, query, make_project):
    pid = make_project()
    add_entry(client, pid, minutes="30")
    client.post(f"/projects/{pid}/delete")
    assert query("SELECT COUNT(*) AS n FROM projects")[0]["n"] == 1


def test_project_with_running_timer_cannot_be_deleted(client, query, make_project):
    pid = make_project()
    client.post("/timer/start", data={"project_id": pid})
    client.post(f"/projects/{pid}/delete")
    assert query("SELECT COUNT(*) AS n FROM projects")[0]["n"] == 1


def test_archived_project_leaves_pickers_but_stays_in_reports(client, query, make_project):
    pid = make_project(project="Old work")
    add_entry(client, pid, minutes="60")
    client_id = query("SELECT client_id FROM projects WHERE id = ?", (pid,))[0]["client_id"]
    client.post(f"/projects/{pid}/edit", data={"client_id": client_id, "name": "Old work",
                                                "default_rate": "100"})  # no "active" = archived

    assert query("SELECT active FROM projects WHERE id = ?", (pid,))[0]["active"] == 0
    with tracker.app.test_request_context():
        assert pid not in [p["id"] for p in tracker.project_choices()]
        assert pid in [p["id"] for p in tracker.project_choices(include_id=pid)]
    report = client.get("/reports?mode=month&month=2026-12").get_data(as_text=True)
    assert "Old work" in report


# --------------------------------------------------------------------------
# Database setup and sync safety
# --------------------------------------------------------------------------
def test_init_db_adds_time_columns_to_old_databases(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE firms (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE projects (id INTEGER PRIMARY KEY, firm_id INTEGER NOT NULL, name TEXT NOT NULL,
                               default_rate REAL NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE entries (id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, entry_date TEXT NOT NULL,
                              minutes INTEGER NOT NULL, rate REAL NOT NULL, notes TEXT NOT NULL DEFAULT '',
                              created_at TEXT);
        INSERT INTO entries (project_id, entry_date, minutes, rate) VALUES (1, '2025-01-01', 30, 50);
    """)
    conn.close()

    monkeypatch.setattr(tracker, "DB_PATH", path)
    tracker.init_db()

    conn = sqlite3.connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(entries)")}
    kept = conn.execute("SELECT minutes, started_at FROM entries").fetchall()
    conn.close()
    assert {"started_at", "ended_at"} <= cols
    assert kept == [(30, None)]


def test_database_does_not_use_wal(client, query):
    client.get("/")
    assert query("PRAGMA journal_mode")[0][0].lower() != "wal"


def test_conflict_copies_are_detected(db_path, client, tmp_path):
    (tmp_path / "indihours-LAPTOP.db").write_bytes(b"")
    (tmp_path / "indihours (1).db").write_bytes(b"")
    (tmp_path / "unrelated.db").write_bytes(b"")
    assert tracker.conflict_copies() == ["indihours (1).db", "indihours-LAPTOP.db"]
    assert "Sync conflict" in client.get("/").get_data(as_text=True)


# --------------------------------------------------------------------------
# Every page renders
# --------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "/", "/entries", "/entries?month=all", "/expenses", "/expenses?month=all", "/invoices", "/invoices/new", "/projects",
    "/reports", "/reports?mode=year&year=2026", "/reports?mode=range&start=2026-12-31&end=2026-12-01",
])
def test_pages_render(client, make_project, url):
    pid = make_project()
    add_entry(client, pid, minutes="30")
    assert client.get(url).status_code == 200
