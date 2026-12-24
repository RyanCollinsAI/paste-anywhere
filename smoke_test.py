"""End-to-end check on the real clipboard, with its own temporary clips folder.

Stop the installed task first (Stop-ScheduledTask PasteAnywhere): only one bridge
can run at a time. The clipboard is put back at the end.
"""
import io
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import win32clipboard
import win32con
from PIL import Image

from paste_anywhere import build_hdrop

SCRIPT_DIR = Path(__file__).parent
CREATE_NO_WINDOW = 0x08000000
PNG = win32clipboard.RegisterClipboardFormat("PNG")
HTML = win32clipboard.RegisterClipboardFormat("HTML Format")
MARKER = win32clipboard.RegisterClipboardFormat("PasteAnywhereMarker")
OFFICE = win32clipboard.RegisterClipboardFormat("Object Descriptor")
TEXT = win32con.CF_UNICODETEXT
DIB = win32con.CF_DIB
HDROP = win32con.CF_HDROP

results = []


def check(name, ok):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    results.append(ok)


def with_clipboard(fn):
    for _ in range(100):
        try:
            win32clipboard.OpenClipboard()
        except Exception:
            time.sleep(0.02)
            continue
        try:
            return fn()
        finally:
            win32clipboard.CloseClipboard()
    raise RuntimeError("clipboard is busy")


def put(formats):
    def write():
        win32clipboard.EmptyClipboard()
        for fmt, data in formats.items():
            win32clipboard.SetClipboardData(fmt, data)

    with_clipboard(write)


def read():
    def grab():
        found, fmt = {}, win32clipboard.EnumClipboardFormats(0)
        while fmt:
            try:
                found[fmt] = win32clipboard.GetClipboardData(fmt)
            except Exception:
                found[fmt] = None
            fmt = win32clipboard.EnumClipboardFormats(fmt)
        return found

    return with_clipboard(grab)


def wait_published(seconds=10):
    """The clipboard once the bridge has re-set it, or None."""
    end = time.time() + seconds
    while time.time() < end:
        if with_clipboard(lambda: win32clipboard.IsClipboardFormatAvailable(MARKER)):
            return read()
        time.sleep(0.01)
    return None


def dib(size, color):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "BMP")
    return buf.getvalue()[14:]


def run(clips):
    def files():
        return sorted(clips.glob("clip_*.png"))

    red = dib((200, 100), (255, 0, 0))
    put({DIB: red})
    got = wait_published()
    check("a screenshot is published as image, PNG, file and path", bool(got) and {DIB, PNG, HDROP, TEXT} <= set(got))
    if not got:
        return
    path = Path(got[TEXT])
    check("the path exists and has no backslash", path.exists() and "\\" not in got[TEXT])
    check("the file is the screenshot", Image.open(path).size == (200, 100))
    check("the image on the clipboard is untouched", got[DIB] == red)

    seq = win32clipboard.GetClipboardSequenceNumber()
    time.sleep(1)
    check("the bridge does not react to its own write", win32clipboard.GetClipboardSequenceNumber() == seq)

    put({DIB: red})
    again = wait_published()
    check("the same image again pastes the same file", bool(again) and again[TEXT] == got[TEXT] and len(files()) == 1)

    # Snipping Tool writes the clipboard twice for one snip.
    blue = dib((3840, 2160), (0, 0, 255))
    put({DIB: blue})
    time.sleep(0.05)
    put({DIB: blue})
    got = wait_published()
    time.sleep(0.5)
    check("a double write leaves one file and a working paste", bool(got) and len(files()) == 2)
    check("the file is downscaled to 2576", bool(got) and Image.open(got[TEXT]).size == (2576, 1449))
    check("the image on the clipboard keeps its full size", bool(got) and got[DIB] == blue)
    check("no downscaled PNG is offered to image apps", bool(got) and PNG not in got)

    html = b"Version:0.9\r\n<img src='https://example.com/x.png'>\0"
    put({DIB: dib((60, 60), (0, 255, 0)), HTML: html})
    got = wait_published()
    check("an image copied in a browser is published, HTML kept", bool(got) and got.get(HTML, b"").startswith(html[:-1]))

    for name, formats in {
        "plain text": {TEXT: "smoke test"},
        "an image with text": {DIB: dib((61, 60), (9, 9, 9)), TEXT: "cells"},
        "an Office object": {DIB: dib((62, 60), (9, 9, 9)), OFFICE: b"x"},
    }.items():
        put(formats)
        check(f"{name} is left alone", wait_published(1) is None)

    count = len(files())
    for i in range(10):
        put({DIB: dib((300, 200 + i), (i, i, i))})
        time.sleep(0.15)
    got = wait_published()
    time.sleep(0.5)
    check("ten fast copies give ten files", len(files()) == count + 10)
    check("the last of them is the one on the clipboard", bool(got) and Image.open(got[TEXT]).size == (300, 209))


def main():
    saved = read()
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "PASTE_ANYWHERE_DIR": tmp, "PASTE_ANYWHERE_MIRROR": "", "PASTE_ANYWHERE_BATCH_KEY": ""}
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT_DIR / "paste_anywhere.py")], env=env, creationflags=CREATE_NO_WINDOW
        )
        try:
            time.sleep(1.5)
            if proc.poll() is not None:
                print("[FAIL] the bridge exited at once. Is the installed one still running?")
                sys.exit(1)
            run(Path(tmp))
        finally:
            proc.kill()
            proc.wait()
            # Handles (CF_BITMAP and the like) are skipped, Windows derives them again from CF_DIB.
            restore = {f: d for f, d in saved.items() if isinstance(d, (bytes, str))}
            if saved.get(HDROP):
                restore[HDROP] = build_hdrop(saved[HDROP])
            put(restore)
    print("ALL CHECKS PASSED" if all(results) else "SOME CHECKS FAILED")
    sys.exit(0 if results and all(results) else 1)


if __name__ == "__main__":
    main()
