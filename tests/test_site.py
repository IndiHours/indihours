"""The homepage in site/: its links and pictures work, and it loads nothing from other websites."""
import os
import re

import app as tracker

SITE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "site")
with open(os.path.join(SITE, "index.html"), encoding="utf-8") as f:
    PAGE = f.read()


def test_downloads_are_for_this_version():
    version = tracker.__version__
    found = set(re.findall(r'releases/download/([^"]+)"', PAGE))
    assert found == {f"v{version}/IndiHours-{version}-windows-setup.exe", f"v{version}/IndiHours-{version}-mac.dmg"}


def test_pictures_and_jump_links_exist():
    pictures = re.findall(r'(?:src|srcset|href)="(img/[^"]+)"', PAGE)
    assert pictures and all(os.path.exists(os.path.join(SITE, p)) for p in pictures)
    assert all(" alt=" in tag for tag in re.findall(r"<img [^>]+>", PAGE))
    assert set(re.findall(r'href="#([^"]+)"', PAGE)) <= set(re.findall(r'id="([^"]+)"', PAGE))


def test_nothing_loads_from_other_websites():
    assert not re.findall(r'(?:src|srcset)="(?:https?:)?//', PAGE)
    assert "<script" not in PAGE and "@import" not in PAGE and "url(" not in PAGE


def test_feedback_form_is_the_same_everywhere(client):
    pages = [PAGE, client.get("/settings").get_data(as_text=True)]
    for name in ("README.md", "SECURITY.md"):
        with open(os.path.join(os.path.dirname(SITE), name), encoding="utf-8") as f:
            pages.append(f.read())
    forms = [set(re.findall(r"https://tally\.so/r/\w+", page)) for page in pages]
    assert len(forms[0]) == 1 and all(found == forms[0] for found in forms)
