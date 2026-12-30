"""IndiHours: a local time tracker.

Log minutes by client, project, and rate, and expenses, then invoice them and
report totals by date range, month, or year. Runs only on this computer (127.0.0.1). Data is stored in
indihours.db in a per-user folder (see default_app_dir), or in another folder
chosen on the Settings page.

Run:  python app.py      then open http://127.0.0.1:5055
"""
import csv
import io
import json
import math
import os
import pathlib
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import urllib.request
from urllib.parse import quote, urlsplit
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import (Flask, Response, abort, flash, g, get_template_attribute,
                   jsonify, redirect, render_template, request, url_for)
from jinja2 import DictLoader

__version__ = "0.1.0"

DB_FILENAME = "indihours.db"
PORT = int(os.environ.get("INDIHOURS_PORT") or os.environ.get("TIMETRACKER_PORT") or "5055")

app = Flask(__name__)
app.debug = False  # even if FLASK_DEBUG is set on this computer
# Signs the cookie that carries one-time messages. A new key each launch, so
# it isn't the same for everyone who downloads the code.
app.secret_key = os.urandom(32)
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"


# --------------------------------------------------------------------------
# Where the data lives
# --------------------------------------------------------------------------
def default_app_dir():
    """The per-user folder for settings.json and, unless moved, the database.
    It's outside the app's own folder, so installing an update never touches it."""
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local"), "IndiHours")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "IndiHours")
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"), "indihours")


APP_DIR = os.path.normpath(os.environ.get("INDIHOURS_HOME") or default_app_dir())
# A fixed database file, for tests or for opening a sync conflict copy. While
# it's set, Settings shows the file but can't change it.
DB_ENV = os.environ.get("INDIHOURS_DB") or os.environ.get("TIMETRACKER_DB")


def settings_path():
    return os.path.join(APP_DIR, "settings.json")


def read_settings():
    """Return the saved settings ({} if there are none). Raises ValueError if
    the file exists but can't be read, so a damaged file is never mistaken for
    "use the default folder"."""
    try:
        with open(settings_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ValueError(str(e))
    if not isinstance(data, dict):
        raise ValueError("unexpected contents")
    return data


def save_settings(data):
    os.makedirs(APP_DIR, exist_ok=True)
    tmp = settings_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, settings_path())


def saved_settings():
    """The saved settings, or none if the file can't be read. Only for things that don't affect the data."""
    try:
        return read_settings()
    except ValueError:
        return {}


def remember(**values):
    """Add to the saved settings, but never write over a damaged file. Returns
    without saving if that isn't possible, since nothing here is worth an error."""
    try:
        save_settings({**read_settings(), **values})
    except (OSError, ValueError) as e:
        print(f"Couldn't save to {settings_path()} ({e})")


def same_folder(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def locate_db():
    """Return (path, problem). `problem` is a message when the database can't
    be opened safely. The app then sends every page to Settings rather than
    quietly starting a new, empty database somewhere else."""
    if DB_ENV:
        return DB_ENV, None
    try:
        folder = read_settings().get("data_dir") or APP_DIR
    except ValueError as e:
        return None, (f"IndiHours couldn't read its settings file, {settings_path()} ({e}). "
                      "Choose your data folder again below.")
    path = os.path.join(folder, DB_FILENAME)
    if same_folder(folder, APP_DIR):
        return path, None  # the default folder is created on first run
    if not os.path.isdir(folder):
        return path, (f"IndiHours can't find your data folder, {folder}. If it's on another drive or "
                      "in a synced folder such as OneDrive, reconnect it and reload this page. "
                      "Or choose a different folder below.")
    if not os.path.exists(path):
        return path, (f"Your data folder, {folder}, doesn't contain {DB_FILENAME}. If it's still "
                      "syncing, wait and reload this page. To start over with an empty database "
                      "there, choose the same folder again below.")
    return path, None


DB_PATH, DATA_PROBLEM = None, None


def open_data():
    """Find the database and create or upgrade it. Runs at startup, and again
    on each request while there's a problem, so reconnecting a drive and
    reloading the page is enough to recover."""
    global DB_PATH, DATA_PROBLEM
    DB_PATH, DATA_PROBLEM = locate_db()
    if DATA_PROBLEM is None:
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        try:
            init_db()
        except NewerDatabase as e:
            DATA_PROBLEM = str(e)
        except (sqlite3.Error, OSError) as e:
            DATA_PROBLEM = (f"IndiHours couldn't open or update your database, {DB_PATH} ({e}). Check that "
                            "the file isn't open in another program and that its drive has free space, "
                            "then reload this page.")


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
# The database layout's number, kept in the file as SQLite's user_version.
# Raise it by one with every layout change, and add the upgrade to init_db().
# Databases from before it was used have 0.
SCHEMA_VERSION = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL UNIQUE,
    active  INTEGER NOT NULL DEFAULT 1,
    billing_name    TEXT NOT NULL DEFAULT '',   -- for invoices; blank means use name
    billing_email   TEXT NOT NULL DEFAULT '',
    billing_address TEXT NOT NULL DEFAULT '',
    tax_rate REAL                           -- percent for new invoices; NULL means the rate in Settings, 0 means no tax
);
CREATE TABLE IF NOT EXISTS projects (
    id            INTEGER PRIMARY KEY,
    client_id     INTEGER NOT NULL REFERENCES clients(id),
    name          TEXT NOT NULL,
    default_rate  REAL NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1,
    default_billable INTEGER NOT NULL DEFAULT 1,
    UNIQUE (client_id, name)
);
-- An optional level below a project, such as a deliverable in a contract.
CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    name        TEXT NOT NULL,
    rate        REAL,                       -- NULL means use the project's
    billable    INTEGER,                    -- NULL means use the project's
    active      INTEGER NOT NULL DEFAULT 1,
    UNIQUE (project_id, name)
);
-- rate and billable are copied onto each entry so changing a project's or
-- task's settings later does not rewrite past billing.
CREATE TABLE IF NOT EXISTS entries (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    entry_date  TEXT NOT NULL,              -- YYYY-MM-DD
    minutes     INTEGER NOT NULL CHECK (minutes > 0),
    rate        REAL NOT NULL,              -- dollars per hour
    notes       TEXT NOT NULL DEFAULT '',
    break_minutes INTEGER NOT NULL DEFAULT 0, -- between started_at and ended_at, already left out of minutes
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    started_at  TEXT,                       -- local ISO time; NULL if only a duration was entered
    ended_at    TEXT,                       -- local ISO time; NULL if only a duration was entered
    billable    INTEGER NOT NULL DEFAULT 1, -- 0 counts toward hours, but its amount is zero
    invoiced_on TEXT,                       -- YYYY-MM-DD; set means locked. NULL if not invoiced
    invoice_id  INTEGER REFERENCES invoices(id), -- NULL if not invoiced, or marked as invoiced by hand. On a draft, only this is set
    task_id     INTEGER REFERENCES tasks(id)     -- optional; always one of the project's
);
CREATE INDEX IF NOT EXISTS idx_entries_date ON entries (entry_date);
CREATE INDEX IF NOT EXISTS idx_entries_invoice ON entries (invoice_id);
-- A sent invoice keeps its own copy of everything printed on it, so later changes
-- to the business, client or projects don't change it. A draft has no copies: it
-- shows the entries, expenses and products that have its invoice_id.
CREATE TABLE IF NOT EXISTS invoices (
    id           INTEGER PRIMARY KEY,
    client_id    INTEGER NOT NULL REFERENCES clients(id),
    number       TEXT NOT NULL COLLATE NOCASE UNIQUE,
    invoice_date TEXT NOT NULL,             -- YYYY-MM-DD
    due_date     TEXT,                      -- YYYY-MM-DD, or NULL
    paid_on      TEXT,                      -- YYYY-MM-DD, or NULL if unpaid
    note         TEXT NOT NULL DEFAULT '',
    tax_label    TEXT NOT NULL DEFAULT '',
    tax_rate     REAL NOT NULL DEFAULT 0,   -- percent; 0 means no tax line
    show_entries INTEGER NOT NULL DEFAULT 0, -- 1 lists every entry; 0 has a line per project, task and rate
    from_name    TEXT NOT NULL DEFAULT '',
    from_address TEXT NOT NULL DEFAULT '',
    from_email   TEXT NOT NULL DEFAULT '',
    to_name      TEXT NOT NULL DEFAULT '',
    to_address   TEXT NOT NULL DEFAULT '',
    to_email     TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    tax_expenses INTEGER NOT NULL DEFAULT 0, -- 1 applies the tax to expenses as well as time
    draft        INTEGER NOT NULL DEFAULT 0 -- 1 until it's marked as sent, which is when the copies are made
);
-- Descriptions written for time that's on a draft. Each layout has its own, so
-- switching between one line per entry (1) and grouped lines (0) loses nothing.
CREATE TABLE IF NOT EXISTS draft_descriptions (
    entry_id     INTEGER NOT NULL REFERENCES entries(id),
    show_entries INTEGER NOT NULL,
    description  TEXT NOT NULL,
    PRIMARY KEY (entry_id, show_entries)
);
-- One row per entry on the invoice. Rows printed as one line share a description.
CREATE TABLE IF NOT EXISTS invoice_lines (
    id          INTEGER PRIMARY KEY,
    invoice_id  INTEGER NOT NULL REFERENCES invoices(id),
    project     TEXT NOT NULL,
    entry_date  TEXT NOT NULL,
    minutes     INTEGER NOT NULL,
    rate        REAL NOT NULL,
    notes       TEXT NOT NULL DEFAULT '',   -- for writing the description; not printed
    task        TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_invoice_lines ON invoice_lines (invoice_id);
-- The user's own list. It starts empty.
CREATE TABLE IF NOT EXISTS expense_categories (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL COLLATE NOCASE UNIQUE,
    active  INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS expenses (
    id           INTEGER PRIMARY KEY,
    client_id    INTEGER REFERENCES clients(id),  -- NULL for a general cost, which is never billable
    project_id   INTEGER REFERENCES projects(id), -- optional; always one of the client's
    expense_date TEXT NOT NULL,             -- YYYY-MM-DD
    description  TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    billable     INTEGER NOT NULL DEFAULT 1,
    invoiced_on  TEXT,                      -- as for entries: set means locked
    invoice_id   INTEGER REFERENCES invoices(id),
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    category_id  INTEGER REFERENCES expense_categories(id) -- optional
);
CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses (expense_date);
CREATE INDEX IF NOT EXISTS idx_expenses_invoice ON expenses (invoice_id);
-- One row per expense on the invoice, copied like invoice_lines.
CREATE TABLE IF NOT EXISTS invoice_expenses (
    id           INTEGER PRIMARY KEY,
    invoice_id   INTEGER NOT NULL REFERENCES invoices(id),
    project      TEXT NOT NULL DEFAULT '',
    expense_date TEXT NOT NULL,
    description  TEXT NOT NULL,
    amount_cents INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invoice_expenses ON invoice_expenses (invoice_id);
-- Work sold at a price instead of by the hour. Always billable.
CREATE TABLE IF NOT EXISTS products (
    id           INTEGER PRIMARY KEY,
    client_id    INTEGER NOT NULL REFERENCES clients(id),
    project_id   INTEGER REFERENCES projects(id), -- optional; always one of the client's
    task_id      INTEGER REFERENCES tasks(id),    -- optional; always one of the project's
    product_date TEXT NOT NULL,             -- YYYY-MM-DD
    name         TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    quantity     REAL NOT NULL CHECK (quantity > 0),
    rate         REAL NOT NULL,             -- dollars each
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0), -- quantity * rate, rounded
    invoiced_on  TEXT,                      -- as for entries: set means locked
    invoice_id   INTEGER REFERENCES invoices(id),
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_products_date ON products (product_date);
CREATE INDEX IF NOT EXISTS idx_products_invoice ON products (invoice_id);
-- One row per product on the invoice, copied like invoice_lines.
CREATE TABLE IF NOT EXISTS invoice_products (
    id           INTEGER PRIMARY KEY,
    invoice_id   INTEGER NOT NULL REFERENCES invoices(id),
    project      TEXT NOT NULL DEFAULT '',
    task         TEXT NOT NULL DEFAULT '',
    product_date TEXT NOT NULL,
    name         TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    quantity     REAL NOT NULL,
    rate         REAL NOT NULL,
    amount_cents INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invoice_products ON invoice_products (invoice_id);
-- The freelancer's list of ways to be paid, such as a bank transfer or Venmo.
CREATE TABLE IF NOT EXISTS payment_options (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    link    TEXT NOT NULL DEFAULT ''        -- http or https only: see parse_link()
);
-- One row per way to pay on the invoice, copied like invoice_lines.
CREATE TABLE IF NOT EXISTS invoice_payments (
    id         INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
    name       TEXT NOT NULL,               -- blank on invoices from before version 8
    details    TEXT NOT NULL DEFAULT '',
    link       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_invoice_payments ON invoice_payments (invoice_id);
-- The freelancer's own details for new invoices (id is always 1).
CREATE TABLE IF NOT EXISTS business (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    name     TEXT NOT NULL DEFAULT '',
    address  TEXT NOT NULL DEFAULT '',
    email    TEXT NOT NULL DEFAULT '',
    due_days INTEGER NOT NULL DEFAULT 30,
    tax_label    TEXT NOT NULL DEFAULT '',
    tax_rate     REAL NOT NULL DEFAULT 0,   -- percent; 0 means no tax
    tax_expenses INTEGER NOT NULL DEFAULT 0
);
-- At most one running timer (id is always 1).
CREATE TABLE IF NOT EXISTS timer (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    started_at  TEXT NOT NULL,              -- local time, ISO format
    notes       TEXT NOT NULL DEFAULT '',
    paused_at     TEXT,                       -- when the current break began, or NULL if it's running
    break_seconds INTEGER NOT NULL DEFAULT 0, -- earlier breaks, not counting the current one
    task_id       INTEGER REFERENCES tasks(id) -- optional
);
"""


# Columns added since the first version, for upgrading older databases.
ADDED_COLUMNS = [
    ("entries", "started_at", "TEXT"),
    ("entries", "ended_at", "TEXT"),
    ("projects", "default_billable", "INTEGER NOT NULL DEFAULT 1"),
    ("entries", "billable", "INTEGER NOT NULL DEFAULT 1"),
    ("entries", "invoiced_on", "TEXT"),
    ("entries", "invoice_id", "INTEGER REFERENCES invoices(id)"),
    ("clients", "billing_name", "TEXT NOT NULL DEFAULT ''"),
    ("clients", "billing_email", "TEXT NOT NULL DEFAULT ''"),
    ("clients", "billing_address", "TEXT NOT NULL DEFAULT ''"),
    ("invoices", "tax_expenses", "INTEGER NOT NULL DEFAULT 0"),
    ("expenses", "category_id", "INTEGER REFERENCES expense_categories(id)"),
    ("entries", "break_minutes", "INTEGER NOT NULL DEFAULT 0"),
    ("timer", "paused_at", "TEXT"),
    ("timer", "break_seconds", "INTEGER NOT NULL DEFAULT 0"),
    ("entries", "task_id", "INTEGER REFERENCES tasks(id)"),
    ("timer", "task_id", "INTEGER REFERENCES tasks(id)"),
    ("invoice_lines", "task", "TEXT NOT NULL DEFAULT ''"),
    ("invoices", "draft", "INTEGER NOT NULL DEFAULT 0"),
    ("business", "tax_label", "TEXT NOT NULL DEFAULT ''"),
    ("business", "tax_rate", "REAL NOT NULL DEFAULT 0"),
    ("business", "tax_expenses", "INTEGER NOT NULL DEFAULT 0"),
    ("clients", "tax_rate", "REAL"),
    # invoice_lines.description is added by add_invoice_descriptions().
]


def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def table_names(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def column_names(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def schema_version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


class NewerDatabase(Exception):
    """The database was made or upgraded by a newer version of IndiHours."""
    def __init__(self, path):
        super().__init__(f"The database {path} was updated by a newer version of IndiHours, so this version "
                         "can't open it. Nothing was changed. Install the latest version of IndiHours on "
                         "this computer, then open it again.")


def create_tables(conn):
    """Create whatever is missing, then mark the database as up to date."""
    conn.executescript(SCHEMA)
    move_payment_details(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def back_up_before_upgrade():
    # The name must not end in .db, or conflict_copies() would report it.
    backup = f"{DB_PATH}.before-v{SCHEMA_VERSION}.bak"
    if os.path.exists(backup):
        return
    # Copy under a temporary name, so an interrupted copy is never mistaken for a backup.
    copy_database(DB_PATH, backup + ".tmp")
    os.replace(backup + ".tmp", backup)


def rename_firms_to_clients(conn):
    """Upgrade a database from before "firms" were called "clients". Both
    renames happen in one transaction, so neither is left half done."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ALTER TABLE firms RENAME TO clients")
        conn.execute("ALTER TABLE projects RENAME COLUMN firm_id TO client_id")


def add_invoice_descriptions(conn):
    """Invoices that list every entry used to print its notes. Copy those to the
    new description, which is what's printed now, so they stay as they were sent."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ALTER TABLE invoice_lines ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE invoice_lines SET description = notes"
                     " WHERE invoice_id IN (SELECT id FROM invoices WHERE show_entries = 1)")


def move_payment_details(conn):
    """How to pay used to be one block of text, on the business and on each invoice.
    Make each one the first row in the lists that replaced it."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if "payment" in column_names(conn, "business"):
            conn.execute("INSERT INTO payment_options (name, details)"
                         " SELECT 'Payment details', payment FROM business WHERE payment <> ''")
            conn.execute("ALTER TABLE business DROP COLUMN payment")
        if "payment" in column_names(conn, "invoices"):
            # With no name, it prints just as it did when it was sent.
            conn.execute("INSERT INTO invoice_payments (invoice_id, name, details)"
                         " SELECT id, '', payment FROM invoices WHERE payment <> ''")
            conn.execute("ALTER TABLE invoices DROP COLUMN payment")


def init_db():
    """Create the database, or upgrade an older one after backing it up.

    The version number is set last, and each step is skipped if it's already
    done, so an upgrade that fails partway carries on at the next try."""
    # `with conn` only commits; the explicit close keeps the file from being
    # held open (which matters for sync services and for switching folders).
    conn = connect()
    try:
        version = schema_version(conn)
        if version > SCHEMA_VERSION:
            raise NewerDatabase(DB_PATH)
        if version == SCHEMA_VERSION:
            return
        tables = table_names(conn)
        if tables:
            back_up_before_upgrade()
        if "firms" in tables and "clients" not in tables:
            rename_firms_to_clients(conn)  # before create_tables(), which would add an empty clients table
            tables = table_names(conn)
        for table, column, definition in ADDED_COLUMNS:
            if table in tables and column not in column_names(conn, table):
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        if "invoice_lines" in tables and "description" not in column_names(conn, "invoice_lines"):
            add_invoice_descriptions(conn)
        create_tables(conn)
    finally:
        conn.close()


def read_only(path):
    """Open a database without changing it, or creating it if it's missing."""
    return sqlite3.connect(pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro", uri=True)


def database_is_current():
    """False if the file is missing, unreadable, or of another version. In a
    synced folder it can be replaced while IndiHours is running, for example
    after a newer version upgraded it on another computer."""
    try:
        conn = read_only(DB_PATH)
        try:
            return schema_version(conn) == SCHEMA_VERSION
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def conflict_copies():
    """Find copies of the database that a sync service (e.g. OneDrive) made
    after edits on two computers collided, such as 'indihours-LAPTOP.db'
    or 'indihours (1).db'. Entries in those files are not in the main one."""
    if DATA_PROBLEM or not DB_PATH:
        return []
    folder = os.path.dirname(DB_PATH) or "."
    stem, ext = os.path.splitext(os.path.basename(DB_PATH))
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return sorted(
        n for n in names
        if n.lower().startswith(stem.lower()) and n.lower().endswith(ext.lower())
        and n.lower() != os.path.basename(DB_PATH).lower()
    )


@app.context_processor
def inject_sync_warning():
    return {"conflict_files": conflict_copies(), "can_quit": "QUIT" in app.config}


# --------------------------------------------------------------------------
# Protection against other websites
# --------------------------------------------------------------------------
# IndiHours listens only on this computer, but any web page open in the same
# browser can still send it requests. These checks keep such a page from
# changing data (cross-site request forgery), reading it by pointing its own
# domain name at this computer (DNS rebinding), or showing IndiHours in a
# hidden frame to trick clicks (clickjacking).
LOCAL_HOSTS = {"127.0.0.1", "localhost"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def own_origin():
    return f"{request.scheme}://{request.host}"


def cross_site_reason():
    """Why this request looks like it was sent by another website, or None.

    Browsers label every request with where it came from: Sec-Fetch-Site and
    Origin in current browsers, Referer as a fallback. Programs such as curl
    send none of these, so a request without them is allowed."""
    site = request.headers.get("Sec-Fetch-Site")
    if site and site not in ("same-origin", "none"):
        return f"Sec-Fetch-Site is {site}"
    origin = request.headers.get("Origin")
    if origin:
        return None if origin == own_origin() else f"Origin is {origin}"
    referer = request.headers.get("Referer")
    if referer:
        parts = urlsplit(referer)
        if f"{parts.scheme}://{parts.netloc}" != own_origin():
            return f"Referer is from {parts.scheme}://{parts.netloc}"
    return None


def blocked(message):
    return (f"<!doctype html><meta charset='utf-8'><title>IndiHours</title>"
            f"<body style='font:16px system-ui,sans-serif;margin:3rem'>"
            f"<h1 style='font-size:1.3rem'>Request blocked</h1><p>{message}</p></body>"), 403


@app.before_request
def block_other_websites():
    hostname = request.host.split(":")[0].lower()
    if hostname not in LOCAL_HOSTS:
        print(f"Blocked a request for host {request.host!r} (only 127.0.0.1 and localhost are answered)")
        return blocked("IndiHours only answers at 127.0.0.1 or localhost.")
    if request.method not in SAFE_METHODS:
        reason = cross_site_reason()
        if reason:
            print(f"Blocked {request.method} {request.path} from another website ({reason})")
            return blocked("This change came from another website, so IndiHours ignored it. "
                           "Nothing was changed. If you were using IndiHours itself, reload the page and try again.")


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    return resp


# Pages that work even when the data folder is unavailable.
SETTINGS_ENDPOINTS = {"settings", "settings_data_folder", "ping", "quit", "static"}


@app.before_request
def require_data():
    if request.endpoint in ("ping", "quit"):
        return None  # these never touch the data, and must answer quickly
    if DATA_PROBLEM or not database_is_current():
        open_data()
    if DATA_PROBLEM and request.endpoint not in SETTINGS_ENDPOINTS:
        return redirect(url_for("settings"))


# Non-billable entries keep their rate, but their amount is zero.
AMOUNT = "(e.billable * e.minutes * e.rate / 60.0)"

ENTRY_SELECT = f"""
SELECT e.*, p.name AS project_name, t.name AS task_name, c.name AS client_name, c.id AS client_id,
       i.number AS invoice_number, {AMOUNT} AS amount
FROM entries e
JOIN projects p ON p.id = e.project_id
JOIN clients c  ON c.id = p.client_id
LEFT JOIN tasks t ON t.id = e.task_id
LEFT JOIN invoices i ON i.id = e.invoice_id
"""

EXPENSE_SELECT = """
SELECT e.*, e.amount_cents / 100.0 AS amount, p.name AS project_name, c.name AS client_name,
       i.number AS invoice_number, g.name AS category_name
FROM expenses e
LEFT JOIN expense_categories g ON g.id = e.category_id
LEFT JOIN projects p ON p.id = e.project_id
LEFT JOIN clients c  ON c.id = e.client_id
LEFT JOIN invoices i ON i.id = e.invoice_id
"""

# Products are always billable, so STATUSES works for them too.
PRODUCT_SELECT = """
SELECT e.*, e.amount_cents / 100.0 AS amount, p.name AS project_name, t.name AS task_name,
       c.name AS client_name, i.number AS invoice_number
FROM (SELECT *, 1 AS billable FROM products) e
JOIN clients c ON c.id = e.client_id
LEFT JOIN projects p ON p.id = e.project_id
LEFT JOIN tasks t ON t.id = e.task_id
LEFT JOIN invoices i ON i.id = e.invoice_id
"""

PROJECT_SELECT = """
SELECT p.*, c.name AS client_name
FROM projects p JOIN clients c ON c.id = p.client_id
"""


def project_choices(include_id=None):
    """Active projects (plus one specific project, e.g. an archived one being edited)."""
    return get_db().execute(
        PROJECT_SELECT + " WHERE (p.active = 1 AND c.active = 1) OR p.id = ?"
        " ORDER BY c.name COLLATE NOCASE, p.name COLLATE NOCASE",
        (include_id or -1,)).fetchall()


def task_choices(include_id=None):
    """Active tasks (plus one specific task) with the rate and billable setting
    their time gets, which are the project's where the task has none of its own."""
    return get_db().execute(
        "SELECT t.*, p.name AS project_name, COALESCE(t.rate, p.default_rate) AS use_rate,"
        " COALESCE(t.billable, p.default_billable) AS use_billable"
        " FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.active = 1 OR t.id = ?"
        " ORDER BY t.name COLLATE NOCASE", (include_id or -1,)).fetchall()


def tasks_by_project(include_id=None):
    found = {}
    for task in task_choices(include_id):
        found.setdefault(task["project_id"], []).append(task)
    return found


def chosen_task(form, project_id):
    """The task picked in a form, or None. It must be one of the project's."""
    if not form.get("task_id"):
        return None
    task = get_db().execute("SELECT * FROM tasks WHERE id = ? AND project_id = ?",
                            (form.get("task_id", type=int), project_id)).fetchone()
    if not task:
        raise ValueError("That task isn't part of the project you chose. Choose the task again.")
    return task


def time_defaults(project, task):
    """(rate, billable) for new time: the task's own settings, or the project's."""
    return (project["default_rate"] if task is None or task["rate"] is None else task["rate"],
            project["default_billable"] if task is None or task["billable"] is None else task["billable"])


@app.template_global()
def work_name(project, task):
    return " / ".join(name for name in (project, task) if name)


# --------------------------------------------------------------------------
# Parsing and formatting helpers
# --------------------------------------------------------------------------
def parse_minutes(raw):
    """Accept 90, 1:30, or 1.5h."""
    raw = (raw or "").strip().lower()
    if not raw:
        raise ValueError("Enter the time worked.")
    try:
        if ":" in raw:
            h, m = raw.split(":", 1)
            total = int(h or 0) * 60 + int(m or 0)
        elif raw.endswith("h"):
            total = round(float(raw[:-1]) * 60)
        else:
            total = int(raw)
    except ValueError:
        raise ValueError("Time must look like 90, 1:30, or 1.5h.")
    if total <= 0:
        raise ValueError("Time must be more than zero.")
    return total


def parse_break(raw):
    raw = (raw or "").strip() or "0"
    if not raw.isdecimal() or int(raw) > 100_000:
        raise ValueError("Break must be a whole number of minutes, such as 15.")
    return int(raw)


def parse_rate(raw):
    raw = (raw or "").replace("$", "").replace(",", "").strip()
    try:
        rate = float(raw)
    except ValueError:
        raise ValueError("Rate must be a number.")
    if not math.isfinite(rate):  # float() accepts "nan" and "inf"
        raise ValueError("Rate must be a number.")
    if rate < 0:
        raise ValueError("Rate can't be negative.")
    return rate


def parse_cents(raw):
    """An amount of money, such as 45, 45.50 or $1,200, in whole cents."""
    try:
        amount = Decimal((raw or "").replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        amount = Decimal("nan")
    if not amount.is_finite():  # Decimal() accepts "nan" and "inf"
        raise ValueError("Amount must be a number.")
    if not 0 < amount < 1_000_000_000:
        raise ValueError("Amount must be more than zero and less than a billion.")
    if amount * 100 != int(amount * 100):
        raise ValueError("Amount can't have more than two decimal places.")
    return int(amount * 100)


def parse_number(raw, name):
    """A quantity or price, with up to four decimal places for prices such as $0.125 a word."""
    try:
        value = Decimal((raw or "").replace("$", "").replace(",", "").strip())
    except InvalidOperation:
        value = Decimal("nan")
    if not value.is_finite():
        raise ValueError(f"{name} must be a number.")
    if not 0 < value < 1_000_000_000:
        raise ValueError(f"{name} must be more than zero and less than a billion.")
    if value != round(value, 4):
        raise ValueError(f"{name} can't have more than four decimal places.")
    return value


def parse_yes_no(raw, default):
    """1 or 0 from a Yes/No picker, or `default` if the form didn't include it."""
    return int(raw) if raw in ("0", "1") else default


def parse_date(raw):
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def clean_text(raw):
    """Text from a multi-line box, which browsers send with Windows line endings."""
    return (raw or "").replace("\r\n", "\n").strip()


def parse_link(raw):
    """A web address, with https:// added if it's missing. Blank is fine. Only http
    and https are allowed, because the link goes on invoices for people to click."""
    link = (raw or "").strip()
    if not link:
        return ""
    if "://" not in link:
        link = "https://" + link
    try:
        parts = urlsplit(link)
        parts.port  # raises ValueError if it isn't a number
        good = (parts.scheme in ("http", "https") and re.fullmatch(r"[^.]+([.][^.]+)+", parts.hostname or "")
                and not re.search(r"[\s<>\"]", link))
    except ValueError:
        good = False
    if not good:
        raise ValueError("Enter a web address for the link, such as https://venmo.com/u/your-name, or leave it blank.")
    return link


def fmt_date(d):
    return f"{d.strftime('%b')} {d.day}, {d.year}"  # portable (no %-d on Windows)


@app.template_filter("hm")
def hm(minutes):
    minutes = int(minutes or 0)
    return f"{minutes // 60}:{minutes % 60:02d}"


@app.template_filter("hours")
def hours(minutes):
    return f"{(minutes or 0) / 60:.2f}"


@app.template_filter("money")
def money(value):
    return f"${(value or 0):,.2f}"


@app.template_filter("plain")
def plain(value):
    """A quantity without needless zeros: 3, 1.5."""
    return f"{value:,.4f}".rstrip("0").rstrip(".")


@app.template_filter("price")
def price(value):
    """Like money, but keeps up to four decimal places: $250.00, $0.125."""
    whole, decimals = f"{value:,.4f}".split(".")
    return f"${whole}.{decimals.rstrip('0').ljust(2, '0')}"


@app.template_filter("plain_rate")
def plain_rate(value):
    """A tax rate for its box: blank for none, 5 for 5.0, or whatever was typed."""
    return f"{value:.10g}" if isinstance(value, float) and value else value or ""


@app.template_filter("nicedate")
def nicedate(iso):
    d = parse_date(iso)
    return fmt_date(d) if d else iso


@app.template_filter("clock")
def clock(iso):
    """'2026-12-11T13:05:00' -> '1:05 PM'."""
    t = datetime.fromisoformat(iso)
    return f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"


# --------------------------------------------------------------------------
# Today page: timer + manual entry
# --------------------------------------------------------------------------
def running_timer():
    return get_db().execute(
        "SELECT t.*, p.name AS project_name, c.name AS client_name, k.name AS task_name"
        " FROM timer t JOIN projects p ON p.id = t.project_id"
        " JOIN clients c ON c.id = p.client_id LEFT JOIN tasks k ON k.id = t.task_id WHERE t.id = 1").fetchone()


def greeting(hour):
    return "Good morning" if 5 <= hour < 12 else "Good afternoon" if 12 <= hour < 17 else "Good evening"


def setup_steps():
    """The checklist on the Today page, for as long as no time has been logged."""
    db = get_db()
    if db.execute("SELECT 1 FROM entries LIMIT 1").fetchone():
        return []
    has_client, has_project = (db.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() is not None
                               for t in ("clients", "projects"))
    return [
        {"title": "Add a client", "why": "Who you work for.", "done": has_client, "optional": False,
         "link": url_for("projects"), "action": "Add a client"},
        {"title": "Add a project", "why": "What you're doing for them, and your hourly rate.", "done": has_project,
         "optional": False,
         "link": url_for("projects") if has_client else None, "action": "Add a project"},
        {"title": "Add your invoice details (optional)", "why": "Your name, address and ways to pay you.",
         "done": bool(business_details()["name"]), "optional": True, "link": url_for("settings"), "action": "Add details"},
        {"title": "Log your first time", "why": "Start the timer or add time by hand, right here on this page.",
         "done": False, "optional": False, "link": None, "action": ""},
    ]


def timer_seconds(timer):
    """(seconds worked, when the work ended). While paused, the current break
    isn't counted, so work ended when the break began."""
    end = datetime.fromisoformat(timer["paused_at"]) if timer["paused_at"] else datetime.now()
    seconds = (end - datetime.fromisoformat(timer["started_at"])).total_seconds() - timer["break_seconds"]
    return max(0, seconds), end


@app.route("/")
def index():
    db = get_db()
    timer = running_timer()
    elapsed = int(timer_seconds(timer)[0]) if timer else None
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    totals = {
        "today": db.execute("SELECT COALESCE(SUM(minutes),0) FROM entries WHERE entry_date = ?",
                            (today.isoformat(),)).fetchone()[0],
        "week": db.execute("SELECT COALESCE(SUM(minutes),0) FROM entries WHERE entry_date >= ?",
                           (week_start.isoformat(),)).fetchone()[0],
    }
    recent = db.execute(ENTRY_SELECT + " ORDER BY e.entry_date DESC, e.id DESC LIMIT 10").fetchall()
    return render_template("index.html", greeting=greeting(datetime.now().hour), steps=[] if timer else setup_steps(),
                           today_name=f"{today.strftime('%A, %B')} {today.day}", timer=timer, elapsed=elapsed, projects=project_choices(),
                           tasks=task_choices(),
                           today=today.isoformat(), totals=totals, recent=recent, welcome=not saved_settings().get("welcomed"))


@app.post("/welcome")
def welcome_done():
    """Close the note about data that Today shows the first time on each computer."""
    remember(welcomed=True)
    flash("hello", "start")
    return redirect(url_for("index"))


@app.post("/timer/start")
def timer_start():
    db = get_db()
    if running_timer():
        flash("A timer is already running. Stop it first.", "error")
        return redirect(url_for("index"))
    project_id = request.form.get("project_id", type=int)
    if not project_id:
        flash("Choose a project to start the timer.", "error")
        return redirect(url_for("index"))
    try:
        task = chosen_task(request.form, project_id)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("index"))
    db.execute("INSERT INTO timer (id, project_id, task_id, started_at, notes) VALUES (1, ?, ?, ?, ?)",
               (project_id, task and task["id"], datetime.now().isoformat(timespec="seconds"),
                request.form.get("notes", "").strip()))
    db.commit()
    flash("timer-title", "start")
    return redirect(url_for("index"))


@app.post("/timer/stop")
def timer_stop():
    db = get_db()
    timer = running_timer()
    if not timer:
        flash("No timer is running.", "error")
        return redirect(url_for("index"))
    started = datetime.fromisoformat(timer["started_at"])
    seconds, ended = timer_seconds(timer)
    minutes = max(1, round(seconds / 60))
    project = db.execute("SELECT * FROM projects WHERE id = ?", (timer["project_id"],)).fetchone()
    task = db.execute("SELECT * FROM tasks WHERE id = ?", (timer["task_id"],)).fetchone()
    rate, billable = time_defaults(project, task)
    notes = request.form.get("notes", timer["notes"]).strip()
    db.execute(INSERT_ENTRY,
               (project["id"], started.date().isoformat(), minutes, rate, notes,
                timer["started_at"], ended.isoformat(timespec="seconds"), billable,
                round(timer["break_seconds"] / 60), timer["task_id"]))
    db.execute("DELETE FROM timer WHERE id = 1")
    db.commit()
    flash(f"Saved {hm(minutes)} to {timer['client_name']} / {work_name(timer['project_name'], timer['task_name'])}.", "ok")
    return redirect(url_for("index"))


@app.post("/timer/pause")
def timer_pause():
    timer = running_timer()
    if not timer or timer["paused_at"]:
        flash("The timer is already paused." if timer else "No timer is running.", "error")
        return redirect(url_for("index"))
    db = get_db()
    db.execute("UPDATE timer SET paused_at = ?, notes = ? WHERE id = 1 AND paused_at IS NULL",
               (datetime.now().isoformat(timespec="seconds"), request.form.get("notes", timer["notes"]).strip()))
    db.commit()
    flash("timer-title", "start")
    return redirect(url_for("index"))


@app.post("/timer/resume")
def timer_resume():
    timer = running_timer()
    if not timer or not timer["paused_at"]:
        flash("The timer is already running." if timer else "No timer is running.", "error")
        return redirect(url_for("index"))
    rest = max(0, int((datetime.now() - datetime.fromisoformat(timer["paused_at"])).total_seconds()))
    db = get_db()
    db.execute("UPDATE timer SET paused_at = NULL, break_seconds = break_seconds + ?, notes = ?"
               " WHERE id = 1 AND paused_at IS NOT NULL",
               (rest, request.form.get("notes", timer["notes"]).strip()))
    db.commit()
    flash("timer-title", "start")
    return redirect(url_for("index"))


@app.post("/timer/discard")
def timer_discard():
    db = get_db()
    db.execute("DELETE FROM timer WHERE id = 1")
    db.commit()
    flash("Timer discarded. Nothing was saved.", "ok")
    return redirect(url_for("index"))


# --------------------------------------------------------------------------
# Entries
# --------------------------------------------------------------------------
INSERT_ENTRY = ("INSERT INTO entries (project_id, entry_date, minutes, rate, notes, started_at, ended_at, billable,"
                " break_minutes, task_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")


def entry_from_form(form, existing=None):
    """Return the entry's values, in the order INSERT_ENTRY has them.

    With a start and end time, the duration is calculated from them, less any
    break, and the entry is dated by its start. With neither, the typed duration is used and
    started_at/ended_at are NULL. `existing` is the entry being edited: if its
    start, end and break are resubmitted unchanged, its stored values (which may
    carry seconds, from the timer) and duration are kept as they are.
    """
    project_id = form.get("project_id", type=int)
    project = get_db().execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not project:
        raise ValueError("Choose a project.")
    task = chosen_task(form, project_id)
    billable = parse_yes_no(form.get("billable"),
                            time_defaults(project, task)[1] if existing is None else existing["billable"])
    start_date = parse_date(form.get("entry_date"))
    if not start_date:
        raise ValueError("Enter a valid start date.")
    start_t = (form.get("start_time") or "").strip()
    end_t = (form.get("end_time") or "").strip()
    rest = parse_break(form.get("break_minutes"))
    if start_t or end_t:
        if not (start_t and end_t):
            raise ValueError("Enter both a start time and an end time, "
                             "or leave both blank and enter the time worked.")
        end_date = parse_date(form.get("end_date")) or start_date
        try:
            start = datetime.fromisoformat(f"{start_date.isoformat()}T{start_t}")
            end = datetime.fromisoformat(f"{end_date.isoformat()}T{end_t}")
        except ValueError:
            raise ValueError("Times must look like 9:30 AM.")
        if end <= start:
            raise ValueError("The end must be after the start.")
        started_at = start.isoformat(timespec="minutes")
        ended_at = end.isoformat(timespec="minutes")
        if (existing is not None and existing["started_at"] and existing["ended_at"]
                and existing["started_at"][:16] == started_at and existing["ended_at"][:16] == ended_at
                and existing["break_minutes"] == rest):
            started_at, ended_at, minutes = existing["started_at"], existing["ended_at"], existing["minutes"]
        else:
            minutes = round((end - start).total_seconds() / 60) - rest
            if minutes <= 0:
                raise ValueError("The break must be shorter than the time between the start and end.")
    else:
        if rest:
            raise ValueError("A break needs a start and end time. Without them, enter the time worked "
                             "with the break already left out.")
        started_at = ended_at = None
        minutes = parse_minutes(form.get("minutes"))
    return (project_id, start_date.isoformat(), minutes, parse_rate(form.get("rate")),
            form.get("notes", "").strip(), started_at, ended_at, billable, rest,
            task and task["id"])


@app.post("/entries/new")
def entry_new():
    try:
        values = entry_from_form(request.form)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(request.referrer or url_for("index"))
    db = get_db()
    db.execute(INSERT_ENTRY, values)
    db.commit()
    flash(f"Added {hm(values[2])}.", "ok")
    return redirect(request.referrer or url_for("index"))


# For entries, expenses and products alike. What's on a draft isn't invoiced yet.
STATUSES = {
    "uninvoiced": ("Not invoiced", "e.billable = 1 AND e.invoiced_on IS NULL"),
    "invoiced": ("Invoiced", "e.invoiced_on IS NOT NULL"),
    "nonbillable": ("Non-billable", "e.billable = 0"),
}


@app.route("/entries")
def entries():
    month = request.args.get("month", date.today().strftime("%Y-%m")) or "all"  # a blank month means all
    client_id = request.args.get("client_id", type=int)
    status = request.args.get("status", "")
    where, params = [], []
    if month != "all":
        where.append("substr(e.entry_date, 1, 7) = ?")
        params.append(month)
    if client_id:
        where.append("c.id = ?")
        params.append(client_id)
    if status in STATUSES:
        where.append(STATUSES[status][1])
    sql = ENTRY_SELECT + (" WHERE " + " AND ".join(where) if where else "")
    db = get_db()
    rows = db.execute(sql + " ORDER BY e.entry_date DESC, e.id DESC", params).fetchall()
    clients = db.execute("SELECT * FROM clients ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("entries.html", rows=rows, month=month, client_id=client_id, clients=clients,
                           status=status, statuses=STATUSES, today=date.today().isoformat(),
                           total_min=sum(r["minutes"] for r in rows), total_amt=sum(r["amount"] for r in rows))


# What can go on an invoice: not invoiced, and not on a draft already.
AVAILABLE = STATUSES["uninvoiced"][1] + " AND e.invoice_id IS NULL"

# Tables whose rows can be invoiced, with the extra condition each needs. Products are always billable.
BILLABLE = {"entries": " AND billable = 1", "expenses": " AND billable = 1", "products": ""}


def mark_invoiced(table, id_field, what, page):
    """Mark the ticked entries, expenses or products as invoiced in another program, which
    locks them, or undo that. What's on an IndiHours invoice is only released by
    deleting the invoice. `table`, `what` and `page` come from the code, not the form."""
    back = redirect(request.referrer or url_for(page))
    ids = set(request.form.getlist(id_field, type=int))
    if not ids:
        flash(f"Tick the {what} first.", "error")
        return back
    db = get_db()
    if request.form.get("action") == "unmark":
        changed = db.executemany(f"UPDATE {table} SET invoiced_on = NULL"
                                 " WHERE id = ? AND invoiced_on IS NOT NULL AND invoice_id IS NULL",
                                 [(i,) for i in ids]).rowcount
        done, skipped = "not invoiced", "weren't marked as invoiced or are on an IndiHours invoice"
    else:
        raw = request.form.get("invoiced_on", "").strip()
        invoiced_on = parse_date(raw) if raw else date.today()
        if not invoiced_on:
            flash("Enter a valid invoice date.", "error")
            return back
        changed = db.executemany(f"UPDATE {table} SET invoiced_on = ?"
                                 f" WHERE id = ? AND invoiced_on IS NULL AND invoice_id IS NULL{BILLABLE[table]}",
                                 [(invoiced_on.isoformat(), i) for i in ids]).rowcount
        done, skipped = "invoiced", "are non-billable, already invoiced or on a draft"
    db.commit()
    message = f"{what.capitalize()} marked as {done}: {changed}."
    if changed < len(ids):
        message += f" Skipped because they {skipped}: {len(ids) - changed}."
    flash(message, "ok" if changed else "error")
    return back


@app.post("/entries/invoiced")
def entries_invoiced():
    return mark_invoiced("entries", "entry_id", "entries", "entries")


def locked_message(row, what="entry", page="Entries"):
    if row["invoice_id"]:
        number, draft = get_db().execute("SELECT number, draft FROM invoices WHERE id = ?", (row["invoice_id"],)).fetchone()
        if draft:
            return f"This {what} is on draft invoice {number}. Remove it from the draft first."
        return (f"This {what} is on invoice {number}, so it's locked. To change it, turn that invoice "
                "back into a draft first.")
    return (f"This {what} is invoiced, so it's locked. "
            f"To change it, mark it as not invoiced on the {page} page first.")


def check_draft(row, client_id, billable=1):
    """An item on a draft can be edited, but has to stay something its client can be billed for."""
    if row["invoice_id"]:
        draft = get_db().execute("SELECT number, client_id FROM invoices WHERE id = ?", (row["invoice_id"],)).fetchone()
        if not billable or client_id != draft["client_id"]:
            raise ValueError(f"This is on draft invoice {draft['number']}. To make it non-billable or move it to "
                             "another client, remove it from the draft first.")


def back_to(row, page, **args):
    """Where to go after editing an item: its draft, if that's where Edit was clicked."""
    if row["invoice_id"] and request.args.get("from") == "draft":
        return url_for("invoice_view", invoice_id=row["invoice_id"])
    return url_for(page, **args)


@app.route("/entries/<int:entry_id>/edit", methods=["GET", "POST"])
def entry_edit(entry_id):
    db = get_db()
    entry = db.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if not entry:
        abort(404)
    if entry["invoiced_on"]:
        flash(locked_message(entry), "error")
        return redirect(url_for("entries", month=entry["entry_date"][:7]))
    if request.method == "POST":
        try:
            values = entry_from_form(request.form, existing=entry)
            project = db.execute("SELECT client_id FROM projects WHERE id = ?", (values[0],)).fetchone()
            check_draft(entry, project["client_id"], values[7])
        except ValueError as e:
            flash(str(e), "error")
            return redirect(request.full_path)
        if (values[0], values[9]) != (entry["project_id"], entry["task_id"]):
            # It moves to another line of its draft, so it takes that line's description.
            db.execute("DELETE FROM draft_descriptions WHERE entry_id = ? AND show_entries = 0", (entry_id,))
        db.execute("UPDATE entries SET project_id=?, entry_date=?, minutes=?, rate=?, notes=?,"
                   " started_at=?, ended_at=?, billable=?, break_minutes=?, task_id=?"
                   " WHERE id=? AND invoiced_on IS NULL", values + (entry_id,))
        db.commit()
        flash("Entry updated.", "ok")
        return redirect(back_to(entry, "entries", month=values[1][:7]))
    return render_template("entry_edit.html", entry=entry, back=back_to(entry, "entries", month=entry["entry_date"][:7]),
                           projects=project_choices(include_id=entry["project_id"]),
                           tasks=task_choices(include_id=entry["task_id"]))


@app.post("/entries/<int:entry_id>/delete")
def entry_delete(entry_id):
    db = get_db()
    entry = db.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if entry and (entry["invoiced_on"] or entry["invoice_id"]):
        flash(locked_message(entry), "error")
    else:
        db.execute("DELETE FROM entries WHERE id = ? AND invoiced_on IS NULL AND invoice_id IS NULL", (entry_id,))
        db.commit()
        flash("Entry deleted.", "ok")
    return redirect(request.referrer or url_for("entries"))


# --------------------------------------------------------------------------
# Expenses
# --------------------------------------------------------------------------
def target_choices(item=None):
    """What an expense or product can be for: active clients and projects, plus the
    ones already on the item being edited, which may be archived. Returns
    [(client, its projects)]."""
    db = get_db()
    client_id, project_id = (item["client_id"], item["project_id"]) if item else (None, None)
    clients = db.execute("SELECT * FROM clients WHERE active = 1 OR id = ? ORDER BY name COLLATE NOCASE",
                         (client_id,)).fetchall()
    projects = db.execute("SELECT * FROM projects WHERE active = 1 OR id = ? ORDER BY name COLLATE NOCASE",
                          (project_id,)).fetchall()
    return [(c, [p for p in projects if p["client_id"] == c["id"]]) for c in clients]


TARGETS = {
    "c": "SELECT id, NULL, NULL FROM clients WHERE id = ?",
    "p": "SELECT client_id, id, NULL FROM projects WHERE id = ?",
    "t": "SELECT p.client_id, p.id, t.id FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ?",
}


def parse_target(raw):
    """(client_id, project_id, task_id) from a "for" picker, or None. It holds "c", "p"
    or "t" and an id, so the client, project and task can't disagree."""
    sql = TARGETS.get(raw[:1])
    row = sql and get_db().execute(sql, (raw[1:],)).fetchone()
    return tuple(row) if row else None


def expense_categories(include_id=None):
    """Active categories, plus the one already on the expense being edited."""
    return get_db().execute("SELECT * FROM expense_categories WHERE active = 1 OR id = ? ORDER BY name",
                            (include_id,)).fetchall()


def expense_from_form(form):
    """Return (client_id, project_id, expense_date, description, amount_cents,
    category_id, billable).

    The "for" picker can also hold "general". It has no default, because a
    billable cost saved as general by mistake would never be invoiced."""
    target = (None, None, None) if form.get("for") == "general" else parse_target(form.get("for", ""))
    if not target:
        raise ValueError("Choose a client or project, or General cost.")
    client_id, project_id, _task_id = target
    expense_date = parse_date(form.get("expense_date"))
    if not expense_date:
        raise ValueError("Enter a valid date.")
    description = form.get("description", "").strip()
    if not description:
        raise ValueError("Enter a description.")
    category_id = form.get("category_id") or None
    if category_id and not get_db().execute("SELECT 1 FROM expense_categories WHERE id = ?", (category_id,)).fetchone():
        raise ValueError("That category no longer exists. Choose another one.")
    billable = parse_yes_no(form.get("billable"), 1) if client_id else 0  # there's nobody to bill
    return (client_id, project_id, expense_date.isoformat(), description, parse_cents(form.get("amount")),
            category_id, billable)


def saved_expense(message, values, form, expense=None):
    if form.get("billable") == "1" and not values[-1]:
        message += " It's non-billable, because it isn't for a client."
    flash(message, "ok")
    month = values[2][:7]
    return redirect(back_to(expense, "expenses", month=month) if expense else url_for("expenses", month=month))


@app.route("/expenses")
def expenses():
    today = date.today()
    month = request.args.get("month", today.strftime("%Y-%m")) or "all"  # a blank month means all
    client_id = request.args.get("client_id", type=int)  # 0 means general costs
    category_id = request.args.get("category_id", type=int)  # 0 means no category
    status = request.args.get("status", "")
    where, params = ["1"], []
    if month != "all":
        where.append("substr(e.expense_date, 1, 7) = ?")
        params.append(month)
    if client_id is not None:
        where.append("COALESCE(e.client_id, 0) = ?")
        params.append(client_id)
    if category_id is not None:
        where.append("COALESCE(e.category_id, 0) = ?")
        params.append(category_id)
    if status in STATUSES:
        where.append(STATUSES[status][1])
    db = get_db()
    rows = db.execute(EXPENSE_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY e.expense_date DESC, e.id DESC",
                      params).fetchall()
    clients = db.execute("SELECT * FROM clients ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("expenses.html", rows=rows, month=month, client_id=client_id, clients=clients,
                           status=status, statuses=STATUSES, today=today.isoformat(), targets=target_choices(),
                           categories=expense_categories(), category_id=category_id, category_rows=category_rows(),
                           all_categories=db.execute("SELECT * FROM expense_categories ORDER BY name").fetchall(),
                           total=sum(r["amount_cents"] for r in rows) / 100)


@app.post("/expenses/new")
def expense_new():
    try:
        values = expense_from_form(request.form)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(request.referrer or url_for("expenses"))
    db = get_db()
    db.execute("INSERT INTO expenses (client_id, project_id, expense_date, description, amount_cents,"
               " category_id, billable) VALUES (?, ?, ?, ?, ?, ?, ?)", values)
    db.commit()
    return saved_expense(f"Added {money(values[4] / 100)}.", values, request.form)


@app.post("/expenses/invoiced")
def expenses_invoiced():
    return mark_invoiced("expenses", "expense_id", "expenses", "expenses")


@app.route("/expenses/<int:expense_id>/edit", methods=["GET", "POST"])
def expense_edit(expense_id):
    db = get_db()
    expense = db.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if not expense:
        abort(404)
    if expense["invoiced_on"]:
        flash(locked_message(expense, "expense", "Expenses"), "error")
        return redirect(url_for("expenses", month=expense["expense_date"][:7]))
    if request.method == "POST":
        try:
            values = expense_from_form(request.form)
            check_draft(expense, values[0], values[-1])
        except ValueError as e:
            flash(str(e), "error")
            return redirect(request.full_path)
        db.execute("UPDATE expenses SET client_id=?, project_id=?, expense_date=?, description=?, amount_cents=?,"
                   " category_id=?, billable=? WHERE id=? AND invoiced_on IS NULL", values + (expense_id,))
        db.commit()
        return saved_expense("Expense updated.", values, request.form, expense)
    return render_template("expense_edit.html", expense=expense, back=back_to(expense, "expenses", month=expense["expense_date"][:7]), targets=target_choices(expense),
                           categories=expense_categories(expense["category_id"]), category_rows=category_rows())


@app.post("/expenses/<int:expense_id>/delete")
def expense_delete(expense_id):
    db = get_db()
    expense = db.execute("SELECT * FROM expenses WHERE id = ?", (expense_id,)).fetchone()
    if expense and (expense["invoiced_on"] or expense["invoice_id"]):
        flash(locked_message(expense, "expense", "Expenses"), "error")
    else:
        db.execute("DELETE FROM expenses WHERE id = ? AND invoiced_on IS NULL AND invoice_id IS NULL", (expense_id,))
        db.commit()
        flash("Expense deleted.", "ok")
    return redirect(request.referrer or url_for("expenses"))


def category_reply(message, ok=True, chosen=None):
    """What the Edit categories section on the expense form needs to update itself.
    It never reloads the page, which would lose a half-finished expense."""
    rows = category_rows()
    return jsonify(ok=ok, message=message, chosen=chosen,
                   list=get_template_attribute("macros.html", "category_list")(rows),
                   categories=[{"id": g["id"], "name": g["name"], "active": bool(g["active"])} for g in rows])


def category_rows():
    return get_db().execute("SELECT g.*, (SELECT COUNT(*) FROM expenses e WHERE e.category_id = g.id) AS n"
                            " FROM expense_categories g ORDER BY g.active DESC, g.name").fetchall()


@app.post("/expenses/categories/new")
def category_new():
    name = request.form.get("name", "").strip()
    if not name:
        return category_reply("Enter a category name.", ok=False)
    db = get_db()
    try:
        category_id = db.execute("INSERT INTO expense_categories (name) VALUES (?)", (name,)).lastrowid
    except sqlite3.IntegrityError:
        db.rollback()
        return category_reply(f"A category named {name} already exists.", ok=False)
    db.commit()
    return category_reply(f"Added {name} and chose it for this expense.", chosen=category_id)


@app.post("/expenses/categories/<int:category_id>/edit")
def category_edit(category_id):
    name = request.form.get("name", "").strip()
    if not name:
        return category_reply("Enter a category name.", ok=False)
    db = get_db()
    try:
        db.execute("UPDATE expense_categories SET name = ?, active = ? WHERE id = ?",
                   (name, 1 if request.form.get("active") else 0, category_id))
    except sqlite3.IntegrityError:
        db.rollback()
        return category_reply(f"A category named {name} already exists.", ok=False)
    db.commit()
    return category_reply(f"Saved {name}.")


@app.post("/expenses/categories/<int:category_id>/delete")
def category_delete(category_id):
    db = get_db()
    if db.execute("SELECT 1 FROM expenses WHERE category_id = ?", (category_id,)).fetchone():
        return category_reply("This category has expenses. Archive it instead.", ok=False)
    db.execute("DELETE FROM expense_categories WHERE id = ?", (category_id,))
    db.commit()
    return category_reply("Category deleted.")


# --------------------------------------------------------------------------
# Products and services: work sold at a price instead of by the hour
# --------------------------------------------------------------------------
def product_from_form(form):
    """Return (client_id, project_id, task_id, product_date, name, description,
    quantity, rate, amount_cents)."""
    target = parse_target(form.get("for", ""))
    if not target:
        raise ValueError("Choose a client, project or task.")
    product_date = parse_date(form.get("product_date"))
    if not product_date:
        raise ValueError("Enter a valid date.")
    name = form.get("name", "").strip()
    if not name:
        raise ValueError("Enter a product or service.")
    quantity, rate = parse_number(form.get("quantity"), "Quantity"), parse_number(form.get("rate"), "Rate")
    amount = cents(quantity * rate)
    if not 0 < amount < 1_000_000_000:
        raise ValueError("The amount must be at least a cent and less than a billion.")
    return (*target, product_date.isoformat(), name, clean_text(form.get("description")),
            float(quantity), float(rate), int(amount * 100))


INSERT_PRODUCT = ("INSERT INTO products (client_id, project_id, task_id, product_date, name, description, quantity,"
                  " rate, amount_cents) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)")


@app.route("/entries/products")
def products():
    today = date.today()
    month = request.args.get("month", today.strftime("%Y-%m")) or "all"  # a blank month means all
    client_id = request.args.get("client_id", type=int)
    status = request.args.get("status", "")
    statuses = {key: STATUSES[key] for key in ("uninvoiced", "invoiced")}
    where, params = ["1"], []
    if month != "all":
        where.append("substr(e.product_date, 1, 7) = ?")
        params.append(month)
    if client_id:
        where.append("e.client_id = ?")
        params.append(client_id)
    if status in statuses:
        where.append(statuses[status][1])
    db = get_db()
    rows = db.execute(PRODUCT_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY e.product_date DESC, e.id DESC",
                      params).fetchall()
    clients = db.execute("SELECT * FROM clients ORDER BY name COLLATE NOCASE").fetchall()
    return render_template("products.html", rows=rows, month=month, client_id=client_id, clients=clients,
                           status=status, statuses=statuses, today=today.isoformat(), targets=target_choices(),
                           tasks=tasks_by_project(), total=sum(r["amount_cents"] for r in rows) / 100)


@app.post("/products/new")
def product_new():
    try:
        values = product_from_form(request.form)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(request.referrer or url_for("products"))
    db = get_db()
    db.execute(INSERT_PRODUCT, values)
    db.commit()
    flash(f"Added {values[4]}, {money(values[-1] / 100)}.", "ok")
    return redirect(url_for("products", month=values[3][:7]))


@app.post("/products/invoiced")
def products_invoiced():
    return mark_invoiced("products", "product_id", "products", "products")


@app.route("/products/<int:product_id>/edit", methods=["GET", "POST"])
def product_edit(product_id):
    db = get_db()
    product = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not product:
        abort(404)
    if product["invoiced_on"]:
        flash(locked_message(product, "product", "Products & services"), "error")
        return redirect(url_for("products", month=product["product_date"][:7]))
    if request.method == "POST":
        try:
            values = product_from_form(request.form)
            check_draft(product, values[0])
        except ValueError as e:
            flash(str(e), "error")
            return redirect(request.full_path)
        db.execute("UPDATE products SET client_id=?, project_id=?, task_id=?, product_date=?, name=?, description=?,"
                   " quantity=?, rate=?, amount_cents=? WHERE id=? AND invoiced_on IS NULL", values + (product_id,))
        db.commit()
        flash("Product updated.", "ok")
        return redirect(back_to(product, "products", month=values[3][:7]))
    return render_template("product_edit.html", product=product, back=back_to(product, "products", month=product["product_date"][:7]), targets=target_choices(product),
                           tasks=tasks_by_project(product["task_id"]))


@app.post("/products/<int:product_id>/delete")
def product_delete(product_id):
    db = get_db()
    product = db.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if product and (product["invoiced_on"] or product["invoice_id"]):
        flash(locked_message(product, "product", "Products & services"), "error")
    else:
        db.execute("DELETE FROM products WHERE id = ? AND invoiced_on IS NULL AND invoice_id IS NULL", (product_id,))
        db.commit()
        flash("Product deleted.", "ok")
    return redirect(request.referrer or url_for("products"))


# --------------------------------------------------------------------------
# Clients, projects and tasks
# --------------------------------------------------------------------------
def count_rows(table, field, value):
    """How many rows of `table` have this value. The table and field come from the code."""
    return get_db().execute(f"SELECT COUNT(*) FROM {table} WHERE {field} = ?", (value,)).fetchone()[0]


@app.route("/projects")
def projects():
    db = get_db()
    clients = db.execute("SELECT * FROM clients ORDER BY active DESC, name COLLATE NOCASE").fetchall()
    plist = db.execute(
        PROJECT_SELECT.replace("SELECT p.*", "SELECT p.*, (SELECT COUNT(*) FROM entries e WHERE e.project_id = p.id) AS n_entries")
        + " ORDER BY p.active DESC, p.name COLLATE NOCASE").fetchall()
    by_client = {c["id"]: [p for p in plist if p["client_id"] == c["id"]] for c in clients}
    return render_template("projects.html", business=business_details(), clients=clients, by_client=by_client, tasks=tasks_by_project(),
                           active_clients=[c for c in clients if c["active"]])


BILLING_FIELDS = ("billing_name", "billing_email", "billing_address")


def parse_client_tax(form, current=None):
    """A client's own tax rate: None to use the one in Settings, or 0 for no tax."""
    choice = form.get("tax")
    if choice is None:  # the form didn't show it
        return current
    if choice == "no":
        return 0
    if choice != "other":
        return None
    rate = parse_tax_rate(form.get("client_tax_rate", ""))
    if not rate:
        raise ValueError("Enter this client's tax rate, or choose No if you don't charge them tax.")
    return rate


@app.post("/clients/new")
def client_new():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Enter a client name.", "error")
    else:
        try:
            db = get_db()
            db.execute("INSERT INTO clients (name, billing_name, billing_email, billing_address, tax_rate) VALUES (?, ?, ?, ?, ?)",
                       (name, *(clean_text(request.form.get(key)) for key in BILLING_FIELDS), parse_client_tax(request.form)))
            db.commit()
            flash(f"Added client {name}.", "ok")
        except ValueError as e:
            flash(str(e), "error")
        except sqlite3.IntegrityError:
            flash(f"A client named {name} already exists.", "error")
    return redirect(url_for("projects"))


@app.route("/clients/<int:client_id>/edit", methods=["GET", "POST"])
def client_edit(client_id):
    db = get_db()
    client = db.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    if not client:
        abort(404)
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("Enter a client name.", "error")
            return redirect(url_for("client_edit", client_id=client_id))
        try:
            db.execute("UPDATE clients SET name = ?, active = ?, billing_name = ?, billing_email = ?,"
                       " billing_address = ?, tax_rate = ? WHERE id = ?",
                       (name, 1 if request.form.get("active") else 0,
                        *(clean_text(request.form.get(key, client[key]))
                          for key in BILLING_FIELDS), parse_client_tax(request.form, client["tax_rate"]), client_id))
            db.commit()
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("client_edit", client_id=client_id))
        except sqlite3.IntegrityError:
            flash(f"A client named {name} already exists.", "error")
            return redirect(url_for("client_edit", client_id=client_id))
        flash("Client updated.", "ok")
        return redirect(url_for("projects"))
    in_use = any(count_rows(table, "client_id", client_id) for table in ("projects", "expenses", "products"))
    return render_template("client_edit.html", client=client, in_use=in_use, business=business_details())


@app.post("/clients/<int:client_id>/delete")
def client_delete(client_id):
    db = get_db()
    if count_rows("projects", "client_id", client_id):
        flash("This client has projects. Archive it instead, or delete its projects first.", "error")
    elif count_rows("expenses", "client_id", client_id) or count_rows("products", "client_id", client_id):
        flash("This client has expenses or products. Archive it instead.", "error")
    elif count_rows("invoices", "client_id", client_id):  # a draft with nothing on it
        flash("This client has a draft invoice. Delete the draft first.", "error")
    else:
        db.execute("DELETE FROM clients WHERE id = ?", (client_id,))
        db.commit()
        flash("Client deleted.", "ok")
    return redirect(url_for("projects"))


@app.post("/projects/new")
def project_new():
    try:
        client_id = request.form.get("client_id", type=int)
        name = request.form.get("name", "").strip()
        if not client_id or not name:
            raise ValueError("Choose a client and enter a project name.")
        rate = parse_rate(request.form.get("default_rate"))
        db = get_db()
        db.execute("INSERT INTO projects (client_id, name, default_rate, default_billable) VALUES (?, ?, ?, ?)",
                   (client_id, name, rate, parse_yes_no(request.form.get("default_billable"), 1)))
        db.commit()
        flash(f"Added project {name}.", "ok")
    except ValueError as e:
        flash(str(e), "error")
    except sqlite3.IntegrityError:
        flash("That client already has a project with that name.", "error")
    return redirect(url_for("projects"))


@app.route("/projects/<int:project_id>/edit", methods=["GET", "POST"])
def project_edit(project_id):
    db = get_db()
    project = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not project:
        abort(404)
    n_invoiced = sum(db.execute(f"SELECT COUNT(*) FROM {table} WHERE project_id = ?"
                                " AND (invoiced_on IS NOT NULL OR invoice_id IS NOT NULL)", (project_id,)).fetchone()[0] for table in BILLABLE)
    if request.method == "POST":
        try:
            client_id = request.form.get("client_id", type=int)
            name = request.form.get("name", "").strip()
            if not client_id or not name:
                raise ValueError("Choose a client and enter a project name.")
            rate = parse_rate(request.form.get("default_rate"))
            if client_id != project["client_id"] and n_invoiced:
                raise ValueError("This project has work or expenses on an invoice, so it can't be moved to another client.")
            db.execute("UPDATE projects SET client_id=?, name=?, default_rate=?, default_billable=?, active=?"
                       " WHERE id=?",
                       (client_id, name, rate,
                        parse_yes_no(request.form.get("default_billable"), project["default_billable"]),
                        1 if request.form.get("active") else 0, project_id))
            for table in ("expenses", "products"):
                db.execute(f"UPDATE {table} SET client_id = ? WHERE project_id = ?", (client_id, project_id))
            db.commit()
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("project_edit", project_id=project_id))
        except sqlite3.IntegrityError:
            flash("That client already has a project with that name.", "error")
            return redirect(url_for("project_edit", project_id=project_id))
        flash("Project updated. Existing entries keep their own rate and billable setting.", "ok")
        return redirect(url_for("projects"))
    clients = db.execute("SELECT * FROM clients ORDER BY name COLLATE NOCASE").fetchall()
    tasks = db.execute(f"SELECT t.*, {TASK_IN_USE} AS in_use FROM tasks t WHERE t.project_id = ?"
                       " ORDER BY t.active DESC, t.name COLLATE NOCASE", (project_id,)).fetchall()
    return render_template("project_edit.html", project=project, clients=clients, tasks=tasks,
                           n_entries=count_rows("entries", "project_id", project_id), n_invoiced=n_invoiced,
                           in_use=any(count_rows(table, "project_id", project_id) for table in BILLABLE))


@app.post("/projects/<int:project_id>/delete")
def project_delete(project_id):
    db = get_db()
    if count_rows("entries", "project_id", project_id):
        flash("This project has time entries. Archive it instead.", "error")
    elif count_rows("expenses", "project_id", project_id) or count_rows("products", "project_id", project_id):
        flash("This project has expenses or products. Archive it instead.", "error")
    elif count_rows("timer", "project_id", project_id):
        flash("The running timer uses this project. Stop or discard it first.", "error")
    else:
        db.execute("DELETE FROM tasks WHERE project_id = ?", (project_id,))  # none has been used
        db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        db.commit()
        flash("Project deleted.", "ok")
    return redirect(url_for("projects"))


TASK_IN_USE = ("(EXISTS (SELECT 1 FROM entries WHERE task_id = t.id) OR EXISTS (SELECT 1 FROM products WHERE task_id = t.id)"
               " OR EXISTS (SELECT 1 FROM timer WHERE task_id = t.id))")


def save_task(project_id, sql, more, message):
    """Run `sql` with the form's name, rate and billable setting, then the values in `more`."""
    db, form = get_db(), request.form
    name, rate = form.get("name", "").strip(), form.get("rate", "").strip()
    try:
        if not name:
            raise ValueError("Enter a task name.")
        # Left blank, the rate and billable setting are the project's.
        db.execute(sql, (name, parse_rate(rate) if rate else None, parse_yes_no(form.get("billable"), None), *more))
        db.commit()
        flash(message.format(name=name), "ok")
    except ValueError as e:
        flash(str(e), "error")
    except sqlite3.IntegrityError:
        flash(f"This project already has a task named {name}.", "error")
    return redirect(url_for("project_edit", project_id=project_id) + "#tasks")


@app.post("/projects/<int:project_id>/tasks/new")
def task_new(project_id):
    if not count_rows("projects", "id", project_id):
        abort(404)
    return save_task(project_id, "INSERT INTO tasks (name, rate, billable, project_id) VALUES (?, ?, ?, ?)",
                     (project_id,), "Added task {name}.")


@app.post("/tasks/<int:task_id>/edit")
def task_edit(task_id):
    task = get_db().execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone() or abort(404)
    return save_task(task["project_id"], "UPDATE tasks SET name = ?, rate = ?, billable = ?, active = ? WHERE id = ?",
                     (1 if request.form.get("active") else 0, task_id),
                     "Task updated. Existing entries keep their own rate and billable setting.")


@app.post("/tasks/<int:task_id>/delete")
def task_delete(task_id):
    db = get_db()
    task = db.execute(f"SELECT t.*, {TASK_IN_USE} AS in_use FROM tasks t WHERE id = ?", (task_id,)).fetchone() or abort(404)
    if task["in_use"]:
        flash("This task has time or products. Archive it instead.", "error")
    else:
        db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        db.commit()
        flash("Task deleted.", "ok")
    return redirect(url_for("project_edit", project_id=task["project_id"]) + "#tasks")


# --------------------------------------------------------------------------
# Invoices
# --------------------------------------------------------------------------
def business_details():
    row = get_db().execute("SELECT * FROM business WHERE id = 1").fetchone()
    return dict(row) if row else {"name": "", "address": "", "email": "", "due_days": 30,
                                   "tax_label": "", "tax_rate": 0.0, "tax_expenses": 0}


def cents(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# The copies a sent invoice keeps of what's on it. Each has its columns, and how to
# read them from the entries, expenses and products on a draft. Time that lists
# every entry starts with the notes as its description. Otherwise notes stay off.
INVOICE_COPIES = {
    "invoice_lines": (
        "project, task, entry_date, minutes, rate, notes, description",
        "SELECT e.id, p.name AS project, COALESCE(t.name, '') AS task, e.entry_date, e.minutes, e.rate, e.notes,"
        " COALESCE(d.description, CASE WHEN i.show_entries THEN e.notes ELSE '' END) AS description"
        " FROM entries e JOIN projects p ON p.id = e.project_id JOIN invoices i ON i.id = e.invoice_id"
        " LEFT JOIN tasks t ON t.id = e.task_id"
        " LEFT JOIN draft_descriptions d ON d.entry_id = e.id AND d.show_entries = i.show_entries"
        " WHERE e.invoice_id = ? ORDER BY e.id"),
    "invoice_expenses": (
        "project, expense_date, description, amount_cents",
        "SELECT e.id, COALESCE(p.name, '') AS project, e.expense_date, e.description, e.amount_cents"
        " FROM expenses e LEFT JOIN projects p ON p.id = e.project_id WHERE e.invoice_id = ? ORDER BY e.id"),
    "invoice_products": (
        "project, task, product_date, name, description, quantity, rate, amount_cents",
        "SELECT e.id, COALESCE(p.name, '') AS project, COALESCE(t.name, '') AS task, e.product_date, e.name,"
        " e.description, e.quantity, e.rate, e.amount_cents FROM products e"
        " LEFT JOIN projects p ON p.id = e.project_id LEFT JOIN tasks t ON t.id = e.task_id"
        " WHERE e.invoice_id = ? ORDER BY e.id"),
}


def time_items(invoice, lines):
    """The time lines to print: one per entry, or one per project, task and rate.
    Each has the `entries` it covers, and is known by the id of the first."""
    if invoice["show_entries"]:
        lines, key = sorted(lines, key=lambda r: (r["entry_date"], r["id"])), lambda r: r["id"]
    else:
        lines = sorted(lines, key=lambda r: (r["project"].lower(), r["task"].lower(), r["rate"], r["entry_date"], r["id"]))
        key = lambda r: (r["project"], r["task"], r["rate"])
    items = {}
    for r in lines:
        item = items.setdefault(key(r), {**{k: r[k] for k in ("id", "entry_date", "project", "task", "rate", "description")},
                                         "minutes": 0, "entries": []})
        item["minutes"] += r["minutes"]
        item["description"] = item["description"] or r["description"]  # time added to a draft later has none
        item["entries"].append(r)
    for item in items.values():
        item["amount"] = cents(Decimal(str(item["rate"])) * item["minutes"] / 60)
    return list(items.values())


def invoice_sums(invoice, lines, expenses=(), products=()):
    """What to print: the time lines, products and expenses with their amounts,
    then subtotal, tax and total.

    Each printed amount is rounded to the cent and the totals add those up, so
    the invoice always adds up on paper. Decimal avoids floating-point surprises."""
    def with_amounts(rows, day):
        return [{**dict(r), "amount": Decimal(r["amount_cents"]) / 100} for r in sorted(rows, key=lambda r: (r[day], r["id"]))]

    def add_up(rows):
        return sum((r["amount"] for r in rows), Decimal(0))
    items = time_items(invoice, lines)
    goods, costs = with_amounts(products, "product_date"), with_amounts(expenses, "expense_date")
    work = add_up(items) + add_up(goods)
    subtotal = work + add_up(costs)
    tax = cents((subtotal if invoice["tax_expenses"] else work) * Decimal(str(invoice["tax_rate"])) / 100)
    dates = [r["entry_date"] for r in lines]
    # Says what the tax covers when it leaves out the expenses.
    taxed = "" if invoice["tax_expenses"] or not costs else \
        " of time and products" if items and goods else " of products" if goods else " of time"
    return {"items": items, "minutes": sum(r["minutes"] for r in lines), "time": add_up(items),
            "goods": goods, "products": add_up(goods), "costs": costs, "expenses": add_up(costs),
            "subtotal": subtotal, "tax": tax, "taxed": taxed, "total": subtotal + tax,
            "first": min(dates, default=None), "last": max(dates, default=None)}


def invoice_copies(invoice):
    """The lines, expenses and products on an invoice, as invoice_sums() takes them.
    A draft has the current ones, and a sent invoice its copies."""
    return [get_db().execute(current if invoice["draft"] else f"SELECT * FROM {table} WHERE invoice_id = ?",
                             (invoice["id"],)).fetchall()
            for table, (_columns, current) in INVOICE_COPIES.items()]


def invoice_status(invoice):
    if invoice["draft"]:
        return "draft"
    if invoice["paid_on"]:
        return "paid"
    return "overdue" if invoice["due_date"] and invoice["due_date"] < date.today().isoformat() else "unpaid"


def get_invoice(invoice_id):
    """An invoice as a dict. A draft has the current names and addresses."""
    invoice = get_db().execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    invoice = dict(invoice or abort(404))
    if invoice["draft"]:
        invoice["sent_before"] = bool(invoice["to_name"])  # only filled in when it's sent
        business = business_details()
        client = get_db().execute("SELECT * FROM clients WHERE id = ?", (invoice["client_id"],)).fetchone()
        invoice.update(from_name=business["name"], from_address=business["address"], from_email=business["email"],
                       to_name=client["billing_name"] or client["name"], to_address=client["billing_address"],
                       to_email=client["billing_email"])
    return invoice


def get_draft(invoice_id):
    """A draft, or None (with a message) if the invoice has been sent, perhaps in another tab."""
    invoice = get_invoice(invoice_id)
    if invoice["draft"]:
        return invoice
    flash(f"Invoice {invoice['number']} is paid. To change it, mark it as unpaid, then turn it back into a draft." if invoice["paid_on"]
          else f"Invoice {invoice['number']} has been sent. To change it, turn it back into a draft first.", "error")
    return None


def next_invoice_number():
    """The latest invoice's number plus 1, keeping any prefix and leading zeros."""
    db = get_db()
    latest = db.execute("SELECT number FROM invoices ORDER BY id DESC LIMIT 1").fetchone()
    if not latest:
        return "1"
    prefix, digits = re.fullmatch(r"(.*?)([0-9]*)", latest["number"], re.DOTALL).groups()
    if not digits:
        prefix, digits = prefix + "-", "1"
    n = int(digits) + 1
    while db.execute("SELECT 1 FROM invoices WHERE number = ?", (f"{prefix}{n:0{len(digits)}d}",)).fetchone():
        n += 1
    return f"{prefix}{n:0{len(digits)}d}"


def invoice_fields(form):
    """Return (number, invoice_date, due_date, note), the parts that can be edited later."""
    number = form.get("number", "").strip()
    if not number:
        raise ValueError("Enter an invoice number.")
    invoice_date = parse_date(form.get("invoice_date"))
    if not invoice_date:
        raise ValueError("Enter a valid invoice date.")
    raw_due = form.get("due_date", "").strip()
    due_date = parse_date(raw_due)
    if raw_due and not due_date:
        raise ValueError("Enter a valid due date, or leave it blank.")
    if due_date and due_date < invoice_date:
        raise ValueError("The due date can't be before the invoice date.")
    return number, invoice_date.isoformat(), due_date.isoformat() if due_date else None, clean_text(form.get("note"))


def parse_tax_rate(text):
    """A tax percentage. Blank means 0."""
    try:
        rate = float(text.replace("%", "").strip() or 0)
    except ValueError:
        rate = -1
    if not 0 <= rate <= 100:  # also false for "nan"
        raise ValueError("Tax must be a percentage from 0 to 100.")
    return rate


def parse_tax(form):
    """Return (label, percent). A blank or zero percentage means no tax line."""
    rate = parse_tax_rate(form.get("tax_rate", ""))
    return (form.get("tax_label", "").strip() or "Tax", rate) if rate else ("", 0)


NUMBER_TAKEN = "There's already an invoice with that number. Enter a different one."


@app.route("/invoices")
def invoices():
    db = get_db()
    copies = [{} for _ in INVOICE_COPIES]
    for table, found in zip(INVOICE_COPIES, copies):
        for r in db.execute(f"SELECT * FROM {table}"):
            found.setdefault(r["invoice_id"], []).append(r)
    rows = [{**dict(i), "status": invoice_status(i),
             "total": invoice_sums(i, *(invoice_copies(i) if i["draft"] else
                                        (found.get(i["id"], ()) for found in copies)))["total"]}
            for i in db.execute("SELECT i.*, c.name AS client_name FROM invoices i JOIN clients c ON c.id = i.client_id"
                                " ORDER BY i.draft DESC, i.invoice_date DESC, i.id DESC").fetchall()]
    return render_template("invoices.html", rows=rows, drafts=sum(r["total"] for r in rows if r["draft"]),
                           any_drafts=any(r["draft"] for r in rows),
                           outstanding=sum(r["total"] for r in rows if r["status"] in ("unpaid", "overdue")),
                           overdue=sum(r["total"] for r in rows if r["status"] == "overdue"))


def client_drafts(client_id=None):
    """Drafts, newest first, for one client or all of them."""
    return get_db().execute("SELECT i.*, c.name AS client_name FROM invoices i JOIN clients c ON c.id = i.client_id"
                            " WHERE i.draft = 1 AND (? IS NULL OR c.id = ?) ORDER BY i.id DESC",
                            (client_id, client_id)).fetchall()


def available_items(client_id, start, end):
    """The time, expenses and products that could go on a client's invoice, between two dates or None."""
    dates = (client_id, start.isoformat() if start else "0000", end.isoformat() if end else "9999")
    return [get_db().execute(f"{select} WHERE {client} = ? AND {AVAILABLE} AND e.{day} BETWEEN ? AND ? ORDER BY e.{day}, e.id",
                             dates).fetchall()
            for select, client, day in ((ENTRY_SELECT, "c.id", "entry_date"), (EXPENSE_SELECT, "e.client_id", "expense_date"),
                                        (PRODUCT_SELECT, "e.client_id", "product_date"))]


def date_range(values):
    """The From and To dates of a form, either of which can be None."""
    start, end = parse_date(values.get("start")), parse_date(values.get("end"))
    return (end, start) if start and end and end < start else (start, end)


@app.route("/invoices/new", methods=["GET", "POST"])
def invoice_new():
    """Choose a client and dates (GET), then create the invoice (POST)."""
    db = get_db()
    if request.method == "POST":
        try:
            # Next, describe the work. With no time on it, there's nothing to describe.
            return redirect(url_for("invoice_describe" if request.form.get("entry_id") else "invoice_view",
                                    invoice_id=create_invoice(request.form)))
        except ValueError as e:
            db.rollback()
            flash(str(e), "error")  # and show the form again as it was filled in
    form = request.form if request.method == "POST" else None
    client_id = request.values.get("client_id", type=int)
    start, end = date_range(request.values)
    waiting = db.execute(f"""
        SELECT c.id, c.name, SUM(w.minutes) AS minutes, SUM(w.amount) AS amount, SUM(w.cents) / 100.0 AS expenses,
               SUM(w.product_cents) / 100.0 AS products
        FROM (SELECT p.client_id, e.minutes, {AMOUNT} AS amount, 0 AS cents, 0 AS product_cents
              FROM entries e JOIN projects p ON p.id = e.project_id WHERE {AVAILABLE}
              UNION ALL
              SELECT e.client_id, 0, 0, e.amount_cents, 0 FROM expenses e WHERE {AVAILABLE}
              UNION ALL
              SELECT client_id, 0, 0, 0, amount_cents FROM products WHERE invoiced_on IS NULL AND invoice_id IS NULL) w
        JOIN clients c ON c.id = w.client_id GROUP BY c.id ORDER BY c.name COLLATE NOCASE""").fetchall()
    client = db.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    rows, costs, goods = available_items(client_id, start, end) if client else ([], [], [])
    business, today = business_details(), date.today()
    last = db.execute("SELECT show_entries FROM invoices ORDER BY id DESC LIMIT 1").fetchone()
    values = form or {"show_entries": str(last["show_entries"]) if last else "0",  # same as last time
                      "number": next_invoice_number(), "invoice_date": today.isoformat(),
                      "due_date": (today + timedelta(days=business["due_days"])).isoformat(),
                      **(starting_tax(client, business) if client else {})}
    payments = payment_options()
    ticked_payments = set(form.getlist("payment_id", type=int)) if form else {p["id"] for p in payments}
    ticked, ticked_costs, ticked_goods = (
        set(form.getlist(field, type=int)) if form else {r["id"] for r in found}
        for field, found in (("entry_id", rows), ("expense_id", costs), ("product_id", goods)))
    return render_template("invoice_new.html", waiting=waiting, client=client, rows=rows, costs=costs, goods=goods,
                           values=values, ticked=ticked, ticked_costs=ticked_costs, ticked_goods=ticked_goods,
                           payments=payments, ticked_payments=ticked_payments, business=business,
                           drafts=client_drafts(client_id) if client else [], start=start.isoformat() if start else "",
                           end=end.isoformat() if end else "")


def starting_tax(client, business):
    """What the tax boxes start with on a client's new invoice."""
    rate = business["tax_rate"] if client["tax_rate"] is None else client["tax_rate"]
    return {"tax_rate": rate, "tax_label": business["tax_label"] if rate else "", "tax_expenses": business["tax_expenses"]}


def add_payments(invoice_id, form):
    """Copy the ticked ways to pay onto an invoice."""
    ids = set(form.getlist("payment_id", type=int))
    get_db().executemany("INSERT INTO invoice_payments (invoice_id, name, details, link) VALUES (?, ?, ?, ?)",
                         [(invoice_id, p["name"], p["details"], p["link"]) for p in payment_options() if p["id"] in ids])


def invoice_payments(invoice_id):
    return get_db().execute("SELECT * FROM invoice_payments WHERE invoice_id = ? ORDER BY id", (invoice_id,)).fetchall()


def add_items(invoice_id, client_id, form):
    """Put the ticked entries, expenses and products on a draft. Raises ValueError if any
    can't be, and the caller rolls back."""
    db, wanted, added = get_db(), 0, 0
    for table, field, whose in (("entries", "entry_id", "project_id IN (SELECT id FROM projects WHERE client_id = ?)"),
                                ("expenses", "expense_id", "client_id = ?"), ("products", "product_id", "client_id = ?")):
        ids = set(form.getlist(field, type=int))
        wanted += len(ids)
        if ids:
            added += db.executemany(f"UPDATE {table} SET invoice_id = ? WHERE id = ? AND invoiced_on IS NULL"
                                    f" AND invoice_id IS NULL{BILLABLE[table]} AND {whose}",
                                    [(invoice_id, i, client_id) for i in ids]).rowcount
    if not wanted:
        raise ValueError("Tick at least one item to invoice.")
    if added != wanted:
        raise ValueError("Some of those items were changed or invoiced since you opened this page, so nothing "
                         "was saved. Check the list below and try again.")


def create_invoice(form):
    """Start a draft with the ticked entries, expenses and products, all in one
    transaction. Returns its id, or raises ValueError and the caller rolls back."""
    db = get_db()
    client = db.execute("SELECT * FROM clients WHERE id = ?", (form.get("client_id", type=int),)).fetchone()
    if not client:
        raise ValueError("Choose a client.")
    number, *fields = invoice_fields(form)
    try:
        invoice_id = db.execute(
            "INSERT INTO invoices (client_id, number, invoice_date, due_date, note, tax_label, tax_rate, show_entries,"
            " tax_expenses, draft) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (client["id"], number, *fields, *layout_fields(form))).lastrowid
    except sqlite3.IntegrityError:
        raise ValueError(NUMBER_TAKEN)
    add_items(invoice_id, client["id"], form)
    add_payments(invoice_id, form)
    db.commit()
    flash(f"Started draft invoice {number}. You can change anything on it until you mark it as sent.", "ok")
    return invoice_id


def layout_fields(form):
    """(tax_label, tax_rate, show_entries, tax_expenses), which can change only on a draft."""
    return (*parse_tax(form), parse_yes_no(form.get("show_entries"), 0), parse_yes_no(form.get("tax_expenses"), 0))


@app.route("/invoices/drafts")
def invoice_drafts():
    """Choose which draft to add to. With only one, go straight to it."""
    drafts = client_drafts()
    if len(drafts) == 1:
        return redirect(url_for("invoice_add", invoice_id=drafts[0]["id"]))
    return render_template("invoice_drafts.html", drafts=[
        {**dict(d), "total": invoice_sums(d, *invoice_copies(d))["total"]} for d in drafts])


@app.route("/invoices/<int:invoice_id>/add", methods=["GET", "POST"])
def invoice_add(invoice_id):
    """Add more of the client's work to a draft."""
    invoice, db = get_draft(invoice_id), get_db()
    if not invoice:
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    if request.method == "POST":
        try:
            add_items(invoice_id, invoice["client_id"], request.form)
            db.commit()
            flash(f"Added to draft invoice {invoice['number']}.", "ok")
            return redirect(url_for("invoice_view", invoice_id=invoice_id))
        except ValueError as e:
            db.rollback()
            flash(str(e), "error")
    start, end = date_range(request.values)
    rows, costs, goods = available_items(invoice["client_id"], start, end)
    ticked, ticked_costs, ticked_goods = (set(request.form.getlist(field, type=int))
                                          for field in ("entry_id", "expense_id", "product_id"))
    return render_template("invoice_add.html", invoice=invoice, rows=rows, costs=costs, goods=goods, ticked=ticked,
                           ticked_costs=ticked_costs, ticked_goods=ticked_goods, already=draft_items(invoice_id),
                           start=start.isoformat() if start else "", end=end.isoformat() if end else "")


@app.route("/invoices/<int:invoice_id>/product", methods=["GET", "POST"])
def invoice_product(invoice_id):
    """Add a new product or service, and put it on a draft."""
    invoice, db = get_draft(invoice_id), get_db()
    if not invoice:
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    if request.method == "POST":
        try:
            values = product_from_form(request.form)
            if values[0] != invoice["client_id"]:
                raise ValueError("Choose this invoice's client, or one of their projects or tasks.")
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("invoice_product", invoice_id=invoice_id))
        product_id = db.execute(INSERT_PRODUCT, values).lastrowid
        db.execute("UPDATE products SET invoice_id = ? WHERE id = ?", (invoice_id, product_id))
        db.commit()
        message = f"Added {values[4]}, {money(values[-1] / 100)}, to the draft."
        if values[2] and db.execute("SELECT 1 FROM entries WHERE invoice_id = ? AND task_id = ?", (invoice_id, values[2])).fetchone():
            message += " Check for double billing: the draft also has hours for the same task."
        flash(message, "ok")
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    choices = target_choices({"client_id": invoice["client_id"], "project_id": None})
    return render_template("invoice_product.html", invoice=invoice, tasks=tasks_by_project(),
                           targets=[t for t in choices if t[0]["id"] == invoice["client_id"]],
                           product={"product_date": date.today().isoformat(), "quantity": 1, "client_id": invoice["client_id"]})


def draft_items(invoice_id):
    """The time, expenses and products on a draft, for its list of items."""
    return {kind: get_db().execute(f"{select} WHERE e.invoice_id = ? ORDER BY e.{day}, e.id", (invoice_id,)).fetchall()
            for kind, select, day in (("entries", ENTRY_SELECT, "entry_date"), ("products", PRODUCT_SELECT, "product_date"),
                                      ("expenses", EXPENSE_SELECT, "expense_date"))}


@app.post("/invoices/<int:invoice_id>/remove")
def invoice_remove(invoice_id):
    """Take one item off a draft, so it can be invoiced later."""
    invoice, db = get_draft(invoice_id), get_db()
    kind, item_id = request.form.get("kind"), request.form.get("item_id", type=int)
    if invoice and kind in BILLABLE:
        found = db.execute(f"UPDATE {kind} SET invoice_id = NULL WHERE id = ? AND invoice_id = ? AND invoiced_on IS NULL",
                           (item_id, invoice_id)).rowcount
        if found and kind == "entries":
            db.execute("DELETE FROM draft_descriptions WHERE entry_id = ?", (item_id,))
        db.commit()
        if found:
            flash("Removed from the draft. You can invoice it later.", "ok")
    return redirect(url_for("invoice_view", invoice_id=invoice_id))


@app.route("/invoices/<int:invoice_id>/send", methods=["GET", "POST"])
def invoice_send(invoice_id):
    """Confirm the number and dates, then mark a draft as sent: copy everything
    printed on it, and lock what it's for."""
    invoice, db, values = get_draft(invoice_id), get_db(), None
    if not invoice:
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    copies = invoice_copies(invoice)
    if not any(copies):
        flash("There's nothing on this draft yet. Add some work first.", "error")
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    if request.method == "POST":
        values = request.form
        try:
            number, invoice_date, due_date, _note = invoice_fields(values)
            # draft = 1 again, in case another tab got here first.
            if not db.execute("UPDATE invoices SET number = ?, invoice_date = ?, due_date = ?, draft = 0, from_name = ?,"
                              " from_address = ?, from_email = ?, to_name = ?, to_address = ?, to_email = ?"
                              " WHERE id = ? AND draft = 1",
                              (number, invoice_date, due_date, *(invoice[k] for k in PARTIES), invoice_id)).rowcount:
                return redirect(url_for("invoice_view", invoice_id=invoice_id))
            for table, (columns, current) in INVOICE_COPIES.items():
                db.execute(f"INSERT INTO {table} (invoice_id, {columns}) SELECT ?, {columns} FROM ({current})",
                           (invoice_id, invoice_id))
            forget_descriptions(invoice_id)
            for table in BILLABLE:
                db.execute(f"UPDATE {table} SET invoiced_on = ? WHERE invoice_id = ?", (invoice_date, invoice_id))
            db.commit()
            flash(f"Invoice {number} is marked as sent, and everything on it is locked. If you haven't sent it yet, "
                  "save it as a PDF and email it to your client.", "ok")
            return redirect(url_for("invoice_view", invoice_id=invoice_id))
        except ValueError as e:
            flash(str(e), "error")
        except sqlite3.IntegrityError:
            db.rollback()
            flash(NUMBER_TAKEN, "error")
    if not values:
        # A draft may have been started a while ago. Suggest today, and as long to pay as before.
        # One that was sent before is being corrected, so it keeps its dates.
        values = {k: invoice[k] or "" for k in ("number", "invoice_date", "due_date")}
        late = date.today() - date.fromisoformat(invoice["invoice_date"])
        if late.days > 0 and not invoice["sent_before"]:
            values["invoice_date"] = date.today().isoformat()
            if invoice["due_date"]:
                values["due_date"] = (date.fromisoformat(invoice["due_date"]) + late).isoformat()
    return render_template("invoice_send.html", invoice=invoice, values=values, sums=invoice_sums(invoice, *copies),
                           missing=[what for key, what in (("from_name", "your name"), ("to_address", "the client's address"))
                                    if not invoice[key]])


PARTIES = ("from_name", "from_address", "from_email", "to_name", "to_address", "to_email")


def forget_descriptions(invoice_id):
    get_db().execute("DELETE FROM draft_descriptions WHERE entry_id IN (SELECT id FROM entries WHERE invoice_id = ?)",
                     (invoice_id,))


@app.post("/invoices/<int:invoice_id>/draft")
def invoice_unsend(invoice_id):
    """Turn a sent invoice back into a draft. It shows the current details again."""
    invoice, db = get_invoice(invoice_id), get_db()
    if invoice["paid_on"]:
        flash("This invoice is paid. Mark it as unpaid first.", "error")
    elif not invoice["draft"]:
        # Its lines were copied in the order of the entries' ids, which can't have changed since.
        lines = db.execute("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY id", (invoice_id,)).fetchall()
        rows = db.execute("SELECT * FROM entries WHERE invoice_id = ? ORDER BY id", (invoice_id,)).fetchall()
        starting = [r["notes"] if invoice["show_entries"] else "" for r in rows]
        db.executemany("INSERT OR REPLACE INTO draft_descriptions VALUES (?, ?, ?)",
                       [(r["id"], invoice["show_entries"], line["description"]) for r, line, start in zip(rows, lines, starting)
                        if line["description"] != start])
        for table in INVOICE_COPIES:
            db.execute(f"DELETE FROM {table} WHERE invoice_id = ?", (invoice_id,))
        for table in BILLABLE:
            db.execute(f"UPDATE {table} SET invoiced_on = NULL WHERE invoice_id = ?", (invoice_id,))
        db.execute("UPDATE invoices SET draft = 1 WHERE id = ?", (invoice_id,))
        db.commit()
        flash(f"Invoice {invoice['number']} is a draft again, so you can change it. It uses the current names and addresses.", "ok")
    return redirect(url_for("invoice_view", invoice_id=invoice_id))


@app.route("/invoices/<int:invoice_id>")
def invoice_view(invoice_id):
    invoice = get_invoice(invoice_id)
    return render_template("invoice.html", invoice=invoice, sums=invoice_sums(invoice, *invoice_copies(invoice)),
                           items=draft_items(invoice_id) if invoice["draft"] else {},
                           payments=invoice_payments(invoice_id), status=invoice_status(invoice), today=date.today().isoformat())


@app.route("/invoices/<int:invoice_id>/describe", methods=["GET", "POST"])
def invoice_describe(invoice_id):
    """Write the description of each time line, with the notes on that time alongside.
    Its ids are entries' ids."""
    invoice = get_draft(invoice_id)
    if not invoice:
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    items = time_items(invoice, invoice_copies(invoice)[0])
    if request.method == "POST":
        db = get_db()
        for item in items:
            text, layout = request.form.get(f"description-{item['id']}"), invoice["show_entries"]
            if text is not None:
                text = clean_text(text)
                db.executemany("DELETE FROM draft_descriptions WHERE entry_id = ? AND show_entries = ?",
                               [(r["id"], layout) for r in item["entries"]])
                db.executemany("INSERT INTO draft_descriptions VALUES (?, ?, ?)",
                               [(r["id"], layout, text) for r in item["entries"]
                                if text != (r["notes"] if layout else "")])  # until it's reworded, it follows the notes
        db.commit()
        flash("Descriptions saved.", "ok")
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    return render_template("invoice_describe.html", invoice=invoice, items=items)


@app.route("/invoices/<int:invoice_id>/edit", methods=["GET", "POST"])
def invoice_edit(invoice_id):
    invoice, values = get_draft(invoice_id), None
    if not invoice:
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    if request.method == "POST":
        db, values = get_db(), request.form
        try:
            fields = invoice_fields(request.form)
            db.execute("UPDATE invoices SET number = ?, invoice_date = ?, due_date = ?, note = ? WHERE id = ?",
                       fields + (invoice_id,))
            if "show_entries" in values:  # the page showed the tax and layout
                db.execute("UPDATE invoices SET tax_label = ?, tax_rate = ?, show_entries = ?, tax_expenses = ? WHERE id = ?",
                           (*layout_fields(values), invoice_id))
            if "payments" in values:  # the page showed the ways to pay
                kept = set(values.getlist("kept_payment_id", type=int))
                db.executemany("DELETE FROM invoice_payments WHERE id = ?",
                               [(p["id"],) for p in invoice_payments(invoice_id) if p["id"] not in kept])
                add_payments(invoice_id, values)
            db.commit()
            flash("Draft updated.", "ok")
            return redirect(url_for("invoice_view", invoice_id=invoice_id))
        except ValueError as e:
            db.rollback()
            flash(str(e), "error")
        except sqlite3.IntegrityError:
            db.rollback()
            flash(NUMBER_TAKEN, "error")
    # Offer what's on the invoice, and any others in Settings.
    current = invoice_payments(invoice_id)
    on_it = {(p["name"], p["details"], p["link"]) for p in current}
    others = [p for p in payment_options() if (p["name"], p["details"], p["link"]) not in on_it]
    return render_template("invoice_edit.html", invoice=invoice, values=values or invoice, current=current, others=others,
                           kept=set(values.getlist("kept_payment_id", type=int)) if values else {p["id"] for p in current},
                           added=set(values.getlist("payment_id", type=int)) if values else ())


@app.post("/invoices/<int:invoice_id>/paid")
def invoice_paid(invoice_id):
    """Mark an invoice as paid on a date, or undo that."""
    if get_invoice(invoice_id)["draft"]:
        flash("Mark this invoice as sent before you mark it as paid.", "error")
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    paid_on = None
    if request.form.get("action") != "undo":
        paid_on = parse_date(request.form.get("paid_on"))
        if not paid_on:
            flash("Enter the date it was paid.", "error")
            return redirect(url_for("invoice_view", invoice_id=invoice_id))
    db = get_db()
    db.execute("UPDATE invoices SET paid_on = ? WHERE id = ?", (paid_on and paid_on.isoformat(), invoice_id))
    db.commit()
    flash("Marked as paid." if paid_on else "Marked as unpaid.", "ok")
    return redirect(url_for("invoice_view", invoice_id=invoice_id))


@app.post("/invoices/<int:invoice_id>/delete")
def invoice_delete(invoice_id):
    """Delete an unpaid invoice and release what was on it."""
    invoice, db = get_invoice(invoice_id), get_db()
    if invoice["paid_on"]:
        flash("This invoice is paid, so it can't be deleted. Mark it as unpaid first.", "error")
        return redirect(url_for("invoice_view", invoice_id=invoice_id))
    forget_descriptions(invoice_id)
    for table in BILLABLE:
        db.execute(f"UPDATE {table} SET invoice_id = NULL, invoiced_on = NULL WHERE invoice_id = ?", (invoice_id,))
    for table in (*INVOICE_COPIES, "invoice_payments"):
        db.execute(f"DELETE FROM {table} WHERE invoice_id = ?", (invoice_id,))
    db.execute("DELETE FROM invoices WHERE id = ?", (invoice_id,))
    db.commit()
    flash(f"Deleted invoice {invoice['number']}. Everything on it can be invoiced again.", "ok")
    return redirect(url_for("invoices"))


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------
def report_period(args):
    """Return (mode, start, end, label) from query args."""
    today = date.today()
    mode = args.get("mode", "month")
    if mode == "year":
        try:
            year = int(args.get("year") or today.year)
        except ValueError:
            year = today.year
        return mode, date(year, 1, 1), date(year, 12, 31), str(year)
    if mode == "range":
        start = parse_date(args.get("start")) or today.replace(day=1)
        end = parse_date(args.get("end")) or today
        if end < start:
            start, end = end, start
        return mode, start, end, f"{fmt_date(start)} to {fmt_date(end)}"
    mode = "month"
    try:
        y, m = (int(x) for x in (args.get("month") or today.strftime("%Y-%m")).split("-"))
        start = date(y, m, 1)
    except ValueError:
        start = today.replace(day=1)
    nxt = date(start.year + start.month // 12, start.month % 12 + 1, 1)
    return mode, start, nxt - timedelta(days=1), f"{start.strftime('%B')} {start.year}"


# By the date of the work, not of the payment. Items marked as invoiced by hand
# were billed in another program, so IndiHours can't tell whether they're paid.
REPORT_STATUSES = {
    "uninvoiced": STATUSES["uninvoiced"],
    "draft": ("On a draft", "i.draft = 1"),  # which is also not invoiced
    "unpaid": ("Invoiced, not paid", "i.draft = 0 AND i.paid_on IS NULL"),
    "paid": ("Paid", "i.paid_on IS NOT NULL"),
    "elsewhere": ("Invoiced elsewhere", "e.invoiced_on IS NOT NULL AND e.invoice_id IS NULL"),
    "nonbillable": STATUSES["nonbillable"],
}


def report_filter(start, end, client, client_id, status):
    """The rest of a report's WHERE, after its date column, and all its parameters."""
    sql, params = " BETWEEN ? AND ?", [start.isoformat(), end.isoformat()]
    if client_id:
        sql += f" AND {client} = ?"
        params.append(client_id)
    if status in REPORT_STATUSES:
        sql += f" AND {REPORT_STATUSES[status][1]}"
    return sql, params


def report_rows(start, end, client_id=None, status=""):
    """Time totals for each project and task. Time with no task comes last in its project."""
    sql = f"""
    SELECT c.id AS client_id, c.name AS client, p.id AS project_id, p.name AS project,
           t.name AS task, COUNT(*) AS n, SUM(e.minutes) AS minutes, SUM({AMOUNT}) AS amount,
           SUM(e.billable * e.minutes) AS billable_minutes,
           SUM(CASE WHEN e.invoiced_on IS NULL THEN {AMOUNT} ELSE 0 END) AS uninvoiced
    FROM entries e
    JOIN projects p ON p.id = e.project_id
    JOIN clients c  ON c.id = p.client_id
    LEFT JOIN tasks t ON t.id = e.task_id
    LEFT JOIN invoices i ON i.id = e.invoice_id
    WHERE e.entry_date"""
    where, params = report_filter(start, end, "c.id", client_id, status)
    sql += where + (" GROUP BY c.id, p.id, t.id ORDER BY c.name COLLATE NOCASE, p.name COLLATE NOCASE, p.id,"
            " t.id IS NULL, t.name COLLATE NOCASE")
    return get_db().execute(sql, params).fetchall()


EXPENSE_SUMMED = ("n", "amount", "billable", "uninvoiced")


def expense_report(start, end, client_id=None, status=""):
    """Expense totals as (by category, by client and category, overall).
    General costs and expenses with no category come last."""
    sql = """
    SELECT COALESCE(c.name, 'General costs') AS client, COALESCE(g.name, 'No category') AS category,
           COALESCE(e.client_id, 0) AS client_id, COALESCE(e.category_id, 0) AS category_id,
           COUNT(*) AS n, SUM(e.amount_cents) AS amount, SUM(e.billable * e.amount_cents) AS billable,
           SUM(CASE WHEN e.billable = 1 AND e.invoiced_on IS NULL THEN e.amount_cents ELSE 0 END) AS uninvoiced
    FROM expenses e LEFT JOIN clients c ON c.id = e.client_id
    LEFT JOIN expense_categories g ON g.id = e.category_id
    LEFT JOIN invoices i ON i.id = e.invoice_id
    WHERE e.expense_date"""
    where, params = report_filter(start, end, "e.client_id", client_id, status)
    rows = get_db().execute(sql + where + " GROUP BY e.client_id, e.category_id"
                            " ORDER BY g.name IS NULL, g.name, c.name IS NULL, c.name COLLATE NOCASE", params).fetchall()

    def add_up(rows, name):  # in cents, then shown in dollars
        sums = {key: sum(r[key] for r in rows) for key in EXPENSE_SUMMED}
        return {"name": name, "n": sums["n"], **{key: sums[key] / 100 for key in EXPENSE_SUMMED[1:]}}

    def group(rows, key):
        found = {}
        for r in rows:
            found.setdefault(r[key + "_id"], []).append(r)
        return [(add_up(part, part[0][key]), part) for part in found.values()]
    clients = group(sorted(rows, key=lambda r: (r["client_id"] == 0, r["client"].lower())), "client")
    return ([total for total, _ in group(rows, "category")],
            [{**total, "categories": [t for t, _ in group(part, "category")]} for total, part in clients],
            add_up(rows, "Total"))


def product_report(start, end, client_id=None, status=""):
    """Product totals as ([client totals, each with its products], overall)."""
    sql = """
    SELECT e.client_id, c.name AS client, e.name, SUM(e.quantity) AS quantity, SUM(e.amount_cents) AS amount,
           SUM(CASE WHEN e.invoiced_on IS NULL THEN e.amount_cents ELSE 0 END) AS uninvoiced
    FROM (SELECT *, 1 AS billable FROM products) e JOIN clients c ON c.id = e.client_id
    LEFT JOIN invoices i ON i.id = e.invoice_id
    WHERE e.product_date"""
    where, params = report_filter(start, end, "e.client_id", client_id, status)
    clients, total = [], {"amount": 0, "uninvoiced": 0}
    for r in get_db().execute(sql + where + " GROUP BY e.client_id, e.name ORDER BY c.name COLLATE NOCASE, e.client_id,"
                              " e.name COLLATE NOCASE", params):
        if not clients or clients[-1]["client_id"] != r["client_id"]:
            clients.append({"client_id": r["client_id"], "name": r["client"], "products": [], "amount": 0, "uninvoiced": 0})
        clients[-1]["products"].append(r)
        for sums in (clients[-1], total):
            for key in ("amount", "uninvoiced"):  # in cents
                sums[key] += r[key]
    return clients, total


SUMMED = ("minutes", "billable_minutes", "amount", "uninvoiced")


def group_by_client(rows):
    """Clients with their projects, and the projects with their tasks, each with totals."""
    groups = []
    for r in rows:
        if not groups or groups[-1]["client_id"] != r["client_id"]:
            groups.append({"client_id": r["client_id"], "client": r["client"], "projects": [],
                           **{key: 0 for key in SUMMED}})
        projects = groups[-1]["projects"]
        if not projects or projects[-1]["project_id"] != r["project_id"]:
            projects.append({"project_id": r["project_id"], "project": r["project"], "tasks": [], "n": 0,
                             **{key: 0 for key in SUMMED}})
        projects[-1]["tasks"].append(r)
        projects[-1]["n"] += r["n"]
        for key in SUMMED:
            groups[-1][key] += r[key]
            projects[-1][key] += r[key]
    return groups


@app.route("/reports")
def reports():
    mode, start, end, label = report_period(request.args)
    client_id, status = request.args.get("client_id", type=int), request.args.get("status", "")
    if status in REPORT_STATUSES:
        label += f" ({REPORT_STATUSES[status][0].lower()})"
    groups = group_by_client(report_rows(start, end, client_id, status))
    expense_categories, expense_clients, expense_total = expense_report(start, end, client_id, status)
    product_clients, product_total = product_report(start, end, client_id, status)
    clients = get_db().execute("SELECT * FROM clients ORDER BY name COLLATE NOCASE").fetchall()
    return render_template(
        "reports.html", product_clients=product_clients, product_total=product_total, mode=mode, start=start.isoformat(), end=end.isoformat(), label=label,
        status=status, statuses=REPORT_STATUSES, month=start.strftime("%Y-%m"), year=start.year, client_id=client_id, clients=clients, groups=groups,
        total={key: sum(gp[key] for gp in groups) for key in SUMMED},
        expense_categories=expense_categories, expense_clients=expense_clients, expense_total=expense_total,
        query=request.query_string.decode())


@app.route("/reports.csv")
def reports_csv():
    _mode, start, end, _label = report_period(request.args)
    client_id, status = request.args.get("client_id", type=int), request.args.get("status", "")
    kind = request.args.get("kind", "summary")
    buf = io.StringIO()
    w = csv.writer(buf)
    if kind == "entries":
        where, params = report_filter(start, end, "c.id", client_id, status)
        sql = ENTRY_SELECT + " WHERE e.entry_date" + where
        rows = get_db().execute(sql + " ORDER BY e.entry_date, c.name, p.name", params).fetchall()
        w.writerow(["date", "start", "end", "client", "project", "minutes", "hours", "rate", "amount", "notes",
                    "billable", "invoiced_on", "invoice_number", "break_minutes", "task"])
        for r in rows:
            began = (r["started_at"] or "")[:16].replace("T", " ")
            ended = (r["ended_at"] or "")[:16].replace("T", " ")
            w.writerow([r["entry_date"], began, ended, r["client_name"], r["project_name"], r["minutes"],
                        f"{r['minutes'] / 60:.2f}", f"{r['rate']:.2f}", f"{r['amount']:.2f}", r["notes"],
                        "yes" if r["billable"] else "no", r["invoiced_on"] or "",
                        r["invoice_number"] or "" if r["invoiced_on"] else "", r["break_minutes"], r["task_name"] or ""])
    elif kind == "expenses":
        where, params = report_filter(start, end, "e.client_id", client_id, status)
        sql = EXPENSE_SELECT + " WHERE e.expense_date" + where
        w.writerow(["date", "category", "client", "project", "description", "amount", "billable", "invoiced_on", "invoice_number"])
        for r in get_db().execute(sql + " ORDER BY e.expense_date, e.id", params):
            w.writerow([r["expense_date"], r["category_name"] or "", r["client_name"] or "", r["project_name"] or "",
                        r["description"], f"{r['amount']:.2f}", "yes" if r["billable"] else "no", r["invoiced_on"] or "",
                        r["invoice_number"] or "" if r["invoiced_on"] else ""])
    elif kind == "products":
        where, params = report_filter(start, end, "e.client_id", client_id, status)
        sql = PRODUCT_SELECT + " WHERE e.product_date" + where
        w.writerow(["date", "client", "project", "task", "product", "description", "quantity", "rate", "amount",
                    "invoiced_on", "invoice_number"])
        for r in get_db().execute(sql + " ORDER BY e.product_date, e.id", params):
            w.writerow([r["product_date"], r["client_name"], r["project_name"] or "", r["task_name"] or "", r["name"],
                        r["description"], plain(r["quantity"]).replace(",", ""), price(r["rate"])[1:].replace(",", ""),
                        f"{r['amount']:.2f}", r["invoiced_on"] or "", r["invoice_number"] or "" if r["invoiced_on"] else ""])
    else:
        rows = report_rows(start, end, client_id, status)
        w.writerow(["client", "project", "entries", "minutes", "hours", "amount",
                    "billable_hours", "uninvoiced_amount", "task"])
        for r in rows:
            w.writerow([r["client"], r["project"], r["n"], r["minutes"],
                        f"{r['minutes'] / 60:.2f}", f"{r['amount']:.2f}",
                        f"{r['billable_minutes'] / 60:.2f}", f"{r['uninvoiced']:.2f}", r["task"] or ""])
        total = {key: sum(r[key] for r in rows) for key in SUMMED}
        w.writerow(["TOTAL", "", sum(r["n"] for r in rows), total["minutes"],
                    f"{total['minutes'] / 60:.2f}", f"{total['amount']:.2f}",
                    f"{total['billable_minutes'] / 60:.2f}", f"{total['uninvoiced']:.2f}", ""])
    fname = f"{'' if kind in ('expenses', 'products') else 'time_'}{kind}_{start.isoformat()}_to_{end.isoformat()}" + (
        f"_{status}.csv" if status in REPORT_STATUSES else ".csv")
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={fname}"})


def payments_received(start, end, client_id=None):
    """Paid invoices by the date they were paid, each with its sums, and the totals."""
    rows = get_db().execute("SELECT i.*, c.name AS client_name FROM invoices i JOIN clients c ON c.id = i.client_id"
                            " WHERE i.paid_on BETWEEN ? AND ? AND (? IS NULL OR c.id = ?) ORDER BY i.paid_on, i.id",
                            (start.isoformat(), end.isoformat(), client_id, client_id)).fetchall()
    rows = [{**dict(i), **{key: sums[key] for key in RECEIVED}}
            for i in rows for sums in [invoice_sums(i, *invoice_copies(i))]]
    return rows, {key: sum(r[key] for r in rows) for key in RECEIVED}


RECEIVED = ("time", "products", "expenses", "tax", "total")


@app.route("/reports/payments")
def payments_report():
    mode, start, end, label = report_period(request.args)
    client_id = request.args.get("client_id", type=int)
    rows, total = payments_received(start, end, client_id)
    return render_template(
        "payments.html", rows=rows, total=total, mode=mode, start=start.isoformat(), end=end.isoformat(), label=label,
        month=start.strftime("%Y-%m"), year=start.year, client_id=client_id, query=request.query_string.decode(),
        clients=get_db().execute("SELECT * FROM clients ORDER BY name COLLATE NOCASE").fetchall())


@app.route("/reports/payments.csv")
def payments_csv():
    _mode, start, end, _label = report_period(request.args)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["paid_on", "invoice_number", "invoice_date", "client", *RECEIVED])
    for r in payments_received(start, end, request.args.get("client_id", type=int))[0]:
        w.writerow([r["paid_on"], r["number"], r["invoice_date"], r["client_name"], *(f"{r[key]:.2f}" for key in RECEIVED)])
    return Response(buf.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f"attachment; filename=payments_{start.isoformat()}_to_{end.isoformat()}.csv"})


# --------------------------------------------------------------------------
# Settings: data folder
# --------------------------------------------------------------------------
def clean_folder(raw, may_create=None):
    """Turn what was typed or pasted into a usable folder path, or raise ValueError.
    The folder must exist, unless it's the app's own or `may_create`."""
    folder = (raw or "").strip().strip('"').strip()  # "Copy as path" in File Explorer adds quotes
    if not folder:
        raise ValueError("Enter a folder.")
    folder = os.path.expandvars(os.path.expanduser(folder))
    if not os.path.isabs(folder):
        raise ValueError("Enter the folder's full path, for example one copied from File Explorer or Finder.")
    folder = os.path.normpath(folder)
    if not os.path.isdir(folder):
        if not any(same_folder(folder, own) for own in (APP_DIR, may_create) if own):
            raise ValueError(f"{folder} doesn't exist. Create the folder first, then try again.")
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            raise ValueError(f"IndiHours couldn't create {folder} ({e}). Choose another folder.")
    try:
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError:
        raise ValueError(f"IndiHours can't save files in {folder}. Choose a folder you can write to.")
    return folder


def check_database(path):
    """Raise ValueError unless `path` is an IndiHours (or older Time Tracker)
    database that this version can open."""
    try:
        conn = read_only(path)
        try:
            tables, version = table_names(conn), schema_version(conn)
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        tables, version = set(), 0
    # Older databases have "firms" instead of "clients". init_db() upgrades them.
    if not ({"projects", "entries"} <= tables and tables & {"clients", "firms"}):
        raise ValueError(f"{path} isn't an IndiHours database, so it wasn't used. "
                         "Move or rename it, or choose a different folder.")
    if version > SCHEMA_VERSION:
        raise ValueError(str(NewerDatabase(path)))


def create_database(path):
    conn = sqlite3.connect(path)
    try:
        create_tables(conn)
    finally:
        conn.close()


def copy_database(src_path, dst_path):
    """Copy with SQLite's backup API, so the copy is consistent even mid-write."""
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    except sqlite3.Error:
        dst.close()
        os.remove(dst_path)
        raise
    finally:
        src.close()
        dst.close()


def default_backup_dir():
    # Not in Documents or on the desktop, where a Mac would ask for permission first.
    return os.path.join(os.path.expanduser("~"), "IndiHours backups")


def back_up(folder):
    """Save a dated copy of the database in this folder and return its path."""
    # The name must not start like the database's, or conflict_copies() could report it.
    path = os.path.join(folder, f"Backup of IndiHours {datetime.now():%Y-%m-%d %H%M}.db")
    # Copy under a temporary name, so an interrupted copy is never mistaken for a backup.
    copy_database(DB_PATH, path + ".tmp")
    conn = read_only(path + ".tmp")
    try:
        result = conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()
    if result != "ok":
        os.remove(path + ".tmp")
        raise sqlite3.DatabaseError(f"the copy has a problem: {result}")
    os.replace(path + ".tmp", path)
    return path


@app.post("/settings/backup")
def settings_backup():
    try:
        folder = clean_folder(request.form.get("folder"), may_create=default_backup_dir())
        if same_folder(folder, os.path.dirname(DB_PATH)):
            raise ValueError("That's the folder your data is already in. Choose another one, so that losing the folder doesn't lose both.")
        path = back_up(folder)
    except ValueError as e:
        flash(str(e), "error")
    except (sqlite3.Error, OSError) as e:
        flash(f"Couldn't save a backup ({e}). Your data hasn't changed.", "error")
    else:
        remember(backup_dir=folder, last_backup=datetime.now().isoformat(timespec="seconds"))
        flash(f"Backup saved: {path}", "ok")
    return redirect(url_for("settings", _anchor="backup"))


@app.route("/settings")
def settings():
    business = None if DATA_PROBLEM else business_details()
    saved = saved_settings()
    return render_template("settings.html", db_path=DB_PATH, problem=DATA_PROBLEM, env_db=DB_ENV,
                           app_dir=APP_DIR, version=__version__, business=business,
                           backup_dir=saved.get("backup_dir") or default_backup_dir(), last_backup=saved.get("last_backup"),
                           payments=[] if DATA_PROBLEM else payment_options(),
                           folder=os.path.dirname(DB_PATH) if DB_PATH else "",
                           is_default=bool(DB_PATH) and same_folder(os.path.dirname(DB_PATH), APP_DIR))


@app.post("/settings/business")
def settings_business():
    form = request.form
    raw_days = form.get("due_days", "").strip()
    if not (raw_days.isascii() and raw_days.isdigit() and int(raw_days) <= 365):
        flash("Days until due must be a whole number from 0 to 365.", "error")
        return redirect(url_for("settings"))
    try:
        rate = parse_tax_rate(form.get("tax_rate", ""))
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("settings"))
    db = get_db()
    db.execute("INSERT OR REPLACE INTO business (id, name, address, email, due_days, tax_label, tax_rate, tax_expenses)"
               " VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
               (*(clean_text(form.get(key)) for key in ("name", "address", "email")), int(raw_days),
                form.get("tax_label", "").strip(), rate, parse_yes_no(form.get("tax_expenses"), 0)))
    db.commit()
    flash("Your details are saved. Invoices you've already started keep their due date and tax.", "ok")
    return redirect(url_for("settings"))


def payment_options():
    return get_db().execute("SELECT * FROM payment_options ORDER BY id").fetchall()


# A way to pay as it is on drafts, which follow changes in Settings.
ON_DRAFTS = ("WHERE name = ? AND details = ? AND link = ? AND invoice_id IN (SELECT id FROM invoices WHERE draft = 1)")


def save_payment_option(sql, more, message):
    form, db = request.form, get_db()
    name = form.get("name", "").strip()
    try:
        if not name:
            raise ValueError("Enter a name for this way to pay, such as Venmo or Bank transfer.")
        values = (name, clean_text(form.get("details")), parse_link(form.get("link")))
        old = db.execute("SELECT name, details, link FROM payment_options WHERE id = ?", more or (None,)).fetchone()
        db.execute(sql, (*values, *more))
        if old:
            db.execute(f"UPDATE invoice_payments SET name = ?, details = ?, link = ? {ON_DRAFTS}", (*values, *old))
        db.commit()
        flash(message.format(name), "ok")
    except ValueError as e:
        flash(str(e), "error")
    return redirect(url_for("settings", _anchor="pay"))


@app.post("/settings/payments/new")
def payment_new():
    return save_payment_option("INSERT INTO payment_options (name, details, link) VALUES (?, ?, ?)", (),
                               "Added {}. You can choose it on new invoices.")


@app.post("/settings/payments/<int:option_id>/edit")
def payment_edit(option_id):
    return save_payment_option("UPDATE payment_options SET name = ?, details = ?, link = ? WHERE id = ?", (option_id,),
                               "Saved {}. Drafts use the new details. Invoices you've already sent haven't changed.")


@app.post("/settings/payments/<int:option_id>/delete")
def payment_delete(option_id):
    db = get_db()
    old = db.execute("SELECT name, details, link FROM payment_options WHERE id = ?", (option_id,)).fetchone()
    if old:
        db.execute(f"DELETE FROM invoice_payments {ON_DRAFTS}", tuple(old))
    db.execute("DELETE FROM payment_options WHERE id = ?", (option_id,))
    db.commit()
    flash("Deleted, and taken off any drafts. Invoices you've already sent haven't changed.", "ok")
    return redirect(url_for("settings", _anchor="pay"))


@app.post("/settings/data-folder")
def settings_data_folder():
    if DB_ENV:
        flash("The database is set by the INDIHOURS_DB environment variable, so it can't be changed here.", "error")
        return redirect(url_for("settings"))
    try:
        folder = clean_folder(request.form.get("folder"))
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("settings"))

    new_path = os.path.join(folder, DB_FILENAME)
    old_path = DB_PATH if not DATA_PROBLEM and DB_PATH and os.path.exists(DB_PATH) else None
    if old_path and same_folder(os.path.dirname(old_path), folder):
        flash("That's the folder you're already using.", "ok")
        return redirect(url_for("settings"))

    if os.path.exists(new_path):
        try:
            check_database(new_path)
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("settings"))
        message = f"Now using the database that was already in {folder}."
        if old_path:
            message += f" The database you were using is still at {old_path}, unchanged."
    elif old_path:
        try:
            copy_database(old_path, new_path)
        except sqlite3.Error as e:
            flash(f"Couldn't copy your data to {folder} ({e}). Nothing was changed.", "error")
            return redirect(url_for("settings"))
        message = (f"Copied your data to {folder} and switched to it. The old copy is still at "
                   f"{old_path}. You can delete it once you've checked that everything is here.")
    else:
        create_database(new_path)
        message = f"Started a new, empty database in {folder}."

    try:
        saved = read_settings()
    except ValueError:
        saved = {}  # the damaged file is being replaced
    if same_folder(folder, APP_DIR):
        saved.pop("data_dir", None)
    else:
        saved["data_dir"] = folder
    save_settings(saved)
    open_data()
    flash(message, "ok")
    return redirect(url_for("settings"))


# --------------------------------------------------------------------------
# Running the server
# --------------------------------------------------------------------------
PORT_TRIES = 10  # if PORT is taken by another program, try the next few


@app.route("/__indihours/ping")
def ping():
    """Lets a second launch tell a running IndiHours apart from another program."""
    return jsonify(app="IndiHours", version=__version__)


@app.post("/quit", endpoint="quit")
def quit_app():
    stop = app.config.get("QUIT")
    if not stop:
        flash("IndiHours can't be stopped from here. Close the window it's running in.", "error")
        return redirect(url_for("settings"))
    threading.Timer(0.3, stop).start()  # after this response has been sent
    return ("<!doctype html><meta charset='utf-8'><title>IndiHours</title>"
            "<body style='font:16px system-ui,sans-serif;margin:3rem'>"
            "<h1 style='font-size:1.3rem'>IndiHours has stopped.</h1>"
            "<p>Your time is saved. You can close this tab.</p></body>")


def ask_running_copy(port, path, data=None, timeout=5):
    """Send a request to IndiHours on this computer. It skips any proxy the
    computer is set to use, which would send the request elsewhere."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(f"http://127.0.0.1:{port}{path}", data=data, timeout=timeout)


def probe(port, timeout=0.5):
    """'indihours' if IndiHours answers on `port`, 'free' if nothing is
    listening, or 'busy' if some other program has it."""
    with socket.socket() as s:
        s.settimeout(timeout)
        if s.connect_ex(("127.0.0.1", port)) != 0:
            return "free"
    try:
        with ask_running_copy(port, "/__indihours/ping", timeout=timeout) as r:
            if json.load(r).get("app") == "IndiHours":
                return "indihours"
    except (OSError, ValueError):
        pass
    return "busy"


def ask_to_quit():
    """Ask a running IndiHours to stop, as its Quit button does. Returns False
    if it couldn't be asked. It may take a moment to stop after this returns."""
    port, running = find_port()
    if not running:
        return True
    try:
        with ask_running_copy(port, "/quit", data=b""):
            return True
    except OSError:
        return False


def find_port():
    """Return (port, already_running). The port is where IndiHours is already
    running, else the first free one, else None if every port tried is taken."""
    first_free = None
    for port in range(PORT, PORT + PORT_TRIES):
        state = probe(port)
        if state == "indihours":
            return port, True
        if state == "free" and first_free is None:
            first_free = port
    return first_free, False


def make_server(port):
    """A server that can be stopped, unlike app.run(). Call serve_forever() on
    it; app.config["QUIT"] should call its shutdown() from another thread."""
    import socketserver
    from werkzeug.serving import ThreadedWSGIServer

    class LocalServer(ThreadedWSGIServer):
        def server_bind(self):
            """Python's version also looks up this computer's network name,
            which IndiHours doesn't use. On a Mac that can be slow, and may be
            why macOS asks to "find devices on local networks"."""
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

    return LocalServer("127.0.0.1", port, app)


# --------------------------------------------------------------------------
# Templates
# --------------------------------------------------------------------------
TEMPLATES = {
"base.html": """{% set msgs = get_flashed_messages(with_categories=true) %}<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% for cat, m in msgs if cat != 'start' %}{{ 'Error: ' if cat == 'error' }}{{ m }} {% endfor %}{% if msgs|selectattr(0, 'equalto', 'start')|list %}{% block news %}{% endblock %}{% endif %}{% block title %}IndiHours{% endblock %}</title>
<link rel="icon" href="{{ icon_url }}">
<style>
 /* Colors. Text needs a contrast of 4.5:1 and field borders and focus outlines 3:1 (WCAG 2.2 AA),
    so check both sets when changing one. An invoice (.sheet) and anything printed stay light. */
 :root, .sheet { color-scheme:light;
  --ink:#1c2b26; --muted:#53635d; --line:#d6dfda; --edge:#75857e; --bg:#f2f6f4; --card:#fff; --soft:#e8f0ec;
  --accent:#2f6f5e; --accent-hover:#24584a; --accent-ink:#fff; --link:#24654f; --focus:#1d5fbf;
  --warn:#b42318; --warn-soft:#fdeae7; --ok-soft:#dff1e8;
  --panel:#1f4d41; --panel-ink:#fff; --panel-muted:#c8ddd5; --honey:#f4c552; --honey-hover:#ffd97a; --honey-ink:#2b2410; }
 @media screen and (prefers-color-scheme:dark) { :root { color-scheme:dark;
  --ink:#e7eeea; --muted:#a9b8b1; --line:#35433d; --edge:#7d8f87; --bg:#121a17; --card:#1b2521; --soft:#26332e;
  --accent:#7cc7ae; --accent-hover:#98d8c3; --accent-ink:#0f211b; --link:#8dd3bc; --focus:#9ac6ff;
  --warn:#ffa598; --warn-soft:#43211d; --ok-soft:#1d3d32;
  --panel:#1d463b; } }
 * { box-sizing:border-box; }
 body { margin:0; font:1rem/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; color:var(--ink); background:var(--bg); }
 a { color:var(--link); text-underline-offset:.15em; } a:hover { text-decoration-thickness:2px; }
 :focus-visible { outline:3px solid var(--focus); outline-offset:2px; }
 .skip { position:absolute; left:-999rem; } .skip:focus { left:1rem; top:.5rem; z-index:1; background:var(--card); padding:.4rem .8rem; }
 .sr { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); white-space:nowrap; }
 nav { background:var(--card); border-bottom:1px solid var(--line); padding:.5rem 1.5rem; display:flex; flex-wrap:wrap; gap:.2rem .3rem; align-items:center; }
 nav strong { color:var(--accent); font-size:1.1rem; margin-right:1rem; }
 nav a { color:var(--muted); text-decoration:none; padding:.35rem .7rem; border-radius:6px; }
 nav a:hover { color:var(--ink); background:var(--soft); }
 nav a.on { color:var(--ink); font-weight:600; text-decoration:underline; text-decoration-color:var(--accent); text-decoration-thickness:3px; text-underline-offset:.45em; }
 .power { position:relative; } .power summary { list-style:none; cursor:pointer; color:var(--muted); display:grid; place-items:center; width:2.4rem; height:2.4rem; border-radius:6px; }
 .power summary::-webkit-details-marker { display:none; } .power summary:hover, .power[open] summary { color:var(--ink); background:var(--soft); }
 .power-box { position:absolute; right:0; top:calc(100% + .4rem); z-index:2; width:min(21rem, calc(100vw - 1.2rem)); background:var(--card); border:1px solid var(--edge); border-radius:10px; padding:1rem 1.2rem; box-shadow:0 6px 24px #0003; font-size:.95rem; } .power-box p { margin:0 0 .8rem; }
 details.more { margin:0 0 1rem; } details.more > summary { cursor:pointer; color:var(--link); padding:.2rem 0; width:fit-content; } details.more[open] > summary { margin-bottom:.6rem; }
 .editable { list-style:none; margin:0 0 .8rem; padding:0; } .editable > li { border-top:1px solid var(--line); padding:.5rem 0; }
 .editable .view { display:flex; flex-wrap:wrap; gap:.2rem .8rem; align-items:center; } .editable .view > :first-child { flex:1 1 12rem; min-width:0; overflow-wrap:anywhere; }
 .tickline { display:flex; gap:.5rem; align-items:center; margin:0; color:var(--ink); font-size:1rem; padding:.15rem 0; } .tickline input { flex:none; margin:0; }
 fieldset { border:0; margin:0 0 .8rem; padding:0; min-width:0; } legend { font-size:.875rem; color:var(--muted); padding:0; margin-bottom:.2rem; }
 .ways > div { margin-bottom:.7rem; overflow-wrap:anywhere; break-inside:avoid; }
 main { max-width:1100px; margin:1.8rem auto; padding:0 1.5rem; }
 h1 { font-size:1.65rem; line-height:1.25; margin:0 0 1.1rem; } h2 { font-size:1.15rem; margin:0 0 .8rem; }
 .card, .timer { border-radius:10px; padding:1.3rem 1.5rem; margin-bottom:1.3rem; }
 .card { background:var(--card); border:1px solid var(--line); }
 .narrow { max-width:720px; }
 .head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-start; gap:0 1rem; } .head .btn { margin-bottom:1rem; }
 .grid { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:0 1.3rem; }
 label { display:block; font-size:.875rem; color:var(--muted); margin-bottom:.2rem; }
 input, select, textarea { font:inherit; color:var(--ink); padding:.42rem .55rem; border:1px solid var(--edge); border-radius:6px; width:100%; background:var(--card); }
 input, select, button, .btn { min-height:2.65rem; }
 input::placeholder, textarea::placeholder { color:var(--muted); opacity:1; }
 .row { display:flex; gap:.8rem; flex-wrap:wrap; align-items:flex-end; margin-bottom:.8rem; }
 .row > div { flex:1 1 140px; min-width:0; }
 button, .btn { font:inherit; font-weight:500; padding:.5rem 1rem; border-radius:6px; border:1px solid var(--accent); background:var(--accent); color:var(--accent-ink); cursor:pointer; text-decoration:none; display:inline-block; }
 button:hover, .btn:hover { background:var(--accent-hover); border-color:var(--accent-hover); }
 button.ghost, .btn.ghost { background:var(--card); color:var(--link); } button.ghost:hover, .btn.ghost:hover { background:var(--soft); }
 button.danger { background:var(--card); color:var(--warn); border-color:var(--warn); } button.danger:hover { background:var(--warn-soft); }
 button.quiet, a.quiet { background:none; border:0; min-height:1.6rem; padding:.1rem .4rem; font-weight:400; text-decoration:underline; color:var(--muted); }
 a.quiet { color:var(--link); display:inline-block; } button.quiet:hover { background:var(--warn-soft); color:var(--warn); }
 .buttons { display:flex; flex-wrap:wrap; gap:.5rem; }
 .scroll { position:relative; overflow-x:auto; }
 table { width:100%; border-collapse:collapse; } th, td { text-align:left; padding:.55rem .6rem; border-bottom:1px solid var(--line); vertical-align:top; }
 th { font-size:.875rem; color:var(--muted); font-weight:600; vertical-align:bottom; } td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; }
 tr.client td { background:var(--soft); font-weight:600; } tr.total td { font-weight:700; border-top:2px solid var(--ink); }
 .entries tr:last-child td { border-bottom:0; } td.small { line-height:1.5rem; } .entries td.fit { white-space:nowrap; } .entries .work { min-width:13rem; overflow-wrap:anywhere; }
 .muted { color:var(--muted); } .small { font-size:.875rem; }
 .flash { padding:.7rem 1rem; border-radius:8px; margin-bottom:1.2rem; background:var(--soft); } .flash.ok { background:var(--ok-soft); }
 .flash.error { background:var(--warn-soft); color:var(--warn); } .flash a { color:inherit; }
 [tabindex="-1"]:focus { outline:none; }  /* only the page's starting point, never a control */
 .hello { margin-bottom:1.3rem; } .hello h1 { margin:0; } .hello p { margin:.15rem 0 0; color:var(--muted); }
 .timer { background:var(--panel); color:var(--panel-ink); display:flex; flex-direction:column; --focus:#fff; }
 .timer h2 { font-size:1.35rem; } .timer label, .timer .muted { color:var(--panel-muted); }
 .timer .go { background:var(--honey); border-color:var(--honey); color:var(--honey-ink); font-weight:600; padding:.6rem 1.5rem; } .timer .go:hover { background:var(--honey-hover); }
 .timer .calm { background:none; border-color:var(--panel-ink); color:var(--panel-ink); padding:.6rem 1.2rem; } .timer .calm:hover { background:#ffffff1f; }
 .timer .cup { background:#fff; border-radius:50%; padding:.2rem .3rem; margin-right:.2rem; font-size:.95rem; }
 .timer .break { font-size:1.1rem; margin:0; }
 .timer button.quiet { color:var(--panel-ink); padding:.6rem .8rem; } .timer button.quiet:hover { background:none; text-decoration-thickness:2px; }
 .timer .stats { margin-top:auto; padding-top:1.4rem; }
 .clock { font-size:clamp(3rem, 9vw, 4.6rem); line-height:1.1; font-variant-numeric:tabular-nums; font-weight:600; margin:.3rem 0 .9rem; }
 .stats { display:flex; flex-wrap:wrap; gap:.6rem 2.2rem; } .stats div b { display:block; font-size:1.4rem; line-height:1.3; font-variant-numeric:tabular-nums; }
 .bar { display:flex; flex-wrap:wrap; gap:.5rem .7rem; align-items:center; background:var(--soft); border-radius:8px; padding:.6rem .8rem; margin:1.1rem 0 .6rem; }
 .bar input[type="date"] { width:auto; }
 .steps { list-style:none; margin:0; padding:0; } .steps li { display:flex; flex-wrap:wrap; gap:.3rem .9rem; align-items:center; padding:.7rem 0; border-top:1px solid var(--line); }
 .steps .mark { flex:none; width:1.9rem; height:1.9rem; border-radius:50%; border:1px solid var(--edge); display:grid; place-items:center; font-weight:600; }
 .steps .done .mark { background:var(--accent); border-color:var(--accent); color:var(--accent-ink); } .steps .what { flex:1 1 14rem; } .steps .done .what { color:var(--muted); }
 .empty { text-align:center; padding:1.6rem 1rem; } .empty p { margin:.2rem 0; }
 .check { color:var(--link); font-size:1.1rem; font-weight:700; }
 .costs { table-layout:fixed; min-width:36rem; } .costs th:first-child { width:36%; }
 .archived { color:var(--muted); font-style:italic; }
 form.inline { display:inline; }
 input[type="checkbox"] { min-height:0; width:1.15rem; height:1.15rem; margin:.2rem 0 0; vertical-align:top; accent-color:var(--accent); }
 input[readonly] { background:var(--soft); color:var(--muted); }
 .span-hint.warn { color:var(--warn); }
 [hidden] { display:none !important; }
 .tabs { display:flex; flex-wrap:wrap; gap:.3rem; border-bottom:1px solid var(--edge); margin-bottom:1.3rem; }
 .tabs a { padding:.5rem 1rem; color:var(--muted); text-decoration:none; border-bottom:3px solid transparent; } .tabs a:hover { background:var(--soft); color:var(--ink); }
 .tabs a.on { color:var(--ink); font-weight:600; border-bottom-color:var(--accent); }
 .notes { margin:.2rem 0 0; padding-left:1.1rem; } .notes li { margin-bottom:.3rem; overflow-wrap:anywhere; }
 .overdue { color:var(--warn); font-weight:600; }
 .pre { white-space:pre-line; }
 .sheet { color:var(--ink); padding:2.2rem 2.5rem; } .sheet .parties { display:flex; justify-content:space-between; gap:2rem; margin-bottom:1.8rem; }
 .sheet h1 { font-size:1.8rem; margin:0 0 .4rem; text-align:right; } .sheet h2 { margin:1.8rem 0 .3rem; break-after:avoid; } .sheet .items th:nth-last-child(-n+3) { width:13%; } .sheet .items .what { width:27%; } .sheet .text { white-space:pre-line; overflow-wrap:anywhere; } .sheet .meta td { border:0; padding:.1rem 0 .1rem 1.2rem; }
 .sheet .sums { width:auto; margin:1rem 0 0 auto; } .sheet .sums td { padding-left:2rem; }
 code { font-size:.9em; background:var(--soft); padding:.05rem .3rem; border-radius:3px; overflow-wrap:anywhere; }
 @media (max-width:800px) { .grid { grid-template-columns:minmax(0, 1fr); } }
 @media screen and (max-width:600px) { .sheet { overflow-x:auto; } .sheet .parties { flex-wrap:wrap; } nav { padding:.5rem .6rem; } nav { position:relative; } nav strong { width:100%; margin:0; padding:.2rem .7rem; } .power { position:absolute; right:.6rem; top:.4rem; } main { margin:1.2rem auto; padding:0 .9rem; } .card, .timer { padding:1.1rem; } .row > div { flex:1 1 140px !important; } .row > .buttons { flex-basis:100% !important; } }
 @media print {
  @page { margin:1.6cm; }
  body { background:#fff; font-size:11pt; } nav, .flash, .noprint, .skip { display:none !important; }
  main { max-width:none; margin:0; padding:0; } .sheet { border:0; padding:0; margin:0; }
  tr, .keep { break-inside:avoid; }
 }
</style></head>
<body>
<a class="skip" href="#main">Skip to the page</a>
<nav aria-label="Main"><strong>IndiHours</strong>
 {% set ep = request.endpoint %}
 <a href="{{ url_for('index') }}" {% if ep=='index' %}class="on" aria-current="page"{% endif %}>Today</a>
 <a href="{{ url_for('entries') }}" {% if ep in ('entries','entry_edit','products','product_edit') %}class="on" aria-current="page"{% endif %}>Entries</a>
 <a href="{{ url_for('expenses') }}" {% if ep in ('expenses','expense_edit') %}class="on" aria-current="page"{% endif %}>Expenses</a>
 <a href="{{ url_for('invoices') }}" {% if ep in ('invoices','invoice_new','invoice_view','invoice_edit','invoice_describe','invoice_send','invoice_add','invoice_product','invoice_drafts') %}class="on" aria-current="page"{% endif %}>Invoices</a>
 <a href="{{ url_for('reports') }}" {% if ep in ('reports','payments_report') %}class="on" aria-current="page"{% endif %}>Reports</a>
 <a href="{{ url_for('projects') }}" {% if ep in ('projects','project_edit','client_edit') %}class="on" aria-current="page"{% endif %}>Clients &amp; projects</a>
 <a href="{{ url_for('settings') }}" {% if ep=='settings' %}class="on" aria-current="page"{% endif %} style="margin-left:auto">Settings</a>
 {% if can_quit %}
 <details class="power"><summary aria-label="Quit IndiHours" title="Quit IndiHours"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M12 3v9M6.3 6.8a8 8 0 1 0 11.4 0"/></svg></summary>
  <div class="power-box">
   <p><b>Just leaving for now?</b> Close this tab. IndiHours keeps running, and you can open it again from its icon near the clock (Windows) or in the menu bar (Mac).</p>
   <p><b>Finished?</b> Quitting stops IndiHours. Your time is saved. A running timer keeps counting and will be there when you start IndiHours again.</p>
   <form method="post" action="{{ url_for('quit') }}"><button>Quit IndiHours</button></form>
  </div></details>
 {% endif %}
</nav>
<main id="main" tabindex="-1" data-title="{{ self.title() }}"{% for cat, m in msgs if cat == 'start' %} data-start="{{ m }}"{% endfor %}>
{% if conflict_files %}<div class="flash error"><strong>Sync conflict:</strong> Your sync service (such as OneDrive) made a separate copy of the database ({{ conflict_files|join(', ') }}), probably because changes were made on both computers before they synced. Entries saved in that copy are not shown here. Re-enter anything missing, then delete or move the copy to make this message go away.</div>{% endif %}
{% for cat, m in msgs if cat != 'start' %}<div class="flash {{ cat }}" tabindex="-1" role="{{ 'alert' if cat == 'error' else 'status' }}">{{ m }}</div>{% endfor %}
{% block content %}{% endblock %}
</main>
<script>
// The power button's box closes with Escape or a click elsewhere.
document.querySelectorAll('.power').forEach(function (d) {
  document.addEventListener('click', function (e) { if (!d.contains(e.target)) d.open = false; });
  d.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && d.open) { d.open = false; d.querySelector('summary').focus(); }
  });
});

// After a change, the title begins with the message, because screen readers read the
// title first. It goes back soon after, and before printing, which names PDFs after it.
(function () {
  function plain() { document.title = document.getElementById('main').dataset.title; }
  setTimeout(plain, 15000);
  window.addEventListener('beforeprint', plain);
})();

// After a change, the page starts at its message, or at the part named in data-start.
// Otherwise keyboard and screen reader users would be sent back to the top every time.
(function () {
  function start() {
    var at = document.querySelector('main > .flash[role]') || document.getElementById(document.getElementById('main').dataset.start);
    if (at) at.focus({preventScroll: true});
  }
  start();
  if (location.hash) window.addEventListener('load', start);  // jumping to a section clears the focus
})();

// Forms marked data-keep: if the server refuses what was typed, put it back
// so nothing has to be typed again. Runs before the scripts below read the forms.
(function () {
  var refused = document.querySelector('main > .flash.error[role="alert"]');
  document.querySelectorAll('form[data-keep]').forEach(function (f) {
    var key = 'draft ' + f.action, saved = null;
    try { saved = JSON.parse(sessionStorage.getItem(key)); sessionStorage.removeItem(key); } catch (e) { /* storage is off */ }
    if (saved && refused) {
      f.querySelectorAll('input[type="checkbox"]').forEach(function (box) { box.checked = false; });
      saved.forEach(function (pair) {
        var box = f.elements[pair[0]];
        if (!box) return;
        if (box.type === 'checkbox') box.checked = true; else box.value = pair[1];
        if (pair[1] && box.closest('details')) box.closest('details').open = true;
      });
      for (var li = f.closest('.editable > li'); li; li = null) turn(li, true);
    }
    f.addEventListener('submit', function () {
      try { sessionStorage.setItem(key, JSON.stringify(Array.from(new FormData(f)))); } catch (e) { /* storage is off */ }
    });
  });
})();

// Lists whose items are read-only until Edit is clicked.
function turn(li, editing) {
  li.querySelector('.view').hidden = editing;
  li.querySelector('.change').hidden = !editing;
}
document.addEventListener('click', function (e) {
  var button = e.target.closest('.start-edit, .cancel-edit');
  if (!button) return;
  var li = button.closest('li'), editing = button.classList.contains('start-edit');
  li.querySelectorAll('.change input, .change textarea').forEach(function (box) {  // forget unsaved changes
    box.value = box.defaultValue; box.checked = box.defaultChecked;
  });
  turn(li, editing);
  li.querySelector(editing ? '.change input' : '.start-edit').focus();
});

// Fill in the chosen project's or task's rate and billable setting.
function fillRate(sel, opt) {
  var box = document.getElementById(sel.dataset.rateTarget);
  if (!box || !opt || opt.dataset.rate === undefined) return;
  box.value = opt.dataset.rate;
  sel.form.elements.billable.value = opt.dataset.billable;
}
document.querySelectorAll('select.project-select').forEach(function (sel) {
  sel.addEventListener('change', function () { fillRate(sel, sel.options[sel.selectedIndex]); });
});

// A client's own tax rate has a box only when Another rate is chosen.
document.querySelectorAll('select.tax-choice').forEach(function (sel) {
  var part = sel.closest('.row').querySelector('.tax-other');
  function show() {
    part.hidden = sel.value !== 'other';
    part.querySelector('input').required = !part.hidden;
  }
  sel.addEventListener('change', show);
  show();
  window.addEventListener('pageshow', show);  // the browser may have put back an earlier choice
});

// Offer only the chosen project's tasks, and no task picker if it has none.
document.querySelectorAll('select.task-select').forEach(function (sel) {
  var project = sel.form.elements.project_id, groups = Array.from(sel.querySelectorAll('optgroup'));
  function show() {
    var chosen = sel.value, any = false;
    groups.forEach(function (g) {
      g.remove();
      if (g.dataset.project === project.value) { sel.appendChild(g); any = true; }
    });
    sel.value = chosen;
    if (sel.selectedIndex < 0) sel.value = '';
    sel.closest('.task-pick').hidden = !any;
  }
  project.addEventListener('change', show);
  sel.addEventListener('change', function () {
    fillRate(sel, sel.value ? sel.options[sel.selectedIndex] : project.options[project.selectedIndex]);
  });
  show();
  window.addEventListener('pageshow', show);  // the browser may have put back an earlier choice
});

// Start/end fields: keep the end date in step with the start date until it's
// changed by hand, and calculate the time worked from the start and end.
document.querySelectorAll('form.span-form').forEach(function (f) {
  var sd = f.elements.entry_date, st = f.elements.start_time, ed = f.elements.end_date,
      et = f.elements.end_time, rest = f.elements.break_minutes, mins = f.elements.minutes, hint = f.querySelector('.span-hint');
  var defaultHint = hint.textContent;
  var endDateTouched = ed.value !== sd.value;
  ed.addEventListener('input', function () { endDateTouched = true; });
  // Times are compared as UTC so the result matches the server's plain
  // clock-time arithmetic (no daylight-saving shifts).
  function stamp(d, t) { return Date.parse(d + 'T' + (t.length === 5 ? t + ':00' : t) + 'Z'); }
  function update(initial) {
    if (!endDateTouched || !ed.value) ed.value = sd.value;
    hint.classList.remove('warn');
    rest.disabled = !(st.value && et.value);  // a break needs both times
    if (st.value && et.value && sd.value) {
      var m = Math.round((stamp(ed.value, et.value) - stamp(sd.value, st.value)) / 60000);
      var off = /^[0-9]*$/.test(rest.value.trim()) ? Number(rest.value) : NaN;
      mins.readOnly = true;
      if (m > 0 && m - off > 0) {
        m -= off;
        // On the edit page, show the saved duration as-is (timer entries are
        // rounded from seconds, which these minute-only fields can't show).
        if (!initial) mins.value = Math.floor(m / 60) + ':' + String(m % 60).padStart(2, '0');
        hint.textContent = off ? 'Time worked is calculated from the start and end, less the break.' : 'Time worked is calculated from the start and end.';
      } else {
        mins.value = '';
        hint.textContent = m <= 0 ? 'The end must be after the start.' : isNaN(off) ? 'Break must be a whole number of minutes, such as 15.' : 'The break must be shorter than the time between the start and end.';
        hint.classList.add('warn');
      }
    } else {
      mins.readOnly = false;
      hint.textContent = (st.value || et.value) ? 'Enter both a start and an end time, or clear both and type the time worked.' : defaultHint;
    }
  }
  [sd, st, ed, et, rest].forEach(function (el) {
    el.addEventListener('input', function () { update(false); });
    el.addEventListener('change', function () { update(false); });
  });
  update(true);
});
</script>
{% block scripts %}{% endblock %}
</body></html>""",

"macros.html": """{# What people should know about their data. Shown on Today the first time, and in Settings. #}
{% macro about_data() %}
<ul>
 <li>IndiHours keeps everything in one file on this computer, or in a folder you choose. We never see it, so we can't recover it for you.</li>
 <li>Back it up now and then. There's a <a href="{{ url_for('settings', _anchor='backup') }}">Back up now</a> button in Settings.</li>
 <li>The file isn't encrypted. Anyone who can use your computer account can open it, so protect your computer with a password.</li>
 <li>IndiHours is free and comes with no warranty. Check your invoices and tax before you send them.</li>
</ul>
{% endmacro %}

{% macro project_select(projects, selected=None, rate_target=None, id=None) %}
<select name="project_id" {% if id %}id="{{ id }}"{% endif %} required class="project-select" {% if rate_target %}data-rate-target="{{ rate_target }}"{% endif %}>
 <option value="">Choose a project</option>
 {% for client, plist in projects|groupby('client_name') %}
 <optgroup label="{{ client }}">
  {% for p in plist %}<option value="{{ p.id }}" data-rate="{{ '%.2f'|format(p.default_rate) }}" data-billable="{{ p.default_billable }}" {% if selected == p.id %}selected{% endif %}>{{ client }} / {{ p.name }}{% if not p.active %} (archived){% endif %}</option>{% endfor %}
 </optgroup>
 {% endfor %}
</select>
{% endmacro %}

{# Lists every project's tasks. The script in base.html narrows them to the chosen project. #}
{% macro task_select(tasks, id, selected=None, rate_target=None) %}
{% if tasks %}
<div class="row task-pick"><div><label for="{{ id }}">Task (optional)</label><select name="task_id" id="{{ id }}" class="task-select" {% if rate_target %}data-rate-target="{{ rate_target }}"{% endif %}>
 <option value="">No task</option>
 {% for project_id, group in tasks|groupby('project_id') %}
 <optgroup label="{{ group[0].project_name }}" data-project="{{ project_id }}">
  {% for t in group %}<option value="{{ t.id }}" data-rate="{{ '%.2f'|format(t.use_rate) }}" data-billable="{{ t.use_billable }}" {% if selected == t.id %}selected{% endif %}>{{ t.name }}{% if not t.active %} (archived){% endif %}</option>{% endfor %}
 </optgroup>
 {% endfor %}
</select></div></div>
{% endif %}
{% endmacro %}

{% macro report_tabs(on) %}
<div class="tabs" role="navigation" aria-label="Kinds of reports">
 <a href="{{ url_for('reports') }}" {% if on == 'work' %}class="on" aria-current="page"{% endif %}>Work</a>
 <a href="{{ url_for('payments_report') }}" {% if on == 'payments' %}class="on" aria-current="page"{% endif %}>Payments received</a>
</div>
{% endmacro %}

{# The period and client pickers on both reports. #}
{% macro period_fields(mode, month, year, start, end, clients, client_id) %}
   <div style="flex:0 1 160px"><label for="show-mode">Period</label>
    <select name="mode" id="show-mode">
     <option value="month" {% if mode=='month' %}selected{% endif %}>Month</option>
     <option value="year" {% if mode=='year' %}selected{% endif %}>Year</option>
     <option value="range" {% if mode=='range' %}selected{% endif %}>Date range</option>
    </select></div>
   <div class="p-month" style="flex:0 1 190px"><label for="show-month">Month</label><input type="month" name="month" id="show-month" value="{{ month }}"></div>
   <div class="p-year" style="flex:0 1 120px"><label for="show-year">Year</label><input type="number" name="year" id="show-year" value="{{ year }}" min="2000" max="2100"></div>
   <div class="p-range" style="flex:0 1 170px"><label for="show-start">From</label><input type="date" name="start" id="show-start" value="{{ start }}"></div>
   <div class="p-range" style="flex:0 1 170px"><label for="show-end">To</label><input type="date" name="end" id="show-end" value="{{ end }}"></div>
   <div style="flex:0 1 200px"><label for="show-client_id">Client</label>
    <select name="client_id" id="show-client_id"><option value="">All clients</option>{% for c in clients %}<option value="{{ c.id }}" {% if c.id == client_id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}</select></div>
{% endmacro %}

{% macro period_script() %}
<script>
(function () {
  var mode = document.getElementById('show-mode');
  function show() {
    ['month', 'year', 'range'].forEach(function (k) {
      document.querySelectorAll('.p-' + k).forEach(function (el) { el.style.display = (mode.value === k) ? '' : 'none'; });
    });
  }
  mode.addEventListener('change', show); show();
})();
</script>
{% endmacro %}

{# The two kinds of work on the Entries page. #}
{% macro entry_tabs(on) %}
<div class="tabs" role="navigation" aria-label="Kinds of entries">
 <a href="{{ url_for('entries') }}" {% if on == 'time' %}class="on" aria-current="page"{% endif %}>Time</a>
 <a href="{{ url_for('products') }}" {% if on == 'products' %}class="on" aria-current="page"{% endif %}>Products &amp; services</a>
</div>
{% endmacro %}

{% macro payment_fields(p, id) %}
<div class="row"><div style="flex:1 1 160px"><label for="{{ id }}-name">Name</label><input name="name" id="{{ id }}-name" value="{{ p.name }}" placeholder="Venmo" required></div>
 <div style="flex:2 1 260px"><label for="{{ id }}-link">Link (optional)</label><input name="link" id="{{ id }}-link" value="{{ p.link }}" inputmode="url" placeholder="https://venmo.com/u/your-name"></div></div>
<div class="row"><div><label for="{{ id }}-details">Details (optional), such as an account number or instructions</label><textarea name="details" id="{{ id }}-details" rows="3">{{ p.details }}</textarea></div></div>
{% endmacro %}

{# The address itself is shown, so it also works on paper. #}
{% macro pay_link(link) %}<a href="{{ link }}" target="_blank" rel="noopener noreferrer">{{ link|replace('https://', '', 1) }}</a>{% endmacro %}

{# Ways to pay, to tick for an invoice. #}
{% macro pay_ticks(field, options, ticked) %}{% for p in options %}
<label class="tickline"><input type="checkbox" name="{{ field }}" value="{{ p.id }}" {% if p.id in ticked %}checked{% endif %}> <span>{{ p.name or p.details|truncate(60) }}{% if p.name and (p.link or p.details) %} <span class="small muted">{{ (p.link|replace('https://', '', 1) or p.details)|truncate(60) }}</span>{% endif %}</span></label>{% endfor %}
{% endmacro %}

{% macro billing_fields(client, business) %}{% set own = client.tax_rate is defined and client.tax_rate is not none %}
<div class="row"><div style="flex:1 1 200px"><label for="f-billing_name">Billing name (blank to use the client name)</label><input name="billing_name" autocomplete="off" id="f-billing_name" value="{{ client.billing_name }}"></div>
 <div style="flex:1 1 200px"><label for="f-billing_email">Email</label><input name="billing_email" autocomplete="off" id="f-billing_email" value="{{ client.billing_email }}"></div></div>
<div class="row"><div><label for="f-billing_address">Address</label><textarea name="billing_address" autocomplete="off" id="f-billing_address" rows="4">{{ client.billing_address }}</textarea></div></div>
<div class="row"><div style="flex:0 1 260px"><label for="f-tax">Charge tax</label><select name="tax" id="f-tax" class="tax-choice">
  <option value="">Default rate ({% if business.tax_rate %}{{ business.tax_rate|plain_rate }}%{% else %}none set{% endif %})</option>
  <option value="other" {% if own and client.tax_rate %}selected{% endif %}>Another rate</option>
  <option value="no" {% if own and not client.tax_rate %}selected{% endif %}>No</option></select></div>
 <div style="flex:0 1 160px" class="tax-other"><label for="f-client_tax_rate">Tax % for this client</label><input name="client_tax_rate" id="f-client_tax_rate" value="{{ client.tax_rate|plain_rate if own else '' }}" inputmode="decimal"></div></div>
<p class="small muted">Used to start this client's new invoices. You can change the tax on each one, and set your default rate in <a href="{{ url_for('settings') }}#tax">Settings</a>.</p>
{% endmacro %}

{% macro yes_no(name, value, id=None) %}
<select name="{{ name }}" {% if id %}id="{{ id }}"{% endif %}><option value="1" {% if value %}selected{% endif %}>Yes</option><option value="0" {% if not value %}selected{% endif %}>No</option></select>
{% endmacro %}

{% macro span_fields(start_date, start_time='', end_date='', end_time='', minutes='', prefix='entry', rest=0) %}
<div class="row">
 <div><label for="{{ prefix }}-entry_date">Start date</label><input type="date" name="entry_date" id="{{ prefix }}-entry_date" value="{{ start_date }}" required></div>
 <div><label for="{{ prefix }}-start_time">Start time</label><input type="time" name="start_time" id="{{ prefix }}-start_time" value="{{ start_time }}"></div>
</div>
<div class="row">
 <div><label for="{{ prefix }}-end_date">End date</label><input type="date" name="end_date" id="{{ prefix }}-end_date" value="{{ end_date or start_date }}"></div>
 <div><label for="{{ prefix }}-end_time">End time</label><input type="time" name="end_time" id="{{ prefix }}-end_time" value="{{ end_time }}"></div>
</div>
<div class="row">
 <div><label for="{{ prefix }}-break_minutes">Break (minutes)</label><input name="break_minutes" id="{{ prefix }}-break_minutes" value="{{ rest or '' }}" inputmode="numeric"></div>
 <div><label for="{{ prefix }}-minutes">Time worked (90, 1:30, or 1.5h)</label><input name="minutes" id="{{ prefix }}-minutes" aria-describedby="{{ prefix }}-hint" value="{{ minutes }}"></div>
</div>
<p class="small muted span-hint" id="{{ prefix }}-hint" aria-live="polite" style="margin:-.4rem 0 .8rem">Enter start and end times to calculate the time worked, less any break. Or leave them blank and type it in.</p>
{% endmacro %}

{# The Invoiced column: a check mark with the invoice, or the date it was marked by hand. #}
{% macro invoiced(r) %}
{% if r.invoiced_on %}<span class="check" aria-hidden="true">✓</span><span class="sr">Yes,</span> {% if r.invoice_id %}<a href="{{ url_for('invoice_view', invoice_id=r.invoice_id) }}">Invoice {{ r.invoice_number }}</a>{% else %}{{ r.invoiced_on|nicedate }}{% endif %}
{%- elif r.invoice_id %}<a href="{{ url_for('invoice_view', invoice_id=r.invoice_id) }}">Draft {{ r.invoice_number }}</a>
{%- elif r.billable %}<span class="sr">No</span>{% else %}<span class="muted">Non-billable</span>{% endif %}
{% endmacro %}

{# mark_form: the id of a form that the tick boxes belong to. Without it there are none.
   ticked: the ids of the entries that start out ticked. #}
{% macro entry_table(rows, show_actions=True, mark_form=None, ticked=(), empty='No entries.') %}
{% if rows %}
<div class="scroll" role="region" aria-label="Entries table" tabindex="0">
<table class="entries">
 <thead><tr>{% if mark_form %}<th scope="col"><input type="checkbox" class="tick-all" aria-label="Tick all entries"></th>{% endif %}<th scope="col">Date</th><th scope="col">Work</th><th scope="col" class="num">Time</th><th scope="col" class="num">Amount</th>{% if show_actions %}<th scope="col">Invoiced</th><th scope="col"><span class="sr">Actions</span></th>{% endif %}</tr></thead>
 {% for r in rows %}{% set name = work_name(r.project_name, r.task_name) ~ ', ' ~ r.entry_date|nicedate ~ ', ' ~ r.minutes|hm %}
 <tr>{% if mark_form %}<td>{% if (r.billable or r.invoiced_on) and not r.invoice_id %}<input type="checkbox" class="tick" {% if r.id in ticked %}checked{% endif %} name="entry_id" value="{{ r.id }}" form="{{ mark_form }}" data-minutes="{{ r.minutes }}" data-amount="{{ r.amount }}" data-task="{{ r.task_id or '' }}" data-kind="time" data-work="{{ work_name(r.project_name, r.task_name) }}" aria-label="Tick {{ name }}">{% endif %}</td>{% endif %}
  <td class="fit">{{ r.entry_date|nicedate }}{% if r.started_at and r.ended_at %}<div class="small muted">{{ r.started_at|clock }} – {{ r.ended_at|clock }}{% if r.ended_at[:10] != r.started_at[:10] %}<br>(ended {{ r.ended_at[:10]|nicedate }}){% endif %}{% if r.break_minutes %}<br>{{ r.break_minutes }} min break{% endif %}</div>{% endif %}</td>
  <td class="work"><b>{{ r.project_name }}</b>{% if r.task_name %} / {{ r.task_name }}{% endif %}{% if show_actions %} <span class="muted">{{ r.client_name }}</span>{% endif %}{% if r.notes %}<div class="small">{{ r.notes }}</div>{% endif %}</td>
  <td class="num">{{ r.minutes|hm }}</td>
  <td class="num">{{ r.amount|money }}{% if r.billable %}<div class="small muted">{{ r.rate|money }}/hr</div>{% endif %}</td>
  {% if show_actions %}<td class="small">{{ invoiced(r) }}</td>{% endif %}
  {% if show_actions %}<td class="fit small num">{% if r.invoiced_on %}<span class="muted">Locked</span>{% else %}
   <a class="quiet" href="{{ url_for('entry_edit', entry_id=r.id) }}" aria-label="Edit {{ name }}">Edit</a>
   {% if not r.invoice_id %}<form class="inline" method="post" action="{{ url_for('entry_delete', entry_id=r.id) }}" onsubmit="return confirm('Delete this entry?');">
    <button class="quiet" aria-label="Delete {{ name }}">Delete</button></form>{% endif %}
  {% endif %}</td>{% endif %}</tr>
 {% endfor %}
</table>
</div>
{% else %}<div class="empty muted"><p>{{ empty }}</p></div>{% endif %}
{% endmacro %}

{# What an expense or product is for: a client, one of its projects or, if given, a project's tasks. #}
{% macro target_options(targets, item, tasks={}) %}
{% for c, plist in targets %}<optgroup label="{{ c.name }}">
 <option value="c{{ c.id }}" {% if item.client_id == c.id and not item.project_id %}selected{% endif %} data-billable="1">{{ c.name }}{% if not c.active %} (archived){% endif %}</option>
 {% for p in plist %}<option value="p{{ p.id }}" data-billable="{{ p.default_billable }}" {% if item.project_id == p.id and not item.task_id %}selected{% endif %}>{{ c.name }} / {{ p.name }}{% if not p.active %} (archived){% endif %}</option>
 {% for t in tasks.get(p.id, ()) %}<option value="t{{ t.id }}" {% if item.task_id == t.id %}selected{% endif %}>{{ c.name }} / {{ p.name }} / {{ t.name }}{% if not t.active %} (archived){% endif %}</option>{% endfor %}{% endfor %}
</optgroup>{% endfor %}
{% endmacro %}

{# The user's categories, read-only until Edit is clicked. Also sent back after each change. #}
{% macro category_list(rows) %}
{% if rows %}<ul class="editable">{% for g in rows %}
 <li data-id="{{ g.id }}"><div class="view"><span class="{{ '' if g.active else 'archived' }}">{{ g.name }}{% if not g.active %} (archived){% endif %}</span>
   <span class="small muted">{% if g.n %}{{ g.n }} expense{{ '' if g.n == 1 else 's' }}{% else %}Not used yet{% endif %}</span>
   <span><button type="button" class="quiet start-edit" aria-label="Edit {{ g.name }}">Edit</button>{% if not g.n %} <button type="button" class="quiet delete" aria-label="Delete {{ g.name }}">Delete</button>{% endif %}</span></div>
  <div class="change row" style="margin:0" hidden>
   <div style="flex:1 1 180px"><label for="category-{{ g.id }}">Category name</label><input id="category-{{ g.id }}" form="category-form" value="{{ g.name }}"></div>
   <div style="flex:0 1 6rem"><label class="tickline" style="min-height:2.65rem"><input type="checkbox" form="category-form" {% if g.active %}checked{% endif %}> Active</label></div>
   <div class="buttons" style="flex:0 0 auto"><button type="button" class="save" aria-label="Save {{ g.name }}">Save</button> <button type="button" class="ghost cancel-edit">Cancel</button></div></div></li>
{% endfor %}</ul>{% else %}<p class="small muted">No categories yet. Add your first one above.</p>{% endif %}
{% endmacro %}

{# Inside the expense form, so its boxes belong to category-form instead (see category_script). #}
{% macro category_editor(rows) %}
<details class="more" id="categories" data-url="{{ url_for('category_new') }}"><summary>Edit categories</summary>
 <div class="row"><div style="flex:1 1 200px"><label for="new-category">New category</label><input id="new-category" form="category-form" placeholder="For example, Travel or Software"></div>
  <div style="flex:0 0 auto"><button type="button" class="ghost" id="add-category">Add category</button></div></div>
 <p class="small" id="category-message" role="status" style="margin:0 0 .5rem"></p>
 <div id="category-list">{{ category_list(rows) }}</div>
 <p class="small muted" style="margin:0">Renaming a category renames it on every expense that uses it. To stop using one, untick Active and save: it leaves the picker but stays in reports. Categories don't appear on invoices.</p>
</details>
{% endmacro %}

{% macro expense_script() %}
<form id="category-form" hidden></form>
<script>
// Billable starts as the chosen project's setting, and can still be changed.
(function () {
  var sel = document.getElementById('f-for'), billable = document.getElementById('f-billable');
  sel.addEventListener('change', function () {
    var setting = sel.options[sel.selectedIndex].dataset.billable;
    if (setting !== undefined) billable.value = setting;
  });
})();

// Edit categories without leaving the page, so the expense being written is kept.
(function () {
  var box = document.getElementById('categories'), list = document.getElementById('category-list');
  var fresh = document.getElementById('new-category'), out = document.getElementById('category-message');
  var picker = document.getElementById('f-category_id');
  function say(text, ok) { out.textContent = text; out.className = 'small flash ' + (ok ? 'ok' : 'error'); }
  function send(url, data, done) {
    fetch(url, {method: 'POST', body: new URLSearchParams(data)}).then(function (resp) {
      if (!resp.ok) throw new Error(resp.status);
      return resp.json();
    }).then(function (reply) {
      say(reply.message, reply.ok);
      if (!reply.ok) return;
      list.innerHTML = reply.list;
      var chosen = String(reply.chosen || picker.value);
      while (picker.options.length > 1) picker.remove(1);
      reply.categories.forEach(function (g) {  // an archived one stays only where it's already chosen
        if (g.active || String(g.id) === chosen) picker.add(new Option(g.name + (g.active ? '' : ' (archived)'), g.id));
      });
      picker.value = chosen;
      if (picker.selectedIndex < 0) picker.value = '';
      done();
    }).catch(function () { say("That didn't save. Check that IndiHours is still running, then try again.", false); });
  }
  function add() { send(box.dataset.url, {name: fresh.value}, function () { fresh.value = ''; fresh.focus(); }); }
  function save(li) {
    var data = {name: li.querySelector('.change input').value};
    if (li.querySelector('.change input[type="checkbox"]').checked) data.active = '1';
    send('/expenses/categories/' + li.dataset.id + '/edit', data, function () {
      list.querySelector('li[data-id="' + li.dataset.id + '"] .start-edit').focus();
    });
  }
  document.getElementById('add-category').addEventListener('click', add);
  list.addEventListener('click', function (e) {
    var li = e.target.closest('li');
    if (e.target.closest('.save')) save(li);
    if (e.target.closest('.delete') && confirm('Delete this category?')) {
      send('/expenses/categories/' + li.dataset.id + '/delete', {}, function () { fresh.focus(); });
    }
  });
  box.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' || e.target.tagName !== 'INPUT') return;
    e.preventDefault();
    if (e.target === fresh) add(); else save(e.target.closest('li'));
  });
})();
</script>
{% endmacro %}

{% macro expense_fields(targets, categories, expense, category_rows) %}
<div class="row">
 <div style="flex:0 1 160px"><label for="f-expense_date">Date</label><input type="date" name="expense_date" id="f-expense_date" value="{{ expense.expense_date }}" required></div>
 <div style="flex:1 1 220px"><label for="f-for">For</label><select name="for" id="f-for" required>
  {% if not expense.id %}<option value="">Choose a client, project or general cost</option>{% endif %}
  <option value="general" {% if expense.id and not expense.client_id %}selected{% endif %}>General cost (no client)</option>
  {{ target_options(targets, expense) }}</select></div>
 <div style="flex:0 1 110px"><label for="f-amount">Amount ($)</label><input name="amount" id="f-amount" value="{{ '%.2f'|format(expense.amount_cents / 100) if expense.amount_cents }}" inputmode="decimal" required></div>
 <div style="flex:0 1 90px"><label for="f-billable">Billable</label>{{ yes_no('billable', expense.billable, id='f-billable') }}</div>
</div>
<div class="row">
 <div style="flex:3 1 300px"><label for="f-description">Description</label><input name="description" id="f-description" value="{{ expense.description }}" required></div>
 <div style="flex:1 1 180px"><label for="f-category_id">Category</label><select name="category_id" id="f-category_id">
  <option value="">No category</option>
  {% for g in categories %}<option value="{{ g.id }}" {% if expense.category_id == g.id %}selected{% endif %}>{{ g.name }}{% if not g.active %} (archived){% endif %}</option>{% endfor %}</select></div>
</div>
<p class="small muted" style="margin:-.2rem 0 .8rem">For travel in the US, look up <a href="https://www.gsa.gov/travel/per-diem-rates" target="_blank" rel="noopener noreferrer">GSA per diem rates</a> for lodging and meals (opens the GSA website).</p>
{{ category_editor(category_rows) }}
{% endmacro %}

{# mark_form and ticked work as in entry_table. #}
{% macro expense_table(rows, mark_form, show_actions=True, ticked=(), empty='No expenses.') %}
{% if rows %}
<div class="scroll" role="region" aria-label="Expenses table" tabindex="0">
<table class="entries">
 <thead><tr><th scope="col"><input type="checkbox" class="tick-all" aria-label="Tick all expenses"></th><th scope="col">Date</th><th scope="col">Expense</th><th scope="col">Category</th><th scope="col" class="num">Amount</th>{% if show_actions %}<th scope="col">Invoiced</th><th scope="col"><span class="sr">Actions</span></th>{% endif %}</tr></thead>
 {% for r in rows %}{% set name = r.description ~ ', ' ~ r.expense_date|nicedate ~ ', ' ~ r.amount|money %}
 <tr><td>{% if (r.billable or r.invoiced_on) and not r.invoice_id %}<input type="checkbox" class="tick" {% if r.id in ticked %}checked{% endif %} name="expense_id" value="{{ r.id }}" form="{{ mark_form }}" data-minutes="0" data-amount="{{ r.amount }}" aria-label="Tick {{ name }}">{% endif %}</td>
  <td class="fit">{{ r.expense_date|nicedate }}</td>
  <td class="work"><b>{{ r.description }}</b><div class="small muted">{% if show_actions %}{{ r.client_name or 'General cost' }}{% if r.project_name %} / {% endif %}{% endif %}{{ r.project_name or '' }}</div></td>
  <td>{{ r.category_name or '' }}</td>
  <td class="num">{{ r.amount|money }}</td>
  {% if show_actions %}<td class="small">{{ invoiced(r) }}</td>
  <td class="fit small num">{% if r.invoiced_on %}<span class="muted">Locked</span>{% else %}
   <a class="quiet" href="{{ url_for('expense_edit', expense_id=r.id) }}" aria-label="Edit {{ name }}">Edit</a>
   {% if not r.invoice_id %}<form class="inline" method="post" action="{{ url_for('expense_delete', expense_id=r.id) }}" onsubmit="return confirm('Delete this expense?');">
    <button class="quiet" aria-label="Delete {{ name }}">Delete</button></form>{% endif %}
  {% endif %}</td>{% endif %}</tr>
 {% endfor %}
</table>
</div>
{% else %}<div class="empty muted"><p>{{ empty }}</p></div>{% endif %}
{% endmacro %}

{% macro product_fields(targets, tasks, product) %}
<div class="row">
 <div style="flex:0 1 160px"><label for="f-product_date">Date</label><input type="date" name="product_date" id="f-product_date" value="{{ product.product_date }}" required></div>
 <div style="flex:1 1 220px"><label for="f-for">For</label><select name="for" id="f-for" required>
  {% if not product.id %}<option value="">Choose a client, project or task</option>{% endif %}
  {{ target_options(targets, product, tasks) }}</select></div>
 <div style="flex:1 1 220px"><label for="f-product">Product or service</label><input name="name" id="f-product" value="{{ product.name }}" required></div>
</div>
<div class="row"><div><label for="f-description">Description (optional, shown on the invoice)</label><textarea name="description" id="f-description" rows="2">{{ product.description }}</textarea></div></div>
<div class="row">
 <div style="flex:0 1 120px"><label for="f-quantity">Quantity</label><input name="quantity" id="f-quantity" value="{{ product.quantity|plain }}" inputmode="decimal" required></div>
 <div style="flex:0 1 140px"><label for="f-rate">Rate ($ each)</label><input name="rate" id="f-rate" value="{% if product.rate %}{{ (product.rate|price)[1:] }}{% endif %}" inputmode="decimal" required></div>
 <div style="flex:0 1 160px"><label for="f-amount">Amount</label><output id="f-amount" for="f-quantity f-rate" style="display:block;font-size:1.2rem;font-weight:600;min-height:2.65rem;padding:.35rem 0">{{ ((product.amount_cents or 0) / 100)|money }}</output></div>
</div>
{% endmacro %}

{% macro product_script() %}
<script>
// Show the amount while the quantity and rate are typed. The server works it out again.
(function () {
  var q = document.getElementById('f-quantity'), r = document.getElementById('f-rate'), out = document.getElementById('f-amount');
  function number(box) { return Number(box.value.replace(/[$,]/g, '') || 0); }
  function update() {
    var total = Math.round(number(q) * number(r) * 100 + 1e-6) / 100;
    out.textContent = isFinite(total) ? total.toLocaleString('en-US', {style: 'currency', currency: 'USD'}) : '';
  }
  q.addEventListener('input', update); r.addEventListener('input', update); update();
})();
</script>
{% endmacro %}

{# mark_form and ticked work as in entry_table. #}
{% macro product_table(rows, mark_form, show_actions=True, ticked=(), empty='No products or services.') %}
{% if rows %}
<div class="scroll" role="region" aria-label="Products and services table" tabindex="0">
<table class="entries">
 <thead><tr><th scope="col"><input type="checkbox" class="tick-all" aria-label="Tick all products and services"></th><th scope="col">Date</th><th scope="col">Product or service</th><th scope="col" class="num">Quantity</th><th scope="col" class="num">Rate</th><th scope="col" class="num">Amount</th>{% if show_actions %}<th scope="col">Invoiced</th><th scope="col"><span class="sr">Actions</span></th>{% endif %}</tr></thead>
 {% for r in rows %}{% set name = r.name ~ ', ' ~ r.product_date|nicedate ~ ', ' ~ r.amount|money %}
 <tr><td>{% if not r.invoice_id %}<input type="checkbox" class="tick" {% if r.id in ticked %}checked{% endif %} name="product_id" value="{{ r.id }}" form="{{ mark_form }}" data-minutes="0" data-amount="{{ r.amount }}" data-task="{{ r.task_id or '' }}" data-kind="product" aria-label="Tick {{ name }}">{% endif %}</td>
  <td class="fit">{{ r.product_date|nicedate }}</td>
  <td class="work"><b>{{ r.name }}</b>{% if show_actions %} <span class="muted">{{ r.client_name }}</span>{% endif %}{% if r.project_name %}<div class="small muted">{{ work_name(r.project_name, r.task_name) }}</div>{% endif %}{% if r.description %}<div class="small pre">{{ r.description }}</div>{% endif %}</td>
  <td class="num">{{ r.quantity|plain }}</td><td class="num">{{ r.rate|price }}</td><td class="num">{{ r.amount|money }}</td>
  {% if show_actions %}<td class="small">{{ invoiced(r) }}</td>
  <td class="fit small num">{% if r.invoiced_on %}<span class="muted">Locked</span>{% else %}
   <a class="quiet" href="{{ url_for('product_edit', product_id=r.id) }}" aria-label="Edit {{ name }}">Edit</a>
   {% if not r.invoice_id %}<form class="inline" method="post" action="{{ url_for('product_delete', product_id=r.id) }}" onsubmit="return confirm('Delete this product?');">
    <button class="quiet" aria-label="Delete {{ name }}">Delete</button></form>{% endif %}
  {% endif %}</td>{% endif %}</tr>
 {% endfor %}
</table>
</div>
{% else %}<div class="empty muted"><p>{{ empty }}</p></div>{% endif %}
{% endmacro %}

{# What can go on an invoice, with tick boxes that belong to the form "invoice-form". #}
{% macro item_cards(rows, goods, costs, ticked, ticked_goods, ticked_costs, dated=False, draft=False) %}
{% set waiting = ' waiting to be invoiced' ~ (' in these dates.' if dated else '.') %}
<div class="card"><h2>Time</h2>{% if rows %}{{ entry_table(rows, show_actions=False, mark_form='invoice-form', ticked=ticked) }}{% else %}<p class="muted">No billable time{{ waiting }}</p>{% endif %}</div>
<div class="card"><h2>Products &amp; services</h2>{% if goods %}{{ product_table(goods, 'invoice-form', show_actions=False, ticked=ticked_goods) }}{% else %}<p class="muted">No products or services{{ waiting }}{% if not draft %} You can add new ones once you've created the draft.{% endif %}</p>{% endif %}</div>
<div class="card"><h2>Expenses</h2>{% if costs %}{{ expense_table(costs, 'invoice-form', show_actions=False, ticked=ticked_costs) }}{% else %}<p class="muted">No billable expenses{{ waiting }}</p>{% endif %}</div>
{% endmacro %}

{% macro invoice_status(i, status) %}
{%- if status == 'draft' %}Draft{% elif status == 'paid' %}Paid {{ i.paid_on|nicedate }}{% elif status == 'overdue' %}<span class="overdue">Overdue</span>{% else %}Sent{% endif -%}
{% endmacro %}

{% macro layout_fields(values, costs) %}
<div class="row">
 <div style="flex:1 1 200px"><label for="f-show_entries">Time lines</label><select name="show_entries" id="f-show_entries"><option value="0">One per project, task and rate</option><option value="1" {% if values.show_entries|string == '1' %}selected{% endif %}>Every entry, with its date and notes</option></select></div>
 <div style="flex:1 1 130px"><label for="f-tax_label">Tax name (optional)</label><input name="tax_label" id="f-tax_label" value="{{ values.tax_label }}" placeholder="Sales tax"></div>
 <div style="flex:0 1 110px"><label for="f-tax_rate">Tax %</label><input name="tax_rate" id="f-tax_rate" value="{{ values.tax_rate|plain_rate }}" inputmode="decimal"></div>
 {% if costs %}<div style="flex:0 1 150px"><label for="f-tax_expenses">Tax expenses too</label>{{ yes_no('tax_expenses', values.tax_expenses|string == '1', id='f-tax_expenses') }}</div>
 {% else %}<input type="hidden" name="tax_expenses" value="{{ values.tax_expenses or 0 }}">{% endif %}{# so it's right if an expense is added later #}
</div>
{% endmacro %}

{# Move the due date along with the invoice date, until the due date is changed by hand. #}
{% macro due_script(form_id) %}
<script>
(function () {
  var f = document.getElementById('{{ form_id }}'); if (!f) return;
  var on = f.elements.invoice_date, due = f.elements.due_date, touched = false;
  var gap = Date.parse(due.value) - Date.parse(on.value);
  due.addEventListener('input', function () { touched = true; });
  on.addEventListener('input', function () {
    var t = Date.parse(on.value) + gap;
    if (!touched && !isNaN(t)) due.value = new Date(t).toISOString().slice(0, 10);
  });
})();
</script>
{% endmacro %}

{# Needs a table with tick boxes, and an element with the id "ticked" for the total. #}
{% macro tick_script() %}
<script>
// A tick-all box for each table, and a running total to compare with the invoice.
(function () {
  var out = document.getElementById('ticked');
  if (!out) return;
  var alls = Array.from(document.querySelectorAll('.tick-all')), hint = out.textContent;
  var twice = document.getElementById('twice');  // only when choosing what to invoice
  // Billable time and a product for the same task may be charging for the same work twice.
  function warn(on) {
    var sold = on.filter(function (t) { return t.dataset.kind === 'product' && t.dataset.task; }).map(function (t) { return t.dataset.task; });
    var names = on.filter(function (t) { return t.dataset.kind === 'time' && sold.indexOf(t.dataset.task) >= 0; }).map(function (t) { return t.dataset.work; });
    names = names.filter(function (n, i) { return names.indexOf(n) === i; });
    var text = names.length ? 'Check for double billing: this would bill both hours and a product for ' + names.join('; ') +
      '. If they cover the same work, leave one of them off.' : '';
    if (twice.textContent !== text) twice.textContent = text;
    twice.hidden = !text;
  }
  function within(all) { return Array.from(all.closest('table').querySelectorAll('.tick')); }
  function update() {
    var on = Array.from(document.querySelectorAll('.tick:checked')), mins = 0, amount = 0;
    on.forEach(function (t) { mins += Number(t.dataset.minutes); amount += Number(t.dataset.amount); });
    alls.forEach(function (all) {
      var ticks = within(all), n = ticks.filter(function (t) { return t.checked; }).length;
      all.checked = n > 0 && n === ticks.length;
      all.indeterminate = n > 0 && !all.checked;
    });
    if (twice) warn(on.concat(Array.from(twice.parentNode.querySelectorAll('.already'))));
    out.textContent = on.length ? on.length + ' ticked: ' +
      (mins ? Math.floor(mins / 60) + ':' + String(mins % 60).padStart(2, '0') + ', ' : '') +
      amount.toLocaleString('en-US', {style: 'currency', currency: 'USD'}) : hint;
  }
  alls.forEach(function (all) {
    all.addEventListener('change', function () { within(all).forEach(function (t) { t.checked = all.checked; }); update(); });
  });
  document.querySelectorAll('.tick').forEach(function (t) { t.addEventListener('change', update); });
  update();
})();
</script>
{% endmacro %}""",

"index.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Today - IndiHours{% endblock %}
{% block news %}{% if timer %}{{ 'On a break' if timer.paused_at else 'Timer running' }}: {{ work_name(timer.project_name, timer.task_name) }}. {% endif %}{% endblock %}
{% block content %}
<div class="hello"><h1 id="hello" tabindex="-1">{{ greeting }}</h1><p>{{ today_name }}{% if recent %}. {% if totals.today %}{{ totals.today|hm }} logged so far today.{% else %}Nothing logged yet today, so it's a fresh start.{% endif %}{% endif %}</p></div>
{% if welcome %}
<section class="card" aria-labelledby="data-title">
 <h2 id="data-title">Your data stays with you</h2>
 {{ m.about_data() }}
 <form method="post" action="{{ url_for('welcome_done') }}"><button class="ghost">Got it</button> <span class="small muted">You can read this again in Settings, under About.</span></form>
</section>
{% endif %}
{% if steps %}
<div class="card">
 <h2>Welcome to IndiHours. Let's get you set up.</h2>
 <ol class="steps">
  {% set next = steps|rejectattr('done')|rejectattr('optional')|first %}
  {% for step in steps %}
  <li class="{{ 'done' if step.done }}"><span class="mark" aria-hidden="true">{{ '✓' if step.done else loop.index }}</span>
   <div class="what"><b>{{ step.title }}</b>{% if step.done %}<span class="sr"> (done)</span>{% endif %}<div class="small muted">{{ step.why }}</div></div>
   {% if step.link and not step.done %}<a class="btn {{ '' if step is sameas next else 'ghost' }}" href="{{ step.link }}">{{ step.action }}</a>{% endif %}</li>
  {% endfor %}
 </ol>
</div>
{% elif not projects and not timer %}
<div class="card empty"><p><b>All your projects are archived.</b></p><p>Add a project, or make one active again, on the <a href="{{ url_for('projects') }}">Clients &amp; projects</a> page.</p></div>
{% endif %}
{% if projects or timer %}
<div class="grid">
 <section class="timer" aria-labelledby="timer-title">
  {% if timer %}
   <h2 id="timer-title" tabindex="-1"><span class="sr">{{ 'On a break:' if timer.paused_at else 'Timer running:' }}</span> {{ work_name(timer.project_name, timer.task_name) }} <span class="small muted">{{ timer.client_name }}</span></h2>
   {% if timer.paused_at %}<p class="break"><span class="cup" aria-hidden="true">☕</span> On a break since {{ timer.paused_at|clock }}{% if timer.paused_at[:10] != today %}, {{ timer.paused_at[:10]|nicedate }}{% endif %}</p>{% endif %}
   <div class="clock {{ 'muted' if timer.paused_at }}" id="clock" role="timer" data-elapsed="{{ elapsed }}" {% if timer.paused_at %}data-paused{% endif %}>{{ '%d:%02d:%02d'|format(elapsed // 3600, elapsed // 60 % 60, elapsed % 60) }}</div>
   <form method="post" action="{{ url_for('timer_stop') }}" id="stop-form">
    <div class="row"><div><label for="timer-notes">Notes (optional)</label><input name="notes" id="timer-notes" value="{{ timer.notes }}"></div></div>
   </form>
   {# Every button sends the notes, so pausing doesn't lose what was typed. #}
   <div class="buttons">
    {% if timer.paused_at %}<button class="go" form="stop-form" formaction="{{ url_for('timer_resume') }}"><span aria-hidden="true">▶</span> Resume</button>
    <button class="calm" form="stop-form">Stop and save</button>
    {% else %}<button class="go" form="stop-form">Stop and save</button>
    <button class="calm" form="stop-form" formaction="{{ url_for('timer_pause') }}"><span class="cup" aria-hidden="true">☕</span> Pause</button>{% endif %}
    <form class="inline" method="post" action="{{ url_for('timer_discard') }}" onsubmit="return confirm('Discard this timer without saving?');">
     <button class="quiet">Discard</button></form></div>
   <p class="small muted">Started {{ timer.started_at[:10]|nicedate }} at {{ timer.started_at|clock }}{% if timer.break_seconds >= 30 %}, with {{ (timer.break_seconds / 60)|round|int }} min of breaks so far{% endif %}. {% if timer.paused_at %}Breaks aren't counted. Resume whenever you're ready.{% else %}It keeps running if you close the browser or restart the app.{% endif %}</p>
  {% else %}
   <h2 id="timer-title">What are you working on?</h2>
   <div class="clock muted" aria-hidden="true">0:00:00</div>
   <form method="post" action="{{ url_for('timer_start') }}">
    <div class="row"><div><label for="timer-project">Project</label>{{ m.project_select(projects, id='timer-project') }}</div></div>
    {{ m.task_select(tasks, 'timer-task') }}
    <div class="row"><div><label for="timer-notes">Notes (optional)</label><input name="notes" id="timer-notes"></div></div>
    <button class="go">Start timer</button>
   </form>
  {% endif %}
  <div class="stats">
   <div><span class="muted small">Today</span><b>{{ totals.today|hm }}</b></div>
   <div><span class="muted small">This week, since Monday</span><b>{{ totals.week|hm }}</b></div>
  </div>
 </section>
 <section class="card" aria-labelledby="manual-title">
  <h2 id="manual-title">Add time you've already worked</h2>
  <form method="post" action="{{ url_for('entry_new') }}" class="span-form" data-keep>
   <div class="row">
    <div style="flex:2 1 200px"><label for="new-project">Project</label>{{ m.project_select(projects, rate_target='new-rate', id='new-project') }}</div>
    <div style="flex:1 1 90px"><label for="new-rate">Rate ($/hr)</label><input name="rate" id="new-rate" inputmode="decimal" required></div>
    <div style="flex:1 1 80px"><label for="new-billable">Billable</label>{{ m.yes_no('billable', 1, id='new-billable') }}</div>
   </div>
   {{ m.task_select(tasks, 'new-task', rate_target='new-rate') }}
   {{ m.span_fields(today, prefix='new') }}
   <div class="row"><div><label for="new-notes">Notes (optional)</label><input name="notes" id="new-notes"></div></div>
   <button>Add entry</button>
  </form>
 </section>
</div>
{% endif %}
{% if recent or not steps %}
<section class="card" aria-labelledby="recent-title">
 <h2 id="recent-title">Recent entries</h2>
 {{ m.entry_table(recent, empty="Time you log will show up here.") }}
</section>
{% endif %}
{% endblock %}
{% block scripts %}
<script>
(function () {
  var el = document.getElementById('clock'); if (!el) return;
  var t0 = Date.now() - parseInt(el.dataset.elapsed, 10) * 1000;
  function tick() {
    var s = Math.max(0, Math.floor((Date.now() - t0) / 1000));
    var h = Math.floor(s / 3600), mi = Math.floor(s % 3600 / 60), se = s % 60;
    el.textContent = h + ':' + String(mi).padStart(2, '0') + ':' + String(se).padStart(2, '0');
  }
  if (el.dataset.paused !== undefined) return;  // on a break: the clock stands still
  tick(); setInterval(tick, 1000);
})();
</script>
{% endblock %}""",

"entries.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Entries{% endblock %}
{% block content %}
<div class="head"><h1>Entries</h1><a class="btn" href="{{ url_for('invoice_new') }}">New invoice</a></div>
{{ m.entry_tabs('time') }}
<form class="row" method="get" aria-label="Choose which entries to show">
 <div style="flex:0 1 200px"><label for="show-month">Month (blank for all)</label><input type="month" name="month" id="show-month" value="{{ '' if month == 'all' else month }}"></div>
 <div style="flex:0 1 220px"><label for="show-client">Client</label>
  <select name="client_id" id="show-client"><option value="">All clients</option>{% for c in clients %}<option value="{{ c.id }}" {% if c.id == client_id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}</select></div>
 <div style="flex:0 1 160px"><label for="show-status">Status</label>
  <select name="status" id="show-status"><option value="">All</option>{% for key, st in statuses.items() %}<option value="{{ key }}" {% if key == status %}selected{% endif %}>{{ st[0] }}</option>{% endfor %}</select></div>
 <div class="buttons" style="flex:0 0 auto"><button>Show</button> <a class="btn ghost" href="{{ url_for('entries', month='all') }}">All entries</a></div>
</form>
<div class="card">
 {% if rows %}
 <div class="stats">
  <div><span class="muted small">Time</span><b>{{ total_min|hm }}</b><span class="muted small">{{ total_min|hours }} hours</span></div>
  <div><span class="muted small">Amount</span><b>{{ total_amt|money }}</b></div>
  <div><span class="muted small">Entries</span><b>{{ rows|length }}</b></div>
 </div>
 <form method="post" action="{{ url_for('entries_invoiced') }}" id="mark-form" class="bar" autocomplete="off">
  <div class="small" style="flex-basis:100%">Invoices you create in IndiHours mark their time as invoiced for you. Use these buttons only if you invoice in another program.</div>
  <button class="ghost" name="action" value="mark">Mark as invoiced</button> on
  <input type="date" name="invoiced_on" value="{{ today }}" aria-label="Invoice date">
  <button class="ghost" name="action" value="unmark">Mark as not invoiced</button>
  <span class="small muted" id="ticked" aria-live="polite">Tick entries to mark them. Invoiced entries are locked.</span>
 </form>
 {% endif %}
 {{ m.entry_table(rows, mark_form='mark-form', empty="No entries here. Try another month or client, or log some time on the Today page.") }}
</div>
{% endblock %}
{% block scripts %}
{{ m.tick_script() }}
{% endblock %}""",

"entry_edit.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Edit entry{% endblock %}
{% block content %}
<h1>Edit entry</h1>
<div class="card narrow">
 <form method="post" class="span-form" data-keep>
  <div class="row">
   <div style="flex-basis:220px"><label for="edit-project">Project</label>{{ m.project_select(projects, id='edit-project', selected=entry.project_id, rate_target='edit-rate') }}</div>
   <div style="flex-basis:90px"><label for="edit-rate">Rate ($/hr)</label><input name="rate" id="edit-rate" value="{{ '%.2f'|format(entry.rate) }}" required></div>
   <div style="flex:0 1 90px"><label for="edit-billable">Billable</label>{{ m.yes_no('billable', entry.billable, id='edit-billable') }}</div>
  </div>
  {{ m.task_select(tasks, 'edit-task', selected=entry.task_id, rate_target='edit-rate') }}
  {% if entry.started_at and entry.ended_at %}
   {{ m.span_fields(entry.entry_date, entry.started_at[11:16], entry.ended_at[:10], entry.ended_at[11:16], entry.minutes|hm, rest=entry.break_minutes) }}
  {% else %}
   {{ m.span_fields(entry.entry_date, minutes=entry.minutes|hm) }}
  {% endif %}
  <div class="row"><div><label for="edit-notes">Notes (optional)</label><input name="notes" id="edit-notes" value="{{ entry.notes }}"></div></div>
  <button>Save</button> <a class="btn ghost" href="{{ back }}">Cancel</a>
 </form>
 <p class="small muted">Changing the project or task fills in its rate and billable setting. Change them afterward to override them.</p>
</div>
{% endblock %}""",

"products.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Products and services{% endblock %}
{% block content %}
<div class="head"><h1>Entries</h1><a class="btn" href="{{ url_for('invoice_new') }}">New invoice</a></div>
{{ m.entry_tabs('products') }}
<div class="card">
 <h2>Add a product or service</h2>
 {% if targets %}
 <form method="post" action="{{ url_for('product_new') }}" data-keep>
  {{ m.product_fields(targets, tasks, {'product_date': today, 'quantity': 1}) }}
  <button>Add product</button>
 </form>
 <p class="small muted" style="margin-bottom:0">For work you charge by the piece instead of by the hour, such as a finished report. If you also track your hours on it, make that time non-billable so your client isn't charged twice.</p>
 {% else %}<p class="muted">Add a client first, on the <a href="{{ url_for('projects') }}">Clients &amp; projects</a> page.</p>{% endif %}
</div>
<form class="row" method="get" aria-label="Choose which products to show">
 <div style="flex:0 1 200px"><label for="show-month">Month (blank for all)</label><input type="month" name="month" id="show-month" value="{{ '' if month == 'all' else month }}"></div>
 <div style="flex:0 1 220px"><label for="show-client">Client</label>
  <select name="client_id" id="show-client"><option value="">All clients</option>{% for c in clients %}<option value="{{ c.id }}" {% if c.id == client_id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}</select></div>
 <div style="flex:0 1 160px"><label for="show-status">Status</label>
  <select name="status" id="show-status"><option value="">All</option>{% for key, st in statuses.items() %}<option value="{{ key }}" {% if key == status %}selected{% endif %}>{{ st[0] }}</option>{% endfor %}</select></div>
 <div class="buttons" style="flex:0 0 auto"><button>Show</button> <a class="btn ghost" href="{{ url_for('products', month='all') }}">All products</a></div>
</form>
<div class="card">
 {% if rows %}
 <div class="stats">
  <div><span class="muted small">Total</span><b>{{ total|money }}</b></div>
  <div><span class="muted small">Products</span><b>{{ rows|length }}</b></div>
 </div>
 <form method="post" action="{{ url_for('products_invoiced') }}" id="mark-form" class="bar" autocomplete="off">
  <div class="small" style="flex-basis:100%">Invoices you create in IndiHours mark their products as invoiced for you. Use these buttons only if you invoice in another program.</div>
  <button class="ghost" name="action" value="mark">Mark as invoiced</button> on
  <input type="date" name="invoiced_on" value="{{ today }}" aria-label="Invoice date">
  <button class="ghost" name="action" value="unmark">Mark as not invoiced</button>
  <span class="small muted" id="ticked" aria-live="polite">Tick products to mark them. Invoiced products are locked.</span>
 </form>
 {% endif %}
 {{ m.product_table(rows, 'mark-form', empty="No products or services here. Add one above, or try another month or client.") }}
</div>
{% endblock %}
{% block scripts %}
{{ m.tick_script() }}
{% if targets %}{{ m.product_script() }}{% endif %}
{% endblock %}""",

"product_edit.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Edit product{% endblock %}
{% block content %}
<h1>Edit product or service</h1>
<div class="card narrow">
 <form method="post" data-keep>
  {{ m.product_fields(targets, tasks, product) }}
  <button>Save</button> <a class="btn ghost" href="{{ back }}">Cancel</a>
 </form>
</div>
{% endblock %}
{% block scripts %}
{{ m.product_script() }}
{% endblock %}""",

"expenses.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Expenses{% endblock %}
{% block content %}
<h1>Expenses</h1>
<div class="card">
 <h2>Add an expense</h2>
 <form method="post" action="{{ url_for('expense_new') }}" data-keep>
  {{ m.expense_fields(targets, categories, {'expense_date': today, 'billable': 1}, category_rows) }}
  <button>Add expense</button>
  <span class="small muted" style="margin-left:.6rem">Billable starts as the project's own setting. Billable expenses can go on the client's next invoice. General costs are for your own records.</span>
 </form>
</div>
<form class="row" method="get" aria-label="Choose which expenses to show">
 <div style="flex:0 1 200px"><label for="show-month">Month (blank for all)</label><input type="month" name="month" id="show-month" value="{{ '' if month == 'all' else month }}"></div>
 <div style="flex:0 1 200px"><label for="show-client_id">Client</label>
  <select name="client_id" id="show-client_id"><option value="">All</option><option value="0" {% if client_id == 0 %}selected{% endif %}>General costs</option>{% for c in clients %}<option value="{{ c.id }}" {% if c.id == client_id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}</select></div>
 <div style="flex:0 1 170px"><label for="show-category_id">Category</label>
  <select name="category_id" id="show-category_id"><option value="">All</option>{% for g in all_categories %}<option value="{{ g.id }}" {% if g.id == category_id %}selected{% endif %}>{{ g.name }}</option>{% endfor %}<option value="0" {% if category_id == 0 %}selected{% endif %}>No category</option></select></div>
 <div style="flex:0 1 160px"><label for="show-status">Status</label>
  <select name="status" id="show-status"><option value="">All</option>{% for key, st in statuses.items() %}<option value="{{ key }}" {% if key == status %}selected{% endif %}>{{ st[0] }}</option>{% endfor %}</select></div>
 <div class="buttons" style="flex:0 0 auto"><button>Show</button> <a class="btn ghost" href="{{ url_for('expenses', month='all') }}">All expenses</a></div>
</form>
<div class="card">
 {% if rows %}
 <div class="stats">
  <div><span class="muted small">Total</span><b>{{ total|money }}</b></div>
  <div><span class="muted small">Expenses</span><b>{{ rows|length }}</b></div>
 </div>
 <form method="post" action="{{ url_for('expenses_invoiced') }}" id="mark-form" class="bar" autocomplete="off">
  <div class="small" style="flex-basis:100%">Invoices you create in IndiHours mark their expenses as invoiced for you. Use these buttons only if you invoice in another program.</div>
  <button class="ghost" name="action" value="mark">Mark as invoiced</button> on
  <input type="date" name="invoiced_on" value="{{ today }}" aria-label="Invoice date">
  <button class="ghost" name="action" value="unmark">Mark as not invoiced</button>
  <span class="small muted" id="ticked" aria-live="polite">Tick expenses to mark them. Invoiced expenses are locked.</span>
 </form>
 {% endif %}
 {{ m.expense_table(rows, 'mark-form', empty="No expenses here. Add one above, or try another month or client.") }}
</div>
{% endblock %}
{% block scripts %}
{{ m.expense_script() }}
{{ m.tick_script() }}
{% endblock %}""",

"expense_edit.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Edit expense{% endblock %}
{% block content %}
<h1>Edit expense</h1>
<div class="card narrow">
 <form method="post" data-keep>
  {{ m.expense_fields(targets, categories, expense, category_rows) }}
  <button>Save</button> <a class="btn ghost" href="{{ back }}">Cancel</a>
 </form>
</div>
{% endblock %}
{% block scripts %}
{{ m.expense_script() }}
{% endblock %}""",

"projects.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Clients and projects{% endblock %}
{% block content %}
<h1>Clients &amp; projects</h1>
<div class="grid">
 <div class="card"><h2>Add a client</h2>
  <form method="post" action="{{ url_for('client_new') }}" data-keep>
   <div class="row"><div><label for="client-name">Client name</label><input name="name" id="client-name" autocomplete="off" required></div></div>
   <details class="more"><summary>Billing address, email and tax for invoices (optional)</summary>
    {{ m.billing_fields({}, business) }}</details>
   <button>Add client</button>
  </form>
  <p class="small muted" style="margin-bottom:0">You can add or change these later with the client's Edit link.</p></div>
 <div class="card"><h2>Add a project</h2>
  {% if active_clients %}
  <form method="post" action="{{ url_for('project_new') }}" data-keep>
   <div class="row">
    <div><label for="f-client_id">Client</label><select name="client_id" id="f-client_id" required>{% for c in active_clients %}<option value="{{ c.id }}">{{ c.name }}</option>{% endfor %}</select></div>
    <div><label for="f-name">Project name</label><input name="name" id="f-name" required autocomplete="off"></div>
    <div style="flex-basis:110px"><label for="f-default_rate">Default rate ($/hr)</label><input name="default_rate" id="f-default_rate" required></div>
    <div style="flex:0 1 160px"><label for="f-default_billable">Billable by default</label>{{ m.yes_no('default_billable', 1, id='f-default_billable') }}</div>
   </div>
   <button>Add project</button>
  </form>
  <p class="small muted" style="margin-bottom:0">If a project has separate tasks or deliverables, add them after this with the project's Edit link.</p>
  {% else %}<p class="muted">Add a client first.</p>{% endif %}
 </div>
</div>
<div class="card">
 <div class="scroll" role="region" aria-label="Clients and projects" tabindex="0"><table>
  <tr><th scope="col">Client / project</th><th scope="col" class="num">Default rate</th><th scope="col">Billable</th><th scope="col" class="num">Entries</th><th scope="col"><span class="sr">Actions</span></th></tr>
  {% for c in clients %}
   <tr class="client"><td class="{{ '' if c.active else 'archived' }}">{{ c.name }}{% if not c.active %} (archived){% endif %}</td><td></td><td></td><td></td>
    <td><a href="{{ url_for('client_edit', client_id=c.id) }}" aria-label="Edit {{ c.name }}">Edit</a></td></tr>
   {% for p in by_client[c.id] %}
   <tr><td style="padding-left:1.6rem" class="{{ '' if p.active else 'archived' }}">{{ p.name }}{% if not p.active %} (archived){% endif %}{% if tasks[p.id] %}<div class="small muted">Tasks: {{ tasks[p.id]|map(attribute='name')|join(', ') }}</div>{% endif %}</td>
    <td class="num">{{ p.default_rate|money }}</td><td>{{ 'Yes' if p.default_billable else 'No' }}</td><td class="num">{{ p.n_entries }}</td>
    <td><a href="{{ url_for('project_edit', project_id=p.id) }}" aria-label="Edit {{ p.name }}, {{ c.name }}">Edit</a></td></tr>
   {% else %}<tr><td style="padding-left:1.6rem" class="muted" colspan="5">No projects yet.</td></tr>{% endfor %}
  {% else %}<tr><td colspan="5" class="muted">No clients yet. Add your first one above, and its projects will be listed here.</td></tr>{% endfor %}
 </table></div>
</div>
{% endblock %}""",

"client_edit.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Edit client{% endblock %}
{% block content %}
<h1>Edit client</h1>
<div class="card narrow">
 <form method="post" data-keep>
  <div class="row"><div><label for="f-name">Client name</label><input name="name" id="f-name" value="{{ client.name }}" autocomplete="off" required></div></div>
  <h2 style="margin-top:1.2rem">Billing details for invoices (optional)</h2>
  {{ m.billing_fields(client, business) }}
  <div class="row"><div><label style="display:flex;gap:.5rem;align-items:center"><input type="checkbox" name="active" value="1" {% if client.active %}checked{% endif %}> Active (uncheck to archive and hide its projects from pickers)</label></div></div>
  <button>Save</button> <a class="btn ghost" href="{{ url_for('projects') }}">Cancel</a>
 </form>
 {% if not in_use %}
 <form method="post" action="{{ url_for('client_delete', client_id=client.id) }}" onsubmit="return confirm('Delete this client?');" style="margin-top:1rem">
  <button class="danger">Delete client</button></form>
 {% else %}<p class="small muted">Clients with projects, expenses or products can be archived but not deleted.</p>{% endif %}
</div>
{% endblock %}""",

"project_edit.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Edit project{% endblock %}
{% block content %}
<h1>Edit project</h1>
<div class="card narrow">
 <form method="post">
  <div class="row">
   <div><label for="f-client_id">Client</label><select name="client_id" id="f-client_id" required>{% for c in clients %}<option value="{{ c.id }}" {% if c.id == project.client_id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}</select></div>
   <div><label for="f-name">Project name</label><input name="name" id="f-name" value="{{ project.name }}" autocomplete="off" required></div>
  </div>
  <div class="row"><div style="flex:0 1 160px"><label for="f-default_rate">Default rate ($/hr)</label><input name="default_rate" id="f-default_rate" value="{{ '%.2f'|format(project.default_rate) }}" required></div>
   <div style="flex:0 1 160px"><label for="f-default_billable">Billable by default</label>{{ m.yes_no('default_billable', project.default_billable, id='f-default_billable') }}</div></div>
  <div class="row"><div><label style="display:flex;gap:.5rem;align-items:center"><input type="checkbox" name="active" value="1" {% if project.active %}checked{% endif %}> Active (uncheck to archive)</label></div></div>
  <button>Save</button> <a class="btn ghost" href="{{ url_for('projects') }}">Cancel</a>
 </form>
 <p class="small muted">New defaults apply to entries you add from now on. The {{ n_entries }} existing entries keep their own rate and billable setting.</p>
 {% if n_invoiced %}<p class="small muted">This project has work or expenses on an invoice, so it can't be moved to another client.</p>{% endif %}
 {% if not in_use %}
 <form method="post" action="{{ url_for('project_delete', project_id=project.id) }}" onsubmit="return confirm('Delete this project{% if tasks %} and its tasks{% endif %}?');">
  <button class="danger">Delete project</button></form>
 {% endif %}
</div>
{% macro task_billable(value, id=None, label=None, form=None) %}
<select name="billable" {% if form %}form="{{ form }}"{% endif %} {% if id %}id="{{ id }}"{% endif %} {% if label %}aria-label="{{ label }}"{% endif %}><option value="">Same as project</option><option value="1" {% if value == 1 %}selected{% endif %}>Yes</option><option value="0" {% if value == 0 %}selected{% endif %}>No</option></select>
{% endmacro %}
<section class="card" id="tasks" aria-labelledby="tasks-title">
 <h2 id="tasks-title">Tasks (optional)</h2>
 <p class="muted">Split this project into tasks or deliverables, such as the ones in your contract. You can then log time to each, and invoices have a line for each. For a fixed-price task, set Billable to No, and its hours are tracked but never charged.</p>
 <form method="post" action="{{ url_for('task_new', project_id=project.id) }}" class="row">
  <div style="flex:2 1 220px"><label for="new-name">New task</label><input name="name" id="new-name" autocomplete="off" required></div>
  <div style="flex:0 1 210px"><label for="new-rate">Rate, blank for the project's</label><input name="rate" id="new-rate" inputmode="decimal" placeholder="{{ '%.2f'|format(project.default_rate) }}"></div>
  <div style="flex:0 1 170px"><label for="new-billable">Billable</label>{{ task_billable(None, id='new-billable') }}</div>
  <div style="flex:0 0 auto"><button>Add task</button></div>
 </form>
 {% if tasks %}
 <div class="scroll" role="region" aria-label="Tasks table" tabindex="0"><table>
  <tr><th scope="col">Task</th><th scope="col">Rate ($/hr)</th><th scope="col">Billable</th><th scope="col">Active</th><th scope="col"><span class="sr">Actions</span></th></tr>
  {% for t in tasks %}{% set form = 'task-%d'|format(t.id) %}
  <tr><td style="min-width:12rem"><input name="name" value="{{ t.name }}" form="{{ form }}" aria-label="Task name" required></td>
   <td style="min-width:7rem"><input name="rate" value="{% if t.rate is not none %}{{ '%.2f'|format(t.rate) }}{% endif %}" form="{{ form }}" inputmode="decimal" placeholder="{{ '%.2f'|format(project.default_rate) }}" aria-label="Rate for {{ t.name }}, blank for the project's"></td>
   <td style="min-width:10.5rem">{{ task_billable(t.billable, label='Billable, ' ~ t.name, form=form) }}</td>
   <td><input type="checkbox" name="active" value="1" form="{{ form }}" {% if t.active %}checked{% endif %} aria-label="{{ t.name }} is active" style="margin-top:.75rem"></td>
   <td style="white-space:nowrap"><form class="inline" method="post" id="{{ form }}" action="{{ url_for('task_edit', task_id=t.id) }}"><button class="ghost" aria-label="Save {{ t.name }}">Save</button></form>
    {% if not t.in_use %}<form class="inline" method="post" action="{{ url_for('task_delete', task_id=t.id) }}" onsubmit="return confirm('Delete this task?');"><button class="quiet" aria-label="Delete {{ t.name }}">Delete</button></form>{% endif %}</td></tr>
  {% endfor %}
 </table></div>
 <p class="small muted" style="margin-bottom:0">Save each task you change. New rates and settings apply to time you add from now on. To stop using a task, untick Active: it leaves the pickers but stays in reports.</p>
 {% endif %}
</section>
{% endblock %}""",

"settings.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Settings{% endblock %}
{% block content %}
<h1>Settings</h1>
{% if problem %}<div class="flash error"><strong>Your data isn't available.</strong> {{ problem }}</div>{% endif %}
<div class="card narrow">
 <h2>Data folder</h2>
 {% if db_path and not problem %}
 <p>Your time is saved in <code>{{ db_path }}</code>{% if is_default %}, the default folder for this computer{% endif %}.</p>
 {% endif %}
 {% if env_db %}
 <p class="small muted">The file is set by the INDIHOURS_DB environment variable, so it can't be changed here.</p>
 {% else %}
 <form method="post" action="{{ url_for('settings_data_folder') }}">
  <div class="row">
   <div><label for="f-folder">Folder</label><input name="folder" id="f-folder" value="{{ folder }}" placeholder="Paste a folder path" required></div>
   <div style="flex:0 0 auto"><button>Use this folder</button></div>
  </div>
 </form>
 <p class="small muted">If the new folder already has an IndiHours database, IndiHours switches to it.
  Otherwise it copies your current data there. The old file is never deleted.</p>
 {% if not is_default %}
 <form method="post" action="{{ url_for('settings_data_folder') }}" class="inline">
  <input type="hidden" name="folder" value="{{ app_dir }}">
  <button class="ghost">Use the default folder</button></form>
 <span class="small muted">({{ app_dir }})</span>
 {% endif %}
 {% endif %}
</div>
{% if business %}
<div class="card narrow" id="backup">
 <h2>Backups</h2>
 <p>{% if last_backup %}Last backup from this computer: {{ last_backup[:10]|nicedate }} at {{ last_backup|clock }}.{% else %}You haven't made a backup from this computer yet.{% endif %}</p>
 <form method="post" action="{{ url_for('settings_backup') }}" data-keep>
  <div class="row">
   <div><label for="f-backup">Save backups in</label><input name="folder" id="f-backup" value="{{ backup_dir }}" aria-describedby="backup-help" required></div>
   <div style="flex:0 0 auto"><button>Back up now</button></div>
  </div>
 </form>
 <p class="small muted" id="backup-help">Each backup is a dated copy of everything in IndiHours. The safest place is off this computer, such as a USB drive or a synced folder. IndiHours never deletes old backups.</p>
 <details class="more" style="margin:0"><summary>How to use a backup</summary>
  <ol class="small">
   <li>Make a new folder and copy the backup into it.</li>
   <li>Rename the copy to <code>indihours.db</code>.</li>
   <li>Paste the new folder's path under Data folder at the top of this page, and click <b>Use this folder</b>.</li>
  </ol>
  <p class="small muted">The data you're using now stays where it is, so you can switch back.</p></details>
</div>
<div class="card narrow">
 <h2>Your details for invoices</h2>
 <form method="post" action="{{ url_for('settings_business') }}" data-keep>
  <div class="row">
   <div><label for="f-name">Your name or business name</label><input name="name" id="f-name" value="{{ business.name }}"></div>
   <div><label for="f-email">Email</label><input name="email" id="f-email" value="{{ business.email }}"></div>
   <div style="flex:0 1 130px"><label for="f-due_days">Days until due</label><input type="number" name="due_days" id="f-due_days" min="0" max="365" value="{{ business.due_days }}" required></div>
  </div>
  <div class="row">
   <div><label for="f-address">Address</label><textarea name="address" id="f-address" rows="4">{{ business.address }}</textarea></div>
  </div>
  <fieldset id="tax"><legend>Default tax (leave blank if you don't charge tax)</legend>
   <div class="row">
    <div style="flex:1 1 180px"><label for="f-tax_label">Tax name</label><input name="tax_label" id="f-tax_label" value="{{ business.tax_label }}" placeholder="Sales tax"></div>
    <div style="flex:0 1 110px"><label for="f-tax_rate">Tax %</label><input name="tax_rate" id="f-tax_rate" value="{{ business.tax_rate|plain_rate }}" inputmode="decimal"></div>
    <div style="flex:0 1 160px"><label for="f-tax_expenses">Tax expenses too</label>{{ m.yes_no('tax_expenses', business.tax_expenses, id='f-tax_expenses') }}</div>
   </div>
   <p class="small muted">New invoices start with this tax, and you can change it on each one. For a client who pays another rate or no tax, edit them on <a href="{{ url_for('projects') }}">Clients &amp; projects</a>.</p>
  </fieldset>
  <button>Save details</button>
 </form>
 <p class="small muted">Saved with your data. Drafts show your current name, address and email. A new due time or tax applies only to invoices you start from now on.</p>
</div>
<div class="card narrow" id="pay">
 <h2>Ways to pay you</h2>
 <p class="small">Add each way your clients can pay, such as a bank transfer, Venmo or Stripe. On each invoice, you choose which ones to show.</p>
 {% if payments %}<ul class="editable">{% for p in payments %}
  <li><div class="view"><div><b>{{ p.name }}</b>{% if p.details %}<div class="small pre">{{ p.details }}</div>{% endif %}{% if p.link %}<div class="small">{{ m.pay_link(p.link) }}</div>{% endif %}</div>
    <span><button type="button" class="quiet start-edit" aria-label="Edit {{ p.name }}">Edit</button>
    <form class="inline" method="post" action="{{ url_for('payment_delete', option_id=p.id) }}" onsubmit="return confirm('Delete this way to pay? Invoices that already show it keep it.');"><button class="quiet" aria-label="Delete {{ p.name }}">Delete</button></form></span></div>
   <form class="change" method="post" action="{{ url_for('payment_edit', option_id=p.id) }}" data-keep hidden>
    {{ m.payment_fields(p, 'pay-' ~ p.id) }}
    <div class="buttons"><button aria-label="Save {{ p.name }}">Save</button> <button type="button" class="ghost cancel-edit">Cancel</button></div></form></li>
 {% endfor %}</ul>{% endif %}
 <details class="more" style="margin:0" {% if not payments %}open{% endif %}><summary>Add a way to pay</summary>
  <form method="post" action="{{ url_for('payment_new') }}" data-keep>
   {{ m.payment_fields({}, 'pay-new') }}
   <button>Add</button>
  </form></details>
</div>
{% endif %}
<div class="card narrow">
 <h2>Using IndiHours on two computers</h2>
 <p class="small">Choose a folder that a sync service such as OneDrive, Dropbox, or iCloud Drive keeps on both computers.
  Do it on the computer that has your data first, so the data is copied there. Then choose the same folder on the
  other computer once it has synced.</p>
 <p class="small">Use one computer at a time, and let the sync finish before switching. If both computers change the
  data before syncing, the sync service makes a second copy of the file, and IndiHours shows a warning
  on every page until you deal with it.</p>
</div>
<div class="card narrow">
 <h2>About</h2>
 <p class="small">IndiHours {{ version }}</p>
 <p>Found a problem or have an idea? <a href="https://tally.so/r/Z9lYyz" target="_blank" rel="noopener noreferrer">Send feedback</a></p>
 <p class="small">It opens a form on tally.so. Nothing from IndiHours is sent with it, so please mention the version above.</p>
 <h3>Your data stays with you</h3>
 {{ m.about_data() }}
 <p class="small">IndiHours is free software under the <a href="https://www.gnu.org/licenses/gpl-3.0.html" target="_blank" rel="noopener noreferrer">GNU General Public License, version 3</a>. You can use, share and change it under those terms. It comes with no warranty. The source code is on <a href="https://github.com/IndiHours/indihours" target="_blank" rel="noopener noreferrer">GitHub</a>.</p>
</div>
{% endblock %}""",

"invoices.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Invoices{% endblock %}
{% block content %}
<div class="head"><h1>Invoices</h1><div class="buttons">{% if any_drafts %}<a class="btn ghost" href="{{ url_for('invoice_drafts') }}">Add to a draft invoice</a> {% endif %}<a class="btn" href="{{ url_for('invoice_new') }}">New invoice</a></div></div>
<div class="card">
 {% if rows %}
 <div class="stats" style="margin-bottom:1rem">
  {% if any_drafts %}<div><span class="muted small">Drafts</span><b>{{ drafts|money }}</b></div>{% endif %}
  <div><span class="muted small">Outstanding</span><b>{{ outstanding|money }}</b></div>
  <div><span class="muted small">Overdue</span><b class="{{ 'overdue' if overdue }}">{{ overdue|money }}</b></div>
 </div>
 {% endif %}
 <div class="scroll" role="region" aria-label="Invoices" tabindex="0"><table>
  <tr><th scope="col">Number</th><th scope="col">Client</th><th scope="col">Date</th><th scope="col">Due</th><th scope="col">Status</th><th scope="col" class="num">Total</th></tr>
  {% for i in rows %}
  <tr><td><a href="{{ url_for('invoice_view', invoice_id=i.id) }}">{{ i.number }}</a></td><td>{{ i.client_name }}</td>
   <td>{{ i.invoice_date|nicedate }}</td><td>{% if i.due_date %}{{ i.due_date|nicedate }}{% endif %}</td>
   <td>{{ m.invoice_status(i, i.status) }}</td>
   <td class="num">{{ i.total|money }}</td></tr>
  {% else %}<tr><td colspan="6" class="muted">No invoices yet. When you're ready to bill for your time, choose New invoice.</td></tr>{% endfor %}
 </table></div>
</div>
{% endblock %}""",

"invoice_new.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}New invoice{% endblock %}
{% block content %}
<h1>New invoice</h1>
{% if not business.name %}<div class="flash">Your name isn't set yet, so it won't appear on the invoice. Add it in <a href="{{ url_for('settings') }}">Settings</a> first.</div>{% endif %}
{% if not client %}
<div class="card">
 <h2>Not invoiced yet</h2>
 <div class="scroll" role="region" aria-label="Clients with work or expenses to invoice" tabindex="0"><table>
  <tr><th scope="col">Client</th><th scope="col" class="num">Billable time</th><th scope="col" class="num">Amount</th><th scope="col" class="num">Products</th><th scope="col" class="num">Expenses</th><th scope="col"><span class="sr">Actions</span></th></tr>
  {% for c in waiting %}
  <tr><td>{{ c.name }}</td><td class="num">{{ c.minutes|hm }}</td><td class="num">{{ c.amount|money }}</td><td class="num">{{ c.products|money }}</td><td class="num">{{ c.expenses|money }}</td>
   <td class="num"><a href="{{ url_for('invoice_new', client_id=c.id) }}" aria-label="Choose {{ c.name }}">Choose</a></td></tr>
  {% else %}<tr><td colspan="6" class="muted">You're all caught up. All billable work and expenses are invoiced.</td></tr>{% endfor %}
 </table></div>
</div>
{% else %}
<form class="row" method="get">
 <div style="flex:0 1 220px"><label for="show-client_id">Client</label>
  <select name="client_id" id="show-client_id">{% for c in waiting %}<option value="{{ c.id }}" {% if c.id == client.id %}selected{% endif %}>{{ c.name }}</option>{% endfor %}
   {% if client.id not in waiting|map(attribute='id') %}<option value="{{ client.id }}" selected>{{ client.name }}</option>{% endif %}</select></div>
 <div style="flex:0 1 170px"><label for="show-start">From (blank for all)</label><input type="date" name="start" id="show-start" value="{{ start }}"></div>
 <div style="flex:0 1 170px"><label for="show-end">To (blank for all)</label><input type="date" name="end" id="show-end" value="{{ end }}"></div>
 <div style="flex:0 0 auto"><button class="ghost">Show</button></div>
</form>
{% if drafts and (rows or costs or goods) %}<div class="flash">{{ client.name }} already has {% if drafts|length == 1 %}a draft invoice{% else %}draft invoices{% endif %}. To add to {% if drafts|length == 1 %}it{% else %}one{% endif %} instead, choose {% for d in drafts %}{% if not loop.first %}, {% endif %}<a href="{{ url_for('invoice_add', invoice_id=d.id) }}">draft {{ d.number }}</a>{% endfor %}.</div>{% endif %}
{% if rows or costs or goods %}
<form method="post" id="invoice-form" autocomplete="off" action="{{ url_for('invoice_new') }}">
 <input type="hidden" name="client_id" value="{{ client.id }}">
 <input type="hidden" name="start" value="{{ start }}"><input type="hidden" name="end" value="{{ end }}">
 <div class="card">
  <div class="row">
   <div><label for="f-number">Invoice number</label><input name="number" id="f-number" value="{{ values.number }}" required></div>
   <div><label for="f-invoice_date">Invoice date</label><input type="date" name="invoice_date" id="f-invoice_date" value="{{ values.invoice_date }}" required></div>
   <div><label for="f-due_date">Due date (optional)</label><input type="date" name="due_date" id="f-due_date" value="{{ values.due_date }}"></div>
  </div>
  {{ m.layout_fields(values, costs) }}
  <div class="row"><div><label for="f-note">Note on the invoice (optional)</label><input name="note" id="f-note" value="{{ values.note }}"></div></div>
  {% if payments %}<fieldset><legend>Ways to pay shown on the invoice</legend>{{ m.pay_ticks('payment_id', payments, ticked_payments) }}</fieldset>
  {% else %}<p class="small muted">No ways to pay are set up. To show them on invoices, add them in <a href="{{ url_for('settings') }}#pay">Settings</a> first.</p>{% endif %}
  <p class="small muted">Billed to <b>{{ client.billing_name or client.name }}</b>{% if not client.billing_address %}, with no address{% endif %}. <a href="{{ url_for('client_edit', client_id=client.id) }}">Edit billing details</a>{% if client.tax_rate is not none %} Tax for this client is set to {% if client.tax_rate %}{{ client.tax_rate|plain_rate }}%{% else %}No{% endif %}.{% endif %}</p>
  <p id="twice" class="flash error" role="status" hidden></p>
  <button>Create draft</button>
  <span class="small muted" id="ticked" aria-live="polite" style="margin-left:.6rem">Tick what to invoice.</span>
  {% if rows %}<p class="small muted" style="margin-bottom:0">Next, you'll describe the work for each line, with your notes alongside.</p>{% endif %}
 </div>
</form>
{% endif %}
{% if rows or costs or goods %}{{ m.item_cards(rows, goods, costs, ticked, ticked_goods, ticked_costs, dated=start or end) }}{% endif %}
{% if not rows and not costs and not goods %}<div class="card"><p class="muted">{{ client.name }} has no billable work or expenses to invoice in these dates.</p></div>{% endif %}
{% endif %}
{% endblock %}
{% block scripts %}
{{ m.tick_script() }}
{{ m.due_script('invoice-form') }}
{% endblock %}""",

"invoice_drafts.html": """{% extends 'base.html' %}
{% block title %}Add to a draft invoice{% endblock %}
{% block content %}
<h1>Add to a draft invoice</h1>
<div class="card">
 {% if drafts %}
 <div class="scroll" role="region" aria-label="Draft invoices" tabindex="0"><table>
  <tr><th scope="col">Draft</th><th scope="col">Client</th><th scope="col" class="num">Total so far</th><th scope="col"><span class="sr">Actions</span></th></tr>
  {% for d in drafts %}<tr><td>{{ d.number }}</td><td>{{ d.client_name }}</td><td class="num">{{ d.total|money }}</td>
   <td class="num"><a href="{{ url_for('invoice_add', invoice_id=d.id) }}" aria-label="Choose draft {{ d.number }} for {{ d.client_name }}">Choose</a></td></tr>{% endfor %}
 </table></div>
 {% else %}<p class="muted">You have no draft invoices. <a href="{{ url_for('invoice_new') }}">Start a new invoice</a></p>{% endif %}
</div>
{% endblock %}""",

"invoice_add.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Add to draft invoice {{ invoice.number }}{% endblock %}
{% block content %}
<div class="head"><h1>Add to draft invoice {{ invoice.number }}</h1><a class="btn ghost" href="{{ url_for('invoice_product', invoice_id=invoice.id) }}">New product or service</a></div>
<form class="row" method="get" aria-label="Choose which dates to show">
 <div style="flex:0 1 170px"><label for="show-start">From (blank for all)</label><input type="date" name="start" id="show-start" value="{{ start }}"></div>
 <div style="flex:0 1 170px"><label for="show-end">To (blank for all)</label><input type="date" name="end" id="show-end" value="{{ end }}"></div>
 <div style="flex:0 0 auto"><button class="ghost">Show</button></div>
</form>
{% if rows or costs or goods %}
<form method="post" id="invoice-form" autocomplete="off" action="{{ url_for('invoice_add', invoice_id=invoice.id) }}">
 <input type="hidden" name="start" value="{{ start }}"><input type="hidden" name="end" value="{{ end }}">
 <div class="card">
  {% for r in already.entries %}<span class="already" hidden data-kind="time" data-task="{{ r.task_id or '' }}" data-work="{{ work_name(r.project_name, r.task_name) }}"></span>{% endfor %}
  {% for r in already.products %}<span class="already" hidden data-kind="product" data-task="{{ r.task_id or '' }}"></span>{% endfor %}
  <p id="twice" class="flash error" role="status" hidden></p>
  <button>Add to draft</button> <a class="btn ghost" href="{{ url_for('invoice_view', invoice_id=invoice.id) }}">Cancel</a>
  <span class="small muted" id="ticked" aria-live="polite" style="margin-left:.6rem">Tick what to add for {{ invoice.to_name }}.</span>
 </div>
</form>
{{ m.item_cards(rows, goods, costs, ticked, ticked_goods, ticked_costs, dated=start or end, draft=True) }}
{% else %}<div class="card"><p class="muted">{{ invoice.to_name }} has nothing else to invoice{% if start or end %} in these dates{% endif %}. <a href="{{ url_for('invoice_view', invoice_id=invoice.id) }}">Back to the draft</a></p></div>{% endif %}
{% endblock %}
{% block scripts %}
{{ m.tick_script() }}
{% endblock %}""",

"invoice_product.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}New product or service on draft invoice {{ invoice.number }}{% endblock %}
{% block content %}
<h1>New product or service on draft invoice {{ invoice.number }}</h1>
<div class="card narrow">
 <form method="post" data-keep>
  {{ m.product_fields(targets, tasks, product) }}
  <button>Add to draft</button> <a class="btn ghost" href="{{ url_for('invoice_view', invoice_id=invoice.id) }}">Cancel</a>
 </form>
 <p class="small muted" style="margin-bottom:0">It's also saved under Entries, on the Products &amp; services tab. If you tracked hours on the same work, leave them off this invoice so your client isn't charged twice.</p>
</div>
{% endblock %}
{% block scripts %}
{{ m.product_script() }}
{% endblock %}""",

"invoice_send.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Mark invoice {{ invoice.number }} as sent{% endblock %}
{% block content %}
<h1>Mark invoice {{ invoice.number }} as sent</h1>
<div class="card narrow">
 <p>For <b>{{ invoice.to_name }}</b>, total <b>{{ sums.total|money }}</b>. This locks the invoice and everything on it.</p>
 {% if missing %}<div class="flash">The invoice doesn't show {{ missing|join(' or ') }}. You can add details in <a href="{{ url_for('settings') }}">Settings</a> or the <a href="{{ url_for('client_edit', client_id=invoice.client_id) }}">client's billing details</a> first.</div>{% endif %}
 <form method="post" id="send-form">
  <div class="row">
   <div><label for="f-number">Invoice number</label><input name="number" id="f-number" value="{{ values.number }}" required></div>
   <div><label for="f-invoice_date">Invoice date</label><input type="date" name="invoice_date" id="f-invoice_date" value="{{ values.invoice_date }}" required></div>
   <div><label for="f-due_date">Due date (optional)</label><input type="date" name="due_date" id="f-due_date" value="{{ values.due_date }}"></div>
  </div>
  {% if invoice.sent_before %}<p class="small muted">You've sent this invoice before, so it starts with the same dates.</p>
  {% elif values.invoice_date != invoice.invoice_date %}<p class="small muted">The draft was dated {{ invoice.invoice_date|nicedate }}{% if invoice.due_date %} and due {{ invoice.due_date|nicedate }}{% endif %}.</p>{% endif %}
  <button>Mark as sent</button> <a class="btn ghost" href="{{ url_for('invoice_view', invoice_id=invoice.id) }}">Cancel</a>
 </form>
 <p class="small muted" style="margin-bottom:0">IndiHours doesn't send email. Next, save the invoice as a PDF and send it yourself. Until it's paid, you can turn it back into a draft.</p>
</div>
{% endblock %}
{% block scripts %}
{{ m.due_script('send-form') }}
{% endblock %}""",

"invoice.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}{{ 'Draft invoice' if invoice.draft else 'Invoice' }} {{ invoice.number }} - {{ invoice.to_name }}{% endblock %}
{% block content %}
<div class="card noprint">
 <div style="display:flex;gap:.7rem;flex-wrap:wrap;align-items:center">
  {% if invoice.draft %}<a class="btn" href="{{ url_for('invoice_send', invoice_id=invoice.id) }}">Mark as sent</a>
  <a class="btn ghost" href="{{ url_for('invoice_add', invoice_id=invoice.id) }}">Add items</a>
  {% else %}<button type="button" onclick="window.print()">Print or save as PDF</button>{% endif %}
  {% if invoice.draft %}
  <a class="btn ghost" href="{{ url_for('invoice_product', invoice_id=invoice.id) }}">New product or service</a>
  {% if sums['items'] %}<a class="btn ghost" href="{{ url_for('invoice_describe', invoice_id=invoice.id) }}">Edit descriptions</a>{% endif %}
  <a class="btn ghost" href="{{ url_for('invoice_edit', invoice_id=invoice.id) }}">Edit details</a>
  <button type="button" class="ghost" onclick="window.print()">Print draft</button>
  {% else %}
  <form class="inline" method="post" action="{{ url_for('invoice_paid', invoice_id=invoice.id) }}">
  {% if status == 'paid' %}<button class="ghost" name="action" value="undo">Mark as unpaid</button>
  {% else %}<button class="ghost">Mark as paid</button> on <input type="date" name="paid_on" value="{{ today }}" aria-label="Date paid" style="width:auto" required>{% endif %}
  </form>
  {% endif %}
  {% if status not in ('paid', 'draft') %}<form class="inline" method="post" action="{{ url_for('invoice_unsend', invoice_id=invoice.id) }}" onsubmit="return confirm('Turn this back into a draft? Everything on it will be unlocked, and it will use the current names and addresses.');"><button class="ghost">Back to draft</button></form>{% endif %}
  {% if status != 'paid' %}
  <form class="inline" method="post" action="{{ url_for('invoice_delete', invoice_id=invoice.id) }}" onsubmit="return confirm('Delete this {{ 'draft' if invoice.draft else 'invoice' }}? Everything on it can be invoiced again.');"><button class="danger">Delete</button></form>
  {% endif %}
  <span style="margin-left:auto">{{ m.invoice_status(invoice, status) }}</span>
 </div>
 {% if invoice.draft %}<p class="small muted" style="margin-bottom:0">This draft always shows the latest version of the work on it. Nothing is locked until you mark it as sent.</p>
 {% else %}
 <p class="small muted" style="margin-bottom:0">To save a PDF, click <b>Print or save as PDF</b>, then choose <b>Save as PDF</b> as the printer. In Safari, it's in the <b>PDF</b> menu at the bottom of the print window. Turn off <b>Headers and footers</b> there to leave out the web address.</p>
 <p class="small muted" style="margin-bottom:0">{% if status == 'paid' %}This invoice is paid and locked. To change it, mark it as unpaid, then click Back to draft.{% else %}This invoice is locked. To change anything on it, click Back to draft first.{% endif %}</p>{% endif %}
</div>
<div class="card sheet" tabindex="0" role="region" aria-label="Invoice">
 <div class="parties">
  <div><b>{{ invoice.from_name }}</b><div class="pre">{{ invoice.from_address }}</div><div>{{ invoice.from_email }}</div></div>
  <div><h1>{{ 'Draft invoice' if invoice.draft else 'Invoice' }}</h1>
   <table class="meta">
    <tr><td class="muted">Number</td><td class="num">{{ invoice.number }}</td></tr>
    <tr><td class="muted">Date</td><td class="num">{{ invoice.invoice_date|nicedate }}</td></tr>
    {% if invoice.due_date %}<tr><td class="muted">Due</td><td class="num">{{ invoice.due_date|nicedate }}</td></tr>{% endif %}
   </table></div>
 </div>
 <div class="parties">
  <div><div class="small muted">Bill to</div><b>{{ invoice.to_name }}</b><div class="pre">{{ invoice.to_address }}</div><div>{{ invoice.to_email }}</div></div>
 </div>
 {% if sums['items'] %}
 <h2>Time</h2>
 <p class="small muted" style="margin:0 0 .4rem">Work from {{ sums.first|nicedate }}{% if sums.last != sums.first %} to {{ sums.last|nicedate }}{% endif %}</p>
 <table class="items">
  <thead><tr>{% if invoice.show_entries %}<th scope="col">Date</th>{% endif %}<th scope="col" class="what">Product/Service</th><th scope="col">Description</th><th scope="col" class="num">Time (h:mm)</th><th scope="col" class="num">Rate per hour</th><th scope="col" class="num">Amount</th></tr></thead>
  {% for item in sums['items'] %}
  <tr>{% if invoice.show_entries %}<td style="white-space:nowrap">{{ item.entry_date|nicedate }}</td>{% endif %}
   <td>{{ work_name(item.project, item.task) }}</td><td class="text">{{ item.description }}</td>
   <td class="num">{{ item.minutes|hm }}</td><td class="num">{{ item.rate|money }}</td><td class="num">{{ item.amount|money }}</td></tr>
  {% endfor %}
 </table>
 {% endif %}
 {% if sums.goods %}
 <h2>Products &amp; services</h2>
 <table class="items">
  <thead><tr><th scope="col" class="what">Product/Service</th><th scope="col">Description</th><th scope="col" class="num">Quantity</th><th scope="col" class="num">Rate</th><th scope="col" class="num">Amount</th></tr></thead>
  {% for r in sums.goods %}
  <tr><td>{{ r.name }}{% if r.project %}<div class="small muted">{{ work_name(r.project, r.task) }}</div>{% endif %}</td><td class="text">{{ r.description }}</td>
   <td class="num">{{ r.quantity|plain }}</td><td class="num">{{ r.rate|price }}</td><td class="num">{{ r.amount|money }}</td></tr>
  {% endfor %}
 </table>
 {% endif %}
 {% if sums.costs %}
 <h2>Expenses</h2>
 <table>
  <thead><tr><th scope="col" style="width:9rem">Date</th><th scope="col">Expense</th><th scope="col" class="num">Amount</th></tr></thead>
  {% for r in sums.costs %}
  <tr><td style="white-space:nowrap">{{ r.expense_date|nicedate }}</td><td>{{ r.description }}{% if r.project %}<div class="small muted">{{ r.project }}</div>{% endif %}</td><td class="num">{{ r.amount|money }}</td></tr>
  {% endfor %}
 </table>
 {% endif %}
 <table class="sums keep">
  {% if sums.goods or (sums['items'] and sums.costs) %}
  {% if sums['items'] %}<tr><td>Time ({{ sums.minutes|hm }})</td><td class="num">{{ sums.time|money }}</td></tr>{% endif %}
  {% if sums.goods %}<tr><td>Products &amp; services</td><td class="num">{{ sums.products|money }}</td></tr>{% endif %}
  {% if sums.costs %}<tr><td>Expenses</td><td class="num">{{ sums.expenses|money }}</td></tr>{% endif %}
  {% elif sums['items'] %}<tr><td>Total time</td><td class="num">{{ sums.minutes|hm }}</td></tr>{% endif %}
  {% if invoice.tax_rate %}
  <tr><td>Subtotal</td><td class="num">{{ sums.subtotal|money }}</td></tr>
  <tr><td>{{ invoice.tax_label }} ({{ '%.10g'|format(invoice.tax_rate) }}%{{ sums.taxed }})</td><td class="num">{{ sums.tax|money }}</td></tr>
  {% endif %}
  <tr class="total"><td>Total due</td><td class="num">{{ sums.total|money }}</td></tr>
 </table>
 {% if invoice.note %}<p class="pre">{{ invoice.note }}</p>{% endif %}
 {% if payments %}<div class="ways" style="margin-top:1.5rem"><div class="small muted" style="margin:0;break-after:avoid">How to pay</div>
 {% for p in payments %}<div>{% if p.name %}<b>{{ p.name }}</b>{% endif %}{% if p.details %}<div class="pre">{{ p.details }}</div>{% endif %}{% if p.link %}<div>{{ m.pay_link(p.link) }}</div>{% endif %}</div>{% endfor %}</div>{% endif %}
</div>
{% if invoice.draft %}
<div class="card noprint">
 <h2>What's on this draft</h2>
 {% if items.entries or items.products or items.expenses %}
 <div class="scroll" role="region" aria-label="Items on this draft" tabindex="0"><table>
  <tr><th scope="col">Date</th><th scope="col">Item</th><th scope="col" class="num">Time</th><th scope="col" class="num">Amount</th><th scope="col"><span class="sr">Actions</span></th></tr>
  {% macro item(kind, id, day, name, more, time, amount, edit) %}
  <tr><td class="fit">{{ day|nicedate }}</td><td><b>{{ name }}</b>{% if more %}<div class="small muted">{{ more }}</div>{% endif %}</td><td class="num">{{ time }}</td><td class="num">{{ amount|money }}</td>
   <td class="fit small num"><a class="quiet" href="{{ edit }}" aria-label="Edit {{ name }}, {{ day|nicedate }}, {{ amount|money }}">Edit</a>
    <form class="inline" method="post" action="{{ url_for('invoice_remove', invoice_id=invoice.id) }}"><input type="hidden" name="kind" value="{{ kind }}"><input type="hidden" name="item_id" value="{{ id }}"><button class="quiet" aria-label="Remove {{ name }}, {{ day|nicedate }}, {{ amount|money }}">Remove</button></form></td></tr>
  {% endmacro %}
  {% for r in items.entries %}{{ item('entries', r.id, r.entry_date, work_name(r.project_name, r.task_name), r.notes, r.minutes|hm, r.amount, url_for('entry_edit', entry_id=r.id, **{'from': 'draft'})) }}{% endfor %}
  {% for r in items.products %}{{ item('products', r.id, r.product_date, r.name, r.description, '', r.amount, url_for('product_edit', product_id=r.id, **{'from': 'draft'})) }}{% endfor %}
  {% for r in items.expenses %}{{ item('expenses', r.id, r.expense_date, r.description, r.project_name, '', r.amount, url_for('expense_edit', expense_id=r.id, **{'from': 'draft'})) }}{% endfor %}
 </table></div>
 {% else %}<p class="muted">Nothing yet. Choose Add items to put work on this draft.</p>{% endif %}
</div>
{% endif %}
{% endblock %}""",

"invoice_describe.html": """{% extends 'base.html' %}
{% block title %}Describe the work on invoice {{ invoice.number }}{% endblock %}
{% block content %}
<h1>Describe the work on invoice {{ invoice.number }}</h1>
<p class="muted">Sum up the work for {{ invoice.to_name }}. Only the description goes on the invoice. Your notes are here to help you write it. You can leave a box blank, and change the wording later.</p>
<form method="post">
 {% for item in items %}
 <section class="card" aria-labelledby="line-{{ item.id }}">
  <h2 id="line-{{ item.id }}" style="margin-bottom:.2rem">{{ work_name(item.project, item.task) }}</h2>
  <p class="small muted" style="margin:0 0 .8rem">{% if invoice.show_entries %}{{ item.entry_date|nicedate }}, {% endif %}{{ item.minutes|hm }} at {{ item.rate|money }} an hour, {{ item.amount|money }}</p>
  <div class="grid">
   <div><label for="description-{{ item.id }}">Description<span class="sr"> of {{ work_name(item.project, item.task) }}, {{ item.minutes|hm }} at {{ item.rate|money }}</span></label><textarea name="description-{{ item.id }}" id="description-{{ item.id }}" rows="6">{{ item.description }}</textarea></div>
   <div><div class="small muted">Your notes</div>
    {% set noted = item.entries|selectattr('notes')|list %}
    {% if noted %}<ul class="notes">{% for e in noted %}<li><span class="small muted">{{ e.entry_date|nicedate }}, {{ e.minutes|hm }}</span><br>{{ e.notes }}</li>{% endfor %}</ul>
    {% else %}<p class="muted" style="margin:.2rem 0">No notes on this time.</p>{% endif %}</div>
  </div>
 </section>
 {% endfor %}
 <button>Save descriptions</button> <a class="btn ghost" href="{{ url_for('invoice_view', invoice_id=invoice.id) }}">Skip for now</a>
</form>
{% endblock %}""",

"invoice_edit.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Edit draft invoice{% endblock %}
{% block content %}
<h1>Edit draft invoice {{ invoice.number }}</h1>
<div class="card narrow">
 <form method="post">
  <div class="row">
   <div><label for="f-number">Invoice number</label><input name="number" id="f-number" value="{{ values.number }}" required></div>
   <div><label for="f-invoice_date">Invoice date</label><input type="date" name="invoice_date" id="f-invoice_date" value="{{ values.invoice_date }}" required></div>
   <div><label for="f-due_date">Due date (optional)</label><input type="date" name="due_date" id="f-due_date" value="{{ values.due_date or '' }}"></div>
  </div>
  {{ m.layout_fields(values, True) }}
  <div class="row"><div><label for="f-note">Note on the invoice (optional)</label><textarea name="note" id="f-note" rows="3">{{ values.note }}</textarea></div></div>
  {% if current or others %}<fieldset><legend>Ways to pay shown on the invoice</legend><input type="hidden" name="payments" value="1">
   {{ m.pay_ticks('kept_payment_id', current, kept) }}{{ m.pay_ticks('payment_id', others, added) }}</fieldset>{% endif %}
  <button>Save</button> <a class="btn ghost" href="{{ url_for('invoice_view', invoice_id=invoice.id) }}">Cancel</a>
 </form>
 <p class="small muted">To change your name and address, go to <a href="{{ url_for('settings') }}">Settings</a>. For the client's, <a href="{{ url_for('client_edit', client_id=invoice.client_id) }}">edit their billing details</a>.</p>
</div>
{% endblock %}""",

"payments.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Payments received{% endblock %}
{% block content %}
<h1>Reports</h1>
{{ m.report_tabs('payments') }}
<div class="card">
 <form method="get" id="rform">
  <div class="row">
   {{ m.period_fields(mode, month, year, start, end, clients, client_id) }}
   <div style="flex:0 0 auto"><button>Run report</button></div>
  </div>
 </form>
</div>
<div class="card">
 <h2>Payments received, {{ label }}</h2>
 <div class="scroll" role="region" aria-label="Payments received" tabindex="0"><table>
  <tr><th scope="col">Paid</th><th scope="col">Invoice</th><th scope="col">Client</th><th scope="col" class="num">Time</th><th scope="col" class="num">Products</th><th scope="col" class="num">Expenses</th><th scope="col" class="num">Tax</th><th scope="col" class="num">Total</th></tr>
  {% macro amounts(r) %}<td class="num">{{ r.time|money }}</td><td class="num">{{ r.products|money }}</td><td class="num">{{ r.expenses|money }}</td><td class="num">{{ r.tax|money }}</td><td class="num">{{ r.total|money }}</td>{% endmacro %}
  {% for r in rows %}<tr><td class="fit">{{ r.paid_on|nicedate }}</td><td><a href="{{ url_for('invoice_view', invoice_id=r.id) }}" aria-label="Invoice {{ r.number }}">{{ r.number }}</a></td><td>{{ r.client_name }}</td>{{ amounts(r) }}</tr>
  {% else %}<tr><td colspan="8" class="muted">No payments in this period. An invoice appears here once you mark it as paid.</td></tr>{% endfor %}
  {% if rows %}<tr class="total"><td>Total</td><td></td><td></td>{{ amounts(total) }}</tr>{% endif %}
 </table></div>
 <p style="margin-top:1rem"><a class="btn ghost" href="{{ url_for('payments_csv') }}?{{ query }}">Download payments CSV</a></p>
 <p class="small muted" style="margin-bottom:0">Dates are when each invoice was paid, whenever the work was done. Work you invoiced in another program isn't included.</p>
</div>
{% endblock %}
{% block scripts %}
{{ m.period_script() }}
{% endblock %}""",

"reports.html": """{% extends 'base.html' %}{% import 'macros.html' as m %}
{% block title %}Reports{% endblock %}
{% block content %}
<h1>Reports</h1>
{{ m.report_tabs('work') }}
<div class="card">
 <form method="get" id="rform">
  <div class="row">
   {{ m.period_fields(mode, month, year, start, end, clients, client_id) }}
   <div style="flex:0 1 200px"><label for="show-status">Invoice status</label>
    <select name="status" id="show-status"><option value="">All</option>{% for key, st in statuses.items() %}<option value="{{ key }}" {% if key == status %}selected{% endif %}>{{ st[0] }}</option>{% endfor %}</select></div>
   <div style="flex:0 0 auto"><button>Run report</button></div>
  </div>
  {% if status in ('unpaid', 'paid') %}<p class="small muted" style="margin:0">Dates are when the work was done, not when it was invoiced or paid. Work you marked as invoiced by hand is under Invoiced elsewhere, because IndiHours can't tell whether it's paid. For what you were paid in a period, see <a href="{{ url_for('payments_report') }}">Payments received</a>.</p>{% endif %}
 </form>
</div>
<div class="card">
 <h2>Time, {{ label }}</h2>
 {% macro time_cells(r) %}<td class="num">{{ r.n }}</td><td class="num">{{ r.minutes|hm }}</td><td class="num">{{ r.minutes|hours }}</td><td class="num">{{ r.billable_minutes|hours }}</td><td class="num">{% if r.billable_minutes %}{{ (r.amount / (r.billable_minutes / 60))|money }}{% endif %}</td><td class="num">{{ r.amount|money }}</td><td class="num">{{ r.uninvoiced|money }}</td>{% endmacro %}
 <div class="scroll" role="region" aria-label="Time by client, project and task" tabindex="0"><table>
  <tr><th scope="col">Client / project / task</th><th scope="col" class="num">Entries</th><th scope="col" class="num">Time</th><th scope="col" class="num">Hours</th><th scope="col" class="num">Billable hours</th><th scope="col" class="num">Avg rate</th><th scope="col" class="num">Amount</th><th scope="col" class="num">Not invoiced</th></tr>
  {% for gp in groups %}
   <tr class="client"><td>{{ gp.client }}</td><td></td><td class="num">{{ gp.minutes|hm }}</td><td class="num">{{ gp.minutes|hours }}</td><td class="num">{{ gp.billable_minutes|hours }}</td><td></td><td class="num">{{ gp.amount|money }}</td><td class="num">{{ gp.uninvoiced|money }}</td></tr>
   {% for p in gp.projects %}
   <tr><td style="padding-left:1.6rem">{{ p.project }}</td>{{ time_cells(p) }}</tr>
   {% if p.tasks|selectattr('task')|list %}{% for t in p.tasks %}<tr class="muted"><td style="padding-left:3rem">{{ t.task or 'No task' }}</td>{{ time_cells(t) }}</tr>{% endfor %}{% endif %}
   {% endfor %}
  {% else %}<tr><td colspan="8" class="muted">No time logged{% if status in statuses %} with this invoice status{% endif %} in this period.</td></tr>{% endfor %}
  {% if groups %}<tr class="total"><td>Total</td><td></td><td class="num">{{ total.minutes|hm }}</td><td class="num">{{ total.minutes|hours }}</td><td class="num">{{ total.billable_minutes|hours }}</td><td></td><td class="num">{{ total.amount|money }}</td><td class="num">{{ total.uninvoiced|money }}</td></tr>{% endif %}
 </table></div>
 <p class="buttons" style="margin-top:1rem">
  <a class="btn ghost" href="{{ url_for('reports_csv') }}?{{ query }}&kind=summary">Download summary CSV</a>
  <a class="btn ghost" href="{{ url_for('reports_csv') }}?{{ query }}&kind=entries">Download entries CSV</a>
 </p>
 <p class="small muted">Avg rate is amount divided by billable hours, so it reflects any per-entry overrides.</p>
</div>
<div class="card">
 <h2>Products &amp; services, {{ label }}</h2>
 <div class="scroll" role="region" aria-label="Products and services by client" tabindex="0"><table class="costs">
  <tr><th scope="col">Client / product</th><th scope="col" class="num">Quantity</th><th scope="col" class="num">Amount</th><th scope="col" class="num">Not invoiced</th></tr>
  {% for c in product_clients %}<tr class="client"><td>{{ c.name }}</td><td></td><td class="num">{{ (c.amount / 100)|money }}</td><td class="num">{{ (c.uninvoiced / 100)|money }}</td></tr>
   {% for r in c.products %}<tr><td style="padding-left:1.6rem">{{ r.name }}</td><td class="num">{{ r.quantity|plain }}</td><td class="num">{{ (r.amount / 100)|money }}</td><td class="num">{{ (r.uninvoiced / 100)|money }}</td></tr>{% endfor %}
  {% else %}<tr><td colspan="4" class="muted">No products or services{% if status in statuses %} with this invoice status{% endif %} in this period.</td></tr>{% endfor %}
  {% if product_clients %}<tr class="total"><td>Total</td><td></td><td class="num">{{ (product_total.amount / 100)|money }}</td><td class="num">{{ (product_total.uninvoiced / 100)|money }}</td></tr>{% endif %}
 </table></div>
 <p style="margin-top:1rem"><a class="btn ghost" href="{{ url_for('reports_csv') }}?{{ query }}&kind=products">Download products CSV</a></p>
</div>
<div class="card">
 <h2>Expenses, {{ label }}</h2>
 {% macro cells(r) %}<td class="num">{{ r.n }}</td><td class="num">{{ r.amount|money }}</td><td class="num">{{ r.billable|money }}</td><td class="num">{{ r.uninvoiced|money }}</td>{% endmacro %}
 {% macro heads(first) %}<tr><th scope="col">{{ first }}</th><th scope="col" class="num">Expenses</th><th scope="col" class="num">Total</th><th scope="col" class="num">Billable</th><th scope="col" class="num">Not invoiced</th></tr>{% endmacro %}
 <div class="scroll" role="region" aria-label="Expenses by category" tabindex="0"><table class="costs">
  {{ heads('Category') }}
  {% for r in expense_categories %}<tr><td>{{ r.name }}</td>{{ cells(r) }}</tr>
  {% else %}<tr><td colspan="5" class="muted">No expenses{% if status in statuses %} with this invoice status{% endif %} in this period.</td></tr>{% endfor %}
  {% if expense_total.n %}<tr class="total"><td>Total</td>{{ cells(expense_total) }}</tr>{% endif %}
 </table></div>
 {% if expense_total.n %}
 <div class="scroll" role="region" aria-label="Expenses by client" tabindex="0" style="margin-top:1.6rem"><table class="costs">
  {{ heads('Client / category') }}
  {% for c in expense_clients %}<tr class="client"><td>{{ c.name }}</td>{{ cells(c) }}</tr>
   {% for r in c.categories %}<tr><td style="padding-left:1.6rem">{{ r.name }}</td>{{ cells(r) }}</tr>{% endfor %}
  {% endfor %}
 </table></div>
 {% endif %}
 <p style="margin-top:1rem"><a class="btn ghost" href="{{ url_for('reports_csv') }}?{{ query }}&kind=expenses">Download expenses CSV</a></p>
</div>
{% endblock %}
{% block scripts %}
{{ m.period_script() }}
{% endblock %}""",
}

app.jinja_loader = DictLoader(TEMPLATES)

# The browser tab's icon: the simpler drawing in launcher.icon_image(). site/img/icon.svg is a copy.
ICON = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<rect width="100" height="100" rx="22" fill="#2f6f5e"/>'
        '<path d="M68 36.5h7.5a11 11 0 0 1 11 11v5a11 11 0 0 1-11 11H68z" fill="#c08a22"/>'
        '<path d="M68 36.5h7.5a11 11 0 0 1 11 11V52H68z" fill="#f4c552"/>'
        '<rect x="69" y="45.8" width="10" height="8.4" rx="3" fill="#2f6f5e"/>'
        '<circle cx="41" cy="50" r="31" fill="#f4c552"/>'
        '<circle cx="41" cy="50" r="23" fill="#6b4226"/>'
        '<path d="M41 37v13l9 6" fill="none" stroke="#fff" stroke-width="8" stroke-linecap="round" stroke-linejoin="round"/>'
        '</svg>'
)
app.jinja_env.globals["icon_url"] = "data:image/svg+xml," + quote(ICON)

if __name__ == "__main__":
    # For running from source. The packaged desktop app starts in launcher.py.
    import webbrowser

    open_browser = "--open" in sys.argv
    port, running = find_port()
    if running:
        print(f"IndiHours is already running at http://127.0.0.1:{port}")
        if open_browser:
            webbrowser.open(f"http://127.0.0.1:{port}")
        sys.exit(0)
    if port is None:
        print(f"Ports {PORT} to {PORT + PORT_TRIES - 1} are all in use. Set INDIHOURS_PORT to another port.")
        sys.exit(1)

    open_data()
    url = f"http://127.0.0.1:{port}"
    server = make_server(port)
    app.config["QUIT"] = server.shutdown
    for name in conflict_copies():
        print(f"WARNING: sync conflict copy found: {name}")
    if DATA_PROBLEM:
        print(f"WARNING: {DATA_PROBLEM}")
    print(f"IndiHours {__version__} running at {url}  (data: {DB_PATH or 'not available, see Settings'})")
    print("Close this window, press Ctrl+C, or use the power button at the top right to stop.")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=[url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
