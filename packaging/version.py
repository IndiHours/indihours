"""Print IndiHours's version (the __version__ line in app.py).

Reads the file instead of importing it, because importing app.py opens a database.
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def version():
    with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as f:
        return re.search(r'^__version__ = "([^"]+)"', f.read(), re.M).group(1)


if __name__ == "__main__":
    print(version())
