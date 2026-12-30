"""Start a built IndiHours, check that it answers, then stop it with Quit.

  python packaging/smoke_test.py dist/IndiHours/IndiHours.exe                  (Windows)
  python packaging/smoke_test.py dist/IndiHours.app/Contents/MacOS/IndiHours   (Mac)

The app runs against a throwaway data folder, without opening a browser.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from version import version  # noqa: E402

PORT = 5099
BUILT_WITH = ("Python", "Flask", "Jinja2", "pillow", "pystray")
URL = f"http://127.0.0.1:{PORT}"


def get(path):
    with urllib.request.urlopen(URL + path, timeout=2) as r:
        return r.status, r.read()


def check_licenses(binary):
    """The app comes with its own license and those of the software it's built with."""
    folder = os.path.dirname(os.path.abspath(binary))
    folder = os.path.join(folder, "..", "Resources") if sys.platform == "darwin" else os.path.join(folder, "_internal")
    assert os.path.exists(os.path.join(folder, "LICENSE")), "LICENSE is missing"
    with open(os.path.join(folder, "THIRD-PARTY-LICENSES.txt"), encoding="utf-8") as f:
        text = f.read()
    missing = [name for name in BUILT_WITH if f"\n- {name}" not in text]
    assert not missing, f"no license for {missing}"


def main(binary):
    check_licenses(binary)
    home = tempfile.mkdtemp(prefix="indihours-smoke-")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INDIHOURS_", "TIMETRACKER_"))}
    env.update(INDIHOURS_HOME=home, INDIHOURS_PORT=str(PORT))
    proc = subprocess.Popen([os.path.abspath(binary), "--no-browser"], env=env)
    try:
        for _ in range(120):  # the first start of a fresh build can be slow
            try:
                status, body = get("/__indihours/ping")
                break
            except OSError:
                if proc.poll() is not None:
                    raise SystemExit(f"IndiHours exited early with code {proc.returncode}")
                time.sleep(0.5)
        else:
            raise SystemExit("IndiHours didn't answer within 60 seconds")

        info = json.loads(body)
        assert info == {"app": "IndiHours", "version": version()}, info
        for path in ("/", "/entries", "/entries/products", "/expenses", "/invoices", "/invoices/new", "/projects", "/reports", "/reports/payments", "/settings"):
            assert get(path)[0] == 200, path
        assert os.path.exists(os.path.join(home, "indihours.db")), "no database in the data folder"

        time.sleep(2)  # let the tray icon appear
        with open(os.path.join(home, "indihours.log"), encoding="utf-8") as f:
            assert "tray icon" not in f.read(), "the tray icon didn't work (see the log below)"

        req = urllib.request.Request(URL + "/quit", data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=2) as r:
            assert b"has stopped" in r.read()
        proc.wait(timeout=20)
        print(f"Smoke test passed: IndiHours {info['version']} started, showed its icon, served every page, and quit.")
    finally:
        if proc.poll() is None:
            proc.kill()
        log = os.path.join(home, "indihours.log")
        if os.path.exists(log):
            print("--- indihours.log ---")
            print(open(log, encoding="utf-8").read())


if __name__ == "__main__":
    main(sys.argv[1])
