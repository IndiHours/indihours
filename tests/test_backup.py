"""The Back up now button in Settings, and the first-time note about data."""
import os
import re

import pytest

import app as tracker
from test_data_folder import choose, entry_count, log_time, page


@pytest.fixture(autouse=True)
def own_folders(tmp_path, monkeypatch):
    """Keep the default backup folder and the saved settings out of the real ones."""
    monkeypatch.setattr(tracker, "default_backup_dir", lambda: str(tmp_path / "IndiHours backups"))


def back_up(client, folder):
    return page(client.post("/settings/backup", data={"folder": str(folder)}, follow_redirects=True))


def test_backup_is_a_dated_copy_in_the_default_folder(home_client, tmp_path):
    log_time(home_client)
    folder = tmp_path / "IndiHours backups"
    text = page(home_client.get("/settings"))
    assert str(folder) in text and "haven't made a backup" in text
    assert not folder.exists()  # opening Settings makes nothing
    text = back_up(home_client, folder)
    [name] = os.listdir(folder)
    assert re.fullmatch(r"Backup of IndiHours \d{4}-\d\d-\d\d \d{4}\.db", name)
    assert f"Backup saved: {folder / name}" in text and "Last backup from this computer" in text
    assert entry_count(folder / name) == 1


def test_backup_folder_is_remembered_without_moving_the_data(home, home_client, tmp_path):
    log_time(home_client)
    usb = tmp_path / "usb"
    usb.mkdir()
    back_up(home_client, usb)
    assert f'value="{usb}"' in page(home_client.get("/settings"))
    assert tracker.locate_db() == (os.path.join(home, "indihours.db"), None)


def test_old_backups_are_kept(home_client, tmp_path):
    old = tmp_path / "Backup of IndiHours 2025-01-01 0900.db"
    old.write_text("old")
    back_up(home_client, tmp_path)
    assert old.read_text() == "old" and len(list(tmp_path.glob("Backup of*"))) == 2


def test_a_backup_can_be_used_again_as_settings_explains(home_client, tmp_path):
    log_time(home_client)
    back_up(home_client, tmp_path)
    [backup] = tmp_path.glob("Backup of*")
    log_time(home_client, "Later")
    restored = tmp_path / "restored"
    restored.mkdir()
    backup.rename(restored / "indihours.db")
    assert "Now using the database" in page(choose(home_client, str(restored)))
    projects = page(home_client.get("/projects"))
    assert "Acme" in projects and "Later" not in projects


def test_refused_folders(home, home_client, tmp_path):
    assert "already in" in back_up(home_client, home)
    assert "doesn't exist" in back_up(home_client, tmp_path / "nowhere")
    assert "Enter a folder" in back_up(home_client, "")
    assert "full path" in back_up(home_client, "backups")
    assert "haven't made a backup" in page(home_client.get("/settings"))


def test_a_failed_backup_leaves_nothing_behind(home_client, tmp_path, monkeypatch):
    class Damaged:
        def execute(self, sql):
            return self

        def fetchone(self):
            return ["damaged"]

        def close(self):
            pass
    monkeypatch.setattr(tracker, "read_only", lambda path: Damaged())
    text = back_up(home_client, tmp_path)
    assert "Couldn't save a backup" in text and "Backup saved" not in text
    assert not list(tmp_path.glob("Backup of*"))


def test_backup_while_data_is_unavailable(home_client, tmp_path, monkeypatch):
    monkeypatch.setattr(tracker, "DATA_PROBLEM", "folder missing")
    monkeypatch.setattr(tracker, "open_data", lambda: None)
    assert "Backup saved" not in back_up(home_client, tmp_path)
    assert not list(tmp_path.glob("Backup of*"))


def test_backup_never_looks_like_a_sync_conflict(home, home_client, tmp_path):
    back_up(home_client, tmp_path)
    [backup] = tmp_path.glob("Backup of*")
    backup.rename(os.path.join(home, backup.name))
    assert tracker.conflict_copies() == []


# --------------------------------------------------------------------------
# The first-time note
# --------------------------------------------------------------------------
def test_note_shows_until_closed_and_stays_in_settings(home_client):
    assert "Your data stays with you" in page(home_client.get("/"))
    assert "Your data stays with you" in page(home_client.get("/"))  # reading it once doesn't close it
    after = page(home_client.post("/welcome", follow_redirects=True))
    assert "Your data stays with you" not in after
    assert 'data-start="hello"' in after and 'id="hello"' in after
    assert "Your data stays with you" in page(home_client.get("/settings"))


def test_closing_the_note_keeps_the_data_folder(home_client, tmp_path):
    folder = tmp_path / "mine"
    folder.mkdir()
    choose(home_client, str(folder))
    home_client.post("/welcome")
    assert tracker.read_settings() == {"data_dir": str(folder), "welcomed": True}


def test_a_damaged_settings_file_is_never_overwritten(home, client):
    with open(tracker.settings_path(), "w") as f:
        f.write("{damaged")
    assert client.post("/welcome").status_code == 302
    with open(tracker.settings_path()) as f:
        assert f.read() == "{damaged"
