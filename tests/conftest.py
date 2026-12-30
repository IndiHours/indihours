"""Test setup. Every test gets its own empty database in a temp folder.

app.py reads INDIHOURS_DB and INDIHOURS_HOME when it is imported, so they are
pointed at throwaway locations *before* the import. Real data and real settings
are never touched.
"""
import os
import sqlite3
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_scratch = tempfile.mkdtemp(prefix="indihours-import-")
os.environ["INDIHOURS_HOME"] = os.path.join(_scratch, "home")
os.environ["INDIHOURS_DB"] = os.path.join(_scratch, "import.db")
os.environ.pop("TIMETRACKER_DB", None)

import app as tracker  # noqa: E402


def send_invoice(client, data):
    """Start an invoice through the app and mark it as sent. Returns the response to
    starting it, which is the form again if it was refused."""
    resp = client.post("/invoices/new", data=data)
    if resp.status_code == 302:
        sent = client.post(f"/invoices/{resp.headers['Location'].split('/')[2]}/send", data=data)
        assert sent.status_code == 302
    return resp


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "indihours.db")
    monkeypatch.setattr(tracker, "DB_PATH", path)
    monkeypatch.setattr(tracker, "DATA_PROBLEM", None)
    tracker.init_db()
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Run the app as an installed copy would: no INDIHOURS_DB, with a temp
    folder standing in for the per-user app folder. Returns that folder."""
    app_dir = str(tmp_path / "AppData" / "IndiHours")
    monkeypatch.setattr(tracker, "APP_DIR", app_dir)
    monkeypatch.setattr(tracker, "DB_ENV", None)
    monkeypatch.setattr(tracker, "DB_PATH", None)        # restored after the test
    monkeypatch.setattr(tracker, "DATA_PROBLEM", None)
    tracker.open_data()
    return app_dir


@pytest.fixture
def home_client(home):
    tracker.app.config["TESTING"] = True
    return tracker.app.test_client()


# The test client is deliberately not used in a `with` block: that keeps the
# last request's database connection open, which locks the file on Windows.
@pytest.fixture
def client(db_path):
    tracker.app.config["TESTING"] = True
    return tracker.app.test_client()


@pytest.fixture
def query(db_path):
    """Run SQL against the test database and return all rows."""
    def run(sql, params=()):
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()
    return run


@pytest.fixture
def make_project(client, query):
    """Create a client (if needed) and a project through the app; return the project id."""
    def make(client_name="Acme", project="Website", rate="100"):
        if not query("SELECT 1 FROM clients WHERE name = ?", (client_name,)):
            client.post("/clients/new", data={"name": client_name})
        client_id = query("SELECT id FROM clients WHERE name = ?", (client_name,))[0]["id"]
        client.post("/projects/new", data={"client_id": client_id, "name": project, "default_rate": rate})
        return query("SELECT id FROM projects WHERE client_id = ? AND name = ?", (client_id, project))[0]["id"]
    return make
