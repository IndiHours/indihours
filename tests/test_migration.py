"""The database version number, and upgrading databases from older versions."""
import csv
import io
import os
import sqlite3

import pytest

import app as tracker
from conftest import send_invoice

# The full layout just before the rename.
OLD_SCHEMA = """
CREATE TABLE firms (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL UNIQUE,
    active  INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE projects (
    id            INTEGER PRIMARY KEY,
    firm_id       INTEGER NOT NULL REFERENCES firms(id),
    name          TEXT NOT NULL,
    default_rate  REAL NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1,
    UNIQUE (firm_id, name)
);
CREATE TABLE entries (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    entry_date  TEXT NOT NULL,
    minutes     INTEGER NOT NULL CHECK (minutes > 0),
    rate        REAL NOT NULL,
    notes       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    started_at  TEXT,
    ended_at    TEXT
);
CREATE INDEX idx_entries_date ON entries (entry_date);
CREATE TABLE timer (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    started_at  TEXT NOT NULL,
    notes       TEXT NOT NULL DEFAULT ''
);
"""
# Ids have gaps, as they do after deletions.
OLD_DATA = """
INSERT INTO firms (id, name, active) VALUES (3, 'Acme', 1), (7, 'Old Co', 0);
INSERT INTO projects (id, firm_id, name, default_rate, active)
    VALUES (2, 3, 'Site', 100, 1), (5, 7, 'Audit', 80, 0);
INSERT INTO entries (id, project_id, entry_date, minutes, rate, notes, created_at, started_at, ended_at)
    VALUES (4, 2, '2026-12-01', 90, 95.5, 'kickoff', '2026-12-01 10:30:00', '2026-12-01T09:00', '2026-12-01T10:30'),
           (9, 5, '2026-12-02', 30, 80, '', '2026-12-02 09:00:00', NULL, NULL);
INSERT INTO timer (id, project_id, started_at, notes) VALUES (1, 2, '2026-12-03T09:00:00', 'running');
"""


def run(path, sql):
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(sql).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def dump(path):
    conn = sqlite3.connect(path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def tables(path):
    return {r[0] for r in run(path, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def make_old_database(path):
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA + OLD_DATA)
    conn.close()


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    path = str(tmp_path / "indihours.db")
    make_old_database(path)
    monkeypatch.setattr(tracker, "DB_PATH", path)
    monkeypatch.setattr(tracker, "DATA_PROBLEM", None)
    return path


# Takes away what version 9 added.
NO_DRAFTS = ("DROP TABLE draft_descriptions", "ALTER TABLE invoices DROP COLUMN draft")


# Takes away what version 10 added.
NO_DEFAULT_TAX = ("ALTER TABLE clients DROP COLUMN tax_rate",
                  *(f"ALTER TABLE business DROP COLUMN {c}" for c in ("tax_label", "tax_rate", "tax_expenses")))


def backup_of(path):
    return path + f".before-v{tracker.SCHEMA_VERSION}.bak"


def test_upgrade_keeps_every_row(old_db):
    before = {t: run(old_db, f"SELECT * FROM {t} ORDER BY id") for t in ("firms", "projects", "entries", "timer")}
    tracker.init_db()
    assert tables(old_db) == {"clients", "projects", "entries", "timer", "invoices", "invoice_lines", "business",
                              "expenses", "invoice_expenses", "expense_categories", "tasks", "products",
                              "invoice_products", "payment_options", "invoice_payments", "draft_descriptions"}
    assert run(old_db, "SELECT * FROM clients ORDER BY id") == [r + ("", "", "", None) for r in before["firms"]]
    assert run(old_db, "SELECT * FROM timer") == [r + (None, 0, None) for r in before["timer"]]
    # New columns are added at the end: billable, not invoiced, and no billing details.
    assert run(old_db, "SELECT * FROM projects ORDER BY id") == [r + (1,) for r in before["projects"]]
    assert run(old_db, "SELECT * FROM entries ORDER BY id") == [r + (1, None, None, 0, None) for r in before["entries"]]
    assert run(old_db, "SELECT client_id FROM projects ORDER BY id") == [(3,), (7,)]
    assert run(old_db, "PRAGMA foreign_key_check") == []
    assert run(old_db, "PRAGMA integrity_check") == [("ok",)]


@pytest.mark.parametrize("client_id, name, rule", [(99, "New", "FOREIGN KEY"), (3, "Site", "UNIQUE")])
def test_upgraded_database_still_enforces_its_rules(old_db, client_id, name, rule):
    tracker.init_db()
    conn = tracker.connect()
    try:
        with pytest.raises(sqlite3.IntegrityError, match=rule):
            conn.execute("INSERT INTO projects (client_id, name) VALUES (?, ?)", (client_id, name))
    finally:
        conn.close()


def test_upgrade_from_version_1(old_db):
    """Version 1 had clients, but not billable time or the invoiced lock."""
    run(old_db, "ALTER TABLE firms RENAME TO clients")
    run(old_db, "ALTER TABLE projects RENAME COLUMN firm_id TO client_id")
    run(old_db, "PRAGMA user_version = 1")
    before = {t: run(old_db, f"SELECT * FROM {t} ORDER BY id") for t in ("clients", "projects", "entries", "timer")}
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert run(old_db, "SELECT * FROM clients ORDER BY id") == [r + ("", "", "", None) for r in before["clients"]]
    assert run(old_db, "SELECT * FROM timer") == [r + (None, 0, None) for r in before["timer"]]
    assert run(old_db, "SELECT * FROM projects ORDER BY id") == [r + (1,) for r in before["projects"]]
    assert run(old_db, "SELECT * FROM entries ORDER BY id") == [r + (1, None, None, 0, None) for r in before["entries"]]
    assert os.path.exists(backup_of(old_db))


def test_upgrade_from_version_2(old_db):
    """Version 2 had the invoiced lock, but no invoices. Marked time stays locked."""
    run(old_db, "ALTER TABLE firms RENAME TO clients")
    run(old_db, "ALTER TABLE projects RENAME COLUMN firm_id TO client_id")
    run(old_db, "ALTER TABLE projects ADD COLUMN default_billable INTEGER NOT NULL DEFAULT 1")
    run(old_db, "ALTER TABLE entries ADD COLUMN billable INTEGER NOT NULL DEFAULT 1")
    run(old_db, "ALTER TABLE entries ADD COLUMN invoiced_on TEXT")
    run(old_db, "UPDATE entries SET invoiced_on = '2026-12-05' WHERE id = 4")
    run(old_db, "UPDATE entries SET billable = 0 WHERE id = 9")
    run(old_db, "PRAGMA user_version = 2")
    before = {t: run(old_db, f"SELECT * FROM {t} ORDER BY id") for t in ("clients", "projects", "entries", "timer")}
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert run(old_db, "SELECT * FROM clients ORDER BY id") == [r + ("", "", "", None) for r in before["clients"]]
    assert run(old_db, "SELECT * FROM projects ORDER BY id") == before["projects"]
    assert run(old_db, "SELECT * FROM entries ORDER BY id") == [r + (None, 0, None) for r in before["entries"]]
    assert run(old_db, "SELECT * FROM timer") == [r + (None, 0, None) for r in before["timer"]]
    assert run(old_db, "PRAGMA foreign_key_check") == []
    assert os.path.exists(backup_of(old_db))
    test_client = tracker.app.test_client()
    test_client.post("/entries/4/delete")
    assert run(old_db, "SELECT COUNT(*) FROM entries") == [(2,)]


def test_upgrade_from_version_3(old_db):
    """Version 3 had invoices, but no expenses. Invoices already sent stay the same."""
    tracker.init_db()
    os.remove(backup_of(old_db))
    test_client = tracker.app.test_client()
    send_invoice(test_client, {"client_id": 3, "number": "7", "invoice_date": "2026-12-15",
                                            "tax_rate": "10", "entry_id": 4})
    sent = test_client.get("/invoices/1").get_data(as_text=True).split('class="card sheet"')[1]
    # Take away what later versions added.
    for sql in ("DROP TABLE expenses", "DROP TABLE invoice_expenses", "DROP TABLE expense_categories", "ALTER TABLE invoices DROP COLUMN tax_expenses", *NO_DRAFTS,
                "PRAGMA user_version = 3"):
        run(old_db, sql)
    before = {t: run(old_db, f"SELECT * FROM {t}") for t in ("clients", "projects", "entries", "invoices", "invoice_lines")}
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    before["invoices"] = [r + (0, 0) for r in before["invoices"]]
    assert {t: run(old_db, f"SELECT * FROM {t}") for t in before} == before
    assert test_client.get("/invoices/1").get_data(as_text=True).split('class="card sheet"')[1] == sent
    assert os.path.exists(backup_of(old_db))


def test_upgrade_from_version_4(old_db):
    """Version 4 had expenses, but no categories."""
    tracker.init_db()
    os.remove(backup_of(old_db))
    run(old_db, "INSERT INTO expenses (client_id, expense_date, description, amount_cents)"
                " VALUES (3, '2026-12-01', 'Train', 6420)")
    for sql in ("ALTER TABLE expenses DROP COLUMN category_id", "DROP TABLE expense_categories",
                "PRAGMA user_version = 4"):
        run(old_db, sql)
    before = run(old_db, "SELECT * FROM expenses")
    tracker.init_db()
    assert run(old_db, "SELECT * FROM expenses") == [r + (None,) for r in before]
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert os.path.exists(backup_of(old_db))
    assert "Train" in tracker.app.test_client().get("/expenses?month=").get_data(as_text=True)


def test_upgrade_from_version_5(old_db):
    """Version 5 had no breaks. A timer left running keeps running, and can be paused."""
    tracker.init_db()
    os.remove(backup_of(old_db))
    for sql in ("ALTER TABLE entries DROP COLUMN break_minutes", "ALTER TABLE timer DROP COLUMN paused_at",
                "ALTER TABLE timer DROP COLUMN break_seconds", "PRAGMA user_version = 5"):
        run(old_db, sql)
    before = {t: run(old_db, f"SELECT * FROM {t} ORDER BY id") for t in ("entries", "timer")}
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert run(old_db, "SELECT * FROM entries ORDER BY id") == [r + (0,) for r in before["entries"]]
    assert run(old_db, "SELECT * FROM timer") == [r + (None, 0) for r in before["timer"]]
    assert os.path.exists(backup_of(old_db))
    tracker.app.test_client().post("/timer/pause")
    assert run(old_db, "SELECT paused_at IS NOT NULL FROM timer") == [(1,)]


def test_upgrade_from_version_6(old_db):
    """Version 6 had no tasks or products, and printed notes on invoices that list
    every entry. Those keep their notes, and the others still leave them out."""
    tracker.init_db()
    os.remove(backup_of(old_db))
    run(old_db, "UPDATE projects SET active = 1")
    test_client = tracker.app.test_client()
    test_client.post("/entries/new", data={"project_id": 2, "entry_date": "2026-12-01", "minutes": "50", "rate": "99.99",
                                           "notes": "private"})
    for number, entry_id, show in (("7", 4, "1"), ("8", 10, "0")):
        send_invoice(test_client, {"client_id": 3, "number": number, "invoice_date": "2026-12-15",
                                                "tax_rate": "8.5", "entry_id": entry_id, "show_entries": show})

    def sheets():
        return [test_client.get(f"/invoices/{i}").get_data(as_text=True).split('class="card sheet"')[1] for i in (1, 2)]
    sent = sheets()
    assert "kickoff" in sent[0] and "private" not in sent[1]
    for sql in (*NO_DRAFTS, "DROP TABLE invoice_products", "DROP TABLE products", "ALTER TABLE entries DROP COLUMN task_id",
                "ALTER TABLE timer DROP COLUMN task_id", "DROP TABLE tasks", "ALTER TABLE invoice_lines DROP COLUMN task",
                "ALTER TABLE invoice_lines DROP COLUMN description", "PRAGMA user_version = 6"):
        run(old_db, sql)
    before = {t: run(old_db, f"SELECT * FROM {t}") for t in ("projects", "entries", "timer", "invoices", "invoice_lines")}
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    for table in ("entries", "timer"):
        before[table] = [r + (None,) for r in before[table]]
    before["invoices"] = [r + (0,) for r in before["invoices"]]
    before["invoice_lines"] = [r + ("", "kickoff" if r[1] == 1 else "") for r in before["invoice_lines"]]
    assert {t: run(old_db, f"SELECT * FROM {t}") for t in before} == before
    assert sheets() == sent
    assert os.path.exists(backup_of(old_db))
    assert run(old_db, "PRAGMA foreign_key_check") == []


def test_upgrade_from_version_7(old_db):
    """Version 7 had one block of text for how to pay, on the business and on each
    invoice. It becomes the first way to pay, and invoices print it as before."""
    tracker.init_db()
    os.remove(backup_of(old_db))
    run(old_db, "UPDATE projects SET active = 1")
    test_client = tracker.app.test_client()
    test_client.post("/settings/business", data={"name": "Me", "due_days": "14"})
    for number, entry_id in (("7", 4), ("8", 10)):
        send_invoice(test_client, {"client_id": 3, "number": number, "invoice_date": "2026-12-15", "entry_id": entry_id})
    for sql in (*NO_DRAFTS, "DROP TABLE payment_options", "DROP TABLE invoice_payments",
                "ALTER TABLE business ADD COLUMN payment TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE invoices ADD COLUMN payment TEXT NOT NULL DEFAULT ''",
                "UPDATE business SET payment = 'Zelle' || char(10) || 'me@x.test'",
                "UPDATE invoices SET payment = 'By check' WHERE id = 1", "PRAGMA user_version = 7"):
        run(old_db, sql)
    others = ("clients", "projects", "entries", "timer", "invoice_lines")
    before = {t: run(old_db, f"SELECT * FROM {t}") for t in others}
    invoices = run(old_db, "SELECT * FROM invoices")
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert run(old_db, "SELECT * FROM payment_options") == [(1, "Payment details", "Zelle\nme@x.test", "")]
    assert run(old_db, "SELECT * FROM invoice_payments") == [(1, 1, "", "By check", "")]
    assert run(old_db, "SELECT * FROM invoices") == [r[:-1] + (0,) for r in invoices]
    assert run(old_db, "SELECT name, due_days FROM business") == [("Me", 14)]
    assert {t: run(old_db, f"SELECT * FROM {t}") for t in others} == before
    assert "By check" in test_client.get("/invoices/1").get_data(as_text=True)
    assert "How to pay" not in test_client.get("/invoices/2").get_data(as_text=True)
    assert os.path.exists(backup_of(old_db))
    assert run(old_db, "PRAGMA foreign_key_check") == []


def test_upgrade_from_version_8(old_db):
    """Version 8 had no drafts. Every invoice counts as sent, and any of them can become a draft."""
    tracker.init_db()
    os.remove(backup_of(old_db))
    run(old_db, "UPDATE projects SET active = 1")
    test_client = tracker.app.test_client()
    test_client.post("/entries/new", data={"project_id": 2, "entry_date": "2026-12-01", "minutes": "50", "rate": "99.99"})
    for number, entry_id in (("7", 4), ("8", 10)):
        send_invoice(test_client, {"client_id": 3, "number": number, "invoice_date": "2026-12-15", "entry_id": entry_id})
    run(old_db, "UPDATE invoice_lines SET description = 'Kickoff meeting' WHERE invoice_id = 1")
    test_client.post("/invoices/2/paid", data={"paid_on": "2026-12-20"})
    for sql in (*NO_DRAFTS, "PRAGMA user_version = 8"):
        run(old_db, sql)
    kept = [t for t in tables(old_db) if t != "invoices"]
    before, invoices = {t: run(old_db, f"SELECT * FROM {t}") for t in kept}, run(old_db, "SELECT * FROM invoices")

    def sheets():
        return [test_client.get(f"/invoices/{i}").get_data(as_text=True).split('class="card sheet"')[1] for i in (1, 2)]
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert {t: run(old_db, f"SELECT * FROM {t}") for t in kept} == before
    assert run(old_db, "SELECT * FROM invoices") == [r + (0,) for r in invoices]
    assert os.path.exists(backup_of(old_db)) and run(old_db, "PRAGMA foreign_key_check") == []
    sent = sheets()
    test_client.post("/invoices/1/draft")
    draft = sheets()[0]
    assert "Kickoff meeting" in draft and "<h1>Draft invoice</h1>" in draft and sheets()[1] == sent[1]


def test_upgrade_from_version_9(old_db):
    """Version 9 had no default tax. Nothing is taxed that wasn't before."""
    tracker.init_db()
    os.remove(backup_of(old_db))
    test_client = tracker.app.test_client()
    test_client.post("/settings/business", data={"name": "Me", "due_days": "14"})
    test_client.post("/invoices/new", data={"client_id": 3, "number": "7", "invoice_date": "2026-12-15", "entry_id": 4,
                                            "tax_rate": "10"})
    for sql in (*NO_DEFAULT_TAX, "PRAGMA user_version = 9"):
        run(old_db, sql)
    before = {t: run(old_db, f"SELECT * FROM {t}") for t in tables(old_db)}
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    before["clients"] = [r + (None,) for r in before["clients"]]
    before["business"] = [r + ("", 0, 0) for r in before["business"]]
    assert {t: run(old_db, f"SELECT * FROM {t}") for t in before} == before
    assert os.path.exists(backup_of(old_db)) and run(old_db, "PRAGMA foreign_key_check") == []


def test_upgraded_and_new_databases_have_the_same_columns(old_db, tmp_path):
    tracker.init_db()
    new = str(tmp_path / "new.db")
    tracker.create_database(new)
    assert tables(old_db) == tables(new)
    for table in tables(new):
        def columns(path):  # name, type, not null, default
            return {tuple(r[1:5]) for r in run(path, f"PRAGMA table_info({table})")}
        assert columns(old_db) == columns(new)


def test_upgrade_does_not_change_report_totals(old_db):
    tracker.init_db()
    resp = tracker.app.test_client().get("/reports.csv?mode=year&year=2026&kind=summary")
    rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
    # 90 min at 95.50 plus 30 min at 80, as before the upgrade. All billable, none invoiced.
    assert rows[-1] == ["TOTAL", "", "2", "120", "2.00", "183.25", "2.00", "183.25", ""]


def test_upgrade_saves_a_backup_that_is_not_a_sync_conflict(old_db):
    before = dump(old_db)
    tracker.init_db()
    assert dump(backup_of(old_db)) == before
    assert not os.path.exists(backup_of(old_db) + ".tmp")
    assert tracker.conflict_copies() == []


def test_upgrade_never_overwrites_a_backup(old_db):
    with open(backup_of(old_db), "w") as f:
        f.write("earlier backup")
    tracker.init_db()
    with open(backup_of(old_db)) as f:
        assert f.read() == "earlier backup"
    assert "clients" in tables(old_db)


def test_upgrading_twice_changes_nothing(old_db):
    tracker.init_db()
    before = dump(old_db)
    tracker.init_db()
    assert dump(old_db) == before


def test_new_database_makes_no_backup(db_path):
    assert "firms" not in tables(db_path)
    assert not os.path.exists(backup_of(db_path))


def test_failed_rename_leaves_the_database_as_it_was(old_db):
    # Without projects.firm_id, the second rename fails after the first has run.
    run(old_db, "ALTER TABLE projects RENAME COLUMN firm_id TO other_id")
    before = dump(old_db)
    with pytest.raises(sqlite3.Error):
        tracker.init_db()
    assert dump(old_db) == before


def test_failed_backup_stops_the_upgrade(old_db, monkeypatch):
    def fail(*_args):
        raise sqlite3.OperationalError("disk is full")
    monkeypatch.setattr(tracker, "copy_database", fail)
    before = dump(old_db)
    with pytest.raises(sqlite3.Error):
        tracker.init_db()
    assert dump(old_db) == before


# --------------------------------------------------------------------------
# Version number
# --------------------------------------------------------------------------
def set_version(path, version):
    run(path, f"PRAGMA user_version = {version}")


def test_new_and_upgraded_databases_have_the_current_version(home, old_db):
    tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert run(os.path.join(home, "indihours.db"), "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]


def test_failed_upgrade_keeps_the_old_version_and_finishes_next_time(old_db, monkeypatch):
    before = dump(old_db)
    with monkeypatch.context() as m:
        def fail(_conn):
            raise sqlite3.OperationalError("disk is full")
        m.setattr(tracker, "create_tables", fail)  # after the rename has been saved
        with pytest.raises(sqlite3.Error):
            tracker.init_db()
    assert run(old_db, "PRAGMA user_version") == [(0,)]
    tracker.init_db()
    assert run(old_db, "SELECT COUNT(*) FROM entries") == [(2,)]
    assert run(old_db, "PRAGMA user_version") == [(tracker.SCHEMA_VERSION,)]
    assert dump(backup_of(old_db)) == before


def test_newer_database_is_left_alone(db_path):
    set_version(db_path, 99)
    with open(db_path, "rb") as f:
        before = f.read()
    with pytest.raises(tracker.NewerDatabase):
        tracker.init_db()
    with open(db_path, "rb") as f:
        assert f.read() == before
    assert not os.path.exists(backup_of(db_path))


def test_database_upgraded_elsewhere_while_open_is_not_written_to(home, home_client):
    assert home_client.get("/").status_code == 200
    set_version(tracker.DB_PATH, 99)
    resp = home_client.post("/clients/new", data={"name": "Acme"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/settings")
    assert run(tracker.DB_PATH, "SELECT * FROM clients") == []
    assert "Install the latest version" in home_client.get("/settings").get_data(as_text=True)
    assert home_client.get("/__indihours/ping").status_code == 200
    set_version(tracker.DB_PATH, tracker.SCHEMA_VERSION)
    assert home_client.get("/").status_code == 200


def test_older_database_synced_in_while_open_is_upgraded(home, home_client):
    assert home_client.get("/").status_code == 200
    os.remove(tracker.DB_PATH)
    make_old_database(tracker.DB_PATH)
    assert "Acme" in home_client.get("/projects").get_data(as_text=True)


def test_choosing_a_folder_with_a_newer_database_is_refused(home, home_client, tmp_path):
    folder = tmp_path / "Synced"
    folder.mkdir()
    newer = str(folder / "indihours.db")
    tracker.create_database(newer)
    set_version(newer, 99)
    resp = home_client.post("/settings/data-folder", data={"folder": str(folder)}, follow_redirects=True)
    assert "newer version of IndiHours" in resp.get_data(as_text=True)
    assert tracker.DB_PATH == os.path.join(home, "indihours.db")
    assert home_client.get("/").status_code == 200


# --------------------------------------------------------------------------
# Upgrades through the app
# --------------------------------------------------------------------------
def test_failed_upgrade_is_reported_on_settings_and_recovers(home, home_client, monkeypatch):
    os.remove(tracker.DB_PATH)
    make_old_database(tracker.DB_PATH)
    with monkeypatch.context() as m:
        def fail(*_args):
            raise sqlite3.OperationalError("disk is full")
        m.setattr(tracker, "copy_database", fail)
        tracker.open_data()
        assert home_client.get("/").status_code == 302
        assert "disk is full" in home_client.get("/settings").get_data(as_text=True)
    assert "Acme" in home_client.get("/projects").get_data(as_text=True)
    assert tracker.DATA_PROBLEM is None


def test_choosing_a_folder_with_an_older_database_upgrades_it(home_client, tmp_path):
    folder = tmp_path / "Synced"
    folder.mkdir()
    make_old_database(str(folder / "indihours.db"))
    home_client.post("/settings/data-folder", data={"folder": str(folder)})
    assert tracker.DB_PATH == str(folder / "indihours.db")
    assert "Acme" in home_client.get("/projects").get_data(as_text=True)
    assert "clients" in tables(tracker.DB_PATH)


@pytest.mark.parametrize("url", [
    "/", "/entries?month=all", "/entries/4/edit", "/entries/products", "/projects", "/projects/2/edit", "/clients/3/edit",
    "/expenses", "/invoices", "/invoices/new", "/invoices/new?client_id=3",
    "/reports?mode=year&year=2026", "/reports.csv?kind=summary", "/reports.csv?kind=entries", "/settings",
])
def test_pages_work_after_upgrade_and_never_say_firm(old_db, url):
    tracker.init_db()
    resp = tracker.app.test_client().get(url)
    assert resp.status_code == 200
    assert "firm" not in resp.get_data(as_text=True).lower().replace("confirm", "")
