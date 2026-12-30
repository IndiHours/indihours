"""Pausing the timer, and breaks on entries."""
import csv
import io
from datetime import datetime, timedelta

import pytest


def ago(**kw):
    return (datetime.now() - timedelta(**kw)).isoformat(timespec="seconds")


@pytest.fixture
def start(client, query, make_project):
    """Start a timer, then set its times as if it had been running for a while."""
    def start_timer(started, paused=None, break_seconds=0):
        client.post("/timer/start", data={"project_id": make_project(), "notes": "focus"})
        query("UPDATE timer SET started_at = ?, paused_at = ?, break_seconds = ?", (started, paused, break_seconds))
    return start_timer


def entry(query):
    return query("SELECT * FROM entries ORDER BY id DESC")[0]


def test_break_is_left_out_of_the_time_worked(client, query, start):
    start(ago(minutes=150), break_seconds=15 * 60)
    client.post("/timer/stop")
    e = entry(query)
    assert (e["minutes"], e["break_minutes"]) == (135, 15)


def test_pause_and_resume_add_up(client, query, start):
    start(ago(minutes=60), break_seconds=300)
    client.post("/timer/pause", data={"notes": "typed while running"})
    timer = query("SELECT * FROM timer")[0]
    assert timer["paused_at"] and timer["notes"] == "typed while running"
    query("UPDATE timer SET paused_at = ?", (ago(minutes=10),))
    client.post("/timer/resume", data={"notes": "back"})
    timer = query("SELECT * FROM timer")[0]
    assert timer["paused_at"] is None and timer["notes"] == "back"
    assert 900 <= timer["break_seconds"] <= 903


def test_stopping_while_paused_ends_the_entry_when_the_break_began(client, query, start):
    paused = ago(minutes=30)
    start(ago(minutes=90), paused=paused)
    client.post("/timer/stop")
    e = entry(query)
    assert (e["minutes"], e["break_minutes"], e["ended_at"]) == (60, 0, paused)
    assert query("SELECT * FROM timer") == []


def test_paused_clock_stands_still(client, start):
    start(ago(hours=5), paused=ago(hours=3), break_seconds=1800)
    page = client.get("/").get_data(as_text=True)
    assert 'data-elapsed="5400"' in page and "data-paused" in page and ">1:30:00</div>" in page
    assert "On a break since" in page and "Resume" in page and "Pause</button>" not in page


@pytest.mark.parametrize("first, second", [("pause", "pause"), ("discard", "pause"), ("discard", "resume"),
                                           (None, "resume")])
def test_pause_and_resume_out_of_turn_change_nothing(client, query, start, first, second):
    start(ago(minutes=60))
    if first:
        client.post(f"/timer/{first}")
    before = query("SELECT * FROM timer")
    assert client.post(f"/timer/{second}", follow_redirects=True).status_code == 200
    assert query("SELECT * FROM timer") == before


# Entries typed or edited by hand
def add(client, pid, **fields):
    data = {"project_id": pid, "entry_date": "2026-12-01", "rate": "100", "start_time": "09:00", "end_time": "11:30",
            **fields}
    return client.post("/entries/new", data=data, follow_redirects=True).get_data(as_text=True)


def test_typed_break(client, query, make_project):
    add(client, make_project(), break_minutes="15")
    e = entry(query)
    assert (e["minutes"], e["break_minutes"]) == (135, 15)
    assert "15 min break" in client.get("/entries?month=2026-12").get_data(as_text=True)
    rows = csv.DictReader(io.StringIO(client.get("/reports.csv?mode=year&year=2026&kind=entries").get_data(as_text=True)))
    assert [(r["minutes"], r["amount"], r["break_minutes"]) for r in rows] == [("135", "225.00", "15")]


@pytest.mark.parametrize("fields, message", [
    ({"break_minutes": "150"}, "must be shorter"),
    ({"break_minutes": "-5"}, "whole number of minutes"),
    ({"break_minutes": "1:30"}, "whole number of minutes"),
    ({"break_minutes": "15", "start_time": "", "end_time": "", "minutes": "60"}, "needs a start and end time"),
])
def test_break_that_makes_no_sense_is_refused(client, query, make_project, fields, message):
    assert message in add(client, make_project(), **fields)
    assert query("SELECT * FROM entries") == []


def test_editing_keeps_the_break(client, query, start):
    start("2026-12-01T09:00:20", paused="2026-12-01T11:30:05", break_seconds=920)
    client.post("/timer/stop")
    e = entry(query)
    assert (e["minutes"], e["break_minutes"]) == (134, 15)
    form = {"project_id": e["project_id"], "entry_date": "2026-12-01", "rate": "100", "start_time": "09:00",
            "end_date": "2026-12-01", "end_time": "11:30", "break_minutes": "15", "notes": "new"}
    client.post(f"/entries/{e['id']}/edit", data=form)
    kept = entry(query)
    assert (kept["minutes"], kept["started_at"], kept["notes"]) == (134, "2026-12-01T09:00:20", "new")
    client.post(f"/entries/{e['id']}/edit", data={**form, "end_time": "12:00"})
    assert (entry(query)["minutes"], entry(query)["break_minutes"]) == (165, 15)
    client.post(f"/entries/{e['id']}/edit", data={**form, "break_minutes": ""})
    assert (entry(query)["minutes"], entry(query)["break_minutes"]) == (150, 0)
