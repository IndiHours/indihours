# PyInstaller recipe for the IndiHours desktop app. From the repo root:
#
#   python packaging/make_icon.py
#   python -m PyInstaller --noconfirm --clean packaging/indihours.spec
#
# Output: dist/IndiHours/ on Windows (IndiHours.exe plus its files),
# dist/IndiHours.app on a Mac.
import os
import sys

ROOT = os.path.dirname(SPECPATH)  # noqa: F821 (SPECPATH is set by PyInstaller)
sys.path.insert(0, os.path.join(ROOT, "packaging"))
import third_party  # noqa: E402
from version import version  # noqa: E402

VERSION = version()
ICONS = os.path.join(ROOT, "build", "icons")

# pystray picks its tray backend at run time, so PyInstaller can't see it.
if sys.platform == "win32":
    tray_backends = ["pystray._win32"]
elif sys.platform == "darwin":
    tray_backends = ["pystray._darwin"]
else:
    tray_backends = ["pystray._appindicator", "pystray._gtk", "pystray._xorg"]

# Parts of Python and the packages that IndiHours never uses. Leaving them out
# halves the size of the app. Without ssl it can't make https connections.
# Keep pdb: the Mac's PyObjC imports it.
UNUSED = [
    "tkinter", "pytest", "setuptools", "_distutils_hack",
    "ssl", "_ssl", "_hashlib", "ftplib", "xmlrpc", "asyncio", "multiprocessing",
    "flask.testing", "click.testing", "werkzeug.debug",
    "PIL._avif", "PIL.AvifImagePlugin", "PIL._webp", "PIL.WebPImagePlugin", "PIL._imagingcms", "PIL.ImageCms",
    "PIL._imagingft", "PIL._imagingtk", "PIL.ImageTk", "PIL.ImageQt", "PIL.ImageShow",
]

a = Analysis(  # noqa: F821
    [os.path.join(ROOT, "launcher.py")],
    pathex=[ROOT],
    hiddenimports=tray_backends,
    datas=[(os.path.join(ROOT, "LICENSE"), ".")],  # the GPL must come with every copy
    excludes=UNUSED,
)
# So must the licenses of everything it's built with.
licenses = third_party.write([source for _, source, _ in a.pure + a.binaries + a.datas], os.path.join(ROOT, "build"))
a.datas += [(os.path.basename(licenses), licenses, "DATA")]
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="IndiHours",
    console=False,  # no black window; output goes to indihours.log
    icon=os.path.join(ICONS, "icon.ico" if sys.platform == "win32" else "icon.png"),
)
coll = COLLECT(exe, a.binaries, a.datas, name="IndiHours")  # noqa: F821

if sys.platform == "darwin":
    BUNDLE(  # noqa: F821
        coll,
        name="IndiHours.app",
        icon=os.path.join(ICONS, "icon.png"),
        bundle_identifier="io.github.indihours",
        version=VERSION,
        info_plist={
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "LSUIElement": True,  # menu bar icon only, no Dock icon
            "NSHighResolutionCapable": True,
        },
    )
