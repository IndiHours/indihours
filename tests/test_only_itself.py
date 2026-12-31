"""IndiHours must never contact anything but itself, look up network names, or
start other programs. This runs the real app in its own process, where Python
reports each of those as it happens, and fails if there are any."""
import http.client
import json
import os
import subprocess
import sys
import time

import app as tracker
from conftest import ROOT
from test_desktop import free_port

CHILD = r"""
import json, sys, threading, webbrowser
port = int(sys.argv[1])
own = {("127.0.0.1", p) for p in range(port, port + 10)}
found, opened = [], []
PROGRAMS = ("subprocess.Popen", "os.system", "os.startfile", "os.exec", "os.posix_spawn", "os.spawn", "os.fork")

def watch(event, args):
    if event in ("socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"):
        bad = args[1] not in own
    elif event == "socket.getaddrinfo":
        bad = tuple(args[:2]) not in own
    else:  # every other lookup, such as this computer's name
        bad = event.startswith(("socket.get", "socket.set")) or event in PROGRAMS
    if bad:
        found.append(f"{event} {args[1:] if event.startswith('socket.') and len(args) > 1 else args}")

sys.addaudithook(watch)
webbrowser.open = opened.append
import app, launcher

def finish():
    sys.stdin.readline()  # the test has opened every page
    results["again"] = app.find_port()  # what a second start does
    results["quit"] = app.ask_to_quit()  # what the Windows installer does
    if not (results["again"][1] and results["quit"]):
        app.app.config["QUIT"]()  # stop anyway, so the test can say what went wrong

results = {"debug": app.app.debug}
threading.Thread(target=finish, daemon=True).start()
launcher.main(["--no-tray"])
print("RESULT" + json.dumps({**results, "found": found, "opened": opened}))
"""


def test_indihours_only_contacts_itself(tmp_path):
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("INDIHOURS_", "TIMETRACKER_"))
           and k.lower() not in ("no_proxy", "all_proxy")}
    # A proxy, and Flask's developer mode, which IndiHours must both ignore.
    env.update(INDIHOURS_HOME=str(tmp_path / "home"), INDIHOURS_PORT=str(port), PYTHONPATH=ROOT,
               http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9", FLASK_DEBUG="1")
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(port)], env=env, cwd=tmp_path, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def ask(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(method, path, body, {"Content-Type": "application/x-www-form-urlencoded"} if body else {})
        status = conn.getresponse().status
        conn.close()
        return status

    try:
        for _ in range(120):
            try:
                ask("GET", "/__indihours/ping")
                break
            except OSError:
                assert child.poll() is None, child.stdout.read()
                time.sleep(0.25)
        assert ask("POST", "/clients/new", "name=Acme") == 302
        pages = [r.rule for r in tracker.app.url_map.iter_rules() if "GET" in r.methods and not r.arguments]
        assert "/reports" in pages
        for page in pages:
            assert ask("GET", page) < 500, page
        output, _ = child.communicate("\n", timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
    result = json.loads(output.split("RESULT")[1])
    assert result["found"] == []
    assert result["opened"] == [f"http://127.0.0.1:{port}"]
    assert result["again"] == [port, True]
    assert result["quit"] is True
    assert result["debug"] is False
