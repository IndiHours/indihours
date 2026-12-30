"""Where the database lives: the per-user default, the Settings page, and recovery."""
import html
import json
import os
import sqlite3

import pytest

import app as tracker


def entry_count(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    finally:
        conn.close()


def log_time(client, client_name="Acme"):
    client.post("/clients/new", data={"name": client_name})
    conn = sqlite3.connect(tracker.DB_PATH)
    client_id = conn.execute("SELECT id FROM clients WHERE name = ?", (client_name,)).fetchone()[0]
    conn.close()
    client.post("/projects/new", data={"client_id": client_id, "name": "Site", "default_rate": "100"})
    conn = sqlite3.connect(tracker.DB_PATH)
    pid = conn.execute("SELECT id FROM projects WHERE client_id = ?", (client_id,)).fetchone()[0]
    conn.close()
    client.post("/entries/new", data={"project_id": pid, "entry_date": "2026-12-01",
                                      "minutes": "60", "rate": "100"})


def choose(client, folder):
    return client.post("/settings/data-folder", data={"folder": folder}, follow_redirects=True)


def page(resp):
    return html.unescape(resp.get_data(as_text=True))


# --------------------------------------------------------------------------
# Default location
# --------------------------------------------------------------------------
@pytest.mark.parametrize("platform, env, expected", [
    ("win32", {"LOCALAPPDATA": r"C:\Users\pat\AppData\Local"}, os.path.join(r"C:\Users\pat\AppData\Local", "IndiHours")),
    ("darwin", {}, os.path.join("~", "Library", "Application Support", "IndiHours")),
    ("linux", {"XDG_DATA_HOME": "/home/pat/.data"}, os.path.join("/home/pat/.data", "indihours")),
    ("linux", {}, os.path.join("~", ".local", "share", "indihours")),
])
def test_default_app_dir_per_platform(monkeypatch, platform, env, expected):
    monkeypatch.setattr(tracker.sys, "platform", platform)
    for key in ("LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(tracker.os.path, "expanduser", lambda p: p)
    assert tracker.default_app_dir() == expected


def test_first_run_creates_database_in_app_folder(home):
    assert tracker.DB_PATH == os.path.join(home, "indihours.db")
    assert os.path.exists(tracker.DB_PATH)
    assert tracker.DATA_PROBLEM is None


def test_settings_page_shows_database_location(home_client, home):
    body = page(home_client.get("/settings"))
    assert os.path.join(home, "indihours.db") in body
    assert "the default folder for this computer" in body


# --------------------------------------------------------------------------
# Choosing a folder
# --------------------------------------------------------------------------
def test_choosing_empty_folder_copies_data_and_keeps_old_file(home_client, home, tmp_path):
    log_time(home_client)
    old = tracker.DB_PATH
    synced = tmp_path / "OneDrive" / "IndiHours"
    synced.mkdir(parents=True)

    body = page(choose(home_client, str(synced)))

    new = str(synced / "indihours.db")
    assert "Copied your data" in body
    assert tracker.DB_PATH == new
    assert entry_count(new) == 1
    assert entry_count(old) == 1  # never deleted
    assert json.load(open(tracker.settings_path()))["data_dir"] == str(synced)


def test_choosing_folder_with_existing_database_switches_without_overwriting(home_client, home, tmp_path):
    # The second computer: its own fresh database, and a synced folder that
    # already holds the first computer's data.
    synced = tmp_path / "OneDrive" / "IndiHours"
    synced.mkdir(parents=True)
    shared = str(synced / "indihours.db")
    tracker.DB_PATH = shared
    tracker.init_db()
    log_time(home_client, client_name="From laptop")
    tracker.open_data()  # back to this computer's own (empty) default database
    assert entry_count(tracker.DB_PATH) == 0

    body = page(choose(home_client, f'"{synced}"'))  # pasted with quotes, as "Copy as path" does

    assert "Now using the database that was already in" in body
    assert tracker.DB_PATH == shared
    assert entry_count(shared) == 1
    assert "From laptop" in page(home_client.get("/projects"))


def test_choice_survives_restart(home_client, home, tmp_path):
    synced = tmp_path / "Dropbox"
    synced.mkdir()
    choose(home_client, str(synced))
    tracker.DB_PATH = None
    tracker.open_data()
    assert tracker.DB_PATH == str(synced / "indihours.db")


def test_back_to_default_folder(home_client, home, tmp_path):
    synced = tmp_path / "Dropbox"
    synced.mkdir()
    choose(home_client, str(synced))
    log_time(home_client)

    body = page(choose(home_client, home))

    assert tracker.DB_PATH == os.path.join(home, "indihours.db")
    assert "data_dir" not in json.load(open(tracker.settings_path()))
    # The default folder already had a database, so it's used as-is.
    assert "Now using the database that was already in" in body


def test_choosing_current_folder_changes_nothing(home_client, home):
    body = page(choose(home_client, home))
    assert "already using" in body
    assert not os.path.exists(tracker.settings_path())


@pytest.mark.parametrize("folder, message", [
    ("", "Enter a folder."),
    ("relative/folder", "full path"),
])
def test_bad_folder_input_is_rejected(home_client, home, folder, message):
    before = tracker.DB_PATH
    body = page(choose(home_client, folder))
    assert message in body
    assert tracker.DB_PATH == before


def test_missing_folder_is_rejected(home_client, home, tmp_path):
    before = tracker.DB_PATH
    body = page(choose(home_client, str(tmp_path / "nope")))
    assert "doesn't exist" in body
    assert tracker.DB_PATH == before
    assert not (tmp_path / "nope").exists()


def test_folder_with_a_non_indihours_file_is_rejected(home_client, home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "indihours.db").write_text("not a database")
    before = tracker.DB_PATH

    body = page(choose(home_client, str(other)))

    assert "isn't an IndiHours database" in body
    assert tracker.DB_PATH == before
    assert (other / "indihours.db").read_text() == "not a database"


def test_folder_cannot_be_changed_when_set_by_environment(client, db_path, monkeypatch, tmp_path):
    monkeypatch.setattr(tracker, "DB_ENV", db_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    body = page(choose(client, str(elsewhere)))
    assert "INDIHOURS_DB" in body
    assert tracker.DB_PATH == db_path


# --------------------------------------------------------------------------
# When the data folder goes missing
# --------------------------------------------------------------------------
def disconnect(home_client, tmp_path):
    """Choose a folder, then make it vanish, as an unplugged drive would."""
    drive = tmp_path / "USB"
    drive.mkdir()
    choose(home_client, str(drive))
    log_time(home_client)
    hidden = tmp_path / "USB-unplugged"
    drive.rename(hidden)
    tracker.open_data()  # as at the next startup
    return drive, hidden


def test_missing_folder_blocks_pages_instead_of_starting_empty(home_client, home, tmp_path):
    drive, _hidden = disconnect(home_client, tmp_path)

    assert tracker.DATA_PROBLEM and "can't find your data folder" in tracker.DATA_PROBLEM
    resp = home_client.get("/entries")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/settings")
    assert "Your data isn't available" in page(home_client.get("/settings"))
    assert not drive.exists()  # no empty replacement was created


def test_reconnecting_folder_recovers_on_reload(home_client, home, tmp_path):
    drive, hidden = disconnect(home_client, tmp_path)
    hidden.rename(drive)

    resp = home_client.get("/entries")

    assert resp.status_code == 200
    assert tracker.DATA_PROBLEM is None
    assert entry_count(tracker.DB_PATH) == 1


def test_missing_database_file_in_chosen_folder_is_reported(home_client, home, tmp_path):
    drive = tmp_path / "Sync"
    drive.mkdir()
    choose(home_client, str(drive))
    os.remove(drive / "indihours.db")
    tracker.open_data()

    assert "doesn't contain indihours.db" in tracker.DATA_PROBLEM
    assert home_client.get("/").status_code == 302

    # Choosing the same folder again starts over there, on purpose.
    body = page(choose(home_client, str(drive)))
    assert "Started a new, empty database" in body
    assert tracker.DATA_PROBLEM is None
    assert home_client.get("/").status_code == 200


def test_damaged_settings_file_is_reported_not_ignored(home_client, home, tmp_path):
    log_time(home_client)
    with open(tracker.settings_path(), "w") as f:
        f.write("{not json")
    tracker.open_data()

    assert "couldn't read its settings file" in tracker.DATA_PROBLEM
    assert home_client.get("/reports").status_code == 302

    body = page(choose(home_client, home))  # re-choose; the damaged file is replaced
    assert tracker.DATA_PROBLEM is None
    assert json.load(open(tracker.settings_path())) == {}
    assert entry_count(tracker.DB_PATH) == 1
    assert "Now using the database that was already in" in body
