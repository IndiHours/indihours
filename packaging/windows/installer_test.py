"""Install, update and uninstall IndiHours while it's running, and check that
each one closes it first and that uninstalling leaves only the user's data.

  python packaging/windows/installer_test.py dist/IndiHours-0.1.0-windows-setup.exe

It really installs IndiHours for the current user, so it refuses to run if
IndiHours is already installed. The app uses a throwaway data folder.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

PORT = 5098
APP = os.path.join(os.environ["LOCALAPPDATA"], "Programs", "IndiHours")
EXE = os.path.join(APP, "IndiHours.exe")
SILENT = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]


def wait_for(what, check, seconds=60):
    deadline = time.time() + seconds
    while not check():
        if time.time() > deadline:
            raise SystemExit(f"Timed out waiting for {what}")
        time.sleep(0.25)


def answers():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/__indihours/ping", timeout=2) as r:
            return json.load(r)["app"] == "IndiHours"
    except OSError:
        return False


def main(setup):
    if os.path.exists(APP):
        raise SystemExit(f"IndiHours is already installed in {APP}. Uninstall it before running this test.")
    home = tempfile.mkdtemp(prefix="indihours-installer-")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INDIHOURS_", "TIMETRACKER_"))}
    env.update(INDIHOURS_HOME=home, INDIHOURS_PORT=str(PORT))
    running = []

    def start():
        running.append(subprocess.Popen([EXE, "--no-browser"], env=env))
        wait_for("IndiHours to start", answers)

    def install():
        subprocess.run([os.path.abspath(setup), *SILENT], env=env, check=True, timeout=180)

    try:
        install()
        start()
        install()  # as an update, over the running copy
        assert running[0].poll() == 0, "the update didn't close IndiHours cleanly"
        print("Updating closed the running IndiHours.")

        start()
        subprocess.run([os.path.join(APP, "unins000.exe"), *SILENT], env=env, check=True, timeout=180)
        wait_for("the program folder to be removed", lambda: not os.path.exists(APP), 30)
        assert running[1].poll() == 0, "the uninstaller didn't close IndiHours cleanly"
        assert os.path.exists(os.path.join(home, "indihours.db")), "uninstalling removed the user's data"
        print("Uninstalling closed the running IndiHours, removed the program, and kept the data.")
    finally:
        for proc in running:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    main(sys.argv[1])
