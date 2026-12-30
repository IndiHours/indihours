"""Desktop entry point for the packaged IndiHours app.

Starts the web app in the background, opens it in the browser, and shows a
tray icon (menu bar icon on a Mac) with Open and Quit. Starting IndiHours
again while it's running just opens the browser.

Options:
  --no-browser   don't open the browser (used by "start when I sign in")
  --no-tray      no tray icon; stop it with the power button on any page (used by tests)
  --quit         ask the running IndiHours to stop, then exit (used by the
                 Windows installer and uninstaller)

From source, `python launcher.py` works too (it needs pystray and Pillow).
"""
import logging
import os
import sys
import threading
import time
import webbrowser

LOG_LIMIT = 1_000_000  # bytes; the log is restarted when it grows past this


def icon_image(size=256, simple=None):
    """The IndiHours icon: a yellow mug of coffee from above, with clock hands.
    Drawn in code so the app and the build share one source. Small sizes get a
    simpler drawing with thicker hands, which app.ICON repeats for the browser."""
    from PIL import Image, ImageDraw

    if simple is None:
        simple = size <= 32
    k = size * 4 / 100  # the drawing is 100 units wide: draw large, then shrink, for smooth edges
    img = Image.new("RGBA", (size * 4, size * 4), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    green, yellow, shade, coffee = "#2f6f5e", "#f4c552", "#c08a22", "#6b4226"

    def box(x0, y0, x1, y1, radius, fill, corners=None):
        d.rounded_rectangle((x0 * k, y0 * k, x1 * k - 1, y1 * k - 1), radius=radius * k, fill=fill, corners=corners)

    def circle(x, y, radius, fill):
        d.ellipse(((x - radius) * k, (y - radius) * k, (x + radius) * k, (y + radius) * k), fill=fill)

    box(0, 0, 100, 100, 22, green)
    box(68, 36.5, 86.5, 63.5, 11, shade, (False, True, True, False))  # the handle, darker below
    box(68, 36.5, 86.5, 52, 11, yellow, (False, True, False, False))
    hole = 4.2 if simple else 4.6
    box(69, 50 - hole, 79, 50 + hole, 3, green)
    circle(41, 50, 31, yellow)
    if simple:
        circle(41, 50, 23, coffee)
    else:
        circle(41, 50, 26, shade)  # the inside wall of the mug
        circle(41.8, 51.2, 23.2, coffee)
    width, points = 8 if simple else 6, [(41, 37), (41, 50), (50, 56)]
    d.line([(x * k, y * k) for x, y in points], fill="white", width=round(width * k))
    for x, y in points:  # rounded ends
        circle(x, y, width / 2, "white")
    return img.resize((size, size), Image.LANCZOS)


def send_output_to_log(app_dir):
    """A windowed app has no console, so sys.stdout and sys.stderr are None.
    Send output to indihours.log in the app folder instead, which also gives
    friends something to send when reporting a problem."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    os.makedirs(app_dir, exist_ok=True)
    path = os.path.join(app_dir, "indihours.log")
    try:
        if os.path.getsize(path) > LOG_LIMIT:
            os.replace(path, path + ".old")
    except OSError:
        pass
    log = open(path, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or log
    sys.stderr = sys.stderr or log
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # skip a line per page view
    print(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---")


def hold_running_mutex():
    """Tell the Windows installer that IndiHours is running. Windows releases
    the mutex when this process ends, however it ends. The installer waits for
    that before touching the app's files. Only the packaged app needs it."""
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        import ctypes
        # The name must match RunningMutex in packaging/windows/IndiHours.iss.
        # The handle is deliberately never closed.
        ctypes.windll.kernel32.CreateMutexW(None, False, "IndiHoursRunning")


def make_tray(url, on_quit):
    """Return a tray icon, or None where one can't be shown."""
    try:
        import pystray
    except Exception as e:  # missing, or no tray support on this desktop
        print(f"No tray icon ({e}). Use the power button at the top right to stop IndiHours.")
        return None
    menu = pystray.Menu(
        pystray.MenuItem("Open IndiHours", lambda: webbrowser.open(url), default=True),
        pystray.MenuItem("Quit IndiHours", lambda: on_quit()),
    )
    return pystray.Icon("IndiHours", icon_image(64, simple=True), "IndiHours", menu)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    open_browser = "--no-browser" not in argv
    use_tray = "--no-tray" not in argv

    import app as indihours

    if "--quit" in argv:
        return 0 if indihours.ask_to_quit() else 1

    hold_running_mutex()
    send_output_to_log(indihours.APP_DIR)
    port, running = indihours.find_port()
    if running:
        if open_browser:
            webbrowser.open(f"http://127.0.0.1:{port}")
        return 0
    if port is None:
        last = indihours.PORT + indihours.PORT_TRIES - 1
        print(f"Ports {indihours.PORT} to {last} are all in use, so IndiHours can't start.")
        return 1

    indihours.open_data()
    url = f"http://127.0.0.1:{port}"
    server = indihours.make_server(port)
    stopped = threading.Event()
    tray = []

    def quit_app():
        server.shutdown()
        stopped.set()
        for icon in tray:
            icon.stop()

    indihours.app.config["QUIT"] = quit_app
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"IndiHours {indihours.__version__} running at {url} (data: {indihours.DB_PATH})")
    if open_browser:
        webbrowser.open(url)

    icon = make_tray(url, quit_app) if use_tray else None
    if icon is not None:
        tray.append(icon)
        try:
            icon.run()  # must run on the main thread (required on a Mac); returns after Quit
        except Exception as e:
            tray.clear()
            print(f"The tray icon stopped ({e}). Use the power button at the top right to stop IndiHours.")
    while not stopped.wait(0.5):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
