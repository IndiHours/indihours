"""Write build/icons/icon.png and icon.ico from the icon drawn in launcher.py.

Run from the repo root before PyInstaller. PyInstaller turns the PNG into the
Mac .icns file itself (it needs Pillow for that).
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from launcher import icon_image  # noqa: E402

out = os.path.join(ROOT, "build", "icons")
os.makedirs(out, exist_ok=True)
icon_image(1024).save(os.path.join(out, "icon.png"))
# Each size is drawn on its own, because the small ones use a simpler drawing.
sizes = (16, 24, 32, 48, 64, 128, 256)
icon_image(256).save(os.path.join(out, "icon.ico"), sizes=[(s, s) for s in sizes],
                     append_images=[icon_image(s) for s in sizes[:-1]])
print(f"Wrote icons to {out}")
