#!/usr/bin/env python3
"""Render the diagrams in diagrams.py to light and dark PNGs in ../images/.

    python3 docs/diagrams/render.py [name ...]

Needs Chrome or Chromium (set CHROME to point at it) and Pillow.
"""
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile

from PIL import Image

import diagrams

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE.parent / "images"
SCALE = 2
MAX_BYTES = 250_000


def find_chrome():
    for name in (os.environ.get("CHROME"), "google-chrome", "chromium", "chromium-browser"):
        if name and (path := shutil.which(name)):
            return path
    sys.exit("no Chrome found: set CHROME")


def chrome(args, profile):
    """Run headless Chrome once; its whole process group is killed on the way out."""
    cmd = [find_chrome(), "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
           "--no-first-run", f"--user-data-dir={profile}", *args]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return proc.communicate(timeout=60)[0].decode()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


def render(name, theme, tmp):
    width, body = diagrams.PAGES[name]()
    css = (HERE / "style.css").read_text()
    page = tmp / f"{name}-{theme}.html"
    page.write_text(
        f'<!doctype html><html class="{theme}"><meta charset="utf-8"><style>{css}</style>'
        f'<body><main style="width:{width}px">{diagrams.ICONS}{body}</main>'
        "<script>document.body.dataset.h=Math.ceil(document.querySelector('main').getBoundingClientRect().height)</script>"
    )
    dom = chrome(["--window-size=1400,900", f"--force-device-scale-factor={SCALE}", "--dump-dom", page.as_uri()], tmp / "profile")
    height = int(re.search(r'data-h="(\d+)"', dom)[1])
    shot = tmp / "shot.png"
    shot.unlink(missing_ok=True)
    chrome([f"--window-size={max(width, 800)},{height + 200}", f"--force-device-scale-factor={SCALE}",
            f"--screenshot={shot}", page.as_uri()], tmp / "profile")
    out = OUT / f"{name}-{theme}.png"
    image = Image.open(shot).convert("RGB").crop((0, 0, width * SCALE, height * SCALE))
    image.save(out, optimize=True)
    if out.stat().st_size > MAX_BYTES:
        image.quantize(256, dither=Image.Dither.NONE).save(out, optimize=True)
    print(f"{out.name}: {image.width}x{image.height}, {out.stat().st_size // 1024} KB")


def main():
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name in sys.argv[1:] or diagrams.PAGES:
            for theme in ("light", "dark"):
                render(name, theme, pathlib.Path(tmp))


if __name__ == "__main__":
    main()
