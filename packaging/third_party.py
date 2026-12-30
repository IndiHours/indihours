"""Collect the licenses of everything packed into the app, for indihours.spec.

It works from the files PyInstaller is about to pack, so a new dependency is
picked up by itself. The build stops if one has no license to include.
"""
import os
import re
from importlib import metadata

HERE = os.path.dirname(os.path.abspath(__file__))
# Packages published without their license file, and one by the same author under the same license.
SAME_LICENSE = {"pyobjc-core": "pyobjc-framework-cocoa"}
LICENSE_FILE = re.compile(r"(licen[sc]e|copying|notice)", re.I)


def plain_name(dist):
    return re.sub(r"[-_.]+", "-", dist.metadata["Name"]).lower()


def real(path):
    return os.path.normcase(os.path.realpath(path))


def packed_packages(sources):
    """The installed packages that these files came from, by name. PyInstaller itself is always one."""
    sources = {real(s) for s in sources if s}
    found = {}
    for dist in metadata.distributions():
        name = plain_name(dist)
        if name == "pyinstaller" or any(real(dist.locate_file(f)) in sources for f in dist.files or []):
            found[name] = dist
    return found


def license_texts(name):
    dist = metadata.distribution(name)
    files = [f for f in dist.files or [] if ".dist-info" in f.parts[0] and LICENSE_FILE.match(f.name)]
    return [dist.locate_file(f).read_text(encoding="utf-8").strip() for f in sorted(files)]


def notices(sources):
    with open(os.path.join(HERE, "licenses", "Python.txt"), encoding="utf-8") as f:
        parts = [("Python", "https://www.python.org", [f.read().strip()])]
    for name, dist in sorted(packed_packages(sources).items()):
        texts = license_texts(name)
        if not texts and name in SAME_LICENSE:
            texts = license_texts(SAME_LICENSE[name])
        if not texts:
            raise SystemExit(f"{name} has no license file. Add its license before shipping it (packaging/third_party.py).")
        parts.append((f"{dist.metadata['Name']} {dist.version}", f"https://pypi.org/project/{name}/{dist.version}/", texts))
    line = "=" * 78
    intro = ("IndiHours is built with the software below. Each part keeps its own license,\n"
             "printed here in full. IndiHours itself is under the GNU General Public License,\n"
             "version 3: see the LICENSE file. Its source code is at\n"
             "https://github.com/IndiHours/indihours\n\n"
             + "\n".join(f"- {title}: {url}" for title, url, _ in parts))
    return "\n\n".join([intro] + [f"{line}\n{title}\n{line}\n\n" + "\n\n".join(texts) for title, _, texts in parts]) + "\n"


def write(sources, folder):
    """Save the notices in this folder and return the file's path."""
    path = os.path.join(folder, "THIRD-PARTY-LICENSES.txt")
    text = notices(sources)
    os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path
